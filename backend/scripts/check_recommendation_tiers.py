"""Look at how Mira would present property recommendations, using the real code.

    python -m scripts.check_recommendation_tiers                 # offline: no database, no network
    python -m scripts.check_recommendation_tiers --db            # also run the real search on throwaway rows
    python -m scripts.check_recommendation_tiers --guests 20     # change the guest count used by --db

Offline mode renders the LonaVilla demo portfolio (scripts/seed_lonavilla_demo.py) at 3, 8 and 20
options through `render_recommendation_text`, and prints the presentation shape, the price tiers and the
size of the tool result in tokens (characters / 4, the same estimate as scripts/prompt_budget.py).

`--db` seeds the demo portfolio into a transaction, runs `orchestrator.recommend_properties` against it
with several guest requests, prints the shape, timing and tool-result size, and ROLLS THE TRANSACTION BACK:
nothing is ever committed. It refuses any database whose name does not contain "test" or "eval"
(`assert_safe_eval_database`), so it cannot be pointed at real host data by mistake.

Exit code 0 when every check passes, 1 otherwise.
"""

import argparse
import asyncio
import re
import sys
import time
import uuid

from app.services.property.card import PropertyCard
from app.services.property.pitch_formatter import RecommendationResult, render_recommendation_text
from app.services.property.price_tiers import OVERVIEW_NAMES_PER_TIER, PLAIN_LIST_MAX_OPTIONS, TIER_LIST_MAX_OPTIONS
from scripts.seed_lonavilla_demo import PROPERTIES

_ID_RE = re.compile(r"property_id: ([0-9a-f-]{36})")


def _tokens(text: str) -> int:
    return len(text) // 4


def _demo_cards(min_guests: int = 0, limit: int | None = None) -> list[PropertyCard]:
    cards = []
    for name, locality, bhk, guests, price, amenities in PROPERTIES:
        if guests >= min_guests:
            cards.append(
                PropertyCard(
                    property_id=uuid.uuid4(),
                    spoken_name=name,
                    display_name=name,
                    city="Lonavala",
                    property_type="villa",
                    bedroom_count=bhk,
                    base_price=float(price),
                    max_guests=guests,
                    top_amenities=[a.lower() for a in amenities[:2]],
                    usp=None,
                    match_reasons=[],
                    comparison_note="",
                    is_premium=False,
                    amenity_checklist="",
                )
            )
    return cards[:limit] if limit else cards


def _expected_shape(count: int) -> str:
    if count <= PLAIN_LIST_MAX_OPTIONS:
        return "list"
    return "tiers" if count <= TIER_LIST_MAX_OPTIONS else "overview"


def _verify(label: str, result: RecommendationResult, text: str) -> list[str]:
    """What must hold for every rendering, whatever the shape. Returns the failures."""
    problems = []
    count = len(result.options)
    if result.presentation != _expected_shape(count):
        problems.append(f"{label}: {count} options should be {_expected_shape(count)!r}, got {result.presentation!r}")
    ids_in_text = set(_ID_RE.findall(text))
    ids_returned = {str(card.property_id) for card in result.options}
    if ids_in_text != ids_returned:
        problems.append(f"{label}: tool result carries {len(ids_in_text)} property_ids, expected {len(ids_returned)}")
    spoken_order = [m.start() for m in (re.search(re.escape(c.spoken_name), text) for c in result.ordered_options()) if m]
    if spoken_order != sorted(spoken_order):
        problems.append(f"{label}: options are not listed lowest price first")
    if result.presentation == "overview":
        if "ONE narrowing question" not in text:
            problems.append(f"{label}: overview has no single narrowing question instruction")
        aloud = result.names_expected_aloud()
        names_aloud = [c.spoken_name for c in result.options if c.property_id in aloud]
        expected = sum(min(OVERVIEW_NAMES_PER_TIER, t.count) for t in result.tiers)
        if len(names_aloud) != expected:
            problems.append(f"{label}: {len(names_aloud)} names expected aloud, tiers say {expected}")
        name_aloud_block = text.split("NAME ALOUD:")
        if len(name_aloud_block) - 1 != len(result.tiers):
            problems.append(f"{label}: each tier needs a NAME ALOUD block")
    elif any(card.spoken_name not in text for card in result.options):
        problems.append(f"{label}: a property name is missing from the text")
    return problems


def _show(label: str, result: RecommendationResult, elapsed_ms: float | None = None) -> tuple[str, list[str]]:
    text = render_recommendation_text(result)
    tiers = ", ".join(f"{t.label}: {t.count} @ {t.low:,.0f}-{t.high:,.0f}" for t in result.tiers)
    timing = f", search {elapsed_ms:.1f} ms" if elapsed_ms is not None else ""
    print(f"\n===== {label}: {len(result.options)} options -> {result.presentation}{timing}, ~{_tokens(text)} tokens")
    print(f"tiers: {tiers or '(none)'}")
    print("-" * 60)
    print(text)
    return text, _verify(label, result, text)


def run_offline() -> list[str]:
    problems: list[str] = []
    cases = (
        ("3 options", RecommendationResult(options=_demo_cards(20, 3))),
        ("4 options (edge of a plain list)", RecommendationResult(options=_demo_cards(0, PLAIN_LIST_MAX_OPTIONS))),
        ("5 options (edge of tiers)", RecommendationResult(options=_demo_cards(0, PLAIN_LIST_MAX_OPTIONS + 1))),
        ("8 options (20 guests)", RecommendationResult(options=_demo_cards(20))),
        ("10 options (edge of tiers)", RecommendationResult(options=_demo_cards(0, TIER_LIST_MAX_OPTIONS))),
        (
            "20 options",
            RecommendationResult(options=_demo_cards(0), narrow_by=["budget", "bedrooms", "amenities"]),
        ),
    )
    for label, result in cases:
        problems += _show(label, result)[1]
    return problems


async def run_db(guests: int) -> list[str]:
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.models.property import Property
    from app.models.user import User
    from app.schemas.tool import RecommendPropertiesArgs
    from app.services.property.retrieval import orchestrator
    from app.voice.eval_mode import assert_safe_eval_database

    assert_safe_eval_database(settings.database_url)
    problems: list[str] = []
    async with AsyncSessionLocal() as db:
        try:
            host = User(
                email=f"check-{uuid.uuid4().hex[:8]}@example.com",
                clerk_user_id=f"user_{uuid.uuid4().hex[:16]}",
                name="Throwaway Host",
            )
            db.add(host)
            await db.flush()
            for index, (name, locality, bhk, max_guests, price, amenities) in enumerate(PROPERTIES):
                db.add(
                    Property(
                        user_id=host.id,
                        name=name,
                        city="Lonavala",
                        locality=locality,
                        locality_key=locality.lower(),
                        bedroom_count=bhk,
                        max_guests=max_guests,
                        base_price=price,
                        amenities=amenities,
                        amenity_tags=[],
                        property_type="villa",
                        exophone=f"+91800099{index:04d}",
                    )
                )
            await db.flush()
            requests = (
                (f"{guests} guests in Lonavala", RecommendPropertiesArgs(num_guests=guests, preferred_location="Lonavala")),
                ("no filter at all", RecommendPropertiesArgs()),
                ("budget 25,000-40,000", RecommendPropertiesArgs(budget_amount=40000, budget_min=25000, budget_basis="per_night")),
            )
            for label, args in requests:
                started = time.perf_counter()
                result = await orchestrator.recommend_properties(db, args, host.id)
                elapsed = (time.perf_counter() - started) * 1000
                problems += _show(label, result, elapsed)[1]
        finally:
            await db.rollback()  # nothing is ever committed
    print("\n(rolled back: the database was left untouched)")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", action="store_true", help="also run the real search on throwaway rows (rolled back)")
    parser.add_argument("--guests", type=int, default=20, help="guest count for the --db search (default 20)")
    args = parser.parse_args()

    problems = run_offline()
    if args.db:
        problems += asyncio.run(run_db(args.guests))

    print("\n" + "=" * 60)
    if problems:
        print("FAILED:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print("OK: every rendering has the right shape, lists lowest price first, names everyone it must, and carries every property_id.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
