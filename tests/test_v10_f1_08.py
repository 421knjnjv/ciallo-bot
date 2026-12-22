# -*- coding: utf-8 -*-
"""V10 F1-08 回归：计量报表、定时任务和知识库增量状态。

覆盖：
  · usage 保留策略（prune 幂等、保留期）、按日聚合（重复/重启结果一致）与增量读取；
  · Scheduler 重启后到期任务补跑、执行期间不重复调度、next_at 在实际开始执行时推进；
  · kb 用当前语句 rowcount 统计新增（total_changes 不会把重复导入计为新增）；
  · kb 增量导入状态持久化（重复导入/重启跳过未变化文件），ingest_all 返回准确统计；
  · diary 按天持久化生成状态，繁忙重启后继续未完成目标、已完成目标不重复生成。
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

from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from core.scheduler import Scheduler  # noqa: E402
from core.tasks import TaskBusy  # noqa: E402
from plugins.kb import KBPlugin, KnowledgeBase  # noqa: E402
from plugins.usage import UsagePlugin  # noqa: E402


class UsageRetentionAndDailyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'usage.jsonl')

    def _plugin(self, **extra):
        plugin = UsagePlugin.__new__(UsagePlugin)
        plugin.file = self.path
        plugin.holidays = set()
        plugin.search_price = 0.005
        plugin.retention_days = 90
        plugin.daily_file = os.path.join(self.tmp.name, 'usage.daily.json')
        plugin.logger = type('L', (), {
            'warning': lambda *a, **k: None, 'info': lambda *a, **k: None})()
        for key, value in extra.items():
            setattr(plugin, key, value)
        return plugin

    @staticmethod
    def _row(ts, prompt=10, completion=2, kind='chat', **extra):
        row = {'ts': int(ts), 'kind': kind, 'model': 'deepseek-chat',
               'prompt': prompt, 'completion': completion, 'cached': 0}
        row.update(extra)
        return row

    def _write(self, rows):
        with open(self.path, 'w', encoding='utf-8') as handle:
            for row in rows:
                handle.write(json.dumps(row) + '\n')

    def test_prune_removes_expired_and_is_idempotent(self):
        now = 1800000000.0
        rows = [self._row(now - 100 * 86400, prompt=1, completion=1),
                self._row(now - 10 * 86400, prompt=2, completion=2),
                self._row(now - 10 * 86400, prompt=3, completion=3, kind='diary')]
        self._write(rows)
        plugin = self._plugin(retention_days=30)
        self.assertEqual(plugin.prune(now=now), 1)
        self.assertEqual(plugin.prune(now=now), 0)
        left = plugin._rows()
        self.assertEqual(len(left), 2)
        self.assertEqual([r['prompt'] for r in left], [2, 3])
        # 保留期设为 0 表示不清理
        self._write(rows)
        plugin.retention_days = 0
        self.assertEqual(plugin.prune(now=now), 0)
        self.assertEqual(len(plugin._rows()), 3)
        # 保留期重新设为 30：文件已重写回含过期行的版本，再清理一次仍只删过期行
        plugin.retention_days = 30
        self.assertEqual(plugin.prune(now=now), 1)
        self.assertEqual(plugin.prune(now=now), 0)

    def test_daily_aggregate_deterministic_across_restart(self):
        day = time.mktime(time.strptime('2026-11-06 10:00', '%Y-%m-%d %H:%M'))
        rows = [self._row(day, prompt=100, completion=10),
                self._row(day + 60, prompt=50, completion=5, kind='diary'),
                self._row(day + 120, prompt=0, completion=0, unknown=1, status='unknown'),
                self._row(day + 180, prompt=0, completion=0, status='error', error='timeout'),
                self._row(day + 240, prompt=0, completion=0, requests=2, kind='search')]
        self._write(rows)
        plugin = self._plugin()
        first = plugin.refresh_daily(now=1)
        with open(plugin.daily_path(), encoding='utf-8') as handle:
            on_disk_first = handle.read()
        # 重复执行（同一实例 + 新实例模拟重启）输出一致
        self.assertEqual(plugin.refresh_daily(now=2), first)
        restarted = self._plugin()
        self.assertEqual(restarted.refresh_daily(now=3), first)
        with open(plugin.daily_path(), encoding='utf-8') as handle:
            self.assertEqual(handle.read(), on_disk_first)
        bucket = first['days'][time.strftime('%Y-%m-%d', time.localtime(day))]
        self.assertEqual(bucket['calls'], 5)
        self.assertEqual(bucket['prompt'], 150)
        self.assertEqual(bucket['completion'], 15)
        self.assertEqual(bucket['unknown'], 1)
        self.assertEqual(bucket['failed'], 1)
        self.assertEqual(bucket['requests'], 2)
        self.assertEqual(bucket['by_kind']['chat']['calls'], 3)
        self.assertEqual(bucket['by_kind']['diary']['prompt'], 50)

    def test_incremental_row_cache_and_report_consistent(self):
        now = time.time()
        self._write([self._row(now - 60, prompt=100, completion=10)])
        plugin = self._plugin()
        first = plugin.report(1, now=now + 10)
        # 追加一行后只读新增部分，报表结果与全量重读一致
        with open(self.path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(self._row(now - 30, prompt=200, completion=20,
                                              kind='diary')) + '\n')
        second = plugin.report(1, now=now + 10)
        fresh = self._plugin()
        self.assertEqual(second, fresh.report(1, now=now + 10))
        self.assertNotEqual(first, second)
        self.assertIn('聊天 1 次：入 100 / 出 10', second)
        # prune 改写文件后缓存失效，读取新内容
        self.assertEqual(plugin.prune(now=now + 2 * 86400, keep_days=1), 2)
        self.assertEqual(plugin._rows(), [])

    def test_prune_keeps_unparseable_lines_and_warns(self):
        now = 1800000000.0
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(self._row(now - 100 * 86400, prompt=1, completion=1)) + '\n')
            handle.write('not-json-line\n')
            handle.write(json.dumps(self._row(now - 10 * 86400, prompt=2, completion=2)) + '\n')
            handle.write('[1, 2, 3]\n')
        warnings = []
        plugin = self._plugin(retention_days=30)
        plugin.logger = type('L', (), {
            'warning': lambda self, fmt, *a, **k: warnings.append(fmt % a if a else fmt),
            'info': lambda *a, **k: None})()
        self.assertEqual(plugin.prune(now=now), 1)
        with open(self.path, encoding='utf-8') as handle:
            lines = [line.strip() for line in handle if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertIn('not-json-line', lines)
        self.assertIn('[1, 2, 3]', lines)
        self.assertTrue(warnings)
        # 第二次清理没有过期行，不再改动
        self.assertEqual(plugin.prune(now=now), 0)
        self.assertEqual(len(plugin._rows()), 1)

    def test_concurrent_append_report_and_prune_no_loss_no_duplicate(self):
        now = time.time()
        row = self._row(now - 400 * 86400, prompt=1, completion=1)
        self._write([row])
        plugin = self._plugin(retention_days=30)
        # 先预热缓存，使并发阶段走增量读取路径
        plugin.report(1, now=now)
        total = 120
        errors = []

        def writer(start):
            try:
                for i in range(start, start + 20):
                    plugin._append(self._row(now - 60, prompt=10 + i, completion=1))
            except Exception as error:
                errors.append(error)

        def reader():
            try:
                for _ in range(40):
                    plugin.report(1, now=now + 5)
                    plugin._rows_cached()
            except Exception as error:
                errors.append(error)

        def pruner():
            try:
                for _ in range(4):
                    plugin.prune(now=now + 5)
                    time.sleep(0.002)
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=writer, args=(i * 20,)) for i in range(6)]
        threads += [threading.Thread(target=reader) for _ in range(3)]
        threads.append(threading.Thread(target=pruner))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        rows = plugin._rows()
        prompts = [int(r.get('prompt') or 0) for r in rows]
        self.assertEqual(len(rows), total)
        self.assertEqual(sorted(prompts), sorted(10 + i for i in range(total)))
        # 缓存与全量重读一致，不重复也不遗漏
        self.assertEqual(sorted(int(r.get('prompt') or 0) for r in plugin._rows_cached()),
                         sorted(prompts))
        text = plugin.report(1, now=now + 5)
        self.assertIn('共 %d 次调用' % total, text)

    def test_setup_registers_scheduled_jobs(self):
        cfg = Config(os.path.join(self.tmp.name, 'c.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        ctx = AppContext(cfg)
        plugin = UsagePlugin(ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        self.assertIn('usage:prune', ctx.scheduler.jobs)
        self.assertIn('usage:daily', ctx.scheduler.jobs)
        self.assertEqual(plugin.retention_days, 90)
        self.assertIn('usage', ctx.services)


class SchedulerRestartTests(unittest.TestCase):
    def test_due_job_not_lost_when_stopped_and_restarted(self):
        scheduler = Scheduler(workers=1)
        calls = []
        scheduler.add('job', 60, lambda: calls.append(1), immediate=True)
        # 未 start 就 stop/移除类情形：任务保持到期状态，重启后补跑
        scheduler.start()
        deadline = time.time() + 2
        while not calls and time.time() < deadline:
            time.sleep(0.01)
        scheduler.stop(wait=True)
        self.assertEqual(calls, [1])
        calls.clear()
        # 停止后重新启动不会立即重复执行（next_at 已推进）
        scheduler.start()
        time.sleep(0.2)
        scheduler.stop(wait=True)
        self.assertEqual(calls, [])

    def test_cancelled_submission_does_not_advance_next_at(self):
        scheduler = Scheduler(workers=1)
        scheduler.add('slow', 60, lambda: None, immediate=True)
        job = scheduler.jobs['slow']
        before = job.next_at
        # 正常开始执行才推进 next_at
        scheduler._run(job, threading.Event())
        self.assertGreater(job.next_at, before)
        # 停止信号已置位：未真正执行，不推进 next_at
        stop = threading.Event()
        stop.set()
        mark = job.next_at
        scheduler._run(job, stop)
        self.assertEqual(job.next_at, mark)

    def test_running_job_not_scheduled_twice_and_next_at_on_start(self):
        scheduler = Scheduler(workers=2)
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def work():
            calls.append(time.time())
            entered.set()
            release.wait(3)

        scheduler.add('once', 1.0, work, immediate=True)
        job = scheduler.jobs['once']
        job.next_at = time.time() - 1
        scheduler.start()
        try:
            self.assertTrue(entered.wait(2))
            started = job.last_run
            self.assertGreaterEqual(started, 1)
            self.assertAlmostEqual(job.next_at, started + job.interval, delta=0.5)
            # 执行时间超过间隔，期间仍不会并发重复调度
            time.sleep(1.3)
            self.assertEqual(len(calls), 1)
            snap = scheduler.snapshot()
            self.assertTrue(snap[0]['running'])
            self.assertIn('next_at', snap[0])
        finally:
            release.set()
            scheduler.stop(wait=True)
        self.assertEqual(job.runs, 1)


class KBIncrementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _plugin(self, sources=None, db='kb.db'):
        cfg = Config(os.path.join(self.tmp.name, 'c.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        cfg.set('kb.file', db)
        cfg.set('kb.sources', sources or [])
        ctx = AppContext(cfg)
        plugin = KBPlugin(ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        return ctx, plugin

    @staticmethod
    def _text(marker, extra=''):
        return ('%s 用于验证增量导入计数准确性的长文本内容。' % marker) + extra

    def test_duplicate_ingest_not_counted_as_added_after_total_changes(self):
        kb = KnowledgeBase(os.path.join(self.tmp.name, 'k.db'))
        self.addCleanup(kb.close)
        text = self._text('TOTAL_CHANGES_MARKER') + ('填充' * 300)
        first = kb.ingest('a.md', text)
        self.assertGreaterEqual(first, 2)
        # total_changes 已经 > 0；重复导入必须返回 0 而不是继续累加
        self.assertEqual(kb.ingest('a.md', text), 0)
        self.assertEqual(kb.ingest('a.md', text), 0)
        # 换一个新来源首次导入也只算真实新增
        other = kb.ingest('b.md', self._text('OTHER_MARKER'))
        self.assertEqual(other, 1)
        self.assertEqual(kb.ingest('b.md', self._text('OTHER_MARKER')), 0)

    def test_sync_added_count_and_state_persist_across_restart(self):
        path = os.path.join(self.tmp.name, 'docs')
        os.makedirs(path)
        f = os.path.join(path, 'a.md')
        with open(f, 'w', encoding='utf-8') as handle:
            handle.write(self._text('SYNC_MARKER_A'))
        _ctx, plugin = self._plugin([{'path': path, 'visibility': 'public'}])
        kb = _ctx.get('kb')
        state = kb.source_state(f)
        self.assertIsNotNone(state)
        self.assertEqual(state['status'], 'ok')
        self.assertEqual(state['chunks'], 1)
        self.assertEqual(state['added'], 1)
        meta = plugin._source_files()[f]
        self.assertTrue(plugin.ingest_file(f, meta=meta, detailed=True)['skipped'])
        # 内容修改：重新写入并新增计数准确
        with open(f, 'w', encoding='utf-8') as handle:
            handle.write(self._text('SYNC_MARKER_B') + ('加长' * 300))
        meta = plugin._source_files()[f]
        result = plugin.ingest_file(f, meta=meta, detailed=True)
        self.assertFalse(result['skipped'])
        self.assertGreaterEqual(result['added'], 2)
        self.assertEqual(result['chunks'], kb.source_state(f)['chunks'])
        # 重复合并：结果 0 条新增
        again = plugin.ingest_file(f, meta=meta, detailed=True)
        self.assertTrue(again['skipped'])
        self.assertEqual(again['added'], 0)
        before_state = kb.source_state(f)
        plugin.teardown()
        # 重启后加载同一数据库：未变化文件跳过，状态一致
        ctx2, plugin2 = self._plugin([{'path': path, 'visibility': 'public'}])
        kb2 = ctx2.get('kb')
        state2 = kb2.source_state(f)
        self.assertEqual(state2['digest'], before_state['digest'])
        self.assertEqual(state2['chunks'], result['chunks'])
        summary = plugin2.ingest_all()
        self.assertEqual(summary['skipped'], 1)
        self.assertEqual(summary['added'], 0)
        self.assertEqual(summary['failed'], 0)
        self.assertEqual(summary['checked'], 1)

    def test_ingest_all_summary_and_error_state(self):
        path = os.path.join(self.tmp.name, 'docs2')
        os.makedirs(path)
        good = os.path.join(path, 'good.md')
        with open(good, 'w', encoding='utf-8') as handle:
            handle.write(self._text('GOOD_MARKER'))
        bad = os.path.join(path, 'bad.md')
        with open(bad, 'w', encoding='utf-8') as handle:
            handle.write(self._text('BAD_MARKER'))
        _ctx, plugin = self._plugin([{'path': path, 'visibility': 'public'}])
        kb = _ctx.get('kb')
        first = plugin.ingest_all()
        self.assertEqual(first['checked'], 2)
        self.assertEqual(first['added'], 0)
        self.assertEqual(first['skipped'], 2)
        # 修改其中一个文件后仅新增该文件
        with open(good, 'a', encoding='utf-8') as handle:
            handle.write('追加内容 ' + ('补充' * 300))
        second = plugin.ingest_all()
        self.assertGreaterEqual(second['added'], 1)
        self.assertEqual(second['skipped'], 1)
        self.assertEqual(second['failed'], 0)
        # 模拟读取失败：记录错误状态
        with patch('builtins.open', side_effect=PermissionError('denied')):
            res = plugin.ingest_file(bad, meta=plugin._source_files()[bad], detailed=True)
        self.assertEqual(res['status'], 'error')
        self.assertEqual(res['added'], 0)
        self.assertEqual(kb.source_state(bad)['status'], 'error')
        # 来源移除后状态表也清理
        plugin.sources = []
        plugin.ingest_all()
        self.assertIsNone(kb.source_state(good))


class DiaryStatePersistenceTests(unittest.TestCase):
    GROUP = 2000000005
    OWNER = 1000000003

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write_chat(self, kind, key, date='2026-12-21'):
        logs = os.path.join(self.tmp.name, 'logs')
        os.makedirs(logs, exist_ok=True)
        path = os.path.join(logs, 'chat-%s.jsonl' % date)
        with open(path, 'a', encoding='utf-8') as handle:
            for i in range(4):
                handle.write(json.dumps({'kind': kind, 'key': str(key), 'role': 'user',
                                         'name': '甲', 'text': '内容%d聊点日常' % i,
                                         'ts': time.time()}, ensure_ascii=False) + '\n')

    def _plugin(self, groups=None):
        from plugins.diary import DiaryPlugin
        cfg = Config(os.path.join(self.tmp.name, 'c.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        cfg.set('diary.dir', 'diary')
        cfg.set('diary.logs', 'logs')
        cfg.set('diary.groups', groups if groups is not None else [self.GROUP])
        cfg.set('diary.read_only', False)
        cfg.set('persona.owner', self.OWNER)
        ctx = AppContext(cfg)
        calls = []

        def llm(messages, **kw):
            calls.append(1)
            return '今天的日记写得很长很长足够三十个字以上，记录了群里的日常事情和心情。'

        ctx.provide('llm', llm)
        plugin = DiaryPlugin(ctx)
        plugin.setup()
        return ctx, plugin, calls

    def _clock(self, hour=23, minute=55, day='2026-12-21'):
        return time.strptime('%s %02d:%02d' % (day, hour, minute), '%Y-%m-%d %H:%M')

    def test_busy_state_persists_and_restart_continues_without_duplicate(self):
        self._write_chat('group', self.GROUP)
        self._write_chat('private', self.OWNER)
        ctx, plugin, calls = self._plugin()
        orig_api = plugin.core.write_day

        def flaky(api, kind, key, date, force=False):
            if kind == 'private':
                raise TaskBusy('model', 'busy')
            return orig_api(api, kind, key, date, force=force)

        plugin.core.write_day = flaky
        try:
            with patch('time.localtime', return_value=self._clock()):
                plugin.tick()
            self.assertEqual(len(calls), 1)
            self.assertEqual(plugin.done_day, '')
            self.assertTrue(os.path.exists(plugin.state_file))
            with open(plugin.state_file, encoding='utf-8') as handle:
                saved = json.load(handle)
            self.assertIn(['private', str(self.OWNER)], saved['pending'])
            self.assertIn(['group', str(self.GROUP)], saved['done'])
        finally:
            plugin.core.write_day = orig_api
            plugin.teardown()
            ctx.tasks.close()
        # 重启（新实例）：从状态文件恢复待处理目标，只补生成失败的私聊
        ctx2, plugin2, calls2 = self._plugin()
        try:
            with patch('time.localtime', return_value=self._clock()):
                plugin2.tick()
            self.assertEqual(len(calls2), 1)
            self.assertEqual(plugin2.done_day, '2026-12-21')
            self.assertFalse(plugin2._diary_pending)
            # 已完成的两个目标都只生成一次
            self.assertTrue(os.path.exists(os.path.join(
                self.tmp.name, 'diary', 'group-%s' % self.GROUP, '2026-12-21.md')))
            self.assertTrue(os.path.exists(os.path.join(
                self.tmp.name, 'diary', 'private-%s' % self.OWNER, '2026-12-21.md')))
            with patch('time.localtime', return_value=self._clock()):
                plugin2.tick()
            self.assertEqual(len(calls2), 1)
        finally:
            plugin2.teardown()
            ctx2.tasks.close()

    def test_cross_day_clears_previous_done_and_saves_new_day_done(self):
        self._write_chat('group', self.GROUP, '2026-12-21')
        self._write_chat('private', self.OWNER, '2026-12-21')
        self._write_chat('group', self.GROUP, '2026-12-22')
        self._write_chat('private', self.OWNER, '2026-12-22')
        ctx, plugin, calls = self._plugin()
        orig_api = plugin.core.write_day

        def flaky(api, kind, key, date, force=False):
            if kind == 'private':
                raise TaskBusy('model', 'busy')
            return orig_api(api, kind, key, date, force=force)

        plugin.core.write_day = flaky
        try:
            # 第 1 天：群成功、私聊 TaskBusy；状态文件只记录第 1 天完成/待处理
            with patch('time.localtime', return_value=self._clock(day='2026-12-21')):
                plugin.tick()
            self.assertEqual(len(calls), 1)
            self.assertEqual(plugin.done_day, '')
            self.assertEqual(plugin._diary_done, {('group', self.GROUP)})
            # 第 2 天同一长驻实例：前一天的 done 不得排除群目标
            plugin.core.write_day = orig_api
            with patch('time.localtime', return_value=self._clock(day='2026-12-22')):
                plugin.tick()
            self.assertEqual(len(calls), 3)
            self.assertEqual(plugin.done_day, '2026-12-22')
            self.assertFalse(plugin._diary_pending)
            for kind, key in (('group', self.GROUP), ('private', self.OWNER)):
                for day in ('2026-12-21', '2026-12-22'):
                    if kind == 'private' and day == '2026-12-21':
                        continue
                    self.assertTrue(os.path.exists(os.path.join(
                        self.tmp.name, 'diary', '%s-%s' % (kind, key), '%s.md' % day)),
                        (kind, key, day))
            with open(plugin.state_file, encoding='utf-8') as handle:
                saved = json.load(handle)
            self.assertEqual(saved['day'], '2026-12-22')
            self.assertEqual(sorted(saved['done']),
                             sorted([['group', str(self.GROUP)],
                                     ['private', str(self.OWNER)]]))
            self.assertEqual(saved['pending'], [])
        finally:
            plugin.core.write_day = orig_api
            plugin.teardown()
            ctx.tasks.close()

    def test_consecutive_busy_two_days_and_restart_second_day(self):
        self._write_chat('group', self.GROUP, '2026-12-21')
        self._write_chat('private', self.OWNER, '2026-12-21')
        self._write_chat('group', self.GROUP, '2026-12-22')
        self._write_chat('private', self.OWNER, '2026-12-22')
        ctx, plugin, calls = self._plugin()
        orig_api = plugin.core.write_day
        plugin.core.write_day = lambda *a, **k: (_ for _ in ()).throw(TaskBusy('model', 'busy'))
        try:
            with patch('time.localtime', return_value=self._clock(day='2026-12-21')):
                plugin.tick()
            with patch('time.localtime', return_value=self._clock(day='2026-12-22')):
                plugin.tick()
            self.assertEqual(plugin.done_day, '')
            self.assertEqual(plugin._diary_done, set())
            with open(plugin.state_file, encoding='utf-8') as handle:
                saved = json.load(handle)
            # 连续繁忙两天：第 1 天过期计入，状态文件只含第 2 天待处理，不含 “已完成”
            self.assertGreaterEqual(plugin._diary_expired, 2)
            self.assertEqual(saved['day'], '2026-12-22')
            self.assertEqual(saved['done'], [])
            self.assertEqual(sorted(saved['pending']),
                             sorted([['group', str(self.GROUP)],
                                     ['private', str(self.OWNER)]]))
        finally:
            plugin.core.write_day = orig_api
            plugin.teardown()
            ctx.tasks.close()
        # 第 2 天重启后：从状态恢复两个待处理目标并全部补写
        ctx2, plugin2, calls2 = self._plugin()
        try:
            with patch('time.localtime', return_value=self._clock(day='2026-12-22')):
                plugin2.tick()
            self.assertEqual(len(calls2), 2)
            self.assertEqual(plugin2.done_day, '2026-12-22')
            for kind, key in (('group', self.GROUP), ('private', self.OWNER)):
                self.assertTrue(os.path.exists(os.path.join(
                    self.tmp.name, 'diary', '%s-%s' % (kind, key), '2026-12-22.md')))
        finally:
            plugin2.teardown()
            ctx2.tasks.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
