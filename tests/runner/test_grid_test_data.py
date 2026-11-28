"""Per-chunk Grid test-data download, extraction and cleanup."""
import hashlib
import io
import tarfile

from runner_fakes import CHUNK, OTHER, REPO, SHA, TOKEN, make_lease, make_tar


def _archive(tmp_path, files) -> bytes:
    return make_tar(tmp_path / "test-data.tar.gz", files)


def test_runner_extracts_grid_test_data_at_the_fixed_path_with_the_lease_secret(
        runner, coordinator, tmp_path):
    body = _archive(tmp_path, {"users.csv": b"id,name\n1,Ada\n", "nested/accounts.json": b"{}"})
    coordinator.serve_test_data(CHUNK, body)
    coordinator.required[CHUNK] = TOKEN

    assert runner.prepare_test_data(CHUNK, TOKEN) is None
    assert (runner.GRID_TEST_DATA_PATH / "users.csv").read_bytes() == b"id,name\n1,Ada\n"
    assert (runner.GRID_TEST_DATA_PATH / "nested" / "accounts.json").read_bytes() == b"{}"
    data_requests = [(method, path, headers) for method, path, headers, _ in coordinator.requests
                     if path.endswith("/test-data")]
    assert [(method, path) for method, path, _headers in data_requests] == [
        ("HEAD", f"/api/chunks/{CHUNK}/test-data"),
        ("GET", f"/api/chunks/{CHUNK}/test-data"),
    ]
    assert all(headers["X-API-Token"] == "secret-token-value" for _method, _path, headers in data_requests)
    assert all(headers["X-Lease-Token"] == TOKEN for _method, _path, headers in data_requests)


def test_a_wrong_lease_secret_refuses_the_data_before_pytest(runner, coordinator, monkeypatch):
    coordinator.serve_test_data(CHUNK, _archive(
        runner.GRID_TEST_DATA_PATH.parent, {"users.csv": b"secret"}
    ))
    coordinator.required[CHUNK] = TOKEN
    monkeypatch.setattr(runner, "_run_chunk", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("pytest must not start")
    ))

    (result,) = runner.run_assigned_tests(
        ["tests/test_data.py::test_data"], test_data_chunk_id=CHUNK, lease_token=OTHER
    )

    assert result["success"] is False and "HTTP 403" in result["stderr"]
    assert not runner.GRID_TEST_DATA_PATH.exists()


def test_grid_test_data_is_removed_before_and_after_every_chunk(runner, coordinator, tmp_path, monkeypatch):
    body = _archive(tmp_path, {"users.csv": b"fresh"})
    coordinator.serve_test_data(CHUNK, body)
    coordinator.required[CHUNK] = TOKEN
    runner.GRID_TEST_DATA_PATH.mkdir()
    (runner.GRID_TEST_DATA_PATH / "stale.csv").write_text("from another chunk")
    observations = []

    def execute(*_args, **_kwargs):
        observations.append(
            ((runner.GRID_TEST_DATA_PATH / "users.csv").read_text(),
             (runner.GRID_TEST_DATA_PATH / "stale.csv").exists())
        )
        return runner._chunk_result(["t.py"], "", True, 0.1, [], "", "")

    monkeypatch.setattr(runner, "_run_chunk", execute)
    (result,) = runner.run_assigned_tests(
        ["t.py"], test_data_chunk_id=CHUNK, lease_token=TOKEN
    )

    assert result["success"] is True and observations == [("fresh", False)]
    assert not runner.GRID_TEST_DATA_PATH.exists()


def test_grid_test_data_is_removed_when_code_cannot_be_resolved(
        runner, coordinator, tmp_path):
    coordinator.serve_test_data(CHUNK, _archive(tmp_path, {"users.csv": b"fresh"}))
    coordinator.required[CHUNK] = TOKEN
    coordinator.code.clear()

    (result,) = runner.run_assigned_tests(
        ["tests/test_missing.py"], repo=REPO, sha=SHA,
        test_data_chunk_id=CHUNK, lease_token=TOKEN,
    )

    assert result["success"] is False and "Code for" in result["stderr"]
    assert not runner.GRID_TEST_DATA_PATH.exists()


def test_bad_grid_test_data_checksum_is_not_extracted(runner, coordinator, tmp_path):
    coordinator.serve_test_data(
        CHUNK, _archive(tmp_path, {"users.csv": b"expected"}), checksum="0" * 64
    )
    coordinator.required[CHUNK] = TOKEN

    error = runner.prepare_test_data(CHUNK, TOKEN)

    assert "SHA-256" in error and not runner.GRID_TEST_DATA_PATH.exists()


def test_hostile_grid_test_data_archive_is_not_extracted(runner, coordinator, tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        member = tarfile.TarInfo("../escape.txt")
        member.size = 1
        archive.addfile(member, io.BytesIO(b"x"))
    body = buf.getvalue()
    coordinator.serve_test_data(CHUNK, body, checksum=hashlib.sha256(body).hexdigest())
    coordinator.required[CHUNK] = TOKEN

    error = runner.prepare_test_data(CHUNK, TOKEN)

    assert error.startswith("Could not prepare Grid test data")
    assert not runner.GRID_TEST_DATA_PATH.exists()
    assert not (runner.GRID_TEST_DATA_PATH.parent / "escape.txt").exists()


def test_poll_passes_the_lease_token_to_the_test_data_preparation(
        runner, coordinator, monkeypatch, keep_sigterm_handler):
    lease = make_lease()
    lease["has_test_data"] = True
    coordinator.lease_tokens[CHUNK] = TOKEN
    coordinator.leases.append(lease)
    seen = []

    def run(*args, **kwargs):
        seen.append((args, kwargs))
        return [{"tests": args[0], "environment": args[1], "browser": "chromium",
                 "success": True, "duration_seconds": 0.1, "test_results": [], "stdout": "", "stderr": ""}]

    monkeypatch.setattr(runner, "run_assigned_tests", run)

    runner.poll_and_execute()

    assert seen[0][1]["test_data_chunk_id"] == CHUNK
    assert seen[0][1]["lease_token"] == TOKEN
    assert seen[0][1]["playwright_dir"]
