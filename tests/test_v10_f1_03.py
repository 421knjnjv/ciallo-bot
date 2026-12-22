# -*- coding: utf-8 -*-
"""V10 F1-03 回归：全局模型调用计量、时限与降级。

覆盖：
  · 按轮（turn_id）追踪模型请求数、工具调用数、Token、耗时、成功/失败/未知用量；
  · 未知用量单独统计，不当成 0 Token；
  · 统一超时：LLMPlugin 按类别默认超时 + 上限约束，超时/失败/繁忙分别计数；
  · 每轮请求数/时长上限触发 TaskBusy 降级；
  · 搜索显式/自动分别计量并共享日上限；
  · 后台模型请求占比、自动重试放大率、单次有效回复平均 Token；
  · 统计快照不含消息正文/密钥/URL 等敏感内容；
  · usage 报表展示未知用量。
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import media_trace, taskctx  # noqa: E402
from core.agent import Agent  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from core.model_meter import ModelMeter, extract_usage  # noqa: E402
from core.tasks import TaskBusy  # noqa: E402
from plugins.llm import LLMPlugin  # noqa: E402
from plugins.usage import UsagePlugin  # noqa: E402
from plugins.websearch import WebSearchPlugin  # noqa: E402


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode('utf-8')

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Ctx:
    """最小上下文：提供 config/tasks/meter/bus，供 WebSearchPlugin 等独立测试。"""

    def __init__(self, tmp):
        self.config = Config(os.path.join(tmp, 'config.json'), {})
        self.meter = ModelMeter(self.config)
        self.services = {}
        self.tasks = AppContext(self.config).tasks

    def get(self, name, default=None):
        return self.services.get(name, default)

    def provide(self, name, obj):
        self.services[name] = obj


def _hold_gate(gate):
    ready = threading.Event()
    release = threading.Event()

    def run():
        if gate.acquire(timeout=1.0, background=False):
            ready.set()
            release.wait(5)
            gate.release(background=False)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    ready.wait(2)
    return release, thread


class MeterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.ctx = AppContext(self.cfg)

    def test_per_turn_requests_tokens_elapsed_and_unknown_usage(self):
        meter = self.ctx.meter

        def with_usage(messages, **kw):
            return {'usage': {'prompt_tokens': 120, 'completion_tokens': 30,
                              'prompt_tokens_details': {'cached_tokens': 20}}}

        def no_usage(messages, **kw):
            return {'choices': [{'message': {'content': 'ok'}}]}

        def chat(messages, **kw):
            return '回复'

        token = media_trace.bind(turn_id='t0123abcd')
        try:
            self.ctx.meter.model_call(None, with_usage, ([],), {}, kind='vision')
            self.ctx.meter.model_call(None, no_usage, ([],), {}, kind='meme-pick')
            self.ctx.meter.model_call(None, chat, ([],), {}, kind='chat')
        finally:
            media_trace.reset(token)
        view = meter.turn('t0123abcd')
        self.assertEqual(view['requests'], 3)
        self.assertEqual(view['prompt_tokens'], 120)
        self.assertEqual(view['completion_tokens'], 30)
        self.assertEqual(view['cached_tokens'], 20)
        # 未返回 usage 的两次单独计为未知用量，不能当 0
        self.assertEqual(view['unknown_usage'], 2)
        self.assertGreaterEqual(view['elapsed_ms'], 0)
        self.assertEqual(view['kinds']['vision'], {'requests': 1, 'unknown_usage': 0})
        self.assertEqual(view['kinds']['chat'], {'requests': 1, 'unknown_usage': 1})
        snap = meter.snapshot()
        self.assertEqual(snap['requests'], 3)
        self.assertEqual(snap['unknown_usage'], 2)
        self.assertEqual(snap['prompt_tokens'], 120)
        self.assertEqual(snap['completion_tokens'], 30)
        self.assertIn('p50', snap['latency_ms'])
        self.assertIn('p95', snap['latency_ms'])
        self.assertIn('vision', snap['by_kind'])
        self.assertEqual(snap['by_kind']['vision']['prompt_tokens'], 120)

    def test_failure_timeout_busy_retry_and_effective_reply(self):
        meter = self.ctx.meter

        def boom(*a, **k):
            raise ValueError('SECRET_MESSAGE_BODY')

        def slow(*a, **k):
            raise TimeoutError('timed out')

        with self.assertRaises(ValueError):
            meter.model_call(None, boom, (), {}, kind='chat')
        with self.assertRaises(TimeoutError):
            meter.model_call(None, slow, (), {}, kind='diary')
        with meter.retry_scope():
            meter.model_call(None, lambda *a, **k: 'ok', (), {}, kind='chat')
        meter.record_effective_reply()
        meter.record_tool_call(ok=True)
        meter.record_tool_call(ok=False)
        snap = meter.snapshot()
        self.assertEqual(snap['failed'], 1)
        self.assertEqual(snap['timeouts'], 1)
        self.assertEqual(snap['ok'], 1)
        self.assertEqual(snap['degraded'], 1)
        self.assertEqual(snap['retry_requests'], 1)
        self.assertGreater(snap['retry_rate'], 0)
        self.assertEqual(snap['tool_calls'], 2)
        self.assertEqual(snap['tool_failures'], 1)
        self.assertEqual(snap['effective_replies'], 1)
        # 快照不含异常正文
        self.assertNotIn('SECRET_MESSAGE_BODY', json.dumps(snap, ensure_ascii=False))

    def test_turn_limit_degrades_with_busy(self):
        self.cfg.set('meter.turn_max_requests', 2)
        meter = ModelMeter(self.cfg)
        token = media_trace.bind(turn_id='t11223344')
        try:
            for _ in range(2):
                meter.model_call(None, lambda *a, **k: 'ok', (), {}, kind='chat')
            with self.assertRaises(TaskBusy) as caught:
                meter.model_call(None, lambda *a, **k: 'never', (), {}, kind='chat')
        finally:
            media_trace.reset(token)
        self.assertEqual(caught.exception.reason, 'turn_limit')
        snap = meter.snapshot()
        self.assertEqual(snap['limited'], 1)
        self.assertEqual(snap['busy'], 1)
        view = meter.turn('t11223344')
        self.assertEqual(view['requests'], 3)
        self.assertEqual(view['limited'], 1)

    def test_turn_timeout_degrades_and_counts_limited(self):
        self.cfg.set('meter.turn_timeout_seconds', 0.05)
        meter = ModelMeter(self.cfg)
        token = media_trace.bind(turn_id='t55667788')
        try:
            meter.model_call(None, lambda *a, **k: 'ok', (), {}, kind='chat')
            time.sleep(0.08)
            with self.assertRaises(TaskBusy) as caught:
                meter.model_call(None, lambda *a, **k: 'never', (), {}, kind='chat')
        finally:
            media_trace.reset(token)
        self.assertEqual(caught.exception.reason, 'turn_timeout')
        view = meter.turn('t55667788')
        self.assertEqual(view['limited'], 1)
        self.assertEqual(view['busy'], 1)
        self.assertEqual(meter.snapshot()['limited'], 1)

    def test_current_turn_rejects_event_ids(self):
        token = media_trace.bind(event_id='e0123abcd')
        try:
            self.assertIsNone(media_trace.current_turn())
        finally:
            media_trace.reset(token)
        token = media_trace.bind(turn_id='tabcdef01')
        try:
            self.assertEqual(media_trace.current_turn(), 'tabcdef01')
        finally:
            media_trace.reset(token)

    def test_background_share_and_percentiles(self):
        meter = self.ctx.meter

        def work(ms=0):
            if ms:
                time.sleep(ms / 1000.0)
            return {'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}

        for _ in range(3):
            meter.model_call(None, work, (), {}, kind='chat')
        token = taskctx.background.set(True)
        try:
            for _ in range(2):
                meter.model_call(None, work, (), {}, kind='diary')
        finally:
            taskctx.background.reset(token)
        snap = meter.snapshot()
        self.assertEqual(snap['background']['requests'], 2)
        self.assertEqual(snap['foreground']['requests'], 3)
        self.assertAlmostEqual(snap['background_share'], 0.4)
        self.assertEqual(snap['background']['prompt_tokens'], 20)
        self.assertAlmostEqual(snap['background_token_share'], 20 / 50.0)
        self.assertIn('latency_ms', snap['by_kind']['chat'])
        self.assertGreaterEqual(snap['latency_ms']['p95'], snap['latency_ms']['p50'])

    def test_extract_usage_rejects_empty(self):
        self.assertIsNone(extract_usage(None))
        self.assertIsNone(extract_usage({}))
        self.assertIsNone(extract_usage({'prompt_tokens': 0, 'completion_tokens': 0}))
        self.assertEqual(extract_usage({'prompt_tokens': 5, 'completion_tokens': 2}),
                         {'prompt': 5, 'completion': 2, 'cached': 0})


class LLMTimeoutAndMeterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.cfg.set('llm.timeout', 90)
        self.cfg.set('llm.max_timeout', 150)
        self.ctx = AppContext(self.cfg)
        self.llm = LLMPlugin(self.ctx)
        self.llm.setup()
        self.usage_file = os.path.join(self.tmp.name, 'usage.jsonl')
        self.usage = UsagePlugin.__new__(UsagePlugin)
        self.usage.file = self.usage_file
        self.usage.holidays = set()
        self.usage.search_price = 0.005
        self.usage.logger = type('L', (), {
            'warning': lambda *a, **k: None, 'info': lambda *a, **k: None})()
        self.events = []
        self.ctx.bus.on('llm/usage', lambda data: self.events.append(data))
        self.ctx.bus.on('llm/usage', self.usage.record)

    def test_resolve_timeout_kind_defaults_and_cap(self):
        self.assertEqual(self.llm.resolve_timeout('semantic_route'), 5)
        self.assertEqual(self.llm.resolve_timeout('chat'), 90)
        self.assertEqual(self.llm.resolve_timeout('tools'), 120)
        self.assertEqual(self.llm.resolve_timeout('vision', 999), 150)
        self.assertEqual(self.llm.resolve_timeout('chat', 0.1), 1.0)
        self.assertEqual(self.llm.resolve_timeout('diary'), 60)
        self.assertEqual(self.llm.resolve_timeout('expressions'), 30)

    def test_llm_timeout_config_regression(self):
        for configured in (30, 120):
            cfg = Config(os.path.join(self.tmp.name, 'cfg-%d.json' % configured), {})
            cfg.set('app.data_dir', self.tmp.name)
            cfg.set('llm.timeout', configured)
            cfg.set('llm.max_timeout', 180)
            ctx = AppContext(cfg)
            llm = LLMPlugin(ctx)
            llm.setup()
            seen = []

            def fake_urlopen(request, timeout=None):
                seen.append(timeout)
                return _FakeResponse({'choices': [{'message': {'content': 'ok'}}]})

            with patch('urllib.request.urlopen', side_effect=fake_urlopen):
                self.assertEqual(llm.chat([{'role': 'user', 'content': 'hi'}]), 'ok')
            self.assertEqual(seen, [configured])

    def test_model_request_forwards_kind_timeout_and_usage_kind(self):
        payload = {'choices': [{'message': {'content': '你好'}}],
                   'usage': {'prompt_tokens': 50, 'completion_tokens': 10}}
        expected = {'diary': 60, 'summary': 60, 'expressions': 30,
                    'grow': 30, 'proactive': 30, 'agent': 120}
        for kind, want in expected.items():
            seen = []
            self.events.clear()
            self.ctx.meter = ModelMeter(self.cfg)

            def fake_urlopen(request, timeout=None):
                seen.append(timeout)
                return _FakeResponse(payload)

            with patch('urllib.request.urlopen', side_effect=fake_urlopen):
                out = self.llm.model_request(self.llm.chat,
                                             [{'role': 'user', 'content': 'hi'}],
                                             kind=kind)
            self.assertEqual(out, '你好')
            self.assertEqual(seen, [want], kind)
            self.assertTrue(self.events, kind)
            self.assertEqual(self.events[-1]['kind'], kind)
            snap = self.ctx.meter.snapshot()
            self.assertIn(kind, snap['by_kind'], kind)
            self.assertEqual(snap['requests'], 1)
            self.assertEqual(snap['prompt_tokens'], 50)
        # usage 持久化记录中保留真实类别
        rows = self.usage._rows()
        self.assertEqual([r['kind'] for r in rows], list(expected.keys()))

    def test_call_records_usage_and_timeout_without_double_count(self):
        payload = {'choices': [{'message': {'content': '你好'}}],
                   'usage': {'prompt_tokens': 50, 'completion_tokens': 10}}
        seen_timeout = []

        def fake_urlopen(request, timeout=None):
            seen_timeout.append(timeout)
            return _FakeResponse(payload)

        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            text = self.llm.model_request(self.llm.chat,
                                          [{'role': 'user', 'content': 'hi'}], kind='chat')
        self.assertEqual(text, '你好')
        self.assertEqual(seen_timeout, [90])
        snap = self.ctx.meter.snapshot()
        # model_request 外层 + 内部 call 不重复计数
        self.assertEqual(snap['requests'], 1)
        self.assertEqual(snap['prompt_tokens'], 50)
        self.assertEqual(snap['completion_tokens'], 10)
        self.assertEqual(snap['unknown_usage'], 0)

        def fake_timeout(request, timeout=None):
            raise TimeoutError('timed out')

        with patch('urllib.request.urlopen', side_effect=fake_timeout):
            with self.assertRaises(Exception):
                self.llm.model_request(self.llm.classify_thread,
                                       [{'role': 'user', 'content': 'x'}],
                                       kind='semantic_route')
        snap = self.ctx.meter.snapshot()
        self.assertEqual(snap['timeouts'], 1)
        self.assertEqual(snap['by_kind']['semantic_route']['timeouts'], 1)
        rows = self.usage._rows()
        self.assertEqual(rows[-1]['status'], 'error')
        self.assertEqual(rows[-1]['error'], 'timeout')
        self.assertNotIn('timed out', json.dumps(rows[-1], ensure_ascii=False))

    def test_failure_and_json_parse_error_enter_usage_and_report(self):
        def fake_timeout(request, timeout=None):
            raise TimeoutError('secret timeout detail')

        with patch('urllib.request.urlopen', side_effect=fake_timeout):
            with self.assertRaises(TimeoutError):
                self.llm.model_request(self.llm.chat, [{'role': 'user', 'content': 'x'}],
                                       kind='diary')
        rows = self.usage._rows()
        self.assertEqual(rows[-1]['kind'], 'diary')
        self.assertEqual(rows[-1]['status'], 'error')
        self.assertEqual(rows[-1]['error'], 'timeout')
        self.assertNotIn('secret timeout detail', json.dumps(rows[-1], ensure_ascii=False))
        self.assertEqual(self.ctx.meter.snapshot()['timeouts'], 1)
        text = self.usage.report(1, now=time.time() + 5)
        self.assertIn('失败：1 次', text)

        class BadBody(_FakeResponse):
            def read(self):
                return b'not json'

        with patch('urllib.request.urlopen', return_value=BadBody({})):
            with self.assertRaises(ValueError):
                self.llm.model_request(self.llm.chat, [{'role': 'user', 'content': 'x'}],
                                       kind='summary')
        rows = self.usage._rows()
        self.assertEqual(rows[-1]['kind'], 'summary')
        self.assertEqual(rows[-1]['status'], 'error')
        self.assertEqual(rows[-1]['error'], 'error')
        self.assertEqual(self.ctx.meter.snapshot()['failed'], 1)
        text = self.usage.report(1, now=time.time() + 5)
        self.assertIn('失败：2 次', text)

    def test_unknown_usage_not_counted_as_zero_tokens(self):
        payload = {'choices': [{'message': {'content': 'ok'}}]}
        with patch('urllib.request.urlopen', return_value=_FakeResponse(payload)):
            self.llm.model_request(self.llm.chat, [], kind='chat')
        snap = self.ctx.meter.snapshot()
        self.assertEqual(snap['requests'], 1)
        self.assertEqual(snap['unknown_usage'], 1)
        self.assertEqual(snap['by_kind']['chat']['unknown_usage'], 1)
        self.assertEqual(snap['prompt_tokens'], 0)
        self.assertEqual(snap['completion_tokens'], 0)

    def test_busy_gate_degrades_and_counts_busy(self):
        cfg = Config(os.path.join(self.tmp.name, 'busy.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        cfg.set('tasks.model_concurrency', 1)
        cfg.set('tasks.model_wait_seconds', 0.02)
        ctx = AppContext(cfg)
        llm = LLMPlugin(ctx)
        llm.setup()
        release, thread = _hold_gate(ctx.tasks.model_gate)
        try:
            with self.assertRaises(TaskBusy):
                llm.model_request(lambda *a, **k: 'never', [], kind='chat')
        finally:
            release.set()
            thread.join(2)
        snap = ctx.meter.snapshot()
        self.assertEqual(snap['busy'], 1)
        self.assertEqual(snap['degraded'], 1)

    def test_run_gate_timeout_config_applies(self):
        cfg = Config(os.path.join(self.tmp.name, 'gate.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        cfg.set('tasks.model_concurrency', 1)
        cfg.set('tasks.model_wait_seconds', 5.0)
        cfg.set('tasks.run_gate_timeout', 0.02)
        ctx = AppContext(cfg)
        llm = LLMPlugin(ctx)
        llm.setup()
        release, thread = _hold_gate(ctx.tasks.model_gate)
        try:
            started = time.monotonic()
            with self.assertRaises(TaskBusy) as caught:
                llm.model_request(lambda *a, **k: 'never', [], kind='chat')
            elapsed = time.monotonic() - started
        finally:
            release.set()
            thread.join(2)
        self.assertEqual(caught.exception.reason, 'busy')
        self.assertLess(elapsed, 1.0, 'run_gate_timeout 应快速降级而不是等 model_wait_seconds')


class SearchMeterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key_file = os.path.join(self.tmp.name, 'search.key')
        with open(self.key_file, 'w', encoding='utf-8') as handle:
            handle.write('test-key-placeholder')
        self.ctx = _Ctx(self.tmp.name)
        self.plugin = WebSearchPlugin.__new__(WebSearchPlugin)
        self.plugin.ctx = self.ctx
        self.plugin.enabled = True
        self.plugin.url = 'https://search.invalid/api'
        self.plugin.key_file = self.key_file
        self.plugin.count = 3
        self.plugin.timeout = 5
        self.plugin.brief_chars = 60
        self.plugin.wide_chars = 180
        self.plugin.hourly_cap = 12
        self.plugin.daily_cap = 60
        self.plugin.groups = set()
        self.plugin.cache = {}
        self.plugin.hits = {}
        self.plugin._active = threading.local()
        self.plugin.logger = type('L', (), {
            'info': lambda *a, **k: None, 'warning': lambda *a, **k: None,
            'debug': lambda *a, **k: None, 'error': lambda *a, **k: None})()

    def test_explicit_and_auto_search_metered_with_shared_cap(self):
        body = {'results': [{'title': 'T', 'url': 'https://example.invalid/a',
                             'snippet': 'S'}]}
        with patch('urllib.request.urlopen', return_value=_FakeResponse(body)):
            # 显式：note_block 触发预搜
            block = self.plugin.note_block({'kind': 'group', 'group_id': 7,
                                            'user_id': 1, 'text': '搜一下 天气'})
            self.assertTrue(block)
            # 自动：tool_search 走普通额度
            self.ctx.services['usage'] = None
            self.ctx.provide('websearch', self.plugin)
            out = self.plugin.tool_search('天气')
            self.assertTrue(out.get('ok'))
        snap = self.ctx.meter.snapshot()
        self.assertEqual(snap['searches']['explicit'], 1)
        self.assertEqual(snap['searches']['auto'], 1)
        self.assertEqual(snap['searches']['recent_24h'], 2)
        # 共享日上限：只剩 0 次时自动搜索直接跳过，不再请求
        self.ctx.meter._search_cap = 2
        with patch('urllib.request.urlopen', side_effect=AssertionError('must not fetch')):
            self.assertEqual(self.plugin.search_items('别的词', 2), [])

    def test_failed_search_counted(self):
        with patch('urllib.request.urlopen', side_effect=RuntimeError('boom')):
            self.assertEqual(self.plugin.search_items('天气', 2), [])
        snap = self.ctx.meter.snapshot()
        self.assertEqual(snap['searches']['failed'], 1)

    def test_search_elapsed_recorded_in_snapshot_and_turn(self):
        token = media_trace.bind(turn_id='t5ea4c001')
        try:
            self.ctx.meter.record_search('auto', ok=True, elapsed_ms=12.5)
            self.ctx.meter.record_search('explicit', ok=False, elapsed_ms=7.5)
        finally:
            media_trace.reset(token)
        snap = self.ctx.meter.snapshot()
        self.assertEqual(snap['searches']['elapsed_ms'], 20.0)
        self.assertEqual(snap['searches']['latency_ms']['p50'], 7.5)
        self.assertEqual(snap['searches']['latency_ms']['p95'], 12.5)
        view = self.ctx.meter.turn('t5ea4c001')
        self.assertEqual(view['search_ms'], 20.0)
        self.assertEqual(view['searches'], 2)
        self.assertEqual(view['search_failed'], 1)
        # 共享上限跳过计入 limited
        self.ctx.meter._search_cap = 1
        self.ctx.meter.record_search_limited()
        self.assertEqual(self.ctx.meter.snapshot()['searches']['limited'], 1)
        self.assertEqual(self.ctx.meter.snapshot()['limited'], 1)


class PersonaRetryAndReplyTests(unittest.TestCase):
    def test_autosearch_and_silent_retry_flagged_and_effective_reply(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config(os.path.join(tmp.name, 'config.json'), {})
        cfg.set('app.data_dir', tmp.name)
        cfg.set('persona.file', 'persona.md')
        cfg.set('persona.owner', 1000000002)
        cfg.set('persona.groups', [2000000005])
        cfg.set('persona.reply_delay', 0.05)
        cfg.set('persona.mention_delay', 0.05)
        cfg.set('persona.max_delay', 0.05)
        cfg.set('quality.enforce', False)
        with open(os.path.join(tmp.name, 'persona.md'), 'w', encoding='utf-8') as handle:
            handle.write('你是测试角色甲，测试用。')
        from core import loader
        ctx = AppContext(cfg)
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            # 第一次不确定 -> 触发 _autosearch 强制搜索重试；第二次正常回答
            return '我不确定这个' if len(calls) == 1 else '搜过之后的答案'

        ctx.provide('llm', llm)
        tool_script = [
            {'content': '我不确定这个'},
            {'tool_calls': [{'id': '1', 'function': {'name': 'web_search',
                                                     'arguments': '{"query":"哈基米"}'}}]},
            {'content': '搜过之后的答案'},
        ]

        def chat_with_tools(messages, specs, **kw):
            return tool_script.pop(0) if tool_script else {'content': '完'}

        ctx.provide('llm:tools', chat_with_tools)
        sent = []
        ctx.provide('sender', lambda payload, text: sent.append(text) or {'status': 'ok'})
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                                 only={'memory', 'quality', 'persona'})
        self.assertIn('persona', [p.name for p in loaded])
        persona = ctx.get('persona')
        try:
            # 构造一个可强制搜索的假工具环境
            class Tools:
                def __init__(self):
                    self.specs_ok = True

            from core.tools import Tool
            ctx.tools.register(Tool('web_search', '搜', {'type': 'object', 'properties': {}},
                                    lambda **kw: {'ok': True, 'result': '搜到了'},
                                    danger='medium'))
            token = media_trace.bind(turn_id='tca11ab1e')
            try:
                payload = {'kind': 'group', 'group_id': 2000000005, 'user_id': 7,
                           'nickname': '甲', 'text': '@测试角色甲 你解释一下哈基米是什么',
                           'at_me': True}
                persona.record_incoming(payload)
                text = persona.reply(payload, 'at')
            finally:
                media_trace.reset(token)
            self.assertEqual(text, '搜过之后的答案')
            self.assertEqual(len(sent), 1)
            view = ctx.meter.turn('tca11ab1e')
            # 首轮 1 次 + 强制搜索重试 2 步 = 3 次模型请求
            self.assertEqual(view['requests'], 3)
            self.assertEqual(view['tool_calls'], 1)
            # 自动搜索重试的两步标记为 retry，放大率可算
            self.assertEqual(view['retry'], 2)
            self.assertEqual(view['unknown_usage'], 3)
            snap = ctx.meter.snapshot()
            # 有效回复由统一发送层 delivery.send 在确认送达时计数一次
            self.assertEqual(snap['effective_replies'], 1)
            self.assertEqual(snap['retry_requests'], 2)
            self.assertAlmostEqual(snap['retry_rate'], 2 / 3.0, places=3)
            self.assertEqual(snap['tokens_per_reply'], 0.0)
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()


class AgentToolMeterTests(unittest.TestCase):
    def test_agent_records_tool_calls_per_turn(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config(os.path.join(tmp.name, 'config.json'), {})
        ctx = AppContext(cfg)

        class Tools:
            ctx = None

            def __init__(self):
                self.ctx = ctx

            def specs(self, allowed=None, scope='all'):
                return [{'type': 'function', 'function': {
                    'name': 't1', 'description': 'd',
                    'parameters': {'type': 'object', 'properties': {}}}}]

            def call(self, name, args, allowed=None, scope='all'):
                return {'ok': True, 'result': 'r'}

        script = [
            {'tool_calls': [{'id': '1', 'function': {'name': 't1', 'arguments': '{}'}}]},
            {'content': '完成'},
        ]
        calls = []

        def chat(history, specs, **kw):
            calls.append(1)
            return script[len(calls) - 1]

        token = media_trace.bind(turn_id='tdeadbeef')
        try:
            text, trace = Agent(chat, Tools(), max_steps=3).run(
                [{'role': 'user', 'content': 'hi'}])
        finally:
            media_trace.reset(token)
        self.assertEqual(text, '完成')
        self.assertEqual(len(trace), 1)
        view = ctx.meter.turn('tdeadbeef')
        self.assertEqual(view['tool_calls'], 1)


class DigestRetryMeterTests(unittest.TestCase):
    def test_retry_flag_forwarded_for_failed_batch(self):
        from plugins.memory import digest as digest_mod
        calls = []

        import contextlib

        class Store:
            def start_run(self, kind, key):
                return 1

            def take_pending(self, kind, key, limit=60):
                return [{'id': 1, 'text': '内容足够长', 'created_at': 1,
                         'digest_attempt': 1},
                        {'id': 2, 'text': '第二条内容足够长', 'created_at': 2,
                         'digest_attempt': 1}]

            def finish_run(self, *a, **k):
                pass

            def atomic(self):
                return contextlib.nullcontext()

            def summary_exists(self, key):
                return True

            def insert(self, *a, **k):
                return 1

            def patch(self, *a, **k):
                pass

        def llm(messages, **kw):
            calls.append(kw)
            return '· 摘要《1》'

        old_min = digest_mod.MIN_BATCH
        digest_mod.MIN_BATCH = 1
        try:
            result = digest_mod.run_digest(Store(), llm, 'group', '1')
        finally:
            digest_mod.MIN_BATCH = old_min
        self.assertEqual(calls[0].get('retry'), True)
        self.assertTrue(result.get('ok'), result)

        # 首次整理（digest_attempt=0）不标 retry
        calls.clear()

        class StoreFirst(Store):
            def take_pending(self, kind, key, limit=60):
                return [{'id': 1, 'text': '内容足够长', 'created_at': 1,
                         'digest_attempt': 0}]

        digest_mod.MIN_BATCH = 1
        try:
            digest_mod.run_digest(StoreFirst(), llm, 'group', '1')
        finally:
            digest_mod.MIN_BATCH = old_min
        self.assertEqual(calls[0].get('retry'), False)


class EffectiveReplyMeterTests(unittest.TestCase):
    def test_confirmed_delivery_counts_once(self):
        from core import delivery
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config(os.path.join(tmp.name, 'config.json'), {})
        cfg.set('app.data_dir', tmp.name)
        ctx = AppContext(cfg)
        ctx.provide('sender', lambda payload, text: {'status': 'ok', 'data': {'message_id': 1}})
        result = delivery.send(ctx, {'kind': 'group', 'group_id': 1}, '你好')
        self.assertEqual(result.get('delivery'), 'confirmed')
        self.assertEqual(ctx.meter.snapshot()['effective_replies'], 1)
        ctx.provide('sender', lambda payload, text: {'status': 'failed', 'retcode': 100})
        result = delivery.send(ctx, {'kind': 'group', 'group_id': 1}, '你好')
        self.assertNotEqual(result.get('delivery'), 'confirmed')
        self.assertEqual(ctx.meter.snapshot()['effective_replies'], 1)


class UsageReportUnknownTests(unittest.TestCase):
    def test_unknown_usage_shown_separately_in_report(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'usage.jsonl')
        plugin = UsagePlugin.__new__(UsagePlugin)
        plugin.file = path
        plugin.holidays = set()
        plugin.search_price = 0.005
        plugin.logger = type('L', (), {
            'warning': lambda *a, **k: None, 'info': lambda *a, **k: None})()
        plugin.record({'kind': 'chat', 'model': 'deepseek-chat', 'usage': None})
        plugin.record({'kind': 'chat', 'model': 'deepseek-chat',
                       'usage': {'prompt_tokens': 100, 'completion_tokens': 10}})
        rows = plugin._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].get('unknown'), 1)
        self.assertNotIn('unknown', rows[1])
        text = plugin.report(1, now=time.time() + 5)
        self.assertIn('未知用量 1 次', text)
        self.assertIn('未知用量：1 次', text)
        # 搜索请求缺少用量时同样单独标注，不显示成 0 Token 成本
        plugin.record_search('search_unknown', n=2)
        text2 = plugin.report(1, now=time.time() + 5)
        self.assertIn('其中未知用量 2 次', text2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
