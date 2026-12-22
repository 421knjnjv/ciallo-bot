# -*- coding: utf-8 -*-
"""V10 F0-04 回归：插件资源所有权、对称清理、加载失败与热重载无残留。"""
import os
import shutil
import sys
import tempfile
import threading
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402
from core.plugin import Plugin  # noqa: E402
from core.tools import Tool  # noqa: E402


PLUGIN_SRC = """# -*- coding: utf-8 -*-
from core.plugin import Plugin
from core.tools import Tool


class Probe(Plugin):
    name = %r
    version = '0.1'

    def setup(self):
        self.provide(%r, self)
        self.on('message', self.on_message, priority=10)
        self.register_tool(Tool(
            name=%r, description='probe', parameters={'type': 'object', 'properties': {}},
            handler=lambda **kw: {'ok': True, 'result': 'probe'}))
        self.command(['/probe-%s'], self.cmd, scope='all')
        self.every('tick', 60, self.tick)
        self.register_cleanup(self.mark)

    def on_message(self, payload):
        return None

    def cmd(self, payload, rest):
        return 'ok'

    def tick(self):
        return None

    def mark(self):
        self.cleaned = True


PLUGIN = Probe
"""

FAIL_SRC = """# -*- coding: utf-8 -*-
from core.plugin import Plugin
from core.tools import Tool


class FailProbe(Plugin):
    name = 'failprobe'
    version = '0.1'

    def setup(self):
        self.provide('failprobe', self)
        self.on('message', self.on_message)
        self.register_tool(Tool(
            name='failprobe_tool', description='probe',
            parameters={'type': 'object', 'properties': {}},
            handler=lambda **kw: {'ok': True}))
        self.command(['/failprobe'], self.cmd)
        self.every('tick', 60, self.tick)
        raise RuntimeError('setup boom')

    def on_message(self, payload):
        return None

    def cmd(self, payload, rest):
        return 'ok'

    def tick(self):
        return None


PLUGIN = FailProbe
"""


class LifecyclePluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plugins_root = os.path.join(self.tmp.name, 'plugins')
        os.makedirs(self.plugins_root)
        with open(os.path.join(self.plugins_root, '__init__.py'), 'w', encoding='utf-8') as handle:
            handle.write('')
        self._saved_plugins = sys.modules.get('plugins')
        pkg_name = 'plugins_f0_04_probe'
        pkg = type(sys)(pkg_name)
        pkg.__path__ = [self.plugins_root]
        sys.modules[pkg_name] = pkg
        # loader 固定导入 plugins.<name>，用临时替换 sys.modules['plugins']。
        sys.modules['plugins'] = pkg
        self.pkg_name = pkg_name
        self.cfg = Config(os.path.join(self.tmp.name, 'config.json'), {})
        self.cfg.set('app.data_dir', self.tmp.name)
        self.ctx = AppContext(self.cfg)

    def tearDown(self):
        for name in [n for n in list(sys.modules)
                     if n == 'plugins' or n.startswith('plugins.')]:
            sys.modules.pop(name, None)
        if self._saved_plugins is not None:
            sys.modules['plugins'] = self._saved_plugins

    def _write_plugin(self, name, text):
        folder = os.path.join(self.plugins_root, name)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, '__init__.py'), 'w', encoding='utf-8') as handle:
            handle.write(text)

    def _snapshot(self):
        return {
            'handlers': sum(len(self.ctx.bus.handlers(e)) for e in self.ctx.bus._subs),
            'services': set(self.ctx.services),
            'tools': set(self.ctx.tools.tools),
            'commands': set(self.ctx.commands),
            'jobs': set(self.ctx.scheduler.jobs),
            'threads': threading.active_count(),
        }

    def test_fifty_load_unload_cycles_no_residue(self):
        self._write_plugin('probe', PLUGIN_SRC % ('probe', 'probe', 'probe_tool', 'probe'))
        baseline = self._snapshot()
        last = None
        for _ in range(50):
            instance = loader.load_plugin(self.ctx, 'probe', self.plugins_root)
            self.assertIsNotNone(instance)
            self.assertIs(self.ctx.get('probe'), instance)
            self.assertIn(instance.on_message, self.ctx.bus.handlers('message'))
            self.assertIsNotNone(self.ctx.tools.get('probe_tool'))
            self.assertIn('/probe-probe', self.ctx.commands)
            self.assertIn('probe:tick', self.ctx.scheduler.jobs)
            self.assertTrue(loader.unload_plugin(self.ctx, 'probe'))
            self.assertTrue(instance.cleaned)
            self.assertEqual(self._snapshot(), baseline)
            last = instance
        self.assertIsNotNone(last)
        self.assertNotIn(last.on_message, self.ctx.bus.handlers('message'))
        self.assertIsNone(self.ctx.get('probe'))
        self.assertIsNone(self.ctx.tools.get('probe_tool'))
        self.assertNotIn('/probe-probe', self.ctx.commands)
        self.assertNotIn('probe:tick', self.ctx.scheduler.jobs)

    def test_setup_failure_leaves_no_resources(self):
        self._write_plugin('failprobe', FAIL_SRC)
        baseline = self._snapshot()
        self.assertIsNone(loader.load_plugin(self.ctx, 'failprobe', self.plugins_root))
        self.assertNotIn('failprobe', self.ctx.plugins)
        self.assertEqual(self._snapshot(), baseline)
        self.assertIsNone(self.ctx.get('failprobe'))
        self.assertIsNone(self.ctx.tools.get('failprobe_tool'))
        self.assertNotIn('/failprobe', self.ctx.commands)
        self.assertNotIn('failprobe:tick', self.ctx.scheduler.jobs)
        self.assertEqual(self.ctx.bus.handlers('message'), [])

    def test_old_instance_teardown_does_not_remove_new_service(self):
        self._write_plugin('probe', PLUGIN_SRC % ('probe', 'probe', 'probe_tool', 'probe'))
        old = loader.load_plugin(self.ctx, 'probe', self.plugins_root)
        self.assertIsNotNone(old)
        # 模拟新实例先覆盖同名服务，旧实例随后才清理。
        new = Plugin(self.ctx)
        new.name = 'probe'
        new.provide('probe', new)
        old.teardown()
        self.assertIs(self.ctx.get('probe'), new)
        self.assertNotIn(old.on_message, self.ctx.bus.handlers('message'))
        new.teardown()
        self.assertIsNone(self.ctx.get('probe'))

    def test_hot_reload_replaces_old_resources(self):
        self._write_plugin('probe', PLUGIN_SRC % ('probe', 'probe', 'probe_tool', 'probe'))
        first = loader.load_plugin(self.ctx, 'probe', self.plugins_root)
        self.assertIsNotNone(first)
        self.assertTrue(loader.unload_plugin(self.ctx, 'probe'))
        # 模拟热重载：源码更新后重新导入并加载，资源计数不翻倍。
        self._write_plugin('probe', PLUGIN_SRC % ('probe', 'probe', 'probe_tool', 'probe'))
        os.utime(os.path.join(self.plugins_root, 'probe', '__init__.py'), None)
        second = loader.load_plugin(self.ctx, 'probe', self.plugins_root)
        self.assertIsNotNone(second)
        self.assertIsNot(first, second)
        self.assertIs(self.ctx.get('probe'), second)
        self.assertEqual(len(self.ctx.bus.handlers('message')), 1)
        self.assertNotIn(first.on_message, self.ctx.bus.handlers('message'))
        self.assertEqual(len(self.ctx.commands), 1)
        self.assertEqual(len(self.ctx.scheduler.jobs), 1)
        self.assertEqual(len(self.ctx.tools.tools), 1)
        self.assertTrue(loader.unload_plugin(self.ctx, 'probe'))
        self.assertEqual(self.ctx.services, {})
        self.assertEqual(self.ctx.tools.tools, {})
        self.assertEqual(self.ctx.commands, {})
        self.assertEqual(self.ctx.scheduler.jobs, {})

    def test_real_plugins_cycle_clean(self):
        names = {'chatlog', 'commands', 'guard', 'observer', 'blacklist', 'usage',
                 'expressions', 'names', 'jargon', 'memory', 'quality', 'kb',
                 'memewiki', 'websearch', 'webread', 'reviews', 'groupctl',
                 'forward', 'mood', 'agent'}
        # 使用真实插件目录与导入路径，不被上方的临时 plugins 包遮挡。
        for key in [n for n in list(sys.modules) if n == 'plugins' or n.startswith('plugins.')]:
            sys.modules.pop(key, None)
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        cfg = Config(os.path.join(self.tmp.name, 'real.json'), {})
        cfg.set('app.data_dir', self.tmp.name)
        cfg.set('onebot.receive', False)
        cfg.set('commands.owner', 1)
        cfg.set('persona.owner', 1)
        cfg.set('names.scoped_groups', [1])
        cfg.set('memewiki.db', os.path.join(self.tmp.name, 'memes.db'))
        cfg.set('kb.file', 'kb.db')
        cfg.set('reviews.db', os.path.join(self.tmp.name, 'reviews.db'))
        cfg.set('chatlog.dir', os.path.join(self.tmp.name, 'logs'))
        cfg.set('guard.log', os.path.join(self.tmp.name, 'inject.jsonl'))
        cfg.set('observer.log', os.path.join(self.tmp.name, 'inject.jsonl'))
        cfg.set('blacklist.file', os.path.join(self.tmp.name, 'blacklist.json'))
        cfg.set('names.file', os.path.join(self.tmp.name, 'names.json'))
        cfg.set('expressions.file', os.path.join(self.tmp.name, 'expressions.json'))
        cfg.set('jargon.file', os.path.join(self.tmp.name, 'jargon.json'))
        ctx = AppContext(cfg)
        ctx.provide('llm', lambda m, **kw: 'ok')
        ctx.provide('llm:raw', lambda p, **kw: {'choices': [{'message': {'content': '[]'}}]})
        ctx.provide('llm:tools', lambda *a, **kw: {'content': 'ok'})
        ctx.provide('onebot', type('FakeOneBot', (), {'call': lambda self, a, p=None: {'data': {}}})())
        ctx.provide('sender', lambda p, t: True)
        baseline = {
            'handlers': sum(len(ctx.bus.handlers(e)) for e in ctx.bus._subs),
            'services': set(ctx.services),
            'tools': set(ctx.tools.tools),
            'commands': set(ctx.commands),
            'jobs': set(ctx.scheduler.jobs),
            'threads': threading.active_count(),
        }
        real_root = os.path.join(BASE, 'plugins')
        # commands 需要 reminder 文件与 config 目录，上面已设 data_dir。
        for _ in range(50):
            loaded = loader.load_all(ctx, real_root, only=names)
            self.assertTrue({p.name for p in loaded} >= {'commands', 'memory', 'kb', 'agent'},
                            [p.name for p in loaded])
            loader.unload_all(ctx)
            current = {
                'handlers': sum(len(ctx.bus.handlers(e)) for e in ctx.bus._subs),
                'services': set(ctx.services),
                'tools': set(ctx.tools.tools),
                'commands': set(ctx.commands),
                'jobs': set(ctx.scheduler.jobs),
                'threads': threading.active_count(),
            }
            self.assertEqual(current, baseline)


if __name__ == '__main__':
    unittest.main(verbosity=2)
