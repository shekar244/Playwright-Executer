"""Shared contract with Amplify: GET /api/config lists "features"; POST /api/runs echoes repo and sha.

coordinator.py runs init_db() at import, so conftest.py imports it with that one call stubbed out (the
`coordinator` fixture); the endpoint functions are then called directly with a recording stand-in for
the database session.
"""
import json

import pytest
from pydantic import ValidationError

from coordinator import config
from coordinator.db import TestChunkRecord, TestRunRecord
from coordinator.schemas import RunRequest
from pod_scope_helpers import call

SHA = "b" * 40


class RecordingSession:
    def __init__(self):
        self.added, self.commits = [], 0

    def add(self, record):
        self.added.append(record)

    def commit(self):
        self.commits += 1


def test_config_lists_the_features_clients_can_probe(coordinator):
    features = coordinator.get_config()["features"]
    assert features == ["code-delivery", "allure-reports", "allure-history", "lease-tokens", "pod-token",
                        "live-view", "pytest-args", "delete-runs", "test-data-delivery", "playwright-artifacts",
                        "cancel-running", "live-logs", "report-environment", "allure-result-fallback"]
    assert isinstance(features, list) and all(isinstance(f, str) for f in features)


def test_config_keeps_its_existing_keys_and_hands_out_a_copy(coordinator):
    first = coordinator.get_config()
    assert {"browsers", "default_browser", "default_chunk_size"} <= first.keys()
    assert "environments" not in first and "default_environment" not in first
    first["features"].append("tampered")
    assert coordinator.get_config()["features"] == config.FEATURES
    assert {"lease-tokens", "pod-token"} <= set(config.FEATURES)


def test_create_run_echoes_repo_and_sha_and_stores_them(coordinator):
    db = RecordingSession()
    request = RunRequest(tests=["tests/test_a.py", "tests/test_b.py"], repo="demo-repo", sha=SHA,
                         browsers=["chrome"],
                         pytest_args=[{"flag": "--env", "value": "qa3"}])

    response = coordinator.create_run(request, db)

    assert response["repo"] == "demo-repo" and response["sha"] == SHA
    assert response["environment"] == "qa3"
    assert response["chunks_queued"] == 1 and response["total_tests"] == 2 and response["browsers"] == ["chrome"]
    assert response["run_id"].startswith("run-") and db.commits == 1
    run = next(r for r in db.added if isinstance(r, TestRunRecord))
    chunks = [r for r in db.added if isinstance(r, TestChunkRecord)]
    assert (run.repo, run.sha) == ("demo-repo", SHA)
    assert run.environment == "qa3" and all(c.environment == "qa3" for c in chunks)
    assert [(c.repo, c.sha) for c in chunks] == [("demo-repo", SHA)]


def test_create_run_without_a_code_reference_answers_null_not_a_missing_key(coordinator):
    response = coordinator.create_run(RunRequest(tests=["tests/test_a.py"]), RecordingSession())
    assert "repo" in response and "sha" in response
    assert response["repo"] is None and response["sha"] is None
    assert response["environment"] == ""


@pytest.mark.parametrize("environment", ['--env="qa3" / --region="us"', ""])
def test_an_explicit_reporting_environment_is_stored_on_the_run_and_chunks(coordinator, environment):
    db = RecordingSession()
    request = RunRequest(tests=["tests/test_a.py"], browsers=["chrome"],
                         pytest_args=[{"flag": "--env", "value": "qa3"}],
                         report_environment=environment)
    result = coordinator.create_run(request, db)
    assert result["environment"] == environment
    assert all(record.environment == environment for record in db.added)
    assert result["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "qa3"}]


@pytest.mark.parametrize("environment", ["x" * 201, "qa\nprod", "qa\x7f"])
def test_invalid_reporting_environments_are_rejected(environment):
    with pytest.raises(ValidationError):
        RunRequest(tests=["tests/test_a.py"], report_environment=environment)


def test_combined_reporting_environment_is_visible_in_run_list_and_detail(grid):
    environment = '--env="qa3" / --region="us"'
    status, created = call(grid.app, "POST", "/api/runs", body=json.dumps({
        "tests": ["tests/test_a.py"], "browsers": ["chrome"], "report_environment": environment,
        "pytest_args": [{"flag": "--env", "value": "qa3"}, {"flag": "--region", "value": "us"}],
    }).encode(), extra_headers={"content-type": "application/json"})
    assert status == 200 and created["environment"] == environment
    status, listed = call(grid.app, "GET", "/api/runs")
    assert status == 200 and listed["runs"][0]["environment"] == environment
    status, detail = call(grid.app, "GET", f'/api/runs/{created["run_id"]}')
    assert status == 200 and detail["environment"] == environment
