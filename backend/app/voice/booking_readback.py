"""Readback before booking: nothing is sent to the guest to pay, and no booking request goes to the host, until the
guest has heard the booking back and said a clear yes to it.

  1. The first time send_payment_link (or an escalation that passes a booking request to the host) is called for a
     quote, it is REFUSED and the tool hands the agent one sentence built here, in code, from the stored quote
     (property or room type, dates, nights, guests, total, advance). The agent speaks it exactly (the reply is
     checked against it -- see property_recommendation_guard) and waits.
  2. The booking step goes ahead only if the guest's NEXT turn is a clear yes (English or Hindi) and the quote is
     unchanged since the sentence was built.
  3. Anything else -- a no, a correction, a different quote from get_pricing/negotiate_rate -- starts over with a
     fresh quote and a fresh readback.

Everything here is deterministic: no LLM judges the yes, nothing is regenerated.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date

from app.voice import money_text

# What the guest's turn must consist of to count as a clear yes: at least one confirming word, and nothing else
# but small filler words. "yes but make it three nights" or "haan lekin ..." is not a yes.
_AFFIRM = frozenset(
    {
        "yes", "yeah", "yep", "yup", "correct", "right", "confirm", "confirmed", "sahi", "bilkul", "haan", "han", "haa",
        "ha", "haanji", "hanji", "ji", "jee", "theek", "thik", "thikhai", "theekhai", "ok", "okay", "sure", "alright",
        "perfect", "proceed", "chalega", "chalo", "kijiye", "kardo", "kardijiye",
        "हाँ", "हां", "हा", "जी", "ठीक", "सही", "बिल्कुल", "कन्फर्म", "ओके", "चलेगा", "कीजिए", "कीजिये",
    }
)  # fmt: skip
_FILLER = frozenset(
    {
        "hai", "is", "it", "that", "thats", "that's", "the", "please", "sir", "madam", "maam", "ma'am", "exactly",
        "absolutely", "all", "and", "so", "go", "ahead", "book", "kar", "do", "karo", "dijiye", "ji", "hmm", "um", "uh",
        "hm", "umm", "then", "dena", "dijiyega", "हैं", "है", "कर", "दो", "आप", "बुक", "दीजिए", "दीजिये",
    }
)  # fmt: skip
_BLOCKERS = frozenset(
    {
        "no", "not", "nope", "nahi", "nahin", "na", "nah", "but", "however", "lekin", "magar", "change", "wait",
        "actually", "hold", "stop", "wrong", "incorrect", "mat", "dont", "don't", "cancel", "later", "maybe", "unsure", "नहीं", "नही", "लेकिन", "मगर", "रुको", "गलत", "बदल",
    }
)  # fmt: skip
_TOKEN_RE = re.compile(r"[ऀ-ॿ]+|[a-zA-Z']+")
_MAX_YES_WORDS = 6


def is_clear_yes(text: str | None) -> bool:
    """True only for a short answer made of confirming words: "yes", "correct", "haan ji", "theek hai", "confirm",
    "हाँ जी". False for anything with a no / but / change in it, or more than a short phrase."""
    if not text:
        return False
    tokens = [t.lower().replace("’", "'") for t in _TOKEN_RE.findall(text)]
    # "theek hai" / "thik hai" are said as two words.
    tokens = ["theek" if t == "thik" else t for t in tokens]
    if not tokens or len(tokens) > _MAX_YES_WORDS:
        return False
    if any(t in _BLOCKERS for t in tokens):
        return False
    # "kar do" / "kar dijiye" / "कर दीजिए" is a yes by itself.
    asked_to_go_ahead = "kar" in tokens and any(t in ("do", "dijiye", "dena", "dijiyega") for t in tokens)
    asked_to_go_ahead = asked_to_go_ahead or ("कर" in tokens and any(t in ("दो", "दीजिए", "दीजिये") for t in tokens))
    if not any(t in _AFFIRM for t in tokens) and not asked_to_go_ahead:
        return False
    return all(t in _AFFIRM or t in _FILLER for t in tokens)


# --- the sentence -------------------------------------------------------------


def _parse_date(value) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def nights_of(quote: dict) -> int | None:
    start, end = _parse_date(quote.get("check_in")), _parse_date(quote.get("check_out"))
    if start and end and end > start:
        return (end - start).days
    nights = quote.get("nights")
    return int(nights) if nights else None


def _spoken_date(value: date) -> str:
    return f"{value.day} {value.strftime('%B')}"


def _subject(quote: dict) -> str:
    name = quote.get("property_name") or "the property"
    if quote.get("stay_scope") == "rooms" and quote.get("rooms"):
        rooms = int(quote["rooms"])
        return f"{rooms} room{'s' if rooms != 1 else ''} at {name}"
    return name


def _rupees(value) -> str:
    return f"₹{float(value):,.0f}"


def build_readback(quote: dict | None) -> str | None:
    """The one sentence the agent says before a booking step, built only from the stored quote. None when there is no
    quote to read back."""
    if not quote or not quote.get("property_name"):
        return None
    parts = [_subject(quote)]
    start, end = _parse_date(quote.get("check_in")), _parse_date(quote.get("check_out"))
    if start and end:
        parts.append(f"check-in {_spoken_date(start)}, check-out {_spoken_date(end)}")
    nights = nights_of(quote)
    if nights:
        parts.append(f"{nights} night{'s' if nights != 1 else ''}")
    if quote.get("num_guests"):
        guests = int(quote["num_guests"])
        parts.append(f"{guests} guest{'s' if guests != 1 else ''}")
    total = quote.get("total")
    if total and not quote.get("is_estimate") and start and end:
        parts.append(f"total {_rupees(total)}")
        if quote.get("advance") is not None and quote.get("balance") is not None:
            parts.append(f"an advance of {_rupees(quote['advance'])} and a balance of {_rupees(quote['balance'])}")
    else:
        parts.append("the final price to be confirmed by the host")
    return "Just to confirm: " + ", ".join(parts) + ". Is that correct?"


def quote_fingerprint(quote: dict | None) -> str | None:
    """Changes whenever anything the readback states changes."""
    if not quote or not quote.get("property_name"):
        return None
    fields = {
        key: quote.get(key)
        for key in (
            "property_name", "check_in", "check_out", "nights", "num_guests", "total", "advance", "balance",
            "stay_scope", "rooms", "is_estimate",
        )
    }  # fmt: skip
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()[:16]


# --- the gate -----------------------------------------------------------------


@dataclass
class ReadbackGate:
    """Per call. `fingerprint`/`issued_turn`: the readback that was handed to the agent and the guest turn it was
    issued in. `confirmed_fingerprint`: the quote the guest has said yes to."""

    fingerprint: str | None = None
    issued_turn: int | None = None
    confirmed_fingerprint: str | None = None


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    text: str = ""  # what the agent is told when the step is refused
    sentence: str | None = None  # the readback the agent must speak, when one was just issued
    reason: str = "allowed"  # allowed | no_quote | readback_issued | awaiting_guest | not_confirmed | stale


NO_QUOTE_TEXT = (
    "There is no price on file for this booking yet. Get the exact dates and number of guests, quote the price with "
    "get_pricing, and have the guest agree to it. Then read the booking back before going further."
)


def _instruction(sentence: str, lead: str) -> str:
    return (
        f"{lead} Say this to the guest EXACTLY as written, word for word, and then stop and wait for their answer: "
        f'"{sentence}" Do not add, change or round anything, and do not call this tool again until the guest has answered.'
    )


def evaluate(gate: ReadbackGate, quote: dict | None, turn_index: int, last_guest_text: str | None) -> GateDecision:
    """Decide whether the booking step may go ahead. Mutates `gate`."""
    fingerprint = quote_fingerprint(quote)
    sentence = build_readback(quote)
    if fingerprint is None or sentence is None:
        return GateDecision(False, NO_QUOTE_TEXT, reason="no_quote")

    if gate.confirmed_fingerprint == fingerprint:
        return GateDecision(True)

    def issue(lead: str, reason: str) -> GateDecision:
        gate.fingerprint, gate.issued_turn = fingerprint, turn_index
        return GateDecision(False, _instruction(sentence, lead), sentence, reason)

    if gate.fingerprint != fingerprint or gate.issued_turn is None:
        # First time for this quote -- or the quote changed since the last readback: a fresh readback.
        return issue("Before this can go ahead the guest must hear the booking back and confirm it.", "readback_issued")

    if turn_index == gate.issued_turn:
        return GateDecision(
            False,
            "You have just read the booking back. Wait for the guest to answer; do not call this tool again in the same turn.",
            reason="awaiting_guest",
        )

    if turn_index == gate.issued_turn + 1:
        if is_clear_yes(last_guest_text):
            gate.confirmed_fingerprint = fingerprint
            return GateDecision(True)
        gate.fingerprint = gate.issued_turn = None
        return GateDecision(
            False,
            "The guest did not clearly confirm the booking. Do not send anything. Ask what they would like to change, get "
            "a fresh quote with get_pricing for the new details, and read the booking back again.",
            reason="not_confirmed",
        )

    return issue("The guest has talked about other things since the booking was read back, so it must be confirmed again.", "stale")


def money_in(sentence: str) -> list[float]:
    """The rupee amounts a readback sentence states, for checking what the agent actually spoke."""
    return sorted(money_text.amount_values(sentence))
