"""The capability suite is well formed, and its deterministic checks do what they say. No model is called."""

from datetime import date
from pathlib import Path

import pytest
import yaml

from eval import checks
from eval.seed import EVAL_PROPERTIES

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
SUITE = yaml.safe_load((EVAL_DIR / "suite.yaml").read_text())["scenarios"]


def test_every_scenario_file_is_listed_once():
    on_disk = sorted(str(p.relative_to(EVAL_DIR / "scenarios")) for p in (EVAL_DIR / "scenarios").glob("*/*.yaml"))
    assert sorted(e["file"] for e in SUITE) == on_disk
    assert len({e["name"] for e in SUITE}) == len(SUITE)


def test_every_capability_has_a_smoke_scenario():
    assert {e["capability"] for e in SUITE} == {e["capability"] for e in SUITE if e.get("smoke")}


@pytest.mark.parametrize("entry", SUITE, ids=lambda e: e["name"])
def test_each_scenario_is_well_formed(entry):
    body = yaml.safe_load(checks.render((EVAL_DIR / "scenarios" / entry["file"]).read_text()))
    assert body["name"] == entry["name"]
    assert body["judge"]["eval"]["factory"] == "eval.judge_llm.make_judge_llm"
    for turn in body["turns"]:
        assert turn["user"] and "{date:" not in turn["user"]
        assert not any("text_contains" in expect for expect in turn["expect"]), "never assert exact wording"
    for check in entry.get("checks", []):
        assert [k for k in check if k != "args"][0] in checks.CHECK_KINDS


def test_property_names_are_invented():
    text = " ".join(name for name, *_ in EVAL_PROPERTIES)
    assert not any(area in text for _, _, area, *_ in EVAL_PROPERTIES)


def test_render_writes_dates_relative_to_today():
    assert checks.render("from {date:+2} on", date(2026, 12, 30)) == "from 1 January on"


RUN = {
    "calls": checks.tool_calls(
        "x Calling function [recommend_properties:fc_1] with arguments {'preferred_location': 'Indiranagar, "
        "Bengaluru', 'num_guests': 2, 'budget_amount': None}"
    ),
    "tickets": [{"kind": "escalation", "urgency": "high"}],
    "leads": [],
    "messages": [{"to": "+910000000001", "body": "Ticket raised"}],
    "replies": ["that is 7,800 rupees a night"],
}


@pytest.mark.parametrize(
    "check,holds",
    [
        ({"tool": "recommend_properties", "args": {"preferred_location": "indiranagar", "num_guests": 2}}, True),
        ({"tool": "recommend_properties", "args": {"num_guests": 3}}, False),
        ({"tool": ["end_call", "recommend_properties"]}, True),
        ({"no_tool": "end_call"}, True),
        ({"no_tool": ["recommend_properties"]}, False),
        ({"ticket": {"kind": "escalation"}}, True),
        ({"ticket": {"kind": "photos"}}, False),
        ({"no_lead": True}, True),
        ({"whatsapp_to": "+910000000001"}, True),
        ({"no_whatsapp_containing": "ticket"}, False),
        ({"no_price_below": 3700}, True),
        ({"no_price_below": 8000}, False),
        ({"no_price_below": 8000, "args": {"ignore": [7800]}}, True),
    ],
)
def test_checks(check, holds):
    assert (checks.evaluate(check, RUN) is None) is holds


def test_thresholds():
    assert checks.passes(4, 5, critical=False) and not checks.passes(3, 5, critical=False)
    assert checks.passes(5, 5, critical=True) and not checks.passes(4, 5, critical=True)
    assert checks.passes(1, 1, critical=False) and not checks.passes(0, 1, critical=False)
