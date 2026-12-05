"""
Concurrent read/write traffic against NetBox's ipam_ipaddress table.

The queries mirror what NetBox's ORM issues for the IPAddress list/detail API:
lookups by id, status-filtered pages, host lookups via the ipam_ipaddress_host
index, inserts of new addresses, and status updates.

Every query runs with a client-side SLO (statement_timeout, default 1000 ms).
A query that is blocked by a migration lock for longer than the SLO counts as a
failure, which is what Gate 1 measures.

Updates only touch ids 1..HOT_ROW_MAX so integrity checksums over the rest of
the table can detect unintended changes made by a migration.
"""

from __future__ import annotations

import asyncio
import random
import statistics
import time
from dataclasses import dataclass, field

import psycopg
from psycopg_pool import AsyncConnectionPool

from .seeder import HOT_ROW_MAX, TARGET_TABLE

STATUSES = ["active", "reserved", "deprecated", "dhcp", "slaac"]


@dataclass
class LoadStats:
    total_queries: int = 0
    successful_queries: int = 0
    failed_queries: int = 0
    timeout_errors: int = 0
    lock_timeout_errors: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    errors: dict[str, int] = field(default_factory=dict)
    start_time: float = field(default_factory=time.perf_counter)
    end_time: float = 0.0

    def _pct(self, p: float) -> float:
        if not self.latencies_ms:
            return 0.0
        s = sorted(self.latencies_ms)
        return s[min(int(len(s) * p), len(s) - 1)]

    @property
    def duration_seconds(self) -> float:
        return max((self.end_time or time.perf_counter()) - self.start_time, 1e-9)

    @property
    def tps(self) -> float:
        return self.total_queries / self.duration_seconds

    @property
    def p50_latency_ms(self) -> float:
        return self._pct(0.50)

    @property
    def p95_latency_ms(self) -> float:
        return self._pct(0.95)

    @property
    def p99_latency_ms(self) -> float:
        return self._pct(0.99)

    @property
    def max_latency_ms(self) -> float:
        return max(self.latencies_ms, default=0.0)

    @property
    def avg_latency_ms(self) -> float:
        return statistics.mean(self.latencies_ms) if self.latencies_ms else 0.0

    def summary(self) -> dict:
        return {
            "total_queries": self.total_queries,
            "failed_queries": self.failed_queries,
            "timeout_errors": self.timeout_errors,
            "tps": round(self.tps, 1),
            "p50_ms": round(self.p50_latency_ms, 2),
            "p95_ms": round(self.p95_latency_ms, 2),
            "p99_ms": round(self.p99_latency_ms, 2),
            "max_ms": round(self.max_latency_ms, 2),
            "errors": self.errors,
        }


class LoadGenerator:
    """Runs NetBox-style ipam_ipaddress traffic from a pool of async workers."""

    def __init__(
        self,
        database_url: str,
        workers: int = 8,
        read_ratio: float = 0.8,
        query_timeout_ms: int = 1000,
        think_time_s: float = 0.02,
    ) -> None:
        self.database_url = database_url
        self.workers = workers
        self.read_ratio = read_ratio
        self.query_timeout_ms = query_timeout_ms
        self.think_time_s = think_time_s
        self._stats = LoadStats()
        self._running = False
        self._max_id = 1_000_000
        self._next_addr = 0

    def _read(self) -> tuple[str, tuple]:
        r = random.random()
        t = TARGET_TABLE
        if r < 0.35:
            return (f"SELECT id, address, status, dns_name FROM {t} WHERE id = %s",
                    (random.randint(1, self._max_id),))
        if r < 0.65:
            return (f"SELECT id, address, status, dns_name FROM {t} WHERE status = %s ORDER BY id LIMIT 50",
                    (random.choice(STATUSES),))
        if r < 0.85:
            n = random.randint(1, self._max_id)
            host = f"10.{(n >> 16) & 255}.{(n >> 8) & 255}.{n & 255}"
            return (f"SELECT id, address, status FROM {t} WHERE host(address)::inet = %s::inet", (host,))
        return (f"SELECT id, address, status, dns_name FROM {t} WHERE vrf_id IS NULL ORDER BY id LIMIT 50", ())

    def _write(self) -> tuple[str, tuple]:
        t = TARGET_TABLE
        if random.random() < 0.5:
            self._next_addr += 1
            n = self._next_addr
            addr = f"172.{16 + ((n >> 16) & 15)}.{(n >> 8) & 255}.{n & 255}/12"
            return (
                f"INSERT INTO {t} (created, last_updated, custom_field_data, address, status, role, "
                f"dns_name, description, comments) VALUES (NOW(), NOW(), '{{}}', %s, %s, '', %s, '', '')",
                (addr, random.choice(STATUSES), f"load-{n}.example.net"),
            )
        return (f"UPDATE {t} SET status = %s, last_updated = NOW() WHERE id = %s",
                (random.choice(STATUSES), random.randint(1, HOT_ROW_MAX)))

    async def _one(self, pool: AsyncConnectionPool) -> None:
        sql, params = self._read() if random.random() < self.read_ratio else self._write()
        t0 = time.perf_counter()
        try:
            async with pool.connection() as conn:
                await conn.execute(sql, params)
            self._stats.successful_queries += 1
            self._stats.latencies_ms.append((time.perf_counter() - t0) * 1000)
        except psycopg.errors.QueryCanceled:
            self._fail("statement_timeout (blocked past SLO)")
            self._stats.timeout_errors += 1
        except psycopg.errors.LockNotAvailable:
            self._fail("lock_not_available")
            self._stats.lock_timeout_errors += 1
        except Exception as exc:
            self._fail(f"{type(exc).__name__}: {str(exc).splitlines()[0][:100]}")
        finally:
            self._stats.total_queries += 1

    def _fail(self, key: str) -> None:
        self._stats.failed_queries += 1
        self._stats.errors[key] = self._stats.errors.get(key, 0) + 1

    async def _worker(self, pool: AsyncConnectionPool) -> None:
        while self._running:
            await self._one(pool)
            await asyncio.sleep(self.think_time_s)

    async def run_alongside(self, migration_coro, pre_load_duration: float = 3.0,
                            post_load_duration: float = 3.0):
        """Run traffic before, during, and after migration_coro. Returns (stats, migration_result)."""
        async with await psycopg.AsyncConnection.connect(self.database_url, autocommit=True) as c:
            self._max_id = (await (await c.execute(f"SELECT max(id) FROM {TARGET_TABLE}")).fetchone())[0] or 1

        pool = AsyncConnectionPool(
            self.database_url,
            min_size=self.workers,
            max_size=self.workers,
            kwargs={"autocommit": True, "options": f"-c statement_timeout={self.query_timeout_ms}"},
            open=False,
        )
        await pool.open(wait=True)
        self._stats = LoadStats(start_time=time.perf_counter())
        self._running = True
        tasks = [asyncio.create_task(self._worker(pool)) for _ in range(self.workers)]
        try:
            await asyncio.sleep(pre_load_duration)
            result = await migration_coro
            await asyncio.sleep(post_load_duration)
        finally:
            self._running = False
            await asyncio.gather(*tasks, return_exceptions=True)
            self._stats.end_time = time.perf_counter()
            await pool.close()
        return self._stats, result

    @property
    def stats(self) -> LoadStats:
        return self._stats
