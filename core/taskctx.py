# -*- coding: utf-8 -*-
"""后台任务显式可信上下文：采集与恢复（V10 F1-01）。

新线程不会自动继承 ContextVar；任务提交时显式采集可信会话、操作主体、
外部资料标记与媒体追踪上下文，由后台线程在执行前恢复、执行后复位，
避免上下文丢失或跨任务复用错误。
"""
import contextvars

from . import media_trace
from .turn import actor, conversation, external

# 当前执行是否属于后台任务（模型并发额度据此分配，不给后台占满）。
background = contextvars.ContextVar('task_background', default=False)
# 当前任务所在 lane（同 lane 嵌套调用直接执行，避免等待死锁）。
current_lane = contextvars.ContextVar('task_lane', default='')


def capture():
    trace = None
    try:
        trace = dict(media_trace._CTX.get() or {})
    except Exception:
        trace = None
    return {
        'conversation': conversation.get(),
        'actor': actor.get(),
        'external': bool(external.get()),
        'background': bool(background.get()),
        'media_trace': trace,
    }


def run(context, fn, *args, **kwargs):
    """在显式上下文中执行 fn；返回 fn 结果，异常原样抛出。"""
    ctx = context if isinstance(context, dict) else {}
    conv_token = conversation.set(ctx.get('conversation'))
    actor_token = actor.set(ctx.get('actor'))
    ext_token = external.set(bool(ctx.get('external')))
    bg_token = background.set(bool(ctx.get('background')))
    lane_token = current_lane.set(str(ctx.get('lane') or ''))
    trace_token = None
    trace = ctx.get('media_trace')
    if isinstance(trace, dict):
        trace_token = media_trace.bind(turn_id=trace.get('turn'), event_id=trace.get('event'))
    try:
        return fn(*args, **kwargs)
    finally:
        conversation.reset(conv_token)
        actor.reset(actor_token)
        external.reset(ext_token)
        background.reset(bg_token)
        current_lane.reset(lane_token)
        if trace_token is not None:
            media_trace.reset(trace_token)
