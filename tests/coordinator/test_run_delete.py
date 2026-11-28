"""Permanently deleting Grid runs and their server-side artifacts."""
import json

import pytest

from coordinator import schemas
from coordinator.db import TestChunkRecord as ChunkRecord, TestRunRecord as RunRecord
from pod_scope_helpers import FULL_TOKEN, POD_TOKEN, RUN, call, chunk, run_record, seed


@pytest.fixture(autouse=True)
def tokens(monkeypatch):
    monkeypatch.setattr(schemas, "API_TOKEN", FULL_TOKEN)
    monkeypatch.setattr(schemas, "POD_API_TOKEN", POD_TOKEN)


def delete(grid, run=RUN, token=FULL_TOKEN):
    return call(grid.app, "DELETE", f"/api/runs/{run}", token=token)


def test_an_admin_delete_removes_the_run_chunks_and_report_artifacts(grid, store):
    run = run_record()
    run.repo = "demo-repo"
    seed(grid.sessions, run, chunk("c-1", "completed", "lease-token"))
    allure = store.settings.allure_dir / RUN
    playwright = store.settings.playwright_dir / RUN / "c-1"
    reports = store.settings.report_dir / RUN
    history = store.settings.report_dir / "history" / "demo-repo" / "allure3-history.jsonl"
    allure.mkdir(parents=True)
    playwright.mkdir(parents=True)
    reports.mkdir(parents=True)
    history.parent.mkdir(parents=True)
    (allure / "c-1.tar.gz").write_text("results")
    (playwright / "trace.zip").write_text("trace")
    (reports / "report.html").write_text("report")
    history.write_text(json.dumps({"name": RUN}) + "\n" + json.dumps({"name": "run-other"}) + "\n")

    status, body = delete(grid)

    assert status == 200 and body == {
        "ok": True, "run_id": RUN, "deleted_chunks": 1,
        "artifacts": {"allure": True, "playwright": True, "reports": True},
    }
    with grid.sessions() as db:
        assert db.get(RunRecord, RUN) is None
        assert db.get(ChunkRecord, "c-1") is None
    assert not allure.exists() and not playwright.parent.exists() and not reports.exists()
    assert [json.loads(line)["name"] for line in history.read_text().splitlines()] == ["run-other"]


def test_an_unknown_run_is_a_404(grid):
    assert delete(grid, run="run-nope") == (404, {"detail": "Run not found"})


def test_only_the_full_token_can_delete_runs(grid):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", "lease-token"))

    assert delete(grid, token=POD_TOKEN)[0] == 403
    assert delete(grid, token=None)[0] == 401
    assert delete(grid, token="wrong")[0] == 401
    with grid.sessions() as db:
        assert db.get(RunRecord, RUN) is not None
