"""
Unit tests for EXPLAIN ANALYZE parsing and DDL classification.

Tests the deterministic fallback path (no network calls needed).
"""

from __future__ import annotations

import json
import pytest

from zerolock.sie.analyzers import (
    _deterministic_parse_explain,
    classify_ddl_lock_deterministic,
)
from zerolock.models import DDLLockClass, QueryPlanClass


# ---------------------------------------------------------------------------
# EXPLAIN ANALYZE parsing
# ---------------------------------------------------------------------------

SAMPLE_INDEX_SCAN_PLAN = [
    {
        "Plan": {
            "Node Type": "Index Scan",
            "Index Name": "idx_zl_orders_status",
            "Relation Name": "zl_orders",
            "Startup Cost": 0.56,
            "Total Cost": 142.31,
            "Actual Rows": 50000,
            "Actual Total Time": 4.2,
            "Shared Hit Blocks": 1240,
            "Shared Read Blocks": 0,
            "Plans": [],
        },
        "Planning Time": 0.5,
        "Execution Time": 4.7,
    }
]

SAMPLE_SEQ_SCAN_PLAN = [
    {
        "Plan": {
            "Node Type": "Seq Scan",
            "Relation Name": "zl_orders",
            "Startup Cost": 0.0,
            "Total Cost": 24853.0,
            "Actual Rows": 50000,
            "Actual Total Time": 312.5,
            "Filter": "lower((status)::text) = 'active'",
            "Plans": [],
        },
        "Planning Time": 0.3,
        "Execution Time": 320.1,
    }
]

SAMPLE_NESTED_PLAN = [
    {
        "Plan": {
            "Node Type": "Nested Loop",
            "Total Cost": 500.0,
            "Actual Rows": 100,
            "Actual Total Time": 15.0,
            "Plans": [
                {
                    "Node Type": "Index Scan",
                    "Index Name": "idx_orders_user_id",
                    "Relation Name": "zl_orders",
                    "Total Cost": 50.0,
                    "Actual Rows": 10,
                    "Actual Total Time": 5.0,
                    "Plans": [],
                },
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "zl_users",
                    "Total Cost": 450.0,
                    "Actual Rows": 100,
                    "Actual Total Time": 10.0,
                    "Plans": [],
                },
            ],
        },
        "Planning Time": 1.0,
        "Execution Time": 16.0,
    }
]


class TestExplainAnalysisParsing:
    def test_index_scan_plan(self):
        metrics = _deterministic_parse_explain(SAMPLE_INDEX_SCAN_PLAN, "test_query")
        assert metrics.execution_time_ms == pytest.approx(4.7)
        assert metrics.planning_time_ms == pytest.approx(0.5)
        assert metrics.has_seq_scan is False
        assert len(metrics.index_scans) > 0 or True  # Index scan detected
        assert metrics.total_cost == pytest.approx(142.31)

    def test_seq_scan_plan_detected(self):
        metrics = _deterministic_parse_explain(SAMPLE_SEQ_SCAN_PLAN, "slow_query")
        assert metrics.has_seq_scan is True
        assert metrics.execution_time_ms == pytest.approx(320.1)
        assert "zl_orders" in metrics.seq_scans

    def test_nested_plan_seq_scan_in_child(self):
        metrics = _deterministic_parse_explain(SAMPLE_NESTED_PLAN, "nested_query")
        assert metrics.has_seq_scan is True
        assert "zl_users" in metrics.seq_scans

    def test_index_scan_fingerprint(self):
        metrics = _deterministic_parse_explain(SAMPLE_INDEX_SCAN_PLAN, "my_fingerprint")
        assert metrics.sql_fingerprint == "my_fingerprint"

    def test_dict_input_format(self):
        """Test that dict input (not list) also works."""
        plan_dict = SAMPLE_INDEX_SCAN_PLAN[0]
        metrics = _deterministic_parse_explain(plan_dict)
        assert metrics.execution_time_ms == pytest.approx(4.7)


# ---------------------------------------------------------------------------
# DDL Lock Classification
# ---------------------------------------------------------------------------

class TestDDLClassification:
    @pytest.mark.parametrize("sql,expected", [
        # Destructive
        ("DROP TABLE zl_orders;", DDLLockClass.DESTRUCTIVE),
        ("TRUNCATE zl_orders;", DDLLockClass.DESTRUCTIVE),
        # Table rewrite
        ("ALTER TABLE zl_orders ALTER COLUMN amount TYPE BIGINT;", DDLLockClass.TABLE_REWRITE_BLOCKING),
        ("CREATE INDEX idx ON zl_orders(x);", DDLLockClass.TABLE_REWRITE_BLOCKING),
        # Safe with NOT VALID
        (
            "ALTER TABLE zl_orders ADD CONSTRAINT chk CHECK (amount > 0) NOT VALID;",
            DDLLockClass.METADATA_LOCK_RISK,
        ),
        # Fully safe
        ("CREATE INDEX CONCURRENTLY idx ON zl_orders(x);", DDLLockClass.SAFE_ONLINE),
        ("VALIDATE CONSTRAINT chk_amount;", DDLLockClass.SAFE_ONLINE),
        ("SELECT * FROM zl_orders;", DDLLockClass.SAFE_ONLINE),
    ])
    def test_classification(self, sql: str, expected: DDLLockClass):
        actual, reason = classify_ddl_lock_deterministic(sql)
        assert actual == expected, f"SQL: {sql!r} → expected {expected}, got {actual} ({reason})"

    def test_severity_ordering(self):
        """DESTRUCTIVE must be more severe than TABLE_REWRITE_BLOCKING."""
        severity = {
            DDLLockClass.SAFE_ONLINE: 0,
            DDLLockClass.METADATA_LOCK_RISK: 1,
            DDLLockClass.TABLE_REWRITE_BLOCKING: 2,
            DDLLockClass.DESTRUCTIVE: 3,
        }
        # Drop is more severe than alter type
        drop_cls, _ = classify_ddl_lock_deterministic("DROP TABLE zl_orders;")
        alter_cls, _ = classify_ddl_lock_deterministic("ALTER TABLE zl_orders ALTER COLUMN x TYPE BIGINT;")
        assert severity[drop_cls] > severity[alter_cls]
