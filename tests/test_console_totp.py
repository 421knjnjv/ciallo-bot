# -*- coding: utf-8 -*-
"""控制台动态码（TOTP）自检：RFC 向量、密钥文件、登录、重放、口令+动态码、锁定。"""
import base64
import json
import os
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext

FAILS = []


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def call(base, path, data=None, headers=None):
    request = urllib.request.Request(base + path, data=data, headers=headers or {})
    try:
        with OPENER.open(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        body = error.read() if error.fp else b''
        return error.code, dict(error.headers or {}), body


def phase_totp():
    base = 'http://127.0.0.1:5715'
    tmp = tempfile.mkdtemp()
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('app.log_file', 'app.log')
    cfg.set('console.port', 5715)
    cfg.set('console.auth', 'totp')
    cfg.set('memory.backend', 'sqlite')
    cfg.set('memory.db', 'memory.db')
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda m, **k: 'hi')
    ctx.provide('sender', lambda p, t: True)
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory', 'console'})
    time.sleep(0.4)
    plugin = ctx.plugins['console']

    check('动态码按 RFC 6238 出码',
          plugin._hotp(base64.b32decode('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'), 1) == '287082',
          plugin._hotp(base64.b32decode('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'), 1))

    path = os.path.join(tmp, 'console.totp')
    check('密钥文件已生成', os.path.isfile(path), path)
    check('密钥文件权限 0600', stat.S_IMODE(os.stat(path).st_mode) == 0o600)
    check('密钥是 base32', len(open(path, encoding='utf-8').read().strip()) >= 32)
    check('otpauth 链接可用', plugin.totp_uri().startswith('otpauth://totp/'))

    status, headers, body = call(base, '/login')
    check('登录页是动态码', status == 200 and '动态码'.encode() in body, status)
    check('登录页有 code 输入', b'name="code"' in body)
    check('登录页没有口令框', b'type="password"' not in body)

    status, headers, body = call(base, '/login', data=b'code=000000',
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    check('错误动态码被拒（401）', status == 401, status)

    code = plugin.totp_at()
    form = urllib.parse.urlencode({'code': code}).encode()
    status, headers, body = call(base, '/login', data=form,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    cookie = headers.get('Set-Cookie') or ''
    check('正确动态码登录成功', status == 302 and 'ciallo_key=' in cookie, (status, cookie))
    sid = cookie.split(';')[0]

    status, headers, body = call(base, '/api/overview', headers={'Cookie': sid})
    check('带会话可读接口', status == 200 and b'plugins' in body, status)

    status, headers, body = call(base, '/login', data=form,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    check('同一个码不能重放（401）', status == 401, status)

    # 连续错误到锁定
    codes = []
    for _ in range(6):
        status, headers, body = call(base, '/login', data=b'code=111111',
                                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
        codes.append(status)
    check('连续失败会锁定（429）', 429 in codes, codes)

    loader.unload_all(ctx)
    time.sleep(0.3)


def phase_combo():
    base = 'http://127.0.0.1:5716'
    tmp = tempfile.mkdtemp()
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('app.log_file', 'app.log')
    cfg.set('console.port', 5716)
    cfg.set('console.auth', 'password+totp')
    cfg.set('console.password', 'combo-pass')
    cfg.set('memory.backend', 'sqlite')
    cfg.set('memory.db', 'memory.db')
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda m, **k: 'hi')
    ctx.provide('sender', lambda p, t: True)
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory', 'console'})
    time.sleep(0.4)
    plugin = ctx.plugins['console']

    status, headers, body = call(base, '/login')
    check('口令+动态码页有两个输入', b'type="password"' in body and b'name="code"' in body, status)

    code = plugin.totp_at()
    bad = urllib.parse.urlencode({'password': 'bad', 'code': code}).encode()
    status, headers, body = call(base, '/login', data=bad,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    check('口令错时不放行（401）', status == 401, status)

    good = urllib.parse.urlencode({'password': 'combo-pass', 'code': code}).encode()
    status, headers, body = call(base, '/login', data=good,
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    check('口令+动态码都对才放行', status == 302 and 'ciallo_key=' in (headers.get('Set-Cookie') or ''),
          (status, headers.get('Set-Cookie')))

    loader.unload_all(ctx)


def main():
    phase_totp()
    phase_combo()
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
