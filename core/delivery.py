# -*- coding: utf-8 -*-
"""统一发送确认与外部操作结果契约（F0-05）。

所有真实外发（OneBot 发消息、表情、通知、提醒、早报、自动评审、服务器操作、
管理操作）统一经过这里，返回五态之一：

    confirmed  网关/通道明确确认成功，才允许提交已送达状态
    rejected   明确拒绝或失败，可按业务做有限重试
    unknown    结果未知（超时/空响应等），不得自动重发，避免重复消息
    queued     网关异步受理，尚未确认送达，不记为已送达
    simulated  影子模式模拟，未发生真实外发，单独记录

兼容旧调用：旧式 sender 返回 None/True 视为 confirmed；旧结果里的 status
字段保留（ok/failed/async/...），新判定统一看 delivery。
"""
import json
import re
import socket
import threading
import time
import urllib.error

from .redact import redact

STATUSES = ('confirmed', 'rejected', 'unknown', 'queued', 'simulated')
_DIAG_ATTR = '_delivery_diagnostics'
_DIAG_LOCK = threading.Lock()
_LONG_DIGITS = re.compile(r'\d{5,12}')
DELIVERED = 'confirmed'
STATUS_MAP = {
    'confirmed': 'ok',
    'rejected': 'failed',
    'unknown': 'unknown',
    'queued': 'async',
    'simulated': 'simulated',
}


def make(delivery='confirmed', **fields):
    """构造统一结果字典。"""
    if delivery not in STATUSES:
        delivery = 'unknown'
    status = fields.pop('status', None) or STATUS_MAP[delivery]
    out = {
        'status': status,
        'delivery': delivery,
        'confirmed': delivery == 'confirmed',
        'simulated': delivery == 'simulated',
        'retcode': fields.pop('retcode', 0),
        'message_id': fields.pop('message_id', None),
        'reason': fields.pop('reason', '') or '',
    }
    for key in ('wording', 'data', 'raw', 'action', 'exception'):
        if key in fields:
            out[key] = fields.pop(key)
    out.update(fields)
    return out


def _retcode(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _message_id(raw):
    if not isinstance(raw, dict):
        return None
    data = raw.get('data')
    if isinstance(data, dict) and data.get('message_id') is not None:
        return data.get('message_id')
    if raw.get('message_id') is not None:
        return raw.get('message_id')
    return None


def _from_dict(raw):
    status = str(raw.get('status') or '').lower()
    code = _retcode(raw.get('retcode'))
    reason = str(raw.get('wording') or raw.get('message') or '')
    if status in ('failed', 'error', 'rejected'):
        return make('rejected', status='failed', retcode=code if code is not None else 1,
                    reason=reason or 'gateway_failed', raw=raw,
                    data=raw.get('data') if 'data' in raw else None)
    if status == 'simulated':
        return make('simulated', status='simulated', retcode=code or 0,
                    reason=reason or 'shadow', raw=raw,
                    data=raw.get('data') if 'data' in raw else None)
    if status in ('async', 'queued'):
        return make('queued', status='async', retcode=code or 0,
                    reason=reason or 'async', raw=raw,
                    data=raw.get('data') if 'data' in raw else None)
    if code is not None and code != 0:
        return make('rejected', status='failed', retcode=code,
                    reason=reason or 'retcode', raw=raw,
                    data=raw.get('data') if 'data' in raw else None)
    if status in ('ok', 'success', 'confirmed'):
        return make('confirmed', status='ok', retcode=code if code is not None else 0,
                    message_id=_message_id(raw), raw=raw,
                    data=raw.get('data') if 'data' in raw else None)
    if not raw:
        return make('unknown', reason='empty', raw=raw)
    if code == 0:
        return make('confirmed', status='ok', retcode=0,
                    message_id=_message_id(raw), raw=raw,
                    data=raw.get('data') if 'data' in raw else None)
    if 'data' in raw:
        return make('confirmed', status='ok', retcode=code if code is not None else 0,
                    message_id=_message_id(raw), raw=raw,
                    data=raw.get('data'))
    return make('unknown', reason='unrecognized', raw=raw)


def classify_gateway(raw):
    """把 OneBot 网关原始返回归一成统一结果。空响应/超时是 unknown。"""
    if raw is None:
        return make('unknown', reason='empty', raw=raw)
    if isinstance(raw, str):
        if not raw.strip():
            return make('unknown', reason='empty', raw=raw)
        return make('unknown', reason='invalid_response', raw=raw)
    if isinstance(raw, (list, tuple)):
        if not raw:
            return make('unknown', reason='empty', raw=raw)
        return make('unknown', reason='invalid_response', raw=raw)
    if raw is True:
        return make('confirmed', reason='legacy')
    if raw is False:
        return make('rejected', reason='false')
    if isinstance(raw, dict):
        return _from_dict(raw)
    return make('unknown', reason='invalid_response', raw=raw)


def normalize_result(raw):
    """把 sender 返回值归一成统一结果；兼容旧 sender 的 None/True。"""
    if isinstance(raw, dict):
        delivery = raw.get('delivery')
        if delivery in STATUSES:
            out = dict(raw)
            out.setdefault('status', STATUS_MAP[delivery])
            out['delivery'] = delivery
            out['confirmed'] = delivery == 'confirmed'
            out['simulated'] = delivery == 'simulated'
            out.setdefault('retcode', 0)
            out.setdefault('message_id', None)
            out.setdefault('reason', '')
            return out
        return _from_dict(raw)
    if raw is None:
        return make('confirmed', reason='legacy')
    if raw is True:
        return make('confirmed', reason='legacy')
    if raw is False:
        return make('rejected', reason='false')
    return make('unknown', reason='invalid_response', raw=raw)


def classify_exception(error):
    """异常归一：超时/中断可能已送达 -> unknown；明确本地失败 -> rejected。"""
    if isinstance(error, (TimeoutError, socket.timeout)):
        return make('unknown', reason='timeout', exception=type(error).__name__)
    if isinstance(error, json.JSONDecodeError):
        return make('unknown', reason='invalid_response', exception=type(error).__name__)
    if isinstance(error, urllib.error.HTTPError):
        return make('rejected', reason='http_%s' % getattr(error, 'code', 'error'),
                    exception=type(error).__name__)
    if isinstance(error, urllib.error.URLError):
        cause = getattr(error, 'reason', None)
        if isinstance(cause, (TimeoutError, socket.timeout)) or 'timed out' in str(cause).lower():
            return make('unknown', reason='timeout', exception=type(error).__name__)
        return make('rejected', reason='network_error', exception=type(error).__name__)
    return make('rejected', reason='error', exception=type(error).__name__)


def _empty_stats():
    return {
        'counts': {status: 0 for status in STATUSES},
        'by_channel': {},
        'total': 0,
        'last_failure': None,
        'last_success_at': 0,
    }


def _get_stats_bucket(ctx, create=False):
    if ctx is None:
        return None
    bucket = getattr(ctx, _DIAG_ATTR, None)
    if isinstance(bucket, dict):
        return bucket
    if not create:
        return None
    bucket = _empty_stats()
    try:
        setattr(ctx, _DIAG_ATTR, bucket)
    except Exception:
        return None
    return bucket


def _safe_reason(value):
    """发送失败原因只保留脱敏文本，额外遮蔽数字 ID，避免网关回包带出群号/QQ。"""
    text = redact(str(value or ''))
    return _LONG_DIGITS.sub('***', text)[:60]


def record_result(ctx, result, channel='send'):
    """把一次发送/外部调用结果计入诊断统计（只记枚举/计数，不记正文与目标）。"""
    bucket = _get_stats_bucket(ctx, create=True)
    if bucket is None:
        return
    raw = result if isinstance(result, dict) else {}
    status = raw.get('delivery')
    if status not in STATUSES:
        status = 'unknown'
    reason = _safe_reason(raw.get('reason'))
    action = redact(str(raw.get('action') or channel))[:40]
    with _DIAG_LOCK:
        bucket['counts'][status] = int(bucket['counts'].get(status, 0)) + 1
        bucket['total'] = int(bucket.get('total', 0)) + 1
        by_channel = bucket.setdefault('by_channel', {})
        chan = by_channel.setdefault(str(channel), {s: 0 for s in STATUSES})
        chan[status] = int(chan.get(status, 0)) + 1
        if status == 'confirmed':
            bucket['last_success_at'] = int(time.time())
        else:
            bucket['last_failure'] = {
                'delivery': status,
                'reason': reason or 'unknown',
                'action': action,
                'channel': str(channel),
                'at': int(time.time()),
            }


def stats(ctx):
    """返回当前上下文发送统计的只读副本。"""
    bucket = _get_stats_bucket(ctx, create=False)
    if bucket is None:
        return _empty_stats()
    with _DIAG_LOCK:
        data = json.loads(json.dumps(bucket))
    return data


def is_shadow(ctx):
    """是否影子模式：优先看 shadow 服务，其次看配置（配置开启即 fail-closed）。"""
    if ctx is None:
        return False
    try:
        service = ctx.get('shadow')
    except Exception:
        service = None
    if service is not None:
        active = getattr(service, 'active', None)
        if active is not None:
            return bool(active)
        return True
    try:
        return bool(ctx.config.get('shadow.enabled'))
    except Exception:
        return False


def record_simulated(ctx, kind='external', action='', payload=None, text=None, **fields):
    """记录一次被影子模式隔离的外部操作。"""
    if ctx is None:
        return
    try:
        service = ctx.get('shadow')
    except Exception:
        service = None
    recorder = getattr(service, 'record_external', None) if service is not None else None
    if not callable(recorder):
        return
    try:
        recorder(kind=kind, action=action, payload=payload, text=text, **fields)
    except Exception:
        pass


def is_silence_marker(text):
    """判断整条文本是否为模型的沉默标记（忽略大小写与首尾空白）。"""
    return isinstance(text, str) and text.strip().casefold() == '<silent>'


# 兼容旧调用名。
is_silent_marker = is_silence_marker


def send(ctx, payload, text, count_effective=True):
    """统一发送文本消息（调用方仍需自行做 outbound_check）。

    count_effective=False 用于同一轮回复的后续分段：仍逐条确认送达，
    但不重复计入“单次有效回复”统计（整轮只计一次）。
    """
    if is_silence_marker(text):
        result = make('rejected', reason='silent')
        record_result(ctx, result, channel='send')
        return result
    if is_shadow(ctx):
        record_simulated(ctx, kind='send', action='send', payload=payload, text=text)
        result = make('simulated', reason='shadow')
        record_result(ctx, result, channel='send')
        return result
    try:
        sender = ctx.get('sender')
    except Exception:
        sender = None
    if sender is None:
        result = make('rejected', reason='no_sender')
        record_result(ctx, result, channel='send')
        return result
    try:
        raw = sender(payload, text)
    except Exception as error:
        result = classify_exception(error)
        record_result(ctx, result, channel='send')
        return result
    result = normalize_result(raw)
    record_result(ctx, result, channel='send')
    if result.get('delivery') == 'confirmed' and count_effective:
        # 单次有效回复平均成本：所有经统一发送确认的真实文本回复都计入（V10 F1-03）。
        meter = getattr(ctx, 'meter', None)
        if meter is not None:
            try:
                meter.record_effective_reply()
            except Exception:
                pass
    return result


def call_external(ctx, action, payload=None, kind='gateway'):
    """统一外部/管理调用（OneBot API 等）：影子模式零真实调用。"""
    api_payload = payload if isinstance(payload, dict) else (payload or {})
    if is_shadow(ctx):
        record_simulated(ctx, kind=kind, action=action, payload=api_payload)
        result = make('simulated', reason='shadow', action=action)
        record_result(ctx, result, channel='external')
        return result
    try:
        onebot = ctx.get('onebot')
    except Exception:
        onebot = None
    if onebot is None:
        result = make('rejected', reason='no_onebot', action=action)
        record_result(ctx, result, channel='external')
        return result
    try:
        raw = onebot.call(action, api_payload)
    except Exception as error:
        result = classify_exception(error)
        result['action'] = action
        record_result(ctx, result, channel='external')
        return result
    result = classify_gateway(raw)
    result['action'] = action
    if isinstance(raw, dict) and 'data' in raw:
        result['data'] = raw.get('data')
    record_result(ctx, result, channel='external')
    return result


def raw_call_external(ctx, action, payload=None, kind='gateway_read'):
    """只读网关调用：影子模式下零真实调用并记录模拟，返回 (是否模拟, 原始结果)。"""
    api_payload = payload if isinstance(payload, dict) else (payload or {})
    if is_shadow(ctx):
        record_simulated(ctx, kind=kind, action=action, payload=api_payload)
        return True, None
    onebot = ctx.get('onebot') if hasattr(ctx, 'get') else None
    if onebot is None:
        return False, None
    return False, onebot.call(action, api_payload)


def retryable(result):
    """只有明确拒绝才允许业务层有限重试；未知/异步/模拟不自动重发。"""
    return isinstance(result, dict) and result.get('delivery') == 'rejected'
