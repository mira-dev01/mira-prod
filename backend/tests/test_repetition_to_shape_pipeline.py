"""End to end: RepetitionGuardProcessor -> PropertyRecommendationGuardProcessor -> ResponseShapeValidatorProcessor,
in the pipeline's own order. Regression for live session 99cef32b (2026-12-12): recommend_properties returned three
options, the model wrote three same-shaped option sentences and a closing question, and the guest heard options 1
and 2 plus a lone "The" -- option 3 and the question were never spoken.
"""

import re
import uuid

import pytest
from loguru import logger
from pipecat.frames.frames import (
    FunctionCallFromLLM,
    FunctionCallsStartedFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.tests.utils import run_test

from app.services.property.card import PropertyCard
from app.services.property.pitch_formatter import RecommendationResult
from app.voice.conversation_state import ConversationState
from app.voice.property_recommendation_guard import PropertyRecommendationGuardProcessor
from app.voice.repetition_guard import RepetitionGuardProcessor
from app.voice.response_shape_guard import ResponseShapeValidatorProcessor

_S1 = "The first option is Wisteria Way in Lonavala at 32,330 rupees per night, fitting up to 20 guests."
_S2 = "The second option is Nirvi in Lonavala at 38,160 rupees per night, fitting up to 35 guests."
_S3 = "The third option is Sun View in Lonavala at 38,160 rupees per night, also fitting up to 35 guests."
_Q = "Which one would you like to hear more about?"
_FULL = " ".join([_S1, _S2, _S3, _Q])

_OPTIONS = [("Wisteria Way", 32330, 20), ("Nirvi", 38160, 35), ("Sun View", 38160, 35)]


def _card(name: str, price: float, guests: int) -> PropertyCard:
    return PropertyCard(
        property_id=uuid.uuid4(),
        spoken_name=name,
        display_name=name,
        city="Lonavala",
        property_type=None,
        bedroom_count=None,
        base_price=price,
        max_guests=guests,
        top_amenities=[],
        usp=None,
        match_reasons=[],
        comparison_note="",
        is_premium=False,
        amenity_checklist="",
    )


def _tokens(text: str) -> list[str]:
    """LLM-style tokens with a leading space (" The") -- the shape that leaked."""
    return re.findall(r"\s?\S+", text)


class _ToolResultStandIn(FrameProcessor):
    """What tools.py's recommend_properties wrapper does between the call and the spoken reply: store what was
    returned in ConversationState. Sits just before the shape guard; it fires on the first response start after
    the call, which is when the tool result has landed."""

    def __init__(self, state: ConversationState):
        super().__init__()
        self._state = state
        self._pending = False

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, FunctionCallsStartedFrame):
            self._pending = True
        elif isinstance(frame, LLMFullResponseStartFrame) and self._pending:
            self._pending = False
            self._state.record_recommendations(
                [
                    {"property_id": str(i), "name": name, "price": price, "guests": guests}
                    for i, (name, price, guests) in enumerate(_OPTIONS)
                ]
            )
        await self.push_frame(frame, direction)


def _call_started() -> FunctionCallsStartedFrame:
    return FunctionCallsStartedFrame(
        function_calls=[
            FunctionCallFromLLM(function_name="recommend_properties", tool_call_id="tc_1", arguments={}, context=None)
        ]
    )


def _pipeline() -> Pipeline:
    state = ConversationState()
    property_guard = PropertyRecommendationGuardProcessor()
    property_guard.record_tool_result(
        "recommend_properties", RecommendationResult(options=[_card(*option) for option in _OPTIONS])
    )
    return Pipeline(
        [
            RepetitionGuardProcessor(state),
            property_guard,
            _ToolResultStandIn(state),
            ResponseShapeValidatorProcessor(conversation_state=state),
        ]
    )


@pytest.fixture
def log_lines():
    lines: list[str] = []
    handler_id = logger.add(lambda message: lines.append(message.record["message"]), level="INFO", format="{message}")
    yield lines
    logger.remove(handler_id)


def _response(tokens: list[str]) -> list:
    return [LLMFullResponseStartFrame(), *[LLMTextFrame(t) for t in tokens], LLMFullResponseEndFrame()]


def _spoken(down_frames) -> str:
    return "".join(f.text for f in down_frames if isinstance(f, LLMTextFrame))


@pytest.mark.asyncio
async def test_the_three_option_reply_is_spoken_whole_through_the_real_guard_chain(log_lines):
    down_frames, _ = await run_test(_pipeline(), frames_to_send=[_call_started(), *_response(_tokens(_FULL))])

    assert _spoken(down_frames) == _FULL
    assert not any("cutting the rest of this response" in line for line in log_lines)
    assert not any("mid-clause" in line for line in log_lines)
    assert not any(line.startswith("options_not_spoken") for line in log_lines)
    final = [line for line in log_lines if line.startswith("response_shape_final_text")]
    assert len(final) == 1 and "upstream_cut=False" in final[0]


@pytest.mark.asyncio
async def test_a_real_loop_is_cut_cleanly_with_no_stray_fragment_and_the_miss_is_logged(log_lines):
    """The model repeats option 1 verbatim and then starts another sentence. The cut must land on the sentence
    boundary: nothing of the repeat, and none of the next sentence's first token, reaches the guest."""
    text = f"{_S1} {_S1} The second option is Nirvi."

    down_frames, _ = await run_test(_pipeline(), frames_to_send=[_call_started(), *_response(_tokens(text))])

    assert _spoken(down_frames) == _S1
    assert any("trigger=overlap" in line for line in log_lines)
    assert not any("ends mid-clause" in line for line in log_lines)
    missing = [line for line in log_lines if line.startswith("options_not_spoken")]
    assert len(missing) == 1 and "Nirvi" in missing[0] and "Sun View" in missing[0]
    assert any("upstream_cut=True" in line for line in log_lines if line.startswith("response_shape_final_text"))


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 11])
async def test_the_three_option_reply_survives_arbitrary_chunk_boundaries(chunk, log_lines):
    tokens = [_FULL[i : i + chunk] for i in range(0, len(_FULL), chunk)]  # splits inside "32,330." etc.

    down_frames, _ = await run_test(_pipeline(), frames_to_send=[_call_started(), *_response(tokens)])

    assert _spoken(down_frames) == _FULL


# --- 2026-12-13: every property is offered; the tiered and merged replies must reach TTS whole ---

_EIGHT = [
    ("Wisteria Way", 32330, 20), ("Nirvi", 38160, 35), ("Sun View", 38160, 35), ("Ohana Escapes", 39220, 20),
    ("Pearl White", 40280, 30), ("Turf Villa", 49820, 35), ("Casa White", 72080, 45), ("Younity Villa", 84800, 45),
]
_TIERED = (
    "On the lower end we have Wisteria Way, Nirvi and Sun View, around 32,000 to 38,000 a night. "
    "Slightly higher, Ohana Escapes, Pearl White and Turf Villa, around 39,000 to 50,000. "
    "And at the higher end, Casa White and Younity Villa, from about 72,000. "
    "Would you like me to describe any of them, or narrow by budget, guests or amenities?"
)
_MERGED = (
    "Wisteria Way is 32,330 a night for up to 20 guests. "
    "Nirvi and Sun View are both 38,160 a night for up to 35 guests; Nirvi has the private pool, "
    "Sun View has the bathtub. Which of them would you like to hear more about?"
)
_OVERVIEW = (
    "I have 20 places that fit. Ten are on the lower end, around 19,000 to 32,000 a night, such as The Top, "
    "Star Meadows and Aqua Lake. Eight are slightly higher, around 38,000 to 50,000, such as Nature Vista, Nirvi "
    "and Sun View. And two are at the higher end, from about 72,000, Casa White and Younity Villa. What budget do "
    "you have in mind?"
)


class _StoreOptions(FrameProcessor):
    """What tools.py's recommend_properties wrapper does between the call and the spoken reply, for any option set."""

    def __init__(self, state: ConversationState, result: RecommendationResult):
        super().__init__()
        self._state, self._result, self._pending = state, result, False

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, FunctionCallsStartedFrame):
            self._pending = True
        elif isinstance(frame, LLMFullResponseStartFrame) and self._pending:
            self._pending = False
            aloud = self._result.names_expected_aloud()
            self._state.record_recommendations(
                [
                    {"property_id": str(c.property_id), "name": c.spoken_name, "price": c.nightly_rate,
                     "guests": c.max_guests, "name_aloud": c.property_id in aloud}
                    for c in self._result.options
                ]
            )
        await self.push_frame(frame, direction)


def _pipeline_for(result: RecommendationResult) -> Pipeline:
    state = ConversationState()
    property_guard = PropertyRecommendationGuardProcessor()
    property_guard.record_tool_result("recommend_properties", result)
    return Pipeline(
        [
            RepetitionGuardProcessor(state),
            property_guard,
            _StoreOptions(state, result),
            ResponseShapeValidatorProcessor(conversation_state=state),
        ]
    )


def _eight_result() -> RecommendationResult:
    return RecommendationResult(options=[_card(*option) for option in _EIGHT])


def _twenty_result() -> RecommendationResult:
    named = ["The Top", "Star Meadows", "Aqua Lake"] + [f"Lower {i}" for i in range(7)]
    mid = ["Nature Vista", "Nirvi", "Sun View"] + [f"Mid {i}" for i in range(5)]
    options = [_card(n, 19000 + 1000 * i, 18) for i, n in enumerate(named)]
    options += [_card(n, 38000 + 1500 * i, 30) for i, n in enumerate(mid)]
    options += [_card("Casa White", 72080, 45), _card("Younity Villa", 84800, 45)]
    return RecommendationResult(options=options)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk", [0, 1, 3, 7])  # 0 = word tokens with a leading space, the shape the LLM streams
async def test_the_tiered_reply_reaches_tts_completely(chunk, log_lines):
    tokens = _tokens(_TIERED) if chunk == 0 else [_TIERED[i : i + chunk] for i in range(0, len(_TIERED), chunk)]

    down_frames, _ = await run_test(
        _pipeline_for(_eight_result()), frames_to_send=[_call_started(), *_response(tokens)]
    )

    assert _spoken(down_frames) == _TIERED
    assert not any("cutting the rest of this response" in line for line in log_lines)
    assert not any("mid-clause" in line for line in log_lines)
    assert not any(line.startswith("options_not_spoken") for line in log_lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk", [0, 1, 4])
async def test_the_merged_same_price_reply_reaches_tts_completely(chunk, log_lines):
    result = RecommendationResult(options=[_card(*option) for option in _EIGHT[:3]])
    tokens = _tokens(_MERGED) if chunk == 0 else [_MERGED[i : i + chunk] for i in range(0, len(_MERGED), chunk)]

    down_frames, _ = await run_test(_pipeline_for(result), frames_to_send=[_call_started(), *_response(tokens)])

    assert _spoken(down_frames) == _MERGED
    assert not any("cutting the rest of this response" in line for line in log_lines)
    assert not any(line.startswith("options_not_spoken") for line in log_lines)


@pytest.mark.asyncio
async def test_the_overview_reply_reaches_tts_whole_and_does_not_log_unnamed_options(log_lines):
    result = _twenty_result()
    assert result.presentation == "overview"

    down_frames, _ = await run_test(
        _pipeline_for(result), frames_to_send=[_call_started(), *_response(_tokens(_OVERVIEW))]
    )

    assert _spoken(down_frames) == _OVERVIEW
    assert not any("cutting the rest of this response" in line for line in log_lines)
    # 17 of the 20 were deliberately not read out, and that is not a miss
    assert not any(line.startswith("options_not_spoken") for line in log_lines)


@pytest.mark.asyncio
async def test_a_tier_list_that_skips_a_property_is_logged_but_still_spoken(log_lines):
    skipped = _TIERED.replace("Pearl White ", "")  # the model dropped one name
    down_frames, _ = await run_test(
        _pipeline_for(_eight_result()), frames_to_send=[_call_started(), *_response(_tokens(skipped))]
    )

    assert _spoken(down_frames) == skipped
    missing = [line for line in log_lines if line.startswith("options_not_spoken")]
    assert len(missing) == 1 and "Pearl White" in missing[0]
