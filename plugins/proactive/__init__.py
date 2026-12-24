# -*- coding: utf-8 -*-
"""主动冒泡：群里安静太久时，自己找个由头说一句。"""
import time

from core.plugin import Plugin
from core.persona_card import snapshot_method
from core.policy import (is_blocked, outbound_check, group_mode_allows,
                         quality_check, quality_commit)
from core.tasks import TaskBusy
from core import delivery


class ProactivePlugin(Plugin):
    name = 'proactive'
    description = '冷场时主动说话'
    version = '0.1'
    needs = ('sender', 'llm')
    requires = ('persona',)

    def setup(self):
        conf = self.cfg('proactive', {}) or {}
        self.enabled = bool(conf.get('enabled'))
        self.groups = [int(g) for g in (conf.get('groups') or [])]
        self.hours = conf.get('hours') or [8, 23]
        self.idle_seconds = float(conf.get('idle_minutes') or 60) * 60
        self.cooldown = float(conf.get('cooldown_minutes') or 180) * 60
        self.max_per_day = int(conf.get('max_per_day') or 3)
        self.minutes_guard = float(conf.get('min_silence_after_bot') or 5) * 60
        self.last_seen = {}
        self.last_post = {}
        self.count = {}
        self.on('message', self.on_message, priority=200)
        self.every('tick', 60, self.tick)
        if self.enabled:
            self.logger.info('主动冒泡已开：群 %s，冷场 %.0f 分钟', self.groups, self.idle_seconds / 60)

    def on_message(self, payload):
        if payload and not is_blocked(payload) and payload.get('kind') == 'group':
            self.last_seen[int(payload.get('group_id') or 0)] = time.time()

    def in_hours(self, now):
        if not self.hours or len(self.hours) < 2:
            return True
        start, end = int(self.hours[0]), int(self.hours[1])
        hour = time.localtime(now).tm_hour
        return start <= hour < end if start <= end else (hour >= start or hour < end)

    def tick(self):
        if not self.enabled:
            return
        now = time.time()
        if not self.in_hours(now):
            return
        day = time.strftime('%Y-%m-%d', time.localtime(now))
        for gid in self.groups:
            seen = self.last_seen.get(gid) or 0
            if not seen or now - seen < self.idle_seconds:
                continue
            posted = self.last_post.get(gid) or 0
            if now - posted < self.cooldown:
                continue
            counter = self.count.get(gid) or {}
            if counter.get('day') != day:
                counter = {'day': day, 'n': 0}
            if counter['n'] >= self.max_per_day:
                continue
            if now - posted < self.minutes_guard:
                continue
            if not self.speak(gid):
                continue
            counter['n'] += 1
            self.count[gid] = counter
            self.last_post[gid] = time.time()

    def speak(self, gid):
        persona = self.ctx.get('persona')
        ctl = self.ctx.get('groupctl')
        # 主动消息与正常回复遵守同一群控：off 观察、mention 只回点名（主动消息不算点名）
        if ctl is not None and not group_mode_allows(ctl, gid, mention=False)[0]:
            return False
        if persona and (not persona.enabled or gid not in persona.active_groups()):
            return False
        profile = getattr(persona, 'behavior_profile', None)
        if profile is not None and profile.initiative == 'quiet':
            return False
        key = ('group', str(gid))
        if persona:
            begin = getattr(persona, 'begin_proactive', None)
            if callable(begin):
                if not begin(key, self.minutes_guard):
                    return False
            else:
                with persona._plock:
                    if (persona._closed or key in persona.pending or key in persona._inflight
                            or time.time() - persona.last_reply.get(key, 0) < self.minutes_guard):
                        return False
                    persona._inflight.add(key)
        try:
            return self._speak_reserved(gid, persona, ctl, key)
        finally:
            if persona:
                end = getattr(persona, 'end_proactive', None)
                if callable(end):
                    end(key)
                else:
                    with persona._plock:
                        persona._inflight.discard(key)
                        slot = persona.pending.get(key)
                        if slot and not persona._closed:
                            persona._arm_locked(key, slot, time.monotonic())

    @snapshot_method
    def _speak_reserved(self, gid, persona, ctl, key):
        seen = self.last_seen.get(gid)
        service = self.ctx.get('persona_card')
        if service is None and persona is None:
            return False
        prompt = persona.prompt if persona else service.card.prompt()
        messages = [{'role': 'system', 'content': prompt},
                    {'role': 'system', 'content': '群里安静了很久。你想随口说一句，'
                                                  '不超过 30 字，不要提“安静”“没人说话”，不要提问，像自言自语。'}]
        profile = getattr(persona, 'behavior_profile', None)
        if profile is not None:
            messages[-1]['content'] += profile.proactive_prompt() + '没有自然的话题就只输出 <SILENT>。'
        try:
            text = self.model_request(self.ctx.get('llm'), messages,
                                      temperature=1.0, max_tokens=120, kind='proactive')
        except TaskBusy as error:
            self.logger.info('冒泡生成模型繁忙，跳过（%s）', error.reason)
            return
        except Exception as error:
            self.logger.warning('冒泡生成失败: %s', error)
            return
        if not text or delivery.is_silence_marker(text):
            return False
        guard = self.ctx.get('guard')
        if guard is not None:
            text = guard.sanitize(text)
        payload = {'kind': 'group', 'group_id': gid}
        ok, hits = outbound_check(self.ctx, payload, text)
        if not ok:
            self.logger.warning('冒泡命中安全策略，未发送: %s', hits)
            return False
        quality_key = 'group:%s' % gid
        ok, why = quality_check(self.ctx, quality_key, text)
        if not ok:
            self.logger.info('冒泡被守卫拦下（%s）: %s', why, text[:30])
            return False
        if self.last_seen.get(gid) != seen:
            return False
        if ctl is not None and not group_mode_allows(ctl, gid, mention=False)[0]:
            return False
        if persona:
            check = getattr(persona, 'can_speak_proactive', None)
            if callable(check):
                if not check(key, gid):
                    return False
            else:
                with persona._plock:
                    if persona._closed or not persona.enabled or key in persona.pending or gid not in persona.active_groups():
                        return False
        result = delivery.send(self.ctx, payload, text)
        state = result.get('delivery')
        if state == 'rejected' and result.get('reason') == 'silent':
            return False
        if state == 'simulated':
            self.logger.info('影子模式：冒泡未真实发送')
            return False
        if state != 'confirmed':
            self.logger.warning('冒泡未确认发送（%s，%s）', state, result.get('reason') or '')
            return False
        # 仅确认送达后提交质量近期状态与会话状态。
        quality_commit(self.ctx, quality_key, text)
        if persona:
            persona.last_reply[key] = time.time()
            persona.last_bot[key] = time.time()
            persona.last_partner.pop(key, None)
            persona.cognition.finish(key, {}, {}, 'proactive', text)
        memory = self.ctx.get('memory')
        if memory is not None:
            try:
                if getattr(memory, 'backend', None) == 'sqlite':
                    from plugins.memory.eligibility import SourcePermit, POLICY_VERSION, PERM_ARCHIVE, PERM_RECALL
                    import uuid
                    permit = SourcePermit('proactive:' + uuid.uuid4().hex, 'group', str(gid),
                                          str(self.cfg('onebot.self_id') or ''), 'assistant_reply',
                                          POLICY_VERSION, 0, PERM_ARCHIVE | PERM_RECALL)
                    memory.remember('group', gid, 'assistant', text, permit=permit)
                else:
                    memory.remember('group', gid, 'assistant', text)
            except Exception:
                self.logger.exception('冒泡已发送，但记忆写入失败')
        try:
            self.ctx.bus.emit('reply', {'payload': payload, 'text': text, 'why': 'proactive'})
        except Exception:
            self.logger.warning('冒泡送达事件广播失败', exc_info=True)
        self.logger.info('主动冒泡 群 %s: %s', gid, text[:40])
        return True


PLUGIN = ProactivePlugin
