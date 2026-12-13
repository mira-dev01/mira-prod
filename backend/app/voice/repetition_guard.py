"""Code-level backstop guaranteeing a single LLM turn can't repeat itself
into the guest's ear.

Confirmed live 2026-07-27: on a long, noisy (mixed-script, low-signal) call,
one Groq completion came back as 3072 completion tokens -- the same
clarifying question paraphrased dozens of times back to back, some turns
degenerating into a flood of near-empty ".. .. .." fragments -- all spoken to
the guest verbatim. app/voice/pipeline.py's max_completion_tokens=400 cap
bounds how much of this can ever be generated, but a cap alone doesn't
guarantee zero repetition inside that budget. This processor is the
deterministic guarantee: it can't stop the model from wanting to repeat
itself, but it can stop a repeat from ever reaching TTS.

Design (rewritten 2026-12-13 after the confirmed live "The" leak, session
99cef32b): text is HELD one sentence at a time and only forwarded once that
sentence has been judged. A sentence ends at a terminator (. ! ? or the
Devanagari danda) followed by whitespace, or at the response's end frame; it
never ends inside "4.5" or "32,330", after an abbreviation ("Rs.", "Dr."), or
after a single initial. The previous design forwarded every token the moment
it arrived and judged the sentence afterwards, so by the time sentence N was
judged the first token of sentence N+1 (" The") had already gone downstream --
and ResponseShapeValidatorProcessor, which never sees frames this guard drops,
then flushed that lone token as a spoken fragment. Holding closes that leak by
construction: a cut now always lands on a sentence boundary, the tripping
sentence itself is never spoken, and the unfinished remainder is dropped
whole. Latency cost: a sentence is forwarded when its terminator and the
following whitespace (usually the next token) have arrived, which is the same
granularity ResponseShapeValidatorProcessor downstream already imposes.

Four triggers:
1. Stutter -- a sentence that is near-identical to an earlier sentence of the
   SAME response. The comparison runs on MASKED text (digits, amounts and
   proper names replaced by placeholders) so wording is what is compared, and
   it only counts when the two sentences also name the SAME entities. Parallel
   facts -- "The second option is Nirvi ... 38,160 ..." after "The first
   option is Wisteria Way ... 32,330 ..." -- have near-identical wording but
   different entities, so they are a list, not a stutter. The old plain
   word-overlap >= 0.6 test cut exactly that list (0.684). Threshold:
   stutter_threshold (default 0.9).
   Two questions in one reply that are paraphrases of each other are the
   original 2026-07-27 failure (the same clarifying question reworded), and
   one question per turn is already a rule, so a question is compared with
   an earlier question at the looser question_threshold (default 0.6, the
   threshold that failure was caught at) -- this keeps real paraphrase loops
   caught without re-opening the parallel-facts false positive, because no
   list of facts is a pair of questions.
2. Degenerate short-fragment flood: several very short "sentences" in a row
   (mostly punctuation, e.g. the ".. .. .." flood). Digit-only and
   single-letter fragments are ignored by this rule -- a phone number read
   back one digit at a time ("9. 1. 8. 1.") is legitimate. Fragments that
   might still turn out to be part of a flood are held back and dropped with
   the cut, so a flood never leaves a ".." behind it.
3. Phase 4.2 (documentation/agent-conversation-improvement.md): a structured
   fact repeat ACROSS turns -- a completed sentence that names a property
   already in state.quoted_price and restates its exact price, unprompted.
   Unchanged by the rewrite.

Every trip logs the trigger, the tripping sentence, the matched earlier
sentence and score, and (at the end of the response) how much was dropped.
Guest text goes through app.utils.diag_log.text_field, so it is length+hash
only unless DIAGNOSTIC_LOG_TEXT=1.
"""

import re
from collections import Counter
from dataclasses import dataclass

from loguru import logger

from pipecat.frames.frames import (
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.utils.diag_log import text_field
from app.voice.conversation_state import ConversationState

# Set on the LLMFullResponseEndFrame of a response this guard cut short, so the
# processors downstream (ResponseShapeValidatorProcessor) know a cut happened
# upstream. The end frame passes through every guard in between unchanged.
CUT_METADATA_KEY = "repetition_guard_cut"

# A boundary is terminator(s), optional closing quote/bracket, then whitespace.
# Group 1 is the whitespace, kept so forwarded sentences re-join exactly.
_BOUNDARY_RE = re.compile(r"[.!?।]+[\"'”’)\]]*(\s+)")
_NON_WORD_RE = re.compile(r"[^\w\s]")
_EDGE_PUNCT_RE = re.compile(r"^\W+|\W+$")
_QUESTION_END_RE = re.compile(r"\?[\"'”’)\]\s]*$")

# A single "." after one of these is not a sentence end ("Rs. 5,000", "Dr. Rao",
# "2 p.m. We open"). Deliberately NOT "no"/"st": "No. We don't allow pets." is a
# real sentence, and a missed boundary only makes a sentence longer, never wrong.
_ABBREVIATIONS = frozenset(
    {"rs", "dr", "mr", "mrs", "ms", "prof", "sr", "jr", "vs", "approx", "mt", "e.g", "i.e", "a.m", "p.m"}
)

# Below this many words a comparison is too noisy to trust ("Got it." vs
# "Sure thing.") -- short sentences are covered by the fragment-flood rule.
_MIN_WORDS_FOR_SIMILARITY_CHECK = 4
# Near-identical wording on masked text. Configurable per processor.
_STUTTER_THRESHOLD = 0.9
# Two QUESTIONS in one reply: the 2026-07-27 paraphrase loop. Configurable.
_QUESTION_THRESHOLD = 0.6
# How many earlier sentences of the response a new one is compared against.
_RECENT_WINDOW = 12
# A "short fragment" is a completed sentence with at most this many normalized
# characters -- the degenerate ".. .. .." flood is entirely made of these.
_SHORT_FRAGMENT_MAX_CHARS = 2
_SHORT_FRAGMENT_FLOOD_THRESHOLD = 4

_PRICE_RE = re.compile(r"₹\s?([\d,]+)")

# Capitalised words that are grammar, not names -- a sentence-initial "Which" or
# a mid-sentence "I" must not be masked as a proper name. Anything else that is
# capitalised ("Nirvi", "Lonavala", "Pets", "Smoking") is treated as one: that
# fails open (two sentences opening with different capitalised words are read
# as different facts and are not cut).
_COMMON_CAPITALISED = frozenset(
    """
    the a an it its this that these those there here we you i im ill ive id they he she my our your his her their
    what whats which who whom whose when where why how is are was were do does did can could would should will shall
    may might must has have had yes no sure okay ok alright great got so and but or if for in on at to of with also
    please thanks thank sorry let lets just now then once again however both each all some any one two three four
    five first second third fourth fifth last next another by from as because since while though although
    unfortunately fortunately maybe perhaps probably welcome hello hi hey namaste right perfect wonderful certainly
    absolutely definitely actually well good nice lovely fine yeah yep nope not never always today tomorrow tonight
    rs inr usd
    aap main hum ji haan nahi kya kaise ye yeh woh toh aur lekin theek accha achha bilkul shukriya kripya mujhe
    hamare hamara aapka aapke kitne kab kahan kaun kyun
    """.split()
)


def _normalize(sentence: str) -> str:
    return re.sub(r"\s+", " ", _NON_WORD_RE.sub(" ", sentence.lower())).strip()


def _word_overlap(a: str, b: str) -> float:
    """Plain word-SET overlap of two already-normalized strings. No longer used by this guard (it compares masked
    sentences, see _masked_overlap) but kept byte-for-byte: silence_watchdog.py imports it, with _normalize, for its
    own repetition-shadow signal on guest transcripts, which must not change."""
    words_a, words_b = set(a.split()), set(b.split())
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / max(len(words_a), len(words_b))


def _prices_in(text: str) -> set[str]:
    """Extracts every ₹-prefixed number as a normalized digit string (commas
    stripped) so "₹18,700" and "18700" compare equal regardless of comma
    formatting. Used only for the exact-number-repeat check (4.2 below) --
    a DIFFERENT number (e.g. a discount re-quote) is real new information
    and must never be treated as a repeat."""
    return {m.replace(",", "") for m in _PRICE_RE.findall(text)}


def _is_non_boundary(before: str, terminators: str) -> bool:
    """True when this single "." does not end a sentence: it follows an
    abbreviation or a single initial ("A. Kumar")."""
    if terminators != ".":
        return False
    words = before.split()
    if not words:
        return False
    word = _EDGE_PUNCT_RE.sub("", words[-1]).lower()
    return word in _ABBREVIATIONS or (len(word) == 1 and word.isalpha())


def split_complete_sentences(buffer: str) -> tuple[list[tuple[str, str]], str]:
    """Splits held text into ([(sentence, trailing_whitespace), ...], remainder).
    Only sentences whose terminator is already followed by whitespace are
    returned -- "32,330" / "4.5" never split, and a terminator at the very end
    of the buffer waits for more text (or the end frame)."""
    sentences: list[tuple[str, str]] = []
    start = 0
    for match in _BOUNDARY_RE.finditer(buffer):
        terminators = buffer[match.start() : match.start(1)].rstrip("\"'”’)]")
        if _is_non_boundary(buffer[start : match.start()], terminators):
            continue
        sentences.append((buffer[start : match.start(1)], match.group(1)))
        start = match.end(1)
    return sentences, buffer[start:]


@dataclass(frozen=True)
class _Analysis:
    """A sentence reduced to what a repeat test compares."""

    tokens: tuple[str, ...]  # words, with every digit run / name replaced by a placeholder
    counts: Counter  # tokens as a multiset, built once so each comparison is a single intersection
    entities: frozenset[str]  # the digit runs and names that were masked
    is_question: bool


def _analyse(sentence: str) -> _Analysis:
    tokens: list[str] = []
    entities: set[str] = set()
    for raw in sentence.split():
        core = _EDGE_PUNCT_RE.sub("", raw)
        if not core:
            continue
        if any(ch.isdigit() for ch in core):
            entities.add(re.sub(r"[,\s]", "", core.lower()))
            tokens.append("<#>")
        elif core[:1].isupper() and re.sub(r"['’]", "", core.lower()) not in _COMMON_CAPITALISED:
            entities.add(core.lower())
            tokens.append("<n>")
        else:
            tokens.extend(_NON_WORD_RE.sub(" ", core.lower()).split())
    return _Analysis(tuple(tokens), Counter(tokens), frozenset(entities), bool(_QUESTION_END_RE.search(sentence)))


def _masked_overlap(a: _Analysis, b: _Analysis) -> float:
    """Shared masked words (as a multiset) over the longer sentence's word count."""
    if not a.tokens or not b.tokens:
        return 0.0
    return sum((a.counts & b.counts).values()) / max(len(a.tokens), len(b.tokens))


def _is_neutral_fragment(normalized: str) -> bool:
    """A digit-only or single-letter sentence ("9", "A"): legitimate in a
    spoken-out phone number or spelling, so it neither counts toward a flood
    nor resets one."""
    return normalized.replace(" ", "").isdigit() or (len(normalized) == 1 and normalized.isalpha())


@dataclass
class _Seen:
    index: int
    text: str
    analysis: _Analysis


@dataclass
class _Trip:
    trigger: str  # "flood" | "overlap" | "structured"
    sentence: str
    matched_index: int | None = None
    matched_text: str | None = None
    score: float | None = None


class RepetitionGuardProcessor(FrameProcessor):
    """Cuts a response short, at a sentence boundary, the moment it starts
    repeating itself. Every sentence is held until it has been judged."""

    def __init__(
        self,
        conversation_state: ConversationState | None = None,
        *,
        stutter_threshold: float = _STUTTER_THRESHOLD,
        question_threshold: float = _QUESTION_THRESHOLD,
    ):
        super().__init__()
        self._state = conversation_state
        self._stutter_threshold = stutter_threshold
        self._question_threshold = question_threshold
        # Cross-RESPONSE memory (deliberately NOT cleared by _reset_response,
        # unlike everything else) -- which already-known structured facts
        # (property name + its exact quoted price) have already been SPOKEN at
        # least once this call. The first time a known fact is said it must be
        # allowed through (that's the tool result actually being spoken, as
        # GOLDEN_RULES requires) -- only a SECOND+ unprompted utterance of the
        # exact same fact is a repeat.
        self._spoken_facts: set[str] = set()
        self._reset_response()

    def _reset_response(self) -> None:
        self._skip_tts: bool | None = None  # the incoming text frames' flags, carried onto the frames re-sent
        self._append_to_context = True
        self._buffer = ""  # text since the last sentence boundary, not yet a sentence
        self._prev_ws = ""  # whitespace that followed the last sentence seen
        self._held: list[tuple[str, str]] = []  # (separator, text) fragments that may yet be part of a flood
        self._seen: list[_Seen] = []
        self._judged = 0
        self._short_streak = 0
        self._cutting = False
        self._dropped = ""

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, LLMFullResponseStartFrame):
            self._reset_response()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMTextFrame):
            if self._cutting:
                # Dropped -- the guest just doesn't hear the rest of this response.
                self._dropped += frame.text
                return
            self._skip_tts, self._append_to_context = frame.skip_tts, frame.append_to_context
            self._buffer += frame.text
            await self._drain(direction, final=False)
            return

        if isinstance(frame, LLMFullResponseEndFrame):
            if not self._cutting:
                await self._drain(direction, final=True)
            if self._cutting:
                frame.metadata[CUT_METADATA_KEY] = True
            self._log_dropped("end")
            self._reset_response()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, InterruptionFrame):
            # The guest barged in: whatever was held was never going to be
            # heard, and speaking it after the interruption would be wrong.
            # Nothing may survive into the next turn.
            self._log_dropped("interruption")
            self._reset_response()
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)

    # --- sentence handling -------------------------------------------------

    async def _drain(self, direction: FrameDirection, *, final: bool) -> None:
        self._buffer = self._buffer.lstrip()
        sentences, self._buffer = split_complete_sentences(self._buffer)
        for position, (sentence, whitespace) in enumerate(sentences):
            if await self._handle(sentence, whitespace, direction):
                # Count the sentences still waiting behind the tripping one as dropped too.
                self._dropped += "".join(text + ws for text, ws in sentences[position + 1 :])
                return
        if not final:
            return
        tail, self._buffer = self._buffer.strip(), ""
        if tail and await self._handle(tail, "", direction):
            return
        await self._flush_held(direction)

    async def _handle(self, sentence: str, whitespace: str, direction: FrameDirection) -> bool:
        """Judges one complete sentence; forwards it (with anything held ahead
        of it), or cuts. Returns True if the response was cut."""
        trip, kind = self._judge(sentence)
        if trip is not None:
            self._cut(trip)
            return True

        separator, self._prev_ws = self._prev_ws, whitespace
        if kind == "fragment" or (kind == "neutral" and self._held):
            # Might still turn out to be part of a flood: hold it, in order.
            self._held.append((separator, sentence))
            return False
        payload = "".join(sep + text for sep, text in self._held) + separator + sentence
        self._held = []
        await self._send(payload, direction)
        return False

    async def _flush_held(self, direction: FrameDirection) -> None:
        if self._held:
            payload = "".join(sep + text for sep, text in self._held)
            self._held = []
            await self._send(payload, direction)

    async def _send(self, payload: str, direction: FrameDirection) -> None:
        frame = LLMTextFrame(payload)
        frame.skip_tts, frame.append_to_context = self._skip_tts, self._append_to_context
        await self.push_frame(frame, direction)

    def _cut(self, trip: _Trip) -> None:
        self._cutting = True
        held = "".join(sep + text for sep, text in self._held)
        self._dropped += held + trip.sentence + " " + self._buffer
        self._held = []
        self._buffer = ""
        logger.warning(
            "RepetitionGuardProcessor: cutting the rest of this response short -- trigger={} sentence={} "
            "matched_index={} matched={} score={} forwarded_after_trip=0 (sentences held until judged)",
            trip.trigger,
            text_field(trip.sentence),
            trip.matched_index,
            text_field(trip.matched_text) if trip.matched_text is not None else None,
            f"{trip.score:.3f}" if trip.score is not None else None,
        )

    def _log_dropped(self, reason: str) -> None:
        if not self._cutting and not self._dropped:
            return
        logger.warning(
            "RepetitionGuardProcessor: dropped after the cut ({}) -- chars={} words={} head={}",
            reason,
            len(self._dropped),
            len(self._dropped.split()),
            text_field(self._dropped, 40),
        )

    # --- judging -------------------------------------------------------------

    def _judge(self, raw_sentence: str) -> tuple[_Trip | None, str]:
        """Returns (trip or None, kind) where kind is "fragment" (a short
        flood candidate), "neutral" (digit-only / single letter) or "normal"."""
        normalized = _normalize(raw_sentence)

        if _is_neutral_fragment(normalized):
            return None, "neutral"

        if len(normalized) <= _SHORT_FRAGMENT_MAX_CHARS:
            self._short_streak += 1
            if self._short_streak >= _SHORT_FRAGMENT_FLOOD_THRESHOLD:
                return _Trip("flood", raw_sentence, score=float(self._short_streak)), "fragment"
            return None, "fragment"
        self._short_streak = 0

        analysis = _analyse(raw_sentence)
        if len(analysis.tokens) >= _MIN_WORDS_FOR_SIMILARITY_CHECK:
            for seen in self._seen:
                if seen.analysis.entities != analysis.entities:
                    continue  # same wording about different things -- parallel facts, not a stutter
                threshold = (
                    self._question_threshold
                    if analysis.is_question and seen.analysis.is_question
                    else self._stutter_threshold
                )
                score = _masked_overlap(analysis, seen.analysis)
                if score >= threshold:
                    return _Trip("overlap", raw_sentence, seen.index, seen.text, score), "normal"

        if self._is_unprompted_structured_repeat(raw_sentence):
            return _Trip("structured", raw_sentence), "normal"

        self._seen.append(_Seen(self._judged, raw_sentence, analysis))
        del self._seen[:-_RECENT_WINDOW]
        self._judged += 1
        return None, "normal"

    def _is_unprompted_structured_repeat(self, raw_sentence: str) -> bool:
        """Phase 4.2: catches a same-fact-different-wording repeat ACROSS
        turns that the within-response check structurally cannot see. Narrowly
        scoped to avoid ever blocking a legitimate second mention of a
        property's name for an unrelated reason (e.g. first recommending it,
        later confirming a booking for it) -- only fires when the sentence
        names an already-known property AND restates the EXACT already-quoted
        price figure for it (not just the name alone), since restating the
        identical number, unprompted, is a much stronger and narrower repeat
        signal than a bare name match."""
        if self._state is None or not self._state.quoted_price:
            return False

        qp = self._state.quoted_price
        property_name = qp.get("property_name", "")
        if not property_name or property_name.lower() not in raw_sentence.lower():
            return False

        sentence_prices = _prices_in(raw_sentence)
        quoted_total_digits = f"{qp['total']:,.0f}".replace(",", "")
        if quoted_total_digits not in sentence_prices:
            return False

        fact_key = f"{property_name.lower()}|{quoted_total_digits}"
        if fact_key in self._spoken_facts:
            return True
        self._spoken_facts.add(fact_key)
        return False
