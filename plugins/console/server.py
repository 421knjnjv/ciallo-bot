# -*- coding: utf-8 -*-
"""控制台 HTTP 服务与路由分发（V10 F2-02）。

包含 ThreadingHTTPServer 启动/停止、就绪状态、请求处理（认证入口、静态资源、
JSON API 路由）。鉴权、配置、资源、业务方法分别位于 auth/settings/resources/ops。
"""
import gzip
import hashlib
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from core.persona_card import PersonaError
from core.redact import redact_obj
from core.redact import redact
from . import resources
from .pages import AUTH_FAIL, KEY_LOGIN, LOGIN, TOTP_LOGIN, TOTP_PASSWORD_LOGIN


class ServerMixin:
    # ---------------------------------------------------------------- 服务启动
    def start(self):
        plugin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            server_version = 'ciallo-console/0.2'
            timeout = 30          # 空闲 keep-alive 最多挂 30 秒

            def log_message(self, *args):
                pass

            # ---------- 响应 ----------
            def _raw(self, code, body, ctype, headers=None, cache='no-store'):
                """统一出口：gzip、静态资源 ETag/304、坏连接静默关闭。

                隧道不稳时这两件事最有用：
                - 304 让 CSS/JS 不再每次重传（一次页面 ≈ 50 KB，省下来一大半）；
                - gzip 把 JSON 和前端资源压到 ~1/4，弱网下少传很多字节。
                """
                headers = list(headers or [])
                etag = ''
                if cache == 'asset' and body:
                    etag = '"%s"' % hashlib.sha1(body).hexdigest()[:16]
                    if self.headers.get('If-None-Match') == etag:
                        self.send_response(304)
                        self.send_header('ETag', etag)
                        self.send_header('Cache-Control', 'public, max-age=0, must-revalidate')
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        return
                    headers.append(('ETag', etag))
                    headers.append(('Cache-Control', 'public, max-age=0, must-revalidate'))
                else:
                    headers.append(('Cache-Control', 'no-store'))

                compressible = ctype.startswith(
                    ('text/', 'application/json', 'application/javascript', 'image/svg')
                )
                if body and compressible and len(body) >= 512:
                    if 'gzip' in (self.headers.get('Accept-Encoding') or '').lower():
                        packed = gzip.compress(body, 6)
                        if len(packed) < len(body):
                            body = packed
                            headers.append(('Content-Encoding', 'gzip'))
                            headers.append(('Vary', 'Accept-Encoding'))

                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header(
                    'Content-Security-Policy',
                    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                    "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
                )
                for key, value in headers:
                    self.send_header(key, value)
                if not plugin.keep_alive:
                    self.send_header('Connection', 'close')
                    self.close_connection = True
                self.end_headers()
                if self.command == 'HEAD':
                    return
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # 浏览器切走 / 隧道断了，别让一个失败请求影响后面的
                    self.close_connection = True

            def _json(self, data, code=200):
                body = json.dumps(data, ensure_ascii=False).encode('utf-8')
                self._raw(code, body, 'application/json; charset=utf-8')

            def _html(self, text, code=200, headers=None):
                self._raw(code, text.encode('utf-8'), 'text/html; charset=utf-8', headers)

            def _asset(self, rel):
                got = resources.read_asset(rel)
                if got is None:
                    return self._json({'error': 'not found'}, 404)
                body, ctype = got
                self._raw(200, body, ctype, cache='asset')

            # ---------- 认证 ----------
            def _cookie(self, name):
                cookie = self.headers.get('Cookie') or ''
                for part in cookie.split(';'):
                    if '=' in part:
                        key, value = part.strip().split('=', 1)
                        if key == name:
                            return value
                return ''

            def _session(self):
                value = self._cookie('ciallo_sid')
                return value if value == plugin.cookie_value() else ''

            def _authed(self):
                if plugin.closed:
                    return False
                if plugin.auth in ('key', 'totp', 'password+totp'):
                    return plugin.verify_token(self._cookie('ciallo_key'), 'session')
                return bool(plugin.password) and bool(self._session())

            def _same_origin(self):
                site = (self.headers.get('Sec-Fetch-Site') or '').strip().lower()
                if site == 'cross-site':
                    return False
                host = (self.headers.get('Host') or '').strip().lower()
                origin = (self.headers.get('Origin') or '').strip()
                if origin:
                    parsed = urlparse(origin)
                    if parsed.scheme not in ('http', 'https') or not host \
                            or parsed.netloc.lower() != host:
                        return False
                referer = (self.headers.get('Referer') or '').strip()
                if referer:
                    parsed = urlparse(referer)
                    if parsed.scheme not in ('http', 'https') or not host \
                            or parsed.netloc.lower() != host:
                        return False
                if not origin and not referer and site and site not in ('same-origin', 'none'):
                    return False
                return True

            def _login_page(self, error='', code=200):
                if plugin.closed:
                    return self._html(LOGIN.replace('<p class="err" id="e"></p>',
                                                    '<p class="err" id="e">控制台未配置口令，已关闭访问</p>'), 403)
                if plugin.auth == 'key':
                    return self._html(KEY_LOGIN)
                if plugin.auth == 'totp':
                    return self._html(TOTP_LOGIN.replace('{error}', error), code)
                if plugin.auth == 'password+totp':
                    return self._html(TOTP_PASSWORD_LOGIN.replace('{error}', error), code)
                return self._html(
                    LOGIN.replace('<p class="err" id="e"></p>',
                                  '<p class="err" id="e">%s</p>' % error), code)

            def _login_ok(self):
                if plugin.auth == 'key' or plugin.auth in ('totp', 'password+totp'):
                    cookie = 'ciallo_key=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d' % (
                        plugin.make_session_token(), plugin.session_days * 86400)
                else:
                    cookie = ('ciallo_sid=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d'
                              % (plugin.cookie_value(), plugin.session_days * 86400))
                return self._html('', 302, [('Location', '/'), ('Set-Cookie', cookie)])

            def _deny(self):
                if self.path.startswith('/api/'):
                    return self._json({'error': {'message': '需要登录'}}, 401)
                return self._raw(302, b'', 'text/plain', [('Location', '/login')])

            def _otp(self, rel):
                """PWA 动态码：公开访问，因为配对链接里才有密钥，页面本身没有秘密。"""
                got = resources.read_otp(rel)
                if got is None:
                    return self._json({'error': 'not found'}, 404)
                body, ctype, volatile = got
                cache = 'no-store' if volatile else 'asset'
                return self._raw(200, body, ctype, cache=cache)

            # ---------- 路由 ----------
            def do_GET(self):
                parsed = urlparse(self.path)
                path, query = parsed.path, parse_qs(parsed.query)
                plugin.audit(self.client_address[0], 'GET ' + path)
                if path == '/login':
                    return self._login_page()
                if path == '/auth' and plugin.auth == 'key':
                    token = (query.get('t') or [''])[0]
                    if not plugin.consume_link(token):
                        plugin.audit(self.client_address[0], 'link-fail')
                        return self._html(AUTH_FAIL, 403)
                    plugin.audit(self.client_address[0], 'link-ok')
                    cookie = ('ciallo_key=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d'
                              % (plugin.make_session_token(), plugin.session_days * 86400))
                    return self._raw(302, b'', 'text/plain',
                                     [('Location', '/'), ('Set-Cookie', cookie)])
                if path == '/logout':
                    return self._raw(302, b'', 'text/plain', [
                        ('Location', '/login'),
                        ('Set-Cookie', 'ciallo_key=; Path=/; Max-Age=0'),
                        ('Set-Cookie', 'ciallo_sid=; Path=/; Max-Age=0'),
                    ])
                if path == '/favicon.ico':
                    return self._raw(204, b'', 'image/x-icon')
                if path in ('/otp', '/otp/'):
                    return self._otp('index.html')
                if path.startswith('/otp/'):
                    return self._otp(path[len('/otp/'):])
                if not self._authed():
                    return self._deny()
                if path == '/':
                    return self._html(resources.read_index())
                if path.startswith('/assets/'):
                    return self._asset(path[len('/assets/'):])
                if path == '/api/persona':
                    service = plugin.ctx.get('persona_card')
                    return self._json(redact_obj(service.card.status()) if service else {'status': 'unloaded'})
                if path == '/api/overview':
                    return self._json(plugin.overview())
                if path == '/api/health':
                    return self._json(plugin.health())
                if path == '/api/diagnostics':
                    return self._json(plugin.diagnostics())
                if path == '/api/usage':
                    try:
                        days = int((query.get('days') or ['7'])[0] or 7)
                    except (TypeError, ValueError):
                        days = 7
                    return self._json(plugin.usage_summary(min(max(days, 1), 90)))
                if path.startswith('/api/plugins/'):
                    rest = path[len('/api/plugins/'):].strip('/').split('/')
                    if len(rest) == 2 and rest[1] == 'settings':
                        return self._json(plugin.settings_get(rest[0]))
                    if len(rest) == 2 and rest[1] == 'panel':
                        meta = plugin.panel_meta(rest[0])
                        if meta is None:
                            return self._json({'error': {'message': '插件没有配置面板'}}, 404)
                        return self._json(meta)
                    if len(rest) == 4 and rest[1] == 'panel' and rest[2] == 'asset':
                        got = plugin.panel_asset(rest[0], rest[3])
                        if got is None:
                            return self._json({'error': {'message': '面板资源不存在'}}, 404)
                        body, ctype = got
                        return self._raw(200, body, ctype)
                    return self._json({'error': {'message': 'not found'}}, 404)
                if path == '/api/memes':
                    return self._json(plugin.meme_list())
                if path == '/api/memes/asset':
                    rel = (query.get('path') or [''])[0]
                    got = plugin.meme_asset(rel)
                    if got is None:
                        return self._json({'error': {'message': '表情不存在'}}, 404)
                    body, ctype = got
                    return self._raw(200, body, ctype, cache='asset')
                if path == '/api/replies':
                    return self._json(plugin.replies_list(query))
                if path == '/api/replies/export':
                    body = plugin.replies_export()
                    return self._raw(200, body.encode('utf-8'),
                                     'application/x-ndjson; charset=utf-8',
                                     headers=[('Content-Disposition',
                                               'attachment; filename="reply-corrections.jsonl"')])
                if path == '/api/memory':
                    return self._json(plugin.memory())
                if path == '/api/logs':
                    try:
                        n = int((query.get('n') or ['200'])[0] or 200)
                    except (TypeError, ValueError):
                        n = 200
                    return self._json(plugin.logs(min(max(n, 20), 2000)))
                if path == '/api/safety':
                    return self._json(plugin.safety_list())
                if path == '/api/elevate':
                    return self._json(plugin.elevate_list())
                if path == '/api/jargon':
                    return self._json(plugin.jargon())
                if path == '/api/groups':
                    return self._json(plugin.group_list())
                if path == '/api/names':
                    return self._json(plugin.names_list())
                if path == '/api/diary/groups':
                    return self._json(plugin.diary_groups())
                if path == '/api/diary':
                    kind = (query.get('kind') or ['private'])[0]
                    group_id = (query.get('group_id') or [''])[0]
                    date = (query.get('date') or [''])[0]
                    return self._json(plugin.diary_view(kind, group_id, date))
                return self._json({'error': {'message': 'not found'}}, 404)

            def do_POST(self):
                path = urlparse(self.path).path
                if not self._same_origin():
                    plugin.audit(self.client_address[0], 'csrf-reject ' + path)
                    return self._json({'error': {'message': '跨站请求被拒绝'}}, 403)
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except (TypeError, ValueError):
                    return self._json({'error': {'message': '请求长度不合法'}}, 400)
                if length < 0:
                    return self._json({'error': {'message': '请求长度不合法'}}, 400)
                if length > plugin.max_body:
                    self.close_connection = True
                    return self._json({'error': {'message': '请求体过大'}}, 413)
                raw = self.rfile.read(length) if length else b''
                if path == '/login':
                    if plugin.closed:
                        return self._login_page('控制台未配置口令，已关闭访问', 403)
                    if plugin.auth == 'key':
                        return self._json({'error': {'message': '密钥模式不接受口令登录'}}, 403)
                    form = parse_qs(raw.decode('utf-8', 'replace'))
                    password = (form.get('password') or [''])[0]
                    code = (form.get('code') or [''])[0]
                    ip = self.client_address[0]
                    if plugin.blocked(ip):
                        return self._login_page('尝试太多次，10 分钟后再试', 429)
                    if plugin.auth in ('totp', 'password+totp'):
                        password_ok = True
                        if plugin.auth == 'password+totp':
                            password_ok = bool(plugin.password) and hmac.compare_digest(
                                password, plugin.password)
                        if password_ok and plugin.verify_totp(code):
                            plugin.audit(ip, 'ok')
                            return self._login_ok()
                        plugin.audit(ip, 'fail')
                        return self._login_page('动态码不对' if password_ok else '口令或动态码不对', 401)
                    if plugin.password and hmac.compare_digest(password, plugin.password):
                        plugin.audit(ip, 'ok')
                        return self._login_ok()
                    plugin.audit(ip, 'fail')
                    return self._login_page('口令不对', 401)
                if not self._authed():
                    return self._json({'error': {'message': '需要登录'}}, 401)
                ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                if raw and ctype != 'application/json':
                    return self._json({'error': {'message': '请求必须是 JSON'}}, 415)
                try:
                    body = json.loads(raw.decode('utf-8', 'replace') or '{}')
                except ValueError:
                    return self._json({'error': {'message': '请求 JSON 不合法'}}, 400)
                if not isinstance(body, dict):
                    return self._json({'error': {'message': '请求 JSON 必须是对象'}}, 400)
                if path.startswith('/api/persona/'):
                    operation = path.rsplit('/', 1)[-1]
                    if operation not in ('validate', 'preview', 'reload'):
                        return self._json({'error': '操作不存在'}, 404)
                    if body:
                        return self._json({'error': '此操作不接收参数'}, 400)
                    service = plugin.ctx.get('persona_card')
                    if service is None:
                        return self._json({'error': 'PERSONA_REQUIRED'}, 409)
                    try:
                        card = service.candidate(reload=operation == 'reload')
                    except PersonaError as error:
                        return self._json({'error': error.code}, 422)
                    result = card.status()
                    if operation == 'preview':
                        result['preview'] = {
                            'names': card.names, 'owner_title': card.owner_title,
                            'self_reference': card.fields.get('self_reference', ''),
                            'behavior': dict(card.fields.get('behavior', {})),
                            'has_description': bool(card.fields.get('description')),
                            'examples': len(card.fields.get('examples', ())),
                        }
                    return self._json(redact_obj(result))
                if path.startswith('/api/plugins/'):
                    rest = path[len('/api/plugins/'):].strip('/').split('/')
                    if len(rest) == 2 and rest[1] == 'settings':
                        if 'values' not in body:
                            return self._json({'ok': False, 'error': '缺少 values'}, 400)
                        values = body.get('values')
                        if not isinstance(values, dict):
                            return self._json({'ok': False, 'error': '配置必须是 JSON 对象'}, 400)
                        result = plugin.settings_save(rest[0], values,
                                                      expected_version=body.get('version'))
                        return self._json(result, int(result.get('http_status') or 200))
                    return self._json({'error': {'message': 'not found'}}, 404)
                if path.startswith('/api/groups/'):
                    gid = path[len('/api/groups/'):].strip('/')
                    result = plugin.group_change(gid, body, self.client_address[0])
                    return self._json(result, 200 if result.get('ok') else 400)
                if path.startswith('/api/names/'):
                    result = plugin.names_change(path[len('/api/names/'):].strip('/'), body)
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/jargon/set':
                    service = self.ctx.get('jargon')
                    if service is None:
                        return self._json({'ok': False, 'error': '词库插件未启用'}, 400)
                    result = service.update(body.get('index'), body.get('term'),
                                            body.get('meaning'), body.get('aliases'))
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/jargon/delete':
                    service = self.ctx.get('jargon')
                    if service is None:
                        return self._json({'ok': False, 'error': '词库插件未启用'}, 400)
                    result = service.delete_item(body.get('index'))
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/jargon/merge':
                    service = self.ctx.get('jargon')
                    if service is None:
                        return self._json({'ok': False, 'error': '词库插件未启用'}, 400)
                    result = service.merge_duplicates()
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/replies/revise':
                    result = plugin.replies_revise(body)
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/replies/public':
                    result = plugin.replies_public(body)
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/replies/bulk':
                    result = plugin.replies_bulk(body)
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/memes/add':
                    result = plugin.meme_add(body)
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/memes/delete':
                    result = plugin.meme_delete(body)
                    return self._json(result, 200 if result.get('ok') else 400)
                if path == '/api/memes/tags':
                    result = plugin.meme_tags(body)
                    return self._json(result, 200 if result.get('ok') else 400)
                if path.startswith('/api/safety/'):
                    return self._json(plugin.safety_change(path.rsplit('/', 1)[-1], body))
                if path == '/api/elevate/issue':
                    return self._json(plugin.elevate_issue(str(body.get('id') or '')))
                return self._json({'error': {'message': 'not found'}}, 404)

        try:
            self.server = ThreadingHTTPServer((self.host, self.port), Handler)
            self.server.daemon_threads = True
            if self.tls_cert and os.path.exists(self.tls_cert):
                import ssl
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(self.tls_cert, self.tls_key or None)
                self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
            self._server_thread = threading.Thread(
                target=self.server.serve_forever, name='console', daemon=True)
            self._server_thread.start()
            mode = {'key': '密钥链接', 'totp': '动态码', 'password+totp': '口令+动态码'}.get(
                self.auth, '需要口令' if self.password else '未设口令')
            self.listen_error = ''
            self.logger.info('控制台 v2: %s://%s:%s（%s）', 'https' if self.tls_cert else 'http',
                             self.host, self.port, mode)
        except Exception as error:
            self.server = None
            self._server_thread = None
            self.listen_error = '控制台监听启动失败（%s）' % type(error).__name__
            self.logger.error('控制台 v2 启动失败: %s', error)

    def listening(self):
        return bool(self.server is not None and self._server_thread is not None
                    and self._server_thread.is_alive())

    def readiness(self):
        reasons = []
        ready = True
        if not self.enabled:
            return {'ready': True, 'degraded': False, 'reasons': [], 'listening': False,
                    'enabled': False, 'closed': bool(getattr(self, 'closed', False))}
        if not self.listening():
            ready = False
            reasons.append(getattr(self, 'listen_error', '') or '控制台监听未就绪')
        elif getattr(self, 'closed', False):
            # 未配置凭据时服务虽在监听但访问被关闭：属于降级，不阻止基础聊天。
            reasons.append('控制台访问已关闭（未配置有效认证）')
        return {
            'ready': ready,
            'degraded': not ready or bool(getattr(self, 'closed', False)),
            'reasons': reasons,
            'listening': self.listening(),
            'enabled': True,
            'closed': bool(getattr(self, 'closed', False)),
        }

    def teardown(self):
        super().teardown()
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
        thread = getattr(self, '_server_thread', None)
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(timeout=2)
            except Exception:
                pass
        self._server_thread = None
        self.server = None
