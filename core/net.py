# -*- coding: utf-8 -*-
"""共享出站下载安全策略（V10 F0-08）。

vision / webread / meme 统一经过这里：

  · 只允许 http/https，拒绝认证信息、控制字符、非法端口和本地路径；
  · 目标主机必须是公网地址；受信主机白名单精确匹配，网关例外仅限指定用途；
  · 地址解析与实际连接目标绑定：连接使用已校验地址，HTTPS 保留原主机名；
  · 显式逐跳处理 301/302/303/307/308，每跳重新校验，不读取中间响应正文；
  · DNS、连接、TLS、响应头、重定向与正文读取共享同一个绝对截止时间；
  · 读取体积硬上限，超限直接拒绝，不静默截断；
  · 图片统一入口 download_image：限定编码长度、严格解码、按内容识别格式；
  · 超时、HTTP 状态、网络错误统一归一为固定枚举；
  · 不读取、不记录外部响应正文，异常信息里也不带上游原文。

部署侧仍应配合网络层出站限制（例如禁止容器访问内网和元数据地址）。
"""
import base64
import contextvars
import re
from contextlib import contextmanager
import http.client
import io
import ipaddress
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urljoin, urlsplit

MAX_URL = 2048
MAX_REDIRECTS = 5
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PAGE_BYTES = 2 * 1024 * 1024
CHUNK = 64 * 1024
REDIRECT_CODES = (301, 302, 303, 307, 308)
# 请求头白名单：外部输入不能携带认证头、Cookie 或覆盖 Host。
HEADER_ALLOWLIST = (
    'user-agent', 'accept', 'accept-language', 'accept-encoding',
    'cache-control', 'if-none-match', 'if-modified-since',
)
IMAGE_MIMES = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif',
               'image/webp': 'webp'}
MAX_PIXELS = 25_000_000
_MEDIA = contextvars.ContextVar('media_budget', default=(None, None))
_DNS_WORKERS = 4
_DNS_MAX_PENDING = 16
_DNS_POOL = None
_DNS_LOCK = threading.Lock()
_DNS_PENDING = [0]


class DownloadError(ValueError):
    """下载策略拒绝或失败；reason 为固定枚举，message 不含上游正文。"""

    def __init__(self, reason, message=''):
        known = ('bad_url', 'bad_redirect', 'bad_media', 'private_address', 'dns_failed',
                 'network', 'too_large', 'timeout', 'invalid', 'failed', 'busy')
        self.reason = reason if isinstance(reason, str) and (
            reason in known or re.fullmatch(r'http_[1-5][0-9]{2}', reason)) else 'failed'
        super().__init__(self.reason)


def _timeout_error(error):
    if isinstance(error, (TimeoutError, socket.timeout)):
        return True
    text = str(error).lower()
    return 'timed out' in text or 'timeout' in text


def error_reason(error):
    """把任意异常映射为固定枚举，供日志/追踪使用（绝不返回原文）。"""
    if isinstance(error, DownloadError):
        return error.reason
    if isinstance(error, urllib.error.HTTPError):
        code = getattr(error, 'code', None)
        if isinstance(code, int) and 100 <= code < 600:
            return 'http_%d' % code
        return 'network'
    if isinstance(error, urllib.error.URLError):
        inner = getattr(error, 'reason', None)
        if _timeout_error(inner) or _timeout_error(error):
            return 'timeout'
        return 'network'
    if _timeout_error(error):
        return 'timeout'
    if isinstance(error, (OSError, ConnectionError)):
        return 'network'
    if isinstance(error, ValueError):
        return 'invalid'
    return 'failed'


# ---------------------------------------------------------------- 地址解析与校验
def _parse_url(url):
    """返回 (scheme, host, port, error_reason)。"""
    text = url if isinstance(url, str) else ''
    if not text:
        return None, '', None, 'bad_url'
    if len(text) > MAX_URL:
        return None, '', None, 'bad_url'
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text) or '\\' in text:
        return None, '', None, 'bad_url'
    try:
        parsed = urlsplit(text)
        scheme = (parsed.scheme or '').lower()
        if scheme not in ('http', 'https'):
            return None, '', None, 'bad_url'
        if parsed.netloc.endswith(':'):
            # "http://example.com:" 空端口同样不合法
            return None, '', None, 'bad_url'
        # 用户认证信息（含空用户名 'http://@host/' 形式）一律拒绝。
        if '@' in parsed.netloc or parsed.username is not None or parsed.password is not None:
            return None, '', None, 'bad_url'
        host = (parsed.hostname or '').lower()
        if not host or any(ch.isspace() or ord(ch) < 32 for ch in host):
            return None, '', None, 'bad_url'
        if '%' in host or ('[' in parsed.netloc and not re.fullmatch(
                r'\[[0-9a-fA-F:.]+\](?::[0-9]+)?', parsed.netloc)):
            return None, '', None, 'bad_url'
        host = host.encode('idna').decode('ascii').lower().removesuffix('.')
        if not host or not re.fullmatch(r'[a-z0-9._:-]+', host):
            return None, '', None, 'bad_url'
        port = parsed.port
        if port is not None and not (1 <= int(port) <= 65535):
            return None, '', None, 'bad_url'
    except (TypeError, ValueError):
        return None, '', None, 'bad_url'
    if port is None:
        port = 443 if scheme == 'https' else 80
    return scheme, host, int(port), ''


def _trusted_hosts(allow_hosts):
    trusted = set()
    for item in allow_hosts or ():
        value = str(item or '').strip().lower()
        if value:
            trusted.add(value.rstrip('.'))
    return trusted


def _normalize_ip(value):
    """把地址文本归一化为 ipaddress 对象；IPv4 映射 IPv6 先还原为 IPv4。"""
    ip = ipaddress.ip_address(str(value).split('%', 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def _ip_allowed(ip):
    if (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_unspecified or ip.is_reserved):
        return False
    return True


@contextmanager
def media_scope(deadline, cancel_event=None):
    parent, event = _MEDIA.get()
    token = _MEDIA.set((min(parent, deadline) if parent is not None else deadline,
                        cancel_event or event))
    try:
        yield
    finally:
        _MEDIA.reset(token)


def media_timeout(timeout=None):
    deadline, event = _MEDIA.get()
    if event is not None and event.is_set():
        raise DownloadError('timeout')
    if deadline is None:
        return timeout
    left = _remaining(deadline)
    return min(left, timeout) if timeout is not None else left


class Target(object):
    """一次下载目标的校验结果：连接只能使用其中已校验的地址。"""

    __slots__ = ('url', 'scheme', 'host', 'port', 'addresses', 'path', 'policy')

    def __init__(self, url, scheme, host, port, addresses, path, policy):
        self.url = url
        self.scheme = scheme
        self.host = host
        self.port = port
        self.addresses = tuple(addresses)
        self.path = path
        self.policy = policy


def _remaining(deadline):
    left = float(deadline) - time.monotonic()
    event = _MEDIA.get()[1]
    if left <= 0 or (event is not None and event.is_set()):
        raise DownloadError('timeout', '请求超时')
    return left


def _trusted_origin(url, hosts, purpose):
    scheme, host, port, reason = _parse_url(url)
    if reason or purpose not in ('page', 'gateway', 'download'):
        return None
    origin = (scheme, host, port)
    for item in _trusted_hosts(hosts):
        if '://' in item:
            if _parse_url(item) == (*origin, '') and not any(urlsplit(item)[2:]):
                return origin
        elif purpose != 'gateway' and item == host and port == (443 if scheme == 'https' else 80):
            return origin
    return None


def _resolve_target(url, policy, resolver=None, deadline=None):
    scheme, host, port, reason = _parse_url(url)
    if reason:
        raise DownloadError(reason)
    if deadline is None:
        deadline = time.monotonic() + 5
    _remaining(deadline)
    trusted = (scheme, host, port) == policy.get('origin')
    try:
        literal = _normalize_ip(host)
    except ValueError:
        infos = _dns_lookup(host, port, deadline, resolver)
        try:
            ips = [_normalize_ip(info[4][0]) for info in infos]
        except (IndexError, ValueError, TypeError):
            raise DownloadError('dns_failed') from None
    else:
        ips = [literal]
    _remaining(deadline)
    if not ips:
        raise DownloadError('dns_failed')
    if not trusted and not all(_ip_allowed(ip) for ip in ips):
        raise DownloadError('private_address')
    parts = urlsplit(url)
    path = (parts.path or '/') + ('?' + parts.query if parts.query else '')
    path = quote(path, safe="/:?&=%+@!$'()*,;~[]")
    return Target(url, scheme, host, port, dict.fromkeys(map(str, ips)), path, policy)


def _dns_lookup(host, port, deadline=None, resolver=None):
    """有界 DNS 解析：最多 _DNS_WORKERS 并发、_DNS_MAX_PENDING 在途。

    线程池中的阻塞解析可能无法中途终止，但每个任务受有限并发约束，
    调用方等待到时立即抛出 timeout，不会为每次超时新建无限线程。
    """
    global _DNS_POOL
    with _DNS_LOCK:
        if _DNS_POOL is None:
            from concurrent.futures import ThreadPoolExecutor
            _DNS_POOL = ThreadPoolExecutor(max_workers=_DNS_WORKERS,
                                           thread_name_prefix='net-dns')
        if _DNS_PENDING[0] >= _DNS_MAX_PENDING:
            raise DownloadError('dns_failed', '域名解析繁忙')
        _DNS_PENDING[0] += 1
        pool = _DNS_POOL
    done = [False]

    def release(_future):
        with _DNS_LOCK:
            if not done[0]:
                done[0] = True
                _DNS_PENDING[0] = max(0, _DNS_PENDING[0] - 1)

    try:
        def lookup():
            _remaining(deadline)
            if resolver is not None:
                return resolver(host, port)
            return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        future = pool.submit(lookup)
    except Exception:
        release(None)
        raise DownloadError('dns_failed', '域名解析失败')
    future.add_done_callback(release)
    wait = None if deadline is None else max(0.0, float(deadline) - time.monotonic())
    try:
        return future.result(timeout=wait) if wait is not None else future.result()
    except (TimeoutError, DownloadError):
        raise DownloadError('timeout') from None
    except Exception:
        raise DownloadError('dns_failed', '域名解析失败')


def check_url(url, allow_hosts=(), allow_private=False, resolver=None):
    """校验 URL，返回 (ok, reason)。reason 为固定枚举。"""
    try:
        _resolve_target(url, {'origin': _trusted_origin(url, allow_hosts, 'page')}, resolver)
        return True, ''
    except DownloadError as error:
        return False, error.reason


def _guarded_create_connection(guard):
    """返回连接工厂：先校验/解析主机，再直接连到已校验 IP（防 DNS 重绑定）。"""
    def create(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
        host, port = address[0], address[1]
        pinned = guard(str(host or '').lower(), port)
        target = (pinned, port) if pinned else (host, port)
        return socket.create_connection(target, timeout, source_address)
    return create


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, *, guard=None, **kwargs):
        super().__init__(host, port, **kwargs)
        if guard is not None:
            self._create_connection = _guarded_create_connection(guard)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, *, guard=None, **kwargs):
        super().__init__(host, port, **kwargs)
        if guard is not None:
            self._create_connection = _guarded_create_connection(guard)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, guard):
        super().__init__()
        self._guard = guard

    def http_open(self, req):
        import functools
        return self.do_open(functools.partial(_PinnedHTTPConnection, guard=self._guard), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, guard, context=None):
        super().__init__(context=context)
        self._guard = guard

    def https_open(self, req):
        import functools
        return self.do_open(functools.partial(_PinnedHTTPSConnection, guard=self._guard), req,
                            context=self._context, check_hostname=self._check_hostname)


def _connection_guard(allow_hosts, allow_private, resolver=None):
    def guard(host, port=None):
        url = 'http://' + _host_header(host, port or 80, 'http')
        policy = {'origin': _trusted_origin(url, allow_hosts, 'page')}
        return _resolve_target(url, policy, resolver).addresses[0]
    return guard


def safe_url(url, allow_hosts=(), allow_private=False, resolver=None):
    """只允许公网 http/https（显式受信主机/私有网络例外）。"""
    ok, _reason = check_url(url, allow_hosts, allow_private, resolver=resolver)
    return ok


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """兼容旧导入的显式重定向处理器（不再被公共 download() 依赖）。

    只做每跳地址校验；真实下载主路径已改为显式逐跳循环，不读取中间响应正文。
    """

    def __init__(self, check, max_redirects=MAX_REDIRECTS, deadline=None):
        super().__init__()
        self._check = check
        self._deadline = deadline
        self.max_repeats = 2
        limit = MAX_REDIRECTS if max_redirects is None else int(max_redirects)
        self.max_redirections = max(0, min(limit, 10))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self._deadline is not None and time.monotonic() >= self._deadline:
            try:
                fp.close()
            except Exception:
                pass
            raise DownloadError('timeout', '请求超时')
        try:
            allowed = bool(self._check(newurl))
        except Exception:
            allowed = False
        if not allowed:
            try:
                fp.close()
            except Exception:
                pass
            raise DownloadError('bad_redirect', '不允许的重定向地址')
        if self.max_redirections <= 0:
            raise DownloadError('bad_redirect', '不允许的重定向地址')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# ---------------------------------------------------------------- 响应读取
def _read_bounded(response, limit, deadline):
    """兼容旧调用的有界读取；deadline 为绝对单调时钟截止时间。"""
    chunks = bytearray()
    total = 0
    while True:
        left = _remaining(deadline)
        if hasattr(response, 'set_timeout'):
            response.set_timeout(left)
        elif getattr(response, 'sock', None) is not None:
            response.sock.settimeout(left)
        want = min(CHUNK, limit + 1 - total)
        reader = getattr(response, 'read1', None) if hasattr(response, 'read1') else None
        try:
            chunk = reader(want) if callable(reader) else response.read(want)
        except (TimeoutError, socket.timeout):
            raise DownloadError('timeout', '读取超时')
        if not chunk:
            _remaining(deadline)
            break
        total += len(chunk)
        if total > limit:
            raise DownloadError('too_large', '内容太大')
        chunks.extend(chunk)
        _remaining(deadline)
    return bytes(chunks)


# ---------------------------------------------------------------- 显式逐跳下载
def _clean_headers(headers):
    out = {}
    for key, value in dict(headers or {}).items():
        name = str(key or '').strip().lower()
        if name not in HEADER_ALLOWLIST:
            continue
        text = str(value or '')
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            continue
        out['-'.join(part.capitalize() for part in name.split('-'))] = text
    out['Accept-Encoding'] = 'identity'
    return out


def _host_header(host, port, scheme):
    if ':' in host and not host.startswith('['):
        host = '[%s]' % host
    if (scheme == 'http' and port != 80) or (scheme == 'https' and port != 443):
        return '%s:%d' % (host, port)
    return host


def _open_connection(target, deadline, ssl_context=None):
    """按本次已校验地址建立连接；HTTPS 用原始主机名做 SNI 和证书校验。"""
    addresses = target.addresses
    if not addresses:
        raise DownloadError('bad_url', '没有可用地址')
    last_error = None
    for address in addresses:
        left = _remaining(deadline)
        try:
            sock = socket.create_connection((address, target.port),
                                            timeout=left)
        except (TimeoutError, socket.timeout):
            raise DownloadError('timeout', '连接超时')
        except OSError:
            last_error = 'network'
            continue
        if target.scheme == 'https':
            try:
                left = _remaining(deadline)
                context = ssl_context or ssl.create_default_context()
                sock.settimeout(_remaining(deadline))
                sock = context.wrap_socket(sock, server_hostname=target.host,
                                           do_handshake_on_connect=True)
            except (TimeoutError, socket.timeout):
                try:
                    sock.close()
                except Exception:
                    pass
                raise DownloadError('timeout', 'TLS 握手超时')
            except DownloadError:
                sock.close()
                raise
            except ssl.SSLCertVerificationError:
                try:
                    sock.close()
                except Exception:
                    pass
                raise DownloadError('network', '证书校验失败')
            except Exception:
                try:
                    sock.close()
                except Exception:
                    pass
                raise DownloadError('network', 'TLS 握手失败')
        return sock
    raise DownloadError(last_error or 'network', '网络错误')


def _request_target(target, headers, deadline, *, body=None):
    """对单个已校验 Target 发起一次请求，返回 (status, headers, response, sock)。"""

    host_header = _host_header(target.host, target.port, target.scheme)
    method = 'GET' if body is None else 'POST'
    lines = ['%s %s HTTP/1.1' % (method, target.path), 'Host: %s' % host_header,
             'Connection: close']
    for key, value in headers.items():
        if key.lower() == 'host':
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in key + value):
            raise DownloadError('bad_url')
        lines.append('%s: %s' % (key, value))
    request_bytes = ('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1', 'replace')
    sock = _open_connection(target, deadline)
    try:
        left = _remaining(deadline)
        sock.settimeout(left)
        try:
            sock.sendall(request_bytes + (body or b""))
        except (TimeoutError, socket.timeout):
            raise DownloadError('timeout', '请求超时')
        except OSError:
            raise DownloadError('network', '网络错误')
        _remaining(deadline)
        response = _RawResponse(sock, deadline)
        status = response.read_head()
        return status, response.headers, response, sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


class _RawResponse(object):
    """带截止时间的原始 HTTP 响应解析：只读取首部，不读取正文。"""

    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.buffer = b''
        self.headers = {}

    def _recv(self, want=4096):
        self.sock.settimeout(_remaining(self.deadline))
        data = self.sock.recv(want)
        _remaining(self.deadline)
        return data

    def read_head(self):
        while b'\r\n\r\n' not in self.buffer:
            if len(self.buffer) >= CHUNK:
                raise DownloadError('network')
            data = self._recv(min(4096, CHUNK - len(self.buffer)))
            if not data:
                raise DownloadError('network')
            self.buffer += data
        head, _, self.buffer = self.buffer.partition(b'\r\n\r\n')
        lines = head.decode('latin-1').split('\r\n')
        status = re.match(r'HTTP/1\.[01] ([1-5][0-9]{2})(?: |$)', lines[0])
        if not status:
            raise DownloadError('network')
        for line in lines[1:]:
            key, sep, value = line.partition(':')
            key = key.lower()
            if not sep or not key or key != key.strip():
                raise DownloadError('network')
            if key in self.headers and key in ('content-length', 'transfer-encoding',
                                                'content-encoding', 'location'):
                raise DownloadError('network')
            self.headers[key] = value.strip(' \t')
        return int(status[1])

    def read_body(self, limit):
        if self.headers.get('content-encoding', 'identity').lower() != 'identity':
            raise DownloadError('bad_media')
        length = self.headers.get('content-length')
        if 'transfer-encoding' in self.headers:
            if length is not None or self.headers['transfer-encoding'].lower() != 'chunked':
                raise DownloadError('network')
            return self._read_chunked(limit)
        if length is not None:
            if not re.fullmatch('[0-9]{1,20}', length):
                raise DownloadError('network')
            length = int(length)
            if length > limit:
                raise DownloadError('too_large')
        data = bytearray(self.buffer[:length])
        while length is None or len(data) < length:
            left = (limit + 1 if length is None else length) - len(data)
            if left <= 0:
                raise DownloadError('too_large')
            part = self._recv(min(CHUNK, left))
            if not part:
                if length is not None:
                    raise DownloadError('network')
                break
            data.extend(part)
        return bytes(data)

    def _read_chunked(self, limit):
        raw = bytearray(self.buffer)
        data = bytearray()
        overhead = 0
        while True:
            while b'\r\n' not in raw:
                part = self._recv()
                if not part or len(raw) > 4096:
                    raise DownloadError('network')
                raw.extend(part)
            end = raw.index(b'\r\n')
            overhead += end + 4
            line = raw[:end].split(b';', 1)[0]
            if overhead > CHUNK or not re.fullmatch(rb'[0-9a-fA-F]{1,16}', line):
                raise DownloadError('network')
            size = int(line, 16)
            del raw[:end + 2]
            if len(data) + size > limit:
                raise DownloadError('too_large')
            while len(raw) < size + 2:
                part = self._recv(min(CHUNK, size + 2 - len(raw)))
                if not part:
                    raise DownloadError('network')
                raw.extend(part)
            if raw[size:size + 2] != b'\r\n':
                raise DownloadError('network')
            if not size:
                return bytes(data)
            data.extend(raw[:size])
            del raw[:size + 2]
            _remaining(self.deadline)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def download(url, max_bytes, timeout, allow_hosts=(), allow_private=False,
             headers=None, max_redirects=MAX_REDIRECTS, deadline=None, resolver=None,
             policy=None, purpose='download'):
    """安全下载 URL，返回 (data, final_url, content_type)。

    显式逐跳处理重定向：每跳重新校验来源后再建立下一跳连接，
    不读取中间响应正文；DNS、连接、TLS、响应头和正文共享同一截止时间。
    失败一律抛 DownloadError（reason 固定枚举）。
    """
    try:
        limit = int(max_bytes)
        seconds = min(300.0, float(timeout))
    except (TypeError, ValueError):
        raise DownloadError('bad_url', '下载参数不合法')
    if limit <= 0:
        raise DownloadError('too_large', '内容太大')
    if max_redirects is None:
        hops = MAX_REDIRECTS
    else:
        try:
            hops = max(0, min(10, int(max_redirects)))
        except (TypeError, ValueError):
            hops = MAX_REDIRECTS
    target_url = str(url or '')
    started = time.monotonic()
    end = started + seconds if deadline is None else min(float(deadline), started + seconds)
    hosts = (policy or {}).get('allow_hosts', allow_hosts)
    current_policy = {'origin': _trusted_origin(target_url, hosts, purpose)}
    safe_headers = _clean_headers(headers)
    visited = []
    target = _resolve_target(target_url, current_policy, resolver=resolver, deadline=end)
    while True:
        visited.append(target.url)
        _remaining(end)
        status = None
        response = None
        sock = None
        try:
            status, response_headers, response, sock = _request_target(
                target, safe_headers, end)
            _remaining(end)
            location = response_headers.get('location')
            if status in REDIRECT_CODES:
                if not location:
                    raise DownloadError('bad_redirect', '重定向缺少地址')
                if hops <= 0:
                    raise DownloadError('bad_redirect', '重定向次数过多')
                hops -= 1
                response.close()
                response = sock = None
                if '\\' in location or any(c.isspace() or ord(c) < 32 or ord(c) == 127
                                           for c in location):
                    raise DownloadError('bad_redirect')
                try:
                    next_url = urljoin(target.url, location)
                    if next_url in visited:
                        raise DownloadError('bad_redirect')
                    if _parse_url(next_url)[:3] != current_policy['origin']:
                        current_policy = {'origin': None}
                    target = _resolve_target(next_url, current_policy, resolver, end)
                except DownloadError as error:
                    if error.reason == 'timeout':
                        raise
                    raise DownloadError('bad_redirect') from None
                except ValueError:
                    raise DownloadError('bad_redirect') from None
                continue
            if 200 <= status < 300:
                content_type = str(response_headers.get('content-type') or '')
                data = response.read_body(limit)
                _remaining(end)
                return data, target.url, content_type
            raise DownloadError('http_%d' % status, '下载失败（HTTP %d）' % status)
        except DownloadError:
            raise
        except (TimeoutError, socket.timeout):
            raise DownloadError('timeout', '请求超时')
        except OSError:
            raise DownloadError('network', '网络错误')
        except Exception:
            raise DownloadError('failed', '下载失败')
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            elif sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass


def media_post(request, timeout):
    """仅供配置指定的 OneBot/视觉服务使用，不跟随重定向或转发凭证。"""
    deadline = time.monotonic() + media_timeout(timeout)
    url = request.full_url
    target = _resolve_target(url, {'origin': _parse_url(url)[:3]}, deadline=deadline)
    headers = dict(request.header_items())
    headers['Content-Length'] = str(len(request.data))
    headers['Accept-Encoding'] = 'identity'
    status, _, response, _ = _request_target(target, headers, deadline, body=request.data)
    try:
        if not 200 <= status < 300:
            raise urllib.error.HTTPError('', status, 'media', {}, None)
        data = response.read_body(16 * 1024 * 1024)
        _remaining(deadline)
        return data
    finally:
        response.close()


# ---------------------------------------------------------------- 图片统一入口
def decode_embedded_image(source, max_bytes):
    """严格解码内嵌 base64:// 图片：先检查编码长度，再严格解码，再检查实际字节。"""
    text = str(source or '')
    if not text.startswith('base64://'):
        raise DownloadError('bad_url', '不允许的地址')
    limit = int(max_bytes)
    if len(text) - 9 > 4 * ((limit + 2) // 3):
        raise DownloadError('too_large')
    encoded = text[9:]
    try:
        data = base64.b64decode(encoded, validate=True)
    except Exception:
        raise DownloadError('bad_media', '图片格式错误')
    if not data:
        raise DownloadError('bad_media', '图片格式错误')
    if len(data) > limit:
        raise DownloadError('too_large', '图片太大')
    return data


def sniff_image(data):
    """快速按文件签名识别图片类型，返回 (mime, ext) 或 (None, '')。"""
    if not isinstance(data, (bytes, bytearray)):
        return None, ''
    body = bytes(data[:16])
    if body.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png', 'png'
    if body.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg', 'jpg'
    if body.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif', 'gif'
    if len(body) >= 12 and body[:4] == b'RIFF' and body[8:12] == b'WEBP':
        return 'image/webp', 'webp'
    return None, ''


def validate_image(data, *, max_bytes=MAX_IMAGE_BYTES, max_pixels=None, content_type=None):
    """统一图片结构校验：按实际内容判定格式，Pillow 可用时校验完整性与像素数。

    返回 (mime, ext)；失败抛 DownloadError（too_large / bad_media）。
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise DownloadError('bad_media', '图片格式错误')
    if len(data) > int(max_bytes):
        raise DownloadError('too_large', '图片太大')
    mime, ext = sniff_image(data)
    if not mime:
        raise DownloadError('bad_media', '非支持的图片格式')
    try:
        from PIL import Image
    except ImportError:
        raise DownloadError('bad_media') from None
    max_pixels = min(MAX_PIXELS, max_pixels if max_pixels is not None else MAX_PIXELS)
    try:
        image = Image.open(io.BytesIO(bytes(data)))
        width, height = image.size
        if width <= 0 or height <= 0:
            raise DownloadError('bad_media', '图片格式错误')
        if max_pixels is not None and width * height > int(max_pixels):
            raise DownloadError('too_large', '图片像素过多')
        image.verify()
        image = Image.open(io.BytesIO(bytes(data)))
        image.load()
        width, height = image.size
        if max_pixels is not None and width * height > int(max_pixels):
            raise DownloadError('too_large', '图片像素过多')
        fmt = (image.format or '').lower()
        # 实际解码格式与签名不一致时以实际内容为准；只接受受支持格式。
        actual = {'png': ('image/png', 'png'), 'jpeg': ('image/jpeg', 'jpg'),
                  'gif': ('image/gif', 'gif'), 'webp': ('image/webp', 'webp')}.get(fmt)
        if actual is None:
            raise DownloadError('bad_media', '非支持的图片格式')
        return actual
    except DownloadError:
        raise
    except Exception:
        raise DownloadError('bad_media', '图片格式错误')


def download_image(source, *, max_bytes=MAX_IMAGE_BYTES, timeout=15,
                   deadline=None, policy=None, allow_hosts=(), allow_private=False,
                   max_redirects=MAX_REDIRECTS, resolver=None, headers=None,
                   max_pixels=None, purpose='image'):
    """统一图片下载入口，返回 (data, mime, ext)。

    · base64:// 内嵌图片走严格受限解码；
    · http/https 走公共 download()（含逐跳校验与共享截止时间）；
    · 本地路径、非法协议和其他来源直接拒绝；
    · 格式由实际内容判定，不依赖 URL 后缀或外部 Content-Type。
    """
    deadline = min(deadline if deadline is not None else float('inf'),
                   time.monotonic() + media_timeout(timeout))
    _remaining(deadline)
    max_bytes = min(max_bytes, MAX_IMAGE_BYTES)
    text = str(source or '')
    if not text:
        raise DownloadError('bad_url', '不允许的地址')
    if text.startswith('base64://'):
        data = decode_embedded_image(text, max_bytes)
    else:
        data, _final, _ctype = download(
            text.replace('&amp;', '&'), max_bytes=max_bytes, timeout=timeout,
            allow_hosts=allow_hosts, headers=headers, max_redirects=max_redirects,
            deadline=deadline, resolver=resolver, policy=policy,
            purpose='gateway' if purpose == 'gateway' else 'image')
    _remaining(deadline)
    mime, ext = validate_image(data, max_bytes=max_bytes, max_pixels=max_pixels)
    _remaining(deadline)
    return data, mime, ext
