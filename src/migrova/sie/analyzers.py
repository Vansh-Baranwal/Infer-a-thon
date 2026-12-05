"""
SIE-powered analyzers for EXPLAIN ANALYZE output and DDL/query plan classification.

Two main capabilities:
1. SIE extract: parse EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) output into ExplainMetrics
2. SIE classify: classify DDL statements and query plans into risk categories
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..models import (
    DDLLockClass,
    ExplainMetrics,
    PlanNode,
    QueryPlanClass,
)
from .client import SIEClient


# =============================================================================
# EXPLAIN ANALYZE parser (deterministic fallback)
# =============================================================================


def _parse_plan_node(node_data: dict[str, Any]) -> PlanNode:
    """Recursively parse a PostgreSQL query plan node."""
    children = []
    for plan in node_data.get("Plans", []):
        children.append(_parse_plan_node(plan))

    return PlanNode(
        node_type=node_data.get("Node Type", "Unknown"),
        relation_name=node_data.get("Relation Name"),
        index_name=node_data.get("Index Name"),
        startup_cost=float(node_data.get("Startup Cost", 0.0)),
        total_cost=float(node_data.get("Total Cost", 0.0)),
        actual_rows=int(node_data.get("Actual Rows", 0)),
        actual_time_ms=float(node_data.get("Actual Total Time", 0.0)),
        shared_hit_blocks=int(node_data.get("Shared Hit Blocks", 0)),
        shared_read_blocks=int(node_data.get("Shared Read Blocks", 0)),
        children=children,
    )


def _collect_node_types(node: PlanNode, result: list[str]) -> None:
    """Walk the plan tree and collect all node types."""
    result.append(node.node_type)
    for child in node.children:
        _collect_node_types(child, result)


def _plan_summary_text(metrics: "ExplainMetrics") -> str:
    """Render a plan tree as short EXPLAIN-style text lines for SIE extract."""
    lines: list[str] = []

    def walk(node: PlanNode | None, depth: int) -> None:
        if node is None:
            return
        target = f" on {node.relation_name}" if node.relation_name else ""
        index = f" using {node.index_name}" if node.index_name else ""
        lines.append(f"{'  ' * depth}{node.node_type}{index}{target} "
                     f"(actual time={node.actual_time_ms:.3f} rows={node.actual_rows})")
        for child in node.children:
            walk(child, depth + 1)

    walk(metrics.plan_tree, 0)
    lines.append(f"Execution Time: {metrics.execution_time_ms:.3f} ms")
    return "\n".join(lines)[:2000]


def _deterministic_parse_explain(
    plan_json: list[dict] | dict,
    sql_fingerprint: str = "",
) -> ExplainMetrics:
    """
    Parse EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) output deterministically.

    This is the fallback when SIE extract is unavailable.
    """
    if isinstance(plan_json, list):
        plan_data = plan_json[0] if plan_json else {}
    else:
        plan_data = plan_json

    execution_time = float(plan_data.get("Execution Time", 0.0))
    planning_time = float(plan_data.get("Planning Time", 0.0))

    root_plan = plan_data.get("Plan", {})
    plan_node = _parse_plan_node(root_plan)

    total_cost = float(root_plan.get("Total Cost", 0.0))
    rows = int(root_plan.get("Actual Rows", 0))

    # Collect all node types
    all_nodes: list[str] = []
    _collect_node_types(plan_node, all_nodes)

    has_seq_scan = "Seq Scan" in all_nodes
    has_sort_spill = any(
        "Sort" in n and "Sort Method" in str(plan_data) and "external" in str(plan_data).lower()
        for n in all_nodes
    )

    index_scans = [n for n in all_nodes if "Index Scan" in n or "Bitmap Index Scan" in n]
    seq_scans = []
    if has_seq_scan:
        # Find relation names for seq scans
        def find_seq_scans(node: PlanNode, result: list[str]) -> None:
            if "Seq Scan" in node.node_type and node.relation_name:
                result.append(node.relation_name)
            for child in node.children:
                find_seq_scans(child, result)
        find_seq_scans(plan_node, seq_scans)

    return ExplainMetrics(
        sql_fingerprint=sql_fingerprint,
        execution_time_ms=execution_time,
        planning_time_ms=planning_time,
        total_cost=total_cost,
        rows_returned=rows,
        has_seq_scan=has_seq_scan,
        has_sort_spill=has_sort_spill,
        index_scans=list(set(index_scans)),
        seq_scans=list(set(seq_scans)),
        plan_tree=plan_node,
        raw_plan=plan_data,
    )


# =============================================================================
# DDL AST-based lock classifier (deterministic layer)
# =============================================================================


# Patterns that indicate specific PostgreSQL lock levels
_LOCK_PATTERNS: list[tuple[str, DDLLockClass, str]] = [
    # Destructive
    (r"\bDROP\s+TABLE\b", DDLLockClass.DESTRUCTIVE, "DROP TABLE is irreversible"),
    (r"\bTRUNCATE\b", DDLLockClass.DESTRUCTIVE, "TRUNCATE acquires ACCESS EXCLUSIVE and is irreversible"),
    (r"\bDROP\s+DATABASE\b", DDLLockClass.DESTRUCTIVE, "DROP DATABASE is catastrophically destructive"),
    (r"\bDROP\s+COLUMN\b", DDLLockClass.DESTRUCTIVE, "DROP COLUMN without Expand-and-Contract is risky"),

    # Table rewrite (ACCESS EXCLUSIVE + full table scan)
    (r"\bALTER\s+COLUMN\b.*\bTYPE\b", DDLLockClass.TABLE_REWRITE_BLOCKING,
     "ALTER COLUMN TYPE rewrites the entire table under ACCESS EXCLUSIVE"),
    (r"\bADD\s+CONSTRAINT\b(?!.*NOT\s+VALID)", DDLLockClass.TABLE_REWRITE_BLOCKING,
     "ADD CONSTRAINT without NOT VALID scans the full table"),
    (r"\bCREATE\s+INDEX\b(?!\s+CONCURRENTLY)", DDLLockClass.TABLE_REWRITE_BLOCKING,
     "CREATE INDEX without CONCURRENTLY acquires SHARE lock blocking writes"),

    # Metadata lock risk (brief ACCESS EXCLUSIVE)
    (r"\bADD\s+COLUMN\b", DDLLockClass.METADATA_LOCK_RISK,
     "ADD COLUMN acquires brief ACCESS EXCLUSIVE but doesn't rewrite rows"),
    (r"\bALTER\s+TABLE\b.*\bRENAME\b", DDLLockClass.METADATA_LOCK_RISK,
     "RENAME acquires ACCESS EXCLUSIVE but is very brief"),
    (r"\bADD\s+CONSTRAINT\b.*NOT\s+VALID\b", DDLLockClass.METADATA_LOCK_RISK,
     "ADD CONSTRAINT NOT VALID is safe — only acquires brief ShareUpdateExclusiveLock"),
    (r"\bCREATE\s+INDEX\s+CONCURRENTLY\b", DDLLockClass.SAFE_ONLINE,
     "CREATE INDEX CONCURRENTLY is safe online"),
    (r"\bVALIDATE\s+CONSTRAINT\b", DDLLockClass.SAFE_ONLINE,
     "VALIDATE CONSTRAINT uses ShareUpdateExclusiveLock — allows concurrent reads/writes"),
]

_LOCK_RE = [(re.compile(pattern, re.IGNORECASE | re.DOTALL), cls, reason)
            for pattern, cls, reason in _LOCK_PATTERNS]


def classify_ddl_lock_deterministic(sql: str) -> tuple[DDLLockClass, str]:
    """
    Classify DDL SQL lock risk using regex patterns.

    Returns (DDLLockClass, reason_string). Most-severe match wins.
    """
    severity_order = [
        DDLLockClass.DESTRUCTIVE,
        DDLLockClass.TABLE_REWRITE_BLOCKING,
        DDLLockClass.METADATA_LOCK_RISK,
        DDLLockClass.SAFE_ONLINE,
    ]
    matches: list[tuple[DDLLockClass, str]] = []
    for pattern, cls, reason in _LOCK_RE:
        if pattern.search(sql):
            matches.append((cls, reason))

    if not matches:
        return DDLLockClass.SAFE_ONLINE, "No lock-heavy patterns detected"

    # Return the most severe match
    for severity in severity_order:
        for cls, reason in matches:
            if cls == severity:
                return cls, reason
    return matches[0]


# =============================================================================
# Main SIE Analyzer class
# =============================================================================


class PlanAnalyzer:
    """
    Uses SIE extract + classify to analyze query plans and DDL statements.
    Falls back to deterministic parsing when SIE is unavailable.
    """

    EXPLAIN_SCHEMA = """
    Extract these fields from a PostgreSQL EXPLAIN ANALYZE JSON output:
    - execution_time_ms: float (Execution Time in ms)
    - planning_time_ms: float (Planning Time in ms)
    - total_cost: float (root Plan Total Cost)
    - rows_returned: int (root Plan Actual Rows)
    - has_seq_scan: bool (true if any Seq Scan node exists)
    - has_sort_spill: bool (true if Sort Method contains 'external')
    - index_scans: list[str] (Index Name from Index Scan nodes)
    - seq_scan_relations: list[str] (Relation Name from Seq Scan nodes)
    """

    def __init__(self, sie_client: SIEClient, no_sie: bool = False) -> None:
        self.sie = sie_client
        self.no_sie = no_sie

    async def parse_explain_json(
        self,
        plan_json: str | list | dict,
        sql_fingerprint: str = "",
    ) -> ExplainMetrics:
        """
        Parse EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) output via SIE extract.

        Falls back to deterministic parsing if SIE extract fails.
        """
        # Normalize to string for SIE
        if isinstance(plan_json, (list, dict)):
            plan_text = json.dumps(plan_json, indent=2)
            plan_data = plan_json
        else:
            plan_text = plan_json
            try:
                plan_data = json.loads(plan_json)
            except json.JSONDecodeError:
                plan_data = {}

        # Numbers always come from the real plan JSON, never from a model.
        metrics = _deterministic_parse_explain(plan_data, sql_fingerprint)

        # SIE extract tags scan nodes, tables, and indexes in a compact text
        # rendering of the plan; the entities are stored alongside the metrics.
        if self.no_sie:
            metrics.plan_class = await self.classify_query_plan(metrics)
            return metrics
        try:
            summary = _plan_summary_text(metrics)
            extracted = await self.sie.extract(summary)
            metrics.sie_entities = [
                {"label": e.get("label"), "text": e.get("text"), "score": e.get("score")}
                for e in extracted.get("entities", [])
            ]
        except Exception as exc:
            metrics.sie_entities = [{"label": "error", "text": str(exc)[:200], "score": 0.0}]

        # Classify the plan
        metrics.plan_class = await self.classify_query_plan(metrics)
        return metrics

    async def classify_query_plan(self, metrics: ExplainMetrics) -> QueryPlanClass:
        """Classify a query plan as INDEX_OPTIMAL, SEQ_SCAN_REGRESSION, or SORT_SPILL_RISK."""
        # Fast deterministic classification
        if metrics.has_seq_scan and metrics.execution_time_ms > 50:
            return QueryPlanClass.SEQ_SCAN_REGRESSION
        if metrics.has_sort_spill:
            return QueryPlanClass.SORT_SPILL_RISK

        # No Seq Scan and no spill is index-optimal by definition. In a live check SIE classify
        # labelled a 0.025 ms primary-key lookup SEQ_SCAN_REGRESSION, so it only judges the
        # ambiguous case: a Seq Scan that is still fast.
        if not metrics.has_seq_scan or self.no_sie:
            return QueryPlanClass.INDEX_OPTIMAL
        # For ambiguous cases, use SIE classify
        summary = (
            f"execution_time={metrics.execution_time_ms}ms "
            f"has_seq_scan={metrics.has_seq_scan} "
            f"has_sort_spill={metrics.has_sort_spill} "
            f"index_scans={metrics.index_scans} "
            f"total_cost={metrics.total_cost}"
        )
        try:
            result = await self.sie.classify(
                text=summary,
                classes=[c.value for c in QueryPlanClass],
            )
            label = result.get("label", QueryPlanClass.INDEX_OPTIMAL.value)
            return QueryPlanClass(label)
        except Exception:
            return QueryPlanClass.INDEX_OPTIMAL

    async def classify_ddl(self, sql: str) -> tuple[DDLLockClass, str]:
        """
        Classify DDL lock risk using deterministic rules + SIE classify.

        Returns (DDLLockClass, explanation). Deterministic layer takes precedence
        for the most severe classes (DESTRUCTIVE, TABLE_REWRITE_BLOCKING).
        """
        # Layer 1: deterministic
        det_class, det_reason = classify_ddl_lock_deterministic(sql)

        # If deterministic says DESTRUCTIVE or TABLE_REWRITE_BLOCKING, trust it
        if det_class in (DDLLockClass.DESTRUCTIVE, DDLLockClass.TABLE_REWRITE_BLOCKING):
            return det_class, det_reason

        if self.no_sie:
            return det_class, det_reason
        # Layer 2: SIE classify for lower-severity cases
        try:
            result = await self.sie.classify(
                text=sql,
                classes=[c.value for c in DDLLockClass],
            )
            label = result.get("label", det_class.value)
            reason = result.get("reason", det_reason)
            sie_class = DDLLockClass(label)
            # Return more severe of the two
            severity = {
                DDLLockClass.SAFE_ONLINE: 0,
                DDLLockClass.METADATA_LOCK_RISK: 1,
                DDLLockClass.TABLE_REWRITE_BLOCKING: 2,
                DDLLockClass.DESTRUCTIVE: 3,
            }
            if severity.get(sie_class, 0) > severity.get(det_class, 0):
                return sie_class, reason
        except Exception:
            pass

        return det_class, det_reason
