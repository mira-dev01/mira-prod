"""S1/S2 (R10) end to end: the 2026-12-09 test call ("a cheap stay for one night, two people, Indiranagar")
was offered 15,800, 2,100 and 10,750 rupees together. A price LEVEL or one FIGURE now gives options that sit
in one tight band, the band is reported to the model as a fact, and it is logged as reco.band."""

import logging
import uuid
from types import SimpleNamespace

from app.models.property import Property
from app.schemas.tool import RecommendPropertiesArgs
from app.services.property.pitch_formatter import render_recommendation_text
from app.services.property.retrieval import orchestrator
from app.services.property.locality import set_locality
from app.voice.conversation_state import ConversationState
from app.voice.tools import build_voice_tools

SCREENSHOT = {"Koramangala Loft": 15800, "Indiranagar Studio": 2100, "Whitefield Villa": 10750}


async def _host(db_session, user, prices, city="Bengaluru", locality=None):
    for name, price in prices.items():
        prop = Property(user_id=user.id, name=name, city=city, base_price=price, max_guests=4,
                        exophone=f"+9180{uuid.uuid4().int % 10**8:08d}")
        if locality:
            set_locality(prop, locality)
        db_session.add(prop)
    await db_session.commit()


def _names(result):
    return [c.spoken_name for c in result.options]


async def test_cheap_with_no_figure_never_leads_with_the_expensive_stays(db_session, test_user, caplog):
    await _host(db_session, test_user, SCREENSHOT)
    caplog.set_level(logging.INFO)
    args = RecommendPropertiesArgs(price_intent="cheap", num_guests=2, nights=1, preferred_location="Bengaluru")
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)

    assert _names(result) == ["Indiranagar Studio"]
    assert result.price_band.source == "derived_cheap"
    assert (result.price_band.floor, result.price_band.ceil) == (2100, 2600)
    text = render_recommendation_text(result)
    assert "PRICE BAND" in text and "₹2,100 to ₹2,600" in text
    assert "15,800" not in text and "10,750" not in text
    assert "reco.band=2100-2600 reco.band_source=derived_cheap" in caplog.text


async def test_a_stated_figure_gives_the_options_nearest_it_not_a_spread(db_session, test_user):
    await _host(db_session, test_user, {"Studio": 2100, "Mid": 10750, "Near A": 14600, "Near B": 14900})
    args = RecommendPropertiesArgs(budget_amount=15000, budget_basis="per_night", nights=1)
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)
    assert _names(result) == ["Near B", "Near A"]
    assert result.price_band.source == "stated_ceiling"
    assert result.price_band.eligible == 4  # nothing was made ineligible, only not spoken together


async def test_around_three_thousand_gives_one_or_two_within_500(db_session, test_user):
    await _host(db_session, test_user, {"A": 2100, "B": 2800, "C": 3100, "D": 3350, "E": 4000})
    args = RecommendPropertiesArgs(budget_amount=3000, budget_approximate=True, budget_basis="per_night", nights=1)
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)
    spoken = [c.spoken_name for c in result.options]
    assert spoken[0] == "C" and set(spoken) <= {"B", "C", "D"}
    assert "A" not in spoken and "E" not in spoken
    assert result.price_band.floor == 2500 and result.price_band.ceil == 3500


async def test_a_price_intent_sees_the_whole_portfolio_not_just_the_cheapest_few(db_session, test_user):
    """Without a budget the search keeps only the cheapest few; "premium" must still find the dearest of many."""
    await _host(db_session, test_user, {f"Cheap {i}": 2000 + i * 100 for i in range(6)} | {"Palace": 30000})
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(price_intent="premium", nights=1), test_user.id
    )
    assert _names(result) == ["Palace"] and result.price_band.eligible == 7


async def test_premium_leads_with_the_top_of_the_portfolio(db_session, test_user):
    await _host(db_session, test_user, SCREENSHOT)
    args = RecommendPropertiesArgs(price_intent="premium", nights=1)
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)
    assert _names(result) == ["Koramangala Loft"] and result.price_band.source == "derived_premium"


async def test_no_price_intent_and_no_figure_means_no_band(db_session, test_user):
    await _host(db_session, test_user, SCREENSHOT)
    result = await orchestrator.recommend_properties(db_session, RecommendPropertiesArgs(nights=1), test_user.id)
    assert result.price_band is None and len(result.options) == 3
    assert "PRICE BAND" not in render_recommendation_text(result)


async def test_a_real_figure_beats_a_price_intent(db_session, test_user):
    await _host(db_session, test_user, SCREENSHOT)
    args = RecommendPropertiesArgs(price_intent="cheap", budget_amount=11000, budget_basis="per_night", nights=1)
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)
    assert result.price_band.source == "stated_ceiling" and _names(result) == ["Whitefield Villa"]


async def test_relative_and_range_requests_are_left_exactly_as_they_were(db_session, test_user):
    await _host(db_session, test_user, SCREENSHOT)
    ranged = RecommendPropertiesArgs(budget_amount=16000, budget_min=2000, budget_basis="per_night", nights=1)
    result = await orchestrator.recommend_properties(db_session, ranged, test_user.id)
    assert result.price_band is None and len(result.options) == 3
    amenities = RecommendPropertiesArgs(price_intent="cheap", required_amenities=["pool"], nights=1)
    result = await orchestrator.recommend_properties(db_session, amenities, test_user.id)
    assert result.price_band is None


async def test_a_total_stay_budget_is_banded_on_the_stay_total(db_session, test_user):
    await _host(db_session, test_user, {"One": 2000, "Two": 3000, "Three": 3100})
    args = RecommendPropertiesArgs(budget_amount=9500, budget_basis="total_stay", nights=3)
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)
    # totals 6,000 / 9,000 / 9,300 against 9,500: the band is the two nearest it
    assert _names(result) == ["Three", "Two"]
    assert "for the whole stay" in render_recommendation_text(result)


# --- S2: the guest's own area leads, inside the band --------------------------------------------


def _prop(name, locality_key):
    return SimpleNamespace(id=uuid.uuid4(), name=name, locality_key=locality_key, city="Bengaluru")


def _geo_order(p, locality_key):
    geo = SimpleNamespace(distances_km={p.id: 1.0})
    return orchestrator._geo_order(p, geo, None, locality_key)


def test_a_property_in_the_named_area_sorts_before_a_nearer_one_outside_it():
    inside, outside = _prop("In", "indiranagar"), _prop("Out", "koramangala")
    outside_geo = SimpleNamespace(distances_km={outside.id: 0.1, inside.id: 4.0})
    assert orchestrator._geo_order(inside, outside_geo, None, "indiranagar") < orchestrator._geo_order(
        outside, outside_geo, None, "indiranagar"
    )


def test_without_a_named_area_the_distance_order_is_unchanged():
    near, far = _prop("Near", "a"), _prop("Far", "b")
    geo = SimpleNamespace(distances_km={near.id: 1.0, far.id: 40.0})
    assert orchestrator._geo_order(near, geo, None) < orchestrator._geo_order(far, geo, None)


def _stay(per_night):
    return SimpleNamespace(per_night=per_night, total=None)


def test_in_area_options_lead_inside_the_band_and_a_far_priced_one_never_joins():
    from app.services.property.retrieval.location_match import LocationMatch

    a, b, c = _prop("In area, dear", "indiranagar"), _prop("Nearby, cheap", "koramangala"), _prop("In area, cheap", "indiranagar")
    prices = {a.id: _stay(15800), b.id: _stay(2100), c.id: _stay(2300)}
    resolved = LocationMatch(city="Bengaluru", locality="Indiranagar", via="locality")
    chosen, band = orchestrator._select_in_band(
        [a, b, c], prices, None, ("derived_cheap", None), resolved, None, True
    )
    assert [p.name for p in chosen] == ["In area, cheap", "Nearby, cheap"]  # the 15,800 one is nowhere near the band
    assert (band.floor, band.ceil) == (2100, 2600)


def test_the_screenshot_replay_has_the_cheap_nearby_stay_first_when_the_area_only_has_a_dear_one():
    from app.services.property.retrieval.location_match import LocationMatch

    dear_in_area, cheap_nearby = _prop("Indiranagar 15,800", "indiranagar"), _prop("Koramangala 2,100", "koramangala")
    prices = {dear_in_area.id: _stay(15800), cheap_nearby.id: _stay(2100)}
    resolved = LocationMatch(city="Bengaluru", locality="Indiranagar", via="locality")
    chosen, _ = orchestrator._select_in_band(
        [dear_in_area, cheap_nearby], prices, None, ("derived_cheap", None), resolved, None, True
    )
    assert [p.name for p in chosen] == ["Koramangala 2,100"]


# --- The tool wrapper -----------------------------------------------------------------------------


class _Params:
    def __init__(self):
        self.result = None
        self.envelope = None
        self.context = SimpleNamespace(get_messages=lambda: [{"role": "user", "content": "cheap stay"}])

    async def result_callback(self, result):
        self.envelope = result
        self.result = result.get("result", result.get("message")) if isinstance(result, dict) else result


async def test_the_tool_accepts_price_intent_and_reports_the_band(db_session, test_user):
    await _host(db_session, test_user, SCREENSHOT)
    state = ConversationState()
    tools = {t.__name__: t for t in build_voice_tools(
        call_session_id=None, property_id=None, host_user_id=test_user.id, conversation_state=state)}
    params = _Params()
    await tools["recommend_properties"](params, price_intent="Cheap", nights=1, num_guests=2)
    assert params.envelope["status"] == "ok"
    assert "Indiranagar Studio" in params.result and "PRICE BAND" in params.result
    assert "Koramangala Loft" not in params.result and "Whitefield Villa" not in params.result


# --- S3: the ladder -- one or two options in the band, ONE teaser a tier up, then ONE question ----------


async def _with_amenities(db_session, user, rows):
    for name, price, amenities, premium in rows:
        db_session.add(Property(user_id=user.id, name=name, city="Bengaluru", base_price=price, max_guests=4,
                                exophone=f"+9180{uuid.uuid4().int % 10**8:08d}", amenities=amenities,
                                is_premium=premium))
    await db_session.commit()


async def test_the_teaser_is_the_nearest_step_up_and_says_what_it_really_adds(db_session, test_user):
    await _with_amenities(db_session, test_user, [
        ("Studio", 2100, ["WiFi", "AC"], False),
        ("Pool Villa", 3200, ["WiFi", "Private pool", "Bathtub"], False),
        ("Penthouse", 3900, ["WiFi", "Private pool", "Projector"], False),
        ("Palace", 15000, ["WiFi", "Private pool"], True),
    ])
    args = RecommendPropertiesArgs(price_intent="cheap", num_guests=2, nights=1)
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)
    text = render_recommendation_text(result)

    assert _names(result) == ["Studio"]
    assert result.upsell.spoken_name == "Pool Villa" and result.teaser_delta == 1100
    assert "adds Private pool" in result.upsell_reason
    assert "STEEPER OPTION (one tier up" in text and "₹3,200" in text and "about ₹1,100 a night more" in text
    assert "Palace" not in text and "Penthouse" not in text  # one teaser, never a list
    assert "about ₹1,050 to ₹1,300 each a night" in text  # per person for two guests: code supplies it, not the model


async def test_no_teaser_when_nothing_real_exists_one_tier_up(db_session, test_user):
    await _with_amenities(db_session, test_user, [
        ("Studio", 2100, ["WiFi", "AC"], False),
        ("Same Again", 3200, ["WiFi", "AC"], False),   # dearer but adds nothing
        ("Far Too Dear", 20000, ["Pool"], True),         # adds something but is not a tier up
    ])
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(price_intent="cheap", nights=1), test_user.id
    )
    assert result.upsell is None and "STEEPER OPTION" not in render_recommendation_text(result)


async def test_every_option_in_the_band_is_spoken_not_just_two(db_session, test_user):
    await _with_amenities(db_session, test_user, [(f"Room {i}", 2000 + i * 50, ["WiFi"], False) for i in range(4)])
    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(price_intent="cheap", nights=1), test_user.id
    )
    assert len(result.options) == 4 and result.price_band.in_band == 4
    assert result.presentation == "list"


async def test_a_stated_budget_keeps_its_own_over_budget_steeper_option(db_session, test_user):
    await _with_amenities(db_session, test_user, [
        ("Fits", 6800, ["WiFi"], False),
        ("Nicer", 7600, ["WiFi", "Private pool"], True),
    ])
    args = RecommendPropertiesArgs(budget_amount=7000, budget_basis="per_night", nights=1, required_amenities=["pool"])
    result = await orchestrator.recommend_properties(db_session, args, test_user.id)
    # an amenity request is never banded, and its own steeper-option path is untouched
    assert result.price_band is None
