# -*- coding: utf-8 -*-
"""控制台认证与审计（V10 F2-02）。

包含口令/密钥/动态码凭据加载、TOTP 出码校验、签名令牌、一次性链接、
会话 cookie、失败锁定与审计日志。HTTP 路由在 server.py。
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import threading
import time
from urllib.parse import quote

from core.redact import redact


class AuthMixin:
    # ---------------------------------------------------------------- 认证辅助
    # ---------------------------------------------------------------- 密钥认证
    def _load_key(self):
        """密钥文件是唯一凭据：存在就用，不存在就以 0600 生成一个。"""
        path = self.key_path
        if os.path.isfile(path):
            with open(path, encoding='utf-8') as handle:
                key = handle.read().strip()
            if len(key) < 32:
                raise RuntimeError('控制台密钥文件内容太短')
            return key
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        key = secrets.token_hex(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(key + '\n')
        self.logger.info('已生成控制台密钥文件（0600）')
        return key

    def _load_totp(self):
        """动态码密钥：base32，0600；没有就生成一个（与认证器共享）。"""
        path = self.totp_path
        if os.path.isfile(path):
            with open(path, encoding='utf-8') as handle:
                secret = handle.read().strip().replace(' ', '').upper()
            if len(secret) < 16:
                raise RuntimeError('控制台动态码密钥太短')
            return secret
        secret = base64.b32encode(secrets.token_bytes(20)).decode('ascii').rstrip('=')
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(secret + '\n')
        self.logger.info('已生成动态码密钥（0600），可使用 tools/console-totp.py 查看绑定信息')
        return secret

    @staticmethod
    def _hotp(raw_secret, counter, digits=6):
        digest = hmac.new(raw_secret, struct.pack('>Q', counter), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        value = struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF
        return str(value % (10 ** digits)).zfill(digits)

    def totp_at(self, counter=None, at=None):
        """RFC 6238：30 秒一步，SHA1，6 位。"""
        if not self.totp_secret:
            return ''
        if counter is None:
            counter = int((time.time() if at is None else at) // 30)
        padded = self.totp_secret + '=' * ((8 - len(self.totp_secret) % 8) % 8)
        raw = base64.b32decode(padded)
        return self._hotp(raw, int(counter))

    def verify_totp(self, code):
        """验证 6 位动态码：±1 步容错，同一个码只能用一次（加锁原子消费）。"""
        code = re.sub(r'\D', '', str(code or ''))
        if len(code) != 6 or not code.isascii():
            return False
        now = int(time.time() // 30)
        with self._totp_lock:
            for counter in (now - 1, now, now + 1):
                if hmac.compare_digest(self.totp_at(counter), code):
                    if counter <= self.totp_last_step:
                        return False
                    self.totp_last_step = counter
                    return True
        return False

    def totp_uri(self):
        app_name = 'ciallo-bot'
        try:
            app_name = self.cfg('app.name') or app_name
        except Exception:
            pass
        label = '%s:admin' % app_name
        return ('otpauth://totp/%s?secret=%s&issuer=%s&period=30&digits=6&algorithm=SHA1'
                % (quote(label), self.totp_secret, quote(app_name)))

    def sign(self, purpose, exp):
        message = ('%s:%d' % (purpose, int(exp))).encode('utf-8')
        return hmac.new(self.key.encode('utf-8'), message, hashlib.sha256).hexdigest()[:32]

    def make_token(self, purpose, ttl):
        exp = int(time.time()) + int(ttl)
        return '%d.%s' % (exp, self.sign(purpose, exp))

    def verify_token(self, token, purpose):
        if not self.key or not token or '.' not in token:
            return False
        exp_text, sig = token.split('.', 1)
        if not re.fullmatch(r'[1-9][0-9]{0,19}', exp_text) or not re.fullmatch(r'[0-9a-f]{32}', sig):
            return False
        exp = int(exp_text)
        if exp < time.time():
            return False
        return hmac.compare_digest(sig, self.sign(purpose, exp))

    def make_link_token(self, ttl=None):
        return self.make_token('link', self.link_ttl if ttl is None else ttl)

    def make_session_token(self):
        return self.make_token('session', self.session_days * 86400)

    def consume_link(self, token):
        """一次性链接：验签 + 未过期 + 没用过（加锁原子消费）。"""
        if not self.verify_token(token, 'link'):
            return False
        now = time.time()
        with self._link_lock:
            self.used_links = {key: exp for key, exp in self.used_links.items() if exp > now}
            if token in self.used_links:
                return False
            self.used_links[token] = int(token.split('.', 1)[0])
        return True

    def cookie_value(self):
        return hmac.new(self.password.encode('utf-8'), b'ciallo-console', hashlib.sha256).hexdigest()[:32]

    def blocked(self, ip):
        now = time.time()
        hits = [t for t in self.fails.get(ip, []) if now - t < 600]
        self.fails[ip] = hits
        return len(hits) >= 5

    def audit(self, ip, result):
        try:
            line = '%s\t%s\t%s\n' % (time.strftime('%F %T'), ip, redact(result)[:200])
            with open(self.audit_file, 'a', encoding='utf-8') as handle:
                handle.write(line)
            if result == 'fail':
                self.fails.setdefault(ip, []).append(time.time())
            for prefix, category in (('fail', 'auth'), ('csrf-reject', 'csrf'),
                                     ('link-fail', 'link')):
                if result == prefix or str(result).startswith(prefix + ' '):
                    self._diag_note_denial(category, result.split(' ', 1)[-1][:40])
                    break
        except Exception:
            pass
