"""HTTP access control and same-file persona operations."""
import json
import os
from http.cookiejar import CookieJar
from pathlib import Path
import socket
import sys
import tempfile
import unittest
import urllib.request
import urllib.error
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config import Config
from core.context import AppContext
from core.persona_card import load
from plugins.console import ConsolePlugin


class ConsolePersonaTests(unittest.TestCase):
    def test_auth_preview_validate_and_reload(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        root = Path(workspace.name)
        card = root / 'fixture.json'

        def write(name):
            card.write_text(json.dumps({'schema_version': '1.0', 'id': 'harbor', 'name': name,
                                        'description': '仅此夹具可见的模拟正文'}), encoding='utf-8')
        write('调度员')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        config = Config(root / 'config.json')
        config.set('app.data_dir', str(root))
        config.set('persona.card', card.name)
        config.set('console', {'port': port, 'password_env': 'CIALLO_TEST_CONSOLE_PASSWORD'})
        ctx = AppContext(config)
        self.addCleanup(ctx.tasks.close)
        ctx.provide('persona_card', load(config))
        console = ConsolePlugin(ctx)
        with patch.dict(os.environ, CIALLO_TEST_CONSOLE_PASSWORD='demo-console-pass'):
            console.setup()
        self.addCleanup(console.teardown)

        cookies = CookieJar()
        browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))

        def request(path, data=None, headers=None):
            req = urllib.request.Request(f'http://127.0.0.1:{port}' + path, data=data,
                                         headers=headers or {})
            try:
                return browser.open(req, timeout=5)
            except urllib.error.HTTPError as error:
                return error

        for path in ('/api/persona', '/api/persona/preview', '/api/persona/validate', '/api/persona/reload'):
            with request(path, None if path == '/api/persona' else b'{}') as response:
                self.assertEqual(response.code, 401)
        with request('/login', b'password=demo-console-pass',
                     {'Content-Type': 'application/x-www-form-urlencoded'}) as response:
            self.assertEqual(response.code, 200)
        self.assertTrue(any(cookie.name == 'ciallo_sid' for cookie in cookies))
        headers = {'Content-Type': 'application/json'}
        with request('/api/persona', headers=headers) as response:
            self.assertEqual(json.load(response)['name'], '调度员')
        write('值班员')
        for operation in ('preview', 'validate', 'reload'):
            with request('/api/persona/' + operation, b'{}', headers) as response:
                raw = response.read().decode()
                self.assertEqual(response.code, 200)
                self.assertNotIn('仅此夹具可见', raw)
                self.assertNotIn(str(root), raw)
                self.assertEqual(json.loads(raw)['name'], '值班员')
            self.assertEqual(ctx.get('persona_card').card.name,
                             '值班员' if operation == 'reload' else '调度员')
        card.write_text('{', encoding='utf-8')
        with request('/api/persona/reload', b'{}', headers) as response:
            self.assertEqual(response.code, 422)
        self.assertEqual(ctx.get('persona_card').card.name, '值班员')


if __name__ == '__main__':
    unittest.main()
