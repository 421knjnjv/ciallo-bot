# -*- coding: utf-8 -*-
"""合批与延迟调度：攒消息、合并同一说话人、管理延迟定时器。

从 persona/__init__.py 提取的第一批纯逻辑（V10 F2-01）。插件实例把状态
（pending/_timers/_plock 等）挂在自身上，本模块只提供清晰的输入输出：
  · merge_items     —— 合并一批消息，选出回复锚点
  · BatchingMixin   —— 延迟调度、重试、清理与诊断统计
"""
import threading
import time

from core import media_trace

from .social import ACK, addressed_elsewhere, audience_key, OTHER_BOT_NAMES


def merge_items(items, mentioned, is_mention, named_other, logger=None,
                names=(), other_names=(), self_id=''):
    """没被点名时只合并同一说话人的连续消息；被点名时保留整批上下文。"""
    called = any(item.get('at_me') or mentioned(item.get('text')) for item in items)
    if called:
        keep = list(items)
    else:
        tail_uid = str(items[-1].get('user_id') or '')
        keep = []
        for item in reversed(items):
            if str(item.get('user_id') or '') == tail_uid:
                keep.append(item)
            else:
                break
        keep.reverse()
    dropped = len(items) - len(keep)
    if dropped and logger is not None:
        logger.info('合并时丢弃 %d 条不同说话人的消息', dropped)
    # Answer the last explicitly addressed speaker, unless that same speaker
    # continued their thought. Other users' messages remain context only.
    anchor = len(keep) - 1
    if called:
        anchor = max(i for i, item in enumerate(keep) if is_mention(item))
        uid = str(keep[anchor].get('user_id') or '')
        for i in range(anchor + 1, len(keep)):
            if str(keep[i].get("user_id") or "") == uid:
                if addressed_elsewhere(keep[i]) or named_other(keep[i].get("text")):
                    break
                anchor = i
    # A trailing acknowledgement is context, not a replacement for a
    # substantive question in the same batch. Do not cross speakers,
    # explicit addresses or an explicit mention when searching backwards.
    uid = str(keep[anchor].get('user_id') or '')
    while anchor > 0:
        current, prior = keep[anchor], keep[anchor - 1]
        if (not ACK.fullmatch(str(current.get('text') or '').strip())
                or current.get('images') or current.get('forwards') or is_mention(current)
                or addressed_elsewhere(current) or addressed_elsewhere(prior)
                or named_other(prior.get('text'))
                or str(prior.get('user_id') or '') != uid):
            break
        anchor -= 1
    base = dict(keep[anchor])
    base['_reply_anchor'] = anchor
    texts = [str(item.get('text') or '').strip() for item in keep]
    base['batch'] = keep
    base['text'] = chr(10).join(t for t in texts if t)
    images = []
    metas = []
    for item in keep:
        images.extend(item.get('images') or [])
        metas.extend(item.get('image_meta') or [])
    if images:
        base['images'] = images
    if metas:
        base['image_meta'] = metas
    base['forwards'] = [ref for item in keep if str(item.get('user_id') or '') == uid for ref in (item.get('forwards') or [])]
    base['at_me'] = any(item.get('at_me') for item in keep)
    base['injection'] = any(item.get('injection') for item in keep)
    # 受话人继承：同一发言者连续消息沿用最近明确受话人；换题/点名新对象/超时解除。
    # 优先保留锚点消息在 record_incoming 阶段已经算好的受话人，不要用空名单重算。
    anchor_item = keep[base['_reply_anchor']]
    for field in ('_last_audience', '_audience_now', '_audience', '_audience_elsewhere', '_other_bot'):
        if field in anchor_item:
            base[field] = anchor_item[field]
    if '_audience' not in base and '_last_audience' in base and '_audience_now' in base:
        target, inherited = audience_key(
            dict(anchor_item, _last_audience=base.get('_last_audience'),
                 _audience_now=base.get('_audience_now')),
            str(anchor_item.get('self_id') or self_id or ''),
            names=names, other_names=other_names)
        base['_audience'] = target
        base['_audience_elsewhere'] = bool(inherited and target and target != 'me')
    elif '_audience_elsewhere' not in base:
        base['_audience_elsewhere'] = False
    return base


class BatchingMixin:
    """延迟回复调度。宿主（PersonaPlugin）提供状态与少量基础方法。"""

    def _init_batching(self):
        self.pending = {}
        self._timers = {}
        self._plock = threading.Lock()
        self._inflight = set()
        self._closed = False
        self._timer_deferred = 0
        self._timer_retries = {}
        self._timer_max_retries = 60
        self._timer_dropped = 0
        self._timer_dispatch_rejected = 0
        self._timer_retry_exhausted = 0
        self._timer_retry_rejected = 0

    def _schedule(self, payload):
        """先攒一下再回：真人不会在对方半句话时抢答。

        同一会话连着来的几条会合成一次回复；被 @ / 叫名字时等得短一点，
        但从第一条算起的总等待不超过 max_delay，免得等太久像掉线。
        """
        key = self._conv_key(payload)
        now = time.monotonic()
        with self._plock:
            if self._closed:
                return None
            slot = self.pending.get(key)
            if slot is None:
                slot = {'items': [], 'first': now, 'turn_id': media_trace.new_turn_id()}
                self.pending[key] = slot
            payload['_turn_id'] = slot['turn_id']
            slot['items'].append(payload)
            # Preserve the latest explicit mention even if the queue overflows.
            if len(slot['items']) > self.batch_limit:
                items = slot['items']
                anchor = next((i for i in range(len(items)-1, -1, -1)
                               if self._is_mention(items[i])), -1)
                del items[1 if anchor == 0 and len(items) > 1 else 0]
            if key not in self._inflight:
                self._arm_locked(key, slot, now)
        self._msg_bump('batched')
        return None

    def _timer_context(self):
        """保存原始任务上下文快照，延迟登记/退避重试显式复用。"""
        mgr = self.tasks_manager() if hasattr(self, 'tasks_manager') else None
        if mgr is not None:
            try:
                return mgr.capture()
            except Exception:
                pass
        try:
            from core import taskctx
            return taskctx.capture()
        except Exception:
            return None

    def _drop_pending_locked(self, key, generation, reason):
        """仅允许在 _plock 内调用：清理失效等待项并记固定枚举降级统计。"""
        slot = self.pending.get(key)
        if slot is None:
            return False
        if slot.get('token') is not generation:
            return False
        self.pending.pop(key, None)
        timer = self._timers.pop(key, None)
        retry = self._timer_retries.pop(key, None)
        if timer is not None:
            timer.cancel()
        if retry is not None:
            retry.cancel()
        self._timer_dropped += 1
        if reason == 'retry_exhausted':
            self._timer_retry_exhausted += 1
        elif reason == 'retry_full':
            self._timer_retry_rejected += 1
        self.logger.warning('延迟回复已降级丢弃（原因=%s，累计=%d）',
                            reason, self._timer_dropped)
        return True

    def _arm_locked(self, key, slot, now):
        mention = any(self._is_mention(item) for item in slot['items'])
        base = self.mention_delay if mention else self.reply_delay
        due = min(now + base, slot['first'] + self.max_delay)
        timer = self._timers.get(key)
        if timer is not None:
            timer.cancel()
        retry_timer = self._timer_retries.pop(key, None)
        if retry_timer is not None:
            retry_timer.cancel()
        token = object()
        slot['token'] = token
        slot['_ctx'] = self._timer_context()
        slot['_attempt'] = 0
        # 同一会话只保留一个延迟任务；高并发会话不无限增加线程（V10 F1-01）。
        timer = self.schedule_task(max(0.05, due - now), self._flush_safe,
                                   key, token, lane='short', context=slot.get('_ctx'),
                                   on_reject=lambda reason: self._on_timer_rejected(
                                       key, token, 0, reason))
        if timer is None:
            # 延迟调度满载：保留 token，登记短延迟退避重试（独立兜底槽位），
            # 不因高峰丢消息；仍记录明确统计与告警，重试有上限。
            self._timers.pop(key, None)
            self._timer_deferred += 1
            self.logger.warning('延迟调度满载，会话稍后重试（累计降级 %d 次）',
                                self._timer_deferred)
            self._arm_retry(key, token, 0)
            return
        self._timers[key] = timer
        self._timer_retries.pop(key, None)

    def _arm_retry(self, key, generation, attempt=0):
        """主延迟槽位满载时的有界退避重试；满额/耗尽时明确丢弃并清理等待项。"""
        if attempt >= self._timer_max_retries:
            self._drop_pending_locked(key, generation, 'retry_exhausted')
            return
        slot = self.pending.get(key)
        ctx = slot.get('_ctx') if isinstance(slot, dict) else None
        next_attempt = attempt + 1
        retry = self.schedule_task(0.25, self._retry_arm, key, generation, next_attempt,
                                   lane='short', context=ctx, retry=True,
                                   on_reject=lambda reason: self._on_timer_rejected(
                                       key, generation, next_attempt, reason))
        if retry is None:
            self._drop_pending_locked(key, generation, 'retry_full')
            return
        self._timer_retries[key] = retry

    def _retry_arm(self, key, token, attempt):
        with self._plock:
            if self._closed:
                return
            slot = self.pending.get(key)
            if not slot or slot.get('token') is not token or key in self._inflight:
                return
            self._timer_retries.pop(key, None)
            now = time.monotonic()
            mention = any(self._is_mention(item) for item in slot['items'])
            base = self.mention_delay if mention else self.reply_delay
            due = min(now + base, slot['first'] + self.max_delay)
            ctx = slot.get('_ctx')
            timer = self.schedule_task(max(0.05, due - now), self._flush_safe,
                                       key, token, lane='short', context=ctx,
                                       on_reject=lambda reason: self._on_timer_rejected(
                                           key, token, attempt, reason))
            if timer is None:
                self._timers.pop(key, None)
                self._timer_deferred += 1
                self._arm_retry(key, token, attempt)
                return
            self._timers[key] = timer

    def _on_timer_rejected(self, key, generation, attempt, reason):
        """定时器到期回调被 short 队列拒绝：在调度线程执行轻量清理/重试。"""
        with self._plock:
            if self._closed:
                return
            slot = self.pending.get(key)
            if not slot or slot.get('token') is not generation:
                return
            if key in self._inflight:
                return
            self._timers.pop(key, None)
            self._timer_retries.pop(key, None)
            self._timer_dispatch_rejected += 1
            if reason in ('closed', 'stopped'):
                self._drop_pending_locked(key, generation, 'closed')
                return
            self._arm_retry(key, generation, attempt)

    def _flush_safe(self, key, token):
        with self._plock:
            slot = self.pending.get(key)
            if self._closed or key in self._inflight or not slot or slot.get('token') is not token:
                return
            slot['media_cutoff'] = max(
                (m['_media_seq'] for m in slot['items'] if isinstance(m.get('_media_seq'), int)),
                default=getattr(self, '_media_seq', 0))
            self.pending.pop(key, None)
            timer = self._timers.pop(key, None)
            retry = self._timer_retries.pop(key, None)
            if timer is not None:
                timer.cancel()
            if retry is not None:
                retry.cancel()
            self._inflight.add(key)
        try:
            self._flush(key, slot)
        except Exception as error:
            self.logger.error('攒话回复失败（%s）', type(error).__name__)
        finally:
            with self._plock:
                self._inflight.discard(key)
                slot = self.pending.get(key)
                if slot and not self._closed:
                    self._arm_locked(key, slot, time.monotonic())

    def _flush(self, key, slot):
        if not slot or not slot.get('items') or not self.enabled:
            return None
        items = slot['items']
        turn = slot.get('turn_id') or media_trace.new_turn_id()
        token = media_trace.bind(turn_id=turn)
        try:
            return self._flush_turn(key, slot, items, turn)
        finally:
            media_trace.reset(token)

    def _batching_diagnostics(self):
        """在 _plock 内调用：返回排队与定时器计数。"""
        active_sessions = len(self._inflight)
        pending_sessions = len(self.pending)
        pending_items = sum(len(slot.get('items') or [])
                            for slot in self.pending.values() if isinstance(slot, dict))
        timers = {
            'scheduled': len(self._timers),
            'retries': len(self._timer_retries),
            'deferred': int(getattr(self, '_timer_deferred', 0)),
            'dropped': int(getattr(self, '_timer_dropped', 0)),
            'dispatch_rejected': int(getattr(self, '_timer_dispatch_rejected', 0)),
            'retry_exhausted': int(getattr(self, '_timer_retry_exhausted', 0)),
            'retry_rejected': int(getattr(self, '_timer_retry_rejected', 0)),
        }
        return active_sessions, pending_sessions, pending_items, timers

    # 公开会话占用接口（proactive 使用）
    def begin_proactive(self, key, min_gap=0):
        """原子检查并登记主动发言占用；有排队/在途/冷却或已关闭时返回 False。"""
        with self._plock:
            if (self._closed or key in self.pending or key in self._inflight
                    or time.time() - self.last_reply.get(key, 0) < min_gap):
                return False
            self._inflight.add(key)
            return True

    def end_proactive(self, key):
        """释放主动发言占用，并重新武装期间新到的排队消息。"""
        with self._plock:
            self._inflight.discard(key)
            slot = self.pending.get(key)
            if slot and not self._closed:
                self._arm_locked(key, slot, time.monotonic())

    def can_speak_proactive(self, key, gid):
        """主动消息发送前复核：未关闭、启用、群仍启用且无新排队。"""
        with self._plock:
            return not (self._closed or not self.enabled or key in self.pending
                        or gid not in self.active_groups())
