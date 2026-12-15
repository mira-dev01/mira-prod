"""Covers negotiate_rate's Host Memory wiring (memory-architecture-plan.md
section 4.4/4.6) -- approved discount_* NegotiationRule rows changing
negotiation behavior.

Money rule: there is NO default discount. With no approved rule that applies
to this guest/property, negotiate_rate refuses at the standard price
("I only have X on file ... connect you with the host"); it never invents a
percentage."""

from datetime import date, timedelta

from app.models.negotiation_rule import NegotiationRule
from app.services.pricing_engine import MAX_NEGOTIATION_DISCOUNT_PERCENT, negotiate_rate


def _next_weekday(start: date, weekday: int) -> date:
    delta = (weekday - start.weekday()) % 7
    return start + timedelta(days=delta)


def _assert_refused_at_standard_price(result):
    """The no-applicable-rule outcome: no discount, standard price only, host offered."""
    assert result.refused is True
    assert result.accepted is False
    assert result.counter_offer == result.asking_price
    assert result.floor_price == result.asking_price
    assert f"I only have ₹{result.asking_price:,.0f} on file" in result.message
    assert "connect you with the host" in result.message


async def test_no_host_id_has_no_discount(test_property, db_session):
    """host_id=None: no rules can exist, so no discount -- never a flat default."""
    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)

    result = await negotiate_rate(db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new")
    _assert_refused_at_standard_price(result)


async def test_host_with_no_approved_rules_gets_no_discount(test_property, test_user, db_session):
    """A host with zero approved NegotiationRule rows (every host that has not
    set up AI Training) offers no discount at all: the standard price, and an
    offer to connect the guest with the host."""
    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)

    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    _assert_refused_at_standard_price(result)


async def test_no_rules_and_no_number_named_returns_the_standard_price(test_property, test_user, db_session):
    """"What can you offer?" with no rule on file: the standard price, no discount."""
    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)

    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=None, guest_loyalty="new", host_id=test_user.id
    )
    _assert_refused_at_standard_price(result)


async def test_no_rules_guest_offering_the_standard_price_or_more_pays_the_standard_price(
    test_property, test_user, db_session
):
    """Nothing is ever charged above what is on file: a higher offer is accepted at the standard price."""
    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)
    standard = (
        await negotiate_rate(db_session, test_property, monday, wednesday, guest_offer=1, host_id=test_user.id)
    ).asking_price

    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=standard + 5000, host_id=test_user.id
    )
    assert result.accepted is True
    assert result.refused is False
    assert result.counter_offer == standard


async def test_rule_that_does_not_apply_gives_no_discount(test_property, test_user, db_session):
    """A repeat-guest rule exists, but this guest is new: it does not apply, and nothing replaces it."""
    db_session.add(
        NegotiationRule(
            host_id=test_user.id, rule_type="discount_repeat_guest", discount_percent=8, status="approved"
        )
    )
    await db_session.commit()

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)
    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    _assert_refused_at_standard_price(result)


async def test_rule_that_applies_gives_exactly_its_discount(test_property, test_user, db_session):
    """The same repeat-guest rule does apply to a returning guest: exactly 8%, never more."""
    db_session.add(
        NegotiationRule(
            host_id=test_user.id, rule_type="discount_repeat_guest", discount_percent=8, status="approved"
        )
    )
    await db_session.commit()

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)
    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="returning", host_id=test_user.id
    )
    assert result.refused is False or result.accepted is False  # an offer of 1 is still below the floor
    assert result.counter_offer == round(result.asking_price * (1 - 8 / 100), 2)

    no_number = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=None, guest_loyalty="returning", host_id=test_user.id
    )
    assert no_number.counter_offer == round(no_number.asking_price * (1 - 8 / 100), 2)


async def test_pending_validation_rule_is_not_used(test_property, test_user, db_session):
    """A rule that hasn't been approved yet must have zero effect on live
    negotiation -- this is the core safety guarantee of the whole Host
    Memory validation flow."""
    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="discount_guest_requests",
            discount_percent=50,  # deliberately extreme so a leak would be obvious
            status="pending_validation",
        )
    )
    await db_session.commit()

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)
    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    _assert_refused_at_standard_price(result)  # not the 50% pending rule, and no default either


async def test_approved_guest_requests_rule_sets_discount_ceiling(test_property, test_user, db_session):
    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="discount_guest_requests",
            discount_percent=5,
            status="approved",
        )
    )
    await db_session.commit()

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)
    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    expected_floor = round(result.asking_price * (1 - 5 / 100), 2)
    assert result.counter_offer == expected_floor


async def test_approved_repeat_guest_rule_applies_only_for_returning_loyalty(test_property, test_user, db_session):
    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="discount_repeat_guest",
            discount_percent=8,
            status="approved",
        )
    )
    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="discount_guest_requests",
            discount_percent=5,
            status="approved",
        )
    )
    await db_session.commit()

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)

    returning_result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="returning", host_id=test_user.id
    )
    expected_floor_returning = round(returning_result.asking_price * (1 - 8 / 100), 2)
    assert returning_result.counter_offer == expected_floor_returning

    new_guest_result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    expected_floor_new = round(new_guest_result.asking_price * (1 - 5 / 100), 2)
    assert new_guest_result.counter_offer == expected_floor_new


async def test_negotiation_allowed_false_refuses_without_erroring(test_property, test_user, db_session):
    test_user.negotiation_allowed = False
    await db_session.commit()

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)
    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    assert result.refused is True
    assert result.accepted is False
    assert result.counter_offer == result.asking_price  # no discount at all
    assert "best price" in result.message.lower()


async def test_max_discount_percent_override_caps_negotiation(test_property, test_user, db_session):
    test_user.max_discount_percent_override = 3
    db_session.add(
        NegotiationRule(
            host_id=test_user.id,
            rule_type="discount_guest_requests",
            discount_percent=20,  # would exceed the host's own override cap
            status="approved",
        )
    )
    await db_session.commit()

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)
    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    expected_floor = round(result.asking_price * (1 - 3 / 100), 2)  # capped at 3%, not 20%
    assert result.counter_offer == expected_floor


async def test_lookup_failure_never_errors_and_gives_no_discount(test_property, test_user, db_session, monkeypatch):
    """Simulates the host lookup itself failing (e.g. a transient error)
    inside _get_host_negotiation_policy's own try/except -- negotiate_rate
    must still complete, never raise, and never invent a discount."""

    async def _boom(*args, **kwargs):
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(db_session, "get", _boom)

    monday = _next_weekday(date.today(), 0)
    wednesday = monday + timedelta(days=2)

    result = await negotiate_rate(
        db_session, test_property, monday, wednesday, guest_offer=1, guest_loyalty="new", host_id=test_user.id
    )
    # Must complete successfully, not raise and not hang -- the guest is still live on the call.
    _assert_refused_at_standard_price(result)
