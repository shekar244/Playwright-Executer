"""Dashboard access to stored Playwright traces/videos and admin-only artifact deletion."""
from __future__ import annotations

import io
import time

import pytest

from amplify_server import playwright_artifacts

RUN = "run-20261128-001122-abcdef"
CHUNK = "run-20261128-001122-abcdef-chromium-000"
TRACE = "tests-test_login/trace.zip"


@pytest.fixture
def app(data_dir):
    from amplify_server.server import app as real_app
    real_app.config["TESTING"] = True
    return real_app


@pytest.fixture
def coordinator(monkeypatch):
    from amplify_server.routes import grid

    calls = []

    def request(method, path, params=None, body=None, timeout=8):
        calls.append((method, path))
        if method == "GET":
            return {
                "run_id": RUN,
                "bytes": 42,
                "trace_count": 1,
                "video_count": 1,
                "chunks": [{
                    "chunk_id": CHUNK,
                    "browser": "chromium",
                    "bytes": 42,
                    "trace_count": 1,
                    "video_count": 1,
                    "files": [
                        {"path": TRACE, "name": "trace.zip", "kind": "trace", "size": 30},
                        {"path": "tests-test_login/video.webm", "name": "video.webm", "kind": "video", "size": 12},
                        {"path": "../escape.zip", "name": "escape.zip", "kind": "trace", "size": 99},
                    ],
                }],
            }, 200
        return {"ok": True, "removed": 1, "files": 2, "bytes": 42}, 200

    monkeypatch.setattr(grid, "coordinator_request", request)
    return calls


def test_every_authenticated_user_can_list_grid_playwright_artifacts(app, admin, user, coordinator):
    for client in (admin, user):
        response = client.get(f"/api/dashboard/playwright/{RUN}")
        assert response.status_code == 200
        data = response.get_json()
        assert data["run_id"] == RUN
        assert data["trace_count"] == 1 and data["video_count"] == 1
        assert [file["kind"] for file in data["chunks"][0]["files"]] == ["trace", "video"]
        for artifact in data["chunks"][0]["files"]:
            token = artifact["url"].rsplit("/", 1)[-1]
            claims = playwright_artifacts.verify(token)
            assert claims and claims["uid"] in (1, 2)
            assert claims["run"] == RUN and claims["chunk"] == CHUNK


def test_only_an_admin_can_delete_grid_playwright_artifacts(app, admin, user, coordinator):
    assert user.delete(f"/api/dashboard/playwright/{RUN}").status_code == 403
    assert app.test_client().delete(f"/api/dashboard/playwright/{RUN}").status_code == 401
    response = admin.delete(f"/api/dashboard/playwright/{RUN}")
    assert response.status_code == 200 and response.get_json()["ok"] is True
    assert ("DELETE", f"/api/runs/{RUN}/playwright") in coordinator


class Upstream(io.BytesIO):
    def __init__(self, content, headers, status=200):
        super().__init__(content)
        self.status = status
        self.headers = headers


def test_a_signed_playwright_url_is_public_and_streams_with_cors_and_range(app, monkeypatch):
    from amplify_server.routes import grid

    seen = {}

    def open_upstream(method, path, *, params, headers, timeout):
        seen.update(method=method, path=path, params=params, headers=headers, timeout=timeout)
        return Upstream(
            b"trace-body",
            {
                "Content-Type": "application/zip",
                "Content-Length": "10",
                "Content-Range": "bytes 0-9/10",
                "Accept-Ranges": "bytes",
            },
            status=206,
        )

    monkeypatch.setattr(grid, "coordinator_open", open_upstream)
    token = playwright_artifacts.mint(1, RUN, CHUNK, TRACE, "trace")

    response = app.test_client().get(
        f"/playwright-artifact/{token}",
        headers={"Range": "bytes=0-9"},
    )

    assert response.status_code == 206 and response.data == b"trace-body"
    assert response.headers["Access-Control-Allow-Origin"] == "https://trace.playwright.dev"
    assert response.headers["Content-Range"] == "bytes 0-9/10"
    assert seen["method"] == "GET" and seen["params"] == {"path": TRACE}
    assert seen["headers"]["Range"] == "bytes=0-9"
    assert "X-API-Token" not in str(seen)


def test_a_trace_head_request_reads_headers_from_a_coordinator_that_only_supports_get(app, monkeypatch):
    from amplify_server.routes import grid

    upstream = Upstream(b"trace-body", {
        "Content-Type": "application/zip",
        "Content-Length": "10",
        "Accept-Ranges": "bytes",
    })
    seen = []

    def open_upstream(method, path, *, params, headers, timeout):
        seen.append((method, params))
        return upstream

    monkeypatch.setattr(grid, "coordinator_open", open_upstream)
    token = playwright_artifacts.mint(1, RUN, CHUNK, TRACE, "trace")

    response = app.test_client().head(f"/playwright-artifact/{token}")

    assert response.status_code == 200 and response.data == b""
    assert response.headers["Content-Length"] == "10"
    assert response.headers["Accept-Ranges"] == "bytes"
    assert seen == [("GET", {"path": TRACE})]
    assert upstream.closed


def test_the_dashboard_viewer_assets_are_served_from_amplify(app, admin):
    response = admin.get("/trace-viewer/")
    assert response.status_code == 200
    assert b"Playwright Trace Viewer" in response.data
    assert "frame-ancestors 'self'" in response.headers["Content-Security-Policy"]
    assert app.test_client().get("/trace-viewer/").status_code == 200
    assert app.test_client().get("/trace-viewer/ping").status_code == 200


def test_invalid_or_expired_playwright_capabilities_are_not_found(app, monkeypatch):
    now = time.time()
    expired = playwright_artifacts.mint(1, RUN, CHUNK, TRACE, "trace")
    monkeypatch.setattr(playwright_artifacts.time, "time", lambda: now + 7200)
    assert app.test_client().get(f"/playwright-artifact/{expired}").status_code == 404
    assert app.test_client().get("/playwright-artifact/not-a-token").status_code == 404
    with pytest.raises(ValueError):
        playwright_artifacts.mint(1, RUN, CHUNK, "../escape.zip", "trace")
