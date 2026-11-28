"""Grid test-data archives are full-token uploads and lease-token protected reads."""
import hashlib
import io
import json
import tarfile

import pytest

from coordinator import schemas
from coordinator.db import TestChunkRecord, TestRunRecord
from pod_scope_helpers import FULL_TOKEN, LEASE, OTHER_LEASE, POD_TOKEN, RUN, call, chunk, run_record, seed

REFERENCE = "a" * 32


@pytest.fixture(autouse=True)
def tokens(monkeypatch):
    monkeypatch.setattr(schemas, "API_TOKEN", FULL_TOKEN)
    monkeypatch.setattr(schemas, "POD_API_TOKEN", POD_TOKEN)


def archive(files=None):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in (files or {"users.csv": b"id\n1\n"}).items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o644
            tar.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


def upload(grid, body=None, reference=REFERENCE, token=FULL_TOKEN, checksum="auto"):
    body = archive() if body is None else body
    claimed = hashlib.sha256(body).hexdigest() if checksum == "auto" else checksum
    return call(
        grid.app, "PUT", f"/api/test-data/{reference}", token=token, body=body,
        extra_headers={"X-Content-SHA256": claimed},
    )


def test_only_the_full_token_can_upload_grid_test_data(grid):
    body = archive()

    assert upload(grid, body, token=POD_TOKEN)[0] == 403
    assert upload(grid, body, token=None)[0] == 401
    assert upload(grid, body) == (201, {"status": "stored", "bytes": len(body)})


def test_a_new_run_stores_the_reference_on_every_chunk(grid, store):
    assert upload(grid)[0] == 201
    body = {
        "tests": ["tests/test_a.py", "tests/test_b.py"],
        "browsers": ["chrome"], "chunk_size": 1, "test_data_ref": REFERENCE,
    }
    status, created = call(
        grid.app, "POST", "/api/runs", token=FULL_TOKEN,
        body=json.dumps(body).encode(), extra_headers={"Content-Type": "application/json"},
    )

    assert status == 200 and created["has_test_data"] is True
    with grid.sessions() as db:
        run = db.get(TestRunRecord, created["run_id"])
        chunks = db.query(TestChunkRecord).filter(TestChunkRecord.run_id == created["run_id"]).all()
        assert run.test_data_ref == REFERENCE and all(c.test_data_ref == REFERENCE for c in chunks)
        assert len(chunks) == 2
    assert store.test_data_file(REFERENCE) is not None


def test_a_run_refuses_a_reference_that_was_not_uploaded(grid):
    status, body = call(
        grid.app, "POST", "/api/runs", token=FULL_TOKEN,
        body=json.dumps({"tests": ["t.py"], "test_data_ref": REFERENCE}).encode(),
        extra_headers={"Content-Type": "application/json"},
    )

    assert status == 422 and body["detail"] == "Grid test-data snapshot not found"


def test_a_runner_can_read_only_its_running_chunks_grid_test_data(grid, store):
    body = archive()
    assert upload(grid, body)[0] == 201
    seed(
        grid.sessions,
        run_record(),
        chunk("c-running", "running", LEASE, test_data_ref=REFERENCE),
        chunk("c-finished", "completed", LEASE, test_data_ref=REFERENCE),
    )

    status, received = call(
        grid.app, "GET", "/api/chunks/c-running/test-data", token=POD_TOKEN, lease=LEASE
    )
    assert status == 200 and received == body
    assert call(
        grid.app, "GET", "/api/chunks/c-running/test-data", token=POD_TOKEN, lease=OTHER_LEASE
    )[0] == 403
    assert call(
        grid.app, "GET", "/api/chunks/c-running/test-data", token=POD_TOKEN
    )[0] == 403
    assert call(
        grid.app, "GET", "/api/chunks/c-finished/test-data", token=POD_TOKEN, lease=LEASE
    )[0] == 409
    assert call(
        grid.app, "GET", "/api/chunks/c-running/test-data", token=None, lease=LEASE
    )[0] == 401


def test_delete_run_removes_its_test_data_snapshot(grid, store):
    assert upload(grid)[0] == 201
    run = run_record()
    run.test_data_ref = REFERENCE
    seed(grid.sessions, run, chunk("c-1", "completed", LEASE, test_data_ref=REFERENCE))

    status, result = call(grid.app, "DELETE", f"/api/runs/{RUN}", token=FULL_TOKEN)

    assert status == 200 and result["artifacts"]["test_data"] is True
    assert store.test_data_file(REFERENCE) is None


@pytest.mark.parametrize("reference", ["", "../bad", "A" * 32, "a" * 31, "a" * 33])
def test_bad_test_data_references_are_refused(grid, reference):
    assert call(
        grid.app, "PUT", f"/api/test-data/{reference}", token=FULL_TOKEN, body=archive(),
        extra_headers={"X-Content-SHA256": hashlib.sha256(archive()).hexdigest()},
    )[0] in (400, 404)


def test_unsafe_test_data_archives_are_refused_before_storage(grid, store):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        member = tarfile.TarInfo("../escape.txt")
        member.size = 1
        tar.addfile(member, io.BytesIO(b"x"))
    body = buffer.getvalue()

    assert upload(grid, body)[0] == 400
    assert store.test_data_file(REFERENCE) is None
