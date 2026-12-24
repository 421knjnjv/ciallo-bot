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


def continuation_suffix(existing, new):
    """只去掉确定的重复前缀；保留新内容和原本的换行、缩进。

    完全重复返回空串。短于四个非空白字符的重叠不够可靠，
    不自动裁剪（尤其是代码换行及缩进）。
    """
    text = str(existing or '')
    body = str(new or '')
    if not body.strip():
        return ''
    if not text:
        return body
    # 整段完全重复，或模型从全文开头重新开始写。
    if body in text or body.strip() == text.strip():
        return ''
    if len(text.strip()) >= 4 and body.startswith(text):
        return body[len(text):]
    max_len = min(len(text), len(body), DUP_WINDOW)
    for size in range(max_len, 3, -1):
        overlap = body[:size]
        if len(overlap.strip()) >= 4 and text.endswith(overlap):
            return body[size:]
    return body


def is_duplicate_segment(existing, new):
    """兼容调用者：只有确实没有新内容时才算重复。"""
    return not continuation_suffix(existing, new).strip()


def is_empty_segment(new):
    return not str(new or '').strip()
