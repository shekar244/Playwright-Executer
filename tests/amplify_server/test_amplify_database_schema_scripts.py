"""The operator reset scripts must create exactly the application's current SQLite schema."""
import sqlite3
from pathlib import Path

from amplify_server.config import settings
from amplify_server.models.db import init_db

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts" / "database"
APP_TABLES = {
    "users", "user_sessions", "activity_log", "scheduler_jobs",
    "scheduler_executions", "report_shares",
}


def schema(connection):
    tables = {
        row[0]: {
            column[1]: (column[2].upper(), bool(column[3]), column[4], bool(column[5]))
            for column in connection.execute(f"PRAGMA table_info({row[0]})")
        }
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    indexes = {}
    for table in tables:
        for row in connection.execute(f"PRAGMA index_list('{table}')").fetchall():
            columns = tuple(
                item[2] for item in connection.execute(f"PRAGMA index_info('{row[1]}')").fetchall()
            )
            indexes[(table, row[1])] = (bool(row[2]), row[3], columns)
    foreign_keys = {
        table: sorted(connection.execute(f"PRAGMA foreign_key_list({table})").fetchall())
        for table in tables
    }
    return tables, indexes, foreign_keys


def test_amplify_create_script_matches_runtime_schema(data_dir):
    init_db()
    with sqlite3.connect(settings.DATABASE_PATH) as runtime:
        expected = schema(runtime)

    scripted = sqlite3.connect(":memory:")
    scripted.executescript((SCRIPTS / "amplify-create.sql").read_text())

    assert schema(scripted) == expected


def test_amplify_drop_script_removes_only_application_tables(data_dir):
    database = data_dir / "reset.sqlite"
    with sqlite3.connect(database) as connection:
        connection.executescript((SCRIPTS / "amplify-create.sql").read_text())
        connection.execute("CREATE TABLE operator_note (id INTEGER PRIMARY KEY)")
        connection.executescript((SCRIPTS / "amplify-drop.sql").read_text())
        remaining = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }

    assert remaining == {"operator_note"}
    assert APP_TABLES.isdisjoint(remaining)
