# -*- coding: utf-8 -*-
"""质量层：接话闸门 + 发送前守卫（默认 shadow，只记日志）。"""
import difflib
import json
import os
import re
import tempfile
import threading
import time

from core.plugin import Plugin

FILLER = re.compile(r'没看懂|没跟上|没听明白|没头没尾|你说清楚|什么意思|听不懂|听不太懂')
PURE = re.compile(r'^[\s\?？!！。.~～哈哈嘿嗯哦喔噢额呃唉诶草6啊]+$')
ASK = re.compile(r'(怎么|如何|为什么|为啥|什么|哪|谁|能不能|可不可以|是不是|教我|帮我|怎么办|啥意思)')
GREET = re.compile(r'(在吗|在么|有人在吗|有人吗|谁在|在不在|有人没)')
MEDIA = re.compile(r'\[(?:图片|表情|语音|视频|合并转发)\]')


class Quality:
    DEFAULTS = {'threshold': 0.5, 'bonus': 0.0, 'cooldown': 120, 'min_base': 0.0}

    def __init__(self, path, enforce=False, logger=None, profiles=None, defaults=None):
        self.path = path
        self.enforce = enforce
        self.logger = logger
        self.defaults = dict(self.DEFAULTS, **(defaults or {}))
        self.profiles = {str(k): v for k, v in (profiles or {}).items() if isinstance(v, dict)}
        self.lock = threading.Lock()
        self.state = self._load()

    def profile(self, gid):
        """某个群的接话参数：默认值 + 该群覆盖。"""
        prof = dict(self.defaults)
        prof.update(self.profiles.get(str(gid)) or {})
        return prof

    def _load(self):
        try:
            with open(self.path, encoding='utf-8') as handle:
                return json.load(handle)
        except Exception:
            return {}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or '.', prefix='.q', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(self.state, handle, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception:
            pass

    # ---------- 闸门 ----------
    def gates(self, payload, at_me=False, named=False, at_other=False, followup=False,
              last_bot_ts=0, cooldown=120, named_other=False, thread_others=False):
        if at_me or named:
            return 1.0, '点名'
        if at_other:
            return 0.01, '@ 的是别人'
        if named_other:
            return 0.01, '叫的是别人'
        if thread_others:
            return 0.01, '别人在对聊'
        body = MEDIA.sub('', str(payload.get('text') or '')).strip()
        if not body:
            return 0.0, '空消息'
        if PURE.match(body) and len(body) <= 4:
            return 0.02, '纯语气词'
        if followup:
            return 0.9, '追问'
        p = 0.08
        if ASK.search(body):
            p = max(p, 0.3)
        if GREET.search(body):
            p = max(p, 0.45)
        if re.search(r'[?？]', body):
            p = max(p, 0.2)
        if last_bot_ts and cooldown and time.time() - last_bot_ts < cooldown:
            p *= 0.6
        return min(p, 0.55), '随机接话'

    def should_reply(self, payload, last_bot_ts=0):
        """这个群现在要不要接话。返回 (接不接, 分数, 原因)。

        和 gates 的区别：gates 只算分，这里带上该群的阈值/加成/冷却。
        """
        gid = payload.get('group_id')
        prof = self.profile(gid)
        p, why = self.gates(payload, last_bot_ts=last_bot_ts,
                            cooldown=prof.get('cooldown') or 0)
        if p < prof.get('min_base', 0):
            return False, p, why
        p = min(1.0, p + float(prof.get('bonus') or 0))
        return p >= float(prof.get('threshold') or 0.5), p, why

    # ---------- 守卫 ----------
    # 检查与提交分离：guard() 只读判定，不修改近期状态；
    # 只有确认送达（confirmed）后由调用方 commit()，避免被拒/发送失败的内容污染守卫状态。
    def guard(self, gid, reply):
        ok, why = self._check(str(gid), reply)
        if not self.enforce and not ok:
            # 影子模式：只统计命中原因，供后续评估哪些规则可靠再逐步启用。
            with self.lock:
                counts = self.state.setdefault('_shadow_counts', {})
                counts[why] = int(counts.get(why) or 0) + 1
                self.state['_shadow_total'] = int(self.state.get('_shadow_total') or 0) + 1
            if self.logger:
                self.logger.info('[guard-shadow] gid=%s %s -> %s', gid, why, str(reply)[:40])
        if self.enforce:
            return ok, why
        return True, why

    def shadow_report(self):
        """影子检测统计：各规则命中次数，用于评估准确性后再决定是否启用。"""
        with self.lock:
            counts = dict(self.state.get('_shadow_counts') or {})
            total = int(self.state.get('_shadow_total') or 0)
        return {'enforce': bool(self.enforce), 'total': total, 'reasons': counts}

    def _check(self, gid, reply):
        if not reply:
            return False, '空回复'
        now = time.time()
        with self.lock:
            g = self.state.get(gid) or {}
            blocked = None
            if FILLER.search(reply) and now - float(g.get('filler') or 0) < 900:
                blocked = '空转'
            head = reply[:6]
            if not blocked and head:
                if now - float((g.get('heads') or {}).get(head, 0)) < 3600:
                    blocked = '开头重复'
            if not blocked and len(reply) >= 8:
                for old in (g.get('recent') or [])[-10:]:
                    try:
                        if now - float(old[1]) < 1800 and \
                                difflib.SequenceMatcher(None, old[0], reply).ratio() > 0.88:
                            blocked = '句式过近'
                            break
                    except Exception:
                        continue
            return (False, blocked) if blocked else (True, 'ok')

    def commit(self, gid, reply):
        """确认送达后提交近期状态（空转时间、开头、近句）；未送达不得调用。"""
        if not reply:
            return
        gid = str(gid)
        now = time.time()
        with self.lock:
            g = self.state.setdefault(gid, {'filler': 0, 'heads': {}, 'recent': []})
            if FILLER.search(reply):
                g['filler'] = now
            head = reply[:6]
            if head:
                g.setdefault('heads', {})[head] = now
            g.setdefault('recent', []).append([reply, now])
            g['recent'] = g['recent'][-12:]
            if len(g.get('heads') or {}) > 80:
                g['heads'] = dict(sorted(g['heads'].items(), key=lambda kv: -kv[1])[:40])
            self._save()


class QualityPlugin(Plugin):
    name = 'quality'
    description = '接话闸门 + 发送前守卫'
    version = '0.1'

    def setup(self):
        conf = self.cfg('quality', {}) or {}
        base = self.cfg('app.data_dir') or 'data'
        self.impl = Quality(os.path.join(base, conf.get('state_file') or 'guard-state.json'),
                            enforce=bool(conf.get('enforce')), logger=self.logger,
                            profiles=conf.get('groups') or {},
                            defaults=conf.get('defaults') or {})
        self.provide('quality', self.impl)


PLUGIN = QualityPlugin
