#!/usr/bin/env python3
"""
Naive vs. safe DDL under live load on NetBox's ipam_ipaddress (1M+ rows).

Both runs add the same CHECK constraint and composite index while 8 workers
send NetBox-style reads and writes with a 1000 ms per-query SLO.

  naive: ADD CONSTRAINT ... CHECK (validated, ACCESS EXCLUSIVE during a full scan)
         CREATE INDEX (SHARE lock, blocks every write until the build finishes)
  safe:  SET lock_timeout = '2s'
         ADD CONSTRAINT ... NOT VALID, then VALIDATE CONSTRAINT
         CREATE INDEX CONCURRENTLY

The sandbox schema is reset to the NetBox baseline before and after each run.
Writes reports/lock_sanity_check.json. Nothing is simulated.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from rich.console import Console  # noqa: E402
from rich.table import Table  # noqa: E402

from migrova.compat import run  # noqa: E402
from migrova.config import get_settings  # noqa: E402
from migrova.db import sandbox  # noqa: E402
from migrova.db.executor import ExecutionLog, MigrationExecutor  # noqa: E402
from migrova.db.load_gen import LoadGenerator  # noqa: E402
from migrova.db.lock_monitor import MonitorContext  # noqa: E402
from migrova.db.seeder import TARGET_TABLE  # noqa: E402

console = Console()
T = TARGET_TABLE
CHECK = "status IN ('active', 'reserved', 'deprecated', 'dhcp', 'slaac')"

NAIVE = [
    ("naive", f"ALTER TABLE {T} ADD CONSTRAINT ipam_ipaddress_status_valid CHECK ({CHECK})"),
    ("naive", f"CREATE INDEX ipam_ipaddress_vrf_status ON {T} (vrf_id, status)"),
]
SAFE = [
    ("safe", f"ALTER TABLE {T} ADD CONSTRAINT ipam_ipaddress_status_valid CHECK ({CHECK}) NOT VALID"),
    ("safe", f"ALTER TABLE {T} VALIDATE CONSTRAINT ipam_ipaddress_status_valid"),
    ("safe", f"CREATE INDEX CONCURRENTLY ipam_ipaddress_vrf_status ON {T} (vrf_id, status)"),
]


async def trial(name: str, items, lock_timeout_ms):
    db = get_settings().database_url
    executor = MigrationExecutor(db, lock_timeout_ms=lock_timeout_ms)
    load = LoadGenerator(db, workers=8, query_timeout_ms=1000)
    async with MonitorContext(db, T, migration_id=name) as mon:
        stats, log = await load.run_alongside(executor.run_statements(items, ExecutionLog()),
                                              pre_load_duration=4, post_load_duration=4)
    tel = mon.telemetry
    return {
        "trial": name,
        "statements": [{"sql": s.sql, "lock_mode": s.lock_mode, "ms": round(s.duration_ms, 1),
                        "retries": s.retries, "ok": s.ok, "error": s.error} for s in log.statements],
        "migration_ok": log.ok,
        "load": stats.summary(),
        "lock_monitor": {
            "samples": tel.samples,
            "max_access_exclusive_held_ms_sampled": tel.max_access_exclusive_ms,
            "blocked_lock_requests": tel.blocked_queries,
            "max_lock_wait_ms": tel.max_wait_ms,
            "top_events": [e.model_dump(mode="json") for e in tel.lock_events[:5]],
        },
        "max_access_exclusive_ms_client": round(log.max_access_exclusive_ms, 1),
        "max_write_blocking_ms_client": round(log.max_write_blocking_ms, 1),
    }


async def main() -> int:
    db = get_settings().database_url
    if not sandbox.BASELINE_PATH.exists():
        sandbox.save_baseline(db, T)
    sandbox.reset_to_baseline(db, T)
    results = []
    for name, items, lt in [("naive", NAIVE, None), ("safe", SAFE, 2000)]:
        console.print(f"[cyan]Running {name} DDL under load...[/]")
        results.append(await trial(name, items, lt))
        dropped = sandbox.reset_to_baseline(db, T)
        console.print(f"  sandbox reset: {len(dropped)} objects dropped")

    table = Table(title=f"Naive vs. safe DDL on {T} under live load")
    for col in ["trial", "queries", "failed", "p95 ms", "max ms", "lock waits", "max wait ms",
                "max ACCESS EXCL ms", "max write-block ms"]:
        table.add_column(col, justify="right")
    for r in results:
        ld, lm = r["load"], r["lock_monitor"]
        table.add_row(r["trial"], str(ld["total_queries"]), str(ld["failed_queries"]), str(ld["p95_ms"]),
                      str(ld["max_ms"]), str(lm["blocked_lock_requests"]), str(lm["max_lock_wait_ms"]),
                      str(max(r["max_access_exclusive_ms_client"], lm["max_access_exclusive_held_ms_sampled"])),
                      str(r["max_write_blocking_ms_client"]))
    console.print(table)

    out = ROOT / "reports" / "lock_sanity_check.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, indent=2, default=str))
    console.print(f"[dim]Saved {out}[/]")

    naive, safe = results
    naive_hurt = naive["load"]["failed_queries"] > 0 or naive["lock_monitor"]["blocked_lock_requests"] > 0
    safe_ok = (safe["migration_ok"] and safe["load"]["failed_queries"] == 0
               and max(safe["max_access_exclusive_ms_client"],
                       safe["lock_monitor"]["max_access_exclusive_held_ms_sampled"]) < 50)
    console.print(f"naive run disrupted traffic: {naive_hurt}   safe run passed gates 1-2: {safe_ok}")
    return 0 if (naive_hurt and safe_ok) else 1


if __name__ == "__main__":
    sys.exit(run(main()))
