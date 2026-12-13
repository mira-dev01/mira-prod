"""The sales-conversation golden scenarios (23-27): well-formed, registered in the manifest, and -- because no
judge key can run them here -- each scenario's PREMISE is checked against the real retrieval code on the
eval host's own seeded properties. A scenario whose data no longer produces the situation it describes would
pass for the wrong reason."""

import uuid
from pathlib import Path

import pytest
import yaml

from app.models.property import Property
from app.schemas.tool import RecommendPropertiesArgs
from app.services.property.locality import set_locality
from app.services.property.pitch_formatter import render_recommendation_text
from app.services.property.retrieval import orchestrator
from eval.seed import EVAL_PROPERTIES

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
SCENARIOS = sorted((EVAL_DIR / "scenarios" / "sales_conversation").glob("*.yaml"))


def test_there_is_one_scenario_for_each_sales_case():
    assert [p.stem for p in SCENARIOS] == [
        "around_figure_gives_options_near_it",
        "cheap_stay_stays_in_one_band",
        "every_option_is_offered_in_price_tiers",
        "keen_guest_is_not_offered_the_handoff",
        "low_interest_gets_the_pictures_offer",
        "misheard_city_is_asked_not_denied",
    ]


@pytest.mark.parametrize("path", SCENARIOS, ids=lambda p: p.stem)
def test_each_scenario_is_well_formed_and_in_the_manifest(path):
    body = yaml.safe_load(path.read_text())
    assert body["name"] == path.stem
    assert body["judge"]["eval"]["factory"] == "eval.judge_llm.make_judge_llm"
    assert body["turns"] and all(turn["user"] and turn["expect"] for turn in body["turns"])
    manifest = yaml.safe_load((EVAL_DIR / "manifest.yaml").read_text())
    listed = [s for entry in manifest["suite"] for s in entry["scenarios"]]
    assert f"scenarios/sales_conversation/{path.name}" in listed


async def _seed_eval_host(db_session, user):
    for name, city, locality, price, guests in EVAL_PROPERTIES:
        prop = Property(user_id=user.id, name=name, city=city, base_price=price, max_guests=guests,
                        exophone=f"+9180{uuid.uuid4().int % 10**8:08d}")
        set_locality(prop, locality)
        db_session.add(prop)
    await db_session.commit()


async def _recommend(db_session, user, **args):
    result = await orchestrator.recommend_properties(db_session, RecommendPropertiesArgs(**args), user.id)
    return result, render_recommendation_text(result)


async def test_premise_23_cheap_in_bengaluru_leads_with_the_hsr_studio_only(db_session, test_user):
    await _seed_eval_host(db_session, test_user)
    result, text = await _recommend(db_session, test_user, price_intent="cheap", preferred_location="Bengaluru",
                                    num_guests=2, nights=1)
    assert [c.spoken_name for c in result.options] == ["1BHK Studio in HSR Layout"]
    assert "14,500" not in text.split("PRICE BAND")[0] and "9,500" not in text.split("PRICE BAND")[0]


async def test_premise_24_around_8000_gives_the_koramangala_home_first(db_session, test_user):
    await _seed_eval_host(db_session, test_user)
    result, _ = await _recommend(db_session, test_user, budget_amount=8000, budget_approximate=True,
                                 budget_basis="per_night", preferred_location="Bengaluru", num_guests=2, nights=1)
    names = [c.spoken_name for c in result.options]
    assert names[0] == "2BHK Courtyard Home in Koramangala" and len(names) <= 2
    assert "1BHK Studio in HSR Layout" not in names and "4BHK Pool Villa in Whitefield" not in names


async def test_premise_25_26_the_options_are_on_record_for_the_handoff(db_session, test_user):
    await _seed_eval_host(db_session, test_user)
    result, _ = await _recommend(db_session, test_user, budget_amount=8000, budget_approximate=True,
                                 budget_basis="per_night", preferred_location="Bengaluru", num_guests=2, nights=1)
    assert result.options  # the scenario's second turn needs options to have been shown


async def test_premise_27_bangle_is_asked_about_not_denied(db_session, test_user):
    await _seed_eval_host(db_session, test_user)
    result, text = await _recommend(db_session, test_user, preferred_location="Bangle", num_guests=2)
    assert result.suggested_places == ["Bengaluru"] and "Did you mean Bengaluru?" in text
    assert "We don't have a property" not in text and not result.options
