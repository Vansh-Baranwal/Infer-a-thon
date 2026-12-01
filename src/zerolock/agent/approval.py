"""
Human-in-the-loop approval gate.

Pauses agent execution and waits for explicit human confirmation
before merging to a shared branch, opening a PR, or touching a non-sandbox database.
"""

from __future__ import annotations

import sys
from typing import Literal

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from ..audit import get_audit_logger
from ..models import VerificationReport

console = Console()


class HumanApprovalGate:
    """
    Presents the verification report to a human and waits for explicit approval.

    Supports both interactive CLI and programmatic (non-interactive) modes.
    In non-interactive mode (e.g., CI), defaults to rejection for safety.
    """

    def __init__(
        self,
        session_id: str = "default",
        non_interactive: bool = False,
        auto_approve_on_all_gates_pass: bool = False,
    ) -> None:
        self.session_id = session_id
        self.non_interactive = non_interactive
        # Only auto-approve in demo mode when all 5 gates pass
        self.auto_approve_on_all_gates_pass = auto_approve_on_all_gates_pass

    async def request_approval(
        self,
        report: VerificationReport,
        plan_description: str = "",
        pr_summary: str = "",
    ) -> tuple[Literal["approved", "rejected"], str]:
        """
        Display the verification report and request human approval.

        Returns ("approved"|"rejected", reason_string).
        """
        self._print_report(report, plan_description)

        # Auto-approve path (demo mode with all gates passing)
        if self.auto_approve_on_all_gates_pass and report.overall_passed:
            console.print(
                "[bold green]✓ All 5 verification gates passed. "
                "Auto-approving (demo mode).[/]"
            )
            self._audit("approved", "Auto-approved: all gates passed (demo mode)", report)
            return "approved", "Auto-approved: all gates passed"

        # Non-interactive (CI/CD) path
        if self.non_interactive:
            console.print(
                "[yellow]Non-interactive mode: defaulting to REJECTED for safety.[/]"
            )
            self._audit("rejected", "Non-interactive mode: auto-rejected", report)
            return "rejected", "Non-interactive mode: auto-rejected for safety"

        # Interactive CLI path
        if not sys.stdin.isatty():
            console.print("[yellow]No TTY detected: defaulting to REJECTED[/]")
            self._audit("rejected", "No TTY: auto-rejected", report)
            return "rejected", "No TTY: auto-rejected"

        console.print()
        console.print(
            Panel(
                "[bold]Human Approval Required[/]\n\n"
                "Review the verification report above.\n"
                "Type [bold green]approve[/] to create the branch/PR, "
                "or [bold red]reject[/] with a reason.",
                title="🔐 ZeroLock HITL Gate",
                border_style="yellow",
            )
        )

        decision = Prompt.ask(
            "\nDecision",
            choices=["approve", "reject"],
            default="reject",
        )

        if decision == "approve":
            reason = Prompt.ask("Optional approval note", default="")
            self._audit("approved", reason or "Human approved", report)
            return "approved", reason or "Human approved"
        else:
            reason = Prompt.ask("Rejection reason (required)")
            if not reason:
                reason = "No reason provided"
            self._audit("rejected", reason, report)
            return "rejected", reason

    def _print_report(self, report: VerificationReport, description: str) -> None:
        """Display the verification report in a rich table."""
        overall_color = "green" if report.overall_passed else "red"
        overall_label = "✓ PASSED" if report.overall_passed else "✗ FAILED"

        console.print()
        console.print(
            Panel(
                f"[bold {overall_color}]{overall_label}[/]\n\n"
                f"Migration: {description or report.target_table}\n"
                f"Session: {report.session_id}\n"
                f"Duration: {report.duration_seconds:.1f}s",
                title="📊 Verification Report",
                border_style=overall_color,
            )
        )

        # Gates table
        table = Table(title="Verification Gates", show_header=True)
        table.add_column("Gate", style="cyan", min_width=40)
        table.add_column("Status", justify="center", min_width=10)
        table.add_column("Details", min_width=50)

        for gate in report.all_gates:
            status = "[bold green]✓ PASS[/]" if gate.passed else "[bold red]✗ FAIL[/]"
            table.add_row(gate.gate_name, status, gate.details[:80])

        console.print(table)

        # Lock telemetry summary
        if report.lock_telemetry:
            telem = report.lock_telemetry
            console.print(f"\n[dim]Lock Telemetry:[/]")
            console.print(f"  Max ACCESS EXCLUSIVE: [bold]{telem.max_access_exclusive_ms:.1f}ms[/]")
            console.print(f"  Blocked queries: {telem.blocked_queries}")
            console.print(f"  Concurrent failures: {telem.concurrent_query_failures}")
            console.print(f"  p95 latency: {telem.p95_query_latency_ms:.1f}ms")
            console.print(f"  p99 latency: {telem.p99_query_latency_ms:.1f}ms")

        # EXPLAIN diffs
        for diff in report.explain_diffs[:3]:
            color = "red" if diff.is_regression else "green"
            delta_sign = "+" if diff.execution_time_delta_ms > 0 else ""
            console.print(
                f"\n[dim]EXPLAIN diff (query {diff.query_sql[:20]}):[/] "
                f"[{color}]{delta_sign}{diff.execution_time_delta_ms:.1f}ms[/]"
                + (f" ⚠️ REGRESSION: {diff.regression_reason}" if diff.is_regression else " ✓ no regression")
            )

    def _audit(
        self,
        decision: Literal["approved", "rejected"],
        reason: str,
        report: VerificationReport,
    ) -> None:
        """Write approval decision to audit log."""
        get_audit_logger().log(
            session_id=self.session_id,
            tool_name="request_human_approval",
            arguments={"migration_id": report.migration_id},
            human_decision=decision,
            human_reason=reason,
            exit_status="success" if decision == "approved" else "failure",
        )
