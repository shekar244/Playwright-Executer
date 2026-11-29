"""A chunk's pytest run has a wall-clock limit; on timeout the whole process group dies (W1)."""
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time

import pytest

from runner import chunk_runner
from runner_fakes import CHUNK, REPO, SHA, TOKEN, make_lease, make_tar

HANGING = {
    "tests/test_hang.py": b'''import os
import subprocess
import sys
import time
from pathlib import Path


def test_passes():
    assert True


def test_hangs_and_leaves_a_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"])
    # this process (an xdist worker), its parent (the pytest controller) and the child
    Path(os.environ["HANG_PIDS_FILE"]).write_text(f"{os.getpid()} {os.getppid()} {child.pid}")
    time.sleep(10**6)
''',
}
PASSES = "tests/test_hang.py::test_passes"
HANGS = "tests/test_hang.py::test_hangs_and_leaves_a_child"
MESSAGE = "Chunk timed out after 2 s (GRID_CHUNK_TIMEOUT_SECONDS)"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")  # a zombie is dead, just not reaped by init yet


def _wait_until_gone(pids, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.05)
    return [p for p in pids if _alive(p)]


def _read_pids(path, count=3):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            pids = [int(x) for x in path.read_text().split()]
            if len(pids) == count:
                return pids
        except (OSError, ValueError):
            pass
        time.sleep(0.02)
    raise AssertionError(f"{path} was not written")


def test_process_output_can_be_observed_before_the_process_exits():
    seen = threading.Event()
    observed = []

    def capture(stdout, stderr):
        observed.append((stdout, stderr))
        if "live-line" in stdout:
            seen.set()

    result = []
    thread = threading.Thread(target=lambda: result.append(chunk_runner.run_pytest(
        [sys.executable, "-u", "-c", "import time; print('live-line'); time.sleep(2); print('done')"],
        dict(os.environ), None, 10, on_output=capture,
    )))
    thread.start()
    try:
        assert seen.wait(1.5) and thread.is_alive()
    finally:
        thread.join(timeout=10)
    assert result[0].returncode == 0 and "done" in result[0].stdout


def test_live_output_does_not_corrupt_a_character_split_between_reads(runner):
    runner._start_live_log("unicode")
    try:
        outcome = chunk_runner.run_pytest(
            [sys.executable, "-c",
             "import os,time; os.write(1,b'\\xe2'); time.sleep(.6); "
             "os.write(1,b'\\x82\\xac'); time.sleep(.6)"],
            dict(os.environ), None, 10, on_output=runner._capture_live_output,
        )
        assert outcome.returncode == 0
        assert runner._live_log_snapshot()[1] == "€"
    finally:
        runner._start_live_log(None)


def test_heartbeat_sends_bounded_live_logs_without_exposing_a_previous_chunk(runner, coordinator, monkeypatch):
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(runner, "_live_registered", True)
    runner._start_live_log("first")
    runner._log("runner started")
    runner._capture_live_output("test output\n", "")
    stop = runner.start_heartbeat()
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            updates = [json.loads(body) for method, path, _, body in coordinator.requests
                       if method == "POST" and path.endswith("/logs")]
            if updates:
                break
            time.sleep(0.02)
        assert updates and updates[0]["chunk_id"] == "first"
        assert "runner started" in updates[0]["text"] and "test output" in updates[0]["text"]
        runner._start_live_log("second")
        runner._capture_live_output("x" * (runner.LOG_LIMIT + 10), "")
        chunk_id, text = runner._live_log_snapshot()
        assert chunk_id == "second" and len(text) == runner.LOG_LIMIT and "test output" not in text
    finally:
        stop.set()
        runner._start_live_log(None)


def test_a_running_test_sends_its_output_before_the_result_is_submitted(
        runner, coordinator, monkeypatch, tmp_path, keep_sigterm_handler):
    class View:
        display = ":99"

        def alive(self):
            return True

        def stop(self):
            pass

    def start_view():
        runner._live = View()
        runner._live_registered = True

    monkeypatch.setattr(runner, "start_live_view", start_view)
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.1)
    coordinator.serve_code(REPO, SHA, make_tar(tmp_path / "live.tgz", {
        "tests/test_live.py": b"import time\n\ndef test_live():\n    print('LIVE_MARKER', flush=True)\n    time.sleep(2)\n",
    }))
    lease = make_lease(tests=("tests/test_live.py::test_live",))
    lease["pytest_args"] = [
        {"flag": "-n", "style": "separate", "value": "0"},
        {"flag": "-s", "style": "switch", "value": None},
    ]
    coordinator.leases.append(lease)

    runner.poll_and_execute()

    requests = coordinator.requests
    result_index = next(i for i, (method, path, _, _) in enumerate(requests)
                        if method == "POST" and path == "/api/results/submit")
    assert any("LIVE_MARKER" in json.loads(body)["text"]
               for method, path, _, body in requests[:result_index]
               if method == "POST" and path.endswith("/logs"))


@pytest.fixture
def hang_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HANG_PIDS_FILE", str(tmp_path / "pids"))
    monkeypatch.setenv("GRID_CHUNK_TIMEOUT_SECONDS", "2")
    return tmp_path / "pids"


@pytest.fixture
def hanging_snapshot(runner, coordinator, tmp_path):
    coordinator.serve_code(REPO, SHA, make_tar(tmp_path / "hang.tgz", HANGING))


def _results(directory):
    return [json.loads(p.read_text()) for p in sorted(directory.glob("*-result.json"))]


# ---------------------------------------------------------------- the real thing

def test_a_hanging_test_is_killed_with_every_process_it_started(runner, hanging_snapshot, hang_env, tmp_path):
    started = time.monotonic()

    (chunk,) = runner.run_assigned_tests([PASSES, HANGS], "qa", REPO, SHA, allure_dir=str(tmp_path / "allure"))

    assert time.monotonic() - started < 40  # it would have been ~11 days
    assert chunk["success"] is False
    assert chunk["stderr"].startswith(MESSAGE)
    assert chunk["tests"] == [PASSES, HANGS] and chunk["environment"] == "qa" and chunk["browser"] == "chromium"
    assert chunk["duration_seconds"] >= 2
    assert "test_hang.py" in chunk["stdout"]  # what pytest printed before it was stopped
    pids = _read_pids(hang_env)
    assert len(set(pids)) == 3
    assert _wait_until_gone(pids) == [], "pytest, the xdist worker or the test's child survived"


def test_allure_results_of_what_finished_are_still_there_after_a_timeout(runner, hanging_snapshot, hang_env,
                                                                         tmp_path):
    allure_dir = tmp_path / "allure"

    runner.run_assigned_tests([PASSES, HANGS], "qa", REPO, SHA, allure_dir=str(allure_dir))

    results = _results(allure_dir)
    assert [(r["name"], r["status"]) for r in results] == [("test_passes", "passed")]
    assert runner.pack_allure(str(allure_dir), 10_000_000)  # and they can be packed for upload


def test_the_runner_loop_reports_the_timeout_uploads_allure_and_carries_on(runner, coordinator, hanging_snapshot,
                                                                           hang_env, tmp_path,
                                                                           keep_sigterm_handler):
    def lease(chunk_id, tests):
        return {"chunk_id": chunk_id, "run_id": "run1", "tests": tests, "environment": "qa",
                "browser": "chromium", "repo": REPO, "sha": SHA}

    coordinator.leases.append(lease("run1-chromium-000", [PASSES, HANGS]))
    coordinator.leases.append(lease("run1-chromium-001", [PASSES]))

    runner.poll_and_execute()  # must neither raise nor exit early

    assert [e[0] for e in coordinator.events] == ["submit", "allure", "submit", "allure"]
    (hung,) = coordinator.events[0][1]["results"]
    assert hung["success"] is False and hung["stderr"].startswith(MESSAGE)
    with tarfile.open(fileobj=io.BytesIO(coordinator.events[1][2]), mode="r:gz") as tar:
        assert any(n.endswith("-result.json") for n in tar.getnames())
    (ok,) = coordinator.events[2][1]["results"]
    assert ok["success"] is True and ok["stderr"] == ""
    assert _wait_until_gone(_read_pids(hang_env)) == []
    assert [c for c in (tmp_path / "work" / "chunks").iterdir()] == []


def test_cancelling_a_running_chunk_kills_its_process_tree_and_exits_the_pod(
        runner, coordinator, hanging_snapshot, hang_env, tmp_path, monkeypatch, keep_sigterm_handler):
    monkeypatch.setenv("GRID_CHUNK_TIMEOUT_SECONDS", "10")
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    coordinator.lease_tokens[CHUNK] = TOKEN
    coordinator.leases.extend([make_lease(tests=(HANGS,)), make_lease("next-chunk", tests=(PASSES,))])
    cancelled_at = []

    def cancel_after_pytest_starts():
        _read_pids(hang_env)
        cancelled_at.append(time.monotonic())
        coordinator.heartbeat_reply = {"status": "ok", "cancelled_chunk": CHUNK}

    cancellation = threading.Thread(target=cancel_after_pytest_starts, daemon=True)
    cancellation.start()
    runner.poll_and_execute()
    cancellation.join(timeout=10)

    assert cancelled_at and time.monotonic() - cancelled_at[0] < 3
    assert coordinator.events == [], "Cancelled results and artifacts must not be submitted"
    assert len(coordinator.leases) == 1, "A cancelled pod must exit instead of leasing another run"
    assert coordinator.releases == [(CHUNK, "pod-test-1", TOKEN)]
    assert ("POST", "/api/runners/pod-test-1/exit") in [(m, p) for m, p, _, _ in coordinator.requests]
    assert _wait_until_gone(_read_pids(hang_env)) == [], "A cancelled pytest process or child survived"
    assert not runner.GRID_TEST_DATA_PATH.exists()
    assert list((tmp_path / "work" / "chunks").iterdir()) == []


def test_a_stale_cancellation_for_another_chunk_does_not_stop_the_current_run(
        runner, coordinator, hanging_snapshot, monkeypatch, keep_sigterm_handler):
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    coordinator.heartbeat_reply = {"status": "ok", "cancelled_chunk": "previous-chunk"}
    coordinator.leases.append(make_lease(tests=(PASSES,)))

    runner.poll_and_execute()

    assert [e[0] for e in coordinator.events] == ["submit", "allure"]
    assert coordinator.events[0][1]["results"][0]["success"] is True


def test_an_invalid_heartbeat_is_reported_without_cancelling_the_run(
        runner, coordinator, hanging_snapshot, monkeypatch, keep_sigterm_handler, capsys):
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    coordinator.heartbeat_reply = {"status": "ok", "cancelled_chunk": ["not-a-chunk-id"]}
    coordinator.leases.append(make_lease(tests=(PASSES,)))

    runner.poll_and_execute()

    assert coordinator.events[0][1]["results"][0]["success"] is True
    assert "Heartbeat failed (ValueError); retrying." in capsys.readouterr().out


def test_a_cancelled_pod_exits_even_when_preparing_the_chunk_times_out(
        runner, coordinator, monkeypatch, keep_sigterm_handler):
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    coordinator.heartbeat_reply = {"status": "ok", "cancelled_chunk": CHUNK}
    coordinator.leases.extend([make_lease(), make_lease(chunk_id="another-run-chunk")])

    def prepare_then_time_out(*args, cancelled, **kwargs):
        assert cancelled.wait(timeout=2)
        raise runner.requests.exceptions.Timeout("Snapshot preparation timed out")

    monkeypatch.setattr(runner, "run_assigned_tests", prepare_then_time_out)

    runner.poll_and_execute()

    assert len(coordinator.leases) == 1
    assert coordinator.events == []
    assert coordinator.releases[0][0] == CHUNK
    assert ("POST", "/api/runners/pod-test-1/exit") in [(m, p) for m, p, _, _ in coordinator.requests]


# ---------------------------------------------------------------- configuration

@pytest.mark.parametrize("value, expected", [
    (None, 1800.0), ("", 1800.0), ("2", 2.0), ("0.5", 0.5), (" 90 ", 90.0), ("7200", 7200.0),
    ("abc", 1800.0), ("0", 1800.0), ("-5", 1800.0), ("nan", 1800.0), ("inf", 1800.0),
])
def test_the_timeout_comes_from_the_environment(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("GRID_CHUNK_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("GRID_CHUNK_TIMEOUT_SECONDS", value)

    assert chunk_runner.chunk_timeout_seconds() == expected


def test_the_timeout_is_read_for_every_chunk(runner, monkeypatch):
    seen = []

    def fake_run(args, env, cwd, timeout, cancelled=None):
        seen.append(timeout)
        return chunk_runner.PytestOutcome(0, "", "")

    monkeypatch.setattr(runner.chunk_runner, "run_pytest", fake_run)
    for value in ("11", "22"):
        monkeypatch.setenv("GRID_CHUNK_TIMEOUT_SECONDS", value)
        runner.run_assigned_tests(["t.py::x"])

    assert seen == [11.0, 22.0]


def test_timeout_message_and_stderr_budget():
    assert chunk_runner.timeout_message(2.0) == MESSAGE
    assert chunk_runner.timeout_message(0.5) == "Chunk timed out after 0.5 s (GRID_CHUNK_TIMEOUT_SECONDS)"
    assert chunk_runner.timeout_stderr(2.0, "", 1000) == MESSAGE
    assert chunk_runner.timeout_stderr(2.0, "boom\n", 1000) == MESSAGE + "\nboom\n"
    long = chunk_runner.timeout_stderr(2.0, "e" * 50_000, 1000)
    assert len(long) <= 1000 and long.startswith(MESSAGE + "\n...[truncated]...\n") and long.endswith("e" * 100)


# ---------------------------------------------------------------- run_pytest on its own

def _tree_script(pids_file, ignore_sigterm=True):
    """A parent and a child that (optionally) ignore SIGTERM; the parent publishes both pids, then waits."""
    child = ("import signal, time; "
             + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_sigterm else "")
             + "open(%r, 'w').write('x'); time.sleep(3600)" % (str(pids_file) + ".child"))
    return f"""
import os, signal, subprocess, sys, time
{"signal.signal(signal.SIGTERM, signal.SIG_IGN)" if ignore_sigterm else ""}
child = subprocess.Popen([sys.executable, "-c", {child!r}])
while not os.path.exists({str(pids_file) + ".child"!r}):
    time.sleep(0.01)
open({str(pids_file)!r}, "w").write(f"{{os.getpid()}} {{child.pid}}")
print("tree up", flush=True)
print("an error line", file=sys.stderr, flush=True)
time.sleep(3600)
"""


def test_a_tree_that_ignores_sigterm_is_killed_after_the_grace_period(tmp_path, monkeypatch):
    monkeypatch.setattr(chunk_runner, "KILL_GRACE_SECONDS", 0.3)
    pids_file = tmp_path / "pids"

    outcome = chunk_runner.run_pytest([sys.executable, "-c", _tree_script(pids_file)], dict(os.environ), None, 3.0)

    assert outcome.timed_out is True
    assert outcome.returncode == -signal.SIGKILL  # SIGTERM was ignored, so it needed the SIGKILL
    assert "tree up" in outcome.stdout and "an error line" in outcome.stderr  # the partial output survives
    assert _wait_until_gone(_read_pids(pids_file, 2)) == []


def test_a_cooperative_tree_is_stopped_by_sigterm_without_waiting_for_the_grace_period(tmp_path, monkeypatch):
    monkeypatch.setattr(chunk_runner, "KILL_GRACE_SECONDS", 30)  # would be obvious if it were used up
    pids_file = tmp_path / "pids"
    started = time.monotonic()

    outcome = chunk_runner.run_pytest([sys.executable, "-c", _tree_script(pids_file, ignore_sigterm=False)],
                                      dict(os.environ), None, 2.0)

    assert outcome.timed_out is True and outcome.returncode == -signal.SIGTERM
    assert time.monotonic() - started < 15
    assert _wait_until_gone(_read_pids(pids_file, 2)) == []


def test_a_normal_run_is_unchanged(tmp_path):
    ok = chunk_runner.run_pytest([sys.executable, "-c", "print('out'); import sys; print('err', file=sys.stderr)"],
                                 dict(os.environ), tmp_path, 30)
    failed = chunk_runner.run_pytest([sys.executable, "-c", "import sys; sys.exit(3)"], dict(os.environ), None, 30)

    assert (ok.returncode, ok.stdout, ok.stderr, ok.timed_out) == (0, "out\n", "err\n", False)
    assert (failed.returncode, failed.timed_out) == (3, False)


def test_waiting_for_cancellation_keeps_all_output_from_a_successful_run(tmp_path):
    outcome = chunk_runner.run_pytest(
        [sys.executable, "-c", "import time; print('before', flush=True); time.sleep(0.6); print('after')"],
        dict(os.environ), tmp_path, 3, threading.Event(),
    )

    assert outcome.returncode == 0 and outcome.stdout == "before\nafter\n" and not outcome.timed_out


def test_a_chunk_cancelled_before_launch_never_starts_pytest(tmp_path):
    cancelled = threading.Event()
    cancelled.set()

    with pytest.raises(chunk_runner.ChunkCancelled):
        chunk_runner.run_pytest([str(tmp_path / "missing-binary")], dict(os.environ), None, 30, cancelled)


def test_cancellation_kills_the_process_tree_even_when_it_ignores_sigterm(tmp_path):
    pids_file = tmp_path / "pids"
    cancelled = threading.Event()

    def cancel_after_the_tree_starts():
        _read_pids(pids_file, 2)
        cancelled.set()

    cancellation = threading.Thread(target=cancel_after_the_tree_starts, daemon=True)
    cancellation.start()
    with pytest.raises(chunk_runner.ChunkCancelled):
        chunk_runner.run_pytest([sys.executable, "-c", _tree_script(pids_file)], dict(os.environ), None, 60, cancelled)
    cancellation.join(timeout=10)

    assert _wait_until_gone(_read_pids(pids_file, 2)) == []


def test_output_is_decoded_leniently(tmp_path):
    outcome = chunk_runner.run_pytest(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe done')"], dict(os.environ), None, 30)

    assert outcome.stdout == "ok �� done"


def test_a_process_that_cannot_start_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        chunk_runner.run_pytest([str(tmp_path / "no-such-binary")], dict(os.environ), None, 5)
    with pytest.raises(OSError):
        chunk_runner.run_pytest([sys.executable, "-c", "pass"], dict(os.environ), tmp_path / "missing-cwd", 5)


def test_the_runner_reports_a_start_failure_as_a_failed_chunk(runner, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner.sys, "executable", str(tmp_path / "no-such-python"))

    (chunk,) = runner.run_assigned_tests(["t.py::x"], "")

    assert chunk["success"] is False and chunk["stderr"] == "Could not start pytest (FileNotFoundError)"


def test_an_exception_while_pytest_runs_kills_its_group_before_propagating(tmp_path):
    pids_file = tmp_path / "pids"
    previous = signal.signal(signal.SIGUSR1, lambda signum, frame: (_ for _ in ()).throw(SystemExit(143)))

    def deliver_sigterm_like_k8s():
        _read_pids(pids_file, 2)
        os.kill(os.getpid(), signal.SIGUSR1)  # the runner's SIGTERM handler raises SystemExit(143)

    threading.Thread(target=deliver_sigterm_like_k8s, daemon=True).start()
    try:
        with pytest.raises(SystemExit):
            chunk_runner.run_pytest([sys.executable, "-c", _tree_script(pids_file)], dict(os.environ), None, 60)
    finally:
        signal.signal(signal.SIGUSR1, previous)

    assert _wait_until_gone(_read_pids(pids_file, 2)) == []
