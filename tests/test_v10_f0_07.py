# -*- coding: utf-8 -*-
"""V10 F0-07 回归：配置损坏与关键入口就绪检查。

覆盖：
  · 配置缺失 / JSON 损坏 / 字段不合法可区分，损坏配置不静默合并为默认值，拒绝覆盖写回；
  · App 遇到损坏配置不加载任何插件（不落入全量发现模式），状态 DEGRADED 且 ready=False；
  · 正常配置 App 为 READY；可选插件失败只降级不阻断 ready；
  · OneBot 上报监听失败影响就绪；正常监听就绪；
  · Console 监听失败影响就绪；未配置凭据关闭访问属于降级；/api/health 与 overview.health 可读。
"""
import json
import os
import socket
import sys
import tempfile
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import app as appmod  # noqa: E402
from core import health as healthmod, loader  # noqa: E402
from core.config import Config, ConfigError, ConfigLoadError  # noqa: E402
from core.context import AppContext  # noqa: E402
from plugins.console import ConsolePlugin  # noqa: E402
from plugins.onebot import OneBotPlugin  # noqa: E402


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class ConfigCorruptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'config.json')

    def test_missing_is_allowed(self):
        cfg = Config(self.path, {'plugins': {'enabled': []}}).load()
        self.assertEqual(cfg.status, 'missing')
        self.assertTrue(cfg.ok)
        self.assertTrue(cfg.missing)

    def test_corrupt_json_not_merged_and_save_refused(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write('{"plugins": {"enabled": ["onebot"]}, ')
        cfg = Config(self.path, {'plugins': {'enabled': []}}).load()
        self.assertEqual(cfg.status, 'corrupt')
        self.assertFalse(cfg.ok)
        self.assertTrue(cfg.errors)
        self.assertNotIn('onebot', cfg.get('plugins.enabled'))
        with self.assertRaises(ConfigError):
            cfg.save()
        with open(self.path, encoding='utf-8') as handle:
            self.assertIn('onebot', handle.read())
        with self.assertRaises(ConfigLoadError):
            Config(self.path, {}).load(strict=True)

    def test_invalid_field_types(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'plugins': {'enabled': 'onebot'},
                       'onebot': {'listen_port': 99999, 'receive': 'yes'},
                       'console': {'port': 'abc'}}, handle)
        cfg = Config(self.path, {'plugins': {'enabled': []}}).load()
        self.assertEqual(cfg.status, 'invalid')
        self.assertFalse(cfg.ok)
        joined = '; '.join(cfg.errors)
        self.assertIn('plugins.enabled', joined)
        self.assertIn('onebot.listen_port', joined)
        self.assertIn('onebot.receive', joined)
        self.assertIn('console.port', joined)
        with self.assertRaises(ConfigError):
            cfg.save()

    def test_valid_config_loads(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'plugins': {'enabled': ['demo']},
                       'onebot': {'receive': True, 'listen_port': 5701}}, handle)
        cfg = Config(self.path, {'plugins': {'enabled': []}}).load()
        self.assertEqual(cfg.status, 'ok')
        self.assertTrue(cfg.ok)
        self.assertEqual(cfg.get('plugins.enabled'), ['demo'])


class AppReadinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'config.json')

    def _write(self, data):
        from pathlib import Path
        card = Path(self.tmp.name) / 'fixture.json'
        card.write_text(json.dumps({'schema_version': '1.0', 'id': 'fixture',
                                    'name': '测试导航员', 'description': '播报模拟航线。'}),
                        encoding='utf-8')
        data = {**data, 'persona': {'card': card.name}}
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump(data, handle)

    def test_corrupt_config_app_degraded_and_loads_nothing(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write('{broken json')
        app = appmod.App(BASE, config_path=self.path)
        try:
            self.assertFalse(app.config.ok)
            loaded = app.start()
            self.assertEqual(loaded, [])
            self.assertEqual(app.ctx.plugins, {})
            self.assertEqual(app.state, 'DEGRADED')
            self.assertFalse(app.ready)
            health = app.readiness()
            self.assertFalse(health['ready'])
            self.assertFalse(health['fully_ready'])
            self.assertEqual(health['state'], 'DEGRADED')
            self.assertEqual(health['config']['status'], 'corrupt')
            self.assertTrue(health['reasons'])
        finally:
            app.stop()
        self.assertEqual(app.state, 'STOPPED')

    def test_main_exits_nonzero_on_corrupt_config(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write('not-json')
        self.assertEqual(appmod.main(['--config', self.path]), 1)
        self.assertEqual(appmod.main(['--config', self.path, '--selftest']), 1)

    def test_normal_config_ready(self):
        self._write({'app': {'data_dir': self.tmp.name,
                             'log_file': os.path.join(self.tmp.name, 'app.log')},
                     'plugins': {'enabled': ['demo']}})
        app = appmod.App(BASE, config_path=self.path)
        try:
            loaded = app.start()
            self.assertEqual([p.name for p in loaded], ['demo'])
            self.assertEqual(app.state, 'READY')
            self.assertTrue(app.ready)
            health = app.readiness()
            self.assertTrue(health['ready'])
            self.assertTrue(health['fully_ready'])
            self.assertEqual(health['state'], 'READY')
        finally:
            app.stop()

    def test_optional_failure_degrades_but_stays_ready(self):
        self._write({'app': {'data_dir': self.tmp.name,
                             'log_file': os.path.join(self.tmp.name, 'app.log')},
                     'plugins': {'enabled': ['demo']}})
        app = appmod.App(BASE, config_path=self.path)
        try:
            app.start()
            app.ctx.load_failures['brokenopt'] = 'setup 失败'
            health = app.readiness()
            self.assertTrue(health['ready'])
            self.assertFalse(health['fully_ready'])
            self.assertEqual(health['state'], 'DEGRADED')
            self.assertTrue(any('brokenopt' in r for r in health['reasons']))
        finally:
            app.stop()


class EntryReadinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.cfg.set('app.log_file', 'app.log')
        self.cfg.set('plugins.enabled', ['onebot', 'console', 'demo'])

    def test_onebot_listen_failure_not_ready(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(('127.0.0.1', 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)
        self.cfg.set('onebot.receive', True)
        self.cfg.set('onebot.listen_host', '127.0.0.1')
        self.cfg.set('onebot.listen_port', port)
        self.cfg.set('console.enabled', False)
        ctx = AppContext(self.cfg)
        onebot = OneBotPlugin(ctx)
        onebot.setup()
        self.addCleanup(onebot.teardown)
        ctx.plugins['onebot'] = onebot
        state = onebot.readiness()
        self.assertFalse(state['ready'])
        self.assertTrue(state['listening'] is False)
        self.assertTrue(state['reasons'])
        health = healthmod.assess(ctx)
        self.assertFalse(health['ready'])
        self.assertFalse(health['fully_ready'])
        self.assertEqual(health['state'], 'DEGRADED')
        self.assertIn('onebot', health['essential'])

    def test_onebot_normal_listening_ready(self):
        self.cfg.set('onebot.receive', True)
        self.cfg.set('onebot.listen_host', '127.0.0.1')
        self.cfg.set('onebot.listen_port', free_port())
        self.cfg.set('console.enabled', False)
        ctx = AppContext(self.cfg)
        onebot = OneBotPlugin(ctx)
        onebot.setup()
        self.addCleanup(onebot.teardown)
        ctx.plugins['onebot'] = onebot
        state = onebot.readiness()
        self.assertTrue(state['ready'])
        self.assertTrue(state['listening'])
        # console 被 enabled=False 显式关闭时视为可选未启用，不应影响就绪
        console = ConsolePlugin(ctx)
        console.setup()
        self.addCleanup(console.teardown)
        ctx.plugins['console'] = console
        self.assertTrue(console.readiness()['ready'])
        health = healthmod.assess(ctx)
        self.assertTrue(health['ready'])
        self.assertTrue(health['fully_ready'])

    def test_console_listen_failure_and_closed_degrade(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(('127.0.0.1', 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)
        self.cfg.set('onebot.receive', False)
        self.cfg.set('console.enabled', True)
        self.cfg.set('console.host', '127.0.0.1')
        self.cfg.set('console.port', port)
        self.cfg.set('console.password', 'test-pass')
        ctx = AppContext(self.cfg)
        onebot = OneBotPlugin(ctx)
        onebot.setup()
        self.addCleanup(onebot.teardown)
        ctx.plugins['onebot'] = onebot
        console = ConsolePlugin(ctx)
        console.setup()
        self.addCleanup(console.teardown)
        ctx.plugins['console'] = console
        self.assertFalse(console.readiness()['ready'])
        health = healthmod.assess(ctx)
        self.assertFalse(health['ready'])
        self.assertEqual(health['state'], 'DEGRADED')
        summary = console.health_summary()
        self.assertFalse(summary['ready'])
        self.assertFalse(summary['fully_ready'])
        self.assertTrue(summary['reasons'])

    def test_console_closed_access_is_degraded_not_fatal(self):
        self.cfg.set('onebot.receive', False)
        self.cfg.set('console.enabled', True)
        self.cfg.set('console.host', '127.0.0.1')
        self.cfg.set('console.port', free_port())
        self.cfg.set('console.password', '')
        ctx = AppContext(self.cfg)
        onebot = OneBotPlugin(ctx)
        onebot.setup()
        self.addCleanup(onebot.teardown)
        ctx.plugins['onebot'] = onebot
        console = ConsolePlugin(ctx)
        console.setup()
        self.addCleanup(console.teardown)
        ctx.plugins['console'] = console
        self.assertTrue(console.closed)
        view = console.readiness()
        self.assertTrue(view['ready'])
        self.assertTrue(view['degraded'])
        health = healthmod.assess(ctx)
        self.assertTrue(health['ready'])
        self.assertFalse(health['fully_ready'])
        self.assertEqual(health['state'], 'DEGRADED')

    def test_health_output_has_no_config_values(self):
        self.cfg.set('onebot.receive', False)
        self.cfg.set('console.enabled', False)
        self.cfg.set('onebot.token', 'super-secret-token-value')
        ctx = AppContext(self.cfg)
        onebot = OneBotPlugin(ctx)
        onebot.setup()
        self.addCleanup(onebot.teardown)
        ctx.plugins['onebot'] = onebot
        console = ConsolePlugin(ctx)
        console.setup()
        self.addCleanup(console.teardown)
        ctx.plugins['console'] = console
        dumped = json.dumps(console.health(), ensure_ascii=False)
        self.assertNotIn('super-secret-token-value', dumped)
        overview = console.overview()
        self.assertIn('health', overview)
        self.assertIn('state', overview['health'])
        self.assertNotIn('super-secret-token-value', json.dumps(overview, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()
