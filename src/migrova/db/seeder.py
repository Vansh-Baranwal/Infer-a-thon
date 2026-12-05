"""
Seeds NetBox's real ipam_ipaddress table with 1,000,000+ rows using COPY.

The table and its columns come from NetBox's own migrations (run by
scripts/setup_target_repo.py), so every row is valid for the IPAddress model
in .workspace/target_repo/netbox/ipam/models/ip.py.

Row layout:
  - address    10.x.y.z/16, unique per row
  - status     NetBox IPAddressStatusChoices (active/reserved/deprecated/dhcp/slaac)
  - dns_name   'host-<n>.<site>.example.net' on 70% of rows, '' otherwise (NetBox default)
  - ids 1..HOT_ROW_MAX are the "hot" range: the load generator updates only these,
    so integrity checksums over the rest of the table detect any unintended change.
"""

from __future__ import annotations

import io
import json
import random
import time

import psycopg
from rich.console import Console

console = Console()

TARGET_TABLE = "ipam_ipaddress"
HOT_ROW_MAX = 10_000

STATUS_WEIGHTS = [("active", 80), ("reserved", 8), ("deprecated", 5), ("dhcp", 5), ("slaac", 2)]
ROLE_WEIGHTS = [("", 85), ("vip", 5), ("secondary", 4), ("loopback", 4), ("anycast", 2)]
SITES = ["dc1", "dc2", "ams1", "fra1", "nyc1", "sjc1", "sin1", "syd1"]

COPY_COLUMNS = (
    "created, last_updated, custom_field_data, address, status, role, dns_name, description, comments"
)


def _weighted(choices: list[tuple[str, int]], k: int, rng: random.Random) -> list[str]:
    values, weights = zip(*choices)
    return rng.choices(values, weights=weights, k=k)


def _address(n: int) -> str:
    # n -> 10.a.b.c/16; distinct for n < 16,777,216
    return f"10.{(n >> 16) & 255}.{(n >> 8) & 255}.{n & 255}/16"


class DatabaseSeeder:
    """Fills ipam_ipaddress with realistic NetBox data via COPY."""

    def __init__(self, database_url: str, seed: int = 42) -> None:
        self.database_url = database_url
        self.rng = random.Random(seed)

    def table_exists(self) -> bool:
        with psycopg.connect(self.database_url, autocommit=True) as conn:
            return conn.execute("SELECT to_regclass(%s)", (TARGET_TABLE,)).fetchone()[0] is not None

    def verify_row_count(self, table: str = TARGET_TABLE) -> int:
        with psycopg.connect(self.database_url, autocommit=True) as conn:
            return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]

    def seed(self, total_rows: int = 1_000_000, batch_size: int = 50_000) -> dict:
        if not self.table_exists():
            raise RuntimeError(
                f"{TARGET_TABLE} does not exist. Run scripts/setup_target_repo.py to apply NetBox migrations."
            )

        existing = self.verify_row_count()
        if existing >= total_rows:
            console.print(f"[yellow]{TARGET_TABLE} already has {existing:,} rows; skipping seed.[/]")
            return {"table": TARGET_TABLE, "rows": existing, "inserted": 0, "seconds": 0.0}

        to_insert = total_rows - existing
        console.print(f"[cyan]Seeding {to_insert:,} rows into {TARGET_TABLE} via COPY...[/]")
        t0 = time.perf_counter()
        inserted = 0
        start_n = existing + 1

        with psycopg.connect(self.database_url) as conn:
            while inserted < to_insert:
                n_batch = min(batch_size, to_insert - inserted)
                statuses = _weighted(STATUS_WEIGHTS, n_batch, self.rng)
                roles = _weighted(ROLE_WEIGHTS, n_batch, self.rng)
                buf = io.StringIO()
                for i in range(n_batch):
                    n = start_n + inserted + i
                    site = SITES[n % len(SITES)]
                    dns = f"host-{n}.{site}.example.net" if self.rng.random() < 0.7 else ""
                    cfd = json.dumps({"billing_ref": f"INV-{n % 9973}"}) if self.rng.random() < 0.2 else "{}"
                    buf.write(
                        f"2024-01-01 00:00:00+00\t2024-01-01 00:00:00+00\t{cfd}\t{_address(n)}\t"
                        f"{statuses[i]}\t{roles[i]}\t{dns}\t\t\n"
                    )
                with conn.cursor() as cur:
                    with cur.copy(f"COPY {TARGET_TABLE} ({COPY_COLUMNS}) FROM STDIN") as copy:
                        copy.write(buf.getvalue())
                conn.commit()
                inserted += n_batch
                console.print(f"  {existing + inserted:>10,} / {total_rows:,}")

            conn.execute(f"ANALYZE {TARGET_TABLE}")
            conn.commit()

        elapsed = time.perf_counter() - t0
        rows = self.verify_row_count()
        console.print(
            f"[bold green]Seeded {inserted:,} rows in {elapsed:.1f}s ({inserted / elapsed:,.0f} rows/s); "
            f"{TARGET_TABLE} now has {rows:,} rows[/]"
        )
        return {"table": TARGET_TABLE, "rows": rows, "inserted": inserted, "seconds": round(elapsed, 2)}

    # Kept for the CLI's existing call signature.
    def seed_all(self, orders: int = 1_000_000, users: int = 0) -> dict:
        return self.seed(total_rows=orders)
