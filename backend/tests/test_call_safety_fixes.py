"""Three things a guest must be able to rely on: a claim that the host was told is true, an emergency is tagged
and answered as one, and Mira says it is an AI when asked."""

import asyncio

import pytest
from pipecat.frames.frames import (
    FunctionCallFromLLM,
    FunctionCallsStartedFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.tests.utils import run_test

from app.prompts import system_prompt
from app.services import emergency, escalation_failure
from app.voice.conversation_state import ConversationState
from app.voice.escalation_phrase_guard import (
    EMERGENCY_TEXT,
    SAFE_REPLACEMENT_TEXT,
    EscalationPhraseGuardProcessor,
)


def _response(text: str) -> list:
    return [LLMFullResponseStartFrame(), LLMTextFrame(text), LLMFullResponseEndFrame()]


def _call(name: str, **arguments) -> FunctionCallsStartedFrame:
    return FunctionCallsStartedFrame(
        function_calls=[FunctionCallFromLLM(function_name=name, tool_call_id="tc", arguments=arguments, context=None)]
    )


async def _speak(frames: list, state: ConversationState | None = None):
    raised = []

    async def raise_ticket(claim: str) -> None:
        raised.append(claim)

    guard = EscalationPhraseGuardProcessor(state or ConversationState(), on_unbacked_claim=raise_ticket)
    down, _ = await run_test(guard, frames_to_send=frames)
    await asyncio.sleep(0.05)
    return "".join(f.text for f in down if isinstance(f, LLMTextFrame)), raised


@pytest.mark.parametrize(
    "line",
    [
        "I don't have that on file. I've let the host know, and they'll reach out to you shortly.",
        "I have informed the owner about the AC.",
        "I'll let the team know right away.",
        "The host has been notified.",
        "Maine host ko bata diya hai.",
    ],
)
async def test_a_claim_with_no_ticket_raises_one(line):
    spoken, raised = await _speak(_response(line))
    assert spoken == line and len(raised) == 1


@pytest.mark.parametrize(
    "line", ["Should I let the host know?", "I can check with the host for you.", "Check-in is at 2 p.m."]
)
async def test_an_offer_or_question_raises_nothing(line):
    assert (await _speak(_response(line)))[1] == []


@pytest.mark.parametrize("tool", ["send_photos", "send_property_list", "request_host_transfer"])
async def test_a_claim_backed_by_another_tool_raises_nothing(tool):
    _, raised = await _speak([_call(tool), *_response("I've let the host know.")])
    assert raised == []


async def test_a_claim_after_an_escalation_raises_no_second_ticket():
    state = ConversationState()
    state.mark_escalated()
    assert (await _speak(_response("I've let the host know."), state))[1] == []


@pytest.mark.parametrize(
    "words",
    [
        "there is a strong smell of gas", "the kitchen is on fire", "there's smoke in the room", "my friend fainted",
        "he is not breathing", "she has chest pain", "there was an accident", "my child is bleeding",
        "we need an ambulance", "someone broke in", "I got an electric shock", "kamre mein gas ki badbu aa rahi hai",
        "मेरा दोस्त बेहोश हो गया है", "it's an emergency",
    ],
)  # fmt: skip
def test_emergencies_are_recognised(words):
    assert emergency.is_emergency(words)


@pytest.mark.parametrize(
    "words",
    [
        "is there a gas stove", "can we smoke on the balcony", "is there a fireplace or bonfire",
        "what is the emergency contact number", "the AC has stopped working", "can we bring two dogs",
    ],
)  # fmt: skip
def test_ordinary_questions_are_not_emergencies(words):
    assert not emergency.is_emergency(words)


async def test_an_emergency_escalation_gets_the_emergency_line():
    spoken, _ = await _speak([_call("escalate_to_host", urgency="emergency"), *_response("Noted.")])
    assert spoken == EMERGENCY_TEXT == "This sounds urgent. I have notified the host/team on high priority."


async def test_the_server_tagged_emergency_gets_the_emergency_line_after_any_tool():
    state = ConversationState()
    state.escalation_emergency = True
    spoken, _ = await _speak(_response("Noted."), state)
    assert spoken == EMERGENCY_TEXT and not state.escalation_emergency


async def test_a_failed_emergency_ticket_does_not_claim_anyone_was_told():
    state = ConversationState()
    state.escalation_emergency = state.escalation_failed = True
    spoken, _ = await _speak(_response("Noted."), state)
    assert spoken == f"This sounds urgent. {escalation_failure.GUEST_REPLY}"


async def test_an_ordinary_escalation_keeps_the_usual_line():
    spoken, _ = await _speak([_call("escalate_to_host", urgency="medium"), *_response("Noted.")])
    assert spoken == SAFE_REPLACEMENT_TEXT


def test_the_prompt_covers_ai_disclosure_emergencies_and_claims():
    rules = " ".join(system_prompt.GOLDEN_RULES.split())
    assert "you are an AI assistant" in rules
    assert "medical" in rules and "accident" in rules
    assert "say this, then call escalate_to_host" not in " ".join(
        system_prompt.LEAD_AGENT_INSTRUCTIONS.split()
    )
