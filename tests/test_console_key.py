# -*- coding: utf-8 -*-
"""控制台密钥认证自检：密钥文件、一次性链接、会话 cookie、过期与重放。"""
import json
import os
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext

FAILS = []
BASEURL = 'http://127.0.0.1:5714'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def call(path, data=None, headers=None):
    request = urllib.request.Request(BASEURL + path, data=data, headers=headers or {})
    try:
        with OPENER.open(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        body = error.read() if error.fp else b''
        return error.code, dict(error.headers or {}), body


def main():
    tmp = tempfile.mkdtemp()
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('app.log_file', 'app.log')
    cfg.set('console.port', 5714)
    cfg.set('console.auth', 'key')
    cfg.set('console.session_days', 30)
    cfg.set('console.link_ttl', 600)
    cfg.set('memory.backend', 'sqlite')
    cfg.set('memory.db', 'memory.db')
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda m, **k: 'hi')
    ctx.provide('sender', lambda p, t: True)
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory', 'console'})
    time.sleep(0.4)

    plugin = ctx.plugins['console']
    key_path = os.path.join(tmp, 'console.key')
    check('密钥文件已生成', os.path.isfile(key_path), key_path)
    mode = stat.S_IMODE(os.stat(key_path).st_mode)
    check('密钥文件权限 0600', mode == 0o600, oct(mode))
    check('密钥长度足够', len(open(key_path, encoding='utf-8').read().strip()) >= 32)

    status, headers, body = call('/')
    check('未登录被拦（302）', status == 302 and headers.get('Location') == '/login', status)

    status, headers, body = call('/login')
    check('登录页是密钥说明', status == 200 and '密钥'.encode() in body, status)
    check('登录页没有口令框', b'type="password"' not in body)

    status, headers, body = call('/login', data=b'password=x',
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    check('密钥模式拒绝口令登录（403）', status == 403, status)

    status, headers, body = call('/auth?t=bogus')
    check('伪造链接被拒（403）', status == 403, status)

    token = plugin.make_link_token(60)
    status, headers, body = call('/auth?t=' + token)
    cookie = headers.get('Set-Cookie') or ''
    check('有效链接换到会话 cookie', status == 302 and 'ciallo_key=' in cookie, (status, cookie))
    sid = cookie.split(';')[0]

    status, headers, body = call('/api/overview', headers={'Cookie': sid})
    check('带 cookie 可读接口', status == 200 and b'plugins' in body, status)

    status, headers, body = call('/auth?t=' + token)
    check('同一链接不能重复用（403）', status == 403, status)

    expired = plugin.make_link_token(-5)
    status, headers, body = call('/auth?t=' + expired)
    check('过期链接被拒（403）', status == 403, status)

    status, headers, body = call('/api/overview', headers={'Cookie': 'ciallo_key=1.deadbeef'})
    check('伪造 cookie 被拒（401）', status == 401, status)

    status, headers, body = call('/logout', headers={'Cookie': sid})
    cleared = headers.get('Set-Cookie') or ''
    check('登出清除 cookie', status == 302 and 'Max-Age=0' in cleared, (status, cleared))

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
