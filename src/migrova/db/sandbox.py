"""
Sandbox snapshot and rollback for the verification database.

Before an attempt, Migr-Ova snapshots the columns, indexes, constraints and
triggers on the target table plus the functions in the public schema. After a
failed attempt (or before a new demo case), objects that are not in the
snapshot are dropped so the next attempt starts from the same schema.

This only runs against the sandbox database configured in DATABASE_URL and is
recorded in the audit log as `sandbox_rollback`. It never drops objects that
existed in the snapshot.
"""

from __future__ import annotations

import json
from pathlib import Path

import psycopg

SNAPSHOT_SQL = {
    "columns": "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(%(t)s) AND attnum > 0 AND NOT attisdropped",
    "indexes": "SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = to_regclass(%(t)s)",
    "constraints": "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(%(t)s)",
    "triggers": "SELECT tgname FROM pg_trigger WHERE tgrelid = to_regclass(%(t)s) AND NOT tgisinternal",
    "functions": "SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                 "WHERE n.nspname = 'public' AND p.prokind = 'f'",
}


def snapshot(database_url: str, table: str) -> dict[str, list[str]]:
    with psycopg.connect(database_url, autocommit=True) as conn:
        return {k: sorted(r[0] for r in conn.execute(q, {"t": table}).fetchall()) for k, q in SNAPSHOT_SQL.items()}


def rollback_to(database_url: str, table: str, base: dict[str, list[str]]) -> list[str]:
    """Drop objects that are not in `base`. Returns the statements executed."""
    now = snapshot(database_url, table)
    new = {k: sorted(set(now[k]) - set(base.get(k, []))) for k in now}
    stmts = [f'DROP TRIGGER IF EXISTS "{t}" ON {table}' for t in new["triggers"]]
    stmts += [f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{c}"' for c in new["constraints"]]
    stmts += [f"DROP INDEX CONCURRENTLY IF EXISTS {i}" for i in new["indexes"]]
    stmts += [f'ALTER TABLE {table} DROP COLUMN IF EXISTS "{c}"' for c in new["columns"]]
    stmts += [f"DROP FUNCTION IF EXISTS {f}" for f in new["functions"]]
    with psycopg.connect(database_url, autocommit=True) as conn:
        for s in stmts:
            conn.execute(s)
    return stmts


BASELINE_PATH = Path(".workspace/sandbox_baseline.json")


def save_baseline(database_url: str, table: str, path: Path = BASELINE_PATH) -> dict:
    snap = snapshot(database_url, table)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"table": table, "snapshot": snap}, indent=2))
    return snap


def reset_to_baseline(database_url: str, table: str, path: Path = BASELINE_PATH) -> list[str]:
    if not path.exists():
        save_baseline(database_url, table, path)
        return []
    data = json.loads(path.read_text())
    return rollback_to(database_url, table, data["snapshot"])
