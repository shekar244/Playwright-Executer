"""Grid test-data snapshots are packaged from the signed-in user's separate server folder."""
import io
import importlib
import re
import tarfile

import pytest
from flask import Flask

from amplify_server import grid_test_data
from amplify_server.models.user import User
from amplify_server.routes import grid
from amplify_server.storage import get_user_grid_test_data_dir


@pytest.fixture
def app(data_dir):
    flask_app = Flask(__name__)
    flask_app.register_blueprint(importlib.import_module("amplify_server.routes.auth").bp)
    flask_app.register_blueprint(grid.bp)
    return flask_app


def _members(blob: bytes) -> dict:
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
        return {member.name: archive.extractfile(member).read() for member in archive if member.isfile()}


def _request(client, **extra):
    return client.post("/api/grid/runs", json={
        "tests": ["tests/test_data.py::test_data"], "browsers": ["chromium"],
        "chunk_size": 2, **extra,
    })


def test_user_grid_test_data_is_packaged_as_immutable_run_content(app, admin, monkeypatch):
    root = get_user_grid_test_data_dir(User.get_by_username("boss").id)
    (root / "users.csv").write_bytes(b"id,name\n1,Ada\n")
    (root / "nested").mkdir()
    (root / "nested" / "account.json").write_bytes(b"{}")
    uploaded, started = [], []

    def coordinator(method, path, params=None, body=None, **_kwargs):
        if method == "GET" and path == "/api/config":
            return {"features": ["test-data-delivery"]}, 200
        assert method == "POST" and path == "/api/runs"
        started.append(body)
        return {"run_id": "run-data", "has_test_data": True}, 200

    def upload(reference, snapshot):
        uploaded.append((reference, snapshot.path.read_bytes(), snapshot.files, snapshot.unpacked_bytes))

    monkeypatch.setattr(grid, "coordinator_request", coordinator)
    monkeypatch.setattr(grid, "coordinator_put_test_data", upload)
    monkeypatch.setattr(grid, "coordinator_delete_test_data", lambda ref: None)

    response = _request(admin)

    assert response.status_code == 200
    assert len(uploaded) == 1 and re.fullmatch(r"[0-9a-f]{32}", uploaded[0][0])
    assert _members(uploaded[0][1]) == {
        "users.csv": b"id,name\n1,Ada\n", "nested/account.json": b"{}",
    }
    assert uploaded[0][2:] == (2, 16)
    assert started[0]["test_data_ref"] == uploaded[0][0]
    assert response.get_json()["grid_test_data"] == {
        "files": 2, "unpacked_bytes": 16, "runner_path": "/tmp/grid_test_data",
    }


def test_an_empty_grid_folder_does_not_require_or_upload_a_snapshot(app, admin, monkeypatch):
    calls, configs = [], []

    def coordinator(method, path, params=None, body=None, **_kwargs):
        calls.append((method, path, body))
        if path == "/api/config":
            configs.append(path)
            return {"features": []}, 200
        return {"run_id": "run-empty", "has_test_data": False}, 200

    monkeypatch.setattr(grid, "coordinator_request", coordinator)
    monkeypatch.setattr(grid, "coordinator_put_test_data",
                        lambda *_args: (_ for _ in ()).throw(AssertionError("no upload expected")))

    assert _request(admin).status_code == 200
    run = next(body for method, path, body in calls if path == "/api/runs")
    assert "test_data_ref" not in run
    assert configs == []


def test_an_old_coordinator_refuses_grid_data_before_upload_or_run_start(app, admin, monkeypatch):
    (get_user_grid_test_data_dir(User.get_by_username("boss").id) / "users.csv").write_text("id\n1\n")
    monkeypatch.setattr(
        grid, "coordinator_request",
        lambda method, path, **_kwargs: ({"features": ["pytest-args"]}, 200)
        if method == "GET" and path == "/api/config" else (_ for _ in ()).throw(
            AssertionError("no run should start")
        ),
    )
    monkeypatch.setattr(
        grid, "coordinator_put_test_data",
        lambda *_args: (_ for _ in ()).throw(AssertionError("no upload should happen")),
    )

    response = _request(admin)

    assert response.status_code == 502 and "too old for Grid test data" in response.get_json()["error"]


def test_a_refused_run_cleans_up_its_uploaded_data_snapshot(app, admin, monkeypatch):
    (get_user_grid_test_data_dir(User.get_by_username("boss").id) / "users.csv").write_text("id\n1\n")
    uploads, deleted = [], []
    monkeypatch.setattr(
        grid, "coordinator_request",
        lambda method, path, **kwargs: (
            ({"features": ["test-data-delivery"]}, 200)
            if method == "GET" else ({"error": "queue rejected"}, 503)
        ),
    )
    monkeypatch.setattr(grid, "coordinator_put_test_data",
                        lambda reference, snapshot: uploads.append(reference))
    monkeypatch.setattr(grid, "coordinator_delete_test_data", lambda reference: deleted.append(reference))

    response = _request(admin)

    assert response.status_code == 503 and response.get_json() == {"error": "queue rejected"}
    assert uploads and deleted == uploads


def test_grid_test_data_snapshot_refuses_symlinks(data_dir, tmp_path):
    user = User.create("data-symlink", "secret123")
    root = get_user_grid_test_data_dir(user.id)
    (tmp_path / "outside.csv").write_text("secret")
    (root / "linked.csv").symlink_to(tmp_path / "outside.csv")

    assert grid_test_data.has_files(user.id) is True
    with pytest.raises(grid_test_data.GridTestDataError, match="symbolic link"):
        with grid_test_data.build_snapshot(user.id):
            pass
