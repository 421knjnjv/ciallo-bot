# -*- coding: utf-8 -*-
"""发送与结果提交：调用底层发送、确认状态、提交质量/记忆/审核/表情。

从 persona/__init__.py 提取的第一批逻辑（V10 F2-01）。只处理“文本已经生成、
需要发出去并落账”的部分；生成与改写流程仍保留在 persona 入口。
"""
import re
import time

from core import delivery
from core import media_trace
from core.policy import group_mode_allows, quality_commit

SEND_STATE_OUTCOME = {
    'rejected': 'send_failed',
    'unknown': 'send_unknown',
    'queued': 'send_queued',
}

_FENCE_LINE = re.compile(r'(?m)^[^\n]*```[^\n]*(?:\n|$)')
MAX_SEND_SEGMENTS = 32


def reset_reply_fields(payload):
    """清理上一轮遗留的回复结果字段，避免串到本轮。"""
    for name in ('_reply_outcome', '_sent_text', '_delivery_fallback',
                 '_delivered_message_id', '_delivered_message_ids',
                 '_reply_delivery', '_delivery_segments', '_delivery_failure',
                 '_review_snapshot', '_quote_message_id'):
        payload.pop(name, None)


def split_segments(text, limit):
    """按自然边界把长文本切成多条消息；保留原文每一字符，拼接等于原文。

    边界优先级：段落（空行）> 代码块围栏行/换行 > 句末标点 > 空格 > 硬切。
    单条不超过 limit。短文本原样返回单条。
    """
    body = str(text or '')
    try:
        limit = int(limit or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0 or len(body) <= limit:
        return [body] if body else []
    segments = []
    rest = body
    while len(rest) > limit:
        window = rest[:limit]
        min_cut = max(1, limit // 3)
        cut = 0
        # 1) 段落边界（空行）
        pos = window.rfind('\n\n')
        while pos > 0 and not cut:
            cand = pos + 2
            if cand >= min_cut:
                cut = cand
            else:
                pos = window.rfind('\n\n', 0, pos)
        # 2) 代码块围栏行（```）之后（只认完整换行结尾的围栏行）
        if not cut:
            fences = [match.end() for match in _FENCE_LINE.finditer(window)
                      if window[match.start():match.end()].endswith('\n')]
            fences = [end for end in fences if min_cut <= end <= limit and end < len(rest)]
            if fences:
                cut = fences[-1]
        # 3) 换行
        if not cut:
            pos = window.rfind('\n')
            while pos > 0 and not cut:
                cand = pos + 1
                if cand >= min_cut:
                    cut = cand
                else:
                    pos = window.rfind('\n', 0, pos)
        # 4) 句末标点 / 空格
        if not cut:
            for seps in ('。', '！', '？', '；', '. ', '! ', '? ', '; ', ' '):
                pos = window.rfind(seps)
                if pos > 0 and pos + len(seps) >= min_cut:
                    cut = pos + len(seps)
                    break
        if not cut:
            cut = limit
        segments.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        segments.append(rest)
    return segments


def _segment_limit(host):
    """单条消息上限：显式 send_segment_chars 优先，否则沿用 persona.message_chars。"""
    try:
        configured = int(getattr(host, 'send_segment_chars', 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    if configured > 0:
        return max(1, configured)
    try:
        return max(1, int(getattr(host, 'message_chars', 8000) or 8000))
    except (TypeError, ValueError):
        return 8000


def _message_id_of(result):
    message_id = result.get('message_id')
    if message_id is None and isinstance(result.get('data'), dict):
        message_id = result['data'].get('message_id')
    return message_id


def _send_allowed(host, payload, kind, key):
    """分段间复核现有群聊开关/任务状态；不扩大权限。"""
    if getattr(host, '_closed', False) or not getattr(host, 'enabled', True):
        return False
    if kind == 'group' and hasattr(host, 'groups'):
        try:
            if int(key or 0) not in host.active_groups():
                return False
            ctl = host.ctx.get('groupctl')
            mentioned = any(host._is_mention(x) for x in payload.get('batch') or [payload])
            allowed, _mode = group_mode_allows(ctl, key, mention=mentioned)
            return allowed
        except Exception as error:
            host.logger.warning('分段发送权限复核失败，停止发送: %s', type(error).__name__)
            return False
    return True


def send_and_commit(host, payload, text, kind, key, quality_key, why='', finish_reason=None):
    """逐段确认；完整回复或确认前缀仅提交一次，未确认部分不落账、不重发。"""
    if not _send_allowed(host, payload, kind, key):
        return None
    limit = _segment_limit(host)
    if finish_reason == 'length' and len(text) > limit * MAX_SEND_SEGMENTS:
        segments = None
    else:
        segments = split_segments(text, limit) if finish_reason == 'length' else [text]
        segments = segments or [text]
    if segments is None or len(segments) > MAX_SEND_SEGMENTS:
        payload['_reply_outcome'] = 'send_failed'
        payload['_reply_delivery'] = 'rejected'
        payload['_delivery_failure'] = 'segment_limit'
        host.logger.warning('分段数量超过硬上限（%d），未发送', MAX_SEND_SEGMENTS)
        return None

    message_ids = []
    confirmed = []
    failure = None
    for index, segment in enumerate(segments):
        if not _send_allowed(host, payload, kind, key):
            failure = 'disabled'
            break
        # 后续分段不重复引用同一条被回复消息，避免每段都带引用。
        send_payload = payload if index == 0 else dict(payload, _quote_message_id='')
        result = delivery.send(host.ctx, send_payload, segment, count_effective=(index == 0))
        state = result.get('delivery')
        if state == 'confirmed':
            confirmed.append(segment)
            mid = _message_id_of(result)
            if mid is not None:
                message_ids.append(mid)
            continue
        if state == 'simulated' and not confirmed:
            payload['_reply_outcome'] = 'simulated'
            payload['_reply_delivery'] = 'simulated'
            delivery.record_simulated(host.ctx, kind='reply', action='send',
                                      payload=payload, text=text)
            return None
        if state == 'rejected' and result.get('reason') == 'silent' and not confirmed:
            payload['_reply_outcome'] = 'silent'
            return None
        failure = state or 'unknown'
        if len(segments) > 1:
            host.logger.error('分段发送未确认（第 %d/%d 段，%s，%s），停止后续发送',
                              index + 1, len(segments), state, result.get('reason') or '')
        else:
            host.logger.error('发送未确认（%s，%s）', state, result.get('reason') or '')
        break

    partial = bool(confirmed) and len(confirmed) < len(segments)
    if len(segments) > 1:
        payload['_delivery_segments'] = {'sent': len(confirmed), 'total': len(segments)}
    if failure:
        payload['_delivery_failure'] = failure
        payload['_reply_outcome'] = SEND_STATE_OUTCOME.get(failure, 'send_failed')
        payload['_reply_delivery'] = 'partial' if partial else failure
        if not confirmed:
            return None
        text = ''.join(confirmed)
        host.logger.info('部分送达：%d/%d 条，停止=%s', len(confirmed), len(segments), failure)
    else:
        payload['_reply_delivery'] = 'confirmed'
        if len(segments) > 1:
            host.logger.info('分段发送完成：%d 条', len(segments))

    message_id = message_ids[0] if message_ids else None
    # 仅确认送达后提交质量近期状态（被拒/失败/模拟不污染守卫状态）。
    quality_commit(host.ctx, quality_key, text)
    host._msg_bump('partial_replies' if partial else 'replied')
    if message_id is not None:
        payload['_delivered_message_id'] = message_id
    if message_ids and len(segments) > 1:
        payload['_delivered_message_ids'] = list(message_ids)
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
            if partial:
                # 仅记录已确认前缀，禁用完整回复的曝光反馈，不把未发送原文写成审核结果。
                snapshot = {'sent_text': text, 'delivered_message_id': str(message_id or ''),
                            'delivered_message_ids': list(message_ids), 'delivery': 'partial',
                            'delivery_segments': dict(payload.get('_delivery_segments') or {}),
                            'delivery_failure': failure}
            elif isinstance(snapshot, dict):
                snapshot = dict(snapshot, sent_text=text, delivered_message_id=str(message_id or ''))
            traces = [] if partial else payload.get('_exposure_traces')
            review_why = ('%s:partial_delivery' % why).lstrip(':') if partial else why
            dkey = ('msg:%s:%s:%s' % (kind, key, message_id)) if message_id else None
            try:
                rid = reviews.record(payload, text, why=review_why, context=host._review_context(payload),
                                     snapshot=snapshot, traces=traces, delivery_key=dkey)
            except TypeError:
                rid = reviews.record(payload, text, why=review_why, context=host._review_context(payload),
                                     snapshot=snapshot)
            if rid:
                payload['_review_rid'] = rid
        except Exception as error:
            host.logger.warning('记录回复失败: %s', type(error).__name__)
    meme = host.ctx.get('meme')
    if (not partial and meme is not None and not payload.get('_delivery_fallback')
            and _send_allowed(host, payload, kind, key)):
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
    # 不触发依赖完整回复的自动学习等订阅者。部分已送达前缀已写入会话记忆与审核。
    if partial or getattr(host, '_closed', False):
        return None
    host.ctx.bus.emit('reply', {'payload': payload, 'text': text, 'why': why})
    return text


def finish_reply(host, payload, result):
    """一轮回复结束后的媒体追踪与认知/情绪反馈（不负责 contextvar 复位）。"""
    turn = payload.get('_turn_id') if isinstance(payload, dict) else None
    events = media_trace.event_ids(payload.get('batch') or [payload])
    partial = payload.get('_reply_delivery') == 'partial'
    generated = bool(result or payload.get('_sent_text'))
    sent = partial or (bool(payload.get("_sent_text") or result) and payload.get("_reply_outcome") not in (
        "generation_failed", "send_failed", "send_unknown", "send_queued",
        "simulated", "silent", "empty", "user_space"))
    outcome = payload.get("_reply_outcome") or ""
    fallback = bool(payload.get("_delivery_fallback"))
    if partial:
        status, reason = 'partial', payload.get('_delivery_failure') or 'unknown'
    elif sent:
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
