"""C6 (docs/conversational-building.md): the prompt text that the code guards depend on must survive any
rewrite of the prompt. If a refactor drops one of these strings the guard still runs but the model is no
longer told the rule it enforces, and the two drift apart silently."""

import uuid

import pytest

from app.models.property import Property
from app.models.user import User
from app.prompts.system_prompt import (
    DEFAULT_CLOSING_PHRASE,
    DEFAULT_ESCALATION_PHRASE,
    build_lead_system_prompt,
    build_system_prompt,
)


def _host() -> User:
    return User(id=uuid.uuid4(), email="host@example.com", hashed_password="x", name="Asha")


def _property(host: User) -> Property:
    return Property(id=uuid.uuid4(), user_id=host.id, name="Glasshouse Studio", city="Goa", base_price=4500, max_guests=4)


def _prompts() -> dict[str, str]:
    host = _host()
    return {
        "guest_support": build_system_prompt(_property(host), None, host),
        "lead_agent": build_lead_system_prompt(host, [_property(host)]),
    }


@pytest.mark.parametrize("agent", ["guest_support", "lead_agent"])
def test_knowledge_boundary_rule_is_in_the_prompt(agent):
    prompt = _prompts()[agent]
    assert "KNOWLEDGE BOUNDARY (overrides every other rule)" in prompt  # the rule kb_grounding_guard enforces


@pytest.mark.parametrize("agent", ["guest_support", "lead_agent"])
def test_money_rule_is_in_the_knowledge_boundary_block(agent):
    from app.voice.kb_grounding_guard import MONEY_FALLBACK_LINE

    prompt = _prompts()[agent]
    boundary = " ".join(prompt[prompt.index("KNOWLEDGE BOUNDARY (overrides every other rule)") :].split())
    assert "MONEY: say an amount, percentage, discount, offer, refund, deposit, fee, advance" in boundary
    assert "never estimate, round, add up or work one out yourself" in boundary
    # The agent is told to say the same thing the money guard replaces an unsupported sentence with.
    assert MONEY_FALLBACK_LINE.split(".")[0].lower() in boundary.lower()


@pytest.mark.parametrize("agent", ["guest_support", "lead_agent"])
def test_escalation_phrasing_and_the_loop_in_the_host_ban_are_in_the_prompt(agent):
    prompt = _prompts()[agent]
    assert f'Escalation phrasing: "{DEFAULT_ESCALATION_PHRASE}"' in prompt  # escalation_phrase_guard
    assert "let me loop in the host" in prompt  # quoted in the ban, which the guard backs up in code


@pytest.mark.parametrize("agent", ["guest_support", "lead_agent"])
def test_closing_phrasing_is_in_the_prompt(agent):
    prompt = _prompts()[agent]
    assert f'Closing phrasing: "{DEFAULT_CLOSING_PHRASE}"' in prompt  # end_call_reliability_guard matches it
