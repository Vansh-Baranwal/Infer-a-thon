"""
Migr-Ova orchestrator: a typed state machine over live systems.

INGEST -> IMPACT_DISCOVERY -> PLANNING -> GUARDRAIL -> SANDBOX_VERIFY -> HUMAN_APPROVAL -> COMPLETE
                 |                            |               |
             ABSTAINED                     FAILED      self-heal back to PLANNING (max N)

--no-sie switches retrieval to grep-and-dump, skips SIE rerank/decide/extract/classify/guard,
and keeps every other step identical so the ablation compares like with like.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path

import psycopg
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from ..audit import get_audit_logger
from ..config import get_settings
from ..db import sandbox
from ..db.inspector import SchemaInspector
from ..db.verifier import MigrationVerifier
from ..models import AgentPhase, GuardVerdict, ImpactAnalysis, ImpactSite, MigrationPhase, SchemaChangeRequest
from ..sie.analyzers import PlanAnalyzer
from ..sie.client import SIEClient
from ..sie.guard import DualLayerGuard
from ..sie.impact import ImpactAnalyzer
from ..sie.indexer import RepoIndexer
from .approval import HumanApprovalGate
from .patcher import CodePatcher, RepoError
from .planner import MigrationPlanner
from .state import AgentState

console = Console()
ROOT = Path(__file__).resolve().parents[3]
SIE_CONTEXT_SITES = 12
BASELINE_CONTEXT_CHARS = 240_000     # ~60k tokens of grep-matched files for --no-sie


class MigrovaAgent:
    def __init__(self, session_id: str | None = None, no_sie: bool = False, non_interactive: bool = False,
                 auto_approve: bool = False) -> None:
        self.session_id = session_id or uuid.uuid4().hex[:8]
        self.no_sie = no_sie
        s = get_settings()
        self.settings = s
        self.sie = SIEClient.from_config(session_id=self.session_id)
        self.guard = DualLayerGuard(self.sie, session_id=self.session_id, no_sie=no_sie)
        self.analyzer = PlanAnalyzer(self.sie, no_sie=no_sie)
        self.indexer = RepoIndexer(self.sie)
        self.impact = ImpactAnalyzer(self.sie, self.indexer)
        self.planner = MigrationPlanner(self.guard, self.analyzer, no_sie=no_sie, session_id=self.session_id)
        self.verifier = MigrationVerifier(s.database_url, self.analyzer, session_id=self.session_id)
        self.patcher = CodePatcher(self.guard, session_id=self.session_id)
        self.approval = HumanApprovalGate(session_id=self.session_id, non_interactive=non_interactive,
                                          auto_approve_on_all_gates_pass=auto_approve)
        self.inspector = SchemaInspector(s.database_url)
        self.audit = get_audit_logger()

    # ------------------------------------------------------------------ run

    async def run(self, request: SchemaChangeRequest) -> AgentState:
        state = AgentState(request=request, session_id=self.session_id, no_sie=self.no_sie)
        t_start = time.perf_counter()
        console.print(Panel(f"[bold]{request.description.strip()[:300]}[/]\n\nsession {self.session_id} · "
                            f"table {request.target_table} · mode {'--no-sie' if self.no_sie else 'SIE'}",
                            title="Migr-Ova", border_style="cyan"))
        handlers = {
            AgentPhase.INGEST: self._ingest,
            AgentPhase.IMPACT_DISCOVERY: self._impact,
            AgentPhase.PLANNING: self._plan,
            AgentPhase.GUARDRAIL: self._guardrail,
            AgentPhase.SANDBOX_VERIFY: self._verify,
            AgentPhase.HUMAN_APPROVAL: self._approve,
        }
        try:
            while not state.is_terminal:
                phase = state.phase
                console.print(f"[dim]-> {phase.value}[/]")
                t0 = time.perf_counter()
                try:
                    state = await handlers[phase](state)
                except Exception as exc:
                    state.error = f"{phase.value}: {type(exc).__name__}: {exc}"
                    state.phase, state.is_terminal = AgentPhase.FAILED, True
                    self.audit.log(session_id=self.session_id, tool_name=phase.value.lower(),
                                   exit_status="failure", error_message=state.error)
                    self._cleanup()
                key = phase.value
                state.phase_seconds[key] = round(state.phase_seconds.get(key, 0) + time.perf_counter() - t0, 2)
        finally:
            state.elapsed_seconds = round(time.perf_counter() - t_start, 2)
            state.total_sie_calls = self.sie.usage.total_calls
            state.llm_input_tokens = self.planner.llm_input_tokens
            state.llm_output_tokens = self.planner.llm_output_tokens
            state.total_llm_tokens = self.planner.llm_tokens_used
            state.report_path = self._save_report(state)
            self._print_summary(state)
            await self.sie.close()
        return state

    def _cleanup(self) -> None:
        try:
            self.patcher.revert()
        except Exception:
            pass

    # ------------------------------------------------------------------ phases

    async def _ingest(self, state: AgentState) -> AgentState:
        req = state.request
        dropped = sandbox.reset_to_baseline(self.settings.database_url, req.target_table)
        self.audit.log(session_id=self.session_id, tool_name="sandbox_reset",
                       arguments={"dropped": dropped, "database": "sandbox"})
        info = self.inspector.get_table_info(req.target_table)
        with psycopg.connect(self.settings.database_url, autocommit=True) as conn:
            idx_defs = [r[0] for r in conn.execute(
                "SELECT indexdef FROM pg_indexes WHERE tablename = %s", (req.target_table,)).fetchall()]
        state.schema_info = "\n".join(
            [f"rows: {info.row_count:,}"]
            + [f"column {c.name} {c.data_type} {'NULL' if c.is_nullable else 'NOT NULL'}" for c in info.columns]
            + [f"index: {d}" for d in idx_defs]
            + [f"constraint {c.name} {c.constraint_type}: {c.definition}" for c in info.constraints]
        )
        findings = []
        for q in req.explain_queries:
            m = await self.verifier.run_explain_analyze(q)
            state.baseline_explain.append(m)
            ents = ", ".join(f"{e['label']}={e['text']}" for e in m.sie_entities[:6]) if m.sie_entities else "-"
            findings.append(f"- {q}\n  plan class {m.plan_class.value if m.plan_class else '?'}, "
                            f"{m.execution_time_ms:.2f} ms, seq scans {m.seq_scans or '-'}, "
                            f"index scans {m.index_scans or '-'}; SIE extract: {ents}")
        state.explain_findings = "\n".join(findings)
        self.audit.log(session_id=self.session_id, tool_name="inspect_schema",
                       arguments={"table": req.target_table, "rows": info.row_count,
                                  "baseline_plans": [m.plan_class.value if m.plan_class else None
                                                     for m in state.baseline_explain]})
        console.print(f"  {info.row_count:,} rows; baseline plans: "
                      + ", ".join(f"{m.plan_class.value if m.plan_class else '?'} {m.execution_time_ms:.1f}ms"
                                  for m in state.baseline_explain))
        state.phase = AgentPhase.IMPACT_DISCOVERY
        return state

    async def _impact(self, state: AgentState) -> AgentState:
        req = state.request
        if self.no_sie:
            impact, blocks, files = self._grep_impact(req)
        else:
            impact = await self.impact.analyze(req.description, req.target_table, req.target_columns)
            seen: list[str] = []
            for s in impact.impact_sites:
                if s.file_path not in seen:
                    seen.append(s.file_path)
            files = seen
            blocks = [f"### {s.file_path}:{s.line_start}-{s.line_end} [{s.impact_type}] rerank {s.rerank_score:.3f}\n"
                      f"{s.snippet}" for s in impact.impact_sites[:SIE_CONTEXT_SITES]]
        state.impact_analysis, state.context_blocks, state.retrieved_files = impact, blocks, files
        self.audit.log(session_id=self.session_id, tool_name="sie_search_impact",
                       arguments={"files": files[:20], "confidence": impact.sie_confidence,
                                  "mode": "grep" if self.no_sie else "sie"},
                       exit_status="abstained" if impact.should_abstain else "success")
        console.print(f"  {len(files)} files retrieved; SIE decide confidence "
                      f"{impact.sie_confidence if impact.sie_confidence is not None else 'n/a'}")
        if impact.should_abstain:
            impact.clarifying_questions = self._clarifying_questions(req, files)
            state.phase, state.is_terminal = AgentPhase.ABSTAINED, True
            self.audit.log(session_id=self.session_id, tool_name="sie_decide_abstain",
                           arguments={"reason": impact.abstain_reason,
                                      "questions": impact.clarifying_questions},
                           human_decision="pending", exit_status="abstained")
            return state
        state.phase = AgentPhase.PLANNING
        return state

    async def _plan(self, state: AgentState) -> AgentState:
        plan = await self.planner.plan(state.request, state.context_blocks, state.schema_info,
                                       state.explain_findings, state.heal_feedback,
                                       max_retries=self.settings.agent_max_guard_retries)
        state.migration_plan = plan
        self.audit.log(session_id=self.session_id, tool_name="plan_migration",
                       arguments={"statements": [(s.phase.value, s.sql[:300]) for s in plan.statements],
                                  "backfill": plan.backfill_script.sql_template if plan.backfill_script else None,
                                  "patches": [p.file_path for p in plan.code_patches],
                                  "prompt_chars": self.planner.last_prompt_chars},
                       llm_tokens_used=self.planner.llm_tokens_used)
        console.print(f"  plan: {len(plan.statements)} statements, backfill {'yes' if plan.backfill_script else 'no'}, "
                      f"{len(plan.code_patches)} patches; LLM tokens so far in/out "
                      f"{self.planner.llm_input_tokens:,}/{self.planner.llm_output_tokens:,}")
        state.phase = AgentPhase.GUARDRAIL
        return state

    async def _guardrail(self, state: AgentState) -> AgentState:
        plan = state.migration_plan
        if plan.guard_blocked:
            state.error = "guardrail blocked the plan after retries: " + " | ".join(plan.guard_blocked)[:800]
            state.phase, state.is_terminal = AgentPhase.FAILED, True
            return state
        runnable = [s for s in plan.statements if s.phase != MigrationPhase.E_CONTRACT]
        if not runnable and not plan.backfill_script:
            state.error = "plan has no executable statements"
            state.phase, state.is_terminal = AgentPhase.FAILED, True
            return state
        console.print(f"  guard: {len(runnable)} executable statements allowed; "
                      f"{len(plan.statements) - len(runnable)} deferred to phase E")
        state.phase = AgentPhase.SANDBOX_VERIFY
        return state

    async def _verify(self, state: AgentState) -> AgentState:
        req, plan = state.request, state.migration_plan
        snap = sandbox.snapshot(self.settings.database_url, req.target_table)
        self.patcher.start()
        state.patch_results = await self.patcher.apply(plan.code_patches)
        failed_patches = [p for p in state.patch_results if not p["applied"]]

        report = await self.verifier.verify(plan, req, state.baseline_explain)
        state.verification_report = report
        attempt = {"attempt": state.heal_iterations + 1, "passed": report.overall_passed and not failed_patches,
                   "gates": {g.gate_name: g.passed for g in report.all_gates},
                   "patches": state.patch_results, "execution_error": report.execution_log.get("error")}
        state.attempts.append(attempt)
        self.audit.log(session_id=self.session_id, tool_name="run_zero_downtime_sim",
                       arguments={"attempt": attempt["attempt"], "gates": attempt["gates"]},
                       lock_telemetry_summary={
                           "max_access_exclusive_ms": max(report.lock_telemetry.max_access_exclusive_ms,
                                                          report.lock_telemetry.max_ae_statement_ms),
                           "lock_waits": report.lock_telemetry.blocked_queries,
                           "load": report.lock_telemetry.load_summary},
                       exit_status="success" if attempt["passed"] else "failure")
        self._print_gates(report)

        if attempt["passed"]:
            state.phase = AgentPhase.HUMAN_APPROVAL
            return state

        dropped = sandbox.rollback_to(self.settings.database_url, req.target_table, snap)
        self.patcher.revert()
        self.audit.log(session_id=self.session_id, tool_name="sandbox_rollback", arguments={"dropped": dropped})
        state.heal_iterations += 1
        lines = [f"- {g.gate_name}: {g.details}" for g in report.all_gates if not g.passed]
        if report.execution_log.get("error"):
            lines.append(f"- execution error: {report.execution_log['error']}")
        lines += [f"- patch {p['file']} not applied: {p['reason']}" for p in failed_patches]
        if not report.gate_test_suite.passed and report.test_summary:
            lines.append("- test output tail:\n" + report.test_summary[-800:])
        state.heal_feedback = "\n".join(lines)
        if state.heal_iterations >= self.settings.agent_max_heal_iterations:
            state.error = f"verification failed after {state.heal_iterations} attempts"
            state.phase, state.is_terminal = AgentPhase.FAILED, True
        else:
            console.print(f"[yellow]  self-heal {state.heal_iterations}: re-planning with failure feedback[/]")
            state.phase = AgentPhase.PLANNING
        return state

    async def _approve(self, state: AgentState) -> AgentState:
        plan, report = state.migration_plan, state.verification_report
        decision, reason = await self.approval.request_approval(report, state.request.description)
        executed = [s.sql for s in plan.statements if s.phase != MigrationPhase.E_CONTRACT]
        migration_sql = ";\n".join(executed) + ";"
        if plan.backfill_script:
            migration_sql += f"\n-- backfill (looped by keyset)\n{plan.backfill_script.sql_template};"
        deferred = ";\n".join(s.sql for s in plan.statements if s.phase == MigrationPhase.E_CONTRACT)
        if decision == "approved":
            state.human_approved = True
            try:
                state.git_commit = self.patcher.commit(f"migrova: {plan.target_table} {plan.change_description[:60]}")
                state.git_branch = self.patcher.branch if state.git_commit else None
            except RepoError as exc:
                state.error = f"commit failed: {exc}"
            gates = "\n".join(f"| {g.gate_name} | {'PASS' if g.passed else 'FAIL'} | {g.details} |"
                              for g in report.all_gates)
            pr = CodePatcher.pr_summary(plan, "| Gate | Result | Details |\n|---|---|---|\n" + gates,
                                        state.git_branch, state.git_commit, migration_sql, deferred)
            path = ROOT / self.settings.reports_dir / f"pr_{self.session_id}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(pr, encoding="utf-8")
            state.pr_summary_path = str(path.relative_to(ROOT))
            self.audit.log(session_id=self.session_id, tool_name="open_pr_or_branch",
                           arguments={"branch": state.git_branch, "commit": state.git_commit,
                                      "pr_summary": state.pr_summary_path},
                           human_decision="approved", human_reason=reason)
            state.phase = AgentPhase.COMPLETE
        else:
            state.human_rejection_reason = reason
            sandbox.reset_to_baseline(self.settings.database_url, state.request.target_table)
            self.patcher.revert()
            state.error = f"human rejected: {reason}"
            state.phase = AgentPhase.FAILED
        state.is_terminal = True
        return state

    # ------------------------------------------------------------------ helpers

    def _grep_impact(self, req: SchemaChangeRequest):
        """--no-sie baseline: grep the repo for the column/model names and dump whole files."""
        repo = (ROOT / self.settings.target_repo_path).resolve()
        terms = list(req.target_columns) + [req.target_table, req.target_table.split("_", 1)[-1]]
        pattern = re.compile(r"\b(" + "|".join(map(re.escape, terms)) + r")\b", re.IGNORECASE)
        hits = []
        for f in repo.rglob("*.py"):
            if ".git" in f.parts:
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            n = len(pattern.findall(text))
            if n:
                hits.append((n, f.relative_to(repo).as_posix(), text))
        hits.sort(key=lambda h: -h[0])
        blocks, files, used = [], [], 0
        for n, rel, text in hits:
            if used + len(text) > BASELINE_CONTEXT_CHARS:
                continue
            blocks.append(f"### {rel} ({n} matches)\n{text}")
            files.append(rel)
            used += len(text)
        sites = [ImpactSite(file_path=rel, line_start=1, line_end=1, snippet=f"{n} grep matches",
                            impact_type="OTHER", relevance_score=0.5) for n, rel, _ in hits[:len(files)]]
        impact = ImpactAnalysis(target_table=req.target_table, target_columns=req.target_columns,
                                impact_sites=sites, total_files_scanned=len(hits), sie_confidence=None)
        return impact, blocks, files

    def _clarifying_questions(self, req: SchemaChangeRequest, files: list[str]) -> list[str]:
        questions = []
        with psycopg.connect(self.settings.database_url, autocommit=True) as conn:
            for col in req.target_columns:
                dtype = conn.execute("SELECT data_type FROM information_schema.columns WHERE table_name = %s "
                                     "AND column_name = %s", (req.target_table, col)).fetchone()
                if dtype and dtype[0] == "jsonb":
                    keys = conn.execute(
                        f"SELECT k, count(*) FROM (SELECT jsonb_object_keys({col}) k FROM {req.target_table} "
                        f"TABLESAMPLE SYSTEM (2)) s GROUP BY k ORDER BY 2 DESC LIMIT 10").fetchall()
                    empty = conn.execute(
                        f"SELECT round(100.0 * avg(({col} = '{{}}'::jsonb)::int), 1) FROM {req.target_table} "
                        f"TABLESAMPLE SYSTEM (2)").fetchone()[0]
                    key_list = ", ".join(f"'{k}' ({n} sampled rows)" for k, n in keys) or "none"
                    questions.append(f"{req.target_table}.{col} currently holds keys {key_list}. "
                                     "Which keys belong to each new column?")
                    questions.append(f"{empty}% of sampled rows have an empty {col}. What value should the new "
                                     "columns get for those rows: NULL, '{}', or something else?")
        questions.append("Should the original column remain the source of truth (dual-write) until a contract "
                         "step, and who signs off on dropping it?")
        if files:
            questions.append("These modules touch the affected data and may need to read the new columns: "
                             + ", ".join(files[:6]) + ". Which of them must change in this migration?")
        return questions

    def _save_report(self, state: AgentState) -> str:
        req = state.request
        gt = set(req.ground_truth_files)
        retrieved = state.retrieved_files[:20] if not self.no_sie else state.retrieved_files
        hit = len(set(retrieved) & gt)
        retrieval = {"retrieved_files": retrieved, "ground_truth_files": sorted(gt),
                     "precision": round(hit / len(retrieved), 3) if retrieved and gt else None,
                     "recall": round(hit / len(gt), 3) if gt else None}
        usage = self.sie.usage
        data = {
            "session_id": self.session_id, "mode": "no-sie" if self.no_sie else "sie",
            "status": state.phase.value, "error": state.error, "request": req.model_dump(mode="json"),
            "elapsed_seconds": state.elapsed_seconds, "phase_seconds": state.phase_seconds,
            "llm": {"model": self.settings.litellm_model, "calls": self.planner.llm_calls,
                    "input_tokens": state.llm_input_tokens, "output_tokens": state.llm_output_tokens,
                    "prompt_chars_last": self.planner.last_prompt_chars},
            "sie": {"calls": usage.total_calls, "errors": usage.errors, "by_capability": usage.calls_by_capability,
                    "avg_latency_ms": round(usage.avg_latency_ms, 1), "credits": round(usage.total_credits, 3)},
            "retrieval": retrieval,
            "impact": state.impact_analysis.model_dump(mode="json", exclude={"impact_sites"})
            if state.impact_analysis else None,
            "plan": state.migration_plan.model_dump(mode="json") if state.migration_plan else None,
            "attempts": state.attempts,
            "verification": state.verification_report.model_dump(mode="json") if state.verification_report else None,
            "git": {"branch": state.git_branch, "commit": state.git_commit, "pr_summary": state.pr_summary_path},
        }
        path = ROOT / self.settings.reports_dir / f"run_{self.session_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        return str(path.relative_to(ROOT))

    @staticmethod
    def _print_gates(report) -> None:
        t = Table(title="Verification gates (live)")
        t.add_column("Gate")
        t.add_column("Result")
        t.add_column("Details", overflow="fold")
        for g in report.all_gates:
            t.add_row(g.gate_name, "[green]PASS[/]" if g.passed else "[red]FAIL[/]", g.details)
        console.print(t)

    def _print_summary(self, state: AgentState) -> None:
        color = {AgentPhase.COMPLETE: "green", AgentPhase.ABSTAINED: "yellow"}.get(state.phase, "red")
        lines = [f"status {state.phase.value} in {state.elapsed_seconds:.1f}s",
                 f"SIE calls {state.total_sie_calls} · LLM tokens in/out {state.llm_input_tokens:,}/"
                 f"{state.llm_output_tokens:,} · attempts {len(state.attempts)}",
                 f"report {state.report_path}"]
        if state.pr_summary_path:
            lines.append(f"PR summary {state.pr_summary_path} · branch {state.git_branch or '(no code changes)'}")
        if state.error:
            lines.append(f"[red]{state.error[:500]}[/]")
        if state.phase == AgentPhase.ABSTAINED and state.impact_analysis:
            lines.append(f"[yellow]abstained: {state.impact_analysis.abstain_reason}[/]")
            lines += [f"  ? {q}" for q in state.impact_analysis.clarifying_questions]
        console.print(Panel("\n".join(lines), border_style=color, title="Migr-Ova result"))
