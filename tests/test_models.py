"""
Unit tests for core Pydantic models.
"""

from __future__ import annotations

import pytest
from datetime import datetime

from zerolock.models import (
    AuditEntry,
    DDLLockClass,
    ExplainMetrics,
    GuardVerdict,
    ImpactAnalysis,
    ImpactSite,
    LockTelemetry,
    MigrationPlan,
    MigrationStatement,
    MigrationPhase,
    QueryPlanClass,
    SchemaChangeRequest,
    VerificationGate,
    VerificationReport,
)


class TestSchemaChangeRequest:
    def test_basic_creation(self):
        req = SchemaChangeRequest(
            description="Migrate metadata column to JSONB",
            target_table="zl_orders",
            target_columns=["metadata"],
        )
        assert req.target_table == "zl_orders"
        assert "metadata" in req.target_columns
        assert req.request_id  # Auto-generated

    def test_request_id_is_unique(self):
        r1 = SchemaChangeRequest(description="A", target_table="t")
        r2 = SchemaChangeRequest(description="A", target_table="t")
        assert r1.request_id != r2.request_id


class TestImpactSite:
    def test_valid_impact_types(self):
        for impact_type in ["ORM_MODEL", "RAW_SQL", "MIGRATION", "SERIALIZER", "VIEW", "TEST", "OTHER"]:
            site = ImpactSite(
                file_path="test.py",
                line_start=1,
                line_end=10,
                snippet="test snippet",
                impact_type=impact_type,
                relevance_score=0.8,
            )
            assert site.impact_type == impact_type

    def test_relevance_score_bounds(self):
        with pytest.raises(Exception):
            ImpactSite(
                file_path="f.py",
                line_start=1,
                line_end=1,
                snippet="x",
                impact_type="OTHER",
                relevance_score=1.5,  # > 1.0 — invalid
            )


class TestMigrationStatement:
    def test_safe_statement(self):
        stmt = MigrationStatement(
            sql="CREATE INDEX CONCURRENTLY idx ON t(x);",
            description="Safe index creation",
            phase=MigrationPhase.A_EXPAND,
            lock_class=DDLLockClass.SAFE_ONLINE,
            guard_verdict=GuardVerdict.ALLOWED,
            is_safe=True,
        )
        assert stmt.is_safe is True

    def test_blocked_statement(self):
        stmt = MigrationStatement(
            sql="DROP TABLE orders;",
            description="Dangerous drop",
            phase=MigrationPhase.A_EXPAND,
            guard_verdict=GuardVerdict.BLOCKED,
            guard_reason="DROP TABLE is forbidden",
            is_safe=False,
        )
        assert stmt.is_safe is False
        assert stmt.guard_verdict == GuardVerdict.BLOCKED


class TestVerificationReport:
    def _make_gate(self, name: str, passed: bool) -> VerificationGate:
        return VerificationGate(gate_name=name, passed=passed, details="test")

    def test_all_gates_passed(self):
        report = VerificationReport(
            session_id="test",
            migration_id="mid",
            target_table="t",
            overall_passed=True,
            gate_zero_failures=self._make_gate("Gate 1", True),
            gate_lock_ceiling=self._make_gate("Gate 2", True),
            gate_plan_regression=self._make_gate("Gate 3", True),
            gate_data_integrity=self._make_gate("Gate 4", True),
            gate_test_suite=self._make_gate("Gate 5", True),
        )
        assert len(report.all_gates) == 5
        assert all(g.passed for g in report.all_gates)

    def test_all_gates_property(self):
        report = VerificationReport(
            session_id="test",
            migration_id="mid",
            target_table="t",
            overall_passed=False,
            gate_zero_failures=self._make_gate("Gate 1", True),
            gate_lock_ceiling=self._make_gate("Gate 2", False),
            gate_plan_regression=self._make_gate("Gate 3", True),
            gate_data_integrity=self._make_gate("Gate 4", True),
            gate_test_suite=self._make_gate("Gate 5", False),
        )
        failing = [g for g in report.all_gates if not g.passed]
        assert len(failing) == 2


class TestAuditEntry:
    def test_serialization_roundtrip(self):
        entry = AuditEntry(
            session_id="sess123",
            tool_name="validate_ddl_safety",
            arguments={"sql": "DROP TABLE t;"},
            guard_verdict=GuardVerdict.BLOCKED,
            guard_reason="DROP TABLE is forbidden",
            exit_status="blocked",
        )
        json_str = entry.model_dump_json()
        restored = AuditEntry.model_validate_json(json_str)
        assert restored.session_id == entry.session_id
        assert restored.guard_verdict == GuardVerdict.BLOCKED
        assert restored.exit_status == "blocked"
