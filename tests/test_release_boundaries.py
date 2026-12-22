"""Defensive regressions for local persona, credential and console inputs."""
import json
import os
from http.client import HTTPConnection
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from urllib.parse import urlencode
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.config import Config
from core.context import AppContext
from core.credentials import CredentialError, credential
from core.persona_card import PersonaError, load
from core.persona_card.formats import PNG_SIGNATURE, png_json
from plugins.console import ConsolePlugin
from plugins.console.auth import AuthMixin
from plugins.memory import MemoryPlugin


class ReleaseBoundaryTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)

    def test_legacy_card_and_reload_stay_on_selected_path(self):
        data = self.root / 'data'
        data.mkdir()
        fields = {'id': 'harbor', 'schema_version': '1.0', 'name': '调度员',
                  'description': '通报天气。'}
        outside = self.root / 'outside.json'
        outside.write_text(json.dumps(fields), encoding='utf-8')
        config = Config(self.root / 'config.json')
        config.set('app.data_dir', str(data))
        config.set('persona.file', '../outside.json')
        with self.assertRaisesRegex(PersonaError, 'PERSONA_PATH_INVALID'):
            load(config)
        selected = data / 'card.json'
        selected.write_bytes(outside.read_bytes())
        config.set('persona.file', selected.name)
        service = load(config)
        selected.unlink()
        selected.symlink_to(outside)
        with self.assertRaisesRegex(PersonaError, 'PERSONA_PATH_INVALID'):
            service.candidate(reload=True)
        self.assertEqual(service.card.name, '调度员')
        with self.assertRaisesRegex(PersonaError, 'PERSONA_PATH_INVALID'):
            load(config)

    def test_memory_migration_uses_selected_persona_sources(self):
        config = Config(self.root / 'config.json')
        config.set('app.data_dir', str(self.root))
        config.set('persona.card', 'card.json')
        config.set('memory.backend', 'sqlite')
        config.set('memory.file', 'selected-window.json')
        config.set('chatlog.dir', 'selected-logs')
        card = {'id': 'harbor', 'schema_version': '1.0', 'name': '调度员', 'description': '通报天气。'}
        (self.root / 'card.json').write_text(json.dumps(card), encoding='utf-8')
        first = self.root / 'state' / 'harbor'
        second = self.root / 'state' / 'orchard'
        for folder, message in [(first, '本人格窗口'), (second, '其他人格窗口')]:
            logs = folder / 'selected-logs'
            logs.mkdir(parents=True)
            window = {'private': {'10001': [{'ts': 1, 'content': message}]}}
            (folder / 'selected-window.json').write_text(json.dumps(window), encoding='utf-8')
            row = {'kind': 'private', 'key': '10001', 'ts': 2, 'text': message + '日志'}
            (logs / 'chat-fixture.jsonl').write_text(json.dumps(row), encoding='utf-8')
        ctx = AppContext(config)
        self.addCleanup(ctx.tasks.close)
        ctx.provide('persona_card', load(config))
        plugin = MemoryPlugin(ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        history = plugin.service.history('private', 10001)
        self.assertEqual([item['content'] for item in history], ['本人格窗口', '本人格窗口日志'])

    def test_png_header_and_limits(self):
        def chunk(kind, body):
            return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))

        for width, height, depth, code in [
            (1, 1, 4, 'PNG_INVALID'),
            (0, 1, 8, 'PNG_INVALID'),
            (5000, 5000, 8, 'TOO_LARGE'),
        ]:
            with self.subTest(code=code, width=width):
                header = struct.pack('>IIBBBBB', width, height, depth, 2, 0, 0, 0)
                with self.assertRaisesRegex(PersonaError, 'PERSONA_' + code):
                    png_json(PNG_SIGNATURE + chunk(b'IHDR', header))

    def test_credential_priority_and_file_validation(self):
        path = self.root / 'fixture.txt'
        path.write_text('file-fixture\n', encoding='utf-8')
        config = {'key_env': 'CIALLO_BOUNDARY_TEST_KEY', 'key_file': str(path), 'key': 'legacy-fixture'}
        with patch.dict(os.environ, {'CIALLO_BOUNDARY_TEST_KEY': 'env-fixture'}):
            self.assertEqual(credential(config, 'key'), 'env-fixture')
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(CredentialError):
                credential(config, 'key')
        del config['key_env']
        self.assertEqual(credential(config, 'key'), 'file-fixture')
        path.write_text(' ' * 70000 + 'fixture', encoding='utf-8')
        with self.assertRaises(CredentialError):
            credential(config, 'key')
        path.unlink()
        os.mkfifo(path)
        with self.assertRaises(CredentialError):
            credential(config, 'key')

    def test_console_unicode_password_and_cross_origin_reload(self):
        config = Config(self.root / 'config.json')
        config.set('app.data_dir', str(self.root))
        config.set('console', {'password': '模拟口令', 'enabled': False})
        ctx = AppContext(config)
        self.addCleanup(ctx.tasks.close)
        console = ConsolePlugin(ctx)
        console.setup()
        console.port = 0
        console.start()
        self.addCleanup(console.teardown)
        port = console.server.server_address[1]
        conn = HTTPConnection('127.0.0.1', port, timeout=5)
        self.addCleanup(conn.close)
        conn.request('POST', '/login', urlencode({'password': '模拟口令'}),
                     {'Content-Type': 'application/x-www-form-urlencoded'})
        response = conn.getresponse()
        self.assertEqual(response.status, 302)
        cookie = response.getheader('Set-Cookie').split(';', 1)[0]
        response.read()
        conn.request('POST', '/api/persona/reload', '{}', {
            'Cookie': cookie, 'Content-Type': 'application/json',
            'Origin': 'https://example.invalid',
        })
        response = conn.getresponse()
        self.assertEqual(response.status, 403)
        response.read()

    def test_console_rejects_invalid_auth_input(self):
        auth = AuthMixin()
        auth.key = 'fixture'
        self.assertFalse(auth.verify_token('1.无效', 'session'))
        self.assertFalse(auth.verify_totp('１２３４５６'))


if __name__ == '__main__':
    unittest.main()
