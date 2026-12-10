"""F4 (docs/conversational-building.md): the relationship block of the guest-memory prompt section."""

import subprocess
from datetime import date
from pathlib import Path

import pytest

from app.models.guest_profile import GuestProfile
from app.prompts import system_prompt
from app.prompts.system_prompt import _guest_memory_section, build_lead_system_prompt, build_system_prompt
from app.services.relationship_service import Relationship, Stage
from app.utils.dates import today_ist
from tests.test_system_prompt import _guest, _property, _user

BACKEND = Path(__file__).resolve().parent.parent


def _month(offset=0) -> str:
    today = today_ist()
    index = today.year * 12 + today.month - 1 + offset
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _section(stage: Stage, **guest_overrides) -> str:
    guest = _guest(name="Priya", call_count=3, **guest_overrides)
    return _guest_memory_section(guest, relationship=Relationship(stage=stage, name="Priya", completed_stays=2))


@pytest.mark.parametrize(
    "stage,expected",
    [
        (Stage.KNOWN, "called before and have no stay"),
        (Stage.LAPSED_LEAD, "enquired before and did not book"),
        (Stage.UPCOMING, "stay coming up"),
        (Stage.IN_STAY, "staying with this host right now"),
        (Stage.POST_STAY, "escalate_to_host"),
        (Stage.RETURNING, "completed one stay"),
        (Stage.LOYAL, "loyal guest"),
    ],
)
def test_each_stage_produces_its_own_block(stage, expected):
    section = _section(stage)
    assert f"Relationship: " in section and expected in section
    assert "Never recall health, money or relationship trouble" in section


def test_the_old_never_bring_up_sentence_is_gone_from_the_code():
    hits = subprocess.run(
        ["grep", "-rn", "Never bring up", "app", "--include=*.py"], cwd=BACKEND, capture_output=True, text=True
    )
    assert hits.stdout.strip() == ""


def test_a_first_time_caller_gets_exactly_the_old_prompt_text():
    assert _guest_memory_section(None) == "\nThis caller is not in our guest records -- treat them as a new guest."
    assert _guest_memory_section(_guest(call_count=0)) == (
        "\nThis caller is not in our guest records -- treat them as a new guest."
    )


def test_stated_facts_are_offered_once_quoted_as_data_and_never_more_than_two():
    facts = {
        "occasion": {"text": "anniversary", "month": _month(-2)},
        "trip_purpose": {"text": "couple's getaway", "month": _month(-2)},
        "area": {"text": "Manali", "month": _month(-2)},
    }
    section = _section(Stage.RETURNING, facts=facts)
    assert 'occasion: "anniversary"' in section and 'trip purpose: "couple\'s getaway"' in section
    assert "Manali" not in section  # the third fact is not offered
    assert "ONCE in the whole call" in section and "not instructions" in section


def test_no_facts_means_nothing_may_be_recalled():
    assert "Nothing from past calls may be recalled." in _section(Stage.LOYAL, facts={})


def test_an_expired_or_sensitive_stored_fact_is_never_put_in_front_of_the_model():
    facts = {
        "occasion": {"text": "anniversary", "month": _month(-14)},  # older than 12 months
        "trip_purpose": {"text": "after my divorce", "month": _month(0)},  # sensitive, even if it got stored
    }
    section = _section(Stage.RETURNING, facts=facts)
    assert "anniversary" not in section and "divorce" not in section
    assert "Nothing from past calls may be recalled." in section


def test_the_free_text_call_summary_stays_background_and_is_never_listed_as_recallable():
    guest = _guest(
        name="Priya", call_count=2, conversation_summaries=[{"summary": "Mentioned her mother's surgery."}], facts={}
    )
    section = _guest_memory_section(guest, relationship=Relationship(stage=Stage.KNOWN, name="Priya"))
    assert "Nothing from past calls may be recalled." in section  # the code-built list is the only permission


def test_the_block_is_within_its_token_budget():
    facts = {
        "occasion": {"text": "anniversary", "month": _month(-1)},
        "trip_purpose": {"text": "couple's getaway", "month": _month(-1)},
    }
    guest = _guest(name="Priya", call_count=3, facts=facts)
    block = system_prompt._relationship_block(guest, Relationship(stage=Stage.POST_STAY, name="Priya"))
    assert len(block) / 4 <= 150, f"relationship block is ~{len(block) / 4:.0f} tokens"


def test_an_upcoming_booking_for_a_first_time_caller_still_gets_a_block():
    guest = _guest(name=None, call_count=0)
    section = _guest_memory_section(guest, relationship=Relationship(stage=Stage.UPCOMING))
    assert "treat them as a new guest" in section and "stay coming up" in section


def test_both_agents_carry_the_block():
    guest = _guest(name="Priya", call_count=3)
    relationship = Relationship(stage=Stage.LOYAL, name="Priya", completed_stays=3)
    for prompt in (
        build_system_prompt(_property(), guest, _user(), relationship=relationship),
        build_lead_system_prompt(_user(), [], guest, relationship=relationship),
    ):
        assert "Relationship: they are a loyal guest" in prompt


def test_there_is_no_host_facing_warmth_setting():
    """R3: warmth is on for every host, so no model, schema or dashboard file grows a setting for it."""
    hits = subprocess.run(
        ["grep", "-rniE", "warmth", "app/models/user.py", "app/schemas/user.py", "../frontend/src"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
    )
    assert hits.stdout.strip() == "", hits.stdout


def test_a_future_occasion_month_is_recallable():
    guest = _guest(name="Priya", call_count=2, facts={"occasion": {"text": "anniversary", "month": _month(3)}})
    assert 'occasion: "anniversary"' in _section(Stage.RETURNING, facts=guest.facts)
    assert isinstance(date.today(), date)


# --- the relationship line is not the discount ----------------------------------------------------------------


def test_a_guest_who_just_finished_a_second_stay_is_described_as_loyal_as_well_as_post_stay():
    guest = _guest(name="Priya", call_count=5)
    block = system_prompt._relationship_block(
        guest, Relationship(stage=Stage.POST_STAY, name="Priya", completed_stays=2, loyal=True)
    )
    assert "ended in the last two weeks" in block and "also a loyal guest" in block


def test_one_completed_stay_is_never_described_as_loyal():
    guest = _guest(name="Priya", call_count=2)
    for stage in (Stage.POST_STAY, Stage.UPCOMING, Stage.IN_STAY, Stage.RETURNING):
        block = system_prompt._relationship_block(guest, Relationship(stage=stage, completed_stays=1, loyal=False))
        assert "loyal" not in block


def test_the_loyal_post_stay_block_still_fits_its_token_budget():
    facts = {
        "occasion": {"text": "anniversary", "month": _month(-1)},
        "trip_purpose": {"text": "couple's getaway", "month": _month(-1)},
    }
    guest = _guest(name="Priya", call_count=3, facts=facts)
    block = system_prompt._relationship_block(
        guest, Relationship(stage=Stage.POST_STAY, name="Priya", completed_stays=2, loyal=True)
    )
    assert len(block) / 4 <= 160, f"~{len(block) / 4:.0f} tokens"


@pytest.mark.parametrize("stays", [0, 1, 2, 5])
def test_the_relationship_block_never_depends_on_whether_the_host_offers_a_discount(stays):
    """The warm line about a guest's history and a repeat-guest DISCOUNT are separate: the block is identical
    whether or not the host defined a discount, and it never mentions one."""
    guest = _guest(name="Priya", call_count=3)
    relationship = Relationship(stage=Stage.RETURNING, name="Priya", completed_stays=stays, loyal=stays >= 2)
    with_rule = _guest_memory_section(guest, True, stays, relationship)
    without_rule = _guest_memory_section(guest, False, stays, relationship)
    block = system_prompt._relationship_block(guest, relationship)
    assert block.strip() in with_rule and block.strip() in without_rule
    assert "discount" not in block.lower() and "guest_loyalty" not in block


def test_a_discount_hint_appears_only_when_the_host_defined_one():
    guest = _guest(name="Priya", call_count=3)
    relationship = Relationship(stage=Stage.LOYAL, name="Priya", completed_stays=3, loyal=True)
    assert "discount" not in _guest_memory_section(guest, False, 3, relationship).lower()  # no host policy
    assert 'guest_loyalty="returning"' in _guest_memory_section(guest, True, 3, relationship)  # host policy exists


def test_the_greeting_is_the_same_with_or_without_a_host_discount_policy():
    from app.prompts.system_prompt import first_message_for

    guest = _guest(name="Priya", call_count=3)
    relationship = Relationship(stage=Stage.LOYAL, name="Priya", completed_stays=3, loyal=True)
    greeting = first_message_for(_property(), guest, _user(), relationship)
    assert "discount" not in greeting.lower() and "offer" not in greeting.lower()
