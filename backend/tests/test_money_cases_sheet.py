"""Every row of tests/fixtures/money_test_cases.xlsx is a test. Add a row to the sheet and it is checked here.

Rows marked N are skipped; rows marked GAP are known gaps and may fail (xfail, non-strict)."""

import pytest

from tests.money_cases_runner import all_runnable_cases, evaluate

_CASES = [case for case in all_runnable_cases() if case.run != "N"]


def _param(case):
    marks = [pytest.mark.xfail(reason="known gap in the sheet", strict=False)] if case.run == "GAP" else []
    return pytest.param(case, id=case.label, marks=marks)


@pytest.mark.skipif(not _CASES, reason="tests/fixtures/money_test_cases.xlsx is missing or empty")
@pytest.mark.parametrize("case", [_param(c) for c in _CASES])
def test_sheet_row(case):
    ok, actual = evaluate(case)
    assert ok, f"{case.tab} row {case.row} ({case.id}): expected {case.data.get('expect') or case.data} -- actual: {actual}"
