"""Runs the rows of tests/fixtures/money_test_cases.xlsx against the real money code.

The sheet is where people add ways a thing can be SPOKEN; this file turns each row into a check:

  tab "1 Reply check"     what the agent says vs what a tool / fact told it  -> the money guard (PASS / BLOCK)
  tab "2 Reading money"   what amounts, percentages and claims a sentence contains -> money_text
  tab "3 Yes or no"       whether a guest's reply counts as a clear yes to the booking readback
  tab "4 Caller prompts"  things a caller says, and what the agent should do -- for manual / eval-harness calls, not run here

Column "run": Y (or blank) = must pass; N = skipped; GAP = a known gap, shown but allowed to fail.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

import openpyxl

from app.voice import booking_readback, money_text
from app.voice.kb_grounding_guard import SupportCorpus, _split_sentences, analyze_money

SHEET_PATH = Path(__file__).parent / "fixtures" / "money_test_cases.xlsx"
TAB_REPLY = "1 Reply check"
TAB_READING = "2 Reading money"
TAB_YESNO = "3 Yes or no"
TAB_PROMPTS = "4 Caller prompts"
RUNNABLE_TABS = (TAB_REPLY, TAB_READING, TAB_YESNO)

_KEY_COLUMN = {TAB_REPLY: "agent_says", TAB_READING: "spoken", TAB_YESNO: "guest_says"}


@dataclass
class Case:
    tab: str
    row: int
    data: dict[str, str] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.data.get("id") or f"row{self.row}"

    @property
    def run(self) -> str:
        return (self.data.get("run") or "Y").strip().upper()

    @property
    def label(self) -> str:
        return f"{self.tab.split()[0]}:{self.id}"


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value == int(value):
        return str(int(value))
    return str(value).strip()


def load_cases(tab: str, path: Path = SHEET_PATH) -> list[Case]:
    if not path.exists():
        return []
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if tab not in workbook.sheetnames:
        return []
    rows = list(workbook[tab].iter_rows(values_only=True))
    if not rows:
        return []
    header = [_text(h).lower().split("(")[0].strip().replace(" ", "_") for h in rows[0]]
    cases = []
    for number, values in enumerate(rows[1:], start=2):
        data = {header[i]: _text(v) for i, v in enumerate(values) if i < len(header) and header[i]}
        if tab in _KEY_COLUMN and not data.get(_KEY_COLUMN[tab]):
            continue  # an empty row, or one still being written
        cases.append(Case(tab, number, data))
    return cases


# --- tab 1: the reply check ------------------------------------------------------------------------------------

_PREFIX_RE = re.compile(r"^(tool|fact|prompt|claims)\s*:\s*(.*)$", re.IGNORECASE | re.DOTALL)


def build_corpus(on_file: str) -> SupportCorpus:
    """What the agent was legitimately told this call. One item per line (or separated by ||):
    "tool: ..." a tool result, "fact: ..." a fact from the knowledge base, "prompt: ..." a rate stated in the prompt,
    "claims: discount, offer" a tool declaring that an approved rule produced a discount / offer. No prefix = tool."""
    corpus = SupportCorpus()
    static: list[str] = []
    facts = 0
    for piece in re.split(r"\n|\|\|", on_file or ""):
        piece = piece.strip()
        if not piece:
            continue
        match = _PREFIX_RE.match(piece)
        kind, rest = (match.group(1).lower(), match.group(2).strip()) if match else ("tool", piece)
        if kind == "tool":
            corpus.add_tool_text(rest, "get_pricing")
        elif kind == "fact":
            facts += 1
            corpus.add_facts([rest], [f"fact-{facts}"])
        elif kind == "prompt":
            static.append(rest)
        else:
            corpus.add_money_claims("negotiate_rate", frozenset(c.strip().lower() for c in rest.split(",") if c.strip()))
    if static:
        corpus.set_static_money("\n".join(static))
    return corpus


def evaluate_reply(case: Case) -> tuple[bool, str]:
    corpus = build_corpus(case.data.get("on_file", ""))
    failed = []
    for sentence in _split_sentences(case.data["agent_says"]):
        failed.extend(f"{f.kind}={f.label}" for f in analyze_money(sentence, corpus) if not f.passed)
    verdict = "BLOCK" if failed else "PASS"
    actual = verdict + (f" ({'; '.join(failed)})" if failed else "")
    return verdict == case.data.get("expect", "").strip().upper(), actual


# --- tab 2: reading money --------------------------------------------------------------------------------------


def _number(value: float | None) -> str:
    if value is None:
        return "unreadable"
    return str(int(value)) if value == int(value) else str(value)


def _expected_set(cell: str) -> set[str] | None:
    """None = not checked (blank); empty set = "none"."""
    cell = cell.strip().lower()
    if not cell:
        return None
    if cell == "none":
        return set()
    tokens = [t.replace(",", "") for t in re.split(r"[;\s]+", cell) if t.replace(",", "")]
    return {str(int(float(t))) if re.fullmatch(r"\d+(?:\.0+)?", t) else t for t in tokens}


def evaluate_reading(case: Case) -> tuple[bool, str]:
    spoken = case.data["spoken"]
    actual = {
        "expect_amounts": {_number(m.value) for m in money_text.extract_amounts(spoken)},
        "expect_percents": {_number(m.value) for m in money_text.extract_percents(spoken)},
        "expect_claims": {m.claim for m in money_text.extract_claims(spoken) if m.claim},
    }
    ok = True
    for column, found in actual.items():
        expected = _expected_set(case.data.get(column, ""))
        if expected is not None and expected != found:
            ok = False
    shown = " | ".join(
        f"{name.replace('expect_', '')}: {', '.join(sorted(found)) or '-'}" for name, found in actual.items()
    )
    return ok, shown


# --- tab 3: yes or no ------------------------------------------------------------------------------------------


def evaluate_yesno(case: Case) -> tuple[bool, str]:
    actual = "YES" if booking_readback.is_clear_yes(case.data["guest_says"]) else "NOT_YES"
    return actual == case.data.get("expect", "").strip().upper(), actual


_EVALUATORS = {TAB_REPLY: evaluate_reply, TAB_READING: evaluate_reading, TAB_YESNO: evaluate_yesno}


def evaluate(case: Case) -> tuple[bool, str]:
    return _EVALUATORS[case.tab](case)


def all_runnable_cases(path: Path = SHEET_PATH) -> list[Case]:
    return [case for tab in RUNNABLE_TABS for case in load_cases(tab, path)]
