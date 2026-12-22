# -*- coding: utf-8 -*-
"""插件加载：目录即插件，导入失败/依赖缺失只影响自己。"""
import importlib
import logging
import os
import sys
import traceback

from .plugin import Plugin
from .redact import redact

logger = logging.getLogger('ciallo.loader')


def discover(root):
    names = []
    if not os.path.isdir(root):
        return names
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if name.startswith(('.', '_')):
            continue
        if os.path.isdir(path) and os.path.exists(os.path.join(path, '__init__.py')):
            names.append(name)
        elif name.endswith('.py') and name != '__init__.py':
            names.append(name[:-3])
    return names


def _import(name, root):
    if root not in sys.path:
        sys.path.insert(0, root)
    module_name = 'plugins.%s' % name
    if module_name in sys.modules:
        return importlib.reload(sys.modules[module_name])
    return importlib.import_module(module_name)


def _dep_names(value):
    """依赖声明必须是字符串或字符串序列；写成函数/数字时抛错，由上层隔离。"""
    if not value:
        return ()
    if isinstance(value, str):
        value = (value,)
    names = []
    for item in value:
        if not isinstance(item, str):
            raise TypeError('依赖名必须是字符串: %r' % (item,))
        names.append(item)
    return tuple(names)


def _record_failure(ctx, name, reason):
    failures = getattr(ctx, 'load_failures', None)
    if isinstance(failures, dict):
        failures[name] = reason


def _clear_failure(ctx, name):
    failures = getattr(ctx, 'load_failures', None)
    if isinstance(failures, dict):
        failures.pop(name, None)


def load_plugin(ctx, name, root):
    try:
        module = _import(name, root)
    except Exception:
        logger.error('插件 %s 导入失败:\n%s', name, redact(traceback.format_exc()))
        _record_failure(ctx, name, '导入失败')
        return None
    cls = getattr(module, 'PLUGIN', None)
    if cls is None:
        for value in vars(module).values():
            if isinstance(value, type) and issubclass(value, Plugin) and value is not Plugin:
                cls = value
                break
    if cls is None:
        logger.warning('插件 %s 里没有 Plugin 子类', name)
        _record_failure(ctx, name, '没有 Plugin 子类')
        return None
    try:
        instance = cls(ctx)
        missing = [dep for dep in _dep_names(getattr(instance, 'requires', ())) if dep not in ctx.plugins]
        if missing:
            logger.debug('插件 %s 缺少依赖插件 %s，稍后重试', name, missing)
            return None
        missing_services = [svc for svc in _dep_names(getattr(instance, 'needs', ())) if svc not in ctx.services]
        if missing_services:
            logger.debug('插件 %s 缺少服务 %s，稍后重试', name, missing_services)
            return None
    except Exception:
        logger.error('插件 %s 初始化失败:\n%s', name, redact(traceback.format_exc()))
        _record_failure(ctx, name, '初始化失败')
        return None
    try:
        instance.setup()
    except Exception:
        logger.error('插件 %s setup 失败:\n%s', name, redact(traceback.format_exc()))
        try:
            instance.teardown()
        except Exception:
            logger.warning('插件 %s 失败清理异常', name, exc_info=True)
        _release_instance(ctx, instance, name)
        _record_failure(ctx, name, 'setup 失败')
        return None
    ctx.plugins[name] = instance
    _clear_failure(ctx, name)
    logger.info('插件已加载: %s %s', name, instance.version)
    return instance


def load_all(ctx, root, only=None, disabled=()):
    pending = [n for n in discover(root) if n not in disabled and (only is None or n in only)]
    loaded = []
    while pending:
        progress = False
        for name in list(pending):
            instance = load_plugin(ctx, name, root)
            if instance:
                loaded.append(instance)
                pending.remove(name)
                progress = True
        if not progress:
            for name in pending:
                logger.warning('插件 %s 依赖不满足，跳过', name)
                _record_failure(ctx, name, '依赖不满足')
            break
    return loaded


def _release_instance(ctx, instance, name):
    """兜底释放插件登记的全部资源，即使自定义 teardown 抛异常或忘了调用 super()。"""
    release = getattr(instance, '_release_resources', None)
    if callable(release):
        try:
            release()
        except Exception:
            logger.warning('插件 %s 资源释放异常', name, exc_info=True)


def unload_plugin(ctx, name):
    plugin = ctx.plugins.pop(name, None)
    if plugin is None:
        return False
    try:
        plugin.teardown()
    except Exception:
        logger.warning('插件 %s 卸载异常', name, exc_info=True)
    _release_instance(ctx, plugin, name)
    try:
        ctx.unregister_plugin_commands(name, owner=plugin)
    except TypeError:
        ctx.unregister_plugin_commands(name)
    return True


def unload_all(ctx):
    for name in reversed(list(ctx.plugins)):
        unload_plugin(ctx, name)
