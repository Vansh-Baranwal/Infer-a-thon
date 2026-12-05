"""
Frontier LLM Expand-and-Contract migration planner.

Takes the SIE-reranked impact analysis and uses a frontier LLM to generate
a multi-phase zero-downtime migration plan. Integrates with the dual-layer
guardrail and self-healing loop.
"""

from __future__ import annotations

import json
import textwrap
import time
from typing import Any

from ..config import get_settings
from ..models import (
    BackfillScript,
    CodePatch,
    DDLLockClass,
    GuardVerdict,
    ImpactAnalysis,
    MigrationPhase,
    MigrationPlan,
    MigrationStatement,
    SchemaChangeRequest,
)
from ..sie.analyzers import PlanAnalyzer
from ..sie.guard import DualLayerGuard


SYSTEM_PROMPT = textwrap.dedent("""
You are a Staff Database Reliability Engineer specializing in zero-downtime
PostgreSQL migrations using the Expand-and-Contract pattern.

Your job is to generate a safe, multi-phase migration plan that:
1. NEVER acquires ACCESS EXCLUSIVE lock for more than 50ms
2. NEVER blocks concurrent reads or writes
3. Uses CREATE INDEX CONCURRENTLY for all new indexes
4. Uses ADD CONSTRAINT ... NOT VALID + VALIDATE CONSTRAINT for all constraints
5. Uses batched keyset-paginated backfill scripts (never unbatched UPDATE)
6. Always sets lock_timeout = '2s' and statement_timeout = '30s' before ALTER TABLE
7. Uses the Expand-and-Contract pattern for column type changes

Output ONLY valid JSON matching the MigrationPlan schema. No prose, no markdown.
""").strip()


PLAN_PROMPT_TEMPLATE = textwrap.dedent("""
## Schema Change Request
{change_description}

## Target
- Table: {target_table}
- Columns: {target_columns}

## Current Schema
{schema_info}

## Impacted Code (top {site_count} sites, SIE-reranked)
{impact_summary}

## Naive SQL (DO NOT USE — classified as: {lock_class})
{naive_sql}

## Instructions
Generate a complete zero-downtime migration plan following the Expand-and-Contract pattern.

The plan must include:
- Phase A (EXPAND): Add new column(s) with nullable defaults; never ALTER COLUMN TYPE
- Phase B (DUAL_WRITE): ORM/code patches to write to both old and new columns
- Phase C (BACKFILL): Idempotent keyset-paginated backfill script
- Phase D (VALIDATE_SWITCH): VALIDATE CONSTRAINT, switch reads to new column
- Phase E (CONTRACT): Deferred cleanup SQL (drop old column, final rename)

Each SQL statement must:
1. Start with SET lock_timeout = '2s'; SET statement_timeout = '30s';
2. Use CONCURRENTLY for all CREATE INDEX
3. Use NOT VALID for all ADD CONSTRAINT
4. Never rewrite the table

Output JSON only, in this exact structure:
{{
  "plan_id": "auto",
  "request_id": "{request_id}",
  "target_table": "{target_table}",
  "target_columns": {target_columns_json},
  "change_description": "{change_description}",
  "phases": ["A_EXPAND", "B_DUAL_WRITE", "C_BACKFILL", "D_VALIDATE_SWITCH", "E_CONTRACT"],
  "statements": [
    {{
      "sql": "SET lock_timeout = '2s'; ALTER TABLE ...",
      "description": "...",
      "phase": "A_EXPAND",
      "lock_class": "METADATA_LOCK_RISK"
    }}
  ],
  "code_patches": [
    {{
      "file_path": "relative/path.py",
      "original_snippet": "...",
      "patched_snippet": "...",
      "description": "...",
      "phase": "B_DUAL_WRITE"
    }}
  ],
  "backfill_script": {{
    "sql_template": "UPDATE {target_table} SET new_col = old_col WHERE id > :last_id AND id <= :last_id + :batch_size",
    "description": "Backfill new_col from old_col in keyset batches",
    "estimated_total_rows": 1000000,
    "batch_size": 5000,
    "sleep_seconds": 0.1
  }}
}}
""").strip()


class MigrationPlanner:
    """
    Generates an Expand-and-Contract migration plan using a frontier LLM.
    Applies dual-layer guardrail to every generated statement.
    Self-heals if the guardrail blocks the initial plan.
    """

    def __init__(
        self,
        guard: DualLayerGuard,
        analyzer: PlanAnalyzer,
        no_sie: bool = False,
        session_id: str = "default",
    ) -> None:
        self.guard = guard
        self.analyzer = analyzer
        self.no_sie = no_sie
        self.session_id = session_id
        self._llm_tokens_used = 0
        self._llm_input_tokens = 0
        self._llm_output_tokens = 0

    async def plan(
        self,
        request: SchemaChangeRequest,
        impact: ImpactAnalysis,
        schema_info: str = "",
        max_retries: int = 2,
    ) -> MigrationPlan:
        """
        Generate and validate a migration plan.

        Retries up to max_retries times if the guardrail blocks statements.
        """
        last_block_reason: str | None = None
        for attempt in range(max_retries + 1):
            plan = await self._generate_plan(
                request=request,
                impact=impact,
                schema_info=schema_info,
                block_reason=last_block_reason,
            )
            # Validate every statement through the guardrail
            blocked_reasons = []
            for i, stmt in enumerate(plan.statements):
                checked = await self.guard.check_statement(stmt)
                plan.statements[i] = checked
                if not checked.is_safe:
                    blocked_reasons.append(
                        f"Statement {i}: {checked.guard_reason}"
                    )

            if not blocked_reasons:
                plan.llm_input_tokens = self._llm_tokens_used
                return plan

            last_block_reason = "; ".join(blocked_reasons)
            if attempt < max_retries:
                continue

        # All retries exhausted — return plan with blocked statements flagged
        return plan

    async def _generate_plan(
        self,
        request: SchemaChangeRequest,
        impact: ImpactAnalysis,
        schema_info: str,
        block_reason: str | None = None,
    ) -> MigrationPlan:
        """Call the frontier LLM to generate a migration plan."""
        settings = get_settings()

        # Build impact summary from top impact sites
        impact_summary = self._build_impact_summary(impact)

        # Classify the naive SQL if provided
        naive_sql = request.naive_sql_hint or f"ALTER TABLE {request.target_table} ..."
        lock_class, _ = await self.analyzer.classify_ddl(naive_sql)

        prompt = PLAN_PROMPT_TEMPLATE.format(
            change_description=request.description,
            target_table=request.target_table,
            target_columns=", ".join(request.target_columns),
            target_columns_json=json.dumps(request.target_columns),
            schema_info=schema_info or "Schema info not available",
            site_count=len(impact.impact_sites),
            impact_summary=impact_summary,
            naive_sql=naive_sql,
            lock_class=lock_class.value,
            request_id=request.request_id,
        )

        if block_reason:
            prompt += f"\n\n## IMPORTANT: Previous attempt was BLOCKED\nReason: {block_reason}\nRegenerate with safe alternatives."

        # Call the frontier LLM
        try:
            response_text = await self._call_llm(SYSTEM_PROMPT, prompt)
        except Exception as exc:
            # Return a minimal safe plan on LLM failure
            return self._fallback_plan(request, str(exc))

        # Parse JSON response
        try:
            plan_data = self._extract_json(response_text)
            plan = MigrationPlan(**plan_data)
            plan.request_id = request.request_id
            plan.llm_model = settings.llm_model
            return plan
        except Exception as exc:
            return self._fallback_plan(request, f"JSON parse error: {exc}")

    async def _call_llm(self, system: str, user: str) -> str:
        """Call the configured frontier LLM via litellm."""
        settings = get_settings()
        try:
            import litellm
            litellm.set_verbose = False

            response = await litellm.acompletion(
                model=settings.litellm_model,
                api_key=settings.effective_llm_api_key,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                max_tokens=8192,
                temperature=0.1,
                response_format={"type": "json_object"},
            )
            if response.usage:
                self._llm_input_tokens += response.usage.prompt_tokens or 0
                self._llm_output_tokens += response.usage.completion_tokens or 0
                self._llm_tokens_used += response.usage.total_tokens or 0
            return response.choices[0].message.content or ""
        except ImportError:
            raise RuntimeError("litellm not installed. Run: pip install litellm")

    def _extract_json(self, text: str) -> dict:
        """Extract JSON from LLM response (handles markdown code fences)."""
        # Strip markdown code fences
        text = text.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            # Remove first and last fence lines
            lines = [l for l in lines if not l.startswith("```")]
            text = "\n".join(lines)
        return json.loads(text)

    def _build_impact_summary(self, impact: ImpactAnalysis) -> str:
        """Build a compact impact summary for the LLM prompt."""
        lines = []
        for site in impact.impact_sites[:15]:  # Top 15 sites
            lines.append(
                f"- [{site.impact_type}] {site.file_path}:{site.line_start} "
                f"(score: {site.rerank_score:.2f})\n"
                f"  {site.snippet[:200]!r}"
            )
        return "\n".join(lines) if lines else "No impact sites found"

    def _fallback_plan(self, request: SchemaChangeRequest, error: str) -> MigrationPlan:
        """Return a minimal informational plan when LLM fails."""
        return MigrationPlan(
            request_id=request.request_id,
            target_table=request.target_table,
            target_columns=request.target_columns,
            change_description=f"[FALLBACK] LLM failed: {error}",
            phases=[MigrationPhase.A_EXPAND],
            statements=[
                MigrationStatement(
                    sql="-- LLM plan generation failed. Manual review required.",
                    description=f"Planning failed: {error}",
                    phase=MigrationPhase.A_EXPAND,
                    guard_verdict=GuardVerdict.BLOCKED,
                    guard_reason=error,
                    is_safe=False,
                )
            ],
            code_patches=[],
        )

    @property
    def llm_tokens_used(self) -> int:
        return self._llm_tokens_used
