"""Adds The Leo Hotels' known facts to a host's FAQ page, ONLY where they are missing. Nothing is overwritten.

What it does NOT do (this is not a seed): it never creates the host or a property, never changes rates, photos, host
settings or an existing FAQ/policy row (so anything the host has edited stays as edited). Run it after the host and the
room-type properties exist on the dashboard; edit the FAQ page afterwards as you like.

  * A hotel-wide fact is added if the host has no FAQ with the same question (case and spacing ignored).
  * A room-type fact is added if that property has none; room types are matched to the host's properties by name. A
    room type with no matching property is skipped and listed.
  * A policy is added only if the host has no active policy on that topic.
  * Facts that conflict between sources are added as status "pending": the agent never speaks them, the host reviews them.
  * The INVENTED demo facts (laundry, room service ...) are skipped unless --include-demo-placeholders is given; they are
    labelled verified_by=demo_placeholder and are spoken as fact on a call, so never use them with a real prospect.

Run from backend/ (DATABASE_URL comes from your .env; a non-production database must be named on purpose):
  SEED_ALLOWED_DB_MARKERS=<project ref> ENVIRONMENT=development python -m scripts.add_leo_faqs_if_missing --host-email you@example.com --dry-run
  SEED_ALLOWED_DB_MARKERS=<project ref> ENVIRONMENT=development python -m scripts.add_leo_faqs_if_missing --host-email you@example.com
"""

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass

from sqlalchemy import select

from app.config import settings
from scripts import seed_leo_hotels_demo as leo


def norm(text: str) -> str:
    """A question in one comparable form: lower case, punctuation and spacing ignored."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


@dataclass(frozen=True)
class Fact:
    question: str
    answer: str
    category: str
    verified_by: str
    status: str
    room_key: str | None  # None = hotel-wide


def all_facts(include_demo_placeholders: bool = False) -> list[Fact]:
    facts = [Fact(q, a, c, v, "verified", None) for q, a, c, v in leo.VERIFIED_FACTS]
    if include_demo_placeholders:
        facts += [Fact(q, a, c, leo.DEMO_TAG, "verified", None) for q, a, c in leo.DEMO_FACTS]
    facts += [Fact(q, a, c, f"pending:{src}", "pending", key) for q, a, c, src, key in leo.PENDING_FACTS]
    facts += [Fact(q, a, c, v, "verified", key) for q, a, c, v, key in leo.ROOM_FACTS]
    for room in leo.ROOMS:
        facts.append(Fact(room.description_q, room.description_a, "rooms", leo._site(leo.ROOM_PAGES[room.key]), "verified", room.key))
    return facts


def plan_additions(facts: list[Fact], existing: dict[str | None, set[str]], property_ids: dict[str, object]):
    """-> (to_add, already_there, skipped_no_property). `existing` maps property id (or None for hotel-wide) to the
    normalised questions the host already has; `property_ids` maps a room key to the host's property id."""
    to_add, present, skipped = [], [], []
    for fact in facts:
        if fact.room_key is None:
            scope = None
        elif fact.room_key in property_ids:
            scope = property_ids[fact.room_key]
        else:
            skipped.append(fact)
            continue
        (present if norm(fact.question) in existing.get(scope, set()) else to_add).append((fact, scope))
    return to_add, present, skipped


async def run(host_email: str, dry_run: bool, include_demo: bool) -> int:
    from app.database import AsyncSessionLocal
    from app.models.faq_entry import FaqEntry
    from app.models.policy import Policy
    from app.models.property import Property
    from app.models.user import User

    async with AsyncSessionLocal() as db:
        host = await db.scalar(select(User).where(User.email == host_email))
        if host is None:
            print(f"No host with email {host_email}. Create the host and its room types on the dashboard first; this script creates nothing.")
            return 1
        props = list((await db.scalars(select(Property).where(Property.user_id == host.id))).all())
        by_name = {p.name.strip().lower(): p.id for p in props if p.name}
        property_ids = {r.key: by_name[r.name.strip().lower()] for r in leo.ROOMS if r.name.strip().lower() in by_name}
        rows = (await db.execute(select(FaqEntry.property_id, FaqEntry.question).where(FaqEntry.user_id == host.id))).all()
        existing: dict = {}
        for pid, q in rows:
            existing.setdefault(pid, set()).add(norm(q))

        to_add, present, skipped = plan_additions(all_facts(include_demo), existing, property_ids)
        active_topics = set(
            (await db.scalars(select(Policy.topic).where(Policy.user_id == host.id, Policy.property_id.is_(None), Policy.status == "active"))).all()
        )
        policies_to_add = [p for p in leo.POLICIES if p[0] not in active_topics or p[0] == "other"]
        # "other" policies are told apart by title
        if "other" in active_topics:
            titles = set((await db.scalars(select(Policy.title).where(Policy.user_id == host.id, Policy.property_id.is_(None), Policy.topic == "other", Policy.status == "active"))).all())
            policies_to_add = [p for p in policies_to_add if p[0] != "other" or p[1] not in titles]

        print(f"Host {host_email}: {len(props)} propert{'y' if len(props) == 1 else 'ies'}; matched room types: {sorted(property_ids) or 'none'}")
        print(f"FAQs: {len(to_add)} to add, {len(present)} already there (left as they are), {len(skipped)} skipped (no matching property)")
        for room in leo.ROOMS:
            if room.key not in property_ids:
                print(f"  no property named {room.name!r}: its room-type facts are skipped")
        print(f"Policies: {len(policies_to_add)} to add, {len(leo.POLICIES) - len(policies_to_add)} already there")
        if not include_demo:
            print(f"Invented demo placeholders: skipped ({len(leo.DEMO_FACTS)}); use --include-demo-placeholders only for a private demo")
        if dry_run:
            for fact, scope in to_add:
                print(f"  + [{fact.status}] {fact.question}")
            print("Dry run: nothing was written.")
            return 0

        for fact, scope in to_add:
            db.add(FaqEntry(user_id=host.id, property_id=scope, question=fact.question, answer=fact.answer,
                            category=fact.category, status=fact.status, verified_by=fact.verified_by[:255]))
        for topic, title, text, excerpt in policies_to_add:
            db.add(Policy(user_id=host.id, property_id=None, topic=topic, status="active", title=title, text=text, source_excerpt=excerpt))
        await db.commit()
        host_id = host.id
        if to_add or policies_to_add:
            await leo._resync(db, host_id)
            await leo._embeddings(db, host_id)
        print(f"Added {len(to_add)} FAQ(s) and {len(policies_to_add)} policy(ies). Edit them on the FAQ page.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Add Leo's facts to a host's FAQ page where missing (never overwrites).")
    parser.add_argument("--host-email", required=True, help="the host's login email (the host must already exist)")
    parser.add_argument("--dry-run", action="store_true", help="print what would be added; write nothing")
    parser.add_argument("--include-demo-placeholders", action="store_true", help="also add the INVENTED demo facts")
    args = parser.parse_args(argv)
    print(f"Database: {leo.check_database_is_dev(settings.database_url)}")
    return asyncio.run(run(args.host_email, args.dry_run, args.include_demo_placeholders))


if __name__ == "__main__":
    sys.exit(main())
