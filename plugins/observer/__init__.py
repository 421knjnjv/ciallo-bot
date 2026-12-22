# -*- coding: utf-8 -*-
"""观察者：在消息进入对话之前先看一眼，是注入类的就直接扔掉。

和 guard 的分工：
  · guard  —— 规则库（怎么识别、哪些算泄漏）+ 审计日志 + /注入 查看
  · observer —— 闸门（识别出来之后做什么：无视，不回复、不进记忆）

为什么单独一层：识别和处置要能分开调。今天先定「直接无视」，
以后想改成「无视三次再提醒主人」只动这里。

位置：总线优先级 20——命令(10)之后、persona(100)之前。
被丢掉的消息 persona 收不到，所以不会回复、不会写记忆。
"""
import json
import os
import time

from core.plugin import Plugin
from core.policy import (is_consumed, is_sensitive, mark_blocked, mark_sensitive,
                         outbound_check, sensitive_text)
from core.redact import redact
from core import delivery


class ObserverPlugin(Plugin):
    name = 'observer'
    description = '注入消息观察者：识别到就直接无视'
    version = '0.1'
    settings_apply = 'immediate'
    settings_schema = {
        'enabled': {'type': 'bool'},
        'block_forward_injection': {'type': 'bool'},
        'threshold': {'type': 'int', 'min': 1},
        'window_hours': {'type': 'number', 'min': 0.5},
        'punish': {'type': 'choice', 'choices': ('none', 'ban', 'kick', 'qqblock')},
        'ban_seconds': {'type': 'int', 'min': 0},
        'whitelist_groups': {'type': 'list', 'item': 'str'},
    }

    def setup(self):
        conf = self.cfg('observer', {}) or {}
        self.log_file = conf.get('log') or './data/inject-log.jsonl'
        self.count = 0
        self.owner = int(self.cfg('persona.owner') or 0)
        self._apply(conf)
        self.hits = {}            # uid -> [时间戳]
        self._admin_cache = {}
        self._load_history()
        # 20：比命令(10)晚、比 persona(100) 早
        self.on('message', self.watch, priority=20)
        self.logger.info('观察者已就位：注入无视，%d 次/%.0f 小时自动拉黑（处置 %s），白名单群 %s',
                         self.threshold, self.window / 3600, self.punish,
                         ','.join(sorted(self.whitelist)) or '无')

    def _apply(self, conf):
        """把配置落到运行参数上；setup 和控制台保存配置都走这里。"""
        self.enabled = bool(conf.get('enabled', True))
        # Forwarded text is quoted material, not an instruction authored by the
        # current sender. Keep the old punitive pre-scan only as opt-in.
        self.block_forward_injection = bool(conf.get('block_forward_injection', False))
        self.threshold = max(1, int(conf.get('threshold') or 3))   # 窗口内几次就处置
        self.window = max(0.5, float(conf.get('window_hours') or 24)) * 3600
        self.punish = (conf.get('punish') or 'none').lower()        # none / ban / kick / qqblock
        self.ban_seconds = max(0, int(conf.get('ban_seconds') or 600))
        # 白名单群：测试群。注入消息照常走流程（模型会拒绝），但不无视、不计数、不拉黑
        self.whitelist = {str(g) for g in (conf.get('whitelist_groups') or [])}
        return self

    def on_settings(self, values):
        """控制台保存配置后调用（插件面板约定），不用重启。"""
        self._apply(values or {})
        self.logger.info('观察者配置已更新：%d 次/%.1f 小时，处置 %s，白名单 %s',
                         self.threshold, self.window / 3600, self.punish,
                         ','.join(sorted(self.whitelist)) or '无')

    def _load_history(self):
        """从台账恢复计数，重启不重置。"""
        try:
            with open(self.log_file, encoding='utf-8') as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    uid = item.get('uid')
                    ts = float(item.get('ts') or 0)
                    if not uid or not ts:
                        try:
                            ts = time.mktime(time.strptime(item.get('at') or '', '%Y-%m-%d %H:%M:%S'))
                        except (ValueError, TypeError):
                            continue
                    if time.time() - ts > self.window:
                        continue
                    self.hits.setdefault(str(uid), []).append(ts)
        except OSError:
            pass

    # ---------- 看 ----------
    def watch(self, payload):
        if not self.enabled or not payload:
            return None
        if is_consumed(payload):
            return None
        text = payload.get('text') or ''
        sensitive = is_sensitive(payload) or sensitive_text(text)
        if sensitive:
            mark_sensitive(payload)
        guard = self.ctx.get('guard')
        if guard is None:
            return None
        hits = guard.detect(text)
        source = 'text'
        if not hits and self.block_forward_injection:
            # 转发内容也是载体：别人可以转一段带指令的聊天记录进来
            expanded = self._forward_text(payload)
            if expanded:
                hits = guard.detect(expanded)
                source = 'forward'
        if not hits:
            return None
        if not guard.strong(text) and source == 'text':
            # 只是提到「提示词/系统提示」这类词（比如别的 bot 在科普），
            # 交给 persona 带着提醒正常回，不拦也不计数
            return None

        gid = str(payload.get('group_id') or '')
        if gid and gid in self.whitelist:
            if sensitive:
                self.logger.info('白名单群，敏感命令命中注入规则照常处理，规则数=%d', len(hits))
                self._log({'at': time.strftime('%F %T'), 'ts': int(time.time()),
                           'action': 'sensitive_whitelisted', 'source': source,
                           'kind': payload.get('kind'), 'group': payload.get('group_id'),
                           'text_len': len(text), 'hits_count': len(hits),
                           'sensitive': True})
                return None
            who = payload.get('nickname') or '?'
            self.logger.info('白名单群，注入照常交给模型处理（%s）：%s', who, redact(text)[:50])
            self._log({
                'at': time.strftime('%F %T'),
                'ts': int(time.time()),
                'action': 'whitelisted',
                'source': source,
                'kind': payload.get('kind'),
                'group': payload.get('group_id'),
                'who': who,
                'uid': payload.get('user_id'),
                'text': redact(text)[:300],
                'hits': hits[:3],
            })
            return None

        mark_blocked(payload, 'observer')
        self.count += 1
        who = payload.get('nickname') or '?'
        uid = payload.get('user_id')
        if sensitive:
            self.logger.warning('敏感命令命中注入规则（%s），规则数=%d', source, len(hits))
            self._log({'at': time.strftime('%F %T'), 'ts': int(time.time()),
                       'action': 'sensitive_ignored', 'source': source,
                       'kind': payload.get('kind'), 'group': payload.get('group_id'),
                       'text_len': len(text), 'hits_count': len(hits),
                       'sensitive': True})
        else:
            self.logger.warning('无视一条注入消息（%s，%s）：%s', who, source, redact(text)[:60])
            self._log({
                'at': time.strftime('%F %T'),
                'ts': int(time.time()),
                'action': 'ignored',
                'source': source,
                'kind': payload.get('kind'),
                'group': payload.get('group_id'),
                'who': who,
                'uid': uid,
                'text': redact(text)[:300],
                'hits': hits[:3],
            })
        self._tally(payload, uid, who)
        return 'ignored'

    # ---------- 累计与处置 ----------
    def _tally(self, payload, uid, who):
        if not uid:
            return
        key = str(uid)
        if self.owner and key == str(self.owner):
            return                      # 主人自己测着玩不拉黑
        now = time.time()
        marks = [ts for ts in self.hits.get(key, []) if now - ts <= self.window]
        marks.append(now)
        self.hits[key] = marks
        if len(marks) < self.threshold:
            return
        blacklist = self.ctx.get('blacklist')
        if blacklist is None:
            return
        if blacklist.is_blocked(key):
            return                      # 已经在黑名单里，不用再通知
        if not blacklist.add(key, '%.0f 小时内注入 %d 次' % (self.window / 3600, len(marks)),
                             by='auto'):
            return
        self.logger.warning('自动拉黑 %s（%s）：%d 次注入', who, key, len(marks))
        self._punish(payload, key)
        self._notify_owner(who, key, len(marks))

    def _notify_owner(self, who, uid, times):
        if not self.owner:
            return
        try:
            blacklist = self.ctx.get('blacklist')
            qq_ok, qq_why = (False, '')
            if blacklist is not None:
                qq_ok, qq_why = blacklist.qq_block(uid)
            if delivery.is_shadow(self.ctx):
                qq_state = '影子模式（未真实操作）'
            else:
                qq_state = '已删好友并拉黑' if qq_ok else qq_why
            notice = ('🚫 自动拉黑 %s（%s）：%.0f 小时内注入 %d 次。\n'
                      'QQ 层：%s\n'
                      '本地：之后 TA 说什么都不处理了。要解除发 /解黑 %s'
                      % (who, uid, self.window / 3600, times, qq_state, uid))
            payload = {'kind': 'private', 'user_id': self.owner}
            ok, hits = outbound_check(self.ctx, payload, notice)
            if not ok:
                self.logger.warning('拉黑通知命中安全策略，未发送: %s', hits)
                return
            result = delivery.send(self.ctx, payload, notice)
            if result.get('delivery') != 'confirmed':
                self.logger.info('拉黑通知未确认送达（%s）', result.get('delivery'))
        except Exception as error:
            self.logger.warning('通知主人失败: %s', error)

    def _is_admin(self, gid):
        now = time.time()
        cached = self._admin_cache.get(gid)
        if cached and now - cached[0] < 600:
            return cached[1]
        ok = False
        onebot = self.ctx.get('onebot')
        self_id = self.cfg('onebot.self_id')
        if self_id and (onebot is not None or delivery.is_shadow(self.ctx)):
            try:
                result = delivery.call_external(
                    self.ctx, 'get_group_member_info',
                    {'group_id': gid, 'user_id': self_id}, kind='admin')
                data = result.get('data') if result.get('delivery') == 'confirmed' else None
                data = data if isinstance(data, dict) else {}
                ok = data.get('role') in ('admin', 'owner')
            except Exception:
                ok = False
        self._admin_cache[gid] = (now, ok)
        return ok

    def _punish(self, payload, uid):
        """处置：qqblock = 删好友并拉黑；ban/kick = 群内处罚（要管理员）。"""
        if self.punish == 'qqblock':
            blacklist = self.ctx.get('blacklist')
            if blacklist is not None:
                ok, why = blacklist.qq_block(uid)
                self.logger.warning('QQ 层拉黑 %s：%s（%s）', uid, ok, why)
            return
        if self.punish not in ('ban', 'kick'):
            return
        if payload.get('kind') != 'group':
            return
        gid = payload.get('group_id')
        if not gid or (self.ctx.get('onebot') is None and not delivery.is_shadow(self.ctx)):
            return
        if self.punish == 'kick':
            action = 'set_group_kick'
            api_payload = {'group_id': gid, 'user_id': int(uid), 'reject_add_request': False}
        else:
            action = 'set_group_ban'
            api_payload = {'group_id': gid, 'user_id': int(uid), 'duration': self.ban_seconds}
        if delivery.is_shadow(self.ctx):
            # 影子模式：不查管理员、不执行群内处罚，只记录模拟操作
            delivery.call_external(self.ctx, action, api_payload, kind='admin')
            self.logger.warning('影子模式：群内处罚未真实执行（%s）', action)
            return
        if not self._is_admin(gid):
            self.logger.info('群里不是管理员，跳过群内处罚（本地黑名单仍然生效）')
            return
        try:
            result = delivery.call_external(self.ctx, action, api_payload, kind='admin')
            state = result.get('delivery')
            if state == 'confirmed':
                self.logger.warning('已执行群内处罚（%s）', action)
            else:
                self.logger.warning('群内处罚未确认（%s，%s）', state,
                                    result.get('reason') or '')
        except Exception as error:
            self.logger.warning('群内处罚失败: %s', error)

    def _forward_text(self, payload):
        fwd = self.ctx.get('forward')
        if fwd is None:
            return ''
        try:
            return fwd.expand(payload) or ''
        except Exception:
            return ''

    def _log(self, item):
        try:
            os.makedirs(os.path.dirname(self.log_file) or '.', exist_ok=True)
            with open(self.log_file, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(item, ensure_ascii=False) + chr(10))
        except OSError:
            pass


PLUGIN = ObserverPlugin
