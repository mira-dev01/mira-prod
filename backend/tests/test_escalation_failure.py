"""When an escalation ticket cannot be raised: the guest hears so, the request still reaches a person
(sales team WhatsApp, then host WhatsApp, then host email), the developers are emailed, and the call is
recorded for the scorecard."""

import uuid

import pytest
from pipecat.frames.frames import LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame
from pipecat.tests.utils import run_test
from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.integrations import email_client, twilio_client
from app.models.call_quality_event import INTERNAL_TELEMETRY_RULES, CallQualityEvent
from app.models.ticket import Ticket
from app.schemas.tool import EscalateToHostArgs, RequestHostTransferArgs
from app.services import call_scorecard, escalation_failure, ticket_service, tool_handlers, whatsapp_templates
from app.voice.conversation_state import ConversationState
from app.voice.escalation_phrase_guard import (
    FAILED_REPLACEMENT_TEXT,
    SAFE_REPLACEMENT_TEXT,
    EscalationPhraseGuardProcessor,
)
from app.voice.tool_contract import ToolOutcome
from app.voice.tools import build_voice_tools

SALES, HOST_PHONE = "+911111111111", "+912222222222"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    async def _delivered(sid):
        return True

    monkeypatch.setattr(tool_handlers, "_send_escalation_email", _noop)
    monkeypatch.setattr(tool_handlers, "_send_escalation_whatsapp", _noop)
    monkeypatch.setattr(tool_handlers, "_whatsapp_was_delivered", _delivered)
    monkeypatch.setattr(escalation_failure, "_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(settings, "alert_emails", "dev-one@example.com,dev-two@example.com")


@pytest.fixture
def raised(monkeypatch):
    """Failures handed to the background chain, without running it."""
    seen = []
    monkeypatch.setattr(escalation_failure, "raise_failure", seen.append)
    return seen


@pytest.fixture
def outbox(monkeypatch):
    """Every WhatsApp and email the chain tries. `outbox.down` names recipients that always fail."""

    class Outbox:
        def __init__(self):
            self.whatsapp, self.email, self.templates, self.down = [], [], [], set()

    box = Outbox()

    async def _whatsapp(to_phone, body, timeout=15.0):
        box.whatsapp.append((to_phone, body))
        return None if to_phone in box.down else "SM1"

    async def _template(to_phone, content_sid, content_variables, timeout=15.0):
        box.templates.append((to_phone, content_variables))
        return {"status": "sent", "sid": await _whatsapp(to_phone, content_variables["4"])}

    async def _email(to, subject, body, html_body=None, timeout=15.0):
        box.email.append((to, subject, body))
        return {"status": "skipped", "reason": "down"} if to in box.down else {"status": "sent"}

    monkeypatch.setattr(twilio_client, "send_whatsapp_tracked", _whatsapp)
    monkeypatch.setattr(twilio_client, "send_whatsapp_template", _template)
    monkeypatch.setattr(whatsapp_templates, "ESCALATION_SID", "")
    monkeypatch.setattr(email_client, "send_email", _email)
    return box


def _break_tickets(monkeypatch, failures=99):
    real = ticket_service.open_ticket
    calls = []

    async def _open(db, **kwargs):
        calls.append(kwargs["kind"])
        return None if len(calls) <= failures else await real(db, **kwargs)

    monkeypatch.setattr(ticket_service, "open_ticket", _open)
    return calls


async def _escalate(db_session, user, call_session):
    args = EscalateToHostArgs(reason="Late check-in", urgency="high", guest_phone="+919999999999")
    return await tool_handlers.handle_escalate_to_host(db_session, args, call_session.id, user.id)


def _failure(user, call_session, **extra):
    values = dict(
        host_user_id=user.id,
        call_session_id=call_session.id,
        property_name="Lake Villa",
        reason="Late check-in",
        urgency="high",
        service="ticket",
        error="ticket was not saved",
        guest_phone="+919999999999",
        host_phone=HOST_PHONE,
        host_email="host@example.com",
        sales_phone=SALES,
    )
    return escalation_failure.Failure(**{**values, **extra})


async def _events(call_session_id):
    async with AsyncSessionLocal() as db:
        query = select(CallQualityEvent).where(
            CallQualityEvent.call_session_id == call_session_id, CallQualityEvent.rule == "escalation_failure"
        )
        return list((await db.scalars(query)).all())


async def test_a_ticket_that_saves_on_a_retry_is_an_ordinary_escalation(
    db_session, test_user, test_call_session, raised, monkeypatch
):
    calls = _break_tickets(monkeypatch, failures=2)

    result = await _escalate(db_session, test_user, test_call_session)

    assert len(calls) == 3 and raised == []
    assert "flagged this to the host" in result
    async with AsyncSessionLocal() as db:
        assert (await db.scalars(select(Ticket).where(Ticket.call_session_id == test_call_session.id))).one()


async def test_a_ticket_that_never_saves_is_reported_as_a_failure(
    db_session, test_user, test_call_session, raised, monkeypatch
):
    calls = _break_tickets(monkeypatch)

    result = await _escalate(db_session, test_user, test_call_session)

    assert len(calls) == 3
    assert isinstance(result, ToolOutcome) and result.status == "business_error"
    assert "trouble raising the ticket" in result.text and "flagged" not in result.text
    [failure] = raised
    assert failure.call_session_id == test_call_session.id and failure.service == "ticket"
    assert failure.host_email == test_user.email


async def test_the_sales_team_is_tried_first_and_the_developers_are_emailed(test_user, test_call_session, outbox):
    await escalation_failure.handle(_failure(test_user, test_call_session))

    assert [to for to, _ in outbox.whatsapp] == [SALES]
    assert [to for to, _, _ in outbox.email] == ["dev-one@example.com", "dev-two@example.com"]
    [event] = await _events(test_call_session.id)
    assert event.severity == "ERROR"
    assert event.metadata_json["failed_service"] == "ticket"
    assert event.metadata_json["reached_by"] == "sales_whatsapp"
    assert event.metadata_json["property"] == "Lake Villa" and event.metadata_json["occurred_at"]


async def test_the_host_is_tried_when_the_sales_team_cannot_be_reached(test_user, test_call_session, outbox):
    outbox.down = {SALES}

    await escalation_failure.handle(_failure(test_user, test_call_session))

    assert [to for to, _ in outbox.whatsapp] == [SALES, SALES, SALES, HOST_PHONE]
    [event] = await _events(test_call_session.id)
    assert event.metadata_json["reached_by"] == "host_whatsapp"
    assert event.metadata_json["attempts"] == [
        {"channel": "sales_whatsapp", "tries": 3, "delivered": False},
        {"channel": "host_whatsapp", "tries": 1, "delivered": True},
    ]


async def test_the_host_is_emailed_when_both_whatsapps_fail(test_user, test_call_session, outbox):
    outbox.down = {SALES, HOST_PHONE}

    await escalation_failure.handle(_failure(test_user, test_call_session))

    host_mail = next(m for m in outbox.email if m[0] == "host@example.com")
    assert "Lake Villa" in host_mail[1] and "dashboard" in host_mail[2]
    [event] = await _events(test_call_session.id)
    assert event.metadata_json["reached_by"] == "host_email"


async def test_nobody_reached_is_said_plainly_to_the_developers(test_user, test_call_session, outbox):
    outbox.down = {SALES, HOST_PHONE, "host@example.com"}

    await escalation_failure.handle(_failure(test_user, test_call_session))

    dev_mail = next(m for m in outbox.email if m[0] == "dev-one@example.com")
    assert "NOBODY" in dev_mail[1] and str(test_call_session.id) in dev_mail[2]
    assert "+919999999999" not in dev_mail[2]
    [event] = await _events(test_call_session.id)
    assert event.metadata_json["reached_by"] is None


async def test_a_call_with_no_saved_session_still_alerts(test_user, test_call_session, outbox):
    await escalation_failure.handle(_failure(test_user, test_call_session, call_session_id=None))

    assert outbox.whatsapp and len(outbox.email) == 2


async def test_the_failure_is_flagged_on_the_scorecard(test_user, test_call_session, outbox):
    await escalation_failure.handle(_failure(test_user, test_call_session))

    async with AsyncSessionLocal() as db:
        outcome = await call_scorecard.load_outcome(db, test_call_session.id)
    card = call_scorecard.build_scorecard(transcript=None, metrics_summary=None, outcome=outcome)

    assert card["flagged"] and card["flags"][0]["code"] == "escalation_failed"
    assert "ticket" in card["flags"][0]["detail"]
    assert "escalation_failure" in INTERNAL_TELEMETRY_RULES


class _Params:
    context = None

    def __init__(self):
        self.results = []

    async def result_callback(self, result, *, properties=None):
        self.results.append(result)


@pytest.mark.parametrize("break_how", ["ticket", "crash"])
async def test_the_tool_tells_the_guard_when_it_failed(
    test_user, test_call_session, raised, monkeypatch, break_how
):
    if break_how == "ticket":
        _break_tickets(monkeypatch)
    else:

        async def _boom(*args, **kwargs):
            raise RuntimeError("database is gone")

        monkeypatch.setattr(tool_handlers, "handle_escalate_to_host", _boom)
    state = ConversationState()
    tools = build_voice_tools(
        call_session_id=test_call_session.id, property_id=None, host_user_id=test_user.id, conversation_state=state
    )
    escalate = next(t for t in tools if t.__name__ == "escalate_to_host")
    params = _Params()

    await escalate(params, reason="Late check-in", urgency="high")

    assert state.escalation_failed
    assert params.results[0]["success"] is False
    assert "trouble raising the ticket" in params.results[0]["message"]
    assert len(raised) == 1


async def test_a_whatsapp_only_transfer_does_not_claim_success_when_the_ticket_failed(
    db_session, test_user, test_call_session, raised, monkeypatch
):
    _break_tickets(monkeypatch)
    test_user.notification_preferences = {
        "connect_request_handling": "whatsapp",
        "stay_request_handling": "whatsapp",
    }
    await db_session.commit()

    result = await tool_handlers.handle_request_host_transfer(
        db_session, RequestHostTransferArgs(reason=None), test_call_session.id, None, test_user.id
    )

    assert isinstance(result, ToolOutcome) and result.status == "business_error"


def _response(text):
    return [LLMFullResponseStartFrame(), LLMTextFrame(text), LLMFullResponseEndFrame()]


async def test_the_guard_speaks_the_failure_line_once():
    state = ConversationState()
    state.escalation_failed = True
    guard = EscalationPhraseGuardProcessor(state)

    down, _ = await run_test(guard, frames_to_send=_response("The host has it!") + _response("Anything else?"))

    spoken = [f.text for f in down if isinstance(f, LLMTextFrame)]
    assert spoken == [FAILED_REPLACEMENT_TEXT, "Anything else?"]
    assert FAILED_REPLACEMENT_TEXT != SAFE_REPLACEMENT_TEXT and not state.escalation_failed


async def test_the_sales_number_comes_from_the_hosts_dashboard_settings(
    db_session, test_user, test_call_session, raised, monkeypatch
):
    test_user.notification_preferences = {"sales_phone": SALES}
    await db_session.commit()
    _break_tickets(monkeypatch)

    await _escalate(db_session, test_user, test_call_session)

    assert raised[0].sales_phone == SALES


async def test_a_host_with_no_sales_number_goes_straight_to_the_host(test_user, test_call_session, outbox):
    await escalation_failure.handle(_failure(test_user, test_call_session, sales_phone=None))

    assert [to for to, _ in outbox.whatsapp] == [HOST_PHONE]


async def test_contacts_and_property_name_are_read_when_the_failure_has_none(
    db_session, test_user, test_property, test_call_session, outbox
):
    test_user.notification_preferences = {"sales_phone": SALES}
    await db_session.commit()
    failure = _failure(
        test_user,
        test_call_session,
        property_name=None,
        property_id=test_property.id,
        host_phone=None,
        host_email=None,
        sales_phone=None,
    )

    await escalation_failure.handle(failure)

    assert [to for to, _ in outbox.whatsapp] == [SALES]
    assert test_property.name in outbox.whatsapp[0][1]
    [event] = await _events(test_call_session.id)
    assert event.metadata_json["property"] == test_property.name


async def test_the_approved_whatsapp_template_is_used_when_there_is_one(
    test_user, test_call_session, outbox, monkeypatch
):
    monkeypatch.setattr(whatsapp_templates, "ESCALATION_SID", "HXtest")

    await escalation_failure.handle(_failure(test_user, test_call_session, call_summary="line one\nline two"))

    [(to, variables)] = outbox.templates
    assert to == SALES and variables["3"] == "Lake Villa" and variables["4"].startswith("TICKET NOT RAISED")
    assert all(value and "\n" not in value for value in variables.values())


async def test_the_same_failed_request_in_one_call_alerts_once(test_user, test_call_session, outbox, monkeypatch):
    started = []
    monkeypatch.setattr(escalation_failure.background, "spawn", started.append)

    escalation_failure.raise_failure(_failure(test_user, test_call_session))
    escalation_failure.raise_failure(_failure(test_user, test_call_session, reason="  late CHECK-IN "))
    escalation_failure.raise_failure(_failure(test_user, test_call_session, reason="Broken geyser"))
    for chain in started:
        await chain

    assert len(started) == 2 and len(await _events(test_call_session.id)) == 2
    assert [to for to, _ in outbox.whatsapp] == [SALES, SALES]


async def test_a_request_that_reached_nobody_is_tried_again(test_user, test_call_session, outbox, monkeypatch):
    started = []
    monkeypatch.setattr(escalation_failure.background, "spawn", started.append)
    outbox.down = {SALES, HOST_PHONE, "host@example.com"}

    escalation_failure.raise_failure(_failure(test_user, test_call_session))
    await started[0]
    escalation_failure.raise_failure(_failure(test_user, test_call_session))
    await started[1]

    assert len(started) == 2
