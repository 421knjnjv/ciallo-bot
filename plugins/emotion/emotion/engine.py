"""Public engine: observe, render, finish, snapshot, restore and replay."""

import copy
import hashlib
import random
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .appraisal import cluster as cluster_mod
from .appraisal import rules
from .appraisal.distress import detect_distress, in_protection, protect
from .config import (
    BASELINE,
    D_DAILY,
    D_IRONY,
    D_SERIOUS,
    D_TSUNDERE,
    DELTAS,
    DOSE_WINDOW_MS,
    FAMILIARITY_THRESHOLD,
    HMAC_SECRET,
    OP_PLAIN,
    P_MAX,
    P_MIN,
    PERMIT_OPERATORS,
    QUOTA_MAX,
    RECENT_TTL_MS,
    REPAIR_FOLLOWUP_ROUNDS,
    REPAIR_WINDOW_MS,
    RULE_VERSION,
    SCHEMA_VERSION,
    TAU,
)
from .display import compose, template
from .dynamics import (
    apply_deltas,
    cap_deltas,
    decay_axes,
    decay_state_dict,
    dose_multiplier,
    external_gain,
)
from .readout import select_readout
from .relations import Relation
from .schemas import Event, Observation, Plan, Record, Result, canonical_json
from .store import Store, StoreError, _migrate, pseudonym


def _new_state(channel: str, private: bool = False) -> Dict[str, Any]:
    return {
        "channel": str(channel),
        "private": bool(private),
        "S": float(BASELINE[0]),
        "W": float(BASELINE[1]),
        "J": float(BASELINE[2]),
        "last_at": None,
        "last_msg_at": None,
        "gap_samples": [],
        "gap_median": 300.0,
        "protect_until": 0.0,
        "recent": [],
        "repair": None,
    }


class Engine:
    """Deterministic emotion kernel with no wall-clock or global RNG use."""

    def __init__(
        self,
        clock=None,
        rng=None,
        store: Optional[Any] = None,
        store_path: Optional[str] = None,
        bot_id: str = "bot",
        hmac_secret: bytes = HMAC_SECRET,
        p: float = 0.0,
    ) -> None:
        self.clock = clock if callable(clock) else (lambda: 0.0)
        self.rng = rng if rng is not None else random.Random(0)
        self.bot_id = str(bot_id or "bot")
        self._secret = hmac_secret
        if store is not None:
            self.store = store
        elif store_path is not None:
            self.store = Store(store_path, secret=hmac_secret)
        else:
            self.store = None
        if self.store is not None and hasattr(self.store, "secret"):
            try:
                self._secret = self.store.secret
            except Exception:
                pass

        self.p = max(P_MIN, min(P_MAX, float(p)))
        self.counters = {"seen": 0, "dropped": 0, "errors": 0, "bypassed": 0}
        self.states: Dict[str, Dict[str, Any]] = {}
        self._relations: Dict[str, Relation] = {}
        self.history: List[Dict[str, Any]] = []
        self.group_closed: set = set()
        self._last_at = 0.0
        self._last_channel = "default"
        self._error_times: List[float] = []
        self.last_observation: Optional[Observation] = None
        self.last_plan: Optional[Plan] = None
        self.last_record: Optional[Record] = None
        self.last_error: Optional[str] = None
        self.rare_disabled = False
        self._pending_save = False

        if self.store is not None:
            try:
                loaded = self.store.load(now_ms=self._clock_value())
                if isinstance(loaded, dict):
                    self.restore(loaded)
                    self.rare_disabled = False
            except Exception as exc:
                self.last_error = str(exc)

    # ------------------------------------------------------------------ time
    def _clock_value(self) -> float:
        try:
            return float(self.clock())
        except Exception:
            return 0.0

    def _now(self, override: Optional[float] = None) -> float:
        if override is not None:
            try:
                return float(override)
            except (TypeError, ValueError):
                pass
        return max(self._clock_value(), float(self._last_at or 0.0))

    # -------------------------------------------------------------- ids/state
    def _pid(self, channel: str, user: str) -> str:
        try:
            if self.store is not None and hasattr(self.store, "pseudonym"):
                return self.store.pseudonym(channel, user)
        except Exception:
            pass
        return pseudonym(channel, user, self._secret)

    def _state(self, channel: str, private: bool = False) -> Dict[str, Any]:
        key = str(channel or "default")
        state = self.states.get(key)
        if state is None:
            state = _new_state(key, private)
            self.states[key] = state
        if private:
            state["private"] = True
        self._last_channel = key
        return state

    def _relation(self, channel: str, user: str, create: bool = True) -> Optional[Relation]:
        pid = self._pid(channel, user)
        relation = self._relations.get(pid)
        if relation is None and create:
            relation = Relation(pid=pid)
            self._relations[pid] = relation
        return relation

    # --------------------------------------------------------------- observe
    def _coerce_event(self, value: Any) -> Event:
        if isinstance(value, Event):
            return value
        if isinstance(value, Mapping):
            return Event.from_mapping(dict(value))
        if hasattr(value, "channel") and hasattr(value, "text"):
            fields = {}
            for name in (
                "channel", "author", "text", "at", "target", "mentions",
                "is_private", "topic", "chain", "mention_bot",
                "metadata_conflict", "meme_confirmed",
            ):
                if hasattr(value, name):
                    fields[name] = getattr(value, name)
            return Event(**fields)
        raise TypeError("invalid_event")

    def _recent_entry(self, event: Event, author_pid: str, item: Mapping[str, Any]) -> Dict[str, Any]:
        rule_parts = str(item.get("rule_id", "")).split(".")
        structured_rule = ".".join(rule_parts[:2]) if len(rule_parts) >= 2 else "rule"
        return {
            "at": float(event.at or 0.0),
            "channel": event.channel,
            "author": author_pid,
            "target": "self" if item.get("target") == "self" else "unknown",
            "signal": str(item.get("signal", "")),
            "strength": float(item.get("strength", 0.0)),
            "rule_id": structured_rule,
            "topic": event.topic,
            "chain": event.chain,
        }

    def _dose_k(self, state: Mapping[str, Any], author_pid: str, signal: str, at: float) -> int:
        count = 0
        for item in state.get("recent", []):
            if item.get("author") != author_pid or item.get("signal") != signal:
                continue
            if 0.0 <= float(at) - float(item.get("at", 0.0)) <= DOSE_WINDOW_MS:
                count += 1
        return count + 1

    def _apply_signals(
        self,
        state: Dict[str, Any],
        event: Event,
        signals: List[Dict[str, Any]],
        author_pid: str,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        at = float(event.at or 0.0)
        last_at = state.get("last_at")
        if last_at is None:
            pre = (
                float(state.get("S", BASELINE[0])),
                float(state.get("W", BASELINE[1])),
                float(state.get("J", BASELINE[2])),
            )
        else:
            pre = decay_axes(
                (
                    float(state.get("S", BASELINE[0])),
                    float(state.get("W", BASELINE[1])),
                    float(state.get("J", BASELINE[2])),
                ),
                at - float(last_at),
            )

        enriched = []
        totals = [0.0, 0.0, 0.0]
        for item in signals:
            signal = str(item.get("signal", ""))
            base = DELTAS.get(signal, (0.0, 0.0, 0.0))
            strength = float(item.get("strength", 0.0))
            k = self._dose_k(state, author_pid, signal, at)
            scale = strength * dose_multiplier(k)
            delta = [base[0] * scale, base[1] * scale, base[2] * scale]
            for index in range(3):
                totals[index] += delta[index]
            new_item = dict(item)
            new_item["k"] = k
            new_item["delta"] = delta
            enriched.append(new_item)

        capped = cap_deltas(totals)
        raw_mass = sum(abs(item) for item in totals)
        final_scale = 1.0 if raw_mass <= 1e-12 else min(1.0, 0.25 / raw_mass)
        for item in enriched:
            item["applied_delta"] = [value * final_scale for value in item["delta"]]

        after = apply_deltas(pre, capped)
        state["S"], state["W"], state["J"] = after
        state["last_at"] = at

        entries = []
        for item in enriched:
            if item.get("signal") in ("question",):
                continue
            if sum(abs(value) for value in item["applied_delta"]) <= 1e-12:
                if item.get("signal") != "distress":
                    continue
            entries.append(self._recent_entry(event, author_pid, item))
        return enriched, entries

    def observe(self, event: Any, now: Optional[float] = None) -> Observation:
        self.counters["seen"] = int(self.counters.get("seen", 0)) + 1
        try:
            ev = self._coerce_event(event)
            at = now if now is not None else ev.at
            if at is None:
                at = self._clock_value()
            at = float(at)
            if at < 0:
                raise ValueError("negative_time")
            ev.at = at
            state = self._state(ev.channel, ev.is_private)
            attribution = rules.attribute(ev, self.bot_id)

            if at < float(self._last_at or 0.0):
                distress = detect_distress(ev.text)
                if distress:
                    protect(state, at)
                observation = Observation(
                    event=ev,
                    at=at,
                    attributed_to=attribution,
                    distress=distress,
                    zero_stimulus=True,
                    out_of_order=True,
                    reason="out_of_order_distress_only",
                    state_after=self._axes(state),
                )
                self.counters["dropped"] = int(self.counters.get("dropped", 0)) + 1
                self.last_observation = observation
                self._persist(at)
                return observation

            self._last_at = max(float(self._last_at or 0.0), at)
            self._last_channel = ev.channel
            self._prune_relations(at)
            if ev.is_private:
                state["private"] = True

            if not ev.is_private:
                if state.get("last_msg_at") is not None:
                    state["gap_samples"] = cluster_mod.update_gap_samples(
                        state.get("gap_samples", []), state.get("last_msg_at"), at
                    )
                    state["gap_median"] = cluster_mod.gap_median(
                        state.get("gap_samples", [])
                    )
                state["last_msg_at"] = at

            self._prune_recent(state, at)
            distress = detect_distress(ev.text)
            if distress:
                protect(state, at)

            author_pid = self._pid(ev.channel, ev.author)
            relation = None
            if attribution == "self":
                relation = self._relation(ev.channel, ev.author)
                if relation is not None:
                    relation.add_direct_turn(at)
            elif ev.author:
                # Idle metadata may age out, but a bystander does not earn turns.
                relation = self._relations.get(author_pid)
                if relation is not None:
                    relation.touch(at)

            try:
                result = rules.evaluate(ev, bot_id=self.bot_id, state=state)
            except Exception as exc:
                self.last_error = str(exc)
                observation = Observation(
                    event=ev,
                    at=at,
                    attributed_to=attribution,
                    distress=distress,
                    failed=True,
                    zero_stimulus=True,
                    reason="appraisal_failed",
                    state_after=self._axes(state),
                )
                self.last_observation = observation
                self._persist(at)
                return observation

            if attribution == "unknown":
                deescalate = [
                    item for item in result.get("signals", [])
                    if item.get("signal") == "deescalate"
                ]
                repair_now = False
                if deescalate:
                    enriched, entries = self._apply_signals(
                        state, ev, deescalate, author_pid
                    )
                    state["recent"] = (state.get("recent", []) + entries)[-32:]
                    state["repair"] = self._repair_marker(ev, author_pid, at)
                    repair_now = True
                    result = dict(result)
                    result["signals"] = enriched
                observation = Observation(
                    event=ev,
                    at=at,
                    attributed_to="unknown",
                    signals=result.get("signals", []),
                    strength=max(
                        [float(item.get("strength", 0.0)) for item in result.get("signals", [])]
                        or [0.0]
                    ),
                    distress=distress,
                    zero_stimulus=not repair_now,
                    reason="bystander_repair" if repair_now else "bystander_gap_distress_only",
                    repair=repair_now,
                    state_after=self._axes(state),
                )
                self.last_observation = observation
                self._persist(at)
                return observation

            signals = list(result.get("signals", []))
            if result.get("apology"):
                state["recent"] = cluster_mod.clear_cluster(
                    state.get("recent", []),
                    channel=ev.channel,
                    author=author_pid,
                    topic=ev.topic,
                    chain=ev.chain,
                )
                state["repair"] = None

            if result.get("current_offense"):
                state["repair"] = None

            enriched, entries = self._apply_signals(state, ev, signals, author_pid)
            state["recent"] = (state.get("recent", []) + entries)[-32:]

            repair_now = False
            deescalated = any(item.get("signal") == "deescalate" for item in enriched)
            if deescalated:
                state["repair"] = self._repair_marker(ev, author_pid, at)
                repair_now = True
            else:
                followup = self._repair_followup(state, ev, at)
                repair_now = bool(followup)

            current_entry = self._cluster_entry(ev, author_pid)
            window = cluster_mod.adaptive_window(state.get("gap_samples", []))
            offense_count = cluster_mod.cluster_count(
                state.get("recent", []),
                current_entry,
                now_ms=at,
                window_s=window,
                signals=("insult",),
            )
            tease_count = cluster_mod.cluster_count(
                state.get("recent", []),
                current_entry,
                now_ms=at,
                window_s=window,
                signals=("tease",),
            )
            offense_cluster = offense_count >= 2
            tease_cluster = tease_count >= 2
            meme_confirmed = bool(
                ev.meme_confirmed
                or (tease_cluster and (ev.topic is not None or ev.chain is not None))
            )
            observation = Observation(
                event=ev,
                at=at,
                attributed_to=attribution,
                signals=enriched,
                strength=max(
                    [float(item.get("strength", 0.0)) for item in enriched] or [0.0]
                ),
                distress=distress,
                failed=False,
                zero_stimulus=bool(result.get("zero_stimulus")),
                reason=str(result.get("reason", "signals")),
                current_offense=bool(result.get("current_offense")),
                offense_cluster=offense_cluster,
                tease_cluster=tease_cluster,
                meme_confirmed=meme_confirmed,
                help_available=bool(result.get("help_available")),
                help_request=bool(result.get("help_request")),
                serious=bool(result.get("serious")),
                apology=bool(result.get("apology")),
                aversion=bool(result.get("aversion")),
                repair=repair_now,
                state_after=self._axes(state),
            )
            self.last_observation = observation
            self._persist(at)
            return observation
        except Exception as exc:
            self.last_error = str(exc)
            self.counters["errors"] = int(self.counters.get("errors", 0)) + 1
            observation = Observation(
                at=self._now(now),
                attributed_to="unknown",
                failed=True,
                zero_stimulus=True,
                reason="observe_failed",
            )
            self.last_observation = observation
            return observation

    def _cluster_entry(self, event: Event, author_pid: str) -> Dict[str, Any]:
        return {
            "channel": event.channel,
            "author": author_pid,
            "target": "self",
            "topic": event.topic,
            "chain": event.chain,
        }

    def _repair_marker(self, event: Event, author_pid: str, at: float) -> Dict[str, Any]:
        return {
            "at": float(at),
            "valid_until": float(at) + REPAIR_WINDOW_MS,
            "topic": event.topic,
            "chain": event.chain,
            "author": author_pid,
            "followups": 0,
        }

    def _same_repair_context(self, repair: Mapping[str, Any], event: Event) -> bool:
        topic = event.topic
        chain = event.chain
        return (
            (topic is not None and repair.get("topic") == topic)
            or (chain is not None and repair.get("chain") == chain)
        )

    def _repair_followup(self, state: Dict[str, Any], event: Event, at: float) -> bool:
        repair = state.get("repair")
        if not repair:
            return False
        if at > float(repair.get("valid_until", 0.0)):
            state["repair"] = None
            return False
        if not self._same_repair_context(repair, event):
            state["repair"] = None
            return False
        repair["followups"] = int(repair.get("followups", 0)) + 1
        return int(repair["followups"]) <= REPAIR_FOLLOWUP_ROUNDS and float(
            state.get("S", 0.0)
        ) > 0.24

    def _prune_recent(self, state: Dict[str, Any], now: float) -> None:
        cutoff = float(now) - RECENT_TTL_MS
        recent = [
            item for item in state.get("recent", [])
            if float(item.get("at", 0.0)) >= cutoff
        ]
        state["recent"] = recent[-32:]
        repair = state.get("repair")
        if repair and float(now) > float(repair.get("valid_until", 0.0)):
            state["repair"] = None

    def _prune_relations(self, now: float) -> None:
        for pid in list(self._relations):
            if self._relations[pid].idle(now):
                del self._relations[pid]

    # ---------------------------------------------------------------- render
    def _warmth(self, channel: str, user: str, at: float) -> float:
        current = self.states.get(channel)
        if current is not None and current.get("private"):
            return 0.0
        best = 0.0
        for other, state in self.states.items():
            if other == channel or state.get("private"):
                continue
            last_at = state.get("last_at")
            j = float(state.get("J", BASELINE[2]))
            if last_at is not None and float(at) > float(last_at):
                j = decay_axes(
                    (
                        float(state.get("S", BASELINE[0])),
                        float(state.get("W", BASELINE[1])),
                        j,
                    ),
                    float(at) - float(last_at),
                )[2]
            best = max(best, max(0.0, j - BASELINE[2]))
        return min(0.04, best * 0.20)

    def render(
        self,
        observation: Optional[Observation] = None,
        *,
        now: Optional[float] = None,
        user: Optional[str] = None,
        channel: Optional[str] = None,
        body: Optional[str] = None,
        anchors: Optional[Iterable[str]] = None,
        compensate: Optional[bool] = None,
    ) -> Plan:
        try:
            obs = observation or self.last_observation
            if obs is None:
                obs = Observation(attributed_to="self", reason="empty_render")
            if not isinstance(obs, Observation):
                obs = Observation.from_dict(dict(obs)) if isinstance(obs, Mapping) else obs
            at = self._now(now)
            if obs.at and at < obs.at:
                at = obs.at
            channel = channel or (
                obs.event.channel if obs.event is not None else self._last_channel
            )
            state = self.states.get(channel)
            rare_disabled = self.rare_disabled or state is None
            if state is None:
                state = _new_state(channel)
            user = user or (
                obs.event.author if obs.event is not None else ""
            )
            relation = self._relation(channel, user, create=False) if user else None
            permits = relation.permits() if relation is not None else {
                name: False for name in PERMIT_OPERATORS
            }
            familiar = relation.r if relation is not None else 0.0
            quota = relation.quota if relation is not None else 0
            repair_followups = (
                int((state.get("repair") or {}).get("followups", 0))
                if state.get("repair")
                else 0
            )
            warmth = self._warmth(channel, user, at)
            closed = channel in self.group_closed
            decision = select_readout(
                state,
                obs,
                permits=permits,
                familiar=familiar,
                quota=quota,
                now_ms=at,
                p=self.p,
                warmth=warmth,
                group_closed=closed,
                rare_disabled=rare_disabled,
                repair_followup=repair_followups,
            )
            quota_used = False
            if decision.operator in ("irony", "tsundere") and relation is not None:
                quota_used = relation.consume_quota()
                if not quota_used:
                    # Defensive fallback: no quota means no rare operator.
                    decision = select_readout(
                        state,
                        obs,
                        permits={name: False for name in PERMIT_OPERATORS},
                        familiar=familiar,
                        quota=0,
                        now_ms=at,
                        p=self.p,
                        warmth=warmth,
                        group_closed=closed,
                        rare_disabled=True,
                        repair_followup=repair_followups,
                    )
            distress = bool(obs.distress or in_protection(state, at))
            prompt = template(
                decision.d_t,
                tone=decision.tone,
                care=decision.care,
                light=decision.light,
                micro=decision.micro,
                distress=distress,
            )
            decoration = None
            if decision.d_t == D_IRONY:
                decoration = "这梗可真新鲜"
            elif decision.d_t == D_TSUNDERE:
                decoration = "才没特意准备"
            if body:
                prompt = compose(
                    body,
                    decision.d_t,
                    anchors=anchors,
                    compensate=compensate,
                    g=decision.g,
                )
            gates = dict(decision.gates)
            gates["meta"] = {
                "g": decision.g,
                "r": familiar,
                "quota": quota,
                "quota_used": quota_used,
                "warmth": warmth,
                "group_closed": closed,
                "rare_disabled": rare_disabled,
                "p": self.p,
            }
            plan = Plan(
                d_t=decision.d_t,
                operator=decision.operator,
                g=decision.g,
                prompt=prompt,
                reason=decision.reason,
                gates=gates,
                at=at,
                channel=channel,
                user_pid=self._pid(channel, user) if user else "",
                quota_used=quota_used,
                tone=decision.tone,
                care=decision.care,
                light=decision.light,
                micro=decision.micro,
                decoration=decoration,
            )
            self.last_plan = plan
            self._persist(at)
            return plan
        except Exception as exc:
            self.last_error = str(exc)
            self.rare_disabled = True
            at = self._now(now)
            state = self.states.get(channel or self._last_channel)
            s = float((state or {}).get("S", BASELINE[0]))
            j = float((state or {}).get("J", BASELINE[2]))
            plan = Plan(
                d_t=D_DAILY,
                operator=OP_PLAIN,
                g=external_gain(s, j),
                prompt=template(D_DAILY),
                reason="render_read_failure_plain",
                gates={"failure": {"pass": False, "error": "render_failed"}},
                at=at,
                channel=channel or self._last_channel,
            )
            self.last_plan = plan
            return plan

    # ---------------------------------------------------------------- finish
    def finish(
        self,
        plan: Optional[Plan] = None,
        *,
        sent: Optional[bool] = True,
        now: Optional[float] = None,
    ) -> Plan:
        try:
            final = plan or self.last_plan
            if final is None:
                final = self.render(now=now)
            at = self._now(now)
            if final.d_t in (D_IRONY, D_TSUNDERE):
                relation = self._relations.get(final.user_pid)
                valid = bool(
                    relation is not None
                    and relation.allowed(final.operator)
                    and final.channel not in self.group_closed
                )
                if not valid:
                    final = Plan(
                        d_t=D_DAILY,
                        operator=OP_PLAIN,
                        g=final.g,
                        prompt=template(D_DAILY),
                        reason="revalidation_downgraded",
                        gates=dict(final.gates, revalidation={"pass": False}),
                        at=final.at,
                        channel=final.channel,
                        user_pid=final.user_pid,
                        quota_used=final.quota_used,
                    )
            state = self.states.get(final.channel, _new_state(final.channel))
            record = Record(
                at=at,
                sequence=len(self.history) + 1,
                d_t=final.d_t,
                operator=final.operator,
                g=final.g,
                state=self._axes(state),
                reason=final.reason,
                user_pid=final.user_pid,
                channel=final.channel,
            )
            self.history.append(record.to_dict())
            self.last_record = record
            self.last_plan = final
            # ``sent is None`` means delivery outcome unknown.  The quota is
            # already consumed, and the kernel deliberately does not resend.
            self._persist(at)
            return final
        except Exception as exc:
            self.last_error = str(exc)
            self.counters["errors"] = int(self.counters.get("errors", 0)) + 1
            fallback = Plan(
                d_t=D_SERIOUS,
                operator=OP_PLAIN,
                g=0.0,
                prompt=template(D_SERIOUS),
                reason="finish_failed_plain",
                at=self._now(now),
            )
            self.last_plan = fallback
            return fallback

    # -------------------------------------------------------------- snapshot
    def _axes(self, state: Mapping[str, Any]) -> Dict[str, float]:
        return {
            "S": float(state.get("S", BASELINE[0])),
            "W": float(state.get("W", BASELINE[1])),
            "J": float(state.get("J", BASELINE[2])),
        }

    def snapshot(self, now: Optional[float] = None) -> Dict[str, Any]:
        at = self._now(now)
        self._prune_relations(at)
        history_cutoff = at - 7 * 24 * 60 * 60 * 1000
        self.history = [
            item for item in self.history
            if float(item.get("at", 0.0)) >= history_cutoff
        ]
        states = copy.deepcopy(self.states)
        relations = {
            pid: relation.to_dict()
            for pid, relation in sorted(self._relations.items(), key=lambda item: item[0])
        }
        last_state = states.get(self._last_channel)
        if last_state is None and states:
            last_state = states[sorted(states)[0]]
        axes = self._axes(last_state or _new_state(self._last_channel))
        snapshot = {
            "schema": SCHEMA_VERSION,
            "rule_version": RULE_VERSION,
            "saved_at": at,
            "clock": at,
            "channel": self._last_channel,
            "S": axes["S"],
            "W": axes["W"],
            "J": axes["J"],
            "gap_median": float((last_state or {}).get("gap_median", 300.0)),
            "protect_until": float((last_state or {}).get("protect_until", 0.0)),
            "recent": copy.deepcopy((last_state or {}).get("recent", [])),
            "p": self.p,
            "counters": {
                "seen": int(self.counters.get("seen", 0)),
                "dropped": int(self.counters.get("dropped", 0)),
                "errors": int(self.counters.get("errors", 0)),
                "bypassed": int(self.counters.get("bypassed", 0)),
            },
            "states": states,
            "relations": relations,
            "history": copy.deepcopy(self.history),
            "group_closed": sorted(self.group_closed),
            "last_plan": self._plan_summary() if self.last_plan else None,
            "reason": self.last_plan.reason if self.last_plan else "no_plan",
        }
        return snapshot

    def _plan_summary(self) -> Dict[str, Any]:
        value = self.last_plan.to_dict() if self.last_plan else {}
        value.pop("prompt", None)
        return value

    def weekly_snapshot(self) -> Dict[str, float]:
        """The only weekly persistence payload: the bounded personality p."""

        return {"p": self.p}

    def snapshot_hash(self, snapshot: Optional[Dict[str, Any]] = None) -> str:
        value = snapshot if snapshot is not None else self.snapshot()
        return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()

    def restore(self, snapshot: Any) -> Result:
        try:
            if isinstance(snapshot, str):
                import json
                snapshot = json.loads(snapshot)
            if not isinstance(snapshot, Mapping):
                raise TypeError("snapshot_not_mapping")
            data = _migrate(dict(snapshot))
            states = {}
            for channel, value in dict(data.get("states", {})).items():
                state = _new_state(str(channel), bool(value.get("private", False)))
                for key in (
                    "S", "W", "J", "last_at", "last_msg_at", "gap_median",
                    "protect_until", "recent", "repair",
                ):
                    if key in value:
                        state[key] = copy.deepcopy(value[key])
                state["channel"] = str(channel)
                states[str(channel)] = state
            relations = {}
            for pid, value in dict(data.get("relations", {})).items():
                if isinstance(value, Relation):
                    relation = value
                else:
                    relation = Relation.from_dict(dict(value))
                relation.pid = str(pid)
                relations[str(pid)] = relation
            counters = {
                "seen": 0, "dropped": 0, "errors": 0, "bypassed": 0,
            }
            counters.update(
                {str(k): int(v) for k, v in dict(data.get("counters", {})).items()
                 if k in counters}
            )
            self.states = states
            self._relations = relations
            self.history = list(data.get("history", []))
            self.group_closed = set(str(item) for item in data.get("group_closed", []))
            self.p = max(P_MIN, min(P_MAX, float(data.get("p", 0.0))))
            self.counters = counters
            self._last_at = float(data.get("clock", 0.0) or 0.0)
            self._last_channel = str(
                data.get("channel")
                or (next(iter(states)) if states else "default")
            )
            self.last_plan = None
            self.last_observation = None
            self.rare_disabled = False
            self._pending_save = False
            self.last_error = None
            return Result(True, value=True)
        except Exception as exc:
            self.last_error = str(exc)
            return Result(False, value=False, error=str(exc))

    # -------------------------------------------------------------- controls
    def advance(self, now: Optional[float] = None) -> Dict[str, Any]:
        try:
            at = self._now(now)
            for state in self.states.values():
                last_at = state.get("last_at")
                if last_at is not None and at > float(last_at):
                    values = decay_axes(
                        (
                            float(state.get("S", BASELINE[0])),
                            float(state.get("W", BASELINE[1])),
                            float(state.get("J", BASELINE[2])),
                        ),
                        at - float(last_at),
                    )
                    state["S"], state["W"], state["J"] = values
                    state["last_at"] = at
                repair = state.get("repair")
                if repair and at > float(repair.get("valid_until", 0.0)):
                    state["repair"] = None
            self._last_at = max(float(self._last_at or 0.0), at)
            self._persist(at)
            return self.snapshot(at)
        except Exception as exc:
            self.last_error = str(exc)
            return self.snapshot()

    def forget(self, channel: str, user: str) -> Result:
        try:
            pid = self._pid(channel, user)
            self._relations.pop(pid, None)
            state = self.states.get(channel)
            if state is not None:
                state["recent"] = [
                    item for item in state.get("recent", [])
                    if item.get("author") != pid
                ]
                repair = state.get("repair")
                if repair and repair.get("author") == pid:
                    state["repair"] = None
            self.history = [
                item for item in self.history if item.get("user_pid") != pid
            ]
            self._persist(self._now())
            return Result(True, value=True)
        except Exception as exc:
            self.last_error = str(exc)
            return Result(False, value=False, error=str(exc))

    def set_permit(
        self,
        channel: str,
        user: str,
        operator: str,
        allowed: bool,
        *,
        actor: Optional[str] = None,
    ) -> Result:
        if actor is not None and actor != user:
            return Result(False, value=False, error="only_self_may_change_permit")
        relation = self._relation(channel, user)
        if relation is None or not relation.set_permit(operator, allowed):
            return Result(False, value=False, error="unknown_operator")
        self._persist(self._now())
        return Result(True, value=bool(allowed))

    def grant_permit(
        self, channel: str, user: str, operator: str, *, actor: Optional[str] = None
    ) -> Result:
        return self.set_permit(channel, user, operator, True, actor=actor)

    def revoke_permit(
        self, channel: str, user: str, operator: str, *, actor: Optional[str] = None
    ) -> Result:
        return self.set_permit(channel, user, operator, False, actor=actor)

    def is_permitted(self, channel: str, user: str, operator: str) -> bool:
        relation = self._relation(channel, user, create=False)
        return bool(
            relation is not None
            and relation.allowed(operator)
            and channel not in self.group_closed
        )

    def close_group(self, channel: str, closed: bool = True) -> Result:
        if closed:
            self.group_closed.add(str(channel))
        else:
            self.group_closed.discard(str(channel))
        self._persist(self._now())
        return Result(True, value=bool(closed))

    def set_p(self, value: float) -> float:
        try:
            self.p = max(P_MIN, min(P_MAX, float(value)))
        except (TypeError, ValueError):
            self.p = 0.0
        self._persist(self._now())
        return self.p

    def set_quota(self, channel: str, user: str, value: int = 1) -> Result:
        relation = self._relation(channel, user)
        if relation is None:
            return Result(False, value=False, error="relation_missing")
        try:
            relation.quota = max(0, min(QUOTA_MAX, int(value)))
        except (TypeError, ValueError):
            return Result(False, value=False, error="invalid_quota")
        self._persist(self._now())
        return Result(True, value=relation.quota)

    def seed_relation(
        self,
        channel: str,
        user: str,
        *,
        turns: Optional[int] = None,
        quota: Optional[int] = None,
        permits: Optional[Mapping[str, bool]] = None,
    ) -> Relation:
        relation = self._relation(channel, user)
        if turns is not None:
            total = max(0, int(turns))
            relation.turns_n = total
            relation.day_counts = {}
            now = self._now()
            remaining = total
            offset = 0
            from .relations import _day_key
            while remaining > 0:
                count = min(3, remaining)
                key = _day_key(now - offset * 24 * 60 * 60 * 1000)
                relation.day_counts[key] = count
                remaining -= count
                offset += 1
        if quota is not None:
            relation.quota = max(0, min(QUOTA_MAX, int(quota)))
        if permits:
            for name in PERMIT_OPERATORS:
                if name in permits:
                    relation.permit[name] = bool(permits[name])
        return relation

    def familiarity(self, channel: str, user: str) -> float:
        relation = self._relation(channel, user, create=False)
        return relation.r if relation is not None else 0.0

    # -------------------------------------------------------------- replay
    def replay(
        self,
        events: Iterable[Any],
        *,
        seed: Optional[Any] = None,
        runs: int = 3,
    ) -> Dict[str, Any]:
        try:
            event_values = list(events)
            seeds = int(seed or 0)
            snapshots = []
            hashes = []
            plans = []
            for _ in range(max(1, int(runs))):
                replay_engine = Engine(
                    clock=lambda: 0.0,
                    rng=random.Random(seeds),
                    store=None,
                    bot_id=self.bot_id,
                    hmac_secret=self._secret,
                    p=self.p,
                )
                run_plans = []
                for item in event_values:
                    observation = replay_engine.observe(item)
                    plan = replay_engine.render(observation)
                    plan = replay_engine.finish(plan)
                    run_plans.append(plan.to_dict())
                value = replay_engine.snapshot(now=replay_engine._last_at)
                snapshots.append(value)
                hashes.append(replay_engine.snapshot_hash(value))
                plans.append(run_plans)
            return {
                "hashes": hashes,
                "hash": hashes[0] if hashes else "",
                "identical": len(set(hashes)) <= 1,
                "snapshots": snapshots,
                "plans": plans,
            }
        except Exception as exc:
            self.last_error = str(exc)
            return {
                "hashes": [],
                "hash": "",
                "identical": False,
                "snapshots": [],
                "plans": [],
                "error": str(exc),
            }

    # ------------------------------------------------------------- persistence
    def _persist(self, now: Optional[float] = None) -> bool:
        if self.store is None:
            return True
        at = self._now(now)
        try:
            saved = self.store.save(self.snapshot(at))
            if saved is False:
                raise StoreError("save_returned_false")
            self._pending_save = False
            return True
        except Exception as exc:
            self.last_error = str(exc)
            self._pending_save = True
            self.counters["errors"] = int(self.counters.get("errors", 0)) + 1
            self._error_times.append(at)
            self._error_times = [
                item for item in self._error_times if at - item <= 5 * 60 * 1000
            ]
            if len(self._error_times) >= 3:
                self.counters["bypassed"] = int(self.counters.get("bypassed", 0)) + 1
                self._error_times = []
            return False

