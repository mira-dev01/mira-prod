"""The spoken-reply guard: the agent pitches only the host's own properties; another host's name is never spoken
and is noted for the operator."""

import asyncio
import re
import uuid

import pytest
from pipecat.frames.frames import LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame
from pipecat.tests.utils import run_test
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.call_quality_event import INTERNAL_TELEMETRY_RULES, PROPERTY_SCOPE_LEAK_RULE, CallQualityEvent
from app.models.property import Property
from app.models.user import User
from app.services import property_scope
from app.voice.property_scope_guard import SCOPE_FALLBACK_LINE, PropertyScopeGuardProcessor

FOREIGN = frozenset({"zephyr hidden retreat", "maple ridge cottage"})
OWN_ID = str(uuid.uuid4())


def _response(*chunks: str) -> list:
    return [LLMFullResponseStartFrame(), *[LLMTextFrame(c) for c in chunks], LLMFullResponseEndFrame()]


def _guard(mode="enforce", guest_text="", sink=None):
    return PropertyScopeGuardProcessor(
        mode=mode,
        foreign_names=FOREIGN,
        own_property_ids=frozenset({OWN_ID}),
        guest_text_provider=lambda: guest_text,
        leak_sink=sink,
    )


async def _spoken(guard, *chunks):
    down, _ = await run_test(guard, frames_to_send=_response(*chunks))
    return "".join(f.text for f in down if isinstance(f, LLMTextFrame))


async def test_a_sentence_naming_another_hosts_property_is_not_spoken():
    spoken = await _spoken(
        _guard(), "Our Cabana is lovely. ", "You could also try Zephyr Hidden Retreat in Manali. ", "Shall I check dates?"
    )
    assert "Zephyr" not in spoken and "Manali" not in spoken
    assert "Cabana is lovely" in spoken and "Shall I check dates?" in spoken  # the rest of the reply is untouched
    assert spoken.count(SCOPE_FALLBACK_LINE) == 1


async def test_the_fallback_is_said_once_per_reply_even_if_several_sentences_trip():
    spoken = await _spoken(_guard(), "Try Zephyr Hidden Retreat. ", "Or Maple Ridge Cottage. ", "Either is great.")
    assert spoken.count(SCOPE_FALLBACK_LINE) == 1
    assert "Maple" not in spoken and "Zephyr" not in spoken and "Either is great." in spoken


async def test_a_name_split_across_streamed_chunks_is_still_caught():
    spoken = await _spoken(_guard(), "You could try Zephyr ", "Hidden Ret", "reat in Manali. ", "Anything else?")
    assert "Zephyr" not in spoken and "Anything else?" in spoken


async def test_a_name_the_guest_said_first_may_be_echoed_back():
    spoken = await _spoken(
        _guard(guest_text="I stayed at Zephyr Hidden Retreat last year"), "Welcome back to Zephyr Hidden Retreat talk. "
    )
    assert "Zephyr Hidden Retreat" in spoken and SCOPE_FALLBACK_LINE not in spoken


async def test_ordinary_replies_pass_through_untouched():
    text = "Cabana 1BHK is available for those dates. It sleeps four. Shall I send the price?"
    assert (await _spoken(_guard(), text)).strip() == text


async def test_a_raw_property_id_is_never_spoken():
    spoken = await _spoken(_guard(), f"The Cabana (property_id: {OWN_ID}) is open. ", f"Also {uuid.uuid4()} works. ")
    assert OWN_ID not in spoken and "property_id" not in spoken
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", spoken)  # no UUID-shaped run survives
    assert "Cabana" in spoken


async def test_shadow_mode_records_but_speaks_everything():
    seen = []

    async def sink(kind, matched, sentence):
        seen.append((kind, matched))

    spoken = await _spoken(_guard(mode="shadow", sink=sink), "Try Zephyr Hidden Retreat. ", "Fine.")
    await asyncio.sleep(0)
    assert "Zephyr Hidden Retreat" in spoken and SCOPE_FALLBACK_LINE not in spoken
    assert seen == [("foreign_property_name", "zephyr hidden retreat")]  # still noted for the operator


async def test_off_mode_is_a_passthrough():
    spoken = await _spoken(_guard(mode="off"), "Try Zephyr Hidden Retreat. ")
    assert "Zephyr Hidden Retreat" in spoken


def test_inspect_reports_each_distinct_leak_with_its_kind():
    guard = _guard()
    _, findings = guard.inspect(f"Zephyr Hidden Retreat {uuid.uuid4()} and Maple Ridge Cottage")
    kinds = sorted(kind for kind, _ in findings)
    assert kinds == ["foreign_property_id", "foreign_property_name", "foreign_property_name"]


async def test_each_leak_is_reported_to_the_sink_once():
    seen = []

    async def sink(kind, matched, sentence):
        seen.append((kind, matched))

    guard = _guard(sink=sink)
    await run_test(guard, frames_to_send=_response("Try Zephyr Hidden Retreat. ", "Zephyr Hidden Retreat is nice. "))
    await asyncio.sleep(0)  # let the detached sink task run
    assert seen == [("foreign_property_name", "zephyr hidden retreat")]


# --- the name index ------------------------------------------------------------------------------


def test_generic_and_short_names_are_never_used_for_matching():
    assert not property_scope.is_distinctive_name("villa")
    assert not property_scope.is_distinctive_name("the villa")
    assert not property_scope.is_distinctive_name("goa")
    assert property_scope.is_distinctive_name("zephyr hidden retreat")


def test_find_property_names_matches_whole_words_only():
    names = frozenset({"pine mist"})
    assert property_scope.find_property_names("we love Pine & Mist!", names) == ["pine mist"]
    assert property_scope.find_property_names("a pinewood mistral", names) == []


async def test_names_exclude_the_hosts_own_and_names_both_hosts_share(db_session, test_user, test_property):
    property_scope.invalidate_name_cache()
    other = User(email=f"o-{uuid.uuid4().hex[:6]}@example.com", clerk_user_id=f"user_{uuid.uuid4().hex[:12]}", name="O")
    db_session.add(other)
    await db_session.commit()
    for name in ("Zephyr Hidden Retreat", "Shared Sunrise Cottage"):
        db_session.add(
            Property(user_id=other.id, name=name, city="Manali", exophone=f"+9180{uuid.uuid4().int % 10**8:08d}", base_price=1)
        )
    db_session.add(
        Property(
            user_id=test_user.id, name="Shared Sunrise Cottage", city="Goa",
            exophone=f"+9180{uuid.uuid4().int % 10**8:08d}", base_price=1,
        )
    )
    await db_session.commit()
    property_scope.invalidate_name_cache()

    for_a = await property_scope.foreign_property_names(test_user.id)
    assert "zephyr hidden retreat" in for_a
    assert "shared sunrise cottage" not in for_a  # A has a property with that name too
    assert "test villa" not in for_a  # and never one's own
    for_b = await property_scope.foreign_property_names(other.id)
    assert "zephyr hidden retreat" not in for_b
    property_scope.invalidate_name_cache()


async def test_a_leak_is_persisted_as_an_operator_only_event(db_session, test_user, test_call_session):
    await property_scope.record_property_leak(
        test_call_session.id, test_user.id, "foreign_property_name", "zephyr hidden retreat", "Try Zephyr Hidden Retreat."
    )
    async with AsyncSessionLocal() as db:
        rows = (
            await db.scalars(select(CallQualityEvent).where(CallQualityEvent.call_session_id == test_call_session.id))
        ).all()
    assert [r.rule for r in rows] == [PROPERTY_SCOPE_LEAK_RULE]
    assert rows[0].metadata_json["matched"] == "zephyr hidden retreat"
    assert PROPERTY_SCOPE_LEAK_RULE in INTERNAL_TELEMETRY_RULES
