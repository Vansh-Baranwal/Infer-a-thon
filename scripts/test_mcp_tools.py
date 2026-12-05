#!/usr/bin/env python3
"""
Calls every Migr-Ova MCP tool handler against the live systems (no stdio transport),
then lists the tools through the real MCP server object.

    python scripts/test_mcp_tools.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from migrova import mcp_server as m  # noqa: E402
from migrova.compat import run  # noqa: E402


async def main() -> int:
    checks = [
        ("inspect_schema", m._inspect_schema("ipam_ipaddress"),
         lambda r: r.get("row_count", 0) >= 1_000_000, lambda r: f"{r.get('row_count'):,} rows"),
        ("sie_search_impact", m._sie_search_impact("code that filters IP addresses by dns_name", "ipam_ipaddress",
                                                   ["dns_name"], top_k=5),
         lambda r: len(r.get("impact_sites", [])) == 5, lambda r: [s["file"] for s in r["impact_sites"]]),
        ("read_code_slice", m._read_code_slice("netbox/ipam/filtersets.py", 1, 5),
         lambda r: "content" in r, lambda r: f"{r.get('total_lines')} lines in file"),
        ("validate_ddl_safety (unsafe)", m._validate_ddl_safety("ALTER TABLE ipam_ipaddress DROP COLUMN dns_name"),
         lambda r: r["verdict"] == "BLOCKED", lambda r: r["reason"][:90]),
        ("validate_ddl_safety (safe)",
         m._validate_ddl_safety("CREATE INDEX CONCURRENTLY IF NOT EXISTS x ON ipam_ipaddress (role)"),
         lambda r: r["verdict"] != "BLOCKED", lambda r: r["verdict"]),
        ("run_explain_analyze", m._run_explain_analyze("SELECT id FROM ipam_ipaddress WHERE id = 42"),
         lambda r: "execution_time_ms" in r, lambda r: f"{r.get('plan_class')} {r.get('execution_time_ms')} ms"),
        ("read_code_slice (path escape)", m._read_code_slice("../../.env"),
         lambda r: "error" in r, lambda r: r.get("error")),
        ("run_repo_tests", m._run_repo_tests(),
         lambda r: r["passed"], lambda r: r["summary"]),
    ]
    failed = 0
    for name, coro, ok_fn, show in checks:
        try:
            r = await coro
            ok = ok_fn(r)
            detail = show(r)
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        failed += not ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name:<32} {json.dumps(detail, default=str)[:140]}")
    print(f"\npolicy allowlist check: unknown tool allowed = {m._check_tool_allowed('drop_database')}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run(main()))
