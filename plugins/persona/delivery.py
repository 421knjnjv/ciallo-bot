# -*- coding: utf-8 -*-
"""发送与结果提交：调用底层发送、确认状态、提交质量/记忆/审核/表情。

从 persona/__init__.py 提取的第一批逻辑（V10 F2-01）。只处理“文本已经生成、
需要发出去并落账”的部分；生成与改写流程仍保留在 persona 入口。
"""
import time

from core import delivery
from core import media_trace
from core.policy import quality_commit

SEND_STATE_OUTCOME = {
    'rejected': 'send_failed',
    'unknown': 'send_unknown',
    'queued': 'send_queued',
}


def reset_reply_fields(payload):
    """清理上一轮遗留的回复结果字段，避免串到本轮。"""
    for name in ('_reply_outcome', '_sent_text', '_delivery_fallback',
                 '_delivered_message_id', '_reply_delivery',
                 '_review_snapshot', '_quote_message_id'):
        payload.pop(name, None)


def send_and_commit(host, payload, text, kind, key, quality_key, why=''):
    """发送回复并在确认送达后提交状态。返回最终回复文本或 None。"""
    if getattr(host, '_closed', False):
        return None
    result = delivery.send(host.ctx, payload, text)
    if getattr(host, '_closed', False):
        return None
    state = result.get('delivery')
    if state == 'rejected' and result.get('reason') == 'silent':
        payload['_reply_outcome'] = 'silent'
        return None
    if state == 'simulated':
        # 影子模式：只记录“本来会回什么”，不写已送达记忆/审核/冷却。
        payload["_reply_outcome"] = "simulated"
        payload['_reply_delivery'] = 'simulated'
        delivery.record_simulated(host.ctx, kind='reply', action='send',
                                  payload=payload, text=text)
        return None
    if state != 'confirmed':
        payload["_reply_outcome"] = SEND_STATE_OUTCOME.get(state, 'send_failed')
        payload['_reply_delivery'] = state or 'unknown'
        host.logger.error('发送未确认（%s，%s）', state, result.get('reason') or '')
        return None
    payload['_reply_delivery'] = 'confirmed'
    # 仅确认送达后提交质量近期状态（被拒/失败/模拟不污染守卫状态）。
    quality_commit(host.ctx, quality_key, text)
    host._msg_bump('replied')
    message_id = result.get('message_id')
    if message_id is None and isinstance(result.get('data'), dict):
        message_id = result['data'].get('message_id')
    if message_id is not None:
        payload['_delivered_message_id'] = message_id
    payload["_sent_text"] = text
    conv_key = host._conv_key(payload)
    host.last_bot[conv_key] = time.time()
    host.last_reply[conv_key] = time.time()
    if hasattr(host, "last_partner"):
        host.last_partner[conv_key] = (str(payload.get("user_id") or ""), time.time())
    emotion = host.ctx.get('emotion')
    if emotion is not None:
        emotion.finish_payload(payload, sent=True)
    reviews = host.ctx.get('reviews')
    if reviews is not None and not payload.get('_delivery_fallback'):
        try:
            snapshot = payload.get('_review_snapshot')
            if isinstance(snapshot, dict):
                snapshot = dict(snapshot, sent_text=text, delivered_message_id=str(message_id or ''))
            traces = payload.get('_exposure_traces')
            dkey = ('msg:%s:%s:%s' % (kind, key, message_id)) if message_id else None
            try:
                rid = reviews.record(payload, text, why=why, context=host._review_context(payload),
                                     snapshot=snapshot, traces=traces, delivery_key=dkey)
            except TypeError:
                rid = reviews.record(payload, text, why=why, context=host._review_context(payload),
                                     snapshot=snapshot)
            if rid:
                payload['_review_rid'] = rid
        except Exception as error:
            host.logger.warning('记录回复失败: %s', type(error).__name__)
    meme = host.ctx.get('meme')
    if meme is not None and not payload.get('_delivery_fallback'):
        try:
            raw_text = payload.get('text') or ''
            if kind == 'group':
                if any(k in raw_text for k in ('表情包', '斗图', '来点表情', '发个表情')):
                    meme.send(payload)
                else:
                    meme.maybe_send_group(payload, raw_text, text)
            else:
                meme.maybe_send(payload, raw_text, text)
        except Exception as error:
            host.logger.warning('发表情出错: %s', type(error).__name__)
    if getattr(host, '_closed', False):
        return None
    memory = host.ctx.get('memory')
    try:
        assist_permit = None
        try:
            from plugins.memory.eligibility import (
                PERM_ARCHIVE, PERM_RECALL, POLICY_VERSION, SourcePermit,
            )
            ev_id = str(message_id or ('reply:%s:%s:%.6f' % (kind, key, time.time())))
            assist_permit = SourcePermit(
                event_key=ev_id,
                session_kind=str(kind or ''),
                session_key=str(key or ''),
                actor_uid=str(payload.get('self_id') or ''),
                source_type='assistant_reply',
                policy_version=POLICY_VERSION,
                safety_flags=0,
                mask=PERM_ARCHIVE | PERM_RECALL,
            )
        except Exception:
            assist_permit = None
        try:
            memory.remember(kind, key, 'assistant', text,
                            uid=payload.get('self_id'), permit=assist_permit)
        except TypeError:
            memory.remember(kind, key, 'assistant', text, uid=payload.get('self_id'))
    except Exception:
        host.logger.exception('回复已发送，但记忆写入失败')
    payload.pop('_turn_policy', None)
    host.ctx.bus.emit('reply', {'payload': payload, 'text': text, 'why': why})
    return text


def finish_reply(host, payload, result):
    """一轮回复结束后的媒体追踪与认知/情绪反馈（不负责 contextvar 复位）。"""
    turn = payload.get('_turn_id') if isinstance(payload, dict) else None
    events = media_trace.event_ids(payload.get('batch') or [payload])
    generated = bool(result)
    sent = bool(payload.get("_sent_text") or result) and payload.get("_reply_outcome") not in (
        "generation_failed", "send_failed", "send_unknown", "send_queued",
        "simulated", "silent", "empty", "user_space")
    outcome = payload.get("_reply_outcome") or ""
    fallback = bool(payload.get("_delivery_fallback"))
    if sent:
        status, reason = 'sent', ('fallback' if fallback else None)
    elif outcome in ("generation_failed", "send_failed", "send_unknown", "send_queued"):
        status, reason = 'error', outcome
    elif outcome == 'simulated':
        status, reason = 'skipped', 'simulated'
    elif outcome == 'safety_blocked':
        status, reason = 'skipped', 'safety_blocked'
    elif outcome == 'user_space':
        status, reason = 'skipped', 'user_space'
    elif outcome == 'silent':
        status, reason = 'skipped', 'silent'
    elif outcome == 'busy':
        status, reason = 'skipped', 'busy'
    elif outcome == 'empty':
        status, reason = 'error', 'empty'
    else:
        status, reason = 'skipped', 'blocked'
    media_trace.trace('reply', turn=turn, events=events,
                      generated=generated, sent=sent, fallback=fallback,
                      status=status, reason=reason)
    payload.pop('_turn_policy', None)
    if getattr(host, '_closed', False):
        return
    try:
        cognition = getattr(host, "cognition", None)
        if cognition is not None:
            sent_text = payload.pop("_sent_text", None) or result
            cognition.finish(host._conv_key(payload), payload, payload.get("_cognition") or {},
                             "fallback_sent" if sent_text and payload.get("_delivery_fallback") else "sent" if sent_text else payload.get("_reply_outcome", "not_sent"), sent_text or "")
    except Exception:
        host.logger.exception("认知反馈失败")
    emotion = host.ctx.get('emotion')
    if emotion is not None and payload.get('_emotion_plan_key') is not None:
        emotion.finish_payload(payload, sent=False)
