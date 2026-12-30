"""The CallContext: what kind of call this is and which service profile handles it, decided ONCE before the first word.

Resolved from facts that are known when the phone rings: the portfolio (the dialed property's host), who the caller is
(their booking, their open inquiry) and which services the portfolio has switched on. It is frozen for the call, so
nothing mid-call can change which profile is running (and a second host's data can never be mixed in).

Call types (what the call is):    new_inquiry | returning_inquiry | in_stay | pre_arrival | post_stay
(`resolve_call_context` detects the first four; post_stay needs a finished-stay lookup and is not detected yet.)
Profiles (what handles it):       sales (always available, the safe default) | in_stay (opt-in service)

`mira-sales` ships only the sales profile and the opt-in `in_stay_service` flag; a call type whose profile is not
switched on or not built (pre_arrival, post_stay) falls back to `sales`, so every call gets answered. `select_profile`
is pure so it can be tested without a database.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.lead import Lead
from app.models.user import User
from app.services import active_booking_service, capability_service
from app.services.guest_booking_service import _sql_phone_key  # the one phone normalisation the booking lookups use

logger = logging.getLogger(__name__)

CallType = Literal["new_inquiry", "returning_inquiry", "in_stay", "pre_arrival", "post_stay"]
Profile = Literal["sales", "in_stay"]

# Profiles beyond `sales`, and the capability that switches each on for a portfolio.
SERVICE_CAPABILITIES: dict[str, str] = {"in_stay": "in_stay_service"}
_OPEN_INQUIRY_STATUSES = ("open", "contacted")
# The greeting waits for this, so it is short.
_RESOLVE_TIMEOUT_SECONDS = 1.5


@dataclass(frozen=True)
class CallContext:
    host_id: uuid.UUID
    property_id: uuid.UUID | None
    caller_key: str  # last ten digits, "" when the caller id is hidden
    call_type: CallType
    profile: Profile
    services: frozenset[str]  # the opt-in services this portfolio has on
    booking_lead_id: uuid.UUID | None = None  # the caller's booking, when they have one
    open_inquiry_lead_id: uuid.UUID | None = None  # the caller's open inquiry, when they have one


def classify_call(stay_phase: str | None, has_open_inquiry: bool) -> CallType:
    """stay_phase: where the caller's booking stands ("in_stay" | "upcoming" | "completed" | None)."""
    if stay_phase == "in_stay":
        return "in_stay"
    if stay_phase == "upcoming":
        return "pre_arrival"
    if stay_phase == "completed":
        return "post_stay"
    return "returning_inquiry" if has_open_inquiry else "new_inquiry"


def select_profile(call_type: CallType, services: frozenset[str] | set[str]) -> Profile:
    """The profile for a call type. Anything not served by an enabled service is a sales call."""
    if call_type == "in_stay" and "in_stay" in services:
        return "in_stay"
    return "sales"


async def _enabled_services(host_id: uuid.UUID) -> frozenset[str]:
    enabled = set()
    for service, capability_id in SERVICE_CAPABILITIES.items():
        if await capability_service.is_capability_enabled(host_id, capability_id):
            enabled.add(service)
    return frozenset(enabled)


async def _open_inquiry(db: AsyncSession, host_id: uuid.UUID, key: str) -> uuid.UUID | None:
    if not key:
        return None
    return await db.scalar(
        select(Lead.id)
        .where(Lead.user_id == host_id, Lead.status.in_(_OPEN_INQUIRY_STATUSES), _sql_phone_key(Lead.phone) == key)
        .order_by(Lead.created_at.desc())
        .limit(1)
    )


async def resolve_call_context(
    db: AsyncSession, host: User, property_id: uuid.UUID | None, caller_phone: str | None
) -> CallContext:
    """Never raises: any failure resolves to a plain sales call, because a ringing phone must always be answered."""
    key = active_booking_service.phone_key(caller_phone)
    host_id = host.id  # read now: a rollback below expires the row, and reading it then would itself fail
    services: frozenset[str] = frozenset()
    try:
        services = await _enabled_services(host.id)
        stay = await active_booking_service.find_stay_for_phone(db, host.id, caller_phone) if services else None
        inquiry_id = await _open_inquiry(db, host.id, key)
        call_type = classify_call(stay[1] if stay else None, inquiry_id is not None)
        return CallContext(
            host_id=host.id,
            property_id=property_id,
            caller_key=key,
            call_type=call_type,
            profile=select_profile(call_type, services),
            services=services,
            booking_lead_id=stay[0].id if stay else None,
            open_inquiry_lead_id=inquiry_id,
        )
    except Exception:
        logger.exception("could not resolve the call context for host %s -- treating it as a sales call", host_id)
        await db.rollback()
        return CallContext(host_id, property_id, key, "new_inquiry", "sales", services)


async def resolve_for_call(
    host_user_id: uuid.UUID,
    property_id: uuid.UUID | None,
    caller_phone: str | None,
    call_session_id: uuid.UUID | None = None,
) -> CallContext:
    """The pipeline's entry: its own session, a short deadline, and always an answer."""
    try:
        async with asyncio.timeout(_RESOLVE_TIMEOUT_SECONDS), AsyncSessionLocal() as db:
            host = await db.get(User, host_user_id)
            context = await resolve_call_context(db, host, property_id, caller_phone)
            logger.info(
                "call_context call_session_id=%s call_type=%s profile=%s",
                call_session_id, context.call_type, context.profile,
            )
            return context
    except Exception:
        logger.exception("call context unavailable for host %s -- treating it as a sales call", host_user_id)
        key = active_booking_service.phone_key(caller_phone)
        return CallContext(host_user_id, property_id, key, "new_inquiry", "sales", frozenset())
