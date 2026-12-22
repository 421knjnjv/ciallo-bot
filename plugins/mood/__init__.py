# -*- coding: utf-8 -*-
"""情绪插件：全局一份心情，按对话和时间缓慢漂移，注入到回复的提示词里。

它只影响**怎么说**（语气、长短、接不接话），不影响**是谁**：
身份、称呼、立场、安全规则都由 persona 决定，mood 排在最后且明确从属。

数据：`<app.data_dir>/mood.json`（全局，不分群）。
"""
import os
import threading
import time

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.policy import is_consumed


class MoodPlugin(Plugin):
    name = 'mood'
    description = '全局心情状态机'
    version = '0.1'

    def setup(self):
        from plugins.mood import core  # 同目录 core.py：纯逻辑，能脱离框架单测

        self.core = core
        conf = self.cfg('mood', {}) or {}
        self.file = state_path(self.ctx, conf.get('file'), 'mood.json')
        self.enabled = bool(conf.get('enabled', True))
        self.group_damping = bool(conf.get('group_damping', True))
        self._lock = threading.RLock()
        self._dirty = False

        with self._lock:
            self.state = core.load(self.file)
            # 一开始就把状态写一份：文件在，才看得到它长什么样（也方便手改）
            try:
                core.save(self.file, self.state)
            except Exception as error:
                self.logger.warning('初始状态落盘失败: %s', error)
        current = core.MOODS[self.state['current']]['label'] \
            if self.state['current'] in core.MOODS else self.state['current']
        self.logger.info('心情已加载：%s（%s）→ %s',
                         current, core.strength(self.state), self.file)

        if not self.enabled:
            self.logger.info('心情插件在配置里关着：只保留 /心情 查看，不做判定和注入')
            self.provide('mood', self)
            self.command('/心情', self.cmd_mood, scope='private')
            return

        self.provide('mood', self)
        # 比 persona(100) 早，比 blacklist(15)/observer(20)/guard(30) 晚：
        # 被拦掉、被无视的消息不参与打分。
        self.on('message', self.on_message, priority=90)
        self.command('/心情', self.cmd_mood, scope='private')
        self.every('tick', 60, self.tick)

    # ---------------------------------------------------------------- 事件
    def on_message(self, payload):
        if not payload:
            return None
        if is_consumed(payload):
            return None
        kind = payload.get('kind')
        if kind not in ('group', 'private'):
            return None
        text = (payload.get('text') or '').strip()
        if len(text) < 2:
            return None
        with self._lock:
            info = self.core.apply_message(self.state, text)
            self._dirty = True
            if info.get('distress'):
                self.logger.warning('命中痛苦信号「%s」：30 分钟内不演情绪（原文：%s）',
                                    info['distress'], info.get('snippet') or '')
            # 每条消息后都试一次切换 —— 单条最多推 4 分（< margin 5），
            # 所以一句话永远翻不了脸；真正的闸门是余量 + 15 分钟最短保持。
            try:
                moved = self.core.transition(self.state, 'user-message')
            except Exception as error:
                self.logger.warning('切换判定失败: %s', error)
                moved = None
            if moved and moved.get('switched'):
                self.logger.info('心情切换：%s → %s（消息累积）',
                                 self.label_of(moved.get('from')),
                                 self.label_of(moved.get('to')))
        return None

    def tick(self):
        """每 60 秒一次：到点就做周期判定，顺手把脏状态落盘。"""
        with self._lock:
            result = None
            try:
                result = self.core.periodic_if_due(self.state)
            except Exception as error:
                self.logger.warning('周期判定失败: %s', error)
            if result and result.get('switched'):
                self.logger.info('心情切换：%s → %s（%s）',
                                 self.label_of(result.get('from')),
                                 self.label_of(result.get('to')),
                                 result.get('reason') or 'periodic')
                self._dirty = True
            if self._dirty:
                self.flush()

    def flush(self):
        with self._lock:
            if not self._dirty:
                return
            try:
                self.core.save(self.file, self.state)
                self._dirty = False
            except Exception as error:
                self.logger.warning('心情落盘失败（下次再试）: %s', error)

    def teardown(self):
        try:
            self.flush()
        finally:
            super().teardown()

    # ---------------------------------------------------------------- 对外
    def label_of(self, mood_id):
        return (self.core.MOODS.get(mood_id) or {}).get('label', mood_id)

    def prompt_block(self, kind='group', is_owner=False):
        """给 persona 拼提示词用。任何异常都返回空串 —— 少一段心情，不能没有回复。"""
        if not self.enabled:
            return ''
        try:
            with self._lock:
                return self.core.render(self.state, kind=kind, is_owner=is_owner,
                                        group_damping=self.group_damping)
        except Exception as error:
            self.logger.warning('心情注入失败: %s', error)
            return ''

    def current(self):
        with self._lock:
            return self.core.blend_label(self.state), self.core.strength(self.state)

    def cmd_mood(self, payload, rest):
        action = (rest or '').strip()
        with self._lock:
            if action in ('历史', 'history'):
                history = (self.state.get('history') or [])[-10:]
                if not history:
                    return '还没换过心情。'
                lines = []
                for item in history:
                    when = time.strftime('%m-%d %H:%M',
                                         time.localtime((item.get('at') or 0) / 1000))
                    lines.append('%s %s → %s' % (when, self.label_of(item.get('from')),
                                                 self.label_of(item.get('to'))))
                return '\n'.join(lines)
            if action in ('重置', 'reset'):
                self.state = self.core.new_state()
                self._dirty = True
                self.flush()
                return '心情已重置为「%s」。' % self.core.blend_label(self.state)
            return self.core.describe(self.state)


PLUGIN = MoodPlugin
