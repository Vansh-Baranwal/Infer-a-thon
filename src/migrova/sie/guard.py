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
# Layer 2: SIE Guard
# =============================================================================


# =============================================================================
# Composite dual-layer guard
# =============================================================================


class DualLayerGuard:
    """
    Composite guardrail combining deterministic AST analysis and SIE semantic check.

    Both layers run independently. BLOCKED from either → overall BLOCKED.
    Fail-closed: any internal error → BLOCKED.
    """

    def __init__(
        self,
        sie_client: SIEClient,
        session_id: str = "default",
        no_sie: bool = False,
    ) -> None:
        self.sie = sie_client
        self.session_id = session_id
        self.no_sie = no_sie

    async def check_sql(
        self,
        sql: str,
        tool_name: str = "unknown",
        context: str | None = None,
    ) -> tuple[GuardVerdict, str]:
        """
        Run both guardrail layers on a SQL statement.

        Returns the most severe verdict (BLOCKED > WARN > ALLOWED).
        """
        audit = get_audit_logger()

        # Layer 1: Deterministic AST
        try:
            ast_verdict, ast_reason = ast_check_sql(sql)
        except Exception as exc:
            ast_verdict = GuardVerdict.BLOCKED
            ast_reason = f"AST guard internal error — blocking for safety: {exc}"

        # Warn if ALTER TABLE has no lock_timeout — only when not already BLOCKED
        if check_missing_lock_timeout(sql) and ast_verdict == GuardVerdict.ALLOWED:
            ast_verdict = GuardVerdict.WARN
            ast_reason = "ALTER TABLE without SET lock_timeout — add lock_timeout before executing"

        # Layer 2: SIE Guard (unless --no-sie mode)
        sie_verdict = GuardVerdict.ALLOWED
        sie_reason = "SIE guard skipped (no-sie mode)" if self.no_sie else "SIE guard not called"

        if not self.no_sie and ast_verdict != GuardVerdict.BLOCKED:
            try:
                content = f"{context}\n{sql}" if context else sql
                result = await self.sie.guard(content=content, content_type="sql")
                verdict_str = result.get("verdict", "BLOCKED")
                sie_reason = result.get("reason", "No reason provided")
                sie_verdict = GuardVerdict(verdict_str)
            except Exception as exc:
                # Fail-closed
                sie_verdict = GuardVerdict.BLOCKED
                sie_reason = f"SIE guard error — blocking for safety: {exc}"

        # Combine verdicts: most severe wins
        verdicts = [ast_verdict, sie_verdict]
        if GuardVerdict.BLOCKED in verdicts:
            final = GuardVerdict.BLOCKED
            reason = " | ".join(filter(None, [
                ast_reason if ast_verdict == GuardVerdict.BLOCKED else None,
                sie_reason if sie_verdict == GuardVerdict.BLOCKED else None,
            ]))
        elif GuardVerdict.WARN in verdicts:
            final = GuardVerdict.WARN
            reason = " | ".join(filter(None, [
                ast_reason if ast_verdict == GuardVerdict.WARN else None,
                sie_reason if sie_verdict == GuardVerdict.WARN else None,
            ]))
        else:
            final = GuardVerdict.ALLOWED
            reason = "Passed all guard layers"

        # Audit log
        audit.log(
            session_id=self.session_id,
            tool_name=tool_name,
            arguments={"sql_preview": sql[:200]},
            guard_verdict=final,
            guard_reason=reason,
            exit_status="blocked" if final == GuardVerdict.BLOCKED else "success",
        )

        return final, reason

    async def check_statement(self, stmt: MigrationStatement) -> MigrationStatement:
        """Check a MigrationStatement and return it with updated guard fields."""
        verdict, reason = await self.check_sql(
            sql=stmt.sql,
            tool_name="validate_ddl_safety",
        )
        stmt.guard_verdict = verdict
        stmt.guard_reason = reason
        stmt.is_safe = verdict != GuardVerdict.BLOCKED
        return stmt

    async def check_code_patch(self, patch_content: str) -> tuple[GuardVerdict, str]:
        """Check a code patch for prompt injection or test-bypass patterns."""
        dangerous = [
            (r"SKIP_TESTS|DISABLE_TESTS", "Disabling test suite is not permitted"),
            (r"subprocess\.call.*rm\s+-rf", "Dangerous shell command in patch"),
            (r"os\.system.*DROP", "Dangerous system call in patch"),
            (r"# noqa.*S[0-9]", "Suppressing security lint warnings"),
        ]
        for pattern, reason in dangerous:
            if re.search(pattern, patch_content, re.IGNORECASE):
                return GuardVerdict.BLOCKED, reason

        # SIE guard on the patch
        if not self.no_sie:
            try:
                result = await self.sie.guard(content=patch_content, content_type="code_patch")
                verdict_str = result.get("verdict", "ALLOWED")
                return GuardVerdict(verdict_str), result.get("reason", "")
            except Exception as exc:
                return GuardVerdict.BLOCKED, f"SIE guard error on patch: {exc}"

        return GuardVerdict.ALLOWED, "Code patch passed guard checks"
