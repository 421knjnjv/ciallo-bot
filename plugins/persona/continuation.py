# -*- coding: utf-8 -*-
"""截断续写辅助：模型输出被 max_tokens 截断（finish_reason=length）时的纯逻辑。

只包含续写指令、续写消息构造与重复/空段判定，不调用模型、不发送消息；
模型请求与停止条件由 persona 入口统一编排。
"""

CONTINUATION_INSTRUCTION = (
    '你上一条回复因为长度上限被截断了。请从断点处直接接着写剩余部分，'
    '不要重复已经输出的任何内容，不要加“继续：”之类的开头说明，也不要总结，'
    '只输出剩余的部分。')

# 判定「续写段与原段重复开头」时比较的最大重叠长度（字符）。
DUP_WINDOW = 24


def continuation_messages(messages, accumulated):
    """原 messages + assistant 已生成部分 + 续写指令（新列表，不修改入参）。"""
    out = list(messages or [])
    out.append({'role': 'assistant', 'content': str(accumulated or '')})
    out.append({'role': 'user', 'content': CONTINUATION_INSTRUCTION})
    return out


def is_duplicate_segment(existing, new):
    """新段为空、整体已在原文中、或开头重复原段尾部 → 视为重复，应停止续写。"""
    body = str(new or '').strip()
    if not body:
        return True
    text = str(existing or '').rstrip()
    if not text:
        return False
    if body in text:
        return True
    tail = text[-min(len(text), DUP_WINDOW):]
    if tail and body.startswith(tail):
        return True
    max_len = min(len(text), len(body), DUP_WINDOW)
    for size in range(max_len, 3, -1):
        if text.endswith(body[:size]):
            return True
    return False


def is_empty_segment(new):
    return not str(new or '').strip()
