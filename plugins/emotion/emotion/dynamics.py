"""Deterministic three-axis, single-compartment dynamics."""

import math
from typing import Dict, Iterable, Mapping, Sequence, Tuple

from .config import (
    BASELINE,
    DOSE_EPSILON,
    MAX_ABS_DELTA_PER_EVENT,
    STATE_MAX,
    STATE_MIN,
    TAU_MINUTES,
)


def clip(value: float, low: float = STATE_MIN, high: float = STATE_MAX) -> float:
    if value < low:
        return low
    if value > high:
        return high
    return value


def decayed_value(
    previous: float,
    baseline: float,
    dt_ms: float,
    tau_minutes: float,
) -> float:
    if dt_ms <= 0.0:
        return float(previous)
    return baseline + (previous - baseline) * math.exp(
        -(float(dt_ms) / 60000.0) / float(tau_minutes)
    )


def decay_axes(
    state: Sequence[float],
    dt_ms: float,
    baseline: Sequence[float] = BASELINE,
    tau_minutes: Sequence[float] = TAU_MINUTES,
) -> Tuple[float, float, float]:
    return (
        decayed_value(state[0], baseline[0], dt_ms, tau_minutes[0]),
        decayed_value(state[1], baseline[1], dt_ms, tau_minutes[1]),
        decayed_value(state[2], baseline[2], dt_ms, tau_minutes[2]),
    )


def decay_state_dict(
    state: Mapping[str, float],
    dt_ms: float,
    baseline: Sequence[float] = BASELINE,
    tau_minutes: Sequence[float] = TAU_MINUTES,
) -> Dict[str, float]:
    values = decay_axes(
        (state["S"], state["W"], state["J"]), dt_ms, baseline, tau_minutes
    )
    return {"S": values[0], "W": values[1], "J": values[2]}


def dose_multiplier(k: int) -> float:
    """1/sqrt(k), with k=1 for the first occurrence."""
    if k <= 1:
        return 1.0
    return 1.0 / math.sqrt(float(k))


def sum_abs(deltas: Iterable[float]) -> float:
    return sum(abs(float(item)) for item in deltas)


def cap_deltas(
    deltas: Sequence[float], limit: float = MAX_ABS_DELTA_PER_EVENT
) -> Tuple[float, float, float]:
    """Scale all three deltas equally when their L1 mass exceeds ``limit``."""
    values = (float(deltas[0]), float(deltas[1]), float(deltas[2]))
    mass = sum_abs(values)
    if mass > limit and mass > DOSE_EPSILON:
        scale = float(limit) / mass
        return (values[0] * scale, values[1] * scale, values[2] * scale)
    return values


def apply_deltas(
    pre: Sequence[float], deltas: Sequence[float]
) -> Tuple[float, float, float]:
    return (
        clip(float(pre[0]) + float(deltas[0])),
        clip(float(pre[1]) + float(deltas[1])),
        clip(float(pre[2]) + float(deltas[2])),
    )


def external_gain(s: float, j: float) -> float:
    """g only controls outward amount, never operator selection."""
    return clip(0.50 + float(j) - float(s))

