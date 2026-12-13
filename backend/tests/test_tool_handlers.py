from datetime import date, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.models.technician import Technician
from app.models.unanswered_question import UnansweredQuestion
from app.models.property import Property
from app.schemas.tool import (
    CheckCalendarArgs,
    DispatchTechnicianArgs,
    EscalateToHostArgs,
    GetPricingArgs,
    NegotiateRateArgs,
    RecommendPropertiesArgs,
    SearchFaqArgs,
    SendWhatsappArgs,
    UpdateLeadArgs,
)
from app.services import lead_service, tool_handlers
from app.services.notification_service import list_notifications
from app.services.property.pitch_formatter import render_recommendation_text


async def test_check_calendar_available(test_property, db_session):
    today = date.today()
    args = CheckCalendarArgs(
        property_id=str(test_property.id), check_in=today + timedelta(days=10), check_out=today + timedelta(days=12)
    )
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "AVAILABLE" in result
    assert test_property.name in result


async def test_check_calendar_unknown_property(db_session):
    args = CheckCalendarArgs(property_id="00000000-0000-0000-0000-000000000000", check_in=date.today(), check_out=date.today() + timedelta(days=1))
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "couldn't find" in result.lower()


async def test_check_calendar_on_checked_fires_with_real_property_and_availability(test_property, db_session):
    """Phase 4b.1 (documentation/agent-conversation-improvement.md): on_checked
    is the hook property_recommendation_guard uses to verify the model's
    reply doesn't contradict the real availability result."""
    today = date.today()
    args = CheckCalendarArgs(
        property_id=str(test_property.id), check_in=today + timedelta(days=10), check_out=today + timedelta(days=12)
    )
    calls = []
    await tool_handlers.handle_check_calendar(
        db_session, args, on_checked=lambda property_, available: calls.append((property_.name, available))
    )
    assert calls == [(test_property.name, True)]


async def test_check_calendar_on_checked_never_fires_on_not_found(db_session):
    args = CheckCalendarArgs(
        property_id="00000000-0000-0000-0000-000000000000", check_in=date.today(), check_out=date.today() + timedelta(days=1)
    )
    calls = []
    await tool_handlers.handle_check_calendar(
        db_session, args, on_checked=lambda property_, available: calls.append((property_.name, available))
    )
    assert calls == []


async def test_check_calendar_exceeds_max_guests(test_property, db_session):
    today = date.today()
    args = CheckCalendarArgs(
        property_id=str(test_property.id),
        check_in=today + timedelta(days=10),
        check_out=today + timedelta(days=12),
        num_guests=test_property.max_guests + 5,
    )
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "sleeps up to" in result


def _next_saturday(from_date: date) -> date:
    return from_date + timedelta(days=(5 - from_date.weekday()) % 7 or 7)


async def test_check_calendar_rejects_saturday_only_when_rule_enabled(test_property, db_session):
    test_property.saturday_minimum_stay_enabled = True
    await db_session.commit()

    saturday = _next_saturday(date.today())
    args = CheckCalendarArgs(
        property_id=str(test_property.id), check_in=saturday, check_out=saturday + timedelta(days=1)
    )
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "two-night minimum" in result.lower()
    assert "saturday" in result.lower()


async def test_check_calendar_allows_saturday_sunday_when_rule_enabled(test_property, db_session):
    test_property.saturday_minimum_stay_enabled = True
    await db_session.commit()

    saturday = _next_saturday(date.today())
    args = CheckCalendarArgs(
        property_id=str(test_property.id), check_in=saturday, check_out=saturday + timedelta(days=2)
    )
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "AVAILABLE" in result


async def test_check_calendar_allows_saturday_only_when_rule_disabled(test_property, db_session):
    # saturday_minimum_stay_enabled defaults to False -- a lone Saturday
    # night is only rejected for hosts who explicitly opt in.
    assert test_property.saturday_minimum_stay_enabled is False

    saturday = _next_saturday(date.today())
    args = CheckCalendarArgs(
        property_id=str(test_property.id), check_in=saturday, check_out=saturday + timedelta(days=1)
    )
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "AVAILABLE" in result


async def test_check_calendar_saturday_rule_does_not_block_non_saturday_one_night_stay(test_property, db_session):
    test_property.saturday_minimum_stay_enabled = True
    await db_session.commit()

    # A 1-night stay that doesn't touch a Saturday at all (e.g. a Tuesday
    # night) must be unaffected by this rule.
    saturday = _next_saturday(date.today())
    tuesday = saturday + timedelta(days=3)  # Saturday + 3 = Tuesday
    assert tuesday.weekday() == 1
    args = CheckCalendarArgs(property_id=str(test_property.id), check_in=tuesday, check_out=tuesday + timedelta(days=1))
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "AVAILABLE" in result


async def test_check_calendar_weekend_minimum_stay_rule_blocks_short_weekend_stay(
    test_property, db_session, test_user
):
    """Phase 6 (Negotiation engine): a host-configured minimum_stay_nights
    rule (via the new AI Training/Pricing pricing-rules flow) is a SECOND,
    additive check alongside the existing flat Property.minimum_nights --
    only enforced when host_user_id is actually passed (so the rule can be
    looked up) and only for a stay that includes a Friday/Saturday night."""
    from app.models.negotiation_rule import NegotiationRule

    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="minimum_stay_nights",
            condition={"weekend_min_nights": 2},
            property_ids=[str(test_property.id)],
            status="approved",
        )
    )
    await db_session.commit()

    def _next_weekday(start: date, weekday: int) -> date:
        delta = (weekday - start.weekday()) % 7
        return start + timedelta(days=delta or 7)

    friday = _next_weekday(date.today(), 4)
    args = CheckCalendarArgs(
        property_id=str(test_property.id), check_in=friday, check_out=friday + timedelta(days=1)
    )
    result = await tool_handlers.handle_check_calendar(db_session, args, host_user_id=test_user.id)
    assert "minimum stay of 2 nights" in result


async def test_check_calendar_weekend_minimum_stay_rule_ignored_without_host_user_id(
    test_property, db_session, test_user
):
    """Confirms the rule lookup is genuinely gated on host_user_id being
    passed -- a caller that omits it (host_user_id=None, the existing
    default) sees zero behavior change, same fail-closed guarantee as
    every other host-policy lookup in this codebase."""
    from app.models.negotiation_rule import NegotiationRule

    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="minimum_stay_nights",
            condition={"weekend_min_nights": 2},
            property_ids=[str(test_property.id)],
            status="approved",
        )
    )
    await db_session.commit()

    def _next_weekday(start: date, weekday: int) -> date:
        delta = (weekday - start.weekday()) % 7
        return start + timedelta(days=delta or 7)

    friday = _next_weekday(date.today(), 4)
    args = CheckCalendarArgs(
        property_id=str(test_property.id), check_in=friday, check_out=friday + timedelta(days=1)
    )
    result = await tool_handlers.handle_check_calendar(db_session, args)
    assert "AVAILABLE" in result
async def test_get_pricing_includes_total(test_property, db_session):
    today = date.today()
    args = GetPricingArgs(
        property_id=str(test_property.id), check_in=today + timedelta(days=1), check_out=today + timedelta(days=3), num_guests=2
    )
    result = await tool_handlers.handle_get_pricing(db_session, args)
    assert "total" in result.lower()
    assert test_property.name in result


async def test_get_pricing_args_rejects_dates_and_nights_together():
    with pytest.raises(ValidationError):
        GetPricingArgs(
            property_id="x",
            check_in=date.today(),
            check_out=date.today() + timedelta(days=1),
            nights=2,
            num_guests=2,
        )


async def test_get_pricing_args_rejects_neither_dates_nor_nights():
    with pytest.raises(ValidationError):
        GetPricingArgs(property_id="x", num_guests=2)


async def test_get_pricing_nights_only_base_price_property_quotes_without_caveat(test_property, db_session):
    # A vague-timeline guest ("3 nights sometime in October") on a plain
    # base-price property must still get a real quote -- no exact dates
    # required, and no estimate caveat since base_price*nights is always
    # exact for this kind of property, dates or not.
    args = GetPricingArgs(property_id=str(test_property.id), nights=3, num_guests=2)
    result = await tool_handlers.handle_get_pricing(db_session, args)
    assert "total" in result.lower()
    assert "3 night" in result
    assert "ballpark" not in result.lower()


async def test_get_pricing_nights_only_smart_pricing_property_adds_estimate_caveat(test_property, db_session):
    # Same vague-timeline call, but exact_airbnb_pricing is on and no
    # window_start was passed -- must fall back to a base_price estimate
    # AND tell the guest plainly that it's provisional, per the user's
    # explicit requirement that this caveat never be silently dropped.
    test_property.exact_airbnb_pricing = True
    test_property.airbnb_listing_id = "123456789"
    await db_session.commit()

    args = GetPricingArgs(property_id=str(test_property.id), nights=3, num_guests=2)
    result = await tool_handlers.handle_get_pricing(db_session, args)
    assert "total" in result.lower()
    assert "ballpark" in result.lower()
    assert "week" in result.lower()


async def test_get_pricing_early_checkin_fee_only_surfaced_when_requested(test_property, db_session, test_user):
    """Phase 6: a host-configured early_checkin_fee is only ever included in
    the spoken summary when the guest explicitly asked (requested_early_checkin
    set true) -- never volunteered as part of a normal price quote."""
    from app.models.negotiation_rule import NegotiationRule

    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="early_checkin_fee",
            condition={"fee": 1200},
            property_ids=[str(test_property.id)],
            status="approved",
        )
    )
    await db_session.commit()

    today = date.today()
    not_requested = GetPricingArgs(
        property_id=str(test_property.id), check_in=today + timedelta(days=1), check_out=today + timedelta(days=3), num_guests=2
    )
    result_not_requested = await tool_handlers.handle_get_pricing(db_session, not_requested, host_user_id=test_user.id)
    assert "early check-in" not in result_not_requested.lower()

    requested = GetPricingArgs(
        property_id=str(test_property.id),
        check_in=today + timedelta(days=1),
        check_out=today + timedelta(days=3),
        num_guests=2,
        requested_early_checkin=True,
    )
    result_requested = await tool_handlers.handle_get_pricing(db_session, requested, host_user_id=test_user.id)
    assert "early check-in" in result_requested.lower()
    assert "1,200" in result_requested


async def test_get_pricing_weekend_minimum_stay_rule_blocks_short_quote(test_property, db_session, test_user):
    """Self-review fix: GOLDEN_RULES tells the model get_pricing (not just
    check_calendar) will surface a minimum-stay requirement -- confirms
    handle_get_pricing actually enforces the same host-configured
    minimum_stay_nights rule as handle_check_calendar, rather than quoting
    a full price for a stay that's actually too short."""
    from app.models.negotiation_rule import NegotiationRule

    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="minimum_stay_nights",
            condition={"weekend_min_nights": 2},
            property_ids=[str(test_property.id)],
            status="approved",
        )
    )
    await db_session.commit()

    def _next_weekday(start: date, weekday: int) -> date:
        delta = (weekday - start.weekday()) % 7
        return start + timedelta(days=delta or 7)

    friday = _next_weekday(date.today(), 4)
    args = GetPricingArgs(
        property_id=str(test_property.id), check_in=friday, check_out=friday + timedelta(days=1), num_guests=2
    )
    result = await tool_handlers.handle_get_pricing(db_session, args, host_user_id=test_user.id)
    assert "minimum stay of 2 nights" in result
    assert "total" not in result.lower()


async def test_get_pricing_nights_only_still_enforces_flat_minimum_stay_rule(test_property, db_session, test_user):
    """A flat min_nights floor (unlike weekend_min_nights) is date-position-
    independent, so it must still block a too-short nights-only quote even
    with no exact dates yet -- confirms the vague-timeline path didn't
    silently drop this enforcement along with the (correctly-skipped)
    weekend-specific check."""
    from app.models.negotiation_rule import NegotiationRule

    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="minimum_stay_nights",
            condition={"min_nights": 3},
            property_ids=[str(test_property.id)],
            status="approved",
        )
    )
    await db_session.commit()

    args = GetPricingArgs(property_id=str(test_property.id), nights=2, num_guests=2)
    result = await tool_handlers.handle_get_pricing(db_session, args, host_user_id=test_user.id)
    assert "minimum stay of 3 nights" in result
    assert "total" not in result.lower()


async def test_get_pricing_on_priced_fires_with_real_property_and_breakdown(test_property, db_session):
    today = date.today()
    args = GetPricingArgs(
        property_id=str(test_property.id), check_in=today + timedelta(days=1), check_out=today + timedelta(days=3), num_guests=2
    )
    calls = []
    await tool_handlers.handle_get_pricing(
        db_session, args, on_priced=lambda property_, breakdown: calls.append((property_.name, breakdown.total))
    )
    assert len(calls) == 1
    assert calls[0][0] == test_property.name
    assert calls[0][1] > 0


async def test_get_pricing_never_quotes_zero_when_base_price_is_zero(test_user, db_session):
    # Confirmed live 2026-07-23: a property with base_price=0 (and no live
    # price available) was quoted to a guest as "zero rupees for the night".
    # The guard must refuse to quote it and instead direct an escalation.
    zero_priced = Property(
        user_id=test_user.id,
        name="Zero Villa",
        city="Goa",
        exophone=f"+9180{__import__('uuid').uuid4().int % 10**8:08d}",
        base_price=0,
        max_guests=2,
    )
    db_session.add(zero_priced)
    await db_session.commit()
    await db_session.refresh(zero_priced)

    today = date.today()
    args = GetPricingArgs(
        property_id=str(zero_priced.id), check_in=today + timedelta(days=1), check_out=today + timedelta(days=2), num_guests=2
    )
    calls = []
    result = await tool_handlers.handle_get_pricing(
        db_session, args, on_priced=lambda property_, breakdown: calls.append(property_)
    )
    # Returns the price-unavailable directive, not a numeric quote.
    assert result == tool_handlers._PRICE_UNAVAILABLE_MESSAGE
    assert "₹" not in result
    assert "escalate_to_host" in result
    # on_priced must never fire on this refusal path -- there is no real
    # quote to verify a reply against.
    assert calls == []


async def test_negotiate_rate_on_priced_fires_with_real_property_and_result(test_property, test_user, db_session):
    today = date.today()
    args = NegotiateRateArgs(
        property_id=str(test_property.id), check_in=today + timedelta(days=1), check_out=today + timedelta(days=3), num_guests=2
    )
    calls = []
    await tool_handlers.handle_negotiate_rate(
        db_session,
        args,
        host_user_id=test_user.id,
        on_priced=lambda property_, result: calls.append((property_.name, result.counter_offer)),
    )
    assert len(calls) == 1
    assert calls[0][0] == test_property.name
    assert calls[0][1] > 0


async def test_negotiate_rate_never_quotes_zero_when_base_price_is_zero(test_user, db_session):
    zero_priced = Property(
        user_id=test_user.id,
        name="Zero Villa",
        city="Goa",
        exophone=f"+9180{__import__('uuid').uuid4().int % 10**8:08d}",
        base_price=0,
        max_guests=2,
    )
    db_session.add(zero_priced)
    await db_session.commit()
    await db_session.refresh(zero_priced)

    today = date.today()
    args = NegotiateRateArgs(
        property_id=str(zero_priced.id), check_in=today + timedelta(days=1), check_out=today + timedelta(days=2), num_guests=2
    )
    calls = []
    result = await tool_handlers.handle_negotiate_rate(
        db_session, args, host_user_id=test_user.id, on_priced=lambda property_, result: calls.append(property_)
    )
    assert result == tool_handlers._PRICE_UNAVAILABLE_MESSAGE
    assert "₹" not in result
    assert "escalate_to_host" in result
    assert calls == []


async def test_get_pricing_backfills_lead_even_if_update_lead_never_called(test_property, test_call_session, db_session):
    # Regression: real calls were going through a full get_pricing/negotiate_rate
    # negotiation and ending with zero Lead row, because the model said its
    # escalation/booking phrases without reliably calling update_lead itself.
    # get_pricing/negotiate_rate/check_calendar now backfill a Lead as a side
    # effect, independent of the model ever calling update_lead.
    today = date.today()
    check_in, check_out = today + timedelta(days=1), today + timedelta(days=3)
    args = GetPricingArgs(
        property_id=str(test_property.id), check_in=check_in, check_out=check_out, num_guests=2
    )
    await tool_handlers.handle_get_pricing(
        db_session, args, host_user_id=test_property.user_id, call_session_id=test_call_session.id
    )

    leads = await lead_service.list_leads(db_session, test_property.user_id)
    assert len(leads) == 1
    assert leads[0].properties_discussed == [test_property.name]
    assert leads[0].check_in == check_in
    assert leads[0].check_out == check_out
    assert leads[0].num_guests == 2


async def test_get_pricing_backfill_never_overwrites_guest_stated_dates(test_property, test_call_session, db_session):
    # update_lead's explicit dates (what the guest actually said) must win
    # over the backfill's blank-only semantics -- never silently overwritten
    # by a later get_pricing call for different dates the LLM is just checking.
    real_check_in, real_check_out = date.today() + timedelta(days=30), date.today() + timedelta(days=32)
    await lead_service.upsert_lead(
        db_session, test_property.user_id, test_call_session.id, check_in=real_check_in, check_out=real_check_out
    )

    other_check_in = date.today() + timedelta(days=5)
    args = GetPricingArgs(
        property_id=str(test_property.id),
        check_in=other_check_in,
        check_out=other_check_in + timedelta(days=1),
        num_guests=2,
    )
    await tool_handlers.handle_get_pricing(
        db_session, args, host_user_id=test_property.user_id, call_session_id=test_call_session.id
    )

    leads = await lead_service.list_leads(db_session, test_property.user_id)
    assert len(leads) == 1
    assert leads[0].check_in == real_check_in
    assert leads[0].check_out == real_check_out


async def test_get_pricing_without_call_session_id_never_creates_a_lead(test_property, db_session):
    # No call_session_id (e.g. a unit test, or a future non-voice caller) --
    # never create a lead with nothing to dedupe it against.
    today = date.today()
    args = GetPricingArgs(
        property_id=str(test_property.id), check_in=today + timedelta(days=1), check_out=today + timedelta(days=3), num_guests=2
    )
    await tool_handlers.handle_get_pricing(db_session, args, host_user_id=test_property.user_id, call_session_id=None)

    leads = await lead_service.list_leads(db_session, test_property.user_id)
    assert len(leads) == 0


async def test_dispatch_technician_finds_specialist(test_property, db_session):
    db_session.add(
        Technician(property_id=test_property.id, name="Plumber Joe", specialty="plumbing", phone="+911234567890", rating=4.9)
    )
    await db_session.commit()

    args = DispatchTechnicianArgs(property_id=str(test_property.id), issue_type="plumbing", urgency="high")
    result = await tool_handlers.handle_dispatch_technician(db_session, args, call_session_id=None)
    assert "Plumber Joe" in result

    notifications = await list_notifications(db_session)
    assert any("Plumber Joe" in n.message for n in notifications)


async def test_dispatch_technician_no_technician_on_file(test_property, db_session):
    args = DispatchTechnicianArgs(property_id=str(test_property.id), issue_type="lock", urgency="emergency")
    result = await tool_handlers.handle_dispatch_technician(db_session, args, call_session_id=None)
    assert "don't have" in result.lower()


async def test_send_whatsapp_creates_notification(test_property, db_session):
    args = SendWhatsappArgs(phone="+919999999999", message="Hello guest")
    result = await tool_handlers.handle_send_whatsapp(db_session, args, property_id=test_property.id, call_session_id=None)
    assert "queued" in result.lower()

    notifications = await list_notifications(db_session)
    assert any(n.channel == "whatsapp" and "Hello guest" in n.message for n in notifications)


async def test_escalate_to_host_creates_urgent_notification(test_property, db_session):
    args = EscalateToHostArgs(
        property_id=str(test_property.id),
        reason="No water",
        urgency="emergency",
        call_summary="Guest very upset",
        guest_phone="+919999999999",
    )
    result = await tool_handlers.handle_escalate_to_host(
        db_session, args, call_session_id=None, host_user_id=test_property.user_id
    )
    assert "emergency" in result.lower()

    notifications = await list_notifications(db_session)
    assert any(n.urgency == "emergency" for n in notifications)


async def test_escalate_to_host_also_saves_lead_so_it_isnt_left_empty(test_property, db_session):
    # Regression: escalate_to_host used to only create a notification --
    # the rich call_summary/phone the model had already gathered never made
    # it into the Lead row, so a clearly hot lead stayed empty in the CRM.
    args = EscalateToHostArgs(
        property_id=str(test_property.id),
        reason="Finalize booking",
        urgency="medium",
        call_summary="Guest wants to book for 2 guests, July 3-5, total ₹12,987",
        guest_phone="+919999999999",
    )
    await tool_handlers.handle_escalate_to_host(
        db_session, args, call_session_id=None, host_user_id=test_property.user_id
    )

    leads = await lead_service.list_leads(db_session, test_property.user_id)
    assert len(leads) == 1
    # EscalateToHostArgs normalises a phone to its last 10 digits (schemas/tool.py _normalize_phone).
    assert leads[0].phone == "9999999999"
    assert "12,987" in leads[0].conversation_summary
    assert leads[0].escalated is True


async def test_escalate_to_host_without_property_id_still_notifies_host(test_property, db_session):
    # Regression: a guest can ask to be escalated/transferred before ever
    # choosing a property (e.g. a Lead Agent call, "let me talk to the
    # host" as the first thing said). property_id must be optional --
    # host_user_id alone is enough to route the escalation.
    args = EscalateToHostArgs(
        reason="Wants to speak to the host directly",
        urgency="medium",
        guest_phone="+919999999999",
    )
    result = await tool_handlers.handle_escalate_to_host(
        db_session, args, call_session_id=None, host_user_id=test_property.user_id
    )
    assert "medium" in result.lower()

    notifications = await list_notifications(db_session, user_id=test_property.user_id)
    assert any(n.property_id is None and n.urgency == "medium" for n in notifications)

    leads = await lead_service.list_leads(db_session, test_property.user_id)
    assert any(lead.escalated is True for lead in leads)


async def test_negotiate_rate_returns_message(test_property, db_session):
    today = date.today()
    args = NegotiateRateArgs(
        property_id=str(test_property.id),
        check_in=today + timedelta(days=1),
        check_out=today + timedelta(days=3),
        guest_offer=1,
        guest_loyalty="frequent",
    )
    result = await tool_handlers.handle_negotiate_rate(db_session, args)
    assert test_property.name in result


async def test_negotiate_rate_threads_host_user_id_to_disable_negotiation(test_property, test_user, db_session):
    """Confirms handle_negotiate_rate's new host_user_id parameter actually
    reaches pricing_engine.negotiate_rate -- a host with negotiation_allowed
    turned off should get the refusal message through this exact call path,
    the same one app/voice/tools.py's negotiate_rate wrapper uses."""
    test_user.negotiation_allowed = False
    await db_session.commit()

    today = date.today()
    args = NegotiateRateArgs(
        property_id=str(test_property.id),
        check_in=today + timedelta(days=1),
        check_out=today + timedelta(days=3),
        guest_offer=1,
        guest_loyalty="new",
    )
    result = await tool_handlers.handle_negotiate_rate(db_session, args, host_user_id=test_user.id)
    assert "best price" in result.lower()


async def test_search_faq_logs_gap_when_no_verified_answer(test_property, test_call_session, db_session):
    args = SearchFaqArgs(query="Do you allow pets?", property_id=str(test_property.id))
    result = await tool_handlers.handle_search_faq(
        db_session, args, test_property.user_id, test_property.id, test_call_session.id
    )
    assert "don't have verified information" in result

    gaps = (await db_session.scalars(select(UnansweredQuestion))).all()
    assert len(gaps) == 1
    assert gaps[0].question == "Do you allow pets?"
    assert gaps[0].normalized_question == "do you allow pets?"
    assert gaps[0].property_id == test_property.id
    assert gaps[0].call_session_id == test_call_session.id
    assert gaps[0].status == "pending"


async def test_search_faq_on_answered_fires_with_real_property_when_resolved(test_property, db_session):
    """Phase 4b.3 (documentation/agent-conversation-improvement.md):
    on_answered is the hook property_recommendation_guard uses to verify the
    model's reply doesn't invent an amenity absent from the real list."""
    args = SearchFaqArgs(query="Is wifi free?", property_id=str(test_property.id))
    calls = []
    await tool_handlers.handle_search_faq(
        db_session, args, test_property.user_id, test_property.id, on_answered=lambda property_: calls.append(property_)
    )
    assert len(calls) == 1
    assert calls[0].id == test_property.id
    assert calls[0].amenities == test_property.amenities


async def test_search_faq_on_answered_never_fires_for_portfolio_wide_query(test_property, db_session):
    """No property_id resolved at all (a true portfolio-wide query) -- there
    is no single property's amenity list to verify a reply against, so the
    callback must not fire."""
    args = SearchFaqArgs(query="Do you have a pool anywhere?", property_id=None)
    calls = []
    await tool_handlers.handle_search_faq(
        db_session, args, test_property.user_id, None, on_answered=lambda property_: calls.append(property_)
    )
    assert calls == []


async def test_search_faq_no_gap_logged_when_answer_found(test_property, db_session):
    # test_property's fixture already has a legacy Property.faq entry for
    # "Is wifi free?" -- a real match should not also create a gap row.
    args = SearchFaqArgs(query="Is wifi free?", property_id=str(test_property.id))
    result = await tool_handlers.handle_search_faq(db_session, args, test_property.user_id, test_property.id)
    assert "Yes" in result

    gaps = (await db_session.scalars(select(UnansweredQuestion))).all()
    assert len(gaps) == 0


async def test_update_lead_persists_occasion(test_property, test_call_session, db_session):
    args = UpdateLeadArgs(occasion="Guest said it's their honeymoon, wants a room with a view")
    await tool_handlers.handle_update_lead(db_session, args, test_property.user_id, test_call_session.id)

    leads = await lead_service.list_leads(db_session, test_property.user_id)
    assert len(leads) == 1
    assert leads[0].occasion == "Guest said it's their honeymoon, wants a room with a view"


async def test_update_lead_flags_incomplete_phone(test_property, test_call_session, db_session):
    # Regression: STT dropping a digit produced a 9-digit number that was
    # silently saved with no signal anywhere that it was wrong -- the guest
    # never got a WhatsApp message and no one found out until much later.
    args = UpdateLeadArgs(phone="932635908")
    result = await tool_handlers.handle_update_lead(db_session, args, test_property.user_id, test_call_session.id)
    assert "Saved." in result
    assert "9 digits, not 10" in result
    assert "repeat their full 10-digit number" in result


async def test_update_lead_no_warning_for_full_phone(test_property, test_call_session, db_session):
    args = UpdateLeadArgs(phone="9326359081")
    result = await tool_handlers.handle_update_lead(db_session, args, test_property.user_id, test_call_session.id)
    assert result == "Saved."


async def test_send_whatsapp_flags_incomplete_phone(test_property, db_session):
    args = SendWhatsappArgs(phone="932635908", message="Hello!")
    result = await tool_handlers.handle_send_whatsapp(db_session, args, test_property.id, None)
    assert "9 digits, not 10" in result


async def test_recommend_properties_matches_south_goa_locality_without_literal_text(test_user, db_session):
    # Regression: Azure's real city is "Colva" and its neighborhood_info
    # never contains the literal words "South Goa" -- an ILIKE match on
    # those exact words silently excluded it from a "South Goa" query even
    # though Colva unambiguously is South Goa.
    azure = Property(
        user_id=test_user.id,
        name="Azure 1bhk",
        city="Colva",
        exophone="+918011112222",
        base_price=3500,
        max_guests=2,
        neighborhood_info="2 min walk to Colva Beach.",
    )
    north_property = Property(
        user_id=test_user.id,
        name="Limón",
        city="Siolim",
        exophone="+918033334444",
        base_price=3000,
        max_guests=3,
        neighborhood_info="Centrally located in North Goa.",
    )
    db_session.add_all([azure, north_property])
    await db_session.commit()

    args = RecommendPropertiesArgs(preferred_location="South Goa")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "Azure" in result_text
    assert "Limón" not in result_text


async def test_recommend_properties_south_goa_query_excludes_airport_travel_time_mention(test_user, db_session):
    """Regression for the exact live failure on 2026-07-27: Olive's real
    city is Siolim (North Goa), but its neighborhood_info mentions "Dabolim
    (South Goa airport)" purely as a travel-time reference point. Matching
    the literal "South Goa" phrase against neighborhood_info free text
    wrongly treated that incidental mention as the property being in South
    Goa -- a guest who explicitly asked for South Goa was recommended a
    North Goa property."""
    olive = Property(
        user_id=test_user.id,
        name="Olive-Wake up by the forest @ Pause Project 1bhk",
        city="Siolim",
        exophone="+918033336666",
        base_price=4500,
        max_guests=3,
        neighborhood_info=(
            "The Pause Project is centrally located in North Goa. Dabolim (South Goa airport) "
            "and Madgao railway station are both 75 mins away."
        ),
    )
    azure = Property(
        user_id=test_user.id,
        name="Azure 1bhk",
        city="Colva",
        exophone="+918011114444",
        base_price=3500,
        max_guests=2,
        neighborhood_info="2 min walk to Colva Beach.",
    )
    db_session.add_all([olive, azure])
    await db_session.commit()

    args = RecommendPropertiesArgs(preferred_location="South Goa")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "Azure" in result_text
    assert "Olive" not in result_text


async def test_recommend_properties_matches_north_goa_locality(test_user, db_session):
    north_property = Property(
        user_id=test_user.id,
        name="Limón",
        city="Siolim",
        exophone="+918033335555",
        base_price=3000,
        max_guests=3,
        neighborhood_info="Centrally located in North Goa.",
    )
    south_property = Property(
        user_id=test_user.id,
        name="Azure 1bhk",
        city="Colva",
        exophone="+918011113333",
        base_price=3500,
        max_guests=2,
        neighborhood_info="2 min walk to Colva Beach.",
    )
    db_session.add_all([north_property, south_property])
    await db_session.commit()

    args = RecommendPropertiesArgs(preferred_location="North Goa")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "Limón" in result_text
    assert "Azure" not in result_text


async def test_recommend_properties_matches_anglicized_city_name_to_official_name(test_user, db_session):
    """Regression for the exact live failure on 2026-09-30: a guest asked
    for "Bangalore," the property's own `city` is stored as "Bengaluru,"
    and the guest was told no property matched at all -- "bangalore" and
    "bengaluru" share no substring either direction, so a raw ILIKE match
    structurally cannot bridge the two names for the same city."""
    griha = Property(
        user_id=test_user.id,
        name="Griha 3BHK",
        city="Bengaluru",
        exophone="+918022223333",
        base_price=4200,
        max_guests=6,
    )
    db_session.add(griha)
    await db_session.commit()

    args = RecommendPropertiesArgs(preferred_location="Bangalore", num_guests=4)
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "Griha" in result_text


async def test_recommend_properties_matches_official_city_name_to_anglicized_name(test_user, db_session):
    """The reverse direction of the anglicized-name fix -- a guest asking
    for the current official name ("Bengaluru") must still find a property
    whose own city was typed as the older anglicized name ("Bangalore")."""
    older_listing = Property(
        user_id=test_user.id,
        name="MG Road Studio",
        city="Bangalore",
        exophone="+918022224444",
        base_price=3800,
        max_guests=2,
    )
    db_session.add(older_listing)
    await db_session.commit()

    args = RecommendPropertiesArgs(preferred_location="Bengaluru")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "MG Road Studio" in result_text


async def test_recommend_properties_suggests_combining_units_for_large_group(test_user, db_session):
    # No single property in the portfolio sleeps 6 -- rather than a flat
    # "couldn't find", the tool should surface the smaller units and let the
    # model suggest booking two of them together.
    unit_a = Property(
        user_id=test_user.id, name="Unit A", city="Siolim", exophone="+918011114444",
        base_price=3000, max_guests=3,
    )
    unit_b = Property(
        user_id=test_user.id, name="Unit B", city="Siolim", exophone="+918011115555",
        base_price=3200, max_guests=3,
    )
    db_session.add_all([unit_a, unit_b])
    await db_session.commit()

    args = RecommendPropertiesArgs(num_guests=6, preferred_location="Siolim")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "Unit A" in result_text
    assert "Unit B" in result_text
    assert "book two of them together" in result_text


async def test_recommend_properties_combo_fallback_keeps_all_four_units(test_user, db_session):
    # Regression: the retrieval pipeline's final result was unconditionally
    # capped to 3 options even on the small-units-combo path, where
    # sql_search deliberately over-fetches to 4 (since the combo_note tells
    # the guest to consider pairing units, dropping one silently
    # contradicts that suggestion). All 4 units must survive to the final
    # rendered result.
    units = [
        Property(
            user_id=test_user.id, name=f"Unit {letter}", city="Siolim",
            exophone=f"+91801111{i}{i}{i}{i}", base_price=3000 + i * 100, max_guests=3,
        )
        for i, letter in enumerate("ABCD", start=1)
    ]
    db_session.add_all(units)
    await db_session.commit()

    args = RecommendPropertiesArgs(num_guests=6, preferred_location="Siolim")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    assert len(result.options) == 4


async def test_recommend_properties_ranks_required_amenity_match_first_without_excluding_others(
    test_user, db_session
):
    """Recommendation conversations ("Phase X"): required_amenities became a
    soft ranking preference (filter_builder.py's apply_amenity_boost), never
    a hard WHERE filter -- so a property lacking the requested amenity is
    still returned (ranked after the match), not silently excluded. This
    replaces the old hard-filter assertion this test used to make (pre-Phase
    X, "Mocha" without a pool was excluded entirely -- that behavior was a
    deliberate, explicit product decision to change, per the amenity-
    checklist requirement that a partial match be spoken, not hidden)."""
    with_pool = Property(
        user_id=test_user.id, name="Nile", city="Siolim", exophone="+918011116666",
        base_price=4000, max_guests=3, amenities=["Private pool", "Wifi"],
        amenity_tags=["pool", "wifi"],
    )
    without_pool = Property(
        user_id=test_user.id, name="Mocha", city="Siolim", exophone="+918011117777",
        base_price=3800, max_guests=3, amenities=["Wifi"], amenity_tags=["wifi"],
    )
    db_session.add_all([with_pool, without_pool])
    await db_session.commit()

    args = RecommendPropertiesArgs(required_amenities=["swimming pool"])
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "Nile" in result_text
    assert "Mocha" in result_text
    # Ranked order: the match leads. Spoken order: lowest price first, so the cheaper Mocha is read first.
    assert [card.spoken_name for card in result.options] == ["Nile", "Mocha"]
    assert result_text.index("Mocha") < result_text.index("Nile")


async def test_recommend_properties_near_landmark_boosts_matching_property(test_user, db_session):
    near = Property(
        user_id=test_user.id, name="Terra", city="Siolim", exophone="+918011118888",
        base_price=4500, max_guests=3,
        landmarks=[{"name": "Thalassa", "distance_minutes": 5, "mode": "walk"}],
    )
    far = Property(
        user_id=test_user.id, name="Whyt", city="Siolim", exophone="+918011119999",
        base_price=3000, max_guests=3,
    )
    db_session.add_all([near, far])
    await db_session.commit()

    args = RecommendPropertiesArgs(near_landmark="Thalassa")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    # Both still appear (soft signal, not a hard filter); the matching property is RANKED ahead of the cheaper
    # one, and the cheaper one is SPOKEN first because the list is read lowest price first.
    assert [card.spoken_name for card in result.options] == ["Terra", "Whyt"]
    assert result_text.index("Whyt") < result_text.index("Terra")


async def test_recommend_properties_near_landmark_never_drops_all_results(test_user, db_session):
    # No property has structured landmark data yet -- must never zero out
    # results just because nothing matched a landmark query.
    only_property = Property(
        user_id=test_user.id, name="Pine", city="Siolim", exophone="+918011110000",
        base_price=4000, max_guests=3,
    )
    db_session.add(only_property)
    await db_session.commit()

    args = RecommendPropertiesArgs(near_landmark="Some Unknown Place")
    result = await tool_handlers.handle_recommend_properties(db_session, args, test_user.id)
    result_text = render_recommendation_text(result)
    assert "Pine" in result_text
