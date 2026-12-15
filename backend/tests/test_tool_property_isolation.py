"""Tenant isolation: a tool can only ever touch properties that belong to the host on the call.

Two hosts. Host A is on the call (test_user / test_property / test_call_session). Host B owns `other_property`.
Every tool that takes a property id is handed B's id on A's call and must refuse it, say only "I couldn't find that
property.", leave no trace of B's property on A's records, and leave an operator-only property_access_denied event.
(escalate_to_host is the one deliberate exception: the escalation still reaches the host -- see its test.)
"""

import uuid
from pathlib import Path
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.call_quality_event import (
    INTERNAL_TELEMETRY_RULES,
    PROPERTY_ACCESS_DENIED_RULE,
    CallQualityEvent,
)
from app.models.lead import Lead
from app.models.notification import Notification
from app.models.property import Property
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.tool import (
    CheckCalendarArgs,
    DispatchTechnicianArgs,
    EscalateToHostArgs,
    GetPricingArgs,
    NegotiateRateArgs,
    RequestHostTransferArgs,
    SearchFaqArgs,
    SendPhotosArgs,
    SendShortlistArgs,
    ToolBusinessError,
    UpdateLeadArgs,
)
from app.services import property_scope, tool_handlers
from app.services.property import kb_retrieval
from app.voice.conversation_state import ConversationState
from app.voice.tools import build_voice_tools

DENIED = property_scope.DENIED_PROPERTY_MESSAGE
FOREIGN_NAME = "Zephyr Hidden Retreat"


@pytest.fixture
async def other_host(db_session):
    host = User(
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        clerk_user_id=f"user_{uuid.uuid4().hex[:16]}",
        name="Other Host",
    )
    db_session.add(host)
    await db_session.commit()
    await db_session.refresh(host)
    return host


@pytest.fixture
async def other_property(db_session, other_host):
    prop = Property(
        user_id=other_host.id,
        name=FOREIGN_NAME,
        city="Manali",
        exophone=f"+9180{uuid.uuid4().int % 10**8:08d}",
        base_price=9000,
        max_guests=6,
        amenities=["WiFi"],
        photos=["https://example.com/p.jpg"],
    )
    db_session.add(prop)
    await db_session.commit()
    await db_session.refresh(prop)
    return prop


def _dates():
    today = date.today()
    return today + timedelta(days=10), today + timedelta(days=12)


async def _denial_events(call_session_id):
    async with AsyncSessionLocal() as db:
        rows = (
            await db.scalars(
                select(CallQualityEvent).where(
                    CallQualityEvent.call_session_id == call_session_id,
                    CallQualityEvent.rule == PROPERTY_ACCESS_DENIED_RULE,
                )
            )
        ).all()
        return [r.metadata_json for r in rows]


async def _count(model):
    async with AsyncSessionLocal() as db:
        return len((await db.scalars(select(model))).all())


async def _assert_denied(result, call_session_id, tool):
    assert isinstance(result, ToolBusinessError)
    assert str(result) == DENIED
    events = await _denial_events(call_session_id)
    assert [e["tool"] for e in events] == [tool]


def test_denial_events_are_operator_only():
    assert PROPERTY_ACCESS_DENIED_RULE in INTERNAL_TELEMETRY_RULES


# --- the lookup itself ---------------------------------------------------------------------------


async def test_get_property_returns_only_the_hosts_own_property(
    db_session, test_user, test_property, other_host, other_property
):
    assert await tool_handlers._get_property(db_session, str(test_property.id), test_user.id) is not None
    assert await tool_handlers._get_property(db_session, str(other_property.id), test_user.id) is None
    assert await tool_handlers._get_property(db_session, str(test_property.id), other_host.id) is None
    assert await tool_handlers._get_property(db_session, "not-a-uuid", test_user.id) is None


# --- one two-host test per tool ----------------------------------------------------------------


async def test_check_calendar_denies_another_hosts_property(db_session, test_user, test_call_session, other_property):
    check_in, check_out = _dates()
    args = CheckCalendarArgs(property_id=str(other_property.id), check_in=check_in, check_out=check_out)
    result = await tool_handlers.handle_check_calendar(db_session, args, test_user.id, test_call_session.id)
    await _assert_denied(result, test_call_session.id, "check_calendar")


async def test_get_pricing_denies_another_hosts_property(db_session, test_user, test_call_session, other_property):
    check_in, check_out = _dates()
    args = GetPricingArgs(property_id=str(other_property.id), check_in=check_in, check_out=check_out, num_guests=2)
    result = await tool_handlers.handle_get_pricing(db_session, args, test_user.id, test_call_session.id)
    await _assert_denied(result, test_call_session.id, "get_pricing")


async def test_negotiate_rate_denies_another_hosts_property(db_session, test_user, test_call_session, other_property):
    check_in, check_out = _dates()
    args = NegotiateRateArgs(
        property_id=str(other_property.id), check_in=check_in, check_out=check_out, guest_offer=5000, num_guests=2
    )
    result = await tool_handlers.handle_negotiate_rate(
        db_session, args, test_user.id, call_session_id=test_call_session.id
    )
    await _assert_denied(result, test_call_session.id, "negotiate_rate")


async def test_dispatch_technician_denies_another_hosts_property(
    db_session, test_user, test_call_session, other_property
):
    args = DispatchTechnicianArgs(property_id=str(other_property.id), issue_type="plumbing", urgency="high")
    result = await tool_handlers.handle_dispatch_technician(db_session, args, test_call_session.id, test_user.id)
    await _assert_denied(result, test_call_session.id, "dispatch_technician")
    assert await _count(Ticket) == 0 and await _count(Notification) == 0  # nothing was dispatched or flagged


async def test_send_photos_denies_another_hosts_property(db_session, test_user, test_call_session, other_property):
    args = SendPhotosArgs(property_id=str(other_property.id), guest_phone="9876543210")
    result = await tool_handlers.handle_send_photos(db_session, args, test_call_session.id, test_user.id)
    await _assert_denied(result, test_call_session.id, "send_photos")
    assert await _count(Ticket) == 0 and await _count(Notification) == 0  # no photo link was sent


async def test_send_property_list_denies_another_hosts_property(
    db_session, test_user, test_call_session, other_property
):
    args = SendShortlistArgs(property_ids=[str(other_property.id)], guest_phone="9876543210")
    result = await tool_handlers.handle_send_shortlist(db_session, args, test_call_session.id, test_user.id)
    await _assert_denied(result, test_call_session.id, "send_property_list")
    assert await _count(Ticket) == 0 and await _count(Notification) == 0


async def test_send_property_list_sends_only_the_hosts_own_when_mixed(
    db_session, test_user, test_property, test_call_session, other_property
):
    args = SendShortlistArgs(
        property_ids=[str(test_property.id), str(other_property.id)], guest_phone="9876543210"
    )
    result = await tool_handlers.handle_send_shortlist(db_session, args, test_call_session.id, test_user.id)
    assert not isinstance(result, ToolBusinessError)
    assert FOREIGN_NAME not in str(result)
    assert [e["tool"] for e in await _denial_events(test_call_session.id)] == ["send_property_list"]
    async with AsyncSessionLocal() as db:
        texts = [n.message for n in (await db.scalars(select(Notification))).all()]
        tickets = [t.detail for t in (await db.scalars(select(Ticket))).all()]
    assert not any(str(other_property.id) in t or FOREIGN_NAME in t for t in texts + tickets)


async def test_escalate_to_host_still_reaches_the_host_but_never_names_another_hosts_property(
    db_session, test_user, test_call_session, other_property
):
    args = EscalateToHostArgs(
        property_id=str(other_property.id), reason="Guest is locked out", urgency="high", guest_phone="9876543210"
    )
    result = await tool_handlers.handle_escalate_to_host(db_session, args, test_call_session.id, test_user.id)
    assert not isinstance(result, ToolBusinessError)  # the guest still gets through
    assert [e["tool"] for e in await _denial_events(test_call_session.id)] == ["escalate_to_host"]
    async with AsyncSessionLocal() as db:
        notes = (await db.scalars(select(Notification))).all()
        tickets = (await db.scalars(select(Ticket))).all()
        lead = await db.scalar(select(Lead).where(Lead.call_session_id == test_call_session.id))
    assert len(notes) == 1 and len(tickets) == 1  # the escalation exists...
    assert all(n.property_id is None for n in notes) and all(t.property_id is None for t in tickets)  # ...unattached
    assert FOREIGN_NAME not in notes[0].message and FOREIGN_NAME not in (tickets[0].detail or "")
    assert FOREIGN_NAME not in (lead.properties_discussed or [])


async def test_search_faq_denies_another_hosts_property(db_session, test_user, test_call_session, other_property):
    kb_retrieval.invalidate_fact_cache()
    args = SearchFaqArgs(query="is there wifi", property_id=str(other_property.id))
    result = await tool_handlers.handle_search_faq(db_session, args, test_user.id, None, test_call_session.id)
    await _assert_denied(result, test_call_session.id, "search_faq")


async def test_search_faq_never_falls_back_to_another_hosts_locked_property(
    db_session, test_user, test_call_session, other_property
):
    """A foreign id that somehow reached the call's locked property is dropped, not answered from."""
    kb_retrieval.invalidate_fact_cache()
    args = SearchFaqArgs(query="is there wifi")
    seen = []
    await tool_handlers.handle_search_faq(
        db_session,
        args,
        test_user.id,
        other_property.id,
        test_call_session.id,
        on_result=lambda property_, result: seen.append(property_),
    )
    assert seen == [None]  # answered portfolio-wide, never from B's property
    assert [e["tool"] for e in await _denial_events(test_call_session.id)] == ["search_faq"]


async def test_update_lead_never_writes_another_hosts_property_onto_the_lead(
    db_session, test_user, test_property, test_call_session, other_property
):
    args = UpdateLeadArgs(properties_discussed=[str(other_property.id), str(test_property.id)])
    await tool_handlers.handle_update_lead(db_session, args, test_user.id, test_call_session.id)
    async with AsyncSessionLocal() as db:
        lead = await db.scalar(select(Lead).where(Lead.call_session_id == test_call_session.id))
    assert lead.properties_discussed == [test_property.name]
    assert FOREIGN_NAME not in lead.properties_discussed and str(other_property.id) not in lead.properties_discussed
    assert [e["tool"] for e in await _denial_events(test_call_session.id)] == ["update_lead"]


async def test_send_payment_link_denies_another_hosts_property(
    db_session, test_user, test_call_session, other_property
):
    result = await tool_handlers.handle_send_payment_link(
        db_session,
        host_user_id=test_user.id,
        property_id=str(other_property.id),
        quote=None,
        guest_name="Asha Rao",
        phone="9876543210",
        call_session_id=test_call_session.id,
        payment_option="split",
        email="asha@example.com",
        purpose_of_stay="a trip",
        special_request=None,
    )
    await _assert_denied(result, test_call_session.id, "send_payment_link")


async def test_request_host_transfer_ignores_another_hosts_property_in_state(
    db_session, test_user, test_call_session, other_property, monkeypatch
):
    """request_host_transfer has no id argument, but it reads the call's locked property: a foreign one is dropped."""
    from app.services import notification_preferences_service

    chosen = []
    real = notification_preferences_service.host_transfer_phone

    def spy(host, property_):
        chosen.append(property_)
        return real(host, property_)

    monkeypatch.setattr(notification_preferences_service, "host_transfer_phone", spy)
    await tool_handlers.handle_request_host_transfer(
        db_session,
        RequestHostTransferArgs(reason="wants the host"),
        test_call_session.id,
        None,
        test_user.id,
        context_property_id=other_property.id,
    )
    assert chosen and all(property_ is None for property_ in chosen)
    assert [e["tool"] for e in await _denial_events(test_call_session.id)] == ["request_host_transfer"]


# --- through the voice tools: nothing foreign may become the call's property -------------------


class _Params:
    def __init__(self):
        self.envelope = None
        self.result = None

    async def result_callback(self, result, properties=None):
        self.envelope = result
        self.result = result.get("result", result.get("message")) if isinstance(result, dict) else result


def _tool(state, user_id, name, call_session_id):
    tools = build_voice_tools(
        call_session_id=call_session_id, property_id=None, host_user_id=user_id, conversation_state=state
    )
    return next(t for t in tools if t.__name__ == name)


async def test_a_foreign_property_id_is_never_locked_as_the_calls_property(
    test_user, test_call_session, other_property
):
    state = ConversationState()
    check_in, check_out = _dates()
    params = _Params()
    await _tool(state, test_user.id, "check_calendar", test_call_session.id)(
        params, property_id=str(other_property.id), check_in=check_in.isoformat(), check_out=check_out.isoformat()
    )
    assert DENIED in str(params.result)
    assert state.selected_property_id is None


async def test_the_hosts_own_property_still_works_and_locks(test_user, test_property, test_call_session):
    state = ConversationState()
    state.slots.update({"guest_name": "Asha", "phone": "+919999999999"})  # the collect gate's must-haves
    check_in, check_out = _dates()
    params = _Params()
    await _tool(state, test_user.id, "check_calendar", test_call_session.id)(
        params, property_id=str(test_property.id), check_in=check_in.isoformat(), check_out=check_out.isoformat()
    )
    assert params.envelope["status"] == "ok"
    assert state.selected_property_id == str(test_property.id)
    assert await _denial_events(test_call_session.id) == []


# --- the knowledge-base fact cache is host-scoped ------------------------------------------------


async def test_fact_cache_never_serves_one_hosts_facts_to_another(
    db_session, test_user, test_property, other_host, other_property
):
    kb_retrieval.invalidate_fact_cache()
    mine = await kb_retrieval.load_property_facts(db_session, test_property, test_user.id)
    assert mine  # loaded and cached for host A
    # Host B asking for host A's property gets nothing, even though A's facts are sitting in the cache.
    assert await kb_retrieval.load_property_facts(db_session, test_property, other_host.id) == []
    assert await kb_retrieval.load_property_facts(db_session, other_property, test_user.id) == []
    # ...and the refusal did not disturb the owner's entry.
    assert await kb_retrieval.load_property_facts(db_session, test_property, test_user.id) == mine
    kb_retrieval.invalidate_fact_cache()


# --- the same, end to end through every voice tool wrapper (what the model actually calls) ----------------


def _voice_tool(state, user_id, name, call_session_id, **build):
    tools = build_voice_tools(
        call_session_id=call_session_id, property_id=None, host_user_id=user_id, conversation_state=state, **build
    )
    return next(t for t in tools if t.__name__ == name)


def _ready_state():
    state = ConversationState()
    state.slots.update({"guest_name": "Asha", "phone": "+919999999999"})  # the collect gate's must-haves
    return state


async def _call(name, user_id, call_session_id, state=None, build=None, **kwargs):
    state = state or _ready_state()
    params = _Params()
    await _voice_tool(state, user_id, name, call_session_id, **(build or {}))(params, **kwargs)
    return params, state


async def test_every_voice_tool_denies_a_foreign_property_id(test_user, test_call_session, other_property):
    check_in, check_out = (d.isoformat() for d in _dates())
    foreign = str(other_property.id)
    cases = {
        "check_calendar": dict(property_id=foreign, check_in=check_in, check_out=check_out),
        "get_pricing": dict(property_id=foreign, check_in=check_in, check_out=check_out, num_guests=2),
        "negotiate_rate": dict(
            property_id=foreign, check_in=check_in, check_out=check_out, guest_offer=5000, num_guests=2
        ),
        "dispatch_technician": dict(property_id=foreign, issue_type="plumbing", urgency="high"),
        "send_photos": dict(property_id=foreign, guest_phone="9876543210"),
        "send_property_list": dict(property_ids=[foreign], guest_phone="9876543210"),
        "search_faq": dict(query="is there wifi", faq_property_id=foreign),
    }
    for tool, kwargs in cases.items():
        params, state = await _call(tool, test_user.id, test_call_session.id, **kwargs)
        assert DENIED in str(params.result), f"{tool}: {params.result!r}"
        assert state.selected_property_id is None, f"{tool} locked a foreign property"
    events = await _denial_events(test_call_session.id)
    assert sorted(e["tool"] for e in events) == sorted(
        ["check_calendar", "get_pricing", "negotiate_rate", "dispatch_technician", "send_photos",
         "send_property_list", "search_faq"]
    )
    assert all(e["requested_property_id"] == foreign for e in events)
    assert await _count(Ticket) == 0 and await _count(Notification) == 0  # nothing was sent, opened or flagged


async def test_send_payment_link_voice_tool_denies_a_foreign_property_id(test_user, test_call_session, other_property):
    params, _ = await _call(
        "send_payment_link",
        test_user.id,
        test_call_session.id,
        build={"payments_enabled": True},
        property_id=str(other_property.id),
        guest_name="Asha Rao",
        phone="9876543210",
        email="asha@example.com",
        purpose_of_stay="a trip",
        payment_option="full",
    )
    assert DENIED in str(params.result)
    assert [e["tool"] for e in await _denial_events(test_call_session.id)] == ["send_payment_link"]


async def test_escalate_and_update_lead_voice_tools_never_carry_a_foreign_property(
    test_user, test_call_session, other_property
):
    foreign = str(other_property.id)
    params, _ = await _call(
        "escalate_to_host", test_user.id, test_call_session.id, reason="locked out", urgency="high", property_id=foreign
    )
    assert params.envelope["status"] == "ok"  # the guest still reaches the host
    await _call("update_lead", test_user.id, test_call_session.id, properties_discussed=[foreign])
    async with AsyncSessionLocal() as db:
        lead = await db.scalar(select(Lead).where(Lead.call_session_id == test_call_session.id))
        notes = (await db.scalars(select(Notification))).all()
    assert FOREIGN_NAME not in (lead.properties_discussed or []) and foreign not in (lead.properties_discussed or [])
    assert all(n.property_id != other_property.id for n in notes)
    assert sorted(e["tool"] for e in await _denial_events(test_call_session.id)) == ["escalate_to_host", "update_lead"]


async def test_request_host_transfer_voice_tool_drops_a_foreign_locked_property(
    test_user, test_call_session, other_property
):
    state = _ready_state()
    state.selected_property_id = str(other_property.id)  # as if it had been locked some other way
    await _call("request_host_transfer", test_user.id, test_call_session.id, state=state, reason="wants the host")
    assert [e["tool"] for e in await _denial_events(test_call_session.id)] == ["request_host_transfer"]


async def test_the_hosts_own_property_works_through_every_voice_tool(test_user, test_property, test_call_session):
    check_in, check_out = (d.isoformat() for d in _dates())
    own = str(test_property.id)
    for tool, kwargs in {
        "check_calendar": dict(property_id=own, check_in=check_in, check_out=check_out),
        "get_pricing": dict(property_id=own, check_in=check_in, check_out=check_out, num_guests=2),
        "dispatch_technician": dict(property_id=own, issue_type="plumbing", urgency="high"),
        "search_faq": dict(query="is wifi free", faq_property_id=own),
    }.items():
        params, _ = await _call(tool, test_user.id, test_call_session.id, **kwargs)
        assert DENIED not in str(params.result), f"{tool} refused the host's own property: {params.result!r}"
        assert params.envelope["status"] in ("ok",), f"{tool}: {params.envelope!r}"
    assert await _denial_events(test_call_session.id) == []


# --- the guard is built and wired the way the pipeline does it ------------------------------------------


async def test_the_pipeline_builds_the_scope_guard_from_the_real_database(
    test_user, test_property, other_host, other_property
):
    from app.voice import pipeline

    property_scope.invalidate_name_cache()
    guard = await pipeline._build_property_scope_guard(
        host_user_id=test_user.id, call_session_id=uuid.uuid4(), context_holder={}
    )
    assert guard is not None
    assert str(test_property.id) in guard._own_ids and str(other_property.id) not in guard._own_ids
    assert "zephyr hidden retreat" in guard._foreign_names and "test villa" not in guard._foreign_names
    cleaned, findings = guard.inspect("You could also try Zephyr Hidden Retreat in Manali.")
    assert [kind for kind, _ in findings] == ["foreign_property_name"]
    own_cleaned, own_findings = guard.inspect("Test Villa sleeps four.")
    assert own_findings == [] and own_cleaned == "Test Villa sleeps four."
    property_scope.invalidate_name_cache()


def test_the_scope_guard_sits_in_the_pipeline_between_the_kb_guard_and_the_recommendation_guard():
    src = (Path(__file__).resolve().parents[1] / "app" / "voice" / "pipeline.py").read_text()
    order = [
        src.index("*([kb_grounding_guard] if kb_grounding_guard is not None else [])"),
        src.index("*([property_scope_guard] if property_scope_guard is not None else [])"),
        src.index("                property_recommendation_guard,\n                escalation_guard"),
    ]
    assert order == sorted(order)
