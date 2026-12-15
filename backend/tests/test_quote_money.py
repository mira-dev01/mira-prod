"""Sums are worked out in code: advance and balance come from the stay total and the host's advance percent."""

from app.services import quote_money


def test_advance_is_rounded_up_to_a_whole_rupee_and_balance_is_the_rest():
    advance, balance = quote_money.advance_and_balance(10001, 30)
    assert advance == 3001  # 3000.3 rounded up
    assert balance == 7000
    assert advance + balance == 10001


def test_no_percent_on_file_means_no_advance_and_no_balance():
    assert quote_money.advance_and_balance(10000, None) == (None, None)
    assert quote_money.advance_and_balance(10000, 0) == (None, None)


def test_a_hundred_percent_advance_leaves_no_balance():
    assert quote_money.advance_and_balance(8000, 100) == (8000, 0)


def test_non_positive_total_has_no_advance():
    assert quote_money.advance_and_balance(0, 30) == (None, None)


def test_advance_sentence_states_both_figures_only_when_defined():
    assert quote_money.advance_sentence(3000, 7000) == "The advance is ₹3,000 and the balance is ₹7,000."
    assert quote_money.advance_sentence(None, None) == ""


# --- wired into the tools -----------------------------------------------------

from datetime import date, timedelta  # noqa: E402

from app.schemas.tool import GetPricingArgs, NegotiateRateArgs  # noqa: E402
from app.services import tool_handlers  # noqa: E402


def _args(test_property):
    today = date.today()
    return GetPricingArgs(
        property_id=str(test_property.id),
        check_in=today + timedelta(days=1),
        check_out=today + timedelta(days=3),
        num_guests=2,
    )


async def test_get_pricing_returns_advance_and_balance_when_the_host_has_a_percent(test_property, test_user, db_session):
    test_user.advance_payment_percent = 30
    await db_session.commit()
    seen = {}
    result = await tool_handlers.handle_get_pricing(
        db_session, _args(test_property), test_user.id, on_priced=lambda p, b: seen.update(b=b)
    )
    total = seen["b"].total
    advance, balance = quote_money.advance_and_balance(total, 30)
    assert (seen["b"].advance, seen["b"].balance) == (advance, balance)
    assert f"{seen['b'].nights} night" in result
    assert f"₹{total:,.0f} total" in result
    assert quote_money.advance_sentence(advance, balance) in result


async def test_get_pricing_says_nothing_about_an_advance_when_the_host_defines_none(test_property, test_user, db_session):
    seen = {}
    result = await tool_handlers.handle_get_pricing(
        db_session, _args(test_property), test_user.id, on_priced=lambda p, b: seen.update(b=b)
    )
    assert seen["b"].advance is None and seen["b"].balance is None
    assert "advance" not in result.lower()


async def test_negotiated_price_carries_its_own_advance_and_balance(test_property, test_user, db_session):
    test_user.advance_payment_percent = 25
    await db_session.commit()
    today = date.today()
    seen = {}
    args = NegotiateRateArgs(
        property_id=str(test_property.id),
        check_in=today + timedelta(days=1),
        check_out=today + timedelta(days=3),
        guest_offer=1,
    )
    message = await tool_handlers.handle_negotiate_rate(
        db_session, args, test_user.id, on_priced=lambda p, r: seen.update(r=r)
    )
    r = seen["r"]
    assert (r.advance, r.balance) == quote_money.advance_and_balance(r.counter_offer, 25)
    assert quote_money.advance_sentence(r.advance, r.balance) in message


async def test_a_host_can_set_their_advance_percent(client, auth_headers):
    saved = await client.patch("/api/v1/auth/me", json={"advance_payment_percent": 30}, headers=auth_headers)
    assert saved.status_code == 200 and saved.json()["advance_payment_percent"] == 30
    assert (await client.get("/api/v1/auth/me", headers=auth_headers)).json()["advance_payment_percent"] == 30


async def test_an_advance_percent_must_be_between_zero_and_a_hundred(client, auth_headers):
    for bad in (0, -5, 101):
        resp = await client.patch("/api/v1/auth/me", json={"advance_payment_percent": bad}, headers=auth_headers)
        assert resp.status_code == 422
