# -*- coding: utf-8 -*-
"""V10 F2-03 回归：插件清单、依赖图与配置说明自动生成。

覆盖：
  · 生成结果与 loader.discover 发现结果一致（名称、顺序、数量）；
  · 静态检查结果与真实插件声明一致（name/version/requires/needs/schema）；
  · 依赖图边与服务提供方与声明一致；
  · 配置说明只含键名/schema，不含任何配置值（用带哨兵值的临时配置验证）；
  · 可重复生成（字节级一致）且 --check 能发现漂移（JSON/文档/缺失文件）；
  · 不导入插件模块、不写配置文件、不改变 loader 行为。
"""
import ast
import json
import os
import sys
import tempfile
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader  # noqa: E402
import tools.plugin_manifest as pm  # noqa: E402


class PluginManifestTests(unittest.TestCase):
    def setUp(self):
        self.root = os.path.join(BASE, 'plugins')
        self.names = loader.discover(self.root)

    def test_discovered_plugins_complete_and_ordered(self):
        manifest = pm.build_manifest(self.root)
        self.assertEqual(manifest['order'], self.names)
        self.assertEqual(sorted(manifest['plugins']), sorted(self.names))
        # 每个被发现的插件都应能被静态解析出 Plugin 子类。
        for name in self.names:
            entry = manifest['plugins'][name]
            self.assertIsNone(entry['error'], (name, entry['error']))
            self.assertTrue(entry['class'], name)
            self.assertNotIn(name, manifest['problems'])

    def test_declarations_match_ast(self):
        manifest = pm.build_manifest(self.root)
        for name in ('observer', 'persona', 'proactive', 'onebot', 'llm', 'demo'):
            self.assertIn(name, manifest['plugins'])
            entry = manifest['plugins'][name]
            path = pm._module_path(name, self.root)
            with open(path, encoding='utf-8') as handle:
                tree = ast.parse(handle.read())
            cls = pm._find_plugin_class(tree, name)
            ok, expected = pm._class_attr(cls, 'name')
            self.assertEqual(entry['name'], expected)
            for attr in ('description', 'version'):
                ok, expected = pm._class_attr(cls, attr)
                self.assertEqual(entry[attr], expected if ok else '', (name, attr))
            for attr in ('requires', 'needs'):
                ok, expected = pm._class_attr(cls, attr)
                self.assertEqual(entry[attr], pm._str_list(expected) if ok else [],
                                 (name, attr))
        # 关键已知声明
        self.assertEqual(manifest['plugins']['persona']['requires'], ['memory', 'quality'])
        self.assertEqual(manifest['plugins']['proactive']['requires'], ['persona'])
        self.assertIn('llm:raw', manifest['plugins']['vision']['needs'])
        obs = manifest['plugins']['observer']
        self.assertTrue(obs['has_on_settings'])
        self.assertEqual(obs['settings_apply'], 'immediate')
        self.assertIn('threshold', obs['settings_schema'])
        self.assertEqual(obs['settings_schema']['threshold'], {'type': 'int', 'min': 1})
        self.assertEqual(obs['settings_schema']['punish']['choices'],
                         ['none', 'ban', 'kick', 'qqblock'])
        self.assertEqual(obs['frontend'], ['panel.json'])

    def test_graph_and_services(self):
        manifest = pm.build_manifest(self.root)
        graph = manifest['graph']
        self.assertEqual(graph['persona']['requires'], ['memory', 'quality'])
        self.assertEqual(sorted(graph['persona']['needs']),
                         ['llm', 'memory', 'quality', 'sender'])
        self.assertEqual(manifest['services']['llm'],
                         ['llm'])
        self.assertIn('llm:raw', manifest['services'])
        self.assertIn('onebot', manifest['services']['sender'])
        services = manifest['services']
        for name, entry in manifest['plugins'].items():
            self.assertEqual(set(entry['provides']),
                             {s for s, owners in services.items() if name in owners},
                             name)

    def test_config_description_only_keys_no_values(self):
        sentinel = 'SENTINEL-VALUE-DO-NOT-LEAK'
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, 'config.json')
            with open(cfg_path, 'w', encoding='utf-8') as handle:
                json.dump({'observer': {'threshold': sentinel, 'enabled': True},
                           'onebot': {'token': sentinel, 'self_id': sentinel},
                           'console': {'password': sentinel}},
                          handle)
            manifest = pm.build_manifest(self.root, cfg_path)
            self.assertEqual(manifest['config_sections']['observer'],
                             ['enabled', 'threshold'])
            self.assertEqual(manifest['config_sections']['onebot'], ['self_id', 'token'])
            self.assertEqual(manifest['config_sections']['console'], ['password'])
            self.assertEqual(manifest['config_sections']['persona'], [])
            text_json = pm.render_json(manifest)
            text_md = pm.render_markdown(manifest)
            self.assertNotIn(sentinel, text_json)
            self.assertNotIn(sentinel, text_md)
            self.assertIn('`threshold`', text_md)
            # 配置文件保持原样，不被生成器改写
            with open(cfg_path, encoding='utf-8') as handle:
                self.assertEqual(json.load(handle)['observer']['threshold'], sentinel)

    def test_repeatable_and_drift_detection(self):
        manifest = pm.build_manifest(self.root)
        with tempfile.TemporaryDirectory() as tmp:
            jpath = os.path.join(tmp, 'manifest.json')
            mpath = os.path.join(tmp, 'plugins.md')
            args = ['--root', self.root, '--json', jpath, '--md', mpath]
            self.assertEqual(pm.main(args + ['--write']), 0)
            with open(jpath, encoding='utf-8') as handle:
                first_j = handle.read()
            with open(mpath, encoding='utf-8') as handle:
                first_m = handle.read()
            self.assertEqual(pm.main(args + ['--write']), 0)
            with open(jpath, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), first_j)
            with open(mpath, encoding='utf-8') as handle:
                self.assertEqual(handle.read(), first_m)
            self.assertEqual(pm.main(args + ['--check']), 0)
            # JSON 漂移
            with open(jpath, 'w', encoding='utf-8') as handle:
                handle.write(first_j.replace('"format_version": 1', '"format_version": 999'))
            self.assertEqual(pm.main(args + ['--check']), 1)
            with open(jpath, 'w', encoding='utf-8') as handle:
                handle.write(first_j)
            # Markdown 漂移
            with open(mpath, 'a', encoding='utf-8') as handle:
                handle.write('\n手工改动\n')
            self.assertEqual(pm.main(args + ['--check']), 1)
            with open(mpath, 'w', encoding='utf-8') as handle:
                handle.write(first_m)
            # 缺少文件
            os.unlink(mpath)
            self.assertEqual(pm.main(args + ['--check']), 1)
            # markdown 中的示例说明与 JSON 内嵌结果一致
            self.assertIn('## 依赖图', first_m)
            self.assertIn('graph LR', first_m)
            self.assertIn('persona -->|requires| memory', first_m)

    def test_check_detects_plugin_drift_in_temp_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, 'plugins')
            os.makedirs(os.path.join(root, 'alpha'))
            with open(os.path.join(root, 'alpha', '__init__.py'), 'w', encoding='utf-8') as handle:
                handle.write(
                    "from core.plugin import Plugin\n"
                    "class Alpha(Plugin):\n"
                    "    name = 'alpha'\n"
                    "    version = '0.2'\n"
                    "    requires = ('beta',)\n"
                    "    needs = ('sender',)\n"
                    "    def setup(self):\n"
                    "        self.provide('alpha', self)\n"
                    "        self.cfg('alpha.value')\n"
                    "PLUGIN = Alpha\n")
            os.makedirs(os.path.join(root, 'beta'))
            with open(os.path.join(root, 'beta', '__init__.py'), 'w', encoding='utf-8') as handle:
                handle.write(
                    "from core.plugin import Plugin\n"
                    "class Beta(Plugin):\n"
                    "    name = 'beta'\n"
                    "    def setup(self):\n"
                    "        self.provide('sender', self)\n")
            mut = os.path.join(root, 'mutable')
            os.makedirs(mut)
            with open(os.path.join(mut, '__init__.py'), 'w', encoding='utf-8') as handle:
                handle.write(
                    "from core.plugin import Plugin\n"
                    "class Mutable(Plugin):\n"
                    "    name = 'mutable'\n")
            jpath = os.path.join(tmp, 'm.json')
            mpath = os.path.join(tmp, 'm.md')
            args = ['--root', root, '--json', jpath, '--md', mpath]
            self.assertEqual(pm.main(args + ['--write']), 0)
            manifest = pm.build_manifest(root)
            self.assertEqual(manifest['order'], ['alpha', 'beta', 'mutable'])
            self.assertEqual(manifest['graph']['alpha']['requires'], ['beta'])
            self.assertEqual(manifest['services']['alpha'], ['alpha'])
            self.assertEqual(manifest['services']['sender'], ['beta'])
            self.assertEqual(manifest['plugins']['alpha']['config_keys'], ['alpha.value'])
            self.assertEqual(manifest['problems'], {})
            self.assertEqual(pm.main(args + ['--check']), 0)
            # 修改插件声明后旧生成物应被检测为漂移
            with open(os.path.join(mut, '__init__.py'), 'w', encoding='utf-8') as handle:
                handle.write(
                    "from core.plugin import Plugin\n"
                    "class Mutable(Plugin):\n"
                    "    name = 'mutable'\n"
                    "    requires = ('alpha',)\n"
                    "    needs = ('missing-service',)\n")
            self.assertEqual(pm.main(args + ['--check']), 1)
            changed = pm.build_manifest(root)
            self.assertEqual(changed['graph']['mutable']['requires'], ['alpha'])
            self.assertIn('mutable', changed['problems'])
            # 坏插件不抛错，记为问题
            bad = os.path.join(root, 'broken')
            os.makedirs(bad)
            with open(os.path.join(bad, '__init__.py'), 'w', encoding='utf-8') as handle:
                handle.write('def broken(:\n')
            broken = pm.build_manifest(root)
            self.assertIn('broken', broken['order'])
            self.assertIn('broken', broken['problems'])

    def test_static_inspection_does_not_import_plugins(self):
        before = {k for k in sys.modules if k.startswith('plugins.')}
        pm.build_manifest(self.root)
        after = {k for k in sys.modules if k.startswith('plugins.')}
        self.assertTrue(after <= before, after - before)
        # 不触碰、不改写示例配置
        cfg = os.path.join(BASE, 'examples', 'config.example.json')
        if os.path.exists(cfg):
            stat_before = os.stat(cfg)
            pm.build_manifest(self.root, cfg)
            stat_after = os.stat(cfg)
            self.assertEqual(stat_before.st_mtime_ns, stat_after.st_mtime_ns)
            self.assertEqual(stat_before.st_size, stat_after.st_size)

    def test_repo_generated_docs_not_drifted(self):
        config_path = os.path.join(BASE, 'examples', 'config.example.json')
        args = ['--root', self.root, '--json', pm.DEFAULT_JSON, '--md', pm.DEFAULT_MD]
        self.assertTrue(os.path.exists(config_path), config_path)
        args += ['--config', config_path]
        self.assertEqual(pm.main(args + ['--check']), 0)


if __name__ == '__main__':
    unittest.main()
