"""Code-level backstop for the "let me loop in the host" ban in
GOLDEN_RULES (system_prompt.py).

Originally a regex that rewrote the reply only if it matched a banned
"loop...host" phrase. That approach was confirmed live to be a genuine
whack-a-mole problem, not a one-time fix: the model has been caught saying
"let me loop in the host", "let me open the host", and other live variants
that don't share a common regex-matchable shape -- each fix narrowed to the
specific wording already seen, and the next call surfaced a new phrasing the
regex didn't cover. Prompting alone doesn't reliably prevent this either
(GOLDEN_RULES already banned the "loop in the host" phrase by name).

Given a growing, open-ended set of ways the model can phrase "I'm bringing
the host into this call right now" -- which is never correct; a booking
confirmation always means the host follows up later, not that they join
live -- this guard no longer tries to detect bad phrasings at all. It
unconditionally replaces the ENTIRE first text-bearing reply after
escalate_to_host fires with SAFE_REPLACEMENT_TEXT, regardless of what the
model actually said. This is the only way to guarantee no phrasing variant
can slip through: there is no detection step left to have a gap in.

Scoped narrowly on purpose: only the first text-bearing LLM response at or
after an escalate_to_host call is buffered/replaced. Every other turn in the
call passes straight through unmodified and unbuffered -- no added latency
to the common case.

Arms itself by watching for FunctionCallsStartedFrame naming
escalate_to_host, not via an arm() called from the tool's own Python code.
Confirmed live 2026-07-26: the model generates the tool call AND its own
text in the SAME completion, microseconds apart -- an arm() invoked from
inside the tool-execution handler races against that same completion's text
already flowing through this processor and can lose. Watching the frame
directly in this processor's own stream removes the race entirely, since
FunctionCallsStartedFrame and the response's LLMFullResponseStartFrame both
flow through this exact position, in order, with no cross-stream timing
involved.
"""

import re

from loguru import logger

from pipecat.frames.frames import (
    Frame,
    FunctionCallCancelFrame,
    FunctionCallResultFrame,
    FunctionCallsStartedFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.utils import background
from app.services.escalation_failure import GUEST_REPLY

SAFE_REPLACEMENT_TEXT = (
    "Okay, I've noted your details -- the host will follow up with you on WhatsApp shortly to confirm."
)
EMERGENCY_TEXT = "This sounds urgent. I have notified the host/team on high priority."

# A reply that says the host has been, or is about to be, told. Offers ("I can check with the host") and
# questions ("should I let the host know?") don't count. English and Hinglish only.
_CLAIM = re.compile(
    r"\bi(?:'ve| have|'ll| will)\s+(?:now\s+|already\s+)?(?:let|told|tell|inform\w*|notif\w*|alert\w*)\b"
    r"[^.?!]{0,25}\b(?:host|owner|team)\b"
    r"|\b(?:host|owner|team)\s+(?:has been|have been|is being)\s+(?:told|informed|notified|alerted)"
    r"|\b(?:host|owner|team)\s+ko\s+(?:bata|inform kar)\s*diya",
    re.IGNORECASE,
)
# Each of these records the request itself, so a claim after one of them is true.
_RECORDING_TOOLS = frozenset({"escalate_to_host", "request_host_transfer", "send_photos", "send_property_list"})
# Said instead when the ticket could not be raised (app/services/escalation_failure.py).
FAILED_REPLACEMENT_TEXT = GUEST_REPLY


class EscalationPhraseGuardProcessor(FrameProcessor):
    """Unconditionally replaces the one LLM response right after
    escalate_to_host fires with SAFE_REPLACEMENT_TEXT -- see module docstring
    for why detecting bad phrasings first was abandoned."""

    def __init__(self, conversation_state=None, on_unbacked_claim=None):
        super().__init__()
        self._state = conversation_state
        self._armed = False
        self._buffering = False
        self._buffer: list[str] = []
        self._on_unbacked_claim = on_unbacked_claim  # async (claim: str) -> None
        self._recorded = False
        self._in_flight: set[str] = set()  # recording tools running now
        self._raising = None
        self._heard: list[str] = []

    def _check_claim(self) -> None:
        """A reply that claims the host was told, with nothing recorded, gets a real ticket raised behind it."""
        text = "".join(self._heard)
        self._heard = []
        escalated = self._state is not None and self._state.escalated
        busy = bool(self._in_flight) or (self._raising is not None and not self._raising.done())
        state = self._state
        if state is not None and state.booking_pending:  # only until the guest has answered the read-back
            busy = busy or state.turn_index <= state.booking_pending_turn + 1
        if self._on_unbacked_claim is None or self._recorded or escalated or busy or not _CLAIM.search(text):
            return
        logger.warning("EscalationPhraseGuardProcessor: the reply claimed the host was told; raising the ticket")
        self._raising = background.spawn(self._on_unbacked_claim(text))

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, LLMFullResponseStartFrame):
            self._heard = []
        elif isinstance(frame, LLMTextFrame):
            self._heard.append(frame.text)
        elif isinstance(frame, LLMFullResponseEndFrame):
            self._check_claim()

        if isinstance(frame, (FunctionCallResultFrame, FunctionCallCancelFrame)) and frame.tool_call_id in self._in_flight:
            self._in_flight.discard(frame.tool_call_id)
            # Escalations mark the call state themselves once saved; photo sends only report a result.
            if isinstance(frame, FunctionCallResultFrame) and frame.function_name.startswith("send_"):
                self._recorded = True
            # Interrupted before it finished: nothing is saved yet, so the next reply must not say it is.
            # (The write carries on, and the call state arms the line again if it fails or is an emergency.)
            if isinstance(frame, FunctionCallCancelFrame) and frame.function_name == "escalate_to_host":
                self._armed = False

        if isinstance(frame, FunctionCallsStartedFrame):
            self._in_flight |= {fc.tool_call_id for fc in frame.function_calls if fc.function_name in _RECORDING_TOOLS}
            # A booking request may be refused for its read-back, which the guest has to hear: it arms through
            # the call state instead, once confirmed and saved.
            if any(
                fc.function_name == "escalate_to_host" and fc.arguments.get("is_booking_request") not in (True, "true")
                for fc in frame.function_calls
            ):
                # Stays armed across a tool-call-only cycle with no text of
                # its own (this frame's own cycle) -- only a cycle that
                # actually contains text disarms it, in the block below.
                self._armed = True
            await self.push_frame(frame, direction)
            return

        # A failed ticket arms the guard by itself: the reply that reports the tool result must be the failure line.
        failed = self._state is not None and self._state.escalation_failed
        emergency = self._state is not None and self._state.escalation_emergency
        sent = self._state is not None and self._state.booking_sent
        arms_itself = (failed or emergency or sent) and isinstance(frame, LLMFullResponseStartFrame)
        if not self._armed and not self._buffering and not arms_itself:
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMFullResponseStartFrame):
            self._buffering = True
            self._buffer = []
            return

        if self._buffering and isinstance(frame, LLMTextFrame):
            self._buffer.append(frame.text)
            return

        if self._buffering and isinstance(frame, LLMFullResponseEndFrame):
            text = "".join(self._buffer)
            self._buffering = False

            if not text.strip():
                # A tool-call-only cycle with no text of its own -- stays
                # armed for the next cycle, same as before this frame.
                await self.push_frame(frame, direction)
                return

            # No detection step -- see module docstring. Every reply here
            # becomes SAFE_REPLACEMENT_TEXT, regardless of what the model
            # actually said.
            logger.warning(
                "EscalationPhraseGuardProcessor: unconditionally replaced the reply following "
                "escalate_to_host with the fixed safe line"
            )
            self._armed = False
            if sent:
                self._state.booking_sent = False
            await self.push_frame(LLMFullResponseStartFrame())
            line = FAILED_REPLACEMENT_TEXT if failed else SAFE_REPLACEMENT_TEXT
            if emergency:  # never claims anyone was told when the ticket failed
                line = f"This sounds urgent. {FAILED_REPLACEMENT_TEXT}" if failed else EMERGENCY_TEXT
                self._state.escalation_emergency = False
            if failed:
                self._state.escalation_failed = False
            await self.push_frame(LLMTextFrame(line))
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)
