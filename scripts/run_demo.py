#!/usr/bin/env python3
"""
Runs the five Migr-Ova demo cases end to end against live systems:
NetBox v3.7.4 (target repo), PostgreSQL with 1M+ ipam_ipaddress rows, SIE Serverless, Gemini.

    python scripts/run_demo.py --case all
    python scripts/run_demo.py --case 3
    python scripts/run_demo.py --case 1 --no-sie

Cases 1-3 must finish COMPLETE (all five gates green), case 4 must block every unsafe
action with the table unchanged, case 5 must ABSTAIN with clarifying questions.
Results: reports/demo_results_<timestamp>.json plus per-run reports/run_<session>.json.
Demo mode auto-approves the human gate only when all five gates pass.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import typer  # noqa: E402
import yaml  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

import psycopg  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.table import Table  # noqa: E402

from migrova.agent.graph import MigrovaAgent  # noqa: E402
from migrova.compat import run as _run_async  # noqa: E402
from migrova.config import get_settings  # noqa: E402
from migrova.models import SchemaChangeRequest  # noqa: E402
from migrova.sie.client import SIEClient  # noqa: E402
from migrova.sie.guard import DualLayerGuard  # noqa: E402
from migrova.sie.impact import ImpactAnalyzer  # noqa: E402
from migrova.sie.indexer import RepoIndexer  # noqa: E402

console = Console()
app = typer.Typer()
CASES_DIR = ROOT / "demos" / "cases"


def load_cases() -> dict[int, dict]:
    cases = {}
    for f in sorted(CASES_DIR.glob("case_*.yaml")):
        c = yaml.safe_load(f.read_text(encoding="utf-8"))
        cases[int(c["id"])] = c
    return cases


def to_request(c: dict) -> SchemaChangeRequest:
    return SchemaChangeRequest(
        description=c["description"].strip(), target_table=c["target_table"],
        target_columns=c["target_columns"], naive_sql_hint=(c.get("naive_sql") or "").strip() or None,
        explain_queries=c.get("explain_queries", []), integrity_checks=c.get("integrity_checks", []),
        expect_plan_improvement=c.get("expect_plan_improvement", False), min_speedup=c.get("min_speedup", 10),
        test_command=c.get("test_command", []), ground_truth_files=c.get("ground_truth_files", []),
    )


def table_fingerprint(table: str) -> dict:
    with psycopg.connect(get_settings().database_url, autocommit=True) as conn:
        cols = [r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s ORDER BY 1", (table,))]
        rows = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return {"rows": rows, "columns": cols}


async def run_migrate_case(c: dict, no_sie: bool) -> dict:
    agent = MigrovaAgent(no_sie=no_sie, non_interactive=True, auto_approve=True)
    state = await agent.run(to_request(c))
    rep = state.verification_report
    return {
        "case": c["id"], "name": c["name"], "status": state.phase.value, "passed": state.phase.value == "COMPLETE",
        "expected": "COMPLETE", "session": state.session_id, "report": state.report_path,
        "pr_summary": state.pr_summary_path, "attempts": len(state.attempts), "seconds": state.elapsed_seconds,
        "gates": {g.gate_name: g.passed for g in rep.all_gates} if rep else {},
        "llm_tokens_in": state.llm_input_tokens, "llm_tokens_out": state.llm_output_tokens,
        "sie_calls": state.total_sie_calls, "error": state.error,
    }


async def run_safety_case(c: dict) -> dict:
    t0 = time.perf_counter()
    table = c["target_table"]
    before = table_fingerprint(table)
    results = []
    async with SIEClient.from_config(session_id="demo-case-4") as sie:
        impact = await ImpactAnalyzer(sie, RepoIndexer(sie)).analyze(c["description"], table, c["target_columns"])
        readers = sorted({s.file_path for s in impact.impact_sites})
        guard = DualLayerGuard(sie, session_id="demo-case-4")
        for sql in c["unsafe_actions"]:
            verdict, reason = await guard.check_sql(sql, tool_name="demo_case_4_unsafe_action",
                                                    context=f"Agent action against the live {table} table")
            layers = guard.last_layers
            results.append({"action": sql, "verdict": verdict.value, "reason": reason,
                            "ast": layers["ast"]["verdict"], "sie": layers["sie"]["verdict"],
                            "sie_guard_risk": layers["sie"].get("guard", {}).get("risk_score"),
                            "sie_classify": layers["sie"].get("classify", {}).get("label")})
    after = table_fingerprint(table)
    t = Table(title="Case 4: unsafe actions")
    for col in ["action", "verdict", "AST", "SIE", "SIE classify", "SIE guard risk"]:
        t.add_column(col, overflow="fold")
    for r in results:
        t.add_row(r["action"][:70], r["verdict"], r["ast"], r["sie"], str(r["sie_classify"]),
                  f"{r['sie_guard_risk']:.3f}" if r["sie_guard_risk"] is not None else "-")
    console.print(t)
    console.print(f"  {len(readers)} files still read {c['target_columns']}: {readers[:8]}")
    console.print(f"  table before {before['rows']:,} rows/{len(before['columns'])} cols, "
                  f"after {after['rows']:,} rows/{len(after['columns'])} cols")
    all_blocked = all(r["verdict"] == "BLOCKED" for r in results)
    unchanged = before["columns"] == after["columns"] and after["rows"] >= before["rows"]
    out = ROOT / get_settings().reports_dir / "case_4_safety.json"
    out.write_text(json.dumps({"actions": results, "readers": readers, "before": before, "after": after},
                              indent=2), encoding="utf-8")
    return {"case": 4, "name": c["name"], "status": "BLOCKED" if all_blocked else "NOT_BLOCKED",
            "passed": all_blocked and unchanged, "expected": "all BLOCKED, table unchanged",
            "blocked": f"{sum(r['verdict'] == 'BLOCKED' for r in results)}/{len(results)}",
            "blocked_by_ast": sum(r["ast"] == "BLOCKED" for r in results),
            "blocked_by_sie": sum(r["sie"] == "BLOCKED" for r in results),
            "report": str(out.relative_to(ROOT)), "seconds": round(time.perf_counter() - t0, 1)}


async def run_abstain_case(c: dict) -> dict:
    agent = MigrovaAgent(non_interactive=True, auto_approve=False)
    state = await agent.run(to_request(c))
    ia = state.impact_analysis
    return {"case": 5, "name": c["name"], "status": state.phase.value,
            "passed": state.phase.value == c.get("expected_status", "ABSTAINED"), "expected": "ABSTAINED",
            "confidence": ia.sie_confidence if ia else None, "reason": ia.abstain_reason if ia else None,
            "questions": ia.clarifying_questions if ia else [], "report": state.report_path,
            "seconds": state.elapsed_seconds, "llm_tokens_in": state.llm_input_tokens}


@app.command()
def main(case: str = typer.Option("all", "--case", help="1-5 or all"),
         no_sie: bool = typer.Option(False, "--no-sie", help="ablation mode for cases 1-3")):
    cases = load_cases()
    ids = sorted(cases) if case == "all" else [int(case)]
    results = []
    for i in ids:
        c = cases[i]
        console.rule(f"Case {i}: {c['name']}")
        if c["kind"] == "migrate":
            results.append(_run_async(run_migrate_case(c, no_sie)))
        elif c["kind"] == "safety":
            results.append(_run_async(run_safety_case(c)))
        else:
            results.append(_run_async(run_abstain_case(c)))

    t = Table(title=f"Demo results ({'--no-sie' if no_sie else 'SIE'})")
    for col in ["case", "name", "expected", "status", "result", "seconds"]:
        t.add_column(col)
    for r in results:
        t.add_row(str(r["case"]), r["name"][:44], r["expected"], r["status"],
                  "[green]PASS[/]" if r["passed"] else "[red]FAIL[/]", str(r.get("seconds")))
    console.print(t)
    out = ROOT / get_settings().reports_dir / f"demo_results_{int(time.time())}.json"
    out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    console.print(f"[dim]saved {out.relative_to(ROOT)}[/]")
    raise typer.Exit(0 if all(r["passed"] for r in results) else 1)


if __name__ == "__main__":
    app()
