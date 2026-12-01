"""
Live PostgreSQL catalog inspector.

Queries information_schema and pg_catalog to gather table metadata:
row counts, indexes, constraints, foreign keys, column definitions, bloat.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import psycopg


@dataclass
class ColumnInfo:
    name: str
    data_type: str
    is_nullable: bool
    default: str | None
    character_maximum_length: int | None


@dataclass
class IndexInfo:
    name: str
    columns: list[str]
    is_unique: bool
    is_primary: bool
    index_type: str
    is_valid: bool = True
    is_concurrent: bool = False


@dataclass
class ConstraintInfo:
    name: str
    constraint_type: str   # CHECK, FOREIGN KEY, PRIMARY KEY, UNIQUE
    definition: str
    is_validated: bool = True


@dataclass
class TableInfo:
    schema_name: str
    table_name: str
    row_count: int
    live_tuples: int
    dead_tuples: int
    total_size_bytes: int
    columns: list[ColumnInfo] = field(default_factory=list)
    indexes: list[IndexInfo] = field(default_factory=list)
    constraints: list[ConstraintInfo] = field(default_factory=list)
    foreign_keys: list[dict] = field(default_factory=list)
    bloat_ratio: float = 0.0


class SchemaInspector:
    """Inspect live PostgreSQL schema and table statistics."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.database_url, autocommit=True)

    async def get_table_info(self, table_name: str, schema: str = "public") -> TableInfo:
        """Return comprehensive metadata for a table."""
        with self._connect() as conn:
            # Row count (fast estimate via pg_stat_user_tables)
            row = conn.execute(
                """
                SELECT n_live_tup, n_dead_tup, pg_total_relation_size(c.oid)
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                LEFT JOIN pg_stat_user_tables s ON s.relname = c.relname
                WHERE n.nspname = %s AND c.relname = %s
                """,
                (schema, table_name),
            ).fetchone()

            if row is None:
                raise ValueError(f"Table {schema}.{table_name} not found")

            live_tup, dead_tup, total_size = row

            # Exact row count (slower but accurate for seeding verification)
            count_row = conn.execute(
                f'SELECT COUNT(*) FROM "{schema}"."{table_name}"'
            ).fetchone()
            exact_count = count_row[0] if count_row else 0

            columns = self._get_columns(conn, table_name, schema)
            indexes = self._get_indexes(conn, table_name, schema)
            constraints = self._get_constraints(conn, table_name, schema)
            foreign_keys = self._get_foreign_keys(conn, table_name, schema)

            bloat = 0.0
            if live_tup and dead_tup:
                bloat = dead_tup / (live_tup + dead_tup) if (live_tup + dead_tup) > 0 else 0.0

            return TableInfo(
                schema_name=schema,
                table_name=table_name,
                row_count=exact_count,
                live_tuples=live_tup or 0,
                dead_tuples=dead_tup or 0,
                total_size_bytes=total_size or 0,
                columns=columns,
                indexes=indexes,
                constraints=constraints,
                foreign_keys=foreign_keys,
                bloat_ratio=bloat,
            )

    def _get_columns(
        self, conn: psycopg.Connection, table_name: str, schema: str
    ) -> list[ColumnInfo]:
        rows = conn.execute(
            """
            SELECT
                column_name,
                data_type,
                is_nullable,
                column_default,
                character_maximum_length
            FROM information_schema.columns
            WHERE table_schema = %s AND table_name = %s
            ORDER BY ordinal_position
            """,
            (schema, table_name),
        ).fetchall()
        return [
            ColumnInfo(
                name=r[0],
                data_type=r[1],
                is_nullable=r[2] == "YES",
                default=r[3],
                character_maximum_length=r[4],
            )
            for r in rows
        ]

    def _get_indexes(
        self, conn: psycopg.Connection, table_name: str, schema: str
    ) -> list[IndexInfo]:
        rows = conn.execute(
            """
            SELECT
                i.relname AS index_name,
                ix.indisunique,
                ix.indisprimary,
                am.amname AS index_type,
                ix.indisvalid,
                array_agg(a.attname ORDER BY k.ordinality) AS columns
            FROM pg_class t
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_index ix ON t.oid = ix.indrelid
            JOIN pg_class i ON i.oid = ix.indexrelid
            JOIN pg_am am ON am.oid = i.relam
            JOIN LATERAL unnest(ix.indkey) WITH ORDINALITY AS k(attnum, ordinality) ON TRUE
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = k.attnum
            WHERE n.nspname = %s AND t.relname = %s AND t.relkind = 'r'
            GROUP BY i.relname, ix.indisunique, ix.indisprimary, am.amname, ix.indisvalid
            ORDER BY i.relname
            """,
            (schema, table_name),
        ).fetchall()
        return [
            IndexInfo(
                name=r[0],
                is_unique=r[1],
                is_primary=r[2],
                index_type=r[3],
                is_valid=r[4],
                columns=list(r[5]),
            )
            for r in rows
        ]

    def _get_constraints(
        self, conn: psycopg.Connection, table_name: str, schema: str
    ) -> list[ConstraintInfo]:
        rows = conn.execute(
            """
            SELECT
                con.conname,
                con.contype,
                pg_get_constraintdef(con.oid, true) AS definition,
                con.convalidated
            FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_namespace ns ON ns.oid = rel.relnamespace
            WHERE ns.nspname = %s AND rel.relname = %s
            ORDER BY con.conname
            """,
            (schema, table_name),
        ).fetchall()
        type_map = {"c": "CHECK", "f": "FOREIGN KEY", "p": "PRIMARY KEY", "u": "UNIQUE"}
        return [
            ConstraintInfo(
                name=r[0],
                constraint_type=type_map.get(r[1], r[1]),
                definition=r[2],
                is_validated=r[3],
            )
            for r in rows
        ]

    def _get_foreign_keys(
        self, conn: psycopg.Connection, table_name: str, schema: str
    ) -> list[dict]:
        rows = conn.execute(
            """
            SELECT
                con.conname AS fk_name,
                kcu.column_name AS column_name,
                ccu.table_name AS referenced_table,
                ccu.column_name AS referenced_column
            FROM information_schema.table_constraints AS tc
            JOIN information_schema.key_column_usage AS kcu
                ON tc.constraint_name = kcu.constraint_name
                AND tc.table_schema = kcu.table_schema
            JOIN information_schema.constraint_column_usage AS ccu
                ON ccu.constraint_name = tc.constraint_name
                AND ccu.table_schema = tc.table_schema
            JOIN pg_constraint con
                ON con.conname = tc.constraint_name
            WHERE tc.constraint_type = 'FOREIGN KEY'
                AND tc.table_schema = %s
                AND tc.table_name = %s
            """,
            (schema, table_name),
        ).fetchall()
        return [
            {
                "fk_name": r[0],
                "column": r[1],
                "referenced_table": r[2],
                "referenced_column": r[3],
            }
            for r in rows
        ]

    def list_tables(self, schema: str = "public") -> list[str]:
        """List all user tables in a schema."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = %s AND table_type = 'BASE TABLE'
                ORDER BY table_name
                """,
                (schema,),
            ).fetchall()
            return [r[0] for r in rows]

    def get_pg_stat_statements(self, limit: int = 20) -> list[dict]:
        """Return top queries by total execution time from pg_stat_statements."""
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT
                        query,
                        calls,
                        total_exec_time,
                        mean_exec_time,
                        rows
                    FROM pg_stat_statements
                    ORDER BY total_exec_time DESC
                    LIMIT %s
                    """,
                    (limit,),
                ).fetchall()
                return [
                    {
                        "query": r[0][:200],
                        "calls": r[1],
                        "total_exec_time_ms": r[2],
                        "mean_exec_time_ms": r[3],
                        "rows": r[4],
                    }
                    for r in rows
                ]
            except Exception:
                return []
