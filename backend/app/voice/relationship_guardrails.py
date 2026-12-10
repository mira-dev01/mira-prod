"""Observation-only checks on what Mira SAID, for the relationship features (docs/conversational-building.md,
F11): a banned warm-sounding phrase, the same opener twice in a row, and a second memory callback in one call.

Nothing here rewrites, cuts or regenerates a response, and nothing feeds back into a prompt (the architecture
rule for every validator in this codebase). A flag is a log line (`relationship_guardrail_flag`) carrying the
flag name and turn number and NEVER the guest's words or the recalled fact, plus a counter the audit in
docs/conversational-building.md (T5.2) reads. The recall budget itself is stated to the model in the prompt
(`system_prompt._relationship_block`); this is what proves it held.
"""

import re

from loguru import logger

# What Mira must never say to sound warm (R4: no host feelings or memories; no manufactured warmth or urgency).
# The greeting pools are linted against the same list (tests/test_greetings.py).
BANNED_PHRASES = (
    "host will be glad", "host was asking", "host remembers", "host is happy", "host misses", "host missed",
    "missed you", "miss you", "we missed", "has been waiting", "been waiting for you", "was asking about you",
    "virtual assistant", "virtual host", "limited time", "only a few left", "hurry",
)

_WORD = re.compile(r"[\w']+", re.UNICODE)
_OPENER_WORDS = 2
_MIN_WORDS_FOR_OPENER = 3  # a one-line "Okay." is not an opener worth flagging
_MIN_FACT_CHARS = 4

BANNED_PHRASE = "banned_phrase"
REPEATED_OPENER = "repeated_opener"
SECOND_CALLBACK = "second_callback"


class RelationshipGuardrails:
    """One instance per call. `recall_facts` are the plain-text facts the prompt allowed Mira to recall."""

    def __init__(self, recall_facts: tuple[str, ...] = ()):
        self._facts = tuple(f.lower() for f in recall_facts if len(f.strip()) >= _MIN_FACT_CHARS)
        self._previous_opener: tuple[str, ...] | None = None
        self._callbacks = 0
        self.flags: list[tuple[int, str]] = []  # (turn_index, flag) -- what the audit reads

    def check(self, text: str, turn_index: int) -> list[str]:
        lowered = text.lower()
        raised: list[str] = []

        if any(phrase in lowered for phrase in BANNED_PHRASES):
            raised.append(BANNED_PHRASE)

        words = tuple(_WORD.findall(lowered))
        opener = words[:_OPENER_WORDS] if len(words) >= _MIN_WORDS_FOR_OPENER else None
        if opener is not None and opener == self._previous_opener:
            raised.append(REPEATED_OPENER)
        self._previous_opener = opener

        if any(fact in lowered for fact in self._facts):
            self._callbacks += 1
            if self._callbacks > 1:
                raised.append(SECOND_CALLBACK)

        for flag in raised:
            self.flags.append((turn_index, flag))
            logger.warning("relationship_guardrail_flag flag={} turn={}", flag, turn_index)
        return raised
