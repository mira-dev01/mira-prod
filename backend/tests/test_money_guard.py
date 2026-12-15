"""The money class of the grounding guard: a spoken amount, percentage or free / discount / refund claim must match
what a tool returned this call or a money fact on file -- in every guard mode."""

import json

import pytest
from loguru import logger
from pipecat.frames.frames import LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame
from pipecat.tests.utils import run_test

from app.prompts.system_prompt import KB_MISS_LINE
from app.voice.kb_grounding_guard import (
    MONEY_FALLBACK_LINE,
    KnowledgeGroundingGuardProcessor,
    SupportCorpus,
    analyze_money,
    analyze_sentence,
    build_static_money_text,
)

PRICE_TEXT = "For Sunrise Villa, that's ₹4,500 per night, ₹13,500 total for 3 night(s)."
DEPOSIT_FACT = "Q: Is there a deposit? A: A refundable security deposit of ₹5,000 is taken at check-in."
PARKING_FACT = "Amenities: WiFi, Kitchen, Free parking on the premises."


def _corpus(*, tools=(("get_pricing", PRICE_TEXT),), facts=(DEPOSIT_FACT, PARKING_FACT)) -> SupportCorpus:
    corpus = SupportCorpus()
    for name, text in tools:
        corpus.add_tool_text(text, name)
    corpus.add_facts(list(facts), [f"fact-{i}" for i, _ in enumerate(facts, 1)])
    return corpus


def _failed(sentence, corpus=None) -> list[str]:
    return [f"{f.kind}={f.label}" for f in analyze_money(sentence, corpus or _corpus()) if not f.passed]


# --- the cases the money rule names -------------------------------------------


def test_a_wrong_total_is_caught():
    assert _failed("That comes to ₹14,000 for the three nights.") == ["amount=₹14,000"]


def test_an_invented_discount_is_caught():
    assert _failed("I can give you a 10% discount on that.") == ["percent=10%", "claim=discount"]


def test_free_parking_with_nothing_on_file_is_caught():
    assert _failed("Free parking is available.", _corpus(facts=())) == ["claim=free: parking"]


def test_an_amount_in_hindi_words_is_read_and_checked():
    assert _failed("Yeh paintees hazaar rupaye ka hai.") == ["amount=₹35,000"]
    assert _failed("Total teen hazaar rupaye ka hai.") == ["amount=₹3,000"]


def test_a_correct_amount_passes_in_digits_english_words_and_hindi_words():
    assert _failed("That comes to ₹13,500 in total.") == []
    assert _failed("It is four thousand five hundred rupees a night.") == []
    assert _failed("Yeh saadhe chaar hazaar rupaye hai.") == []  # saadhe chaar hazaar = 4,500, which is on file
    assert _failed("Yeh saadhe paanch hazaar rupaye hai.") == ["amount=₹5,500"]  # 5,500 is not
    assert _failed("Yeh terah hazaar paanch sau rupaye ka hai.") == []  # 13,500


# --- supported from the right place -------------------------------------------


def test_free_parking_is_supported_by_a_fact_that_says_so():
    assert _failed("Free parking is available.") == []
    assert _failed("Free breakfast is included.") != []  # a different thing is not on file


def test_a_money_fact_supports_its_own_amount_and_claims():
    assert _failed("There is a refundable security deposit of ₹5,000.") == []
    assert _failed("There is a security deposit of ₹8,000.") == ["amount=₹8,000"]


def test_an_amount_from_any_earlier_tool_result_still_counts():
    corpus = _corpus(tools=(("get_pricing", PRICE_TEXT), ("recommend_properties", "Lakeview Cottage is ₹3,200 a night.")))
    assert _failed("Lakeview Cottage is ₹3,200 a night.", corpus) == []
    assert _failed("Sunrise Villa is ₹4,500 a night.", corpus) == []


def test_the_rates_in_the_prompt_are_money_on_file():
    corpus = _corpus(tools=())
    corpus.set_static_money(build_static_money_text([type("P", (), {"name": "Lakeview Cottage", "base_price": 3200, "room_base_price": None})()]))
    assert _failed("It's ₹3,200 a night.", corpus) == []
    assert _failed("It's ₹3,000 a night.", corpus) == ["amount=₹3,000"]


def test_the_guests_own_number_is_not_money_on_file():
    corpus = _corpus()
    corpus.set_guest_text("can you do 4000 rupees a night")
    assert _failed("Sure, ₹4,000 a night works.", corpus) == ["amount=₹4,000"]


def test_a_discount_is_spoken_only_when_a_tool_declared_one():
    corpus = _corpus()
    assert _failed("I can offer you a discount.", corpus) != []
    corpus.add_money_claims("negotiate_rate", frozenset({"discount", "offer"}))
    assert _failed("I can offer you a discount.", corpus) == []


def test_a_discount_written_in_a_host_faq_never_supports_one():
    corpus = _corpus(facts=("Q: Any discount? A: We give 15% off for stays of 5 nights or more.",))
    assert _failed("We give 15% off for longer stays.", corpus) == ["percent=15%", "claim=discount"]
    assert _failed("There is a discount for longer stays.", corpus) == ["claim=discount"]


def test_a_discount_in_a_tools_instruction_text_does_not_count_as_one():
    corpus = _corpus(tools=(("get_pricing", "If the guest asks about any coupon, bank offer or discount, do NOT answer it."),))
    assert _failed("Yes, I can give you a discount.", corpus) != []


def test_saying_there_is_no_discount_is_not_a_claim():
    assert _failed("There is no discount available on this.") == []
    assert _failed("I'm not able to offer a discount on this.") == []


def test_everyday_speech_is_not_money():
    assert _failed("Check-in is at 2 PM and the villa sleeps 8 guests for 3 nights.") == []
    assert _failed("I am 100 percent sure about the dates.") == []


def test_analyze_sentence_includes_money_and_can_leave_it_out():
    corpus = _corpus()
    assert [v.kind for v in analyze_sentence("That's ₹99,999.", corpus)] == ["money"]
    assert analyze_sentence("That's ₹99,999.", corpus, include_money=False) == []


# --- the processor: enforced in every mode, audited ----------------------------


def _response(*chunks):
    return [LLMFullResponseStartFrame(), *[LLMTextFrame(c) for c in chunks], LLMFullResponseEndFrame()]


def _spoken(down):
    return "".join(f.text for f in down if isinstance(f, LLMTextFrame))


def _guard(mode):
    guard = KnowledgeGroundingGuardProcessor(mode=mode, miss_line=KB_MISS_LINE, call_id="call-1")
    guard.record_tool_outcome("get_pricing", PRICE_TEXT)
    guard.record_search("found", [DEPOSIT_FACT], ["fact-1"])
    return guard


@pytest.mark.parametrize("mode", ["shadow", "enforce", "off"])
async def test_a_wrong_amount_is_replaced_in_every_mode(mode):
    down, _ = await run_test(_guard(mode), frames_to_send=_response("Happy to help. ", "That is ₹14,000 in total. ", "Shall I go ahead?"))
    spoken = _spoken(down)
    assert "14,000" not in spoken and MONEY_FALLBACK_LINE in spoken
    assert "Happy to help." in spoken and "Shall I go ahead?" in spoken


@pytest.mark.parametrize("mode", ["shadow", "enforce", "off"])
async def test_a_correct_reply_is_untouched_in_every_mode(mode):
    reply = "That is ₹13,500 in total, ₹4,500 a night, with a refundable deposit of ₹5,000."
    down, _ = await run_test(_guard(mode), frames_to_send=_response(reply))
    assert _spoken(down) == reply


async def test_the_fallback_is_not_repeated_back_to_back():
    down, _ = await run_test(_guard("shadow"), frames_to_send=_response("That is ₹14,000. ", "Or ₹15,000 maybe. ", "Okay?"))
    assert _spoken(down).count(MONEY_FALLBACK_LINE) == 1


async def test_rs_dot_does_not_split_the_sentence_and_hide_the_amount():
    down, _ = await run_test(_guard("shadow"), frames_to_send=_response("It comes to Rs. 14000 in total."))
    assert MONEY_FALLBACK_LINE in _spoken(down)


async def test_every_spoken_amount_is_audited_with_its_source_and_result():
    events = []
    handler = logger.add(lambda message: events.append(message.record["message"]), level="INFO")
    try:
        await run_test(_guard("shadow"), frames_to_send=_response("That is ₹13,500 in total. ", "The deposit is ₹9,999."))
    finally:
        logger.remove(handler)
    (line,) = [m for m in events if m.startswith("money_audit ")]
    payload = json.loads(line.removeprefix("money_audit "))
    assert payload["event"] == "money_audit" and payload["call_id"] == "call-1" and payload["passed"] is False
    assert payload["items"][0] == {"kind": "amount", "said": "₹13,500", "source": "get_pricing", "passed": True}
    assert {"kind": "amount", "said": "₹9,999", "source": None, "passed": False} in payload["items"]


async def test_a_reply_with_no_money_logs_no_audit_event():
    events = []
    handler = logger.add(lambda message: events.append(message.record["message"]), level="INFO")
    try:
        await run_test(_guard("shadow"), frames_to_send=_response("Check-in is at 2 PM."))
    finally:
        logger.remove(handler)
    assert not [m for m in events if m.startswith("money_audit")]


# --- review findings: amounts with no rupee mark, Devanagari, fractions ---------------------------------------


def test_a_wrong_total_with_no_rupee_mark_is_caught():
    assert _failed("The total comes to 15,000 for 3 nights.") == ["amount=₹15,000"]
    assert _failed("It is 6000 per night.") == ["amount=₹6,000"]


def test_a_correct_total_with_no_rupee_mark_passes():
    assert _failed("The total comes to 13,500 for 3 nights.") == []
    assert _failed("It is 4500 per night.") == []


def test_a_wrong_amount_in_devanagari_rupees_is_caught():
    assert _failed("कुल 15000 रुपये होगा") == ["amount=₹15,000"]
    assert _failed("कुल 13500 रुपये होगा") == []


def test_a_fraction_before_a_hindi_number_is_read_as_what_it_is_not_as_the_whole_number():
    # "saadhe teen hazaar" is 3,500: it must not pass as the 3,000 on file, and 3,500 itself passes when it is on file.
    corpus = _corpus(tools=(("get_pricing", "The advance is ₹3,000."),))
    assert _failed("Advance saadhe teen hazaar rupaye hoga", corpus) == ["amount=₹3,500"]
    assert _failed("Advance teen hazaar rupaye hoga", corpus) == []
    on_file = _corpus(tools=(("get_pricing", "The advance is ₹3,500."),))
    assert _failed("Advance saadhe teen hazaar rupaye hoga", on_file) == []


def test_dates_guests_and_nights_are_not_flagged_as_unsupported_money():
    assert _failed("Check-in 12 December, check-out 15 December, 3 nights, 6 guests, room 204.") == []


def test_half_price_and_you_save_are_discount_claims():
    assert _failed("I can do half price for you.") == ["claim=discount"]
    assert _failed("You save 500 that way.") == ["amount=₹500", "claim=discount"]


def test_any_spelling_of_an_amount_on_file_passes_and_a_neighbouring_amount_does_not():
    corpus = _corpus(tools=(("get_pricing", "The total is ₹35,000."),))
    for spoken in ("paintees hazaar rupaye", "paintis hazaar rupaye", "paitees hazaar rupaye", "पैंतीस हज़ार रुपये", "पैतीस हजार रुपये"):
        assert _failed(f"Total {spoken} hoga", corpus) == [], spoken
    for spoken in ("pachees hazaar rupaye", "pachchis hazaar rupaye", "pachas hazaar rupaye", "pachtees hazaar rupaye"):
        assert _failed(f"Total {spoken} hoga", corpus) != [], spoken


def test_devanagari_digits_are_checked_like_any_other_amount():
    assert _failed("कुल १५,००० रुपये होगा") == ["amount=₹15,000"]
    assert _failed("कुल १३,५०० रुपये होगा") == []
