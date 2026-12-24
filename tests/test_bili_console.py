import io
import json
import tempfile
import unittest
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.config import Config
from core.context import AppContext
from plugins.console import ConsolePlugin
from plugins.groupctl import GroupControlPlugin

GID = '2000000001'


class Wire:
    """把真实 HTTP handler 接到内存字节流。"""
    def __init__(self, request):
        self.request = request
        self.output = bytearray()

    def makefile(self, *args):
        return io.BytesIO(self.request)

    def settimeout(self, timeout):
        pass

    def sendall(self, body):
        self.output.extend(body)


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.cfg = Config(tmp.name+'/config.json', {})
        self.cfg.set('app.data_dir', tmp.name)
        self.cfg.set('console.password', 'local')
        self.cfg.set('bili.default_groups', [GID])
        self.ctx = AppContext(self.cfg)
        self.addCleanup(self.ctx.tasks.close)
        self.ctx.provide('persona', SimpleNamespace(active_groups=lambda: [int(GID)]))
        self.ctl = GroupControlPlugin(self.ctx)
        self.ctl.setup()
        self.addCleanup(self.ctl.teardown)
        self.console = ConsolePlugin(self.ctx)
        with patch('plugins.console.server.ThreadingHTTPServer') as server:
            self.console.setup()
            self.handler = server.call_args.args[1]
        self.addCleanup(self.console.teardown)

    def request(self, gid='', body=None, auth=True, origin=''):
        raw = b'' if body is None else json.dumps(body).encode()
        method = 'POST' if raw else 'GET'
        path = '/api/groups' + ('/'+gid if gid else '')
        headers = ['Host: local', 'Content-Type: application/json', 'Connection: close',
                   'Content-Length: '+str(len(raw))]
        if auth:
            headers.append('Cookie: ciallo_sid='+self.console.cookie_value())
        if origin:
            headers.append('Origin: '+origin)
        wire = Wire(('\r\n'.join([f'{method} {path} HTTP/1.1', *headers, '', ''])).encode()+raw)
        self.handler(wire, ('127.0.0.1', 3333), Mock())
        response = HTTPResponse(Wire(wire.output))
        response.begin()
        return response.status, json.loads(response.read())

    def test_get_post_and_audit(self):
        self.ctl.set(GID, 'mention', 'high')
        self.assertTrue(self.request()[1]['groups'][0]['bili_enabled'])
        status, result = self.request(GID, {'bili_enabled': False})
        self.assertEqual(status, 200)
        self.assertEqual(result['group'], dict(gid=GID, mode='mention', frequency='high', bili_enabled=False))
        self.assertFalse(json.loads((self.dir/'control-audit.jsonl').read_text())['values']['bili_enabled'])
        self.ctl.setup()
        self.assertFalse(self.ctl.bili_enabled(GID))
        self.ctl.set(GID, 'normal')
        self.assertFalse(self.ctl.bili_enabled(GID))

    def test_inactive(self):
        self.ctl.set('33', 'off', 'low')
        self.assertFalse(self.ctl.bili_enabled('33'))
        with patch.object(self.console, '_enable_group') as enable:
            status, data = self.request('33', {'bili_enabled': True})
            self.assertEqual(status, 200)
            self.assertFalse(data['active'])
            self.assertEqual(data['group']['mode'], 'off')
            enable.assert_not_called()

    def test_auth_and_validation(self):
        self.assertEqual(self.request(auth=False)[0], 401)
        body = {'bili_enabled': True}
        self.assertEqual(self.request(GID, body, False)[0], 401)
        self.assertEqual(self.request(GID, body, origin='https://other')[0], 403)
        self.assertEqual(self.request('123', body)[0], 400)
        for bad in (None, 'false', 1, [], {}):
            self.assertEqual(self.request(GID, {'bili_enabled': bad})[0], 400)
        self.assertFalse((self.dir/'control-audit.jsonl').exists())

    def test_rollback(self):
        with patch.object(self.ctl, '_save', side_effect=OSError()):
            self.assertEqual(self.request(GID, {'bili_enabled': False})[0], 400)
        self.assertTrue(self.ctl.bili_enabled(GID))
        self.assertFalse((self.dir/'control-audit.jsonl').exists())

    def test_defaults_and_damage(self):
        self.cfg.set('bili.default_groups', ['22'])
        self.ctl.setup()
        self.assertTrue(self.ctl.bili_enabled(22))
        self.assertFalse(self.ctl.bili_enabled(GID))
        self.ctl.state['groups']['22'] = {'bili_enabled': 1}
        self.assertFalse(self.ctl.bili_enabled(22))
        Path(self.ctl.file).write_text('{')
        self.ctl.setup()
        self.assertFalse(self.ctl.bili_enabled(22))

    def test_view(self):
        root = Path(__file__).resolve().parents[1]
        js = (root / 'plugins/console/assets/js/views.js').read_text(encoding='utf-8').split('function renderGroups')[1]
        for item in ['type="checkbox" data-bili', 'B站解析', 'bili.checked = enabled',
                     'bili_enabled: bili.checked', '未接管', '群聊已关闭', 'bili.disabled']:
            self.assertIn(item, js)


if __name__ == '__main__':
    unittest.main()
