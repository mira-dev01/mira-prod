"""F11 (docs/conversational-building.md): the observation-only relationship guardrails -- each one is broken on
purpose and must be flagged; none may ever change a frame or leak guest text into a log."""

import pytest
from loguru import logger
from pipecat.frames.frames import LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame
from pipecat.tests.utils import run_test

from app.voice.conversation_quality import ConversationQuality
from app.voice.conversation_state import ConversationState
from app.voice.relationship_guardrails import (
    BANNED_PHRASE,
    BANNED_PHRASES,
    REPEATED_OPENER,
    SECOND_CALLBACK,
    RelationshipGuardrails,
)
from app.voice.style_compliance_monitor import StyleComplianceMonitor


@pytest.mark.parametrize("phrase", BANNED_PHRASES)
def test_every_banned_phrase_is_flagged(phrase):
    guardrails = RelationshipGuardrails()
    assert guardrails.check(f"Welcome back! {phrase.capitalize()}, you know.", 1) == [BANNED_PHRASE]


def test_clean_replies_raise_nothing():
    guardrails = RelationshipGuardrails()
    for turn, text in enumerate(
        ["Welcome back, Priya! How can I help?", "Sure, the villa sleeps six.", "That works for those dates."], 1
    ):
        assert guardrails.check(text, turn) == []
    assert guardrails.flags == []


def test_the_same_opener_twice_in_a_row_is_flagged_but_not_after_a_different_one():
    guardrails = RelationshipGuardrails()
    assert guardrails.check("Of course, the villa is free on those dates.", 1) == []
    assert guardrails.check("Of course, I can send the photos on WhatsApp.", 2) == [REPEATED_OPENER]
    assert guardrails.check("Sure, sending them now.", 3) == []
    assert guardrails.check("Of course, anything else?", 4) == []  # not consecutive


def test_a_very_short_reply_is_never_a_repeated_opener():
    guardrails = RelationshipGuardrails()
    assert guardrails.check("Okay.", 1) == [] and guardrails.check("Okay.", 2) == []


def test_the_second_callback_is_flagged_and_the_first_is_not():
    guardrails = RelationshipGuardrails(recall_facts=("anniversary", "couple's getaway"))
    assert guardrails.check("Happy to help plan something special for your anniversary.", 1) == []
    assert guardrails.check("Is the villa for the anniversary again?", 2) == [SECOND_CALLBACK]
    assert guardrails.check("And the couple's getaway needs a quiet spot, right?", 3) == [SECOND_CALLBACK]


def test_without_recall_facts_no_callback_is_ever_flagged():
    guardrails = RelationshipGuardrails()
    assert guardrails.check("Is it for your anniversary?", 1) == [] and guardrails.check("Anniversary again?", 2) == []


def test_flags_are_recorded_for_the_audit_with_the_turn_number():
    guardrails = RelationshipGuardrails(recall_facts=("birthday",))
    guardrails.check("We missed you! Your birthday trip?", 1)  # banned phrase AND the first callback
    guardrails.check("Your birthday dinner?", 2)
    assert guardrails.flags == [(1, BANNED_PHRASE), (2, SECOND_CALLBACK)]


def test_the_log_line_carries_the_flag_and_turn_but_never_the_guests_words_or_the_fact():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="WARNING")
    try:
        RelationshipGuardrails(recall_facts=("anniversary",)).check("We missed you, happy anniversary Priya", 3)
    finally:
        logger.remove(sink)
    assert any("relationship_guardrail_flag" in line and "banned_phrase" in line and "turn=3" in line for line in lines)
    assert not any("anniversary" in line or "Priya" in line or "missed you" in line for line in lines)


def _response(*chunks: str) -> list:
    return [LLMFullResponseStartFrame(), *[LLMTextFrame(c) for c in chunks], LLMFullResponseEndFrame()]


@pytest.mark.asyncio
async def test_the_monitor_flags_through_the_real_frame_flow_and_changes_nothing():
    guardrails = RelationshipGuardrails(recall_facts=("anniversary",))
    monitor = StyleComplianceMonitor(ConversationState(), ConversationQuality(), guardrails=guardrails)
    frames = _response("Welcome back! ", "We missed you.") + _response("Is it for the ", "anniversary?")
    down_frames, _ = await run_test(monitor, frames_to_send=frames)

    texts = [f.text for f in down_frames if isinstance(f, LLMTextFrame)]
    assert texts == ["Welcome back! ", "We missed you.", "Is it for the ", "anniversary?"]  # frames untouched
    assert (1, BANNED_PHRASE) in guardrails.flags
    assert [f for _, f in guardrails.flags if f == SECOND_CALLBACK] == []  # the first callback is allowed


@pytest.mark.asyncio
async def test_a_failing_guardrail_never_raises_into_the_call():
    class Exploding:
        def check(self, text, turn):
            raise RuntimeError("boom")

    monitor = StyleComplianceMonitor(ConversationState(), ConversationQuality(), guardrails=Exploding())
    down_frames, _ = await run_test(monitor, frames_to_send=_response("Hello there, welcome."))
    assert [f.text for f in down_frames if isinstance(f, LLMTextFrame)] == ["Hello there, welcome."]


@pytest.mark.asyncio
async def test_the_monitor_without_guardrails_behaves_exactly_as_before():
    monitor = StyleComplianceMonitor(ConversationState(), ConversationQuality())
    down_frames, _ = await run_test(monitor, frames_to_send=_response("Hello there."))
    assert [f.text for f in down_frames if isinstance(f, LLMTextFrame)] == ["Hello there."]
