"""The operator PostgreSQL reset scripts stay aligned with the SQLAlchemy schema."""
import re
from pathlib import Path

from coordinator.db import Base

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts" / "database"


def test_grid_create_script_contains_every_current_table_column_and_index():
    script = (SCRIPTS / "grid-create.sql").read_text()
    for table in Base.metadata.sorted_tables:
        body = re.search(
            rf"CREATE TABLE IF NOT EXISTS {table.name}\s*\((.*?)\);\s*",
            script,
            re.IGNORECASE | re.DOTALL,
        )
        assert body, table.name
        definition = body.group(1).lower()
        for column in table.columns:
            assert re.search(rf"^\s*{re.escape(column.name)}\s", definition, re.MULTILINE), (
                table.name, column.name
            )
        for index in table.indexes:
            assert re.search(
                rf"CREATE INDEX IF NOT EXISTS {re.escape(index.name)}\s+ON\s+{table.name}\s*\(",
                script,
                re.IGNORECASE,
            ), index.name


def test_grid_drop_script_removes_only_grid_owned_tables_and_the_legacy_table():
    script = (SCRIPTS / "grid-drop.sql").read_text()
    dropped = set(re.findall(
        r"DROP TABLE IF EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)",
        script,
        re.IGNORECASE,
    ))
    assert dropped == set(Base.metadata.tables) | {"workers"}
    assert "DROP DATABASE" not in script.upper()


def test_openshift_reuses_an_existing_grid_database_secret():
    script = (ROOT / "opns" / "amplify-jfrog-deploy.sh").read_text()

    assert "oc delete secret playwright-db-credentials" not in script
    assert "Reusing existing Grid database credentials" in script
    assert "DATABASE_URL=\"$(oc get secret playwright-db-credentials" in script


def test_openshift_reset_helpers_are_disabled_before_they_can_run_oc():
    batch = (SCRIPTS / "reset-openshift-db.bat").read_text()
    powershell = (SCRIPTS / "reset-openshift-db.ps1").read_text()

    assert re.match(
        r"\A@echo off\necho ERROR:.*\necho .*\nexit /b [1-9]\d*\n",
        batch,
        re.IGNORECASE,
    )
    assert re.match(
        r"\A<#.*?#>\s*\[CmdletBinding\(\)\]\s*param\([\s\S]*?\n\)\s*\n"
        r'throw "This reset helper is disabled[^"]*"\s*\n',
        powershell,
        re.IGNORECASE | re.DOTALL,
    )
