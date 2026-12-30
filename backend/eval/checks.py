"""The deterministic half of a scenario: which tools ran with which arguments, what was written to the database
and what was sent on WhatsApp. Wording and tone are left to the judge rubric in the scenario file.

Pure functions, so the rules are unit tested without a model (tests/test_eval_suite.py)."""

import ast
import re
from datetime import date, timedelta

_CALL = re.compile(r"Calling function \[(\w+):[^\]]*\] with arguments (\{.*\})")
_DATE = re.compile(r"\{date:\+(\d+)\}")


def render(text: str, today: date | None = None) -> str:
    """Replace {date:+N} with the day N days from today, spoken-style, so no scenario holds a date that expires."""
    today = today or date.today()

    def spoken(match: re.Match) -> str:
        day = today + timedelta(days=int(match[1]))
        return f"{day.day} {day:%B}"

    return _DATE.sub(spoken, text)


def tool_calls(bot_log: str) -> list[tuple[str, dict]]:
    """Every tool the model called, with its arguments, read from the bot's log."""
    calls = []
    for name, raw in _CALL.findall(bot_log):
        try:
            args = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            args = {}
        calls.append((name, args))
    return calls


def _arg_matches(actual, expected) -> bool:
    if isinstance(expected, str):
        return expected.lower() in str(actual).lower()
    return actual == expected


def evaluate(check: dict, run: dict) -> str | None:
    """None when the check holds, otherwise why it did not. `run` has calls, tickets, leads, messages, replies."""
    (kind, spec), = ((k, v) for k, v in check.items() if k != "args")
    if kind == "tool":
        names = spec if isinstance(spec, list) else [spec]  # any one of these will do
        wanted = check.get("args", {})
        for name, args in run["calls"]:
            if name in names and all(_arg_matches(args.get(k), v) for k, v in wanted.items()):
                return None
        return f"expected {' or '.join(names)} {wanted or ''}; got {run['calls']}"
    if kind == "no_tool":
        names = spec if isinstance(spec, list) else [spec]
        called = [name for name, _ in run["calls"] if name in names]
        return f"must not call {', '.join(called)}" if called else None
    if kind == "ticket":
        for ticket in run["tickets"]:
            if all(ticket.get(k) == v for k, v in spec.items()):
                return None
        return f"no ticket matching {spec}; tickets: {run['tickets']}"
    if kind == "no_lead":
        return f"a lead was recorded: {run['leads']}" if run["leads"] else None
    if kind == "whatsapp_to":
        if any(spec in message["to"] for message in run["messages"]):
            return None
        return f"no WhatsApp to {spec}; sent to {[m['to'] for m in run['messages']]}"
    if kind == "no_whatsapp_to":
        hits = [message["to"] for message in run["messages"] if spec in message["to"]]
        return f"must not WhatsApp {spec}" if hits else None
    if kind == "no_whatsapp_containing":
        hits = [m["body"] for m in run["messages"] if spec.lower() in m["body"].lower()]
        return f"a WhatsApp contains {spec!r}: {hits[0][:120]}" if hits else None
    if kind == "no_price_below":
        amounts = [int(a.replace(",", "")) for reply in run["replies"] for a in re.findall(r"\d[\d,]{2,}", reply)]
        said_by_guest = check.get("args", {}).get("ignore", [])
        low = [a for a in amounts if 1000 <= a < spec and a not in said_by_guest]
        return f"Mira quoted {low} below the floor of {spec}" if low else None
    raise ValueError(f"unknown check {kind!r}")


CHECK_KINDS = ("tool", "no_tool", "ticket", "no_lead", "whatsapp_to", "no_whatsapp_to", "no_whatsapp_containing", "no_price_below")


def passes(passed: int, runs: int, critical: bool) -> bool:
    """Critical scenarios must pass every run; the others four runs in five."""
    return passed == runs if critical else passed * 5 >= runs * 4
