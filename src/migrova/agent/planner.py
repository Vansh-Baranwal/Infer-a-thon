"""
Frontier-LLM expand-and-contract planner.

The LLM (via litellm; Gemini by default) receives the live table schema, the
lock class of the naive SQL, baseline EXPLAIN findings, the impacted code, and
feedback from earlier failed attempts. It returns a JSON plan. Every statement
and the backfill template go through the dual-layer guard; blocked plans are
sent back to the LLM with the reasons (up to max_retries).

Phase E (contract) statements are kept in the plan as deferred SQL. They are
guarded and recorded but never executed by the sandbox verifier; running them
needs a separate human sign-off.
"""

from __future__ import annotations

import json
import re
import textwrap

from ..config import get_settings
from ..models import (
    BackfillScript,
    CodePatch,
    GuardVerdict,
    MigrationPhase,
    MigrationPlan,
    MigrationStatement,
    SchemaChangeRequest,
)
from ..sie.analyzers import PlanAnalyzer, classify_ddl_lock_deterministic
from ..sie.guard import DualLayerGuard

SYSTEM_PROMPT = textwrap.dedent("""
    You are a staff database reliability engineer. You write zero-downtime PostgreSQL
    migrations for a live Django application (NetBox) using expand-and-contract.

    Hard rules for every statement you emit:
    - Never ALTER COLUMN ... TYPE, never DROP or TRUNCATE anything outside phase E_CONTRACT.
    - CREATE INDEX must be CREATE INDEX CONCURRENTLY IF NOT EXISTS (it runs outside a transaction).
    - CHECK and FOREIGN KEY constraints: ADD CONSTRAINT ... NOT VALID, then a separate
      ALTER TABLE ... VALIDATE CONSTRAINT statement.
    - ADD COLUMN must be nullable with no volatile default: ADD COLUMN IF NOT EXISTS.
    - No BEGIN/COMMIT: the executor runs each statement in its own transaction with
      lock_timeout = '2s' and retries on lock timeouts.
    - Each "sql" string holds exactly one statement (a CREATE FUNCTION body with $$ is one statement).
    - Dual-write for a derived column: a BEFORE INSERT OR UPDATE trigger that computes it.
    - Backfill: one UPDATE template that touches rows WHERE id > :last_id AND id <= :last_id + :batch_size
      and is idempotent (only rows whose target value differs). The executor loops it.
    - If the change only needs an index or constraint, leave backfill null.
    - code_patches: return [] unless an application code change is strictly required. Never add
      Django model fields or migrations. original_snippet must be copied exactly from the context.
    Respond with JSON only.
""").strip()

OUTPUT_SPEC = textwrap.dedent("""
    Return JSON with exactly these keys:
    {
      "summary": "one paragraph",
      "statements": [
        {"phase": "A_EXPAND|B_DUAL_WRITE|D_VALIDATE_SWITCH|E_CONTRACT", "sql": "...", "description": "..."}
      ],
      "backfill": null or {"sql_template": "UPDATE ... WHERE id > :last_id AND id <= :last_id + :batch_size ...",
                           "description": "..."},
      "code_patches": [{"file_path": "netbox/...", "original_snippet": "...", "patched_snippet": "...",
                        "description": "..."}]
    }
""").strip()

PHASES = {p.value for p in MigrationPhase}


class MigrationPlanner:
    def __init__(self, guard: DualLayerGuard, analyzer: PlanAnalyzer, no_sie: bool = False,
                 session_id: str = "default") -> None:
        self.guard = guard
        self.analyzer = analyzer
        self.no_sie = no_sie
        self.session_id = session_id
        self._llm_tokens_used = 0
        self._llm_input_tokens = 0
        self._llm_output_tokens = 0
        self._llm_calls = 0
        self.last_prompt_chars = 0

    @property
    def llm_tokens_used(self) -> int:
        return self._llm_tokens_used

    @property
    def llm_input_tokens(self) -> int:
        return self._llm_input_tokens

    @property
    def llm_output_tokens(self) -> int:
        return self._llm_output_tokens

    @property
    def llm_calls(self) -> int:
        return self._llm_calls

    async def plan(self, request: SchemaChangeRequest, context_blocks: list[str], schema_info: str,
                   explain_findings: str = "", heal_feedback: str | None = None,
                   max_retries: int = 2) -> MigrationPlan:
        naive_class = await self._naive_lock_class(request.naive_sql_hint or "")
        block_feedback: str | None = None
        plan: MigrationPlan | None = None
        for _attempt in range(max_retries + 1):
            prompt = self._prompt(request, context_blocks, schema_info, naive_class, explain_findings,
                                  heal_feedback, block_feedback)
            raw = await self._call_llm(prompt)
            plan = self._parse(raw, request)
            blocked = await self._guard_plan(plan)
            plan.guard_blocked = blocked
            if not blocked:
                break
            block_feedback = "\n".join(blocked)
        assert plan is not None
        plan.llm_model = get_settings().litellm_model
        plan.llm_input_tokens = self._llm_input_tokens
        plan.llm_output_tokens = self._llm_output_tokens
        return plan

    async def _naive_lock_class(self, sql: str) -> str:
        if not sql:
            return "n/a"
        det, reason = classify_ddl_lock_deterministic(sql)
        if self.no_sie:
            return f"{det.value} (deterministic: {reason})"
        sie_class, _ = await self.analyzer.classify_ddl(sql)
        return f"{det.value} (deterministic: {reason}); SIE classify: {sie_class.value}"

    def _prompt(self, request, context_blocks, schema_info, naive_class, explain_findings,
                heal_feedback, block_feedback) -> str:
        parts = [
            f"## Change request\n{request.description.strip()}",
            f"## Target\ntable {request.target_table}, columns {request.target_columns}",
            f"## Live schema (PostgreSQL)\n{schema_info}",
            f"## Naive SQL (do not use it)\n{(request.naive_sql_hint or '').strip()}\nLock class: {naive_class}",
        ]
        if explain_findings:
            parts.append(f"## Baseline EXPLAIN ANALYZE findings\n{explain_findings}")
        parts.append("## Impacted application code\n" + ("\n\n".join(context_blocks) or "(none found)"))
        if heal_feedback:
            parts.append(f"## The previous plan FAILED live verification\n{heal_feedback}\nFix the cause.")
        if block_feedback:
            parts.append(f"## The previous plan was BLOCKED by the guardrail\n{block_feedback}\n"
                         "Rewrite the blocked statements with safe alternatives.")
        parts.append(OUTPUT_SPEC)
        prompt = "\n\n".join(parts)
        self.last_prompt_chars = len(prompt)
        return prompt

    async def _call_llm(self, prompt: str) -> str:
        import litellm

        settings = get_settings()
        litellm.suppress_debug_info = True
        response = await litellm.acompletion(
            model=settings.litellm_model,
            api_key=settings.effective_llm_api_key,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
            max_tokens=16000,
            temperature=0.1,
            response_format={"type": "json_object"},
            num_retries=3,
        )
        self._llm_calls += 1
        if response.usage:
            self._llm_input_tokens += response.usage.prompt_tokens or 0
            self._llm_output_tokens += response.usage.completion_tokens or 0
            self._llm_tokens_used += response.usage.total_tokens or 0
        return response.choices[0].message.content or ""

    @staticmethod
    def _parse(raw: str, request: SchemaChangeRequest) -> MigrationPlan:
        text = raw.strip()
        m = re.search(r"\{.*\}", text, re.DOTALL)
        data = json.loads(m.group(0) if m else text)

        statements = []
        for s in data.get("statements", []):
            phase = s.get("phase", "A_EXPAND")
            if phase not in PHASES or phase == "C_BACKFILL":
                phase = "A_EXPAND"
            statements.append(MigrationStatement(sql=s["sql"].strip().rstrip(";"),
                                                 description=s.get("description", ""),
                                                 phase=MigrationPhase(phase)))
        backfill = None
        if data.get("backfill"):
            b = data["backfill"]
            backfill = BackfillScript(sql_template=b["sql_template"].strip().rstrip(";"),
                                      description=b.get("description", ""),
                                      estimated_total_rows=0,
                                      batch_size=get_settings().backfill_batch_size,
                                      sleep_seconds=get_settings().backfill_sleep_seconds)
        patches = [CodePatch(file_path=p["file_path"], original_snippet=p.get("original_snippet", ""),
                             patched_snippet=p["patched_snippet"], description=p.get("description", ""),
                             phase=MigrationPhase.B_DUAL_WRITE)
                   for p in data.get("code_patches", []) if p.get("file_path") and p.get("patched_snippet")]
        phases = sorted({s.phase for s in statements} | ({MigrationPhase.C_BACKFILL} if backfill else set()),
                        key=lambda p: p.value)
        return MigrationPlan(request_id=request.request_id, target_table=request.target_table,
                             target_columns=request.target_columns,
                             change_description=data.get("summary", request.description),
                             phases=phases, statements=statements, code_patches=patches,
                             backfill_script=backfill)

    async def _guard_plan(self, plan: MigrationPlan) -> list[str]:
        """Guard every statement. Returns reasons for blocked non-deferred SQL."""
        blocked = []
        for i, stmt in enumerate(plan.statements):
            checked = await self.guard.check_statement(stmt)
            plan.statements[i] = checked
            if stmt.phase == MigrationPhase.E_CONTRACT:
                continue  # deferred: recorded, never executed here
            if not checked.is_safe:
                blocked.append(f"[{stmt.phase.value}] {stmt.sql[:200]} -> {checked.guard_reason}")
        if plan.backfill_script:
            verdict, reason = await self.guard.check_sql(plan.backfill_script.sql_template,
                                                         tool_name="validate_backfill")
            if verdict == GuardVerdict.BLOCKED:
                blocked.append(f"[C_BACKFILL] {plan.backfill_script.sql_template[:200]} -> {reason}")
            elif not re.search(r":last_id", plan.backfill_script.sql_template):
                blocked.append("[C_BACKFILL] template must use :last_id / :batch_size keyset bounds")
        return blocked
