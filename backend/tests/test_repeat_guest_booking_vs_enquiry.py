"""The repeat-guest / loyalty signal in pricing_engine.py is COMPLETED STAYS, not calls.

History: Phase 4E found that the signal was GuestProfile.total_stays, a counter that went up once per phone
call that produced a Lead, so a guest who had only ever enquired earned the returning-guest discount on
their second call. That was flagged as a product decision. R1 of docs/conversational-building.md is that
decision: a stay is a booking whose check-out date has passed (guest_booking_service.completed_stays), and a
repeat guest has REPEAT_GUEST_MIN_COMPLETED_STAYS (2) of them with THIS host.

These tests are the tripwire for that rule: if a future change starts treating an enquiry as a stay, or a
stay that has not ended as a completed one, one of them fails and forces the change to be deliberate.
"""

from datetime import date, timedelta

from app.models.guest_profile import GuestProfile
from app.models.lead import Lead
from app.models.negotiation_rule import NegotiationRule
from app.services.pricing_engine import negotiate_rate
from tests.stay_helpers import add_past_stays


def _next_weekday(start: date, weekday: int) -> date:
    delta = (weekday - start.weekday()) % 7
    return start + timedelta(days=delta)


async def _approved_repeat_guest_rule(db_session, host_id, percent=7):
    db_session.add(
        NegotiationRule(host_id=host_id, rule_type="discount_repeat_guest", discount_percent=percent, status="approved")
    )
    await db_session.commit()


async def _counter(db_session, test_property, test_user, guest):
    monday = _next_weekday(date.today(), 0)
    result = await negotiate_rate(
        db_session,
        test_property,
        monday,
        monday + timedelta(days=2),
        guest_offer=1,
        guest_loyalty="new",
        host_id=test_user.id,
        guest_profile_id=guest.id,
    )
    return result, round(result.asking_price * (1 - 7 / 100), 2)


async def test_three_enquiry_calls_and_no_stay_do_not_earn_the_repeat_guest_discount(
    test_property, test_user, db_session
):
    """The gap Phase 4E documented, now closed: three calls, all plain enquiries, never a stay."""
    await _approved_repeat_guest_rule(db_session, test_user.id)
    guest = GuestProfile(phone="+919999911111", host_id=test_user.id, call_count=3, total_stays=3)
    db_session.add(guest)
    for _ in range(3):
        db_session.add(Lead(user_id=test_user.id, guest_profile_id=None, status="open"))
    await db_session.commit()
    await db_session.refresh(guest)

    result, repeat_floor = await _counter(db_session, test_property, test_user, guest)
    assert result.counter_offer != repeat_floor  # the default loyalty formula applies, not the 7% rule


async def test_a_booked_lead_for_someone_else_does_not_make_this_caller_a_repeat_guest(
    test_property, test_user, db_session
):
    await _approved_repeat_guest_rule(db_session, test_user.id)
    guest = GuestProfile(phone="+919999922222", host_id=test_user.id, call_count=0)
    db_session.add(guest)
    db_session.add(Lead(user_id=test_user.id, guest_profile_id=None, status="booked"))
    await db_session.commit()
    await db_session.refresh(guest)

    result, repeat_floor = await _counter(db_session, test_property, test_user, guest)
    assert result.counter_offer == result.asking_price  # no rule applies to this guest, and there is no default discount
    assert result.counter_offer != repeat_floor


async def test_two_completed_stays_is_the_threshold(test_property, test_user, db_session):
    """The threshold is fixed at REPEAT_GUEST_MIN_COMPLETED_STAYS (2), not host-configurable."""
    await _approved_repeat_guest_rule(db_session, test_user.id)
    guest = GuestProfile(phone="+919999933333", host_id=test_user.id, call_count=1)
    db_session.add(guest)
    await db_session.commit()
    await db_session.refresh(guest)

    await add_past_stays(db_session, test_user.id, guest.phone, 1)
    result, repeat_floor = await _counter(db_session, test_property, test_user, guest)
    assert result.counter_offer != repeat_floor  # one completed stay: not yet

    await add_past_stays(db_session, test_user.id, guest.phone, 2, first=1)  # two more, on other dates
    result, repeat_floor = await _counter(db_session, test_property, test_user, guest)
    assert result.counter_offer == repeat_floor


async def test_repeat_guest_signal_is_portfolio_wide_not_property_scoped(db_session, test_user):
    """GuestProfile is uniqued on (phone, host_id), so stays at Villa A count when the guest asks about Villa B."""
    from app.services.pricing_engine import _is_repeat_guest_for_host

    guest = GuestProfile(phone="+919999944444", host_id=test_user.id, call_count=2)
    db_session.add(guest)
    await db_session.commit()
    await db_session.refresh(guest)
    await add_past_stays(db_session, test_user.id, guest.phone, 1, property_name="Villa A")
    await add_past_stays(db_session, test_user.id, guest.phone, 2, property_name="Villa B", first=1)

    assert await _is_repeat_guest_for_host(db_session, guest.id) is True
