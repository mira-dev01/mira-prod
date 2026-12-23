"""Leads -> "Active bookings" (Checked-in): the guests who are booked, where they are in their stay, and whether
they have asked for anything. Part of the opt-in in-stay service.

There is no table of bookings here. A booking is a LEAD that the host CLOSED (which blocks the dates on the calendar,
so it carries a calendar block with Mira attribution). A closed lead with no dates and no calendar block is a
dead-end enquiry, not a booking, and is not listed. Mira takes no payment, so there is no payment status.

A stay's phase comes from the property's own check-in and check-out times (default 14:00 / 11:00, IST):
  upcoming -> before the check-in time of the first day;  in_stay -> from that moment until the check-out time of
  the last day;  completed -> after (not listed, unless the guest still has an open ticket: then "checked_out").

A guest's open tickets (the host's to-do items from their calls) are listed on their own row; a request that
already has a ticket is the ticket, not a second line, so it is never counted twice.

A request from a guest with an active booking (a service request or escalation: a notification) is tagged with the
booking's lead when it is created (`resolve_booking_lead`). Unread tagged notifications are the number on the tab and in
the sidebar, and each raises a banner. Opening a guest clears theirs.

Nothing here raises into a call: `resolve_booking_lead` logs and carries on.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.booking import Booking
from app.models.call_session import CallSession
from app.models.lead import Lead
from app.models.notification import Notification
from app.models.property import Property
from app.models.ticket import Ticket
from app.models.user import User
from app.utils.dates import today_ist

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_CHECK_IN = time(14, 0)
DEFAULT_CHECK_OUT = time(11, 0)
MAX_ACTIVITIES_PER_GUEST = 5
# A guest whose stay is over stays on the list while they have an open ticket, for this many days after check-out.
CHECKED_OUT_TICKET_DAYS = 60


# -- small helpers ---------------------------------------------------------------------------------


def phone_key(value: str | None) -> str:
    """The last ten digits: the same guest whether the number is written +91 98765 43210 or 9876543210."""
    digits = re.sub(r"\D", "", value or "")
    return digits[-10:] if len(digits) >= 10 else ""


def _clock(value: str | None, default: time) -> time:
    match = re.match(r"^\s*(\d{1,2}):(\d{2})", value or "")
    if match and int(match.group(1)) < 24 and int(match.group(2)) < 60:
        return time(int(match.group(1)), int(match.group(2)))
    return default


def stay_window(check_in: date, check_out: date, check_in_time: str | None, check_out_time: str | None) -> tuple[datetime, datetime]:
    """(start, end): check-in day at the check-in time, check-out day at the check-out time, both IST."""
    return (
        datetime.combine(check_in, _clock(check_in_time, DEFAULT_CHECK_IN), tzinfo=IST),
        datetime.combine(check_out, _clock(check_out_time, DEFAULT_CHECK_OUT), tzinfo=IST),
    )


def phase_of(now: datetime, start: datetime, end: datetime) -> str:
    if now < start:
        return "upcoming"
    if now < end:
        return "in_stay"
    return "completed"


# -- finding the bookings ------------------------------------------------------------------------------


async def _active_leads(
    db: AsyncSession, user_id: uuid.UUID, slack_days: int = 1
) -> list[Lead]:
    """The host's bookings whose stay has not ended (a day of slack; the phase decides exactly). See the module note
    for what counts as a booking."""
    cutoff = today_ist() - timedelta(days=slack_days)
    candidates = list(
        (
            await db.scalars(
                select(Lead).where(
                    Lead.user_id == user_id,
                    Lead.status.in_(("closed", "booked")),
                    Lead.check_in.is_not(None),
                    Lead.check_out.is_not(None),
                    Lead.check_out >= cutoff,
                )
            )
        ).all()
    )
    if not candidates:
        return []
    ids = [lead.id for lead in candidates]
    on_calendar = set(
        (await db.scalars(select(Booking.mira_attribution_lead_id).where(Booking.mira_attribution_lead_id.in_(ids)))).all()
    )
    return [lead for lead in candidates if lead.id in on_calendar]


async def _stays(db: AsyncSession, user_id: uuid.UUID, slack_days: int = 1) -> list[dict]:
    """Every booking of the host that has not been over for more than `slack_days`, with where it stands right now.
    One place decides a stay's window, so the list, the numbers and the tagging of a guest's requests always agree.
    Each item: lead, prop, check_in, check_out, start, end, phase (upcoming | in_stay | completed)."""
    leads = await _active_leads(db, user_id, slack_days)
    if not leads:
        return []
    properties = {p.id: p for p in (await db.scalars(select(Property).where(Property.user_id == user_id))).all()}
    by_name = {(p.name or "").strip().lower(): p for p in properties.values()}
    for p in properties.values():
        if p.display_name:
            by_name.setdefault(p.display_name.strip().lower(), p)
    now = datetime.now(IST)
    stays = []
    for lead in leads:
        prop = None
        for name in lead.properties_discussed or []:
            prop = by_name.get(str(name).strip().lower())
            if prop is not None:
                break
        check_in, check_out = lead.check_in, lead.check_out
        if check_in and check_out:
            start, end = stay_window(check_in, check_out, prop.check_in_time if prop else None, prop.check_out_time if prop else None)
            phase = phase_of(now, start, end)
        else:
            start = end = None
            phase = "upcoming"
        stays.append(
            {"lead": lead, "prop": prop, "check_in": check_in, "check_out": check_out,
             "start": start, "end": end, "phase": phase}
        )
    return stays


def _guest_keys(stay: dict) -> set[str]:
    key = phone_key(stay["lead"].phone)
    return {key} if key else set()


_PHASE_ORDER = {"in_stay": 0, "upcoming": 1, "completed": 2}


async def find_stay_for_phone(db: AsyncSession, user_id: uuid.UUID, phone: str | None) -> tuple[Lead, str] | None:
    """The host's booking (stay not over) for the guest with this phone number, with where the stay stands
    ("in_stay" | "upcoming"), or None. A guest in two stays maps to the one in progress."""
    key = phone_key(phone)
    if not key:
        return None
    stays = await _stays(db, user_id)
    for stay in sorted(stays, key=lambda st: _PHASE_ORDER[st["phase"]]):
        if stay["phase"] != "completed" and key in _guest_keys(stay):
            return stay["lead"], stay["phase"]
    return None


async def find_for_phone(db: AsyncSession, user_id: uuid.UUID, phone: str | None) -> Lead | None:
    """The host's active booking (stay not over) for the guest with this phone number, if any."""
    found = await find_stay_for_phone(db, user_id, phone)
    return found[0] if found else None


async def phone_index(db: AsyncSession, user_id: uuid.UUID) -> dict[str, tuple[uuid.UUID, str]]:
    """last-10-digits of a guest's number -> (their booking's lead id, where the stay stands: in_stay | upcoming |
    checked_out). Used to tell which tickets belong to a booked guest. A guest in two stays maps to the one in progress."""
    from app.services import capability_service  # here: see resolve_booking_lead

    if not await capability_service.is_capability_enabled(user_id, "in_stay_service"):
        return {}
    stays = await _stays(db, user_id, CHECKED_OUT_TICKET_DAYS)
    if not stays:
        return {}
    index: dict[str, tuple[uuid.UUID, str]] = {}
    for stay in sorted(stays, key=lambda st: _PHASE_ORDER[st["phase"]], reverse=True):  # best last, so it wins
        phase = "checked_out" if stay["phase"] == "completed" else stay["phase"]
        for key in _guest_keys(stay):
            index[key] = (stay["lead"].id, phase)
    return index


def _empty_list(enabled: bool) -> dict:
    return {"enabled": enabled, "unread_activity": 0, "booked_open_tickets": 0, "in_stay": [], "upcoming": []}


async def list_active(db: AsyncSession, user: User) -> dict:
    from app.services import capability_service, ticket_service  # here: ticket_service reaches this module through notification_service

    if not await capability_service.is_capability_enabled(user.id, "in_stay_service"):
        return _empty_list(False)

    stays = await _stays(db, user.id, CHECKED_OUT_TICKET_DAYS)
    leads = [stay["lead"] for stay in stays]
    open_tickets = await ticket_service.list_tickets(db, user.id, "open")

    # Each open ticket goes to the guest it is about (by phone); a guest in two stays gets it on the one in progress.
    tickets_by_lead: dict[uuid.UUID, list[dict]] = {}
    keys_by_lead = {stay["lead"].id: _guest_keys(stay) for stay in stays}
    ordered = sorted(stays, key=lambda st: _PHASE_ORDER[st["phase"]])
    for ticket in open_tickets:
        key = phone_key(ticket["guest_phone"])
        owner = next((st["lead"].id for st in ordered if key and key in keys_by_lead[st["lead"].id]), None)
        if owner is not None:
            tickets_by_lead.setdefault(owner, []).append(ticket)

    # Unread requests that are NOT a ticket (a ticket's own alert is the ticket, listed above, not a second line).
    activity: dict[uuid.UUID, list[Notification]] = {}
    if leads:
        ticketed = select(Ticket.notification_id).where(Ticket.user_id == user.id, Ticket.notification_id.is_not(None))
        rows = await db.scalars(
            select(Notification)
            .where(
                Notification.booking_lead_id.in_([lead.id for lead in leads]),
                Notification.status == "new",
                Notification.id.not_in(ticketed),
            )
            .order_by(Notification.created_at.desc())
        )
        for notification in rows.all():
            activity.setdefault(notification.booking_lead_id, []).append(notification)

    upcoming, in_stay = [], []
    listed: set[uuid.UUID] = set()
    for stay in stays:
        lead, prop = stay["lead"], stay["prop"]
        phase = stay["phase"]
        mine_tickets = tickets_by_lead.get(lead.id, [])
        if phase == "completed":
            if not mine_tickets:
                continue  # checked out and nothing left to do for them
            phase = "checked_out"
        listed.add(lead.id)
        mine = activity.get(lead.id, [])
        check_in, check_out, start, end = stay["check_in"], stay["check_out"], stay["start"], stay["end"]
        item = {
            "lead_id": str(lead.id),
            "guest_name": lead.guest_name,
            "phone": lead.phone,
            "property_id": str(prop.id) if prop else None,
            "property_name": (prop.display_name or prop.name) if prop else ((lead.properties_discussed or [None])[0]),
            "check_in": check_in.isoformat() if check_in else None,
            "check_out": check_out.isoformat() if check_out else None,
            "check_in_at": start.isoformat() if start else None,
            "check_out_at": end.isoformat() if end else None,
            "nights": (check_out - check_in).days if check_in and check_out else None,
            "num_guests": lead.num_guests,
            "phase": phase,
            "activity_count": len(mine),
            "activities": [
                {"id": str(n.id), "message": n.message, "urgency": n.urgency, "created_at": n.created_at.isoformat()}
                for n in mine[:MAX_ACTIVITIES_PER_GUEST]
            ],
            "ticket_count": len(mine_tickets),
            "tickets": mine_tickets,
        }
        (upcoming if phase == "upcoming" else in_stay).append((start or datetime.max.replace(tzinfo=IST), end or start, item))

    upcoming.sort(key=lambda t: t[0])
    # Staying guests first, the ones leaving soonest on top; checked-out guests (still owed something) last.
    in_stay.sort(key=lambda t: (t[2]["phase"] == "checked_out", t[1] or datetime.max.replace(tzinfo=IST)))
    return {
        "enabled": True,
        "unread_activity": sum(len(v) for lead_id, v in activity.items() if lead_id in listed),
        "booked_open_tickets": sum(i[2]["ticket_count"] for i in in_stay + upcoming),
        "in_stay": [item for _, _, item in in_stay],
        "upcoming": [item for _, _, item in upcoming],
    }


# -- activity: requests from guests who are booked --------------------------------------------------------


async def unread_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    """The number on the tab and the sidebar. It is the list's own number, so it can never show a request the host
    has no row to clear it from (a guest whose stay is over, or who is no longer booked, stops counting)."""
    user = await db.get(User, user_id)
    if user is None:
        return 0
    return int((await list_active(db, user))["unread_activity"])


async def mark_activity_read(db: AsyncSession, user_id: uuid.UUID, lead_id: uuid.UUID) -> int:
    """The host has seen this guest's requests. Returns how many were cleared; 0 for a lead that is not theirs."""
    owned = await db.scalar(select(Lead.id).where(Lead.id == lead_id, Lead.user_id == user_id))
    if owned is None:
        return 0
    now = datetime.now(timezone.utc)
    result = await db.execute(
        update(Notification)
        .where(Notification.booking_lead_id == lead_id, Notification.status == "new")
        .values(status="read", responded_at=func.coalesce(Notification.responded_at, now))
    )
    await db.commit()
    return result.rowcount or 0


async def resolve_booking_lead(
    db: AsyncSession, property_id: uuid.UUID | None, call_session_id: uuid.UUID | None, guest_phone: str | None = None
) -> uuid.UUID | None:
    """The active booking (a lead id) the guest behind a new notification holds, or None. Looks the guest up by the
    number they rang from (or `guest_phone` when the notice has no call). Called for every notification that comes
    from a guest; never raises, because a notification must be saved whatever happens here."""
    try:
        user_id = None
        if property_id is not None:
            user_id = await db.scalar(select(Property.user_id).where(Property.id == property_id))
        phone = guest_phone
        if call_session_id is not None:
            session = await db.get(CallSession, call_session_id)
            if session is not None:
                user_id = user_id or session.user_id
                phone = phone or session.caller_number
            if not phone_key(phone):
                phone = await db.scalar(select(Lead.phone).where(Lead.call_session_id == call_session_id).limit(1))
        if user_id is None or not phone_key(phone):
            return None
        from app.services import capability_service  # here: capability_service imports models that import this module's callers

        if not await capability_service.is_capability_enabled(user_id, "in_stay_service"):
            return None
        lead = await find_for_phone(db, user_id, phone)
        return lead.id if lead is not None else None
    except Exception:
        logger.exception("could not match a notification to a booked guest")
        await db.rollback()
        return None
