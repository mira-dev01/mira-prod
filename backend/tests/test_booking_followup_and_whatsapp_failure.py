"""Every booking request leaves the sales team a ticket, the guest hears the read-back, and a WhatsApp that will
not send is retried, ticketed and counted."""

import uuid
from datetime import date, timedelta

import pytest
from pipecat.frames.frames import (
    FunctionCallFromLLM,
    FunctionCallsStartedFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.tests.utils import run_test
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.integrations import twilio_client
from app.models.call_quality_event import INTERNAL_TELEMETRY_RULES, WHATSAPP_FAILURE_RULE, CallQualityEvent
from app.models.ticket import Ticket
from app.services import call_scorecard, escalation_failure, tool_handlers
from app.voice.conversation_state import ConversationState
from app.voice.escalation_phrase_guard import SAFE_REPLACEMENT_TEXT, EscalationPhraseGuardProcessor
from app.voice.tools import build_voice_tools

CHECK_IN = date.today() + timedelta(days=30)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(tool_handlers, "_send_escalation_email", _noop)
    monkeypatch.setattr(tool_handlers, "_send_escalation_whatsapp", _noop)
    monkeypatch.setattr(escalation_failure, "_RETRY_DELAYS", (0, 0))


class _Params:
    def __init__(self, *guest):
        self.messages = [{"role": "user", "content": g} for g in guest]
        self.results = []
        self.context = self

    def get_messages(self):
        return self.messages

    async def result_callback(self, result, *, properties=None):
        self.results.append(result)


def _booking_state(turn: int = 1) -> ConversationState:
    state = ConversationState()
    state.turn_index = turn
    state.quoted_price = {
        "property_name": "Pebble Studio", "check_in": CHECK_IN.isoformat(),
        "check_out": (CHECK_IN + timedelta(days=2)).isoformat(), "num_guests": 2, "total": 8400,
    }  # fmt: skip
    return state


def _escalate(user, session, state):
    tools = build_voice_tools(
        call_session_id=session.id, property_id=None, host_user_id=user.id, conversation_state=state
    )
    return next(t for t in tools if t.__name__ == "escalate_to_host")


async def _book(tool, *guest):
    params = _Params(*guest)
    await tool(params, reason="Guest wants to book", urgency="high", is_booking_request=True)
    return params


async def _tickets(db_session, session):
    async with AsyncSessionLocal() as db:  # a fresh session: the tool writes through its own
        return (await db.scalars(select(Ticket).where(Ticket.call_session_id == session.id))).all()


@pytest.mark.parametrize("answer", [None, "no", "maybe later", "yes but make it three nights"])
async def test_an_unconfirmed_booking_still_leaves_a_low_intent_ticket(
    db_session, test_user, test_call_session, answer
):
    state = _booking_state()
    tool = _escalate(test_user, test_call_session, state)
    await _book(tool, "Please book it")
    if answer:  # otherwise the guest hangs up without answering
        state.turn_index = 2
        await _book(tool, answer)

    [ticket] = await _tickets(db_session, test_call_session)
    assert ticket.urgency == "low" and "not yet confirmed" in ticket.summary
    assert state.booking_pending and not state.booking_sent and not state.escalated


async def test_a_booking_with_no_price_yet_is_ticketed_too(db_session, test_user, test_call_session):
    await _book(_escalate(test_user, test_call_session, ConversationState()), "Book it")
    [ticket] = await _tickets(db_session, test_call_session)
    assert ticket.urgency == "low"


async def test_a_clear_yes_raises_the_same_ticket_to_the_models_urgency(db_session, test_user, test_call_session):
    state = _booking_state()
    tool = _escalate(test_user, test_call_session, state)
    await _book(tool, "Please book it")
    state.turn_index = 2
    await _book(tool, "yes")

    [ticket] = await _tickets(db_session, test_call_session)
    assert ticket.urgency == "high" and "Confirmed by the guest" in ticket.summary
    assert state.booking_sent and not state.booking_pending


async def _speak(state, *frames, claim=None):
    raised = []

    async def raise_ticket(text):
        raised.append(text)

    guard = EscalationPhraseGuardProcessor(state, on_unbacked_claim=raise_ticket)
    down, _ = await run_test(guard, frames_to_send=list(frames))
    return "".join(f.text for f in down if isinstance(f, LLMTextFrame)), raised


def _reply(text):
    return [LLMFullResponseStartFrame(), LLMTextFrame(text), LLMFullResponseEndFrame()]


def _booking_call():
    call = FunctionCallFromLLM(
        function_name="escalate_to_host", tool_call_id="tc", arguments={"is_booking_request": True}, context=None
    )
    return FunctionCallsStartedFrame(function_calls=[call])


async def test_the_guest_hears_the_read_back():
    line = "Just to confirm: Pebble Studio, 2 guests. Is that correct?"
    spoken, _ = await _speak(ConversationState(), _booking_call(), *_reply(line))
    assert spoken == line


async def test_a_confirmed_booking_gets_the_noted_line():
    state = ConversationState()
    state.booking_sent = True
    spoken, _ = await _speak(state, *_reply("Done."))
    assert spoken == SAFE_REPLACEMENT_TEXT and not state.booking_sent


async def test_no_backstop_ticket_while_a_booking_awaits_its_yes():
    state = ConversationState()
    state.booking_pending = True
    _, raised = await _speak(state, *_reply("I'll let the host know once you confirm."))
    assert raised == []


async def test_a_refused_whatsapp_is_retried_then_ticketed_high_and_recorded(
    monkeypatch, db_session, test_user, test_call_session
):
    tries = []

    async def refused(*args, **kwargs):
        tries.append(1)
        return False

    monkeypatch.setattr(twilio_client, "send_whatsapp_best_effort", refused)
    await tool_handlers._send_whatsapp_or_open_ticket(
        "+919999999999", "hi", kind="photos", summary="Send photos", user_id=test_user.id,
        call_session_id=test_call_session.id,
    )  # fmt: skip

    assert len(tries) == 3
    [ticket] = await _tickets(db_session, test_call_session)
    assert ticket.urgency == "high"
    events = (await db_session.scalars(select(CallQualityEvent.rule))).all()
    assert events == [WHATSAPP_FAILURE_RULE] and WHATSAPP_FAILURE_RULE in INTERNAL_TELEMETRY_RULES
    outcome = await call_scorecard.load_outcome(db_session, test_call_session.id)
    card = call_scorecard.build_scorecard(transcript="", metrics_summary={}, outcome=outcome)
    assert [f["code"] for f in card["flags"]] == ["whatsapp_failed"]


async def test_a_send_that_works_on_the_second_try_raises_nothing(
    monkeypatch, db_session, test_user, test_call_session
):
    results = iter([False, True])

    async def flaky(*args, **kwargs):
        return next(results)

    monkeypatch.setattr(twilio_client, "send_whatsapp_best_effort", flaky)
    await tool_handlers._send_whatsapp_or_open_ticket(
        "+919999999999", "hi", kind="photos", summary="Send photos", user_id=test_user.id,
        call_session_id=test_call_session.id,
    )  # fmt: skip
    assert await _tickets(db_session, test_call_session) == []


async def test_a_host_alert_that_will_not_send_is_ticketed(
    monkeypatch, db_session, test_user, test_call_session
):
    async def refused(*args, **kwargs):
        return False

    monkeypatch.setattr(tool_handlers, "_send_escalation_whatsapp", refused)
    await tool_handlers._alert_host_by_whatsapp(
        "+919999999999", test_user.id, None, test_call_session.id, urgency="medium", property_name="Pebble Studio",
        reason="AC broken", call_summary=None, guest_phone=None, dashboard_url="x",
    )  # fmt: skip
    [ticket] = await _tickets(db_session, test_call_session)
    assert ticket.kind == "whatsapp" and ticket.urgency == "high"
    assert uuid.UUID(str(ticket.user_id)) == test_user.id


async def test_the_backstop_returns_once_the_guest_has_moved_on():
    state = ConversationState()
    state.booking_pending, state.booking_pending_turn, state.turn_index = True, 1, 4
    _, raised = await _speak(state, *_reply("I've let the host know about the AC."))
    assert len(raised) == 1


async def test_an_unconfirmed_booking_that_cannot_be_saved_still_reaches_someone(
    monkeypatch, test_user, test_call_session
):
    failures = []

    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(tool_handlers, "_open_ticket_with_retries", broken)
    monkeypatch.setattr(escalation_failure, "raise_failure", failures.append)
    state = _booking_state()

    params = await _book(_escalate(test_user, test_call_session, state), "Please book it")

    assert len(params.results) == 1 and len(failures) == 1 and not state.escalation_failed
