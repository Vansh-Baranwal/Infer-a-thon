"""
High-frequency pg_locks & pg_stat_activity sampler.

Polls PostgreSQL every 20ms during migration execution to capture:
- ACCESS EXCLUSIVE lock wait events
- Blocked query durations
- Lock timeout events
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

import psycopg

from ..models import LockEvent, LockTelemetry


LOCK_MONITOR_QUERY = """
SELECT
    l.pid,
    l.locktype,
    l.relation::regclass::text AS relation,
    l.mode,
    l.granted,
    a.query,
    a.state,
    a.wait_event_type,
    a.wait_event,
    EXTRACT(EPOCH FROM (NOW() - a.query_start)) * 1000 AS wait_ms
FROM pg_locks l
JOIN pg_stat_activity a ON l.pid = a.pid
WHERE NOT l.granted
   OR l.mode IN ('AccessExclusiveLock', 'ShareRowExclusiveLock', 'ExclusiveLock')
ORDER BY wait_ms DESC NULLS LAST
LIMIT 50
"""


class LockMonitor:
    """
    Polls pg_locks and pg_stat_activity at high frequency during migrations.

    Captures and aggregates lock wait events for the verification report.
    """

    def __init__(
        self,
        database_url: str,
        poll_interval_ms: int = 20,
        migration_id: str = "unknown",
    ) -> None:
        self.database_url = database_url
        self.poll_interval_ms = poll_interval_ms
        self.migration_id = migration_id
        self._events: list[LockEvent] = []
        self._running = False
        self._start_time: datetime | None = None
        self._end_time: datetime | None = None

    async def start(self) -> None:
        """Start the monitoring loop in the background."""
        self._running = True
        self._start_time = datetime.now(timezone.utc)
        asyncio.create_task(self._monitor_loop())

    async def stop(self) -> LockTelemetry:
        """Stop monitoring and return aggregated telemetry."""
        self._running = False
        self._end_time = datetime.now(timezone.utc)
        await asyncio.sleep(self.poll_interval_ms / 1000 * 2)  # Let last poll finish
        return self._aggregate()

    async def _monitor_loop(self) -> None:
        """Main polling loop."""
        interval = self.poll_interval_ms / 1000
        try:
            async with await psycopg.AsyncConnection.connect(
                self.database_url, autocommit=True
            ) as conn:
                while self._running:
                    t0 = time.perf_counter()
                    try:
                        await self._poll(conn)
                    except Exception:
                        pass
                    elapsed = time.perf_counter() - t0
                    sleep_time = max(0.0, interval - elapsed)
                    await asyncio.sleep(sleep_time)
        except Exception:
            pass

    async def _poll(self, conn: psycopg.AsyncConnection) -> None:
        """Execute one poll and record any lock events."""
        async with conn.cursor() as cur:
            await cur.execute(LOCK_MONITOR_QUERY)
            rows = await cur.fetchall()

        for row in rows:
            (
                pid, locktype, relation, mode, granted,
                query, state, wait_event_type, wait_event, wait_ms
            ) = row

            event = LockEvent(
                timestamp=datetime.now(timezone.utc),
                pid=pid or 0,
                lock_type=mode or locktype or "unknown",
                relation=relation,
                wait_duration_ms=float(wait_ms or 0.0),
                query_snippet=(query or "")[:200],
                is_blocking=not bool(granted),
            )
            self._events.append(event)

    def _aggregate(self) -> LockTelemetry:
        """Compute aggregated metrics from all captured events."""
        if not self._start_time:
            self._start_time = datetime.now(timezone.utc)
        if not self._end_time:
            self._end_time = datetime.now(timezone.utc)

        duration = (self._end_time - self._start_time).total_seconds()

        # Maximum ACCESS EXCLUSIVE lock wait
        ae_events = [
            e for e in self._events
            if "AccessExclusive" in e.lock_type or e.lock_type == "AccessExclusiveLock"
        ]
        max_ae_ms = max((e.wait_duration_ms for e in ae_events), default=0.0)

        blocking_events = [e for e in self._events if e.is_blocking]
        total_events = len(self._events)

        return LockTelemetry(
            migration_id=self.migration_id,
            start_time=self._start_time,
            end_time=self._end_time,
            duration_seconds=duration,
            max_access_exclusive_ms=max_ae_ms,
            total_lock_events=total_events,
            blocked_queries=len(blocking_events),
            lock_timeout_events=sum(
                1 for e in self._events if "timeout" in (e.query_snippet or "").lower()
            ),
            lock_events=self._events[:100],  # Cap at 100 for JSON size
        )

    @property
    def events(self) -> list[LockEvent]:
        return self._events


# ---------------------------------------------------------------------------
# Context manager convenience wrapper
# ---------------------------------------------------------------------------

class MonitorContext:
    """
    Async context manager that starts/stops the lock monitor around a block.

    Usage:
        async with MonitorContext(db_url) as monitor:
            await run_migration()
        telemetry = monitor.telemetry
    """

    def __init__(self, database_url: str, migration_id: str = "unknown") -> None:
        self._monitor = LockMonitor(database_url=database_url, migration_id=migration_id)
        self.telemetry: LockTelemetry | None = None

    async def __aenter__(self) -> "MonitorContext":
        await self._monitor.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.telemetry = await self._monitor.stop()
