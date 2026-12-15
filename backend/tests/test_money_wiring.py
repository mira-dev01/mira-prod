"""The voice tools feed the money guard: what a tool returned is the only money the agent may speak."""

from datetime import date, timedelta

from sqlalchemy import select

from app.models.negotiation_rule import NegotiationRule
from app.models.notification import Notification
from app.prompts.system_prompt import KB_MISS_LINE
from app.voice.kb_grounding_guard import KnowledgeGroundingGuardProcessor
from app.voice.tools import build_voice_tools
from tests.test_voice_tools import _FakeFunctionCallParams

CHECK_IN = date.today() + timedelta(days=20)
CHECK_OUT = CHECK_IN + timedelta(days=2)


def _guard(mode="shadow"):
    return KnowledgeGroundingGuardProcessor(mode=mode, miss_line=KB_MISS_LINE)


def _tool(tools, name):
    return next(t for t in tools if t.__name__ == name)


async def _price(tools, test_property):
    params = _FakeFunctionCallParams()
    await _tool(tools, "get_pricing")(
        params, property_id=str(test_property.id), check_in=CHECK_IN.isoformat(), check_out=CHECK_OUT.isoformat(), num_guests=2
    )
    return params


async def test_get_pricing_makes_its_amounts_speakable_and_nothing_else(test_property, test_user, db_session):
    guard = _guard()
    tools = build_voice_tools(None, test_property.id, test_user.id, kb_grounding_guard=guard)
    await _price(tools, test_property)
    total = float(test_property.base_price) * 2

    assert guard.check_outgoing(f"The total is ₹{total:,.0f}.") == []
    wrong = guard.check_outgoing(f"The total is ₹{total + 1500:,.0f}.")
    assert [v.kind for v in wrong] == ["money"]


async def test_a_money_failure_blocks_a_whatsapp_even_in_shadow_mode(test_property, test_user, db_session):
    guard = _guard("shadow")
    tools = build_voice_tools(None, test_property.id, test_user.id, kb_grounding_guard=guard)
    await _price(tools, test_property)

    params = _FakeFunctionCallParams()
    await _tool(tools, "send_whatsapp")(params, message="Your total is ₹1,234 with a 10% discount.", phone="9876543210")

    assert params.envelope["status"] == "business_error"
    assert (await db_session.scalars(select(Notification))).all() == []


async def test_a_correct_whatsapp_amount_is_sent(test_property, test_user, db_session):
    guard = _guard("shadow")
    tools = build_voice_tools(None, test_property.id, test_user.id, kb_grounding_guard=guard)
    await _price(tools, test_property)
    total = float(test_property.base_price) * 2

    params = _FakeFunctionCallParams()
    await _tool(tools, "send_whatsapp")(params, message=f"Your total is ₹{total:,.0f}.", phone="9876543210")

    assert params.envelope["status"] == "ok"


async def test_negotiation_with_no_rule_declares_no_discount(test_property, test_user, db_session):
    guard = _guard()
    tools = build_voice_tools(None, test_property.id, test_user.id, kb_grounding_guard=guard)
    params = _FakeFunctionCallParams()
    await _tool(tools, "negotiate_rate")(
        params,
        property_id=str(test_property.id), check_in=CHECK_IN.isoformat(), check_out=CHECK_OUT.isoformat(), guest_offer=1000,
    )
    assert "connect you with the host" in params.result
    standard = float(test_property.base_price) * 2
    assert guard.check_outgoing(f"I only have ₹{standard:,.0f} on file.") == []
    assert [v.kind for v in guard.check_outgoing("I can do a discount for you.")] == ["money"]


async def test_negotiation_under_an_approved_rule_makes_its_discount_speakable(test_property, test_user, db_session):
    db_session.add(NegotiationRule(host_id=test_user.id, rule_type="discount_guest_requests", discount_percent=10, status="approved"))
    await db_session.commit()
    guard = _guard()
    tools = build_voice_tools(None, test_property.id, test_user.id, kb_grounding_guard=guard)
    params = _FakeFunctionCallParams()
    await _tool(tools, "negotiate_rate")(
        params, property_id=str(test_property.id), check_in=CHECK_IN.isoformat(), check_out=CHECK_OUT.isoformat(), guest_offer=1000
    )
    standard = float(test_property.base_price) * 2
    best = round(standard * 0.9, 2)
    assert f"₹{best:,.0f}" in params.result
    assert guard.check_outgoing("The best I can do is a discounted rate.") == []
    assert [v.kind for v in guard.check_outgoing("That is a 12% discount.")] == ["money"]  # a percentage no tool gave
