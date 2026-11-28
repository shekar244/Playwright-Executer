-- Current Amplify SQLite schema. Safe to run on an empty database and idempotent on the current schema.
PRAGMA foreign_keys = ON;
BEGIN;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    email TEXT,
    password_hash TEXT NOT NULL,
    is_admin INTEGER DEFAULT 0,
    is_active INTEGER DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    last_login_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    ip_address TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_activity_user
    ON activity_log(user_id);
CREATE INDEX IF NOT EXISTS idx_activity_action
    ON activity_log(action);
CREATE INDEX IF NOT EXISTS idx_activity_created
    ON activity_log(created_at);

CREATE TABLE IF NOT EXISTS scheduler_jobs (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    definition TEXT NOT NULL,
    hook_token_hash TEXT UNIQUE,
    hook_token_hint TEXT,
    last_run_at TEXT,
    last_run_id TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_scheduler_jobs_user
    ON scheduler_jobs(user_id, enabled);
CREATE INDEX IF NOT EXISTS idx_scheduler_jobs_hook
    ON scheduler_jobs(hook_token_hash);

CREATE TABLE IF NOT EXISTS scheduler_executions (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    trigger_type TEXT NOT NULL,
    trigger_key TEXT NOT NULL,
    status TEXT NOT NULL,
    run_id TEXT,
    error TEXT,
    run_status TEXT,
    outcome TEXT,
    notification_status TEXT,
    notification_error TEXT,
    notified_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT,
    finished_at TEXT,
    FOREIGN KEY(job_id) REFERENCES scheduler_jobs(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
    UNIQUE(job_id, trigger_key)
);

CREATE INDEX IF NOT EXISTS idx_scheduler_executions_user
    ON scheduler_executions(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_scheduler_executions_recent
    ON scheduler_executions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_scheduler_executions_job
    ON scheduler_executions(job_id, created_at DESC);

CREATE TABLE IF NOT EXISTS report_shares (
    token_hash TEXT PRIMARY KEY,
    directory TEXT NOT NULL,
    entry_file TEXT NOT NULL,
    sandbox INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
);

CREATE INDEX IF NOT EXISTS idx_report_shares_expiry
    ON report_shares(expires_at);

COMMIT;
