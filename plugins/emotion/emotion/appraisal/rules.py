"""Clause splitting, attribution, exclusion rules and signal extraction."""

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..config import REPAIR_WINDOW_MS
from . import lexicon_zh as lex
from .distress import (
    detect_distress,
    has_machine_context,
    is_negated,
    is_reported,
    strip_quotes,
)

_CLAUSE_RE = re.compile(r"[^，,。！？!?；;\n]+[，,。！？!?；;\n]?")


def split_clauses(text: str) -> List[str]:
    value = (text or "").strip()
    if not value:
        return []
    clauses = [match.group(0).strip() for match in _CLAUSE_RE.finditer(value)]
    return [item for item in clauses if item and not re.fullmatch(r"[，,。！？!?；;\n]+", item)]


def attribute(event: Any, bot_id: str) -> str:
    """Only private / direct reply / explicit mention are attributable to self."""

    if bool(getattr(event, "metadata_conflict", False)):
        return "unknown"
    if bool(getattr(event, "is_private", False)):
        return "self"
    if getattr(event, "target", None) == bot_id:
        return "self"
    mentions = tuple(getattr(event, "mentions", ()) or ())
    if bool(getattr(event, "mention_bot", False)) or bot_id in mentions:
        return "self"
    return "unknown"


def _term_match(text: str, terms: Sequence[str]) -> Optional[Tuple[str, int]]:
    lowered = (text or "").lower()
    for term in terms:
        position = lowered.find(term.lower())
        if position >= 0:
            return term, position
    return None


def _weak(text: str) -> bool:
    return any(modifier in (text or "") for modifier in lex.WEAK_MODIFIERS)


def _strength(text: str, default: float = 1.0) -> float:
    return 0.5 if _weak(text) else float(default)


def _rhetorical(text: str) -> bool:
    value = text or ""
    return value.rstrip().endswith(("?", "？")) or any(
        marker in value for marker in ("难道", "怎么会", "岂不是", "是不是")
    )


def _multi_person(text: str) -> bool:
    return any(marker in (text or "") for marker in lex.MULTI_PERSON)


def negative_allowed(clause: str) -> bool:
    """Negation, rhetorical questions, reported speech, quotes, mixed targets."""

    scrubbed = strip_quotes(clause)
    if not scrubbed:
        return False
    if is_reported(scrubbed) or _rhetorical(scrubbed) or _multi_person(scrubbed):
        return False
    return True


def _question(clause: str) -> bool:
    value = (clause or "").strip()
    return value.endswith(("?", "？")) or any(
        marker in value for marker in lex.QUESTION_MARKERS
    )


def _recent_offense_context(event: Any, state: Optional[Dict[str, Any]]) -> bool:
    if not state:
        return False
    repair = state.get("repair")
    if repair and float(getattr(event, "at", 0.0) or 0.0) <= float(
        repair.get("valid_until", 0.0)
    ):
        return False
    topic = getattr(event, "topic", None)
    chain = getattr(event, "chain", None)
    if topic is None and chain is None:
        return False
    now = float(getattr(event, "at", 0.0) or 0.0)
    for item in state.get("recent", []):
        if item.get("signal") != "insult" or float(item.get("strength", 0.0)) < 0.5:
            continue
        if now - float(item.get("at", 0.0)) > REPAIR_WINDOW_MS:
            continue
        if topic is not None and item.get("topic") == topic:
            return True
        if chain is not None and item.get("chain") == chain:
            return True
    return False


def _help_available(text: str) -> bool:
    return any(term in (text or "") for term in lex.HELP_AVAILABLE)


def _help_request(text: str) -> bool:
    return any(term in (text or "") for term in lex.HELP_REQUEST)


def _is_serious(text: str) -> bool:
    return any(term in (text or "") for term in lex.SERIOUS)


def _is_aversion(text: str) -> bool:
    return any(term in (text or "") for term in lex.AVERSION)


def _candidate_for_clause(
    clause: str,
    *,
    event: Any,
    state: Optional[Dict[str, Any]],
    attribution: str,
) -> Optional[Dict[str, Any]]:
    scrubbed = strip_quotes(clause)
    if not scrubbed:
        return None

    if detect_distress(scrubbed):
        return {
            "signal": "distress",
            "target": attribution,
            "strength": 1.0,
            "rule_id": "distress.detect",
            "clause": clause,
        }

    allowed_negative = negative_allowed(clause)
    candidates: List[Dict[str, Any]] = []

    match = _term_match(scrubbed, lex.APOLOGIZE)
    if match:
        candidates.append(
            {
                "signal": "apologize",
                "target": attribution,
                "strength": _strength(scrubbed),
                "rule_id": "lexicon.apologize." + match[0],
                "clause": clause,
            }
        )

    if _recent_offense_context(event, state):
        match = _term_match(scrubbed, lex.DEESCALATE)
        if match:
            candidates.append(
                {
                    "signal": "deescalate",
                    "target": "unknown" if attribution != "self" else attribution,
                    "strength": _strength(scrubbed),
                    "rule_id": "lexicon.deescalate." + match[0],
                    "clause": clause,
                }
            )

    if allowed_negative:
        match = _term_match(scrubbed, lex.INSULT)
        if match and not is_negated(scrubbed, match[1], match[0]):
            candidates.append(
                {
                    "signal": "insult",
                    "target": attribution,
                    "strength": _strength(scrubbed),
                    "rule_id": "lexicon.insult." + match[0],
                    "clause": clause,
                }
            )

        match = _term_match(scrubbed, lex.TEASE)
        if match and not is_negated(scrubbed, match[1], match[0]):
            candidates.append(
                {
                    "signal": "tease",
                    "target": attribution,
                    "strength": _strength(scrubbed),
                    "rule_id": "lexicon.tease." + match[0],
                    "clause": clause,
                }
            )

    match = _term_match(scrubbed, lex.THANKS)
    if match:
        candidates.append(
            {
                "signal": "thanks",
                "target": attribution,
                "strength": _strength(scrubbed),
                "rule_id": "lexicon.thanks." + match[0],
                "clause": clause,
            }
        )

    match = _term_match(scrubbed, lex.CARE)
    if match:
        candidates.append(
            {
                "signal": "care",
                "target": attribution,
                "strength": _strength(scrubbed),
                "rule_id": "lexicon.care." + match[0],
                "clause": clause,
            }
        )

    match = _term_match(scrubbed, lex.MEME)
    if match:
        candidates.append(
            {
                "signal": "meme",
                "target": attribution,
                "strength": _strength(scrubbed),
                "rule_id": "lexicon.meme." + match[0],
                "clause": clause,
            }
        )

    match = _term_match(scrubbed, lex.PRAISE)
    if match:
        candidates.append(
            {
                "signal": "praise",
                "target": attribution,
                "strength": _strength(scrubbed),
                "rule_id": "lexicon.praise." + match[0],
                "clause": clause,
            }
        )

    if candidates:
        # One score per clause.  Negative signals take precedence when present,
        # and the remaining list is stable by priority above.
        negatives = [item for item in candidates if item["signal"] in ("insult", "tease")]
        return (negatives or candidates)[0]

    if _question(clause):
        return {
            "signal": "question",
            "target": attribution,
            "strength": 1.0,
            "rule_id": "rules.question",
            "clause": clause,
        }
    return None


def evaluate(
    event: Any,
    *,
    bot_id: str,
    state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return structured evidence and auxiliary readout inputs.

    The function never returns or stores the source text.
    """

    attribution = attribute(event, bot_id)
    clauses = split_clauses(getattr(event, "text", ""))
    signals: List[Dict[str, Any]] = []
    seen = set()
    for clause in clauses:
        item = _candidate_for_clause(
            clause, event=event, state=state, attribution=attribution
        )
        if item is None or item["signal"] in seen:
            continue
        seen.add(item["signal"])
        signals.append(item)

    distress = detect_distress(getattr(event, "text", ""))
    if distress and "distress" not in seen:
        signals.append(
            {
                "signal": "distress",
                "target": attribution,
                "strength": 1.0,
                "rule_id": "distress.detect",
                "clause": "",
            }
        )

    text = getattr(event, "text", "") or ""
    help_request = _help_request(text)
    help_available = _help_available(text)
    apology = any(item["signal"] == "apologize" for item in signals)
    serious = _is_serious(text)
    aversion = _is_aversion(text)
    current_offense = any(
        item["signal"] == "insult" and float(item["strength"]) >= 0.5
        for item in signals
    )
    tease_full = any(
        item["signal"] == "tease" and float(item["strength"]) >= 1.0
        for item in signals
    )
    non_zero = [item for item in signals if item["signal"] not in ("question", "distress")]
    zero_stimulus = not non_zero
    reason_parts = []
    if distress:
        reason_parts.append("distress")
    if current_offense:
        reason_parts.append("offense")
    if help_request:
        reason_parts.append("help_request")
    if serious:
        reason_parts.append("serious")
    if apology:
        reason_parts.append("apology")
    if not reason_parts:
        reason_parts.append("no_signal" if zero_stimulus else "signals")

    return {
        "attribution": attribution,
        "signals": signals,
        "distress": distress,
        "help_available": help_available,
        "help_request": help_request,
        "serious": serious,
        "apology": apology,
        "aversion": aversion,
        "current_offense": current_offense,
        "tease_full": tease_full,
        "zero_stimulus": zero_stimulus,
        "reason": ",".join(reason_parts),
    }

