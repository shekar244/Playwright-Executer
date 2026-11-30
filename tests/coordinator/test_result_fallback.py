"""Recover per-test outcomes for runners that only submitted chunk-level results."""
import json

import pytest

from artifact_helpers import make_tar, put_allure
from coordinator import schemas
from coordinator.db import TestChunkRecord as ChunkRecord
from pod_scope_helpers import FULL_TOKEN, LEASE, POD_TOKEN, RUN, call, chunk, run_record, seed


@pytest.fixture(autouse=True)
def tokens(monkeypatch):
    monkeypatch.setattr(schemas, "API_TOKEN", FULL_TOKEN)
    monkeypatch.setattr(schemas, "POD_API_TOKEN", POD_TOKEN)


def _archive(*results):
    return make_tar([
        ("file", f"{index}-result.json", json.dumps(result).encode())
        for index, result in enumerate(results)
    ])


def _result(name, status="passed", **extra):
    return {"name": name, "fullName": f"tests.test_example#{name}", "status": status,
            "start": 1000, "stop": 2250, **extra}


def _detail(grid):
    status, detail = call(grid.app, "GET", f"/api/runs/{RUN}", token=FULL_TOKEN)
    assert status == 200
    return detail["chunk_details"][0]


@pytest.mark.parametrize("submitted", [
    None, [{"success": False}], [{"test_results": [{"nodeid": "test_only_id"}]}],
])
def test_missing_runner_outcomes_are_recovered_from_allure_without_rewriting_the_database(grid, store, submitted):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE, results=submitted))
    put_allure(store, RUN, "c-1", _archive(
        _result("test_pass"), _result("test_fail", "failed"),
        _result("test_skip", "skipped"), _result("test_setup", "broken"),
    ))

    detail = _detail(grid)

    result = detail["results"][0]
    assert result["test_results_source"] == "allure"
    assert [(t["nodeid"], t["outcome"], t["duration"]) for t in result["test_results"]] == [
        ("tests.test_example#test_pass", "passed", 1.25),
        ("tests.test_example#test_fail", "failed", 1.25),
        ("tests.test_example#test_skip", "skipped", 1.25),
        ("tests.test_example#test_setup", "error", 1.25),
    ]
    assert detail["test_results_pending"] is False
    with grid.sessions() as db:
        assert db.get(ChunkRecord, "c-1").results == submitted
    assert call(grid.app, "GET", f"/api/runs/{RUN}", token=POD_TOKEN)[0] == 403


def test_runner_outcomes_take_precedence_over_a_conflicting_allure_archive(grid, store):
    submitted = [{"success": False, "test_results": [
        {"nodeid": "tests/test_example.py::test_pass", "outcome": "failed", "duration": 3.5},
    ]}]
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE, results=submitted))
    put_allure(store, RUN, "c-1", _archive(_result("test_pass")))

    detail = _detail(grid)

    assert detail["results"] == submitted
    assert detail["test_results_pending"] is False


def test_late_allure_uploads_and_replacements_refresh_missing_outcomes(grid, store):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE, results=[{"success": True}]))
    assert _detail(grid)["test_results_pending"] is True
    assert "test_results" not in _detail(grid)["results"][0]

    put_allure(store, RUN, "c-1", _archive(_result("test_pass")))
    first = _detail(grid)
    assert first["test_results_pending"] is False
    assert first["results"][0]["test_results"][0]["outcome"] == "passed"

    put_allure(store, RUN, "c-1", _archive(_result("test_pass", "failed")))
    assert _detail(grid)["results"][0]["test_results"][0]["outcome"] == "failed"


def test_unchanged_allure_archives_are_not_decompressed_on_every_poll(grid, store, monkeypatch):
    from coordinator import result_fallback

    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    put_allure(store, RUN, "c-1", _archive(_result("test_pass")))
    original = result_fallback.walk_tar
    reads = []

    def counted(*args, **kwargs):
        reads.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(result_fallback, "walk_tar", counted)

    assert _detail(grid)["results"] == _detail(grid)["results"]
    assert reads == [store.allure_path(RUN, "c-1")]


def test_allure_retries_use_the_final_attempt_without_merging_parameterized_cases(grid, store):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    put_allure(store, RUN, "c-1", _archive(
        _result("test_case[a]", "passed", fullName="tests.test_example#test_case",
                historyId="case-a", start=3000, stop=4000),
        _result("test_case[a]", "failed", fullName="tests.test_example#test_case",
                historyId="case-a", start=1000, stop=2000),
        _result("test_case[b]", "skipped", fullName="tests.test_example#test_case",
                historyId="case-b", start=2000, stop=3000),
    ))

    rows = _detail(grid)["results"][0]["test_results"]

    assert len(rows) == 2
    assert rows[0]["outcome"] == "passed" and "test_case[a]" in rows[0]["nodeid"]
    assert rows[1]["outcome"] == "skipped" and "test_case[b]" in rows[1]["nodeid"]


@pytest.mark.parametrize("start, stop", [(True, 2), ("1000", 2000), (3, 2), (0, float("inf"))])
def test_invalid_allure_times_do_not_become_a_zero_or_fabricated_duration(grid, store, start, stop):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    put_allure(store, RUN, "c-1", _archive(_result("test_pass", start=start, stop=stop)))

    row = _detail(grid)["results"][0]["test_results"][0]

    assert row["outcome"] == "passed" and row["duration"] is None


def test_malformed_allure_records_do_not_hide_valid_results_or_invent_outcomes(grid, store, caplog):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    entries = [
        ("file", "not-json-result.json", b"{bad"),
        ("file", "array-result.json", b"[]"),
        ("file", "bad-name-result.json", b'{"name": {}, "status": "passed"}'),
        ("file", "unknown-result.json", b'{"name": "unknown", "status": {}}'),
        ("file", "valid-result.json", json.dumps(_result("<script>test_pass</script>")).encode()),
        ("file", "attachment.json", b'{"name":"not-a-test","status":"failed"}'),
    ]
    put_allure(store, RUN, "c-1", make_tar(entries))

    rows = _detail(grid)["results"][0]["test_results"]

    assert [(r["nodeid"], r["outcome"]) for r in rows] == [
        ("unknown", "unknown"), ("tests.test_example#<script>test_pass</script>", "passed"),
    ]
    assert "invalid Allure result" in caplog.text


def test_oversized_result_json_is_skipped_without_losing_valid_results(grid, store, monkeypatch, caplog):
    from coordinator import result_fallback

    monkeypatch.setattr(result_fallback, "MAX_RESULT_BYTES", 300)
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE))
    put_allure(store, RUN, "c-1", make_tar([
        ("file", "oversized-result.json", b"x" * 301),
        ("file", "valid-result.json", json.dumps(_result("test_pass")).encode()),
    ]))

    rows = _detail(grid)["results"][0]["test_results"]

    assert len(rows) == 1 and rows[0]["outcome"] == "passed"
    assert "invalid Allure result" in caplog.text


@pytest.mark.parametrize("entries", [
    [("file", "../escaped-result.json", b'{"name":"bad","status":"passed"}')],
    [("symlink", "linked-result.json", "/etc/passwd")],
    [("file", "oversized-result.json", b"\0" * 100001)],
])
def test_unsafe_stored_archives_cannot_break_the_run_or_supply_fallback_statuses(grid, store, entries, caplog):
    seed(grid.sessions, run_record(), chunk("c-1", "completed", LEASE, results=[{"success": False}]))
    archive = store.allure_path(RUN, "c-1")
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_bytes(make_tar(entries))

    detail = _detail(grid)

    assert detail["results"] == [{"success": False}]
    assert "Allure result fallback" in caplog.text
    assert not (archive.parent.parent / "escaped-result.json").exists()
