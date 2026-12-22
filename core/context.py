# -*- coding: utf-8 -*-
"""应用上下文：插件共享的一切都从这里拿，避免全局变量。"""
import logging
import threading

from .bus import EventBus
from .config import Config
from .policy import (is_blocked, mark_handled, mark_sensitive, owner_id,
                     sensitive_text, trusted_actor)
from .model_meter import ModelMeter
from .scheduler import Scheduler
from .tasks import TaskManager
from .tools import ToolRegistry

_MISSING = object()


class AppContext:
    def __init__(self, config, bus=None, scheduler=None):
        self.config = config if isinstance(config, Config) else Config(config)
        self.bus = bus or EventBus()
        self.scheduler = scheduler or Scheduler()
        # 统一有界后台任务与模型并发（V10 F1-01）；不放进 services，避免影响插件资源清理契约。
        self.tasks = TaskManager(self.config)
        # 全局模型调用计量、时限与降级统计（V10 F1-03）；同样不放进 services。
        self.meter = ModelMeter(self.config)
        self.tools = ToolRegistry(ctx=self)
        self.logger = logging.getLogger('ciallo')
        self.services = {}
        self._service_owners = {}
        self.commands = {}
        self._command_lock = threading.RLock()
        self._lengths = ()
        self.plugins = {}
        # 插件加载失败记录：name -> 简短原因（不含配置值/密钥），用于就绪检查。
        self.load_failures = {}

    # ---------- 服务 ----------
    def provide(self, name, obj, owner=None):
        self.services[name] = obj
        self._service_owners[name] = owner
        return obj

    def get(self, name, default=None):
        return self.services.get(name, default)

    def unprovide(self, name, owner=_MISSING, obj=_MISSING):
        """注销服务；带 owner/obj 时仅当仍是同一登记项才删除，避免误删新实例。"""
        if name not in self.services:
            return False
        if owner is not _MISSING and self._service_owners.get(name) is not owner:
            return False
        if obj is not _MISSING and self.services.get(name) is not obj:
            return False
        self.services.pop(name, None)
        self._service_owners.pop(name, None)
        return True

    def require(self, *names):
        missing = [n for n in names if n not in self.services]
        if missing:
            raise RuntimeError('缺少服务: %s' % ', '.join(missing))

    # ---------- 命令 ----------
    def register_command(self, trigger, handler, plugin='', scope='all', owner=None,
                         sensitive=False, authority=False):
        with self._command_lock:
            self.commands[trigger] = {'handler': handler, 'plugin': plugin,
                                      'scope': scope, 'owner': owner,
                                      'sensitive': bool(sensitive),
                                      'authority': bool(authority)}
            self._index_commands()

    def _index_commands(self):
        # 仅在注册表变动时重建，匹配按长度从长到短查字典。
        self._lengths = tuple(sorted({len(t) for t in self.commands}, reverse=True))

    def unregister_command(self, trigger, plugin=None, handler=_MISSING):
        with self._command_lock:
            meta = self.commands.get(trigger)
            if not meta:
                return False
            if plugin is not None and meta['plugin'] != plugin:
                return False
            if handler is not _MISSING and meta['handler'] is not handler:
                return False
            del self.commands[trigger]
            self._index_commands()
            return True

    def unregister_plugin_commands(self, plugin, owner=_MISSING):
        with self._command_lock:
            for trigger, meta in list(self.commands.items()):
                if meta.get('plugin') != plugin:
                    continue
                if owner is not _MISSING and meta.get('owner') is not owner:
                    continue
                del self.commands[trigger]
            self._index_commands()

    def match_command(self, text):
        text = (text or '').strip()
        with self._command_lock:
            for size in self._lengths:
                if size > len(text) or (size < len(text) and text[size] != ' '):
                    continue
                trigger = text[:size]
                meta = self.commands.get(trigger)
                if meta is not None:
                    return trigger, meta, text[size:].strip()
        return None, None, ''

    def _owner_id(self):
        return owner_id(self)

    def command_allowed(self, meta, payload):
        """命令作用域与主人校验：任何入口调用 run_command 都会经过这里。"""
        payload = payload if isinstance(payload, dict) else {}
        if is_blocked(payload):
            return False
        scope = (meta or {}).get('scope') or 'all'
        if (meta or {}).get('authority'):
            # 管理命令：必须来自可信主人私聊，且不带外部引用资料。
            if trusted_actor(self, payload) is None:
                return False
            return True
        if scope == 'all':
            return True
        kind = payload.get('kind')
        if scope == 'private':
            if kind != 'private':
                return False
            owner = self._owner_id()
            if not owner:
                return False      # 主人身份配置缺失：高权限命令一律拒绝
            try:
                uid = int(payload.get('user_id') or 0)
            except (TypeError, ValueError):
                return False
            return uid == owner
        if scope == 'group':
            return kind == 'group'
        return False

    def run_command(self, text, payload):
        trigger, meta, rest = self.match_command(text)
        if not meta:
            return None
        sensitive = bool((meta or {}).get('sensitive')) or sensitive_text(text)
        if sensitive and isinstance(payload, dict):
            # 解析入口即标记敏感：无论是否授权都不进普通归档/学习/日志正文。
            mark_sensitive(payload)
            mark_handled(payload)
        if not self.command_allowed(meta, payload):
            self.logger.info('命令 %s 被拒绝（scope=%s）', trigger, meta.get('scope') or 'all')
            return None
        try:
            return meta['handler'](payload, rest)
        except Exception as error:
            self.logger.error('命令 %s 执行失败（%s）', trigger, type(error).__name__)
            return '命令执行失败'
