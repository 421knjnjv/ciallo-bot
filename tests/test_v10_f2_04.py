# -*- coding: utf-8 -*-
"""V10 F2-04 回归：情绪、人格、称呼、成长长期评测工具与固定基线。

覆盖：
  · 固定数据集结构合法（四个维度非空、ID 唯一、字段完整）；
  · 工具离线运行全部用例通过，输出报告可重复（两次运行字节一致）；
  · --check 对仓库内基线通过；人为改动基线或报告能被检出（退出码 1）；
  · 损坏/空数据集返回参数错误（退出码 2），且不写入任何文件；
  · 基线包含固定的分维度通过数与指标，可供长期比较；
  · 工具运行不修改仓库内基线文件、不读取生产配置/数据库；
  · 固定时钟/时区：跨日期与跨时区运行结果字节一致且 --check 为 0；
  · 报告不包含系统日期字面值（YYYY-MM-DD），G06 show 已归一化为 <DATE>；
  · compare_reports/--check 校验 dataset.sha256、分域数量与每个 case 的 expected/failed。
"""
import builtins
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

import tools.evaluate_longterm as lt  # noqa: E402


class LongtermEvalTests(unittest.TestCase):
    def _run(self, *args, timeout=120):
        return subprocess.run(
            [sys.executable, str(BASE / 'tools' / 'evaluate_longterm.py'), *args],
            capture_output=True, text=True, timeout=timeout)

    def test_dataset_structure_and_fixed_ids(self):
        data = lt.load_cases(lt.DEFAULT_CASES)
        for domain in lt.DOMAINS:
            self.assertTrue(data[domain], domain)
        ids = [case['id'] for domain in lt.DOMAINS for case in data[domain]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertRegex(data['_sha256'], r'^[0-9a-f]{64}$')
        # 公开合成样例只保留每域最小覆盖；完整覆盖由本地私有用例集补充。
        for domain in lt.DOMAINS:
            self.assertGreaterEqual(len(data[domain]), 1)
        ids_set = set(ids)
        for required in ('E01-baseline-neutral', 'P01-group-at-basic',
                         'A01-owner-always', 'G01-validate-accept'):
            self.assertIn(required, ids_set)

    def test_runs_offline_and_matches_baseline(self):
        before = lt.DEFAULT_BASELINE.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / 'r1.json'
            out2 = Path(tmp) / 'r2.json'
            first = self._run('--output', str(out1), '--check', '--quiet')
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            second = self._run('--output', str(out2), '--quiet')
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            report = json.loads(out1.read_text(encoding='utf-8'))
        self.assertEqual(lt.DEFAULT_BASELINE.read_bytes(), before)
        summary = report['summary']
        self.assertTrue(summary['all_passed'])
        self.assertEqual(summary['passed'], summary['total'])
        self.assertEqual(report['dataset']['sha256'], lt.load_cases(lt.DEFAULT_CASES)['_sha256'])
        for domain in lt.DOMAINS:
            self.assertEqual(summary['domains'][domain]['passed'],
                             summary['domains'][domain]['total'])
            self.assertGreater(summary['domains'][domain]['total'], 0)

    def test_baseline_is_fixed_and_comparable(self):
        baseline = json.loads(lt.DEFAULT_BASELINE.read_text(encoding='utf-8'))
        summary = baseline['summary']
        self.assertTrue(summary['all_passed'])
        self.assertEqual(summary['domains'], {
            'emotion': {'passed': 1, 'total': 1},
            'persona': {'passed': 1, 'total': 1},
            'address': {'passed': 1, 'total': 1},
            'growth': {'passed': 1, 'total': 1},
        })
        metrics = summary['metrics']
        # 合成样例覆盖四个维度；完整用例集由使用方在本地维护。
        self.assertIn('daily_plain', metrics['emotion']['tiers'])
        self.assertEqual(metrics['emotion']['steps'], 1)
        self.assertEqual(metrics['persona']['steps'], 1)
        self.assertEqual(metrics['persona']['sent'], 1)
        self.assertEqual(metrics['address']['ops'], 2)
        self.assertEqual(metrics['growth']['validate_accepted'], 1)
        self.assertEqual(len(baseline['cases']), 4)

    def test_check_detects_drift_and_compare_is_report_only(self):
        baseline = json.loads(lt.DEFAULT_BASELINE.read_text(encoding='utf-8'))
        tampered = json.loads(json.dumps(baseline))
        tampered['cases'][0]['actual'][0]['g'] = 0.99
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'baseline.json'
            bad.write_text(json.dumps(tampered, ensure_ascii=False), encoding='utf-8')
            checked = self._run('--check', '--baseline', str(bad), '--quiet')
            self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
            self.assertIn('DRIFT', checked.stdout)
            compared = self._run('--compare', str(bad), '--quiet')
            self.assertEqual(compared.returncode, 0, compared.stdout + compared.stderr)
            self.assertIn('DRIFT', compared.stdout)

    def test_invalid_dataset_exits_2_without_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / 'cases.json'
            out = Path(tmp) / 'out.json'
            for content in ('{"schema":1}', 'not json', '{"schema":2}'):
                bad.write_text(content, encoding='utf-8')
                result = self._run('--cases', str(bad), '--output', str(out), '--quiet')
                self.assertEqual(result.returncode, 2, content)
                self.assertFalse(out.exists())

    def test_tool_never_touches_production_paths(self):
        source = (BASE / 'tools' / 'evaluate_longterm.py').read_text(encoding='utf-8')
        for forbidden in ('prod/config.json', 'prod-memory.db', 'data/config.json'):
            self.assertNotIn(forbidden, source)
        self.assertIn('TemporaryDirectory', source)

    def test_compare_reports_missing_and_added_cases(self):
        baseline = json.loads(lt.DEFAULT_BASELINE.read_text(encoding='utf-8'))
        report = json.loads(json.dumps(baseline))
        report['cases'].pop()
        report['cases'][0]['pass'] = False
        diffs = lt.compare_reports(report, baseline)
        self.assertTrue(any('changed' in line for line in diffs))
        self.assertTrue(any('removed' in line for line in diffs))
        self.assertEqual(lt.compare_reports(baseline, baseline), [])

    def test_compare_reports_binds_dataset_hash_and_expected(self):
        baseline = json.loads(lt.DEFAULT_BASELINE.read_text(encoding='utf-8'))
        # 仅修改 dataset.sha256 必须检出漂移。
        hash_only = json.loads(json.dumps(baseline))
        hash_only['dataset']['sha256'] = '0' * 64
        diffs = lt.compare_reports(hash_only, baseline)
        self.assertTrue(any('dataset.sha256' in line for line in diffs), diffs)
        # 仅修改 dataset 计数/分域数量也必须检出。
        count_only = json.loads(json.dumps(baseline))
        count_only['dataset']['cases'] = int(count_only['dataset']['cases']) + 1
        self.assertTrue(any('dataset.cases' in line for line in lt.compare_reports(count_only, baseline)))
        # 仅修改一个 case 的 expected（实际行为不变）必须检出漂移。
        expected_only = json.loads(json.dumps(baseline))
        first = expected_only['cases'][0]
        first['expected'][0]['d_t'] = 'tampered'
        diffs = lt.compare_reports(expected_only, baseline)
        self.assertTrue(any(first['id'] in line and 'changed' in line for line in diffs), diffs)
        # 仅修改 failed 字段也必须检出。
        failed_only = json.loads(json.dumps(baseline))
        failed_only['cases'][0]['failed'] = ['step0:d_t']
        self.assertTrue(any('changed' in line for line in lt.compare_reports(failed_only, baseline)))
        # CLI --check 对仅改 expected 或仅改 dataset.sha256 的基线均退出 1 并输出 DRIFT。
        with tempfile.TemporaryDirectory() as tmp:
            for name, tampered in (('expected.json', expected_only), ('sha.json', hash_only)):
                path = Path(tmp) / name
                path.write_text(json.dumps(tampered, ensure_ascii=False), encoding='utf-8')
                checked = self._run('--check', '--baseline', str(path), '--quiet')
                self.assertEqual(checked.returncode, 1, name + checked.stdout + checked.stderr)
                self.assertIn('DRIFT', checked.stdout, name)

    def test_fixed_clock_ignores_real_date_and_timezone(self):
        clock = [lt.BASE_CLOCK]
        old_tz = os.environ.get('TZ')
        try:
            for zone in ('Pacific/Kiritimati', 'Pacific/Pago_Pago', 'UTC'):
                os.environ['TZ'] = zone
                if hasattr(time, 'tzset'):
                    time.tzset()
                with lt._fixed_clock(clock):
                    self.assertEqual(time.strftime('%Y-%m-%d'), '2023-11-14')
                    self.assertEqual(time.localtime().tm_year, 2023)
                    self.assertEqual(time.strftime('%Y%m%d-%H%M%S'),
                                     time.strftime('%Y%m%d-%H%M%S', time.localtime(lt.BASE_CLOCK)))
        finally:
            if old_tz is None:
                os.environ.pop('TZ', None)
            else:
                os.environ['TZ'] = old_tz
            if hasattr(time, 'tzset'):
                time.tzset()

    def test_cross_timezone_runs_are_byte_identical_and_pass_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            reports = []
            for index, zone in enumerate(('Pacific/Kiritimati', 'Pacific/Pago_Pago')):
                out = Path(tmp) / ('r%d.json' % index)
                env = dict(os.environ, TZ=zone, CIALLO_EVAL_TZ=zone)
                result = subprocess.run(
                    [sys.executable, str(BASE / 'tools' / 'evaluate_longterm.py'),
                     '--output', str(out), '--check', '--quiet'],
                    capture_output=True, text=True, timeout=120, env=env)
                self.assertEqual(result.returncode, 0, zone + result.stdout + result.stderr)
                self.assertIn('CHECK OK', result.stdout)
                reports.append(out.read_bytes())
            self.assertEqual(reports[0], reports[1])
            self.assertEqual(reports[0], lt.DEFAULT_BASELINE.read_bytes())

    def test_report_contains_no_system_date_literals(self):
        baseline_text = lt.DEFAULT_BASELINE.read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'\d{4}-\d{2}-\d{2}', baseline_text), [])
        # 直接运行一次确认运行时报告同样不含真实日期。
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'r.json'
            result = self._run('--output', str(out), '--quiet')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            raw = out.read_text(encoding='utf-8')
            self.assertEqual(re.findall(r'\d{4}-\d{2}-\d{2}', raw), [])
            report = json.loads(raw)
            self.assertEqual(report['summary']['passed'], report['summary']['total'])

    def test_runtime_does_not_open_production_paths(self):
        baseline = lt.DEFAULT_BASELINE.read_bytes()
        cases = lt.load_cases(lt.DEFAULT_CASES)
        opened = []
        real_open = builtins.open

        def tracking_open(file, *args, **kwargs):
            try:
                opened.append(os.path.abspath(os.fspath(file)))
            except TypeError:
                pass
            return real_open(file, *args, **kwargs)

        with unittest.mock.patch.object(builtins, 'open', side_effect=tracking_open):
            report = lt.build_report(cases, BASE, lt.DEFAULT_CASES)
        self.assertTrue(report['summary']['all_passed'])
        forbidden = [os.path.abspath(str(BASE / 'prod')), os.path.abspath(str(BASE / 'data'))]
        for path in opened:
            for prefix in forbidden:
                self.assertFalse(path == prefix or path.startswith(prefix + os.sep),
                                 'unexpected production path opened: ' + path)
        self.assertEqual(lt.DEFAULT_BASELINE.read_bytes(), baseline)


if __name__ == '__main__':
    unittest.main(verbosity=2)
