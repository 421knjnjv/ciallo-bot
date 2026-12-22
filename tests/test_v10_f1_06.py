# -*- coding: utf-8 -*-
"""V10 F1-06 回归：统一健康状态与诊断统计。

覆盖：
  · diagnostics 包含入口/队列/模型/存储/发送/管理六类组件，正常状态 healthy；
  · 关键入口失败、队列丢弃、模型失败、记忆整理失败、发送失败可被定位且不误报；
  · 诊断统计不改变 F0-07 的 ready/fully_ready 判定；
  · 诊断输出不含密钥、token、配置值与消息正文；
  · 控制台 /api/diagnostics 与 overview.diagnostics 可读。
"""
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import delivery, health as healthmod  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from plugins.console import ConsolePlugin  # noqa: E402
from plugins.persona import PersonaPlugin  # noqa: E402


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.cfg.set('app.log_file', 'app.log')
        self.cfg.set('plugins.enabled', ['demo'])
        self.ctx = AppContext(self.cfg)

    def test_normal_diagnostics_healthy_and_structured(self):
        info = healthmod.diagnostics(self.ctx)
        self.assertTrue(info['healthy'])
        self.assertEqual(set(info['components'].keys()),
                         {'entry', 'queue', 'model', 'storage', 'send', 'admin'})
        for name, view in info['components'].items():
            self.assertEqual(view['status'], 'ok', name)
        self.assertEqual(info['component_status']['entry'], 'ok')
        self.assertIn('lanes', info['components']['queue'])
        self.assertIn('latency_ms', info['components']['model'])
        self.assertIn('backend', info['components']['storage'])
        self.assertIn('counts', info['components']['send'])
        self.assertEqual(info['issues'], [])

    def test_entry_failure_detected_and_readiness_unchanged(self):
        self.cfg.set('plugins.enabled', ['onebot'])
        self.ctx.load_failures['onebot'] = 'setup 失败'
        health = healthmod.assess(self.ctx)
        self.assertFalse(health['ready'])
        info = healthmod.diagnostics(self.ctx)
        self.assertFalse(info['healthy'])
        self.assertEqual(info['component_status']['entry'], 'error')
        self.assertIn('onebot', info['components']['entry']['plugins']['failed'])
        self.assertTrue(any(i['component'] == 'entry' and 'onebot' in i['reason']
                            for i in info['issues']))

    def test_optional_plugin_failure_is_warning_not_error(self):
        self.ctx.load_failures['brokenopt'] = 'setup 失败'
        info = healthmod.diagnostics(self.ctx)
        self.assertTrue(info['healthy'])
        self.assertEqual(info['component_status']['entry'], 'warn')

    def test_queue_rejection_detected(self):
        lane = self.ctx.tasks.lane('model')
        lane.stats['dropped'] = 2
        lane.stats['rejected_full'] = 2
        info = healthmod.diagnostics(self.ctx)
        self.assertEqual(info['component_status']['queue'], 'warn')
        self.assertTrue(any('队列 model' in i['reason'] for i in info['issues']))
        self.assertEqual(info['components']['queue']['lanes']['model']['dropped'], 2)

    def test_model_failure_detected(self):
        meter = self.ctx.meter
        meter.record_call('chat', 'error', 120.0, usage=None)
        meter.record_call('chat', 'timeout', 500.0, usage=None)
        meter.record_call('chat', 'ok', 80.0, usage={'prompt_tokens': 10,
                                                     'completion_tokens': 5})
        info = healthmod.diagnostics(self.ctx)
        model = info['components']['model']
        self.assertEqual(info['component_status']['model'], 'warn')
        self.assertEqual(model['requests'], 3)
        self.assertEqual(model['failed'], 1)
        self.assertEqual(model['timeouts'], 1)
        self.assertGreater(model['failure_rate'], 0.0)
        self.assertIn('chat', model['by_kind'])
        self.assertEqual(model['by_kind']['chat']['failed'], 1)
        self.assertIn('p50', model['by_kind']['chat']['latency_ms'])

    def test_send_failures_detected(self):
        def failing_sender(payload, text):
            raise TimeoutError('timeout')

        self.ctx.provide('sender', failing_sender)
        result = delivery.send(self.ctx, {'kind': 'group', 'group_id': 1}, 'hi')
        self.assertEqual(result['delivery'], 'unknown')
        info = healthmod.diagnostics(self.ctx)
        send = info['components']['send']
        self.assertEqual(send['counts']['unknown'], 1)
        self.assertEqual(send['last_failure']['reason'], 'timeout')
        self.assertEqual(info['component_status']['send'], 'warn')
        # 连续失败升级为 error，便于定位发送异常
        delivery.send(self.ctx, {'kind': 'group', 'group_id': 1}, 'hi')
        delivery.send(self.ctx, {'kind': 'group', 'group_id': 1}, 'hi')
        info = healthmod.diagnostics(self.ctx)
        self.assertEqual(info['component_status']['send'], 'error')
        self.assertTrue(any('发送持续失败' in i['reason'] for i in info['issues']))

    def test_send_missing_sender_detected(self):
        result = delivery.send(self.ctx, {'kind': 'group', 'group_id': 1}, 'hi')
        self.assertEqual(result['delivery'], 'rejected')
        info = healthmod.diagnostics(self.ctx)
        self.assertEqual(info['components']['send']['counts']['rejected'], 1)
        self.assertEqual(info['components']['send']['last_failure']['reason'], 'no_sender')
        self.assertEqual(info['component_status']['send'], 'warn')

    def test_storage_digest_error_detected(self):
        self.cfg.set('memory.backend', 'sqlite')
        self.cfg.set('memory.db', 'memory.db')
        from plugins.memory import MemoryPlugin
        plugin = MemoryPlugin(self.ctx)
        self.addCleanup(plugin.teardown)
        plugin.setup()
        self.ctx.plugins['memory'] = plugin
        info = healthmod.diagnostics(self.ctx)
        storage = info['components']['storage']
        self.assertEqual(storage['backend'], 'sqlite')
        self.assertEqual(storage['writer'], 'writer')
        self.assertEqual(info['component_status']['storage'], 'ok')
        plugin.service.store._set_meta('last_digest_error', '2026-12-21 model: timeout token=abc')
        info = healthmod.diagnostics(self.ctx)
        storage = info['components']['storage']
        self.assertIn('model: timeout', storage['last_digest_error'])
        self.assertTrue(any('最近一次记忆整理失败' in i['reason'] for i in info['issues']))
        self.assertNotIn('abc', json.dumps(info, ensure_ascii=False))
        self.assertEqual(info['component_status']['storage'], 'warn')

    def test_persona_message_stats_and_drop_reason(self):
        persona = PersonaPlugin(self.ctx)
        persona.setup()
        self.addCleanup(persona.teardown)
        self.ctx.plugins['persona'] = persona
        persona.on_message({'kind': 'group', 'group_id': 1, 'user_id': 2, 'text': 'hi'})
        info = healthmod.diagnostics(self.ctx)
        pstats = info['components']['queue']['persona']
        self.assertEqual(pstats['stats']['received'], 1)
        self.assertEqual(pstats['stats']['dropped'], 1)
        self.assertEqual(pstats['stats']['reasons'].get('group_not_active'), 1)

    def test_diagnostics_output_has_no_secrets_or_config_values(self):
        self.cfg.set('onebot.token', 'super-secret-token-value')
        self.ctx.load_failures['onebot'] = 'setup 失败 token=super-secret-token-value'
        info = healthmod.diagnostics(self.ctx)
        dumped = json.dumps(info, ensure_ascii=False)
        self.assertNotIn('super-secret-token-value', dumped)

    def test_console_api_and_overview_include_diagnostics(self):
        self.cfg.set('console.enabled', False)
        self.cfg.set('console.password', 'pw')
        console = ConsolePlugin(self.ctx)
        self.ctx.plugins['console'] = console
        console.setup()
        self.addCleanup(console.teardown)
        data = console.diagnostics()
        self.assertIn('components', data)
        self.assertTrue(console.health()['diagnostics']['healthy'])
        overview = console.overview()
        self.assertIn('diagnostics', overview)
        self.assertIn('components', overview['diagnostics'])

    def test_console_records_config_change_fields_and_denials(self):
        self.cfg.set('console.enabled', False)
        self.cfg.set('console.password', 'pw')
        console = ConsolePlugin(self.ctx)
        self.ctx.plugins['console'] = console
        console.setup()
        self.addCleanup(console.teardown)

        class Simple:
            def on_settings(self, values):
                self.values = values
        self.ctx.plugins['simple'] = Simple()
        saved = console.settings_save('simple', {'x': 1})
        self.assertTrue(saved.get('ok'))
        console.audit('127.0.0.1', 'fail')
        info = console.diagnostics()
        admin = info['components']['admin']
        self.assertEqual(admin['recent_config_changes'][-1]['plugin'], 'simple')
        self.assertEqual(admin['recent_config_changes'][-1]['fields'], ['x'])
        self.assertEqual(admin['recent_config_changes'][-1]['apply_status'], 'applied')
        self.assertEqual(admin['recent_denials'][-1]['category'], 'auth')
        dumped = json.dumps(info, ensure_ascii=False)
        self.assertNotIn('"x": 1', dumped)


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class OneBotTeardownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.cfg.set('app.log_file', 'app.log')
        self.cfg.set('onebot.receive', True)
        self.cfg.set('onebot.listen_host', '127.0.0.1')
        self.cfg.set('onebot.listen_port', free_port())
        self.ctx = AppContext(self.cfg)

    def test_onebot_teardown_closes_listener(self):
        from plugins.onebot import OneBotPlugin
        plugin = OneBotPlugin(self.ctx)
        plugin.setup()
        self.assertTrue(plugin.listening())
        plugin.teardown()
        self.assertFalse(plugin.listening())
        self.assertIsNone(plugin.server)
        self.assertIsNone(plugin._server_thread)

    def test_onebot_unload_releases_port_for_rebind(self):
        from core import loader
        from plugins.onebot import OneBotPlugin
        port = self.cfg.get('onebot.listen_port')
        plugin = OneBotPlugin(self.ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        self.ctx.plugins['onebot'] = plugin
        self.assertTrue(plugin.listening())
        loader.unload_plugin(self.ctx, 'onebot')
        self.assertFalse(plugin.listening())
        self.assertIsNone(plugin.server)
        self.assertIsNone(plugin._server_thread)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(('127.0.0.1', port))
        finally:
            sock.close()


class ConsoleDiagnosticsNoRecursionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.cfg.set('app.log_file', 'app.log')
        self.cfg.set('plugins.enabled', ['console'])
        self.cfg.set('console.enabled', False)
        self.cfg.set('console.password', 'pw')
        self.ctx = AppContext(self.cfg)
        self.console = ConsolePlugin(self.ctx)
        self.ctx.plugins['console'] = self.console
        self.console.setup()
        self.addCleanup(self.console.teardown)

    def test_console_diagnostics_no_self_recursion(self):
        calls = []
        original = self.console.diagnostics

        def counting():
            calls.append(1)
            return original()

        self.console.diagnostics = counting
        old_limit = sys.getrecursionlimit()
        sys.setrecursionlimit(120)
        try:
            info = healthmod.diagnostics(self.ctx)
        finally:
            sys.setrecursionlimit(old_limit)
        self.assertEqual(calls, [])
        self.assertNotIn('diagnostics_error', info['components']['entry']['console'])
        self.assertNotIn('reentrant', info)
        self.assertEqual(info['component_status']['entry'], 'ok')

    def test_console_health_and_overview_no_recursion(self):
        old_limit = sys.getrecursionlimit()
        sys.setrecursionlimit(200)
        try:
            health = self.console.health()
            self.assertIn('diagnostics', health)
            self.assertIn('components', health['diagnostics'])
            overview = self.console.overview()
            self.assertIn('diagnostics', overview)
            self.assertNotIn('diagnostics_error',
                             overview['diagnostics']['components']['entry']['console'])
            self.assertEqual(overview['diagnostics']['component_status']['entry'], 'ok')
        finally:
            sys.setrecursionlimit(old_limit)

    def test_disabled_console_reports_enabled_false(self):
        info = healthmod.diagnostics(self.ctx)
        console_view = info['components']['entry']['console']
        self.assertIs(console_view['enabled'], False)
        self.assertNotIn('diagnostics', console_view)

    def test_reentrant_aggregation_is_guarded(self):
        old_limit = sys.getrecursionlimit()
        sys.setrecursionlimit(120)
        try:
            outer = healthmod.diagnostics(self.ctx)
            # 在聚合器内部重入时返回占位并在结束后恢复状态
            from core import health as healthmod2
            healthmod2._DIAG_STATE.active = True
            try:
                inner = healthmod2.diagnostics(self.ctx)
            finally:
                healthmod2._DIAG_STATE.active = False
            after = healthmod2.diagnostics(self.ctx)
        finally:
            sys.setrecursionlimit(old_limit)
        self.assertFalse(outer.get('reentrant'))
        self.assertTrue(inner.get('reentrant'))
        self.assertFalse(inner['healthy'])
        self.assertFalse(after.get('reentrant'))


class ExtraCoverageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.cfg.set('app.log_file', 'app.log')
        self.ctx = AppContext(self.cfg)

    def test_call_external_counts_confirmed_and_rejected(self):
        class Good:
            def call(self, action, payload=None):
                return {'status': 'ok', 'retcode': 0, 'data': {'message_id': 1}}

        self.ctx.provide('onebot', Good())
        result = delivery.call_external(self.ctx, 'get_login_info')
        self.assertEqual(result['delivery'], 'confirmed')
        self.ctx.provide('onebot', None)
        result = delivery.call_external(self.ctx, 'get_login_info')
        self.assertEqual(result['delivery'], 'rejected')
        stats = self.ctx.plugins  # noqa: F841
        send = healthmod.diagnostics(self.ctx)['components']['send']
        self.assertEqual(send['counts']['confirmed'], 1)
        self.assertEqual(send['counts']['rejected'], 1)
        self.assertEqual(send['total'], 2)

    def test_delivery_failure_reason_masks_numeric_ids(self):
        class Bad:
            def call(self, action, payload=None):
                return {'status': 'failed', 'retcode': 100, 'wording': 'group 123456789 not found'}

        self.ctx.provide('onebot', Bad())
        delivery.call_external(self.ctx, 'send_group_msg')
        info = healthmod.diagnostics(self.ctx)
        dumped = json.dumps(info, ensure_ascii=False)
        self.assertNotIn('123456789', dumped)
        self.assertIn('***', info['components']['send']['last_failure']['reason'])

    def test_onebot_listen_failure_enters_entry_error(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(('127.0.0.1', 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)
        self.cfg.set('plugins.enabled', ['onebot'])
        self.cfg.set('onebot.receive', True)
        self.cfg.set('onebot.listen_host', '127.0.0.1')
        self.cfg.set('onebot.listen_port', port)
        from plugins.onebot import OneBotPlugin
        plugin = OneBotPlugin(self.ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        self.ctx.plugins['onebot'] = plugin
        info = healthmod.diagnostics(self.ctx)
        self.assertFalse(info['healthy'])
        self.assertEqual(info['component_status']['entry'], 'error')
        self.assertFalse(info['components']['entry']['onebot']['ready'])
        self.assertTrue(info['components']['entry']['onebot']['reasons'])
        self.assertTrue(any('onebot' in i['reason'] for i in info['issues']))

    def test_api_diagnostics_requires_auth(self):
        self.cfg.set('console.enabled', True)
        self.cfg.set('console.host', '127.0.0.1')
        self.cfg.set('console.port', free_port())
        self.cfg.set('console.password', 'test-pass')
        console = ConsolePlugin(self.ctx)
        console.setup()
        self.addCleanup(console.teardown)
        self.ctx.plugins['console'] = console
        base = 'http://127.0.0.1:%d' % console.port
        request = urllib.request.Request(base + '/api/diagnostics')
        try:
            urllib.request.urlopen(request, timeout=5)
            status = 200
        except urllib.error.HTTPError as error:
            status = error.code
        self.assertEqual(status, 401)
        start = time.monotonic()
        data = console.diagnostics()
        elapsed = time.monotonic() - start
        self.assertIn('components', data)
        self.assertLess(elapsed, 0.5)


if __name__ == '__main__':
    unittest.main(verbosity=2)
