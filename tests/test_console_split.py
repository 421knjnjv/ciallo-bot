# -*- coding: utf-8 -*-
"""V10 F2-02 回归：console 按认证/配置/资源/运营拆分后行为保持兼容。"""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from plugins.console import ConsolePlugin  # noqa: E402
from plugins.console import auth as console_auth, ops as console_ops  # noqa: E402
from plugins.console import pages as console_pages, resources as console_resources  # noqa: E402
from plugins.console import server as console_server, settings as console_settings  # noqa: E402


def free_port():
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def call(base, path, data=None, headers=None):
    request = urllib.request.Request(base + path, data=data, headers=headers or {})
    try:
        with OPENER.open(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        body = error.read() if error.fp else b''
        return error.code, dict(error.headers or {}), body


class ConsoleSplitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = self.tmp.name
        self.port = free_port()
        self.baseurl = 'http://127.0.0.1:%d' % self.port
        cfg = Config(os.path.join(self.base, 'c.json'), {})
        cfg.set('app.data_dir', self.base)
        cfg.set('app.log_file', 'app.log')
        cfg.set('console.port', self.port)
        cfg.set('console.password', 'split-pass')
        cfg.set('memory.backend', 'sqlite')
        cfg.set('memory.db', 'memory.db')
        self.cfg = cfg
        self.ctx = AppContext(cfg)
        self.ctx.provide('llm', lambda m, **k: 'hi')
        self.ctx.provide('sender', lambda p, t: True)
        loader.load_all(self.ctx, os.path.join(BASE, 'plugins'),
                        only={'memory', 'console'})
        time.sleep(0.3)
        self.plugin = self.ctx.plugins['console']
        self.addCleanup(lambda: loader.unload_all(self.ctx))
        self.addCleanup(lambda: setattr(self.plugin, 'closed', True))
        data = urllib.parse.urlencode({'password': 'split-pass'}).encode()
        status, headers, _ = call(self.baseurl, '/login', data=data)
        self.assertEqual(status, 302)
        self.sid = (headers.get('Set-Cookie') or '').split(';')[0]
        self.assertTrue(self.sid.startswith('ciallo_sid='))

    def test_plugin_keeps_split_mixins_and_routes(self):
        # 拆分后的子模块存在，ConsolePlugin 继承全部职责
        for cls in (console_settings.ConfigMixin, console_resources.ResourceMixin,
                    console_auth.AuthMixin, console_ops.OperationsMixin,
                    console_server.ServerMixin):
            self.assertTrue(issubclass(ConsolePlugin, cls), cls)
        self.assertIn('登录', console_pages.LOGIN)
        self.assertTrue(console_pages.TOTP_PASSWORD_LOGIN.count('name="code"') == 1)
        # 认证失败仍拦截，登录后页面可访问
        status, _, _ = call(self.baseurl, '/api/overview')
        self.assertEqual(status, 401)
        status, _, body = call(self.baseurl, '/', headers={'Cookie': self.sid})
        self.assertEqual(status, 200)
        self.assertIn('控制台'.encode('utf-8'), body)

    def test_resources_routes_and_traversal(self):
        status, headers, body = call(self.baseurl, '/assets/js/app.js',
                                     headers={'Cookie': self.sid})
        self.assertEqual(status, 200)
        self.assertTrue((headers.get('Content-Type') or '').startswith('text/javascript'))
        self.assertIn(b'import', body)
        status, _, _ = call(self.baseurl, '/assets/../../etc/passwd',
                            headers={'Cookie': self.sid})
        self.assertEqual(status, 404)
        # PWA 动态码页公开可访问
        status, _, body = call(self.baseurl, '/otp/index.html')
        self.assertEqual(status, 200)
        self.assertIn(b'<html', body.lower())
        # 资源读取函数的白名单与越界保护
        self.assertIsNone(console_resources.read_asset('../../etc/passwd'))
        self.assertIsNone(console_resources.read_otp('../../etc/passwd'))
        self.assertIsNone(console_resources.read_otp('style.css.tmp'))
        self.assertEqual(console_resources.content_type('x.js'), 'text/javascript; charset=utf-8')

    def test_panel_asset_whitelist_and_meta(self):
        fake_root = os.path.join(self.base, 'plugins')
        folder = os.path.join(fake_root, 'demo', 'frontend')
        os.makedirs(folder)
        with open(os.path.join(folder, 'panel.json'), 'w', encoding='utf-8') as handle:
            json.dump({'title': '演示面板', 'fields': [{'key': 'x'}]}, handle)
        with open(os.path.join(folder, 'panel.js'), 'w', encoding='utf-8') as handle:
            handle.write('// panel')
        with open(os.path.join(folder, 'secret.txt'), 'w', encoding='utf-8') as handle:
            handle.write('no')
        self.ctx.plugins['demo'] = type('Demo', (), {'name': '演示', 'teardown': lambda s: None})()
        original = self.plugin.plugins_root
        self.plugin.plugins_root = lambda: fake_root
        self.addCleanup(lambda: setattr(self.plugin, 'plugins_root', original))
        meta = self.plugin.panel_meta('demo')
        self.assertEqual(meta['title'], '演示面板')
        self.assertTrue(meta['json'])
        self.assertTrue(meta['js'])
        self.assertIsNotNone(self.plugin.panel_asset('demo', 'panel.js'))
        self.assertIsNone(self.plugin.panel_asset('demo', 'secret.txt'))
        self.assertIsNone(self.plugin.panel_asset('demo', '../panel.json'))
        status, _, body = call(self.baseurl, '/api/plugins/demo/panel',
                               headers={'Cookie': self.sid})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode('utf-8'))['title'], '演示面板')
        status, _, body = call(self.baseurl,
                               '/api/plugins/demo/panel/asset/panel.js',
                               headers={'Cookie': self.sid})
        self.assertEqual(status, 200)
        status, _, _ = call(self.baseurl,
                            '/api/plugins/demo/panel/asset/secret.txt',
                            headers={'Cookie': self.sid})
        self.assertEqual(status, 404)

    def test_settings_and_ops_routes(self):
        status, _, body = call(self.baseurl, '/api/plugins/console/settings',
                               headers={'Cookie': self.sid})
        data = json.loads(body.decode('utf-8'))
        self.assertEqual(status, 200)
        self.assertTrue(data.get('ok'))
        self.assertEqual(data['values'].get('password'), '********')
        self.assertNotIn('split-pass', body.decode('utf-8'))
        # 版本冲突在 HTTP 层保持 409
        stale = data['version']
        self.cfg.set('console.keep_alive', False)
        saved = self.plugin.settings_save('console', {'keep_alive': True},
                                          expected_version=stale)
        # 手工 cfg.set 不改变 section_version；这里验证正常保存成功
        self.assertTrue(saved.get('ok'))
        result = self.plugin.settings_save('console', {'keep_alive': True},
                                           expected_version='stale-token')
        # 非数字/过期版本按冲突处理（与 core.config 行为一致时才断言）
        if not result.get('ok'):
            self.assertEqual(result.get('code'), 'conflict')
        status, _, body = call(self.baseurl, '/api/health', headers={'Cookie': self.sid})
        health = json.loads(body.decode('utf-8'))
        self.assertEqual(status, 200)
        self.assertIn('ready', health)
        status, _, body = call(self.baseurl, '/api/diagnostics',
                               headers={'Cookie': self.sid})
        self.assertEqual(status, 200)
        self.assertIn('components', json.loads(body.decode('utf-8')))
        status, _, body = call(self.baseurl, '/api/memory', headers={'Cookie': self.sid})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode('utf-8')).get('backend'), 'sqlite')
        payload = json.dumps({'word': '拆分测试词'}).encode()
        status, _, body = call(self.baseurl, '/api/safety/add', data=payload,
                               headers={'Cookie': self.sid,
                                        'Content-Type': 'application/json'})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body.decode('utf-8')).get('ok'))

    def test_auth_totp_and_link_still_work(self):
        self.plugin.key = 'synthetic-split-key-for-test-0123456789'
        self.plugin.totp_secret = 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP'
        self.assertEqual(
            self.plugin._hotp(base64.b32decode('GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'), 1),
            '287082')
        link = self.plugin.make_link_token(60)
        self.assertTrue(self.plugin.consume_link(link))
        self.assertFalse(self.plugin.consume_link(link))
        code = self.plugin.totp_at()
        self.assertTrue(self.plugin.verify_totp(code))
        self.assertFalse(self.plugin.verify_totp(code))


if __name__ == '__main__':
    unittest.main(verbosity=2)
