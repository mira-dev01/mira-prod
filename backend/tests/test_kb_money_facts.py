"""Knowledge base: facts that state money are tagged, returned marked "state exactly", and a discount written in a
host FAQ or policy is never handed to the agent to speak."""

import uuid
from types import SimpleNamespace

from app.models.property import Property
from app.services.property.chunking import build_fact_chunks
from app.services.property.kb_retrieval import Fact, KbSearchResult, render_kb_result


def _property(**overrides) -> Property:
    fields = dict(
        id=uuid.uuid4(), user_id=uuid.uuid4(), name="Sunset Villa", city="Manali", base_price=5000,
        check_in_time="14:00", check_out_time="11:00", max_guests=6, minimum_nights=1, faq=[], amenities=[],
        landmarks=[], seasonal_notes=[], house_rules=None, neighborhood_info=None, usp=None,
    )  # fmt: skip
    fields.update(overrides)
    return Property(**fields)


def _faq(question, answer):
    return SimpleNamespace(id=uuid.uuid4(), question=question, answer=answer, category=None, verified_by="host")


def _facts(*entries):
    return {d.text: d for d in build_fact_chunks(_property(), list(entries))}


def test_money_facts_are_tagged_with_their_kinds():
    facts = _facts(
        _faq("Is there a deposit?", "A refundable security deposit of ₹5,000 is taken at check-in."),
        _faq("Is parking free?", "Yes, parking is free."),
        _faq("Is there a pool?", "Yes, there is a pool."),
    )
    deposit = next(d for t, d in facts.items() if "deposit" in t)
    parking = next(d for t, d in facts.items() if "parking" in t)
    pool = next(d for t, d in facts.items() if "pool" in t)
    assert deposit.meta["money"] == ["amount", "deposit", "refund"]
    assert parking.meta["money"] == ["free"]
    assert not (pool.meta or {}).get("money")


def test_structured_facts_without_money_are_not_tagged():
    checkin = next(d for d in build_fact_chunks(_property(), []) if "Check-in time" in d.text)
    assert not (checkin.meta or {}).get("money")


def _render(*texts):
    facts = [Fact(id=uuid.uuid4(), text=t, source_kind="faq_entry") for t in texts]
    return render_kb_result("Sunset Villa", KbSearchResult("found", facts), "miss")


def test_search_results_mark_money_facts_state_exactly():
    rendered = _render("Q: Deposit? A: A security deposit of ₹5,000 is taken.", "Q: Pool? A: Yes, there is a pool.")
    assert "1. [MONEY FACT -- state exactly as written" in rendered
    assert "2. Q: Pool?" in rendered and "MONEY FACT" not in rendered.split("2. ")[1]


def test_a_discount_in_a_host_faq_or_policy_is_withheld_from_the_agent():
    rendered = _render(
        "Q: Any discount? A: We give 15% off for stays of 5 nights or more.",
        "Policy (Pricing): Repeat guests get a special offer of ₹500 off.",
    )
    assert "15%" not in rendered and "₹500" not in rendered
    assert rendered.count("Do NOT state it") == 2 and "negotiate_rate" in rendered


def test_an_old_fact_without_a_tag_is_still_marked_from_its_text():
    fact = Fact(id=None, text="Late check-out costs ₹1,000.", source_kind="faq_entry", meta={"scope": "property"})
    assert "[MONEY FACT" in render_kb_result("Sunset Villa", KbSearchResult("found", [fact]), "miss")
