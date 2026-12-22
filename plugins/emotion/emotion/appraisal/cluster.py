"""Adaptive 120-900 second windows and conversation-local clusters."""

import statistics
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..config import (
    CLUSTER_MIN_EVENTS,
    CLUSTER_MIN_STRENGTH,
    GAP_DEFAULT_S,
    GAP_SAMPLE_THRESHOLD,
    GAP_SAMPLES,
    GAP_WINDOW_MAX_S,
    GAP_WINDOW_MIN_S,
    GAP_WINDOW_MULTIPLIER,
)


def update_gap_samples(
    samples: Sequence[float], previous_at_ms: Optional[float], at_ms: float
) -> List[float]:
    values = [float(item) for item in samples]
    if previous_at_ms is None:
        return values[-GAP_SAMPLES:]
    gap = (float(at_ms) - float(previous_at_ms)) / 1000.0
    if gap > 0:
        values.append(gap)
    return values[-GAP_SAMPLES:]


def gap_median(samples: Sequence[float]) -> float:
    values = [float(item) for item in samples if float(item) > 0]
    if not values:
        return GAP_DEFAULT_S
    return float(statistics.median(values))


def adaptive_window(samples: Sequence[float]) -> float:
    values = [float(item) for item in samples if float(item) > 0]
    if len(values) < GAP_SAMPLE_THRESHOLD:
        return GAP_DEFAULT_S
    window = GAP_WINDOW_MULTIPLIER * float(statistics.median(values))
    return max(GAP_WINDOW_MIN_S, min(GAP_WINDOW_MAX_S, window))


def _context_matches(current: Dict[str, Any], item: Dict[str, Any]) -> bool:
    topic = current.get("topic")
    chain = current.get("chain")
    if topic is None and chain is None:
        return False
    if topic is not None and item.get("topic") == topic:
        return True
    if chain is not None and item.get("chain") == chain:
        return True
    return False


def cluster_count(
    recent: Iterable[Dict[str, Any]],
    current: Dict[str, Any],
    *,
    now_ms: float,
    window_s: Optional[float] = None,
    signals: Sequence[str] = ("insult",),
) -> int:
    if window_s is None:
        window_s = GAP_DEFAULT_S
    window_ms = float(window_s) * 1000.0
    count = 0
    for item in recent:
        if item.get("signal") not in signals:
            continue
        if float(item.get("strength", 0.0)) < CLUSTER_MIN_STRENGTH:
            continue
        if float(now_ms) - float(item.get("at", 0.0)) > window_ms:
            continue
        if item.get("channel") != current.get("channel"):
            continue
        if item.get("author") != current.get("author"):
            continue
        if item.get("target") != current.get("target"):
            continue
        if not _context_matches(current, item):
            continue
        count += 1
    return count


def is_cluster(
    recent: Iterable[Dict[str, Any]],
    current: Dict[str, Any],
    *,
    now_ms: float,
    window_s: Optional[float] = None,
    signals: Sequence[str] = ("insult",),
) -> bool:
    return cluster_count(
        recent,
        current,
        now_ms=now_ms,
        window_s=window_s,
        signals=signals,
    ) >= CLUSTER_MIN_EVENTS


def clear_cluster(
    recent: List[Dict[str, Any]],
    *,
    channel: str,
    author: str,
    topic: Optional[str],
    chain: Optional[str],
) -> List[Dict[str, Any]]:
    """Apology removes the offender's prior offense/tease evidence in context."""

    kept = []
    for item in recent:
        same_person = item.get("channel") == channel and item.get("author") == author
        same_context = (
            (topic is not None and item.get("topic") == topic)
            or (chain is not None and item.get("chain") == chain)
        )
        if same_person and same_context and item.get("signal") in ("insult", "tease"):
            continue
        kept.append(item)
    return kept

