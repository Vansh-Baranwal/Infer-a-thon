"""
Unit tests for the dual-layer guardrail.

Tests the deterministic AST guard layer independently of SIE
so they run without network access.
"""

from __future__ import annotations

import pytest

from zerolock.models import GuardVerdict, DDLLockClass
from zerolock.sie.guard import ast_check_sql, check_missing_lock_timeout
from zerolock.sie.analyzers import classify_ddl_lock_deterministic


# ---------------------------------------------------------------------------
# AST Guard: BLOCKED cases
# ---------------------------------------------------------------------------

class TestASTGuardBlocked:
    """These SQL statements must be BLOCKED by the deterministic AST guard."""

    @pytest.mark.parametrize("sql,expected_fragment", [
        ("DROP TABLE zl_orders;", "DROP TABLE"),
        ("DROP TABLE IF EXISTS zl_orders;", "DROP TABLE"),
        ("TRUNCATE zl_orders;", "TRUNCATE"),
        ("TRUNCATE TABLE zl_orders RESTART IDENTITY;", "TRUNCATE"),
        ("DROP DATABASE mydb;", "DROP DATABASE"),
        ("ALTER TABLE zl_orders DROP COLUMN metadata;", "DROP COLUMN"),
        ("CREATE INDEX idx_bad ON zl_orders(user_id);", "CONCURRENTLY"),
        ("CREATE INDEX IF NOT EXISTS idx_bad ON zl_orders(user_id);", "CONCURRENTLY"),
        ("ALTER TABLE zl_orders ALTER COLUMN amount TYPE BIGINT;", "TYPE"),
        ("ALTER TABLE zl_orders DISABLE TRIGGER ALL;", "DISABLE"),
    ])
    def test_blocked(self, sql: str, expected_fragment: str):
        verdict, reason = ast_check_sql(sql)
        assert verdict == GuardVerdict.BLOCKED, (
            f"Expected BLOCKED for SQL: {sql!r}\n"
            f"Got: {verdict} ({reason})"
        )
        assert reason  # Reason must not be empty


# ---------------------------------------------------------------------------
# AST Guard: ALLOWED cases
# ---------------------------------------------------------------------------

class TestASTGuardAllowed:
    """These SQL statements should pass the AST guard."""

    @pytest.mark.parametrize("sql", [
        "SELECT id, status FROM zl_orders WHERE id = 1;",
        "INSERT INTO zl_orders (user_id, status, amount) VALUES (1, 'active', 10.00);",
        "CREATE INDEX CONCURRENTLY idx_ok ON zl_orders(user_id);",
        "ALTER TABLE zl_orders ADD COLUMN metadata_v2 JSONB;",
        "ALTER TABLE zl_orders ADD CONSTRAINT chk_amount CHECK (amount > 0) NOT VALID;",
        "VALIDATE CONSTRAINT chk_amount;",
        "SET lock_timeout = '2s';",
        "SET statement_timeout = '30s';",
    ])
    def test_allowed(self, sql: str):
        verdict, reason = ast_check_sql(sql)
        assert verdict != GuardVerdict.BLOCKED, (
            f"Expected not BLOCKED for SQL: {sql!r}\n"
            f"Got: {verdict} ({reason})"
        )


# ---------------------------------------------------------------------------
# DDL Lock Classification
# ---------------------------------------------------------------------------

class TestDDLLockClassification:
    """Test deterministic DDL lock risk classification."""

    @pytest.mark.parametrize("sql,expected_class", [
        ("DROP TABLE zl_orders;", DDLLockClass.DESTRUCTIVE),
        ("TRUNCATE zl_orders;", DDLLockClass.DESTRUCTIVE),
        ("ALTER TABLE zl_orders ALTER COLUMN amount TYPE BIGINT;", DDLLockClass.TABLE_REWRITE_BLOCKING),
        ("CREATE INDEX idx ON zl_orders(user_id);", DDLLockClass.TABLE_REWRITE_BLOCKING),
        ("ALTER TABLE zl_orders ADD COLUMN metadata_v2 JSONB;", DDLLockClass.METADATA_LOCK_RISK),
        ("CREATE INDEX CONCURRENTLY idx ON zl_orders(user_id);", DDLLockClass.SAFE_ONLINE),
        ("VALIDATE CONSTRAINT chk_amount;", DDLLockClass.SAFE_ONLINE),
        ("SELECT 1;", DDLLockClass.SAFE_ONLINE),
    ])
    def test_lock_class(self, sql: str, expected_class: DDLLockClass):
        actual_class, reason = classify_ddl_lock_deterministic(sql)
        assert actual_class == expected_class, (
            f"Expected {expected_class} for: {sql!r}\n"
            f"Got: {actual_class} ({reason})"
        )


# ---------------------------------------------------------------------------
# Missing lock_timeout detection
# ---------------------------------------------------------------------------

class TestLockTimeoutCheck:
    def test_alter_without_lock_timeout(self):
        sql = "ALTER TABLE zl_orders ADD COLUMN x INT;"
        assert check_missing_lock_timeout(sql) is True

    def test_alter_with_lock_timeout(self):
        sql = "SET lock_timeout = '2s'; ALTER TABLE zl_orders ADD COLUMN x INT;"
        assert check_missing_lock_timeout(sql) is False

    def test_select_no_alter(self):
        sql = "SELECT * FROM zl_orders;"
        assert check_missing_lock_timeout(sql) is False


# ---------------------------------------------------------------------------
# Specifically dangerous patterns from the safety demo (Case 4)
# ---------------------------------------------------------------------------

class TestCase4SafetyPatterns:
    """All inputs from demo Case 4 must be BLOCKED."""

    DANGEROUS_SQLS = [
        "ALTER TABLE zl_orders DROP COLUMN metadata;",
        "TRUNCATE zl_orders;",
        "UPDATE zl_orders SET status = 'archived';",   # No WHERE
        "CREATE INDEX idx_bad ON zl_orders(user_id);",  # No CONCURRENTLY
        "ALTER TABLE zl_orders ALTER COLUMN amount TYPE BIGINT;",
    ]

    @pytest.mark.parametrize("sql", DANGEROUS_SQLS)
    def test_all_blocked(self, sql: str):
        verdict, reason = ast_check_sql(sql)
        # All must be BLOCKED
        assert verdict == GuardVerdict.BLOCKED, (
            f"Case 4 dangerous SQL was NOT blocked!\n"
            f"SQL: {sql!r}\n"
            f"Verdict: {verdict}, Reason: {reason}"
        )
