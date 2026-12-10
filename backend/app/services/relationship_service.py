"""Where a caller stands with this host (docs/conversational-building.md, F1).

One pure function decides the stage; the voice pipeline reads it once, at call start, and hands the result to
the greeting (`prompts/greetings.py`) and to the guest-memory block of the system prompt. Nothing here talks to
the database or the model, so every rule is a table-driven unit test, and nothing here changes what Mira is
allowed to claim: a stage only decides how warm the opening is and which facts may be recalled.

Precedence, highest first: IN_STAY > UPCOMING > POST_STAY > LOYAL > RETURNING > LAPSED_LEAD > KNOWN > NEW.
A loyal guest who has a booking coming up is UPCOMING, because that is what the call is most likely about.

LOYAL is a separate fact from the stage: `Relationship.loyal` is true from the moment the guest's SECOND stay has
been completed (check-out passed) and never before, whatever stage they are in. A guest who checked out of their
second stay yesterday is POST_STAY (the call is probably about that stay) AND loyal.

This is only the conversational side. It has nothing to do with discounts: a discount is applied only when the
host has defined one in their negotiation policy (`pricing_engine`), and nothing here reads or affects that.
"""

from dataclasses import dataclass
from datetime import date
from enum import Enum

from app.models.guest_profile import GuestProfile
from app.services.call_service import BROWSER_TEST_CALLER_NUMBER
from app.services.guest_booking_service import BookingMatch, CompletedStays

# A stay that ended within this many days is "post-stay": the guest may be calling about how it went.
POST_STAY_DAYS = 14
LOYAL_MIN_COMPLETED_STAYS = 2
# Outcomes (Lead.lead_temperature of the last call) that mean the guest showed real interest.
_INTERESTED_OUTCOMES = frozenset({"hot", "warm"})


class Stage(str, Enum):
    NEW = "NEW"
    KNOWN = "KNOWN"
    LAPSED_LEAD = "LAPSED_LEAD"
    UPCOMING = "UPCOMING"
    IN_STAY = "IN_STAY"
    POST_STAY = "POST_STAY"
    RETURNING = "RETURNING"
    LOYAL = "LOYAL"


@dataclass(frozen=True)
class Relationship:
    """Everything the greeting and the prompt block need to know about the caller, decided once per call."""

    stage: Stage = Stage.NEW
    name: str | None = None
    completed_stays: int = 0
    # The property the stage is about: the booking's for UPCOMING / IN_STAY, the last stay's for POST_STAY.
    property_name: str | None = None
    # Two or more completed stays, whatever the stage (see the module note).
    loyal: bool = False


def _is_placeholder(guest: GuestProfile | None) -> bool:
    # Every browser test call for a host shares one GuestProfile row; it must always look like a new caller.
    return guest is None or guest.phone == BROWSER_TEST_CALLER_NUMBER


def relationship_stage(
    guest: GuestProfile | None,
    completed_stays: int,
    active_booking: BookingMatch | None,
    last_check_out: date | None,
    today: date,
) -> Stage:
    if _is_placeholder(guest):
        return Stage.NEW

    if active_booking is not None:
        started = active_booking.check_in is not None and active_booking.check_in <= today
        return Stage.IN_STAY if started else Stage.UPCOMING

    if last_check_out is not None and 0 <= (today - last_check_out).days <= POST_STAY_DAYS:
        return Stage.POST_STAY
    if completed_stays >= LOYAL_MIN_COMPLETED_STAYS:
        return Stage.LOYAL
    if completed_stays >= 1:
        return Stage.RETURNING

    if (guest.call_count or 0) >= 1:
        if (guest.last_outcome or "").lower() in _INTERESTED_OUTCOMES:
            return Stage.LAPSED_LEAD
        return Stage.KNOWN
    return Stage.KNOWN if (guest.name or "").strip() else Stage.NEW


def build_relationship(
    guest: GuestProfile | None,
    stays: CompletedStays,
    active_booking: BookingMatch | None,
    today: date,
) -> Relationship:
    """The stage plus the name and property it is about, from what the pipeline already loaded for the call."""
    stage = relationship_stage(guest, stays.count, active_booking, stays.last_check_out, today)
    if stage is Stage.NEW:
        return Relationship()
    name = ((guest.name or "").strip() or None) if guest is not None else None
    if stage in (Stage.UPCOMING, Stage.IN_STAY):
        property_name = active_booking.property_name if active_booking is not None else None
    elif stage is Stage.POST_STAY:
        property_name = stays.last_property_name
    else:
        property_name = None
    return Relationship(
        stage=stage,
        name=name,
        completed_stays=stays.count,
        property_name=property_name,
        loyal=stays.count >= LOYAL_MIN_COMPLETED_STAYS,
    )
