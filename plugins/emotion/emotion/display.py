"""Fixed prompt templates and the closed decoration enum."""

from typing import Iterable, Optional, Sequence, Union

from .config import (
    DECORATION_ANCHORS,
    DECORATION_MIN_BODY_CHARS,
    DISTRESS_BLOCK,
    D_IRONY,
    D_TSUNDERE,
    G_MARK_SENTENCE,
    IRONY_DECORATION,
    PROMPT_TEMPLATE,
    TONE_SENTENCES,
    TSUNDERE_DECORATION,
)


def template(
    d_t: str,
    *,
    tone: Optional[str] = None,
    care: bool = False,
    light: bool = False,
    micro: bool = False,
    distress: bool = False,
) -> str:
    """Render the fixed instruction.  No state values or transcript enter it."""

    if distress or tone == "distress":
        return DISTRESS_BLOCK
    if tone is None:
        if light:
            tone = "light"
        elif micro:
            tone = "micro_light"
    sentence = TONE_SENTENCES.get(tone or "", "")
    phrase = (sentence + "。") if sentence else ""
    return PROMPT_TEMPLATE.format(语气句=phrase)


def _anchor_ok(anchors: Optional[Union[str, Iterable[str]]]) -> bool:
    if anchors is None:
        return False
    if isinstance(anchors, str):
        return anchors in DECORATION_ANCHORS
    try:
        return any(item in DECORATION_ANCHORS for item in anchors)
    except TypeError:
        return False


def compose(
    body: str,
    d_t: str,
    *,
    anchors: Optional[Union[str, Sequence[str]]] = None,
    compensate: Optional[bool] = None,
    g: float = 0.75,
) -> str:
    """Optionally append one verified decoration to already-generated prose.

    Arbitrary anchors, empty compensation, or short bodies cancel decoration.
    """

    text = str(body or "")
    if d_t not in (D_IRONY, D_TSUNDERE):
        return text
    if len(text.strip()) < DECORATION_MIN_BODY_CHARS or not _anchor_ok(anchors):
        return text
    if compensate is False:
        return text
    decoration = IRONY_DECORATION if d_t == D_IRONY else TSUNDERE_DECORATION
    if float(g) >= G_MARK_SENTENCE:
        return text.rstrip() + " " + decoration + "。"
    return text.rstrip() + "（" + decoration + "）"

