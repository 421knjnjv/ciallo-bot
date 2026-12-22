"""Per-channel/per-person familiarity, operator permits and one-shot quota."""

import datetime as _dt
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .config import (
    DIRECT_DAILY_CAP,
    FAMILIARITY_SCALE,
    FAMILIARITY_WINDOW_DAYS,
    PERMIT_OPERATORS,
    QUOTA_MAX,
    QUOTA_PER_TURNS,
    RELATION_IDLE_DAYS,
)


def familiarity(n: int) -> float:
    turns = max(0.0, float(n))
    return 1.0 - math.exp(-turns / FAMILIARITY_SCALE)


def _day_key(ms: float) -> str:
    stamp = _dt.datetime.utcfromtimestamp(float(ms) / 1000.0)
    return stamp.strftime("%Y-%m-%d")


def _day_start_ms(day_key: str) -> float:
    stamp = _dt.datetime.strptime(day_key, "%Y-%m-%d")
    return stamp.replace(tzinfo=_dt.timezone.utc).timestamp() * 1000.0


@dataclass
class Relation:
    pid: str
    turns_n: int = 0
    day_counts: Dict[str, int] = field(default_factory=dict)
    last_seen: float = 0.0
    permit: Dict[str, bool] = field(
        default_factory=lambda: {name: False for name in PERMIT_OPERATORS}
    )
    quota: int = 0
    quota_progress: int = 0

    def _prune(self, now_ms: float) -> None:
        cutoff = float(now_ms) - FAMILIARITY_WINDOW_DAYS * 24 * 60 * 60 * 1000
        kept = {}
        for key, value in self.day_counts.items():
            if _day_start_ms(key) >= cutoff:
                kept[key] = min(DIRECT_DAILY_CAP, int(value))
        self.day_counts = kept
        self.turns_n = int(sum(self.day_counts.values()))

    def add_direct_turn(self, now_ms: float) -> None:
        self._prune(now_ms)
        key = _day_key(now_ms)
        count = int(self.day_counts.get(key, 0))
        if count < DIRECT_DAILY_CAP:
            self.day_counts[key] = count + 1
            self.turns_n = int(sum(self.day_counts.values()))
        self.last_seen = max(float(self.last_seen), float(now_ms))

        self.quota_progress = int(self.quota_progress) + 1
        if self.quota_progress >= QUOTA_PER_TURNS:
            self.quota = min(QUOTA_MAX, int(self.quota) + 1)
            self.quota_progress = 0

    def touch(self, now_ms: float) -> None:
        self.last_seen = max(float(self.last_seen), float(now_ms))

    @property
    def r(self) -> float:
        return familiarity(self.turns_n)

    def familiarity(self) -> float:
        return self.r

    def permits(self) -> Dict[str, bool]:
        return {name: bool(self.permit.get(name, False)) for name in PERMIT_OPERATORS}

    def allowed(self, operator: str) -> bool:
        return bool(self.permit.get(operator, False))

    def set_permit(self, operator: str, allowed: bool) -> bool:
        if operator not in PERMIT_OPERATORS:
            return False
        self.permit[operator] = bool(allowed)
        return True

    def consume_quota(self) -> bool:
        if int(self.quota) <= 0:
            return False
        self.quota = 0
        return True

    def idle(self, now_ms: float) -> bool:
        idle_ms = RELATION_IDLE_DAYS * 24 * 60 * 60 * 1000
        return float(now_ms) - float(self.last_seen) > idle_ms

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pid": self.pid,
            "turns_n": int(self.turns_n),
            "day_counts": {key: int(self.day_counts[key]) for key in sorted(self.day_counts)},
            "last_seen": float(self.last_seen),
            "permit": {
                name: bool(self.permit.get(name, False)) for name in PERMIT_OPERATORS
            },
            "quota": int(self.quota),
            "quota_progress": int(self.quota_progress),
        }

    @classmethod
    def from_dict(cls, value: Dict[str, Any]) -> "Relation":
        relation = cls(pid=str(value.get("pid", "")))
        relation.turns_n = int(value.get("turns_n", 0))
        relation.day_counts = {
            str(key): int(item)
            for key, item in dict(value.get("day_counts", {})).items()
        }
        relation.last_seen = float(value.get("last_seen", 0.0))
        permit = dict(value.get("permit", {}))
        relation.permit = {
            name: bool(permit.get(name, False)) for name in PERMIT_OPERATORS
        }
        relation.quota = max(0, min(QUOTA_MAX, int(value.get("quota", 0))))
        relation.quota_progress = max(0, int(value.get("quota_progress", 0)))
        return relation

