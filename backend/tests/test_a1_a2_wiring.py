"""A1: the call context is resolved at call start and never drops a call. A2: each lead reaches the right number."""

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.database import AsyncSessionLocal
from app.models.call_session import CallSession
from app.models.lead import Lead
from app.models.user import User
from app.prompts.system_prompt import SALES_HANDOFF_PHRASE
from app.schemas.tool import EscalateToHostArgs, RequestHostTransferArgs
from app.services import call_context, escalation_failure, tool_handlers
from app.voice import handoff_signal, pipeline
from app.voice.conversation_state import ConversationState
from app.voice.tools import build_voice_tools

OWNER, SALES = "+919800000001", "+919800000002"


@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def whatsapp(to_phone, **message):
        sent.append((to_phone, message))
        return True

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(tool_handlers, "_send_escalation_whatsapp", whatsapp)
    monkeypatch.setattr(tool_handlers, "_send_escalation_email", _noop)
    monkeypatch.setattr(escalation_failure, "_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(settings, "twilio_enabled", True)
    return sent


async def _numbers(user_id, sales=SALES):
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        user.phone = OWNER
        user.notification_preferences = {"sales_phone": sales} if sales else {}
        await db.commit()


async def _lead(user_id, session_id, temperature):
    async with AsyncSessionLocal() as db:
        # A lead that began on an earlier call, as a returning guest's does: linked only through the session.
        lead = Lead(user_id=user_id, lead_temperature=temperature, phone="9000000001")
        db.add(lead)
        await db.flush()
        (await db.get(CallSession, session_id)).lead_id = lead.id
        await db.commit()


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0.02)


async def _escalate(user_id, session_id, reason="Question about pets"):
    async with AsyncSessionLocal() as db:
        await tool_handlers.handle_escalate_to_host(
            db, EscalateToHostArgs(reason=reason, urgency="medium"), session_id, user_id
        )
    await _settle()


@pytest.mark.parametrize(
    "temperature,reason,expected",
    [
        ("hot", "Question about pets", [OWNER, SALES]),
        ("warm", "Question about pets", [SALES]),
        (None, "Question about pets", [SALES]),
        ("cold", "There is a gas leak", [OWNER, SALES]),
    ],
)
async def test_an_escalation_alerts_by_lead_temperature(
    alerts, test_user, test_call_session, temperature, reason, expected
):
    user_id, session_id = test_user.id, test_call_session.id
    await _numbers(user_id)
    if temperature:
        await _lead(user_id, session_id, temperature)
    await _escalate(user_id, session_id, reason)
    assert sorted(to for to, _ in alerts) == sorted(expected)


async def test_with_no_sales_number_the_owner_is_alerted_as_before(alerts, test_user, test_call_session):
    user_id, session_id = test_user.id, test_call_session.id
    await _numbers(user_id, sales=None)
    await _escalate(user_id, session_id)
    assert [to for to, _ in alerts] == [OWNER]


@pytest.mark.parametrize(
    "temperature,reason,dialled,alerted",
    [
        ("hot", "wants to talk", OWNER, [SALES]),
        ("warm", "wants to talk", SALES, []),
        ("cold", "Emergency: gas leak", OWNER, [SALES]),
    ],
)
async def test_a_live_transfer_dials_one_number_and_alerts_the_other(
    alerts, test_user, test_call_session, temperature, reason, dialled, alerted
):
    user_id, session_id = test_user.id, test_call_session.id
    await _numbers(user_id)
    await _lead(user_id, session_id, temperature)
    async with AsyncSessionLocal() as db:
        session = await db.get(CallSession, session_id)
        session.status = "in_progress"
        await db.commit()
    handoff_signal.register_call(session_id)
    async with AsyncSessionLocal() as db:
        reply = await tool_handlers.handle_request_host_transfer(
            db, RequestHostTransferArgs(reason=reason), session_id, None, user_id
        )
    await _settle()
    to_sales = dialled == SALES
    assert ("our team" in reply) is to_sales and handoff_signal.is_sales_handoff(session_id) is to_sales
    worker = SimpleNamespace(queue_frame=AsyncMock())
    await pipeline._wait_and_trigger_handoff(worker, session_id, "Passing you to the host.")
    spoken = worker.queue_frame.await_args_list[0].args[0].text
    assert spoken == (SALES_HANDOFF_PHRASE if to_sales else "Passing you to the host.")
    handoff_signal.unregister_call(session_id)
    async with AsyncSessionLocal() as db:
        session = await db.get(CallSession, session_id)
    assert session.handoff_destination_phone == dialled
    assert [to for to, _ in alerts] == alerted


async def test_an_unconfirmed_booking_is_sent_to_sales_once_as_low_intent(alerts, test_user, test_call_session):
    user_id, session_id = test_user.id, test_call_session.id
    await _numbers(user_id)
    state = ConversationState()
    state.turn_index = 1
    day = date.today() + timedelta(days=30)
    state.quoted_price = {"property_name": "Pebble Studio", "check_in": day.isoformat(), "num_guests": 2}
    tools = build_voice_tools(
        call_session_id=session_id, property_id=None, host_user_id=user_id, conversation_state=state
    )
    escalate = next(t for t in tools if t.__name__ == "escalate_to_host")

    class Params:
        class context:
            @staticmethod
            def get_messages():
                return [{"role": "user", "content": "Please book it"}]

        async def result_callback(self, result, *, properties=None):
            pass

    for turn in (1, 2):
        state.turn_index = turn
        await escalate(Params(), reason="Guest wants to book", urgency="high", is_booking_request=True)
    await _settle()

    [(to, message)] = alerts
    assert to == SALES and message["urgency"] == "low" and "Low guest intent" in message["reason"]


async def test_the_call_context_is_resolved_for_a_call(test_user):
    context = await call_context.resolve_for_call(test_user.id, None, "+919876543210")
    assert (context.call_type, context.profile) == ("new_inquiry", "sales")


async def test_a_failing_lookup_is_a_sales_call_not_a_dropped_one(monkeypatch, test_user):
    async def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(call_context, "_open_inquiry", broken)
    async with AsyncSessionLocal() as db:
        host = await db.get(User, test_user.id)
        context = await call_context.resolve_call_context(db, host, None, "+919876543210")
    assert context.profile == "sales"


async def test_a_lookup_that_hangs_does_not_hold_up_the_greeting(monkeypatch, test_user):
    async def slow(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(call_context, "_open_inquiry", slow)
    monkeypatch.setattr(call_context, "_RESOLVE_TIMEOUT_SECONDS", 0.05)
    context = await call_context.resolve_for_call(test_user.id, None, "+919876543210")
    assert context.call_type == "new_inquiry"


async def test_the_call_type_is_logged(test_user, test_call_session, caplog):
    with caplog.at_level("INFO", logger="app.services.call_context"):
        await call_context.resolve_for_call(test_user.id, None, "+919876543210", test_call_session.id)
    assert f"call_context call_session_id={test_call_session.id} call_type=new_inquiry profile=sales" in caplog.messages
