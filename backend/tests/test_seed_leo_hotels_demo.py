"""The Leo Hotels demo seed: where it may run, what a dry run does, and what a real run leaves behind (twice over).
Real Postgres (the test database is localhost, which the guard allows); embeddings and Cloudinary are off."""

import pytest
from sqlalchemy import select

from app.integrations import cloudinary_client
from app.models.faq_entry import FaqEntry
from app.models.policy import Policy
from app.models.property import Property
from app.models.user import User
from app.services import capability_service, embedding_service
from app.services.property import kb_retrieval
from scripts import seed_leo_hotels_demo as seed_module


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    async def _none(*args, **kwargs):
        return None

    async def _no_wait(db, host_id, timeout_s=0):
        return None

    monkeypatch.setattr(embedding_service, "backfill_property_chunk_embeddings", _none)
    monkeypatch.setattr(embedding_service, "get_embedding", _none)
    monkeypatch.setattr(cloudinary_client, "upload_image_from_url", _none)
    monkeypatch.setattr(seed_module, "_embeddings", _no_wait)
    kb_retrieval.invalidate_fact_cache()
    yield
    kb_retrieval.invalidate_fact_cache()


# --- where it may run ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://u:secret@ep-cool-123.us-east-2.aws.neon.tech/db",
        "postgresql+asyncpg://u:secret@db.example.com:5432/mira",
        "postgresql+asyncpg://postgres.someotherprojectref:secret@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres",
    ],
)
def test_it_refuses_anything_that_is_not_dev(url):
    with pytest.raises(seed_module.RefusedDatabase):
        seed_module.check_database_is_dev(url)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://mira:mira@localhost:5432/mira_dev",
        "postgresql+asyncpg://mira:mira@127.0.0.1:5432/mira_test",
        "postgresql+asyncpg://postgres.xhxwxuhsunkbhtzfvhwr:secret@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres",
    ],
)
def test_it_runs_on_dev_and_localhost_and_never_prints_the_password(url):
    assert "secret" not in seed_module.check_database_is_dev(url)


def test_main_refuses_before_touching_the_database(monkeypatch):
    monkeypatch.setattr(seed_module.settings, "database_url", "postgresql+asyncpg://u:p@x.neon.tech/db")
    with pytest.raises(seed_module.RefusedDatabase):
        seed_module.main(["--dry-run"])


# --- a dry run ----------------------------------------------------------------------------------------------------


async def test_dry_run_writes_nothing_and_prints_the_counts(db_session, capsys):
    assert await seed_module.seed(dry_run=True, remove_demo=False, refresh_photos=False) == 0
    out = capsys.readouterr().out
    assert "will be created" in out
    assert "verified (Leo's own site)" in out and "pending (never spoken)" in out and "demo placeholders" in out
    assert "discount rules: none" in out
    assert await db_session.scalar(select(User).where(User.email == seed_module.DEMO_EMAIL)) is None
    assert (await db_session.scalars(select(FaqEntry))).first() is None


def test_fact_counts_add_up():
    counts = seed_module.count_facts()
    assert counts["demo placeholders (invented)"] == len(seed_module.DEMO_FACTS)
    assert counts["pending (never spoken)"] == len(seed_module.PENDING_FACTS) + len(seed_module.ROOMS)
    assert counts["policies (active)"] == 5


# --- a real run ---------------------------------------------------------------------------------------------------


async def _run():
    await seed_module.seed(dry_run=False, remove_demo=False, refresh_photos=False)


async def test_seed_creates_the_hotel_and_is_idempotent(db_session):
    await _run()
    await _run()
    db_session.expire_all()

    host = await db_session.scalar(select(User).where(User.email == seed_module.DEMO_EMAIL))
    assert host.account_profile == "hotel" and host.business_name == "The Leo Hotels"
    assert host.agent_first_message.startswith("Hello, thank you for calling The Leo Hotels")
    assert host.lead_exophone is None and host.twilio_lead_number is None

    rooms = {p.name: p for p in (await db_session.scalars(select(Property).where(Property.user_id == host.id))).all()}
    assert set(rooms) == {room.name for room in seed_module.ROOMS}
    assert [float(rooms[r.name].base_price) for r in seed_module.ROOMS] == [3500, 4500, 6500]
    assert [len(rooms[r.name].photos) for r in seed_module.ROOMS] == [7, 11, 11]
    assert all(p.exophone is None and p.check_in_time == "11:00" for p in rooms.values())
    assert all(url.startswith("https://theleohotels.com/") for p in rooms.values() for url in p.photos)

    faq = (await db_session.scalars(select(FaqEntry).where(FaqEntry.user_id == host.id))).all()
    questions = [(f.property_id, f.question) for f in faq]
    assert len(questions) == len(set(questions))  # nothing twice
    policies = (await db_session.scalars(select(Policy).where(Policy.user_id == host.id))).all()
    assert sorted(p.topic for p in policies) == ["age_restrictions", "check_in_out", "id_requirements", "other", "payment"]

    # No discount rule, no Razorpay, online payments off.
    from app.models.negotiation_rule import NegotiationRule

    assert (await db_session.scalars(select(NegotiationRule))).first() is None
    assert host.billing_config is None
    assert not await capability_service.is_capability_enabled(host.id, "online_payments")


async def test_pending_and_demo_facts_are_labelled_and_pending_is_never_spoken(db_session):
    await _run()
    host = await db_session.scalar(select(User).where(User.email == seed_module.DEMO_EMAIL))
    faq = (await db_session.scalars(select(FaqEntry).where(FaqEntry.user_id == host.id))).all()

    pending = [f for f in faq if f.status == "pending"]
    assert len(pending) == len(seed_module.PENDING_FACTS) + len(seed_module.ROOMS)
    assert all(f.verified_by.startswith("pending:") for f in pending)
    demo = [f for f in faq if f.verified_by == seed_module.DEMO_TAG]
    assert len(demo) == len(seed_module.DEMO_FACTS) and all(f.status == "verified" for f in demo)

    room = await db_session.scalar(select(Property).where(Property.user_id == host.id, Property.name.like("Deluxe%")))
    facts = [f.text for f in await kb_retrieval.load_property_facts(db_session, room, host.id)]
    facts += [f.text for f in await kb_retrieval.load_portfolio_facts(db_session, host.id)]
    spoken = "\n".join(facts)
    assert "Not confirmed" not in spoken and "Stayflexi" not in spoken  # nothing pending reaches the agent
    assert "maximum of" not in spoken  # occupancy is not said
    assert "Check-in time is 11 AM" in spoken
    assert "Leostays" in spoken and "capital L" in spoken
    assert "around 3 to 4 kilometres" in spoken


async def test_a_room_type_answers_from_hotel_wide_and_policy_knowledge(db_session):
    await _run()
    host = await db_session.scalar(select(User).where(User.email == seed_module.DEMO_EMAIL))
    from app.schemas.tool import SearchFaqArgs
    from app.services import tool_handlers

    for query, expected in [
        ("what time is check-in", "Check-in time is 11 AM"),
        ("do you have laundry service", "returned the same evening"),
        ("is there a swimming pool", "indoor swimming pool"),
        ("what is the wifi password", "Leostays"),
        ("do you charge for children", "50% of the adult rate"),
    ]:
        result = await tool_handlers.handle_search_faq(db_session, SearchFaqArgs(query=query), host.id, None)
        assert expected in result, (query, result)

    # Left out on purpose: the agent must not find an answer.
    for query in ("what is the cancellation policy", "are pets allowed"):
        result = await tool_handlers.handle_search_faq(db_session, SearchFaqArgs(query=query), host.id, None)
        assert "don't have verified information" in result or "cancel" not in result.lower(), (query, result)


async def test_removing_the_demo_facts_removes_only_those(db_session):
    await _run()
    await seed_module.seed(dry_run=False, remove_demo=True, refresh_photos=False)
    host = await db_session.scalar(select(User).where(User.email == seed_module.DEMO_EMAIL))
    faq = (await db_session.scalars(select(FaqEntry).where(FaqEntry.user_id == host.id))).all()
    assert not [f for f in faq if f.verified_by == seed_module.DEMO_TAG]
    assert len([f for f in faq if f.status == "verified"]) == len(seed_module.VERIFIED_FACTS) + len(seed_module.ROOMS) + len(seed_module.ROOM_FACTS)


async def test_the_family_suite_answers_how_many_rooms_it_has_but_not_how_many_guests(db_session):
    await _run()
    host = await db_session.scalar(select(User).where(User.email == seed_module.DEMO_EMAIL))
    room = await db_session.scalar(select(Property).where(Property.user_id == host.id, Property.name.like("Two-Bedroom%")))
    from app.schemas.tool import SearchFaqArgs
    from app.services import tool_handlers

    for query in ("family suite rooms", "how many bedrooms in family suite"):
        result = await tool_handlers.handle_search_faq(
            db_session, SearchFaqArgs(query=query, property_id=str(room.id)), host.id, None
        )
        assert "two separate bedrooms" in result and "2 bedrooms (two rooms)" in result, (query, result)

    guests = await db_session.scalar(
        select(FaqEntry).where(FaqEntry.property_id == room.id, FaqEntry.question == "How many guests can stay in the Family Suite?")
    )
    assert guests.status == "pending" and guests.verified_by.startswith("pending:")
    facts = "\n".join(f.text for f in await kb_retrieval.load_property_facts(db_session, room, host.id))
    assert "How many guests can stay" not in facts and "6 guests" not in facts
