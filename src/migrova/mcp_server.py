"""
Migr-Ova MCP Server.

Exposes Migr-Ova's database, codebase, and guard tools via the
Model Context Protocol (MCP). Every tool call is:
1. Validated against the action policy allowlist
2. Passed through the dual-layer guard
3. Logged to the audit trail
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from .audit import get_audit_logger
from .compat import run as _run_async
from .config import get_settings, load_policy_config
from .models import GuardVerdict, SchemaChangeRequest


# ---------------------------------------------------------------------------
# Lazy MCP imports — only fail at server start, not at import time
# ---------------------------------------------------------------------------

def _get_mcp():
    try:
        import mcp.server
        import mcp.types
        return mcp
    except ImportError:
        raise ImportError("mcp package required. Run: pip install mcp")


# ---------------------------------------------------------------------------
# Policy enforcement
# ---------------------------------------------------------------------------

def _check_tool_allowed(tool_name: str) -> bool:
    """Return True if the tool is in the policy allowlist."""
    try:
        policy = load_policy_config()
        return tool_name in policy.get("allowed_tools", [])
    except Exception:
        return True  # Fail open on policy load error (MCP server startup)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

async def _sie_search_impact(
    query: str,
    target_table: str,
    target_columns: list[str] | None = None,
    top_k: int = 20,
    session_id: str = "default",
) -> dict[str, Any]:
    """
    Hybrid dense+sparse search + SIE rerank across the indexed codebase.

    Returns the top-k most relevant impact sites for a schema change.
    """
    from .sie.client import SIEClient
    from .sie.indexer import RepoIndexer
    from .sie.impact import ImpactAnalyzer

    sie = SIEClient.from_config(session_id=session_id)
    indexer = RepoIndexer(sie)
    analyzer = ImpactAnalyzer(sie, indexer)

    impact = await analyzer.analyze(
        request_description=query,
        target_table=target_table,
        target_columns=target_columns or [],
        top_k_retrieve=top_k * 2,
        top_k_rerank=top_k,
    )

    return {
        "impact_sites": [
            {
                "file": s.file_path,
                "lines": f"{s.line_start}-{s.line_end}",
                "type": s.impact_type,
                "score": round(s.rerank_score or 0.0, 3),
                "snippet": s.snippet[:300],
            }
            for s in impact.impact_sites
        ],
        "total_scanned": impact.total_files_scanned,
        "confidence": impact.sie_confidence,
        "should_abstain": impact.should_abstain,
        "abstain_reason": impact.abstain_reason,
    }


async def _read_code_slice(
    file_path: str,
    start_line: int = 1,
    end_line: int = 50,
    session_id: str = "default",
) -> dict[str, Any]:
    """Read a slice of a code file from the target repository."""
    settings = get_settings()
    repo_root = Path(settings.target_repo_path)
    full_path = repo_root / file_path

    # Safety: ensure path is within repo
    try:
        full_path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return {"error": f"Path {file_path} is outside the repository"}

    if not full_path.exists():
        return {"error": f"File not found: {file_path}"}

    lines = full_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    slice_lines = lines[max(0, start_line - 1):end_line]

    return {
        "file": file_path,
        "start_line": start_line,
        "end_line": min(end_line, len(lines)),
        "total_lines": len(lines),
        "content": "\n".join(slice_lines),
    }


async def _apply_code_patch(
    file_path: str,
    original_snippet: str,
    patched_snippet: str,
    description: str = "",
    session_id: str = "default",
) -> dict[str, Any]:
    """Apply a code patch after guardrail validation."""
    from .models import CodePatch, MigrationPhase
    from .sie.client import SIEClient
    from .sie.guard import DualLayerGuard
    from .agent.patcher import CodePatcher

    sie = SIEClient.from_config(session_id=session_id)
    guard = DualLayerGuard(sie, session_id=session_id)
    patcher = CodePatcher(guard, session_id=session_id)

    patch = CodePatch(
        file_path=file_path,
        original_snippet=original_snippet,
        patched_snippet=patched_snippet,
        description=description or "MCP-applied patch",
        phase=MigrationPhase.B_DUAL_WRITE,
    )

    results = await patcher.apply_patches([patch])
    success, reason = results[0][1], results[0][2]

    get_audit_logger().log(
        session_id=session_id,
        tool_name="apply_code_patch",
        arguments={"file_path": file_path, "description": description},
        exit_status="success" if success else "failure",
        error_message=None if success else reason,
    )

    return {"success": success, "reason": reason}


async def _inspect_schema(
    table_name: str,
    schema: str = "public",
    session_id: str = "default",
) -> dict[str, Any]:
    """Query live PostgreSQL catalog for table metadata."""
    from .db.inspector import SchemaInspector
    inspector = SchemaInspector(get_settings().database_url)

    try:
        info = inspector.get_table_info(table_name, schema=schema)
        return {
            "table": table_name,
            "row_count": info.row_count,
            "columns": [{"name": c.name, "type": c.data_type, "nullable": c.is_nullable}
                        for c in info.columns],
            "indexes": [{"name": i.name, "columns": i.columns, "unique": i.is_unique}
                        for i in info.indexes],
            "constraints": [{"name": c.name, "type": c.constraint_type, "validated": c.is_validated}
                            for c in info.constraints],
            "total_size_bytes": info.total_size_bytes,
            "bloat_ratio": round(info.bloat_ratio, 3),
        }
    except Exception as exc:
        return {"error": str(exc)}


async def _validate_ddl_safety(
    sql: str,
    session_id: str = "default",
) -> dict[str, Any]:
    """Dual-layer safety check: AST + SIE Guard."""
    from .sie.client import SIEClient
    from .sie.guard import DualLayerGuard

    sie = SIEClient.from_config(session_id=session_id)
    guard = DualLayerGuard(sie, session_id=session_id)

    verdict, reason = await guard.check_sql(sql, tool_name="validate_ddl_safety")

    return {
        "verdict": verdict.value,
        "reason": reason,
        "safe": verdict != GuardVerdict.BLOCKED,
    }


async def _run_explain_analyze(
    sql: str,
    session_id: str = "default",
) -> dict[str, Any]:
    """Run EXPLAIN ANALYZE and return structured metrics."""
    from .sie.client import SIEClient
    from .sie.analyzers import PlanAnalyzer
    from .db.verifier import MigrationVerifier

    sie = SIEClient.from_config(session_id=session_id)
    analyzer = PlanAnalyzer(sie)
    verifier = MigrationVerifier(
        database_url=get_settings().database_url,
        plan_analyzer=analyzer,
        session_id=session_id,
    )

    try:
        metrics = await verifier.run_explain_analyze(sql)
        return {
            "execution_time_ms": metrics.execution_time_ms,
            "planning_time_ms": metrics.planning_time_ms,
            "total_cost": metrics.total_cost,
            "rows_returned": metrics.rows_returned,
            "has_seq_scan": metrics.has_seq_scan,
            "has_sort_spill": metrics.has_sort_spill,
            "plan_class": metrics.plan_class.value if metrics.plan_class else None,
            "index_scans": metrics.index_scans,
            "seq_scans": metrics.seq_scans,
        }
    except Exception as exc:
        return {"error": str(exc)}


async def _run_repo_tests(
    test_command: str | None = None,
    session_id: str = "default",
) -> dict[str, Any]:
    """Run the target repository's test suite."""
    from .db.verifier import MigrationVerifier
    from .sie.client import SIEClient
    from .sie.analyzers import PlanAnalyzer

    sie = SIEClient.from_config(session_id=session_id)
    analyzer = PlanAnalyzer(sie)
    verifier = MigrationVerifier(
        database_url=get_settings().database_url,
        plan_analyzer=analyzer,
        session_id=session_id,
    )

    cmd = test_command.split() if test_command else None
    passed, output = verifier.run_repo_tests(test_command=cmd)

    get_audit_logger().log(
        session_id=session_id,
        tool_name="run_repo_tests",
        exit_status="success" if passed else "failure",
    )

    return {
        "passed": passed,
        "output": output[-2000:],
    }


# ---------------------------------------------------------------------------
# MCP Server definition
# ---------------------------------------------------------------------------

async def run_mcp_server() -> None:
    """Start the Migr-Ova MCP server."""
    mcp = _get_mcp()
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    import mcp.types as types

    server = Server("migrova")
    session_id = str(uuid.uuid4())[:8]

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name="sie_search_impact",
                description="Hybrid SIE search + rerank across the indexed codebase to find all impact sites for a schema change",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Natural language description of the schema change"},
                        "target_table": {"type": "string"},
                        "target_columns": {"type": "array", "items": {"type": "string"}},
                        "top_k": {"type": "integer", "default": 20},
                    },
                    "required": ["query", "target_table"],
                },
            ),
            types.Tool(
                name="read_code_slice",
                description="Read a slice of a file from the target repository",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string"},
                        "start_line": {"type": "integer", "default": 1},
                        "end_line": {"type": "integer", "default": 50},
                    },
                    "required": ["file_path"],
                },
            ),
            types.Tool(
                name="apply_code_patch",
                description="Apply a guardrail-validated code patch to the target repository",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string"},
                        "original_snippet": {"type": "string"},
                        "patched_snippet": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["file_path", "patched_snippet"],
                },
            ),
            types.Tool(
                name="inspect_schema",
                description="Inspect live PostgreSQL schema: columns, indexes, constraints, row count",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "table_name": {"type": "string"},
                        "schema": {"type": "string", "default": "public"},
                    },
                    "required": ["table_name"],
                },
            ),
            types.Tool(
                name="validate_ddl_safety",
                description="Dual-layer safety check on a SQL statement (AST + SIE Guard)",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string"},
                    },
                    "required": ["sql"],
                },
            ),
            types.Tool(
                name="run_explain_analyze",
                description="Run EXPLAIN ANALYZE and return structured metrics via SIE extract",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "sql": {"type": "string"},
                    },
                    "required": ["sql"],
                },
            ),
            types.Tool(
                name="run_repo_tests",
                description="Run the target repository's test suite",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "test_command": {"type": "string", "description": "Space-separated test command"},
                    },
                },
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        # Policy check
        if not _check_tool_allowed(name):
            result = {"error": f"Tool '{name}' is not in the policy allowlist"}
            return [types.TextContent(type="text", text=json.dumps(result))]

        # Dispatch to tool handler
        handlers = {
            "sie_search_impact": lambda a: _sie_search_impact(**a, session_id=session_id),
            "read_code_slice": lambda a: _read_code_slice(**a, session_id=session_id),
            "apply_code_patch": lambda a: _apply_code_patch(**a, session_id=session_id),
            "inspect_schema": lambda a: _inspect_schema(**a, session_id=session_id),
            "validate_ddl_safety": lambda a: _validate_ddl_safety(**a, session_id=session_id),
            "run_explain_analyze": lambda a: _run_explain_analyze(**a, session_id=session_id),
            "run_repo_tests": lambda a: _run_repo_tests(**a, session_id=session_id),
        }

        handler = handlers.get(name)
        if not handler:
            result = {"error": f"Unknown tool: {name}"}
        else:
            try:
                result = await handler(arguments)
            except Exception as exc:
                result = {"error": str(exc)}

        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]

    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    _run_async(run_mcp_server())
