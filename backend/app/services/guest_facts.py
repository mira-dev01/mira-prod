"""Facts a guest told us that Mira may recall on a later call (docs/conversational-building.md, F3 and F4).

Only what the guest SAID is stored, and only what the existing `update_lead` tool already captured on the call's
Lead (occasion, purpose of stay, party size, preferred area): there is no new tool argument and nothing is
inferred. Every fact passes a code-side sensitive filter first (health, money trouble, relationship trouble,
grief, legal), so a fact Mira must never recall is never stored in the first place. A fact is also dropped once
it is more than 12 months old, and it lives and dies with the guest's profile (it is a column on it).

Stored as {kind: {"text": str, "month": "YYYY-MM"}}: one fact per kind, the newest wins.
"""

import re
from datetime import date

from app.models.lead import Lead

MAX_FACT_CHARS = 120
RECALL_WINDOW_MONTHS = 12
MAX_RECALLED_FACTS = 2

# What each stored kind is called when it is put in front of the model.
KINDS = ("occasion", "trip_purpose", "group_size", "area")

# Never stored, never recalled. Stems, matched at the start of a word, English and common Hinglish. A false
# positive only means a harmless fact is not remembered; a false negative would be Mira reciting someone's
# illness or debt back to them, so the list leans wide.
_SENSITIVE = re.compile(
    r"\b("
    r"divorc|separat|break[\s-]?up|breakup|cheat|affair|toxic|abus|violen|custody|"  # relationship trouble
    r"funeral|death|dead|died|passed\s+away|grie|mourn|bereave|shok|antim|"  # grief
    r"cancer|chemo|surger|hospital|illness|ill\b|sick|diseas|diagnos|depress|anxiety|therap|rehab|addict|"
    r"pregnan|miscarr|medic|treatment|disab|bimar|dawai|"  # health
    r"loan|debt|bankrupt|\bemi\b|broke\b|afford|salary|jobless|unemploy|fired|layoff|naukri|karz|qarz|udhaar|"  # money
    r"lawyer|court|police|arrest|lawsuit|fir\b|jail|legal|sue\b"  # legal
    r")",
    re.IGNORECASE,
)
_HAS_CONTACT_DETAIL = re.compile(r"@|\d{6,}")


def _clean(text: object) -> str | None:
    """One short line of plain text, or None when it is empty, too contact-like or sensitive to keep."""
    if not isinstance(text, str):
        return None
    line = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f\"`{}<>\\]", " ", text)).strip()
    if not line or _HAS_CONTACT_DETAIL.search(line) or _SENSITIVE.search(line):
        return None
    return line[:MAX_FACT_CHARS].strip()


def _month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def _months_between(month_key: str, today: date) -> int | None:
    try:
        year, month = (int(part) for part in month_key.split("-"))
    except (ValueError, AttributeError):
        return None
    return (today.year * 12 + today.month) - (year * 12 + month)


def extract_facts(lead: Lead, today: date) -> dict[str, dict]:
    """The recallable facts on one call's Lead. `month` is the month the fact is about: an occasion belongs to
    the stay's month when the guest gave dates, otherwise to the month they told us."""
    about = _month_key(lead.check_in) if lead.check_in else _month_key(today)
    found: dict[str, str | None] = {
        "occasion": _clean(lead.occasion),
        "trip_purpose": _clean(lead.purpose_of_stay),
        "group_size": f"{lead.num_guests} guests" if lead.num_guests and 0 < lead.num_guests < 100 else None,
        "area": _clean(lead.preferred_location),
    }
    return {
        kind: {"text": text, "month": about if kind == "occasion" else _month_key(today)}
        for kind, text in found.items()
        if text
    }


def merge_facts(existing: dict | None, new: dict[str, dict], today: date) -> dict[str, dict]:
    """The profile's facts after this call: newest wins per kind, anything older than the recall window or
    malformed is dropped (so a stale or hand-edited row can never feed the prompt)."""
    merged: dict[str, dict] = {}
    for kind, fact in {**(existing or {}), **new}.items():
        if kind not in KINDS or not isinstance(fact, dict):
            continue
        text, age = _clean(fact.get("text")), _months_between(str(fact.get("month")), today)
        if text and age is not None and age <= RECALL_WINDOW_MONTHS:
            merged[kind] = {"text": text, "month": fact["month"]}
    return merged


def recallable_facts(facts: dict | None, today: date) -> list[tuple[str, str]]:
    """Up to MAX_RECALLED_FACTS (kind, text) pairs the model may recall, most useful first (an occasion, then
    the trip's purpose, then area, then party size). Re-validated here, not trusted from storage."""
    order = {kind: index for index, kind in enumerate(("occasion", "trip_purpose", "area", "group_size"))}
    kept = merge_facts(facts, {}, today)
    return [(kind, kept[kind]["text"]) for kind in sorted(kept, key=order.get)][:MAX_RECALLED_FACTS]
