"""Run the capability scenarios in eval/suite.yaml and check both halves of each: the judge rubric in the scenario
file, and the tool, database and WhatsApp checks listed for it.

    # from backend/, with requirements-eval.txt installed and a database whose name contains "eval" or "test":
    python eval/run_suite.py --tier smoke               # one scenario per capability
    python eval/run_suite.py --tier full                # everything
    python eval/run_suite.py --tier full --repeats 5    # pass rate: 4 in 5, every time for critical scenarios

Exits 1 when a scenario that is not marked known_failing misses its threshold."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

# Set before app.config is imported, and inherited by every bot process. Blank credentials override backend/.env,
# so an eval can never message a real person.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://mira:mira@localhost:5432/mira_eval")
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("GROQ_MODELS", '["openai/gpt-oss-120b"]')
os.environ.setdefault("LLM_FIRST_CHUNK_TIMEOUT_SECONDS", "30")
os.environ["TWILIO_ENABLED"] = "false"
for _name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "RESEND_API_KEY", "EXOTEL_SID", "EXOTEL_API_KEY",
              "EXOTEL_API_TOKEN", "SEARCHAPI_API_KEY", "BRIGHT_DATA_API_KEY"):
    os.environ[_name] = ""

import yaml  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app.database import AsyncSessionLocal  # noqa: E402
from app.models.call_session import CallSession  # noqa: E402
from app.models.guest_profile import GuestProfile  # noqa: E402
from app.models.lead import Lead  # noqa: E402
from app.models.notification import Notification  # noqa: E402
from app.models.ticket import Ticket  # noqa: E402
from app.services.call_service import BROWSER_TEST_CALLER_NUMBER  # noqa: E402
from app.voice.eval_mode import assert_safe_eval_database  # noqa: E402
from eval import checks  # noqa: E402
from eval.seed import ensure_eval_host  # noqa: E402
from scripts.eval_baseline import MAX_INFRA_RETRIES, run_once  # noqa: E402

EVAL_DIR = BACKEND_DIR / "eval"


def load_suite(tier: str) -> list[dict]:
    entries = yaml.safe_load((EVAL_DIR / "suite.yaml").read_text())["scenarios"]
    return [e for e in entries if tier == "full" or e.get("smoke")]


async def prepare(host, entry: dict) -> None:
    """A clean host for every run, plus the scenario's own starting data."""
    async with AsyncSessionLocal() as db:
        # Notifications can be tied to the host only through a property, lead or call.
        sessions = select(CallSession.id).where(CallSession.user_id == host.id)
        await db.execute(delete(Notification).where(Notification.call_session_id.in_(sessions)))
        await db.execute(delete(Ticket).where(Ticket.user_id == host.id))
        await db.execute(delete(Lead).where(Lead.user_id == host.id))
        await db.execute(delete(CallSession).where(CallSession.user_id == host.id))
        await db.execute(delete(GuestProfile).where(GuestProfile.host_id == host.id))
        user = await db.get(type(host), host.id)
        setup = entry.get("setup", {})
        user.max_discount_percent_override = setup.get("max_discount_percent")
        sales = setup.get("sales_phone")
        user.notification_preferences = {"sales_phone": sales} if sales else {}
        if name := setup.get("returning_guest"):
            db.add(GuestProfile(phone=BROWSER_TEST_CALLER_NUMBER, host_id=host.id, name=name, call_count=2, total_stays=2))
        if temperature := setup.get("lead_temperature"):  # an open inquiry, which the call picks up again
            guest = GuestProfile(phone=BROWSER_TEST_CALLER_NUMBER, host_id=host.id, call_count=1)
            db.add(guest)
            await db.flush()
            db.add(Lead(user_id=host.id, guest_profile_id=guest.id, lead_temperature=temperature))
        if setup.get("open_inquiry"):
            guest = GuestProfile(phone=BROWSER_TEST_CALLER_NUMBER, host_id=host.id, call_count=1)
            db.add(guest)
            await db.flush()
            start = date.today() + timedelta(days=40)
            db.add(Lead(user_id=host.id, guest_profile_id=guest.id, check_in=start, check_out=start + timedelta(days=2),
                        num_guests=4, preferred_location="Assagao"))
        await db.commit()


async def gather(host, messages_file: Path, record: dict) -> dict:
    async with AsyncSessionLocal() as db:
        tickets = (await db.scalars(select(Ticket).where(Ticket.user_id == host.id))).all()
        leads = (await db.scalars(select(Lead).where(Lead.user_id == host.id))).all()
    log = Path(record["bot_log"]).read_text(errors="replace")
    harness = Path(record["bot_log"]).with_suffix(".harness.log")
    replies = [line for line in harness.read_text().splitlines() if "event: llm_response" in line] if harness.exists() else []
    messages = [json.loads(line) for line in messages_file.read_text().splitlines()] if messages_file.exists() else []
    return {
        "calls": checks.tool_calls(log),
        "tickets": [{"kind": t.kind, "urgency": t.urgency} for t in tickets],
        "leads": [{"temperature": lead.lead_temperature} for lead in leads],
        "messages": messages,
        "replies": [line.split("llm_response", 1)[1] for line in replies],
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tier", choices=("smoke", "full"), required=True)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--scenario", action="append", help="run only this scenario name (repeatable)")
    parser.add_argument("--out", default=str(BACKEND_DIR.parent / "eval-runs" / "suite"))
    args = parser.parse_args()

    assert_safe_eval_database(os.environ["DATABASE_URL"])
    host = await ensure_eval_host()
    out_dir = Path(args.out)
    log_dir = out_dir / "bot-logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    rows, runs = [], []
    for entry in load_suite(args.tier):
        if args.scenario and entry["name"] not in args.scenario:
            continue
        passed, reasons, errored = 0, [], False
        for repeat in range(1, args.repeats + 1):
            with tempfile.TemporaryDirectory() as scratch:
                for attempt in range(MAX_INFRA_RETRIES + 1):
                    await prepare(host, entry)
                    messages_file = Path(scratch) / f"messages-{attempt}.jsonl"
                    env = {**os.environ, "EVAL_MESSAGES_FILE": str(messages_file)}
                    record = await run_once(EVAL_DIR / "scenarios" / entry["file"], repeat, env, log_dir)
                    if not record.get("infra_error"):
                        break
                run = await gather(host, messages_file, record)
            failures = list(record.get("failures", []))
            failures += [why for check in entry.get("checks", []) if (why := checks.evaluate(check, run))]
            ok = record["passed"] and not failures
            if record.get("infra_error"):  # still failing after the retries: says nothing about the agent
                errored, failures = True, ["the model provider failed; see " + record["bot_log"]]
            passed += ok
            reasons += failures[:2]
            runs.append({**record, "passed": ok, "failures": failures, "tool_calls": [n for n, _ in run["calls"]]})
        ok = checks.passes(passed, args.repeats, entry.get("critical", False))
        known = entry.get("known_failing", False)
        status = "ERROR" if errored else "PASS" if ok else ("KNOWN" if known else "FAIL")
        rows.append((status, entry["capability"], entry["name"], f"{passed}/{args.repeats}", known))
        print(f"{status:5s} {entry['name']} {passed}/{args.repeats}", flush=True)
        for reason in reasons[:3]:
            print(f"      - {reason[:240]}", flush=True)

    cost = sum(r.get("metrics", {}).get("cost_inr", 0) for r in runs)
    blocked = [r for r in rows if r[0] in ("FAIL", "ERROR")]
    (out_dir / "results.json").write_text(json.dumps({"tier": args.tier, "repeats": args.repeats, "runs": runs}, indent=2))
    table = ["| Result | Capability | Scenario | Passed |", "|---|---|---|---|"]
    table += [f"| {s} | {c} | {n} | {p} |" for s, c, n, p, _ in rows]
    total = f"{sum(r[0] == 'PASS' for r in rows)} of {len(rows)} passed, {len(blocked)} blocking; agent model Rs {cost:.2f}"
    print(total)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join([f"## Voice agent scenarios ({args.tier}, x{args.repeats})", total, "", *table, ""]))
    return 1 if blocked or not rows else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
