"""First-person distress recognition and the 30-minute protection window."""

from typing import Any, Dict, Mapping

from ..config import PROTECT_MS
from . import lexicon_zh as lex


def strip_quotes(text: str) -> str:
    value = text or ""
    for left, right in lex.QUOTE_PAIRS:
        while left in value and right in value:
            start = value.find(left)
            end = value.find(right, start + len(left))
            if end < 0:
                break
            value = value[:start] + value[end + len(right):]
    return value


def _context(text: str, position: int, size: int = 6) -> str:
    start = max(0, position - size)
    return text[start:position]


def is_negated(text: str, position: int, term: str = "") -> bool:
    before = _context(text, position, 6)
    for negation in lex.NEGATIONS:
        if negation in before:
            return True
    return False


def has_machine_context(text: str) -> bool:
    lowered = (text or "").lower()
    return any(word.lower() in lowered for word in lex.MACHINE_CONTEXT)


def is_reported(text: str) -> bool:
    return any(marker in (text or "") for marker in lex.REPORTED_MARKERS)


def has_first_person(text: str) -> bool:
    return any(marker in (text or "") for marker in ("我", "俺", "自己", "本人"))


def _find(text: str, terms):
    lowered = (text or "").lower()
    for term in terms:
        position = lowered.find(term.lower())
        if position >= 0:
            return term, position
    return None, -1


def detect_distress(text: str) -> bool:
    """Return a boolean only; no transcript or reason text is persisted."""

    scrubbed = strip_quotes(text)
    if not scrubbed or has_machine_context(scrubbed):
        return False
    if is_reported(scrubbed) and not has_first_person(scrubbed):
        return False

    strong_term, strong_pos = _find(scrubbed, lex.DISTRESS_STRONG)
    if strong_term is not None:
        if is_negated(scrubbed, strong_pos, strong_term):
            return False
        # Third-person distress must not be attributed to the author.
        if not has_first_person(scrubbed) and any(
            pronoun in scrubbed for pronoun in ("他", "她", "它", "他们", "她们")
        ):
            return False
        return True

    weak_term, weak_pos = _find(scrubbed, lex.DISTRESS_WEAK)
    if weak_term is not None and has_first_person(scrubbed):
        return not is_negated(scrubbed, weak_pos, weak_term)
    return False


def in_protection(state: Mapping[str, Any], now_ms: float) -> bool:
    return float(now_ms) < float(state.get("protect_until", 0.0))


def protect(state: Dict[str, Any], now_ms: float) -> None:
    state["protect_until"] = max(
        float(state.get("protect_until", 0.0)), float(now_ms) + PROTECT_MS
    )

