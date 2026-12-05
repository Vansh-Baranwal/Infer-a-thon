"""
Async concurrent read/write traffic generator.

Simulates production-like load against the PostgreSQL database while
migrations are running. Tracks query failures and latency for verification.
"""

from __future__ import annotations

import asyncio
import random
import statistics
import time
from dataclasses import dataclass, field
from typing import Callable

import psycopg
from psycopg_pool import AsyncConnectionPool


@dataclass
class LoadStats:
    """Collected statistics from a load generation run."""
    total_queries: int = 0
    successful_queries: int = 0
    failed_queries: int = 0
    timeout_errors: int = 0
    lock_timeout_errors: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    start_time: float = field(default_factory=time.perf_counter)
    end_time: float = 0.0

    @property
    def duration_seconds(self) -> float:
        return self.end_time - self.start_time

    @property
    def tps(self) -> float:
        if self.duration_seconds <= 0:
            return 0.0
        return self.total_queries / self.duration_seconds

    @property
    def error_rate(self) -> float:
        if self.total_queries == 0:
            return 0.0
        return self.failed_queries / self.total_queries

    @property
    def p95_latency_ms(self) -> float:
        if not self.latencies_ms:
            return 0.0
        sorted_lats = sorted(self.latencies_ms)
        idx = int(len(sorted_lats) * 0.95)
        return sorted_lats[min(idx, len(sorted_lats) - 1)]

    @property
    def p99_latency_ms(self) -> float:
        if not self.latencies_ms:
            return 0.0
        sorted_lats = sorted(self.latencies_ms)
        idx = int(len(sorted_lats) * 0.99)
        return sorted_lats[min(idx, len(sorted_lats) - 1)]

    @property
    def avg_latency_ms(self) -> float:
        return statistics.mean(self.latencies_ms) if self.latencies_ms else 0.0


# ---------------------------------------------------------------------------
# Query templates for mixed read/write workload
# ---------------------------------------------------------------------------

READ_QUERIES = [
    "SELECT id, user_id, status, amount FROM migrova_orders WHERE status = %s LIMIT 100",
    "SELECT id, user_id, status, amount FROM migrova_orders WHERE user_id = %s LIMIT 50",
    "SELECT COUNT(*) FROM migrova_orders WHERE created_at > NOW() - INTERVAL '30 days'",
    "SELECT status, COUNT(*), AVG(amount) FROM migrova_orders GROUP BY status",
    "SELECT id, amount, currency FROM migrova_orders WHERE id = %s",
]

WRITE_QUERIES = [
    (
        "INSERT INTO migrova_orders (user_id, status, metadata, amount, currency) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id",
        lambda: (
            random.randint(1, 100_000),
            random.choice(["pending", "active"]),
            f"meta-{random.randint(1, 1000000)}",
            round(random.uniform(1.0, 9999.99), 2),
            random.choice(["USD", "EUR"]),
        ),
    ),
    (
        "UPDATE migrova_orders SET status = %s, updated_at = NOW() WHERE id = %s",
        lambda: (
            random.choice(["active", "archived", "inactive"]),
            random.randint(1, 1_000_000),
        ),
    ),
]


class LoadGenerator:
    """
    Runs concurrent read/write queries against PostgreSQL.

    Uses psycopg v3 async connection pool for realistic concurrency.
    """

    def __init__(
        self,
        database_url: str,
        workers: int = 10,
        read_ratio: float = 0.8,
        query_timeout_ms: int = 5000,
    ) -> None:
        self.database_url = database_url
        self.workers = workers
        self.read_ratio = read_ratio
        self.query_timeout_ms = query_timeout_ms
        self._stats = LoadStats()
        self._running = False
        self._pool: AsyncConnectionPool | None = None

    async def _init_pool(self) -> None:
        self._pool = AsyncConnectionPool(
            self.database_url,
            min_size=self.workers,
            max_size=self.workers * 2,
            open=True,
        )
        await self._pool.wait()

    async def _run_one_query(self) -> None:
        """Execute a single random read or write query and record stats."""
        if not self._pool:
            return

        is_read = random.random() < self.read_ratio
        t0 = time.perf_counter()

        try:
            async with self._pool.connection() as conn:
                # Set a per-query timeout to avoid hanging during locks
                await conn.execute(
                    f"SET statement_timeout = '{self.query_timeout_ms}ms'"
                )

                if is_read:
                    query_tmpl = random.choice(READ_QUERIES)
                    # Build a param appropriate to the query
                    if "%s" in query_tmpl:
                        if "status = %s" in query_tmpl:
                            params = (random.choice(["active", "pending", "archived"]),)
                        elif "user_id = %s" in query_tmpl:
                            params = (random.randint(1, 100_000),)
                        elif "id = %s" in query_tmpl:
                            params = (random.randint(1, 1_000_000),)
                        else:
                            params = ()
                    else:
                        params = ()
                    await conn.execute(query_tmpl, params)
                else:
                    query_tmpl, param_fn = random.choice(WRITE_QUERIES)
                    params = param_fn()
                    await conn.execute(query_tmpl, params)
                    await conn.commit()

            latency_ms = (time.perf_counter() - t0) * 1000
            self._stats.successful_queries += 1
            self._stats.latencies_ms.append(latency_ms)

        except psycopg.errors.LockNotAvailable:
            self._stats.lock_timeout_errors += 1
            self._stats.failed_queries += 1
            self._stats.errors.append("lock_not_available")
        except psycopg.errors.QueryCanceled:
            self._stats.timeout_errors += 1
            self._stats.failed_queries += 1
            self._stats.errors.append("query_canceled_timeout")
        except psycopg.OperationalError as exc:
            self._stats.failed_queries += 1
            self._stats.errors.append(f"operational_error: {str(exc)[:80]}")
        except Exception as exc:
            self._stats.failed_queries += 1
            self._stats.errors.append(f"error: {str(exc)[:80]}")
        finally:
            self._stats.total_queries += 1

    async def _worker(self, duration_seconds: float) -> None:
        """Single worker loop running queries for duration_seconds."""
        end_time = time.perf_counter() + duration_seconds
        while self._running and time.perf_counter() < end_time:
            await self._run_one_query()
            # Small sleep to avoid hammering the pool
            await asyncio.sleep(0.01)

    async def run_for(
        self,
        duration_seconds: float = 60.0,
        on_tick: Callable[[LoadStats], None] | None = None,
    ) -> LoadStats:
        """
        Run concurrent load for a fixed duration.

        Returns collected stats.
        """
        self._stats = LoadStats(start_time=time.perf_counter())
        self._running = True

        await self._init_pool()

        try:
            workers = [
                asyncio.create_task(self._worker(duration_seconds))
                for _ in range(self.workers)
            ]

            # Optional tick callback (e.g., for live monitoring)
            if on_tick:
                tick_end = time.perf_counter() + duration_seconds
                while time.perf_counter() < tick_end and self._running:
                    await asyncio.sleep(1.0)
                    on_tick(self._stats)

            await asyncio.gather(*workers, return_exceptions=True)
        finally:
            self._running = False
            self._stats.end_time = time.perf_counter()
            if self._pool:
                await self._pool.close()

        return self._stats

    async def run_alongside(
        self,
        migration_coro,
        pre_load_duration: float = 5.0,
        post_load_duration: float = 5.0,
    ) -> tuple[LoadStats, any]:
        """
        Run load before, during, and after a migration coroutine.

        Returns (load_stats, migration_result).
        """
        self._stats = LoadStats(start_time=time.perf_counter())
        self._running = True

        await self._init_pool()

        try:
            # Start load workers
            workers = [
                asyncio.create_task(
                    self._worker(pre_load_duration + post_load_duration + 300)  # large upper bound
                )
                for _ in range(self.workers)
            ]

            # Warm-up period
            await asyncio.sleep(pre_load_duration)

            # Run migration
            migration_result = await migration_coro

            # Cool-down period
            await asyncio.sleep(post_load_duration)

            # Stop workers
            self._running = False
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

        finally:
            self._running = False
            self._stats.end_time = time.perf_counter()
            if self._pool:
                await self._pool.close()

        return self._stats, migration_result

    def stop(self) -> None:
        """Signal the load generator to stop."""
        self._running = False

    @property
    def stats(self) -> LoadStats:
        return self._stats
