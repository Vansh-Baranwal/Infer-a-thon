#!/usr/bin/env python3
"""
SIE ablation: runs demo cases 1-3 end to end with SIE and with --no-sie, live.

--no-sie changes only what SIE does:
  retrieval   SIE hybrid search + rerank  ->  grep for the column/model names, dump whole files (~60k tokens)
  confidence  SIE decide gate             ->  none (always proceeds)
  plan/DDL    SIE extract + classify      ->  deterministic EXPLAIN parsing and regex lock classes only
  guard       AST + SIE guard/classify    ->  AST only
Everything else (Gemini planner, executor, load, lock monitor, gates, NetBox tests) is identical.

Metrics per run come from reports/run_<session>.json:
  retrieval precision/recall   retrieved files vs. the case's ground_truth_files (grep-defined)
  pass                         COMPLETE with all five gates green; first-attempt pass tracked separately
  LLM tokens                   litellm usage (prompt / completion) summed over all planner calls
  LLM cost                     litellm price table for the configured model
  latency                      wall clock, plus planning and verification phase seconds

    python scripts/benchmark_sie_ablation.py            # 1 run per case per mode
    python scripts/benchmark_sie_ablation.py --runs 2
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import litellm  # noqa: E402
import typer  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from rich.console import Console  # noqa: E402
from rich.table import Table  # noqa: E402

from migrova.agent.graph import MigrovaAgent  # noqa: E402
from migrova.compat import run as _run_async  # noqa: E402
from migrova.config import get_settings  # noqa: E402
from run_demo import load_cases, to_request  # noqa: E402

console = Console()
app = typer.Typer()


def llm_cost(model: str, tokens_in: int, tokens_out: int) -> float | None:
    try:
        a, b = litellm.cost_per_token(model=model, prompt_tokens=tokens_in, completion_tokens=tokens_out)
        return a + b
    except Exception:
        return None


async def one_run(case: dict, no_sie: bool) -> dict:
    agent = MigrovaAgent(no_sie=no_sie, non_interactive=True, auto_approve=True)
    state = await agent.run(to_request(case))
    report = json.loads((ROOT / state.report_path).read_text(encoding="utf-8"))
    model = report["llm"]["model"]
    return {
        "case": case["id"], "mode": "no-sie" if no_sie else "sie", "session": state.session_id,
        "status": state.phase.value, "passed": state.phase.value == "COMPLETE",
        "first_attempt_pass": bool(report["attempts"]) and report["attempts"][0]["passed"],
        "attempts": len(report["attempts"]),
        "precision": report["retrieval"]["precision"], "recall": report["retrieval"]["recall"],
        "files_retrieved": len(report["retrieval"]["retrieved_files"]),
        "llm_calls": report["llm"]["calls"], "llm_in": report["llm"]["input_tokens"],
        "llm_out": report["llm"]["output_tokens"],
        "llm_cost_usd": llm_cost(model, report["llm"]["input_tokens"], report["llm"]["output_tokens"]),
        "sie_calls": report["sie"]["calls"], "sie_credits": report["sie"].get("credits", 0),
        "seconds": report["elapsed_seconds"], "phase_seconds": report["phase_seconds"],
        "report": state.report_path, "error": report["error"],
    }


def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.mean(xs) if xs else None


def aggregate(rows: list[dict]) -> dict:
    return {
        "runs": len(rows),
        "pass_rate": mean([r["passed"] for r in rows]),
        "first_attempt_pass_rate": mean([r["first_attempt_pass"] for r in rows]),
        "mean_attempts": mean([r["attempts"] for r in rows]),
        "precision": mean([r["precision"] for r in rows]),
        "recall": mean([r["recall"] for r in rows]),
        "llm_in_tokens": mean([r["llm_in"] for r in rows]),
        "llm_out_tokens": mean([r["llm_out"] for r in rows]),
        "llm_cost_usd": mean([r["llm_cost_usd"] for r in rows]),
        "sie_calls": mean([r["sie_calls"] for r in rows]),
        "sie_credits": mean([r["sie_credits"] for r in rows]),
        "seconds": mean([r["seconds"] for r in rows]),
        "planning_seconds": mean([r["phase_seconds"].get("PLANNING") for r in rows]),
    }


def fmt(v, kind):
    if v is None:
        return "n/a"
    return {"pct": f"{v * 100:.0f}%", "f2": f"{v:.2f}", "int": f"{v:,.0f}", "usd": f"${v:.4f}",
            "s": f"{v:.1f} s", "f1": f"{v:.1f}"}[kind]


ROWS = [
    ("Pass rate (all 5 gates green)", "pass_rate", "pct"),
    ("First-attempt pass rate", "first_attempt_pass_rate", "pct"),
    ("Mean verification attempts", "mean_attempts", "f1"),
    ("Impact precision (files)", "precision", "f2"),
    ("Impact recall (files)", "recall", "f2"),
    ("LLM input tokens / run", "llm_in_tokens", "int"),
    ("LLM output tokens / run", "llm_out_tokens", "int"),
    ("LLM cost / run (list price)", "llm_cost_usd", "usd"),
    ("SIE calls / run", "sie_calls", "int"),
    ("SIE credits / run", "sie_credits", "f1"),
    ("End-to-end latency / run", "seconds", "s"),
    ("Planning phase / run", "planning_seconds", "s"),
]


def markdown(agg: dict, rows: list[dict], model: str) -> str:
    out = [f"| Metric | With SIE | --no-sie |", "|---|---|---|"]
    out += [f"| {label} | {fmt(agg['sie'][k], kind)} | {fmt(agg['no-sie'][k], kind)} |" for label, k, kind in ROWS]
    out += ["", "| Case | Mode | Status | Attempts | Precision | Recall | LLM in/out | Seconds |",
            "|---|---|---|---|---|---|---|---|"]
    out += [f"| {r['case']} | {r['mode']} | {r['status']} | {r['attempts']} | {fmt(r['precision'], 'f2')} | "
            f"{fmt(r['recall'], 'f2')} | {r['llm_in']:,}/{r['llm_out']:,} | {r['seconds']:.0f} |" for r in rows]
    out += ["", f"LLM: `{model}`; cost uses litellm's list price for that model."]
    return "\n".join(out)


@app.command()
def main(runs: int = typer.Option(1, "--runs", help="runs per case per mode"),
         cases: str = typer.Option("1,2,3", "--cases")):
    all_cases = load_cases()
    ids = [int(x) for x in cases.split(",")]
    rows = []
    for rep in range(runs):
        for i in ids:
            for no_sie in (False, True):
                console.rule(f"run {rep + 1}/{runs} · case {i} · {'--no-sie' if no_sie else 'SIE'}")
                rows.append(_run_async(one_run(all_cases[i], no_sie)))
                r = rows[-1]
                console.print(f"  {r['status']} attempts={r['attempts']} P={r['precision']} R={r['recall']} "
                              f"LLM in/out={r['llm_in']:,}/{r['llm_out']:,} {r['seconds']:.0f}s")
    agg = {m: aggregate([r for r in rows if r["mode"] == m]) for m in ("sie", "no-sie")}

    t = Table(title=f"SIE ablation, cases {cases}, {runs} run(s) each (live)")
    t.add_column("Metric")
    t.add_column("With SIE", justify="right")
    t.add_column("--no-sie", justify="right")
    for label, k, kind in ROWS:
        t.add_row(label, fmt(agg["sie"][k], kind), fmt(agg["no-sie"][k], kind))
    console.print(t)

    ts = int(time.time())
    out_dir = ROOT / get_settings().reports_dir
    model = get_settings().litellm_model
    (out_dir / f"ablation_{ts}.json").write_text(json.dumps({"aggregate": agg, "runs": rows, "model": model},
                                                            indent=2, default=str), encoding="utf-8")
    (out_dir / f"ablation_{ts}.md").write_text(markdown(agg, rows, model), encoding="utf-8")
    console.print(f"[dim]saved reports/ablation_{ts}.json and .md[/]")


if __name__ == "__main__":
    app()
