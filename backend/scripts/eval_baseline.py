"""Measure the voice agent against its eval scenarios and report quality, speed and cost on one screen.

    # from backend/, with the eval environment (requirements-eval.txt) and a local database named *eval*:
    python scripts/eval_baseline.py --label baseline --repeats 3
    python scripts/eval_baseline.py --label after-prompt-trim --repeats 3 --compare ../eval-runs/baseline/results.json

Every scenario runs `--repeats` times, each against a fresh eval bot process (the same entrypoint the pipecat suite
uses, scripts/run_eval_bot.py). For each run it records:

  quality  did every assertion pass (the judge model grades the `eval:` ones)
  speed    the model's time to first byte, and how long each guest turn took to produce a reply
  cost     prompt, cached and completion tokens, model calls, and the rupees they cost at Groq's invoice rates

It writes results.json and report.html next to each other and prints the same numbers. With --compare it also
prints each change against an earlier results.json and a PASS or FAIL for the gate, so a cost-cutting change that
hurts quality or speed is visible before it ships (see eval/report.py for the gate thresholds).

The agent model, the guards and the prompt are the real ones. Speech-to-text and text-to-speech are stood in for
(app/voice/eval_mode.py), so this does not measure speech latency or speech cost: those come from live calls.
"""

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from eval import report  # noqa: E402
from eval.checks import render  # noqa: E402
from eval.pricing import llm_cost_inr  # noqa: E402

DEFAULT_SCENARIOS = sorted((BACKEND_DIR / "eval" / "scenarios").glob("*/*.yaml"))
BOT_START_TIMEOUT_S = 90
BOT_EXIT_TIMEOUT_S = 20

# Lines in a bot's log that mean the model provider or the network failed, so the run says nothing about the agent.
INFRA_ERROR_MARKERS = ("dependency_failure service=groq", "llm_total_failure", "llm_failover_filler_spoken")
MAX_INFRA_RETRIES = 3

_DEBUG_LINE = re.compile(r"^\s*(?P<t>[\d.]+)\s+\[\s*(?P<tag>[^\]]*)\]\s+(?P<msg>.*)$")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_port(port: int, process: subprocess.Popen, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def turn_reply_seconds(debug_log: list[str]) -> list[float]:
    """Seconds from the harness sending each guest turn to the first piece of the model's reply, read from the
    harness's own timestamped trace. A turn that never got a reply is left out."""
    seconds: list[float] = []
    sent_at: float | None = None
    for line in debug_log:
        match = _DEBUG_LINE.match(line)
        if not match:
            continue
        at, message = float(match["t"]), match["msg"]
        if message.startswith("send:") and "image" not in message[:12]:
            sent_at = at
        elif message.startswith("event: llm_response") and sent_at is not None:
            seconds.append(round(at - sent_at, 3))
            sent_at = None
    return seconds


def summarize_metrics(summary: dict) -> dict:
    """Flatten the pipeline's per-call metrics summary (app/voice/call_metrics.py) into the numbers the report uses."""
    prompt = cached = completion = completions = 0
    cost = 0.0
    for entry in summary.get("llm", []):
        p, c, o = entry.get("prompt_tokens", 0), entry.get("cached_tokens", 0), entry.get("completion_tokens", 0)
        prompt, cached, completion = prompt + p, cached + c, completion + o
        completions += entry.get("completions", 0)
        cost += llm_cost_inr(entry.get("model"), p, c, o)
    return {
        "completions": completions,
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "completion_tokens": completion,
        "cost_inr": round(cost, 4),
        "llm_ttfb_s": summary.get("ttfb_s", {}).get("llm", []),
        "tool_calls": summary.get("tool_calls", {}),
        "tool_errors": summary.get("tool_errors", {}),
        "errors": summary.get("errors", 0),
    }


async def run_once(scenario_path: Path, repeat: int, env: dict, log_dir: Path) -> dict:
    from pipecat.evals.harness import EvalSession
    from pipecat.evals.scenario import EvalScenario

    with tempfile.TemporaryDirectory() as rendered_dir:
        rendered = Path(rendered_dir) / scenario_path.name
        rendered.write_text(render(scenario_path.read_text()))
        scenario = EvalScenario.load(rendered)
    port = _free_port()
    with tempfile.TemporaryDirectory() as scratch:
        metrics_file = Path(scratch) / "metrics.json"
        log_path = log_dir / f"{scenario.name}-{repeat}.log"
        log_handle = log_path.open("w")
        bot = subprocess.Popen(
            [sys.executable, str(BACKEND_DIR / "scripts" / "run_eval_bot.py"), "-t", "eval", "--port", str(port)],
            cwd=BACKEND_DIR,
            env={**env, "EVAL_METRICS_FILE": str(metrics_file)},
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
        record = {"scenario": scenario.name, "repeat": repeat, "turns": len(scenario.turns), "bot_log": str(log_path)}
        try:
            if not await asyncio.to_thread(_wait_for_port, port, bot, BOT_START_TIMEOUT_S):
                return {**record, "passed": False, "failures": [f"bot did not start; see {log_path}"], "setup_error": True}
            session = EvalSession.from_scenario(scenario, f"ws://127.0.0.1:{port}", stop_bot=True)
            result = await session.run()
            (log_dir / f"{scenario.name}-{repeat}.harness.log").write_text("\n".join(result.debug_log))
            record.update(
                passed=bool(result.passed) and result.skipped is None,
                skipped=result.skipped,
                failures=[str(f) for f in result.failures],
                duration_ms=result.duration_ms,
                turn_reply_s=turn_reply_seconds(result.debug_log),
            )
        except Exception as exc:  # a harness error is a failed run, not a crashed baseline
            record.update(passed=False, failures=[f"{type(exc).__name__}: {exc}"], setup_error=True)
        finally:
            log_handle.close()
            try:
                await asyncio.to_thread(bot.wait, BOT_EXIT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                bot.terminate()
                bot.wait(10)
        if metrics_file.exists():
            record["metrics"] = summarize_metrics(json.loads(metrics_file.read_text()))
        # A network or provider failure is not the agent's fault: flag it so the caller runs it again.
        log_text = log_path.read_text(errors="replace") if log_path.exists() else ""
        record["infra_error"] = any(marker in log_text for marker in INFRA_ERROR_MARKERS)
        return record


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--label", default="run", help="a name for this run, shown in the report (e.g. baseline)")
    parser.add_argument("--repeats", type=int, default=5, help="times to run each scenario (the judge and the model vary)")
    parser.add_argument("--scenario", action="append", help="a scenario YAML to run (repeatable); default: all of them")
    parser.add_argument("--out", help="output directory; default ../eval-runs/<label>")
    parser.add_argument("--compare", help="an earlier results.json to compare against and gate on")
    args = parser.parse_args()

    scenarios = [Path(s).resolve() for s in args.scenario] if args.scenario else DEFAULT_SCENARIOS
    out_dir = Path(args.out) if args.out else BACKEND_DIR.parent / "eval-runs" / args.label
    out_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env.setdefault("DATABASE_URL", "postgresql+asyncpg://mira:mira@localhost:5432/mira_eval")
    env.setdefault("ENVIRONMENT", "development")
    env.setdefault("TWILIO_ENABLED", "false")
    # Measure the production primary model only, and give it time to answer: a cold 24K-token prompt can take
    # longer than the live 3 s first-chunk deadline, and a failover to another model would measure that model
    # instead (seen 2026-11-30). The live deadline is a separate question: see the report's notes.
    env.setdefault("GROQ_MODELS", '["openai/gpt-oss-120b"]')
    env.setdefault("LLM_FIRST_CHUNK_TIMEOUT_SECONDS", "30")

    log_dir = out_dir / "bot-logs"
    log_dir.mkdir(exist_ok=True)
    runs = []
    total = len(scenarios) * args.repeats
    for scenario_path in scenarios:
        for repeat in range(1, args.repeats + 1):
            record = await run_once(scenario_path, repeat, env, log_dir)
            for attempt in range(1, MAX_INFRA_RETRIES + 1):
                if not record.get("infra_error"):
                    break
                print(f"      provider or network error; running again ({attempt}/{MAX_INFRA_RETRIES})", flush=True)
                record = await run_once(scenario_path, repeat, env, log_dir)
                record["retries"] = attempt
            runs.append(record)
            m = record.get("metrics", {})
            print(
                f"[{len(runs)}/{total}] {record['scenario']} #{repeat}: "
                f"{'PASS' if record['passed'] else 'FAIL'}  "
                f"{m.get('completions', '?')} model calls, {m.get('prompt_tokens', '?')} in tokens, "
                f"Rs {m.get('cost_inr', '?')}",
                flush=True,
            )
            for failure in record.get("failures", [])[:2]:
                print(f"      - {failure[:200]}", flush=True)

    results = {
        "label": args.label,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "repeats": args.repeats,
        "runs": runs,
    }
    (out_dir / "results.json").write_text(json.dumps(results, indent=2))
    baseline = json.loads(Path(args.compare).read_text()) if args.compare else None
    summary = report.summarize(results)
    comparison = report.compare(summary, report.summarize(baseline)) if baseline else None
    (out_dir / "report.html").write_text(report.render_html(summary, comparison, baseline["label"] if baseline else None))
    print(report.render_text(summary, comparison))
    print(f"\nreport: {out_dir / 'report.html'}")
    return 1 if comparison and comparison["verdict"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
