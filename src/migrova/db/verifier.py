"""
Five-gate verification, all from live execution on the sandbox database.

Gate 1  Zero concurrent query failures   load generator, 1000 ms per-query SLO
Gate 2  ACCESS EXCLUSIVE < 50 ms           max(client-timed AE statements, pg_locks-sampled AE hold)
Gate 3  No query-plan regressions          EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) before vs. after;
                                           cases that expect a fix must lose the Seq Scan and speed up
Gate 4  Data integrity                     checksum of pre-existing cold rows unchanged, no rows lost,
                                           and every request-specific integrity query returns 0
Gate 5  Target repo tests green            NetBox's own test suite on the patched code
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

import psycopg

from ..config import get_settings
from ..models import (
    ExplainDiff,
    ExplainMetrics,
    MigrationPhase,
    MigrationPlan,
    SchemaChangeRequest,
    VerificationGate,
    VerificationReport,
)
from ..sie.analyzers import PlanAnalyzer
from .executor import ExecutionLog, MigrationExecutor
from .load_gen import LoadGenerator
from .lock_monitor import MonitorContext
from .seeder import HOT_ROW_MAX

ROOT = Path(__file__).resolve().parents[3]
CHECKSUM_COLUMNS = "id, address, status, role, dns_name, description, custom_field_data, vrf_id, tenant_id"


def netbox_env() -> dict[str, str]:
    """Environment for NetBox manage.py: process env plus DATABASE_* and NETBOX_SECRET_KEY from .env."""
    env = dict(os.environ)
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^([A-Z_][A-Z0-9_]*)=([^#\s]*)", line.strip())
            if m and (m.group(1).startswith("DATABASE_") or m.group(1) == "NETBOX_SECRET_KEY"):
                env.setdefault(m.group(1), m.group(2))
    return env


def run_netbox_tests(test_command: list[str], timeout: int = 1200) -> tuple[bool, str, dict]:
    """Run NetBox's manage.py with the isolated venv. Returns (passed, tail_output, summary)."""
    settings = get_settings()
    repo = (ROOT / settings.target_repo_path).resolve()
    python = ROOT / ".workspace" / "netbox_venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    cmd = [str(python), "manage.py", *test_command]
    t0 = time.perf_counter()
    try:
        r = subprocess.run(cmd, cwd=repo / "netbox", env=netbox_env(), capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"tests timed out after {timeout}s", {"seconds": timeout}
    out = (r.stdout + "\n" + r.stderr)
    ran = re.search(r"Ran (\d+) tests? in ([\d.]+)s", out)
    failures = re.search(r"FAILED \(([^)]*)\)", out)
    summary = {
        "command": " ".join(test_command),
        "tests_run": int(ran.group(1)) if ran else 0,
        "result": "OK" if r.returncode == 0 else (f"FAILED ({failures.group(1)})" if failures else "ERROR"),
        "seconds": round(time.perf_counter() - t0, 1),
    }
    return r.returncode == 0 and summary["tests_run"] > 0, out[-3000:], summary


class MigrationVerifier:
    def __init__(self, database_url: str, plan_analyzer: PlanAnalyzer, repo_path: str | None = None,
                 lock_ceiling_ms: float = 50.0, concurrent_workers: int = 8, session_id: str = "default") -> None:
        self.db_url = database_url
        self.analyzer = plan_analyzer
        self.lock_ceiling_ms = lock_ceiling_ms
        self.workers = concurrent_workers
        self.session_id = session_id
        self.last_execution: ExecutionLog | None = None

    # -- EXPLAIN -------------------------------------------------------------------

    async def run_explain_analyze(self, sql: str) -> ExplainMetrics:
        async with await psycopg.AsyncConnection.connect(self.db_url, autocommit=True) as conn:
            await conn.execute(sql)  # warm the cache so before/after compare plans, not disk reads
            row = await (await conn.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}")).fetchone()
        fp = hashlib.md5(sql.encode()).hexdigest()[:12]
        metrics = await self.analyzer.parse_explain_json(row[0], sql_fingerprint=fp)
        return metrics

    # -- integrity -----------------------------------------------------------------

    def _integrity_snapshot(self, table: str, max_id: int) -> dict:
        with psycopg.connect(self.db_url, autocommit=True) as conn:
            row = conn.execute(
                f"SELECT count(*), sum(hashtextextended(concat_ws('|', {CHECKSUM_COLUMNS}), 0))::text "
                f"FROM {table} WHERE id > %s AND id <= %s", (HOT_ROW_MAX, max_id)).fetchone()
            total = conn.execute(f"SELECT count(*) FROM {table} WHERE id <= %s", (max_id,)).fetchone()[0]
        return {"cold_rows": row[0], "cold_checksum": row[1], "rows_le_start_max_id": total}

    def _run_integrity_checks(self, checks: list[dict]) -> list[dict]:
        results = []
        with psycopg.connect(self.db_url, autocommit=True) as conn:
            for chk in checks:
                try:
                    value = conn.execute(chk["sql"]).fetchone()[0]
                    results.append({"name": chk["name"], "value": value, "ok": value == 0})
                except Exception as exc:
                    results.append({"name": chk["name"], "value": None, "ok": False,
                                    "error": str(exc).splitlines()[0][:200]})
        return results

    # -- main ----------------------------------------------------------------------

    async def verify(self, plan: MigrationPlan, request: SchemaChangeRequest,
                     baseline_explain: list[ExplainMetrics] | None = None) -> VerificationReport:
        t0 = time.perf_counter()
        table = request.target_table
        with psycopg.connect(self.db_url, autocommit=True) as conn:
            start_max_id = conn.execute(f"SELECT max(id) FROM {table}").fetchone()[0]
        before_integrity = self._integrity_snapshot(table, start_max_id)

        if baseline_explain is None:
            baseline_explain = [await self.run_explain_analyze(q) for q in request.explain_queries]

        settings = get_settings()
        executor = MigrationExecutor(self.db_url, lock_timeout_ms=settings.migration_lock_timeout_ms)
        by_phase = {p: [s for s in plan.statements if s.phase == p] for p in MigrationPhase}

        async def migrate() -> ExecutionLog:
            log = ExecutionLog()
            await executor.run_statements([(p.value, s.sql) for p in (MigrationPhase.A_EXPAND,
                                           MigrationPhase.B_DUAL_WRITE) for s in by_phase[p]], log)
            if log.ok and plan.backfill_script:
                await executor.run_backfill(table, plan.backfill_script.sql_template,
                                            plan.backfill_script.batch_size, plan.backfill_script.sleep_seconds, log)
            if log.ok:
                await executor.run_statements([(MigrationPhase.D_VALIDATE_SWITCH.value, s.sql)
                                               for s in by_phase[MigrationPhase.D_VALIDATE_SWITCH]], log)
            return log

        load = LoadGenerator(self.db_url, workers=self.workers, query_timeout_ms=1000)
        async with MonitorContext(self.db_url, table, migration_id=plan.plan_id) as mon:
            stats, log = await load.run_alongside(migrate(), pre_load_duration=3.0, post_load_duration=3.0)
        self.last_execution = log
        telemetry = mon.telemetry
        telemetry.max_ae_statement_ms = round(log.max_access_exclusive_ms, 2)
        telemetry.concurrent_query_failures = stats.failed_queries
        telemetry.p95_query_latency_ms = round(stats.p95_latency_ms, 2)
        telemetry.p99_query_latency_ms = round(stats.p99_latency_ms, 2)
        telemetry.load_summary = stats.summary()

        after_explain = [await self.run_explain_analyze(q) for q in request.explain_queries]
        diffs = []
        for sql, before, after in zip(request.explain_queries, baseline_explain, after_explain):
            new_seq = table in after.seq_scans and table not in before.seq_scans
            slower = after.execution_time_ms > 2 * before.execution_time_ms and after.execution_time_ms > 5.0
            reasons = []
            if new_seq:
                reasons.append(f"new Seq Scan on {table}")
            if slower:
                reasons.append(f"{before.execution_time_ms:.2f} ms -> {after.execution_time_ms:.2f} ms")
            if request.expect_plan_improvement:
                speedup = before.execution_time_ms / max(after.execution_time_ms, 1e-3)
                if after.has_seq_scan:
                    reasons.append("fix expected but plan still has a Seq Scan")
                if speedup < request.min_speedup:
                    reasons.append(f"speedup {speedup:.1f}x below required {request.min_speedup:.0f}x")
            diffs.append(ExplainDiff(query_sql=sql, before=before, after=after,
                                     execution_time_delta_ms=after.execution_time_ms - before.execution_time_ms,
                                     is_regression=bool(reasons), regression_reason="; ".join(reasons) or None))

        after_integrity = self._integrity_snapshot(table, start_max_id)
        checks = self._run_integrity_checks(request.integrity_checks)
        integrity_ok = (log.ok and before_integrity == after_integrity and all(c["ok"] for c in checks))

        if log.ok:
            tests_ok, test_tail, test_summary = run_netbox_tests(request.test_command) if request.test_command \
                else (False, "no test command configured", {})
        else:
            tests_ok, test_tail, test_summary = False, "skipped: migration did not complete", {}

        ae_ms = max(telemetry.max_access_exclusive_ms, telemetry.max_ae_statement_ms)
        gates = dict(
            gate_zero_failures=VerificationGate(
                gate_name="1. Zero concurrent query failures", passed=log.ok and stats.failed_queries == 0,
                actual_value=stats.failed_queries, threshold=0,
                details=f"{stats.failed_queries} failed of {stats.total_queries} at {stats.tps:.0f} q/s, "
                        f"p95 {stats.p95_latency_ms:.1f} ms, max {stats.max_latency_ms:.1f} ms"
                        + ("" if log.ok else f"; migration error: {log.error}")),
            gate_lock_ceiling=VerificationGate(
                gate_name="2. ACCESS EXCLUSIVE < 50 ms", passed=log.ok and ae_ms < self.lock_ceiling_ms,
                actual_value=round(ae_ms, 2), threshold=self.lock_ceiling_ms,
                details=f"max AE {ae_ms:.1f} ms (statement {telemetry.max_ae_statement_ms:.1f}, "
                        f"sampled {telemetry.max_access_exclusive_ms:.1f}); lock_timeout "
                        f"{settings.migration_lock_timeout_ms} ms; {telemetry.blocked_queries} lock waits, "
                        f"longest {telemetry.max_wait_ms:.1f} ms"),
            gate_plan_regression=VerificationGate(
                gate_name="3. No query-plan regressions", passed=log.ok and not any(d.is_regression for d in diffs),
                actual_value=[d.regression_reason for d in diffs if d.is_regression],
                threshold="no new Seq Scan, no 2x slowdown" + ("; Seq Scan removed and >=10x faster"
                                                                 if request.expect_plan_improvement else ""),
                details="; ".join(f"{d.before.execution_time_ms:.2f}->{d.after.execution_time_ms:.2f} ms "
                                  f"({'Seq Scan' if d.after.has_seq_scan else 'index'})" for d in diffs)),
            gate_data_integrity=VerificationGate(
                gate_name="4. Data integrity", passed=integrity_ok,
                actual_value={"before": before_integrity, "after": after_integrity, "checks": checks},
                threshold="cold-row checksum unchanged, no rows lost, request checks return 0",
                details=f"cold rows {after_integrity['cold_rows']:,} checksum "
                        f"{'match' if before_integrity == after_integrity else 'MISMATCH'}; "
                        + ", ".join(f"{c['name'][:40]}={c['value']}" for c in checks)),
            gate_test_suite=VerificationGate(
                gate_name="5. NetBox test suite green", passed=tests_ok, actual_value=test_summary,
                threshold="all tests pass",
                details=f"{test_summary.get('tests_run', 0)} tests: {test_summary.get('result', test_tail[:80])}"),
        )
        return VerificationReport(
            session_id=self.session_id, migration_id=plan.plan_id, target_table=table,
            overall_passed=all(g.passed for g in gates.values()), lock_telemetry=telemetry,
            explain_diffs=diffs, test_summary=test_tail[-1500:], duration_seconds=time.perf_counter() - t0,
            execution_log=log.to_dict(), **gates,
        )
