# -*- coding: utf-8 -*-
"""V10 F0-05 回归：统一发送确认契约、失败不误记送达、Shadow 隔离真实外发/管理/服务器操作。"""
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import delivery  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from core.plugin import Plugin  # noqa: E402
from plugins.autoreview import AutoReviewPlugin  # noqa: E402
from plugins.blacklist import BlacklistPlugin  # noqa: E402
from plugins.commands import CommandsPlugin  # noqa: E402
from plugins.dsh import DSHPlugin  # noqa: E402
from plugins.meme import MemePlugin  # noqa: E402
from plugins.morning import MorningPlugin  # noqa: E402
from plugins.observer import ObserverPlugin  # noqa: E402
from plugins.onebot import OneBotPlugin  # noqa: E402
from plugins.persona import PersonaPlugin  # noqa: E402
from plugins.proactive import ProactivePlugin  # noqa: E402
from plugins.shadow import ShadowPlugin  # noqa: E402

OWNER = 1000000002
GROUP = 2000000005


def base_cfg(tmp, **extra):
    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('persona.owner', OWNER)
    cfg.set('persona.groups', [GROUP])
    cfg.set('persona.names', ['测试角色甲'])
    cfg.set('persona.file', 'persona.md')
    cfg.set('onebot.receive', False)
    cfg.set('onebot.self_id', 99)
    cfg.set('quality.enforce', False)
    for key, value in extra.items():
        cfg.set(key, value)
    with open(os.path.join(tmp, 'persona.md'), 'w', encoding='utf-8') as handle:
        handle.write('你是测试角色甲，测试用。')
    return cfg


class FakeClient:
    def __init__(self, response=None, error=None):
        self.calls = []
        self.response = response
        self.error = error

    def call(self, action, payload=None):
        self.calls.append((action, payload))
        if self.error is not None:
            raise self.error
        if callable(self.response):
            return self.response(action, payload)
        return self.response


class Memory:
    """最小 memory 服务：记录写入，供 persona/早报测试使用。"""
    def __init__(self):
        self.rows = []

    def remember(self, kind, key, role, text, **kw):
        self.rows.append((kind, key, role, text))

    def history(self, kind, key, limit=10):
        return []


class DeliveryContractTests(unittest.TestCase):
    def test_gateway_states(self):
        cases = [
            ({'status': 'ok', 'retcode': 0, 'data': {'message_id': 11}}, 'confirmed', 11),
            ({'status': 'failed', 'retcode': 100, 'wording': 'bad'}, 'rejected', None),
            ({'status': 'ok', 'retcode': 100}, 'rejected', None),
            ({'status': 'async', 'retcode': 0}, 'queued', None),
            ({'status': 'async'}, 'queued', None),
            ({}, 'unknown', None),
            (None, 'unknown', None),
            ('', 'unknown', None),
            ('not json', 'unknown', None),
            ({'unexpected': 1}, 'unknown', None),
        ]
        for raw, expected, mid in cases:
            result = delivery.classify_gateway(raw)
            self.assertEqual(result['delivery'], expected, raw)
            self.assertEqual(result['confirmed'], expected == 'confirmed', raw)
            self.assertEqual(result['message_id'], mid, raw)
        for result in (delivery.classify_exception(TimeoutError('t')),
                       delivery.classify_exception(socket.timeout('t')),
                       delivery.classify_exception(json.JSONDecodeError('bad', 'x', 0))):
            self.assertEqual(result['delivery'], 'unknown')
            self.assertFalse(result['confirmed'])
        self.assertEqual(delivery.classify_exception(RuntimeError('boom'))['delivery'],
                         'rejected')

    def test_legacy_sender_compat_and_shadow(self):
        self.assertEqual(delivery.normalize_result(None)['delivery'], 'confirmed')
        self.assertEqual(delivery.normalize_result(True)['delivery'], 'confirmed')
        self.assertEqual(delivery.normalize_result(False)['delivery'], 'rejected')
        self.assertEqual(delivery.normalize_result({'status': 'failed', 'retcode': 1})['delivery'],
                         'rejected')
        self.assertTrue(delivery.retryable({'delivery': 'rejected'}))
        self.assertFalse(delivery.retryable({'delivery': 'unknown'}))

    def test_onebot_send_contract(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = AppContext(base_cfg(tmp.name))
        onebot = OneBotPlugin(ctx)
        onebot.setup()
        self.addCleanup(onebot.teardown)
        payload = {'kind': 'group', 'group_id': GROUP}

        onebot.client = FakeClient({'status': 'ok', 'retcode': 0, 'data': {'message_id': 5}})
        ok = onebot.send(payload, '成功')
        self.assertEqual(ok['delivery'], 'confirmed')
        self.assertEqual(ok['status'], 'ok')
        self.assertEqual(ok['message_id'], 5)

        onebot.client = FakeClient({'status': 'failed', 'retcode': 100})
        bad = onebot.send(payload, '失败')
        self.assertEqual(bad['delivery'], 'rejected')
        self.assertEqual(bad['status'], 'failed')

        onebot.client = FakeClient({'status': 'async'})
        self.assertEqual(onebot.send(payload, '异步')['delivery'], 'queued')

        for empty in ({}, None, ''):
            onebot.client = FakeClient(empty)
            got = onebot.send(payload, '空')
            self.assertEqual(got['delivery'], 'unknown', empty)
            self.assertFalse(got['confirmed'])

        onebot.client = FakeClient(error=TimeoutError('timeout'))
        timeout = onebot.send(payload, '超时')
        self.assertEqual(timeout['delivery'], 'unknown')
        self.assertEqual(timeout['reason'], 'timeout')

        onebot.client = FakeClient(error=RuntimeError('local'))
        self.assertEqual(onebot.send(payload, '异常')['delivery'], 'rejected')

    def test_plugin_reply_returns_contract(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = AppContext(base_cfg(tmp.name))
        ctx.provide('sender', lambda p, t: {'status': 'failed', 'retcode': 100})
        plugin = Plugin(ctx)
        result = plugin.reply({'kind': 'group', 'group_id': GROUP}, 'hi')
        self.assertEqual(result['delivery'], 'rejected')


class ShadowIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = base_cfg(self.tmp.name, **{'shadow.enabled': True})
        self.ctx = AppContext(self.cfg)
        self.client = FakeClient({'status': 'ok', 'retcode': 0, 'data': {'message_id': 1}})
        self.onebot = OneBotPlugin(self.ctx)
        self.onebot.setup()
        self.addCleanup(self.onebot.teardown)
        self.onebot.client = self.client
        self.real_sender_calls = []
        self.ctx.provide('sender', lambda p, t: self.real_sender_calls.append((p, t)) or
                         {'status': 'ok', 'retcode': 0})
        self.ctx.provide('onebot', self.onebot.client)
        self.shadow = ShadowPlugin(self.ctx)
        self.shadow.setup()
        self.addCleanup(self.shadow.teardown)

    def shadow_rows(self):
        try:
            with open(self.shadow.path, encoding='utf-8') as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except OSError:
            return []

    def test_delivery_send_and_external_are_simulated_with_zero_calls(self):
        result = delivery.send(self.ctx, {'kind': 'group', 'group_id': GROUP}, '你好')
        self.assertEqual(result['delivery'], 'simulated')
        self.assertEqual(result['status'], 'simulated')
        self.assertEqual(self.real_sender_calls, [])
        self.assertEqual(self.client.calls, [])

        sent = self.onebot.send({'kind': 'group', 'group_id': GROUP}, '你好')
        self.assertEqual(sent['delivery'], 'simulated')
        self.assertEqual(self.client.calls, [])

        ext = delivery.call_external(self.ctx, 'set_group_ban',
                                     {'group_id': GROUP, 'user_id': 7, 'duration': 60})
        self.assertEqual(ext['delivery'], 'simulated')
        self.assertEqual(self.client.calls, [])
        rows = self.shadow_rows()
        self.assertTrue(any(r.get('event') == 'simulated_external' and
                            r.get('action') == 'set_group_ban' for r in rows), rows)
        self.assertTrue(any(r.get('event') == 'send_blocked' for r in rows), rows)

    def test_persona_shadow_does_not_record_delivered(self):
        memory = Memory()
        self.ctx.provide('memory', memory)
        self.ctx.provide('llm', lambda *a, **k: '测试回复')
        self.ctx.provide('quality', type('Q', (), {'guard': lambda *a: (True, '')})())
        persona = PersonaPlugin(self.ctx)
        persona.setup()
        self.addCleanup(persona.teardown)
        payload = {'kind': 'group', 'group_id': GROUP, 'user_id': 7, 'self_id': 99,
                   'nickname': '甲', 'text': '测试角色甲在吗', 'at_me': True}
        self.assertIsNone(persona.reply(payload, 'at'))
        self.assertEqual(payload.get('_reply_outcome'), 'simulated')
        self.assertEqual(payload.get('_reply_delivery'), 'simulated')
        self.assertNotIn('_sent_text', payload)
        self.assertEqual(self.real_sender_calls, [])
        self.assertEqual(self.client.calls, [])
        self.assertFalse(persona.last_reply)
        self.assertFalse([row for row in memory.rows if row[2] == 'assistant'])
        self.assertEqual(persona.cognition.stats(persona._conv_key(payload)).get('sent', 0), 0)
        rows = self.shadow_rows()
        self.assertTrue(any(r.get('event') == 'would_reply' for r in rows), rows)

    def test_meme_shadow_zero_calls(self):
        os.makedirs(os.path.join(self.tmp.name, 'memes', '开心'), exist_ok=True)
        with open(os.path.join(self.tmp.name, 'memes', '开心', 'a.jpg'), 'wb') as handle:
            handle.write(b'\xff\xd8\xff\xd9')
        meme = MemePlugin(self.ctx)
        meme.setup()
        self.addCleanup(meme.teardown)
        self.assertFalse(meme.send({'kind': 'group', 'group_id': GROUP},
                                   os.path.join(self.tmp.name, 'memes', '开心', 'a.jpg')))
        self.assertEqual(self.client.calls, [])
        self.assertTrue(any(r.get('op') == 'meme' for r in self.shadow_rows()))

    def test_observer_and_blacklist_shadow_zero_calls(self):
        ctx = AppContext(base_cfg(self.tmp.name, **{'shadow.enabled': True}))
        client = FakeClient({'status': 'ok', 'retcode': 0, 'data': {'role': 'admin'}})
        ctx.provide('onebot', client)
        shadow = ShadowPlugin(ctx)
        shadow.setup()
        self.addCleanup(shadow.teardown)
        ctx.provide('blacklist', BlacklistPlugin.__new__(BlacklistPlugin))
        observer = ObserverPlugin.__new__(ObserverPlugin)
        observer.ctx = ctx
        import logging
        observer.logger = logging.getLogger('ciallo.test.observer')
        observer.owner = OWNER
        observer.window = 3600
        observer.punish = 'kick'
        observer.ban_seconds = 60
        observer._admin_cache = {}
        observer._is_admin = lambda gid: True
        sent = []
        ctx.provide('sender', lambda p, t: sent.append(t) or True)
        observer._punish({'kind': 'group', 'group_id': GROUP}, 7)
        self.assertEqual(client.calls, [])
        self.assertEqual(sent, [])
        self.assertTrue(any(r.get('action') == 'set_group_kick'
                            for r in self.shadow_rows()), self.shadow_rows())

    def test_blacklist_qq_block_shadow_zero_calls(self):
        ctx = AppContext(base_cfg(self.tmp.name, **{'shadow.enabled': True}))
        client = FakeClient({'status': 'ok', 'retcode': 0, 'data': [{'user_id': 123}]})
        ctx.provide('onebot', client)
        shadow = ShadowPlugin(ctx)
        shadow.setup()
        self.addCleanup(shadow.teardown)
        ctx.config.set('blacklist.qq_block', True)
        ctx.config.set('blacklist.file', os.path.join(self.tmp.name, 'blacklist.json'))
        bl = BlacklistPlugin(ctx)
        bl.setup()
        self.addCleanup(bl.teardown)
        ok, why = bl.qq_block(123)
        self.assertFalse(ok)
        self.assertIn('影子', why)
        self.assertEqual(client.calls, [])
        self.assertTrue(any(r.get('action') == 'delete_friend'
                            for r in self.shadow_rows()), self.shadow_rows())

    def test_dsh_shadow_zero_server_calls(self):
        ctx = AppContext(base_cfg(self.tmp.name, **{
            'shadow.enabled': True,
            'dsh.enabled': True,
            'dsh.bin': os.path.join(self.tmp.name, 'dsh-fake'),
            'dsh.workspace': self.tmp.name,
            'dsh.pending_file': os.path.join(self.tmp.name, 'pending.json'),
            'dsh.token_file': os.path.join(self.tmp.name, 'token.json'),
        }))
        with open(os.path.join(self.tmp.name, 'dsh-fake'), 'w') as handle:
            handle.write('#!/bin/sh\n')
        shadow = ShadowPlugin(ctx)
        shadow.setup()
        self.addCleanup(shadow.teardown)
        dsh = DSHPlugin(ctx)
        dsh.setup()
        self.addCleanup(dsh.teardown)
        with patch('plugins.dsh.subprocess.run',
                   side_effect=AssertionError('shadow must not execute')):
            result = dsh._run_task('危险任务')
            self.assertTrue(result.get('simulated'))
            self.assertIsNone(dsh.tool_run('危险任务').get('result'))
            rid, _code = dsh.elevate_request('rm -rf /')
            self.assertTrue(rid)
            self.assertFalse(os.path.exists(dsh.pending_file))
            out = dsh.cmd_token({'kind': 'private', 'user_id': OWNER,
                                 'forwards': []}, 'token')
            self.assertIn('影子', out)
        self.assertTrue(any(r.get('action') == 'dsh_run_task'
                            for r in self.shadow_rows()), self.shadow_rows())

    def test_reminder_and_morning_shadow_keep_state(self):
        ctx = AppContext(base_cfg(self.tmp.name, **{'shadow.enabled': True}))
        sent = []
        ctx.provide('sender', lambda p, t: sent.append(t) or True)
        shadow = ShadowPlugin(ctx)
        shadow.setup()
        self.addCleanup(shadow.teardown)
        commands = CommandsPlugin.__new__(CommandsPlugin)
        commands.ctx = ctx
        import logging
        commands.logger = logging.getLogger('ciallo.test.commands')
        commands.owner = OWNER
        commands.reminder_file = os.path.join(self.tmp.name, 'reminders.json')
        commands.reminders = [{'at': time.time() - 5, 'body': '喝水'}]
        commands.check_reminders()
        self.assertEqual(sent, [])
        self.assertEqual(len(commands.reminders), 1)
        self.assertEqual(commands.reminders[0].get('delivery'), 'simulated')
        # 第二次 tick 不会再重复模拟
        commands.check_reminders()
        self.assertEqual(len(commands.reminders), 1)

        morning = MorningPlugin.__new__(MorningPlugin)
        morning.ctx = ctx
        morning.logger = logging.getLogger('ciallo.test.morning')
        morning.enabled = True
        morning.owner = OWNER
        morning.at = '00:00'
        morning.end = '23:59'
        morning.done_day = ''
        morning.simulated_day = ''
        morning.unknown_day = ''
        morning.attempts = {}
        morning.key_file = ''
        morning.state_file = os.path.join(self.tmp.name, 'morning-state.json')
        with patch.object(morning, 'build', return_value='早报'):
            morning.tick()
        today = time.strftime('%Y-%m-%d')
        self.assertEqual(morning.done_day, '')
        self.assertEqual(morning.simulated_day, today)
        self.assertEqual(sent, [])
        with open(morning.state_file, encoding='utf-8') as handle:
            self.assertFalse(json.load(handle).get('day'))

        auto = AutoReviewPlugin.__new__(AutoReviewPlugin)
        auto.ctx = ctx
        auto.logger = logging.getLogger('ciallo.test.autoreview')
        auto.owner = str(OWNER)
        result = auto._push_result('评审')
        self.assertEqual(result['delivery'], 'simulated')
        self.assertFalse(auto._push('评审'))
        self.assertEqual(sent, [])


class FailureNotDeliveredTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ctx = AppContext(base_cfg(self.tmp.name))
        self.ctx.provide('quality', type('Q', (), {'guard': lambda *a: (True, '')})())

    def persona(self):
        memory = Memory()
        self.ctx.provide('memory', memory)
        self.ctx.provide('llm', lambda *a, **k: '测试回复')
        persona = PersonaPlugin(self.ctx)
        persona.setup()
        self.addCleanup(persona.teardown)
        return persona, memory

    def payload(self):
        return {'kind': 'group', 'group_id': GROUP, 'user_id': 7, 'self_id': 99,
                'nickname': '甲', 'text': '测试角色甲在吗', 'at_me': True}

    def test_persona_unconfirmed_not_recorded_for_all_failure_modes(self):
        responses = [
            {'status': 'failed', 'retcode': 100},
            {'status': 'async'},
            {},
            '',
        ]
        for response in responses:
            with self.subTest(response=response):
                self.ctx.provide('sender', lambda p, t, r=response: r)
                persona, memory = self.persona()
                item = self.payload()
                self.assertIsNone(persona.reply(item, 'at'))
                self.assertNotIn('_sent_text', item)
                self.assertFalse(persona.last_reply)
                self.assertFalse([row for row in memory.rows if row[2] == 'assistant'])
                self.assertEqual(persona.cognition.stats(persona._conv_key(item)).get('sent', 0), 0)

    def test_persona_timeout_unknown_not_recorded(self):
        def boom(p, t):
            raise TimeoutError('timeout')
        self.ctx.provide('sender', boom)
        persona, memory = self.persona()
        item = self.payload()
        self.assertIsNone(persona.reply(item, 'at'))
        self.assertEqual(item.get('_reply_outcome'), 'send_unknown')
        self.assertFalse(persona.last_reply)
        self.assertFalse([row for row in memory.rows if row[2] == 'assistant'])

    def test_persona_confirmed_records_delivered(self):
        self.ctx.provide('sender', lambda p, t: {'status': 'ok', 'retcode': 0,
                                                 'data': {'message_id': 77}})
        persona, memory = self.persona()
        item = self.payload()
        self.assertTrue(persona.reply(item, 'at'))
        self.assertEqual(item.get('_delivered_message_id'), 77)
        self.assertEqual(memory.rows[-1][2], 'assistant')
        self.assertTrue(persona.last_reply)

    def test_proactive_failure_not_marked(self):
        self.ctx.provide('sender', lambda p, t: {'status': 'failed', 'retcode': 100})
        self.ctx.provide('llm', lambda *a, **k: '冒泡一句')
        proactive = ProactivePlugin(self.ctx)
        proactive.enabled = True
        proactive.groups = [GROUP]
        proactive.hours = [0, 24]
        proactive.idle_seconds = 1
        proactive.cooldown = 0
        proactive.max_per_day = 3
        proactive.minutes_guard = 0
        proactive.last_seen = {GROUP: time.time() - 100}
        persona = type('P', (), {'enabled': False})()
        self.ctx.provide('persona', persona)
        self.ctx.provide('guard', None)
        self.ctx.provide('quality', None)
        proactive.ctx = self.ctx
        active = types_simple(active_groups=lambda: {GROUP})
        self.ctx.provide('persona', active)
        self.assertFalse(proactive._speak_reserved(GROUP, None, None, ('group', str(GROUP))))

    def test_meme_failure_returns_false(self):
        os.makedirs(os.path.join(self.tmp.name, 'memes', '开心'), exist_ok=True)
        path = os.path.join(self.tmp.name, 'memes', '开心', 'a.jpg')
        with open(path, 'wb') as handle:
            handle.write(b'\xff\xd8\xff\xd9')
        client = FakeClient({'status': 'failed', 'retcode': 100})
        self.ctx.provide('onebot', client)
        meme = MemePlugin(self.ctx)
        meme.setup()
        self.addCleanup(meme.teardown)
        self.assertFalse(meme.send({'kind': 'group', 'group_id': GROUP}, path))
        client.response = {'status': 'ok', 'retcode': 0, 'data': {'message_id': 1}}
        self.assertTrue(meme.send({'kind': 'group', 'group_id': GROUP}, path))
        client.response = {}
        self.assertFalse(meme.send({'kind': 'group', 'group_id': GROUP}, path))

    def test_reminder_rejected_retained_and_unknown_no_resend(self):
        sent = []
        state = {'response': {'status': 'failed', 'retcode': 100}}

        def sender(p, t):
            sent.append(t)
            return state['response']

        self.ctx.provide('sender', sender)
        commands = CommandsPlugin(self.ctx)
        commands.owner = OWNER
        commands.reminder_file = os.path.join(self.tmp.name, 'reminders.json')
        commands.reminders = [{'at': time.time() - 5, 'body': '喝水'}]
        commands.check_reminders()
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(commands.reminders), 1)
        self.assertEqual(commands.reminders[0].get('attempts'), 1)

        state['response'] = {'status': 'async'}
        before = len(sent)
        commands.check_reminders()
        self.assertEqual(len(sent), before + 1)
        self.assertEqual(len(commands.reminders), 1)
        self.assertEqual(commands.reminders[0].get('delivery'), 'queued')
        # unknown/queued 不再自动重发
        commands.check_reminders()
        self.assertEqual(len(sent), before + 1)
        self.assertEqual(len(commands.reminders), 1)

        # 明确拒绝有限重试后保留（不静默丢失）
        cmds2 = CommandsPlugin.__new__(CommandsPlugin)
        cmds2.ctx = self.ctx
        import logging
        cmds2.logger = logging.getLogger('ciallo.test.commands2')
        cmds2.owner = OWNER
        cmds2.reminder_file = os.path.join(self.tmp.name, 'reminders2.json')
        cmds2.reminders = [{'at': time.time() - 5, 'body': '吃药'}]
        self.ctx.provide('sender', lambda p, t: {'status': 'failed', 'retcode': 100})
        for _ in range(7):
            cmds2.check_reminders()
        self.assertEqual(len(cmds2.reminders), 1)
        self.assertEqual(cmds2.reminders[0].get('delivery'), 'failed')

    def test_reminder_confirmed_removed(self):
        self.ctx.provide('sender', lambda p, t: {'status': 'ok', 'retcode': 0})
        commands = CommandsPlugin(self.ctx)
        commands.owner = OWNER
        commands.reminder_file = os.path.join(self.tmp.name, 'reminders.json')
        commands.reminders = [{'at': time.time() - 5, 'body': '喝水'}]
        commands.check_reminders()
        self.assertEqual(commands.reminders, [])

    def morning(self, response):
        self.ctx.provide('sender', lambda p, t: response)
        morning = MorningPlugin(self.ctx)
        morning.enabled = True
        morning.owner = OWNER
        morning.at = '00:00'
        morning.end = '23:59'
        morning.done_day = ''
        morning.simulated_day = ''
        morning.unknown_day = ''
        morning.attempts = {}
        morning.key_file = ''
        morning.state_file = os.path.join(self.tmp.name, 'morning-state.json')
        self.addCleanup(morning.teardown)
        return morning

    def test_morning_failure_not_marked_complete(self):
        today = time.strftime('%Y-%m-%d')
        for response in ({'status': 'failed', 'retcode': 100}, {'status': 'async'}, {}):
            with self.subTest(response=response):
                if os.path.exists(os.path.join(self.tmp.name, 'morning-state.json')):
                    os.unlink(os.path.join(self.tmp.name, 'morning-state.json'))
                morning = self.morning(response)
                with patch.object(morning, 'build', return_value='早报'):
                    morning.tick()
                self.assertEqual(morning.done_day, '')
                self.assertFalse(morning.load_state() == today)
                if response == {'status': 'failed', 'retcode': 100}:
                    # 明确拒绝可有限重试，但不算当天已完成
                    self.assertEqual(morning.unknown_day, '')
                    self.assertTrue(morning.should_send(time.localtime()))
                else:
                    # 异步/未知：不自动重发也不算完成
                    self.assertFalse(morning.should_send(time.localtime()))

    def test_morning_rejected_retries_then_stops(self):
        morning = self.morning({'status': 'failed', 'retcode': 100})
        with patch.object(morning, 'build', return_value='早报'):
            for _ in range(3):
                morning.tick()
        self.assertEqual(morning.attempts.get('n'), 3)
        self.assertEqual(morning.done_day, '')
        self.assertTrue(morning.unknown_day)
        with patch.object(morning, 'build', return_value='早报'), \
                patch.object(FakeClient, 'call') as call:
            morning.tick()
        self.assertFalse(call.called)

    def test_morning_confirmed_marks_complete(self):
        today = time.strftime('%Y-%m-%d')
        morning = self.morning({'status': 'ok', 'retcode': 0})
        with patch.object(morning, 'build', return_value='早报'):
            morning.tick()
        self.assertEqual(morning.done_day, today)
        self.assertEqual(morning.load_state(), today)
        self.assertFalse(morning.should_send(time.localtime()))

    def test_autoreview_push_failure_not_success(self):
        import logging
        sent = []
        state = {'response': {'status': 'failed', 'retcode': 100}}
        self.ctx.provide('sender', lambda p, t: sent.append(t) or state['response'])
        auto = AutoReviewPlugin.__new__(AutoReviewPlugin)
        auto.ctx = self.ctx
        auto.logger = logging.getLogger('ciallo.test.autoreview2')
        auto.owner = str(OWNER)
        auto.state = {'pending_push': '评审内容'}
        auto.state_path = os.path.join(self.tmp.name, 'autoreview.json')
        self.assertFalse(auto._push('评审内容'))
        auto._flush_pending()
        self.assertEqual(auto.state.get('pending_push'), '评审内容')
        self.assertEqual(len(sent), 2)

        state['response'] = {'status': 'async'}
        auto._flush_pending()
        self.assertNotIn('pending_push', auto.state)
        self.assertEqual(len(sent), 3)
        auto._flush_pending()
        self.assertEqual(len(sent), 3)

        state['response'] = {'status': 'ok', 'retcode': 0}
        auto.state['pending_push'] = '评审内容'
        auto._flush_pending()
        self.assertNotIn('pending_push', auto.state)


def types_simple(**kwargs):
    return type('Simple', (), kwargs)()


if __name__ == '__main__':
    unittest.main()
