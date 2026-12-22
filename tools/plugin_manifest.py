#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""插件清单、依赖图与配置说明自动生成（V10 F2-03）。

以 core.loader.discover 的发现结果为唯一插件来源，用 AST 静态读取每个插件模块
（不导入、不执行插件，避免运行时副作用），生成：
  · JSON 清单（--json，默认 docs/plugin-manifest.json）
  · Markdown 文档（--md，默认 docs/plugins.md）
可选 --config 只读取配置键名与结构（不输出、不记录任何配置值）；
永不写入配置文件本身，只写 --out / --md 指定的路径。

用法：
  python3 tools/plugin_manifest.py --write --config examples/config.example.json
  python3 tools/plugin_manifest.py --check --config examples/config.example.json
  python3 tools/plugin_manifest.py --print-json
退出码：0 正常/无漂移；1 校验发现漂移；2 参数或生成失败。
"""
import argparse
import ast
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from core import loader  # noqa: E402

FORMAT_VERSION = 1
DEFAULT_JSON = os.path.join(BASE, 'docs', 'plugin-manifest.json')
DEFAULT_MD = os.path.join(BASE, 'docs', 'plugins.md')
SCHEMA_KEYS = ('type', 'min', 'max', 'choices', 'item', 'sensitive')


def _abs_root(root):
    root = root or os.path.join(BASE, 'plugins')
    if not os.path.isabs(root):
        root = os.path.join(BASE, root)
    return os.path.abspath(root)


def _module_path(name, root):
    root = _abs_root(root)
    pkg = os.path.join(root, name, '__init__.py')
    if os.path.exists(pkg):
        return pkg
    return os.path.join(root, name + '.py')


def _rel(path):
    try:
        return os.path.relpath(path, BASE)
    except ValueError:
        return path


def _safe_literal(node):
    try:
        return True, ast.literal_eval(node)
    except Exception:
        return False, None


def _class_attr(cls, attr):
    """读取类体中的字面量类属性（只看本类赋值，不解析继承）。"""
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == attr:
                    ok, value = _safe_literal(stmt.value)
                    if ok:
                        return True, value
                    return False, None
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) \
                and stmt.target.id == attr and stmt.value is not None:
            ok, value = _safe_literal(stmt.value)
            if ok:
                return True, value
            return False, None
    return False, None


def _is_plugin_class(node):
    if not isinstance(node, ast.ClassDef):
        return False
    for base in node.bases:
        name = base.id if isinstance(base, ast.Name) else (
            base.attr if isinstance(base, ast.Attribute) else '')
        if name == 'Plugin':
            return True
    return False


def _find_plugin_class(tree, name):
    """与 loader 一致：优先 PLUGIN 赋值，其次首个 Plugin 子类；最后按 name 匹配。"""
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == 'PLUGIN' \
                        and isinstance(stmt.value, ast.Name) and stmt.value.id in classes:
                    return classes[stmt.value.id]
    for node in tree.body:
        if _is_plugin_class(node):
            return node
    for cls in classes.values():
        ok, value = _class_attr(cls, 'name')
        if ok and value == name:
            return cls
    return None


def _str_list(value):
    if value is None or value == ():
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def _norm_schema(raw):
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in sorted(raw, key=str):
        spec = raw.get(key)
        if not isinstance(spec, dict):
            continue
        item = {}
        for field in SCHEMA_KEYS:
            if field in spec:
                value = spec[field]
                if field == 'choices':
                    if isinstance(value, (list, tuple)):
                        value = [str(v) for v in value]
                    else:
                        value = str(value)
                item[field] = value
        out[str(key)] = item
    return out


def _parse_py(path):
    try:
        with open(path, encoding='utf-8') as handle:
            return ast.parse(handle.read())
    except (OSError, SyntaxError, ValueError, UnicodeError):
        return None


def _plugin_files(name, root):
    folder = os.path.join(_abs_root(root), name)
    if os.path.isdir(folder):
        return [os.path.join(folder, f) for f in sorted(os.listdir(folder))
                if f.endswith('.py')]
    single = _module_path(name, root)
    return [single] if os.path.exists(single) else []


def _frontend_files(name, root):
    folder = os.path.join(_abs_root(root), name, 'frontend')
    if not os.path.isdir(folder):
        return []
    return [f for f in ('panel.json', 'panel.js', 'panel.html', 'panel.css')
            if os.path.exists(os.path.join(folder, f))]


def _config_keys_in_file(path):
    """静态提取源码中 cfg('...') 字面量路径（只取键名，不含值）。"""
    tree = _parse_py(path)
    if tree is None:
        return []
    keys = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            attr = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else '')
            if attr == 'cfg' and node.args \
                    and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                keys.add(node.args[0].value)
    return sorted(keys)


def _plugin_provides(name, root):
    """静态提取插件调用 provide('服务名') 声明的服务名。"""
    out = set()
    for path in _plugin_files(name, root):
        tree = _parse_py(path)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                attr = fn.attr if isinstance(fn, ast.Attribute) else (
                    fn.id if isinstance(fn, ast.Name) else '')
                if attr == 'provide' and node.args \
                        and isinstance(node.args[0], ast.Constant) \
                        and isinstance(node.args[0].value, str):
                    out.add(node.args[0].value)
    return sorted(out)


def inspect_plugin(name, root=None):
    """静态检查单个插件（不实例化、不 import 插件模块）。"""
    path = _module_path(name, root)
    entry = {
        'name': name, 'module': _rel(path), 'class': None, 'description': '',
        'version': '', 'requires': [], 'needs': [],
        'settings_schema': {}, 'settings_apply': '',
        'has_on_settings': False, 'provides': _plugin_provides(name, root),
        'frontend': _frontend_files(name, root),
        'config_keys': [], 'error': None,
    }
    keys = set()
    for py in _plugin_files(name, root):
        keys.update(_config_keys_in_file(py))
    entry['config_keys'] = sorted(keys)
    try:
        with open(path, encoding='utf-8') as handle:
            source = handle.read()
    except (OSError, UnicodeError) as error:
        entry['error'] = '读取失败（%s）' % type(error).__name__
        return entry
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        entry['error'] = '语法错误（第 %s 行）' % (exc.lineno,)
        return entry
    cls = _find_plugin_class(tree, name)
    if cls is None:
        entry['error'] = '没有 Plugin 子类'
        return entry
    entry['class'] = cls.name
    _ok, desc = _class_attr(cls, 'description')
    entry['description'] = desc if isinstance(desc, str) else ''
    _ok, version = _class_attr(cls, 'version')
    entry['version'] = str(version) if isinstance(version, (str, int, float)) else ''
    _ok, requires = _class_attr(cls, 'requires')
    entry['requires'] = _str_list(requires)
    _ok, needs = _class_attr(cls, 'needs')
    entry['needs'] = _str_list(needs)
    _ok, schema = _class_attr(cls, 'settings_schema')
    entry['settings_schema'] = _norm_schema(schema)
    _ok, apply_mode = _class_attr(cls, 'settings_apply')
    entry['settings_apply'] = apply_mode if isinstance(apply_mode, str) else ''
    entry['has_on_settings'] = any(
        isinstance(stmt, ast.FunctionDef) and stmt.name == 'on_settings'
        for stmt in cls.body)
    return entry


def _config_section_keys(raw_config, name):
    """只返回配置段的键名列表（不返回值）。"""
    if not isinstance(raw_config, dict):
        return []
    section = raw_config.get(name)
    if not isinstance(section, dict):
        return []
    return sorted(str(key) for key in section)


def build_manifest(root=None, config_path=None):
    """生成清单 dict。root 为插件目录，默认 <repo>/plugins。"""
    root = _abs_root(root)
    names = loader.discover(root)
    plugins = {}
    for name in names:
        plugins[name] = inspect_plugin(name, root)
    services = {}
    for name in names:
        for service in plugins[name].get('provides') or []:
            services.setdefault(service, []).append(name)
    raw_config = None
    if config_path:
        try:
            with open(config_path, encoding='utf-8') as handle:
                raw_config = json.load(handle)
        except (OSError, ValueError):
            raw_config = None
    config_sections = {}
    for name in names:
        if raw_config is not None:
            config_sections[name] = _config_section_keys(raw_config, name)
        else:
            config_sections[name] = []
    graph = {}
    problems = {}
    for name in names:
        entry = plugins[name]
        edges = {}
        if entry.get('requires'):
            edges['requires'] = list(entry['requires'])
        if entry.get('needs'):
            edges['needs'] = list(entry['needs'])
        graph[name] = edges
        found = []
        if entry.get('error'):
            found.append(entry['error'])
        for dep in entry.get('requires') or []:
            if dep not in plugins:
                found.append('requires 未知插件 %s' % dep)
        missing = [svc for svc in (entry.get('needs') or []) if svc not in services]
        if missing:
            # 服务可能由外部上下文提供，仅提示不阻断。
            found.append('未发现声明提供该服务的插件: %s' % ', '.join(sorted(missing)))
        if found:
            problems[name] = found
    rel_root = _rel(root)
    return {
        'format_version': FORMAT_VERSION,
        'plugin_root': rel_root,
        'order': names,
        'plugins': plugins,
        'services': services,
        'graph': graph,
        'config_sections': config_sections,
        'problems': problems,
    }


def _md_cell(text):
    return str(text or '').replace('|', '\\|').replace('\n', ' ')


def render_markdown(manifest):
    lines = [
        '# 插件清单（自动生成）',
        '',
        '> 由 `tools/plugin_manifest.py` 生成，请勿手工修改；'
        '改插件声明或配置段后用 `python3 tools/plugin_manifest.py --write --config examples/config.example.json` 重新生成。',
        '',
        '## 概览',
        '',
        '- 插件发现数：%d' % len(manifest.get('order') or []),
        '- 清单格式版本：%d' % manifest.get('format_version', FORMAT_VERSION),
        '',
        '## 插件清单',
        '',
        '| 插件 | 版本 | 说明 | 依赖插件 (requires) | 依赖服务 (needs) | 提供 | 配置面板 |',
        '|---|---|---|---|---|---|---|',
    ]
    plugins = manifest.get('plugins') or {}
    for name in manifest.get('order') or []:
        item = plugins.get(name) or {}
        desc = _md_cell(item.get('description') or '（未声明）')
        req = ', '.join(item.get('requires') or []) or '—'
        needs = ', '.join(item.get('needs') or []) or '—'
        provides = ', '.join(item.get('provides') or []) or '—'
        front = '（%s）' % ','.join(item.get('frontend') or []) if item.get('frontend') else '—'
        version = item.get('version') or '—'
        if item.get('error'):
            version += '（%s）' % item['error']
        lines.append('| %s | %s | %s | %s | %s | %s | %s |' % (
            name, version, desc, req, needs, provides, front))
    lines += ['', '## 依赖图', '', '```mermaid', 'graph LR']
    for name in manifest.get('order') or []:
        edges = (manifest.get('graph') or {}).get(name) or {}
        for dep in edges.get('requires') or []:
            lines.append('  %s -->|requires| %s' % (name, dep))
    lines += ['```', '', '服务提供方：', '']
    for service in sorted(manifest.get('services') or {}):
        lines.append('- `%s` ← %s' % (service, ', '.join(manifest['services'][service])))
    lines += ['', '## 配置说明', '']
    lines.append('配置说明只列出每个插件对应的配置段键名与 schema（不含任何配置值）；'
                 '源码引用的配置路径来自 `cfg(\'…\')` 字面量。')
    lines.append('')
    for name in manifest.get('order') or []:
        item = plugins.get(name) or {}
        keys = (manifest.get('config_sections') or {}).get(name) or []
        schema = item.get('settings_schema') or {}
        if not keys and not schema and not item.get('config_keys'):
            continue
        lines.append('### %s' % name)
        lines.append('')
        if item.get('description'):
            lines.append(item['description'])
            lines.append('')
        if schema:
            mode = item.get('settings_apply') or (
                'immediate' if item.get('has_on_settings') else 'restart')
            lines.append('配置面板 schema（生效方式：%s，%s）：' % (
                mode, '实现 on_settings' if item.get('has_on_settings') else '无 on_settings'))
            lines.append('')
            lines.append('| 字段 | 类型 | 约束 |')
            lines.append('|---|---|---|')
            for key in sorted(schema):
                spec = schema[key]
                rules = []
                for field in ('min', 'max', 'choices', 'item', 'sensitive'):
                    if field in spec:
                        rules.append('%s=%s' % (
                            field, json.dumps(spec[field], ensure_ascii=False)))
                lines.append('| %s | %s | %s |' % (
                    key, spec.get('type', 'str'), ', '.join(rules) or '—'))
            lines.append('')
        if keys:
            lines.append('配置段键名：' + ', '.join('`%s`' % k for k in keys))
            lines.append('')
        if item.get('config_keys'):
            lines.append('源码引用的配置路径：' + ', '.join('`%s`' % k for k in item['config_keys']))
            lines.append('')
    problems = manifest.get('problems') or {}
    if problems:
        lines += ['## 校验提示', '']
        for name in sorted(problems):
            lines.append('- %s：%s' % (name, '; '.join(problems[name])))
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


def render_json(manifest):
    return json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + '\n'


def _write_if_changed(path, content):
    try:
        with open(path, encoding='utf-8') as handle:
            if handle.read() == content:
                return False
    except OSError:
        pass
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(content)
    return True


def _read(path):
    try:
        with open(path, encoding='utf-8') as handle:
            return handle.read()
    except OSError:
        return None


def check_outputs(manifest, json_path=None, md_path=None):
    """校验给定生成物与当前生成结果是否一致，返回漂移列表。"""
    drifts = []
    if json_path:
        actual = _read(json_path)
        if actual is None:
            drifts.append('%s 不存在' % json_path)
        elif actual != render_json(manifest):
            drifts.append('%s 与当前插件发现结果不一致' % json_path)
    if md_path:
        actual = _read(md_path)
        if actual is None:
            drifts.append('%s 不存在' % md_path)
        elif actual != render_markdown(manifest):
            drifts.append('%s 与当前插件发现结果不一致' % md_path)
    return drifts


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成/校验插件清单、依赖图与配置说明')
    parser.add_argument('--root', default=None, help='插件目录（默认 <repo>/plugins）')
    parser.add_argument('--config', default=None, help='读取配置键名的配置文件（只取键名，不输出值）')
    parser.add_argument('--json', dest='json_path', default=DEFAULT_JSON, help='JSON 清单输出路径')
    parser.add_argument('--md', dest='md_path', default=DEFAULT_MD, help='Markdown 文档输出路径')
    parser.add_argument('--write', action='store_true', help='写入 --json/--md')
    parser.add_argument('--check', action='store_true', help='只校验输出文件与当前代码是否漂移')
    parser.add_argument('--print-json', action='store_true', help='打印 JSON 清单到标准输出')
    args = parser.parse_args(argv)
    try:
        manifest = build_manifest(args.root, args.config)
    except Exception as error:
        print('生成失败：%s' % type(error).__name__, file=sys.stderr)
        return 2
    if args.check:
        drifts = check_outputs(manifest, args.json_path, args.md_path)
        if drifts:
            for line in drifts:
                print('漂移：' + line, file=sys.stderr)
            return 1
        print('一致：插件清单与发现结果未漂移')
        return 0
    if args.write:
        _write_if_changed(args.json_path, render_json(manifest))
        _write_if_changed(args.md_path, render_markdown(manifest))
    if args.print_json:
        sys.stdout.write(render_json(manifest))
    elif not args.write:
        sys.stdout.write(render_json(manifest))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
