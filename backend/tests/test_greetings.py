"""F5 (docs/conversational-building.md): relationship greetings in English, Hinglish and Hindi."""

import re
from datetime import datetime

import pytest

from app.prompts import greetings
from app.prompts.greetings import _POOLS, LANGUAGES, greeting_language, relationship_greeting
from app.prompts.system_prompt import IST, first_message_for, lead_first_message_for
from app.services.relationship_service import Relationship, Stage
from app.voice.relationship_guardrails import BANNED_PHRASES
from tests.test_system_prompt import _guest, _property, _user

WARM_STAGES = [stage for stage in Stage if stage is not Stage.NEW]
MORNING = datetime(2026, 12, 9, 9, 0, tzinfo=IST)

# Phrases a greeting must never contain: the same list the live monitor flags (R4).
BANNED = list(BANNED_PHRASES)
# Gendered first-person verb forms: a greeting must be right for a male or a female voice.
GENDERED = [
    r"\bsak(ti|ta)\b", r"\brah(i|a)\s+hoon\b", r"\bkar(ti|ta)\s+hoon\b", r"\bbol\s+rah(i|a)\b", r"\bchahta\b", r"\bchahti\b",
    "सकती", "सकता", "रही हूँ", "रहा हूँ", "करती हूँ", "करता हूँ", "बोल रही", "बोल रहा",
]


def _relationship(stage, **kwargs) -> Relationship:
    defaults = dict(name="Priya", completed_stays=2, property_name="Sea View Villa")
    defaults.update(kwargs)
    return Relationship(stage=stage, **defaults)


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("stage", WARM_STAGES)
def test_every_stage_and_language_has_a_greeting(stage, language):
    line = relationship_greeting(_relationship(stage), language=language, now=MORNING, rotation=0)
    assert line and "{" not in line and "}" not in line
    assert "Priya" in line


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_first_time_caller_gets_no_relationship_greeting(language):
    assert relationship_greeting(Relationship(), language=language, now=MORNING, rotation=0) is None


def test_every_template_passes_the_lint_lists():
    for (stage, language), pool in _POOLS.items():
        assert len(pool) >= 3, (stage, language)
        assert any("{property}" not in t for t in pool), f"{stage}/{language} needs a template without a property"
        for template in pool:
            lowered = template.lower()
            for phrase in BANNED:
                assert phrase not in lowered, f"{stage}/{language}: {template!r} contains {phrase!r}"
            for pattern in GENDERED:
                assert not re.search(pattern, template, re.IGNORECASE), f"{stage}/{language}: gendered form in {template!r}"
            assert "!!" not in template and "?!" not in template


def test_hindi_pools_are_devanagari_and_roman_pools_are_not():
    for (_, language), pool in _POOLS.items():
        for template in pool:
            has_devanagari = bool(re.search(r"[ऀ-ॿ]", template))
            assert has_devanagari == (language == "hi"), template


def test_a_missing_name_leaves_no_stray_punctuation_or_spaces():
    for (stage, language), _ in _POOLS.items():
        line = relationship_greeting(Relationship(stage=stage, property_name="Sea View Villa"), language=language, now=MORNING, rotation=1)
        assert line and "  " not in line and " ," not in line and " !" not in line, line


def test_the_name_carries_ji_in_hindi_and_hinglish_only():
    rel = _relationship(Stage.RETURNING)
    assert "Priya ji" in relationship_greeting(rel, language="hinglish", now=MORNING, rotation=0)
    assert "Priya जी" in relationship_greeting(rel, language="hi", now=MORNING, rotation=0)
    assert "ji" not in relationship_greeting(rel, language="en", now=MORNING, rotation=0)


def test_a_stage_that_needs_a_property_never_says_a_blank_one():
    for language in LANGUAGES:
        for rotation in range(6):
            for stage in (Stage.POST_STAY, Stage.UPCOMING, Stage.IN_STAY):
                line = relationship_greeting(
                    Relationship(stage=stage, name="Priya"), language=language, now=MORNING, rotation=rotation
                )
                assert line and "  " not in line and " ?" not in line and "None" not in line, line


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("stage", WARM_STAGES)
def test_consecutive_calls_never_open_with_the_same_line(stage, language):
    rel = _relationship(stage)
    lines = [relationship_greeting(rel, language=language, now=MORNING, rotation=call) for call in range(12)]
    assert all(a != b for a, b in zip(lines, lines[1:])), lines


def test_it_is_deterministic():
    rel = _relationship(Stage.LOYAL)
    assert relationship_greeting(rel, language="en", now=MORNING, rotation=7) == relationship_greeting(
        rel, language="en", now=MORNING, rotation=7
    )


@pytest.mark.parametrize(
    "hour,expected", [(6, "Good morning"), (13, "Good afternoon"), (18, "Good evening"), (23, "Hello"), (3, "Hello")]
)
def test_time_of_day_greeting(hour, expected):
    # English KNOWN template 0 is "{hello}{n}! It's Mira. ..."
    line = relationship_greeting(
        Relationship(stage=Stage.KNOWN), language="en", now=datetime(2026, 12, 9, hour, 0, tzinfo=IST), rotation=0
    )
    assert line.startswith(f"{expected}!")


@pytest.mark.parametrize(
    "preferred,policy,expected",
    [
        ("hindi", None, "hi"), ("Hinglish", None, "hinglish"), ("english", "hindi_first", "en"),
        (None, "hindi_first", "hinglish"), (None, "english_first", "en"), (None, None, "en"), ("tamil", None, "en"),
    ],
)
def test_language_choice(preferred, policy, expected):
    assert greeting_language(preferred, policy) == expected


# --- wired into the two first-message functions -------------------------------------------------------------


def test_a_host_written_greeting_still_wins():
    host = _user(agent_first_message="Welcome to {property_name}!")
    guest = _guest(name="Priya", call_count=3)
    message = first_message_for(_property(), guest, host, _relationship(Stage.LOYAL))
    assert message.startswith("Hi Priya! Welcome to")  # the host's own wording, with the existing name handling
    lead = lead_first_message_for(_user(agent_first_message="Thanks for calling!"), guest, _relationship(Stage.LOYAL))
    assert "Thanks for calling!" in lead and "welcome back" not in lead.lower()


def test_a_known_caller_gets_the_relationship_greeting_not_the_boilerplate():
    guest = _guest(name="Priya", call_count=3)
    for message in (
        first_message_for(_property(), guest, _user(), _relationship(Stage.RETURNING)),
        lead_first_message_for(_user(), guest, _relationship(Stage.RETURNING)),
    ):
        assert "Priya" in message and "virtual" not in message.lower()


def test_a_first_time_caller_keeps_todays_greeting_exactly():
    assert first_message_for(_property(), None, _user()) == (
        "Namaste! I'm Mira, your virtual assistant for Glasshouse Studio. How can I help you today?"
    )
    assert first_message_for(_property(), None, _user(), Relationship()) == first_message_for(_property(), None, _user())
    assert lead_first_message_for(_user(), None, Relationship()) == lead_first_message_for(_user())


def test_the_guests_language_picks_the_pool():
    guest = _guest(name="Priya", call_count=3, preferred_language="hindi")
    message = first_message_for(_property(), guest, _user(), _relationship(Stage.RETURNING))
    assert "नमस्ते" in message


def test_the_greeting_never_names_the_host_in_any_pool():
    host = _user(name="Asha")
    for stage in WARM_STAGES:
        for language in LANGUAGES:
            for rotation in range(4):
                line = relationship_greeting(_relationship(stage), language=language, now=MORNING, rotation=rotation)
                assert "Asha" not in line and "host" not in line.lower()
    assert greetings.greeting_language(None, None) == "en" and host.name == "Asha"
