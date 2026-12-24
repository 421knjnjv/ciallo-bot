import importlib.util
import io
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from plugins.bili import credentials
from plugins.bili.inspector import AuthError, BiliError, BiliInspector, API

BASE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('login', BASE / 'tools' / 'bili-login.py')
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
SECRET = 'FAKE_BILI_SESSION_123'


class CredentialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'credentials.json'

    def test_files(self):
        self.assertFalse(credentials.load(self.path))
        credentials.save(self.path, {'SESSDATA': SECRET})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(credentials.load(self.path)['SESSDATA'], SECRET)
        link = self.path.with_name('link')
        link.symlink_to(self.path)
        with self.assertRaises(ValueError):
            credentials.load(link)
        with patch('os.geteuid', return_value=os.geteuid()+1):
            with self.assertRaises(ValueError):
                credentials.load(self.path)
        for content in [SECRET+'{', 'x'*16385, '{}', '{"SESSDATA":"a;b"}',
                        '{"SESSDATA":"fake","expires":1}']:
            self.path.write_text(content)
            with self.assertRaises(ValueError) as err:
                credentials.load(self.path)
            self.assertNotIn(SECRET, str(err.exception))

    def test_permissions(self):
        credentials.save(self.path, {'SESSDATA': SECRET})
        info = self.path.stat()
        fields = list(info)
        fields[0] |= 0o044
        with patch('os.fstat', return_value=os.stat_result(fields)):
            with self.assertRaises(ValueError):
                credentials.load(self.path)

    async def test_auth_and_logs(self):
        def fake(req):
            return httpx.Response(401, headers={'Set-Cookie': 'SESSDATA='+SECRET}, text=SECRET)
        inspector = BiliInspector({'SESSDATA': SECRET}, httpx.MockTransport(fake))
        self.addAsyncCleanup(inspector.close)
        with self.assertLogs(level=logging.DEBUG) as logs:
            logging.info('check')
            with self.assertRaises(AuthError) as err:
                await inspector.request(API+'/x?signature='+SECRET)
        self.assertTrue(inspector.auth_blocked)
        self.assertNotIn(SECRET, str(logs.output)+str(err.exception))

    async def test_proxy_selection(self):
        proxy = 'http://user:' + SECRET + '@localhost:7912'
        with patch.dict(os.environ, {'BILI_PROXY': ''}), patch.object(tool, 'ROOT', self.path.parent):
            self.assertIsNone(tool.login_proxy())
            config = tool.ROOT / 'data/config.json'
            config.parent.mkdir()
            config.write_text('{')
            self.assertIsNone(tool.login_proxy())
            config.write_text('{"bili":{"proxy":"http://localhost:7890"}}')
            self.assertEqual(tool.login_proxy(), 'http://localhost:7890')
            os.environ['BILI_PROXY'] = proxy
            with patch('httpx.AsyncClient') as client, patch.object(tool, 'PATH', self.path), \
                    patch('sys.stdout', new_callable=io.StringIO) as output, self.assertNoLogs():
                self.assertEqual(await tool.main('status'), 0)
                self.assertEqual(client.call_args.kwargs['proxy'], proxy)
                self.assertNotIn(SECRET, output.getvalue())

    async def test_qr_poll(self):
        endpoints = []
        responses = iter([{'url': 'https://passport.bilibili.com/h5/login?key='+SECRET,
                           'qrcode_key': SECRET}, {'code': 86101}, {'code': 86090}, {'code': 0},
                          {'isLogin': True}])

        def fake(req):
            endpoints.append(str(req.url.copy_with(query=None)))
            self.assertEqual(req.headers['user-agent'],
                             'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                             '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
            self.assertEqual(req.headers['referer'], 'https://www.bilibili.com/')
            data = next(responses)
            headers = []
            if data.get('code') == 0:
                headers = [('set-cookie', 'SESSDATA='+SECRET+'; Domain=.bilibili.com; Path=/; Secure'),
                           ('set-cookie', 'bili_jct=test; Domain=.bilibili.com; Path=/; Secure')]
            if req.url.host == 'api.bilibili.com':
                self.assertIn('SESSDATA='+SECRET, req.headers['cookie'])
            else:
                self.assertNotIn('cookie', req.headers)
            return httpx.Response(200, headers=headers, json={'code': 0, 'data': data})

        original = httpx.AsyncClient
        proxy = 'http://user:' + SECRET + '@localhost:7912'

        def mock_client(**kw):
            self.assertEqual(kw.pop('proxy'), proxy)
            return original(transport=httpx.MockTransport(fake), **kw)

        with patch.dict(os.environ, {'BILI_PROXY': proxy}), \
                patch.object(tool, 'PATH', self.path), patch('asyncio.sleep'), \
                patch('sys.stdout', new_callable=io.StringIO) as output, patch('sys.stdin.isatty', return_value=True), \
                patch('qrcode.QRCode.print_ascii') as qr, self.assertLogs(level='DEBUG') as logs, \
                patch('httpx.AsyncClient', side_effect=mock_client):
            logging.info('start')
            with patch.object(output, 'isatty', return_value=True):
                self.assertEqual(await tool.main('login'), 0)
            qr.assert_called_once()
            self.assertNotIn(SECRET, str(logs.output)+output.getvalue())
        self.assertEqual(endpoints, [tool.PASSPORT+'generate'] + [tool.PASSPORT+'poll']*3
                         + [API+'/x/web-interface/nav'])
        self.assertEqual(credentials.load(self.path), {'SESSDATA': SECRET, 'bili_jct': 'test'})

    async def test_account_qr_reaches_poll(self):
        url = 'https://account.bilibili.com/h5/login?key='+SECRET
        with patch.object(tool, 'query', side_effect=[
                {'url': url, 'qrcode_key': SECRET}, {'code': 86038}]) as query, \
                patch('asyncio.sleep'), patch('qrcode.QRCode') as qr, patch('builtins.print'):
            client = object()
            self.assertEqual(await tool.login(client, self.path), 1)
            qr.return_value.add_data.assert_called_once_with(url)
            qr.return_value.print_ascii.assert_called_once_with(tty=True)
            query.assert_awaited_with(client, tool.PASSPORT+'poll', params={'qrcode_key': SECRET})

    async def test_login_rejects_foreign_qr_host(self):
        data = {'url': 'https://account.bilibili.com.evil.example/login', 'qrcode_key': SECRET}
        with patch.object(tool, 'query', return_value=data) as query, patch('qrcode.QRCode') as qr:
            client = object()
            with self.assertRaises(BiliError):
                await tool.login(client, self.path)
            qr.assert_not_called()
            query.assert_awaited_once_with(client, tool.PASSPORT+'generate')

    async def test_query_rejects_account_host(self):
        transport = httpx.MockTransport(lambda req: self.fail('unexpected request'))
        async with httpx.AsyncClient(transport=transport) as client:
            with self.assertRaises(BiliError):
                await tool.query(client, 'https://account.bilibili.com/login')

    async def test_verify_rejects_foreign_host(self):
        transport = httpx.MockTransport(lambda req: self.fail('unexpected request'))
        async with httpx.AsyncClient(transport=transport) as client:
            with patch.object(tool, 'API', 'https://api.bilibili.com.evil.example'):
                with self.assertRaises(BiliError):
                    await tool.verify(client, {'SESSDATA': SECRET})

    async def test_login_requires_tty(self):
        for stdin, stdout in [(False, True), (True, False)]:
            with patch('sys.stdin.isatty', return_value=stdin), \
                    patch('sys.stdout.isatty', return_value=stdout), patch('builtins.print') as output, \
                    patch('httpx.AsyncClient') as client, patch.object(tool, 'PATH', self.path):
                self.assertEqual(await tool.main('login'), 1)
                client.return_value.__aenter__.return_value.stream.assert_not_called()
                output.assert_called_once_with('请在 SSH 交互终端使用 login 或 status')

    def test_jar_domain_and_expiry(self):
        jar = httpx.Cookies()
        jar.set('SESSDATA', SECRET, domain='.evil.com')
        with self.assertRaises(ValueError):
            tool.from_jar(jar.jar)
        jar.set('SESSDATA', SECRET, domain='.bilibili.com')
        for item in jar.jar:
            item.expires = 1
        with self.assertRaises(ValueError):
            tool.from_jar(jar.jar)


if __name__ == '__main__':
    unittest.main()
