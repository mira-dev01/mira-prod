"""price_tiers.py: the code, not the model, decides where one price tier ends and the next begins."""

import pytest

from app.services.property.price_tiers import (
    MAX_TIERS,
    MIN_PER_TIER,
    OVERVIEW_NAMES_PER_TIER,
    PLAIN_LIST_MAX_OPTIONS,
    TIER_LIST_MAX_OPTIONS,
    build_price_tiers,
    presentation_mode,
    same_price_groups,
    spoken_amount,
    spoken_range,
)


def _items(prices):
    return [(f"p{i}", price) for i, price in enumerate(prices)]


def _check_invariants(items, tiers):
    """What must hold for ANY input: every property exactly once, in ascending price order, within the tier
    limits, ranges that do not overlap, and equal prices never split across tiers."""
    keys = [key for tier in tiers for key in tier.keys]
    assert sorted(keys) == sorted(key for key, _ in items)
    price_of = dict(items)
    flat = [price_of[key] for key in keys]
    assert flat == sorted(flat)
    assert len(tiers) <= MAX_TIERS
    assert [t.position for t in tiers] == list(range(1, len(tiers) + 1))
    for tier in tiers:
        assert tier.count == len(tier.keys) >= 1
        assert tier.low == min(price_of[k] for k in tier.keys)
        assert tier.high == max(price_of[k] for k in tier.keys)
    for lower, upper in zip(tiers, tiers[1:]):
        assert lower.high < upper.low, "a price must never sit in two tiers"
    if len(items) >= MIN_PER_TIER * 2:
        assert all(t.count >= MIN_PER_TIER for t in tiers)


def test_the_thresholds_are_the_named_constants():
    assert (PLAIN_LIST_MAX_OPTIONS, TIER_LIST_MAX_OPTIONS) == (4, 10)
    assert (MAX_TIERS, MIN_PER_TIER, OVERVIEW_NAMES_PER_TIER) == (3, 2, 3)


@pytest.mark.parametrize(
    "count, mode",
    [(0, "list"), (1, "list"), (4, "list"), (5, "tiers"), (8, "tiers"), (10, "tiers"), (11, "overview"), (20, "overview")],
)
def test_presentation_mode_boundaries(count, mode):
    assert presentation_mode(count) == mode


def test_no_items_no_tiers():
    assert build_price_tiers([]) == []


@pytest.mark.parametrize("prices", [[5000], [5000, 9000], [5000, 7000, 9000]])
def test_two_or_three_properties_are_one_tier(prices):
    # Two per tier at the least: fewer than four properties cannot make two tiers.
    items = _items(prices)
    tiers = build_price_tiers(items)
    assert len(tiers) == 1 and tiers[0].count == len(prices)
    assert (tiers[0].low, tiers[0].high) == (min(prices), max(prices))
    _check_invariants(items, tiers)


def test_four_properties_split_in_two_at_the_big_gap():
    items = _items([5000, 5100, 9000, 9100])
    tiers = build_price_tiers(items)
    assert [t.keys for t in tiers] == [("p0", "p1"), ("p2", "p3")]
    assert [(t.low, t.high) for t in tiers] == [(5000, 5100), (9000, 9100)]
    assert [t.label for t in tiers] == ["lower end", "higher end"]
    _check_invariants(items, tiers)


def test_four_evenly_spaced_properties_still_make_two_tiers_of_two():
    items = _items([1000, 2000, 3000, 4000])
    assert [t.count for t in build_price_tiers(items)] == [2, 2]


def test_five_properties_cut_at_the_largest_gap_with_two_per_tier():
    items = _items([5000, 5100, 5200, 9000, 9100])
    tiers = build_price_tiers(items)
    assert [t.count for t in tiers] == [3, 2]
    _check_invariants(items, tiers)


def test_five_properties_never_leave_a_tier_of_one():
    # The biggest gap is after the first property, but a one-property tier is not allowed.
    items = _items([1000, 9000, 9100, 9200, 9300])
    tiers = build_price_tiers(items)
    assert all(t.count >= MIN_PER_TIER for t in tiers)
    _check_invariants(items, tiers)


def test_the_lonavala_demo_prices_make_three_tiers():
    # The 8 villas that sleep 20+: 32,330 / 38,160 x2 / 39,220 / 40,280 / 49,820 / 72,080 / 84,800.
    prices = [32330, 38160, 38160, 39220, 40280, 49820, 72080, 84800]
    items = _items(prices)
    tiers = build_price_tiers(items)
    assert [(t.low, t.high, t.count) for t in tiers] == [(32330, 38160, 3), (39220, 49820, 3), (72080, 84800, 2)]
    assert [t.label for t in tiers] == ["lower end", "slightly higher", "higher end"]
    _check_invariants(items, tiers)


def test_twelve_properties_in_three_clusters_make_those_three_tiers():
    prices = [10, 11, 12, 13, 30, 31, 32, 33, 70, 71, 72, 73]
    items = _items(prices)
    tiers = build_price_tiers(items)
    assert [t.keys for t in tiers] == [tuple(f"p{i}" for i in range(a, a + 4)) for a in (0, 4, 8)]
    _check_invariants(items, tiers)


def test_twenty_properties_make_three_tiers_in_order():
    prices = [19080 + 1000 * i + (i * i) * 37 for i in range(20)]
    items = _items(prices)
    tiers = build_price_tiers(items)
    assert len(tiers) == 3
    assert sum(t.count for t in tiers) == 20
    _check_invariants(items, tiers)


def test_input_order_does_not_matter_only_price_does():
    prices = [84800, 32330, 49820, 38160, 72080, 38160, 40280, 39220]
    shuffled = _items(prices)
    tiers = build_price_tiers(shuffled)
    assert [(t.low, t.high, t.count) for t in tiers] == [(32330, 38160, 3), (39220, 49820, 3), (72080, 84800, 2)]
    _check_invariants(shuffled, tiers)


def test_all_the_same_price_is_one_tier():
    items = _items([38160] * 6)
    tiers = build_price_tiers(items)
    assert len(tiers) == 1 and tiers[0].count == 6
    assert tiers[0].low == tiers[0].high == 38160
    assert tiers[0].label == "all in one price range"


def test_two_clusters_never_straddle_the_big_gap():
    prices = [5000, 5100, 5200, 5300, 9000, 9100, 9200, 9300]
    items = _items(prices)
    tiers = build_price_tiers(items)
    for tier in tiers:
        assert not (tier.low <= 5300 and tier.high >= 9000), "a tier must not span the biggest gap"
    _check_invariants(items, tiers)


def test_two_clusters_of_two_are_exactly_two_tiers():
    items = _items([5000, 5100, 9000, 9100])
    assert [t.count for t in build_price_tiers(items)] == [2, 2]


def test_one_outlier_lands_in_the_top_tier():
    prices = [5000, 5100, 5200, 5300, 5400, 5500, 90000]
    items = _items(prices)
    tiers = build_price_tiers(items)
    assert tiers[-1].keys[-1] == "p6" and tiers[-1].high == 90000
    assert all(t.count >= MIN_PER_TIER for t in tiers)
    _check_invariants(items, tiers)


def test_tied_prices_are_never_split_across_tiers():
    prices = [100, 100, 100, 200, 200, 200, 300, 300, 300]
    items = _items(prices)
    tiers = build_price_tiers(items)
    assert [(t.low, t.high, t.count) for t in tiers] == [(100, 100, 3), (200, 200, 3), (300, 300, 3)]
    _check_invariants(items, tiers)


def test_a_tie_at_the_only_possible_cut_gives_one_tier():
    # [1, 1, 1, 2]: the only cut with two on each side is between 1 and 1 -- a tie, so no cut.
    items = _items([1, 1, 1, 2])
    tiers = build_price_tiers(items)
    assert len(tiers) == 1


def test_tiers_are_deterministic():
    items = _items([32330, 38160, 38160, 39220, 40280, 49820, 72080, 84800])
    assert build_price_tiers(items) == build_price_tiers(list(items))


def test_each_tier_lists_its_property_ids_in_ascending_price_order():
    items = [("expensive", 90000), ("cheap", 1000), ("cheap2", 1100), ("mid", 5000), ("mid2", 5100), ("hi", 9000)]
    tiers = build_price_tiers(items)
    assert tiers[0].keys[:2] == ("cheap", "cheap2")
    assert tiers[-1].keys[-1] == "expensive"


def test_same_price_groups_merge_equal_prices_only():
    items = [("a", 32330), ("b", 38160), ("c", 38160), ("d", 39220)]
    assert same_price_groups(items) == [["a"], ["b", "c"], ["d"]]


def test_same_price_groups_keep_input_order_inside_a_group():
    items = [("z", 5000), ("a", 5000)]
    assert same_price_groups(items) == [["z", "a"]]


@pytest.mark.parametrize(
    "amount, spoken",
    [(32330, 32000), (38160, 38000), (84800, 85000), (19080, 19000), (5830, 5800), (2100, 2100), (9999, 10000)],
)
def test_spoken_amount_rounds_the_way_a_person_says_it(amount, spoken):
    assert spoken_amount(amount) == spoken


def test_spoken_range_phrases():
    assert spoken_range(32330, 38160) == "about ₹32,000 to ₹38,000"
    assert spoken_range(38160, 38300) == "around ₹38,000"
