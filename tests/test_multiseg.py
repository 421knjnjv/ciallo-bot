# -*- coding: utf-8 -*-
"""截断续写 + 分段发送（finish_reason=length）回归。"""
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.agent import Agent  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from core.tools import Tool, ToolRegistry  # noqa: E402
from plugins.llm import LLMPlugin  # noqa: E402
from plugins.persona import PersonaPlugin  # noqa: E402
from plugins.persona.delivery import split_segments  # noqa: E402

OWNER = 1000000002
GROUP = 2000000005


def make_cfg(tmp, **extra):
    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('persona.owner', OWNER)
    cfg.set('persona.groups', [GROUP])
    cfg.set('persona.names', ['测试角色'])
    cfg.set('onebot.receive', False)
    cfg.set('onebot.self_id', 99)
    cfg.set('quality.enforce', False)
    for key, value in extra.items():
        cfg.set(key, value)
    return cfg


class Memory:
    def __init__(self):
        self.rows = []

    def remember(self, kind, key, role, text, **kw):
        self.rows.append((kind, key, role, text))

    def history(self, kind, key, limit=10):
        return []

    def summary(self, kind, key):
        return ''

    def prompt_block(self, kind, key, query=None):
        return ''


class Quality:
    def __init__(self):
        self.commits = []

    def guard(self, key, text):
        return True, 'ok'

    def commit(self, key, text):
        self.commits.append((key, text))


class Reviews:
    def __init__(self):
        self.records = []

    def record(self, payload, text, why='', context=None, snapshot=None, **kw):
        self.records.append(text)
        return 'rid-%d' % len(self.records)


class Recorder:
    def __init__(self):
        self.errors = []
        self.warnings = []
        self.infos = []

    def error(self, msg, *a):
        self.errors.append(msg % a if a else msg)

    def warning(self, msg, *a):
        self.warnings.append(msg % a if a else msg)

    def info(self, msg, *a):
        self.infos.append(msg % a if a else msg)

    def debug(self, *a, **k):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sent = []
        self.sender_calls = []
        self.memory = Memory()
        self.quality = Quality()
        self.reviews = Reviews()
        self.replies = []

    def build(self, llm, sender=None, complete=None, **cfg_extra):
        self.sent = []
        self.sender_calls = []
        self.memory = Memory()
        self.quality = Quality()
        self.reviews = Reviews()
        self.replies = []
        cfg = make_cfg(self.tmp.name, **cfg_extra)
        self.ctx = AppContext(cfg)
        self.ctx.provide('memory', self.memory)
        self.ctx.provide('quality', self.quality)
        self.ctx.provide('reviews', self.reviews)
        self.ctx.bus.on('reply', lambda data: self.replies.append(data))

        def default_sender(payload, text):
            self.sender_calls.append(text)
            self.sent.append(text)
            return {'status': 'ok', 'retcode': 0,
                    'data': {'message_id': 100 + len(self.sent)}}

        self.ctx.provide('sender', sender or default_sender)
        self.ctx.provide('llm', llm)
        if complete is not None:
            self.ctx.provide('llm:complete', complete)
        self.persona = PersonaPlugin(self.ctx)
        self.persona.setup()
        self.addCleanup(self.persona.teardown)
        self.persona.logger = Recorder()
        return self.persona

    def payload(self, text='测试角色帮我画个图', **kw):
        base = {'kind': 'group', 'group_id': GROUP, 'user_id': 7, 'self_id': 99,
                'nickname': '甲', 'text': text, 'at_me': True}
        base.update(kw)
        return base


class SplitTests(unittest.TestCase):
    def test_split_preserves_every_character(self):
        samples = [
            '你好世界',
            '第一段。\n\n第二段内容。\n\n第三段。',
            '```svg\n<svg><rect width="10"/></svg>\n```\n下面说明文字',
            'line1\nline2\nline3\nline4',
            'a' * 50,
            '句子一。句子二！句子三？句子四；句子五',
        ]
        for text in samples:
            for limit in (5, 8, 12, 20, 33):
                parts = split_segments(text, limit)
                self.assertEqual(''.join(parts), text, (text, limit, parts))
                if text:
                    self.assertTrue(all(len(p) <= limit for p in parts), (text, limit, parts))
                    self.assertEqual(len([p for p in parts if not p]), 0)

    def test_split_prefers_natural_boundaries(self):
        text = '第一段内容。\n\n第二段内容很长很长。'
        parts = split_segments(text, 10)
        self.assertEqual(parts[0], '第一段内容。\n\n')
        code = '```svg\n<a/>\n```\n后续说明'
        parts = split_segments(code, 12)
        self.assertTrue(parts[0].endswith('```\n') or parts[0].endswith('\n'), parts)
        short = split_segments('短回复', 8000)
        self.assertEqual(short, ['短回复'])


class ContinuationTests(Base):
    def test_two_segment_continuation_sends_full_text(self):
        first = '第一段内容第一段内容第一段内容'
        second = '第二段内容第二段内容第二段内容'
        script = [
            {'content': first, 'finish_reason': 'length'},
            {'content': second, 'finish_reason': 'stop'},
        ]
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            return script.pop(0)

        persona = self.build(llm, **{'persona.send_segment_chars': 20})
        payload = self.payload()
        result = persona.reply(payload, 'at')
        full = first + second
        self.assertEqual(result, full)
        self.assertEqual(len(calls), 2)
        # 续写请求 = 原 messages + assistant 已生成部分 + 续写指令
        cont = calls[1]
        self.assertEqual(cont[-2], {'role': 'assistant', 'content': first})
        self.assertEqual(cont[-1]['role'], 'user')
        self.assertIn('不要重复', cont[-1]['content'])
        # 分段发送：拼接等于完整文本，每条都不超过上限，无重复
        self.assertGreater(len(self.sent), 1)
        self.assertEqual(''.join(self.sent), full)
        self.assertTrue(all(len(s) <= 20 for s in self.sent))
        self.assertEqual(payload.get('_reply_delivery'), 'confirmed')
        self.assertEqual(payload['_delivery_segments'],
                         {'sent': len(self.sent), 'total': len(self.sent)})
        self.assertEqual(len(payload['_delivered_message_ids']), len(self.sent))
        # 整体只提交一次：质量/审核/记忆各一次，回复事件一次
        self.assertEqual(len(self.quality.commits), 1)
        self.assertEqual(self.quality.commits[0][1], full)
        self.assertEqual(self.reviews.records, [full])
        assistant_rows = [r for r in self.memory.rows if r[2] == 'assistant']
        self.assertEqual(len(assistant_rows), 1)
        self.assertEqual(assistant_rows[0][3], full)
        self.assertEqual(len(self.replies), 1)
        self.assertEqual(self.replies[0]['text'], full)
        self.assertEqual(persona._get_continuation_info()['segments'], 1)
        # 单次有效回复计量：整轮分段发送只计一次
        self.assertEqual(self.ctx.meter.snapshot()['effective_replies'], 1)

    def test_three_segment_continuation_no_duplicates(self):
        pieces = ['AAA第一段内容', 'BBB第二段内容', 'CCC第三段内容', 'DDD结尾']
        script = [{'content': pieces[0], 'finish_reason': 'length'},
                  {'content': pieces[1], 'finish_reason': 'length'},
                  {'content': pieces[2], 'finish_reason': 'length'},
                  {'content': pieces[3], 'finish_reason': 'stop'}]
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            return script.pop(0)

        persona = self.build(llm, **{'persona.send_segment_chars': 15})
        payload = self.payload()
        result = persona.reply(payload, 'at')
        full = ''.join(pieces)
        self.assertEqual(result, full)
        self.assertEqual(len(calls), 4)
        self.assertEqual(''.join(self.sent), full)
        self.assertGreater(len(self.sent), 1)
        # 无重复：每段内容只出现一次
        for piece in pieces:
            self.assertEqual(full.count(piece), 1)
        self.assertEqual(persona._get_finish_reason(), 'length')
        info = persona._get_continuation_info()
        self.assertEqual(info['segments'], 3)
        self.assertEqual(info['stop'], 'completed')
        self.assertEqual(len(self.quality.commits), 1)
        self.assertEqual(len(self.reviews.records), 1)
        self.assertEqual(len(self.memory.rows), 1)

    def test_max_segments_stops(self):
        script = [{'content': '段%d内容' % i, 'finish_reason': 'length'} for i in range(4)]
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            return script.pop(0)

        persona = self.build(llm, **{'persona.continuation_max_segments': 2,
                                     'persona.send_segment_chars': 8})
        payload = self.payload()
        result = persona.reply(payload, 'at')
        self.assertEqual(len(calls), 3)   # 首轮 + 2 段续写
        self.assertEqual(result, '段0内容' + '段1内容' + '段2内容')
        self.assertEqual(persona._get_continuation_info()['stop'], 'max_segments')
        self.assertEqual(''.join(self.sent), result)

    def test_max_chars_stops_and_keeps_existing(self):
        script = [{'content': '一' * 10, 'finish_reason': 'length'},
                  {'content': '二' * 20, 'finish_reason': 'stop'}]
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            return script.pop(0)

        persona = self.build(llm, **{'persona.continuation_max_chars': 25,
                                     'persona.send_segment_chars': 6})
        payload = self.payload()
        result = persona.reply(payload, 'at')
        self.assertEqual(len(calls), 2)
        self.assertEqual(result, '一' * 10)     # 超限整段不追加
        self.assertEqual(persona._get_continuation_info()['stop'], 'max_chars')
        self.assertEqual(''.join(self.sent), '一' * 10)
        # 初始内容本身已超总上限：不再续写
        calls.clear()
        script[:] = [{'content': '三' * 30, 'finish_reason': 'length'}]
        persona2 = self.build(llm, **{'persona.continuation_max_chars': 25,
                                      'persona.send_segment_chars': 8})
        payload2 = self.payload()
        result2 = persona2.reply(payload2, 'at')
        self.assertEqual(len(calls), 1)
        self.assertEqual(result2, '三' * 30)
        self.assertEqual(persona2._get_continuation_info()['stop'], 'max_chars')

    def test_duplicate_empty_error_segments_stop(self):
        base_text = '这是一段被截断的比较长的前缀内容'
        cases = [
            ({'content': base_text[-8:], 'finish_reason': 'stop'}, 'duplicate'),
            ({'content': base_text, 'finish_reason': 'stop'}, 'duplicate'),
            ({'content': '   ', 'finish_reason': 'length'}, 'empty_segment'),
            (RuntimeError('boom'), 'error'),
        ]
        for item, stop in cases:
            with self.subTest(stop=stop):
                script = [{'content': base_text, 'finish_reason': 'length'}, item]

                def llm(messages, **kw):
                    nxt = script.pop(0)
                    if isinstance(nxt, BaseException):
                        raise nxt
                    return nxt

                persona = self.build(llm, **{'persona.send_segment_chars': 10})
                payload = self.payload()
                result = persona.reply(payload, 'at')
                self.assertEqual(result, base_text)
                self.assertEqual(persona._get_continuation_info()['stop'], stop)
                self.assertEqual(''.join(self.sent), base_text)

    def test_short_reply_stays_single_message(self):
        long_but_complete = '完整回复。' * 15
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            return {'content': long_but_complete, 'finish_reason': 'stop'}

        persona = self.build(llm, **{'persona.send_segment_chars': 10})
        payload = self.payload()
        result = persona.reply(payload, 'at')
        self.assertEqual(result, long_but_complete)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sent, [long_but_complete])
        self.assertNotIn('_delivery_segments', payload)
        self.assertEqual(payload['_delivered_message_id'], 101)

    def test_llm_complete_service_used(self):
        pieces = ['第一段被截断', '剩余第二段']
        complete_calls = []
        llm_calls = []

        def llm(messages, **kw):
            llm_calls.append(messages)
            return '不应走到旧 llm'

        def complete(messages, **kw):
            complete_calls.append(messages)
            content, finish = pieces[0], 'length'
            if len(complete_calls) > 1:
                content, finish = pieces[1], 'stop'
            return {'content': content, 'finish_reason': finish, 'message': {'content': content}}

        persona = self.build(llm, complete=complete,
                             **{'persona.send_segment_chars': 6})
        payload = self.payload()
        result = persona.reply(payload, 'at')
        self.assertEqual(result, ''.join(pieces))
        self.assertEqual(llm_calls, [])
        self.assertEqual(len(complete_calls), 2)
        # 续写请求同样带原 messages + assistant 已生成部分 + 续写指令
        self.assertEqual(complete_calls[1][-2],
                         {'role': 'assistant', 'content': pieces[0]})
        self.assertIn('从断点', complete_calls[1][-1]['content'])


class SilentAndFailureTests(Base):
    def test_silent_marker_still_blocked(self):
        for finish in ('length', 'stop'):
            with self.subTest(finish=finish):
                calls = []

                def llm(messages, **kw):
                    calls.append(1)
                    return {'content': ' <SiLeNt> ', 'finish_reason': finish}

                persona = self.build(llm)
                payload = self.payload('测试角色在吗')
                self.assertIsNone(persona.reply(payload, 'at'))
                self.assertEqual(payload['_reply_outcome'], 'silent')
                self.assertEqual(self.sent, [])
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(self.quality.commits), 0)

    def test_segment_send_failure_stops_and_records(self):
        def sender(payload, text):
            self.sender_calls.append(text)
            if len(self.sender_calls) == 1:
                self.sent.append(text)
                return {'status': 'ok', 'retcode': 0, 'data': {'message_id': 1}}
            return {'status': 'failed', 'retcode': 100, 'wording': 'bad'}

        script = [
            {'content': '第一段内容第一段内容', 'finish_reason': 'length'},
            {'content': '第二段内容第二段内容', 'finish_reason': 'stop'},
        ]

        def llm(messages, **kw):
            return script.pop(0)

        persona = self.build(llm, sender=sender, **{'persona.send_segment_chars': 10})
        payload = self.payload()
        result = persona.reply(payload, 'at')
        self.assertIsNone(result)
        # 第一段成功后第二段失败 → 后续段不再发送
        self.assertEqual(len(self.sender_calls), 2)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(payload['_reply_outcome'], 'send_failed')
        self.assertEqual(payload['_reply_delivery'], 'partial')
        self.assertEqual(payload['_delivery_failure'], 'rejected')
        expected_total = len(split_segments('第一段内容第一段内容第二段内容第二段内容', 10))
        self.assertEqual(payload['_delivery_segments'], {'sent': 1, 'total': expected_total})
        self.assertTrue(any('分段发送未确认' in e for e in persona.logger.errors),
                        persona.logger.errors)
        self.assertEqual(payload['_delivered_message_id'], 1)
        self.assertEqual(payload['_delivered_message_ids'], [1])
        self.assertEqual([t for _key, t in self.quality.commits], self.sent)
        self.assertEqual(self.reviews.records, self.sent)
        self.assertEqual([r[3] for r in self.memory.rows if r[2] == 'assistant'], self.sent)
        self.assertEqual(self.replies, [])  # 部分投递不触发完整回复订阅者。
        self.assertEqual(self.ctx.meter.snapshot()['effective_replies'], 1)

    def test_tool_calls_finish_reason_length_not_executed(self):
        executed = []
        registry = ToolRegistry()
        registry.register(Tool('echo', '回显', {'type': 'object', 'properties': {}},
                               lambda **kw: executed.append(1) or {'ok': True, 'result': 'x'}))

        def fake_llm(messages, specs, **kw):
            return {'content': '半截', 'finish_reason': 'length',
                    'tool_calls': [{'id': 'c1', 'function': {
                        'name': 'echo', 'arguments': '{}'}}]}

        text, trace = Agent(fake_llm, registry, max_steps=3).run(
            [{'role': 'user', 'content': 'x'}], allowed={'echo'})
        self.assertEqual(executed, [])
        self.assertEqual(trace, [])
        self.assertEqual(text, '半截')

    def test_tool_path_unaffected_and_persona_skips_continuation(self):
        executed = []

        def fake_chat(messages, specs, **kw):
            if not executed:
                return {'content': '', 'tool_calls': [{'id': 'c1', 'function': {
                    'name': 'echo', 'arguments': '{"text": "你好"}'}}], 'finish_reason': 'stop'}
            return {'content': '处理完了', 'finish_reason': 'stop'}

        persona = self.build(lambda *a, **k: '不应走纯文本路径')
        persona.ctx.provide('llm:tools', fake_chat)
        persona.ctx.tools.register(Tool('echo', '回显', {'type': 'object', 'properties': {}},
                                        lambda text='': executed.append(text) or
                                        {'ok': True, 'result': 'echo:' + text},
                                        danger='low'))
        persona.agent = None
        payload = self.payload('测试角色用工具')
        result = persona.reply(payload, 'at')
        self.assertEqual(executed, ['你好'])
        self.assertEqual(result, '处理完了')
        self.assertEqual(self.sent, ['处理完了'])

        # 工具调用被截断：不得执行，也不得续写
        truncated = {'content': '', 'finish_reason': 'length',
                     'tool_calls': [{'id': 'c2', 'function': {
                         'name': 'echo', 'arguments': '{"text": "半"}'}}]}
        persona2 = self.build(lambda *a, **k: '不应被调用')
        persona2.ctx.provide('llm:tools', lambda *a, **k: truncated)
        executed.clear()
        persona2.ctx.tools.register(Tool('echo', '回显', {'type': 'object', 'properties': {}},
                                         lambda text='': executed.append(text) or {'ok': True},
                                         danger='low'))
        persona2.agent = None
        payload2 = self.payload('测试角色用工具')
        person2 = self.persona
        self.addCleanup(person2.teardown)
        self.assertIsNone(persona2.reply(payload2, 'at'))
        self.assertEqual(executed, [])
        self.assertEqual(self.sent, [])
        self.assertEqual(payload2['_reply_outcome'], 'empty')


class ContinuationBoundaryTests(Base):
    def test_tool_evidence_preserved_without_replaying_tool(self):
        seen, executed = [], []
        marker = 'SYNTHETIC_TOOL_EVIDENCE'
        def complete(messages, **kw):
            seen.append(messages)
            return {'content': '后续部分。', 'finish_reason': 'stop'}
        def tool_chat(messages, specs, **kw):
            if not executed:
                return {'content': '', 'finish_reason': 'tool_calls', 'tool_calls': [
                    {'id': 'fixture', 'function': {'name': 'fixture_read', 'arguments': '{}'}}]}
            self.assertIn(marker, str(messages))
            return {'content': '前半部分。', 'finish_reason': 'length'}
        host = self.build(complete, complete=complete)
        host.ctx.provide('llm:tools', tool_chat)
        host.ctx.tools.register(Tool('fixture_read', '合成测试', {'type': 'object', 'properties': {}},
                                    lambda: executed.append(1) or {'ok': True, 'result': marker},
                                    danger='low'))
        text, trace = host.generate([{'role': 'user', 'content': '检查记录'}], 'group')
        self.assertEqual(text, '前半部分。后续部分。')
        self.assertEqual(len(executed), 1)
        self.assertEqual(len(trace), 1)
        self.assertEqual(len(seen), 1)
        self.assertTrue(any(m.get('role') == 'tool' and marker in m.get('content', '')
                            for m in seen[0]))

    def test_continuation_stops_when_tool_evidence_would_be_removed(self):
        calls = []
        host = self.build(lambda *a, **k: calls.append(1) or '不应调用')
        messages = [{'role': 'user', 'content': '检查记录'},
                    {'role': 'assistant', 'content': '', 'tool_calls': [
                        {'id': 'fixture', 'function': {'name': 'fixture_read', 'arguments': '{}'}}]},
                    {'role': 'tool', 'tool_call_id': 'fixture', 'content': '合成工具证据'}]
        with patch.object(host, '_fit_model_messages', return_value=messages[:1]):
            text, info = host._continue_if_truncated(messages, '已有内容', 'length')
        self.assertEqual(text, '已有内容')
        self.assertEqual(info['stop'], 'budget_exceeded')
        self.assertEqual(calls, [])

    def test_partial_delivery_excluded_from_automatic_review(self):
        from plugins.autoreview import AutoReviewPlugin
        self.assertTrue(AutoReviewPlugin._is_partial_delivery(
            {'snapshot': {'delivery': 'partial'}, 'trigger': 'at'}))
        self.assertTrue(AutoReviewPlugin._is_partial_delivery({'trigger': 'at:partial_delivery'}))
        self.assertFalse(AutoReviewPlugin._is_partial_delivery(
            {'snapshot': {'delivery': 'confirmed'}, 'trigger': 'at'}))

    def test_truncated_tool_nonempty_text_does_not_claim_success(self):
        executed, continued = [], []
        host = self.build(lambda *a, **k: continued.append(1) or '错误续写')
        host.ctx.provide('llm:tools', lambda *a, **k: {
            'content': '检查已经完成，结果正常。', 'finish_reason': 'length',
            'tool_calls': [{'id': 'c', 'function': {'name': 'fixture_read', 'arguments': '{}'}}]})
        host.ctx.tools.register(Tool('fixture_read', '合成测试', {'type': 'object', 'properties': {}},
                                     lambda: executed.append(1) or {'ok': True}, danger='low'))
        result = host.reply(self.payload('测试角色检查模拟文件'), 'at')
        self.assertEqual(executed, [])
        self.assertEqual(continued, [])
        self.assertIn('未执行', result)
        self.assertNotIn('结果正常', result)

    def test_raw_whitespace_preserves_code_across_model_chunks(self):
        # 真接口保留 raw message，即使兼容字段 content 已被 strip。
        script = [
            {'content': 'x = 1', 'message': {'content': 'x = 1\n'}, 'finish_reason': 'length'},
            {'content': 'y = 2', 'message': {'content': 'y = 2\n'}, 'finish_reason': 'stop'},
        ]
        host = self.build(lambda messages, **kw: script.pop(0))
        result, _ = host.generate([{'role': 'user', 'content': '写代码'}], 'group')
        self.assertEqual(result, 'x = 1\ny = 2\n')
        compile(result, '<fixture>', 'exec')
        script[:] = [
            {'content': 'if True:\n', 'finish_reason': 'length'},
            {'content': '    x = 1\n', 'finish_reason': 'stop'},
        ]
        result, _ = host.generate([{'role': 'user', 'content': '写代码'}], 'group')
        self.assertEqual(result, 'if True:\n    x = 1\n')
        compile(result, '<fixture>', 'exec')

    def test_overlap_retains_new_suffix(self):
        prefix = '这是一段被截断的比较长的前缀内容'
        for piece in (prefix[-8:] + '继续内容', prefix + '继续内容'):
            script = [{'content': prefix, 'finish_reason': 'length'},
                      {'content': piece, 'finish_reason': 'stop'}]
            host = self.build(lambda messages, **kw: script.pop(0))
            result, _ = host.generate([{'role': 'user', 'content': '长回复'}], 'group')
            self.assertEqual(result, prefix + '继续内容')
            self.assertEqual(host._get_continuation_info()['stop'], 'completed')

    def test_group_off_mid_delivery_stops_and_commits_only_prefix(self):
        from plugins.groupctl import GroupControlPlugin
        frames = [{'content': '第一段内容第一段内容', 'finish_reason': 'length'},
                  {'content': '第二段内容第二段内容', 'finish_reason': 'stop'}]
        def sender(payload, text):
            self.sent.append(text)
            ctl.set(GROUP, 'off')
            return {'status': 'ok', 'retcode': 0, 'data': {'message_id': 101}}
        host = self.build(lambda messages, **kw: frames.pop(0), sender=sender,
                          **{'persona.send_segment_chars': 10})
        ctl = GroupControlPlugin(host.ctx)
        ctl.setup()
        payload = self.payload()
        self.assertIsNone(host.reply(payload, 'at'))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(ctl.mode(GROUP), 'off')
        self.assertEqual(payload['_reply_delivery'], 'partial')
        self.assertEqual(payload['_delivery_failure'], 'disabled')
        self.assertEqual(payload['_delivered_message_ids'], [101])
        self.assertEqual([r[3] for r in self.memory.rows if r[2] == 'assistant'], self.sent)
        self.assertEqual(self.reviews.records, self.sent)
        self.assertEqual(self.replies, [])

    def test_unknown_mid_delivery_records_prefix_never_retries(self):
        frames = [{'content': '第一段内容第一段内容', 'finish_reason': 'length'},
                  {'content': '第二段内容第二段内容', 'finish_reason': 'stop'}]
        def sender(payload, text):
            self.sender_calls.append(text)
            if len(self.sender_calls) == 1:
                self.sent.append(text)
                return {'status': 'ok', 'retcode': 0, 'data': {'message_id': 101}}
            raise TimeoutError('synthetic unknown')
        host = self.build(lambda messages, **kw: frames.pop(0), sender=sender,
                          **{'persona.send_segment_chars': 10})
        payload = self.payload()
        self.assertIsNone(host.reply(payload, 'at'))
        self.assertEqual(len(self.sender_calls), 2)
        self.assertEqual(payload['_reply_delivery'], 'partial')
        self.assertEqual(payload['_delivery_failure'], 'unknown')
        self.assertEqual(payload['_delivered_message_ids'], [101])
        self.assertEqual([r[3] for r in self.memory.rows if r[2] == 'assistant'], self.sent)

    def test_segment_limit_prevents_flood(self):
        host = self.build(lambda messages, **kw: {'content': '甲'*40, 'finish_reason': 'length'},
                          **{'persona.send_segment_chars': 1, 'persona.continuation_max_segments': 0})
        payload = self.payload()
        self.assertIsNone(host.reply(payload, 'at'))
        self.assertEqual(payload.get('_delivery_failure'), 'segment_limit')
        self.assertEqual(self.sent, [])


class LlmExposeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config(os.path.join(self.tmp.name, 'c.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        self.ctx = AppContext(cfg)
        self.llm = LLMPlugin(self.ctx)
        self.llm.setup()
        self.payloads = []
        choice = {'message': {'content': ' 片段 ',
                              'tool_calls': [{'id': 't', 'function': {
                                  'name': 'x', 'arguments': '{}'}}]},
                  'finish_reason': 'length'}
        self.llm.call = lambda payload, **kw: self.payloads.append(payload) or {
            'choices': [choice], 'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}

    def test_chat_compat_and_finish_reason_exposed(self):
        # chat() 仍只返回字符串（兼容现有调用方）
        self.assertEqual(self.llm.chat([{'role': 'user', 'content': 'hi'}]), '片段')
        # chat_with_tools 仍返回 message dict，附带 finish_reason
        message = self.llm.chat_with_tools([{'role': 'user', 'content': 'hi'}], [])
        self.assertEqual(message.get('content'), ' 片段 ')
        self.assertEqual(message.get('finish_reason'), 'length')
        self.assertTrue(message.get('tool_calls'))
        # chat_complete 返回 finish_reason 与内容
        got = self.llm.chat_complete([{'role': 'user', 'content': 'hi'}])
        self.assertEqual(got['content'], '片段')
        self.assertEqual(got['finish_reason'], 'length')
        # 所有请求沿用配置的 max_tokens，没有额外覆盖
        self.assertTrue(all(p.get('max_tokens') == 600 for p in self.payloads),
                        [p.get('max_tokens') for p in self.payloads])

    def test_services_exposed(self):
        complete = self.ctx.get('llm:complete')
        self.assertIs(complete.__self__, self.llm)
        self.assertIs(complete.__func__, LLMPlugin.chat_complete)
        old = self.ctx.get('llm')
        self.assertIs(old.__self__, self.llm)
        self.assertIs(old.__func__, LLMPlugin.chat)
        self.assertEqual(getattr(self.llm.chat_complete, 'meter_kind', None), 'chat')


if __name__ == '__main__':
    unittest.main()
