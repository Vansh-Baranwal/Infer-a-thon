#!/usr/bin/env python3
"""
Cross-platform setup of the target repository (NetBox v3.7.4) and its live schema.

  1. Clone the pinned tag into .workspace/target_repo (skipped if present) and record the SHA
  2. Count Python + SQL lines in pure Python (no cloc/tokei needed); fail if < 50,000
  3. Create .workspace/netbox_venv and install scripts/netbox_requirements.txt
  4. Write NetBox's configuration.py from scripts/netbox_configuration.py
  5. Run NetBox's own Django migrations against DATABASE_URL (needs PostgreSQL and Redis running)
  6. Save the sandbox schema baseline used to reset between runs

    python scripts/setup_target_repo.py
Then: python -m migrova.cli seed --rows 1000000 && python -m migrova.cli index
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

REPO_URL = os.environ.get("TARGET_REPO_URL", "https://github.com/netbox-community/netbox.git")
REPO_TAG = os.environ.get("TARGET_REPO_COMMIT", "v3.7.4")
TARGET = ROOT / os.environ.get("TARGET_REPO_PATH", ".workspace/target_repo")
VENV = ROOT / ".workspace" / "netbox_venv"
PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
MIN_LOC = 50_000


def step(n: int, msg: str) -> None:
    print(f"\n[{n}/6] {msg}")


def sh(*cmd: str, cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(list(cmd), cwd=cwd, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"command failed: {' '.join(cmd)}\n{(r.stdout + r.stderr)[-2000:]}")
    return r


def clone() -> str:
    step(1, f"clone {REPO_URL} @ {REPO_TAG}")
    if not (TARGET / ".git").exists():
        TARGET.parent.mkdir(parents=True, exist_ok=True)
        sh("git", "clone", "-q", "--depth=1", f"--branch={REPO_TAG}", REPO_URL, str(TARGET))
    sha = sh("git", "-C", str(TARGET), "rev-parse", "HEAD").stdout.strip()
    (ROOT / ".workspace" / "target_repo_sha.txt").write_text(f"{REPO_URL}\n{REPO_TAG}\n{sha}\n")
    print(f"  HEAD {sha}")
    return sha


def count_loc() -> int:
    step(2, "count Python + SQL lines")
    files = lines = 0
    for d, dirs, names in os.walk(TARGET):
        dirs[:] = [x for x in dirs if x not in {".git", "node_modules", "static"}]
        for n in names:
            if n.endswith((".py", ".sql")):
                files += 1
                lines += (Path(d) / n).read_text(encoding="utf-8", errors="ignore").count("\n")
    print(f"  {files:,} files, {lines:,} lines")
    if lines < MIN_LOC:
        sys.exit(f"  only {lines:,} lines; need {MIN_LOC:,}")
    return lines


def install_venv() -> None:
    step(3, f"NetBox venv at {VENV}")
    if not PY.exists():
        venv.create(VENV, with_pip=True)
    sh(str(PY), "-m", "pip", "install", "-q", "-r", str(ROOT / "scripts" / "netbox_requirements.txt"))
    print("  requirements installed")


def write_config() -> dict:
    step(4, "NetBox configuration.py")
    shutil.copy(ROOT / "scripts" / "netbox_configuration.py", TARGET / "netbox" / "netbox" / "configuration.py")
    env = dict(os.environ)
    if len(env.get("NETBOX_SECRET_KEY", "")) < 50:
        key = secrets.token_urlsafe(60)
        with open(ROOT / ".env", "a", encoding="utf-8") as f:
            f.write(f"\nNETBOX_SECRET_KEY={key}\n")
        env["NETBOX_SECRET_KEY"] = key
        print("  generated NETBOX_SECRET_KEY into .env")
    return env


def migrate(env: dict) -> None:
    step(5, "NetBox migrations (manage.py migrate)")
    sh(str(PY), "manage.py", "migrate", "--no-input", cwd=TARGET / "netbox", env=env)
    out = sh(str(PY), "manage.py", "showmigrations", cwd=TARGET / "netbox", env=env).stdout
    print(f"  applied {out.count('[X]')}, unapplied {out.count('[ ]')}")


def baseline() -> None:
    step(6, "sandbox schema baseline")
    from migrova.config import get_settings
    from migrova.db import sandbox
    from migrova.db.seeder import TARGET_TABLE

    snap = sandbox.save_baseline(get_settings().database_url, TARGET_TABLE)
    print(f"  {TARGET_TABLE}: {len(snap['columns'])} columns, {len(snap['indexes'])} indexes "
          f"-> {sandbox.BASELINE_PATH}")


def main() -> None:
    sha = clone()
    loc = count_loc()
    install_venv()
    env = write_config()
    migrate(env)
    baseline()
    print(f"\nDone: NetBox {REPO_TAG} ({sha[:10]}), {loc:,} lines. Next:\n"
          "  python -m migrova.cli seed --rows 1000000\n  python -m migrova.cli index\n"
          "  python scripts/run_demo.py --case all")


if __name__ == "__main__":
    main()
