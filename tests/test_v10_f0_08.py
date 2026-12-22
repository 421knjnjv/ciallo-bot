"""F0-08 离线回归。所有 HTTP 对端和媒体服务均由测试提供。"""
import base64
import io
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import media_trace, net, turn
from core.config import Config
from core.context import AppContext
from plugins.forward import ForwardPlugin
from plugins.meme import MemePlugin
from plugins.onebot import OneBotClient
from plugins.persona import PersonaPlugin
from plugins.persona.media_jobs import MediaJobManager, snapshot_batch
from plugins.vision import VisionPlugin
from plugins.webread import WebReadPlugin


def picture(fmt='PNG'):
    out = io.BytesIO()
    Image.new('RGB', (3, 2)).save(out, fmt)
    return out.getvalue()


def embedded(data):
    return 'base64://' + base64.b64encode(data).decode()


def public(host, port):
    return [(2, 1, 6, '', ('8.8.8.8', port))]


def peer(headers=b'', body=b'', status=200):
    sock = Mock()
    head = b'HTTP/1.1 %d OK\r\n' % status + headers + b'\r\n'
    sock.recv.side_effect = [head, body, b'']
    return sock


class Downloads(unittest.TestCase):
    def get(self, *peers, url='http://host.test/a', **kw):
        with patch('socket.create_connection', side_effect=peers) as connect:
            self.connect = connect
            return net.download(url, 4, 2, resolver=public, **kw)

    def test_bad_url_and_mixed_dns(self):
        for url in ('http://@host', 'http://a:b@host', 'http://host:0', 'http://host:',
                    'http://host:65536', 'ftp://host', 'http://', 'http://a/b c',
                    'http://a/\nx', 'http://a/\\b', 'http://[::1]junk'):
            self.assertFalse(net.safe_url(url, resolver=public))
        mixed = public('', 80) + [(2, 1, 6, '', ('10.1.1.1', 80))]
        with patch('socket.create_connection') as connect, self.assertRaisesRegex(
                net.DownloadError, 'private_address'):
            net.download('http://a', 4, 1, resolver=lambda *_: mixed, allow_private=True)
        connect.assert_not_called()

    def test_checked_address_host_and_tls(self):
        sock = peer(body=b'ok')
        tls = Mock()
        tls.wrap_socket.return_value = sock
        with patch('ssl.create_default_context', return_value=tls):
            result = self.get(sock, url='https://host.test:8443/a?q=1',
                              headers={'Cookie': 'bad', 'Host': 'bad', 'Authorization': 'bad'})
        self.assertEqual(result[0], b'ok')
        self.assertEqual(self.connect.call_args.args[0], ('8.8.8.8', 8443))
        self.assertEqual(tls.wrap_socket.call_args.kwargs['server_hostname'], 'host.test')
        request = sock.sendall.call_args.args[0]
        self.assertIn(b'Host: host.test:8443', request)
        self.assertNotIn(b'bad', request)
        sock.close.assert_called_once()

    def test_redirects(self):
        for location, cap in [('/a', 1), ('/b', 0), ('http://127.0.0.1', 3),
                              ('file:///tmp/a', 2), ('', 1), ('/a b', 2)]:
            sock = peer(b'Location: ' + location.encode() + b'\r\n', b'large', 302)
            with self.assertRaisesRegex(net.DownloadError, 'bad_redirect'):
                self.get(sock, max_redirects=cap)
            self.assertEqual(self.connect.call_count, 1)
            sock.recv.assert_called_once()
            sock.close.assert_called_once()
        first = peer(b'Location: /b\r\n', status=307)
        last = peer(body=b'abcd')
        self.assertEqual(self.get(first, last)[1], 'http://host.test/b')
        first.recv.assert_called_once()
        last.close.assert_called_once()

    def test_framing_limits(self):
        for headers, body in [(b'', b'abcd'), (b'Content-Length: 4\r\n', b'abcd'),
                              (b'Transfer-Encoding: chunked\r\n', b'4\r\nabcd\r\n0\r\n\r\n')]:
            self.assertEqual(self.get(peer(headers, body))[0], b'abcd')
        for headers, body in [(b'', b'abcde'), (b'Content-Length: 5\r\n', b''),
                              (b'Content-Length: 4\r\n', b'a'),
                              (b'Transfer-Encoding: chunked\r\n', b'-1\r\n'),
                              (b'Transfer-Encoding: chunked\r\n', b'5\r\n'),
                              (b'Transfer-Encoding: chunked\r\nContent-Encoding: gzip\r\n', b'')]:
            sock = peer(headers, body)
            with self.assertRaises(net.DownloadError):
                self.get(sock)
            sock.close.assert_called_once()
            if b'Length: 5' in headers:
                sock.recv.assert_called_once()

    def test_slow_response_shared_deadline(self):
        clock = [1.]
        first = peer(b'Location: /b\r\n', status=301)
        second = peer()
        seq = iter([b'HTTP/1.1 200 OK\r\n\r\n', b'x', b'y', b'z'])
        def read(_):
            clock[0] += 0.45
            return next(seq)
        first.sendall.side_effect = lambda _: clock.__setitem__(0, 1.9)
        second.recv.side_effect = read
        with patch('core.net.time.monotonic', side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(net.DownloadError, 'timeout'):
                self.get(first, second)
        self.assertLess(self.connect.call_args.kwargs['timeout'], 1.2)
        self.assertEqual(second.recv.call_count, 3)
        second.close.assert_called_once()

    def test_dns_deadline(self):
        release = threading.Event()
        def lookup(*args):
            release.wait(1)
            return public(*args)
        try:
            with patch('socket.create_connection') as connect, self.assertRaisesRegex(
                    net.DownloadError, 'timeout'):
                net.download('http://host.test', 4, .02, resolver=lookup)
            connect.assert_not_called()
        finally:
            release.set()

    def test_gateway_scope(self):
        origin = 'http://127.0.0.1:8080'
        for url, purpose in [(origin, 'image'), ('https://127.0.0.1:8080', 'gateway'),
                             ('http://127.0.0.1:8081', 'gateway')]:
            with self.assertRaisesRegex(net.DownloadError, 'private_address'):
                self.get(url=url, purpose=purpose, allow_hosts=[origin], allow_private=True)
        self.assertEqual(self.get(peer(body=b'ok'), url=origin, purpose='gateway',
                                  allow_hosts=[origin])[0], b'ok')
        with self.assertRaisesRegex(net.DownloadError, 'bad_redirect'):
            self.get(peer(b'Location: ' + origin.encode() + b'\r\n', status=302),
                     purpose='gateway', allow_hosts=[origin])

    def test_gateway_post_deadline_and_close(self):
        sock = peer(body=b'{}')
        with net.media_scope(time.monotonic() + 1), patch(
                'socket.create_connection', return_value=sock) as conn:
            self.assertEqual(OneBotClient('http://127.0.0.1').call('get_image'), {})
            self.assertLessEqual(conn.call_args.kwargs['timeout'], 1)
        sock.close.assert_called_once()

    def test_image_validation(self):
        for fmt in ('PNG', 'GIF', 'JPEG', 'WEBP'):
            data = picture(fmt)
            self.assertEqual(net.download_image(embedded(data), max_bytes=len(data))[:2],
                             (data, 'image/' + fmt.lower()))
        for invalid in ('base64://', 'base64://??', embedded(b'GIF89a'),
                        embedded(picture()[:28]), 'file:///a'):
            with self.assertRaises(net.DownloadError):
                net.download_image(invalid)
        for limits in (dict(max_pixels=5), dict(max_bytes=3)):
            with self.assertRaisesRegex(net.DownloadError, 'too_large'):
                net.download_image(embedded(picture()), **limits)

    def test_error_redaction(self):
        self.assertEqual(str(net.DownloadError('untrusted', 'body')), 'failed')
        self.assertEqual(net.error_reason(RuntimeError('untrusted')), 'failed')


class Jobs(unittest.TestCase):
    def manager(self, *args):
        manager = MediaJobManager(*args)
        self.addCleanup(manager.shutdown, True)
        return manager

    def test_once_generation_and_context(self):
        mgr, other = self.manager(1), self.manager()
        for name in ('t111111', 't222222'):
            with media_trace.trace_scope(turn_id=name):
                job = mgr.submit(name, lambda *_: (media_trace.current_turn(),
                                                    turn.actor.get(), turn.external.get()))
            self.assertTrue(mgr.wait_idle())
            self.assertIsNone(other.take(job))
            self.assertEqual(mgr.take(job), (name, None, True))
            self.assertIsNone(mgr.take(job))
        failed = mgr.submit('x', lambda *_: 1 / 0)
        self.assertIsNone(mgr.take(failed))
        self.assertEqual(mgr.snapshot()['active'], 0)

    def test_capacity_and_old_completion(self):
        mgr = self.manager(1, 2)
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def wait(*_):
            started.set()
            release.wait(2)
            return 'late'
        old = mgr.submit('same', wait)
        self.assertTrue(started.wait(1))
        queued = mgr.submit('same', wait)
        self.assertIsNone(mgr.submit('full', wait))
        mgr.cancel(queued)
        self.assertTrue(queued.future.cancelled())
        self.assertIsNone(mgr.take(old, timeout=0))
        self.assertEqual(mgr.snapshot()['active'], 1)
        new = mgr.submit('same', lambda *_: 'new')
        release.set()
        self.assertEqual(mgr.take(new), 'new')
        self.assertIsNone(mgr.take(old))
        self.assertTrue(mgr.wait_idle())

    def test_shutdown_does_not_fake_release(self):
        mgr = self.manager(1)
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        job = mgr.submit(1, lambda *_: (started.set(), release.wait(2)))
        self.assertTrue(started.wait(1))
        queued = mgr.submit(2, lambda *_: 2)
        mgr.shutdown()
        self.assertTrue(queued.future.cancelled())
        self.assertFalse(mgr.wait_idle(0))
        self.assertIsNone(mgr.take(job))
        self.assertIsNone(mgr.submit(3, lambda *_: 3))
        release.set()
        self.assertTrue(mgr.wait_idle())

    def test_snapshot(self):
        src = {'forwards': [{'nodes': [{'text': 'a'}]}], 'client': object()}
        snap = snapshot_batch([src])
        src['forwards'][0]['nodes'].clear()
        self.assertEqual(snap, [{'forwards': [{'nodes': [{'text': 'a'}]}]}])


class Plugins(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = Config(str(self.root / 'cfg.json'), {})
        self.cfg.set('app.data_dir', tmp.name)
        self.cfg.set('persona.owner', 1)
        self.cfg.set('meme.dir', str(self.root / 'memes'))
        self.ctx = AppContext(self.cfg)
        self.addCleanup(self.ctx.tasks.close)
        self.memory = Mock()
        self.memory.history.return_value = []
        self.memory.prompt_block.return_value = ''
        self.ctx.provide('memory', self.memory)
        self.msg = dict(kind='private', user_id=1, images=[embedded(picture())],
                        image_meta=[{'source': 'direct'}])

    def plugin(self, cls):
        instance = cls(self.ctx)
        instance.setup()
        self.addCleanup(instance.teardown)
        return instance

    def test_forbidden_in_all_plugins(self):
        vision, meme, page = map(self.plugin, (VisionPlugin, MemePlugin, WebReadPlugin))
        gateway = Mock()
        self.ctx.provide('onebot', gateway)
        with patch('socket.create_connection') as conn:
            for host in ('127.0.0.1', '169.254.169.254', '10.0.0.1', '224.0.0.1',
                         '[::1]', '[::ffff:10.0.0.1]'):
                url = 'http://' + host
                self.assertIn('error', page.read(url))
                self.assertIsNone(meme._download_image(url)[0])
                self.assertEqual(vision.describe(url, meta={'file': 'a.jpg'})['kind'], 'unknown')
            conn.assert_not_called()
            gateway.call.assert_not_called()

    def test_web_cache_and_redaction(self):
        page = self.plugin(WebReadPlugin)
        now = time.time()
        page.cache = {str(i): (now, {}) for i in range(256)}
        page.hits['old'] = [now - 90000]
        page._allow(self.msg)
        self.assertNotIn('old', page.hits)
        with patch.object(net, 'download', return_value=(b'hello', 'http://b', 'text/plain')):
            self.assertEqual(page.read('http://a')['text'], 'hello')
        self.assertEqual(len(page.cache), 256)
        with patch.object(net, 'download', return_value=(b'hello', '', 'bad/private')):
            self.assertNotIn('private', page.read('http://c')['error'])
        self.assertNotIn('http://c', page.cache)

    def test_auto_save(self):
        meme = self.plugin(MemePlugin)
        self.assertFalse(meme._auto_save_allowed(self.msg))
        meme.auto_save_private = True
        for changes in (dict(user_id=2), dict(text='x'), dict(handled=True), dict(blocked=True),
                        dict(sensitive=True), dict(reply_to=1), dict(forwards=[{}]),
                        dict(image_meta=[]), dict(image_meta=[{}]),
                        dict(image_meta=[{'source': 'quoted'}])):
            self.assertFalse(meme._auto_save_allowed(dict(self.msg, **changes)))
        self.cfg.set('persona.owner', 0)
        self.assertFalse(meme._auto_save_allowed(self.msg))
        self.cfg.set('commands.owner', 1)
        with patch.object(meme, 'submit_task', side_effect=lambda lane, fn, *a: (fn(*a), True)[1]):
            meme.on_message(self.msg)
        self.assertEqual(len(list(self.root.rglob('*.png'))), 1)
        self.assertFalse(list(self.root.rglob('*.tmp')))

    def test_shadow_and_unload(self):
        meme = self.plugin(MemePlugin)
        self.cfg.set('shadow.enabled', True)
        with patch.object(meme, '_download_image') as fetch:
            meme.save_from(self.msg, 'a')
            fetch.assert_not_called()
        self.cfg.set('shadow.enabled', False)
        def unload(*args, **kw):
            meme.teardown()
            return picture(), ''
        with patch.object(meme, '_download_image', side_effect=unload) as fetch:
            meme.save_from(self.msg, 'a')
            fetch.assert_called_once()
        self.assertFalse(Path(meme.root).exists())

    def test_batch_deadline(self):
        meme = self.plugin(MemePlugin)
        with patch('time.monotonic', side_effect=[1, 1, 100]), patch.object(
                meme, '_download_image', return_value=(None, 'timeout')) as fetch:
            meme.save_from(dict(self.msg, images=['a', 'b']), 'x')
        self.assertEqual(fetch.call_count, 1)

    def test_cancellation_prevents_nested_requests(self):
        event = threading.Event()
        gateway = Mock()
        self.ctx.provide('onebot', gateway)
        def cancel(*_):
            event.set()
            return {'retcode': 1}
        gateway.call.side_effect = cancel
        forward = self.plugin(ForwardPlugin)
        with net.media_scope(time.monotonic() + 2, event):
            forward.fetch('a')
        gateway.call.assert_called_once()
        event.clear()
        vision = self.plugin(VisionPlugin)
        def fail(*args, **kwargs):
            event.set()
            raise TimeoutError()
        raw = Mock(side_effect=fail)
        self.ctx.provide('llm:vision', raw)
        with net.media_scope(time.monotonic() + 2, event):
            vision.describe(self.msg['images'][0])
        raw.assert_called_once()

    def test_recent_cutoff_and_isolation(self):
        p = self.plugin(PersonaPlugin)
        p.record_incoming(self.msg)
        question = dict(kind='private', user_id=1, text='?')
        p.record_incoming(question)
        p.record_incoming(dict(self.msg, images=['later']))
        p._attach_recent_media(question)
        self.assertEqual(question['images'], self.msg['images'])
        other = dict(kind='private', user_id=2)
        p._attach_recent_media(other)
        self.assertNotIn('images', other)
        p.record_incoming(dict(self.msg, kind='group', group_id=1))
        group = dict(kind='group', group_id=1, user_id=2)
        p._attach_recent_media(group)
        self.assertNotIn('images', group)

    def test_overlap_and_publication_thread(self):
        p = self.plugin(PersonaPlugin)
        entered, release = threading.Event(), threading.Event()
        vision = Mock(max_images=1)
        self.ctx.provide('vision', vision)
        def describe(*args, **kw):
            entered.set()
            if release.wait(1):
                return [{'kind': 'photo', 'brief': 'overlap'}]
        vision.describe_many.side_effect = describe
        def history(*args):
            self.assertTrue(entered.wait(1))
            release.set()
            return []
        self.memory.history.side_effect = history
        seen = []
        with patch('plugins.persona.media_context._publish_resolved',
                   side_effect=lambda *_: seen.append(threading.current_thread())):
            self.assertIn('overlap', str(p.build_messages(self.msg)))
        self.assertEqual(seen, [threading.current_thread()])

    def test_timeout_no_write_or_tools(self):
        p = self.plugin(PersonaPlugin)
        p.media_jobs.default_timeout = .08
        release = threading.Event()
        vision = Mock(max_images=1)
        vision.describe_many.side_effect = lambda *a, **kw: release.wait(2)
        self.ctx.provide('vision', vision)
        model = Mock(return_value='')
        self.ctx.provide('llm', model)
        with patch('plugins.persona.media_context._publish_resolved') as publish, patch.object(
                p, 'generate') as generate:
            p.reply(self.msg)
            release.set()
            self.assertTrue(p.media_jobs.wait_idle())
            publish.assert_not_called()
            generate.assert_not_called()
            model.assert_called_once()
            self.assertTrue(self.msg['_has_media_material'])
            self.assertIn('未能完成读取', str(model.call_args))

    def test_gate_and_early_return(self):
        p = self.plugin(PersonaPlugin)
        p.on_message(dict(self.msg, user_id=2))
        self.assertFalse(p.pending)
        started = threading.Event()
        def worker(cancel, deadline, **kw):
            started.set()
            cancel.wait(1)
        def abort(*args):
            self.assertTrue(started.wait(1))
            raise RuntimeError()
        self.memory.history.side_effect = abort
        with patch.object(p, '_media_collect_worker', side_effect=worker):
            with self.assertRaises(RuntimeError):
                p.build_messages(self.msg)
        self.assertTrue(p.media_jobs.wait_idle(.5))

    def test_teardown_during_reply(self):
        p = self.plugin(PersonaPlugin)
        model = Mock()
        self.ctx.provide('llm', model)
        self.memory.history.side_effect = lambda *_: (p.teardown(), [])[1]
        p.reply(self.msg)
        model.assert_not_called()
        self.memory.remember.assert_not_called()
        self.assertTrue(p.media_jobs.wait_idle())
        self.assertEqual(p.recent_media, {})

    def test_reload_50(self):
        before = set(threading.enumerate())
        for _ in range(50):
            p = PersonaPlugin(self.ctx)
            p.setup()
            try:
                job = p.media_jobs.submit(1, lambda *_: 42)
                self.assertEqual(p.media_jobs.take(job), 42)
            finally:
                p.teardown()
            self.assertFalse(p.pending or p._timers or p._timer_retries)
            self.assertTrue(p.media_jobs.wait_idle())
            for thread in p.media_jobs._threads:
                thread.join(1)
                self.assertFalse(thread.is_alive())
        self.assertFalse([t for t in set(threading.enumerate()) - before
                          if t.name == 'persona-media'])


if __name__ == '__main__':
    unittest.main()
