# -*- coding: utf-8 -*-
"""黑名单：被拉黑的人说什么都不处理，私聊群里都一样。

为什么不是「QQ 层面拉黑」：OneBot v11 没有拉黑用户的接口，
SnowLuma v2.2.0 也没有。能做的两级是——

  1) 本地黑名单（这一层，永远有效）：消息在总线就被丢掉，不回复、不进记忆；
  2) 群内处罚（需要机器人是管理员）：禁言，够严重再踢。机器人现在三个群
     都是普通成员，这一级暂时用不了，代码留好，给管理员就自动生效。

主人永远免疫。数据落在 blacklist.json，重启不丢。
"""
import json
import os
import tempfile
import threading
import time

from core.plugin import Plugin
from core.policy import is_sensitive, mark_blocked, sensitive_text
from core import delivery


class BlacklistPlugin(Plugin):
    name = 'blacklist'
    description = '黑名单：多次注入的人直接不处理'
    version = '0.1'

    def setup(self):
        conf = self.cfg('blacklist', {}) or {}
        self.file = conf.get('file') or './data/blacklist.json'
        self.owner = int(self.cfg('persona.owner') or 0)
        self.data = {}
        self.lock = threading.RLock()
        self._warned = {}
        self.load()
        # 15：在命令(40)/内容安全(16)之前先拦黑名单，被拉黑的人不进入后续处理
        self.on('message', self.gate, priority=15)
        self.command(['/拉黑'], self.cmd_add, scope='private', authority=True)
        self.command(['/解黑'], self.cmd_remove, scope='private', authority=True)
        self.command(['/黑名单'], self.cmd_list, scope='private')
        self.qq_block_enabled = bool(conf.get('qq_block', True))
        self._friends = None
        self._friends_at = 0.0
        self.provide('blacklist', self)
        self.logger.info('黑名单已加载：%d 人', len(self.data))

    # ---------- 存取 ----------
    def load(self):
        try:
            with open(self.file, encoding='utf-8') as handle:
                raw = json.load(handle)
            if isinstance(raw, dict):
                self.data = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self.data = {}
        return self.data

    def save(self):
        with self.lock:
            payload = json.dumps(self.data, ensure_ascii=False, indent=1)
        try:
            os.makedirs(os.path.dirname(self.file) or '.', exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.file) or '.',
                                       prefix='.bl', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(payload)
            os.replace(tmp, self.file)
        except OSError as error:
            self.logger.warning('黑名单保存失败: %s', error)

    # ---------- 查询 ----------
    def is_blocked(self, uid):
        try:
            uid = str(int(uid))
        except (TypeError, ValueError):
            return False
        return uid in self.data

    def add(self, uid, reason='', by='auto'):
        try:
            uid = str(int(uid))
        except (TypeError, ValueError):
            return False
        if self.owner and uid == str(self.owner):
            return False          # 主人永远免疫
        with self.lock:
            item = self.data.get(uid) or {'count': 0}
            item['count'] = int(item.get('count') or 0) + 1
            item['reason'] = reason or item.get('reason') or ''
            item['by'] = by
            item['added'] = item.get('added') or int(time.time())
            self.data[uid] = item
        self.save()
        return True

    def remove(self, uid):
        with self.lock:
            removed = self.data.pop(str(uid), None) is not None
        if removed:
            self.save()          # 不落盘的话，重启又回来了
        return removed

    def listing(self):
        return sorted(self.data.items(), key=lambda kv: kv[1].get('added') or 0, reverse=True)

    # ---------- 拦截 ----------
    def gate(self, payload):
        if not payload:
            return None
        uid = payload.get('user_id')
        if not uid or not self.is_blocked(uid):
            return None
        mark_blocked(payload, 'blacklist')
        now = time.time()
        last = self._warned.get(str(uid), 0)
        if now - last > 3600:          # 一小时最多记一条，别刷屏
            self._warned[str(uid)] = now
            sensitive = (is_sensitive(payload)
                         or sensitive_text(payload.get('text')))
            self.logger.info('黑名单拦截，敏感命令=%s，长度=%d',
                             bool(sensitive), len(str(payload.get('text') or '')))
        return 'blacklisted'

    # ---------- QQ 层拉黑 ----------
    def _friend_ids(self):
        """好友列表缓存 10 分钟——只有好友才能被 delete_friend 拉黑。"""
        now = time.time()
        if self._friends is not None and now - self._friends_at < 600:
            return self._friends
        ids = set()
        onebot = self.ctx.get('onebot')
        if onebot is not None:
            try:
                result = delivery.call_external(self.ctx, 'get_friend_list', {}, kind='admin')
                rows = result.get('data') if result.get('delivery') == 'confirmed' else None
                if isinstance(result.get('raw'), dict) and isinstance(result['raw'].get('data'), list):
                    rows = result['raw'].get('data')
                for item in (rows or []):
                    if isinstance(item, dict) and item.get('user_id'):
                        ids.add(str(item['user_id']))
            except Exception as error:
                self.logger.warning('取好友列表失败: %s', error)
        self._friends = ids
        self._friends_at = now
        return ids

    def qq_block(self, uid):
        """真正拉黑：删好友并拉黑（SnowLuma 的 delete_friend + block）。

        返回 (是否成功, 说明)。不是好友就只能本地拦，QQ 层得手动。
        """
        uid = str(uid)
        if not self.qq_block_enabled:
            return False, '未开启 QQ 层拉黑'
        if delivery.is_shadow(self.ctx):
            # 影子模式：不查好友列表、不删好友，只记录模拟操作
            delivery.call_external(self.ctx, 'delete_friend',
                                   {'user_id': int(uid), 'block': True}, kind='admin')
            self.logger.info('影子模式：QQ 层拉黑未真实执行')
            return False, '影子模式未真实操作'
        if uid not in self._friend_ids():
            return False, '不是好友，QQ 层拉黑得在手机上手动点'
        onebot = self.ctx.get('onebot')
        if onebot is None:
            return False, '没有 onebot 通道'
        try:
            result = delivery.call_external(self.ctx, 'delete_friend',
                                            {'user_id': int(uid), 'block': True}, kind='admin')
            if result.get('delivery') == 'confirmed':
                self.logger.warning('已在 QQ 层拉黑（删好友+屏蔽）：%s', uid)
                self._friends = None
                return True, '已在 QQ 拉黑'
            wording = result.get('wording') or result.get('reason') or '失败'
            return False, 'QQ 返回：%s' % wording
        except Exception as error:
            self.logger.warning('QQ 拉黑失败: %s', error)
            return False, 'QQ 拉黑失败：%s' % error

    # ---------- 命令 ----------
    def cmd_add(self, payload, rest):
        parts = (rest or '').split(None, 1)
        if not parts or not parts[0].isdigit():
            return '用法：/拉黑 <QQ号> [原因]'
        uid = parts[0]
        reason = (parts[1] if len(parts) > 1 else '主人手动').strip()
        if self.owner and uid == str(self.owner):
            return '主人不能被拉黑'
        ok = self.add(uid, reason, by='owner')
        if not ok:
            return '没拉成'
        blocked, why = self.qq_block(uid)
        return ('已拉黑 %s（%s）' % (uid, why)) if blocked else ('已本地拉黑 %s（%s）' % (uid, why))

    def cmd_remove(self, payload, rest):
        uid = (rest or '').strip()
        if not uid.isdigit():
            return '用法：/解黑 <QQ号>'
        return ('已解除 %s' % uid) if self.remove(uid) else ('%s 不在黑名单里' % uid)

    def cmd_list(self, payload, rest):
        if not self.data:
            return '黑名单是空的'
        lines = ['黑名单（%d 人）：' % len(self.data)]
        for uid, item in self.listing():
            when = time.strftime('%m-%d %H:%M', time.localtime(item.get('added') or 0))
            lines.append('· %s（%s，%s，%s 次）' % (uid, when, item.get('reason') or '-',
                                                 item.get('count') or 1))
        return chr(10).join(lines)


PLUGIN = BlacklistPlugin
