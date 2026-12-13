import re

import pytest
from loguru import logger
from pipecat.frames.frames import (
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.tests.utils import run_test

from app.voice.conversation_state import ConversationState
from app.voice.repetition_guard import CUT_METADATA_KEY, RepetitionGuardProcessor, split_complete_sentences


def _response(*chunks: str) -> list:
    return [LLMFullResponseStartFrame(), *[LLMTextFrame(c) for c in chunks], LLMFullResponseEndFrame()]


def _spoken_text(down_frames) -> str:
    return "".join(f.text for f in down_frames if isinstance(f, LLMTextFrame))


@pytest.mark.asyncio
async def test_normal_reply_passes_through_unmodified():
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard, frames_to_send=_response("Sure, the Cabana 1BHK sleeps two guests. Interested?")
    )

    assert _spoken_text(down_frames) == "Sure, the Cabana 1BHK sleeps two guests. Interested?"


@pytest.mark.asyncio
async def test_regression_near_duplicate_clarifying_question_gets_cut():
    """Regression for the exact live failure on 2026-07-27: a single
    completion paraphrased 'What's your budget per night?' many times in a
    row instead of asking it once. The sentence that first crosses the
    similarity threshold may still be forwarded (already streamed before its
    own text is judged -- see module docstring's latency trade-off), but
    nothing repeating past that point is."""
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response(
            "What's your budget range per night for each unit? ",
            "We'll tailor some options once I know your budget. ",
            "Could you share the budget you have in mind for each property per night? ",
            "What's your nightly budget per unit? ",
            "Once again, what is your budget for this stay? ",
        ),
    )

    text = _spoken_text(down_frames)
    # The first, real question always gets through.
    assert "budget range per night" in text
    # Whatever comes after the first detected repeat never does.
    assert "Once again" not in text


@pytest.mark.asyncio
async def test_regression_short_fragment_flood_gets_cut():
    """Regression for the live ".. .. .." degenerate-output flood -- too
    short for the word-overlap check, needs its own trigger. Streamed as many
    small chunks, matching how real token-level streaming actually arrives
    (a single giant already-concatenated frame isn't a realistic shape for
    this processor to receive, and can't be cut mid-frame -- cutting only
    ever withholds FUTURE frames)."""
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response("Sure.", *([" .. "] * 30)),
    )

    text = _spoken_text(down_frames)
    assert text.count("..") < 10


@pytest.mark.asyncio
async def test_differently_worded_non_repeating_questions_are_not_flagged():
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response(
            "How many guests will be staying? ",
            "Which dates were you thinking of? ",
            "Do you have a preferred area in Goa? ",
        ),
    )

    text = _spoken_text(down_frames)
    assert "How many guests" in text
    assert "Which dates" in text
    assert "preferred area" in text


@pytest.mark.asyncio
async def test_short_common_acknowledgements_are_not_flagged():
    """Short filler phrases like 'Got it.'/'Sure.' can legitimately repeat
    across different sentences within a reply without being a real
    degenerate loop -- only a flood of very short fragments should trigger."""
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response("Got it. Sure, let's find you a place. Got it, one moment please."),
    )

    text = _spoken_text(down_frames)
    assert "let's find you a place" in text
    assert "one moment please" in text


@pytest.mark.asyncio
async def test_cut_state_resets_between_responses():
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response("What's your budget? ", "What's your budget for the stay? ")
        + _response("Sure, how can I help you today?"),
    )

    text_frames = [f.text for f in down_frames if isinstance(f, LLMTextFrame)]
    # Second response must not be suppressed just because the first one was cut.
    assert text_frames[-1] == "Sure, how can I help you today?"


@pytest.mark.asyncio
async def test_final_sentence_with_no_trailing_text_is_still_recorded_for_structured_repeat():
    """Regression found while building Phase 4.2: a response whose final
    sentence has no trailing text after it (the common case -- a reply that
    just ends, e.g. "That comes to ₹18,700 total for Ocean View Villa.")
    previously left that sentence sitting in _sentence_buffer forever,
    un-judged and un-recorded -- _consume only ever judges parts[:-1]. This
    matters specifically for Phase 4.2's structured cross-turn check
    (_spoken_facts persists across responses, unlike _seen_sentences, which
    intentionally resets -- see test_cut_state_resets_between_responses):
    without this fix, the single most common real shape (a price quote as
    the ENTIRE/final sentence of a reply) would never register as
    "already spoken" at all, silently defeating the whole point of 4.2 for
    the realistic case, not just an edge case."""
    state = ConversationState()
    state.record_quoted_price("Ocean View Villa", "2026-08-10", "2026-08-12", 18700)
    guard = RepetitionGuardProcessor(state)

    # Turn 1: the quote as the ENTIRE response, no trailing text after it --
    # exactly the shape that previously went unrecorded.
    await run_test(
        guard,
        frames_to_send=_response("That comes to ₹18,700 total for Ocean View Villa."),
    )
    assert guard._spoken_facts, "the final/only sentence of turn 1 must have been recorded"

    # Turn 2 (a separate, later response): reworded restatement of the same
    # fact. Must be caught -- proving turn 1's final sentence really was
    # recorded via the LLMFullResponseEndFrame flush, not silently dropped.
    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response(
            "Just to confirm, Ocean View Villa comes to ₹18,700 for your stay. ",
            "This should not be heard.",
        ),
    )

    text = _spoken_text(down_frames)
    assert "This should not be heard" not in text


@pytest.mark.asyncio
async def test_first_utterance_of_a_quoted_price_is_never_cut():
    """The tool result actually being spoken for the first time (required by
    GOLDEN_RULES) must never be treated as a repeat, even though the exact
    fact is already sitting in ConversationState.quoted_price by the time
    this response streams -- state.quoted_price is set the moment
    get_pricing fires, one turn BEFORE the model actually says the number."""
    state = ConversationState()
    state.record_quoted_price("Ocean View Villa", "2026-08-10", "2026-08-12", 18700)
    guard = RepetitionGuardProcessor(state)

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response("That comes to ₹18,700 total for Ocean View Villa, all inclusive."),
    )

    text = _spoken_text(down_frames)
    assert "18,700" in text


@pytest.mark.asyncio
async def test_reworded_repeat_of_the_same_quoted_price_across_turns_is_cut():
    """Phase 4.2 (documentation/agent-conversation-improvement.md):
    reproduces the plan's own example -- 'As I mentioned, the villa in Goa
    is available' vs. an earlier 'The Ocean View villa is open for those
    dates' -- low word overlap, same fact repeated. Here: the SAME price
    restated in different words a turn later, with nothing new asked."""
    state = ConversationState()
    state.record_quoted_price("Ocean View Villa", "2026-08-10", "2026-08-12", 18700)
    guard = RepetitionGuardProcessor(state)

    # Turn 1: the real, first utterance of the quote.
    await run_test(
        guard,
        frames_to_send=_response("That comes to ₹18,700 total for Ocean View Villa, all inclusive."),
    )

    # Turn 2 (a LATER, separate response): reworded restatement of the exact
    # same fact, unprompted -- must be caught even though word overlap with
    # turn 1's sentence is low (this is exactly what the within-response
    # check in trigger 1 cannot see, since _seen_sentences reset between
    # responses).
    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response(
            "Just to confirm, Ocean View Villa comes to ₹18,700 for your stay. ",
            "This should not be heard.",
        ),
    )

    text = _spoken_text(down_frames)
    assert "This should not be heard" not in text


@pytest.mark.asyncio
async def test_different_price_for_same_property_is_not_flagged_as_repeat():
    """A DIFFERENT number (e.g. a discount re-quote, or a different date
    range) is real new information and must never be treated as a repeat --
    only restating the EXACT same figure is a repeat signal."""
    state = ConversationState()
    state.record_quoted_price("Ocean View Villa", "2026-08-10", "2026-08-12", 18700)
    guard = RepetitionGuardProcessor(state)

    await run_test(
        guard,
        frames_to_send=_response("That comes to ₹18,700 total for Ocean View Villa, all inclusive."),
    )

    # A guest pushed back and a discount was applied -- a genuinely new number.
    state.record_quoted_price("Ocean View Villa", "2026-08-10", "2026-08-12", 16000)
    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response("With the discount, Ocean View Villa comes to ₹16,000 total."),
    )

    text = _spoken_text(down_frames)
    assert "16,000" in text


@pytest.mark.asyncio
async def test_mentioning_the_same_property_name_for_an_unrelated_reason_is_not_flagged():
    """The guard must not become 'never say this property's name twice' --
    a legitimate second mention (e.g. confirming a booking) that doesn't
    restate the exact quoted price must pass through untouched."""
    state = ConversationState()
    state.record_quoted_price("Ocean View Villa", "2026-08-10", "2026-08-12", 18700)
    guard = RepetitionGuardProcessor(state)

    await run_test(
        guard,
        frames_to_send=_response("That comes to ₹18,700 total for Ocean View Villa, all inclusive."),
    )

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response("Great, I've noted Ocean View Villa for your booking under that name."),
    )

    text = _spoken_text(down_frames)
    assert "noted Ocean View Villa for your booking" in text


@pytest.mark.asyncio
async def test_no_conversation_state_is_a_no_op_for_structured_check():
    """Every existing call site/test that constructs this processor without
    a ConversationState must keep working unchanged -- the structured
    cross-turn check is simply skipped."""
    guard = RepetitionGuardProcessor()

    await run_test(
        guard,
        frames_to_send=_response("That comes to ₹18,700 total for Ocean View Villa, all inclusive."),
    )
    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response("Just to confirm, Ocean View Villa comes to ₹18,700 for your stay."),
    )

    text = _spoken_text(down_frames)
    assert "18,700" in text


# ---------------------------------------------------------------------------
# 2026-12-13 rewrite: sentences are HELD until judged, parallel facts are not a
# stutter, and a cut never leaves a fragment. Regression: live session 99cef32b,
# options 1 and 2 plus a lone "The" were spoken, then silence.
# ---------------------------------------------------------------------------

_OPT_1 = "The first option is Wisteria Way in Lonavala at 32,330 rupees per night, fitting up to 20 guests."
_OPT_2 = "The second option is Nirvi in Lonavala at 38,160 rupees per night, fitting up to 35 guests."
_OPT_3 = "The third option is Sun View in Lonavala at 38,160 rupees per night, also fitting up to 35 guests."
_OPT_4 = "The fourth option is Ohana Escapes in Lonavala at 39,220 rupees per night, fitting up to 20 guests."
_OPT_5 = "The fifth option is Pearl White in Lonavala at 40,280 rupees per night, fitting up to 30 guests."
_QUESTION = "Which one would you like to hear more about?"

# Every one of these is a list of parallel facts or a legitimate short run, and must be spoken untouched.
_MUST_PASS = {
    "three_options_and_question": " ".join([_OPT_1, _OPT_2, _OPT_3, _QUESTION]),
    "five_options_and_question": " ".join([_OPT_1, _OPT_2, _OPT_3, _OPT_4, _OPT_5, _QUESTION]),
    "options_identical_except_the_name": (
        "The option is Nirvi in Lonavala at 38,160 rupees per night, fitting up to 35 guests. "
        "The option is Sun View in Lonavala at 38,160 rupees per night, fitting up to 35 guests."
    ),
    "decimals": "Nirvi is rated 4.5 out of 5 by guests. Sun View is rated 4.5 out of 5 by guests.",
    "pets_and_smoking": "Pets are not allowed at Nirvi. Smoking is not allowed at Nirvi.",
    "amenities_as_sentences": "It has a private pool. It has a lake view.",
    "check_in_and_check_out": "The check-in time at Nirvi is 2 PM. The check-out time at Nirvi is 11 AM.",
    "phone_in_groups": "Your number is plus nine one. eight one three. three zero. zero two. five two. six three two one.",
    "phone_one_digit_at_a_time": "Your number is plus 9. 1. 8. 1. 3. 3. 0. 0. 2. 5. 2. 6. 3. 2. 1.",
    "abbreviations": "Rs. 5,000 a night is the rate. Dr. Rao will call you at 2 p.m. We open at nine.",
}


def _word_tokens(text: str) -> list[str]:
    """LLM-style tokens: a leading space on every word (" The")."""
    return re.findall(r"\s?\S+", text)


def _char_chunks(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


_CHUNKINGS = {
    "word_tokens": lambda text: _word_tokens(text),
    "chars_1": lambda text: _char_chunks(text, 1),  # splits inside "32,330." and "4.5"
    "chars_3": lambda text: _char_chunks(text, 3),
    "chars_7": lambda text: _char_chunks(text, 7),
    "whole": lambda text: [text],
}


def _forwarded(down_frames) -> list[str]:
    return [f.text for f in down_frames if isinstance(f, LLMTextFrame)]


@pytest.fixture
def log_lines():
    lines: list[str] = []
    handler_id = logger.add(lambda message: lines.append(message.record["message"]), level="INFO", format="{message}")
    yield lines
    logger.remove(handler_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunking", list(_CHUNKINGS))
@pytest.mark.parametrize("case", list(_MUST_PASS))
async def test_parallel_facts_and_legitimate_runs_are_spoken_untouched_in_order(case, chunking, log_lines):
    text = _MUST_PASS[case]
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(guard, frames_to_send=_response(*_CHUNKINGS[chunking](text)))

    assert _spoken_text(down_frames) == text
    # No fragment: every forwarded piece is a whole sentence.
    assert all(re.search(r"[.!?]$", piece.strip()) for piece in _forwarded(down_frames))
    assert not any("cutting the rest of this response" in line for line in log_lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunking", list(_CHUNKINGS))
async def test_the_same_sentence_repeated_three_times_is_cut_with_no_fragment(chunking, log_lines):
    sentence = "I can check the availability for those dates right now."
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(guard, frames_to_send=_response(*_CHUNKINGS[chunking](" ".join([sentence] * 3))))

    assert _spoken_text(down_frames) == sentence
    trip = [line for line in log_lines if "cutting the rest of this response" in line]
    assert len(trip) == 1 and "trigger=overlap" in trip[0] and "matched_index=0" in trip[0]
    assert any("dropped after the cut" in line and "chars=" in line for line in log_lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunking", list(_CHUNKINGS))
async def test_a_sentence_repeated_verbatim_after_an_intervening_sentence_is_cut(chunking):
    first = "What is your budget per night for this stay?"
    middle = "We will tailor some options around it."
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard, frames_to_send=_response(*_CHUNKINGS[chunking](f"{first} {middle} {first} Anything else?"))
    )

    assert _spoken_text(down_frames) == f"{first} {middle}"


@pytest.mark.asyncio
@pytest.mark.parametrize("chunking", list(_CHUNKINGS))
async def test_a_punctuation_flood_is_cut_and_leaves_nothing_behind(chunking, log_lines):
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(guard, frames_to_send=_response(*_CHUNKINGS[chunking](".. .. .. .. .. ..")))

    assert _spoken_text(down_frames) == ""
    assert any("trigger=flood" in line for line in log_lines)


@pytest.mark.asyncio
async def test_a_flood_after_a_real_sentence_leaves_only_that_sentence():
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard, frames_to_send=_response("Sure, I can help with that. ", *([".. "] * 20))
    )

    assert _spoken_text(down_frames) == "Sure, I can help with that."


@pytest.mark.asyncio
async def test_fragments_that_turn_out_not_to_be_a_flood_are_released_in_order():
    guard = RepetitionGuardProcessor()
    text = "Hmm. . . Let me check that for you."

    down_frames, _ = await run_test(guard, frames_to_send=_response(*_word_tokens(text)))

    assert _spoken_text(down_frames) == text


@pytest.mark.asyncio
async def test_a_cut_never_forwards_the_first_token_of_the_next_sentence():
    """The live leak: the duplicate sentence was judged only after the first
    token of the following sentence (" The") had already gone downstream."""
    guard = RepetitionGuardProcessor()
    first = "The first option is Wisteria Way in Lonavala at 32,330 rupees per night, fitting up to 20 guests."

    down_frames, _ = await run_test(
        guard, frames_to_send=_response(*_word_tokens(f"{first} {first} The third option is Sun View."))
    )

    assert _spoken_text(down_frames) == first
    assert not _spoken_text(down_frames).rstrip().endswith("The")


@pytest.mark.asyncio
async def test_the_end_frame_of_a_cut_response_is_marked_for_downstream_guards():
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(guard, frames_to_send=_response(*_word_tokens(" ".join(["Please share your dates with me."] * 3))))

    ends = [f for f in down_frames if isinstance(f, LLMFullResponseEndFrame)]
    assert ends and ends[-1].metadata.get(CUT_METADATA_KEY) is True


@pytest.mark.asyncio
async def test_an_uncut_response_end_frame_is_not_marked():
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(guard, frames_to_send=_response(*_word_tokens(_MUST_PASS["three_options_and_question"])))

    ends = [f for f in down_frames if isinstance(f, LLMFullResponseEndFrame)]
    assert ends and CUT_METADATA_KEY not in ends[-1].metadata


@pytest.mark.asyncio
async def test_the_trip_log_names_trigger_sentence_match_score_and_what_was_dropped(log_lines):
    guard = RepetitionGuardProcessor()
    sentence = "I can check the availability for those dates right now."

    await run_test(guard, frames_to_send=_response(*_word_tokens(f"{sentence} {sentence} And then some more words follow.")))

    trip = next(line for line in log_lines if "cutting the rest of this response" in line)
    assert "trigger=overlap" in trip and "matched_index=0" in trip and "score=1.000" in trip
    assert "forwarded_after_trip=0" in trip
    # Guest text is masked to length + hash unless DIAGNOSTIC_LOG_TEXT=1.
    assert "I can check" not in trip and "<len=" in trip
    dropped = next(line for line in log_lines if "dropped after the cut" in line)
    assert "chars=" in dropped and "words=" in dropped and "head=" in dropped


@pytest.mark.asyncio
async def test_stutter_threshold_is_configurable():
    # Equal entities (none), 7 of 8 words shared: 0.875 -- below the default 0.9, above 0.8.
    one = "We can arrange airport pickup on request."
    two = "We can arrange airport pickup on request today."

    async def spoken(guard):
        down_frames, _ = await run_test(guard, frames_to_send=_response(f"{one} ", f"{two} ", "Anything else?"))
        return _spoken_text(down_frames)

    assert "today" in await spoken(RepetitionGuardProcessor())
    assert "today" not in await spoken(RepetitionGuardProcessor(stutter_threshold=0.8))


@pytest.mark.asyncio
async def test_a_changed_number_is_new_information_not_a_stutter():
    guard = RepetitionGuardProcessor()
    text = "The total for your stay comes to 18,700 rupees today. The total for your stay comes to 16,000 rupees today."

    down_frames, _ = await run_test(guard, frames_to_send=_response(*_word_tokens(text)))

    assert _spoken_text(down_frames) == text


@pytest.mark.asyncio
async def test_a_paraphrased_question_loop_is_still_caught_at_the_question_threshold():
    """The 2026-07-27 failure shape: same clarifying question reworded."""
    guard = RepetitionGuardProcessor()

    down_frames, _ = await run_test(
        guard,
        frames_to_send=_response(
            *_word_tokens(
                "What's your budget range per night for each unit? What's your nightly budget per unit? Anything else?"
            )
        ),
    )

    assert _spoken_text(down_frames) == "What's your budget range per night for each unit?"


@pytest.mark.asyncio
async def test_interruption_drops_held_text_and_nothing_survives_into_the_next_turn():
    """Driven directly (run_test's harness cancels its own queue on an InterruptionFrame). pipecat logs a harmless
    RuntimeWarning because this processor was never started."""
    guard = RepetitionGuardProcessor()
    forwarded: list[LLMTextFrame] = []

    async def collect(frame, direction=FrameDirection.DOWNSTREAM):
        if isinstance(frame, LLMTextFrame):
            forwarded.append(frame)

    guard.push_frame = collect
    sentence = "I can check the availability for those dates right now."
    await guard.process_frame(LLMFullResponseStartFrame(), FrameDirection.DOWNSTREAM)
    for token in _word_tokens(f"{sentence} {sentence} The third op"):
        await guard.process_frame(LLMTextFrame(token), FrameDirection.DOWNSTREAM)
    assert guard._cutting is True
    await guard.process_frame(InterruptionFrame(), FrameDirection.DOWNSTREAM)

    assert guard._cutting is False and guard._buffer == "" and guard._held == [] and guard._seen == []

    # The next turn starts clean: the same sentence is NOT treated as a repeat of the interrupted turn's.
    await guard.process_frame(LLMFullResponseStartFrame(), FrameDirection.DOWNSTREAM)
    await guard.process_frame(LLMTextFrame(sentence), FrameDirection.DOWNSTREAM)
    await guard.process_frame(LLMFullResponseEndFrame(), FrameDirection.DOWNSTREAM)
    assert "".join(f.text for f in forwarded) == sentence + sentence


@pytest.mark.asyncio
async def test_a_response_with_no_end_frame_does_not_leak_into_the_next_start():
    guard = RepetitionGuardProcessor()
    forwarded: list[LLMTextFrame] = []

    async def collect(frame, direction=FrameDirection.DOWNSTREAM):
        if isinstance(frame, LLMTextFrame):
            forwarded.append(frame)

    guard.push_frame = collect
    await guard.process_frame(LLMFullResponseStartFrame(), FrameDirection.DOWNSTREAM)
    await guard.process_frame(LLMTextFrame("Half a sentence that never"), FrameDirection.DOWNSTREAM)
    await guard.process_frame(LLMFullResponseStartFrame(), FrameDirection.DOWNSTREAM)
    await guard.process_frame(LLMTextFrame("Fresh start here."), FrameDirection.DOWNSTREAM)
    await guard.process_frame(LLMFullResponseEndFrame(), FrameDirection.DOWNSTREAM)

    assert "".join(f.text for f in forwarded) == "Fresh start here."


@pytest.mark.parametrize(
    "text, expected_sentences, expected_rest",
    [
        ("It is 4.5 stars. Next", ["It is 4.5 stars."], "Next"),
        ("It is 4.", [], "It is 4."),
        ("It is 4.5", [], "It is 4.5"),
        ("At 32,330. The next", ["At 32,330."], "The next"),
        ("Rs. 5,000 a night. Done", ["Rs. 5,000 a night."], "Done"),
        ("Dr. Rao is here. Hi", ["Dr. Rao is here."], "Hi"),
        ("Ask A. Kumar today. Bye", ["Ask A. Kumar today."], "Bye"),
        ("Open at 2 p.m. We close at 9. Bye", ["Open at 2 p.m. We close at 9."], "Bye"),
        ("Really? Yes! Fine. ", ["Really?", "Yes!", "Fine."], ""),
        ("He said \"stop.\" Then left. Ok", ["He said \"stop.\"", "Then left."], "Ok"),
        ("Wait... what. Next", ["Wait...", "what."], "Next"),
        ("पहला विकल्प। दूसरा विकल्प। ", ["पहला विकल्प।", "दूसरा विकल्प।"], ""),
    ],
)
def test_sentence_splitting_never_splits_inside_numbers_abbreviations_or_initials(text, expected_sentences, expected_rest):
    sentences, rest = split_complete_sentences(text)
    # "Open at 2 p.m. We close at 9. Bye": "p.m." is not a boundary, the "9." is.
    assert [s for s, _ in sentences] == expected_sentences
    assert rest == expected_rest
