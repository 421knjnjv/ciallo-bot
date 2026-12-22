# -*- coding: utf-8 -*-
"""旧后端：JSON 窗口 + 归档 md + 单条摘要。原样保留，用来一键回滚。

之所以留着它，不是舍不得代码，是因为 rollback 必须是一行配置的事：
memory.backend = json 之后，行为与 2026-11-03 之前完全一致。
"""
import json
import os
import tempfile
import threading
import time

LIVE_MAX = 60


class JsonMemory:
    def __init__(self, path, journal_dir, live_max=LIVE_MAX):
        self.path = path
        self.journal_dir = journal_dir
        self.live_max = live_max
        self.lock = threading.RLock()
        self.data = {'private': {}, 'groups': {}, 'summaries': {}, 'archived': {},
                     'windows': {}}
        self.on_trim = None
        self.media_lookup = None
        self.load()

    # ---------- 读写 ----------
    def load(self):
        try:
            with open(self.path, encoding='utf-8') as handle:
                raw = json.load(handle)
            for key in ('private', 'groups', 'summaries', 'archived', 'windows'):
                if isinstance(raw.get(key), dict):
                    self.data[key] = raw[key]
        except FileNotFoundError:
            pass
        except Exception:
            pass
        return self

    def save(self):
        with self.lock:
            payload = json.dumps(self.data, ensure_ascii=False)
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or '.', prefix='.mem', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(payload)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def bucket(self, kind, key):
        root = self.data['groups' if kind == 'group' else 'private']
        return root.setdefault(str(key), [])

    def history(self, kind, key, limit=None):
        with self.lock:
            items = list(self.bucket(kind, key))
        return items[-limit:] if limit else items

    def remember(self, kind, key, role, text, name='', uid=None, ts=None):
        item = {'role': role, 'content': str(text)[:4000], 'ts': ts or time.time()}
        if name:
            item['name'] = name
        if uid:
            item['uid'] = uid
        with self.lock:
            items = self.bucket(kind, key)
            items.append(item)
            dropped = []
            if len(items) > self.live_max:
                dropped = items[:len(items) - self.live_max]
                del items[:len(items) - self.live_max]
        total = 0
        if dropped:
            total = self.archive(kind, key, dropped)
            hook = getattr(self, 'on_trim', None)
            if hook:
                try:
                    hook({'kind': kind, 'key': key, 'dropped': len(dropped), 'total': total})
                except Exception:
                    pass
        return dropped, total

    # ---------- 归档 ----------
    def journal_path(self, kind, key):
        os.makedirs(self.journal_dir, exist_ok=True)
        return os.path.join(self.journal_dir, '%s-%s.md' % (
            'groups' if kind == 'group' else 'private', key))

    def archive(self, kind, key, dropped):
        if not dropped:
            return 0
        path = self.journal_path(kind, key)
        try:
            with open(path, 'a', encoding='utf-8') as handle:
                for item in dropped:
                    stamp = time.strftime('%Y-%m-%d %H:%M',
                                          time.localtime(item.get('ts') or time.time()))
                    who = item.get('name') or ('我' if item.get('role') == 'assistant' else '有人')
                    handle.write('- [%s] %s: %s\n' % (
                        stamp, who, str(item.get('content') or '').replace('\n', ' ')[:400]))
                    lookup = getattr(self, 'media_lookup', None)
                    if lookup is not None and item.get('role') != 'assistant' and not item.get('sensitive'):
                        try:
                            lines = [str(x) for x in (lookup(kind, key, item.get('ts')) or [])
                                     if str(x).strip()][:8]
                        except Exception:
                            lines = []
                        for line in lines:
                            handle.write(line + '\n')
        except Exception:
            return 0
        with self.lock:
            bucket = 'groups' if kind == 'group' else 'private'
            self.data.setdefault('archived', {}).setdefault(bucket, {})
            self.data['archived'][bucket][str(key)] = int(
                self.data['archived'][bucket].get(str(key), 0)) + len(dropped)
            return self.data['archived'][bucket][str(key)]

    def journal_tail(self, kind, key, lines=80):
        try:
            with open(self.journal_path(kind, key), encoding='utf-8') as handle:
                from collections import deque
                return list(deque(handle, maxlen=lines)) if lines > 0 else handle.readlines()[-lines:]
        except Exception:
            return []

    # ---------- 摘要 ----------
    def summary(self, kind, key):
        with self.lock:
            return (self.data['summaries'].get('groups' if kind == 'group' else 'private') or {}).get(
                str(key), '')

    def set_summary(self, kind, key, text):
        with self.lock:
            bucket = self.data['summaries'].setdefault('groups' if kind == 'group' else 'private', {})
            bucket[str(key)] = str(text)[:2000]

    # ---------- 兼容 ----------
    def archived_count(self, kind, key):
        bucket = 'groups' if kind == 'group' else 'private'
        return int(((self.data.get('archived') or {}).get(bucket) or {}).get(str(key), 0))

    def close(self):
        self.save()

    # 这些是 sqlite 后端才有的能力，JSON 后端给出安全的空实现，
    # 让上层不需要到处 if backend == 'sqlite'。
    def summarize_block(self, kind, key):
        return self.summary(kind, key)

    def search(self, query, limit=6, kind=None, key=None):
        query = str(query or '').strip().lower()
        if not query:
            return []
        out = []
        for bucket, label in (('private', 'private'), ('groups', 'group')):
            for chat, items in (self.data.get(bucket) or {}).items():
                if kind and label != kind:
                    continue
                if key is not None and str(key) != str(chat):
                    continue
                for item in items or []:
                    text = str(item.get('content') or '')
                    if query in text.lower():
                        out.append({'id': None, 'text': text, 'layer': 'L1', 'kind': 'raw',
                                    'score': 1.0, 'when': '',
                                    'session': '%s:%s' % (label, chat)})
        return out[-limit:]

    def forget(self, entry_id, reason='manual'):
        return False
