# -*- coding: utf-8 -*-
"""聊天全量日志：按兼容格式写 logs/chat-YYYY-MM-DD.jsonl。

日记生成、记忆迁移、用量统计都读取这份日志。

    {"ts": 1793635211.02, "kind": "group", "key": "2000000004",
     "role": "user", "name": "某人", "uid": 10003, "text": "..."}
"""
import json
import os
import time

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.policy import is_blocked, is_consumed, is_sensitive, sensitive_text
from core.redact import redact
from core import media_journal


class ChatLog(Plugin):
    name = 'chatlog'
    description = '聊天全量日志（兼容格式）'
    version = '0.1'

    def setup(self):
        conf = self.cfg('chatlog', {}) or {}
        base = state_path(self.ctx, conf.get('dir'), 'logs', legacy=conf.get('dir'))
        self.dir = base
        os.makedirs(self.dir, exist_ok=True)
        self.self_id = str(self.cfg('onebot.self_id') or '')
        # 50：黑名单/内容安全/注入/命令处理之后，只归档允许进入普通聊天的消息
        self.on('message', self.on_message, priority=50)
        self.on('reply', self.on_reply, priority=90)
        self.logger.info('聊天日志目录：%s', self.dir)

    # ---------- 写 ----------
    def _path(self):
        return os.path.join(self.dir, 'chat-%s.jsonl' % time.strftime('%Y-%m-%d'))

    def _append(self, kind, key, role, text, name='', uid=None, ts=None):
        text = redact(str(text or '')).strip()
        if not text:
            return
        row = {'ts': float(ts) if ts else time.time(),
               'kind': 'group' if kind == 'group' else 'private',
               'key': str(key), 'role': role, 'name': name or '', 'text': text}
        try:
            if uid:
                row['uid'] = int(uid)
        except (TypeError, ValueError):
            pass
        try:
            with open(self._path(), 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + '\n')
        except OSError as error:
            self.logger.warning('写聊天日志失败: %s', error)

    # ---------- 事件 ----------
    def on_message(self, payload):
        if not payload or is_consumed(payload):
            return None          # 被拦截/已由命令或表情处理的消息不进普通聊天归档
        if is_sensitive(payload) or sensitive_text(payload.get('text')):
            return None          # 授权参数不进普通聊天归档
        uid = payload.get('user_id')
        if self.self_id and str(uid) == self.self_id:
            return None
        text = payload.get('text') or ''
        if payload.get('images') and '[图片]' not in text:
            text = (text + ' [图片]').strip()
        kind = payload.get('kind')
        key = payload.get('group_id') if kind == 'group' else uid
        stamp = time.time()
        # 关联字段：素材摘要按该时间戳与真实发言绑定（不改动原记录正文）。
        payload['_chat_ts'] = stamp
        self._append(kind, key, 'user', text, payload.get('nickname') or '', uid, ts=stamp)
        return None

    # ---------- 读（回顾层：原始发言 + 脱敏素材摘要） ----------
    def media_lines(self, kind, key, chat_ts, date=None):
        """取某条真实发言关联的脱敏、可归档素材摘要行（不含敏感素材）。"""
        try:
            journal = media_journal.journal_for(self.ctx)
            if journal is None:
                return []
            return journal.summaries_for_chat_ts(kind, key, chat_ts, date=date)
        except Exception:
            return []

    def records(self, date=None, kind=None, key=None, limit=400):
        """群记录回顾视图：原始消息行，附带关联的脱敏素材摘要行；摘要不另计条数。"""
        date = date or time.strftime('%Y-%m-%d')
        rows = []
        try:
            with open(os.path.join(self.dir, 'chat-%s.jsonl' % date),
                      encoding='utf-8', errors='replace') as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if kind and item.get('kind') != kind:
                        continue
                    if key is not None and str(item.get('key')) != str(key):
                        continue
                    rows.append(dict(item))
        except OSError:
            return []
        out = []
        for row in rows[-limit:] if limit else rows:
            entry = dict(row)
            entry['media'] = self.media_lines(entry.get('kind') or 'private',
                                              entry.get('key'), entry.get('ts'), date=date)
            out.append(entry)
        return out

    def on_reply(self, data):
        if not data:
            return None
        payload = data.get('payload') or {}
        if (is_blocked(payload) or is_sensitive(payload)
                or sensitive_text(payload.get('text'))):
            return None
        kind = payload.get('kind')
        key = payload.get('group_id') if kind == 'group' else payload.get('user_id')
        persona = self.ctx.get('persona_card')
        name = persona.card.name if persona else self.cfg('app.name') or '机器人'
        self._append(kind, key, 'assistant', data.get('text') or '', name,
                     self.cfg('onebot.self_id'))
        return None


PLUGIN = ChatLog
