"""
End-to-end ZeroLock agent orchestrator.

Implements a deterministic typed state machine (or LangGraph if available)
that runs the full pipeline:

INGEST → IMPACT_DISCOVERY → PLANNING → GUARDRAIL →
SANDBOX_VERIFY → HUMAN_APPROVAL → COMPLETE

Each node mutates AgentState and returns the next phase.
"""

from __future__ import annotations

import time
import uuid
from typing import Callable

from rich.console import Console
from rich.panel import Panel

from ..audit import get_audit_logger
from ..config import get_settings
from ..db.inspector import SchemaInspector
from ..db.verifier import MigrationVerifier
from ..models import AgentPhase, SchemaChangeRequest, VerificationReport
from ..sie.analyzers import PlanAnalyzer
from ..sie.client import SIEClient
from ..sie.guard import DualLayerGuard
from ..sie.impact import ImpactAnalyzer
from ..sie.indexer import RepoIndexer
from .approval import HumanApprovalGate
from .patcher import CodePatcher
from .planner import MigrationPlanner
from .state import AgentState

console = Console()


def _build_migration_sql(state: AgentState) -> str:
    """Flatten all verified plan statements into a single SQL script."""
    if not state.migration_plan:
        return ""
    sql_parts = []
    for stmt in state.migration_plan.statements:
        if stmt.is_safe:
            sql_parts.append(f"-- {stmt.description}")
            sql_parts.append(stmt.sql)
            sql_parts.append("")
    return "\n".join(sql_parts)


class ZeroLockAgent:
    """
    Main ZeroLock agent.

    Wire up all components and run the full pipeline.
    Can be run as a standalone state machine or integrated with LangGraph.
    """

    def __init__(
        self,
        session_id: str | None = None,
        no_sie: bool = False,
        non_interactive: bool = False,
        auto_approve: bool = False,
    ) -> None:
        self.session_id = session_id or str(uuid.uuid4())[:8]
        self.no_sie = no_sie
        self.non_interactive = non_interactive
        self.auto_approve = auto_approve
        settings = get_settings()

        # --- Initialize components ---
        self.sie_client = SIEClient.from_config(session_id=self.session_id)
        self.guard = DualLayerGuard(self.sie_client, session_id=self.session_id, no_sie=no_sie)
        self.analyzer = PlanAnalyzer(self.sie_client)
        self.indexer = RepoIndexer(self.sie_client)
        self.impact_analyzer = ImpactAnalyzer(self.sie_client, self.indexer)
        self.planner = MigrationPlanner(self.guard, self.analyzer, no_sie=no_sie, session_id=self.session_id)
        self.verifier = MigrationVerifier(
            database_url=settings.database_url,
            plan_analyzer=self.analyzer,
            repo_path=settings.target_repo_path,
            session_id=self.session_id,
        )
        self.patcher = CodePatcher(self.guard, session_id=self.session_id)
        self.approval_gate = HumanApprovalGate(
            session_id=self.session_id,
            non_interactive=non_interactive,
            auto_approve_on_all_gates_pass=auto_approve,
        )
        self.inspector = SchemaInspector(settings.database_url)
        self.audit = get_audit_logger()

    async def run(self, request: SchemaChangeRequest) -> AgentState:
        """Execute the full ZeroLock pipeline for a schema change request."""
        state = AgentState(request=request, session_id=self.session_id, no_sie=self.no_sie)
        t0 = time.perf_counter()

        console.print(
            Panel(
                f"[bold cyan]ZeroLock Agent Started[/]\n\n"
                f"Session: {self.session_id}\n"
                f"Request: {request.description}\n"
                f"Table: {request.target_table}\n"
                f"Mode: {'--no-sie (ablation)' if self.no_sie else 'Full SIE'}",
                title="🔒 ZeroLock",
                border_style="cyan",
            )
        )

        # Run the state machine
        phase_handlers = {
            AgentPhase.INGEST: self._phase_ingest,
            AgentPhase.IMPACT_DISCOVERY: self._phase_impact_discovery,
            AgentPhase.PLANNING: self._phase_planning,
            AgentPhase.GUARDRAIL: self._phase_guardrail,
            AgentPhase.SANDBOX_VERIFY: self._phase_sandbox_verify,
            AgentPhase.HUMAN_APPROVAL: self._phase_human_approval,
        }

        while not state.is_terminal and state.phase not in (AgentPhase.COMPLETE, AgentPhase.ABSTAINED, AgentPhase.FAILED):
            handler = phase_handlers.get(state.phase)
            if not handler:
                state.error = f"Unknown phase: {state.phase}"
                state.phase = AgentPhase.FAILED
                state.is_terminal = True
                break

            console.print(f"\n[dim]→ Phase: {state.phase.value}[/]")
            try:
                state = await handler(state)
            except Exception as exc:
                state.error = f"Phase {state.phase.value} error: {exc}"
                state.phase = AgentPhase.FAILED
                state.is_terminal = True
                console.print(f"[bold red]✗ Phase failed: {exc}[/]")
                break

        state.elapsed_seconds = time.perf_counter() - t0
        state.total_sie_calls = self.sie_client.usage.total_calls
        state.total_llm_tokens = self.planner.llm_tokens_used

        self._print_final_summary(state)
        return state

    # -------------------------------------------------------------------------
    # Phase handlers
    # -------------------------------------------------------------------------

    async def _phase_ingest(self, state: AgentState) -> AgentState:
        """Ingest the request and inspect the live schema."""
        self.audit.log(
            session_id=self.session_id,
            tool_name="ingest",
            arguments={"table": state.request.target_table},
        )

        try:
            table_info = await _run_sync(
                self.inspector.get_table_info,
                state.request.target_table,
            )
            schema_summary = (
                f"Table: {table_info.table_name}, "
                f"Rows: {table_info.row_count:,}, "
                f"Columns: {[c.name for c in table_info.columns]}, "
                f"Indexes: {[i.name for i in table_info.indexes]}"
            )
            console.print(f"[green]Schema inspected:[/] {schema_summary}")
        except Exception as exc:
            console.print(f"[yellow]Schema inspection skipped: {exc}[/]")

        state.phase = AgentPhase.IMPACT_DISCOVERY
        return state

    async def _phase_impact_discovery(self, state: AgentState) -> AgentState:
        """Discover all codebase impact sites using SIE hybrid retrieval."""
        # In --no-sie mode, skip indexer and use grep-based fallback
        if self.no_sie:
            impact = await self._no_sie_impact_fallback(state.request)
        else:
            impact = await self.impact_analyzer.analyze(
                request_description=state.request.description,
                target_table=state.request.target_table,
                target_columns=state.request.target_columns,
            )

        state.impact_analysis = impact

        if impact.should_abstain:
            console.print(
                f"[bold yellow]⚠ Abstaining:[/] {impact.abstain_reason}"
            )
            state.phase = AgentPhase.ABSTAINED
            state.is_terminal = True
            self.audit.log(
                session_id=self.session_id,
                tool_name="sie_decide_abstain",
                arguments={"reason": impact.abstain_reason},
                exit_status="abstained",
            )
            return state

        console.print(
            f"[green]Impact discovery:[/] {len(impact.impact_sites)} sites found "
            f"across {impact.total_files_scanned} chunks "
            f"(SIE confidence: {impact.sie_confidence:.2f})"
        )
        state.phase = AgentPhase.PLANNING
        return state

    async def _phase_planning(self, state: AgentState) -> AgentState:
        """Generate Expand-and-Contract plan using frontier LLM."""
        settings = get_settings()
        plan = await self.planner.plan(
            request=state.request,
            impact=state.impact_analysis,
            max_retries=settings.agent_max_guard_retries,
        )
        state.migration_plan = plan
        console.print(
            f"[green]Plan generated:[/] {len(plan.statements)} statements, "
            f"{len(plan.code_patches)} code patches, "
            f"{plan.llm_input_tokens} LLM tokens"
        )
        state.phase = AgentPhase.GUARDRAIL
        return state

    async def _phase_guardrail(self, state: AgentState) -> AgentState:
        """Check all plan statements are safe (dual-layer guard)."""
        if not state.migration_plan:
            state.phase = AgentPhase.FAILED
            state.error = "No migration plan to guard"
            return state

        blocked = [
            s for s in state.migration_plan.statements
            if not s.is_safe
        ]

        if blocked:
            state.guard_retries += 1
            settings = get_settings()
            if state.guard_retries > settings.agent_max_guard_retries:
                state.phase = AgentPhase.FAILED
                state.error = (
                    f"Guardrail blocked plan after {state.guard_retries} retries. "
                    f"Last reason: {blocked[0].guard_reason}"
                )
                console.print(f"[bold red]✗ Guardrail BLOCKED (all retries exhausted)[/]")
                self.audit.log(
                    session_id=self.session_id,
                    tool_name="validate_ddl_safety",
                    guard_verdict=blocked[0].guard_verdict,
                    guard_reason=blocked[0].guard_reason,
                    exit_status="blocked",
                )
                return state
            # Retry planning
            console.print(f"[yellow]Guardrail blocked {len(blocked)} statements. Replanning...[/]")
            state.phase = AgentPhase.PLANNING
            return state

        console.print(f"[green]✓ All {len(state.migration_plan.statements)} statements passed guardrail[/]")
        state.phase = AgentPhase.SANDBOX_VERIFY
        return state

    async def _phase_sandbox_verify(self, state: AgentState) -> AgentState:
        """Execute migration under load and verify all 5 gates."""
        if not state.migration_plan:
            state.phase = AgentPhase.FAILED
            state.error = "No migration plan to verify"
            return state

        settings = get_settings()
        migration_sql = _build_migration_sql(state)

        if not migration_sql.strip():
            state.phase = AgentPhase.FAILED
            state.error = "Migration SQL is empty after guardrail filtering"
            return state

        try:
            report = await self.verifier.verify_all(
                plan=state.migration_plan,
                migration_sql=migration_sql,
            )
        except Exception as exc:
            report = None
            state.heal_failure_reason = str(exc)

        if report:
            state.verification_report = report
            if report.overall_passed:
                console.print("[bold green]✓ All 5 verification gates passed[/]")
                state.phase = AgentPhase.HUMAN_APPROVAL
            else:
                state.heal_iterations += 1
                if state.heal_iterations > settings.agent_max_heal_iterations:
                    state.phase = AgentPhase.FAILED
                    state.error = "Verification failed after max self-heal iterations"
                    console.print("[bold red]✗ Verification failed (max iterations)[/]")
                else:
                    failed_gates = [g.gate_name for g in report.all_gates if not g.passed]
                    console.print(
                        f"[yellow]Verification failed (iteration {state.heal_iterations}): "
                        f"{failed_gates} — self-healing...[/]"
                    )
                    state.phase = AgentPhase.PLANNING  # Re-plan with failure context
        else:
            state.phase = AgentPhase.FAILED
            state.error = f"Verifier error: {state.heal_failure_reason}"

        return state

    async def _phase_human_approval(self, state: AgentState) -> AgentState:
        """Present report and wait for human approval."""
        if not state.verification_report:
            state.phase = AgentPhase.FAILED
            state.error = "No verification report for human approval"
            return state

        decision, reason = await self.approval_gate.request_approval(
            report=state.verification_report,
            plan_description=state.request.description,
        )

        if decision == "approved":
            state.human_approved = True
            # Apply code patches and commit
            if state.migration_plan and state.migration_plan.code_patches:
                branch_name = f"zerolock/{self.session_id}/{state.request.target_table}"
                try:
                    self.patcher.create_branch(branch_name)
                    await self.patcher.apply_patches(state.migration_plan.code_patches)
                    commit_sha = self.patcher.commit_changes(
                        f"zerolock: {state.request.description[:72]}"
                    )
                    state.git_branch = branch_name
                    console.print(f"[green]Branch created:[/] {branch_name} ({commit_sha})")
                except Exception as exc:
                    console.print(f"[yellow]Git operations failed: {exc}[/]")
            state.phase = AgentPhase.COMPLETE
        else:
            state.human_approved = False
            state.human_rejection_reason = reason
            state.phase = AgentPhase.FAILED
            state.error = f"Human rejected: {reason}"
            console.print(f"[yellow]Human rejected: {reason}[/]")

        state.is_terminal = True
        return state

    async def _no_sie_impact_fallback(self, request: SchemaChangeRequest):
        """Baseline (no-SIE) mode: use grep-based file search."""
        from ..models import ImpactAnalysis, ImpactSite
        import subprocess
        settings = get_settings()
        import os

        repo_path = settings.target_repo_path
        try:
            result = subprocess.run(
                ["grep", "-r", "-l", "--include=*.py", request.target_table, repo_path],
                capture_output=True, text=True, timeout=30
            )
            files = [f for f in result.stdout.strip().split("\n") if f]
        except Exception:
            files = []

        impact_sites = []
        for f in files[:20]:
            try:
                content = open(f).read()
                impact_sites.append(ImpactSite(
                    file_path=os.path.relpath(f, repo_path),
                    line_start=1, line_end=50,
                    snippet=content[:500],
                    impact_type="OTHER",
                    relevance_score=0.5,
                ))
            except Exception:
                pass

        return ImpactAnalysis(
            target_table=request.target_table,
            target_columns=request.target_columns,
            impact_sites=impact_sites,
            total_files_scanned=len(files),
            sie_confidence=None,
            should_abstain=False,
        )

    def _print_final_summary(self, state: AgentState) -> None:
        """Print a final summary of the agent run."""
        phase_color = {
            AgentPhase.COMPLETE: "green",
            AgentPhase.ABSTAINED: "yellow",
            AgentPhase.FAILED: "red",
        }.get(state.phase, "white")

        console.print()
        console.print(
            Panel(
                f"[bold {phase_color}]Status: {state.phase.value}[/]\n\n"
                f"Duration: {state.elapsed_seconds:.1f}s\n"
                f"SIE API calls: {state.total_sie_calls}\n"
                f"LLM tokens: {state.total_llm_tokens}\n"
                f"Git branch: {state.git_branch or 'none'}"
                + (f"\n\n[red]Error: {state.error}[/]" if state.error else "")
                + (f"\n\n[yellow]Abstain reason: {state.impact_analysis.abstain_reason}[/]"
                   if state.phase == AgentPhase.ABSTAINED and state.impact_analysis else ""),
                title="🔒 ZeroLock Run Complete",
                border_style=phase_color,
            )
        )


async def _run_sync(fn, *args, **kwargs):
    """Run a synchronous function in the event loop's default executor."""
    import asyncio
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))
