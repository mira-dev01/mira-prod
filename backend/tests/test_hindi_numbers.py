"""Hindi number words: spellings, Devanagari folding, digits and fractions (app/voice/hindi_numbers.py)."""

import pytest

from app.voice import hindi_numbers as hn
from app.voice.money_text import _LEXICON


@pytest.mark.parametrize("a, b", [("हज़ार", "हजार"), ("हज़ार", "हजार"), ("पाँच", "पांच"), ("डेढ़", "डेढ"), ("साढ़े", "साढे")])
def test_devanagari_spellings_fold_to_one_form(a, b):
    assert hn.fold(a) == hn.fold(b)


def test_devanagari_digits_become_ascii_one_for_one():
    assert hn.ascii_digits("₹४,५००") == "₹4,500"
    assert len(hn.ascii_digits("४५००")) == len("४५००")


@pytest.mark.parametrize(
    "variants",
    [
        ("pachees", "pachchis", "pachhis", "pachis"),
        ("barah", "baarah", "bara"),
        ("gyarah", "gyaarah", "giyarah"),
        ("hazaar", "hajar", "hajaar"),
        ("chalis", "chaalis", "chaalees"),
        ("paintis", "paintees", "paitees"),
    ],
)
def test_spellings_of_one_word_sound_the_same(variants):
    assert len({hn.phonetic_key(v) for v in variants}) == 1


def test_different_numbers_do_not_share_a_sound():
    keys = {w: hn.phonetic_key(w) for w in ("pachis", "paintis", "pachas", "chalis", "unchas", "pachpan", "teen", "tees")}
    assert len(set(keys.values())) == len(keys)


def test_a_sound_shared_by_two_numbers_is_ambiguous_and_never_resolved():
    assert set(_LEXICON.ambiguous_keys()) >= {"tis", "bis", "sat"}
    assert _LEXICON.resolve("tis") is None  # too short to resolve by sound alone


@pytest.mark.parametrize("word", ["tera", "kitne", "pachtees", "price", "mere", "bahut"])
def test_ordinary_words_and_non_words_are_never_resolved_to_a_number(word):
    assert _LEXICON.resolve(word) is None
