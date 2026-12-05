"""
Core Pydantic v2 schemas used throughout migrova.

Every data structure that crosses module boundaries is typed here.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


# =============================================================================
# Enumerations
# =============================================================================


class DDLLockClass(str, Enum):
    """PostgreSQL lock risk class for a DDL statement."""
    SAFE_ONLINE = "SAFE_ONLINE"
    METADATA_LOCK_RISK = "METADATA_LOCK_RISK"
    TABLE_REWRITE_BLOCKING = "TABLE_REWRITE_BLOCKING"
    DESTRUCTIVE = "DESTRUCTIVE"


class QueryPlanClass(str, Enum):
    """Query plan risk classification."""
    INDEX_OPTIMAL = "INDEX_OPTIMAL"
    SEQ_SCAN_REGRESSION = "SEQ_SCAN_REGRESSION"
    SORT_SPILL_RISK = "SORT_SPILL_RISK"


class GuardVerdict(str, Enum):
    """Safety guardrail outcome."""
    ALLOWED = "ALLOWED"
    BLOCKED = "BLOCKED"
    WARN = "WARN"


class AgentPhase(str, Enum):
    """Migration plan phase."""
    INGEST = "INGEST"
    IMPACT_DISCOVERY = "IMPACT_DISCOVERY"
    PLANNING = "PLANNING"
    GUARDRAIL = "GUARDRAIL"
    SANDBOX_VERIFY = "SANDBOX_VERIFY"
    HUMAN_APPROVAL = "HUMAN_APPROVAL"
    COMPLETE = "COMPLETE"
    ABSTAINED = "ABSTAINED"
    FAILED = "FAILED"


class MigrationPhase(str, Enum):
    """Expand-and-Contract migration sub-phase."""
    A_EXPAND = "A_EXPAND"
    B_DUAL_WRITE = "B_DUAL_WRITE"
    C_BACKFILL = "C_BACKFILL"
    D_VALIDATE_SWITCH = "D_VALIDATE_SWITCH"
    E_CONTRACT = "E_CONTRACT"


# =============================================================================
# Codebase Impact
# =============================================================================


class ImpactSite(BaseModel):
    """A single code location that references the migrating table/column."""
    file_path: str
    function_name: str | None = None
    class_name: str | None = None
    line_start: int
    line_end: int
    snippet: str = Field(max_length=2000)
    impact_type: Literal["ORM_MODEL", "RAW_SQL", "MIGRATION", "SERIALIZER", "VIEW", "TEST", "OTHER"]
    relevance_score: float = Field(ge=0.0, le=1.0)
    rerank_score: float | None = None
    table_names: list[str] = Field(default_factory=list)
    column_names: list[str] = Field(default_factory=list)


class ImpactAnalysis(BaseModel):
    """Full impact analysis result for a schema change request."""
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    target_table: str
    target_columns: list[str]
    impact_sites: list[ImpactSite]
    total_files_scanned: int
    retrieval_recall_estimate: float | None = None
    sie_confidence: float | None = None
    should_abstain: bool = False
    abstain_reason: str | None = None
    decide_detail: dict[str, Any] = Field(default_factory=dict)
    clarifying_questions: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)


# =============================================================================
# Migration Plan
# =============================================================================


class MigrationStatement(BaseModel):
    """A single SQL statement within a migration phase."""
    sql: str
    description: str
    phase: MigrationPhase
    lock_class: DDLLockClass | None = None
    guard_verdict: GuardVerdict | None = None
    guard_reason: str | None = None
    is_safe: bool = True


class CodePatch(BaseModel):
    """An application code patch (ORM model, view, serializer, etc.)."""
    file_path: str
    original_snippet: str
    patched_snippet: str
    description: str
    phase: MigrationPhase


class BackfillScript(BaseModel):
    """Idempotent keyset-paginated backfill script."""
    sql_template: str = Field(description="SQL with :batch_size and :last_id params")
    description: str
    estimated_total_rows: int
    batch_size: int = 5000
    sleep_seconds: float = 0.1


class MigrationPlan(BaseModel):
    """Complete multi-phase Expand-and-Contract migration plan."""
    plan_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    request_id: str
    target_table: str
    target_columns: list[str]
    change_description: str
    phases: list[MigrationPhase]
    statements: list[MigrationStatement]
    code_patches: list[CodePatch]
    backfill_script: BackfillScript | None = None
    estimated_duration_seconds: int | None = None
    llm_model: str | None = None
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    guard_blocked: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)


# =============================================================================
# Lock Telemetry
# =============================================================================


class LockEvent(BaseModel):
    """A single lock wait event captured during migration."""
    timestamp: datetime
    pid: int
    lock_type: str
    relation: str | None = None
    wait_duration_ms: float
    query_snippet: str | None = None
    is_blocking: bool = False


class LockTelemetry(BaseModel):
    """Aggregated lock telemetry from a migration run."""
    migration_id: str
    start_time: datetime
    end_time: datetime
    duration_seconds: float
    max_access_exclusive_ms: float = 0.0
    total_lock_events: int = 0
    blocked_queries: int = 0
    lock_timeout_events: int = 0
    lock_events: list[LockEvent] = Field(default_factory=list)
    max_wait_ms: float = 0.0                      # longest observed lock wait by any session
    samples: int = 0                              # pg_locks polls taken
    max_ae_statement_ms: float = 0.0              # client-timed ACCESS EXCLUSIVE statements
    concurrent_query_failures: int = 0
    p95_query_latency_ms: float | None = None
    p99_query_latency_ms: float | None = None
    load_summary: dict[str, Any] = Field(default_factory=dict)


# =============================================================================
# EXPLAIN ANALYZE Metrics
# =============================================================================


class PlanNode(BaseModel):
    """A single node in a PostgreSQL query plan tree."""
    node_type: str
    relation_name: str | None = None
    index_name: str | None = None
    startup_cost: float = 0.0
    total_cost: float = 0.0
    actual_rows: int = 0
    actual_time_ms: float = 0.0
    shared_hit_blocks: int = 0
    shared_read_blocks: int = 0
    children: list["PlanNode"] = Field(default_factory=list)


class ExplainMetrics(BaseModel):
    """Structured EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) output."""
    query_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    sql_fingerprint: str
    plan_class: QueryPlanClass | None = None
    execution_time_ms: float
    planning_time_ms: float
    total_cost: float
    rows_returned: int
    has_seq_scan: bool = False
    has_sort_spill: bool = False
    index_scans: list[str] = Field(default_factory=list)
    seq_scans: list[str] = Field(default_factory=list)
    plan_tree: PlanNode | None = None
    raw_plan: dict[str, Any] | None = None
    sie_entities: list[dict[str, Any]] = Field(default_factory=list)
    captured_at: datetime = Field(default_factory=datetime.utcnow)


class ExplainDiff(BaseModel):
    """Before/after EXPLAIN ANALYZE comparison."""
    query_sql: str
    before: ExplainMetrics
    after: ExplainMetrics
    execution_time_delta_ms: float
    is_regression: bool = False
    regression_reason: str | None = None


# =============================================================================
# Verification Gates
# =============================================================================


class VerificationGate(BaseModel):
    """Result of a single verification gate check."""
    gate_name: str
    passed: bool
    actual_value: Any = None
    threshold: Any = None
    details: str = ""


class VerificationReport(BaseModel):
    """Full 5-gate verification result for a migration run."""
    session_id: str
    migration_id: str
    target_table: str
    overall_passed: bool

    # Gate 1: Zero concurrent query failures
    gate_zero_failures: VerificationGate
    # Gate 2: Strict lock ceiling
    gate_lock_ceiling: VerificationGate
    # Gate 3: No query-plan regressions
    gate_plan_regression: VerificationGate
    # Gate 4: Data integrity
    gate_data_integrity: VerificationGate
    # Gate 5: Application test suite green
    gate_test_suite: VerificationGate

    lock_telemetry: LockTelemetry | None = None
    explain_diffs: list[ExplainDiff] = Field(default_factory=list)
    execution_log: dict[str, Any] = Field(default_factory=dict)
    test_summary: str | None = None
    duration_seconds: float = 0.0
    created_at: datetime = Field(default_factory=datetime.utcnow)

    @property
    def all_gates(self) -> list[VerificationGate]:
        return [
            self.gate_zero_failures,
            self.gate_lock_ceiling,
            self.gate_plan_regression,
            self.gate_data_integrity,
            self.gate_test_suite,
        ]


# =============================================================================
# Audit Log
# =============================================================================


class AuditEntry(BaseModel):
    """Immutable audit log entry for a single tool call or agent decision."""
    entry_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    session_id: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    guard_verdict: GuardVerdict | None = None
    guard_reason: str | None = None
    lock_telemetry_summary: dict[str, Any] | None = None
    human_decision: Literal["approved", "rejected", "pending", "not_required"] = "not_required"
    human_reason: str | None = None
    exit_status: Literal["success", "failure", "blocked", "abstained"] = "success"
    error_message: str | None = None
    duration_ms: float | None = None
    sie_calls: int = 0
    llm_tokens_used: int = 0


# =============================================================================
# Schema Change Request
# =============================================================================


class SchemaChangeRequest(BaseModel):
    """Input to the Migr-Ova agent."""
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    description: str = Field(description="Natural language description of the schema change")
    target_table: str
    target_columns: list[str] = Field(default_factory=list)
    database_url: str | None = None   # Overrides config if provided
    repo_path: str | None = None       # Overrides config if provided
    # Optional: direct SQL hint (agent will verify/improve it)
    naive_sql_hint: str | None = None
    # Verification inputs, authored with the request (like a ticket's acceptance criteria)
    explain_queries: list[str] = Field(default_factory=list)
    integrity_checks: list[dict[str, str]] = Field(default_factory=list)   # {"name", "sql"} -> must return 0
    expect_plan_improvement: bool = False
    min_speedup: float = 10.0
    test_command: list[str] = Field(default_factory=list)
    ground_truth_files: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.utcnow)


# =============================================================================
# SIE Usage Telemetry
# =============================================================================


class SIECallRecord(BaseModel):
    """Record of a single SIE API call."""
    call_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    capability: Literal["embed", "rerank", "extract", "classify", "decide", "guard"]
    model_id: str
    endpoint: str
    latency_ms: float
    success: bool
    error: str | None = None
    input_size: int = 0   # tokens or characters
    output_size: int = 0
    credits: float = 0.0  # SIE credits_charged_decimal from the response
    timestamp: datetime = Field(default_factory=datetime.utcnow)


class SIEUsageSummary(BaseModel):
    """Aggregated SIE usage for a session."""
    session_id: str
    total_calls: int = 0
    calls_by_capability: dict[str, int] = Field(default_factory=dict)
    total_latency_ms: float = 0.0
    avg_latency_ms: float = 0.0
    errors: int = 0
    total_credits: float = 0.0
    records: list[SIECallRecord] = Field(default_factory=list)
