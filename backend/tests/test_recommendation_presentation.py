"""Every qualifying property is offered, grouped by price: a plain list for 4 or fewer, price tiers for 5 to 10, a
tier overview with one narrowing question for more than 10. The tiers are computed in code and carried in the tool
result; every returned option keeps its property_id."""

import re
import uuid

import pytest

from app.models.property import Property
from app.schemas.tool import RecommendPropertiesArgs
from app.services.property.card import PropertyCard
from app.services.property.pitch_formatter import RecommendationResult, render_recommendation_text
from app.services.property.price_tiers import OVERVIEW_NAMES_PER_TIER
from app.services.property.retrieval import orchestrator
from app.voice.conversation_state import ConversationState
from app.voice.tools import build_voice_tools
from scripts.seed_lonavilla_demo import PROPERTIES as LONAVILLA


def _card(name: str, price: float, guests: int = 10, amenities=None, bedrooms: int | None = 4, **extra) -> PropertyCard:
    return PropertyCard(
        property_id=uuid.uuid4(),
        spoken_name=name,
        display_name=name,
        city="Lonavala",
        property_type="villa",
        bedroom_count=bedrooms,
        base_price=price,
        max_guests=guests,
        top_amenities=list(amenities or []),
        usp=None,
        match_reasons=[],
        comparison_note=extra.pop("comparison_note", ""),
        is_premium=False,
        amenity_checklist="",
        **extra,
    )


def _result(prices, **kwargs) -> RecommendationResult:
    return RecommendationResult(options=[_card(f"Villa {i}", price) for i, price in enumerate(prices)], **kwargs)


def _ids_in(text: str) -> set[str]:
    return set(re.findall(r"property_id: ([0-9a-f-]{36})", text))


# ---------------------------------------------------------------- the short list (4 or fewer)


def test_a_short_list_is_ordered_lowest_to_highest_whatever_order_it_arrived_in():
    result = RecommendationResult(
        options=[_card("Dear", 9000), _card("Cheap", 3000), _card("Middle", 6000)]  # ranked order, not price order
    )
    text = render_recommendation_text(result)

    assert result.presentation == "list"
    assert text.index("Cheap") < text.index("Middle") < text.index("Dear")
    assert [card.spoken_name for card in result.options] == ["Dear", "Cheap", "Middle"], "ranked order is untouched"
    assert "Lowest price first" in text


def test_options_at_the_same_price_are_merged_into_one_group_with_what_sets_them_apart():
    result = RecommendationResult(
        options=[
            _card("Wisteria Way", 32330, guests=20, amenities=["private infinity pool"]),
            _card("Nirvi", 38160, guests=35, amenities=["private pool", "lake view"]),
            _card("Sun View", 38160, guests=35, amenities=["bathtub", "lake view"]),
        ]
    )
    text = render_recommendation_text(result)

    assert text.count("SAME PRICE") == 1
    group = next(line for line in text.splitlines() if line.startswith("SAME PRICE"))
    assert "₹38,160" in group
    assert "Nirvi and Sun View in ONE sentence" in group
    assert "Nirvi: private pool" in group and "Sun View: bathtub" in group
    assert "lake view" not in group, "what both have does not set them apart"
    assert text.index("Wisteria Way") < text.index("SAME PRICE") < text.index("- Nirvi,")
    assert "Wisteria Way" not in group


def test_same_price_options_with_nothing_to_tell_them_apart_say_so_instead_of_inventing_a_difference():
    result = RecommendationResult(options=[_card("Twin A", 5000), _card("Twin B", 5000)])
    text = render_recommendation_text(result)
    assert "do not invent a difference" in text


def test_a_short_list_does_not_number_its_options():
    # "1. ... 2. ..." in the tool result invites "the first option ... the second option ...".
    text = render_recommendation_text(_result([3000, 4000, 5000]))
    assert not re.search(r"^\s*\d+\.\s", text, re.MULTILINE)


def test_four_options_is_still_a_short_list_and_five_is_not():
    assert _result([1000, 2000, 3000, 4000]).presentation == "list"
    assert _result([1000, 2000, 3000, 4000, 5000]).presentation == "tiers"


# ---------------------------------------------------------------- 5 to 10: tiers, every name


def test_tiers_carry_the_computed_ranges_counts_and_every_property_in_order():
    prices = [32330, 38160, 38160, 39220, 40280, 49820, 72080, 84800]
    result = RecommendationResult(options=[_card(f"Villa {i}", p) for i, p in enumerate(prices)])
    text = render_recommendation_text(result)

    assert result.presentation == "tiers"
    tiers = result.tiers
    assert [(t.low, t.high, t.count) for t in tiers] == [(32330, 38160, 3), (39220, 49820, 3), (72080, 84800, 2)]
    assert "TIER 1 of 3 (lower end): 3 properties, about ₹32,000 to ₹38,000 a night (exact ₹32,330 to ₹38,160)" in text
    assert "TIER 2 of 3 (slightly higher): 3 properties, about ₹39,000 to ₹50,000 a night" in text
    assert "TIER 3 of 3 (higher end): 2 properties, about ₹72,000 to ₹85,000 a night" in text
    assert "EVERY property in it by name" in text
    # every property is named in the result, tier by tier, lowest first
    positions = [text.index(f"- Villa {i},") for i in range(8)]
    assert positions == sorted(positions)
    assert {str(card.property_id) for card in result.options} == _ids_in(text)


def test_tier_keys_are_the_property_ids_in_ascending_price_order():
    result = _result([5000, 1000, 1100, 5100, 9000, 9100])
    by_id = {card.property_id: card.base_price for card in result.options}
    for tier in result.tiers:
        assert [by_id[key] for key in tier.keys] == sorted(by_id[key] for key in tier.keys)
    assert {key for tier in result.tiers for key in tier.keys} == set(by_id)


def test_tiers_leave_out_the_cheapest_comparison_note_that_does_not_fit_a_long_list():
    cards = [_card(f"Villa {i}", 3000 + 1000 * i, comparison_note=f"₹{1000 * i:,} more than Villa 0 a night") for i in range(6)]
    text = render_recommendation_text(RecommendationResult(options=cards))
    assert "more than Villa 0" not in text


# ---------------------------------------------------------------- more than 10: the overview


def _twenty() -> RecommendationResult:
    return RecommendationResult(
        options=[_card(f"Villa {i:02d}", 19000 + 1500 * i + (i // 7) * 20000) for i in range(20)],
        narrow_by=["budget", "bedrooms", "amenities"],
    )


def test_more_than_ten_options_give_a_tier_overview_and_one_narrowing_question():
    result = _twenty()
    text = render_recommendation_text(result)

    assert result.presentation == "overview"
    assert "TIER OVERVIEW" in text
    assert "exactly ONE narrowing question" in text
    assert "budget or bedrooms or amenities" in text
    assert "name no more properties until they answer" in text
    for tier in result.tiers:
        assert f"{tier.count} properties" in text


def test_the_overview_only_asks_for_the_first_few_names_per_tier():
    result = _twenty()
    text = render_recommendation_text(result)

    expected = result.names_expected_aloud()
    assert len(expected) == len(result.tiers) * OVERVIEW_NAMES_PER_TIER
    by_id = {card.property_id: card.spoken_name for card in result.options}
    for tier in result.tiers:
        # the lowest-priced of each tier are the ones named
        assert set(tier.keys[:OVERVIEW_NAMES_PER_TIER]) <= expected
        assert not set(tier.keys[OVERVIEW_NAMES_PER_TIER:]) & expected
    named_block = [line for line in text.splitlines() if line.startswith("- ") and "a night, sleeps" in line and " for ₹" in line]
    assert len(named_block) == len(expected), "only the NAME ALOUD properties get the full spoken line"
    assert all(by_id[key] in text for key in by_id), "the rest stay in the result, in compact form"


def test_every_option_keeps_its_property_id_including_those_not_named_in_the_overview():
    result = _twenty()
    text = render_recommendation_text(result)
    assert _ids_in(text) == {str(card.property_id) for card in result.options}
    assert len(result.options) - len(result.names_expected_aloud()) > 0
    assert "ALSO IN THIS TIER (do not read these out unless the guest asks about one)" in text


def test_the_overview_says_so_when_the_candidate_ceiling_cut_the_list():
    text = render_recommendation_text(
        RecommendationResult(options=_twenty().options, candidates_truncated=True)
    )
    assert "Do not say this is every property the host has" in text


def test_every_mode_keeps_property_ids_for_every_option():
    for count in (1, 3, 4, 5, 8, 10, 11, 20):
        result = _result([2000 + 700 * i for i in range(count)])
        assert _ids_in(render_recommendation_text(result)) == {str(c.property_id) for c in result.options}, count


# ---------------------------------------------------------------- the orchestrator: the 20-guest Lonavala demo


async def _seed_lonavilla(db_session, test_user):
    for index, (name, locality, bhk, max_guests, price, amenities) in enumerate(LONAVILLA):
        db_session.add(
            Property(
                user_id=test_user.id,
                name=name,
                city="Lonavala",
                locality=locality,
                locality_key=locality.lower(),
                bedroom_count=bhk,
                max_guests=max_guests,
                base_price=price,
                amenities=amenities,
                amenity_tags=[],
                property_type="villa",
                exophone=f"+91800088{index:04d}",
            )
        )
    await db_session.commit()


async def test_twenty_guests_in_the_lonavala_demo_return_all_eight_qualifying_villas_in_tiers(db_session, test_user):
    await _seed_lonavilla(db_session, test_user)

    result = await orchestrator.recommend_properties(
        db_session, RecommendPropertiesArgs(num_guests=20, preferred_location="Lonavala"), test_user.id
    )

    names = {card.spoken_name for card in result.options}
    assert names == {"Wisteria Way", "Nirvi", "Sun View", "Ohana Escapes", "Pearl White", "Turf Villa", "Casa White", "Younity Villa"}
    assert all(card.max_guests >= 20 for card in result.options), "the guest-count filter still applies"
    assert result.presentation == "tiers"
    assert [(t.low, t.high, t.count) for t in result.tiers] == [(32330, 38160, 3), (39220, 49820, 3), (72080, 84800, 2)]

    text = render_recommendation_text(result)
    assert all(name in text for name in names)
    assert _ids_in(text) == {str(card.property_id) for card in result.options}
    # the cheapest three that the old cap of 3 used to show are no longer the only ones the guest hears about
    assert text.index("Wisteria Way") < text.index("Ohana Escapes") < text.index("Younity Villa")


async def test_the_whole_demo_portfolio_with_no_filter_is_an_overview(db_session, test_user):
    await _seed_lonavilla(db_session, test_user)
    result = await orchestrator.recommend_properties(db_session, RecommendPropertiesArgs(), test_user.id)

    assert len(result.options) == 20 and result.presentation == "overview"
    assert result.narrow_by == ["budget", "bedrooms", "amenities"]
    assert sum(t.count for t in result.tiers) == 20


async def test_the_narrowing_question_skips_what_the_guest_already_gave(db_session, test_user):
    await _seed_lonavilla(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session,
        RecommendPropertiesArgs(budget_amount=90000, budget_basis="per_night", required_amenities=["pool"]),
        test_user.id,
    )
    assert result.presentation == "overview"
    assert result.narrow_by == ["bedrooms"]


async def test_a_budget_range_still_decides_who_qualifies(db_session, test_user):
    await _seed_lonavilla(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session,
        RecommendPropertiesArgs(num_guests=20, budget_min=30000, budget_amount=45000, budget_basis="per_night", nights=1),
        test_user.id,
    )
    names = {card.spoken_name for card in result.options}
    assert names == {"Wisteria Way", "Nirvi", "Sun View", "Ohana Escapes", "Pearl White"}
    assert result.presentation == "tiers" and result.price_band is None  # an explicit range is never banded


async def test_a_single_stated_figure_still_speaks_only_the_tight_band_around_it(db_session, test_user):
    """The price band (R10/R11) is a separate decision from the count cap: a guest who names ONE figure hears the
    options that sit together near it. What changed is that every option in the band is now spoken (it was two)."""
    await _seed_lonavilla(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session,
        RecommendPropertiesArgs(num_guests=20, budget_amount=40000, budget_basis="per_night", nights=1),
        test_user.id,
    )
    assert result.price_band is not None
    assert {card.spoken_name for card in result.options} == {"Nirvi", "Sun View", "Ohana Escapes"}
    assert len(result.options) == result.price_band.in_band


async def test_hitting_the_candidate_ceiling_is_flagged_not_silent(db_session, test_user, monkeypatch):
    await _seed_lonavilla(db_session, test_user)
    monkeypatch.setattr(orchestrator, "_CANDIDATE_CEILING", 6)

    result = await orchestrator.recommend_properties(db_session, RecommendPropertiesArgs(), test_user.id)

    assert len(result.options) == 6
    assert result.candidates_truncated is True
    assert "Do not say this is every property the host has" in render_recommendation_text(result)


async def test_near_budget_alternatives_still_only_top_up_a_short_list(db_session, test_user):
    await _seed_lonavilla(db_session, test_user)
    result = await orchestrator.recommend_properties(
        db_session,
        RecommendPropertiesArgs(budget_amount=19500, budget_basis="per_night", nights=1),
        test_user.id,
    )
    assert [card.spoken_name for card in result.options] == ["The Top"]
    assert len(result.options) + len(result.near_budget) <= 3


# ---------------------------------------------------------------- the voice tool: state, property_ids, options_not_spoken


class _FakeParams:
    def __init__(self):
        self.result = None

    async def result_callback(self, result):
        self.result = result.get("result", result.get("message")) if isinstance(result, dict) else result


async def test_the_tool_remembers_every_option_and_marks_which_ones_the_overview_names(db_session, test_user):
    await _seed_lonavilla(db_session, test_user)
    state = ConversationState()
    tools = build_voice_tools(call_session_id=None, property_id=None, host_user_id=test_user.id, conversation_state=state)
    recommend = next(t for t in tools if t.__name__ == "recommend_properties")

    params = _FakeParams()
    await recommend(params)

    shown = state.recommendations_shown
    assert len(shown) == 20
    assert {o["property_id"] for o in shown} == _ids_in(params.result), "every option carries a property_id for follow-ups"
    aloud = [o for o in shown if o["name_aloud"]]
    assert len(aloud) == sum(min(OVERVIEW_NAMES_PER_TIER, tier_size) for tier_size in (10, 8, 2))
    assert all(o["price"] for o in shown)
    # a follow-up such as "something cheaper" resolves from everything returned
    assert state.resolve_cheaper_budget() == pytest.approx(min(o["price"] for o in shown) * 0.8)


async def test_a_short_list_marks_every_option_as_named_aloud(db_session, test_user):
    await _seed_lonavilla(db_session, test_user)
    state = ConversationState()
    tools = build_voice_tools(call_session_id=None, property_id=None, host_user_id=test_user.id, conversation_state=state)
    recommend = next(t for t in tools if t.__name__ == "recommend_properties")

    await recommend(_FakeParams(), num_guests=45)

    assert {o["name"] for o in state.recommendations_shown} == {"Casa White", "Younity Villa"}
    assert all(o["name_aloud"] for o in state.recommendations_shown)
