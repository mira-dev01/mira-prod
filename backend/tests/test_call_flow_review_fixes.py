"""Faults found reviewing the call-flow fixes: a free claim let through, a double apology, an escalation lost to an
interruption, and smaller ones."""

import asyncio

import pytest
from pipecat.frames.frames import (
    FunctionCallCancelFrame,
    FunctionCallFromLLM,
    FunctionCallsStartedFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.services.groq.llm import GroqLLMService
from pipecat.tests.utils import run_test
from pipecat.transcriptions.language import Language

from app.observability import health
from app.observability import middleware
from app.services import tool_handlers
from app.voice import pipeline
from app.voice.conversation_state import ConversationState
from app.voice.escalation_phrase_guard import EscalationPhraseGuardProcessor
from app.voice.kb_grounding_guard import SupportCorpus, analyze_money
from app.voice.low_confidence_transcript_guard import classify_transcript, is_weak_fragment
from app.voice.tools import build_voice_tools


def _blocked(sentence: str) -> bool:
    corpus = SupportCorpus()
    corpus.add_tool_text(
        "Amenities: Private balcony, Air conditioning, Heating, Television. Early check-in costs 500 rupees. "
        "Late checkout on request. Towels provided. Airport transfer on request.",
        "search_faq",
    )
    return any(not f.passed for f in analyze_money(sentence, corpus))


@pytest.mark.parametrize(
    "sentence",
    [
        "Early check-in is included.",
        "Late checkout is included.",
        "Towels are included.",
        "The room includes a private balcony and towels.",
        "The room includes a jacuzzi.",
    ],
)
def test_timings_services_and_unlisted_things_are_never_exempt(sentence):
    assert _blocked(sentence)


@pytest.mark.parametrize(
    "sentence",
    ["The room includes AC.", "The room includes a private balcony and heating.", "A TV is included."],
)
def test_listed_room_features_are_exempt(sentence):
    assert not _blocked(sentence)


@pytest.mark.parametrize(
    "language,line", [(Language.EN_IN, pipeline._LLM_TOTAL_FAILURE_TEXT), (Language.HI_IN, pipeline._LLM_FAILURE_LINE_HI)]
)
async def test_a_failed_model_call_apologises_once(monkeypatch, language, line):
    llm = pipeline._FallbackGroqLLMService(api_key="test", settings=GroqLLMService.Settings(model="m"))
    llm.set_spoken_language_provider(lambda: language)
    spoken = []

    async def capture(frame, *args, **kwargs):
        spoken.append(frame.text)

    async def fail(context, gap):
        raise RuntimeError("tool call validation failed")

    async def base(self, context):
        await self.get_chat_completions(context)

    monkeypatch.setattr(llm, "push_frame", capture)
    monkeypatch.setattr(llm, "_complete_with_failover", fail)
    monkeypatch.setattr(GroqLLMService, "_process_context", base)

    with pytest.raises(RuntimeError):
        await llm._process_context(None)
    assert spoken == [line]


class _Params:
    class context:
        @staticmethod
        def get_messages():
            return [{"role": "user", "content": "There is a strong smell of gas"}]

    async def result_callback(self, result, *, properties=None):
        pass


async def test_an_interrupted_escalation_is_still_saved_and_flagged_only_then(monkeypatch):
    release, saved = asyncio.Event(), asyncio.Event()

    async def slow_ticket(db, args, *rest, **kwargs):
        await release.wait()
        saved.set()
        return "raised"

    monkeypatch.setattr(tool_handlers, "handle_escalate_to_host", slow_ticket)
    state = ConversationState()
    tools = build_voice_tools(call_session_id=None, property_id=None, host_user_id=None, conversation_state=state)
    escalate = next(t for t in tools if t.__name__ == "escalate_to_host")

    call = asyncio.create_task(escalate(_Params(), reason="gas smell", urgency="medium"))
    await asyncio.sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not state.escalated and not state.escalation_emergency  # nothing saved yet, so nothing claimed

    release.set()
    await asyncio.wait_for(saved.wait(), 1)
    await asyncio.sleep(0.05)
    assert state.escalated and state.escalation_emergency


async def test_a_cancelled_escalation_does_not_switch_the_backstop_off():
    raised = []

    async def raise_ticket(claim: str) -> None:
        raised.append(claim)

    guard = EscalationPhraseGuardProcessor(ConversationState(), on_unbacked_claim=raise_ticket)
    call = FunctionCallFromLLM(function_name="request_host_transfer", tool_call_id="tc", arguments={}, context=None)
    await run_test(
        guard,
        frames_to_send=[
            FunctionCallsStartedFrame(function_calls=[call]),
            FunctionCallCancelFrame(function_name="request_host_transfer", tool_call_id="tc"),
            LLMFullResponseStartFrame(),
            LLMTextFrame("I've let the host know."),
            LLMFullResponseEndFrame(),
        ],
    )
    await asyncio.sleep(0.05)
    assert len(raised) == 1


@pytest.mark.parametrize("text", ["yes", "haan ji", "हाँ"])
def test_a_quiet_yes_is_not_dropped(text):
    assert not is_weak_fragment(classify_transcript(text, 0.2, "hi-IN"), text)


def test_guest_loyalty_accepts_null():
    from pipecat.adapters.schemas.direct_function import DirectFunctionWrapper

    tool = next(t for t in build_voice_tools(call_session_id=None, property_id=None, host_user_id=None)
                if t.__name__ == "negotiate_rate")
    assert "null" in str(DirectFunctionWrapper(tool).to_function_schema().properties["guest_loyalty"])


def test_a_cancelled_query_is_not_a_database_failure():
    from sqlalchemy.exc import OperationalError

    assert not middleware.is_database_failure(asyncio.CancelledError(), None, is_disconnect=True)
    assert middleware.is_database_failure(OSError(), OperationalError("q", {}, OSError()), is_disconnect=False)
    assert health


async def test_rescoring_keeps_the_audio_and_guard_counts(db_session, test_call_session):
    from app.models.call_quality_event import AUDIO_INPUT_TELEMETRY_RULE, CALL_SCORECARD_RULE, CallQualityEvent
    from scripts.rescore_call import _score

    for rule, data in (
        (AUDIO_INPUT_TELEMETRY_RULE, {"summary": {"phantom_barge_ins": 2}}),
        (CALL_SCORECARD_RULE, {"scorecard": {"guard_decisions": {"ignored_fragment": 3}}}),
    ):
        db_session.add(CallQualityEvent(call_session_id=test_call_session.id, rule=rule, severity="INFO",
                                        confidence=1.0, turn_index=0,
                                        processing_time_ms=0.0, metadata_json=data))
    await db_session.commit()

    card = await _score(db_session, test_call_session)
    assert card["false_interruptions"] == 2 and card["ignored_fragments"] == 3


@pytest.mark.parametrize(
    "sentence",
    [
        "The balcony room has early check-in included.",
        "The room includes early check-in with a balcony.",
        "The room includes a balcony with towels.",
        "The room includes a balcony, perfect for families, and towels.",
        "The room includes a balcony, perfect for a free airport pickup.",
    ],
)
def test_a_room_feature_in_the_sentence_does_not_cover_something_else(sentence):
    assert _blocked(sentence)


@pytest.mark.parametrize(
    "sentence",
    [
        "The room includes a balcony, perfect for families.",
        "The room includes a private balcony, which is ideal for couples.",
        "The room includes heating and a TV, great for families with kids!",
        "A spacious private balcony is included.",
    ],
)
def test_describing_who_a_room_suits_is_allowed(sentence):
    assert not _blocked(sentence)


async def test_an_interrupted_escalation_does_not_leave_the_noted_line_armed():
    guard = EscalationPhraseGuardProcessor(ConversationState())
    call = FunctionCallFromLLM(function_name="escalate_to_host", tool_call_id="tc", arguments={}, context=None)
    down, _ = await run_test(
        guard,
        frames_to_send=[
            FunctionCallsStartedFrame(function_calls=[call]),
            FunctionCallCancelFrame(function_name="escalate_to_host", tool_call_id="tc"),
            LLMFullResponseStartFrame(),
            LLMTextFrame("Yes, this is the same number."),
            LLMFullResponseEndFrame(),
        ],
    )
    assert "".join(f.text for f in down if isinstance(f, LLMTextFrame)) == "Yes, this is the same number."
