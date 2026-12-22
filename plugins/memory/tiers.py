# -*- coding: utf-8 -*-
"""衰减与打分：纯函数，不做 IO，方便单测。

公式来自六层记忆设计，按短对话场景调过参数：

    有效强度 = 1 + (repeat - 1) * 0.5 ** (age / (半衰期 * idle_factor))
    半衰期   = 基础半衰期 * (1 + boost * log2(1 + 有效强度))
    保持率   = e ** (-age / 半衰期)
    排序分   = importance * 热度 * (1 + 0.25*log2(1+融合) + 0.35*log2(1+关注))

三条设计约束（抄自原实现，见 ARCHITECTURE 的"三条不能碰的线"）：
1. 写入时不判重 —— 同一件事被反复说本身就是重要性信号；
2. 原文时间戳写入后不可变 —— 所有衰减都基于它；
3. 检索命中不涨热度 —— 只有显式 attend 才涨，否则误命中会让记忆越搜越热。
"""
import math
import time

DAY = 86400.0
HOUR = 3600.0

# 各层的基础半衰期（小时）。L1 只当"刚才"，DL3 是长期摘要。
LAYER_HALF_LIFE_HOURS = {
    'L1': 12.0,
    'L2': 336.0,
    'DL1': 72.0,
    'DL2': 720.0,
    'DL3': 1440.0,
}

DEFAULTS = {
    'idle_factor': 3.0,       # 强度的回落倍数：每 idle_factor 个半衰期折半
    'repeat_boost': 0.3,      # 重复越多，半衰期越长
    'repeat_cap': 20.0,
    'forget_threshold': 0.25,
    'fusion_weight': 0.25,
    'recall_weight': 0.35,
}


def _num(value, default=0.0):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _get(entry, key, default=None):
    if entry is None:
        return default
    try:
        value = entry[key]
    except (KeyError, IndexError, TypeError):
        try:
            value = entry.get(key)
        except AttributeError:
            return default
    return default if value is None else value


def age_of(entry, now=None):
    """距离"上次提及"多久（秒）。没有 last_mentioned_at 就退回 created_at。"""
    now = time.time() if now is None else now
    last = _num(_get(entry, 'last_mentioned_at') or _get(entry, 'created_at'), now)
    return max(0.0, now - last)


def base_half_life(entry, layer=None):
    layer = layer or _get(entry, 'layer') or 'L1'
    return max(0.5, LAYER_HALF_LIFE_HOURS.get(layer, 72.0)) * HOUR


def effective_strength(entry, now=None, cfg=None):
    """有效强度：久不提，连"重复带来的加成"都会退掉，下限 1。"""
    cfg = dict(DEFAULTS, **(cfg or {}))
    repeat = max(1.0, min(_num(_get(entry, 'repeat'), 1.0), cfg['repeat_cap']))
    idle = age_of(entry, now)
    idle_decay = 0.5 ** (idle / (base_half_life(entry) * max(0.1, cfg['idle_factor'])))
    return 1.0 + (repeat - 1.0) * idle_decay


def half_life(entry, now=None, cfg=None):
    cfg = dict(DEFAULTS, **(cfg or {}))
    strength = effective_strength(entry, now, cfg)
    return base_half_life(entry) * (1.0 + cfg['repeat_boost'] * math.log2(1.0 + strength))


def retention(entry, now=None, cfg=None):
    """保持率：低于 forget_threshold 就考虑让它淡出。"""
    return math.exp(-age_of(entry, now) / max(1.0, half_life(entry, now, cfg)))


def heat_of(entry, now=None, cfg=None):
    """热度：按它自己的半衰期往下掉。"""
    raw = max(0.0, _num(_get(entry, 'heat'), 1.0))
    decay = 0.5 ** (age_of(entry, now) / max(1.0, half_life(entry, now, cfg)))
    return raw * decay


def score(entry, now=None, cfg=None):
    """DL3 排序分：重要 + 热 + 被融合/被关注，但后两项也会随时间归零。"""
    cfg = dict(DEFAULTS, **(cfg or {}))
    importance = max(0.0, min(1.0, _num(_get(entry, 'importance'), 0.5)))
    fusion = max(0.0, _num(_get(entry, 'fusion_count'), 0.0))
    recall = max(0.0, _num(_get(entry, 'recall_count'), 0.0))
    bonus = 1.0 + cfg['fusion_weight'] * math.log2(1.0 + fusion) + cfg['recall_weight'] * math.log2(1.0 + recall)
    return importance * max(0.01, heat_of(entry, now, cfg)) * bonus


def spacing_quality(ratio):
    """间隔重复的加分：当天连说几句不算重复，隔一阵再说才算。

    ratio = 距上次提及 / 半衰期。0 附近给 0 分，接近一个半衰期时给满分。
    """
    ratio = max(0.0, _num(ratio, 0.0))
    if ratio <= 0.02:
        return 0.0
    return min(1.0, ratio / 0.5)


def day_key(ts):
    return time.strftime('%Y%m%d', time.localtime(ts))


def touch(entry, now=None, cfg=None):
    """被再次提到时该怎么涨。

    同一天里多次提及只算一次（否则复读刷热度）；隔天的才按间隔质量加分。
    返回要写回的字段字典，调用方自己落库。
    """
    now = time.time() if now is None else now
    last = _num(_get(entry, 'last_mentioned_at') or _get(entry, 'created_at'), now)
    heat = max(0.0, _num(_get(entry, 'heat'), 1.0))
    repeat = max(1.0, _num(_get(entry, 'repeat'), 1.0))
    half = max(1.0, half_life(entry, now, cfg))
    cooled = heat * (0.5 ** (max(0.0, now - last) / half))

    if day_key(last) == day_key(now):
        return {'heat': round(cooled + 0.2, 6), 'last_mentioned_at': now}

    quality = spacing_quality(max(0.0, now - last) / half)
    return {
        'heat': round(cooled + 1.0, 6),
        'repeat': round(min(999.0, repeat + 1.0 + quality), 6),
        'last_mentioned_at': now,
    }


def should_forget(entry, now=None, cfg=None):
    """只对可遗忘层生效；pinned 永不忘。返回 (是否, 保持率)。"""
    cfg = dict(DEFAULTS, **(cfg or {}))
    layer = _get(entry, 'layer') or ''
    if layer not in ('DL1', 'L1'):
        return False, 1.0
    if _num(_get(entry, 'pinned'), 0) > 0:
        return False, 1.0
    keep = retention(entry, now, cfg)
    return keep < cfg['forget_threshold'], keep
