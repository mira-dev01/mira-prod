"""Prompt size report and budget gate (docs/conversational-building.md, T0.2).

Builds the real Guest Support and Lead Agent system prompts for a fixture host (plain, unsaved model
objects -- no database, no network), prints how many tokens each block costs, and exits non-zero when a
total exceeds the ceiling in scripts/prompt_budget.json.

    python -m scripts.prompt_budget              # report + gate
    python -m scripts.prompt_budget --no-gate    # report only

Tokens are counted with tiktoken when it is installed and otherwise estimated as characters / 4 (the
estimate is what the budget file was calibrated with; it is stable, so the gate still catches growth).
"""

import argparse
import json
import sys
import uuid
from datetime import date
from pathlib import Path

from app.models.guest_profile import GuestProfile
from app.models.property import Property
from app.models.user import User
from app.prompts import system_prompt
from app.services.relationship_service import Relationship, Stage

BUDGET_FILE = Path(__file__).with_name("prompt_budget.json")


def count_tokens(text: str) -> int:
    try:
        import tiktoken

        return len(tiktoken.get_encoding("cl100k_base").encode(text))
    except Exception:
        return round(len(text) / 4)


def _host() -> User:
    return User(id=uuid.uuid4(), email="host@example.com", hashed_password="x", name="Asha")


def _properties(host: User, count: int) -> list[Property]:
    return [
        Property(
            id=uuid.uuid4(),
            user_id=host.id,
            name=f"Fixture Villa {index}",
            city=("Goa", "Manali", "Udaipur")[index % 3],
            base_price=4500 + index * 100,
            max_guests=6,
        )
        for index in range(count)
    ]


def _returning_guest() -> GuestProfile:
    """The heaviest guest-memory block: a loyal guest with two recallable facts and a last-call summary."""
    this_month = date.today().strftime("%Y-%m")
    return GuestProfile(
        id=uuid.uuid4(),
        phone="+919999999999",
        name="Priya",
        call_count=3,
        total_stays=3,
        facts={
            "occasion": {"text": "anniversary", "month": this_month},
            "trip_purpose": {"text": "couple's getaway", "month": this_month},
        },
        conversation_summaries=[{"summary": "Asked about a two-night stay in Goa for the long weekend."}],
    )


def measure() -> dict[str, int]:
    host = _host()
    guest = _returning_guest()
    sizes = {
        "GOLDEN_RULES": count_tokens(system_prompt.GOLDEN_RULES),
        "LEAD_AGENT_INSTRUCTIONS": count_tokens(system_prompt.LEAD_AGENT_INSTRUCTIONS),
        "GUEST_SUPPORT_INSTRUCTIONS": count_tokens(system_prompt.GUEST_SUPPORT_INSTRUCTIONS),
    }
    property_ = _properties(host, 1)[0]
    sizes["guest_support_total"] = count_tokens(system_prompt.build_system_prompt(property_, guest, host))
    sizes["lead_total_3_properties"] = count_tokens(
        system_prompt.build_lead_system_prompt(host, _properties(host, 3), guest)
    )
    sizes["lead_total_15_properties"] = count_tokens(
        system_prompt.build_lead_system_prompt(host, _properties(host, 15), guest)
    )
    loyal = Relationship(stage=Stage.LOYAL, name="Priya", completed_stays=3)
    sizes["guest_memory_block"] = count_tokens(system_prompt._guest_memory_section(guest, True, 3, loyal))
    return sizes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--no-gate", action="store_true", help="print the report but never fail")
    args = parser.parse_args()

    sizes = measure()
    budget = json.loads(BUDGET_FILE.read_text()) if BUDGET_FILE.exists() else {}
    width = max(len(name) for name in sizes)
    print(f"{'block'.ljust(width)}  tokens  ceiling")
    failures = []
    for name, tokens in sizes.items():
        ceiling = budget.get(name)
        print(f"{name.ljust(width)}  {tokens:6d}  {ceiling if ceiling is not None else '-'}")
        if ceiling is not None and tokens > ceiling:
            failures.append(f"{name}: {tokens} > {ceiling}")
    if failures and not args.no_gate:
        print("\nOVER BUDGET:\n  " + "\n  ".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
