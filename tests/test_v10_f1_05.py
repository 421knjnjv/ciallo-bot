# -*- coding: utf-8 -*-
"""V10 F1-05 回归：配置校验、并发保存保护与控制台生效状态。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.config import (Config, ConfigConflictError, ConfigError,  # noqa: E402
                         ConfigValidationError)
from core.context import AppContext  # noqa: E402
from plugins.console import ConsolePlugin  # noqa: E402
from plugins.observer import ObserverPlugin  # noqa: E402


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'config.json')

    def test_invalid_auth_mode_and_negative_numbers_rejected(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'console': {'auth': 'unknown-mode'},
                       'onebot': {'dedup_seconds': -1, 'max_body_bytes': float('nan')}},
                      handle)
        cfg = Config(self.path, {}).load()
        self.assertEqual(cfg.status, 'invalid')
        joined = '; '.join(cfg.errors)
        self.assertIn('console.auth', joined)
        self.assertIn('onebot.dedup_seconds', joined)
        self.assertIn('onebot.max_body_bytes', joined)

    def test_save_candidate_validated_without_disk_change(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'console': {'port': 5711}, 'keep': 1}, handle)
        cfg = Config(self.path, {}).load()
        before = open(self.path, encoding='utf-8').read()

        def bad(candidate):
            candidate['console']['port'] = 99999

        with self.assertRaises(ConfigValidationError):
            cfg.mutate(bad)
        self.assertEqual(open(self.path, encoding='utf-8').read(), before)
        self.assertEqual(cfg.get('console.port'), 5711)
        # 非法候选不会写入运行数据
        cfg.set('console.port', 99999)
        with self.assertRaises(ConfigError):
            cfg.save()
        self.assertEqual(cfg.get('keep'), 1)

    def test_external_modification_blocks_silent_overwrite(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'console': {'port': 5711}, 'a': 1}, handle)
        cfg = Config(self.path, {}).load()
        external = {'console': {'port': 5711}, 'a': 2}
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump(external, handle)
        cfg.set('a', 3)
        with self.assertRaises(ConfigConflictError):
            cfg.save()
        self.assertEqual(json.load(open(self.path, encoding='utf-8')), external)


class ConcurrentSaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'config.json')
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'a': {'n': 0}, 'b': {'n': 0}, 'keep': True}, handle)
        self.cfg = Config(self.path, {}).load()

    def test_concurrent_section_updates_not_lost(self):
        def bump(section):
            for _ in range(20):
                def apply(candidate, name=section):
                    candidate[name]['n'] = int(candidate[name]['n']) + 1
                self.cfg.mutate(apply, section=section)

        threads = [threading.Thread(target=bump, args=(name,)) for name in ('a', 'b')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.cfg.get('a.n'), 20)
        self.assertEqual(self.cfg.get('b.n'), 20)
        on_disk = json.load(open(self.path, encoding='utf-8'))
        self.assertEqual(on_disk['a']['n'], 20)
        self.assertEqual(on_disk['b']['n'], 20)
        self.assertTrue(on_disk['keep'])

    def test_stale_version_rejected(self):
        stale = self.cfg.section_version('a')
        self.cfg.update('a.n', 5, expected_version=stale)
        with self.assertRaises(ConfigConflictError):
            self.cfg.update('a.n', 6, expected_version=stale)
        self.assertEqual(self.cfg.get('a.n'), 5)


class SettingsApplyStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'config.json')
        cfg = Config(self.path, {})
        cfg.set('app.data_dir', self.tmp.name)
        cfg.set('app.log_file', 'app.log')
        cfg.set('console.enabled', False)
        cfg.set('console.password', 'pw')
        self.cfg = cfg
        self.ctx = AppContext(cfg)
        self.plugin = ConsolePlugin(self.ctx)
        self.ctx.plugins['console'] = self.plugin
        self.plugin.setup()

        class Simple:
            def on_settings(self, values):
                self.values = values
        self.simple = Simple()
        self.ctx.plugins['simple'] = self.simple

        class Plain:
            def teardown(self):
                pass
        self.ctx.plugins['plain'] = Plain()

        class Broken:
            def on_settings(self, values):
                raise RuntimeError('boom')
        self.ctx.plugins['broken'] = Broken()

        class Next:
            settings_apply = 'next'
        self.ctx.plugins['next'] = Next()

        class Reload:
            settings_apply = 'reload'
        self.ctx.plugins['reload'] = Reload()

    def tearDown(self):
        self.plugin.teardown()

    def test_observer_schema_rejects_invalid_value(self):
        observer = ObserverPlugin(self.ctx)
        self.ctx.plugins['observer'] = observer
        before = self.cfg.get('observer')
        result = self.plugin.settings_save('observer', {'threshold': 'abc', 'punish': 'nuke'})
        self.assertFalse(result.get('ok'))
        self.assertIn('threshold', result.get('error', ''))
        self.assertIn('punish', result.get('error', ''))
        self.assertEqual(self.cfg.get('observer'), before)
        ok = self.plugin.settings_save('observer', {'threshold': 5, 'punish': 'ban'})
        self.assertTrue(ok.get('ok'))
        self.assertEqual(ok.get('apply_status'), 'applied')
        self.assertEqual(observer.threshold, 5)
        self.assertEqual(observer.punish, 'ban')

    def test_apply_status_variants(self):
        saved = self.plugin.settings_save('simple', {'x': 1})
        self.assertEqual(saved.get('apply_status'), 'applied')
        self.assertTrue(saved.get('applied'))
        self.assertFalse(saved.get('restart_required'))
        self.assertEqual(self.simple.values.get('x'), 1)

        plain = self.plugin.settings_save('plain', {'x': 1})
        self.assertEqual(plain.get('apply_status'), 'restart_required')
        self.assertTrue(plain.get('restart_required'))
        self.assertFalse(plain.get('applied'))

        nxt = self.plugin.settings_save('next', {'x': 1})
        self.assertEqual(nxt.get('apply_status'), 'next')
        reload = self.plugin.settings_save('reload', {'x': 1})
        self.assertEqual(reload.get('apply_status'), 'reload_required')

        broken = self.plugin.settings_save('broken', {'x': 1})
        self.assertTrue(broken.get('ok'))
        self.assertEqual(broken.get('apply_status'), 'apply_failed')
        self.assertFalse(broken.get('applied'))
        self.assertIn('应用失败', broken.get('warning'))

    def test_get_exposes_version_and_apply_mode(self):
        got = self.plugin.settings_get('simple')
        self.assertIn('version', got)
        self.assertEqual(got.get('apply_mode'), 'immediate')
        self.assertEqual(self.plugin.settings_get('plain').get('apply_mode'), 'restart')

    def test_console_save_conflict_detected(self):
        got = self.plugin.settings_get('simple')
        version = got['version']
        # 另一处先修改同一配置段
        other = self.plugin.settings_save('simple', {'x': 2})
        self.assertTrue(other.get('ok'))
        result = self.plugin.settings_save('simple', {'x': 3}, expected_version=version)
        self.assertFalse(result.get('ok'))
        self.assertEqual(result.get('code'), 'conflict')
        self.assertEqual(result.get('http_status'), 409)
        self.assertEqual(self.cfg.get('simple').get('x'), 2)
        # 用最新版本重试成功
        retry = self.plugin.settings_save('simple', {'x': 3},
                                          expected_version=other.get('version'))
        self.assertTrue(retry.get('ok'))
        self.assertEqual(self.cfg.get('simple').get('x'), 3)

    def test_console_auth_change_requires_restart(self):
        result = self.plugin.settings_save('console', {'keep_alive': False})
        self.assertTrue(result.get('ok'))
        self.assertEqual(result.get('apply_status'), 'restart_required')
        self.assertTrue(result.get('restart_required'))
        self.assertIn('重启', result.get('warning'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
