"""Regressions from the 28 Dec 2026 sales call: null tool flags, stray words cutting Mira off, amenity sentences
read as price claims, and a name switching the voice to Hindi."""

import pytest
from pipecat.frames.frames import BotStartedSpeakingFrame, TranscriptionFrame, TTSUpdateSettingsFrame
from pipecat.tests.utils import run_test
from pipecat.transcriptions.language import Language

from app.services.call_scorecard import build_scorecard
from app.voice.kb_grounding_guard import SupportCorpus, analyze_money
from app.voice.language_sync import LanguageSyncProcessor
from app.voice.low_confidence_transcript_guard import LowConfidenceTranscriptGuardProcessor


def _heard(text, probability, language=Language.EN_IN):
    return TranscriptionFrame(
        text=text, user_id="guest", timestamp="", language=language,
        result={"data": {"language_probability": probability, "language_code": str(language)}},
    )


async def _passed(frames):
    down, _ = await run_test(LowConfidenceTranscriptGuardProcessor(), frames_to_send=frames)
    return [f.text for f in down if isinstance(f, TranscriptionFrame)]


@pytest.mark.parametrize("text,probability", [("ঠিক আছে।", 0.211), ("Thank you", 0.323), ("Hello", 0.107)])
async def test_weak_fragment_is_ignored_while_mira_speaks(text, probability):
    assert await _passed([BotStartedSpeakingFrame(), _heard(text, probability)]) == []


@pytest.mark.parametrize("text,probability", [("stop", 0.1), ("नहीं", 0.2), ("two", 0.1), ("Hello", 0.76)])
async def test_stop_words_numbers_and_confident_words_still_get_through(text, probability):
    assert await _passed([BotStartedSpeakingFrame(), _heard(text, probability)]) == [text]


async def test_weak_word_in_silence_is_still_heard():
    assert await _passed([_heard("Hello", 0.107)]) == ["Hello"]


async def test_weak_word_while_the_reply_is_on_its_way_is_ignored():
    assert await _passed([_heard("Okay", 0.9), _heard("Thank you", 0.3)]) == ["Okay"]


def _corpus():
    corpus = SupportCorpus()
    corpus.add_tool_text(
        "Two-Bedroom Family with Private Balcony amenities: Two bedrooms, 2 king size beds, Sofa-cum-bed, "
        "Living area, Private balcony, Air conditioning, Heating, Television.", "search_faq"
    )
    return corpus


@pytest.mark.parametrize("sentence", [
    "The Two-Bedroom Family with Private Balcony includes two king-size beds, a sofa-cum-bed, a living area and a private balcony.",
    "The Two-Bedroom Family with Private Balcony includes air-conditioning, heating and a television.",
])
def test_describing_a_room_is_not_a_price_claim(sentence):
    assert [f for f in analyze_money(sentence, _corpus()) if not f.passed] == []


@pytest.mark.parametrize("sentence", [
    "Breakfast is included.",
    "The rate includes a private balcony.",
    "The room includes a jacuzzi.",
])
def test_billable_or_unknown_inclusions_are_still_blocked(sentence):
    assert [f for f in analyze_money(sentence, _corpus()) if not f.passed]


async def test_low_score_name_does_not_switch_the_voice():
    down, _ = await run_test(LanguageSyncProcessor(), frames_to_send=[_heard("आभ्या आभ्या", 0.011, Language.HI_IN)])
    assert not [f for f in down if isinstance(f, TTSUpdateSettingsFrame)]


async def test_clear_hindi_still_switches_the_voice():
    down, _ = await run_test(LanguageSyncProcessor(), frames_to_send=[_heard("हाँ यह ठीक है", 0.82, Language.HI_IN)])
    assert [f for f in down if isinstance(f, TTSUpdateSettingsFrame)]


def test_scorecard_flags_false_interruptions():
    card = build_scorecard(
        transcript="", metrics_summary={}, guard_decisions={"ignored_fragment": 3},
        audio_summary={"phantom_barge_ins": 2},
    )
    assert card["false_interruptions"] == 2 and card["ignored_fragments"] == 3
    assert [f["code"] for f in card["flags"]] == ["false_interruption"]


async def test_failed_model_call_says_sorry_instead_of_going_silent(monkeypatch):
    from pipecat.services.groq.llm import GroqLLMService

    from app.voice import pipeline

    async def boom(self, context):
        raise RuntimeError("tool call validation failed")

    monkeypatch.setattr(GroqLLMService, "_process_context", boom)
    llm = pipeline._FallbackGroqLLMService(api_key="test", settings=GroqLLMService.Settings(model="m"))
    spoken = []

    async def capture(frame, *args, **kwargs):
        spoken.append(frame.text)

    monkeypatch.setattr(llm, "push_frame", capture)
    with pytest.raises(RuntimeError):
        await llm._process_context(None)
    assert spoken == [pipeline._LLM_FAILURE_LINE]
