"""
Append-only JSONL audit logger.

Every tool call, guardrail decision, and human action is written here.
The file is never modified — only appended to.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .models import AuditEntry, GuardVerdict


class AuditLogger:
    """Thread-safe append-only JSONL audit logger."""

    def __init__(self, log_path: str = "logs/audit_log.jsonl") -> None:
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def log(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        guard_verdict: GuardVerdict | None = None,
        guard_reason: str | None = None,
        lock_telemetry_summary: dict[str, Any] | None = None,
        human_decision: Literal["approved", "rejected", "pending", "not_required"] = "not_required",
        human_reason: str | None = None,
        exit_status: Literal["success", "failure", "blocked", "abstained"] = "success",
        error_message: str | None = None,
        duration_ms: float | None = None,
        sie_calls: int = 0,
        llm_tokens_used: int = 0,
    ) -> AuditEntry:
        """Write a single audit entry and return it."""
        entry = AuditEntry(
            session_id=session_id,
            tool_name=tool_name,
            arguments=arguments or {},
            guard_verdict=guard_verdict,
            guard_reason=guard_reason,
            lock_telemetry_summary=lock_telemetry_summary,
            human_decision=human_decision,
            human_reason=human_reason,
            exit_status=exit_status,
            error_message=error_message,
            duration_ms=duration_ms,
            sie_calls=sie_calls,
            llm_tokens_used=llm_tokens_used,
        )
        self._append(entry)
        return entry

    def _append(self, entry: AuditEntry) -> None:
        """Append entry to the JSONL file, thread-safely."""
        line = entry.model_dump_json() + "\n"
        with self._lock:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line)

    def tail(self, n: int = 20) -> list[AuditEntry]:
        """Return the last n audit entries."""
        if not self.log_path.exists():
            return []
        lines: list[str] = []
        with open(self.log_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    lines.append(line)
        tail_lines = lines[-n:]
        entries = []
        for line in tail_lines:
            try:
                entries.append(AuditEntry.model_validate_json(line))
            except Exception:
                pass
        return entries

    def all_entries(self) -> list[AuditEntry]:
        """Return all audit entries."""
        return self.tail(n=1_000_000)

    def session_entries(self, session_id: str) -> list[AuditEntry]:
        """Return all entries for a specific session."""
        return [e for e in self.all_entries() if e.session_id == session_id]


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_logger: AuditLogger | None = None


def get_audit_logger(log_path: str | None = None) -> AuditLogger:
    """Return the singleton audit logger, initializing it if needed."""
    global _logger
    if _logger is None:
        from .config import get_settings
        path = log_path or get_settings().audit_log_path
        _logger = AuditLogger(log_path=path)
    return _logger
