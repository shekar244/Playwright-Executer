"""Playwright trace/video upload, listing, serving and admin-style deletion through the API."""
import json
import urllib.parse

import pytest

from coordinator import schemas
from artifact_helpers import make_tar
from pod_scope_helpers import FULL_TOKEN, LEASE, POD_TOKEN, RUN, call, chunk, run_record, seed


@pytest.fixture(autouse=True)
def tokens(monkeypatch):
    monkeypatch.setattr(schemas, "API_TOKEN", FULL_TOKEN)
    monkeypatch.setattr(schemas, "POD_API_TOKEN", POD_TOKEN)


def archive():
    return make_tar([
        ("file", "checkout-chromium/trace.zip", b"trace-bytes"),
        ("file", "checkout-chromium/video.webm", b"video-bytes"),
    ])


def upload(grid, data=None, lease=LEASE):
    return call(
        grid.app, "PUT", "/api/chunks/c-1/playwright",
        token=POD_TOKEN, lease=lease, body=archive() if data is None else data,
        extra_headers={"Content-Type": "application/gzip"},
    )


def test_artifacts_need_the_completed_chunks_matching_lease_token(grid, store):
    seed(grid.sessions, run_record(), chunk("c-1", "running", LEASE))

    assert upload(grid, lease="wrong")[0] == 403
    assert upload(grid)[0] == 409
    assert store.playwright_summary(RUN, "c-1")["files"] == []


def test_the_coordinator_lists_and_serves_uploaded_traces_and_videos(grid, store):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    status, body = upload(grid)

    assert status == 200 and body["trace_count"] == 1 and body["video_count"] == 1
    assert body["bytes"] == len(b"trace-bytes") + len(b"video-bytes")

    status, listing = call(
        grid.app, "GET", f"/api/runs/{RUN}/playwright", token=FULL_TOKEN
    )
    assert status == 200 and listing["run_id"] == RUN
    assert listing["trace_count"] == 1 and listing["video_count"] == 1
    assert listing["chunks"][0]["files"][0]["path"].endswith("trace.zip")

    status, detail = call(grid.app, "GET", f"/api/runs/{RUN}", token=FULL_TOKEN)
    assert status == 200
    assert detail["chunk_details"][0]["playwright"]["bytes"] == listing["bytes"]

    query = urllib.parse.urlencode({"path": "checkout-chromium/trace.zip"})
    status, trace = call(
        grid.app, "GET", "/api/chunks/c-1/playwright/file",
        token=FULL_TOKEN, query=query,
    )
    assert status == 200 and trace == b"trace-bytes"


def test_deleting_playwright_artifacts_keeps_the_run_and_allure(grid, store):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    assert upload(grid)[0] == 200
    allure = store.allure_path(RUN, "c-1")
    allure.parent.mkdir(parents=True, exist_ok=True)
    allure.write_bytes(b"allure")

    assert call(
        grid.app, "DELETE", f"/api/runs/{RUN}/playwright", token=POD_TOKEN
    )[0] == 403
    status, body = call(
        grid.app, "DELETE", f"/api/runs/{RUN}/playwright", token=FULL_TOKEN
    )
    assert status == 200 and body == {
        "ok": True,
        "run_id": RUN,
        "removed": 1,
        "chunks": 1,
        "files": 2,
        "bytes": len(b"trace-bytes") + len(b"video-bytes"),
    }
    assert store.playwright_summary(RUN, "c-1")["files"] == []
    assert allure.read_bytes() == b"allure"
    assert call(grid.app, "GET", f"/api/runs/{RUN}", token=FULL_TOKEN)[0] == 200


def test_unsupported_playwright_uploads_are_refused_without_replacing_old_files(grid, store):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    assert upload(grid)[0] == 200
    bad = make_tar([("file", "checkout/screenshot.png", b"not supported")])

    status, body = upload(grid, data=bad)

    assert status == 400 and "trace or video" in json.dumps(body)
    assert store.playwright_summary(RUN, "c-1")["trace_count"] == 1
