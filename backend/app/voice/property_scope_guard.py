"""Property scope guard: the agent only ever pitches THIS host's properties.

A call serves one host. The tools already refuse another host's property id (see
app/services/tool_handlers.py:_get_property), and every search is filtered by host -- but the model can still
speak: it can recall a property name from its own training or from an earlier turn that was never this host's.
This guard is the code-level backstop on the spoken reply, between the LLM and the voice:

* a sentence that names a property belonging only to ANOTHER host is not spoken; the guest hears one neutral line
  instead ("Let me stick to the properties I can help you with here ...");
* a raw id (UUID) is never spoken, whoever owns it;
* every catch is written for the operator as a property_scope_leak event (app/services/property_scope.py), never
  shown to a host.

A property name the GUEST said themselves on this call is never treated as a leak (the agent may echo it back).
Names are matched as whole words and only when distinctive (see property_scope.is_distinctive_name), so ordinary
words ("villa", "the lake") never trip it.

mode (settings.property_scope_guard_mode): "enforce" (default) drops the sentence; "shadow" only records;
"off" does nothing. Sentences are held one at a time, the same way kb_grounding_guard does it, so the cost is
the wait for a sentence terminator that the voice already incurs.
"""

import re
from collections.abc import Awaitable, Callable

from loguru import logger
from pipecat.frames.frames import Frame, LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from app.services.property_scope import find_property_names, normalize_for_match
from app.utils import background

_SENTENCE_BOUNDARY_RE = re.compile(r"(?<!\b[Rr]s)[.!?।][\"')\]]*\s+")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
_ID_ASIDE_RE = re.compile(r"\(\s*property[\s_]?id:?\s*" + _UUID_RE.pattern + r"\s*\)", re.IGNORECASE)

SCOPE_FALLBACK_LINE = "Let me stick to the properties I can help you with here. Which one would you like to know about?"

# (kind, matched text, the sentence) -> awaited in the background; never blocks the voice.
LeakSink = Callable[[str, str, str], Awaitable[None]]


class PropertyScopeGuardProcessor(FrameProcessor):
    def __init__(
        self,
        *,
        mode: str,
        foreign_names: frozenset[str],
        own_property_ids: frozenset[str],
        guest_text_provider: Callable[[], str] | None = None,
        leak_sink: LeakSink | None = None,
    ):
        super().__init__()
        self._mode = mode
        self._foreign_names = foreign_names
        self._own_ids = frozenset(i.lower() for i in own_property_ids)
        self._guest_text_provider = guest_text_provider
        self._leak_sink = leak_sink
        self._pending = ""
        self._fallback_said = False
        self._reported: set[tuple[str, str]] = set()
        self._guest_text = ""

    # --- the check, separate from the frame plumbing so it can be tested directly ---

    def inspect(self, sentence: str) -> tuple[str, list[tuple[str, str]]]:
        """(the sentence with any ids removed, [(kind, matched), ...]). kind is "foreign_property_name" or
        "foreign_property_id"."""
        findings: list[tuple[str, str]] = []
        for match in _UUID_RE.finditer(sentence):
            if match.group(0).lower() not in self._own_ids:
                findings.append(("foreign_property_id", match.group(0)))
        cleaned = _ID_ASIDE_RE.sub("", sentence)
        cleaned = _UUID_RE.sub("", cleaned)
        if cleaned != sentence:
            cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        for name in find_property_names(cleaned, self._foreign_names):
            if name in self._guest_text:
                continue  # the guest said it first; echoing it back is not a leak
            findings.append(("foreign_property_name", name))
        return cleaned, findings

    # --- frame plumbing ---

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if self._mode == "off":
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMFullResponseStartFrame):
            self._pending = ""
            self._fallback_said = False
            self._refresh_guest_text()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, LLMTextFrame):
            self._pending += frame.text
            await self._emit_complete_sentences(direction)
            return

        if isinstance(frame, LLMFullResponseEndFrame):
            if self._pending.strip():
                await self._emit(self._pending, direction)
            self._pending = ""
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)

    def _refresh_guest_text(self) -> None:
        try:
            self._guest_text = normalize_for_match(self._guest_text_provider()) if self._guest_text_provider else ""
        except Exception:
            self._guest_text = ""

    async def _emit_complete_sentences(self, direction: FrameDirection) -> None:
        last_end = 0
        for match in _SENTENCE_BOUNDARY_RE.finditer(self._pending):
            last_end = match.end()
        if last_end == 0:
            return
        complete, self._pending = self._pending[:last_end], self._pending[last_end:]
        start = 0
        for match in _SENTENCE_BOUNDARY_RE.finditer(complete):
            await self._emit(complete[start : match.end()], direction)
            start = match.end()

    async def _emit(self, sentence: str, direction: FrameDirection) -> None:
        try:
            cleaned, findings = self.inspect(sentence)
        except Exception:
            logger.exception("PropertyScopeGuard failed on a sentence -- passing it through unchanged")
            await self.push_frame(LLMTextFrame(sentence), direction)
            return

        for kind, matched in findings:
            self._report(kind, matched, sentence)

        names = [f for f in findings if f[0] == "foreign_property_name"]
        if names and self._mode == "enforce":
            logger.warning("property_scope_guard_blocked matched={} sentence={!r}", [m for _, m in names], sentence[:160])
            if not self._fallback_said:
                self._fallback_said = True
                await self.push_frame(LLMTextFrame(SCOPE_FALLBACK_LINE + " "), direction)
            return
        if cleaned.strip():
            await self.push_frame(LLMTextFrame(cleaned), direction)

    def _report(self, kind: str, matched: str, sentence: str) -> None:
        key = (kind, matched.lower())
        if key in self._reported or self._leak_sink is None:
            return
        self._reported.add(key)
        try:
            background.spawn(self._leak_sink(kind, matched, sentence))
        except Exception:
            logger.exception("PropertyScopeGuard could not record a leak event")
