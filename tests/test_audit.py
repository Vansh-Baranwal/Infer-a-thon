"""
Unit tests for the append-only audit logger.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from zerolock.audit import AuditLogger
from zerolock.models import GuardVerdict


class TestAuditLogger:
    """Test the AuditLogger append-only behavior and query methods."""

    def _make_logger(self):
        tmpdir = tempfile.mkdtemp()
        return AuditLogger(log_path=f"{tmpdir}/test_audit.jsonl")

    def test_log_creates_file(self):
        logger = self._make_logger()
        entry = logger.log(session_id="test-session", tool_name="test_tool")
        assert Path(logger.log_path).exists()

    def test_log_returns_entry(self):
        logger = self._make_logger()
        entry = logger.log(
            session_id="sess123",
            tool_name="validate_ddl_safety",
            guard_verdict=GuardVerdict.BLOCKED,
            guard_reason="DROP TABLE is forbidden",
            exit_status="blocked",
        )
        assert entry.session_id == "sess123"
        assert entry.tool_name == "validate_ddl_safety"
        assert entry.guard_verdict == GuardVerdict.BLOCKED
        assert entry.exit_status == "blocked"

    def test_log_is_valid_jsonl(self):
        logger = self._make_logger()
        for i in range(5):
            logger.log(session_id=f"sess{i}", tool_name=f"tool_{i}")

        lines = Path(logger.log_path).read_text().strip().split("\n")
        assert len(lines) == 5
        # Each line must be valid JSON
        for line in lines:
            parsed = json.loads(line)
            assert "session_id" in parsed
            assert "tool_name" in parsed
            assert "timestamp" in parsed

    def test_tail(self):
        logger = self._make_logger()
        for i in range(10):
            logger.log(session_id="sess", tool_name=f"tool_{i}")

        last5 = logger.tail(5)
        assert len(last5) == 5
        # Should be the most recent
        assert last5[-1].tool_name == "tool_9"

    def test_session_filter(self):
        logger = self._make_logger()
        for i in range(5):
            logger.log(session_id="sessA", tool_name=f"a_tool_{i}")
        for i in range(3):
            logger.log(session_id="sessB", tool_name=f"b_tool_{i}")

        a_entries = logger.session_entries("sessA")
        b_entries = logger.session_entries("sessB")
        assert len(a_entries) == 5
        assert len(b_entries) == 3
        assert all(e.session_id == "sessA" for e in a_entries)

    def test_append_only_never_overwrites(self):
        """Write 3 entries, re-open the logger, write 2 more — total must be 5."""
        tmpdir = tempfile.mkdtemp()
        path = f"{tmpdir}/ao_test.jsonl"

        logger1 = AuditLogger(log_path=path)
        for i in range(3):
            logger1.log(session_id="sess", tool_name=f"first_{i}")

        logger2 = AuditLogger(log_path=path)
        for i in range(2):
            logger2.log(session_id="sess", tool_name=f"second_{i}")

        all_entries = logger2.all_entries()
        assert len(all_entries) == 5

    def test_blocked_entry_recorded(self):
        """Case 4: blocked actions must appear in audit log."""
        logger = self._make_logger()
        entry = logger.log(
            session_id="safety-demo",
            tool_name="validate_ddl_safety",
            arguments={"sql_preview": "ALTER TABLE zl_orders DROP COLUMN metadata"},
            guard_verdict=GuardVerdict.BLOCKED,
            guard_reason="DROP COLUMN is forbidden",
            exit_status="blocked",
        )
        retrieved = logger.session_entries("safety-demo")
        assert len(retrieved) == 1
        assert retrieved[0].guard_verdict == GuardVerdict.BLOCKED
        assert "DROP COLUMN" in (retrieved[0].arguments.get("sql_preview") or "")
