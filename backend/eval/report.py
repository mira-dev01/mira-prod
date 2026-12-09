"""Turn the runs scripts/eval_baseline.py measured into numbers, a comparison and a one-page report.

`summarize` reduces the raw runs to per-scenario and overall figures. `compare` lines two summaries up and decides
the gate. `render_text` and `render_html` show them. Nothing here talks to a model or a database.

The gate (`GATE`) is what a cost-cutting change must not break, measured against a saved baseline:
  quality   no scenario may lose more than QUALITY_DROP_POINTS percentage points of its pass rate, and the
            overall pass rate may not fall by more than OVERALL_DROP_POINTS
  speed     the median time to a reply may not get more than SPEED_REGRESSION_PCT slower (and by at least
            SPEED_MIN_SECONDS, so noise on a very fast reply does not fail a run)
  cost      never fails: a cost increase of more than COST_WARN_PCT is a WARN, because a bigger prompt can be
            the right trade for quality
"""

import html
import statistics

QUALITY_DROP_POINTS = 20.0
OVERALL_DROP_POINTS = 10.0
SPEED_REGRESSION_PCT = 10.0
SPEED_MIN_SECONDS = 0.15
COST_WARN_PCT = 5.0


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * pct / 100.0
    low, high = int(index), min(int(index) + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def _figures(runs: list[dict]) -> dict:
    """The measured figures for any group of runs (one scenario, or all of them)."""
    measured = [r for r in runs if r.get("metrics")]
    turns = sum(r.get("turns", 0) for r in measured)
    completions = sum(r["metrics"]["completions"] for r in measured)
    prompt = sum(r["metrics"]["prompt_tokens"] for r in measured)
    cached = sum(r["metrics"]["cached_tokens"] for r in measured)
    output = sum(r["metrics"]["completion_tokens"] for r in measured)
    cost = sum(r["metrics"]["cost_inr"] for r in measured)
    ttfb = [v for r in measured for v in r["metrics"]["llm_ttfb_s"]]
    reply = [v for r in runs for v in r.get("turn_reply_s", [])]
    return {
        "model_calls_per_turn": _round(completions / turns) if turns else None,
        "input_tokens_per_call": round(prompt / completions) if completions else None,
        "output_tokens_per_call": round(output / completions) if completions else None,
        "cache_hit_pct": _round(100.0 * cached / prompt, 1) if prompt else None,
        "cost_inr_per_turn": _round(cost / turns, 3) if turns else None,
        "cost_inr_per_run": _round(cost / len(measured), 3) if measured else None,
        "llm_ttfb_p50_s": _round(_percentile(ttfb, 50), 3),
        "llm_ttfb_p90_s": _round(_percentile(ttfb, 90), 3),
        "reply_p50_s": _round(_percentile(reply, 50), 2),
        "reply_p90_s": _round(_percentile(reply, 90), 2),
        "tool_calls_per_turn": _round(sum(sum(r["metrics"]["tool_calls"].values()) for r in measured) / turns) if turns else None,
    }


def summarize(results: dict) -> dict:
    runs = results["runs"]
    by_scenario: dict[str, list[dict]] = {}
    for run in runs:
        by_scenario.setdefault(run["scenario"], []).append(run)

    scenarios = []
    for name, group in by_scenario.items():
        passed = sum(1 for r in group if r["passed"])
        failures = [f for r in group if not r["passed"] for f in r.get("failures", [])]
        scenarios.append(
            {
                "name": name,
                "runs": len(group),
                "passed": passed,
                "pass_rate": round(100.0 * passed / len(group), 1),
                "flaky": 0 < passed < len(group),
                "setup_errors": sum(1 for r in group if r.get("setup_error")),
                "first_failure": failures[0] if failures else None,
                **_figures(group),
            }
        )
    total_passed = sum(1 for r in runs if r["passed"])
    return {
        "label": results.get("label", ""),
        "created_at": results.get("created_at", ""),
        "repeats": results.get("repeats"),
        "total_runs": len(runs),
        "pass_rate": round(100.0 * total_passed / len(runs), 1) if runs else 0.0,
        "scenarios_always_passing": sum(1 for s in scenarios if s["passed"] == s["runs"]),
        "scenario_count": len(scenarios),
        "setup_errors": sum(1 for r in runs if r.get("setup_error")),
        "overall": _figures(runs),
        "scenarios": scenarios,
    }


# (key, label, unit, lower is better, digits)
HEADLINE = [
    ("pass_rate", "Quality: runs passing", "%", False),
    ("reply_p50_s", "Reply time, median", "s", True),
    ("reply_p90_s", "Reply time, slowest 10%", "s", True),
    ("llm_ttfb_p50_s", "Model first byte, median", "s", True),
    ("cost_inr_per_turn", "Cost per guest turn", "Rs", True),
    ("input_tokens_per_call", "Input tokens per model call", "", True),
    ("cache_hit_pct", "Input served from cache", "%", False),
    ("model_calls_per_turn", "Model calls per guest turn", "", True),
]


def _headline_value(summary: dict, key: str):
    return summary[key] if key == "pass_rate" else summary["overall"].get(key)


def _pct_change(now, before) -> float | None:
    if now is None or before in (None, 0):
        return None
    return round(100.0 * (now - before) / before, 1)


def compare(current: dict, baseline: dict) -> dict:
    """Each headline figure against the baseline, and the gate's verdict with its reasons."""
    rows = []
    for key, label, unit, lower_better in HEADLINE:
        now, before = _headline_value(current, key), _headline_value(baseline, key)
        change = _pct_change(now, before)
        rows.append({"key": key, "label": label, "unit": unit, "now": now, "before": before, "change_pct": change, "lower_better": lower_better})

    fail, warn = [], []
    drop = baseline["pass_rate"] - current["pass_rate"]
    if drop > OVERALL_DROP_POINTS:
        fail.append(f"Overall pass rate fell {drop:.0f} points ({baseline['pass_rate']:.0f}% to {current['pass_rate']:.0f}%).")
    before_by_name = {s["name"]: s for s in baseline["scenarios"]}
    for scenario in current["scenarios"]:
        old = before_by_name.get(scenario["name"])
        if old and old["pass_rate"] - scenario["pass_rate"] > QUALITY_DROP_POINTS:
            fail.append(
                f"{scenario['name']}: pass rate fell from {old['pass_rate']:.0f}% to {scenario['pass_rate']:.0f}%."
            )
    now, before = current["overall"]["reply_p50_s"], baseline["overall"]["reply_p50_s"]
    if now is not None and before:
        if (now - before) / before * 100.0 > SPEED_REGRESSION_PCT and now - before >= SPEED_MIN_SECONDS:
            fail.append(f"Median reply time went from {before:.2f}s to {now:.2f}s.")
    cost_change = _pct_change(current["overall"]["cost_inr_per_turn"], baseline["overall"]["cost_inr_per_turn"])
    if cost_change is not None and cost_change > COST_WARN_PCT:
        warn.append(f"Cost per guest turn rose {cost_change:.0f}%.")
    if current["setup_errors"]:
        warn.append(f"{current['setup_errors']} run(s) could not start or crashed; their results count as failures.")
    verdict = "FAIL" if fail else "WARN" if warn else "PASS"
    return {"verdict": verdict, "failures": fail, "warnings": warn, "rows": rows}


def _fmt(value, unit: str = "") -> str:
    if value is None:
        return "n/a"
    text = f"{value:,.2f}" if isinstance(value, float) and abs(value) < 100 else f"{value:,.0f}"
    return f"Rs {text}" if unit == "Rs" else f"{text}{unit}"


def render_text(summary: dict, comparison: dict | None) -> str:
    lines = [f"\n== {summary['label']}: {summary['total_runs']} runs, {summary['scenario_count']} scenarios ==", ""]
    before = {r["key"]: r for r in comparison["rows"]} if comparison else {}
    for key, label, unit, _ in HEADLINE:
        value = _fmt(_headline_value(summary, key), unit)
        extra = ""
        if key in before and before[key]["change_pct"] is not None:
            extra = f"   (was {_fmt(before[key]['before'], unit)}, {before[key]['change_pct']:+.1f}%)"
        lines.append(f"  {label:<32} {value:>10}{extra}")
    lines += ["", "  scenario                                      pass   calls/turn   in tok/call   cache   Rs/turn   reply p50"]
    for s in summary["scenarios"]:
        lines.append(
            f"  {s['name'][:44]:<44} {s['passed']}/{s['runs']:<4} {_fmt(s['model_calls_per_turn']):>10} "
            f"{_fmt(s['input_tokens_per_call']):>13} {_fmt(s['cache_hit_pct'], '%'):>7} "
            f"{_fmt(s['cost_inr_per_turn']):>9} {_fmt(s['reply_p50_s'], 's'):>10}" + ("  FLAKY" if s["flaky"] else "")
        )
    if comparison:
        lines += ["", f"  GATE: {comparison['verdict']}"]
        lines += [f"    fail: {m}" for m in comparison["failures"]] + [f"    warn: {m}" for m in comparison["warnings"]]
    return "\n".join(lines)


_CSS = """
:root{--bg:#f6f1e7;--panel:#fffdf8;--ink:#2b2622;--muted:#7a7066;--line:#e6dcc8;--accent:#7a2f1c;
--good:#2f6b3f;--bad:#a63a2a;--warn:#9a6a14;--goodbg:#e4efe3;--badbg:#f6e0db;--warnbg:#f5ead0}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#1b1815;--panel:#25211d;--ink:#efe8dd;--muted:#a39a8e;
--line:#3a342e;--accent:#e09a82;--good:#7fc08f;--bad:#ee8b7c;--warn:#e0b45c;--goodbg:#1f3325;--badbg:#3b2420;--warnbg:#38301a}}
:root[data-theme=dark]{--bg:#1b1815;--panel:#25211d;--ink:#efe8dd;--muted:#a39a8e;--line:#3a342e;--accent:#e09a82;
--good:#7fc08f;--bad:#ee8b7c;--warn:#e0b45c;--goodbg:#1f3325;--badbg:#3b2420;--warnbg:#38301a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,"Segoe UI",system-ui,sans-serif;
padding-inline:20px;padding-block:28px}.wrap{max-width:1080px;margin:0 auto}
h1{font-size:22px;margin:0 0 4px;color:var(--accent)}.sub{color:var(--muted);margin:0 0 22px;font-size:14px}
.verdict{border-radius:8px;padding:12px 16px;margin-bottom:22px;font-weight:600}
.verdict ul{margin:6px 0 0;padding-left:18px;font-weight:400}
.v-PASS{background:var(--goodbg);color:var(--good)}.v-WARN{background:var(--warnbg);color:var(--warn)}.v-FAIL{background:var(--badbg);color:var(--bad)}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px;margin-bottom:26px}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 16px}
.tile .k{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.05em}
.tile .v{font-size:26px;font-weight:650;font-variant-numeric:tabular-nums;margin-top:2px}
.chip{display:inline-block;font-size:12px;padding:1px 8px;border-radius:99px;margin-top:4px;font-variant-numeric:tabular-nums}
.good{background:var(--goodbg);color:var(--good)}.bad{background:var(--badbg);color:var(--bad)}.flat{background:var(--line);color:var(--muted)}
.scroll{overflow-x:auto;background:var(--panel);border:1px solid var(--line);border-radius:8px}
table{border-collapse:collapse;width:100%;min-width:760px;font-variant-numeric:tabular-nums}
th,td{padding:10px 12px;text-align:right;border-bottom:1px solid var(--line);font-size:14px}
th{color:var(--muted);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.04em}
th:first-child,td:first-child{text-align:left}tr:last-child td{border-bottom:0}
.pass{color:var(--good);font-weight:600}.fail{color:var(--bad);font-weight:600}.mid{color:var(--warn);font-weight:600}
.reason{color:var(--muted);font-size:12px;text-align:left!important;max-width:380px;white-space:normal}
.note{color:var(--muted);font-size:13px;margin-top:22px}h2{font-size:15px;margin:0 0 10px}
@media (max-width:560px){.tile .v{font-size:22px}}
"""


def _chip(row: dict | None) -> str:
    if not row or row["change_pct"] is None:
        return ""
    change = row["change_pct"]
    if abs(change) < 0.5:
        return '<span class="chip flat">no change</span>'
    better = (change < 0) == row["lower_better"]
    return f'<span class="chip {"good" if better else "bad"}">{change:+.1f}% vs {_fmt(row["before"], row["unit"])}</span>'


def render_html(summary: dict, comparison: dict | None, baseline_label: str | None) -> str:
    e = html.escape
    rows = {r["key"]: r for r in comparison["rows"]} if comparison else {}
    banner = ""
    if comparison:
        items = "".join(f"<li>{e(m)}</li>" for m in comparison["failures"] + comparison["warnings"])
        title = {"PASS": "Safe to ship: quality and speed held.", "WARN": "Quality and speed held, with warnings.", "FAIL": "Do not ship: the gate failed."}[comparison["verdict"]]
        banner = f'<div class="verdict v-{comparison["verdict"]}">{e(title)}<ul>{items}</ul></div>'
    tiles = "".join(
        f'<div class="tile"><div class="k">{e(label)}</div><div class="v">{e(_fmt(_headline_value(summary, key), unit))}</div>{_chip(rows.get(key))}</div>'
        for key, label, unit, _ in HEADLINE
    )
    body = []
    for s in summary["scenarios"]:
        cls = "pass" if s["passed"] == s["runs"] else "fail" if s["passed"] == 0 else "mid"
        reason = e((s["first_failure"] or "")[:220])
        body.append(
            f"<tr><td>{e(s['name'])}{' <span class="chip flat">flaky</span>' if s['flaky'] else ''}</td>"
            f"<td class={cls}>{s['passed']}/{s['runs']}</td><td>{_fmt(s['model_calls_per_turn'])}</td>"
            f"<td>{_fmt(s['input_tokens_per_call'])}</td><td>{_fmt(s['cache_hit_pct'], '%')}</td>"
            f"<td>{_fmt(s['cost_inr_per_turn'], 'Rs')}</td><td>{_fmt(s['reply_p50_s'], 's')}</td>"
            f"<td class=reason>{reason}</td></tr>"
        )
    compared = f" Compared with <b>{e(baseline_label)}</b>." if baseline_label else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mira eval report</title><style>{_CSS}</style></head><body><div class="wrap">
<h1>Mira voice agent evals: {e(summary['label'])}</h1>
<p class="sub">{summary['total_runs']} runs over {summary['scenario_count']} scenarios ({summary['repeats']} each), {e(summary['created_at'])}.{compared}</p>
{banner}<div class="tiles">{tiles}</div>
<h2>By scenario</h2><div class="scroll"><table><thead><tr><th>Scenario</th><th>Passed</th><th>Model calls per turn</th><th>Input tokens per call</th>
<th>Cache</th><th>Cost per turn</th><th>Reply, median</th><th>First failure</th></tr></thead><tbody>{''.join(body)}</tbody></table></div>
<p class="note">Cost uses Groq's invoice rates, with cached input at half price. Reply time is the wait from a guest's message to the first
word of the answer, in text mode: speech recognition and synthesis are stood in for, so their time and cost are not in these numbers.
A scenario marked flaky passed on some runs and failed on others.</p></div></body></html>"""
