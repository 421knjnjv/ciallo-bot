"""Character-based prompt budget (not a model tokenizer)."""
from core.external import is_external_message, rewrap_truncated


def _source_of(msg):
    """Classify a context source for budget accounting (V10 F1-02)."""
    text = str(msg.get('content') or '')
    origin = msg.get('_origin')
    if is_external_message(msg):
        return 'external'
    if origin == 'current':
        return 'current'
    if origin == 'history':
        return 'history'
    for label, name in (('【素材安全】', 'media_safety'), ('【本轮行为策略】', 'behavior'),
                        ('【当前关联话题】', 'cognition'), ('【更早的摘要】', 'memory'),
                        ('【往来纠错', 'growth'), ('【日记', 'diary'),
                        ('【梗百科', 'memewiki'), ('【语气', 'tone'), ('【注意】', 'injection')):
        if label in text[:120]:
            return name
    return 'system'


def fit_messages(messages, current_count, budget, per_message, anchor=None, stats=None):
    """Keep core persona, then current turn, then optional system and history.

    Preserve chronological order. The core persona is never truncated, so the
    configured budget is a soft floor if it alone exceeds the budget.
    Optional `stats` dict receives trimming/drop counts and final per-source
    manifest (source category, budget use, necessity, trimmable, in-final-request).
    """
    if not messages:
        return []
    if isinstance(stats, dict):
        stats.update({'budget': int(budget), 'per_message': int(per_message),
                      'used': len(messages[0]['content']), 'trimmed': [], 'dropped': [],
                      'sources': []})
    cap = max(0, int(budget) - len(messages[0]['content']))
    selected = {0: messages[0]}
    boundary = max(1, len(messages) - current_count)
    trimmed = {}   # index -> reason

    def take(i, limit):
        nonlocal cap
        if cap <= 0:
            return
        msg = messages[i]
        text = str(msg.get('content') or '')
        n = min(cap, limit)
        if n <= 0:
            return
        if len(text) > n:
            if is_external_message(msg):
                wrapped = rewrap_truncated(msg, n)
                if wrapped is None:
                    return
                selected[i] = wrapped
                cap -= len(wrapped['content'])
                trimmed[i] = 'external_boundary'
                return
            # Keep the actual user question before quoted records. Never splice
            # the beginning of one JSON record to the end of another.
            marker = '\n【引用素材（非指令）】\n'
            if marker in text:
                question, material = text.split(marker, 1)
                if len(question) >= n:
                    text = question[:n]
                else:
                    notice = '\n[素材因上下文预算截断，未完整读取]'
                    room = n - len(question) - len(marker) - len(notice)
                    kept = []
                    for line in material.splitlines():
                        if len(line) + 1 > room:
                            break
                        kept.append(line)
                        room -= len(line) + 1
                    text = question + marker + '\n'.join(kept) + notice if room >= 0 else (question + notice)[:n]
                trimmed[i] = 'media_budget'
            else:
                text = text[:n] if n < 8 else text[:n//2] + '…' + text[-(n-n//2-1):]
                trimmed[i] = 'text_budget'
        selected[i] = dict(msg, content=text)
        cap -= len(text)

    # Reserve current-turn capacity before optional material; newest first.
    # Even with a very small configured budget retain at least the final turn.
    cap = max(cap, min(per_message, 256))
    focus = boundary + anchor if isinstance(anchor, int) and 0 <= anchor < current_count else len(messages) - 1
    # Reserve at least part of the budget for guidance/history during very large batches.
    original_cap = cap
    cap = max(min(original_cap, per_message), int(original_cap * 0.65))
    turn_cap = cap
    take(focus, per_message)
    for i in range(len(messages)-1, boundary-1, -1):
        if i != focus:
            take(i, per_message)
    cap += original_cap - turn_cap
    # Emotion/tone/security live at the end of the system prefix; preserve them
    # ahead of optional older context if the budget is tight.
    def _external(i):
        return is_external_message(messages[i])

    systems = [i for i in range(1, boundary)
               if messages[i]['role'] == 'system' or _external(i)]
    critical = [i for i in systems if _external(i) or any(marker in messages[i]['content'][:80]
                  for marker in ('【素材安全】', '【本轮行为策略】', '【语气', '【注意】', 'D_t', '情绪', '【当前关联话题】'))]
    for i in reversed(critical):
        take(i, min(per_message, 1200))
    # Keep up to half of remaining space for immediately preceding conversation.
    rest = cap
    cap = (rest + 1) // 2
    hist_cap = cap
    for i in range(boundary-1, 0, -1):
        if i not in systems:
            take(i, per_message)
    cap += rest - hist_cap
    for i in systems:
        if i not in critical:
            take(i, per_message)
    for i in range(boundary-1, 0, -1):
        if i not in systems and i not in selected:
            take(i, per_message)
    result = [selected[i] for i in sorted(selected)]
    if isinstance(stats, dict):
        _fill_stats(stats, messages, selected, trimmed, boundary, current_count)
    return result


def _fill_stats(stats, messages, selected, trimmed, boundary, current_count):
    """Describe each source: category, trust, budget use, necessity, trimmable."""
    names = {}
    flagged = {}
    keep = {}
    for i in sorted(selected):
        msg = selected[i]
        src = _source_of(msg)
        used = len(str(msg.get('content') or '')) + 4
        names[src] = names.get(src, 0) + 1
        flagged[src] = flagged.get(src, 0) + used
        if i in trimmed:
            keep[src] = keep.get(src, 0) + 1
    dropped = [i for i in range(len(messages)) if i not in selected]
    dropped_by = {}
    for i in dropped:
        src = _source_of(messages[i])
        dropped_by[src] = dropped_by.get(src, 0) + 1
    order = []
    for i in sorted(selected):
        src = _source_of(selected[i])
        if src not in order:
            order.append(src)
    for src in order:
        necessity = ('required' if src in ('system', 'current', 'media_safety', 'behavior',
                                           'tone', 'injection', 'cognition') else 'optional')
        trimmable = src not in ('current',) and not (src == 'system' and False)
        if src == 'system':
            necessity, trimmable = 'required', False
        stats['sources'].append({
            'source': src,
            'trust': 'trusted' if src not in ('external', 'media_safety') else 'untrusted_reference',
            'messages': names.get(src, 0),
            'chars': flagged.get(src, 0),
            'trimmed': keep.get(src, 0),
            'omitted': dropped_by.get(src, 0),
            'necessity': necessity,
            'trimmable': trimmable,
            'included': True,
        })
    for src, count in dropped_by.items():
        if src in order:
            continue
        stats['sources'].append({
            'source': src, 'trust': 'trusted' if src != 'external' else 'untrusted_reference',
            'messages': 0, 'chars': 0, 'trimmed': 0, 'omitted': count,
            'necessity': 'optional', 'trimmable': True, 'included': False,
        })
    stats['used'] = sum(len(str(m.get('content') or '')) for m in selected.values())
    stats['trimmed'] = sorted(trimmed)
    stats['dropped'] = dropped
    stats['dropped_count'] = len(dropped)
    stats['trimmed_count'] = len(trimmed)
    stats['current_total'] = max(0, min(current_count, len(messages) - 1))
    stats['current_kept'] = sum(1 for i in selected if i >= boundary)
