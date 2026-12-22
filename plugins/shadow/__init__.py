# -*- coding: utf-8 -*-
"""影子模式：照常跑完整链路，但一条都不发，只记录“本来会回什么”。"""
import json
import os
import tempfile
import time

from core.plugin import Plugin
from core import delivery


class ShadowPlugin(Plugin):
    name = 'shadow'
    description = '只听不说的影子运行'
    version = '0.1'

    def setup(self):
        self.active = False
        conf = self.cfg('shadow', {}) or {}
        if not conf.get('enabled'):
            return
        base = self.cfg('app.data_dir') or 'data'
        self.path = os.path.join(base, conf.get('log') or 'shadow.jsonl')
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        self.active = True
        # 标记影子模式：统一发送/外部操作层据此隔离所有真实调用
        self.provide('shadow', self)
        # 覆盖发送：谁调 sender 都不真发（兼容直接调用的旧代码）
        self.provide('sender', self.noop)
        self.on('message', self.on_message, priority=900)
        self.on('reply', self.on_reply, priority=50)
        self.logger.info('影子模式开启：不发送，只写 %s', self.path)

    def noop(self, payload, text=None, kind=None):
        if isinstance(payload, dict):
            self.write({'event': 'send_blocked', 'kind': payload.get('kind'),
                        'gid': payload.get('group_id'), 'uid': payload.get('user_id'),
                        'text': text if text is not None else ''})
        return delivery.make('simulated', reason='shadow')

    def record_external(self, kind='', action='', payload=None, text=None, **fields):
        """影子模式下被拦截的真实外部操作（发消息/管理/服务器操作）。"""
        if kind == 'reply':
            payload = payload if isinstance(payload, dict) else {}
            self.write({'event': 'would_reply', 'kind': payload.get('kind'),
                        'gid': payload.get('group_id'), 'uid': payload.get('user_id'),
                        'why': payload.get('_why'), 'reply': str(text or '')[:600],
                        'simulated': True})
            return
        event = ('send_blocked' if kind in ('send', 'meme', 'proactive')
                 else 'simulated_external')
        item = {'event': event, 'op': kind, 'action': action}
        if isinstance(payload, dict):
            if payload.get('kind'):
                item['kind'] = payload.get('kind')
            if payload.get('group_id') is not None:
                item['gid'] = payload.get('group_id')
            if payload.get('user_id') is not None:
                item['uid'] = payload.get('user_id')
        if text is not None:
            item['text'] = str(text)[:600]
        for key in ('ok', 'reason'):
            if key in fields and fields[key] is not None:
                item[key] = fields[key]
        self.write(item)

    def on_message(self, payload):
        if not payload:
            return None
        self.write({'event': 'in', 'kind': payload.get('kind'),
                    'gid': payload.get('group_id'), 'uid': payload.get('user_id'),
                    'nick': payload.get('nickname'), 'text': (payload.get('text') or '')[:300]})
        return None

    def on_reply(self, data):
        data = data or {}
        payload = data.get('payload') or {}
        self.write({'event': 'would_reply', 'kind': payload.get('kind'),
                    'gid': payload.get('group_id'), 'uid': payload.get('user_id'),
                    'why': data.get('why'), 'reply': (data.get('text') or '')[:600]})
        return None

    def write(self, item):
        item['ts'] = int(time.time())
        try:
            with open(self.path, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(item, ensure_ascii=False) + chr(10))
        except Exception:
            pass


PLUGIN = ShadowPlugin
