"""
Executes migration SQL the way a zero-downtime migration must run:

  - autocommit: every statement is its own transaction, so a lock taken by one
    statement is released as soon as it finishes (and CREATE INDEX CONCURRENTLY works)
  - session lock_timeout / statement_timeout on the migration connection
  - retry with backoff when a DDL statement hits lock_timeout
  - client-side timing of every statement that takes ACCESS EXCLUSIVE
  - keyset-paginated backfill, one committed transaction per batch
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any

import psycopg

LOCK_RETRIES = 5


def split_sql(script: str) -> list[str]:
    """Split a SQL script on top-level semicolons, respecting quotes, $$ bodies and comments."""
    out: list[str] = []
    buf: list[str] = []
    i, n = 0, len(script)
    dollar: str | None = None
    while i < n:
        ch = script[i]
        if dollar:
            if script.startswith(dollar, i):
                buf.append(dollar)
                i += len(dollar)
                dollar = None
                continue
            buf.append(ch)
            i += 1
            continue
        if ch == "$":
            m = re.match(r"\$[A-Za-z_]*\$", script[i:])
            if m:
                dollar = m.group(0)
                buf.append(dollar)
                i += len(dollar)
                continue
        if ch == "'":
            j = i + 1
            while j < n:
                if script[j] == "'" and (j + 1 >= n or script[j + 1] != "'"):
                    break
                j += 2 if script[j] == "'" else 1
            buf.append(script[i:j + 1])
            i = j + 1
            continue
        if script.startswith("--", i):
            j = script.find("\n", i)
            i = n if j == -1 else j + 1
            continue
        if script.startswith("/*", i):
            j = script.find("*/", i + 2)
            i = n if j == -1 else j + 2
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def lock_mode_for(sql: str) -> str:
    """The table lock PostgreSQL takes for a statement (documented lock levels)."""
    s = re.sub(r"\s+", " ", sql.strip().upper())
    if s.startswith("DO "):
        # Conservative: report the strongest lock any DDL inside the block can take.
        if re.search(r"\bALTER TABLE\b(?!.*VALIDATE CONSTRAINT)|\bDROP TABLE\b|\bTRUNCATE\b", s):
            return "AccessExclusiveLock"
        if re.search(r"\bCREATE (OR REPLACE )?TRIGGER\b|\bDROP TRIGGER\b", s):
            return "ShareRowExclusiveLock"
        return "none"
    if s.startswith("CREATE INDEX CONCURRENTLY") or s.startswith("CREATE UNIQUE INDEX CONCURRENTLY") \
            or s.startswith("DROP INDEX CONCURRENTLY"):
        return "ShareUpdateExclusiveLock"
    if s.startswith("CREATE INDEX") or s.startswith("CREATE UNIQUE INDEX"):
        return "ShareLock"
    if s.startswith("ALTER TABLE") and " VALIDATE CONSTRAINT " in s:
        return "ShareUpdateExclusiveLock"
    if s.startswith("ALTER TABLE") and " FOREIGN KEY " in s:
        return "ShareRowExclusiveLock"
    if s.startswith(("ALTER TABLE", "DROP TABLE", "TRUNCATE", "LOCK TABLE")):
        return "AccessExclusiveLock"
    if s.startswith(("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER", "DROP TRIGGER")):
        return "ShareRowExclusiveLock"
    if s.startswith(("UPDATE", "INSERT", "DELETE")):
        return "RowExclusiveLock"
    return "none"


@dataclass
class StatementResult:
    sql: str
    phase: str
    lock_mode: str
    duration_ms: float
    retries: int = 0
    ok: bool = True
    error: str | None = None


@dataclass
class ExecutionLog:
    statements: list[StatementResult] = field(default_factory=list)
    backfill_batches: int = 0
    backfill_rows: int = 0
    backfill_seconds: float = 0.0
    ok: bool = True
    error: str | None = None

    @property
    def max_access_exclusive_ms(self) -> float:
        return max((s.duration_ms for s in self.statements if s.lock_mode == "AccessExclusiveLock"), default=0.0)

    @property
    def max_write_blocking_ms(self) -> float:
        blocking = {"AccessExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock"}
        return max((s.duration_ms for s in self.statements if s.lock_mode in blocking), default=0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "error": self.error,
            "max_access_exclusive_ms": round(self.max_access_exclusive_ms, 2),
            "max_write_blocking_ms": round(self.max_write_blocking_ms, 2),
            "backfill": {"batches": self.backfill_batches, "rows": self.backfill_rows,
                         "seconds": round(self.backfill_seconds, 2)},
            "statements": [s.__dict__ for s in self.statements],
        }


SKIP_RE = re.compile(r"^(BEGIN|COMMIT|ROLLBACK|START TRANSACTION|END)\b", re.IGNORECASE)


class MigrationExecutor:
    def __init__(self, database_url: str, lock_timeout_ms: int | None = 2000,
                 statement_timeout_ms: int = 120_000) -> None:
        self.database_url = database_url
        self.lock_timeout_ms = lock_timeout_ms
        self.statement_timeout_ms = statement_timeout_ms

    async def _connect(self) -> psycopg.AsyncConnection:
        conn = await psycopg.AsyncConnection.connect(self.database_url, autocommit=True)
        lt = f"{self.lock_timeout_ms}ms" if self.lock_timeout_ms else "0"
        await conn.execute(f"SET lock_timeout = '{lt}'")
        await conn.execute(f"SET statement_timeout = '{self.statement_timeout_ms}ms'")
        return conn

    async def run_statements(self, items: list[tuple[str, str]], log: ExecutionLog | None = None) -> ExecutionLog:
        """items: [(phase, sql_script)]. Each script may contain several statements."""
        log = log or ExecutionLog()
        async with await self._connect() as conn:
            for phase, script in items:
                for sql in split_sql(script):
                    if SKIP_RE.match(sql):
                        continue
                    res = await self._run_one(conn, phase, sql)
                    log.statements.append(res)
                    if not res.ok:
                        log.ok = False
                        log.error = f"{phase}: {res.error}"
                        return log
        return log

    async def _run_one(self, conn: psycopg.AsyncConnection, phase: str, sql: str) -> StatementResult:
        mode = lock_mode_for(sql)
        retries = 0
        while True:
            t0 = time.perf_counter()
            try:
                await conn.execute(sql)
                return StatementResult(sql, phase, mode, (time.perf_counter() - t0) * 1000, retries)
            except psycopg.errors.LockNotAvailable as exc:
                if retries >= LOCK_RETRIES:
                    return StatementResult(sql, phase, mode, (time.perf_counter() - t0) * 1000, retries,
                                           False, f"lock_timeout after {retries} retries: {exc}")
                retries += 1
                await asyncio.sleep(0.25 * 2 ** retries)
            except Exception as exc:
                return StatementResult(sql, phase, mode, (time.perf_counter() - t0) * 1000, retries,
                                       False, f"{type(exc).__name__}: {str(exc).strip()[:400]}")

    async def run_backfill(self, table: str, sql_template: str, batch_size: int = 5000,
                           sleep_s: float = 0.05, log: ExecutionLog | None = None) -> ExecutionLog:
        """Run an idempotent keyset backfill. Template placeholders: :last_id and :batch_size."""
        log = log or ExecutionLog()
        # Cast explicitly: psycopg sends small Python ints as smallint, and
        # smallint + smallint overflows once ids pass 32,767.
        sql = (sql_template.strip().rstrip(";")
               .replace(":last_id", "%(last_id)s::bigint").replace(":batch_size", "%(batch_size)s::bigint"))
        t0 = time.perf_counter()
        async with await self._connect() as conn:
            lo, hi = await (await conn.execute(f"SELECT min(id), max(id) FROM {table}")).fetchone()
            last = (lo or 1) - 1
            while hi is not None and last < hi:
                try:
                    cur = await conn.execute(sql, {"last_id": last, "batch_size": batch_size})
                    log.backfill_rows += max(cur.rowcount, 0)
                    log.backfill_batches += 1
                except psycopg.errors.LockNotAvailable:
                    await asyncio.sleep(0.5)
                    continue
                except Exception as exc:
                    log.ok = False
                    log.error = f"backfill batch after id {last}: {type(exc).__name__}: {str(exc)[:300]}"
                    break
                last += batch_size
                if sleep_s:
                    await asyncio.sleep(sleep_s)
        log.backfill_seconds = time.perf_counter() - t0
        return log
