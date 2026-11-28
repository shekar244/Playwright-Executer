-- DESTRUCTIVE: removes every application-owned Amplify SQLite table.
-- Run only during a maintenance window and never concatenate this with production backups.
PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

DROP TABLE IF EXISTS report_shares;
DROP TABLE IF EXISTS scheduler_executions;
DROP TABLE IF EXISTS scheduler_jobs;
DROP TABLE IF EXISTS activity_log;
DROP TABLE IF EXISTS user_sessions;
DROP TABLE IF EXISTS users;

COMMIT;
PRAGMA foreign_keys = ON;
