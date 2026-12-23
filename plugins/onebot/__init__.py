# -*- coding: utf-8 -*-
"""OneBot v11 通道插件：收消息（HTTP 上报）+ 发消息（HTTP API）。

只做通道该做的事：把上报转成 message 事件，把发送请求变成 API 调用。
不解析业务，不碰记忆。
"""
import json
import hmac
from collections import OrderedDict
import time
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core.plugin import Plugin
from core.credentials import credential
from core.media import segments as parse_segments, image_meta as media_image, forward_refs
from core import media_trace
from core.policy import outbound_check
from core import delivery, net


class OneBotClient:
    """最小 OneBot 客户端：同步调用 + 统一错误处理。"""

    def __init__(self, api, token='', timeout=15, *, require_token=False):
        self.api = api.rstrip('/')
        self.require_token = require_token
        self.token = token
        self.timeout = timeout

    def call(self, action, payload=None):
        body = json.dumps(payload or {}).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        if self.require_token and not self.token:
            raise RuntimeError('OneBot API 缺少认证令牌')
        request = urllib.request.Request('%s/%s' % (self.api, action), data=body, headers=headers)
        if net.media_timeout() is not None:
            raw = net.media_post(request, self.timeout)
            return json.loads(raw.decode('utf-8', 'replace') or '{}')
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError('OneBot response too large')
            return json.loads(raw.decode('utf-8', 'replace') or '{}')


class OneBotPlugin(Plugin):
    name = 'onebot'
    description = 'OneBot v11 收发明通道'
    version = '0.1'

    def setup(self):
        conf = self.cfg('onebot', {}) or {}
        self.self_id = conf.get('self_id')
        self.at_cache = {}
        self._seen = OrderedDict()
        self._seen_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self.stats = {'received': 0, 'duplicates': 0, 'rejected': 0,
                      'sent': 0, 'send_failed': 0}
        self.dedup_seconds = max(0, float(conf.get('dedup_seconds', 300)))
        self.receive_token = credential(conf, 'receive_token')
        self.max_body_bytes = max(1024, int(conf.get('max_body_bytes', 2 * 1024 * 1024)))
        self._bot_name = ''
        self.client = OneBotClient(conf.get('api') or 'http://127.0.0.1:3000', credential(conf, 'token'),
                                   require_token=self.ctx.get('persona_card') is not None
                                   and not conf.get('allow_unauthenticated_api', False))
        self.provide('onebot', self.client)
        self.provide('sender', self.send)
        self.server = None
        self._server_thread = None
        self.receive_enabled = bool(conf.get('receive', True))
        self.listen_host = conf.get('listen_host') or '127.0.0.1'
        self.listen_port = int(conf.get('listen_port') or 5701)
        self.listen_error = ''
        if self.receive_enabled and not self.receive_token and (
                self.ctx.get('persona_card') or self.listen_host not in ('127.0.0.1', '::1', 'localhost')):
            self.listen_error = 'OneBot 上报缺少认证令牌'
            self.logger.warning(self.listen_error)
        elif self.receive_enabled:
            self.start_server(self.listen_host, self.listen_port)

    # ---------- 收 ----------
    def start_server(self, host, port):
        plugin = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if plugin.receive_token and not hmac.compare_digest(
                        self.headers.get('Authorization', '').encode(),
                        ('Bearer ' + plugin.receive_token).encode()):
                    plugin._bump('rejected')
                    self.send_error(401)
                    return
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    plugin._bump('rejected')
                    self.send_error(400)
                    return
                if length < 0 or length > plugin.max_body_bytes:
                    plugin._bump('rejected')
                    self.send_error(413)
                    return
                self.connection.settimeout(15)
                raw = self.rfile.read(length) if length else b''
                try:
                    event = json.loads(raw.decode('utf-8', 'replace') or '{}')
                except Exception:
                    plugin._bump('rejected')
                    self.send_error(400)
                    return
                if not isinstance(event, dict):
                    plugin._bump('rejected')
                    self.send_error(400)
                    return
                reply = plugin.on_event(event)
                body = json.dumps(reply or {}, ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        try:
            self.server = ThreadingHTTPServer((host, port), Handler)
            self.server.daemon_threads = True
            self._server_thread = threading.Thread(
                target=self.server.serve_forever, name='onebot-http', daemon=True)
            self._server_thread.start()
            self.listen_error = ''
            self.logger.info('OneBot 上报监听 %s:%s', host, port)
        except Exception as error:
            self.server = None
            self._server_thread = None
            self.listen_error = '上报监听启动失败（%s）' % type(error).__name__
            self.logger.error('OneBot 监听失败 %s:%s -> %s', host, port, error)

    def listening(self):
        return bool(self.server is not None and self._server_thread is not None
                    and self._server_thread.is_alive())

    def readiness(self):
        reasons = []
        ready = True
        if self.receive_enabled and not self.listening():
            ready = False
            reasons.append(self.listen_error or '上报监听未就绪')
        return {
            'ready': ready,
            'degraded': not ready,
            'reasons': reasons,
            'listening': self.listening(),
            'enabled': self.receive_enabled,
        }

    def _bump(self, key, n=1):
        lock = getattr(self, '_stats_lock', None)
        stats = getattr(self, 'stats', None)
        if not isinstance(stats, dict):
            return
        if lock is not None:
            with lock:
                stats[key] = int(stats.get(key, 0)) + n
        else:
            stats[key] = int(stats.get(key, 0)) + n

    def diagnostics(self):
        stats = getattr(self, 'stats', None)
        view = dict(stats) if isinstance(stats, dict) else {}
        return {
            'listening': self.listening(),
            'receive_enabled': bool(getattr(self, 'receive_enabled', False)),
            'listen_error': getattr(self, 'listen_error', '') or '',
            'stats': view,
        }

    def at_name(self, gid, uid, self_id=None):
        """@ 后面写昵称而不是 QQ 号——号进上下文就会被模型念出来。"""
        uid = str(uid or '')
        if not uid:
            return '某人'
        if str(self_id or self.self_id) == uid:
            if not self._bot_name and not delivery.is_shadow(self.ctx):
                try:
                    self._bot_name = ((self.client.call('get_login_info').get('data') or {})
                                      .get('nickname') or '')
                except Exception:
                    self._bot_name = ''
            return self._bot_name or '我'
        key = (str(gid), uid)
        now = time.time()
        hit = self.at_cache.get(key)
        if hit and now - hit[0] < 600:
            return hit[1]
        names = self.ctx.get('names')
        if names is not None:
            try:
                alias = names.display(uid, gid)
            except Exception:
                alias = ''
            if alias:
                self.at_cache[key] = (now, alias)
                return alias
        name = ''
        if delivery.is_shadow(self.ctx):
            delivery.record_simulated(self.ctx, kind='gateway_read',
                                      action='get_group_member_info',
                                      payload={'group_id': gid, 'user_id': uid})
        else:
            try:
                data = self.client.call('get_group_member_info',
                                        {'group_id': int(gid), 'user_id': int(uid)}).get('data') or {}
                name = data.get('card') or data.get('nickname') or ''
            except Exception:
                pass
        name = (str(name or '群友')).strip()[:12] or '群友'
        self.at_cache[key] = (now, name)
        return name

    def on_event(self, event):
        if not isinstance(event, dict) or event.get('post_type') != 'message':
            return {'ok': True}
        self._bump('received')
        if event.get('message_type') not in ('group', 'private'):
            media_trace.trace('decision', event=media_trace.new_event_id(),
                              enter=False, reason='unsupported_type')
            return {'ok': True}
        sender_id = event.get('user_id') or (event.get('sender') or {}).get('user_id')
        bot_id = event.get('self_id') or self.self_id
        if bot_id and str(sender_id) == str(bot_id):
            media_trace.trace('decision', event=media_trace.new_event_id(),
                              enter=False, reason='self_message')
            return {'ok': True}
        mid = event.get('message_id')
        if self.dedup_seconds and mid is not None:
            key = (str(bot_id), event.get('message_type'), str(event.get('group_id') or sender_id), str(mid))
            with self._seen_lock:
                now = time.monotonic()
                while self._seen and (now - next(iter(self._seen.values())) >= self.dedup_seconds or len(self._seen) >= 8192):
                    self._seen.popitem(last=False)
                if key in self._seen:
                    media_trace.trace('decision', event=media_trace.new_event_id(),
                                      enter=False, reason='duplicate')
                    self._bump('duplicates')
                    return {'ok': True, 'duplicate': True}
                self._seen[key] = now
        event_id = media_trace.new_event_id()
        token = media_trace.bind(event_id=event_id)
        try:
            self._trace_received(event_id, event)
            payload = self.normalize(event, event_id=event_id)
            result = self.ctx.bus.emit('message', payload)
            return {'ok': True, 'handled': len(result)}
        finally:
            media_trace.reset(token)

    def _trace_received(self, event_id, event):
        segments = parse_segments(event.get('message'))
        types, images, forwards, quoted = [], 0, 0, False
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            kind = str(seg.get('type') or 'unknown')
            if kind and kind not in types:
                types.append(kind[:20])
            if kind in ('image', 'mface'):
                images += 1
            elif kind == 'forward':
                forwards += 1
            elif kind == 'reply':
                quoted = True
        media_trace.trace('received', event=event_id,
                          kind='group' if event.get('message_type') == 'group' else 'private',
                          types=types[:8], images=images, forwards=forwards, quoted=quoted)

    def normalize(self, event, event_id=None):
        """统一成内部消息结构，插件只认这个结构。"""
        message = event.get('message')
        segments = parse_segments(message)
        texts, images, image_meta = [], [], []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            kind = seg.get('type')
            data = seg.get('data') or {}
            if kind == 'text':
                texts.append(str(data.get('text') or ''))
            elif kind in ('image', 'mface'):
                meta = media_image(seg)
                if meta['url']:
                    images.append(meta['url'])
                    image_meta.append(meta)
            elif kind == 'forward':
                texts.append('[合并转发]')
            elif kind == 'at':
                texts.append('@' + self.at_name(event.get('group_id'), data.get('qq'), event.get('self_id')))
        direct_images = len(images)
        direct_forwards = len(forward_refs(message))
        reply_id = ''
        for seg in segments:
            if isinstance(seg, dict) and seg.get('type') == 'reply':
                reply_id = str((seg.get('data') or {}).get('id') or '')
                break
        reply_user = None
        forwards = forward_refs(message)
        quoted_images = 0
        quoted_ok = False
        if reply_id:
            quoted = self.quoted_message(reply_id)
            # Never import explicitly cross-conversation quoted media.
            if (quoted.get('group_id') is not None and str(quoted.get('group_id')) != str(event.get('group_id'))) or (quoted.get('message_type') and quoted.get('message_type') != event.get('message_type')):
                quoted = {}
            if event.get('message_type') == 'private' and quoted.get('user_id') is not None and str(quoted.get('user_id')) not in (str(event.get('user_id')), str(event.get('self_id') or self.self_id)):
                quoted = {}
            if event.get('message_type') == 'private' and quoted.get('target_id') is not None and str(quoted.get('target_id')) not in (str(event.get('user_id')), str(event.get('self_id') or self.self_id)):
                quoted = {}
            quoted_ok = bool(quoted)
            forwards.extend(forward_refs(quoted.get('message'), 'quoted'))
            reply_user = quoted.get('user_id') or (quoted.get('sender') or {}).get('user_id')
            for meta in self.quoted_images(reply_id, quoted):
                url = meta.get('url') or ''
                if url and url not in images:
                    images.append(url)
                    image_meta.append(meta)
                    quoted_images += 1
        sender = event.get('sender') or {}
        self_id = str(event.get('self_id') or self.self_id or '')
        at_me = False
        at_other = False
        mentions = []
        for seg in segments:
            if isinstance(seg, dict) and seg.get('type') == 'at':
                qq = str((seg.get('data') or {}).get('qq') or '')
                if qq not in ('', 'all', '0'):
                    mentions.append(qq)
                if qq == self_id and self_id:
                    at_me = True
                elif qq not in ('', 'all', '0'):
                    at_other = True
        if event_id:
            sources = []
            for meta in image_meta:
                source = str(meta.get('source') or 'direct')
                if source not in sources:
                    sources.append(source)
            for ref in forwards:
                source = str(ref.get('source') or 'direct')
                if source not in sources:
                    sources.append(source)
            media_trace.trace(
                'normalized', event=event_id,
                kind='group' if event.get('message_type') == 'group' else 'private',
                images=len(images), quoted_images=quoted_images,
                forwards=len(forwards), quoted_forwards=len(forwards) - direct_forwards,
                quoted=quoted_ok, sources=sources[:8],
                status='ok' if reply_id or images or forwards else 'empty')
        return {
            '_event_id': event_id or event.get('_event_id'),
            'kind': 'group' if event.get('message_type') == 'group' else 'private',
            'group_id': event.get('group_id'),
            'user_id': event.get('user_id') or sender.get('user_id'),
            'self_id': event.get('self_id') or self.self_id,
            'time': event.get('time'),
            'mentions': mentions,
            'message_id': event.get('message_id'),
            'text': ''.join(texts).strip(),
            'images': images,
            'image_meta': image_meta,
            'forwards': forwards,
            'reply_to': reply_id,
            'reply_message_id': reply_id,
            'reply_user_id': reply_user,
            'nickname': sender.get('card') or sender.get('nickname') or '',
            'at_me': at_me or bool(reply_user and str(reply_user) == self_id),
            'at_other': at_other,
            'raw': event,
        }

    def quoted_message(self, message_id):
        if not message_id:
            return {}
        if delivery.is_shadow(self.ctx):
            delivery.record_simulated(self.ctx, kind='gateway_read', action='get_msg',
                                      payload={'message_id': message_id})
            return {}
        try:
            data = self.client.call('get_msg', {'message_id': int(message_id)})
            if not isinstance(data, dict) or data.get('retcode', 0) != 0 or data.get('status') == 'failed':
                return {}
            return data['data'] if isinstance(data.get('data'), dict) else {}
        except Exception as error:
            media_trace.trace('normalized', status='error', reason='quoted_fetch_failed')
            self.logger.debug('取被回复消息失败（%s）', type(error).__name__)
            return {}

    def quoted_images(self, message_id, payload=None):
        """回复某条消息时，把被回复消息里的图片也带进 payload。"""
        if payload is None:
            payload = self.quoted_message(message_id)
        out = []
        for seg in parse_segments(payload.get('message')):
            if seg.get('type') in ('image', 'mface'):
                meta = media_image(seg, 'quoted')
                if meta['url']:
                    out.append(meta)
        return out

    # ---------- 发 ----------
    def send(self, message, text=None, kind=None):
        """send(payload, '文字') 或 send('文字', kind='private', target=...)。

        兼容两种调用：框架里插件通常拿 payload 再补文字。
        """
        if isinstance(message, dict):
            payload = message
            body = text if text is not None else ''
            kind = kind or payload.get('kind')
            target = payload.get('group_id') if kind == 'group' else payload.get('user_id')
        else:
            body = message
            target = text
        if delivery.is_silence_marker(body):
            return delivery.make('rejected', reason='silent')
        if isinstance(message, dict):
            check_payload = message
        elif kind == 'group':
            check_payload = {'kind': 'group', 'group_id': target}
        else:
            check_payload = {'kind': 'private', 'user_id': target}
        ok, hits = outbound_check(self.ctx, check_payload, body)
        if not ok:
            self.logger.warning('出站内容命中安全策略，未发送: %s', hits)
            self._bump('send_failed')
            return delivery.make('rejected', status='failed', retcode=403,
                                 wording='blocked by safety', reason='safety_blocked')
        if delivery.is_shadow(self.ctx):
            action = 'send_group_msg' if kind == 'group' else 'send_private_msg'
            delivery.record_simulated(self.ctx, kind='send', action=action,
                                      payload=check_payload, text=body)
            return delivery.make('simulated', reason='shadow', action=action)
        action = 'send_group_msg' if kind == 'group' else 'send_private_msg'
        segments = []
        quote_id = ''
        if kind == 'group' and isinstance(message, dict):
            quote_id = str(message.get('_quote_message_id') or '').strip()
        if quote_id:
            # 交错群聊：用 QQ 原生引用回复明确指向被回复的消息，减少受话人歧义。
            segments.append({'type': 'reply', 'data': {'id': quote_id}})
        segments.append({'type': 'text', 'data': {'text': body}})
        api_payload = ({'group_id': target, 'message': segments}
                       if kind == 'group' else
                       {'user_id': target, 'message': segments})
        try:
            raw = self.client.call(action, api_payload)
        except Exception as error:
            # 超时/断连/空或坏回包 -> unknown（可能已送达，不自动重发）
            result = delivery.classify_exception(error)
            result['action'] = action
            self._bump('send_failed')
            return result
        result = delivery.classify_gateway(raw)
        result['action'] = action
        if isinstance(raw, dict) and 'data' in raw:
            result['data'] = raw.get('data')
        if result.get('delivery') == 'confirmed':
            self._bump('sent')
        else:
            self._bump('send_failed')
        return result

    # ---------- 生命周期 ----------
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


def plugin_self(event):
    return event.get('self_id')


PLUGIN = OneBotPlugin
