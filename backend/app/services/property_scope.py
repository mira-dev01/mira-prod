"""Tenant isolation for a live call: one call serves ONE host, and nothing the model says or passes may reach
another host's properties.

Three pieces live here (see docs/tenant-isolation.md for the whole data-flow map):

1. record_scope_event -- the operator-only audit row written when a tool is handed another host's property id
   (rule property_access_denied) or when the agent's spoken reply names another host's property
   (rule property_scope_leak). Both rules are in INTERNAL_TELEMETRY_RULES, so no host-facing query shows them.
2. foreign_property_names -- the names of every property that does NOT belong to a host, for the spoken-reply guard
   (app/voice/property_scope_guard.py).
3. find_property_names -- matches those names inside a sentence.

Nothing in here ever raises into a live call.
"""

import re
import time
import uuid

from loguru import logger
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.call_quality_event import (
    PROPERTY_ACCESS_DENIED_RULE,
    PROPERTY_SCOPE_LEAK_RULE,
    CallQualityEvent,
)
from app.models.property import Property

DENIED_PROPERTY_MESSAGE = "I couldn't find that property."

_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)


def normalize_for_match(text: str) -> str:
    """Lowercase words separated by single spaces: 'Pine & Mist Cabin!' -> 'pine mist cabin'."""
    return _NON_WORD_RE.sub(" ", (text or "").lower()).strip()


async def record_scope_event(
    call_session_id: uuid.UUID | None,
    host_user_id: uuid.UUID | None,
    rule: str,
    *,
    detail: dict,
) -> None:
    """Log the event and, when the call has a session row, persist it for the operator. Own session on purpose:
    the denial must survive even if the tool's own transaction is rolled back."""
    logger.warning(
        "{} host_user_id={} call_session_id={} detail={}", rule, host_user_id, call_session_id, detail
    )
    if call_session_id is None:
        return
    try:
        async with AsyncSessionLocal() as db:
            db.add(
                CallQualityEvent(
                    call_session_id=call_session_id,
                    rule=rule,
                    severity="HIGH",
                    confidence=1.0,
                    turn_index=0,
                    processing_time_ms=0.0,
                    metadata_json={"host_user_id": str(host_user_id) if host_user_id else None, **detail},
                )
            )
            await db.commit()
    except Exception:
        logger.exception("could not persist the {} event", rule)


async def record_property_denied(
    call_session_id: uuid.UUID | None, host_user_id: uuid.UUID | None, tool: str, requested_id: object
) -> None:
    await record_scope_event(
        call_session_id,
        host_user_id,
        PROPERTY_ACCESS_DENIED_RULE,
        detail={"tool": tool, "requested_property_id": str(requested_id)[:64]},
    )


async def record_property_leak(
    call_session_id: uuid.UUID | None, host_user_id: uuid.UUID | None, kind: str, matched: str, sentence: str
) -> None:
    await record_scope_event(
        call_session_id,
        host_user_id,
        PROPERTY_SCOPE_LEAK_RULE,
        detail={"kind": kind, "matched": matched[:80], "sentence": sentence.strip()[:200]},
    )


# --- other hosts' property names -------------------------------------------

# A name made only of words like these ("The Villa") would match ordinary speech, so it is never used.
_GENERIC_WORDS = frozenset(
    {
        "the", "a", "an", "of", "and", "by", "at", "in", "on", "to", "for", "with",
        "villa", "villas", "house", "home", "homes", "resort", "hotel", "cottage", "cabin", "apartment",
        "studio", "farmhouse", "bungalow", "stay", "stays", "room", "rooms", "suite", "homestay", "lodge",
        "palace", "hut", "flat", "penthouse", "retreat", "residence", "property", "place", "inn", "camp",
        "guest", "guesthouse", "haveli", "nest", "view", "heights", "garden", "gardens", "lake", "hill",
        "hills", "beach", "sea", "river", "mountain", "forest", "green", "blue", "royal", "grand", "new",
    }
)
_MIN_NAME_LENGTH = 5
_CACHE_TTL_SECONDS = 300.0

# normalized name -> the hosts who own a property with that name. Process-wide, refreshed every few minutes.
_name_owners: dict[str, frozenset[uuid.UUID]] = {}
_name_owners_expires = 0.0


def is_distinctive_name(normalized: str) -> bool:
    if len(normalized) < _MIN_NAME_LENGTH:
        return False
    return any(token not in _GENERIC_WORDS for token in normalized.split())


async def _load_name_owners() -> dict[str, frozenset[uuid.UUID]]:
    owners: dict[str, set[uuid.UUID]] = {}
    async with AsyncSessionLocal() as db:
        rows = await db.execute(select(Property.user_id, Property.name, Property.display_name, Property.spoken_name))
        for user_id, *names in rows.all():
            for raw in names:
                normalized = normalize_for_match(raw or "")
                if is_distinctive_name(normalized):
                    owners.setdefault(normalized, set()).add(user_id)
    return {name: frozenset(ids) for name, ids in owners.items()}


async def foreign_property_names(host_user_id: uuid.UUID) -> frozenset[str]:
    """Normalized names of properties that belong ONLY to other hosts. A name the host also uses is excluded, so
    two hosts who both have a 'Sunrise Cottage' never trip each other. Fails open (empty set)."""
    global _name_owners, _name_owners_expires
    try:
        if time.monotonic() >= _name_owners_expires:
            _name_owners = await _load_name_owners()
            _name_owners_expires = time.monotonic() + _CACHE_TTL_SECONDS
        return frozenset(name for name, hosts in _name_owners.items() if host_user_id not in hosts)
    except Exception:
        logger.exception("property_scope: could not load other hosts' property names -- name check disabled")
        return frozenset()


def invalidate_name_cache() -> None:
    global _name_owners_expires
    _name_owners_expires = 0.0


def find_property_names(text: str, names: frozenset[str]) -> list[str]:
    """Which of `names` (already normalized) appear in `text` as whole words."""
    if not names or not text:
        return []
    tokens = normalize_for_match(text).split()
    if not tokens:
        return []
    longest = max(len(name.split()) for name in names)
    found: list[str] = []
    for size in range(1, longest + 1):
        for start in range(len(tokens) - size + 1):
            candidate = " ".join(tokens[start : start + size])
            if candidate in names and candidate not in found:
                found.append(candidate)
    return found
