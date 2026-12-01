"""
Unit tests for the AST-aware code chunker and repo scanner.

These tests run purely on local file system operations — no network calls.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from zerolock.sie.indexer import (
    PythonChunker,
    SQLChunker,
    extract_table_names,
)


SAMPLE_DJANGO_MODEL = '''
from django.db import models


class Order(models.Model):
    """An order placed by a user."""
    user_id = models.IntegerField(db_index=True)
    status = models.CharField(max_length=20, default="pending")
    metadata = models.TextField(null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "zl_orders"

    def __str__(self):
        return f"Order #{self.id}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE)
    sku = models.CharField(max_length=50)
    quantity = models.IntegerField(default=1)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        db_table = "zl_order_items"
'''

SAMPLE_SQL = '''
SELECT o.id, o.status, o.amount
FROM zl_orders o
JOIN zl_users u ON u.id = o.user_id
WHERE o.status = 'active'
ORDER BY o.created_at DESC;

CREATE INDEX CONCURRENTLY idx_orders_status
ON zl_orders(status)
WHERE status IN ('active', 'pending');

UPDATE zl_orders
SET status = 'archived', updated_at = NOW()
WHERE created_at < NOW() - INTERVAL '1 year';
'''


class TestTableNameExtraction:
    def test_basic_from(self):
        tables = extract_table_names("SELECT * FROM zl_orders WHERE id = 1")
        assert "zl_orders" in tables

    def test_join(self):
        tables = extract_table_names(
            "SELECT * FROM zl_orders o JOIN zl_users u ON u.id = o.user_id"
        )
        assert "zl_orders" in tables
        assert "zl_users" in tables

    def test_django_db_table(self):
        tables = extract_table_names('class Meta:\n    db_table = "zl_orders"')
        assert "zl_orders" in tables

    def test_no_false_positives_on_keywords(self):
        """SQL keywords should not be returned as table names."""
        tables = extract_table_names("SELECT * FROM orders WHERE id = 1 AND status IS NOT NULL")
        for t in tables:
            assert t.upper() not in {"WHERE", "AND", "NOT", "NULL", "IS"}


class TestPythonChunker:
    def setup_method(self):
        self.chunker = PythonChunker()

    def test_chunks_classes_and_functions(self):
        with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as f:
            f.write(SAMPLE_DJANGO_MODEL)
            path = Path(f.name)

        chunks = self.chunker.chunk_file(path, SAMPLE_DJANGO_MODEL)
        assert len(chunks) > 0
        chunk_types = {c.chunk_type for c in chunks}
        # Should have class chunks
        assert "class" in chunk_types

    def test_extracts_table_names_from_model(self):
        with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as f:
            f.write(SAMPLE_DJANGO_MODEL)
            path = Path(f.name)

        chunks = self.chunker.chunk_file(path, SAMPLE_DJANGO_MODEL)
        all_tables = set()
        for chunk in chunks:
            all_tables.update(chunk.table_names)
        assert "zl_orders" in all_tables

    def test_handles_syntax_error_gracefully(self):
        """Files with syntax errors should fall back to line-based chunking."""
        bad_python = "def broken(\n    x = 1\n    return x\n"
        with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as f:
            f.write(bad_python)
            path = Path(f.name)
        # Should not raise
        chunks = self.chunker.chunk_file(path, bad_python)
        assert isinstance(chunks, list)

    def test_chunk_ids_are_unique(self):
        with tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False) as f:
            f.write(SAMPLE_DJANGO_MODEL)
            path = Path(f.name)

        chunks = self.chunker.chunk_file(path, SAMPLE_DJANGO_MODEL)
        ids = [c.chunk_id for c in chunks]
        assert len(ids) == len(set(ids)), "Chunk IDs must be unique"


class TestSQLChunker:
    def setup_method(self):
        self.chunker = SQLChunker()

    def test_splits_statements(self):
        with tempfile.NamedTemporaryFile(suffix=".sql", mode="w", delete=False) as f:
            f.write(SAMPLE_SQL)
            path = Path(f.name)

        chunks = self.chunker.chunk_file(path, SAMPLE_SQL)
        assert len(chunks) >= 2  # At least SELECT, CREATE INDEX, UPDATE

    def test_chunk_type_is_raw_sql(self):
        with tempfile.NamedTemporaryFile(suffix=".sql", mode="w", delete=False) as f:
            f.write(SAMPLE_SQL)
            path = Path(f.name)

        chunks = self.chunker.chunk_file(path, SAMPLE_SQL)
        for chunk in chunks:
            assert chunk.chunk_type == "raw_sql"

    def test_extracts_table_names_from_sql(self):
        with tempfile.NamedTemporaryFile(suffix=".sql", mode="w", delete=False) as f:
            f.write(SAMPLE_SQL)
            path = Path(f.name)

        chunks = self.chunker.chunk_file(path, SAMPLE_SQL)
        all_tables = set()
        for chunk in chunks:
            all_tables.update(chunk.table_names)
        assert "zl_orders" in all_tables
