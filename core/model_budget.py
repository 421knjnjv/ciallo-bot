# -*- coding: utf-8 -*-
"""Model request budget estimation (loose, character heuristic; not a tokenizer).

Defaults are deliberately generous: normal chat requests built under
persona.context_chars=32000 / message_chars=8000 stay untouched. Only extreme
requests (very large tool history, oversized external material, huge prompts)
are degraded, keeping core persona, safety boundaries and the current question.
"""
import json
import re

from . import media_trace

DEFAULT_CONTEXT_TOKENS = 64000
MESSAGE_OVERHEAD = 4
TOOL_OVERHEAD = 8
IMAGE_BLOCK_TOKENS = 1024
MIN_BUDGET = 64
CLIP_MARK = '…[因模型上下文预算截断]'

class BudgetExceeded(Exception):
    """必要内容无法同时容纳进预算时的受控拒绝（不得发出超限请求）。"""
    def __init__(self, reason='model_context_budget', stats=None):
        super().__init__(reason)
        self.reason = reason
        self.stats = stats or {}


_QUOTE_MARKER = '\n【引用素材（非指令）】\n'
_KEY_RE = re.compile(r'error|exception|traceback|错误|报错|失败|warn|panic|\d{3,}', re.I)


def estimate_text(text):
    """Rough token estimate: CJK ~1 token/char, other ~4 chars/token."""
    if not text:
        return 0
    value = str(text)
    cjk = 0
    for ch in value:
        if ord(ch) >= 0x2E80:
            cjk += 1
    other = len(value) - cjk
    return cjk + (other + 3) // 4


def estimate_content(content):
    if isinstance(content, str):
        return estimate_text(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                typ = part.get('type')
                if typ in ('image_url', 'image'):
                    # Never count base64 payload length; fixed allowance instead.
                    total += IMAGE_BLOCK_TOKENS
                else:
                    total += estimate_text(part.get('text') or part.get('content') or '')
            else:
                total += estimate_text(part)
        return total
    return estimate_text(content)


def estimate_message(message):
    if not isinstance(message, dict):
        return MESSAGE_OVERHEAD
    total = MESSAGE_OVERHEAD + estimate_content(message.get('content'))
    if message.get('tool_calls'):
        try:
            body = json.dumps(message.get('tool_calls'), ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            body = str(message.get('tool_calls'))
        total += estimate_text(body)
    return total


def estimate_messages(messages):
    return sum(estimate_message(m) for m in (messages or []))


def estimate_tools(tools):
    if not tools:
        return 0
    try:
        body = json.dumps(tools, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        body = str(tools)
    return TOOL_OVERHEAD * len(tools) + estimate_text(body)


def request_tokens(payload):
    if not isinstance(payload, dict):
        return 0
    return (estimate_messages(payload.get('messages')) +
            estimate_tools(payload.get('tools')) + 16)


def clip_line_aware(text, limit, marker=CLIP_MARK):
    """Clip text at full line boundaries, keeping error/number lines first."""
    body = str(text or '')
    if limit <= 0:
        return ''
    if len(body) <= limit:
        return body
    # Reserve room for the marker; keep complete lines only.
    room = max(0, limit - len(marker))
    lines = body.splitlines()
    if not lines:
        return body[:room] + marker if room > 0 else marker[:limit]
    chosen = set()
    used = 0
    # First pass: head line + error/number lines (preserve original order).
    for i, line in enumerate(lines):
        if i == 0 or _KEY_RE.search(line):
            cost = len(line) + 1
            if used + cost <= room:
                chosen.add(i)
                used += cost
    # Second pass: fill remaining room with following complete lines in order.
    for i, line in enumerate(lines):
        if i in chosen:
            continue
        cost = len(line) + 1
        if used + cost <= room:
            chosen.add(i)
            used += cost
    if not chosen:
        # Single line longer than room: hard slice as last resort.
        return body[:room] + marker if room > 0 else marker[:limit]
    kept = [lines[i] for i in sorted(chosen)]
    return '\n'.join(kept) + marker


def fit_chars(text, tokens):
    """Largest prefix length of text whose estimated tokens fit in `tokens`."""
    body = str(text or '')
    if tokens <= 0:
        return 0
    if estimate_text(body) <= tokens:
        return len(body)
    low, high = 0, len(body)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_text(body[:mid]) <= tokens:
            low = mid
        else:
            high = mid - 1
    return low


def _clip_list_content(msg, limit):
    """Clip text parts of multimodal content; image blocks and part order stay intact.

    The largest text parts are clipped first so short trailing instructions
    survive. If the fixed image cost alone exceeds the limit, image objects
    are preserved unchanged and the final budget check rejects the request.
    """
    content = msg.get('content')
    if not isinstance(content, list):
        return msg, False
    image_indices = {i for i, part in enumerate(content)
                     if isinstance(part, dict) and part.get('type') in ('image_url', 'image')}
    text_room = max(0, int(limit) - len(image_indices) * IMAGE_BLOCK_TOKENS)
    parts = []
    for i, part in enumerate(content):
        if i in image_indices:
            parts.append({'image': part})
        elif isinstance(part, dict) and isinstance(part.get('text') if 'text' in part else part.get('content'), str):
            key = 'text' if 'text' in part else 'content'
            parts.append({'part': part, 'key': key, 'body': part.get(key),
                          'cost': estimate_text(part.get(key))})
        else:
            parts.append({'other': part})
    changed = False
    while sum(item['cost'] for item in parts if 'cost' in item) > text_room:
        texts = [item for item in parts if 'cost' in item and item['body']]
        if not texts:
            break
        victim = max(texts, key=lambda item: item['cost'])
        overflow = sum(item['cost'] for item in parts if 'cost' in item) - text_room
        keep_tokens = max(0, victim['cost'] - overflow)
        changed = True
        if keep_tokens < 16:
            victim['body'] = ''
            victim['cost'] = 0
        else:
            keep_chars = fit_chars(victim['body'], keep_tokens)
            clipped = clip_line_aware(victim['body'], max(16, keep_chars))
            victim['body'] = clipped
            victim['cost'] = estimate_text(clipped)
    if not changed:
        return msg, False
    out = []
    for item in parts:
        if 'image' in item or 'other' in item:
            out.append(item.get('image', item.get('other')))
        elif item['body']:
            out.append(dict(item['part'], **{item['key']: item['body']}))
    return dict(msg, content=out), True


def _clip_content(msg, limit):
    """Clip one message content, keeping question before quoted media JSON."""
    if isinstance(msg.get('content'), list):
        return _clip_list_content(msg, limit)
    text = str(msg.get('content') or '')
    if len(text) <= limit or limit <= 0:
        return msg, False
    if _QUOTE_MARKER in text:
        question, material = text.split(_QUOTE_MARKER, 1)
        notice = '\n[素材因模型上下文预算截断，未完整读取]'
        if len(question) >= limit:
            clipped = question[:max(0, limit - len(CLIP_MARK))] + CLIP_MARK
            clipped = clipped[:limit]
            return dict(msg, content=clipped), True
        room = limit - len(question) - len(_QUOTE_MARKER) - len(notice)
        kept, used = [], 0
        for line in material.splitlines():
            cost = len(line) + 1
            if used + cost > room:
                break
            kept.append(line)
            used += cost
        if room >= 0:
            clipped = question + _QUOTE_MARKER + '\n'.join(kept) + notice
        else:
            clipped = question + notice
            if len(clipped) > limit:
                clipped = question[:max(0, limit - len(notice))] + notice
                clipped = clipped[:limit]
        return dict(msg, content=clipped), True
    clipped = clip_line_aware(text, limit) if len(text) > limit else text
    if len(clipped) > limit:
        clipped = clipped[:limit]
    return dict(msg, content=clipped), True


def _shorten_tools(tools, ctx_tokens, stats, required_names=()):
    """Shrink verbose tool descriptions, then drop optional specs if needed.

    Parameter types / required / enum / nested structure are never altered.
    Optional tools may all be dropped; forced/required tools must fit or the
    caller will be rejected by the final budget check.
    """
    if not tools or estimate_tools(tools) <= ctx_tokens:
        return tools
    before = estimate_tools(tools)
    required = set(required_names or ())
    out = []
    for spec in tools:
        if not isinstance(spec, dict):
            out.append(spec)
            continue
        item = json.loads(json.dumps(spec, ensure_ascii=False, default=str))
        fn = item.get('function') if isinstance(item.get('function'), dict) else None
        if fn:
            desc = str(fn.get('description') or '')
            if len(desc) > 200:
                fn['description'] = desc[:200] + '…'
            params = fn.get('parameters')
            if isinstance(params, dict):
                props = params.get('properties')
                if isinstance(props, dict):
                    for prop in props.values():
                        if isinstance(prop, dict):
                            pdesc = str(prop.get('description') or '')
                            if len(pdesc) > 60:
                                prop['description'] = pdesc[:60] + '…'
        out.append(item)
    if estimate_tools(out) > ctx_tokens:
        # Keep required tools first; optional specs only while they fit.
        ordered = [s for s in out if ((s.get('function') or {}).get('name') in required) and isinstance(s, dict)]
        ordered += [s for s in out if not (isinstance(s, dict)
                                           and (s.get('function') or {}).get('name') in required)]
        kept = []
        for spec in ordered:
            trial = kept + [spec]
            if estimate_tools(trial) > ctx_tokens:
                stats['dropped_tools'] += 1
                continue
            kept = trial
        # Preserve original relative order of what was kept.
        index = {id(s): i for i, s in enumerate(out)}
        kept.sort(key=lambda s: index.get(id(s), 0))
        out = kept
    if estimate_tools(out) < before:
        stats['trimmed_tools'] = 1
        stats['tools_before'] = before
        stats['tools_after'] = estimate_tools(out)
    return out


def clean_messages(messages):
    """Strip host-internal `_`-prefixed metadata before sending to a model."""
    out = []
    for msg in messages or []:
        if isinstance(msg, dict):
            out.append({k: v for k, v in msg.items() if not str(k).startswith('_')})
        else:
            out.append(msg)
    return out


def fit_payload(payload, context_tokens=None, reserve_tokens=None, kind='request', stats=None):
    """Ensure a model request fits context_tokens - reserve - 128.

    Returns a (possibly new) payload dict. Original messages are never mutated.
    Loose by default: under budget, returns the same payload unchanged.
    Raises BudgetExceeded when required content alone cannot fit (controlled
    degradation; callers must not send the request).
    """
    if not isinstance(payload, dict):
        return payload
    limit_tokens = context_tokens
    if limit_tokens is None:
        limit_tokens = DEFAULT_CONTEXT_TOKENS
    try:
        limit_tokens = max(64, int(limit_tokens))
    except (TypeError, ValueError):
        limit_tokens = DEFAULT_CONTEXT_TOKENS
    output = stats if isinstance(stats, dict) else {}
    max_tokens = payload.get('max_tokens')
    try:
        max_tokens = int(max_tokens or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    # 实际生成预留取请求 max_tokens 与配置预留的较大值，不得低估。
    configured = 0
    try:
        configured = max(0, int(reserve_tokens or 0))
    except (TypeError, ValueError):
        configured = 0
    reserve = max(0, max_tokens, configured)
    margin = 128
    budget = limit_tokens - reserve - margin
    messages = payload.get('messages') or []
    tools = payload.get('tools')
    before = request_tokens(payload)
    output.update({
        'kind': str(kind), 'limit': limit_tokens, 'reserve': reserve,
        'budget': budget, 'before': before, 'after': before,
        'status': 'ok', 'trimmed_messages': 0, 'trimmed_tool_results': 0,
        'dropped_tool_groups': 0, 'dropped_messages': 0,
        'trimmed_tools': 0, 'dropped_tools': 0,
        'tools_before': estimate_tools(tools), 'tools_after': estimate_tools(tools),
    })
    if before <= budget:
        _trace(output)
        return payload

    output['status'] = 'trimmed'
    source_messages = list(messages or [])
    required_names = []
    choice = payload.get('tool_choice')
    if isinstance(choice, dict):
        fn = choice.get('function') if isinstance(choice.get('function'), dict) else None
        if fn and fn.get('name'):
            required_names.append(fn.get('name'))
    tool_tokens = estimate_tools(tools)
    if tools:
        # Tool budget is bounded by actual remaining input budget, never a
        # conflicting fixed floor. Prefer at most 1/4 of budget for tools.
        tools_budget = max(0, min(tool_tokens, budget // 4)) if budget > 0 else 0
        tools = _shorten_tools(tools, tools_budget, output, required_names=required_names)
        tool_tokens = estimate_tools(tools)
        if required_names:
            kept_names = {((s.get('function') or {}).get('name')) for s in tools if isinstance(s, dict)}
            if any(name not in kept_names for name in required_names):
                output['status'] = 'rejected'
                output['reason'] = 'forced_tool_exceeds_budget'
                output['tools_after'] = tool_tokens
                _trace(output)
                raise BudgetExceeded('forced_tool_exceeds_budget', dict(output))
    work = [dict(m) if isinstance(m, dict) else m for m in source_messages]

    def critical(msg):
        if not isinstance(msg, dict):
            return False
        if msg.get('role') != 'system':
            return False
        head = str(msg.get('content') or '')[:100]
        return any(k in head for k in ('【素材安全】', '【本轮行为策略】', '【语气', '【注意】',
                                       '情绪', '【当前关联话题】'))

    def is_focus(msg):
        if not isinstance(msg, dict) or not msg.get('_reply_focus'):
            return False
        return msg.get('role') == 'user'

    msg_budget = budget - tool_tokens - 16

    def used():
        return estimate_messages(work)

    def need():
        return used() - msg_budget

    # Pass 1: compact old tool results (oldest first) before dropping anything.
    if need() > 0:
        for i, msg in enumerate(work):
            if need() <= 0:
                break
            if not isinstance(msg, dict) or msg.get('role') != 'tool':
                continue
            old_len = estimate_content(msg.get('content'))
            if old_len <= 32:
                continue
            room = max(16, old_len - need())
            if isinstance(msg.get('content'), list):
                clipped, changed = _clip_content(msg, room)
            else:
                text = str(msg.get('content') or '')
                keep_chars = fit_chars(text, room)
                if keep_chars < len(text):
                    keep_chars = max(16, keep_chars - 16)
                clipped, changed = _clip_content(msg, min(len(text), keep_chars))
            if changed:
                work[i] = clipped
                output['trimmed_tool_results'] += 1

    # Pass 2: drop oldest assistant(tool_calls)+tool groups together.
    if need() > 0:
        i = 0
        while i < len(work) and need() > 0:
            msg = work[i]
            if (isinstance(msg, dict) and msg.get('role') == 'assistant'
                    and msg.get('tool_calls') and i > 0):
                j = i + 1
                while j < len(work) and isinstance(work[j], dict) and work[j].get('role') == 'tool':
                    j += 1
                del work[i:j]
                output['dropped_tool_groups'] += 1
                continue
            i += 1

    # Pass 3: trim optional old history/external/system blocks (never index 0,
    # never the reply focus and never the last message here).
    if need() > 0 and len(work) > 2:
        i = 1
        while i < len(work) - 1 and need() > 0:
            msg = work[i]
            if (isinstance(msg, dict) and msg.get('role') != 'tool'
                    and not critical(msg) and not is_focus(msg)):
                small = estimate_message(msg)
                if small > 24:
                    over = need()
                    if small - over > 48:
                        keep_tokens = max(24, small - over)
                        if isinstance(msg.get('content'), list):
                            clipped, changed = _clip_content(msg, keep_tokens)
                        else:
                            text = str(msg.get('content') or '')
                            keep_chars = max(32, fit_chars(text, keep_tokens) - 16)
                            clipped, changed = _clip_content(msg, min(len(text), keep_chars))
                        if changed:
                            work[i] = clipped
                            output['trimmed_messages'] += 1
                    else:
                        del work[i]
                        output['dropped_messages'] += 1
                        continue
            i += 1

    # Pass 4: drop remaining oldest optional messages (keep first, last and focus).
    idx = 1
    while need() > 0 and len(work) > 2 and idx < len(work) - 1:
        msg = work[idx]
        if critical(msg) or is_focus(msg):
            idx += 1
            continue
        if isinstance(msg, dict) and msg.get('role') == 'assistant' and msg.get('tool_calls'):
            j = idx + 1
            while j < len(work) and isinstance(work[j], dict) and work[j].get('role') == 'tool':
                j += 1
            del work[idx:j]
            output['dropped_tool_groups'] += 1
        else:
            del work[idx]
            output['dropped_messages'] += 1

    # Pass 5: essential content alone exceeds budget: clip non-focus current
    # messages first, then focus/current question (keep persona intact).
    if need() > 0:
        for i in range(len(work) - 1, 0, -1):
            if need() <= 0:
                break
            msg = work[i]
            if not isinstance(msg, dict) or is_focus(msg) or critical(msg) or msg.get('role') == 'tool':
                continue
            over = need()
            if isinstance(msg.get('content'), list):
                keep_tokens = max(16, estimate_content(msg.get('content')) - over)
                clipped, changed = _clip_content(msg, keep_tokens)
            else:
                text = str(msg.get('content') or '')
                keep_tokens = max(16, estimate_content(text) - over)
                limit_chars = max(16, fit_chars(text, keep_tokens))
                clipped, changed = _clip_content(msg, limit_chars)
            if changed:
                work[i] = clipped
                output['trimmed_messages'] += 1
    if need() > 0:
        focus_indices = [i for i, m in enumerate(work) if is_focus(m)]
        targets = focus_indices + [len(work) - 1] if focus_indices else [len(work) - 1]
        for i in targets:
            if need() <= 0:
                break
            if i <= 0 or i >= len(work):
                continue
            msg = work[i]
            if not isinstance(msg, dict):
                continue
            over = need()
            if isinstance(msg.get('content'), list):
                keep_tokens = max(16, estimate_content(msg.get('content')) - over)
                clipped, changed = _clip_content(msg, keep_tokens)
            else:
                text = str(msg.get('content') or '')
                keep_tokens = max(16, estimate_content(text) - over)
                limit_chars = max(16, fit_chars(text, keep_tokens))
                clipped, changed = _clip_content(msg, limit_chars)
            if changed:
                work[i] = clipped
                output['trimmed_messages'] += 1
    # Pass 6: still over budget -> hard clip optional blocks.
    if need() > 0:
        for i in sorted(range(1, max(1, len(work) - 1)),
                        key=lambda k: -estimate_message(work[k])):
            if need() <= 0:
                break
            msg = work[i]
            if not isinstance(msg, dict) or msg.get('role') == 'tool' or critical(msg) or is_focus(msg):
                continue
            over = need()
            if isinstance(msg.get('content'), list):
                keep_tokens = max(16, estimate_content(msg.get('content')) - over)
                if keep_tokens >= estimate_content(msg.get('content')):
                    continue
                clipped, changed = _clip_content(msg, keep_tokens)
            else:
                text = str(msg.get('content') or '')
                keep_tokens = max(16, estimate_content(text) - over)
                if keep_tokens >= estimate_content(text):
                    continue
                limit_chars = max(16, fit_chars(text, keep_tokens))
                clipped, changed = _clip_content(msg, limit_chars)
            if changed:
                work[i] = clipped
                output['trimmed_messages'] += 1

    new_payload = dict(payload)
    new_payload['messages'] = work
    if tools:
        new_payload['tools'] = tools
    else:
        new_payload.pop('tools', None)
        new_payload.pop('tool_choice', None)
    after = request_tokens(new_payload)
    output['after'] = after
    if after > budget:
        output['status'] = 'rejected'
        output['reason'] = 'required_content_exceeds_budget'
        _trace(output)
        raise BudgetExceeded('model_context_budget', dict(output))
    _trace(output)
    return new_payload


def _trace(stats):
    try:
        media_trace.trace(
            'budget', kind=stats.get('kind') or 'request',
            status=stats.get('status') or 'ok',
            budget=stats.get('budget'), chars=stats.get('after'),
            reserve=stats.get('reserve'),
            trimmed=(stats.get('trimmed_messages', 0) +
                     stats.get('trimmed_tool_results', 0) +
                     stats.get('trimmed_tools', 0)),
            dropped=(stats.get('dropped_messages', 0) +
                     stats.get('dropped_tool_groups', 0) +
                     stats.get('dropped_tools', 0)),
            tools=stats.get('tools_after'),
            tool_calls=stats.get('trimmed_tool_results', 0),
            reason=stats.get('reason') or None)
    except Exception:
        pass
