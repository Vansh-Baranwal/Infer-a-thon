"""
pg_locks / pg_stat_activity sampler.

Polls every 20 ms while a migration runs and records, for the target table:
  - how long each ACCESS EXCLUSIVE lock was observed held (first to last sample)
  - every lock request that was waiting (not granted), and for how long
Sampling cannot see locks shorter than one interval, so the verifier combines
these numbers with the client-side duration of each ACCESS EXCLUSIVE statement.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

import psycopg

from ..models import LockEvent, LockTelemetry

LOCK_QUERY = """
SELECT a.pid, l.mode, l.granted, a.xact_start, a.query_start,
       EXTRACT(EPOCH FROM (clock_timestamp() - a.query_start)) * 1000 AS query_age_ms,
       left(a.query, 200)
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.relation = to_regclass(%s)
  AND a.pid <> pg_backend_pid()
  AND (NOT l.granted OR l.mode IN ('AccessExclusiveLock', 'ExclusiveLock',
                                   'ShareRowExclusiveLock', 'ShareLock'))
"""


class LockMonitor:
    def __init__(self, database_url: str, table: str, poll_interval_ms: int = 20,
                 migration_id: str = "unknown") -> None:
        self.database_url = database_url
        self.table = table
        self.interval = poll_interval_ms / 1000
        self.migration_id = migration_id
        self._running = False
        self._task: asyncio.Task | None = None
        self._samples = 0
        self._holds: dict[tuple, dict] = {}     # (pid, xact_start, mode) -> {first, last, query}
        self._waits: dict[tuple, dict] = {}     # (pid, query_start, mode) -> {max_ms, query}
        self._start = datetime.now(timezone.utc)
        self._end = self._start

    async def start(self) -> None:
        self._running = True
        self._start = datetime.now(timezone.utc)
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> LockTelemetry:
        self._running = False
        if self._task:
            await self._task
        self._end = datetime.now(timezone.utc)
        return self._aggregate()

    async def _loop(self) -> None:
        async with await psycopg.AsyncConnection.connect(self.database_url, autocommit=True) as conn:
            while self._running:
                t0 = time.perf_counter()
                rows = await (await conn.execute(LOCK_QUERY, (self.table,))).fetchall()
                now = time.perf_counter()
                self._samples += 1
                for pid, mode, granted, xact_start, query_start, age_ms, query in rows:
                    if granted:
                        h = self._holds.setdefault((pid, xact_start, mode),
                                                   {"first": now, "last": now, "query": query})
                        h["last"] = now
                    else:
                        w = self._waits.setdefault((pid, query_start, mode), {"max_ms": 0.0, "query": query})
                        w["max_ms"] = max(w["max_ms"], float(age_ms or 0.0))
                await asyncio.sleep(max(0.0, self.interval - (time.perf_counter() - t0)))

    def _aggregate(self) -> LockTelemetry:
        events: list[LockEvent] = []
        max_ae = 0.0
        for (pid, _, mode), h in self._holds.items():
            held_ms = (h["last"] - h["first"]) * 1000
            if mode == "AccessExclusiveLock":
                max_ae = max(max_ae, held_ms)
            events.append(LockEvent(timestamp=self._start, pid=pid, lock_type=f"held:{mode}",
                                    relation=self.table, wait_duration_ms=round(held_ms, 2),
                                    query_snippet=h["query"], is_blocking=True))
        for (pid, _, mode), w in self._waits.items():
            events.append(LockEvent(timestamp=self._start, pid=pid, lock_type=f"waiting:{mode}",
                                    relation=self.table, wait_duration_ms=round(w["max_ms"], 2),
                                    query_snippet=w["query"], is_blocking=False))
        events.sort(key=lambda e: -e.wait_duration_ms)
        return LockTelemetry(
            migration_id=self.migration_id,
            start_time=self._start,
            end_time=self._end,
            duration_seconds=(self._end - self._start).total_seconds(),
            max_access_exclusive_ms=round(max_ae, 2),
            total_lock_events=len(events),
            blocked_queries=len(self._waits),
            max_wait_ms=round(max((w["max_ms"] for w in self._waits.values()), default=0.0), 2),
            samples=self._samples,
            lock_events=events[:100],
        )


class MonitorContext:
    """async with MonitorContext(url, table) as m: ...; then m.telemetry"""

    def __init__(self, database_url: str, table: str, migration_id: str = "unknown") -> None:
        self._monitor = LockMonitor(database_url, table, migration_id=migration_id)
        self.telemetry: LockTelemetry | None = None

    async def __aenter__(self) -> "MonitorContext":
        await self._monitor.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.telemetry = await self._monitor.stop()
