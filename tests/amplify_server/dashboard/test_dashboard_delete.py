"""Admin deletion of one local or Grid run from the reporting dashboard."""
import importlib
from types import SimpleNamespace

import pytest
from flask import Flask

from amplify_server import auth_utils, consolidated, grid_data, grid_reports
from amplify_server.routes import grid
from amplify_server.routes.history import load_history, save_history

RUN = "run-20261125-170000-ab12cd"


@pytest.fixture
def app(data_dir):
    flask_app = Flask(__name__)
    for name in ("auth", "dashboard"):
        flask_app.register_blueprint(importlib.import_module(f"amplify_server.routes.{name}").bp)
    return flask_app


def login_as(monkeypatch, flask_app, *, username, is_admin):
    monkeypatch.setattr(auth_utils, "verify_jwt", lambda token: 1)
    monkeypatch.setattr(auth_utils.User, "get_by_id", staticmethod(lambda uid: SimpleNamespace(
        id=1, username=username, is_active=True, is_admin=is_admin, must_change_password=False)))
    client = flask_app.test_client()
    client.set_cookie("access_token", "x")
    return client


def test_an_admin_can_delete_only_the_selected_local_history_record(app, data_dir, monkeypatch):
    deleted = {"ts": 1700000000000, "repo": "one"}
    kept = {"ts": 1700000001000, "repo": "two"}
    save_history([deleted, kept], user_id=1)
    client = login_as(monkeypatch, app, username="boss", is_admin=True)
    run_id = consolidated.local_run_id(deleted)

    response = client.delete(f"/api/dashboard/run/local/{run_id}")

    assert response.status_code == 200 and response.get_json()["ok"] is True
    assert load_history(user_id=1) == [kept]


def test_a_non_admin_cannot_delete_a_local_run(app, monkeypatch):
    save_history([{"ts": 1700000000000, "repo": "one"}], user_id=1)
    client = login_as(monkeypatch, app, username="plain", is_admin=False)

    assert client.delete("/api/dashboard/run/local/local-1700000000000").status_code == 403
    assert len(load_history(user_id=1)) == 1


def test_an_admin_deletes_a_grid_run_and_clears_amplify_caches(app, monkeypatch):
    calls, cleared, removed = [], [], []
    monkeypatch.setattr(grid, "coordinator_request",
                        lambda method, path: (calls.append((method, path)) or {"ok": True}, 200))
    monkeypatch.setattr(grid_data, "clear_cache", lambda: cleared.append(True))
    monkeypatch.setattr(grid_reports, "delete_cached", lambda run_id: removed.append(run_id))
    client = login_as(monkeypatch, app, username="boss", is_admin=True)

    response = client.delete(f"/api/dashboard/run/grid/{RUN}")

    assert response.status_code == 200
    assert calls == [("DELETE", f"/api/runs/{RUN}")]
    assert cleared == [True] and removed == [RUN]


@pytest.mark.parametrize("source,run_id", [
    ("other", "run-1"),
    ("grid", "../run-1"),
    ("local", "bad id"),
])
def test_invalid_delete_targets_are_rejected_without_reaching_the_coordinator(
        app, monkeypatch, source, run_id):
    calls = []
    monkeypatch.setattr(grid, "coordinator_request", lambda method, path: calls.append((method, path)))
    client = login_as(monkeypatch, app, username="boss", is_admin=True)

    assert client.delete(f"/api/dashboard/run/{source}/{run_id}").status_code == 404
    assert calls == []
