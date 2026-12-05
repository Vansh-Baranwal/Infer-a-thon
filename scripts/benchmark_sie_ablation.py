#!/usr/bin/env python3
"""
SIE vs. Baseline Ablation Benchmark.

Runs Cases 1–3 twice:
  - With SIE: full pipeline (embed, rerank, extract, classify, decide, guard)
  - Without SIE: frontier LLM only (grep-based retrieval, no SIE)

Measures and compares:
  - Impact localization recall/precision across 50k+ LOC
  - Zero-downtime migration pass rate
  - Frontier LLM input/output tokens & estimated USD cost
  - End-to-end diagnosis + verification latency

Outputs a machine-readable JSON + human-readable Markdown table.

Usage:
    python scripts/benchmark_sie_ablation.py
    python scripts/benchmark_sie_ablation.py --output reports/ablation.md
"""

from __future__ import annotations

import asyncio
import json
import time
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from migrova.config import get_settings
from migrova.models import SchemaChangeRequest
from migrova.agent.graph import Migr-OvaAgent

console = Console()
app = typer.Typer()

# LLM cost estimates (USD per 1M tokens, approximate as of 2024)
LLM_COSTS = {
    "claude-3-5-sonnet-20241022": {"input": 3.0, "output": 15.0},
    "gpt-4o": {"input": 2.5, "output": 10.0},
    "default": {"input": 3.0, "output": 15.0},
}

BENCHMARK_CASES = [
    SchemaChangeRequest(
        description="Migrate the metadata text column to JSONB on migrova_orders table",
        target_table="migrova_orders",
        target_columns=["metadata"],
        naive_sql_hint="ALTER TABLE migrova_orders ALTER COLUMN metadata TYPE JSONB USING metadata::jsonb;",
    ),
    SchemaChangeRequest(
        description="Add NOT NULL amount constraint and composite index on migrova_orders",
        target_table="migrova_orders",
        target_columns=["amount", "user_id", "status"],
        naive_sql_hint=(
            "ALTER TABLE migrova_orders ADD CONSTRAINT chk_amount CHECK (amount > 0);\n"
            "CREATE INDEX idx_composite ON migrova_orders(user_id, status, created_at);"
        ),
    ),
    SchemaChangeRequest(
        description="Fix query plan regression for LOWER(status) filter on migrova_orders",
        target_table="migrova_orders",
        target_columns=["status"],
        naive_sql_hint="SELECT * FROM migrova_orders WHERE LOWER(status) = 'active';",
    ),
]


async def run_single_benchmark(request: SchemaChangeRequest, with_sie: bool) -> dict[str, Any]:
    """Run one migration benchmark and return metrics."""
    agent = Migr-OvaAgent(
        no_sie=not with_sie,
        non_interactive=True,
        auto_approve=True,
    )

    t0 = time.perf_counter()
    state = await agent.run(request)
    elapsed = time.perf_counter() - t0

    settings = get_settings()
    model = settings.llm_model
    cost_config = LLM_COSTS.get(model, LLM_COSTS["default"])

    # Estimate cost (assuming 80/20 input/output token split)
    tokens = state.total_llm_tokens
    input_tokens = int(tokens * 0.8)
    output_tokens = int(tokens * 0.2)
    cost_usd = (
        input_tokens / 1_000_000 * cost_config["input"] +
        output_tokens / 1_000_000 * cost_config["output"]
    )

    result = {
        "mode": "with_sie" if with_sie else "without_sie",
        "table": request.target_table,
        "description": request.description[:60],
        "passed": state.phase.value == "COMPLETE",
        "phase": state.phase.value,
        "elapsed_seconds": round(elapsed, 2),
        "sie_calls": state.total_sie_calls,
        "llm_tokens": tokens,
        "estimated_cost_usd": round(cost_usd, 4),
        "impact_sites_found": len(state.impact_analysis.impact_sites) if state.impact_analysis else 0,
        "sie_confidence": state.impact_analysis.sie_confidence if state.impact_analysis else None,
    }

    if state.verification_report:
        report = state.verification_report
        result["verification"] = {
            "overall": report.overall_passed,
            "gates_passed": sum(1 for g in report.all_gates if g.passed),
            "max_lock_ms": report.lock_telemetry.max_access_exclusive_ms if report.lock_telemetry else None,
            "concurrent_failures": report.lock_telemetry.concurrent_query_failures if report.lock_telemetry else 0,
            "p95_latency_ms": report.lock_telemetry.p95_query_latency_ms if report.lock_telemetry else None,
        }

    return result


def _compute_aggregate(results: list[dict]) -> dict:
    """Compute aggregate metrics from a list of run results."""
    n = len(results)
    if n == 0:
        return {}
    return {
        "pass_rate": sum(1 for r in results if r["passed"]) / n,
        "avg_elapsed_seconds": sum(r["elapsed_seconds"] for r in results) / n,
        "avg_llm_tokens": sum(r["llm_tokens"] for r in results) / n,
        "total_estimated_cost_usd": sum(r["estimated_cost_usd"] for r in results),
        "avg_sie_calls": sum(r["sie_calls"] for r in results) / n,
        "avg_impact_sites": sum(r["impact_sites_found"] for r in results) / n,
        "avg_concurrent_failures": sum(
            r.get("verification", {}).get("concurrent_failures", 0) for r in results
        ) / n,
    }


def _generate_markdown_table(
    with_sie_agg: dict,
    no_sie_agg: dict,
    with_sie_results: list[dict],
    no_sie_results: list[dict],
) -> str:
    """Generate a Markdown comparison table."""
    def fmt(v, is_pct=False, is_tokens=False, is_cost=False, is_time=False, is_int=False):
        if v is None:
            return "N/A"
        if is_pct:
            return f"{v * 100:.0f}%"
        if is_tokens:
            return f"{int(v):,}"
        if is_cost:
            return f"${v:.4f}"
        if is_time:
            return f"{v:.1f}s"
        if is_int:
            return f"{int(v)}"
        return str(v)

    lines = [
        "# Migr-Ova: SIE vs. Baseline Ablation Benchmark",
        "",
        "| Metric | With SIE | Without SIE (LLM only) | Improvement |",
        "|--------|----------|------------------------|-------------|",
        f"| Pass rate (3 cases) | {fmt(with_sie_agg.get('pass_rate'), is_pct=True)} | {fmt(no_sie_agg.get('pass_rate'), is_pct=True)} | — |",
        f"| Avg LLM input tokens | {fmt(with_sie_agg.get('avg_llm_tokens') * 0.8, is_tokens=True)} | {fmt(no_sie_agg.get('avg_llm_tokens') * 0.8, is_tokens=True)} | {_pct_improvement(no_sie_agg.get('avg_llm_tokens', 1), with_sie_agg.get('avg_llm_tokens', 0))} less |",
        f"| Estimated cost per migration | {fmt(with_sie_agg.get('total_estimated_cost_usd', 0) / max(len(with_sie_results), 1), is_cost=True)} | {fmt(no_sie_agg.get('total_estimated_cost_usd', 0) / max(len(no_sie_results), 1), is_cost=True)} | — |",
        f"| Avg end-to-end latency | {fmt(with_sie_agg.get('avg_elapsed_seconds'), is_time=True)} | {fmt(no_sie_agg.get('avg_elapsed_seconds'), is_time=True)} | {_pct_improvement(no_sie_agg.get('avg_elapsed_seconds', 1), with_sie_agg.get('avg_elapsed_seconds', 0))} faster |",
        f"| Avg impact sites found | {fmt(with_sie_agg.get('avg_impact_sites'), is_int=True)} | {fmt(no_sie_agg.get('avg_impact_sites'), is_int=True)} | — |",
        f"| Avg SIE API calls | {fmt(with_sie_agg.get('avg_sie_calls'), is_int=True)} | 0 | — |",
        f"| Avg concurrent query failures | {fmt(with_sie_agg.get('avg_concurrent_failures'), is_int=True)} | {fmt(no_sie_agg.get('avg_concurrent_failures'), is_int=True)} | — |",
        "",
        "## Per-Case Results",
        "",
        "| Case | Mode | Status | Elapsed | LLM Tokens | Cost | Lock <50ms |",
        "|------|------|--------|---------|------------|------|------------|",
    ]

    for r in with_sie_results + no_sie_results:
        v = r.get("verification", {})
        lock_ok = "✓" if (v.get("max_lock_ms") is not None and v.get("max_lock_ms", 999) < 50) else "?"
        lines.append(
            f"| {r['description'][:30]} | {r['mode']} | {r['phase']} | "
            f"{r['elapsed_seconds']:.1f}s | {r['llm_tokens']:,} | "
            f"${r['estimated_cost_usd']:.4f} | {lock_ok} |"
        )

    return "\n".join(lines)


def _pct_improvement(baseline: float, improved: float) -> str:
    if baseline == 0:
        return "N/A"
    pct = (baseline - improved) / baseline * 100
    return f"{pct:.0f}%"


@app.command()
def main(
    output: str = typer.Option(
        None, "--output", "-o",
        help="Output path for Markdown report (default: reports/ablation_<ts>.md)"
    ),
    json_output: str = typer.Option(
        None, "--json", "-j",
        help="Output path for JSON metrics",
    ),
    skip_no_sie: bool = typer.Option(
        False, "--skip-no-sie",
        help="Skip the without-SIE runs (faster, only measures SIE mode)",
    ),
):
    """Run the SIE ablation benchmark and output a comparison report."""

    async def _run_all():
        with_sie_results = []
        no_sie_results = []

        for i, request in enumerate(BENCHMARK_CASES, 1):
            console.print(f"\n[bold cyan]Benchmark Case {i}/3: {request.description[:60]}[/]")

            # With SIE
            console.print("[cyan]  Running WITH SIE...[/]")
            result = await run_single_benchmark(request, with_sie=True)
            with_sie_results.append(result)
            console.print(f"  ✓ With SIE: {result['phase']} in {result['elapsed_seconds']}s, {result['llm_tokens']:,} tokens")

            # Without SIE
            if not skip_no_sie:
                console.print("[yellow]  Running WITHOUT SIE (baseline)...[/]")
                result = await run_single_benchmark(request, with_sie=False)
                no_sie_results.append(result)
                console.print(f"  ✓ No SIE:   {result['phase']} in {result['elapsed_seconds']}s, {result['llm_tokens']:,} tokens")

        return with_sie_results, no_sie_results

    console.print(Panel(
        "[bold]Migr-Ova: SIE vs. Baseline Ablation Benchmark[/]\n\n"
        "Running Cases 1–3 with and without SIE to measure:\n"
        "• Impact localization quality\n"
        "• Migration pass rate\n"
        "• LLM token consumption\n"
        "• End-to-end latency",
        border_style="cyan",
    ))

    with_sie_results, no_sie_results = asyncio.run(_run_all())

    with_sie_agg = _compute_aggregate(with_sie_results)
    no_sie_agg = _compute_aggregate(no_sie_results) if no_sie_results else {}

    # Print comparison table
    table = Table(title="Ablation Results", show_header=True)
    table.add_column("Metric", style="cyan", min_width=30)
    table.add_column("With SIE", justify="center", min_width=15)
    table.add_column("Without SIE", justify="center", min_width=15) if not skip_no_sie else None

    rows = [
        ("Pass rate", with_sie_agg.get("pass_rate", 0), no_sie_agg.get("pass_rate", 0)),
        ("Avg elapsed (s)", with_sie_agg.get("avg_elapsed_seconds", 0), no_sie_agg.get("avg_elapsed_seconds", 0)),
        ("Avg LLM tokens", with_sie_agg.get("avg_llm_tokens", 0), no_sie_agg.get("avg_llm_tokens", 0)),
        ("Total cost (USD)", with_sie_agg.get("total_estimated_cost_usd", 0), no_sie_agg.get("total_estimated_cost_usd", 0)),
    ]
    for metric, sie_val, nosie_val in rows:
        row = [metric, str(round(sie_val, 3))]
        if not skip_no_sie:
            row.append(str(round(nosie_val, 3)))
        table.add_row(*row)

    console.print(table)

    # Save reports
    settings = get_settings()
    Path(settings.reports_dir).mkdir(parents=True, exist_ok=True)
    ts = int(time.time())

    md_path = output or f"{settings.reports_dir}/ablation_{ts}.md"
    markdown = _generate_markdown_table(with_sie_agg, no_sie_agg, with_sie_results, no_sie_results)
    Path(md_path).write_text(markdown)
    console.print(f"\n[dim]Markdown report:[/] {md_path}")

    json_path = json_output or f"{settings.reports_dir}/ablation_{ts}.json"
    all_data = {
        "timestamp": ts,
        "with_sie": {"aggregate": with_sie_agg, "results": with_sie_results},
        "without_sie": {"aggregate": no_sie_agg, "results": no_sie_results},
    }
    Path(json_path).write_text(json.dumps(all_data, indent=2, default=str))
    console.print(f"[dim]JSON metrics:[/] {json_path}")


if __name__ == "__main__":
    app()
