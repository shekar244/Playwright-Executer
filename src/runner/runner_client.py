import importlib.util
import hashlib
import io
import json
import math
import os
import re
import signal
import socket
import stat
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import quote

import requests

from . import chunk_runner, code_download, live_view, pytest_args as extra_args
from . import lease_token as leasing
from .tar_guard import MAX_TAR_BYTES, MAX_TAR_MEMBERS, safe_extract_tar  # noqa: F401  (re-exported)

COORDINATOR_URL = os.getenv("COORDINATOR_URL", "http://central-coordinator-svc:8000")
# The pod name on Kubernetes/OpenShift (hostname). RUNNER_ID overrides it for local/multi-runner testing.
RUNNER_ID = os.getenv("RUNNER_ID") or socket.gethostname()
# Browser this pod runs (set by the image; must match gridtest.browsers). The runner only
# leases chunks that were queued for this browser.
BROWSER = os.getenv("BROWSER", "edge").lower()
MAX_PARALLEL = 3
HEARTBEAT_SECONDS = 5
DEFAULT_POLL_INTERVAL_SECONDS = 5.0
LOG_LIMIT = 20000  # keep stored pytest output bounded

HEADERS = {"X-API-Token": os.environ["GRID_API_TOKEN"]} if os.getenv("GRID_API_TOKEN") else {}

# Code delivery: a run carries (repo, sha); the pod runs the leased tests from that snapshot.
# Shared rules, identical in the coordinator and Amplify: validate BEFORE building any path.
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CODE_MAX_BYTES = 100 * 1024 * 1024  # largest snapshot tarball accepted from the coordinator
TEST_DATA_MAX_BYTES = 100 * 1024 * 1024
TEST_DATA_MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
GRID_TEST_DATA_PATH = Path("/tmp/grid_test_data")
ALLURE_UPLOAD_BACKOFF = (2, 5)  # seconds slept between the upload attempts
PLAYWRIGHT_UPLOAD_BACKOFF = (2, 5)
FRAMEWORK_ARTIFACT_MAX_BYTES = 1024 * 1024 * 1024
FRAMEWORK_ARTIFACT_MAX_FILES = 20_000
_ATTACHMENT_RE = re.compile(r"-attachment(\..*)?$")
_live = None  # live_view.LiveView while this pod serves a live view (GRID_LIVE_VIEW=1), else None
_live_registered = False
_live_log_lock = threading.Lock()
_live_log_chunk = None
_live_log_text = ""
_live_output_lengths = [0, 0]


def _start_live_log(chunk_id: str | None) -> None:
    global _live_log_chunk, _live_log_text, _live_output_lengths
    with _live_log_lock:
        _live_log_chunk, _live_log_text, _live_output_lengths = chunk_id, "", [0, 0]


def _append_live_log(text: str) -> None:
    global _live_log_text
    with _live_log_lock:
        if _live_log_chunk is not None:
            _live_log_text = (_live_log_text + text.replace("\x00", "?"))[-LOG_LIMIT:]


def _live_log_snapshot():
    with _live_log_lock:
        return _live_log_chunk, _live_log_text


def _capture_live_output(stdout: str, stderr: str) -> None:
    global _live_log_text
    with _live_log_lock:
        if _live_log_chunk is None:
            return
        for i, text in enumerate((stdout, stderr)):
            previous = _live_output_lengths[i]
            addition = text[previous:] if len(text) >= previous else text
            _live_output_lengths[i] = len(text)
            _live_log_text = (_live_log_text + addition.replace("\x00", "?"))[-LOG_LIMIT:]


def persistent_mode() -> bool:
    """GRID_RUNNER_MODE=persistent: stay alive polling on empty queue (for Deployment pods without KEDA)."""
    return (os.getenv("GRID_RUNNER_MODE") or "").strip().lower() == "persistent"


def poll_interval_seconds() -> float:
    """GRID_POLL_INTERVAL_SECONDS: wait between empty-queue polls in persistent mode (default 5)."""
    try:
        value = float(os.getenv("GRID_POLL_INTERVAL_SECONDS", ""))
    except ValueError:
        return DEFAULT_POLL_INTERVAL_SECONDS
    return value if math.isfinite(value) and value > 0 else DEFAULT_POLL_INTERVAL_SECONDS


def _code_root() -> str:
    return os.getenv("GRID_CODE_ROOT", "/code")  # shared read-only volume: <root>/<repo>/<sha>/


def _work_dir() -> Path:
    return Path(os.getenv("GRID_WORK_DIR", "/tmp/grid-work"))


def _allure_max_bytes() -> int:
    try:
        return int(os.getenv("GRID_ALLURE_MAX_BYTES", "52428800"))
    except ValueError:
        return 52428800


def _playwright_max_bytes() -> int:
    try:
        return int(os.getenv("GRID_PLAYWRIGHT_MAX_BYTES", str(200 * 1024 * 1024)))
    except ValueError:
        return 200 * 1024 * 1024


def _log(message: str) -> None:
    print(f"[{RUNNER_ID}] {message}", flush=True)
    _append_live_log(f"[{RUNNER_ID}] {message}\n")


def _tail(text: str) -> str:
    return text if len(text) <= LOG_LIMIT else "...[truncated]...\n" + text[-LOG_LIMIT:]


def _printable(value, limit: int = 100) -> str:
    """A repo/sha from the network, made safe to print or send back in a message."""
    return re.sub(r"[^A-Za-z0-9._-]", "?", str(value))[:limit]


# ---------------------------------------------------------------- Grid test data

def _reset_test_data_dir() -> None:
    """Remove every file a previous chunk left at the fixed test-data path, including a symlink."""
    try:
        if GRID_TEST_DATA_PATH.is_symlink() or GRID_TEST_DATA_PATH.is_file():
            GRID_TEST_DATA_PATH.unlink(missing_ok=True)
        elif GRID_TEST_DATA_PATH.exists():
            code_download.force_rmtree(GRID_TEST_DATA_PATH)
    except OSError:
        code_download.force_rmtree(GRID_TEST_DATA_PATH)


def _checksum_header(response) -> str:
    return str(response.headers.get("X-Content-SHA256") or "").strip().lower()


def prepare_test_data(chunk_id: str, lease_token: str | None) -> str | None:
    """Download and extract the chunk's data snapshot; return None on success, else a safe error."""
    _reset_test_data_dir()
    url = f"{COORDINATOR_URL}/api/chunks/{quote(chunk_id, safe='')}/test-data"
    headers = dict(HEADERS)
    if lease_token is not None:
        headers["X-Lease-Token"] = lease_token
    try:
        with requests.head(url, headers=headers, timeout=(10, 30), allow_redirects=False) as head:
            if head.status_code != 200:
                return f"Grid test data is unavailable (HTTP {head.status_code})"
            expected = _checksum_header(head)
            if not code_download.SHA256_RE.fullmatch(expected):
                return "Grid test data did not include a valid checksum"
        with requests.get(url, headers=headers, stream=True, timeout=(10, 60),
                          allow_redirects=False) as response:
            if response.status_code != 200:
                return f"Grid test data download failed (HTTP {response.status_code})"
            if _checksum_header(response) != expected:
                return "Grid test data changed between metadata and download"
            data = bytearray()
            for block in response.raw.stream(1 << 20, decode_content=False):
                data += block
                if len(data) > TEST_DATA_MAX_BYTES:
                    return "Grid test data exceeds the 100 MiB download limit"
        body = bytes(data)
        if hashlib.sha256(body).hexdigest() != expected:
            return "Grid test data failed its SHA-256 check"
        safe_extract_tar(
            io.BytesIO(body), GRID_TEST_DATA_PATH,
            max_members=MAX_TAR_MEMBERS, max_bytes=TEST_DATA_MAX_UNPACKED_BYTES,
        )
        return None
    except (requests.RequestException, ValueError, OSError) as exc:
        _reset_test_data_dir()
        return f"Could not prepare Grid test data ({type(exc).__name__})"


# ---------------------------------------------------------------- code delivery

def _volume_snapshot(repo: str, sha: str, root: str) -> Path | None:
    """<root>/<repo>/<sha>/ when it is a directory that really lives inside root."""
    try:
        base = Path(root).resolve()
        candidate = (base / repo / sha).resolve()
        if candidate.is_dir() and candidate.is_relative_to(base) and candidate != base:
            return candidate
    except (OSError, RuntimeError):
        pass
    return None


def _download_snapshot(repo: str, sha: str, work_dir: Path) -> Path | None:
    """A FRESH directory with the checksum-verified snapshot from the coordinator (see code_download)."""
    return code_download.fetch_snapshot(repo, sha, work_dir, base_url=COORDINATOR_URL, headers=HEADERS,
                                        max_bytes=CODE_MAX_BYTES, log=_log)


def resolve_code(repo, sha) -> Path | None:
    """Directory holding the snapshot of repo@sha, or None when it cannot be found or trusted.

    Order: the shared read-only volume (GRID_CODE_ROOT/<repo>/<sha>/), then a checked
    download from the coordinator, unpacked into a fresh directory under GRID_WORK_DIR that the
    caller removes after the chunk (code_download.discard_snapshot). Never raises.
    """
    if not (isinstance(repo, str) and REPO_RE.fullmatch(repo) and isinstance(sha, str) and SHA_RE.fullmatch(sha)):
        _log(f"Refusing invalid code reference {_printable(repo)}@{_printable(sha, 7)}.")
        return None
    found = _volume_snapshot(repo, sha, _code_root())
    if found:
        _log(f"Using {repo}@{sha[:7]} from the shared volume.")
        return found
    try:
        found = _download_snapshot(repo, sha, _work_dir())
    except Exception as e:  # network, disk: the chunk is reported as failed, the runner carries on
        _log(f"Could not fetch code for {repo}@{sha[:7]}: {type(e).__name__}")
        return None
    if found:
        _log(f"Using {repo}@{sha[:7]} downloaded from the coordinator.")
    return found


# ---------------------------------------------------------------- running pytest

def framework_src_dir() -> str | None:
    """The gridtest package directory's parent: /app/src in the image, <project>/src in a checkout."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "src", here.parent, here.parent / "src"):
        if (candidate / "gridtest" / "__init__.py").is_file():
            return str(candidate)
    return None


def allure_available() -> bool:
    return importlib.util.find_spec("allure_pytest") is not None


def build_test_env(environment: str, results_file: str, snapshot: bool = False, view=None) -> dict:
    """Environment for the pytest process: the runner's, minus the grid credentials. With a live view: its display."""
    env = dict(os.environ)
    for secret in ("GRID_API_TOKEN", "COORDINATOR_URL"):
        env.pop(secret, None)  # test code must not see (or leak) the grid's token and address
    if environment:
        env["TEST_ENV"] = environment
    env["GRID_RESULTS_FILE"] = results_file
    env["GRID_POD"] = RUNNER_ID
    env["BROWSER"] = BROWSER
    env["GRID_TEST_DATA_DIR"] = str(GRID_TEST_DATA_PATH)
    if view is not None:
        env["PYTHONUNBUFFERED"] = "1"
    src = framework_src_dir()
    if src:  # gridtest must import from any cwd (the snapshot has no grid conftest)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [src, env.get("PYTHONPATH")]))
    if snapshot:
        env["PYTHONDONTWRITEBYTECODE"] = "1"  # the snapshot may be a read-only volume
    return live_view.test_env(env, view)


def pytest_playwright_available() -> bool:
    return importlib.util.find_spec("pytest_playwright") is not None


def _extra_flags(extra: list[str] | None) -> tuple[set[str], bool]:
    """Option names supplied by the admin (split on '='), plus whether xdist was explicitly disabled."""
    flags: set[str] = set()
    xdist_disabled = False
    words = extra or []
    for index, word in enumerate(words):
        if not word.startswith("-"):
            continue
        flag, _, value = word.partition("=")
        flags.add(flag)
        if flag == "-p":
            plugin = value if "=" in word else (words[index + 1] if index + 1 < len(words) else "")
            if plugin == "no:xdist":
                xdist_disabled = True
    return flags, xdist_disabled


def build_pytest_args(tests: list[str], snapshot: bool = False, alluredir: str | None = None,
                      cache_dir: str | None = None, headed: bool = False,
                      extra: list[str] | None = None, output_dir: str | None = None) -> list[str]:
    extra_flags, xdist_disabled = _extra_flags(extra)
    args = [sys.executable, "-m", "pytest", "-v"]
    # Execute up to 3 tests concurrently in separate browser instances via pytest-xdist unless the admin overrides it.
    if not xdist_disabled and not ({"-n", "--numprocesses"} & extra_flags):
        runner_count = min(len(tests), MAX_PARALLEL)
        args.append(f"-n={runner_count}")
    if snapshot:
        # The repo needs no grid conftest: the plugins come from the framework on PYTHONPATH.
        args += ["-p", "gridtest.results_plugin", "-p", "gridtest.allure_labels"]
    if cache_dir:
        args += ["-o", f"cache_dir={cache_dir}"]  # .pytest_cache stays out of /app and the snapshot (read-only)
    if snapshot and alluredir and allure_available() and "--alluredir" not in extra_flags:
        args.append(f"--alluredir={alluredir}")
    if headed and pytest_playwright_available() and "--headed" not in extra_flags:
        args.append("--headed")  # pytest-playwright's page/browser fixtures; others read HEADLESS=false
    if extra:
        args += extra  # the run's admin-configured options (pytest_args.words: already checked)
    if snapshot and output_dir and pytest_playwright_available() and "--output" not in extra_flags:
        # pytest-playwright writes trace.zip and video files below this isolated per-chunk folder.
        args.append(f"--output={output_dir}")
    # "--" keeps every test id a positional argument, never a pytest option.
    return args + ["--"] + tests


def _chunk_result(tests, environment, success, duration, test_results, stdout, stderr) -> dict:
    return {
        "tests": tests,
        "environment": environment,
        "browser": BROWSER,
        "success": success,
        "duration_seconds": duration,
        "test_results": test_results,
        "stdout": _tail(stdout),
        "stderr": _tail(stderr),
    }


def _run_chunk(tests, environment, snapshot, cwd, allure_dir, pytest_args=None,
               playwright_dir=None, cancelled: threading.Event | None = None) -> dict:
    """pytest for one chunk under GRID_CHUNK_TIMEOUT_SECONDS; a timeout is a failed chunk, not a crash."""
    try:
        extra = extra_args.words(pytest_args)
    except extra_args.InvalidArguments as e:  # never run with some of the chosen options silently dropped
        return _chunk_result(tests, environment, False, 0.0, [], "", f"Invalid pytest arguments for this run: {e}")
    with tempfile.TemporaryDirectory() as tmp:
        results_file = os.path.join(tmp, "results.json")
        if playwright_dir:
            Path(playwright_dir).mkdir(parents=True, exist_ok=True)
        view = _live if _live is not None and _live.alive() else None
        env = build_test_env(environment, results_file, snapshot, view)
        args = build_pytest_args(tests, snapshot, allure_dir, os.path.join(tmp, "cache"),
                                 headed=view is not None, extra=extra, output_dir=playwright_dir)
        timeout = chunk_runner.chunk_timeout_seconds()

        start_time = time.time()
        try:
            if _live_registered and _live_log_snapshot()[0] is not None:
                outcome = chunk_runner.run_pytest(args, env, cwd, timeout, cancelled,
                                                  on_output=_capture_live_output)
            else:
                outcome = chunk_runner.run_pytest(args, env, cwd, timeout, cancelled)
        except OSError as e:  # e.g. the snapshot disappeared; report it instead of dying
            return _chunk_result(tests, environment, False, 0.0, [], "", f"Could not start pytest ({type(e).__name__})")
        duration = round(time.time() - start_time, 2)

        try:
            with open(results_file) as f:
                test_results = json.load(f)
        except (OSError, ValueError):
            test_results = []  # pytest died before writing (collection error, crash, timeout)

    if outcome.timed_out:
        _log(f"{chunk_runner.timeout_message(timeout)}; its process group was stopped.")
        stderr = chunk_runner.timeout_stderr(timeout, outcome.stderr, LOG_LIMIT)
        return _chunk_result(tests, environment, False, duration, test_results, outcome.stdout, stderr)
    return _chunk_result(tests, environment, outcome.returncode == 0, duration, test_results,
                         outcome.stdout, outcome.stderr)


def _private_snapshot(cwd: Path) -> bool:
    try:
        parts = Path(cwd).resolve().relative_to((_work_dir() / code_download.CHUNKS_DIR).resolve()).parts
    except (OSError, RuntimeError, ValueError):
        return False
    return len(parts) == 3


def _framework_artifacts(cwd: Path):
    """Open regular artifacts from the framework's snapshot directories without following links."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        root_fd = os.open(cwd, directory_flags)
        stack.callback(os.close, root_fd)
        try:
            outputs_fd = os.open("outputs", directory_flags, dir_fd=root_fd)
        except FileNotFoundError:
            outputs_fd = None
        if outputs_fd is not None:
            stack.callback(os.close, outputs_fd)
        locations = [("trace", root_fd, "traces", "traces", {".zip"})]
        if outputs_fd is not None:
            locations.extend((("trace", outputs_fd, "traces", "outputs/traces", {".zip"}),
                              ("video", outputs_fd, "videos", "outputs/videos", {".webm", ".mp4"})))
        for kind, base_fd, dirname, relative_dir, extensions in locations:
            try:
                directory_fd = os.open(dirname, directory_flags, dir_fd=base_fd)
            except FileNotFoundError:
                continue
            with ExitStack() as directory:
                directory.callback(os.close, directory_fd)

                def raise_walk_error(error):
                    raise error

                for parent, _, names, parent_fd in os.fwalk(
                    ".", dir_fd=directory_fd, follow_symlinks=False, onerror=raise_walk_error
                ):
                    for name in sorted(names):
                        if Path(name).suffix.lower() not in extensions:
                            continue
                        metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                            continue
                        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
                        with os.fdopen(fd, "rb") as source:
                            metadata = os.fstat(source.fileno())
                            if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1:
                                yield kind, os.path.join(relative_dir, parent, name), metadata, source


def _artifact_fingerprint(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


def _framework_artifact_baseline(cwd: Path) -> dict:
    baseline = {}
    for kind, name, metadata, _ in _framework_artifacts(cwd):
        baseline[(kind, name)] = _artifact_fingerprint(metadata)
        if len(baseline) > FRAMEWORK_ARTIFACT_MAX_FILES:
            raise ValueError("too many framework artifacts")
    return baseline


def _collect_framework_artifacts(cwd: Path, output: str, baseline: dict) -> None:
    if Path(output).is_symlink():
        raise ValueError("Grid artifact output directory is a symlink")
    Path(output).mkdir(parents=True, exist_ok=True)
    target_root = Path(tempfile.mkdtemp(prefix="framework-", dir=output))
    count = total = 0
    for kind, name, metadata, source in _framework_artifacts(cwd):
        if baseline.get((kind, name)) == _artifact_fingerprint(metadata):
            continue
        count += 1
        if count > FRAMEWORK_ARTIFACT_MAX_FILES or metadata.st_size > FRAMEWORK_ARTIFACT_MAX_BYTES - total:
            raise ValueError("framework artifacts exceed the collection limit")
        key = hashlib.sha256(os.fsencode(kind + "/" + name)).hexdigest()
        label = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).stem).strip(".")[:80] or "artifact"
        target_dir = target_root / f"{label}-{key}"
        target_dir.mkdir()
        filename = "trace.zip" if kind == "trace" else "video" + Path(name).suffix.lower()
        target = target_dir / filename
        created = False
        try:
            with target.open("xb") as destination:
                created = True
                while True:
                    block = source.read(min(1024 * 1024, FRAMEWORK_ARTIFACT_MAX_BYTES - total + 1))
                    if not block:
                        break
                    total += len(block)
                    if total > FRAMEWORK_ARTIFACT_MAX_BYTES:
                        raise ValueError("framework artifacts exceed the collection limit")
                    destination.write(block)
        except (OSError, ValueError):
            if created:
                target.unlink(missing_ok=True)
            raise
    if count:
        _log(f"Collected {count} framework trace/video file(s) from the chunk snapshot.")


def run_assigned_tests(tests: list[str], environment: str = "", repo: str | None = None,
                       sha: str | None = None, allure_dir: str | None = None, pytest_args=None,
                       test_data_chunk_id: str | None = None,
                       lease_token: str | None = None,
                       playwright_dir: str | None = None,
                       cancelled: threading.Event | None = None) -> list[dict]:
    """Run one chunk. Without repo/sha: the tests baked into the image, from the working directory.

    With repo/sha: from that snapshot (cwd = the snapshot) and, when allure_dir is given and
    allure-pytest is installed, raw Allure results are written to allure_dir for the caller.
    A snapshot downloaded from the coordinator is deleted again once the chunk is done.
    """
    snapshot = bool(repo or sha)
    cwd = None
    framework_baseline = None
    _reset_test_data_dir()
    if test_data_chunk_id:
        error = prepare_test_data(test_data_chunk_id, lease_token)
        if error:
            return [_chunk_result(tests, environment, False, 0.0, [], "", error)]
    try:
        if snapshot:
            cwd = resolve_code(repo, sha)
            if cwd is None:
                message = (f"Code for {_printable(repo)}@{_printable(sha, 7)} is not available "
                           f"(looked in {_code_root()} and on the coordinator)")
                return [_chunk_result(tests, environment, False, 0.0, [], "", message)]
            if allure_dir:
                os.makedirs(allure_dir, exist_ok=True)
            if playwright_dir:
                os.makedirs(playwright_dir, exist_ok=True)
                if _private_snapshot(cwd):
                    try:
                        framework_baseline = _framework_artifact_baseline(cwd)
                    except (OSError, ValueError) as exc:
                        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                        _log(f"Could not inspect framework artifact directories: {detail}")
                else:
                    _log("Skipping framework artifacts from a shared snapshot; use a private downloaded snapshot.")
        result = _run_chunk(tests, environment, snapshot, cwd, allure_dir, pytest_args, playwright_dir, cancelled)
        if (framework_baseline is not None and cwd is not None and playwright_dir is not None
                and not (cancelled and cancelled.is_set())):
            try:
                _collect_framework_artifacts(cwd, playwright_dir, framework_baseline)
            except (OSError, ValueError) as exc:
                detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                _log(f"Could not collect framework artifacts: {detail}")
        return [result]
    finally:
        if cwd is not None:
            code_download.discard_snapshot(cwd, _work_dir())  # never reused; a volume path is left alone
        _reset_test_data_dir()


# ---------------------------------------------------------------- Allure results upload

class _TooBig(Exception):
    pass


class _CappedBuffer(io.BytesIO):
    """In-memory archive that refuses to grow past a cap, so a huge result set fails fast."""

    def __init__(self, cap: int):
        super().__init__()
        self.cap = cap

    def write(self, data):
        if self.tell() + len(data) > self.cap:
            raise _TooBig
        return super().write(data)


def _tar_gz(directory: str, max_bytes: int, skip_attachments: bool) -> bytes | None:
    root, buf, count = Path(directory), _CappedBuffer(max_bytes), 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(root.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            if skip_attachments and _ATTACHMENT_RE.search(path.name):
                continue
            info = tar.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o644
            with open(path, "rb") as f:
                tar.addfile(info, f)
            count += 1
    return buf.getvalue() if count else None


def pack_allure(directory: str, max_bytes: int) -> bytes | None:
    """tar.gz of the CONTENTS of the Allure results directory, or None when there is nothing to send.

    Over max_bytes it is rebuilt without the *-attachment.* files; still too big: skipped.
    """
    if not os.path.isdir(directory):
        _log("No Allure results directory; nothing to upload.")
        return None
    for skip_attachments in (False, True):
        try:
            data = _tar_gz(directory, max_bytes, skip_attachments)
        except _TooBig:
            if not skip_attachments:
                _log(f"Allure results exceed {max_bytes} bytes; retrying without attachments.")
                continue
            _log(f"Allure results exceed {max_bytes} bytes even without attachments; skipping the upload.")
            return None
        if data is None:
            _log("No Allure results produced; nothing to upload.")
        return data
    return None


def upload_allure(chunk_id: str, data: bytes, attempts: int = 3, backoff=None,
                  lease_token: str | None = None) -> bool:
    """PUT the packed results to the coordinator, retrying with backoff. Never raises."""
    backoff = ALLURE_UPLOAD_BACKOFF if backoff is None else backoff
    url = f"{COORDINATOR_URL}/api/chunks/{quote(str(chunk_id), safe='')}/allure"
    headers = {**leasing.with_token(HEADERS, lease_token), "Content-Type": "application/gzip"}
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.put(url, data=data, headers=headers, timeout=(10, 120), allow_redirects=False)
            if resp.ok:
                _log(f"Uploaded Allure results for {chunk_id} ({len(data)} bytes).")
                return True
            _log(f"Allure upload attempt {attempt}/{attempts} failed: HTTP {resp.status_code}")
            if resp.status_code in (400, 401, 403, 404, 413):
                return False  # retrying cannot help
        except requests.exceptions.RequestException as e:
            _log(f"Allure upload attempt {attempt}/{attempts} failed: {type(e).__name__}")
        if attempt < attempts and backoff:
            time.sleep(backoff[min(attempt - 1, len(backoff) - 1)])
    _log(f"Giving up on the Allure upload for {chunk_id}; results were already submitted.")
    return False


def publish_allure(chunk_id: str, allure_dir: str, lease_token: str | None = None) -> None:
    """Best effort: pack and upload this chunk's Allure results. Problems here never fail the chunk."""
    try:
        data = pack_allure(allure_dir, _allure_max_bytes())
        if data:
            upload_allure(chunk_id, data, lease_token=lease_token)
    except Exception as e:
        _log(f"Allure upload skipped for {chunk_id}: {type(e).__name__}: {e}")


# -------------------------------------------------------------- Playwright artifacts

def _playwright_artifact_paths(directory: str) -> list[Path]:
    root = Path(directory)
    if root.is_symlink():
        _log("Ignoring symlinked Playwright output directory.")
        return []
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        name, suffix = path.name.lower(), path.suffix.lower()
        if name == "trace.zip" or suffix in (".webm", ".mp4"):
            found.append(path)
    return found


def pack_playwright(directory: str, max_bytes: int) -> bytes | None:
    """Pack pytest-playwright traces and videos with paths relative to its output directory."""
    root, files, buf, count = Path(directory), [], _CappedBuffer(max_bytes), 0
    files = _playwright_artifact_paths(directory)
    if not files:
        return None
    try:
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for path in files:
                info = tar.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o644
                with open(path, "rb") as stream:
                    tar.addfile(info, stream)
                count += 1
    except _TooBig:
        _log(f"Playwright traces/videos exceed {max_bytes} bytes; skipping the upload.")
        return None
    return buf.getvalue() if count else None


def upload_playwright(chunk_id: str, data: bytes, attempts: int = 3, backoff=None,
                      lease_token: str | None = None) -> bool:
    """Upload a chunk's bounded Playwright artifact bundle; failures never fail the test chunk."""
    backoff = PLAYWRIGHT_UPLOAD_BACKOFF if backoff is None else backoff
    url = f"{COORDINATOR_URL}/api/chunks/{quote(str(chunk_id), safe='')}/playwright"
    headers = {**leasing.with_token(HEADERS, lease_token), "Content-Type": "application/gzip"}
    for attempt in range(1, attempts + 1):
        try:
            response = requests.put(
                url, data=data, headers=headers, timeout=(10, 300), allow_redirects=False
            )
            if response.ok:
                _log(f"Uploaded Playwright traces/videos for {chunk_id} ({len(data)} bytes).")
                return True
            _log(f"Playwright artifact upload attempt {attempt}/{attempts} failed: HTTP {response.status_code}")
            if response.status_code in (400, 401, 403, 404, 409, 413):
                return False
        except requests.exceptions.RequestException as exc:
            _log(f"Playwright artifact upload attempt {attempt}/{attempts} failed: {type(exc).__name__}")
        if attempt < attempts and backoff:
            time.sleep(backoff[min(attempt - 1, len(backoff) - 1)])
    _log(f"Giving up on the Playwright artifact upload for {chunk_id}; results were already submitted.")
    return False


def publish_playwright(chunk_id: str, directory: str, lease_token: str | None = None) -> None:
    try:
        data = pack_playwright(directory, _playwright_max_bytes())
        if data:
            upload_playwright(chunk_id, data, lease_token=lease_token)
    except Exception as exc:
        _log(f"Playwright artifact upload skipped for {chunk_id}: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------- coordinator protocol

def start_heartbeat(on_cancel: Callable[[str], None] | None = None) -> threading.Event:
    """Keep the pod alive and deliver cancellation requests for its active chunk."""
    stop = threading.Event()

    def beat():
        last_sent = None
        warned = False
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                response = requests.post(
                    f"{COORDINATOR_URL}/api/runners/{RUNNER_ID}/heartbeat", headers=HEADERS, timeout=5
                )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError("Invalid heartbeat response")
                chunk_id = data.get("cancelled_chunk")
                if chunk_id is not None and (not isinstance(chunk_id, str) or not chunk_id):
                    raise ValueError("Invalid heartbeat cancellation")
                if chunk_id and on_cancel is not None and not stop.is_set():
                    on_cancel(chunk_id)
                snapshot = _live_log_snapshot()
                if _live_registered and snapshot[0] and snapshot != last_sent and not stop.is_set():
                    try:
                        log_response = requests.post(
                            f"{COORDINATOR_URL}/api/runners/{RUNNER_ID}/logs",
                            headers=HEADERS, json={"chunk_id": snapshot[0], "text": snapshot[1]}, timeout=2,
                        )
                        if log_response.ok:
                            last_sent, warned = snapshot, False
                        elif log_response.status_code != 409 and not warned:
                            _log(f"Live logs unavailable (HTTP {log_response.status_code}); update the coordinator.")
                            warned = True
                    except requests.exceptions.RequestException as exc:
                        if not warned:
                            _log(f"Live log update failed ({type(exc).__name__}); retrying.")
                            warned = True
            except (requests.exceptions.RequestException, ValueError) as exc:
                _log(f"Heartbeat failed ({type(exc).__name__}); retrying.")

    threading.Thread(target=beat, daemon=True).start()
    return stop


def release_chunk(chunk_id: str, lease_token: str | None = None) -> None:
    """Hand an unfinished chunk back to the queue so another pod runs it."""
    try:
        resp = requests.post(
            f"{COORDINATOR_URL}/api/chunks/{chunk_id}/release",
            params={"runner_id": RUNNER_ID},
            headers=leasing.with_token(HEADERS, lease_token),
            timeout=5,
        )
        resp.raise_for_status()
        outcome = resp.json().get("status")
        print(f"[{RUNNER_ID}] Release of {chunk_id}: {outcome}.")
    except (requests.exceptions.RequestException, ValueError) as e:
        # The coordinator's reaper requeues it once this pod stops heartbeating.
        print(f"[{RUNNER_ID}] Could not release {chunk_id}: {e}")


def report_exit() -> None:
    try:
        requests.post(f"{COORDINATOR_URL}/api/runners/{RUNNER_ID}/exit", headers=HEADERS, timeout=5)
    except requests.exceptions.RequestException:
        pass


def submit_results(chunk_id: str, results: list[dict], lease_token: str | None = None) -> bool:
    """True once the coordinator recorded the results; False when it refuses them (HTTP 403).

    A cancelled-run rejection raises ChunkCancelled, including when pytest finishes before heartbeat.
    Other 403s mean the lease is stale: drop the results without retries and carry on. Other failures
    are retried and, when they persist, raise RuntimeError.
    """
    headers = leasing.with_token(HEADERS, lease_token)
    # Retry so a transient coordinator blip does not strand a completed chunk as "running".
    for attempt in range(1, 4):
        try:
            resp = requests.post(
                f"{COORDINATOR_URL}/api/results/submit",
                json={"chunk_id": chunk_id, "runner_id": RUNNER_ID, "results": results},
                headers=headers,
                timeout=10,
            )
            if resp.status_code == 403:
                reason = leasing.rejection(resp, lease_token)
                if reason == "This chunk's run was cancelled":
                    raise chunk_runner.ChunkCancelled
                print(f"[{RUNNER_ID}] Results for {chunk_id} were rejected ({reason}); "
                      "this pod no longer holds the chunk. Dropping them.")
                return False
            resp.raise_for_status()
            print(f"[{RUNNER_ID}] Submitted results for {chunk_id}.")
            return True
        except requests.exceptions.RequestException as e:
            print(f"[{RUNNER_ID}] Submit attempt {attempt}/3 failed: {e}")
            time.sleep(3)
    raise RuntimeError(f"Could not submit results for {chunk_id}")


def _register_live_view() -> None:
    global _live_registered
    if _live is not None and not _live_registered:
        _live_registered = live_view.register(
            _live, requests.post, f"{COORDINATOR_URL}/api/runners/{RUNNER_ID}/view", HEADERS, _log
        )


def start_live_view() -> None:
    """GRID_LIVE_VIEW=1: start the display + VNC server and register them. Failing only costs the live view."""
    global _live, _live_registered
    _live_registered = False
    if not live_view.enabled():
        return
    work = _work_dir()
    _live = live_view.start(_log, str(work) if work.is_dir() else None)
    _register_live_view()


def poll_and_execute():
    persistent = persistent_mode()
    poll_interval = poll_interval_seconds()
    retry_delay = poll_interval if persistent else 3
    mode_label = f"{BROWSER}, persistent, poll={poll_interval:g}s" if persistent else BROWSER
    print(f"[{RUNNER_ID}] Runner initialized ({mode_label}). Polling {COORDINATOR_URL}...", flush=True)
    start_live_view()
    in_flight = {"chunk_id": None, "lease_token": None}  # the chunk held right now, and its lease secret
    current_cancel: tuple[str, threading.Event] | None = None
    idle_logged = False

    def cancel_chunk(chunk_id: str) -> None:
        active = current_cancel
        if active is not None and active[0] == chunk_id:
            active[1].set()

    def on_sigterm(signum, frame):
        # Kubernetes sends SIGTERM on eviction / scale-in / rollout. Unwinding via SystemExit
        # also kills the running pytest subprocess; the finally block requeues the chunk.
        print(f"[{RUNNER_ID}] SIGTERM received; shutting down.", flush=True)
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, on_sigterm)
    heartbeat_stop = start_heartbeat(cancel_chunk)
    try:
        while True:
            try:
                if current_cancel is not None and current_cancel[1].is_set():
                    raise chunk_runner.ChunkCancelled
                resp = requests.get(
                    f"{COORDINATOR_URL}/api/runner/lease",
                    params={"runner_id": RUNNER_ID, "browser": BROWSER, "lease_tokens": 1},
                    headers=HEADERS,
                    timeout=10,
                )
                if resp.status_code == 404:
                    if persistent:
                        _register_live_view()
                        if not idle_logged:
                            print(f"[{RUNNER_ID}] Queue empty. Waiting for work (persistent mode)...", flush=True)
                            idle_logged = True
                        time.sleep(poll_interval)
                        continue
                    print(f"[{RUNNER_ID}] Queue empty. Terminating runner pod cleanly.", flush=True)
                    break

                resp.raise_for_status()
                idle_logged = False
                _register_live_view()
                data = resp.json()
                chunk_id = data["chunk_id"]
                tests = data["tests"]
                repo, sha = data.get("repo"), data.get("sha")  # null for runs that carry no code reference
                code = f", code={_printable(repo)}@{_printable(sha, 7)}" if repo or sha else ""
                data_note = f", test_data={GRID_TEST_DATA_PATH}" if data.get("has_test_data") is True else ""
                token = leasing.accept(data.get("lease_token"), _log)  # None from an old coordinator
                pytest_args = data.get("pytest_args") or None  # admin-configured options chosen for the run

                _start_live_log(chunk_id)
                _log(f"Leased {chunk_id}{code}{data_note}: {tests}")
                in_flight.update(chunk_id=chunk_id, lease_token=token)
                cancelled = threading.Event()
                current_cancel = (chunk_id, cancelled)
                with tempfile.TemporaryDirectory(prefix="grid-allure-") as allure_dir, \
                        tempfile.TemporaryDirectory(prefix="grid-playwright-") as playwright_dir:
                    args = (tests, "", repo, sha, allure_dir if (repo or sha) else None, pytest_args)
                    output_dir = playwright_dir if (repo or sha) else None
                    if data.get("has_test_data") is True:
                        results = run_assigned_tests(
                            *args, test_data_chunk_id=chunk_id, lease_token=token,
                            playwright_dir=output_dir, cancelled=cancelled,
                        )
                    else:
                        results = run_assigned_tests(*args, playwright_dir=output_dir, cancelled=cancelled)
                    if cancelled.is_set():
                        raise chunk_runner.ChunkCancelled
                    accepted = submit_results(chunk_id, results, token)
                    _start_live_log(None)
                    in_flight.update(chunk_id=None, lease_token=None)
                    current_cancel = None
                    if accepted and (repo or sha):  # after the results: never delays or fails the chunk
                        publish_allure(chunk_id, allure_dir, token)
                        publish_playwright(chunk_id, playwright_dir, token)

            except chunk_runner.ChunkCancelled:
                cancelled_id = in_flight["chunk_id"]
                _start_live_log(None)
                if persistent:
                    in_flight.update(chunk_id=None, lease_token=None)
                    current_cancel = None
                    idle_logged = False
                    _log(f"Chunk {cancelled_id} was cancelled; tests stopped. Returning to idle polling.")
                    continue
                _log(f"Chunk {cancelled_id} was cancelled; tests stopped. Terminating runner pod cleanly.")
                break
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if persistent and status is not None and status >= 500:
                    print(f"[{RUNNER_ID}] Coordinator returned HTTP {status}. Retrying in {retry_delay:g}s...",
                          flush=True)
                    time.sleep(retry_delay)
                    continue
                print(f"[{RUNNER_ID}] Unexpected error: {e}", flush=True)
                sys.exit(1)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                print(f"[{RUNNER_ID}] Coordinator unreachable or slow. Retrying in {retry_delay:g}s...", flush=True)
                time.sleep(retry_delay)
            except Exception as e:
                print(f"[{RUNNER_ID}] Unexpected error: {e}", flush=True)
                sys.exit(1)
    finally:
        current_cancel = None
        _start_live_log(None)
        heartbeat_stop.set()
        if in_flight["chunk_id"]:
            release_chunk(in_flight["chunk_id"], in_flight["lease_token"])
        report_exit()
        if _live is not None:
            _live.stop()


if __name__ == "__main__":
    poll_and_execute()
