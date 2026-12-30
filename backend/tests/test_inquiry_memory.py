"""A8: a returning caller's open inquiry, last quote and earlier calls reach Mira, for that host only."""

from datetime import date, timedelta

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.call_session import CallSession
from app.models.guest_profile import GuestProfile
from app.models.lead import Lead
from app.services import guest_facts, guest_memory_service, inquiry_memory
from app.utils.dates import today_ist
from app.voice.conversation_state import ConversationState

QUOTE = {"property_name": "Pebble Studio", "check_in": "2030-03-03", "check_out": "2030-03-05",
         "num_guests": 2, "total": 8400.0, "nights": 2}


async def _guest(host_id, **fields):
    async with AsyncSessionLocal() as db:
        guest = GuestProfile(phone="9000000077", host_id=host_id, call_count=1, **fields)
        db.add(guest)
        await db.commit()
        return guest.id


async def _lead(host_id, guest_id, days_ahead=30, **fields):
    start = date.today() + timedelta(days=days_ahead)
    async with AsyncSessionLocal() as db:
        db.add(Lead(user_id=host_id, guest_profile_id=guest_id, check_in=start,
                    check_out=start + timedelta(days=2), num_guests=4, preferred_location="Assagao", **fields))
        await db.commit()
    return start


async def test_the_open_inquiry_is_put_in_front_of_mira_and_fills_the_known_slots(test_user):
    guest_id = await _guest(test_user.id)
    start = await _lead(test_user.id, guest_id)

    memory = await inquiry_memory.load(test_user.id, guest_id)
    block, state = memory.prompt_block(), ConversationState()
    memory.fill_slots(state)

    assert start.isoformat() in block and "4" in block and "Assagao" in block and "do not ask" in block.lower()
    assert state.slots["check_in"] == start.isoformat() and state.slots["num_guests"] == 4


async def test_dates_that_have_passed_are_not_carried_over(test_user):
    guest_id = await _guest(test_user.id)
    start = await _lead(test_user.id, guest_id, days_ahead=-10)
    memory = await inquiry_memory.load(test_user.id, guest_id)
    assert start.isoformat() not in memory.prompt_block() and "check_in" not in memory.slots


async def test_another_host_sees_nothing(test_user):
    guest_id = await _guest(test_user.id, conversation_summaries=[{"summary": "Wanted a pool"}])
    await _lead(test_user.id, guest_id)
    import uuid

    memory = await inquiry_memory.load(uuid.uuid4(), guest_id)
    assert memory.prompt_block() == "" and not memory.slots


async def test_earlier_calls_are_recalled_short_and_without_sensitive_ones(test_user):
    old = [{"summary": f"call{i} " + "word " * 60} for i in range(6)]
    summaries = [*old, {"summary": "Mentioned a divorce"}, {"summary": "Asked about parking"},
                 {"summary": "Latest one"}]
    guest_id = await _guest(test_user.id, conversation_summaries=summaries)

    block = (await inquiry_memory.load(test_user.id, guest_id)).prompt_block()

    assert "Asked about parking" in block and "divorce" not in block and "Latest one" not in block
    assert "call0 " not in block and len(block.split()) < 320


async def test_the_quote_is_saved_after_a_call_and_recalled_on_the_next(test_user, test_call_session):
    guest_id = await _guest(test_user.id)
    await _lead(test_user.id, guest_id, call_session_id=test_call_session.id)
    async with AsyncSessionLocal() as db:
        await guest_memory_service.update_guest_memory_from_call(
            db, test_call_session.id, guest_id, None, None, quote=QUOTE
        )
    async with AsyncSessionLocal() as db:
        facts = (await db.get(GuestProfile, guest_id)).facts

    block = (await inquiry_memory.load(test_user.id, guest_id)).prompt_block()

    assert "Pebble Studio" in block and "8400" in block and "get_pricing" in block
    assert "last_quote" not in [kind for kind, _ in guest_facts.recallable_facts(facts, today_ist())]


def test_a_later_call_keeps_the_quote_and_script():
    today = today_ist()
    kept = guest_facts.merge_facts({**guest_facts.script_fact("नमस्ते जी", today), **guest_facts.quote_fact(QUOTE, today)},
                                   {}, today)
    assert kept["whatsapp_script"]["text"] == "devanagari" and "8400" in kept["last_quote"]["text"]
    assert guest_facts.script_fact("haan bhej do", today)["whatsapp_script"]["text"] == "roman"
    assert guest_facts.script_fact("👍", today) == {}
    assert guest_facts.recallable_facts(kept, today) == []


async def test_a_returning_guests_call_is_remembered_though_the_lead_began_earlier(test_user, test_call_session):
    guest_id = await _guest(test_user.id)
    await _lead(test_user.id, guest_id, conversation_summary="Asked about the pool")
    async with AsyncSessionLocal() as db:
        lead = await db.scalar(select(Lead).where(Lead.guest_profile_id == guest_id))
        (await db.get(CallSession, test_call_session.id)).lead_id = lead.id
        await db.commit()

    for _ in range(2):  # the same summary must not be stored twice
        async with AsyncSessionLocal() as db:
            await guest_memory_service.update_guest_memory_from_call(
                db, test_call_session.id, guest_id, None, None, quote=QUOTE
            )

    async with AsyncSessionLocal() as db:
        guest = await db.get(GuestProfile, guest_id)
    assert "8400" in guest.facts["last_quote"]["text"]
    assert [entry["summary"] for entry in guest.conversation_summaries] == ["Asked about the pool"]


def test_a_long_property_name_never_cuts_the_price_or_dates():
    quote = {**QUOTE, "property_name": "The Very Long Named Heritage Courtyard Villa " * 4, "is_estimate": True}
    text = guest_facts.quote_fact(quote, today_ist())["last_quote"]["text"]
    kept = guest_facts.stored_quote(guest_facts.quote_fact(quote, today_ist()), today_ist())
    for wanted in ("8400", "estimate", "2030-03-03", "2030-03-05", today_ist().isoformat()):
        assert wanted in kept, (wanted, text)


def test_a_courtyard_is_not_a_court_case():
    assert not guest_facts.is_sensitive("Liked the Tamarind Courtyard Home")
    assert guest_facts.is_sensitive("Has a court hearing that week")
