"""
Agent state schema for the Migr-Ova state machine.

The AgentState is the single source of truth passed between all graph nodes.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from ..models import (
    AgentPhase,
    ImpactAnalysis,
    MigrationPlan,
    SchemaChangeRequest,
    VerificationReport,
)


class AgentState(BaseModel):
    """Complete state of a Migr-Ova agent run."""

    # Input
    request: SchemaChangeRequest
    session_id: str

    # Current phase
    phase: AgentPhase = AgentPhase.INGEST

    # Outputs accumulated through phases
    impact_analysis: ImpactAnalysis | None = None
    migration_plan: MigrationPlan | None = None
    verification_report: VerificationReport | None = None

    # Guard state
    guard_retries: int = 0
    guard_block_reason: str | None = None

    # Self-healing loop
    heal_iterations: int = 0
    heal_failure_reason: str | None = None

    # Human approval
    human_approved: bool = False
    human_rejection_reason: str | None = None

    # Git artifact
    git_branch: str | None = None
    pr_summary: str | None = None

    # Flags
    no_sie: bool = False   # --no-sie ablation mode
    is_demo: bool = False
    demo_case: int | None = None

    # Error state
    error: str | None = None
    is_terminal: bool = False

    # Metrics
    total_sie_calls: int = 0
    total_llm_tokens: int = 0
    elapsed_seconds: float = 0.0

    class Config:
        arbitrary_types_allowed = True
