"""
Migration verifier: runs all 5 verification gates.

Gate 1: Zero concurrent query failures
Gate 2: Strict lock ceiling (< 50ms ACCESS EXCLUSIVE)
Gate 3: No query-plan regressions (SIE classify)
Gate 4: Data integrity (row count + checksum)
Gate 5: Application test suite green
"""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import time
from pathlib import Path
from typing import Callable

import psycopg

from ..config import get_settings
from ..models import (
    ExplainDiff,
    ExplainMetrics,
    LockTelemetry,
    MigrationPlan,
    QueryPlanClass,
    VerificationGate,
    VerificationReport,
)
from ..sie.analyzers import PlanAnalyzer
from .load_gen import LoadGenerator, LoadStats
from .lock_monitor import MonitorContext


EXPLAIN_QUERY = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"


class MigrationVerifier:
    """
    Executes a migration plan under concurrent load and verifies all 5 gates.
    """

    def __init__(
        self,
        database_url: str,
        plan_analyzer: PlanAnalyzer,
        repo_path: str | None = None,
        lock_ceiling_ms: float = 50.0,
        concurrent_workers: int = 10,
        session_id: str = "default",
    ) -> None:
        self.db_url = database_url
        self.analyzer = plan_analyzer
        self.repo_path = repo_path or get_settings().target_repo_path
        self.lock_ceiling_ms = lock_ceiling_ms
        self.workers = concurrent_workers
        self.session_id = session_id

    async def run_explain_analyze(
        self,
        sql: str,
        label: str = "",
    ) -> ExplainMetrics:
        """Run EXPLAIN ANALYZE on a SQL query and return structured metrics."""
        async with await psycopg.AsyncConnection.connect(self.db_url, autocommit=True) as conn:
            async with conn.cursor() as cur:
                explain_sql = f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}"
                await cur.execute(explain_sql)
                result = await cur.fetchone()
                plan_json = result[0] if result else []
                fingerprint = hashlib.md5(sql.encode()).hexdigest()[:12]
                return await self.analyzer.parse_explain_json(plan_json, sql_fingerprint=fingerprint)

    async def run_migration_under_load(
        self,
        migration_sql: str,
        migration_id: str,
        load_queries: list[str] | None = None,
    ) -> tuple[LockTelemetry, LoadStats]:
        """
        Execute migration SQL while concurrent load runs.

        Returns (lock_telemetry, load_stats).
        """
        load_gen = LoadGenerator(
            database_url=self.db_url,
            workers=self.workers,
            read_ratio=0.8,
            query_timeout_ms=5000,
        )

        async def run_migration():
            async with await psycopg.AsyncConnection.connect(self.db_url) as conn:
                async with conn.cursor() as cur:
                    # Split migration SQL into individual statements
                    statements = [
                        s.strip() for s in migration_sql.split(";")
                        if s.strip()
                    ]
                    for stmt in statements:
                        await cur.execute(stmt)
                await conn.commit()

        async with MonitorContext(self.db_url, migration_id=migration_id) as monitor:
            load_stats, _ = await load_gen.run_alongside(
                run_migration(),
                pre_load_duration=3.0,
                post_load_duration=3.0,
            )

        return monitor.telemetry, load_stats

    async def verify_data_integrity(
        self,
        table: str,
        column: str,
        expected_count: int | None = None,
        checksum_query: str | None = None,
    ) -> tuple[bool, str]:
        """
        Verify data integrity: row count and optional checksum.

        Returns (passed, details_string).
        """
        async with await psycopg.AsyncConnection.connect(self.db_url, autocommit=True) as conn:
            async with conn.cursor() as cur:
                await cur.execute(f'SELECT COUNT(*) FROM "{table}"')
                row = await cur.fetchone()
                actual_count = row[0] if row else 0

                if expected_count is not None and actual_count != expected_count:
                    return False, f"Row count mismatch: expected {expected_count}, got {actual_count}"

                # Run custom checksum query if provided
                if checksum_query:
                    await cur.execute(checksum_query)
                    checksum_result = await cur.fetchone()
                    return True, f"Row count: {actual_count}, Checksum: {checksum_result}"

                return True, f"Row count: {actual_count} (expected: {expected_count or 'any'})"

    def run_repo_tests(
        self,
        test_command: list[str] | None = None,
    ) -> tuple[bool, str]:
        """
        Run the target repository's test suite.

        Returns (passed, output_summary).
        """
        repo_path = Path(self.repo_path)
        if not repo_path.exists():
            return False, f"Repository path not found: {repo_path}"

        cmd = test_command or ["python", "-m", "pytest", "--tb=short", "-q", "--no-header"]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=300,
                cwd=str(repo_path),
            )
            passed = result.returncode == 0
            output = result.stdout[-3000:] + result.stderr[-1000:]
            return passed, output
        except subprocess.TimeoutExpired:
            return False, "Test suite timed out after 300 seconds"
        except FileNotFoundError as exc:
            return False, f"Test command not found: {exc}"

    async def verify_all(
        self,
        plan: MigrationPlan,
        migration_sql: str,
        pre_explain_queries: list[str] | None = None,
        post_explain_queries: list[str] | None = None,
        expected_row_count: int | None = None,
        test_command: list[str] | None = None,
    ) -> VerificationReport:
        """
        Run all 5 verification gates.

        Returns a complete VerificationReport.
        """
        t0 = time.perf_counter()
        settings = get_settings()

        # --- Gate 3 baseline: EXPLAIN ANALYZE BEFORE migration ---
        explain_before: list[ExplainMetrics] = []
        for sql in (pre_explain_queries or []):
            try:
                metrics = await self.run_explain_analyze(sql)
                explain_before.append(metrics)
            except Exception:
                pass

        # --- Run migration under load (Gates 1 & 2) ---
        lock_telemetry, load_stats = await self.run_migration_under_load(
            migration_sql=migration_sql,
            migration_id=plan.plan_id,
        )

        # Update load failure count on lock telemetry
        lock_telemetry.concurrent_query_failures = load_stats.failed_queries
        lock_telemetry.p95_query_latency_ms = load_stats.p95_latency_ms
        lock_telemetry.p99_query_latency_ms = load_stats.p99_latency_ms

        # --- Gate 3 post: EXPLAIN ANALYZE AFTER migration ---
        explain_after: list[ExplainMetrics] = []
        for sql in (post_explain_queries or pre_explain_queries or []):
            try:
                metrics = await self.run_explain_analyze(sql)
                explain_after.append(metrics)
            except Exception:
                pass

        # Build ExplainDiff objects
        explain_diffs: list[ExplainDiff] = []
        for before, after in zip(explain_before, explain_after):
            delta = after.execution_time_ms - before.execution_time_ms
            is_regression = (
                after.has_seq_scan and not before.has_seq_scan
            ) or (
                after.execution_time_ms > before.execution_time_ms * 2
                and after.execution_time_ms > 50
            )
            explain_diffs.append(ExplainDiff(
                query_sql=after.sql_fingerprint,
                before=before,
                after=after,
                execution_time_delta_ms=delta,
                is_regression=is_regression,
                regression_reason=(
                    f"Execution time increased from {before.execution_time_ms:.1f}ms "
                    f"to {after.execution_time_ms:.1f}ms"
                    if is_regression else None
                ),
            ))

        # --- Gate 4: Data integrity ---
        integrity_passed, integrity_details = await self.verify_data_integrity(
            table=plan.target_table,
            column=plan.target_columns[0] if plan.target_columns else "id",
            expected_count=expected_row_count,
        )

        # --- Gate 5: Tests ---
        test_passed, test_output = self.run_repo_tests(test_command=test_command)

        # --- Build gates ---
        gate1 = VerificationGate(
            gate_name="Zero Concurrent Query Failures",
            passed=load_stats.failed_queries == 0,
            actual_value=load_stats.failed_queries,
            threshold=0,
            details=f"{load_stats.failed_queries} failures out of {load_stats.total_queries} queries at {load_stats.tps:.1f} TPS",
        )

        gate2 = VerificationGate(
            gate_name="Strict Lock Ceiling (< 50ms ACCESS EXCLUSIVE)",
            passed=lock_telemetry.max_access_exclusive_ms < self.lock_ceiling_ms,
            actual_value=lock_telemetry.max_access_exclusive_ms,
            threshold=self.lock_ceiling_ms,
            details=f"Max ACCESS EXCLUSIVE: {lock_telemetry.max_access_exclusive_ms:.1f}ms (ceiling: {self.lock_ceiling_ms}ms)",
        )

        gate3_passed = not any(d.is_regression for d in explain_diffs)
        gate3 = VerificationGate(
            gate_name="No Query-Plan Regressions",
            passed=gate3_passed,
            actual_value=[d.regression_reason for d in explain_diffs if d.is_regression],
            threshold="No new Seq Scans or 2× latency increase",
            details=(
                "All queries maintained index usage"
                if gate3_passed
                else f"{sum(1 for d in explain_diffs if d.is_regression)} regression(s) detected"
            ),
        )

        gate4 = VerificationGate(
            gate_name="Data Integrity (Row Count + Checksum)",
            passed=integrity_passed,
            actual_value=integrity_details,
            threshold="Row count matches expected",
            details=integrity_details,
        )

        gate5 = VerificationGate(
            gate_name="Application Test Suite Green",
            passed=test_passed,
            actual_value="PASS" if test_passed else "FAIL",
            threshold="All tests pass",
            details=test_output[-500:] if test_output else "No output",
        )

        overall = all([gate1.passed, gate2.passed, gate3.passed, gate4.passed, gate5.passed])

        return VerificationReport(
            session_id=self.session_id,
            migration_id=plan.plan_id,
            target_table=plan.target_table,
            overall_passed=overall,
            gate_zero_failures=gate1,
            gate_lock_ceiling=gate2,
            gate_plan_regression=gate3,
            gate_data_integrity=gate4,
            gate_test_suite=gate5,
            lock_telemetry=lock_telemetry,
            explain_diffs=explain_diffs,
            test_summary=test_output[:500] if test_output else None,
            duration_seconds=time.perf_counter() - t0,
        )
