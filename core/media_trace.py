# -*- coding: utf-8 -*-
"""媒体链路结构化追踪。

只输出白名单字段（编号、枚举、计数、耗时），绝不输出消息正文、URL、
文件标识、base64、模型原文、昵称、QQ/群号、异常正文或凭据。
"""
import contextlib
import contextvars
import logging
import re
import secrets
import time

LOGGER_NAME = 'ciallo.media'
logger = logging.getLogger(LOGGER_NAME)

# Each stage accepts only these fields, in this order.
STAGE_FIELDS = {
    'received': ('event', 'kind', 'types', 'images', 'forwards', 'quoted', 'status', 'reason'),
    'normalized': ('event', 'kind', 'images', 'quoted_images', 'forwards',
                   'quoted_forwards', 'quoted', 'sources', 'status', 'reason'),
    'decision': ('event', 'turn', 'events', 'enter', 'reason', 'why'),
    'attached': ('turn', 'events', 'images', 'quoted', 'forward', 'recent', 'total'),
    'forward': ('turn', 'event', 'kind', 'status', 'result', 'nodes', 'images',
                'depth', 'calls', 'ms', 'error'),
    'download': ('turn', 'event', 'source', 'status', 'media', 'size', 'ms', 'error'),
    'vision': ('turn', 'event', 'source', 'attempt', 'attempts', 'status',
               'reason', 'parse', 'ms', 'error'),
    'context': ('turn', 'events', 'collected', 'kept', 'omitted', 'dropped',
                'chars', 'status', 'reason'),
    'budget': ('turn', 'events', 'kind', 'status', 'reason', 'budget', 'reserve',
               'before', 'after', 'trimmed', 'dropped', 'tools', 'tool_calls',
               'paid', 'kept', 'omitted', 'chars', 'records', 'images', 'clipped'),
    'reply': ('turn', 'events', 'generated', 'sent', 'fallback', 'status', 'reason'),
    'resolved': ('event', 'turn', 'source', 'media', 'nodes', 'images', 'ok',
                 'unread', 'archive', 'status'),
}

_ID_RE = re.compile(r'^[et][0-9a-f]{6,16}$')
_EVENTS_RE = re.compile(r'^(?:[et][0-9a-f]{6,16})(?:,[et][0-9a-f]{6,16}){0,15}$')
_ENUM_RE = re.compile(r'^[A-Za-z0-9_.-]{1,32}$')
_LIST_RE = re.compile(r'^[A-Za-z0-9_.-]{1,32}(?:,[A-Za-z0-9_.-]{1,32}){0,15}$')

_CTX = contextvars.ContextVar('media_trace_ctx', default=None)


def new_event_id():
    return 'e' + secrets.token_hex(4)


def new_turn_id():
    return 't' + secrets.token_hex(4)


def elapsed_ms(started):
    try:
        return max(0, int((time.monotonic() - float(started)) * 1000))
    except (TypeError, ValueError):
        return 0


def _candidate(event_id=None, turn_id=None):
    current = dict(_CTX.get() or {})
    if event_id:
        current['event'] = event_id
    if turn_id:
        current['turn'] = turn_id
    return current


@contextlib.contextmanager
def trace_scope(event_id=None, turn_id=None):
    token = _CTX.set(_candidate(event_id, turn_id))
    try:
        yield
    finally:
        _CTX.reset(token)


def bind(event_id=None, turn_id=None):
    return _CTX.set(_candidate(event_id, turn_id))


def reset(token):
    _CTX.reset(token)


_TURN_RE = re.compile(r'^t[0-9a-f]{6,16}$')


def current_turn():
    """当前上下文绑定的合法 turn 编号（只接受 t 开头）；没有或非法时返回 None。"""
    ctx = _CTX.get() or {}
    value = ctx.get('turn')
    if isinstance(value, str) and _TURN_RE.match(value):
        return value
    return None


def event_ids(items):
    """Collect trace event ids from a payload / batch, preserving order."""
    if isinstance(items, dict):
        items = [items]
    out = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        value = item.get('_event_id')
        if isinstance(value, str) and _ID_RE.match(value) and value not in out:
            out.append(value)
        batch = item.get('batch')
        if isinstance(batch, list):
            for inner in batch[:16]:
                if not isinstance(inner, dict):
                    continue
                inner_id = inner.get('_event_id')
                if isinstance(inner_id, str) and _ID_RE.match(inner_id) and inner_id not in out:
                    out.append(inner_id)
        if len(out) >= 12:
            break
    return out


def _clean(key, value):
    if key in ('event', 'turn'):
        if isinstance(value, str) and _ID_RE.match(value):
            return value
        return None
    if key == 'events':
        if isinstance(value, (list, tuple)):
            value = ','.join(str(v) for v in value if isinstance(v, str) and _ID_RE.match(v))
        if isinstance(value, str) and _EVENTS_RE.match(value):
            return value
        return 'none'
    if key in ('sources', 'types', 'media', 'source'):
        if isinstance(value, (list, tuple)):
            value = ','.join(str(v) for v in value if isinstance(v, str) and _ENUM_RE.match(v))
        if isinstance(value, str) and (not value or _LIST_RE.match(value)):
            return value
        return 'unknown'
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, int):
        if abs(value) > 10 ** 12:
            return None
        return str(value)
    if isinstance(value, float):
        return '%.3f' % value if abs(value) < 10 ** 9 else None
    if isinstance(value, str):
        if not value:
            return None
        return value if _ENUM_RE.match(value) else 'invalid'
    return None


def trace(stage, **fields):
    allowed = STAGE_FIELDS.get(stage)
    if allowed is None:
        return
    ctx = _CTX.get() or {}
    parts = []
    for key in allowed:
        value = fields.get(key)
        if value is None and key in ('event', 'turn'):
            value = ctx.get(key)
        if value is None:
            continue
        cleaned = _clean(key, value)
        if cleaned is None:
            continue
        parts.append('%s=%s' % (key, cleaned))
    logger.info('media.%s%s', stage, (' ' + ' '.join(parts)) if parts else '')
