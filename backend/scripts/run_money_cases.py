"""Run tests/fixtures/money_test_cases.xlsx against the money code and show what does not match.

    cd backend && PYTHONPATH=. venv312/bin/python scripts/run_money_cases.py [--all] [--sheet PATH] [--out PATH]

Prints every row whose real result differs from what the sheet expects (--all prints every row), and writes a copy of
the sheet with the 'actual' and 'match' columns filled in (green = as expected, red = not, amber = a known GAP).
The sheet itself is never changed.
"""

import argparse
import sys
from pathlib import Path

import openpyxl
from openpyxl.styles import PatternFill

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.money_cases_runner import RUNNABLE_TABS, SHEET_PATH, all_runnable_cases, evaluate  # noqa: E402

GREEN = PatternFill("solid", fgColor="C6EFCE")
RED = PatternFill("solid", fgColor="FFC7CE")
AMBER = PatternFill("solid", fgColor="FFEB9C")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sheet", type=Path, default=SHEET_PATH)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--all", action="store_true", help="print every row, not only the ones that do not match")
    args = parser.parse_args()
    out = args.out or args.sheet.with_suffix(".results.xlsx")

    cases = all_runnable_cases(args.sheet)
    workbook = openpyxl.load_workbook(args.sheet)
    counts = {"match": 0, "wrong": 0, "gap": 0, "skipped": 0}
    for case in cases:
        if case.run == "N":
            counts["skipped"] += 1
            continue
        try:
            ok, actual = evaluate(case)
        except Exception as exc:  # a row the code cannot even evaluate: show it, do not stop
            ok, actual = False, f"ERROR {type(exc).__name__}: {exc}"
        known_gap = case.run == "GAP"
        counts["match" if ok else ("gap" if known_gap else "wrong")] += 1
        sheet = workbook[case.tab]
        headers = {str(c.value).lower().split("(")[0].strip(): c.column for c in sheet[1] if c.value}
        fill = GREEN if ok else (AMBER if known_gap else RED)
        sheet.cell(case.row, headers["actual"], actual).fill = fill
        sheet.cell(case.row, headers["match"], "OK" if ok else ("GAP" if known_gap else "WRONG")).fill = fill
        if args.all or (not ok and not known_gap):
            shown = case.data.get("agent_says") or case.data.get("spoken") or case.data.get("guest_says")
            expected = case.data.get("expect") or " / ".join(
                f"{k[7:]}={case.data[k]}" for k in ("expect_amounts", "expect_percents", "expect_claims") if case.data.get(k)
            )
            print(f"[{'OK   ' if ok else 'WRONG'}] {case.label:12} {shown!r}\n          expected: {expected}\n          actual:   {actual}")
    workbook.save(out)
    print(
        f"\n{len(RUNNABLE_TABS)} tabs run: {counts['match']} as expected, {counts['wrong']} WRONG, "
        f"{counts['gap']} known gaps still open, {counts['skipped']} skipped.\nResults written to {out}"
    )
    return 1 if counts["wrong"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
