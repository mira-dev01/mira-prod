"""T3.3: the conversational-building features sit behind two engineering kill-switches (default ON, not host
settings -- R3). Off must mean "as before", and each switch must reach the code it claims to."""

import uuid

from app.config import settings
from app.models.lead import Lead
from app.models.property import Property
from app.schemas.tool import RecommendPropertiesArgs
from app.services import guest_memory_service
from app.services.property.pitch_formatter import render_recommendation_text
from app.services.property.retrieval import orchestrator
from app.voice.conversation_state import ConversationState


def test_both_switches_default_on_and_are_not_host_settings():
    assert settings.relationship_warmth_enabled is True and settings.sales_conversation_enabled is True
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2]
    for path in [root / "backend/app/models/user.py", root / "backend/app/schemas/user.py"]:
        text = path.read_text()
        assert "relationship_warmth" not in text and "sales_conversation" not in text


async def _host(db_session, user):
    for name, price in {"Studio": 2100, "Mid": 10750, "Loft": 15800}.items():
        db_session.add(Property(user_id=user.id, name=name, city="Bengaluru", base_price=price, max_guests=4,
                                exophone=f"+9180{uuid.uuid4().int % 10**8:08d}"))
    await db_session.commit()


async def test_sales_switch_off_removes_the_band_and_the_place_question(db_session, test_user, monkeypatch):
    await _host(db_session, test_user)
    monkeypatch.setattr(settings, "sales_conversation_enabled", False)
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(price_intent="cheap", nights=1), test_user.id
    )
    assert result.price_band is None and len(result.options) == 3  # everything, as before the band existed
    assert "PRICE BAND" not in render_recommendation_text(result)
    miss = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(preferred_location="Bangle"), test_user.id
    )
    assert miss.suggested_places == [] and miss.missing_location == "Bangle"


async def test_sales_switch_on_is_the_default_behaviour(db_session, test_user):
    await _host(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(price_intent="cheap", nights=1), test_user.id
    )
    assert result.price_band is not None and [c.spoken_name for c in result.options] == ["Studio"]


def test_sales_switch_off_stops_the_interest_score(monkeypatch):
    state = ConversationState()
    state.record_recommendations([{"property_id": "p", "name": "Villa", "price": 3000, "guests": 4}])
    monkeypatch.setattr(settings, "sales_conversation_enabled", False)
    state.note_guest_turn("Hmm, chalo dekhte hain")
    assert state.low_interest_pending is False and state.interest_score == 0
    monkeypatch.setattr(settings, "sales_conversation_enabled", True)
    state.note_guest_turn("Hmm, chalo dekhte hain")
    assert state.low_interest_pending is True


async def test_warmth_switch_off_stops_new_facts_being_stored(db_session, test_user, test_call_session, monkeypatch):
    from app.models.guest_profile import GuestProfile

    guest = GuestProfile(phone="+919811100001", host_id=test_user.id, name="Asha", call_count=0, total_stays=0)
    db_session.add(guest)
    await db_session.commit()
    lead = Lead(user_id=test_user.id, call_session_id=test_call_session.id, guest_profile_id=guest.id,
                guest_name="Asha", occasion="anniversary", purpose_of_stay="anniversary trip", num_guests=2)
    db_session.add(lead)
    await db_session.commit()
    call = (test_call_session.id, guest.id, None, None)

    monkeypatch.setattr(settings, "relationship_warmth_enabled", False)
    await guest_memory_service.update_guest_memory_from_call(db_session, *call)
    await db_session.refresh(guest)
    assert not guest.facts

    monkeypatch.setattr(settings, "relationship_warmth_enabled", True)
    await guest_memory_service.update_guest_memory_from_call(db_session, *call)
    await db_session.refresh(guest)
    assert guest.facts  # on: the same call stores what the guest said


def test_every_relationship_build_site_in_the_pipeline_honours_the_warmth_switch():
    """A new phone-call path that builds a relationship without the switch would make it unstoppable."""
    import pathlib

    lines = (pathlib.Path(__file__).resolve().parents[1] / "app/voice/pipeline.py").read_text().splitlines()
    sites = [i for i, line in enumerate(lines) if "relationship_service.build_relationship(" in line]
    assert len(sites) == 2
    for i in sites:
        assert "settings.relationship_warmth_enabled" in "\n".join(lines[max(0, i - 2): i + 4])
