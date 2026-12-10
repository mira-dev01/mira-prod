"""S5 (R13): a place the guest's words did not match, but that sounds like one of the host's own, is ASKED
about ("Did you mean Bengaluru?"), never answered with "we have nothing in <what was heard>"."""

import pytest

from app.models.property import Property
from app.schemas.tool import RecommendPropertiesArgs
from app.services.property.pitch_formatter import render_recommendation_text
from app.services.property.retrieval import location_match, orchestrator

CITIES = ["Bengaluru", "Goa", "Jaipur"]


def _suggest(text, cities=CITIES, localities=()):
    return location_match.suggest(text, list(localities), cities)


@pytest.mark.parametrize("heard", ["Bangle", "Banglore", "Bengal ore", "near Bangle please"])
def test_a_misheard_bengaluru_is_one_confident_suggestion(heard):
    # ("Bangalore" itself is never a suggestion: it is the city's own other name, so the resolver matches it.)
    found = _suggest(heard)
    assert (found.outcome, found.candidates) == ("confident", ("Bengaluru",))


@pytest.mark.parametrize("heard,city", [("Jaypur", "Jaipur"), ("Gua", "Goa")])
def test_other_misheard_cities(heard, city):
    found = _suggest(heard)
    assert (found.outcome, found.candidates) == ("confident", (city,))


@pytest.mark.parametrize("heard", ["Mumbai", "Delhi", "Manali", "Narnia", "Kochi"])
def test_a_place_the_host_does_not_have_suggests_nothing(heard):
    assert _suggest(heard).outcome == "none"


@pytest.mark.parametrize(
    "heard,cities,expected",
    [("Angaluru", ["Mangaluru", "Bengaluru"], {"Bengaluru", "Mangaluru"}), ("Kasoli", ["Kasol", "Kasauli"], {"Kasol", "Kasauli"})],
)
def test_a_near_tie_lists_both_places_never_a_single_guess(heard, cities, expected):
    found = _suggest(heard, cities)
    assert found.outcome == "ambiguous" and set(found.candidates) == expected


def test_only_places_the_host_has_are_ever_suggested():
    for heard in ["Bangle", "Jaypur", "Gua", "Angaluru", "Kasoli", "Mumbay", "Dilli"]:
        found = _suggest(heard)
        assert set(found.candidates) <= set(CITIES)


def test_the_citys_own_name_is_left_to_the_resolver():
    assert _suggest("Bangalore").outcome == "none"


def test_an_area_missing_from_a_city_the_guest_named_is_not_turned_into_the_city():
    """The 2026-11-13 contract: "Juhu Bangalore" is an area the host lacks, not "did you mean Bengaluru"."""
    assert _suggest("Juhu Bangalore").outcome == "none"
    assert _suggest("Juhu, Bengaluru").outcome == "none"


def test_a_misheard_locality_is_suggested_too():
    found = _suggest("Indra Nagr", cities=["Bengaluru"], localities=[("Indiranagar", "Bengaluru")])
    assert found.candidates == ("Indiranagar",)


def test_empty_or_tiny_input_suggests_nothing():
    for heard in [None, "", "  ", "a", "of the"]:
        assert _suggest(heard).outcome == "none"


def test_the_alias_file_is_read_and_a_broken_one_is_survivable(monkeypatch, tmp_path):
    assert any("bangalore" in group for group in location_match._alias_groups())
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    monkeypatch.setattr(location_match, "_ALIASES_FILE", bad)
    location_match._alias_groups.cache_clear()
    try:
        assert location_match._alias_groups() == ()
        assert _suggest("Bangle").outcome == "confident"  # the spelling/sound comparison still works alone
    finally:
        location_match._alias_groups.cache_clear()


async def _host(db_session, user):
    for i, city in enumerate(CITIES):
        db_session.add(Property(user_id=user.id, name=f"Villa {city}", city=city, base_price=3000,
                                max_guests=4, exophone=f"+91801112{i:04d}"))
    await db_session.commit()


async def test_the_reply_asks_instead_of_saying_there_is_nothing(test_user, db_session):
    await _host(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(preferred_location="Bangle"), test_user.id
    )
    text = render_recommendation_text(result)
    assert result.not_found and result.suggested_places == ["Bengaluru"]
    assert 'Did you mean Bengaluru?' in text
    assert "We don't have a property" not in text
    assert result.missing_location == "" and result.available_areas == []
    for other in ("Goa", "Jaipur", "Mumbai"):
        assert other not in text


async def test_a_two_city_near_tie_asks_which(test_user, db_session):
    for i, city in enumerate(["Kasol", "Kasauli"]):
        db_session.add(Property(user_id=test_user.id, name=f"V {city}", city=city, base_price=3000,
                                max_guests=4, exophone=f"+91801113{i:04d}"))
    await db_session.commit()
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(preferred_location="Kasoli"), test_user.id
    )
    text = render_recommendation_text(result)
    assert result.suggestion_outcome == "ambiguous"
    assert "Kasol" in text and "Kasauli" in text and "which they meant" in text


async def test_a_city_the_host_lacks_still_gets_the_real_cities(test_user, db_session):
    await _host(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(preferred_location="Mumbai"), test_user.id
    )
    text = render_recommendation_text(result)
    assert result.suggested_places == [] and result.missing_location == "Mumbai"
    assert "We don't have a property in or near Mumbai" in text and "Bengaluru" in text


async def test_a_real_city_is_still_found_normally(test_user, db_session):
    await _host(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(preferred_location="Bangalore"), test_user.id
    )
    assert [o.spoken_name for o in result.options] == ["Villa Bengaluru"] and result.suggested_places == []


# --- S5.3: after the guest confirms, the city is stored and Mira never asks again ---------------------


class _Params:
    def __init__(self):
        self.result = None
        self.envelope = None
        from types import SimpleNamespace

        self.context = SimpleNamespace(get_messages=lambda: [{"role": "user", "content": "a stay in Bangle"}])

    async def result_callback(self, result):
        self.envelope = result
        self.result = result.get("result", result.get("message")) if isinstance(result, dict) else result


async def test_the_misheard_word_is_never_stored_and_the_confirmed_city_is_not_challenged(db_session, test_user):
    from app.voice.conversation_state import ConversationState
    from app.voice.tools import build_voice_tools

    await _host(db_session, test_user)
    state = ConversationState()
    tools = {t.__name__: t for t in build_voice_tools(
        call_session_id=None, property_id=None, host_user_id=test_user.id, conversation_state=state)}

    first = _Params()
    await tools["recommend_properties"](first, preferred_location="Bangle", num_guests=2)
    assert "Did you mean Bengaluru?" in first.result
    assert "preferred_location" not in state.slots and state.area_not_served is None  # nothing stored, nothing "not served"

    second = _Params()
    await tools["recommend_properties"](second, preferred_location="Bengaluru", num_guests=2)  # the guest said yes
    assert "Villa Bengaluru" in second.result and "Did you mean" not in second.result
    assert state.slots["preferred_location"] == "Bengaluru"

    third = _Params()  # later turns never re-ask: the stored city is the area now
    await tools["recommend_properties"](third, preferred_location="Bengaluru", num_guests=2)
    assert "Did you mean" not in third.result and "Villa Bengaluru" in third.result
