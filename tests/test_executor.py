"""Offline tests for the migration executor's SQL splitter and lock-mode table."""

from __future__ import annotations

import pytest

from migrova.db.executor import lock_mode_for, split_sql


class TestSplitSql:
    def test_splits_top_level_statements(self):
        assert split_sql("SELECT 1; SELECT 2;") == ["SELECT 1", "SELECT 2"]

    def test_keeps_dollar_quoted_function_body_whole(self):
        script = (
            "CREATE FUNCTION f() RETURNS trigger AS $$ BEGIN NEW.x := 1; RETURN NEW; END; $$ LANGUAGE plpgsql;"
            "CREATE TRIGGER t BEFORE INSERT ON x FOR EACH ROW EXECUTE FUNCTION f();"
        )
        parts = split_sql(script)
        assert len(parts) == 2
        assert parts[0].count(";") == 3  # all three semicolons inside $$ stay in the body

    def test_tagged_dollar_quotes_and_string_literals(self):
        script = "DO $body$ BEGIN RAISE NOTICE 'a;b'; END $body$; SELECT 'x;y'"
        assert split_sql(script) == ["DO $body$ BEGIN RAISE NOTICE 'a;b'; END $body$", "SELECT 'x;y'"]

    def test_escaped_quote_and_comments(self):
        script = "SELECT 'it''s; fine'; -- trailing; comment\n/* block; */ SELECT 2"
        assert split_sql(script) == ["SELECT 'it''s; fine'", "SELECT 2"]


class TestLockModes:
    @pytest.mark.parametrize("sql,mode", [
        ("CREATE INDEX CONCURRENTLY i ON t (a)", "ShareUpdateExclusiveLock"),
        ("CREATE INDEX i ON t (a)", "ShareLock"),
        ("ALTER TABLE t VALIDATE CONSTRAINT c", "ShareUpdateExclusiveLock"),
        ("ALTER TABLE t ADD COLUMN x int", "AccessExclusiveLock"),
        ("ALTER TABLE t ADD CONSTRAINT c CHECK (a > 0) NOT VALID", "AccessExclusiveLock"),
        ("ALTER TABLE t ADD CONSTRAINT f FOREIGN KEY (a) REFERENCES u (id) NOT VALID", "ShareRowExclusiveLock"),
        ("CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW EXECUTE FUNCTION f()", "ShareRowExclusiveLock"),
        ("DO $$ BEGIN CREATE TRIGGER tr BEFORE INSERT ON t FOR EACH ROW EXECUTE FUNCTION f(); END $$",
         "ShareRowExclusiveLock"),
        ("DO $$ BEGIN ALTER TABLE t ADD COLUMN x int; END $$", "AccessExclusiveLock"),
        ("UPDATE t SET a = 1 WHERE id = 2", "RowExclusiveLock"),
        ("CREATE OR REPLACE FUNCTION f() RETURNS int AS $$ SELECT 1 $$ LANGUAGE sql", "none"),
    ])
    def test_lock_mode(self, sql, mode):
        assert lock_mode_for(sql) == mode


def test_backfill_placeholders_are_cast_to_bigint():
    """Regression: psycopg sends small ints as smallint; :last_id + :batch_size overflowed at id 32,767."""
    import inspect

    from migrova.db.executor import MigrationExecutor

    src = inspect.getsource(MigrationExecutor.run_backfill)
    assert '"%(last_id)s::bigint"' in src and '"%(batch_size)s::bigint"' in src
