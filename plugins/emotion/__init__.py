# -*- coding: utf-8 -*-
"""Host adapter for emotion-core v1.0.

The kernel owns appraisal, continuous state, relationship gates and D_t.
This adapter only translates OneBot payloads and exposes a fail-open prompt hook.
"""
import os
import threading
import time

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.policy import is_consumed
from .emotion import Engine, Event


class EmotionPlugin(Plugin):
    name = 'emotion'
    description = 'Emotion Core v1.0 宿主适配器'
    version = '1.0'

    def setup(self):
        conf = self.cfg('emotion', {}) or {}
        path = state_path(self.ctx, conf.get('file'), 'emotion-core.json')
        self.enabled = bool(conf.get('enabled', True))
        self._lock = threading.RLock()
        # Store observations on their original message, not in a global per-user map.
        self._instance = os.urandom(12).hex()
        bot_id = str(self.cfg('onebot.self_id') or 'bot')
        self.engine = Engine(
            clock=lambda: time.time() * 1000.0,
            store_path=path,
            bot_id=bot_id,
            p=float(conf.get('p') or 0.0),
        )
        self.provide('emotion', self)
        if self.enabled:
            # Run after blacklist/guard/observer filters, before persona schedules a reply.
            self.on('message', self.on_message, priority=90)
            self.every('persist', 60, self.persist)
        self.logger.info('Emotion Core v1.0 已加载（enabled=%s）: %s', self.enabled, path)

    @staticmethod
    def _channel(payload):
        kind = payload.get('kind')
        if kind == 'group':
            return 'group:%s' % str(payload.get('group_id') or 'unknown')
        return 'private:%s' % str(payload.get('user_id') or 'unknown')

    @staticmethod
    def _event(payload):
        kind = payload.get('kind')
        uid = payload.get('user_id')
        raw_at = payload.get('time', payload.get('timestamp'))
        try:
            at = float(raw_at) * 1000.0 if raw_at is not None else time.time() * 1000.0
        except (TypeError, ValueError):
            at = time.time() * 1000.0
        mentions = payload.get('mentions') or payload.get('at_users') or ()
        target = (payload.get('reply_user_id') or payload.get('reply_target'))
        chain = (payload.get('chain_id') or payload.get('reply_message_id') or payload.get('reply_to') or
                 payload.get('message_id'))
        return Event(
            channel=EmotionPlugin._channel(payload),
            author=str(uid or ''),
            text=str(payload.get('text') or ''),
            at=at,
            target=str(target) if target is not None else None,
            mentions=mentions,
            is_private=(kind == 'private'),
            topic=payload.get('topic_key') or payload.get('topic'),
            chain=str(chain) if chain is not None else None,
            mention_bot=bool(payload.get('at_me')),
            metadata_conflict=bool(payload.get('metadata_conflict')),
            meme_confirmed=bool(payload.get('meme_confirmed')),
        )

    def on_message(self, payload):
        if not self.enabled or not isinstance(payload, dict):
            return None
        if is_consumed(payload):
            return None
        if payload.get('kind') not in ('group', 'private'):
            return None
        persona = self.ctx.get('persona')
        if persona is not None:
            if not persona.enabled:
                return None
            if payload.get('kind') == 'group' and int(payload.get('group_id') or 0) not in persona.active_groups():
                return None
            if payload.get('kind') == 'private' and persona.owner and str(payload.get('user_id')) != str(persona.owner):
                return None
        if payload.get('self_id') and str(payload.get('self_id')) == str(payload.get('user_id')):
            return None
        if payload.get('_emotion_instance') == self._instance:
            return None
        event = self._event(payload)
        if len(event.text.strip()) < 1 or not event.author:
            return None
        try:
            with self._lock:
                # OneBot time has only second precision. Process live events in
                # arrival order to avoid losing stimuli after advance()/render().
                observation = self.engine.observe(event, now=time.time() * 1000.0)
                payload['_emotion_observation'] = observation.to_dict()
                payload['_emotion_instance'] = self._instance
        except Exception as error:
            self.logger.warning('Emotion Core observe 失败，降级普通语气: %s', error)
        return None

    def prompt_block(self, payload):
        """Build the current turn's D_t prompt; any adapter error fails open."""
        if not self.enabled or not isinstance(payload, dict):
            return ''
        try:
            batch = payload.get('batch') or [payload]
            anchor = payload.get('_reply_anchor')
            last = batch[anchor] if isinstance(anchor, int) and 0 <= anchor < len(batch) else batch[-1]
            event = self._event(last)
            with self._lock:
                previous = payload.get('_emotion_plan_key')
                if isinstance(previous, dict) and previous.get('instance') == self._instance:
                    return previous['plan'].get('prompt') or ''
                if last.get('_emotion_instance') != self._instance:
                    return ''
                observation = last.get('_emotion_observation')
                if not observation:
                    return ''
                plan = self.engine.render(observation, user=event.author, channel=event.channel)
                payload['_emotion_plan_key'] = {'instance': self._instance, 'plan': plan.to_dict()}
            return plan.prompt or ''
        except Exception as error:
            self.logger.warning('Emotion Core render 失败，降级普通语气: %s', error)
            return ''

    def finish_payload(self, payload, sent=True):
        if not isinstance(payload, dict):
            return
        from .emotion.schemas import Plan
        record = payload.pop('_emotion_plan_key', None)
        if not isinstance(record, dict) or record.get('instance') != self._instance:
            return
        try:
            with self._lock:
                self.engine.finish(Plan(**record['plan']), sent=sent)
        except Exception as error:
            self.logger.warning('Emotion Core finish 失败: %s', error)

    def permit(self, channel, user, operator, allowed=True, actor=None):
        """Explicit self-service authorization API; no admin impersonation."""
        with self._lock:
            if allowed:
                return self.engine.grant_permit(channel, str(user), operator, actor=str(actor or user))
            return self.engine.revoke_permit(channel, str(user), operator, actor=str(actor or user))

    def close_group(self, group_id, closed=True):
        with self._lock:
            return self.engine.close_group('group:%s' % str(group_id), closed=closed)

    def persist(self):
        try:
            with self._lock:
                self.engine.advance()
        except Exception as error:
            self.logger.warning('Emotion Core 定时持久化失败: %s', error)

    def teardown(self):
        try:
            self.persist()
        finally:
            super().teardown()


PLUGIN = EmotionPlugin
