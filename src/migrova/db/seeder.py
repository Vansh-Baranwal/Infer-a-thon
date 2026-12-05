"""
Fast 1,000,000-row synthetic data seeder.

Uses PostgreSQL COPY (psycopg v3 copy()) for maximum throughput.
Target: seed 1M rows in under 30 seconds on Windows local PG.

Tables used: migrova_orders, migrova_users
(These are Migr-Ova's own demo tables, NOT NetBox internals.)
"""

from __future__ import annotations

import io
import random
import string
import time
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn, TaskProgressColumn

console = Console()

TARGET_TABLE = "migrova_orders"
USERS_TABLE = "migrova_users"


def _random_string(length: int = 20) -> str:
    return "".join(random.choices(string.ascii_lowercase, k=length))


def _random_email() -> str:
    return f"{_random_string(8)}@{_random_string(5)}.com"


def _random_status() -> str:
    return random.choice(["active", "inactive", "pending", "archived", "suspended"])


def _random_ts() -> str:
    base = datetime(2020, 1, 1, tzinfo=timezone.utc)
    offset = timedelta(seconds=random.randint(0, 4 * 365 * 24 * 3600))
    dt = base + offset
    return dt.strftime("%Y-%m-%d %H:%M:%S+00")


# =============================================================================
# Schema creation
# =============================================================================

CREATE_ORDERS_TABLE = """
CREATE TABLE IF NOT EXISTS migrova_orders (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT NOT NULL,
    status      VARCHAR(20) NOT NULL DEFAULT 'pending',
    metadata    TEXT,
    amount      NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    currency    CHAR(3) NOT NULL DEFAULT 'USD',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

CREATE_USERS_TABLE = """
CREATE TABLE IF NOT EXISTS migrova_users (
    id          BIGSERIAL PRIMARY KEY,
    email       VARCHAR(255) NOT NULL,
    name        VARCHAR(255) NOT NULL,
    status      VARCHAR(20) NOT NULL DEFAULT 'active',
    metadata    JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class DatabaseSeeder:
    """
    Seeds the Migr-Ova test database with realistic synthetic data via COPY.
    """

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def setup_schema(self) -> None:
        """Create all required tables and indexes."""
        with psycopg.connect(self.database_url, autocommit=True) as conn:
            conn.execute(CREATE_ORDERS_TABLE)
            conn.execute(CREATE_USERS_TABLE)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_migrova_orders_user_id ON migrova_orders(user_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_migrova_orders_status ON migrova_orders(status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_migrova_orders_created_at ON migrova_orders(created_at)"
            )
        console.print("[green]Schema ready[/]")

    def seed_orders(self, total_rows: int = 1_000_000, batch_size: int = 10_000) -> int:
        """Seed migrova_orders with total_rows rows using COPY."""
        console.print(f"[cyan]Seeding {total_rows:,} rows into {TARGET_TABLE}...[/]")
        t0 = time.perf_counter()
        inserted = 0

        with psycopg.connect(self.database_url) as conn:
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TaskProgressColumn(),
                console=console,
            ) as progress:
                task = progress.add_task("Seeding rows...", total=total_rows)

                while inserted < total_rows:
                    batch = min(batch_size, total_rows - inserted)
                    buf = io.StringIO()
                    for _ in range(batch):
                        user_id = random.randint(1, 100_000)
                        status = _random_status()
                        metadata = f"meta-{_random_string(16)}"
                        amount = round(random.uniform(0.01, 9999.99), 2)
                        currency = random.choice(["USD", "EUR", "GBP"])
                        ts = _random_ts()
                        # Tab-separated for COPY (id is BIGSERIAL — use \N for auto)
                        buf.write(
                            f"\\N\t{user_id}\t{status}\t{metadata}\t{amount}\t{currency}\t{ts}\t{ts}\n"
                        )

                    buf.seek(0)
                    with conn.cursor() as cur:
                        with cur.copy(
                            "COPY migrova_orders "
                            "(id, user_id, status, metadata, amount, currency, created_at, updated_at) "
                            "FROM STDIN"
                        ) as copy:
                            copy.write(buf.read())

                    conn.commit()
                    inserted += batch
                    progress.update(task, advance=batch)

        elapsed = time.perf_counter() - t0
        rate = inserted / elapsed if elapsed > 0 else 0
        console.print(
            f"[bold green]Seeded {inserted:,} rows in {elapsed:.1f}s "
            f"({rate:,.0f} rows/sec)[/]"
        )
        return inserted

    def seed_users(self, total_rows: int = 10_000) -> int:
        """Seed migrova_users (smaller table, just for realistic joins)."""
        t0 = time.perf_counter()
        inserted = 0
        batch_size = 1_000

        with psycopg.connect(self.database_url) as conn:
            while inserted < total_rows:
                batch = min(batch_size, total_rows - inserted)
                rows = []
                for _ in range(batch):
                    rows.append((
                        _random_email(),
                        f"{_random_string(6)} {_random_string(8)}",
                        _random_status(),
                    ))
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO migrova_users (email, name, status) VALUES (%s, %s, %s) "
                        "ON CONFLICT DO NOTHING",
                        rows,
                    )
                conn.commit()
                inserted += batch

        elapsed = time.perf_counter() - t0
        console.print(f"[green]Seeded ~{inserted:,} users in {elapsed:.1f}s[/]")
        return inserted

    def verify_row_count(self, table: str = "migrova_orders") -> int:
        """Return exact row count for a table."""
        with psycopg.connect(self.database_url, autocommit=True) as conn:
            row = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
            return row[0] if row else 0

    def seed_all(self, orders: int = 1_000_000, users: int = 10_000) -> dict:
        """Seed all tables and verify counts."""
        self.setup_schema()
        existing = self.verify_row_count("migrova_orders")
        if existing >= orders:
            console.print(
                f"[yellow]Already seeded: {existing:,} rows in {TARGET_TABLE}. Skipping.[/]"
            )
            return {"migrova_orders": existing, "migrova_users": self.verify_row_count("migrova_users")}

        users_seeded = self.seed_users(users)
        orders_seeded = self.seed_orders(orders)
        result = {"migrova_orders": orders_seeded, "migrova_users": users_seeded}
        console.print(f"[bold green]Seeding complete: {result}[/]")
        return result
