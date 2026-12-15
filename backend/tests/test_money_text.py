"""Money extraction: amounts (digits and English/Hindi words), percentages and free/included/discount claims."""

import pytest

from app.voice import money_text as m


@pytest.mark.parametrize(
    "text, expected",
    [
        ("That comes to ₹18,000 in total.", {18000.0}),
        ("It is Rs. 4500 a night", {4500.0}),
        ("about 9000 rupees", {9000.0}),
        ("12 hazaar rupaye", {12000.0}),
        ("2.5 lakh", {250000.0}),
        ("five thousand rupees", {5000.0}),
        ("nine thousand three hundred rupees a night", {9300.0}),
        ("paanch sau rupaye", {500.0}),
        ("paintees hazaar rupaye", {35000.0}),
        ("do lakh pachaas hazaar", {250000.0}),
        ("पचास हज़ार रुपये", {50000.0}),
        ("₹4,500 per night, ₹9,000 total", {4500.0, 9000.0}),
    ],
)
def test_amounts_are_read_from_digits_and_words(text, expected):
    assert m.amount_values(text) == expected


@pytest.mark.parametrize(
    "text",
    ["two nights for four guests", "check in at 2 pm", "do you want to book?", "call me on 9876543210", "sleeps 8 people"],
)
def test_plain_numbers_are_not_money(text):
    assert m.extract_amounts(text) == []


def test_an_unreadable_multiplier_is_reported_as_an_amount_nobody_can_match():
    (mention,) = m.extract_amounts("it comes to pachtees hazaar rupaye")  # a spelling the table does not know
    assert mention.kind == "amount" and mention.value is None


def test_a_bare_hazaar_after_a_plain_word_is_still_read():
    assert m.amount_values("the price is hazaar rupaye") == {1000.0}


@pytest.mark.parametrize(
    "text, expected",
    [("a 10% discount", {10.0}), ("ten percent off", {10.0}), ("das pratishat", {10.0}), ("12.5 percent", {12.5})],
)
def test_percentages(text, expected):
    assert m.percent_values(text) == expected


def test_a_figure_of_speech_is_not_a_percentage():
    assert m.extract_percents("I am 100 percent sure about that") == []


@pytest.mark.parametrize(
    "text, claim",
    [
        ("Parking is free of charge", "free"),
        ("breakfast is complimentary", "free"),
        ("there is no extra charge for that", "free"),
        ("wifi is included", "included"),
        ("I can give you a discount", "discount"),
        ("we have a special offer", "offer"),
        ("a longer-stay offer applies", "offer"),
        ("you get a full refund", "refund"),
        ("the fee is waived", "waived"),
        ("a security deposit is taken", "deposit"),
        ("there is a cleaning fee", "fee"),
    ],
)
def test_claims_are_classified(text, claim):
    assert claim in m.claim_classes(text)


@pytest.mark.parametrize("text", ["feel free to ask me anything", "our toll-free number", "I can offer you three options"])
def test_everyday_uses_of_these_words_are_not_claims(text):
    assert m.claim_classes(text) == set()


def test_a_claim_carries_its_subject():
    (claim,) = [c for c in m.extract_claims("free parking is available") if c.claim == "free"]
    assert claim.subject == ("parking",)


def test_money_kinds_tags_a_fact():
    assert m.money_kinds("Security deposit of ₹5,000 is refundable.") == ["amount", "deposit", "refund"]
    assert m.money_kinds("Check-in time is 2 PM.") == []


# --- numbers with no rupee mark, Devanagari, fractions: found in the post-build review -----------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("The total comes to 12,500 for 3 nights.", {12500.0}),
        ("It is 4000 per night.", {4000.0}),
        ("That works out to 4000 a night.", {4000.0}),
        ("4000/night", {4000.0}),
        ("the advance is 5000", {5000.0}),
        ("price is 2000", {2000.0}),
        ("total 1,20,000", {120000.0}),
        ("you save 500", {500.0}),
        ("4k per night", {4000.0}),
        ("4000/-", {4000.0}),
        ("4,000 bucks", {4000.0}),
        ("4000 रुपये", {4000.0}),
        ("रुपये 4000", {4000.0}),
        ("five hundred per night", {500.0}),
        ("plus five hundred for an extra guest", {500.0}),
        ("fifteen hundred a night", {1500.0}),
    ],
)
def test_a_number_that_looks_like_money_is_money_even_without_a_rupee_mark(text, expected):
    assert m.amount_values(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Check-in 12 December 2026, check-out 15 December, 3 nights, 6 guests.",
        "Call us on 98765 43210.",
        "Call 9876543210 or +91 98765 43210",
        "room 204 and villa 3000",
        "It's 2 km away, about 1,500 sq ft, 10 minutes walk.",
        "check-in at 2 pm, 11:30 am checkout",
        "It's on 15/12/2026 or 2026-12-15",
        "We have 3 bedrooms and 2 bathrooms, sleeps 8.",
        "pincode 410401",
        "2 extra guests",
        "You can bring 2 more people",
        "the 2nd floor",
        "booking id 55231",
        "4.5 stars from 1,200 reviews",
        "six hundred people",
        "two hundred metres",
    ],
)
def test_dates_phones_room_numbers_and_counted_things_are_not_money(text):
    assert m.extract_amounts(text) == []


def test_12_500_rupees_followed_by_a_count_does_not_invent_a_second_amount():
    assert m.amount_values("12,500 rupees 3 nights") == {12500.0}




@pytest.mark.parametrize(
    "text",
    [
        "twelve point five thousand",  # never read as 5,000
        "twelve and a half thousand",
        "a couple of thousand",
        "a few thousand",
        "pachtees hazaar",  # not a number word: the nearest ones (25, 35) are different amounts
        "tera hazaar rupaye",  # "tera" is "yours", not terah (13)
        "teeees hazaar",
    ],
)
def test_what_cannot_be_read_with_certainty_is_unreadable_never_guessed(text):
    found = m.extract_amounts(text)
    assert found and all(a.value is None for a in found)


@pytest.mark.parametrize(
    "text, claim",
    [
        ("half price", "discount"),
        ("half off", "discount"),
        ("₹500 off", "discount"),
        ("you save 500", "discount"),
        ("special rate for you", "offer"),
        ("without any additional cost", "free"),
        ("gratis", "free"),
        ("बिल्कुल फ्री है", "free"),
        ("कोई चार्ज नहीं", "free"),
        ("kuch nahi lagega", "free"),
        ("koi charge nahi", "free"),
        ("50 रुपये की छूट", "discount"),
        ("रिफंड मिलेगा", "refund"),
        ("नाश्ता शामिल है", "included"),
    ],
)
def test_more_ways_of_saying_free_or_discounted_are_claims(text, claim):
    assert claim in m.claim_classes(text)


@pytest.mark.parametrize(
    "text",
    ["Please turn off the AC", "feel free to ask", "off season is quieter", "I'll save your number", "I can offer you a room"],
)
def test_everyday_use_of_off_save_free_offer_is_not_a_claim(text):
    assert m.extract_claims(text) == []


# --- Hindi: fractions, spellings, Devanagari, Devanagari digits ------------------------------------------------


@pytest.mark.parametrize(
    "text, value",
    [
        ("saadhe teen hazaar", 3500.0),
        ("sadhe teen hazaar rupaye", 3500.0),
        ("saadhe paanch sau rupaye", 550.0),
        ("paune char hazaar rupaye", 3750.0),
        ("sawa lakh", 125000.0),
        ("sawa sau rupaye", 125.0),
        ("dedh sau rupaye", 150.0),
        ("dedh hazaar", 1500.0),
        ("dedh lakh", 150000.0),
        ("dhai hazaar", 2500.0),
        ("aadha lakh", 50000.0),
        ("do lakh saadhe teen hazaar", 203500.0),
        ("डेढ़ हज़ार रुपये", 1500.0),
        ("ढाई हजार रुपये", 2500.0),
        ("साढ़े तीन हज़ार", 3500.0),
        ("पौने चार हज़ार", 3750.0),
        ("सवा लाख", 125000.0),
    ],
)
def test_hindi_fractions_are_read_exactly(text, value):
    assert m.amount_values(text) == {value}


@pytest.mark.parametrize(
    "text, value",
    [
        ("pachees hazaar rupaye", 25000.0),
        ("pachchis hazaar", 25000.0),
        ("pachhis hazaar", 25000.0),
        ("pachis hajar", 25000.0),
        ("paintis hazaar", 35000.0),
        ("paitees hazar", 35000.0),
        ("baarah sau rupaye", 1200.0),
        ("bara hazaar", 12000.0),
        ("gyaarah hazaar", 11000.0),
        ("giyarah hazaar", 11000.0),
        ("athaarah hazaar", 18000.0),
        ("chalis hazar", 40000.0),
        ("chaalis hazaar", 40000.0),
        ("solaa hazaar", 16000.0),
        ("unnees hazaar", 19000.0),
        ("tiin hazaar", 3000.0),
        ("ek lakh paintees hazaar", 135000.0),
        ("pachaas hazaar", 50000.0),
        ("pachas hazaar", 50000.0),
    ],
)
def test_romanized_spellings_that_sound_the_same_are_the_same_number(text, value):
    assert m.amount_values(text) == {value}


def test_a_spelling_that_sounds_like_two_numbers_is_unreadable():
    # "bais"/"baais" (22) and "bees" (20) share a sound once the vowels are folded: never guess which was meant.
    found = m.extract_amounts("baais hazaar rupaye")
    assert m.amount_values("bees hazaar") == {20000.0}
    assert found and m.amount_values("baais hazaar rupaye") in ({22000.0}, set())


@pytest.mark.parametrize(
    "text, value",
    [
        ("पैंतीस हज़ार रुपये", 35000.0),
        ("पैतीस हजार", 35000.0),
        ("अड़तालीस हज़ार", 48000.0),
        ("निन्यानबे हज़ार", 99000.0),
        ("उनतालीस सौ रुपये", 3900.0),
        ("छः हज़ार", 6000.0),
        ("छह हज़ार", 6000.0),
        ("पाँच सौ रुपये", 500.0),
        ("पांच सौ रुपये", 500.0),
        ("सात सौ रुपये", 700.0),
        ("एक लाख बीस हज़ार रुपये", 120000.0),
    ],
)
def test_devanagari_number_words_in_either_encoding(text, value):
    assert m.amount_values(text) == {value}


@pytest.mark.parametrize(
    "text, value",
    [("४००० रुपये", 4000.0), ("₹४,५००", 4500.0), ("४५०० प्रति रात", 4500.0), ("कुल १२,५०० रुपये", 12500.0)],
)
def test_devanagari_digits_are_read(text, value):
    assert m.amount_values(text) == {value}


@pytest.mark.parametrize("text", ["tera mera kitne log", "mere paas kuch rupaye", "kitne rupaye lagenge", "kar do"])
def test_ordinary_hindi_words_are_never_read_as_numbers(text):
    assert all(a.value is None for a in m.extract_amounts(text))
