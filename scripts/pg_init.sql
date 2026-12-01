-- PostgreSQL initialization script run on first container start.
-- Creates pg_stat_statements extension and verifies setup.

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

-- Tune for realistic testing
ALTER SYSTEM SET log_lock_waits = on;
ALTER SYSTEM SET deadlock_timeout = '1s';

-- Confirm
SELECT extname, extversion FROM pg_extension WHERE extname = 'pg_stat_statements';
