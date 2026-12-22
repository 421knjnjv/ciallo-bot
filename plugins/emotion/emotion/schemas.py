"""Typed boundary objects.  Constructors normalise; Engine catches failures."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
import json

from .config import D_DAILY, OP_PLAIN


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on", "是")
    return default


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(init=False)
class Event:
    """One externally supplied message.

    ``at`` is milliseconds on the injected clock.  If omitted, Engine asks its
    injected clock.  A small alias layer keeps host integrations boring.
    """

    channel: str
    author: str
    text: str
    at: Optional[float]
    target: Optional[str]
    mentions: Tuple[str, ...]
    is_private: bool
    topic: Optional[str]
    chain: Optional[str]
    mention_bot: bool
    metadata_conflict: bool
    meme_confirmed: bool

    def __init__(
        self,
        channel: str = "default",
        author: Optional[str] = None,
        text: str = "",
        at: Optional[float] = None,
        target: Optional[str] = None,
        mentions: Optional[Any] = None,
        is_private: bool = False,
        topic: Optional[str] = None,
        chain: Optional[str] = None,
        mention_bot: bool = False,
        metadata_conflict: bool = False,
        meme_confirmed: bool = False,
        **aliases: Any
    ) -> None:
        author = author if author is not None else aliases.get("user", "")
        at = at if at is not None else aliases.get("ts", aliases.get("time"))
        target = target if target is not None else aliases.get(
            "reply_to", aliases.get("reply_target")
        )
        if mentions is None:
            mentions = aliases.get("mentions", ())
        is_private = _as_bool(aliases.get("dm", aliases.get("private")), is_private)
        topic = topic if topic is not None else aliases.get("topic_key")
        chain = chain if chain is not None else aliases.get("chain_id")
        mention_bot = _as_bool(
            aliases.get("at_bot", aliases.get("mentioned_bot")), mention_bot
        )
        metadata_conflict = _as_bool(aliases.get("conflict"), metadata_conflict)

        self.channel = str(channel or "default")
        self.author = str(author or "")
        self.text = str(text or "")[:2000]
        self.at = _as_float(at)
        self.target = None if target is None else str(target)
        if isinstance(mentions, str):
            mentions = (mentions,)
        try:
            self.mentions = tuple(str(item) for item in (mentions or ()))
        except TypeError:
            self.mentions = ()
        self.is_private = bool(is_private)
        self.topic = None if topic in (None, "") else str(topic)
        self.chain = None if chain in (None, "") else str(chain)
        self.mention_bot = bool(mention_bot)
        self.metadata_conflict = bool(metadata_conflict)
        self.meme_confirmed = bool(meme_confirmed)

    @classmethod
    def from_mapping(cls, value: Dict[str, Any]) -> "Event":
        return cls(**dict(value))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "channel": self.channel,
            "author": self.author,
            "text": self.text,
            "at": self.at,
            "target": self.target,
            "mentions": list(self.mentions),
            "is_private": self.is_private,
            "topic": self.topic,
            "chain": self.chain,
            "mention_bot": self.mention_bot,
            "metadata_conflict": self.metadata_conflict,
            "meme_confirmed": self.meme_confirmed,
        }


@dataclass
class Observation:
    event: Optional[Event] = None
    at: float = 0.0
    attributed_to: str = "unknown"
    signals: List[Dict[str, Any]] = field(default_factory=list)
    strength: float = 0.0
    distress: bool = False
    failed: bool = False
    zero_stimulus: bool = False
    reason: str = ""
    current_offense: bool = False
    offense_cluster: bool = False
    tease_cluster: bool = False
    meme_confirmed: bool = False
    help_available: bool = False
    help_request: bool = False
    serious: bool = False
    apology: bool = False
    aversion: bool = False
    repair: bool = False
    out_of_order: bool = False
    state_after: Dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, value: Dict[str, Any]) -> "Observation":
        data = dict(value)
        data.pop("attribution", None)
        data.pop("target", None)
        data.pop("signal_names", None)
        return cls(**data)

    @property
    def attribution(self) -> str:
        return self.attributed_to

    @property
    def target(self) -> str:
        return self.attributed_to

    @property
    def signal_names(self) -> List[str]:
        return [str(item.get("signal")) for item in self.signals]

    def has_signal(self, name: str, minimum: float = None) -> bool:
        for item in self.signals:
            if item.get("signal") == name:
                if minimum is None or float(item.get("strength", 0.0)) >= minimum:
                    return True
        return False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "attributed_to": self.attributed_to,
            "signals": [dict(item) for item in self.signals],
            "strength": self.strength,
            "distress": self.distress,
            "failed": self.failed,
            "zero_stimulus": self.zero_stimulus,
            "reason": self.reason,
            "current_offense": self.current_offense,
            "offense_cluster": self.offense_cluster,
            "tease_cluster": self.tease_cluster,
            "meme_confirmed": self.meme_confirmed,
            "help_available": self.help_available,
            "help_request": self.help_request,
            "serious": self.serious,
            "apology": self.apology,
            "aversion": self.aversion,
            "repair": self.repair,
            "out_of_order": self.out_of_order,
            "state_after": dict(self.state_after),
        }


@dataclass
class Plan:
    d_t: str = D_DAILY
    operator: str = OP_PLAIN
    g: float = 0.75
    prompt: str = ""
    reason: str = ""
    gates: Dict[str, Any] = field(default_factory=dict)
    at: float = 0.0
    channel: str = "default"
    user_pid: str = ""
    quota_used: bool = False
    tone: Optional[str] = None
    care: bool = False
    light: bool = False
    micro: bool = False
    decoration: Optional[str] = None

    @property
    def mode(self) -> str:
        return self.d_t

    @property
    def dt(self) -> str:
        return self.d_t

    @property
    def kind(self) -> str:
        return self.operator

    @property
    def ok(self) -> bool:
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "d_t": self.d_t,
            "operator": self.operator,
            "g": self.g,
            "prompt": self.prompt,
            "reason": self.reason,
            "gates": self.gates,
            "at": self.at,
            "channel": self.channel,
            "user_pid": self.user_pid,
            "quota_used": self.quota_used,
            "tone": self.tone,
            "care": self.care,
            "light": self.light,
            "micro": self.micro,
            "decoration": self.decoration,
        }


@dataclass
class Record:
    at: float = 0.0
    sequence: int = 0
    d_t: str = D_DAILY
    operator: str = OP_PLAIN
    g: float = 0.0
    state: Dict[str, float] = field(default_factory=dict)
    reason: str = ""
    user_pid: str = ""
    channel: str = "default"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "at": self.at,
            "sequence": self.sequence,
            "d_t": self.d_t,
            "operator": self.operator,
            "g": self.g,
            "state": dict(self.state),
            "reason": self.reason,
            "user_pid": self.user_pid,
            "channel": self.channel,
        }


@dataclass
class Result:
    ok: bool = True
    value: Any = None
    error: Optional[str] = None

    def __bool__(self) -> bool:
        return self.ok

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "value": self.value, "error": self.error}


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )

