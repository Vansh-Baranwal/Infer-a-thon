"""Pydantic Settings configuration loader for ZeroLock."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All ZeroLock configuration loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # -------------------------------------------------------------------------
    # SIE
    # -------------------------------------------------------------------------
    sie_api_key: str = Field(default="", description="SIE API key from console.superlinked.com")
    sie_base_url: str = Field(
        default="https://api.superlinked.com",
        description="SIE base URL (Serverless or self-hosted)",
    )
    sie_confidence_threshold: float = Field(
        default=0.75,
        ge=0.0,
        le=1.0,
        description="Minimum SIE decide confidence before agent abstains",
    )

    # -------------------------------------------------------------------------
    # Frontier LLM
    # -------------------------------------------------------------------------
    llm_provider: Literal["anthropic", "openai", "google"] = Field(
        default="anthropic",
        description="LLM provider: anthropic | openai | google",
    )
    llm_model: str = Field(
        default="claude-3-5-sonnet-20241022",
        description="Exact model identifier passed to litellm",
    )
    llm_api_key: str = Field(default="", description="LLM API key")
    anthropic_api_key: str = Field(default="", description="Anthropic API key (overrides llm_api_key)")
    openai_api_key: str = Field(default="", description="OpenAI API key (overrides llm_api_key)")

    # -------------------------------------------------------------------------
    # PostgreSQL
    # -------------------------------------------------------------------------
    database_url: str = Field(
        default="postgresql://zerolock:zerolock@localhost:5432/zerolock",
        description="PostgreSQL connection URL",
    )
    database_host: str = Field(default="localhost")
    database_port: int = Field(default=5432)
    database_name: str = Field(default="zerolock")
    database_user: str = Field(default="zerolock")
    database_password: str = Field(default="zerolock")

    # -------------------------------------------------------------------------
    # Qdrant
    # -------------------------------------------------------------------------
    qdrant_url: str = Field(
        default="",
        description="Qdrant URL; empty string = in-memory mode",
    )

    # -------------------------------------------------------------------------
    # Agent behaviour
    # -------------------------------------------------------------------------
    agent_max_heal_iterations: int = Field(default=3, ge=1, le=10)
    agent_max_guard_retries: int = Field(default=2, ge=0, le=5)
    migration_lock_timeout_ms: int = Field(default=2000, ge=100)
    migration_statement_timeout_ms: int = Field(default=30000, ge=1000)
    backfill_batch_size: int = Field(default=5000, ge=100)
    backfill_sleep_seconds: float = Field(default=0.1, ge=0.0)

    # -------------------------------------------------------------------------
    # Target repository
    # -------------------------------------------------------------------------
    target_repo_path: str = Field(default=".workspace/target_repo")
    target_repo_url: str = Field(
        default="https://github.com/netbox-community/netbox.git"
    )
    target_repo_commit: str = Field(default="v3.7.4")

    # -------------------------------------------------------------------------
    # Paths
    # -------------------------------------------------------------------------
    audit_log_path: str = Field(default="logs/audit_log.jsonl")
    reports_dir: str = Field(default="reports")
    vector_store_path: str = Field(default=".workspace/vector_store")

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------
    @property
    def effective_llm_api_key(self) -> str:
        """Return the most specific API key available."""
        if self.llm_provider == "anthropic" and self.anthropic_api_key:
            return self.anthropic_api_key
        if self.llm_provider == "openai" and self.openai_api_key:
            return self.openai_api_key
        return self.llm_api_key

    @property
    def litellm_model(self) -> str:
        """Return litellm-compatible model string."""
        provider_prefix = {
            "anthropic": "",        # litellm uses model name directly for anthropic
            "openai": "",           # same for openai
            "google": "gemini/",
        }
        return f"{provider_prefix.get(self.llm_provider, '')}{self.llm_model}"

    @field_validator("sie_confidence_threshold")
    @classmethod
    def validate_threshold(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("sie_confidence_threshold must be between 0 and 1")
        return v


# ---------------------------------------------------------------------------
# SIE Models YAML config
# ---------------------------------------------------------------------------

def load_sie_models_config(path: str = "config/sie_models.yaml") -> dict:
    """Load SIE model slugs and endpoint paths from YAML."""
    config_path = Path(path)
    if not config_path.exists():
        # Try relative to project root
        project_root = Path(__file__).parent.parent.parent
        config_path = project_root / path
    if not config_path.exists():
        raise FileNotFoundError(f"SIE models config not found: {path}")
    with open(config_path) as f:
        return yaml.safe_load(f)


def load_policy_config(path: str = "config/policy.yaml") -> dict:
    """Load action policy from YAML."""
    config_path = Path(path)
    if not config_path.exists():
        project_root = Path(__file__).parent.parent.parent
        config_path = project_root / path
    if not config_path.exists():
        raise FileNotFoundError(f"Policy config not found: {path}")
    with open(config_path) as f:
        return yaml.safe_load(f)


# Singleton settings instance
_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the singleton Settings instance."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
