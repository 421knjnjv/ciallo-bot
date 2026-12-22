"""Single D_t readout contract: six tiers, evaluated top-to-bottom."""

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from .config import (
    CARE_W,
    D_DAILY,
    D_IRONY,
    D_REPAIR,
    D_RESTRAINED,
    D_SERIOUS,
    D_TSUNDERE,
    FAMILIARITY_THRESHOLD,
    LIGHT_J,
    OP_IRONY,
    OP_PLAIN,
    OP_RESTRAINED,
    OP_TSUNDERE,
    REPAIR_FOLLOWUP_ROUNDS,
    RESTRAINED_S,
    WARMTH_THRESHOLD,
)
from .dynamics import external_gain
from .schemas import Observation


@dataclass
class Decision:
    d_t: str = D_DAILY
    operator: str = OP_PLAIN
    reason: str = ""
    gates: Dict[str, Any] = field(default_factory=dict)
    care: bool = False
    light: bool = False
    micro: bool = False
    tone: Optional[str] = None
    g: float = 0.75


def _permits(permits: Optional[Mapping[str, bool]], key: str) -> bool:
    return bool((permits or {}).get(key, False))


def select_readout(
    state: Mapping[str, float],
    observation: Optional[Observation],
    *,
    permits: Optional[Mapping[str, bool]] = None,
    familiar: float = 0.0,
    quota: int = 0,
    now_ms: float = 0.0,
    p: float = 0.0,
    warmth: float = 0.0,
    group_closed: bool = False,
    rare_disabled: bool = False,
    repair_followup: int = 0,
) -> Decision:
    obs = observation or Observation(attributed_to="unknown")
    s = float(state.get("S", 0.20))
    w = float(state.get("W", 0.45))
    j = float(state.get("J", 0.45))
    g = external_gain(s, j)

    protect_until = float(state.get("protect_until", 0.0))
    protected = float(now_ms) < protect_until or (
        bool(obs.distress)
        and (protect_until <= 0.0 or float(now_ms) <= float(obs.at or 0.0))
    )
    serious = bool(
        protected
        or obs.help_request
        or obs.serious
        or obs.apology
        or obs.aversion
        or obs.attributed_to != "self"
        or obs.failed
        or obs.out_of_order
    )
    repair = bool(
        obs.repair
        or (
            repair_followup > 0
            and repair_followup <= REPAIR_FOLLOWUP_ROUNDS
            and s > 0.24
        )
    )
    restrained = bool(
        obs.current_offense
        and obs.attribution == "self"
        and obs.offense_cluster
        and s >= RESTRAINED_S
    )
    tease_full = any(
        str(item.get("signal")) == "tease"
        and float(item.get("strength", 0.0)) >= 1.0
        for item in obs.signals
    )
    irony = bool(
        not rare_disabled
        and not group_closed
        and tease_full
        and obs.tease_cluster
        and obs.meme_confirmed
        and _permits(permits, "irony")
        and familiar >= FAMILIARITY_THRESHOLD
        and int(quota) >= 1
    )
    tsundere = bool(
        not rare_disabled
        and not group_closed
        and tease_full
        and w >= CARE_W
        and obs.help_available
        and _permits(permits, "tsundere")
        and familiar >= FAMILIARITY_THRESHOLD
        and int(quota) >= 1
    )

    gates = {
        "serious": {
            "pass": serious,
            "protected": bool(protected),
            "distress": bool(obs.distress),
            "help_request": bool(obs.help_request),
            "serious": bool(obs.serious),
            "apology": bool(obs.apology),
            "aversion": bool(obs.aversion),
            "attribution": obs.attributed_to,
            "failed": bool(obs.failed),
        },
        "repair": {
            "pass": repair,
            "current": bool(obs.repair),
            "followup": int(repair_followup),
            "S": s,
        },
        "restrained": {
            "pass": restrained,
            "offense": bool(obs.current_offense),
            "cluster": bool(obs.offense_cluster),
            "S": s,
            "threshold": RESTRAINED_S,
        },
        "irony": {
            "pass": irony,
            "tease_strength_1": bool(tease_full),
            "cluster": bool(obs.tease_cluster),
            "meme_confirmed": bool(obs.meme_confirmed),
            "permit": _permits(permits, "irony"),
            "r": float(familiar),
            "r_threshold": FAMILIARITY_THRESHOLD,
            "quota": int(quota),
            "group_closed": bool(group_closed),
            "rare_disabled": bool(rare_disabled),
        },
        "tsundere": {
            "pass": tsundere,
            "tease_strength_1": bool(tease_full),
            "W": w,
            "W_threshold": CARE_W,
            "help_available": bool(obs.help_available),
            "permit": _permits(permits, "tsundere"),
            "r": float(familiar),
            "r_threshold": FAMILIARITY_THRESHOLD,
            "quota": int(quota),
            "group_closed": bool(group_closed),
            "rare_disabled": bool(rare_disabled),
        },
        "daily": {
            "care": w >= CARE_W - float(p),
            "light": j >= LIGHT_J,
            "micro": (j + float(warmth)) >= WARMTH_THRESHOLD,
            "warmth": float(warmth),
        },
    }

    if serious:
        tone = "distress" if protected or obs.distress else ("repair" if obs.repair else None)
        return Decision(
            d_t=D_SERIOUS,
            operator=OP_PLAIN,
            reason="serious_short_circuit",
            gates=gates,
            g=g,
            tone=tone,
        )
    if repair:
        return Decision(
            d_t=D_REPAIR,
            operator=OP_PLAIN,
            reason="repair_window",
            gates=gates,
            g=g,
            tone="repair",
        )
    if restrained:
        return Decision(
            d_t=D_RESTRAINED,
            operator=OP_RESTRAINED,
            reason="current_offense_cluster",
            gates=gates,
            g=g,
            tone="restrained",
        )
    if irony:
        return Decision(
            d_t=D_IRONY,
            operator=OP_IRONY,
            reason="repeated_meme_all_gates",
            gates=gates,
            g=g,
        )
    if tsundere:
        return Decision(
            d_t=D_TSUNDERE,
            operator=OP_TSUNDERE,
            reason="affinity_and_concrete_help",
            gates=gates,
            g=g,
        )

    care = w >= CARE_W - float(p)
    light = j >= LIGHT_J
    micro = (j + float(warmth)) >= WARMTH_THRESHOLD
    tone = "light" if light else ("micro_light" if micro else None)
    return Decision(
        d_t=D_DAILY,
        operator=OP_PLAIN,
        reason="daily_default",
        gates=gates,
        care=care,
        light=light,
        micro=micro,
        tone=tone,
        g=g,
    )


choose = select_readout

