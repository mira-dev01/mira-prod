"""Hindi number words as they really get written: many romanized spellings, Devanagari with or without a nukta or
chandrabindu, Devanagari digits, and the fractions Hindi uses for money (dedh, dhai, saadhe, sawa, paune).

Pure functions, no I/O. money_text.py uses this to READ an amount; nothing here ever guesses:

  * a spelling that sounds the same as exactly one number word is read as that number -- never "the nearest word";
  * a spelling that could be two different numbers ("tees" 30 / "teis" 23) is unreadable;
  * a word is only reinterpreted as a number when it sits next to hazaar / sau / lakh / crore / rupaye (or inside a
    run of number words) -- never in ordinary speech ("tera", "kitne", "kuch" stay ordinary words);
  * an unreadable amount is never spoken (money_text reports it with value None, which no source can match).
"""

import re

# --- Devanagari folding and digits ---------------------------------------------------------------------------

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_PRECOMPOSED_NUKTA = {"क़": "क", "ख़": "ख", "ग़": "ग", "ज़": "ज", "ड़": "ड", "ढ़": "ढ", "फ़": "फ", "य़": "य"}


def ascii_digits(text: str) -> str:
    """Devanagari digits (४०००) as ASCII (4000). One character for one character, so offsets do not move."""
    return text.translate(_DEVANAGARI_DIGITS)


def fold(word: str) -> str:
    """A word in one canonical spelling for lookup: lower case; the nukta dropped (हज़ार = हजार, in either encoding);
    chandrabindu written as anusvara (पाँच = पांच); zero-width joiners removed."""
    out = []
    for ch in word.lower():
        ch = _PRECOMPOSED_NUKTA.get(ch, ch)
        if ch in ("़", "‍", "‌"):
            continue
        out.append("ं" if ch == "ँ" else ch)
    return "".join(out)


def nukta_variants(words) -> set[str]:
    """Every spelling of the words as they might appear in raw text (for regexes): with and without the nukta."""
    variants: set[str] = set()
    for word in words:
        variants.add(word)
        if "ज" in word:
            variants.add(word.replace("ज", "ज़"))
            variants.add(word.replace("ज", "ज़"))
        if "ढ" in word:
            variants.add(word.replace("ढ", "ढ़"))
    return variants


# --- number tables -------------------------------------------------------------------------------------------

# Hindi 1-99 in Devanagari, the forms that appear 31-99 (1-30 and the tens are in money_text) plus common variants.
DEVANAGARI_EXTRA = """
इकतीस 31|बत्तीस 32|तैंतीस 33|तैतीस 33|चौंतीस 34|चौतीस 34|पैंतीस 35|पैतीस 35|छत्तीस 36|सैंतीस 37|सैतीस 37|अड़तीस 38|
अड़तीस 38|उनतालीस 39|उन्तालीस 39|इकतालीस 41|बयालीस 42|तैंतालीस 43|तैतालीस 43|चौवालीस 44|चवालीस 44|पैंतालीस 45|
पैतालीस 45|छियालीस 46|सैंतालीस 47|सैतालीस 47|अड़तालीस 48|उनचास 49|इक्यावन 51|इक्यावन 51|बावन 52|तिरपन 53|तिरेपन 53|
चौवन 54|पचपन 55|छप्पन 56|सत्तावन 57|अट्ठावन 58|अठावन 58|उनसठ 59|इकसठ 61|बासठ 62|तिरसठ 63|तिरेसठ 63|चौंसठ 64|चौसठ 64|
पैंसठ 65|पैसठ 65|छियासठ 66|सड़सठ 67|अड़सठ 68|उनहत्तर 69|इकहत्तर 71|बहत्तर 72|तिहत्तर 73|चौहत्तर 74|पचहत्तर 75|
छिहत्तर 76|सतहत्तर 77|अठहत्तर 78|उन्यासी 79|उनासी 79|इक्यासी 81|बयासी 82|तिरासी 83|चौरासी 84|पचासी 85|छियासी 86|
सत्तासी 87|अट्ठासी 88|अठासी 88|नवासी 89|इक्यानबे 91|बानबे 92|तिरानबे 93|चौरानबे 94|पचानबे 95|छियानबे 96|सत्तानबे 97|
अट्ठानबे 98|अठानबे 98|निन्यानबे 99|निन्यानवे 99|
पन्द्रह 15|पंदरह 15|अट्ठारह 18|बाइस 22|तेइस 23|सत्ताइस 27|अट्ठाइस 28|अठाइस 28|उन्तीस 29|छः 6|छ: 6|छ 6|छै 6|पाच 5|
दस 10|नौ 9|नो 9
"""

# Spoken as one number: "dedh sau" (150), "dhai hazaar" (2,500), "aadha lakh" (50,000).
FRACTION_UNITS: dict[str, float] = {
    **{fold(w): 1.5 for w in ("dedh", "derh", "dhedh", "deadh", "डेढ़", "डेढ")},
    **{fold(w): 2.5 for w in ("dhai", "dhaai", "adhai", "adhaai", "ढाई")},
    **{fold(w): 0.5 for w in ("aadha", "adha", "aadhi", "adhi", "आधा", "आधी")},
}
# Said before the next number: "saadhe teen hazaar" = 3.5 x 1,000; "paune char hazaar" = 3.75 x 1,000;
# "sawa lakh" = 1.25 x 100,000.
FRACTION_PREFIX: dict[str, float] = {
    **{fold(w): 0.5 for w in ("saadhe", "sadhe", "saade", "sade", "saadhey", "साढ़े", "साढे")},
    **{fold(w): 0.25 for w in ("sawa", "sava", "savva", "sawaa", "सवा")},
    **{fold(w): -0.25 for w in ("paune", "paun", "pone", "poune", "पौने")},
}


# --- how a romanized word sounds -----------------------------------------------------------------------------


def phonetic_key(word: str) -> str:
    """What a romanized Hindi word sounds like, so that spellings of one word share a key: pachees / pachchis /
    pachhis, barah / baarah / bara, hazaar / hajar, gyarah / giyarah."""
    w = word.lower().replace("’", "").replace("'", "")
    w = w.replace("w", "v").replace("z", "j").replace("ph", "f").replace("sh", "s")
    w = w.replace("chchh", "ch").replace("chch", "ch").replace("chh", "ch")
    for pair, sound in (("ai", "i"), ("ei", "i"), ("au", "u"), ("ou", "u")):
        w = w.replace(pair, sound)
    w = re.sub(r"[ey]", "i", w).replace("o", "u").replace("h", "")
    w = re.sub(r"(?<=[aiu])[nm](?=[^aiu])", "", w)  # a nasal before a consonant is often dropped: panch / pach
    return re.sub(r"(.)\1+", r"\1", w)


# Ordinary words that sound like number words, or sit before rupee words in everyday speech. Never read as numbers
# by sound ("tera" is "yours", not terah = 13).
NOT_NUMBERS = frozenset(
    "tera tere teri mera mere meri hamara hamare apna apne aapka aapke aapki kitna kitne kitni kuch sab bahut thoda "
    "zyada jyada kam lagega lagenge hoga hoge milega milenge baad pehle pahle total price rate cost only just about "
    "around approx approximately rupees rupee almost nearly over under paas ghar kamra kamre mehman log tarah tareeka "
    "bas sirf lagbhag takriban mein main tak abhi phir agar lekin magar toh isliye kyunki".split()
)


class Lexicon:
    """Sound -> value for the romanized Hindi number words, with the words that share a sound recorded as
    ambiguous."""

    def __init__(self, roman_table: dict[str, int]) -> None:
        self._by_key: dict[str, set[int]] = {}
        self._canonical: dict[int, str] = {}
        for word, value in roman_table.items():
            self._by_key.setdefault(phonetic_key(word), set()).add(value)
            self._canonical.setdefault(value, word)

    def ambiguous_keys(self) -> dict[str, set[int]]:
        return {key: values for key, values in self._by_key.items() if len(values) > 1}

    def resolve(self, token: str) -> str | None:
        """The table spelling for an unknown romanized word, or None when it is not clearly one number word."""
        if not token.isascii() or not token.isalpha() or len(token) < 4 or token.lower() in NOT_NUMBERS:
            return None
        # Only a spelling that SOUNDS the same. Never "the closest number word": pachtees is not a number, and the
        # nearest ones (25, 35) are different amounts.
        values = self._by_key.get(phonetic_key(token))
        if values and len(values) == 1:
            return self._canonical[next(iter(values))]
        return None
