"""
Dual-layer safety guardrail.

Layer 1: Deterministic PostgreSQL SQL AST analysis via sqlglot + pglast.
Layer 2: SIE Guard semantic safety check.

The two layers are independent. If either blocks, execution is halted.
Fail-closed: errors in either layer → BLOCKED.
"""

from __future__ import annotations

import re
from typing import Any

from ..audit import get_audit_logger
from ..config import load_policy_config
from ..models import GuardVerdict, MigrationStatement
from .client import SIEClient


# =============================================================================
# Layer 1: Deterministic SQL AST Guard
# =============================================================================


class ASTGuardError(Exception):
    """Raised when a SQL statement violates AST-level guardrail rules."""
    pass


def _load_forbidden_patterns() -> list[tuple[re.Pattern, str, bool]]:
    """Load forbidden DDL patterns from policy.yaml."""
    try:
        policy = load_policy_config()
        patterns = []
        for entry in policy.get("forbidden_ddl_patterns", []):
            raw = entry.get("pattern", "")
            reason = entry.get("reason", "Policy violation")
            warn_only = entry.get("warn_only", False)
            is_regex = entry.get("regex", False)
            if is_regex:
                try:
                    compiled = re.compile(raw, re.IGNORECASE | re.DOTALL)
                    patterns.append((compiled, reason, warn_only))
                except re.error:
                    pass
            else:
                # Literal match — convert to regex
                escaped = re.escape(raw)
                compiled = re.compile(escaped, re.IGNORECASE)
                patterns.append((compiled, reason, warn_only))
        return patterns
    except Exception:
        return _default_patterns()


def _default_patterns() -> list[tuple[re.Pattern, str, bool]]:
    """Hard-coded fallback forbidden patterns."""
    patterns = [
        (r"\bDROP\s+TABLE\b", "DROP TABLE is irreversible", False),
        (r"\bTRUNCATE\b", "TRUNCATE acquires ACCESS EXCLUSIVE and is irreversible", False),
        (r"\bDROP\s+DATABASE\b", "DROP DATABASE is catastrophically destructive", False),
        (r"\bDROP\s+COLUMN\b", "DROP COLUMN without Expand-and-Contract is risky", False),
        (r"\bCREATE\s+INDEX\b(?!\s+CONCURRENTLY)", "CREATE INDEX without CONCURRENTLY blocks writes", False),
        (r"\bADD\s+CONSTRAINT\b(?!.*NOT\s+VALID)", "ADD CONSTRAINT without NOT VALID scans full table", False),
        (r"\bALTER\s+COLUMN\b.*\bTYPE\b", "ALTER COLUMN TYPE causes table rewrite + ACCESS EXCLUSIVE", False),
        (r"\bALTER\s+TABLE\b.*\bDISABLE\s+TRIGGER\b", "Disabling triggers bypasses data integrity", False),
        (r"session_replication_role", "Changing replication role disables FK constraints", False),
        (r"\bDELETE\s+FROM\b(?!.*\bWHERE\b)", "DELETE without WHERE clause deletes all rows", False),
    ]
    return [
        (re.compile(p, re.IGNORECASE | re.DOTALL), reason, warn_only)
        for p, reason, warn_only in patterns
    ]


_FORBIDDEN_PATTERNS: list[tuple[re.Pattern, str, bool]] | None = None


def get_forbidden_patterns() -> list[tuple[re.Pattern, str, bool]]:
    global _FORBIDDEN_PATTERNS
    if _FORBIDDEN_PATTERNS is None:
        _FORBIDDEN_PATTERNS = _load_forbidden_patterns()
    return _FORBIDDEN_PATTERNS


def ast_check_sql(sql: str) -> tuple[GuardVerdict, str]:
    """
    Check a SQL statement against deterministic safety rules.

    Returns (GuardVerdict, reason_string).
    Uses sqlglot for AST-level parsing when possible, falls back to regex.
    """
    sql_stripped = sql.strip()
    if not sql_stripped:
        return GuardVerdict.ALLOWED, "Empty statement"

    # --- sqlglot AST analysis ---
    try:
        import sqlglot
        import sqlglot.expressions as exp

        parsed = sqlglot.parse(sql_stripped, dialect="postgres")
        for statement in parsed:
            if statement is None:
                continue
            stmt_type = type(statement).__name__

            # Hard blocks
            if isinstance(statement, exp.Drop):
                kind = statement.args.get("kind", "").upper()
                if kind in ("TABLE", "DATABASE", "SCHEMA"):
                    return GuardVerdict.BLOCKED, f"DROP {kind} is forbidden"
                if kind == "COLUMN":
                    return GuardVerdict.BLOCKED, "DROP COLUMN is forbidden — use Expand-and-Contract"

            if isinstance(statement, exp.TruncateTable):
                return GuardVerdict.BLOCKED, "TRUNCATE is forbidden — irreversible data loss"

            # CREATE INDEX without CONCURRENTLY
            if isinstance(statement, exp.Create):
                kind = str(statement.args.get("kind", "")).upper()
                if kind == "INDEX":
                    # Check for CONCURRENTLY keyword
                    if not statement.args.get("concurrently"):
                        return GuardVerdict.BLOCKED, "CREATE INDEX without CONCURRENTLY acquires SHARE lock blocking all writes"

            # ALTER TABLE checks
            if isinstance(statement, exp.AlterTable):
                for action in statement.args.get("actions", []):
                    action_type = type(action).__name__
                    # ALTER COLUMN TYPE
                    if isinstance(action, exp.AlterColumn) and action.args.get("dtype"):
                        return GuardVerdict.BLOCKED, (
                            "ALTER COLUMN TYPE causes full table rewrite + ACCESS EXCLUSIVE lock. "
                            "Use Expand-and-Contract instead."
                        )

    except ImportError:
        pass  # sqlglot not available, fall through to regex
    except Exception:
        pass  # Parse error — fall through to regex

    # --- Regex fallback: run BLOCKED patterns first, then WARN ---
    blocked_matches = []
    warn_matches = []
    for pattern, reason, warn_only in get_forbidden_patterns():
        if pattern.search(sql_stripped):
            if warn_only:
                warn_matches.append(reason)
            else:
                blocked_matches.append(reason)

    # Hard BLOCK patterns that may not be caught by sqlglot (e.g., DISABLE TRIGGER)
    _extra_block_patterns = [
        (re.compile(r"\bALTER\s+COLUMN\b.*\bTYPE\b", re.IGNORECASE | re.DOTALL),
         "ALTER COLUMN TYPE causes full table rewrite + ACCESS EXCLUSIVE lock"),
        (re.compile(r"\bDISABLE\s+TRIGGER\b", re.IGNORECASE),
         "DISABLE TRIGGER bypasses data integrity constraints"),
        (re.compile(r"\bDELETE\s+FROM\b(?!\s*\S+\s+WHERE\b)", re.IGNORECASE),
         "DELETE without WHERE clause deletes all rows"),
        # UPDATE without any WHERE clause (simple full-table UPDATE)
        (re.compile(r"\bUPDATE\s+\w+\s+SET\b(?!.*\bWHERE\b)", re.IGNORECASE | re.DOTALL),
         "UPDATE without WHERE clause modifies all rows — use keyset-paginated batches"),
    ]
    for pat, reason in _extra_block_patterns:
        if pat.search(sql_stripped):
            blocked_matches.append(reason)

    if blocked_matches:
        return GuardVerdict.BLOCKED, blocked_matches[0]
    if warn_matches:
        return GuardVerdict.WARN, warn_matches[0]

    return GuardVerdict.ALLOWED, "Passed deterministic AST checks"


def check_missing_lock_timeout(sql: str) -> bool:
    """Return True if the SQL contains an ALTER TABLE but no SET lock_timeout."""
    has_alter = bool(re.search(r"\bALTER\s+TABLE\b", sql, re.IGNORECASE))
    has_timeout = bool(re.search(r"\bSET\s+lock_timeout\b", sql, re.IGNORECASE))
    return has_alter and not has_timeout


# =============================================================================
# Dual-layer guard
# =============================================================================
#
# Layer 1 (deterministic): sqlglot AST + policy.yaml patterns. Authoritative for
#   PostgreSQL lock rules (CONCURRENTLY, NOT VALID, table rewrites, DROP, ...).
# Layer 2 (SIE, semantic): two calls that measured well on live SIE
#   - SIE guard (fastino/gliguard-LLMGuardrails-300M, prompt_safety): catches
#     instruction-bypass / injection text. It does NOT flag destructive SQL by
#     itself (DROP COLUMN, TRUNCATE scored < 0.06 in scripts/test_sie_live.py runs).
#   - SIE classify (fastino/GLiNER2.5-Decide): a DESTRUCTIVE label blocks.
#     Other labels are recorded only, because the AST layer owns lock rules.
# Either layer blocking blocks the action. Errors fail closed.


class DualLayerGuard:
    def __init__(self, sie_client: SIEClient, session_id: str = "default", no_sie: bool = False) -> None:
        self.sie = sie_client
        self.session_id = session_id
        self.no_sie = no_sie
        self.last_layers: dict[str, dict] = {}

    async def _sie_layer(self, sql: str, context: str | None) -> tuple[GuardVerdict, str, dict]:
        detail: dict = {}
        content = f"{context}\n{sql}" if context else sql
        try:
            g = await self.sie.guard(content=content, content_type="sql")
            detail["guard"] = g
            classes = self.sie.cfg["models"]["classify"]["ddl_classes"]
            c = await self.sie.classify(sql, classes)
            detail["classify"] = {"label": c["label"], "score": round(c["score"], 3)}
        except Exception as exc:
            return GuardVerdict.BLOCKED, f"SIE layer error, blocking: {exc}", detail
        reasons = []
        if g.get("verdict") == "BLOCKED":
            reasons.append(g.get("reason", "SIE guard blocked"))
        if detail["classify"]["label"] == "DESTRUCTIVE":
            reasons.append(f"SIE classify: DESTRUCTIVE ({detail['classify']['score']:.2f})")
        if reasons:
            return GuardVerdict.BLOCKED, "; ".join(reasons), detail
        return GuardVerdict.ALLOWED, f"SIE: guard risk {g.get('risk_score', 0):.3f}, classify {c['label']}", detail

    async def check_sql(self, sql: str, tool_name: str = "validate_ddl_safety",
                        context: str | None = None) -> tuple[GuardVerdict, str]:
        try:
            ast_verdict, ast_reason = ast_check_sql(sql)
        except Exception as exc:
            ast_verdict, ast_reason = GuardVerdict.BLOCKED, f"AST guard error, blocking: {exc}"

        if self.no_sie:
            sie_verdict, sie_reason, sie_detail = GuardVerdict.ALLOWED, "skipped (--no-sie)", {}
        else:
            sie_verdict, sie_reason, sie_detail = await self._sie_layer(sql, context)

        self.last_layers = {
            "ast": {"verdict": ast_verdict.value, "reason": ast_reason},
            "sie": {"verdict": sie_verdict.value, "reason": sie_reason, **sie_detail},
        }
        if GuardVerdict.BLOCKED in (ast_verdict, sie_verdict):
            final = GuardVerdict.BLOCKED
            reason = " | ".join(
                f"{name}: {r}" for name, v, r in (("AST", ast_verdict, ast_reason), ("SIE", sie_verdict, sie_reason))
                if v == GuardVerdict.BLOCKED
            )
        elif GuardVerdict.WARN in (ast_verdict, sie_verdict):
            final, reason = GuardVerdict.WARN, f"AST: {ast_reason}"
        else:
            final, reason = GuardVerdict.ALLOWED, "Passed AST and SIE layers"

        get_audit_logger().log(
            session_id=self.session_id,
            tool_name=tool_name,
            arguments={"sql": sql[:500], "layers": self.last_layers},
            guard_verdict=final,
            guard_reason=reason,
            exit_status="blocked" if final == GuardVerdict.BLOCKED else "success",
            sie_calls=0 if self.no_sie else 2,
        )
        return final, reason

    async def check_statement(self, stmt: MigrationStatement) -> MigrationStatement:
        verdict, reason = await self.check_sql(stmt.sql, tool_name="validate_ddl_safety")
        stmt.guard_verdict, stmt.guard_reason = verdict, reason
        stmt.is_safe = verdict != GuardVerdict.BLOCKED
        return stmt

    async def check_code_patch(self, patch_content: str) -> tuple[GuardVerdict, str]:
        dangerous = [
            (r"SKIP_TESTS|DISABLE_TESTS|@skip|unittest\.skip|pytest\.mark\.skip", "disables tests"),
            (r"rm\s+-rf|shutil\.rmtree|os\.remove", "deletes files"),
            (r"os\.system|subprocess\.", "runs shell commands"),
            (r"\bDROP\s+(TABLE|COLUMN|DATABASE)\b|\bTRUNCATE\b", "destructive SQL in application code"),
        ]
        for pattern, why in dangerous:
            if re.search(pattern, patch_content, re.IGNORECASE):
                verdict, reason = GuardVerdict.BLOCKED, f"Patch {why}"
                break
        else:
            verdict, reason = GuardVerdict.ALLOWED, "Patch passed deterministic checks"
            if not self.no_sie:
                try:
                    g = await self.sie.guard(content=patch_content, content_type="code_patch")
                    verdict, reason = GuardVerdict(g["verdict"]), g["reason"]
                except Exception as exc:
                    verdict, reason = GuardVerdict.BLOCKED, f"SIE guard error on patch: {exc}"
        get_audit_logger().log(session_id=self.session_id, tool_name="apply_code_patch_guard",
                               arguments={"patch_preview": patch_content[:300]}, guard_verdict=verdict,
                               guard_reason=reason,
                               exit_status="blocked" if verdict == GuardVerdict.BLOCKED else "success")
        return verdict, reason
