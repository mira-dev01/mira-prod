"""The escalation ticket must say what the guest asked, even when the model sends no summary, and one call
raising the same need twice must leave the host one ticket."""

import asyncio
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.integrations import twilio_client
from app.models.lead import Lead
from app.models.property import Property
from app.models.ticket import Ticket
from app.models.user import User
from app.services import ticket_service, tool_handlers
from app.voice import escalation_summary
from app.voice.conversation_state import ConversationState
from app.voice.tools import build_voice_tools

FAMILY_QUESTION = "Can six guests fit in the Family Suite?"
CHECK_IN = date.today() + timedelta(days=30)
CHECK_OUT = CHECK_IN + timedelta(days=2)


@pytest.fixture(autouse=True)
def _no_outbound_messages(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(tool_handlers, "_send_escalation_email", _noop)
    monkeypatch.setattr(tool_handlers, "_send_escalation_whatsapp", _noop)
    monkeypatch.setattr(twilio_client, "send_whatsapp_best_effort", _noop)


class _Context:
    def __init__(self, messages):
        self._messages = messages

    def get_messages(self):
        return self._messages


class _Params:
    def __init__(self, messages=()):
        self.context = _Context(list(messages))
        self.results = []

    async def result_callback(self, result, *, properties=None):
        self.results.append(result)


def _guest(text):
    return {"role": "user", "content": text}


def _mira(text):
    return {"role": "assistant", "content": text}


async def _family_suite(db_session, host):
    room = Property(
        user_id=host.id,
        name="Two-Bedroom Family Suite with Private Balcony",
        spoken_name="Family Suite",
        city="Mussoorie",
        max_guests=6,
        base_price=9000,
    )
    db_session.add(room)
    await db_session.commit()
    await db_session.refresh(room)
    return room


async def _stranger_room(db_session):
    stranger = User(email=f"s-{uuid.uuid4().hex[:6]}@example.com", clerk_user_id=f"user_{uuid.uuid4().hex[:12]}")
    db_session.add(stranger)
    await db_session.commit()
    room = Property(user_id=stranger.id, name="Somebody Else's Loft", city="Goa", max_guests=2, base_price=1000)
    db_session.add(room)
    await db_session.commit()
    await db_session.refresh(room)
    return room


def _escalate(test_user, call_session, state):
    tools = build_voice_tools(
        call_session_id=call_session.id, property_id=None, host_user_id=test_user.id, conversation_state=state
    )
    return next(t for t in tools if t.__name__ == "escalate_to_host")


def _six_guest_state():
    state = ConversationState()
    state.set_slot("num_guests", 6)
    state.set_slot("check_in", CHECK_IN.isoformat())
    state.set_slot("check_out", CHECK_OUT)
    return state


async def _tickets(call_session_id):
    async with AsyncSessionLocal() as db:
        return list((await db.scalars(select(Ticket).where(Ticket.call_session_id == call_session_id))).all())


async def test_a_null_summary_is_built_from_the_call_state(db_session, test_user, test_call_session):
    room = await _family_suite(db_session, test_user)
    state = _six_guest_state()
    state.lock_property(str(room.id))
    params = _Params([_guest(FAMILY_QUESTION), _mira("Let me check that with the host."), _guest("Okay")])

    await _escalate(test_user, test_call_session, state)(params, reason="Room capacity question", urgency="medium")

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.property_id == room.id
    assert "Guests: 6" in ticket.detail
    assert f"Dates: {CHECK_IN:%d %b %Y} to {CHECK_OUT:%d %b %Y}" in ticket.detail
    assert "Room type: Family Suite" in ticket.detail
    assert f'Guest asked: "{FAMILY_QUESTION}"' in ticket.detail
    assert '"Okay"' not in ticket.detail


async def test_a_room_named_by_the_guest_wins_over_an_earlier_one(db_session, test_user, test_property, test_call_session):
    room = await _family_suite(db_session, test_user)
    state = ConversationState()
    state.lock_property(str(test_property.id))  # priced earlier; the guest has since moved on
    params = _Params([_guest(FAMILY_QUESTION)])

    await _escalate(test_user, test_call_session, state)(params, reason="Capacity", urgency="medium")

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.property_id == room.id


async def test_a_foreign_property_id_is_rejected(db_session, test_user, test_call_session):
    foreign = await _stranger_room(db_session)
    params = _Params([_guest("Is there parking?")])

    await _escalate(test_user, test_call_session, ConversationState())(
        params, reason="Parking", urgency="low", property_id=str(foreign.id)
    )

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.property_id is None
    assert "Somebody Else" not in ticket.detail


async def test_a_foreign_property_held_in_state_is_never_filled_in(db_session, test_user, test_call_session):
    foreign = await _stranger_room(db_session)
    state = ConversationState()
    state.lock_property(str(foreign.id))

    await _escalate(test_user, test_call_session, state)(
        _Params([_guest("Is there parking?")]), reason="Parking", urgency="low"
    )

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.property_id is None
    assert "Somebody Else" not in ticket.detail


async def test_a_second_escalation_is_merged_into_the_first_ticket(db_session, test_user, test_call_session):
    room = await _family_suite(db_session, test_user)
    escalate = _escalate(test_user, test_call_session, _six_guest_state())

    await escalate(_Params([_guest("Is there parking?")]), reason="Parking", urgency="low")
    await escalate(
        _Params([_guest("Is there parking?"), _guest(FAMILY_QUESTION)]), reason="Room capacity", urgency="high"
    )

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.summary == "Parking; Room capacity"
    assert ticket.urgency == "high"
    assert ticket.property_id == room.id
    assert FAMILY_QUESTION in ticket.detail
    assert "Escalation for your account: Parking" in ticket.detail  # the first one is not lost


async def test_two_escalations_fired_together_make_one_ticket(db_session, test_user, test_call_session):
    escalate = _escalate(test_user, test_call_session, ConversationState())

    first, second = _Params(), _Params()

    await asyncio.gather(
        escalate(first, reason="Parking", urgency="low"),
        escalate(second, reason="Late dinner", urgency="low"),
    )

    for params in (first, second):
        assert "flagged this to the host" in str(params.results[0])
    [ticket] = await _tickets(test_call_session.id)
    assert "Parking" in ticket.summary and "Late dinner" in ticket.summary


async def test_money_and_promises_the_guest_never_heard_are_left_out(db_session, test_user, test_call_session):
    params = _Params([_guest("Can you do any better?"), _mira("The host will get back to you.")])

    await _escalate(test_user, test_call_session, ConversationState())(
        params,
        reason="Guest wants a better rate",
        urgency="low",
        call_summary="Six guests travelling. Offered 10% discount. Total is Rs 18,000. Late checkout confirmed.",
    )

    [ticket] = await _tickets(test_call_session.id)
    assert "Six guests travelling." in ticket.detail
    for invented in ("10%", "18,000", "confirmed"):
        assert invented not in ticket.detail


async def test_money_mira_did_say_stays(db_session, test_user, test_call_session):
    params = _Params([_mira("The total is 18,000 rupees for two nights."), _guest("Let me think.")])

    await _escalate(test_user, test_call_session, ConversationState())(
        params, reason="Follow up", urgency="low", call_summary="Quoted total Rs 18,000."
    )

    [ticket] = await _tickets(test_call_session.id)
    assert "Quoted total Rs 18,000." in ticket.detail


async def test_a_built_summary_does_not_overwrite_the_leads_own_summary(db_session, test_user, test_call_session):
    db_session.add(
        Lead(user_id=test_user.id, call_session_id=test_call_session.id, conversation_summary="Family of six, two nights.")
    )
    await db_session.commit()

    await _escalate(test_user, test_call_session, _six_guest_state())(
        _Params([_guest(FAMILY_QUESTION)]), reason="Capacity", urgency="low"
    )

    async with AsyncSessionLocal() as db:
        lead = await db.scalar(select(Lead).where(Lead.call_session_id == test_call_session.id))
    assert lead.conversation_summary == "Family of six, two nights."


async def test_a_room_discussed_only_through_the_faq_is_filled_in(db_session, test_user, test_call_session):
    room = await _family_suite(db_session, test_user)
    state = ConversationState()
    tools = build_voice_tools(
        call_session_id=test_call_session.id, property_id=None, host_user_id=test_user.id, conversation_state=state
    )
    by_name = {t.__name__: t for t in tools}

    await by_name["search_faq"](_Params(), query="how many bedrooms", faq_property_id=str(room.id))
    await by_name["escalate_to_host"](_Params([_guest("Can my parents stay too?")]), reason="Capacity", urgency="low")

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.property_id == room.id


@pytest.mark.parametrize(
    "text",
    [
        "Guest is asking about a refund for last week.",
        "Guest asked whether parking is free.",
        "Guest says they already booked online.",
        "Guest wants a discount.",
        "No discount was offered.",
        "Guest wants room capacity confirmed",
        "Capacity for six guests needs to be confirmed",
        "Guest asked if six guests can be given the Family Suite",
        "Guest wants the room held until they call back",
        "Guest has already booked and needs help",
        "Breakfast included query",
    ],
)
def test_what_the_guest_raised_is_kept(text):
    assert escalation_summary.drop_unheard(text, [], []) == text


def test_the_guests_own_budget_is_kept():
    text = "Guest's budget is 8000 a night."
    assert escalation_summary.drop_unheard(text, [], ["My budget is 8000 a night."]) == text


@pytest.mark.parametrize(
    "text",
    [
        "Parking is free.",
        "Offered a discount as guest asked.",
        "Guest wants late checkout, confirmed by us.",
        "Guest was promised an extra bed.",
        "Agreed rate is 5000 rupees.",
        "Told guest the room is held for them.",
        "We will keep the room for them.",
        "Guest wants a discount and I said yes.",
        "Guest asked for late checkout and it was approved.",
        "Guest wants late checkout - confirmed.",
        "Guest asked for the upgrade we offered.",
        "Guest has been promised a cot.",
    ],
)
def test_what_nobody_told_the_guest_is_dropped(text):
    assert escalation_summary.drop_unheard(text, ["Let me check with the host."], ["Can I get 5000 rupees?"]) == ""


async def test_a_merged_escalation_does_not_raise_the_double_booking_again(db_session, test_user, test_call_session):
    """_double_occupancy_answer asks "did I raise this already?" -- merging must not hide the answer."""
    reason = "Double occupancy at The Loft: decide whether the room bookings stay."
    for text in ("Parking", reason):
        await ticket_service.open_ticket(
            db_session,
            kind="escalation",
            summary=text,
            detail=f"Escalation for The Loft: {text}",
            user_id=test_user.id,
            call_session_id=test_call_session.id,
            merge=True,
        )

    assert await ticket_service.already_raised(db_session, test_call_session.id, reason)


async def test_a_transfer_request_cannot_write_an_unheard_discount_on_the_ticket(db_session, test_user, test_call_session):
    tools = build_voice_tools(
        call_session_id=test_call_session.id, property_id=None, host_user_id=test_user.id,
        conversation_state=ConversationState(),
    )
    transfer = next(t for t in tools if t.__name__ == "request_host_transfer")

    await transfer(_Params([_guest("Connect me to the owner please")]), reason="Offered 10% discount.")

    [ticket] = await _tickets(test_call_session.id)
    assert "10%" not in ticket.detail and "10%" not in ticket.summary


async def test_a_gas_leak_is_tagged_emergency_whatever_urgency_the_model_chose(db_session, test_user, test_call_session):
    state = ConversationState()
    tool = _escalate(test_user, test_call_session, state)
    params = _Params([_guest("There is a strong smell of gas and my friend feels faint")])

    await tool(params, reason="guest reports a problem", urgency="medium")

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.urgency == "emergency" and state.escalation_emergency


async def test_a_claim_with_no_escalation_gets_a_real_ticket(db_session, test_user, test_call_session):
    state = ConversationState()

    await tool_handlers.raise_claimed_ticket(
        "I've let the host know.", test_call_session.id, test_user.id, None, None, state
    )

    [ticket] = await _tickets(test_call_session.id)
    assert ticket.kind == "escalation" and ticket.urgency == "medium" and state.escalated
