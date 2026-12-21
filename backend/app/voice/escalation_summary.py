"""What an escalation tells the host: a summary built from the call's own state when the model sends none, and a
filter that keeps the model's own text from stating money or commitments the guest was never told.

Pure functions, no I/O, no LLM. Used by the escalate_to_host wrapper in app/voice/tools.py.
"""

import logging
import re
from collections.abc import Iterable
from datetime import date

from app.voice import money_text

logger = logging.getLogger(__name__)

DEFAULT_REASON = "Guest needs a follow-up from the host"

_QUESTION_RE = re.compile(
    r"\?|^\W*(?:can|could|is|are|am|do|does|did|will|would|what|when|where|which|who|why|how|any|kya|kitn\w+|kaha\w*|kab)\b",
    re.IGNORECASE,
)

# --- the room under discussion ------------------------------------------------


def room_named(guest_texts: Iterable[str], rooms: Iterable) -> object | None:
    """The one property the guest most recently named. `guest_texts` is newest first. A turn naming two of them
    ("is the Family Suite bigger than the Skyline Suite?") settles nothing, so None."""
    rooms = list(rooms)
    for text in guest_texts:
        named = [
            room
            for room in rooms
            if any(
                name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.IGNORECASE)
                for name in (room.spoken_name, room.display_name, room.name)
            )
        ]
        if named:
            return named[0] if len(named) == 1 else None
    return None


# --- the summary --------------------------------------------------------------


def _quoted(texts: list[str]) -> str:
    return "; ".join(f'"{t[:200]}"' for t in texts)


def build(
    *,
    num_guests: int | None,
    check_in: date | None,
    check_out: date | None,
    nights: int | None,
    room_name: str | None,
    guest_texts: list[str],
) -> str | None:
    """Only facts the guest gave and the guest's own words -- never a price, discount or promise. `guest_texts`
    is newest first; the summary lists the last few in the order they were asked."""
    parts = []
    if num_guests:
        parts.append(f"Guests: {num_guests}.")
    if check_in and check_out:
        parts.append(f"Dates: {check_in:%d %b %Y} to {check_out:%d %b %Y}.")
    elif check_in:
        parts.append(f"Check-in: {check_in:%d %b %Y}.")
    elif nights:
        parts.append(f"Nights: {nights}.")
    if room_name:
        parts.append(f"Room type: {room_name}.")

    substantive = list(dict.fromkeys(t.strip() for t in guest_texts if len(t.split()) >= 3))
    questions = [t for t in substantive if _QUESTION_RE.search(t)]
    if questions:
        parts.append(f"Guest asked: {_quoted(questions[:3][::-1])}")
    elif substantive:
        parts.append(f"Guest said: {_quoted(substantive[:3][::-1])}")
    return " ".join(parts) or None


# --- what the model wrote -----------------------------------------------------

_SENTENCE_RE = re.compile(r"(?<=[.!?;])(?<![Rr]s\.)\s+|\n+")
_COMMITMENT_RE = re.compile(
    r"\b(?:promised?|guaranteed?|confirmed|approved|agreed|assured|reserved|booked|offered|given|gave|applied|held"
    r"|said\s+yes"
    r"|(?:will|shall|we'll|i'll)\s+(?:waive|arrange|provide|give|offer|hold|keep|reserve|refund|upgrade|add|include"
    r"|honou?r|match|apply))\b",
    re.IGNORECASE,
)
# Claims that are a price in words. "refund", "fee", "deposit" name a topic a host must still hear about.
_PRICE_CLAIMS = frozenset({"free", "included", "discount", "offer", "waived"})
# A sentence about what the guest raised states nothing to the host as agreed.
_RAISED_RE = re.compile(
    r"\b(?:ask\w*|want\w*|need\w*|request\w*|question\w*|quer\w+|enquir\w+|inquir\w+|whether|wonder\w*|would like"
    r"|looking for)\b",
    re.IGNORECASE,
)
# Between what was raised and a commitment word, these turn a request into a claim that it happened
# ("asked for it and it was approved"). "to be confirmed" / "can be given" is still only a request.
_HAPPENED_RE = re.compile(r"\b(?:and|but|was|were|is|has|have|had|got|we|i|mira)\b", re.IGNORECASE)
_PENDING_RE = re.compile(r"\b(?:to|can|could|may|might|should|must)\s+be\s*$", re.IGNORECASE)
# What the guest did themselves, which is no promise from the host.
_GUEST_DID_RE = re.compile(
    r"\b(?:guest|caller)\s+(?:has\s+|have\s+|had\s+)?(?:already\s+)?(?=booked|reserved)", re.IGNORECASE
)
_CLAUSE_JOIN_RE = re.compile(r",\s|\s[-–—]\s")
_REPORTED_RE = re.compile(
    r"^\W*(?:the\s+)?(?:guest|caller)\s+(?:says|said|states|stated|reports|reported|claims|mentioned)\b", re.IGNORECASE
)


def _commitments(text: str) -> set[str]:
    return {
        m.group(0).lower() for m in _COMMITMENT_RE.finditer(text) if not money_text.is_negated(text, m.start())
    }


def _only_requested(sentence: str, match: re.Match) -> bool:
    """The commitment word names what the guest wants, not something anyone agreed to."""
    before = sentence[: match.start()]
    if any(m.end() == match.start() for m in _GUEST_DID_RE.finditer(sentence)):
        return True
    raised = list(_RAISED_RE.finditer(before))
    if _PENDING_RE.search(before):
        return True
    return bool(raised) and not _HAPPENED_RE.search(before[raised[-1].end() :])


def _price_claims(text: str) -> set[str]:
    return {
        m.claim
        for m in money_text.extract_claims(text)
        if m.claim in _PRICE_CLAIMS and not money_text.is_negated(text, m.start)
    }


def _figures(text: str) -> set[tuple[str, float | None]]:
    return {(m.kind, m.value) for m in (*money_text.extract_amounts(text), *money_text.extract_percents(text))}


def drop_unheard(text: str | None, mira_texts: list[str], guest_texts: list[str]) -> str:
    """`text` without the sentences that state a price, discount or promise Mira never said on this call. A
    sentence about what the guest asked for may repeat the guest's own figures and words."""
    if not text:
        return ""
    told = " \n".join(mira_texts)
    told_figures = {f for t in mira_texts for f in _figures(t) if f[1] is not None}
    guest_figures = {f for t in guest_texts for f in _figures(t) if f[1] is not None}
    told_claims = _price_claims(told)
    told_commitments = _commitments(told)

    kept = []
    for sentence in _SENTENCE_RE.split(text.strip()):
        # A comma or dash can join what the guest asked to what "we" did about it: only a single clause is excused.
        one_clause = not _CLAUSE_JOIN_RE.search(sentence)
        raised = one_clause and bool(_RAISED_RE.search(sentence))
        reported = one_clause and bool(_REPORTED_RE.search(sentence))
        guests_own = raised or reported or (one_clause and "budget" in sentence.lower())
        unheard_commitment = not reported and any(
            m.group(0).lower() not in told_commitments
            and not money_text.is_negated(sentence, m.start())
            and not (one_clause and _only_requested(sentence, m))
            for m in _COMMITMENT_RE.finditer(sentence)
        )
        if (
            _figures(sentence) - (told_figures | (guest_figures if guests_own else set()))
            or unheard_commitment
            or (not raised and not reported and _price_claims(sentence) - told_claims)
        ):
            logger.warning("escalation text: dropped a sentence the guest was never told")
            continue
        kept.append(sentence)
    return " ".join(kept)
