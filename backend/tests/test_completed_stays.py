"""C1 (docs/conversational-building.md): a stay is a booking whose check-out date has passed, not a phone call."""

import uuid
from datetime import datetime, timedelta, timezone

from app.models.booking import Booking
from app.models.guest_profile import GuestProfile
from app.models.lead import Lead
from app.models.payment import PaymentRequest
from app.models.user import User
from app.services import guest_booking_service, pricing_engine
from app.utils.dates import today_ist
from tests.stay_helpers import add_past_stays

TODAY = today_ist()
PHONE = "+919876543210"


async def _other_host(db) -> User:
    user = User(email=f"other-{uuid.uuid4().hex[:8]}@example.com", clerk_user_id=f"user_{uuid.uuid4().hex[:16]}")
    db.add(user)
    await db.commit()
    return user


async def test_three_calls_and_no_booking_is_zero_completed_stays(test_user, db_session):
    guest = GuestProfile(phone=PHONE, host_id=test_user.id, call_count=3)
    db_session.add(guest)
    for _ in range(3):
        db_session.add(Lead(user_id=test_user.id, status="open", phone=PHONE))
    await db_session.commit()

    stays = await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)

    assert stays.count == 0 and stays.last_check_out is None
    assert await pricing_engine._is_repeat_guest_for_host(db_session, guest.id) is False


async def test_two_past_bookings_are_two_completed_stays_and_earn_the_repeat_guest_signal(test_user, db_session):
    guest = GuestProfile(phone=PHONE, host_id=test_user.id, call_count=1)
    db_session.add(guest)
    await db_session.commit()
    await add_past_stays(db_session, test_user.id, PHONE, 2)

    stays = await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)

    assert stays.count == 2
    assert stays.last_check_out == TODAY - timedelta(days=10)
    assert await pricing_engine._is_repeat_guest_for_host(db_session, guest.id) is True


async def test_a_stay_ending_today_or_later_is_not_completed(test_user, db_session):
    for offset in (0, 1, 7):  # checks out today, tomorrow, next week
        db_session.add(
            Lead(
                user_id=test_user.id,
                status="booked",
                phone=PHONE,
                check_in=TODAY + timedelta(days=offset - 2),
                check_out=TODAY + timedelta(days=offset),
                properties_discussed=["Test Villa"],
            )
        )
    await db_session.commit()

    assert (await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)).count == 0


async def test_the_day_after_checkout_the_stay_counts(test_user, db_session):
    db_session.add(
        Lead(
            user_id=test_user.id,
            status="booked",
            phone=PHONE,
            check_in=TODAY - timedelta(days=3),
            check_out=TODAY - timedelta(days=1),
            properties_discussed=["Test Villa"],
        )
    )
    await db_session.commit()

    assert (await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)).count == 1


async def test_bookings_with_another_host_never_cross_over(test_user, db_session):
    other = await _other_host(db_session)
    await add_past_stays(db_session, other.id, PHONE, 3)

    assert (await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)).count == 0
    assert (await guest_booking_service.completed_stays(db_session, other.id, PHONE)).count == 3


async def test_the_same_stay_as_a_booked_lead_and_a_calendar_booking_counts_once(
    test_user, test_property, db_session
):
    check_out = TODAY - timedelta(days=20)
    await add_past_stays(db_session, test_user.id, PHONE, 1, property_name="Test Villa (display name)")
    lead_stay_out = TODAY - timedelta(days=10)
    db_session.add(
        Booking(
            property_id=test_property.id,
            guest_phone=PHONE,
            guest_name="Priya",
            check_in=lead_stay_out - timedelta(days=2),  # exactly the booked Lead's dates
            check_out=lead_stay_out,
        )
    )
    db_session.add(
        Booking(  # a genuinely different past stay
            property_id=test_property.id,
            guest_phone=PHONE,
            guest_name="Priya",
            check_in=check_out - timedelta(days=2),
            check_out=check_out,
        )
    )
    await db_session.commit()

    stays = await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)

    assert stays.count == 2  # not 3: the Lead and the calendar row are one stay


async def test_a_name_that_matches_is_not_a_stay_only_the_phone_is(test_user, db_session):
    db_session.add(
        Lead(
            user_id=test_user.id,
            status="booked",
            phone="+911111111111",
            guest_name="Priya",
            check_in=TODAY - timedelta(days=5),
            check_out=TODAY - timedelta(days=3),
            properties_discussed=["Test Villa"],
        )
    )
    await db_session.commit()

    assert (await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)).count == 0


async def test_a_closed_lead_counts_only_with_a_paid_payment_or_a_calendar_block(
    test_user, test_property, db_session
):
    def closed(days_ago):
        return Lead(
            user_id=test_user.id,
            status="closed",
            phone=PHONE,
            check_in=TODAY - timedelta(days=days_ago + 2),
            check_out=TODAY - timedelta(days=days_ago),
            properties_discussed=["Test Villa"],
        )

    merely_closed, paid, blocked = closed(10), closed(40), closed(70)
    db_session.add_all([merely_closed, paid, blocked])
    await db_session.commit()
    db_session.add(
        PaymentRequest(
            user_id=test_user.id,
            property_id=test_property.id,
            lead_id=paid.id,
            check_in=paid.check_in,
            check_out=paid.check_out,
            total_amount=1000,
            amount_due=1000,
            hold_expires_at=datetime.now(timezone.utc),
            status="paid",
        )
    )
    db_session.add(
        Booking(
            property_id=test_property.id,
            check_in=blocked.check_in,
            check_out=blocked.check_out,
            mira_attribution_lead_id=blocked.id,
        )
    )
    await db_session.commit()

    stays = await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)

    assert stays.count == 2  # the enquiry the host merely closed is not a stay


async def test_no_usable_phone_is_no_stays_and_never_raises(test_user, db_session):
    for phone in (None, "", "12345"):
        assert (await guest_booking_service.completed_stays(db_session, test_user.id, phone)).count == 0


async def test_guest_memory_counts_calls_into_call_count_and_keeps_the_deprecated_mirror(
    db_session, test_user, test_call_session
):
    from app.services import guest_memory_service

    guest = GuestProfile(phone=PHONE, host_id=test_user.id)
    db_session.add(guest)
    await db_session.commit()
    db_session.add(Lead(user_id=test_user.id, call_session_id=test_call_session.id, conversation_summary="asked about parking"))
    await db_session.commit()

    await guest_memory_service.update_guest_memory_from_call(
        db_session, test_call_session.id, guest.id, None, None
    )
    await db_session.refresh(guest)

    assert guest.call_count == 1
    assert guest.total_stays == 1  # deprecated mirror of call_count
    assert (await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)).count == 0


async def test_the_relationship_is_loyal_without_any_host_discount_policy(test_user, db_session):
    """Loyalty (the conversational recognition) does not depend on the host having a negotiation rule; the
    discount does, and only the discount."""
    from app.services import relationship_service
    from app.models.negotiation_rule import NegotiationRule

    guest = GuestProfile(phone=PHONE, host_id=test_user.id, name="Priya", call_count=3)
    db_session.add(guest)
    await db_session.commit()
    await add_past_stays(db_session, test_user.id, PHONE, 2)

    stays = await guest_booking_service.completed_stays(db_session, test_user.id, PHONE)
    relationship = relationship_service.build_relationship(guest, stays, None, TODAY)
    assert relationship.loyal is True
    assert await pricing_engine.has_repeat_guest_discount(db_session, test_user.id) is False  # no policy: no discount

    db_session.add(
        NegotiationRule(host_id=test_user.id, rule_type="discount_repeat_guest", discount_percent=7, status="approved")
    )
    await db_session.commit()
    assert await pricing_engine.has_repeat_guest_discount(db_session, test_user.id) is True
    assert relationship_service.build_relationship(guest, stays, None, TODAY) == relationship  # unchanged by the policy
