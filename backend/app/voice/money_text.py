"""Finds every money statement in a piece of text: rupee amounts (digits or English/Hindi number words), percentages,
and claims that something is free / included / discounted / refundable / waived.

Pure functions, no I/O, no LLM. Used by the money class of the grounding guard (app/voice/kb_grounding_guard.py) to
check what is SPOKEN against what a tool returned or a money fact on file says, by the booking readback check
(app/voice/booking_readback.py), and by the knowledge base to tag money facts (app/services/property/chunking.py).

Fail-closed on purpose: a "hazaar" / "lakh" / "thousand" whose multiplier cannot be read is reported as an amount
with value None, which no source can match -- an amount nobody can verify is never spoken.
"""

import re
from dataclasses import dataclass

from app.voice import hindi_numbers as hn

# --- number words -------------------------------------------------------------

_EN_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip

# Hindi 1-99, romanized (spellings vary a lot in transcripts, so the common ones are listed) and Devanagari.
_HI_ROMAN = """
ek 1|do 2|teen 3|tin 3|char 4|chaar 4|paanch 5|panch 5|chhe 6|chhah 6|chah 6|che 6|saat 7|sat 7|aath 8|ath 8|nau 9|das 10|
gyarah 11|barah 12|terah 13|chaudah 14|pandrah 15|solah 16|satrah 17|atharah 18|unnis 19|bees 20|ikkis 21|baais 22|
bais 22|teis 23|tees 30|chaubis 24|pachchis 25|pachis 25|chhabbis 26|sattais 27|atthais 28|unnatis 29|ikatis 31|
battis 32|taintis 33|chauntis 34|paintis 35|chhattis 36|saintis 37|adtis 38|unchalis 39|chalis 40|chaalis 40|
iktalis 41|bayalis 42|taintalis 43|chauvalis 44|paintalis 45|chhiyalis 46|saintalis 47|adtalis 48|unchas 49|
pachas 50|pachaas 50|ikyavan 51|bavan 52|tirpan 53|chauvan 54|pachpan 55|chhappan 56|sattavan 57|atthavan 58|
unsath 59|saath 60|sath 60|iksath 61|baasath 62|tirsath 63|chausath 64|painsath 65|chhiyasath 66|adsath 67|
athsath 68|unhattar 69|sattar 70|ikhattar 71|bahattar 72|tihattar 73|chauhattar 74|pachhattar 75|chhihattar 76|
sattahattar 77|athahattar 78|unnasi 79|assi 80|ikyasi 81|bayasi 82|tirasi 83|chaurasi 84|pachasi 85|chhiyasi 86|
sattasi 87|atthasi 88|nawasi 89|nabbe 90|ikyanbe 91|baanbe 92|tiranbe 93|chauranbe 94|pachanbe 95|chhiyanbe 96|
sattanbe 97|atthanbe 98|ninyanbe 99|paintees 35|pachees 25|chaalees 40|pachaas 50|tees 30
"""
_HI_DEVANAGARI = """
एक 1|दो 2|तीन 3|चार 4|पांच 5|पाँच 5|छह 6|छे 6|सात 7|आठ 8|नौ 9|दस 10|ग्यारह 11|बारह 12|तेरह 13|चौदह 14|पंद्रह 15|
सोलह 16|सत्रह 17|अठारह 18|उन्नीस 19|बीस 20|इक्कीस 21|बाईस 22|तेईस 23|चौबीस 24|पच्चीस 25|छब्बीस 26|सत्ताईस 27|
अट्ठाईस 28|उनतीस 29|तीस 30|चालीस 40|पचास 50|साठ 60|सत्तर 70|अस्सी 80|नब्बे 90
"""


def _table(raw: str) -> dict[str, int]:
    table: dict[str, int] = {}
    for item in raw.replace("\n", "").split("|"):
        if item.strip():
            word, value = item.strip().rsplit(" ", 1)
            table[word.strip()] = int(value)
    return table


_ROMAN_TABLE = _table(_HI_ROMAN)
_UNITS: dict[str, int] = {
    hn.fold(word): value
    for word, value in {**_EN_UNITS, **_ROMAN_TABLE, **_table(_HI_DEVANAGARI), **_table(hn.DEVANAGARI_EXTRA)}.items()
}
_LEXICON = hn.Lexicon(_ROMAN_TABLE)


def _folded(words) -> frozenset[str]:
    return frozenset(hn.fold(w) for w in words)


_HUNDRED = _folded({"hundred", "sau", "saw", "सौ"})
_THOUSAND = _folded(
    {"thousand", "hazaar", "hazar", "hajar", "hajaar", "haazar", "hazaar", "hazzar", "hajjar", "हज़ार", "हजार", "हजारो"}
)
_LAKH = _folded({"lakh", "lakhs", "lac", "lacs", "laakh", "lakkh", "लाख"})
_CRORE = _folded({"crore", "crores", "karod", "karor", "करोड़", "करोड"})
_SCALE_VALUE = {**{w: 1_000 for w in _THOUSAND}, **{w: 100_000 for w in _LAKH}, **{w: 10_000_000 for w in _CRORE}}
_CONNECTORS = _folded({"and", "aur", "और"})
_RUPEE_WORDS = _folded(
    {"rupee", "rupees", "bucks", "rupaye", "rupaiye", "rupiye", "rupye", "rupya", "rupaya", "rs", "inr", "रुपये", "रुपए",
     "रुपया", "रूपये", "रुपयों"}
)
_PERCENT_WORDS = _folded({"percent", "pratishat", "fisadi", "फीसदी", "फ़ीसदी", "प्रतिशत"})
# Devanagari words first (a word keeps its vowel signs), then Latin words, digits and the ₹ / % signs.
_TOKEN_RE = re.compile(r"[ऀ-ॿ]+|[₹%]|\d[\d,]*(?:\.\d+)?|[^\W\d_][\w'’]*", re.UNICODE)


@dataclass(frozen=True)
class MoneyMention:
    kind: str  # "amount" | "percent" | "claim"
    value: float | None = None  # rupees / percent; None = unreadable (never matches a source)
    claim: str | None = None  # claim class, for kind == "claim"
    text: str = ""  # the matched span, for logs
    subject: tuple[str, ...] = ()  # content words around a claim ("free parking" -> ("parking",))
    start: int = 0  # where a claim starts in the text


def _number_value(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def _is_number_word(token: str) -> bool:
    return (
        token in _UNITS
        or token in _HUNDRED
        or token in _SCALE_VALUE
        or token in hn.FRACTION_UNITS
        or token in hn.FRACTION_PREFIX
    )


def _parse_words(tokens: list[str]) -> float | None:
    """Value of a run of number words ("five hundred", "paintees hazaar", "do lakh pachaas hazaar", "saadhe teen
    hazaar" = 3,500, "dedh sau" = 150); None when a word cannot be read."""
    total = 0.0
    group = 0.0  # the part below the next scale word
    pending: float | None = None  # "saadhe" / "paune" / "sawa": added to the next number
    seen = False
    for index, token in enumerate(tokens):
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if token in _CONNECTORS:
            continue
        if token in hn.FRACTION_PREFIX:
            offset = hn.FRACTION_PREFIX[token]
            if pending is not None:
                return None
            if following in _UNITS:
                pending = offset
            elif offset == 0.25 and (following in _HUNDRED or following in _SCALE_VALUE):
                group += 1.25  # "sawa lakh", "sawa sau"
            else:
                return None
        elif token in _UNITS:
            group += _UNITS[token] + (pending or 0.0)
            pending = None
        elif token in hn.FRACTION_UNITS:
            group += hn.FRACTION_UNITS[token]
        elif token in _HUNDRED:
            group = (group or 1) * 100
        elif token in _SCALE_VALUE:
            total += (group or 1) * _SCALE_VALUE[token]
            group = 0.0
        else:
            return None
        seen = True
    if pending is not None:
        return None
    return total + group if seen else None


# Words that can sit directly before a bare "hazaar" / "sau" / "thousand" without being its multiplier. Any OTHER
# word there is taken to be a number word this table cannot read (a different spelling), so the amount is unreadable.
_NOT_A_MULTIPLIER = frozenset(
    "a an the of is are was be it for to at in on by only just about around approximately roughly nearly almost over "
    "under than total price rate cost costs comes come came makes make tak se mein me ka ki ke ko hai hain tha ye yeh "
    "woh to bhi sirf lagbhag takriban kul and aur with plus minus per each".split()
)


# "saadhe teen hazaar" is 3,500 and "dedh lakh" 1,50,000: the table reads whole words only, so a fraction word in front
# of a number makes the amount unreadable (never 3,000). Same for "twelve point five thousand".
_FRACTION_WORDS = frozenset("half quarter point".split())  # Hindi fractions are read (money_text._parse_words)
_VAGUE_QUANTITY = frozenset("couple few several many some lots bunch hundreds thousands lakhs dozens".split())


def _tokens(text: str) -> list[tuple[str, int, int]]:
    return [(hn.fold(m.group(0)).rstrip("'’"), m.start(), m.end()) for m in _TOKEN_RE.finditer(text)]


# --- amounts ------------------------------------------------------------------

_DIGITS = r"\d[\d,]*(?:\.\d+)?"
_ALT = lambda words: "|".join(sorted((re.escape(w) for w in words), key=len, reverse=True))  # noqa: E731
_RUPEE_MARK = _ALT(hn.nukta_variants(_RUPEE_WORDS))
_SCALE_MARK = _ALT(hn.nukta_variants(_SCALE_VALUE))
# "(?!\w)" and not "\b": a Devanagari word ends in a vowel sign, which is not a word character, so "\b" never fires.
_PREFIX_AMOUNT_RE = re.compile(
    rf"(?:₹|(?<!\w)(?:{_RUPEE_MARK})\.?)\s*(?P<num>{_DIGITS})(?:\s*(?P<scale>{_SCALE_MARK})(?!\w))?", re.IGNORECASE
)
_SUFFIX_AMOUNT_RE = re.compile(
    rf"(?<![\w.,₹])(?P<num>{_DIGITS})\s*(?:(?P<scale>{_SCALE_MARK})(?!\w)(?:\s*(?:{_RUPEE_MARK})(?!\w))?"
    rf"|(?:{_RUPEE_MARK})(?!\w)|/-|(?P<k>k)(?!\w))",
    re.IGNORECASE,
)


def _digit_hits(text: str) -> tuple[list[MoneyMention], list[tuple[int, int]]]:
    mentions: list[MoneyMention] = []
    covered: list[tuple[int, int]] = []
    for pattern in (_PREFIX_AMOUNT_RE, _SUFFIX_AMOUNT_RE):
        for match in pattern.finditer(text):
            if any(start <= match.start("num") < end for start, end in covered):
                continue
            if pattern is _PREFIX_AMOUNT_RE and not match.group(0).startswith("₹") and text[: match.start()].rstrip()[-1:].isdigit():
                continue  # "12,500 rupees 3 nights": that "rupees" belongs to the number before it
            value = _number_value(match.group("num"))
            if value is not None and match.group("scale"):
                value *= _SCALE_VALUE[hn.fold(match.group("scale"))]
            elif value is not None and pattern is _SUFFIX_AMOUNT_RE and match.group("k"):
                value *= 1_000
            covered.append((match.start(), match.end()))
            mentions.append(MoneyMention("amount", value, text=match.group(0).strip()))
    return mentions, covered


# --- numbers with no rupee mark ("the total is 12,500", "4000 per night") ------------------------------------
# TTS reads a bare number out as money, so one that looks like money is checked like any other amount. What looks like
# money: a comma-grouped number, a 4-5 digit number that is not a year, or a smaller number sitting in a money phrase.
# Dates, times, phone numbers, room numbers, years and counted things ("3 nights", "2,000 sq ft") are not.
_BARE_NUM_RE = re.compile(rf"(?<![\w.,₹/:\-#+])(?P<num>{_DIGITS})(?!\w)")
_GROUPED_RE = re.compile(r"^\d{1,3}(?:,\d{2,3})+(?:\.\d+)?$")
_WORD_ONLY_RE = re.compile(r"[^\W\d_]+")
_COUNTED_UNITS = frozenset(
    "nights night days day guests guest people persons person adults adult children child kids kid beds bed rooms room "
    "bedrooms bedroom bathrooms bathroom floors floor years year months month weeks week hours hour hrs hr minutes "
    "minute mins min sec seconds sq sqft sqm square feet foot ft meters meter metres metre km kms kilometres kilometers "
    "m mtr mtrs cm cms mm mbps mb gb kb kg kgs litres liters watts acres acre percent pm am rating ratings stars star reviews review "
    "raat raatein log kamre kamra mehman".split()
)
_ID_WORDS = frozenset(
    "room number no id ref reference code otp pin pincode flat villa unit floor call phone mobile whatsapp extension "
    "booking order invoice house plot sector block tower apartment suite version page step option".split()
)
_MONEY_BEFORE = frozenset(
    "price prices rate rates cost costs total save saves saving savings pay pays paying paid advance deposit balance "
    "fee fees charge charges amount worth kimat daam kul discount refund waive waived tariff plus minus".split()
)
_MONEY_AFTER = frozenset(
    "per each extra off only total more less lagega lagenge lagta laga tak bucks inr rupay paise ka ki mein me".split()
)
_YEAR_BEFORE = frozenset(
    "in year since during until till by from of january february march april may june july august september october "
    "november december jan feb mar apr jun jul aug sep sept oct nov dec saal".split()
)
_PER_UNIT_RE = re.compile(r"\s*/\s*(?:night|day|person|head|raat|guest)\b", re.IGNORECASE)


def _looks_like_money(text: str, start: int, end: int, num: str, value: float) -> bool:
    before = _WORD_ONLY_RE.findall(text[:start].lower())[-1:]
    after_words = _WORD_ONLY_RE.findall(text[end : end + 40].lower())[:2]
    if before and before[0] in _ID_WORDS:
        return False
    per_unit = bool(_PER_UNIT_RE.match(text, end))
    if after_words and after_words[0] in _COUNTED_UNITS and not per_unit:
        return False
    if re.match(r"[:/\-.]\d", text[end : end + 2]) or re.match(r"\s\d{3,}", text[end : end + 5]):
        return False  # a time, a date, a phone number written in groups
    if re.search(r"\d{3,}\s$", text[:start]):
        return False
    digits = num.replace(",", "").split(".")[0]
    if len(digits) >= 8:
        return False  # a phone number
    strong = (
        bool(before and before[0] in _MONEY_BEFORE)
        or bool(after_words and after_words[0] in _MONEY_AFTER and value >= 100)
        or bool(len(after_words) == 2 and after_words[0] == "a" and after_words[1] in ("night", "day"))
        or per_unit
    )
    if "," in num:
        return bool(_GROUPED_RE.match(num)) or strong
    # A 4-digit number is a year when a year word / month sits before it, or when it is a year around today's date.
    year_like = len(digits) == 4 and (
        (1900 <= value <= 2100 and bool(before and before[0] in _YEAR_BEFORE)) or 2020 <= value <= 2040
    )
    if 4 <= len(digits) <= 5 and not year_like:
        return True
    return strong and value > 0


def _bare_amounts(text: str, marked: list[tuple[int, int]]) -> list[MoneyMention]:
    percent_spans = [(m.start(), m.end()) for m in _PERCENT_DIGITS_RE.finditer(text)]
    mentions: list[MoneyMention] = []
    for match in _BARE_NUM_RE.finditer(text):
        start, end = match.start("num"), match.end("num")
        if any(a <= start < b for a, b in [*marked, *percent_spans]):
            continue
        value = _number_value(match.group("num"))
        if value is not None and _looks_like_money(text, start, end, match.group("num"), value):
            mentions.append(MoneyMention("amount", value, text=match.group("num")))
    return mentions


def _resolve_spellings(tokens: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    """Reads an unfamiliar spelling of a Hindi number word ("pachees", "baarah", "hajar") by how it sounds, but only
    where the words around it make it a number: right before hazaar / sau / lakh / crore / a rupee word, or inside a
    run of number words. A spelling that sounds like two different numbers, or like no number, stays as it is --
    and the amount it belongs to is then unreadable."""
    resolved = list(tokens)
    for index, (token, start, end) in enumerate(tokens):
        if _is_number_word(token) or index + 1 >= len(tokens):
            continue
        following = tokens[index + 1][0]
        before = tokens[index - 1][0] if index else ""
        in_number_context = following in _SCALE_VALUE or following in _HUNDRED or following in _RUPEE_WORDS or (
            _is_number_word(following) and _is_number_word(before)
        )
        if not in_number_context:
            continue
        canonical = _LEXICON.resolve(token)
        if canonical is not None:
            resolved[index] = (canonical, start, end)
    return resolved


def _word_amounts(text: str) -> list[MoneyMention]:
    """Amounts spoken in words: a run of number words counts as money when a rupee word follows it or it contains
    hazaar / thousand / lakh / crore."""
    tokens = _resolve_spellings(_tokens(text))
    mentions: list[MoneyMention] = []
    i = 0
    while i < len(tokens):
        if not _is_number_word(tokens[i][0]):
            i += 1
            continue
        j = i + 1
        while j < len(tokens) and (
            _is_number_word(tokens[j][0])
            or (tokens[j][0] in _CONNECTORS and j + 1 < len(tokens) and _is_number_word(tokens[j + 1][0]))
        ):
            j += 1
        run = [t[0] for t in tokens[i:j]]
        before_is_digit = i > 0 and tokens[i - 1][0][:1].isdigit()
        rupee_follows = j < len(tokens) and tokens[j][0] in _RUPEE_WORDS
        percent_follows = j < len(tokens) and tokens[j][0] in _PERCENT_WORDS
        has_scale = any(t in _SCALE_VALUE for t in run)
        hundred_in_money_phrase = False
        if not (rupee_follows or has_scale) and any(t in _HUNDRED for t in run):
            near_before = tokens[i - 1][0] if i > 0 else ""
            near_after = tokens[j][0] if j < len(tokens) else ""
            per_night = near_after == "a" and j + 1 < len(tokens) and tokens[j + 1][0] in ("night", "day")
            hundred_in_money_phrase = (
                near_before in _MONEY_BEFORE or near_after in _MONEY_AFTER or per_night
            ) and near_after not in _COUNTED_UNITS
        if not percent_follows and not before_is_digit and (rupee_follows or has_scale or hundred_in_money_phrase):
            last = tokens[j][2] if rupee_follows else tokens[j - 1][2]
            value = _parse_words(run)
            previous = tokens[i - 1][0] if i > 0 else ""
            before_previous = tokens[i - 2][0] if i > 1 else ""
            if previous in _FRACTION_WORDS or (previous == "of" and before_previous in _VAGUE_QUANTITY):
                value = None  # a fraction or "a couple of thousand": never guess
            elif (
                (run[0] in _SCALE_VALUE or run[0] in _HUNDRED)
                and previous[:1].isalpha()
                and previous not in _NOT_A_MULTIPLIER
            ):
                value = None  # "<unreadable word> hazaar": never guess the multiplier
            mentions.append(MoneyMention("amount", value, text=text[tokens[i][1] : last]))
        i = j
    return mentions


def extract_amounts(text: str) -> list[MoneyMention]:
    """Every rupee amount in `text`: a ₹ / Rs / INR prefix, a number followed by rupees, "12 hazaar", and amounts in
    English or Hindi number words ("paanch sau rupaye", "two lakh")."""
    text = hn.ascii_digits(text or "")
    marked, spans = _digit_hits(text)
    return marked + _bare_amounts(text, spans) + _word_amounts(text)


# --- percentages --------------------------------------------------------------

_PERCENT_DIGITS_RE = re.compile(
    rf"(?P<num>{_DIGITS})\s*(?:%|per\s*cent\b|percent\b|pratishat\b|fisadi\b|प्रतिशत|फीसदी|फ़ीसदी)", re.IGNORECASE
)
_CERTAINTY_RE = re.compile(r"\s*(?:sure|certain|confident|guarantee\w*|positive)\b", re.IGNORECASE)


def extract_percents(text: str) -> list[MoneyMention]:
    """Percentages, in digits or number words. "100 percent sure" is not a money statement."""
    text = hn.ascii_digits(text or "")
    mentions = []
    for match in _PERCENT_DIGITS_RE.finditer(text):
        if not _CERTAINTY_RE.match(text, match.end()):
            mentions.append(MoneyMention("percent", _number_value(match.group("num")), text=match.group(0)))
    tokens = _tokens(text)
    for index, (token, _start, end) in enumerate(tokens):
        if token not in _PERCENT_WORDS or index == 0 or _CERTAINTY_RE.match(text, end):
            continue
        run: list[str] = []
        k = index - 1
        while k >= 0 and (_is_number_word(tokens[k][0]) or tokens[k][0] in _CONNECTORS):
            run.insert(0, tokens[k][0])
            k -= 1
        while run and run[0] in _CONNECTORS:
            run.pop(0)
        if run:
            mentions.append(MoneyMention("percent", _parse_words(run), text=" ".join([*run, token])))
    return mentions


# --- claims -------------------------------------------------------------------

_CLAIM_PATTERNS: dict[str, re.Pattern] = {
    "free": re.compile(
        r"\bfree(?:\s+of\s+(?:charge|cost))?\b|\bmuft\b|मुफ़्त|मुफ्त|\bcomplimentary\b|\bon\s+the\s+house\b"
        r"|\bno\s+(?:extra\s+|additional\s+|hidden\s+)?(?:charges?|costs?|fees?)\b"
        r"|\bwithout\s+(?:any\s+)?(?:extra\s+|additional\s+|hidden\s+)?(?:charges?|costs?|fees?)\b"
        r"|\bat\s+no\s+(?:extra\s+|additional\s+)?(?:charge|cost)\b|\bzero\s+(?:charges?|costs?)\b|\bgratis\b"
        r"|\b(?:charges?|paisa|paise|kharcha|kharch)\s+(?:nahi|nahin)\b|\bkuch\s+(?:bhi\s+)?nahi(?:n)?\s+lag\w*"
        r"|फ्री|फ़्री|कोई\s+चार्ज\s+नहीं|कोई\s+शुल्क\s+नहीं",
        re.IGNORECASE,
    ),
    "included": re.compile(
        r"\bincluded\b|\binclusive\b|\bincludes\b|\bcovered\s+in\s+the\s+(?:price|rate|total)\b|\bshamil\b|शामिल",
        re.IGNORECASE
    ),
    "discount": re.compile(
        r"\bdiscount(?:s|ed)?\b|\brebate\b|\bcoupon\b|\bcash\s*back\b|\bpromo(?:tion|tional)?\b"
        r"|\boff\s+the\s+(?:base\s+|standard\s+)?(?:rate|price)\b"
        r"|\bhalf\s+(?:price|off|the\s+(?:price|rate))\b|(?:%|percent|per\s*cent|rupees?|rs\.?|₹)\s*off\b|\d\s*off\b"
        r"|\byou(?:\s+will|\s+can|\s+could|'ll)?\s+save\b|\bsavings?\b|\b(?:reduced|lower(?:ed)?)\s+(?:rate|price)\b"
        r"|\bbuy\s+one\s+get\b|\bchh?oot\b|\bchhut\b|डिस्काउंट|डिस्कॉउंट|छूट|रियायत",
        re.IGNORECASE,
    ),
    "offer": re.compile(
        r"\b(?:an?|the|this|that|our|any|special|festive|seasonal|bank|exclusive|[\w-]*stay)\s+offers?\b"
        r"|\boffers?\s+(?:price|rate|deal)\b|\bspecial\s+(?:rate|price|deal)\b|ऑफर|ऑफ़र",
        re.IGNORECASE,
    ),
    "refund": re.compile(
        r"\brefund\w*\b|\bmoney\s+back\b|\bcancellation\s+(?:fee|charge)s?\b|रिफंड|रिफ़ंड|पैसे\s+वापस", re.IGNORECASE
    ),
    "waived": re.compile(r"\bwaive\w*\b|\bwaived\b", re.IGNORECASE),
    "deposit": re.compile(r"\bdeposit\b|डिपॉज़िट|डिपोजिट", re.IGNORECASE),
    "fee": re.compile(r"\bfees?\b|\bsurcharge\b|फीस|शुल्क", re.IGNORECASE),
    "advance": re.compile(
        r"\badvance\s+(?:payment|amount|money|deposit)\b|\btoken\s+amount\b|\bbooking\s+amount\b"
        r"|एडवांस\s+(?:पेमेंट|राशि|रकम|अमाउंट|पैसे|डिपॉज़िट|डिपोजिट)", re.IGNORECASE
    ),
}
CLAIM_CLASSES = tuple(_CLAIM_PATTERNS)
# Claims a knowledge-base fact can never support: a discount or offer is spoken only when a tool returned it
# (negotiate_rate / get_pricing), i.e. only when an approved negotiation or pricing rule produced it.
DISCOUNT_LIKE = frozenset({"discount", "offer"})

# "feel free to ask", "toll-free", "hassle-free" use the word "free" without charging or not charging anything.
_FREE_NOT_A_CLAIM_PREV = frozenset({"feel", "feeling", "toll", "hassle", "stress", "worry", "smoke", "tax", "care", "interest"})
_FREE_NOT_A_CLAIM_NEXT = frozenset({"to"})

_SUBJECT_STOPWORDS = frozenset(
    "a an the is are was were be it its this that these those and or of for to in on at with your you our we i any some "
    "no not also too very just only will would can could may might please so as by from has have had do does did get "
    "got there here they them their one more all stay night nights available provided offered given complimentary "
    "free included includes discount refund waived fee fees".split()
)
_WORD_RE = re.compile(r"[a-zA-Zऀ-ॿ]{3,}")


def _subject_words(text: str, start: int, end: int, window: int = 3) -> tuple[str, ...]:
    around = _WORD_RE.findall(text[:start])[-window:] + _WORD_RE.findall(text[end:])[:window]
    words = (w.lower() for w in around)
    return tuple(w for w in dict.fromkeys(words) if w not in _SUBJECT_STOPWORDS and not _is_number_word(w))


def extract_claims(text: str) -> list[MoneyMention]:
    text = text or ""
    mentions = []
    for claim, pattern in _CLAIM_PATTERNS.items():
        for match in pattern.finditer(text):
            if claim == "free" and match.group(0).lower() == "free":
                before = _WORD_RE.findall(text[: match.start()])[-1:]
                after = _WORD_RE.findall(text[match.end() :])[:1]
                hyphenated = match.start() > 0 and text[match.start() - 1] == "-"
                if hyphenated or (before and before[0].lower() in _FREE_NOT_A_CLAIM_PREV) or (
                    after and after[0].lower() in _FREE_NOT_A_CLAIM_NEXT
                ):
                    continue
            mentions.append(
                MoneyMention(
                    "claim",
                    claim=claim,
                    text=match.group(0),
                    subject=_subject_words(text, match.start(), match.end()),
                    start=match.start(),
                )
            )
    return mentions


_NEGATION_RE = re.compile(r"\b(?:no|not|never|without|neither|nor|nahi|nahin|cannot|can't|cant|isn't|aren't|don't|doesn't|won't)\b|n't\b", re.IGNORECASE)


def is_negated(text: str, start: int, window: int = 5) -> bool:
    """Whether the claim starting at `start` sits inside a negation ("no discount", "cannot offer a discount")."""
    before = " ".join(text[:start].split()[-window:])
    return bool(_NEGATION_RE.search(before))


# --- everything ---------------------------------------------------------------


def extract_money(text: str) -> list[MoneyMention]:
    """Every amount, percentage and claim in `text`."""
    return extract_amounts(text) + extract_percents(text) + extract_claims(text)


def amount_values(text: str) -> set[float]:
    return {m.value for m in extract_amounts(text) if m.value is not None}


def percent_values(text: str) -> set[float]:
    return {m.value for m in extract_percents(text) if m.value is not None}


def claim_classes(text: str) -> set[str]:
    return {m.claim for m in extract_claims(text) if m.claim}


def money_kinds(text: str) -> list[str]:
    """The kinds of money a knowledge-base fact states, for tagging: "amount", "percent" and every claim class it
    makes ("free", "included", "discount", "refund", "fee", "deposit", ...). Empty when it states none."""
    kinds: list[str] = []
    if extract_amounts(text):
        kinds.append("amount")
    if extract_percents(text):
        kinds.append("percent")
    kinds.extend(sorted(claim_classes(text)))
    return kinds
