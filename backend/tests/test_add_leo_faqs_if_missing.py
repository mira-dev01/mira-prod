from scripts import add_leo_faqs_if_missing as m
from scripts import seed_leo_hotels_demo as leo

def test_existing_question_is_left_alone_and_new_one_added():
    facts = m.all_facts()
    first = next(f for f in facts if f.room_key is None)
    existing = {None: {m.norm(first.question.upper() + "  ")}}
    to_add, present, skipped = m.plan_additions(facts, existing, {r.key: f"p-{r.key}" for r in leo.ROOMS})
    assert any(f is first for f, _ in present)
    assert all(f is not first for f, _ in to_add) and to_add

def test_room_without_matching_property_is_skipped_not_created():
    facts = m.all_facts()
    keep = leo.ROOMS[0].key
    to_add, present, skipped = m.plan_additions(facts, {}, {keep: "p"})
    assert skipped and all(f.room_key not in (None, keep) for f in skipped)
    assert all(scope == "p" or scope is None for _, scope in to_add)

def test_demo_placeholders_only_when_asked():
    assert all(f.verified_by != leo.DEMO_TAG for f in m.all_facts())
    assert any(f.verified_by == leo.DEMO_TAG for f in m.all_facts(include_demo_placeholders=True))

def test_pending_facts_are_never_marked_verified():
    assert all(f.status == "pending" for f in m.all_facts() if f.verified_by.startswith("pending:"))
