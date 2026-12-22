# -*- coding: utf-8 -*-
"""V10 F1-07 回归：质量检查与成功提交分离、群控统一解释与失败恢复、主动消息一致性。"""
import os
import sys
import tempfile
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import delivery  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from core.policy import group_mode_allows  # noqa: E402
from plugins.groupctl import GroupControlPlugin  # noqa: E402
from plugins.persona import PersonaPlugin  # noqa: E402
from plugins.proactive import ProactivePlugin  # noqa: E402
from plugins.quality import Quality  # noqa: E402

OWNER = 1000000002
GROUP = 2000000005


class Memory:
    def __init__(self):
        self.rows = []

    def remember(self, kind, key, role, text, **kw):
        self.rows.append((kind, key, role, text))

    def history(self, kind, key, limit=10):
        return []


def make_ctx(tmp, **extra):
    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('persona.owner', OWNER)
    cfg.set('persona.groups', [GROUP])
    cfg.set('persona.names', ['测试角色甲'])
    cfg.set('persona.file', 'persona.md')
    cfg.set('onebot.receive', False)
    cfg.set('onebot.self_id', 99)
    with open(os.path.join(tmp, 'persona.md'), 'w', encoding='utf-8') as handle:
        handle.write('你是测试角色甲，测试用。')
    for key, value in extra.items():
        cfg.set(key, value)
    return AppContext(cfg)


class QualityStateTests(unittest.TestCase):
    def test_guard_does_not_pollute_state_until_commit(self):
        tmp = tempfile.mkdtemp()
        q = Quality(os.path.join(tmp, 'q.json'), enforce=True)
        self.assertEqual(q.guard('g', '今天天气不错，一起摸鱼吧'), (True, 'ok'))
        # 未确认送达前重复检查不应被判「开头重复」
        self.assertEqual(q.guard('g', '今天天气不错，一起摸鱼吧'), (True, 'ok'))
        self.assertEqual(q.state, {})
        q.commit('g', '今天天气不错，一起摸鱼吧')
        ok, why = q.guard('g', '今天天气不错，一起摸鱼吧')
        self.assertFalse(ok)
        self.assertEqual(why, '开头重复')

    def test_rejected_or_failed_reply_does_not_pollute_quality(self):
        tmp = tempfile.mkdtemp()
        q = Quality(os.path.join(tmp, 'q.json'), enforce=True)
        ctx = make_ctx(tmp)
        ctx.provide('quality', q)
        ctx.provide('memory', Memory())
        ctx.provide('llm', lambda *a, **k: '没看懂，你说清楚一点')
        ctx.provide('sender', lambda p, t: {'status': 'failed', 'retcode': 100})
        persona = PersonaPlugin(ctx)
        persona.setup()
        self.addCleanup(persona.teardown)
        item = {'kind': 'group', 'group_id': GROUP, 'user_id': 7, 'self_id': 99,
                'nickname': '甲', 'text': '测试角色甲在吗', 'at_me': True}
        self.assertIsNone(persona.reply(item, 'at'))
        self.assertEqual(q.state, {})
        # 失败内容不占用开头/空转/近句窗口：下一次同一句子仍可通过守卫
        self.assertEqual(q.guard('group:%s' % GROUP, '没看懂，你说清楚一点'), (True, 'ok'))

    def test_quality_blocked_not_committed(self):
        tmp = tempfile.mkdtemp()
        q = Quality(os.path.join(tmp, 'q.json'), enforce=True)
        q.commit('group:%s' % GROUP, '今天天气不错，一起摸鱼吧')
        ctx = make_ctx(tmp)
        ctx.provide('quality', q)
        ctx.provide('memory', Memory())
        ctx.provide('llm', lambda *a, **k: '今天天气不错，一起摸鱼吧')
        sent = []
        ctx.provide('sender', lambda p, t: sent.append(t) or {'status': 'ok'})
        persona = PersonaPlugin(ctx)
        persona.setup()
        self.addCleanup(persona.teardown)
        item = {'kind': 'group', 'group_id': GROUP, 'user_id': 7, 'self_id': 99,
                'nickname': '甲', 'text': '测试角色甲在吗', 'at_me': True}
        self.assertIsNone(persona.reply(item, 'at'))
        self.assertEqual(item.get('_reply_outcome'), 'quality_blocked')
        self.assertEqual(sent, [])
        self.assertEqual(len(q.state['group:%s' % GROUP]['recent']), 1)


class GroupctlConsistencyTests(unittest.TestCase):
    def test_mode_allows_unifies_modes(self):
        tmp = tempfile.mkdtemp()
        ctx = make_ctx(tmp)
        ctl = GroupControlPlugin(ctx)
        ctl.setup()
        self.addCleanup(ctl.teardown)
        for mode, mention, expect in (('off', True, False), ('off', False, False),
                                      ('mention', False, False), ('mention', True, True),
                                      ('normal', False, True), ('normal', True, True)):
            ctl.set('1001', mode)
            allowed, got = ctl.mode_allows('1001', mention=mention)
            self.assertEqual((allowed, got), (expect, mode), (mode, mention))
            self.assertEqual(group_mode_allows(ctl, '1001', mention=mention),
                             (expect, mode))

    def test_save_failure_restores_previous_state(self):
        tmp = tempfile.mkdtemp()
        ctx = make_ctx(tmp)
        ctl = GroupControlPlugin(ctx)
        ctl.setup()
        self.addCleanup(ctl.teardown)
        ctl.set('1001', 'normal', 'high')

        def boom():
            raise OSError('disk full')

        original = ctl._save
        ctl._save = boom
        with self.assertRaises(OSError):
            ctl.set('1001', 'off', 'low')
        self.assertEqual(ctl.mode('1001'), 'normal')
        self.assertEqual(ctl.frequency('1001'), 'high')
        with self.assertRaises(OSError):
            ctl.set('2002', 'off')
        self.assertNotIn('2002', ctl.state.get('groups') or {})
        ctl._save = original
        entry = ctl.set('1001', 'mention')
        self.assertEqual(entry['mode'], 'mention')


class ProactiveConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = make_ctx(self.tmp.name)
        self.ctx.provide('memory', Memory())
        self.ctx.provide('llm', lambda *a, **k: '冒泡一句随便说说')
        self.sent = []
        self.ctx.provide('sender',
                         lambda p, t: self.sent.append(t) or {'status': 'failed', 'retcode': 100})
        self.q = Quality(os.path.join(self.tmp.name, 'q.json'), enforce=True)
        self.ctx.provide('quality', self.q)
        self.ctx.provide('guard', None)
        self.ctl = GroupControlPlugin(self.ctx)
        self.ctl.setup()
        self.addCleanup(self.ctl.teardown)
        self.ctx.provide('groupctl', self.ctl)
        self.persona = PersonaPlugin(self.ctx)
        self.persona.setup()
        self.addCleanup(self.persona.teardown)
        self.proactive = ProactivePlugin(self.ctx)
        self.proactive.enabled = True
        self.proactive.groups = [GROUP]
        self.proactive.hours = [0, 24]
        self.proactive.idle_seconds = 1
        self.proactive.cooldown = 0
        self.proactive.max_per_day = 5
        self.proactive.minutes_guard = 0
        self.proactive.last_post = {}
        self.proactive.count = {}
        self.proactive.last_seen = {GROUP: time.time() - 100}
        self.key = ('group', str(GROUP))
        self.replies = []
        self.ctx.bus.on('reply', self.replies.append)

    def test_groupctl_modes_block_proactive(self):
        for mode in ('off', 'mention'):
            self.ctl.set(str(GROUP), mode)
            self.assertFalse(self.proactive.speak(GROUP), mode)
            self.proactive.tick()
        self.assertEqual(self.sent, [])
        self.assertEqual(self.proactive.last_post, {})
        self.assertEqual(self.q.state, {})
        self.assertEqual(self.replies, [])

    def test_failed_send_does_not_commit_quality_or_state(self):
        self.ctl.set(str(GROUP), 'normal')
        self.assertFalse(self.proactive.speak(GROUP))
        self.assertEqual(self.sent, ['冒泡一句随便说说'])
        self.assertEqual(self.q.state, {})
        self.assertFalse(self.persona.last_reply)
        self.assertEqual(self.replies, [])
        self.assertEqual(self.ctx.get('memory').rows, [])
        # 失败不污染守卫：同样的文本下一次仍能通过 quality.guard
        self.assertEqual(self.q.guard('group:%s' % GROUP, '冒泡一句随便说说'), (True, 'ok'))

    def test_confirmed_send_commits_quality_and_emits_reply(self):
        self.ctl.set(str(GROUP), 'normal')
        self.ctx.provide('sender', lambda p, t: {'status': 'ok', 'retcode': 0,
                                                 'data': {'message_id': 3}})
        self.assertTrue(self.proactive.speak(GROUP))
        self.assertEqual(len(self.q.state['group:%s' % GROUP]['recent']), 1)
        self.assertTrue(self.persona.last_reply.get(self.key))
        self.assertEqual(len(self.replies), 1)
        self.assertEqual(self.replies[0]['why'], 'proactive')
        self.assertEqual(self.ctx.get('memory').rows[-1][2], 'assistant')

    def test_simulated_and_unknown_do_not_commit(self):
        self.ctl.set(str(GROUP), 'normal')
        for state in ('unknown', 'queued', 'simulated'):
            self.ctx.provide('sender', lambda p, t, s=state: delivery.make(s))
            self.assertFalse(self.proactive.speak(GROUP))
            self.assertEqual(self.q.state, {}, state)
            self.assertFalse(self.persona.last_reply, state)
            self.assertEqual(self.replies, [], state)

    def test_quality_blocked_proactive_not_sent(self):
        self.ctl.set(str(GROUP), 'normal')
        self.q.commit('group:%s' % GROUP, '冒泡一句随便说说')
        self.assertFalse(self.proactive.speak(GROUP))
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.q.state['group:%s' % GROUP]['recent']), 1)


if __name__ == '__main__':
    unittest.main()
