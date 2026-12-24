# -*- coding: utf-8 -*-
"""V10 F1-01 回归：有界后台任务与模型并发管理。

覆盖：
  · 三类有界队列的最大长度/并发/满载拒绝与统计；
  · 模型并发闸门：总量上限、后台配额（不占满前台）、重入、繁忙降级；
  · 后台任务显式携带可信上下文（会话/主体/外部标记），执行后复位不串任务；
  · 表达/黑话后台学习不阻塞消息链，队列满时记录降级并可重试；
  · 自动评审并发初判走统一 model 队列（不自建线程池），受并发上限约束；
  · 记忆滚动摘要从记忆回调异步到有界队列；整理模型繁忙时不记失败；
  · persona 延迟回复使用有界延迟调度，模型繁忙时明确降级不发送；
  · /agent 与 /dsh 后台任务入有界队列，满载时明确拒绝。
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

from core import loader, taskctx  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from core.tasks import TaskBusy, TaskHandle, TaskManager  # noqa: E402
from core.turn import actor as turn_actor, conversation  # noqa: E402
from plugins.autoreview import AutoReviewPlugin  # noqa: E402
from plugins.expressions import ExpressionsPlugin  # noqa: E402
from plugins.jargon import JargonPlugin  # noqa: E402
from plugins.memory import MemoryPlugin  # noqa: E402
from plugins.persona import PersonaPlugin  # noqa: E402
from plugins.proactive import ProactivePlugin  # noqa: E402
from plugins.summary import SummaryPlugin  # noqa: E402

OWNER = 1000000002
GROUP = 2000000005


class HeldGate:
    """在另一线程占住闸门配额，验证当前线程按繁忙降级（同线程重入不触发）。"""

    def __init__(self, gate, background=False):
        self.gate = gate
        self.background = background
        self.ready = threading.Event()
        self.release = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        if self.gate.acquire(timeout=1.0, background=self.background):
            self.ready.set()
            self.release.wait(5)
            self.gate.release(background=self.background)

    def __enter__(self):
        self.thread.start()
        self.ready.wait(2)
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(2)
        return False


def make_cfg(tmp, **extra):
    cfg = Config(os.path.join(tmp, 'config.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('persona.owner', OWNER)
    cfg.set('persona.groups', [GROUP])
    cfg.set('persona.reply_delay', 0.05)
    cfg.set('persona.mention_delay', 0.05)
    cfg.set('persona.max_delay', 0.05)
    cfg.set('quality.enforce', False)
    for key, value in extra.items():
        cfg.set(key, value)
    return cfg


class TaskQueueTests(unittest.TestCase):
    def test_lane_bounded_queue_and_active_limit(self):
        m = TaskManager()
        m._configure_lane('short', 1, 2, 'drop')
        lane = m.lane('short')
        release = threading.Event()
        started = threading.Event()

        def block():
            started.set()
            release.wait(3)

        first = m.submit('short', block)
        self.assertTrue(first.accepted)
        self.assertTrue(started.wait(2))
        second = m.submit('short', block)
        third = m.submit('short', block)
        self.assertTrue(second.accepted and third.accepted)
        dropped = m.submit('short', block)
        self.assertFalse(dropped.accepted)
        self.assertEqual(dropped.reason, 'full')
        snap = m.snapshot()['short']
        self.assertEqual(snap['workers'], 1)
        self.assertEqual(snap['max_queue'], 2)
        self.assertEqual(snap['queued'], 2)
        self.assertEqual(snap['active'], 1)
        self.assertEqual(snap['dropped'], 1)
        self.assertEqual(snap['rejected_full'], 1)
        release.set()
        self.assertTrue(lane.wait_idle(timeout=3))
        snap = m.snapshot()['short']
        self.assertEqual(snap['completed'], 3)
        self.assertLessEqual(snap['active_peak'], 1)
        m.close()

    def test_lane_starts_second_worker_when_first_is_busy(self):
        m = TaskManager({'tasks': {'short_workers': 2, 'short_queue': 1}})
        release = threading.Event()
        first_started = threading.Event()
        second_started = threading.Event()

        def first():
            first_started.set()
            release.wait(3)

        def second():
            second_started.set()

        try:
            self.assertTrue(m.submit('short', first).accepted)
            self.assertTrue(first_started.wait(2))
            self.assertTrue(m.submit('short', second).accepted)
            # 第一个任务仍阻塞时，第二个 worker 必须启动并执行第二个任务
            self.assertTrue(second_started.wait(2))
            self.assertEqual(m.snapshot()['short']['active_peak'], 2)
        finally:
            release.set()
        self.assertTrue(m.lane('short').wait_idle(timeout=3))
        snap = m.snapshot()['short']
        self.assertEqual(snap['completed'], 2)
        self.assertEqual(snap['active_peak'], 2)
        m.close()

    def test_queue_mode_on_full_rejects_instead_of_growing(self):
        m = TaskManager()
        m._configure_lane('model', 1, 1, 'queue')
        release = threading.Event()
        started = threading.Event()
        m.submit('model', lambda: (started.set(), release.wait(3)))
        self.assertTrue(started.wait(2))
        self.assertTrue(m.submit('model', lambda: None).accepted)
        full = m.submit('model', lambda: None)
        self.assertFalse(full.accepted)
        self.assertEqual(full.reason, 'full')
        release.set()
        self.assertTrue(m.lane('model').wait_idle(timeout=3))
        m.close()

    def test_model_gate_limit_background_quota_and_reentry(self):
        gate = TaskManager({'tasks': {'model_concurrency': 2,
                                      'background_concurrency': 1,
                                      'background_wait_seconds': 0.05}}).model_gate
        # 总量已满：另一线程占一个前台 + 一个后台
        with HeldGate(gate, background=False), HeldGate(gate, background=True):
            self.assertEqual(gate.active, 2)
            self.assertFalse(gate.acquire(timeout=0.02, background=False))
        self.assertEqual(gate.active, 0)
        # 后台配额独立：另一线程占后台配额后，总量还有空位但新后台请求降级；
        # 前台仍可获取。
        with HeldGate(gate, background=True):
            self.assertFalse(gate.acquire(timeout=0.02, background=True))
            self.assertTrue(gate.acquire(timeout=0.1, background=False))
            gate.release(background=False)
        # 同线程重入只占一个槽位
        self.assertTrue(gate.acquire(timeout=0.1, background=False))
        self.assertTrue(gate.acquire(timeout=0.1, background=False))
        self.assertEqual(gate.active, 1)
        gate.release(background=False)
        self.assertEqual(gate.active, 1)
        gate.release(background=False)
        self.assertEqual(gate.active, 0)
        snap = gate.snapshot()
        self.assertGreaterEqual(snap['rejected'], 1)
        self.assertGreaterEqual(snap['background_rejected'], 1)
        self.assertEqual(snap['background_limit'], 1)
        # 明确统计：后台 acquire/release 计数；前台不增加 background_acquired
        bg_before = snap['background_acquired']
        fg_before = snap['acquired']
        self.assertTrue(gate.acquire(timeout=0.1, background=False))
        gate.release(background=False)
        self.assertEqual(gate.snapshot()['background_acquired'], bg_before)
        self.assertEqual(gate.snapshot()['acquired'], fg_before + 1)
        self.assertTrue(gate.acquire(timeout=0.1, background=True))
        self.assertEqual(gate.snapshot()['background_acquired'], bg_before + 1)
        self.assertEqual(gate.snapshot()['background_active'], 1)
        gate.release(background=True)
        self.assertEqual(gate.snapshot()['background_active'], 0)
        self.assertEqual(gate.snapshot()['background_acquired'], bg_before + 1)
        self.assertGreaterEqual(gate.snapshot()['background_released'], 1)

    def test_run_sync_passes_args_and_raises_when_busy(self):
        m = TaskManager({'tasks': {'short_concurrency': 1, 'short_wait_seconds': 0.02}})
        self.assertEqual(m.run_sync('short', lambda a, b=0: a + b, 2, b=3), 5)
        gate = m.short_gate
        with HeldGate(gate):
            with self.assertRaises(TaskBusy):
                m.run_sync('short', lambda: 'never')
        self.assertEqual(m.run_sync('short', lambda x: x * 2, 3), 6)
        m.close()

    def test_context_is_explicit_and_does_not_leak_between_tasks(self):
        m = TaskManager()
        seen = []
        done = threading.Event()
        token = conversation.set(('group', '7'))
        actor_token = turn_actor.set({'trusted': True, 'kind': 'private',
                                      'user_id': OWNER})
        try:
            ctx = m.capture()
        finally:
            turn_actor.reset(actor_token)
            conversation.reset(token)

        def read(label):
            # 新线程默认上下文为空，显式恢复后应拿到可信会话与主体
            seen.append((label, conversation.get(), turn_actor.get(),
                         taskctx.background.get()))
            if len(seen) >= 2:
                done.set()

        # 同一线程顺序提交两个任务，第二个不得复用第一个的 conversation
        other = m.capture()
        other['conversation'] = ('private', '9')
        other['actor'] = None
        m.submit('short', read, context=ctx, args=('a',))
        m.submit('short', read, context=other, args=('b',))
        self.assertTrue(done.wait(3))
        m.lane('short').wait_idle(timeout=3)
        values = dict((label, (conv, act, bg)) for label, conv, act, bg in seen)
        self.assertEqual(values['a'][0], ('group', '7'))
        self.assertTrue(values['a'][1].get('trusted'))
        self.assertTrue(values['a'][2])
        self.assertEqual(values['b'][0], ('private', '9'))
        self.assertIsNone(values['b'][1])
        # 主线程上下文不受后台任务影响
        self.assertEqual(conversation.get(), None)
        self.assertEqual(turn_actor.get(), None)
        m.close()

    def test_schedule_bounded_and_cancel_frees_capacity(self):
        m = TaskManager({'tasks': {'timers_max': 2, 'short_workers': 1}})
        fired = []
        h1 = m.schedule(5, lambda: fired.append(1), lane='short')
        h2 = m.schedule(5, lambda: fired.append(2), lane='short')
        self.assertIsNotNone(h1)
        self.assertIsNotNone(h2)
        # 达到上限：普通槽位拒绝并计数
        self.assertIsNone(m.schedule(0.01, lambda: fired.append(3), lane='short'))
        snap = m.snapshot()['timers']
        self.assertEqual(snap['pending'], 2)
        self.assertEqual(snap['dropped'], 1)
        # 取消后立即释放容量（不依赖到期清理，不手动改内部堆）
        self.assertTrue(h1.cancel())
        self.assertTrue(h2.cancel())
        snap = m.snapshot()['timers']
        self.assertEqual(snap['pending'], 0)
        self.assertEqual(snap['cancelled'], 2)
        h3 = m.schedule(0.01, lambda: fired.append(4), lane='short',
                        context={'conversation': None, 'actor': None, 'external': False,
                                 'background': False})
        self.assertIsNotNone(h3)
        deadline = time.time() + 2
        while 4 not in fired and time.time() < deadline:
            time.sleep(0.01)
        self.assertIn(4, fired)
        self.assertNotIn(3, fired)
        # 只有一个延迟调度线程 task-timer 在运行时，不随会话/任务数增长
        timer_threads = [t.name for t in threading.enumerate() if t.name.startswith('task-timer')]
        self.assertLessEqual(len(timer_threads), 1)
        m.close()

    def test_timer_retry_slots_do_not_consume_main_quota(self):
        m = TaskManager({'tasks': {'timers_max': 1, 'short_workers': 1}})
        h1 = m.schedule(5, lambda: None)
        self.assertIsNotNone(h1)
        self.assertIsNone(m.schedule(0.01, lambda: None))
        retry = m.schedule(0.01, lambda: None, retry=True)
        self.assertIsNotNone(retry)
        snap = m.snapshot()['timers']
        self.assertEqual(snap['pending'], 2)
        self.assertEqual(snap['active'], 1)
        self.assertEqual(snap['retry_active'], 1)
        self.assertIn('cancelled', snap)
        h1.cancel()
        retry.cancel()
        m.close()

    def test_release_owner_cancels_pending_task(self):
        m = TaskManager()
        m._configure_lane('short', 1, 4, 'drop')
        release = threading.Event()
        started = threading.Event()
        ran = []
        m.submit('short', lambda: (started.set(), release.wait(3)))
        self.assertTrue(started.wait(2))
        owner = object()
        m.submit('short', lambda: ran.append('called'), owner=owner)
        result = m.release_owner(owner)
        self.assertGreaterEqual(result['cancelled'], 1)
        release.set()
        self.assertTrue(m.lane('short').wait_idle(timeout=3))
        self.assertEqual(ran, [])
        snap = m.snapshot()['short']
        self.assertGreaterEqual(snap['cancelled'], 1)
        m.close()

    def test_cancel_handle_prevents_execution_after_dequeue(self):
        handle = TaskHandle(lambda: None)
        self.assertTrue(handle.cancel())
        self.assertFalse(handle._mark_started())
        self.assertFalse(handle.cancel())
        m = TaskManager()
        m._configure_lane('short', 1, 2, 'drop')
        release = threading.Event()
        started = threading.Event()
        m.submit('short', lambda: (started.set(), release.wait(3)))
        self.assertTrue(started.wait(2))
        ran = []
        res = m.submit('short', lambda: ran.append(1))
        self.assertTrue(res.accepted)
        self.assertTrue(res.future.cancel())
        release.set()
        self.assertTrue(m.lane('short').wait_idle(timeout=3))
        self.assertEqual(ran, [])
        m.close()

    def test_worker_idle_exit_does_not_lose_submitted_task(self):
        """worker 退出与提交竞争：反复 submit 后后到任务必须执行。"""
        m = TaskManager()
        m._configure_lane('short', 2, 16, 'queue')
        lane = m.lane('short')
        done = []
        lock = threading.Lock()

        def work(n):
            time.sleep(0.0005)
            with lock:
                done.append(n)

        # 多轮“空闲->提交”，每轮都等待 worker 退出再提交
        for round_no in range(30):
            res = m.submit('short', work, args=(round_no,))
            self.assertTrue(res.accepted, round_no)
            self.assertTrue(lane.wait_idle(timeout=3), round_no)
            # 等线程真正退出后立刻提交下一轮（模拟最后一条消息）
            time.sleep(0.005)
            res2 = m.submit('short', work, args=(1000 + round_no,))
            self.assertTrue(res2.accepted, round_no)
            self.assertTrue(lane.wait_idle(timeout=3), round_no)
        self.assertEqual(len(done), 60)
        self.assertEqual(set(done), set(range(30)) | set(range(1000, 1030)))
        m.close()

    def test_concurrent_submit_complete_stress_no_lost_task(self):
        m = TaskManager({'tasks': {'short_workers': 2, 'short_queue': 64}})
        counts = {'n': 0}
        lock = threading.Lock()

        def work():
            time.sleep(0.0005)
            with lock:
                counts['n'] += 1

        errors = []
        accepted = [0]
        def submitter(offset):
            for i in range(40):
                res = m.submit('short', work)
                if res.accepted:
                    with lock:
                        accepted[0] += 1
                else:
                    errors.append(res.reason)
        threads = [threading.Thread(target=submitter, args=(k,)) for k in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(m.lane('short').wait_idle(timeout=10))
        self.assertEqual(counts['n'], accepted[0],
                         'accepted=%d done=%d errors=%s' % (accepted[0], counts['n'], errors[:3]))
        self.assertGreater(accepted[0], 0)
        m.close()

    def test_persona_high_frequency_messages_with_small_timers_max(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        group_b = GROUP + 1
        cfg = make_cfg(tmp.name, **{
            'persona.file': 'persona.md',
            'persona.groups': [GROUP, group_b],
            'persona.reply_delay': 0.05, 'persona.mention_delay': 0.05,
            'persona.max_delay': 0.08,
            'tasks.timers_max': 1,
            'tasks.short_concurrency': 4})
        with open(os.path.join(tmp.name, 'persona.md'), 'w', encoding='utf-8') as handle:
            handle.write('你是测试角色甲，测试用。')
        ctx = AppContext(cfg)
        sent = []
        ctx.provide('llm', lambda messages, **kw: '收到啦')
        ctx.provide('sender', lambda payload, text: sent.append(text) or {'status': 'ok'})
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                                 only={'memory', 'quality', 'persona'})
        self.assertIn('persona', [p.name for p in loaded])
        persona = ctx.get('persona')
        try:
            # 两个会话抢 1 个延迟槽位：后到的会话满载降级并退避重试，
            # 最后一条 pending 仍必须回复，且有明确 dropped/deferred 统计。
            for i in range(6):
                payload = {'kind': 'group', 'group_id': GROUP, 'user_id': 7,
                           'nickname': '甲', 'text': 'A消息%d' % i, 'at_me': True}
                persona._schedule(payload)
                payload_b = {'kind': 'group', 'group_id': group_b, 'user_id': 8,
                             'nickname': '乙', 'text': 'B消息%d' % i, 'at_me': True}
                persona._schedule(payload_b)
                time.sleep(0.005)
            self.assertTrue(persona.pending)
            deadline = time.time() + 5
            while len(sent) < 2 and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(sent), 2)
            self.assertFalse(persona.pending)
            snap = ctx.tasks.snapshot()['timers']
            self.assertGreaterEqual(persona._timer_deferred, 1)
            self.assertGreaterEqual(snap['dropped'], 1)
            self.assertGreaterEqual(snap['cancelled'], 1)
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()


class BackgroundPluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmpdir = self.tmp.name

    def test_expressions_learning_does_not_block_message_bus(self):
        cfg = make_cfg(self.tmpdir, **{'expressions.file': os.path.join(self.tmpdir, 'e.json'),
                                       'expressions.every': 2,
                                       'tasks.model_workers': 1})
        ctx = AppContext(cfg)
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            entered.set()
            release.wait(3)
            return '["行吧那就这样"]'

        ctx.provide('llm', llm)
        plugin = ExpressionsPlugin(ctx)
        plugin.setup()
        try:
            start = time.monotonic()
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '第一句'})
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '第二句'})
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 0.3, '消息链不应等待模型学习')
            self.assertTrue(entered.wait(2))
            release.set()
            self.assertTrue(ctx.tasks.lane('model').wait_idle(timeout=3))
            for _ in range(100):
                if plugin.prompt_block('group', 100):
                    break
                time.sleep(0.01)
            self.assertIn('行吧那就这样', plugin.prompt_block('group', 100))
        finally:
            release.set()
            plugin.teardown()
            ctx.tasks.close()

    def test_expressions_full_queue_degrades_and_keeps_buffer(self):
        cfg = make_cfg(self.tmpdir, **{'expressions.file': os.path.join(self.tmpdir, 'e.json'),
                                       'expressions.every': 1,
                                       'tasks.model_workers': 1,
                                       'tasks.model_queue': 1})
        ctx = AppContext(cfg)
        release = threading.Event()
        entered = threading.Event()

        def llm(messages, **kw):
            entered.set()
            release.wait(3)
            return '[]'

        ctx.provide('llm', llm)
        plugin = ExpressionsPlugin(ctx)
        plugin.setup()
        try:
            # 先占住唯一的 worker，再加满队列
            for i in range(3):
                ctx.bus.emit('message', {'kind': 'group', 'group_id': 100,
                                         'text': '句子%d' % i})
                if i == 0:
                    self.assertTrue(entered.wait(2))
            # 第 4 条：队列满（已入队 1 条 + worker 1 条），应降级且保留缓冲
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '句子3'})
            snap = ctx.tasks.snapshot()['model']
            self.assertGreaterEqual(snap['dropped'], 1)
            self.assertTrue(plugin.buffer.get(100) or plugin.buffer.get('100'))
            release.set()
            self.assertTrue(ctx.tasks.lane('model').wait_idle(timeout=3))
        finally:
            release.set()
            plugin.teardown()
            ctx.tasks.close()

    def test_jargon_learning_queued_background_and_busy_skip(self):
        cfg = make_cfg(self.tmpdir, **{'jargon.file': os.path.join(self.tmpdir, 'j.json'),
                                       'jargon.learn_every': 2,
                                       'tasks.model_workers': 1})
        ctx = AppContext(cfg)
        release = threading.Event()
        entered = threading.Event()

        def raw(payload, **kw):
            entered.set()
            release.wait(3)
            return {'choices': [{'message': {'content': '[]'}}]}

        ctx.provide('llm:raw', raw)
        plugin = JargonPlugin(ctx)
        plugin.setup()
        try:
            start = time.monotonic()
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '甲: 蚌埠住了'})
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '乙: 真的'})
            self.assertLess(time.monotonic() - start, 0.3)
            self.assertTrue(entered.wait(2))
            release.set()
            self.assertTrue(ctx.tasks.lane('model').wait_idle(timeout=3))
            # 直接调用 learn 时模型繁忙也应返回 0 而不是抛出
            ctx.tasks.close()
            self.assertEqual(plugin.learn('100', ['a', 'b']), 0)
        finally:
            release.set()
            plugin.teardown()
            ctx.tasks.close()

    def test_autoreview_concurrency_via_model_lane(self):
        cfg = make_cfg(self.tmpdir, **{'autoreview.enabled': True,
                                       'tasks.model_workers': 2,
                                       'tasks.model_concurrency': 2})
        ctx = AppContext(cfg)
        active = []
        peak = []
        lock = threading.Lock()

        def raw(payload, **kw):
            with lock:
                active.append(1)
                peak.append(len(active))
            time.sleep(0.03)
            with lock:
                active.pop()
            content = json.dumps({'decision': 'speak', 'correction': '',
                                  'note': 'ok', 'confidence': 0.9})
            return {'choices': [{'message': {'content': content}}]}

        ctx.provide('llm:raw', raw)
        auto = AutoReviewPlugin(ctx)
        auto.setup()
        try:
            items = [{'id': str(i), 'context': [], 'reply': 'x'} for i in range(6)]
            # 确认自动评审已不再使用独立线程池实现
            import plugins.autoreview as autoreview_mod
            self.assertFalse(hasattr(autoreview_mod, 'ThreadPoolExecutor'))
            out = auto._judge_all(items)
            self.assertEqual(len(out), 6)
            self.assertTrue(all(result is not None for _, result in out))
            self.assertLessEqual(max(peak), 2)
            self.assertGreaterEqual(len(peak), 6)
        finally:
            auto.teardown()
            ctx.tasks.close()

    def test_autoreview_queue_full_returns_pending(self):
        cfg = make_cfg(self.tmpdir, **{'autoreview.enabled': True,
                                       'tasks.model_workers': 1,
                                       'tasks.model_queue': 1})
        ctx = AppContext(cfg)
        release = threading.Event()
        entered = threading.Event()

        def raw(payload, **kw):
            return {'choices': [{'message': {'content': '{"decision":"speak","confidence":0.9}'}}]}

        ctx.provide('llm:raw', raw)
        auto = AutoReviewPlugin(ctx)
        auto.setup()
        try:
            def hold():
                entered.set()
                release.wait(3)
            ctx.tasks.submit('model', hold)
            self.assertTrue(entered.wait(2))
            ctx.tasks.submit('model', lambda: None)
            out = auto._judge_all([{'id': 'x', 'context': [], 'reply': 'x'}])
            self.assertEqual(out[0][1], None)
            snap = ctx.tasks.snapshot()['model']
            self.assertGreaterEqual(snap['rejected_full'], 1)
        finally:
            release.set()
            auto.teardown()
            ctx.tasks.close()

    def test_memory_summary_async_not_blocking_callback(self):
        cfg = make_cfg(self.tmpdir, **{
            'memory.file': 'memory.json', 'memory.journal_dir': 'journal',
            'memory.live_max': 2, 'summary.every': 1,
            'tasks.model_workers': 1})
        ctx = AppContext(cfg)
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            entered.set()
            release.wait(3)
            return '假摘要内容'

        ctx.provide('llm', llm)
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                                 only={'memory', 'summary'})
        self.assertEqual({p.name for p in loaded}, {'memory', 'summary'})
        memory = ctx.get('memory')
        try:
            start = time.monotonic()
            memory.remember('group', GROUP, 'user', '第一条')
            memory.remember('group', GROUP, 'user', '第二条')
            memory.remember('group', GROUP, 'user', '第三条')
            self.assertLess(time.monotonic() - start, 0.3,
                            '记忆裁剪回调不应等待摘要模型')
            self.assertEqual(memory.summary('group', GROUP), '')
            self.assertTrue(entered.wait(2))
            release.set()
            self.assertTrue(ctx.tasks.lane('model').wait_idle(timeout=3))
            for _ in range(100):
                if memory.summary('group', GROUP):
                    break
                time.sleep(0.01)
            self.assertIn('假摘要内容', memory.summary('group', GROUP))
            self.assertTrue(calls)
        finally:
            release.set()
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_digest_busy_skips_without_failing_batch(self):
        cfg = make_cfg(self.tmpdir, **{
            'memory.backend': 'sqlite', 'memory.db': 'memory.db',
            'memory.journal_dir': 'journal', 'memory.live_max': 2,
            'memory.migrate': False, 'memory.digest_min_batch': 1,
            'tasks.short_concurrency': 1, 'tasks.short_wait_seconds': 0.02,
            'tasks.model_concurrency': 1, 'tasks.background_concurrency': 1,
            'tasks.background_wait_seconds': 0.02})
        ctx = AppContext(cfg)
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory'})
        self.assertEqual([p.name for p in loaded], ['memory'])
        memory = ctx.get('memory')
        try:
            from plugins.memory.eligibility import SourcePermit, PERM_ARCHIVE, PERM_RECALL, PERM_FACT, POLICY_VERSION
            for i in range(12):
                p = SourcePermit('busy:%d' % i, 'group', '7', '1', 'chat',
                                 POLICY_VERSION, 0, PERM_ARCHIVE | PERM_RECALL | PERM_FACT)
                memory.remember('group', 7, 'user', '待整理第%d条，内容长一点' % i, permit=p)
            # 占满后台模型配额（另一线程持有，模拟后台任务占用）
            held = HeldGate(ctx.tasks.model_gate, background=True)
            held.__enter__()
            try:
                plugin = ctx.plugins['memory']
                observer = threading.Event()
                token = taskctx.background.set(True)
                try:
                    # 后台任务上下文直接调用 gated digest：模型繁忙应返回 skipped 而非失败
                    def gated(messages, **kw):
                        return plugin.model_request(lambda *a, **k: '★ 摘要《1,2》', messages, **kw)
                    results = memory.digest_tick(gated, quiet_sec=0, min_batch=1,
                                                 max_per_tick=1)
                finally:
                    taskctx.background.reset(token)
                    ctx.tasks.model_gate.release(background=True)
                self.assertEqual(results[0].get('skipped'), 'busy')
                rows = memory.store.conn.execute(
                    'SELECT digest_state, digest_attempt FROM entries WHERE layer="DL1"').fetchall()
                self.assertTrue(rows)
                self.assertTrue(all(row['digest_attempt'] == 0 for row in rows))
                self.assertTrue(all(row['digest_state'] in ('pending', 'none') for row in rows))
                # 恢复后有额度即可正常整理
                held.__exit__()
                ok = memory.digest_once('group', 7, lambda *a, **k: '★ 主人喜欢咖啡《1,2》')
                self.assertTrue(ok.get('ok'), ok)
            finally:
                try:
                    held.__exit__()
                except Exception:
                    pass
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_persona_model_busy_degrades_without_sending(self):
        cfg = make_cfg(self.tmpdir, **{'persona.file': 'persona.md',
                                       'tasks.model_concurrency': 1,
                                       'tasks.model_wait_seconds': 0.02,
                                       'tasks.background_wait_seconds': 0.02})
        with open(os.path.join(self.tmpdir, 'persona.md'), 'w', encoding='utf-8') as handle:
            handle.write('你是测试角色甲，测试用。')
        ctx = AppContext(cfg)
        sent = []
        ctx.provide('llm', lambda messages, **kw: '不该被调用')
        ctx.provide('sender', lambda payload, text: sent.append(text) or {'status': 'ok'})
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                                 only={'memory', 'quality', 'persona'})
        self.assertIn('persona', [p.name for p in loaded])
        persona = ctx.get('persona')
        try:
            with HeldGate(ctx.tasks.model_gate):
                payload = {'kind': 'group', 'group_id': GROUP, 'user_id': 7,
                           'nickname': '甲', 'text': '在吗', 'at_me': True}
                persona.record_incoming(payload)
                result = persona.reply(payload, 'at')
                self.assertIsNone(result)
                self.assertEqual(sent, [])
                self.assertEqual(payload.get('_reply_outcome'), 'busy')
                self.assertEqual(ctx.get('memory').history('group', GROUP)[-1].get('role'), 'user')
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_proactive_busy_does_not_mark_posted(self):
        cfg = make_cfg(self.tmpdir, **{'tasks.model_concurrency': 1,
                                       'tasks.model_wait_seconds': 0.02})
        ctx = AppContext(cfg)
        ctx.provide('llm', lambda *a, **k: '不该被调用')
        ctx.provide('sender', lambda *a, **k: {'status': 'ok'})
        plugin = ProactivePlugin(ctx)
        plugin.enabled = True
        plugin.groups = [GROUP]
        plugin.hours = [0, 24]
        plugin.idle_seconds = 1
        plugin.cooldown = 0
        plugin.max_per_day = 3
        plugin.minutes_guard = 0
        plugin.last_seen = {GROUP: time.time() - 100}
        plugin.last_post = {}
        plugin.count = {}
        try:
            with HeldGate(ctx.tasks.model_gate):
                self.assertFalse(plugin._speak_reserved(GROUP, None, None,
                                                        ('group', str(GROUP))))
            self.assertNotIn(GROUP, plugin.last_post)
        finally:
            plugin.teardown()
            ctx.tasks.close()

    def test_agent_and_dsh_queue_full_reject_explicitly(self):
        cfg = make_cfg(self.tmpdir, **{
            'dsh.enabled': True, 'dsh.bin': os.path.join(self.tmpdir, 'missing'),
            'dsh.workspace': self.tmpdir,
            'dsh.pending_file': os.path.join(self.tmpdir, 'pending.json'),
            'dsh.token_file': os.path.join(self.tmpdir, 'token.json'),
            'tasks.model_workers': 1, 'tasks.model_queue': 1,
            'tasks.io_workers': 1, 'tasks.io_queue': 1,
            'tasks.wait_seconds': 0.01})
        ctx = AppContext(cfg)
        ctx.provide('llm:tools', lambda *a, **k: {'content': 'ok'})
        ctx.provide('sender', lambda p, t: True)
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                                 only={'agent', 'dsh'})
        names = {p.name for p in loaded}
        self.assertTrue({'agent', 'dsh'} <= names, names)
        release = threading.Event()
        try:
            # 占满 model 队列（agent 使用）：1 个执行中 + 1 个排队
            started = threading.Event()
            ctx.tasks.submit('model', lambda: (started.set(), release.wait(2)))
            self.assertTrue(started.wait(2))
            ctx.tasks.submit('model', lambda: None)
            agent = ctx.plugins['agent']
            out = agent.cmd_agent({'kind': 'private', 'user_id': OWNER}, '现在几点')
            self.assertIn('太多', out)
            # 占满 io 队列（dsh 使用）
            started_io = threading.Event()
            ctx.tasks.submit('io', lambda: (started_io.set(), release.wait(2)))
            self.assertTrue(started_io.wait(2))
            ctx.tasks.submit('io', lambda: None)
            dsh = ctx.plugins['dsh']
            full = dsh._start_task({'kind': 'private', 'user_id': OWNER}, '测试任务', None, 'new')
            self.assertIn('太多', full)
        finally:
            release.set()
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_plugin_teardown_cancels_pending_model_tasks(self):
        cfg = make_cfg(self.tmpdir, **{
            'expressions.file': os.path.join(self.tmpdir, 'e.json'),
            'expressions.every': 1,
            'tasks.model_workers': 1, 'tasks.model_queue': 4})
        ctx = AppContext(cfg)
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            if len(calls) == 1:
                entered.set()
                release.wait(3)
            return '["行吧那就这样"]'

        ctx.provide('llm', llm)
        plugin = ExpressionsPlugin(ctx)
        plugin.setup()
        try:
            # 第一条占住 worker，第二条排队，然后卸载插件
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '第一句'})
            self.assertTrue(entered.wait(2))
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 200, 'text': '第二句'})
            result = plugin.teardown()
            # 插件卸载后排队任务不得再执行
            release.set()
            self.assertTrue(ctx.tasks.lane('model').wait_idle(timeout=3))
            self.assertEqual(len(calls), 1)
            snap = ctx.tasks.snapshot()['model']
            self.assertGreaterEqual(snap['cancelled'], 1)
        finally:
            release.set()
            plugin.teardown()
            ctx.tasks.close()

    def test_loader_unload_all_cancels_old_plugin_tasks(self):
        cfg = make_cfg(self.tmpdir, **{
            'expressions.file': os.path.join(self.tmpdir, 'e2.json'),
            'expressions.every': 1,
            'tasks.model_workers': 1, 'tasks.model_queue': 4})
        ctx = AppContext(cfg)
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def llm(messages, **kw):
            calls.append(messages)
            if len(calls) == 1:
                entered.set()
                release.wait(3)
            return '["行吧那就这样"]'

        ctx.provide('llm', llm)
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'expressions'})
        self.assertEqual([p.name for p in loaded], ['expressions'])
        old = ctx.plugins['expressions']
        try:
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': '第一句'})
            self.assertTrue(entered.wait(2))
            ctx.bus.emit('message', {'kind': 'group', 'group_id': 200, 'text': '第二句'})
            loader.unload_all(ctx)
            release.set()
            self.assertTrue(ctx.tasks.lane('model').wait_idle(timeout=3))
            self.assertEqual(len(calls), 1)
            self.assertGreaterEqual(ctx.tasks.snapshot()['model']['cancelled'], 1)
            # 只有已在执行的第一条写入；排队中的第二条（群 200）不得执行
            items = old.data.get('items') or []
            self.assertFalse(any(str(x.get('gid')) == '200' for x in items), items)
        finally:
            release.set()
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_expressions_concurrent_groups_keep_all_items(self):
        cfg = make_cfg(self.tmpdir, **{
            'expressions.file': os.path.join(self.tmpdir, 'e3.json'),
            'expressions.every': 1,
            'tasks.model_workers': 2, 'tasks.model_queue': 8})
        ctx = AppContext(cfg)

        def llm(messages, **kw):
            text = str(messages[-1]['content'])
            if '群A' in text:
                return '["群A口头禅"]'
            return '["群B口头禅"]'

        ctx.provide('llm', llm)
        plugin = ExpressionsPlugin(ctx)
        plugin.setup()
        try:
            results = []
            threads = []
            for i in range(8):
                gid = 100 if i % 2 == 0 else 200
                text = ('群A第%d句' if gid == 100 else '群B第%d句') % i
                t = threading.Thread(target=lambda g=gid, txt=text: results.append(
                    plugin.submit_task('model', plugin._learn_bg, str(g), [txt])))
                threads.append(t)
                t.start()
            for t in threads:
                t.join()
            self.assertTrue(all(r for r in results))
            self.assertTrue(ctx.tasks.lane('model').wait_idle(timeout=5))
            with plugin._lock:
                texts = [x['text'] for x in plugin.data.get('items') or []]
                saved = json.load(open(plugin.file, encoding='utf-8'))
                saved_texts = [x['text'] for x in saved.get('items') or []]
            self.assertIn('群A口头禅', texts)
            self.assertIn('群B口头禅', texts)
            self.assertEqual(set(texts), set(saved_texts))
        finally:
            plugin.teardown()
            ctx.tasks.close()

    def test_app_shutdown_closes_task_manager(self):
        import app as appmod
        path = os.path.join(self.tmpdir, 'appconfig.json')
        with open(os.path.join(self.tmpdir, 'shutdown-card.json'), 'w', encoding='utf-8') as handle:
            json.dump({'schema_version': '1.0', 'id': 'shutdown-test', 'name': '模拟值班员',
                       'description': '验证任务队列关闭。'}, handle)
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump({'app': {'data_dir': self.tmpdir,
                               'log_file': os.path.join(self.tmpdir, 'app.log')},
                       'persona': {'card': 'shutdown-card.json'},
                       'plugins': {'enabled': ['demo']}}, handle)
        app = appmod.App(BASE, config_path=path)
        try:
            app.start()
            self.assertIsNotNone(app.ctx.tasks)
            r = app.ctx.tasks.submit('short', lambda: None)
            self.assertTrue(r.accepted)
        finally:
            app.stop()
        self.assertFalse(app.ctx.tasks.submit('short', lambda: None).accepted)




class TimerDispatchTests(unittest.TestCase):
    """第三轮：TimerService 到期投递拒绝通知与统计（纯内存，无临时目录）。"""

    def test_timer_dispatch_rejected_when_short_full(self):
        m = TaskManager({'tasks': {'short_workers': 1, 'short_queue': 1}})
        releases = [threading.Event(), threading.Event()]
        started = threading.Event()

        def hold():
            started.set()
            releases[0].wait(3)

        try:
            first = m.submit('short', hold)
            self.assertTrue(first.accepted)
            self.assertTrue(started.wait(2))
            second = m.submit('short', lambda: None)
            self.assertTrue(second.accepted)
            rejected = []
            fired = threading.Event()

            def on_reject(reason):
                rejected.append(reason)
                fired.set()

            timer = m.schedule(0.01, lambda: None, lane='short', on_reject=on_reject)
            self.assertIsNotNone(timer)
            self.assertTrue(fired.wait(2))
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0], 'full')
            snap = m.snapshot()['timers']
            self.assertGreaterEqual(snap['dispatch_rejected'], 1)
            self.assertGreaterEqual(snap['dropped'], 1)
            self.assertEqual(snap['dispatch_accepted'], 0)
        finally:
            for r in releases:
                r.set()
            m.close()

    def test_timer_dispatch_accepted_runs_once_no_reject(self):
        m = TaskManager({'tasks': {'short_workers': 1, 'short_queue': 4}})
        fired = []
        done = threading.Event()
        rejected = []

        def work():
            fired.append(1)
            done.set()

        try:
            timer = m.schedule(0.01, work, lane='short',
                               on_reject=lambda reason: rejected.append(reason))
            self.assertIsNotNone(timer)
            self.assertTrue(done.wait(2))
            self.assertTrue(m.lane('short').wait_idle(timeout=2))
            self.assertEqual(fired, [1])
            self.assertEqual(rejected, [])
            snap = m.snapshot()['timers']
            self.assertGreaterEqual(snap['dispatch_accepted'], 1)
            self.assertEqual(snap['dispatch_rejected'], 0)
        finally:
            m.close()

    def test_timer_reject_callback_failure_counted(self):
        m = TaskManager({'tasks': {'short_workers': 1, 'short_queue': 1}})
        release = threading.Event()
        started = threading.Event()
        notified = threading.Event()

        def hold():
            started.set()
            release.wait(3)

        try:
            self.assertTrue(m.submit('short', hold).accepted)
            self.assertTrue(started.wait(2))
            self.assertTrue(m.submit('short', lambda: None).accepted)

            def bad(reason):
                notified.set()
                raise RuntimeError('callback boom')

            m.schedule(0.01, lambda: None, lane='short', on_reject=bad)
            self.assertTrue(notified.wait(2))
            snap = m.snapshot()['timers']
            self.assertGreaterEqual(snap['reject_callback_failed'], 1)
        finally:
            release.set()
            m.close()

    def test_owner_released_before_dispatch_skips_execution(self):
        # 竞态窗口：定时器已出堆、插件实例随后被标记失效，到期回调不得再执行。
        m = TaskManager({'tasks': {'short_workers': 1, 'short_queue': 4}})
        ran = []
        rejected = []
        done = threading.Event()
        owner = type('测试管理员', (), {})()
        try:
            m.schedule(0.05, lambda: ran.append(1), lane='short', owner=owner,
                       on_reject=lambda reason: (rejected.append(reason), done.set()))
            owner._tasks_released = True
            self.assertTrue(done.wait(2))
            time.sleep(0.05)
            self.assertEqual(ran, [])
            self.assertEqual(rejected, ['owner_released'])
            snap = m.snapshot()['timers']
            self.assertGreaterEqual(snap['dispatch_rejected'], 1)
        finally:
            m.close()

    def test_release_owner_cancels_scheduled_timer(self):
        m = TaskManager({'tasks': {'short_workers': 1, 'short_queue': 4}})
        ran = []
        owner = type('测试管理员', (), {})()
        try:
            self.assertIsNotNone(m.schedule(0.02, lambda: ran.append(1), owner=owner))
            result = m.release_owner(owner)
            self.assertGreaterEqual(result['timers'], 1)
            time.sleep(0.08)
            self.assertEqual(ran, [])
        finally:
            m.close()


class PersonaTimerStateTests(unittest.TestCase):
    """第三轮：Persona 延迟调度确定性状态（纯内存，使用最小 Persona 实例）。"""

    def _make_persona(self, tmpdir, **extra):
        cfg = make_cfg(tmpdir, **{'persona.file': 'persona.md', **extra})
        with open(os.path.join(tmpdir, 'persona.md'), 'w', encoding='utf-8') as handle:
            handle.write('你是测试角色甲，测试用。')
        ctx = AppContext(cfg)
        sent = []
        ctx.provide('llm', lambda messages, **kw: '收到啦')
        ctx.provide('sender', lambda payload, text: sent.append(text) or {'status': 'ok'})
        loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                                 only={'memory', 'quality', 'persona'})
        self.assertIn('persona', [p.name for p in loaded])
        return ctx, ctx.get('persona'), sent

    def _msg(self, gid=GROUP, uid=7, text='在吗'):
        return {'kind': 'group', 'group_id': gid, 'user_id': uid,
                'nickname': '甲', 'text': text, 'at_me': True}

    def test_persona_both_primary_and_retry_full_drops_pending(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx, persona, sent = self._make_persona(tmp.name, **{
            'persona.reply_delay': 0.05, 'persona.mention_delay': 0.05,
            'persona.max_delay': 0.05,
            'tasks.timers_max': 1})
        try:
            # 占满主槽位和全部重试槽位（真实 schedule，不篡改内部状态）
            primary = ctx.tasks.schedule(60, lambda: None)
            self.assertIsNotNone(primary)
            capacity = ctx.tasks.snapshot()['timers']['max_retries']
            retries = [ctx.tasks.schedule(60, lambda: None, retry=True)
                       for _ in range(capacity)]
            self.assertTrue(all(r is not None for r in retries))
            persona._schedule(self._msg())
            self.assertFalse(persona.pending)
            self.assertGreaterEqual(persona._timer_dropped, 1)
            self.assertGreaterEqual(persona._timer_retry_rejected, 1)
            self.assertEqual(sent, [])
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_persona_retry_exhausted_clears_pending(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx, persona, sent = self._make_persona(tmp.name, **{
            'persona.reply_delay': 0.05, 'persona.mention_delay': 0.05,
            'persona.max_delay': 0.05,
            'tasks.timers_max': 1})
        persona._timer_max_retries = 0
        try:
            self.assertIsNotNone(ctx.tasks.schedule(60, lambda: None))
            persona._schedule(self._msg())
            self.assertFalse(persona.pending)
            self.assertGreaterEqual(persona._timer_retry_exhausted, 1)
            self.assertEqual(persona._timer_dropped, 1)
            self.assertNotIn(('group', str(GROUP)), persona._timers)
            self.assertEqual(sent, [])
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_persona_dispatch_rejected_degrades_and_recovers_or_drops(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx, persona, sent = self._make_persona(tmp.name, **{
            'persona.reply_delay': 0.02, 'persona.mention_delay': 0.02,
            'persona.max_delay': 0.02,
            'tasks.short_workers': 1, 'tasks.short_queue': 1,
            'tasks.timers_max': 4})
        try:
            release = threading.Event()
            started = threading.Event()
            def hold():
                started.set()
                release.wait(3)
            self.assertTrue(ctx.tasks.submit('short', hold).accepted)
            self.assertTrue(started.wait(2))
            self.assertTrue(ctx.tasks.submit('short', lambda: None).accepted)
            # 直接模拟到期回调被 short 队列拒绝（TimerService 通知路径）
            persona._schedule(self._msg())
            slot = persona.pending[('group', str(GROUP))]
            generation = slot['token']
            persona._on_timer_rejected(('group', str(GROUP)), generation, 1, 'full')
            self.assertGreaterEqual(persona._timer_dispatch_rejected, 1)
            # 重试定时器运行：先释放阻塞让 short 队列恢复，最终应回复一次
            release.set()
            deadline = time.time() + 5
            while not sent and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(sent, ['收到啦'])
            self.assertFalse(persona.pending)
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_persona_stale_reject_does_not_drop_new_generation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx, persona, sent = self._make_persona(tmp.name, **{
            'persona.reply_delay': 0.5, 'persona.mention_delay': 0.5,
            'persona.max_delay': 0.5,
            'tasks.timers_max': 4})
        try:
            persona._schedule(self._msg(text='旧消息'))
            old_token = persona.pending[('group', str(GROUP))]['token']
            persona._schedule(self._msg(text='新消息'))
            new_token = persona.pending[('group', str(GROUP))]['token']
            self.assertIsNot(old_token, new_token)
            # 旧 generation 的迟到拒绝不能删除新批次
            persona._on_timer_rejected(('group', str(GROUP)), old_token, 1, 'full')
            self.assertIn(('group', str(GROUP)), persona.pending)
            self.assertIs(persona.pending[('group', str(GROUP))]['token'], new_token)
            self.assertEqual(persona._timer_dropped, 0)
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()

    def test_persona_retry_context_preserved_and_reset(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx, persona, sent = self._make_persona(tmp.name, **{
            'persona.reply_delay': 0.05, 'persona.mention_delay': 0.05,
            'persona.max_delay': 0.05,
            'tasks.timers_max': 1})
        try:
            blocker = ctx.tasks.schedule(60, lambda: None)
            self.assertIsNotNone(blocker)
            persona._schedule(self._msg())
            self.assertGreaterEqual(persona._timer_deferred, 1)
            # 释放主槽位；下一次重试成功登记主定时器并恢复回复
            blocker.cancel()
            deadline = time.time() + 3
            while time.time() < deadline:
                timer = persona._timers.get(('group', str(GROUP)))
                if timer is not None and not timer.cancelled:
                    break
                time.sleep(0.01)
            timer = persona._timers.get(('group', str(GROUP)))
            self.assertTrue(timer is not None and not timer.cancelled)
            deadline = time.time() + 3
            while not sent and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(sent, ['收到啦'])
        finally:
            loader.unload_all(ctx)
            ctx.tasks.close()


class DiaryBusyTests(unittest.TestCase):
    """第三轮：日记模型繁忙不提前完成、不重复生成、读只读不调模型。"""

    def _write_chat(self, tmpdir, kind, key, date='2026-12-21'):
        logs = os.path.join(tmpdir, 'logs')
        os.makedirs(logs, exist_ok=True)
        path = os.path.join(logs, 'chat-%s.jsonl' % date)
        lines = []
        for i in range(4):
            lines.append(json.dumps({'kind': kind, 'key': str(key), 'role': 'user',
                                     'name': '甲', 'text': '内容%d，聊点日常事情' % i,
                                     'ts': time.time()}, ensure_ascii=False))
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write('\n'.join(lines) + '\n')

    def _setup_ctx(self, tmpdir, read_only=False, **extra):
        from plugins.diary import DiaryPlugin
        cfg = make_cfg(tmpdir, **{
            'diary.dir': 'diary', 'diary.logs': 'logs',
            'diary.groups': [GROUP], 'diary.read_only': read_only,
            'persona.groups': [GROUP],
            'tasks.model_concurrency': 1, 'tasks.background_concurrency': 1,
            'tasks.model_wait_seconds': 0.02, 'tasks.background_wait_seconds': 0.02,
            **extra})
        ctx = AppContext(cfg)
        calls = []
        def llm(messages, **kw):
            calls.append(1)
            return '今天的日记写得很长很长足够三十个字以上，记录了群里的日常事情和心情。'
        ctx.provide('llm', llm)
        plugin = DiaryPlugin(ctx)
        plugin.setup()
        return ctx, plugin, calls

    def _mock_time(self, hour=23, minute=55):
        import time as time_mod
        return time_mod.strptime('2026-12-21 %02d:%02d' % (hour, minute), '%Y-%m-%d %H:%M')

    def test_diary_busy_keeps_day_pending(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._write_chat(tmp.name, 'group', GROUP)
        ctx, plugin, calls = self._setup_ctx(tmp.name)
        try:
            with HeldGate(ctx.tasks.model_gate):
                with patch('time.localtime', return_value=self._mock_time()):
                    plugin.tick()
            self.assertEqual(plugin.done_day, '')
            self.assertIn(('group', GROUP), plugin._diary_pending)
            self.assertGreaterEqual(plugin._diary_busy, 1)
            self.assertGreaterEqual(plugin._diary_deferred, 1)
            self.assertFalse(os.path.exists(os.path.join(
                tmp.name, 'diary', 'group-%s' % GROUP, '2026-12-21.md')))
            self.assertEqual(plugin._diary_expired, 0)
        finally:
            plugin.teardown()
            ctx.tasks.close()

    def test_diary_busy_then_success(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._write_chat(tmp.name, 'group', GROUP)
        ctx, plugin, calls = self._setup_ctx(tmp.name)
        try:
            with HeldGate(ctx.tasks.model_gate):
                with patch('time.localtime', return_value=self._mock_time()):
                    plugin.tick()
            self.assertEqual(plugin.done_day, '')
            with patch('time.localtime', return_value=self._mock_time()):
                plugin.tick()
            path = os.path.join(tmp.name, 'diary', 'group-%s' % GROUP, '2026-12-21.md')
            self.assertTrue(os.path.exists(path))
            self.assertEqual(plugin.done_day, '2026-12-21')
            self.assertFalse(plugin._diary_pending)
            self.assertEqual(len(calls), 1)
            # 当天再次 tick 不再生成
            with patch('time.localtime', return_value=self._mock_time()):
                plugin.tick()
            self.assertEqual(len(calls), 1)
        finally:
            plugin.teardown()
            ctx.tasks.close()

    def test_diary_partial_busy_does_not_repeat_success(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # 两个目标：第一个成功，第二个首次繁忙，下轮只重试第二个。
        self._write_chat(tmp.name, 'group', GROUP)
        self._write_chat(tmp.name, 'private', 1000000003)
        ctx, plugin, calls = self._setup_ctx(tmp.name, **{
            'diary.groups': [GROUP], 'persona.owner': 1000000003})
        busy_gate = {'on': True}
        orig_api = plugin.core.write_day
        def flaky(api, kind, key, date, force=False):
            if kind == 'private' and busy_gate['on']:
                busy_gate['on'] = False
                raise TaskBusy('model', 'busy')
            return orig_api(api, kind, key, date, force=force)
        plugin.core.write_day = flaky
        try:
            with patch('time.localtime', return_value=self._mock_time()):
                plugin.tick()
            self.assertEqual(len(calls), 1)
            self.assertEqual(plugin.done_day, '')
            self.assertIn(('private', 1000000003), plugin._diary_pending)
            self.assertNotIn(('group', GROUP), plugin._diary_pending)
            with patch('time.localtime', return_value=self._mock_time()):
                plugin.tick()
            self.assertEqual(len(calls), 2)
            self.assertEqual(plugin.done_day, '2026-12-21')
            self.assertFalse(plugin._diary_pending)
            # 已成功的群目标不会重复生成
            self.assertEqual(calls, [1, 1])
        finally:
            plugin.core.write_day = orig_api
            plugin.teardown()
            ctx.tasks.close()

    def test_diary_busy_window_expires(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._write_chat(tmp.name, 'group', GROUP)
        ctx, plugin, calls = self._setup_ctx(tmp.name)
        try:
            with HeldGate(ctx.tasks.model_gate):
                with patch('time.localtime', return_value=self._mock_time()):
                    plugin.tick()
            self.assertIn(('group', GROUP), plugin._diary_pending)
            next_day = time.strptime('2026-12-22 23:55', '%Y-%m-%d %H:%M')
            with patch('time.localtime', return_value=next_day):
                plugin.tick()
            self.assertEqual(plugin._diary_expired, 1)
            self.assertFalse(plugin._diary_pending)
            self.assertEqual(plugin._diary_retry_day, '')
        finally:
            plugin.teardown()
            ctx.tasks.close()

    def test_diary_read_only_never_requests_model(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._write_chat(tmp.name, 'group', GROUP)
        ctx, plugin, calls = self._setup_ctx(tmp.name, read_only=True)
        try:
            with HeldGate(ctx.tasks.model_gate):
                with patch('time.localtime', return_value=self._mock_time()):
                    plugin.tick()
            self.assertEqual(calls, [])
            self.assertFalse(os.path.exists(os.path.join(tmp.name, 'diary')))
        finally:
            plugin.teardown()
            ctx.tasks.close()

if __name__ == '__main__':
    unittest.main(verbosity=2)
