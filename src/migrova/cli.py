"""
Migr-Ova CLI — Typer + Rich terminal interface.

Commands:
  Migr-Ova index       -- Index a codebase with SIE embeddings
  Migr-Ova migrate     -- Run the full migration agent
  Migr-Ova demo        -- Run a demo case (1-5)
  Migr-Ova benchmark   -- Run SIE ablation benchmark
  Migr-Ova audit       -- Show audit log entries
  Migr-Ova serve       -- Start the MCP server
  Migr-Ova seed        -- Seed the test database
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

app = typer.Typer(
    name="migrova",
    help="🔒 Autonomous zero-downtime PostgreSQL migration agent",
    no_args_is_help=True,
)
console = Console()


# ---------------------------------------------------------------------------
# index
# ---------------------------------------------------------------------------

@app.command()
def index(
    repo: str = typer.Option(
        None, "--repo", "-r",
        help="Path to repository to index (defaults to config TARGET_REPO_PATH)"
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Force re-indexing"),
):
    """Index a codebase with SIE dense+sparse embeddings into the vector store."""
    from .config import get_settings
    from .sie.client import SIEClient
    from .sie.indexer import RepoIndexer

    settings = get_settings()
    repo_path = repo or settings.target_repo_path

    console.print(f"[cyan]Indexing repository:[/] {repo_path}")

    async def _run():
        async with SIEClient.from_config() as sie:
            indexer = RepoIndexer(sie)
            count = await indexer.index_repo(repo_path, force_reindex=force)
            console.print(f"[bold green]✓ Indexed {count:,} chunks[/]")
            console.print(f"  SIE calls: {sie.usage.total_calls}")
            console.print(f"  Avg embed latency: {sie.usage.avg_latency_ms:.0f}ms")

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# migrate
# ---------------------------------------------------------------------------

@app.command()
def migrate(
    request: str = typer.Option(
        ..., "--request", "-q",
        help="Natural language schema change request",
    ),
    table: str = typer.Option(
        ..., "--table", "-t",
        help="Target table name",
    ),
    columns: Optional[str] = typer.Option(
        None, "--columns", "-c",
        help="Comma-separated list of target columns",
    ),
    no_sie: bool = typer.Option(False, "--no-sie", help="Ablation mode: disable SIE, use LLM only"),
    non_interactive: bool = typer.Option(False, "--non-interactive", "-y", help="Skip human approval (CI mode)"),
    auto_approve: bool = typer.Option(False, "--auto-approve", help="Auto-approve when all 5 gates pass"),
    naive_sql: Optional[str] = typer.Option(None, "--naive-sql", help="Unsafe SQL hint for planner context"),
):
    """Run the full Migr-Ova migration agent for a schema change."""
    from .config import get_settings
    from .models import SchemaChangeRequest
    from .agent.graph import Migr-OvaAgent

    col_list = [c.strip() for c in columns.split(",")] if columns else []

    change_request = SchemaChangeRequest(
        description=request,
        target_table=table,
        target_columns=col_list,
        naive_sql_hint=naive_sql,
    )

    agent = Migr-OvaAgent(
        no_sie=no_sie,
        non_interactive=non_interactive,
        auto_approve=auto_approve,
    )

    state = asyncio.run(agent.run(change_request))

    # Save verification report
    if state.verification_report:
        settings = get_settings()
        Path(settings.reports_dir).mkdir(parents=True, exist_ok=True)
        report_path = Path(settings.reports_dir) / f"verification_{agent.session_id}.json"
        report_path.write_text(state.verification_report.model_dump_json(indent=2))
        console.print(f"[dim]Report saved:[/] {report_path}")

    if state.phase.value == "COMPLETE":
        raise typer.Exit(0)
    elif state.phase.value == "ABSTAINED":
        raise typer.Exit(2)
    else:
        raise typer.Exit(1)


# ---------------------------------------------------------------------------
# demo
# ---------------------------------------------------------------------------

@app.command()
def demo(
    case: str = typer.Argument(
        "all",
        help="Demo case to run: 1, 2, 3, 4, 5, or 'all'",
    ),
    no_sie: bool = typer.Option(False, "--no-sie", help="Run without SIE (ablation mode)"),
):
    """Run one or all demo cases against the live database."""
    import subprocess, sys
    result = subprocess.run(
        [sys.executable, "scripts/run_demo.py", "--case", case]
        + (["--no-sie"] if no_sie else []),
        cwd=Path(__file__).parent.parent.parent,
    )
    raise typer.Exit(result.returncode)


# ---------------------------------------------------------------------------
# benchmark
# ---------------------------------------------------------------------------

@app.command()
def benchmark():
    """Run the SIE vs. baseline ablation benchmark."""
    import subprocess, sys
    result = subprocess.run(
        [sys.executable, "scripts/benchmark_sie_ablation.py"],
        cwd=Path(__file__).parent.parent.parent,
    )
    raise typer.Exit(result.returncode)


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------

@app.command()
def audit(
    tail: int = typer.Option(20, "--tail", "-n", help="Number of recent entries to show"),
    session: Optional[str] = typer.Option(None, "--session", "-s", help="Filter by session ID"),
    export: Optional[str] = typer.Option(None, "--export", "-o", help="Export to JSON file"),
):
    """Show audit log entries."""
    from .audit import get_audit_logger
    from .models import GuardVerdict

    logger = get_audit_logger()
    entries = logger.tail(tail) if not session else logger.session_entries(session)

    if export:
        Path(export).write_text(json.dumps([e.model_dump() for e in entries], indent=2, default=str))
        console.print(f"[green]Exported {len(entries)} entries to {export}[/]")
        return

    table = Table(title=f"Audit Log (last {len(entries)} entries)", show_header=True)
    table.add_column("Time", style="dim", min_width=20)
    table.add_column("Session", min_width=10)
    table.add_column("Tool", min_width=20)
    table.add_column("Guard", min_width=10)
    table.add_column("Status", min_width=10)
    table.add_column("Details", min_width=30)

    for entry in entries:
        guard_color = {
            GuardVerdict.BLOCKED: "red",
            GuardVerdict.WARN: "yellow",
            GuardVerdict.ALLOWED: "green",
            None: "dim",
        }.get(entry.guard_verdict, "white")

        status_color = "green" if entry.exit_status == "success" else "red"

        table.add_row(
            str(entry.timestamp)[:19],
            entry.session_id[:8],
            entry.tool_name,
            f"[{guard_color}]{entry.guard_verdict.value if entry.guard_verdict else '-'}[/]",
            f"[{status_color}]{entry.exit_status}[/]",
            (entry.guard_reason or entry.error_message or "")[:50],
        )

    console.print(table)


# ---------------------------------------------------------------------------
# serve (MCP)
# ---------------------------------------------------------------------------

@app.command()
def serve():
    """Start the Migr-Ova MCP server on stdio."""
    from .mcp_server import run_mcp_server
    console.print("[cyan]Starting Migr-Ova MCP server on stdio...[/]")
    asyncio.run(run_mcp_server())


# ---------------------------------------------------------------------------
# seed
# ---------------------------------------------------------------------------

@app.command()
def seed(
    orders: int = typer.Option(1_000_000, "--orders", help="Number of orders to seed"),
    users: int = typer.Option(100_000, "--users", help="Number of users to seed"),
):
    """Seed the test database with synthetic data (1M+ rows via COPY)."""
    from .config import get_settings
    from .db.seeder import DatabaseSeeder

    settings = get_settings()
    seeder = DatabaseSeeder(settings.database_url)

    console.print(f"[cyan]Seeding {orders:,} orders, {users:,} users...[/]")
    result = seeder.seed_all(orders=orders, users=users)
    console.print(f"[bold green]✓ Seeded: {result}[/]")

    # Verify
    actual = seeder.verify_row_count("migrova_orders")
    color = "green" if actual >= orders else "red"
    console.print(f"[{color}]Verified: {actual:,} rows in migrova_orders[/]")


if __name__ == "__main__":
    app()
