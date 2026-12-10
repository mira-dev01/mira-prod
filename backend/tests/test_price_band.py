"""S1 (R10): the options spoken together sit in one tight band; the screenshot case from 2026-12-09."""

import pytest

from app.services.property import price_band
from app.services.property.price_band import choose_in_band, coerce_price_intent, spread_for


def _pick(prices, source, target=None, limit=3):
    chosen, band = choose_in_band(prices, lambda p: p, source, target, limit)
    return chosen, band


def test_the_spread_is_500_up_to_5000_and_ten_percent_above():
    assert spread_for(2100) == 500 and spread_for(5000) == 500
    assert spread_for(10000) == 1000 and spread_for(15800) == 1580


def test_cheap_with_no_figure_leads_with_the_cheapest_and_never_the_screenshot_prices():
    """The 2026-12-09 call: 15,800 / 2,100 / 10,750 were spoken for 'cheap'."""
    chosen, band = _pick([15800, 2100, 10750], "derived_cheap")
    assert chosen == [2100]
    assert band.source == "derived_cheap" and (band.floor, band.ceil) == (2100, 2600)
    assert 15800 not in chosen and 10750 not in chosen


def test_cheap_speaks_several_options_only_when_they_are_close_together():
    chosen, _ = _pick([2100, 2400, 2550, 2700, 9000], "derived_cheap")
    assert chosen == [2100, 2400, 2550]  # 2,700 is past the band; 9,000 far past it


def test_a_stated_ceiling_speaks_the_options_nearest_the_figure_not_the_cheapest():
    """After 'fifteen thousand' Mira offered 2,100 and 10,750: now only the ones nearest the figure."""
    chosen, band = _pick([2100, 10750, 14600, 14900], "stated_ceiling", 15000)
    assert chosen == [14900, 14600]
    assert band.source == "stated_ceiling" and band.ceil == 14900 and band.floor == 14900 - 1490


def test_around_a_figure_takes_options_either_side_nearest_first():
    chosen, band = _pick([2100, 2800, 3100, 3300, 4200], "stated_around", 3000, limit=2)
    assert chosen == [3100, 2800]
    assert band.floor == 2500 and band.ceil == 3500 and band.in_band == 3


def test_around_a_figure_nothing_is_near_centres_on_the_nearest_eligible_price():
    chosen, band = _pick([2000, 3900, 4100], "stated_around", 3000)
    assert chosen == [3900, 4100] and (band.floor, band.ceil) == (3400, 4400)


def test_premium_leads_with_the_priciest():
    chosen, band = _pick([2100, 9000, 15800, 15500], "derived_premium")
    assert chosen[0] == 15800 and 2100 not in chosen and band.source == "derived_premium"


def test_every_option_spoken_is_inside_the_reported_band():
    for source, target in [("derived_cheap", None), ("derived_premium", None), ("stated_ceiling", 9000), ("stated_around", 3000)]:
        chosen, band = _pick([1800, 2100, 2500, 2900, 3000, 3200, 8800, 9000, 12000], source, target)
        assert chosen and all(band.floor <= p <= band.ceil for p in chosen)


def test_a_candidate_with_no_price_is_never_banded_and_no_prices_means_no_band():
    chosen, band = _pick([0, 2100, -5], "derived_cheap")
    assert chosen == [2100] and band is not None
    chosen, band = _pick([0, 0], "derived_cheap")
    assert chosen == [0, 0] and band is None
    assert _pick([], "derived_cheap") == ([], None)


def test_limit_and_stable_order():
    chosen, _ = _pick([2100, 2100, 2100, 2100], "derived_cheap", limit=3)
    assert chosen == [2100, 2100, 2100]


@pytest.mark.parametrize("word,expected", [("cheap", "cheap"), (" Sasta ", "cheap"), ("low-budget", "cheap"),
                                           ("premium", "premium"), ("Luxury", "premium"), ("", None),
                                           ("mid", None), (None, None), (5, None)])
def test_the_price_intent_arg_is_coerced_never_raised(word, expected):
    assert coerce_price_intent(word) == expected


def test_the_defaults_are_named_constants_not_magic_numbers():
    assert (price_band.BAND_SPREAD_FLAT, price_band.BAND_FLAT_LIMIT, price_band.BAND_SPREAD_PCT) == (500.0, 5000.0, 0.10)
