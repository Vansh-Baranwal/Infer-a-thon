#!/usr/bin/env python3
"""
Cross-platform setup script for Migr-Ova target repository.

Steps:
1. Clone pinned NetBox v3.7.4 into .workspace/target_repo
2. Count actual Python + SQL LOC (proves >50k without cloc)
3. Create Migr-Ova demo tables in live PostgreSQL
4. Record pinned commit SHA for reproducibility
"""

from __future__ import annotations
import os
import sys
import subprocess
import ast
from pathlib import Path

# Ensure we can import migrova
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")

REPO_URL = os.environ.get("TARGET_REPO_URL", "https://github.com/netbox-community/netbox.git")
REPO_COMMIT = os.environ.get("TARGET_REPO_COMMIT", "v3.7.4")
TARGET_DIR = PROJECT_ROOT / ".workspace" / "target_repo"
MIN_LOC = 50_000
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://migrova:migrova@localhost:5432/migrova")


def step(n: int, msg: str) -> None:
    print(f"\n[{n}/4] {msg}")
    print("-" * 60)


def clone_repo() -> str:
    """Clone or update the target repo. Returns actual HEAD SHA."""
    step(1, f"Cloning {REPO_URL} @ {REPO_COMMIT}")
    TARGET_DIR.parent.mkdir(parents=True, exist_ok=True)

    if (TARGET_DIR / ".git").exists():
        print(f"  Repo already exists at {TARGET_DIR}")
        result = subprocess.run(
            ["git", "-C", str(TARGET_DIR), "rev-parse", "HEAD"],
            capture_output=True, text=True
        )
        sha = result.stdout.strip()
        print(f"  Current HEAD: {sha}")
        return sha

    print(f"  Cloning (depth=1) into {TARGET_DIR} ...")
    result = subprocess.run(
        ["git", "clone", "--depth=1", f"--branch={REPO_COMMIT}", REPO_URL, str(TARGET_DIR)],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        print(f"  ERROR: {result.stderr[:500]}")
        sys.exit(1)

    result = subprocess.run(
        ["git", "-C", str(TARGET_DIR), "rev-parse", "HEAD"],
        capture_output=True, text=True
    )
    sha = result.stdout.strip()
    print(f"  Cloned successfully. HEAD: {sha}")
    return sha


def count_loc() -> int:
    """Count Python + SQL lines of code using pure Python (no cloc needed)."""
    step(2, "Counting lines of code (Python + SQL)")
    total = 0
    py_files = sql_files = 0
    skip_dirs = {".git", "__pycache__", ".tox", "node_modules", "migrations", "static"}

    for dirpath, dirnames, filenames in os.walk(TARGET_DIR):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fname in filenames:
            if fname.endswith((".py", ".sql")):
                fpath = Path(dirpath) / fname
                try:
                    lines = fpath.read_text(encoding="utf-8", errors="ignore").count("\n")
                    total += lines
                    if fname.endswith(".py"):
                        py_files += 1
                    else:
                        sql_files += 1
                except OSError:
                    pass

    print(f"  Python files: {py_files:,}")
    print(f"  SQL files:    {sql_files:,}")
    print(f"  Total LOC:    {total:,}")

    if total < MIN_LOC:
        print(f"  ERROR: Only {total:,} LOC found, need >= {MIN_LOC:,}")
        sys.exit(1)

    print(f"  ✓ LOC verification passed: {total:,} >= {MIN_LOC:,}")
    return total


def setup_database() -> None:
    """Create Migr-Ova demo tables in live PostgreSQL."""
    step(3, f"Setting up demo tables in {DATABASE_URL[:50]}...")
    import psycopg2

    DDL = """
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

-- Demo orders table (used in Cases 1-4)
CREATE TABLE IF NOT EXISTS migrova_orders (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT      NOT NULL,
    status      VARCHAR(20) NOT NULL DEFAULT 'pending',
    metadata    TEXT,
    amount      NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    currency    CHAR(3)     NOT NULL DEFAULT 'USD',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS migrova_users (
    id          BIGSERIAL PRIMARY KEY,
    email       VARCHAR(255) NOT NULL,
    name        VARCHAR(255) NOT NULL,
    status      VARCHAR(20) NOT NULL DEFAULT 'active',
    metadata    JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Basic indexes
CREATE INDEX IF NOT EXISTS idx_migrova_orders_user_id   ON migrova_orders(user_id);
CREATE INDEX IF NOT EXISTS idx_migrova_orders_status    ON migrova_orders(status);
CREATE INDEX IF NOT EXISTS idx_migrova_orders_created   ON migrova_orders(created_at);
"""
    try:
        conn = psycopg2.connect(DATABASE_URL)
        conn.autocommit = True
        cur = conn.cursor()
        # Execute statement by statement
        for stmt in [s.strip() for s in DDL.split(";") if s.strip()]:
            try:
                cur.execute(stmt)
            except psycopg2.errors.DuplicateObject:
                pass
            except Exception as e:
                print(f"  WARNING: {e} (continuing)")
        # Verify
        cur.execute("SELECT COUNT(*) FROM migrova_orders")
        count = cur.fetchone()[0]
        print(f"  ✓ migrova_orders: {count:,} rows (ready for seeding)")
        cur.execute("SELECT extname FROM pg_extension WHERE extname='pg_stat_statements'")
        ext = cur.fetchone()
        print(f"  ✓ pg_stat_statements: {ext[0] if ext else 'NOT FOUND'}")
        conn.close()
    except Exception as e:
        print(f"  ERROR connecting to DB: {e}")
        sys.exit(1)


def save_sha(sha: str) -> None:
    """Record pinned commit SHA for reproducibility."""
    step(4, "Recording pinned commit SHA")
    sha_file = PROJECT_ROOT / ".workspace" / "target_repo_sha.txt"
    sha_file.write_text(f"{sha}\n{REPO_COMMIT}\n{REPO_URL}\n")
    print(f"  Saved to {sha_file}")
    print(f"  SHA: {sha}")
    print(f"  Tag: {REPO_COMMIT}")


def main() -> None:
    print("=" * 60)
    print("Migr-Ova: Target Repository Setup")
    print("=" * 60)
    sha = clone_repo()
    loc = count_loc()
    setup_database()
    save_sha(sha)
    print("\n" + "=" * 60)
    print("✓ Setup complete!")
    print(f"  Repo:    {TARGET_DIR}")
    print(f"  LOC:     {loc:,}")
    print(f"  SHA:     {sha}")
    print(f"  DB:      {DATABASE_URL[:50]}")
    print("\nNext steps:")
    print("  python -m migrova.cli seed")
    print("  python -m migrova.cli index")
    print("  python scripts/run_demo.py --case all")
    print("=" * 60)


if __name__ == "__main__":
    main()
