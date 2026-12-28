"""Analytics page definitions (app/services/analytics_service.py): portfolio
metrics from canonical final_booking_price only, completeness reporting,
portfolio-level occupancy, the booking funnel, Mira impact counting only
CONFIRMED attribution,."""

import uuid
from datetime import date, timedelta

from app.models.booking import Booking
from app.models.call_session import CallSession
from app.models.lead import Lead
from app.models.property import Property
from app.services import analytics_service
from app.services.analytics_service import AnalyticsScope
from app.services.call_service import BROWSER_TEST_CALLER_NUMBER
from app.utils.dates import today_ist

PERIOD_START = date(2026, 1, 1)
PERIOD_END = date(2026, 1, 10)  # inclusive: 10 nights per property


async def _second_property(db, user) -> Property:
    property_ = Property(user_id=user.id, name="Palm House", city="Goa", base_price=5000)
    db.add(property_)
    await db.commit()
    await db.refresh(property_)
    return property_


def _booking(property_, check_in, check_out, *, price=None, kind="reservation", **extra) -> Booking:
    fields = dict(
        property_id=property_.id,
        check_in=check_in,
        check_out=check_out,
        platform="airbnb",
        source_uid=uuid.uuid4().hex,
        status="confirmed",
        kind=kind,
        price_status="pending_confirmation" if kind == "reservation" else "unknown",
    )
    if price is not None:
        fields.update(final_booking_price=price, price_status="confirmed", price_source="host_entered")
    fields.update(extra)
    return Booking(**fields)


async def _portfolio_fixture(db, user, villa):
    palm = await _second_property(db, user)
    db.add_all(
        [
            # Villa: 3 in-period nights at 9000 total.
            _booking(villa, date(2026, 1, 1), date(2026, 1, 4), price=9000),
            # Villa: 4-night stay, 3 nights (Jan 8, 9, 10) inside the period.
            _booking(villa, date(2026, 1, 8), date(2026, 1, 12), price=8000),
            # Villa: owner block on Jan 5 -- not inventory, not booked.
            _booking(villa, date(2026, 1, 5), date(2026, 1, 6), kind="blocked"),
            # Palm House: 3 nights, final price NOT confirmed yet.
            _booking(palm, date(2026, 1, 2), date(2026, 1, 5)),
        ]
    )
    await db.commit()
    return palm


def _scope(user, properties, *, today=None) -> AnalyticsScope:
    return AnalyticsScope(
        host=user, properties=properties, start=PERIOD_START, end=PERIOD_END, today=today or today_ist()
    )


async def test_portfolio_metrics_use_only_confirmed_final_prices(db_session, test_user, test_property):
    palm = await _portfolio_fixture(db_session, test_user, test_property)
    result = await analytics_service.portfolio_performance(
        db_session, _scope(test_user, [test_property, palm], today=date(2026, 1, 9))
    )

    # Inventory: 2 properties x 10 nights - 1 blocked night = 19.
    assert result["available_nights"] == 19
    assert result["blocked_nights"] == 1
    # Booked: villa 3 + 3, palm 3 = 9.
    assert result["booked_nights"] == 9
    # Portfolio occupancy is 9/19 -- NOT the average of per-property
    # occupancy (villa 6/9, palm 3/10 -> 0.4833).
    assert result["occupancy"] == round(9 / 19, 4)
    # Revenue: 9000 + 8000 * 3/4 (only in-period nights). The unpriced Palm
    # House stay contributes nothing -- never an inferred value.
    assert result["revenue"] == 15000.0
    # ADR over the PRICED stays' nights only: 15000 / 6.
    assert result["adr"] == 2500.0
    # RevPAR over all available nights.
    assert result["revpar"] == round(15000 / 19, 2)
    assert result["completeness"] == {
        "bookings_total": 3,
        "bookings_priced": 2,
        "bookings_missing_price": 1,
        "is_complete": False,
    }


async def test_upcoming_revenue_counts_future_nights_of_priced_bookings(db_session, test_user, test_property):
    palm = await _portfolio_fixture(db_session, test_user, test_property)
    db_session.add(_booking(palm, date(2026, 1, 20), date(2026, 1, 22)))  # future, unpriced
    await db_session.commit()
    result = await analytics_service.portfolio_performance(
        db_session, _scope(test_user, [test_property, palm], today=date(2026, 1, 9))
    )
    # Only the 8000 stay is still running on/after Jan 9: nights 9, 10, 11 of
    # its 4 -> 6000. The future unpriced stay is reported as missing.
    assert result["upcoming_revenue"] == 6000.0
    assert result["upcoming_completeness"]["bookings_total"] == 2
    assert result["upcoming_completeness"]["bookings_missing_price"] == 1


async def test_no_priced_bookings_means_no_revenue_not_zero(db_session, test_user, test_property):
    db_session.add(_booking(test_property, date(2026, 1, 2), date(2026, 1, 4)))
    await db_session.commit()
    result = await analytics_service.portfolio_performance(db_session, _scope(test_user, [test_property]))
    assert result["revenue"] is None
    assert result["adr"] is None
    assert result["revpar"] is None
    assert result["occupancy"] == round(2 / 10, 4)
    assert result["completeness"]["bookings_missing_price"] == 1


async def test_negotiated_price_is_never_used_as_revenue(db_session, test_user, test_property):
    db_session.add(
        _booking(test_property, date(2026, 1, 2), date(2026, 1, 4), initial_price=10000, negotiated_price=9000)
    )
    await db_session.commit()
    result = await analytics_service.portfolio_performance(db_session, _scope(test_user, [test_property]))
    assert result["revenue"] is None


async def test_property_filter_scopes_portfolio(db_session, test_user, test_property):
    palm = await _portfolio_fixture(db_session, test_user, test_property)
    result = await analytics_service.portfolio_performance(db_session, _scope(test_user, [palm]))
    assert result["available_nights"] == 10
    assert result["booked_nights"] == 3
    assert result["revenue"] is None


async def _call(db, user, property_, *, call_type="BOOKING_LEAD", lead=None, caller="+919811111111", status="completed"):
    call = CallSession(
        user_id=user.id,
        property_id=property_.id,
        caller_number=caller,
        call_type=call_type,
        status=status,
        lead_id=lead.id if lead else None,
    )
    db.add(call)
    await db.commit()
    return call


async def _lead(db, user, temperature, status="open", **extra) -> Lead:
    lead = Lead(user_id=user.id, lead_temperature=temperature, status=status, **extra)
    db.add(lead)
    await db.commit()
    return lead


def _today_scope(user, properties) -> AnalyticsScope:
    today = today_ist()
    return AnalyticsScope(host=user, properties=properties, start=today - timedelta(days=1), end=today + timedelta(days=1))


async def test_booking_funnel_uses_persisted_stages(db_session, test_user, test_property):
    warm = await _lead(db_session, test_user, "warm")
    hot = await _lead(db_session, test_user, "hot")
    booked = await _lead(db_session, test_user, "very_hot", status="booked")
    await _call(db_session, test_user, test_property, lead=warm)
    await _call(db_session, test_user, test_property, lead=hot)
    await _call(db_session, test_user, test_property, lead=booked)
    await _call(db_session, test_user, test_property, call_type="GENERAL_QUERY")
    await _call(db_session, test_user, test_property, caller=BROWSER_TEST_CALLER_NUMBER)  # excluded
    await _call(db_session, test_user, test_property, call_type="MISSED_AGENT_BUSY")  # never a conversation

    scope = _today_scope(test_user, [test_property])
    conversations = await analytics_service._load_conversations(db_session, scope, all_properties=True)
    stages = {s["key"]: s for s in analytics_service.booking_funnel(conversations)["stages"]}
    assert [stages[k]["value"] for k in stages] == [4, 3, 3, 2, 1, 1]
    assert stages["booking_related"]["rate_from_previous"] == 0.75
    assert stages["all_conversations"]["rate_from_previous"] is None


async def test_escalated_booking_call_still_counts_as_booking_related(db_session, test_user, test_property):
    call = await _call(db_session, test_user, test_property, call_type="ESCALATED_NO_TRANSFER")
    call.ai_summary = {"booking_snapshot": {"intent": "New Booking"}}
    await db_session.commit()
    scope = _today_scope(test_user, [test_property])
    conversations = await analytics_service._load_conversations(db_session, scope, all_properties=True)
    stages = {s["key"]: s["value"] for s in analytics_service.booking_funnel(conversations)["stages"]}
    assert stages["booking_related"] == 1


async def test_zero_night_legacy_row_does_not_break_the_dashboard(db_session, test_user, test_property):
    # Rows written before BookingCreate validated check_out > check_in.
    db_session.add(_booking(test_property, date(2026, 1, 3), date(2026, 1, 3), price=5000))
    await db_session.commit()
    result = await analytics_service.portfolio_performance(
        db_session, _scope(test_user, [test_property], today=date(2026, 1, 2))
    )
    assert result["revenue"] is None
    assert result["upcoming_revenue"] is None
