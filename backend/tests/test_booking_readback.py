"""Readback before booking: built in code from the stored quote; the booking step needs a clear yes on the next turn."""

import pytest

from app.voice import booking_readback as rb

QUOTE = {
    "property_name": "Sunrise Villa",
    "check_in": "2026-12-20",
    "check_out": "2026-12-23",
    "nights": 3,
    "num_guests": 4,
    "total": 27000.0,
    "advance": 8100,
    "balance": 18900,
    "is_estimate": False,
    "stay_scope": None,
    "rooms": None,
}


def test_readback_states_everything_from_the_stored_quote():
    sentence = rb.build_readback(QUOTE)
    assert sentence == (
        "Just to confirm: Sunrise Villa, check-in 20 December, check-out 23 December, 3 nights, 4 guests, "
        "total ₹27,000, an advance of ₹8,100 and a balance of ₹18,900. Is that correct?"
    )
    assert rb.money_in(sentence) == [8100.0, 18900.0, 27000.0]


def test_readback_for_a_room_booking_names_the_room_type():
    sentence = rb.build_readback({**QUOTE, "stay_scope": "rooms", "rooms": 2, "advance": None, "balance": None})
    assert "2 rooms at Sunrise Villa" in sentence and "advance" not in sentence


def test_readback_never_states_an_estimate_as_a_price():
    sentence = rb.build_readback({**QUOTE, "is_estimate": True})
    assert "₹" not in sentence and "confirmed by the host" in sentence


def test_no_quote_no_readback():
    assert rb.build_readback(None) is None
    assert rb.build_readback({}) is None


@pytest.mark.parametrize(
    "text",
    ["yes", "Yes.", "yeah", "correct", "that's correct", "haan", "haan ji", "Haan, ji.", "theek hai", "thik hai", "confirm",
     "yes please confirm", "हाँ", "हां जी", "ठीक है", "bilkul sahi hai"],
)
def test_clear_yes(text):
    assert rb.is_clear_yes(text)


@pytest.mark.parametrize(
    "text",
    ["no", "nahi", "yes but make it three nights", "haan lekin dates change karo", "wait", "hmm", "what is the total",
     "theek hai but can you reduce the price", "", None, "yes yes yes yes yes yes yes"],
)
def test_not_a_clear_yes(text):
    assert not rb.is_clear_yes(text)


def test_first_call_is_refused_and_issues_the_readback():
    gate = rb.ReadbackGate()
    decision = rb.evaluate(gate, QUOTE, turn_index=5, last_guest_text="book it")
    assert not decision.allowed and decision.reason == "readback_issued"
    assert decision.sentence == rb.build_readback(QUOTE)
    assert decision.sentence in decision.text


def test_readback_then_yes_goes_ahead():
    gate = rb.ReadbackGate()
    rb.evaluate(gate, QUOTE, 5, "book it")
    assert rb.evaluate(gate, QUOTE, 6, "haan ji").allowed
    assert rb.evaluate(gate, QUOTE, 6, "haan ji").allowed  # a retry of the same booking step is still fine


def test_the_same_turn_is_not_an_answer():
    gate = rb.ReadbackGate()
    rb.evaluate(gate, QUOTE, 5, "book it")
    decision = rb.evaluate(gate, QUOTE, 5, "book it")
    assert not decision.allowed and decision.reason == "awaiting_guest"


def test_readback_then_no_is_refused_and_needs_a_fresh_readback():
    gate = rb.ReadbackGate()
    rb.evaluate(gate, QUOTE, 5, "book it")
    refused = rb.evaluate(gate, QUOTE, 6, "no, that's wrong")
    assert not refused.allowed and refused.reason == "not_confirmed" and "get_pricing" in refused.text
    fresh = rb.evaluate(gate, QUOTE, 6, "no, that's wrong")
    assert not fresh.allowed and fresh.reason == "readback_issued"
    assert rb.evaluate(gate, QUOTE, 7, "yes").allowed


def test_a_changed_quote_gets_a_fresh_readback_even_after_a_yes_to_the_old_one():
    gate = rb.ReadbackGate()
    rb.evaluate(gate, QUOTE, 5, "book it")
    changed = {**QUOTE, "check_out": "2026-12-24", "nights": 4, "total": 36000.0, "advance": 10800, "balance": 25200}
    decision = rb.evaluate(gate, changed, 6, "yes")
    assert not decision.allowed and decision.reason == "readback_issued"
    assert "24 December" in decision.sentence and "₹36,000" in decision.sentence
    assert rb.evaluate(gate, changed, 7, "yes").allowed


def test_a_yes_to_a_quote_that_changed_in_between_is_not_a_yes_to_the_new_one():
    gate = rb.ReadbackGate()
    rb.evaluate(gate, QUOTE, 5, "book it")
    changed = {**QUOTE, "total": 25000.0, "advance": 7500, "balance": 17500}  # e.g. a negotiated price
    assert not rb.evaluate(gate, changed, 6, "yes").allowed


def test_a_yes_a_turn_late_is_stale():
    gate = rb.ReadbackGate()
    rb.evaluate(gate, QUOTE, 5, "book it")
    decision = rb.evaluate(gate, QUOTE, 7, "yes")
    assert not decision.allowed and decision.reason == "stale"


def test_no_quote_is_refused_without_issuing_anything():
    gate = rb.ReadbackGate()
    decision = rb.evaluate(gate, None, 1, "yes")
    assert not decision.allowed and decision.reason == "no_quote" and decision.sentence is None


@pytest.mark.parametrize(
    "reply",
    ["okay", "ok go ahead", "sure", "please proceed", "kar dijiye", "kar do", "hmm yes", "alright", "चलेगा", "ओके", "कर दीजिए"],
)
def test_ordinary_ways_of_saying_yes_after_the_readback_count(reply):
    assert rb.is_clear_yes(reply)


@pytest.mark.parametrize(
    "reply",
    ["I'm not sure", "not sure okay", "don't proceed", "ok but make it 4 guests", "mat karo", "maybe later", "ok wait", "okay no"],
)
def test_a_hesitation_or_a_change_is_never_a_yes(reply):
    assert not rb.is_clear_yes(reply)
