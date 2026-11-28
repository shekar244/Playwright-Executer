"""Database setup and initialization."""
import sqlite3
from pathlib import Path
from amplify_server.config import settings

def get_db_connection():
    """Get SQLite database connection."""
    db_path = settings.DATABASE_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def init_db():
    """Initialize database schema."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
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
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token_hash TEXT NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            detail TEXT,
            ip_address TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_activity_user ON activity_log(user_id)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_activity_action ON activity_log(action)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_activity_created ON activity_log(created_at)
    """)

    cursor.execute("""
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
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_scheduler_jobs_user ON scheduler_jobs(user_id, enabled)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_scheduler_jobs_hook ON scheduler_jobs(hook_token_hash)
    """)
    cursor.execute("""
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
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_scheduler_executions_user
        ON scheduler_executions(user_id, created_at DESC)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_scheduler_executions_recent
        ON scheduler_executions(created_at DESC)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_scheduler_executions_job
        ON scheduler_executions(job_id, created_at DESC)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS report_shares (
            token_hash TEXT PRIMARY KEY,
            directory TEXT NOT NULL,
            entry_file TEXT NOT NULL,
            sandbox INTEGER NOT NULL DEFAULT 1,
            created_by INTEGER,
            expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_report_shares_expiry ON report_shares(expires_at)
    """)

    _migrate(cursor)

    conn.commit()
    conn.close()

def _migrate(cursor):
    """Add columns that may be missing from older databases."""
    existing = {row[1] for row in cursor.execute("PRAGMA table_info(users)").fetchall()}
    migrations = {
        "is_admin":      "ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0",
        "is_active":     "ALTER TABLE users ADD COLUMN is_active INTEGER DEFAULT 1",
        "last_login_at": "ALTER TABLE users ADD COLUMN last_login_at TIMESTAMP",
        "must_change_password": "ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0",
    }
    for col, ddl in migrations.items():
        if col not in existing:
            cursor.execute(ddl)
    scheduler_tables = {row[0] for row in cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('scheduler_jobs', 'scheduler_executions')"
    ).fetchall()}
    if "scheduler_executions" in scheduler_tables:
        execution_columns = {row[1] for row in cursor.execute(
            "PRAGMA table_info(scheduler_executions)"
        ).fetchall()}
        additions = {
            "run_status": "ALTER TABLE scheduler_executions ADD COLUMN run_status TEXT",
            "outcome": "ALTER TABLE scheduler_executions ADD COLUMN outcome TEXT",
            "notification_status": "ALTER TABLE scheduler_executions ADD COLUMN notification_status TEXT",
            "notification_error": "ALTER TABLE scheduler_executions ADD COLUMN notification_error TEXT",
            "notified_at": "ALTER TABLE scheduler_executions ADD COLUMN notified_at TEXT",
        }
        for column, ddl in additions.items():
            if column not in execution_columns:
                cursor.execute(ddl)

if __name__ == "__main__":
    init_db()
    print("Database initialized.")
