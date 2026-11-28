"""Persistent runner mode (GRID_RUNNER_MODE=persistent) for Deployment pods on clusters without KEDA."""
import threading

import pytest

from runner import chunk_runner, live_view
from runner_fakes import CHUNK, FakeCoordinator, make_lease


@pytest.mark.parametrize("value, expected", [
    (None, False), ("", False), ("ephemeral", False), ("job", False),
    ("persistent", True), (" PERSISTENT ", True), ("Persistent", True),
])
def test_persistent_mode_comes_from_the_environment(runner, monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("GRID_RUNNER_MODE", raising=False)
    else:
        monkeypatch.setenv("GRID_RUNNER_MODE", value)

    assert runner.persistent_mode() is expected


@pytest.mark.parametrize("value, expected", [
    (None, 5.0), ("", 5.0), ("2", 2.0), ("0.5", 0.5), (" 10 ", 10.0),
    ("abc", 5.0), ("0", 5.0), ("-3", 5.0), ("nan", 5.0), ("inf", 5.0),
])
def test_poll_interval_comes_from_the_environment(runner, monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("GRID_POLL_INTERVAL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("GRID_POLL_INTERVAL_SECONDS", value)

    assert runner.poll_interval_seconds() == expected


def test_persistent_runner_keeps_polling_past_empty_queue_and_runs_next_chunk(runner, monkeypatch, capsys):
    coordinator = FakeCoordinator()
    coordinator.lease_statuses = [404, 404, 200]
    coordinator.leases = [make_lease(chunk_id=CHUNK, repo=None, sha=None)]
    monkeypatch.setattr(runner, "COORDINATOR_URL", coordinator.url)
    monkeypatch.setenv("GRID_RUNNER_MODE", "persistent")
    monkeypatch.setenv("GRID_POLL_INTERVAL_SECONDS", "0.01")
    monkeypatch.setattr(runner, "start_heartbeat", lambda on_cancel=None: threading.Event())
    monkeypatch.setattr(
        runner, "run_assigned_tests",
        lambda *args, **kwargs: [{"nodeid": "tests/test_x.py::test_ok", "success": True, "outcome": "passed"}],
    )

    sleeps = []

    def stop_after_work(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise SystemExit(0)

    monkeypatch.setattr(runner.time, "sleep", stop_after_work)
    try:
        with pytest.raises(SystemExit) as exc:
            runner.poll_and_execute()
    finally:
        coordinator.close()

    assert exc.value.code == 0
    assert len(coordinator.events) == 1 and coordinator.events[0][0] == "submit"
    assert coordinator.events[0][1]["chunk_id"] == CHUNK
    assert sleeps == [0.01, 0.01, 0.01]
    out = capsys.readouterr().out
    # Logged once per idle stretch rather than spamming every poll.
    assert out.count("Queue empty. Waiting for work (persistent mode)...") == 2


def test_persistent_runner_returns_to_idle_after_cancellation_without_exiting(runner, monkeypatch, capsys):
    coordinator = FakeCoordinator()
    second_chunk = "run2-chromium-000"
    coordinator.leases = [
        make_lease(chunk_id=CHUNK, repo=None, sha=None),
        make_lease(chunk_id=second_chunk, repo=None, sha=None),
    ]
    monkeypatch.setattr(runner, "COORDINATOR_URL", coordinator.url)
    monkeypatch.setenv("GRID_RUNNER_MODE", "persistent")
    monkeypatch.setenv("GRID_POLL_INTERVAL_SECONDS", "0.01")
    monkeypatch.setattr(runner, "start_heartbeat", lambda on_cancel=None: threading.Event())

    calls = []

    def fake_run(tests, *args, cancelled=None, **kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise chunk_runner.ChunkCancelled
        return [{"nodeid": tests[0], "success": True, "outcome": "passed"}]

    monkeypatch.setattr(runner, "run_assigned_tests", fake_run)
    monkeypatch.setattr(runner.time, "sleep", lambda _: (_ for _ in ()).throw(SystemExit(0)))

    try:
        with pytest.raises(SystemExit) as exc:
            runner.poll_and_execute()
    finally:
        coordinator.close()

    assert exc.value.code == 0
    assert calls == [1, 2]
    assert coordinator.releases == []
    assert [payload["chunk_id"] for kind, payload in coordinator.events if kind == "submit"] == [second_chunk]
    assert "Returning to idle polling." in capsys.readouterr().out


def test_persistent_runner_retries_5xx_and_still_exits_on_401(runner, monkeypatch):
    coordinator = FakeCoordinator()
    coordinator.lease_statuses = [503, 200, 401]
    coordinator.leases = [make_lease(chunk_id=CHUNK, repo=None, sha=None)]
    monkeypatch.setattr(runner, "COORDINATOR_URL", coordinator.url)
    monkeypatch.setenv("GRID_RUNNER_MODE", "persistent")
    monkeypatch.setenv("GRID_POLL_INTERVAL_SECONDS", "0.01")
    monkeypatch.setattr(runner, "start_heartbeat", lambda on_cancel=None: threading.Event())
    monkeypatch.setattr(
        runner, "run_assigned_tests",
        lambda *args, **kwargs: [{"nodeid": "tests/test_x.py::test_ok", "success": True, "outcome": "passed"}],
    )
    sleeps = []
    monkeypatch.setattr(runner.time, "sleep", sleeps.append)

    try:
        with pytest.raises(SystemExit) as exc:
            runner.poll_and_execute()
    finally:
        coordinator.close()

    assert exc.value.code == 1
    assert sleeps == [0.01]
    assert [payload["chunk_id"] for kind, payload in coordinator.events if kind == "submit"] == [CHUNK]


def test_persistent_runner_registers_live_view_once_coordinator_becomes_ready(runner, monkeypatch):
    coordinator = FakeCoordinator()
    coordinator.view_statuses = [503, 200]
    monkeypatch.setattr(runner, "COORDINATOR_URL", coordinator.url)
    monkeypatch.setenv("GRID_RUNNER_MODE", "persistent")
    monkeypatch.setenv("GRID_POLL_INTERVAL_SECONDS", "0.01")
    monkeypatch.setenv("GRID_LIVE_VIEW", "1")
    monkeypatch.setattr(runner, "start_heartbeat", lambda on_cancel=None: threading.Event())
    fake_view = live_view.LiveView(":99", "pw-12345")
    monkeypatch.setattr(runner.live_view, "start", lambda log, work=None: fake_view)
    monkeypatch.setattr(runner.time, "sleep", lambda _: (_ for _ in ()).throw(SystemExit(0)))

    try:
        with pytest.raises(SystemExit):
            runner.poll_and_execute()
    finally:
        coordinator.close()

    view_posts = [p for m, p, _, _ in coordinator.requests if m == "POST" and p.endswith("/view")]
    assert len(view_posts) == 2


def test_ephemeral_runner_exits_on_empty_queue_by_default(runner, monkeypatch, capsys):
    coordinator = FakeCoordinator()
    monkeypatch.setattr(runner, "COORDINATOR_URL", coordinator.url)
    monkeypatch.delenv("GRID_RUNNER_MODE", raising=False)
    monkeypatch.setattr(runner, "start_heartbeat", lambda on_cancel=None: threading.Event())

    try:
        runner.poll_and_execute()
    finally:
        coordinator.close()

    assert "Queue empty. Terminating runner pod cleanly." in capsys.readouterr().out
    assert ("POST", "/api/runners/pod-test-1/exit") in [(m, p) for m, p, _, _ in coordinator.requests]
