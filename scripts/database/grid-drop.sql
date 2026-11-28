-- DESTRUCTIVE: removes every application-owned Grid coordinator PostgreSQL table.
-- This also removes legacy "workers" data from deployments older than the runner rename.
BEGIN;

DROP TABLE IF EXISTS test_queue CASCADE;
DROP TABLE IF EXISTS test_runs CASCADE;
DROP TABLE IF EXISTS runners CASCADE;
DROP TABLE IF EXISTS workers CASCADE;

COMMIT;
