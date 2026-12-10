"""The prompt budget gate (scripts/prompt_budget.py): the instructions Mira carries on every LLM request
must not silently grow past the ceilings in scripts/prompt_budget.json."""

import json

from scripts import prompt_budget


def test_prompts_are_within_budget():
    sizes = prompt_budget.measure()
    budget = json.loads(prompt_budget.BUDGET_FILE.read_text())
    over = {name: (sizes[name], ceiling) for name, ceiling in budget.items() if sizes[name] > ceiling}
    assert not over, f"prompt grew past its budget (tokens, ceiling): {over}"


def test_every_ceiling_names_a_measured_block():
    assert set(json.loads(prompt_budget.BUDGET_FILE.read_text())) <= set(prompt_budget.measure())


def test_gate_exits_non_zero_when_a_block_is_over(monkeypatch, tmp_path):
    ceilings = tmp_path / "budget.json"
    ceilings.write_text(json.dumps({"GOLDEN_RULES": 10}))
    monkeypatch.setattr(prompt_budget, "BUDGET_FILE", ceilings)
    monkeypatch.setattr("sys.argv", ["prompt_budget"])
    assert prompt_budget.main() == 1
