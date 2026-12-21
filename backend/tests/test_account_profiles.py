"""Account profiles: every existing host stays on "str_host" and gets exactly what they always got; only a "hotel"
host gets the hotel section, room-type wording, rates "excluding tax", hotel-wide policies without a room type, a
hotel-wide caretaker, and no spoken max-guests. Real Postgres; embeddings are stubbed so nothing touches the network."""

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models.policy import Policy
from app.models.property import Property
from app.models.technician import Technician
from app.models.user import User
from app.prompts.system_prompt import build_lead_system_prompt, build_system_prompt
from app.schemas.tool import GetPricingArgs, NegotiateRateArgs, SearchFaqArgs
from app.schemas.user import UserOut, UserUpdate
from app.services import account_profiles, embedding_service, technician_service, tool_handlers
from app.services.property import kb_retrieval
from app.services.property.chunking import build_fact_chunks, sync_property_facts


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(embedding_service, "backfill_property_chunk_embeddings", _noop)
    monkeypatch.setattr(embedding_service, "get_embedding", _noop)
    kb_retrieval.invalidate_fact_cache()
    yield
    kb_retrieval.invalidate_fact_cache()


async def _host(db, profile=None, name="The Leo Hotels") -> User:
    user = User(
        email=f"h-{uuid.uuid4().hex[:8]}@example.com",
        clerk_user_id=f"user_{uuid.uuid4().hex[:16]}",
        name=name,
        business_name=name,
    )
    if profile is not None:
        user.account_profile = profile
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _room(db, host, name="Deluxe Suite", price=3500) -> Property:
    prop = Property(user_id=host.id, name=name, city="Mussoorie", base_price=price, max_guests=4)
    db.add(prop)
    await db.commit()
    await db.refresh(prop)
    return prop


# --- the default --------------------------------------------------------------------------------------------------


async def test_existing_hosts_default_to_str_host(db_session):
    host = await _host(db_session)
    assert host.account_profile == "str_host"
    assert account_profiles.profile_for(host).id == "str_host"
    assert not account_profiles.is_hotel(host)


def test_the_column_default_backfills_old_rows():
    column = User.__table__.c.account_profile
    assert column.server_default.arg == "str_host"
    assert column.nullable is False


def test_an_unknown_or_missing_profile_is_str_host():
    assert account_profiles.profile_for(None).id == "str_host"
    assert account_profiles.profile_for(User(email="x@example.com", account_profile="spaceship")).id == "str_host"


def test_a_host_cannot_switch_their_own_profile():
    assert "account_profile" not in UserUpdate.model_fields
    assert "account_profile" in UserOut.model_fields


# --- the prompt ---------------------------------------------------------------------------------------------------


async def test_hotel_section_only_for_hotel_hosts(db_session):
    plain = await _host(db_session, name="Asha Stays")
    hotel = await _host(db_session, "hotel")
    plain_room = await _room(db_session, plain)
    hotel_room = await _room(db_session, hotel)

    assert "HOTEL:" not in build_system_prompt(plain_room, None, plain)
    assert "HOTEL:" not in build_lead_system_prompt(plain, [plain_room])
    assert "HOTEL: you answer for one hotel, The Leo Hotels" in build_system_prompt(hotel_room, None, hotel)
    assert "HOTEL: you answer for one hotel, The Leo Hotels" in build_lead_system_prompt(hotel, [hotel_room])


async def test_a_str_host_prompt_is_unchanged(db_session):
    plain = await _host(db_session, name="Asha Stays")
    room = await _room(db_session, plain)
    lead = build_lead_system_prompt(plain, [room])
    assert "Property portfolio:" in lead and "sleeps 4" in lead and "Room types:" not in lead
    support = build_system_prompt(room, None, plain)
    assert "- max guests: 4" in support and "excluding tax" not in support


async def test_hotel_lead_prompt_lists_room_types_without_places_or_occupancy(db_session):
    hotel = await _host(db_session, "hotel")
    room = await _room(db_session, hotel)
    lead = build_lead_system_prompt(hotel, [room])
    assert "Room types:" in lead and "Property portfolio:" not in lead
    assert "₹3,500/night excluding tax" in lead
    assert "sleeps" not in lead.split("Room types:")[1].split("HOTEL:")[0]


async def test_hotel_guest_support_prompt_hides_max_guests_and_says_excluding_tax(db_session):
    hotel = await _host(db_session, "hotel")
    room = await _room(db_session, hotel)
    support = build_system_prompt(room, None, hotel)
    assert "- max guests:" not in support
    assert "base nightly rate: ₹3,500 excluding tax" in support


def test_the_hotel_section_stays_small():
    section = account_profiles.prompt_section(User(email="x@example.com", account_profile="hotel", name="Leo"))
    assert len(section) / 4 < 400


# --- facts and tools ----------------------------------------------------------------------------------------------


def test_max_guests_fact_can_be_left_out():
    prop = Property(name="Deluxe", base_price=1, max_guests=4)
    assert any("maximum of 4 guests" in d.text for d in build_fact_chunks(prop, [], []))
    assert not any("maximum of" in d.text for d in build_fact_chunks(prop, [], [], speak_max_guests=False))


async def test_synced_facts_leave_out_max_guests_for_a_hotel_only(db_session):
    plain = await _host(db_session, name="Asha Stays")
    hotel = await _host(db_session, "hotel")
    for host in (plain, hotel):
        room = await _room(db_session, host)
        await sync_property_facts(db_session, room)
        facts = [f.text for f in await kb_retrieval.load_property_facts(db_session, room, host.id)]
        assert any("maximum of 4 guests" in t for t in facts) is (host is plain)


async def test_pricing_says_excluding_tax_for_a_hotel_only(db_session):
    check_in = date.today() + timedelta(days=20)
    args = lambda room: GetPricingArgs(  # noqa: E731
        property_id=str(room.id), check_in=check_in, check_out=check_in + timedelta(days=1), num_guests=2
    )
    plain = await _host(db_session, name="Asha Stays")
    hotel = await _host(db_session, "hotel")
    plain_room = await _room(db_session, plain)
    hotel_room = await _room(db_session, hotel)

    plain_text = await tool_handlers.handle_get_pricing(db_session, args(plain_room), plain.id)
    hotel_text = await tool_handlers.handle_get_pricing(db_session, args(hotel_room), hotel.id)
    assert "excluding tax" not in plain_text
    assert "₹3,500 per night, ₹3,500 total for 1 night(s), excluding tax" in hotel_text


async def test_negotiated_price_says_excluding_tax_for_a_hotel_only(db_session):
    # No approved rule on either host, so both hear "only ₹X on file"; only the hotel's reply carries the tax note.
    check_in = date.today() + timedelta(days=20)
    args = lambda room: NegotiateRateArgs(  # noqa: E731
        property_id=str(room.id), check_in=check_in, check_out=check_in + timedelta(days=2), num_guests=2
    )
    plain = await _host(db_session, name="Asha Stays")
    hotel = await _host(db_session, "hotel")
    plain_room = await _room(db_session, plain)
    hotel_room = await _room(db_session, hotel)

    plain_text = await tool_handlers.handle_negotiate_rate(db_session, args(plain_room), plain.id)
    hotel_text = await tool_handlers.handle_negotiate_rate(db_session, args(hotel_room), hotel.id)
    assert "excluding tax" not in plain_text
    assert "₹7,000" in hotel_text and "excluding tax" in hotel_text


async def test_hotel_policies_answer_before_a_room_type_is_chosen(db_session):
    hotel = await _host(db_session, "hotel")
    room = await _room(db_session, hotel)
    db_session.add(
        Policy(user_id=hotel.id, property_id=None, topic="smoking", title="Smoking", text="Smoking is not allowed indoors.")
    )
    await db_session.commit()
    await sync_property_facts(db_session, room)

    result = await tool_handlers.handle_search_faq(db_session, SearchFaqArgs(query="is smoking allowed"), hotel.id, None)
    assert "Smoking is not allowed indoors" in result
    assert "ask which one" not in result


async def test_a_str_host_gets_no_hotel_policy_fallback_and_keeps_the_ask_which_property_line(db_session):
    plain = await _host(db_session, name="Asha Stays")
    room = await _room(db_session, plain)
    db_session.add(
        Policy(user_id=plain.id, property_id=None, topic="smoking", title="Smoking", text="Smoking is not allowed indoors.")
    )
    await db_session.commit()
    await sync_property_facts(db_session, room)

    result = await tool_handlers.handle_search_faq(db_session, SearchFaqArgs(query="is smoking allowed"), plain.id, None)
    assert "Smoking is not allowed indoors" not in result
    assert "ask which one" in result


async def test_a_hotel_uses_any_caretaker_it_has(db_session):
    hotel = await _host(db_session, "hotel")
    plain = await _host(db_session, name="Asha Stays")
    here = await _room(db_session, hotel, "Deluxe Suite")
    there = await _room(db_session, hotel, "Skyline Suite")
    other_hosts_room = await _room(db_session, plain, "Villa")
    db_session.add_all(
        [
            Technician(property_id=there.id, name="Ravi", specialty="general", phone="+919800000001"),
            Technician(property_id=other_hosts_room.id, name="Not ours", specialty="general", phone="+919800000002"),
        ]
    )
    await db_session.commit()

    assert await technician_service.find_technician(db_session, here.id, "general") is None
    found = await technician_service.find_hotel_technician(db_session, hotel.id, "general")
    assert found is not None and found.name == "Ravi"
    assert await technician_service.find_hotel_technician(db_session, hotel.id, "plumbing") is not None
    still = await db_session.scalar(select(Technician).where(Technician.name == "Not ours"))
    assert still is not None


# --- bedrooms -----------------------------------------------------------------------------------------------------


def test_bedroom_fact_is_opt_in_and_uses_both_words():
    prop = Property(name="Family Suite", base_price=1, max_guests=4, bedroom_count=2)
    assert not any("bedroom" in d.text for d in build_fact_chunks(prop, [], []))
    [fact] = [d for d in build_fact_chunks(prop, [], [], speak_bedrooms=True) if d.source_ref == "bedrooms"]
    assert fact.text == "The Family Suite has 2 bedrooms (two rooms)."


def test_bedroom_fact_states_the_room_guest_limit_only_when_it_is_on_file():
    one = Property(name="Deluxe", base_price=1, max_guests=4, bedroom_count=1, room_max_guests=3)
    [fact] = [d for d in build_fact_chunks(one, [], [], speak_bedrooms=True) if d.source_ref == "bedrooms"]
    assert fact.text == "The Deluxe has 1 bedroom (one room). Each room takes up to 3 guests."
    unknown = Property(name="Deluxe", base_price=1, max_guests=4)
    assert not any(d.source_ref == "bedrooms" for d in build_fact_chunks(unknown, [], [], speak_bedrooms=True))


async def test_synced_facts_state_bedrooms_for_a_hotel_only(db_session):
    for host in (await _host(db_session, name="Asha Stays"), await _host(db_session, "hotel")):
        room = await _room(db_session, host)
        room.bedroom_count = 2
        await db_session.commit()
        await sync_property_facts(db_session, room)
        facts = [f.text for f in await kb_retrieval.load_property_facts(db_session, room, host.id)]
        assert any("2 bedrooms (two rooms)" in t for t in facts) is account_profiles.is_hotel(host)


async def test_facts_rebuilt_in_memory_state_bedrooms_for_a_hotel_too(db_session, monkeypatch):
    """Nothing synced yet (or stale rows): load_property_facts builds the facts itself and must apply the profile."""

    async def _no_sync(property_id):
        return None

    monkeypatch.setattr(kb_retrieval, "_schedule_lazy_sync", _no_sync)
    host = await _host(db_session, "hotel")
    room = await _room(db_session, host)
    room.bedroom_count = 2
    await db_session.commit()
    facts = [f.text for f in await kb_retrieval.load_property_facts(db_session, room, host.id)]
    assert any("2 bedrooms (two rooms)" in t for t in facts)


async def test_every_piece_of_a_long_hotel_policy_is_read_once_without_a_room_type(db_session):
    """A policy longer than one fact is stored as several rows under one policy id, in each room type. With no room
    type chosen all the pieces must be read, and each only once."""
    host = await _host(db_session, "hotel")
    pieces = [
        "Children up to five years old stay free using the existing bedding, " + "with their parents " * 10 + "always.",
        "Children aged twelve and over are treated as adults and are charged the adult rate, " + "as usual " * 15 + "too.",
    ]
    db_session.add(
        Policy(user_id=host.id, property_id=None, topic="age_restrictions", title="Children",
               text=" ".join(pieces), status="active")
    )
    await db_session.commit()
    for name in ("Deluxe Suite", "Family Suite"):
        await sync_property_facts(db_session, await _room(db_session, host, name))

    facts = await kb_retrieval.load_hotel_policy_facts(db_session, host.id)

    assert sorted(f.text for f in facts) == sorted(f"Policy (Age restrictions): {piece}" for piece in pieces)
