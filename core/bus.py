# -*- coding: utf-8 -*-
"""事件总线：插件只订阅自己关心的事件，内核负责分发与异常隔离。"""
import logging
import threading
import traceback

from .policy import mark_sensitive, sensitive_text
from .redact import redact

logger = logging.getLogger('ciallo.bus')


class EventBus:
    def __init__(self):
        self._subs = {}
        self._lock = threading.Lock()

    def on(self, event, handler, priority=100, owner=None):
        """订阅事件。数字越小越先执行；返回取消函数。owner 用于归属清理。"""
        item = (priority, handler, owner)
        with self._lock:
            items = self._subs.get(event, ()) + (item,)
            self._subs[event] = tuple(sorted(items, key=lambda entry: entry[0]))

        def off():
            with self._lock:
                items = tuple(x for x in self._subs.get(event, ()) if x is not item)
                if items:
                    self._subs[event] = items
                else:
                    self._subs.pop(event, None)

        return off

    def off_owner(self, owner):
        """取消某个所有者登记的全部订阅，返回取消的数量。"""
        if owner is None:
            return 0
        removed = 0
        with self._lock:
            for event in list(self._subs):
                items = self._subs.get(event, ())
                kept = tuple(x for x in items if x[2] is not owner)
                removed += len(items) - len(kept)
                if kept:
                    self._subs[event] = kept
                else:
                    self._subs.pop(event, None)
        return removed

    def _snapshot(self, event):
        with self._lock:
            return self._subs.get(event, ())

    def handlers(self, event):
        return [h for _, h, _ in self._snapshot(event)]

    def emit(self, event, payload=None):
        """同步分发；单插件异常不影响其他插件。返回各处理器的非 None 结果列表。"""
        if event == 'message' and isinstance(payload, dict) and sensitive_text(payload.get('text')):
            # 最早入口标记敏感：后续 guard/observer/safety 等不得记录命令正文。
            mark_sensitive(payload)
        results = []
        for _, handler, _ in self._snapshot(event):
            try:
                out = handler(payload)
            except Exception:
                logger.error('事件 %s 的处理器 %r 抛异常:\n%s', event, handler,
                             redact(traceback.format_exc()))
                continue
            if out is not None:
                results.append(out)
        return results
