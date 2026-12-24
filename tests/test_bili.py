import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import loader
from core.config import Config
from core.context import AppContext
from plugins.bili import credentials
from plugins.bili.inspector import BiliInspector

ROOT = Path(__file__).resolve().parents[1]

GID = 2000000001
BV = 'BV1xx411c7mD'
DATA = dict(title='测试', bvid=BV, page=1, cid=1, part='', owner='UP',
            desc='简介', subtitles='', comments=[], sampled=False, url='https://www.bilibili.com/video/'+BV)


class PluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'creds'
        cfg = Config(tmp.name+'/c.json', {})
        cfg.set('app.data_dir', tmp.name)
        cfg.set('bili.credentials_file', str(self.path))
        cfg.set('bili.default_groups', [str(GID)])
        cfg.set('persona.owner', 1000000002)
        self.ctx = ctx = AppContext(cfg)
        self.addCleanup(ctx.tasks.close)
        self.active = {GID, 22}
        ctx.provide('persona', SimpleNamespace(active_groups=lambda: self.active))
        ctx.plugins.update(persona=object(), onebot=object())
        self.sent = []
        ctx.provide('sender', lambda e, t: self.sent.append((e, t)) or {'delivery': 'unknown'})
        self.mock = self.enterContext(patch.object(BiliInspector, 'inspect', return_value=DATA))
        self.assertIn('bili', loader.discover(str(ROOT / 'plugins')))
        loader.load_all(ctx, str(ROOT / 'plugins'), only={'groupctl', 'bili'})
        self.addCleanup(loader.unload_plugin, ctx, 'groupctl')
        self.addCleanup(loader.unload_plugin, ctx, 'bili')
        self.ctl = ctx.get('groupctl')
        self.plugin = ctx.get('bili')
        self.worker = self.plugin.worker

    def emit(self, **kw):
        event = dict(kind='group', group_id=GID, user_id=42, message_id=-5,
                     text=BV, self_id=123, at_me=False)
        event.update(kw)
        self.ctx.bus.emit('message', event)
        return event.get('handled')

    def idle(self):
        end = time.monotonic()+3
        while self.worker.pending and time.monotonic() < end:
            time.sleep(.01)
        self.assertFalse(self.worker.pending)

    def test_loader_mention_dedup_unknown(self):
        self.ctl.set(GID, 'mention')
        seen = []
        self.ctx.bus.on('message', lambda p: seen.append(p.get('handled')), 100)
        self.assertTrue(self.emit())
        self.assertTrue(self.emit())
        self.idle()
        self.assertTrue(self.emit(message_id=8))
        self.assertEqual(seen, [True]*3)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0]['_quote_message_id'], '-5')
        self.mock.assert_awaited_once_with(BV, False)
        loader.unload_plugin(self.ctx, 'bili')
        self.assertIsNone(self.ctx.get('bili'))
        self.assertFalse(self.worker.thread.is_alive())
        self.assertFalse(self.emit())

    def test_rejected(self):
        for extra in [dict(kind='private'), dict(user_id=123), dict(message_id=None),
                      dict(sensitive=True), dict(blocked=True), dict(injection=True), dict(group_id=22)]:
            self.assertFalse(self.emit(**extra))
        self.emit(handled=True)
        self.active.clear()
        self.assertFalse(self.emit())
        self.active.add(GID)
        self.ctl.set(GID, 'off')
        self.assertFalse(self.emit())
        self.ctl.set(GID, 'normal', bili_enabled=False)
        self.assertFalse(self.emit())
        self.mock.assert_not_called()
        self.assertFalse(self.sent or self.worker.pending)

    def hold(self):
        entered, release = threading.Event(), threading.Event()

        async def wait(*args):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(.005)
            return DATA

        self.mock.side_effect = wait
        self.assertTrue(self.emit())
        self.assertTrue(entered.wait(2))
        return release

    def test_disable_during_inspect(self):
        release = self.hold()
        self.ctl.set(GID, bili_enabled=False)
        release.set()
        self.idle()
        self.assertFalse(self.sent)

    def test_caps_and_cancel(self):
        self.hold()
        for i in range(8):
            self.emit(message_id=i+1, user_id=42 if i == 0 else i+100,
                      text=f'https://m.bilibili.com/video/av{i+1}')
        self.assertEqual(len(self.worker.pending), 3)
        for i in range(10, 20):
            self.active.add(i)
            self.ctl.set(i, bili_enabled=True)
            self.emit(group_id=i, user_id=i)
        self.assertEqual(len(self.worker.pending), 8)
        loader.unload_plugin(self.ctx, 'bili')
        self.assertFalse(self.worker.thread.is_alive())
        self.mock.assert_awaited_once()
        self.assertLessEqual(sum(e['group_id'] == GID for e, _ in self.sent), 1)

    def test_two_groups_share(self):
        self.ctl.set(22, bili_enabled=True)
        release = self.hold()
        self.assertTrue(self.emit(group_id=22, user_id=8))
        release.set()
        self.idle()
        self.mock.assert_awaited_once()
        self.assertEqual([e['group_id'] for e, _ in self.sent], [GID, 22])

    def test_shadow(self):
        self.ctx.config.set('shadow.enabled', True)
        self.emit()
        self.idle()
        self.mock.assert_awaited_once()
        self.assertFalse(self.sent)

    def test_session_change_and_notice(self):
        self.emit()
        self.idle()
        first = self.worker.inspector
        self.assertFalse(first.cookies)
        first.until = time.monotonic()+600
        credentials.save(self.path, {'SESSDATA': 'fake-secret'})
        self.emit(message_id=2, text='https://b23.tv/a')
        self.idle()
        second = self.worker.inspector
        self.assertTrue(first.client.is_closed)
        self.assertEqual(second.cookies['SESSDATA'], 'fake-secret')
        self.assertEqual(second.until, first.until)
        second.auth_blocked = True
        self.emit(message_id=3, text='https://b23.tv/b')
        self.idle()
        self.assertFalse(self.worker.inspector.cookies)
        self.plugin.notify('凭据无效')
        priv = [e['user_id'] for e, _ in self.sent if e['kind'] == 'private']
        self.assertEqual(priv, [1000000002])
        self.assertNotIn('fake-secret', str(self.sent))
        credentials.save(self.path, {'SESSDATA': 'renewed'})
        self.emit(message_id=4, text='https://b23.tv/c')
        self.idle()
        self.assertEqual(self.worker.inspector.cookies['SESSDATA'], 'renewed')

    def test_timeout_and_pause(self):
        from plugins.bili.inspector import Paused
        self.mock.side_effect = [TimeoutError(), Paused()]
        self.emit()
        self.idle()
        self.emit(text='https://b23.tv/abc', message_id=6)
        self.idle()
        self.assertIn('超时', self.sent[0][1])
        self.assertIn('受限', self.sent[1][1])

    def test_model_failure(self):
        self.ctx.provide('llm:raw', lambda *a, **k: 1/0)
        self.emit()
        self.idle()
        self.assertIn('简介', self.sent[0][1])


if __name__ == '__main__':
    unittest.main()
