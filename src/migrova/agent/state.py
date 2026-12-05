"""Agent state passed between the orchestrator's phases."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..models import (
    AgentPhase,
    ExplainMetrics,
    ImpactAnalysis,
    MigrationPlan,
    SchemaChangeRequest,
    VerificationReport,
)


class AgentState(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    request: SchemaChangeRequest
    session_id: str
    phase: AgentPhase = AgentPhase.INGEST

    schema_info: str = ""
    baseline_explain: list[ExplainMetrics] = Field(default_factory=list)
    explain_findings: str = ""
    impact_analysis: ImpactAnalysis | None = None
    context_blocks: list[str] = Field(default_factory=list)
    retrieved_files: list[str] = Field(default_factory=list)
    migration_plan: MigrationPlan | None = None
    verification_report: VerificationReport | None = None
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    patch_results: list[dict[str, Any]] = Field(default_factory=list)

    heal_iterations: int = 0
    heal_feedback: str | None = None

    human_approved: bool = False
    human_rejection_reason: str | None = None
    git_branch: str | None = None
    git_commit: str | None = None
    pr_summary_path: str | None = None
    report_path: str | None = None

    no_sie: bool = False
    error: str | None = None
    is_terminal: bool = False

    total_sie_calls: int = 0
    total_llm_tokens: int = 0
    llm_input_tokens: int = 0
    llm_output_tokens: int = 0
    elapsed_seconds: float = 0.0
    phase_seconds: dict[str, float] = Field(default_factory=dict)
