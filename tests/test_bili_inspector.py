import json
import logging
import time
import unittest
from unittest.mock import Mock, patch

import httpx

from plugins.bili.inspector import (API, SPI, BiliError, BiliInspector, Paused, extract,
                                    sample_subtitles, sign_query)
from plugins.bili.worker import Worker

DEVICE = {'b_3': '3-' + 'a'*24, 'b_4': '4-' + 'b'*24}
BV = 'BV1xx411c7mD'
URL = 'https://www.bilibili.com/video/' + BV
SHORT = 'https://b23.tv/abc'
VIEW = dict(bvid=BV, aid=123, title='title', desc='desc', owner={'name': 'up'},
            pages=[dict(page=2, cid=22, part='second'), dict(page=1, cid=11)])
NAV = {'wbi_img': {'img_url': 'https://i/' + 'a'*32 + '.png',
                   'sub_url': 'https://i/' + 'b'*32 + '.png'}}


def ok(data):
    return httpx.Response(200, json={'code': 0, 'data': data})


class ExtractTests(unittest.TestCase):
    def test_first(self):
        for text, expected in [('看这个' + BV + '！', BV), (URL + ' ' + SHORT, BV),
                               ('【' + URL + '/?p=2&track=1】', URL + '?p=2'),
                               ('https://m.bilibili.com/video/av123', 'av123'),
                               (SHORT + ' ' + URL, SHORT)]:
            self.assertEqual(extract({'text': text}), expected)

    def test_boundaries(self):
        for value in ['a'+BV, BV+'1', '_'+BV, 'av123', URL+'?p=1&p=2', URL+'?p=0',
                      'https://evil.com/video/'+BV, 'http://www.bilibili.com/video/'+BV,
                      URL.replace('.com/', '.com.evil/'), SHORT+'/abc', 'https://b23.tv@evil.com/x']:
            self.assertIsNone(extract({'text': value}), value)

    def test_cards(self):
        for kind, card, expected in [
                ('json', json.dumps({'meta': {'detail_1': {'qqdocurl': SHORT}}}), SHORT),
                ('json', {'bvid': BV}, BV), ('xml', f'<msg url="{URL}?p=2"/>', URL+'?p=2'),
                ('xml', f'<msg><bvid>{BV}</bvid></msg>', BV),
                ('json', {'title': URL, 'desc': BV}, None),
                ('json', {'url': URL, 'junk': 'x'*32768}, None),
                ('xml', '<!DOCTYPE a><msg url="'+URL+'"/>', None),
                ('xml', '<msg url="https://evil.com/'+BV+'"/>', None)]:
            raw = {'message': [{'type': kind, 'data': {'data': card}}]}
            self.assertEqual(extract({'raw': raw}), expected)
        raw = {'message': [{'type': 'json', 'data': {'data': {'jumpUrl': SHORT}}},
                           {'type': 'text', 'data': {'text': BV}}]}
        self.assertEqual(extract({'raw': raw, 'text': BV}), SHORT)

    def test_sample_sign(self):
        text, sampled = sample_subtitles([{'content': str(i)+'T'*300} for i in range(100)])
        self.assertTrue(sampled and len(text) <= 8000 and '99T' in text)
        with patch('time.time', return_value=100):
            self.assertEqual(sign_query({'z': "a! b", 'aid': 123}, 'key'),
                             'aid=123&wts=100&z=a+b&w_rid=b820ee36160ba2a2622c992471955388')


class InspectorTests(unittest.IsolatedAsyncioTestCase):
    def client(self, *responses):
        self.calls = []
        stream = iter(responses)

        def handler(req):
            self.calls.append(req)
            return next(stream)

        obj = BiliInspector({'SESSDATA': 'fake'}, httpx.MockTransport(handler))
        self.assertGreaterEqual(obj.gap, 1.5)
        obj.gap = 0
        self.addAsyncCleanup(obj.close)
        return obj

    async def test_short(self):
        obj = self.client(httpx.Response(302, headers={'location': '/next'}),
                          httpx.Response(301, headers={'location': URL+'?p=2'}))
        self.assertEqual(await obj.resolve(SHORT), (BV, 2))
        self.assertTrue(all('cookie' not in r.headers for r in self.calls))

    async def test_illegal_hops(self):
        for url in ['http://b23.tv/x', 'https://b23.tv.evil/x', 'https://127.0.0.1/a',
                    'https://user@b23.tv/x', 'https://b23.tv:444/a', SHORT, URL+'/bad']:
            obj = self.client(httpx.Response(302, headers={'location': url}))
            with self.assertRaises(BiliError):
                await obj.resolve(SHORT)
            self.assertEqual(len(self.calls), 1)
        obj = self.client(*(httpx.Response(302, headers={'location': '/n'+str(i)}) for i in range(3)))
        with self.assertRaises(BiliError):
            await obj.resolve(SHORT)
        self.assertEqual(len(self.calls), 3)

    async def test_page_cache_and_cookies(self):
        track = {'subtitle_url': '//aisubtitle.hdslb.com/a.json'}
        obj = self.client(ok(DEVICE), ok(VIEW), ok(NAV), ok({'subtitle': {'subtitles': [track]}}),
                          httpx.Response(200, json={'body': [{'content': 'text'}]}),
                          ok({}), httpx.Response(500))
        result = await obj.inspect(URL+'?p=2')
        self.assertEqual((result['cid'], result['subtitles']), (22, 'text'))
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(str(self.calls[0].url), SPI)
        for req in self.calls[:4]:
            self.assertIn('Chrome/131.0.0.0', req.headers['user-agent'])
            self.assertEqual(req.headers['referer'], 'https://www.bilibili.com/')
        self.assertNotIn('cookie', self.calls[0].headers)
        device = f"buvid3={DEVICE['b_3']}; buvid4={DEVICE['b_4']}"
        self.assertEqual(self.calls[1].headers['cookie'], device)
        self.assertIn('w_rid=', str(self.calls[3].url))
        for req in self.calls[2:4]:
            self.assertEqual(req.headers['cookie'], device + '; SESSDATA=fake')
        self.assertNotIn('cookie', self.calls[4].headers)
        self.assertEqual((await obj.inspect('av123'))['subtitles'], '')
        self.assertEqual((await obj.inspect(BV))['cid'], 11)
        self.assertEqual(len(self.calls), 6)
        self.assertEqual((await obj.inspect(URL+'?p=2', True))['subtitles'], 'text')
        with self.assertRaises(BiliError):
            await obj.inspect(URL+'?p=3')

    async def test_credential_metadata_and_redaction(self):
        data = {'SESSDATA': 'session-secret', 'bili_jct': 'csrf-secret', 'expires': 4102444800}
        calls = []

        def handler(req):
            calls.append(req)
            return ok(DEVICE if str(req.url) == SPI else {})

        obj = BiliInspector(data, httpx.MockTransport(handler))
        self.addAsyncCleanup(obj.close)
        obj.gap = 0
        self.assertNotIn('expires', obj.cookies)
        obj.cookies.update(data)
        await obj.request(API + '/x/web-interface/nav')
        header = calls[-1].headers['cookie']
        self.assertNotIn('expires=', header)
        self.assertIn('SESSDATA=session-secret', header)
        self.assertIn('bili_jct=csrf-secret', header)
        self.assertEqual(obj.redact('session-secret csrf-secret ' + DEVICE['b_3']),
                         '[已隐藏] [已隐藏] [已隐藏]')

    async def test_anonymous_and_auth_fallback(self):
        obj = self.client(httpx.Response(412), ok(VIEW), httpx.Response(200, json={'code': -101, 'data': NAV}), ok({}))
        obj.cookies.clear()
        result = await obj.inspect(BV)
        self.assertEqual(result['desc'], 'desc')
        self.assertTrue(all('cookie' not in req.headers for req in self.calls))
        self.assertFalse(obj.auth_blocked)
        obj = self.client(ok(DEVICE), ok(dict(VIEW, desc='session fake')), httpx.Response(401))
        result = await obj.inspect(BV)
        self.assertTrue(obj.auth_blocked)
        self.assertNotIn('fake', str(result))

    async def test_throttle(self):
        obj = self.client(ok(DEVICE), ok(VIEW), ok(NAV))
        obj.gap = 1.5
        with patch('asyncio.sleep') as sleep:
            await obj.request(API)
            await obj.request(API)
        self.assertEqual(sleep.await_count, 2)
        self.assertGreater(sleep.await_args.args[0], 1)

    async def test_restricted(self):
        obj = self.client(ok(DEVICE), ok(dict(VIEW, rights={'pay': 1})))
        with self.assertRaises(BiliError):
            await obj.inspect(BV)

    async def test_limits(self):
        for response in [httpx.Response(412), httpx.Response(429), httpx.Response(200, json={'code': -352})]:
            response.headers['Retry-After'] = '800'
            obj = self.client(httpx.Response(500), response)
            for _ in range(2):
                with self.assertRaises(Paused):
                    await obj.inspect(BV)
            self.assertEqual(len(self.calls), 2)
            self.assertGreater(obj.until-time.monotonic(), 799)
            obj.trip()
            obj.trip()
            self.assertGreater(obj.until-time.monotonic(), 1199)

    async def test_bad_http(self):
        for response in [httpx.Response(200, content=b'{'), httpx.Response(403),
                         httpx.Response(200, content=b'a'*50)]:
            obj = self.client(httpx.Response(500), response)
            with self.assertRaises(BiliError):
                await obj.request(API, limit=20)
            with self.assertRaises(BiliError):
                await obj.request('https://evil.com/a', 'subtitle')
            self.assertEqual(len(self.calls), 2)

    async def test_anonymous_refresh(self):
        spi = ok(DEVICE)
        spi.headers['set-cookie'] = 'unexpected=value; Path=/'
        obj = self.client(spi, ok(dict(VIEW, desc=DEVICE['b_3'])),
                          httpx.Response(200, json={'code': -101, 'data': NAV}), ok({}),
                          ok(dict(DEVICE, b_3='c'*24)), ok({}))
        obj.cookies.clear()
        result = await obj.inspect(BV)
        self.assertNotIn(DEVICE['b_3'], str(result))
        self.assertFalse(obj.cookies or obj.auth_blocked)
        self.assertEqual(len(self.calls), 4)
        for req in self.calls[1:]:
            self.assertIn(DEVICE['b_3'], req.headers['cookie'])
            self.assertNotIn('unexpected', req.headers['cookie'])
        obj.buvid_until = 0
        await obj.request(API)
        self.assertEqual(str(self.calls[4].url), SPI)
        self.assertIn('c'*24, self.calls[5].headers['cookie'])

    async def test_explicit_and_short(self):
        obj = self.client(ok(DEVICE), ok({}), httpx.Response(302, headers={'location': URL}))
        obj.cookies['buvid3'] = 'provided'
        await obj.request(API)
        await obj.resolve(SHORT)
        self.assertNotIn('cookie', self.calls[0].headers)
        self.assertEqual(self.calls[1].headers['cookie'],
                         'buvid3=provided; buvid4=' + DEVICE['b_4'] + '; SESSDATA=fake')
        self.assertNotIn('cookie', self.calls[2].headers)
        obj = self.client(ok({}))
        obj.cookies.update(buvid3='first', buvid4='second')
        await obj.request(API, 'public')
        self.assertEqual(self.calls[0].headers['cookie'], 'buvid3=first; buvid4=second')

    async def test_spi_padded_device_cookies(self):
        device = {'b_3': 'a'*44 + '_-', 'b_4': 'b'*72 + '+/=='}
        obj = self.client(ok(device), ok({}), ok({}))
        obj.cookies.clear()
        with self.assertNoLogs(level=logging.DEBUG), patch('builtins.print') as output:
            await obj.request(API)
            await obj.request(API)
        output.assert_not_called()
        self.assertEqual(obj.spi_failures, 0)
        self.assertEqual([str(r.url) for r in self.calls], [SPI, API, API])
        expected = f"buvid3={device['b_3']}; buvid4={device['b_4']}"
        for req in self.calls[1:]:
            self.assertTrue(req.headers.get('cookie') == expected)

    async def test_spi_failure_and_retry_budget(self):
        for bad in ['short', 'a'*81, 'x'*24+';secret', 'x'*24+' ', 'x'*24+'\n', None]:
            obj = self.client(ok(dict(DEVICE, b_4=bad)), ok({}), ok({}),
                              httpx.Response(401), ok({}), httpx.Response(412))
            with self.assertNoLogs(level=logging.DEBUG), patch('builtins.print') as output:
                await obj.request(API)
                await obj.request(API)
                obj.buvid_until = 0
                await obj.request(API)
                obj.buvid_until = 0
                with self.assertRaises(Paused) as err:
                    await obj.request(API)
            output.assert_not_called()
            self.assertEqual(str(err.exception), 'HTTP 412')
            self.assertEqual([str(r.url) for r in self.calls], [SPI, API, API, SPI, API, API])
            for req in self.calls:
                if str(req.url) == API:
                    self.assertEqual(req.headers['cookie'], 'SESSDATA=fake')

    async def test_proxy(self):
        proxy = 'http://user:private@localhost:7912'
        worker = Mock(inspector=None)
        worker.plugin.cfg.return_value = proxy
        with patch('httpx.AsyncClient') as client:
            await Worker.switch(worker, {})
            worker.plugin.cfg.assert_called_once_with('bili.proxy')
            opts = client.call_args.kwargs
            self.assertEqual(opts['proxy'], proxy)
            self.assertFalse(opts['trust_env'] or opts['follow_redirects'])
            self.assertNotIn(proxy, worker.inspector.redact(proxy))
        with self.assertNoLogs(level=logging.DEBUG), self.assertRaises(BiliError) as err:
            BiliInspector(proxy='invalid-private://localhost')
        self.assertNotIn('private', str(err.exception))


if __name__ == '__main__':
    unittest.main()
