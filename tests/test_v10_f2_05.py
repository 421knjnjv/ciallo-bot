# -*- coding: utf-8 -*-
"""V10 F2-05 回归：用量聚合查询有界、保留期限、诊断/控制台体验。

覆盖：
  · report/summary 走日聚合索引：预热后不再重复解析全量记录，追加只解析新增行；
  · 跨日窗口边界日精确裁剪，结果与逐行暴力计算一致；
  · 保留期限生效：prune 删除过期行、refresh_daily 仍与记录一致、诊断可观察；
  · 健康诊断包含 usage 计数/保留策略且不泄露配置值；
  · 控制台 overview.usage / /api/usage / on_settings 即时生效 / schema 校验。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import health as healthmod  # noqa: E402
from core.config import Config, validate_schema  # noqa: E402
from core.context import AppContext  # noqa: E402
from plugins.console import ConsolePlugin  # noqa: E402
from plugins.usage import UsagePlugin  # noqa: E402


class UsageAggregationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'usage.jsonl')
        self.daily = os.path.join(self.tmp.name, 'usage.daily.json')

    def _plugin(self, **extra):
        plugin = UsagePlugin.__new__(UsagePlugin)
        plugin.file = self.path
        plugin.holidays = set()
        plugin.search_price = 0.005
        plugin.retention_days = 90
        plugin.daily_file = self.daily
        plugin.logger = type('L', (), {
            'warning': lambda *a, **k: None, 'info': lambda *a, **k: None})()
        for key, value in extra.items():
            setattr(plugin, key, value)
        return plugin

    @staticmethod
    def _row(ts, prompt=10, completion=2, kind='chat', model='deepseek-chat', **extra):
        row = {'ts': int(ts), 'kind': kind, 'model': model,
               'prompt': prompt, 'completion': completion, 'cached': 0}
        row.update(extra)
        return row

    def _write(self, rows, mode='w'):
        with open(self.path, mode, encoding='utf-8') as handle:
            for row in rows:
                handle.write(json.dumps(row) + '\n')

    def test_report_uses_day_index_not_full_rescan(self):
        day = time.mktime(time.strptime('2026-11-06 10:00', '%Y-%m-%d %H:%M'))
        rows = []
        for i in range(200):
            rows.append(self._row(day + i * 60, prompt=100 + i, completion=10))
        self._write(rows)
        plugin = self._plugin()
        first = plugin.report(3, now=day + 3600)
        # 预热后再查询：不重新解析文件，只读 stat/内存索引
        with patch('plugins.usage._parse_rows',
                   side_effect=AssertionError('不应重新解析全量记录')):
            second = plugin.report(3, now=day + 3600)
        self.assertEqual(first, second)
        self.assertIn('共 200 次调用', second)
        # 追加一行：只解析新增部分，结果累加
        self._write([self._row(day + 7200, prompt=50, completion=5, kind='diary')], mode='a')
        with patch('plugins.usage._parse_rows',
                   wraps=__import__('plugins.usage', fromlist=['_parse_rows'])._parse_rows) as spy:
            third = plugin.report(3, now=day + 3600)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(len(spy.call_args[0][0].strip().splitlines()), 1)
        self.assertIn('共 201 次调用', third)
        self.assertIn('日记 1 次：入 50 / 出 5', third)

    def test_report_boundary_day_matches_bruteforce(self):
        day1 = time.mktime(time.strptime('2026-11-05 00:00', '%Y-%m-%d %H:%M'))
        day2 = day1 + 86400
        rows = []
        for offset in range(0, 48, 2):
            ts = day1 + offset * 3600 + 1800
            rows.append(self._row(ts, prompt=100 + offset, completion=5,
                                  kind='chat' if offset % 4 else 'search',
                                  requests=1 if offset % 4 == 0 else 0))
        self._write(rows)
        plugin = self._plugin()
        now = day2 + 12 * 3600          # 窗口起点落在第二天中午，跨边界日
        since = now - 1 * 86400
        # 暴力逐行计算期望值
        picked = [r for r in rows if float(r.get('ts') or 0) >= since]
        self.assertTrue(picked)
        self.assertLess(len(picked), len(rows))
        text = plugin.report(1, now=now)
        self.assertIn('共 %d 次调用' % len(picked), text)
        total_in = sum(r['prompt'] for r in picked)
        self.assertIn('合计：输入 %s' % format(total_in, ','), text)
        summary = plugin.summary(1, now=now)
        self.assertEqual(summary['calls'], len(picked))
        self.assertEqual(summary['prompt'], sum(r['prompt'] for r in picked))
        self.assertEqual(summary['requests'], sum(r.get('requests', 0) for r in picked))
        # 日聚合落盘仍覆盖所有记录（不受报表窗口影响）
        daily = plugin.refresh_daily(now=now)
        self.assertEqual(sum(v['calls'] for v in daily['days'].values()), len(rows))
        self.assertEqual(len(daily['days']), 2)

    def test_report_reflects_config_change_after_cache_warm(self):
        day = time.mktime(time.strptime('2026-11-06 10:00', '%Y-%m-%d %H:%M'))
        self._write([self._row(day, prompt=1000, completion=100),
                     self._row(day + 60, prompt=0, completion=0, requests=2, kind='search')])
        plugin = self._plugin()
        before = plugin.report(1, now=day + 3600)
        self.assertIn('¥0.010', before)     # 2 次搜索 × 0.005
        plugin.on_settings({'search_price': 0.02})
        after = plugin.report(1, now=day + 3600)
        self.assertIn('¥0.040', after)

    def test_retention_prune_and_diagnostics_observable(self):
        now = 1800000000.0
        rows = [self._row(now - 120 * 86400, prompt=1, completion=1),
                self._row(now - 5 * 86400, prompt=10, completion=2)]
        self._write(rows)
        plugin = self._plugin(retention_days=30)
        self.assertEqual(plugin.prune(now=now), 1)
        info = plugin.diagnostics()
        self.assertEqual(info['retention_days'], 30)
        self.assertEqual(info['last_prune_removed'], 1)
        self.assertEqual(info['pruned_total'], 1)
        self.assertGreater(info['last_prune_at'], 0)
        # 保留期 0 表示不清理，诊断如实展示
        plugin.retention_days = 0
        self.assertEqual(plugin.prune(now=now + 400 * 86400), 0)
        self.assertEqual(plugin.diagnostics()['retention_days'], 0)

    def test_teardown_clears_cache_and_schema(self):
        cfg = Config(os.path.join(self.tmp.name, 'c.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        cfg.set('usage.retention_days', 45)
        ctx = AppContext(cfg)
        plugin = UsagePlugin(ctx)
        plugin.setup()
        self.assertEqual(plugin.retention_days, 45)
        with open(plugin.file, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps({'ts': 1, 'kind': 'chat', 'model': '',
                                     'prompt': 1, 'completion': 1, 'cached': 0}) + '\n')
        plugin._rows_cached()
        self.assertIsNotNone(plugin._rows_state)
        plugin.teardown()
        self.assertIsNone(plugin._rows_state)
        self.assertNotIn('usage', ctx.services)
        self.assertNotIn('usage:prune', ctx.scheduler.jobs)
        self.assertEqual(validate_schema({'retention_days': 30, 'search_price': 0.01},
                                         UsagePlugin.settings_schema), [])
        self.assertTrue(validate_schema({'retention_days': -1}, UsagePlugin.settings_schema))
        self.assertTrue(validate_schema({'retention_days': 'x'}, UsagePlugin.settings_schema))


class UsageDiagnosticsAndConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.cfg.set('app.log_file', 'app.log')
        self.cfg.set('plugins.enabled', ['demo'])
        self.cfg.set('console.enabled', False)
        self.cfg.set('console.password', 'pw')
        self.ctx = AppContext(self.cfg)

    def _usage(self, **extra):
        plugin = UsagePlugin.__new__(UsagePlugin)
        plugin.file = os.path.join(self.tmp.name, 'usage.jsonl')
        plugin.holidays = set()
        plugin.search_price = 0.005
        plugin.retention_days = 90
        plugin.daily_file = os.path.join(self.tmp.name, 'usage.daily.json')
        plugin.logger = type('L', (), {
            'warning': lambda *a, **k: None, 'info': lambda *a, **k: None})()
        for key, value in extra.items():
            setattr(plugin, key, value)
        self.ctx.provide('usage', plugin, owner=plugin)
        return plugin

    def test_health_diagnostics_include_usage_without_values(self):
        now = time.time()
        plugin = self._usage()
        with open(plugin.file, 'w', encoding='utf-8') as handle:
            for i in range(3):
                handle.write(json.dumps({
                    'ts': int(now - i * 60), 'kind': 'chat', 'model': 'deepseek-chat',
                    'prompt': 100, 'completion': 10, 'cached': 0}) + '\n')
        plugin.report(1, now=now + 5)
        info = healthmod.diagnostics(self.ctx)
        self.assertEqual(set(info['components'].keys()),
                         {'entry', 'queue', 'model', 'storage', 'send', 'admin'})
        usage = info['usage']
        self.assertTrue(usage['available'])
        self.assertEqual(usage['rows'], 3)
        self.assertEqual(usage['days'], 1)
        self.assertEqual(usage['retention_days'], 90)
        self.assertEqual(usage['status'], 'ok')
        self.assertNotIn('usage', info['components'])
        dumped = json.dumps(info, ensure_ascii=False)
        self.assertNotIn(plugin.file, dumped)

    def test_usage_write_failures_surface_in_diagnostics(self):
        plugin = self._usage()
        plugin.file = os.path.join(self.tmp.name, 'no-such-dir', 'usage.jsonl')
        with patch('builtins.open', side_effect=OSError('disk full')):
            plugin._append({'ts': 1})
        info = healthmod.diagnostics(self.ctx)
        self.assertEqual(info['usage']['record_failed'], 1)
        self.assertEqual(info['usage']['status'], 'warn')
        self.assertTrue(any(i['component'] == 'usage' for i in info['issues']))
        self.assertTrue(info['healthy'])

    def test_console_overview_and_api_usage(self):
        now = time.time()
        plugin = self._usage()
        self.ctx.plugins['usage'] = plugin
        with open(plugin.file, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps({
                'ts': int(now - 60), 'kind': 'chat', 'model': 'deepseek-chat',
                'prompt': 1000, 'completion': 100, 'cached': 0}) + '\n')
            handle.write(json.dumps({
                'ts': int(now - 30), 'kind': 'search', 'model': '',
                'prompt': 0, 'completion': 0, 'cached': 0, 'requests': 2}) + '\n')
        console = ConsolePlugin(self.ctx)
        self.ctx.plugins['console'] = console
        console.setup()
        self.addCleanup(console.teardown)
        overview = console.overview()
        self.assertIn('usage', overview)
        self.assertTrue(overview['usage']['available'])
        self.assertEqual(overview['usage']['calls'], 2)
        self.assertEqual(overview['usage']['requests'], 2)
        summary = console.usage_summary(7)
        self.assertEqual(summary['calls'], 2)
        self.assertIn('chat', summary['by_kind'])
        self.assertEqual(summary['by_kind']['search']['requests'], 2)
        # 配置保存即时生效
        saved = console.settings_save('usage', {'retention_days': 15})
        self.assertTrue(saved['ok'], saved)
        self.assertEqual(plugin.retention_days, 15)
        self.assertEqual(saved['apply_status'], 'applied')
        rejected = console.settings_save('usage', {'retention_days': -5})
        self.assertFalse(rejected['ok'])
        self.assertEqual(plugin.retention_days, 15)


if __name__ == '__main__':
    unittest.main(verbosity=2)
