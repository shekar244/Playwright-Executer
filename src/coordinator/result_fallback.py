"""Recover legacy chunks' per-test outcomes from their raw Allure archives."""
import json
import logging
import math
import tarfile
from functools import lru_cache
from pathlib import Path

from .artifacts import ArtifactStore
from .tar_limits import walk_tar

log = logging.getLogger("coordinator")
MAX_RESULT_BYTES = 1 << 20
OUTCOMES = {"passed", "failed", "error", "broken", "skipped", "xfailed", "xpassed"}


def has_test_outcomes(results: list[dict]) -> bool:
    return any(
        isinstance(test, dict) and isinstance(test.get("nodeid"), str) and test["nodeid"].strip()
        and isinstance(test.get("outcome"), str) and test["outcome"].lower() in OUTCOMES
        for result in results
        for test in (result.get("test_results") if isinstance(result.get("test_results"), list) else [])
    )


def _text(value) -> str:
    return value.strip()[:1000] if isinstance(value, str) else ""


def _time(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) and 0 <= value <= 4_102_444_800_000 else None


@lru_cache(maxsize=8)
def _archive_results(path: Path, _size: int, _mtime: int, max_members: int, max_bytes: int) -> tuple[dict, ...]:
    latest = {}
    invalid = 0

    def visit(tar: tarfile.TarFile, member: tarfile.TarInfo) -> None:
        nonlocal invalid
        if not member.name.endswith("-result.json"):
            return
        if member.size > MAX_RESULT_BYTES:
            invalid += 1
            return
        source = tar.extractfile(member)
        if source is None:
            return
        try:
            with source:
                data = json.load(source)
        except (ValueError, RecursionError):
            invalid += 1
            return
        if not isinstance(data, dict):
            invalid += 1
            return
        name, full_name = _text(data.get("name")), _text(data.get("fullName"))
        nodeid = full_name or name
        if not nodeid:
            invalid += 1
            return
        if full_name and name and name != full_name.rsplit("#", 1)[-1]:
            nodeid = f"{full_name} ({name})"
        status = _text(data.get("status")).lower()
        outcome = {"broken": "error"}.get(status, status) if status in OUTCOMES else "unknown"
        start, stop = _time(data.get("start")), _time(data.get("stop"))
        duration = (stop - start) / 1000 if start is not None and stop is not None and stop >= start else None
        identity = _text(data.get("historyId")) or nodeid
        stamp = stop if stop is not None else start if start is not None else -1
        if identity not in latest or stamp >= latest[identity][0]:
            latest[identity] = (stamp, {"nodeid": nodeid, "outcome": outcome, "duration": duration})

    try:
        walk_tar(path, max_members, max_bytes, visit=visit)
    except (OSError, ValueError) as exc:
        log.warning("Allure result fallback could not read %s (%s)", path.name, type(exc).__name__)
        return ()
    if invalid:
        log.warning("Skipped %d invalid Allure result record(s) in %s", invalid, path.name)
    return tuple(row for _stamp, row in latest.values())


def chunk_results(store: ArtifactStore, run_id: str, chunk_id: str, results: list[dict]) -> list[dict]:
    """Keep reported outcomes; only synthesize results when the runner supplied none."""
    if has_test_outcomes(results):
        return results
    path = store.allure_path(run_id, chunk_id)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return results
    except OSError as exc:
        log.warning("Allure result fallback could not inspect %s (%s)", path.name, type(exc).__name__)
        return results
    if stat.st_size > store.settings.max_allure_bytes:
        log.warning("Allure result fallback archive exceeds the upload limit: %s", path.name)
        return results
    recovered = _archive_results(path, stat.st_size, stat.st_mtime_ns,
                                 store.settings.max_allure_files, store.settings.max_allure_unpacked_bytes)
    if not recovered:
        return results
    return [
        {**result, "test_results": [dict(row) for row in recovered] if index == 0 else [],
         "test_results_source": "allure"}
        for index, result in enumerate(results or [{}])
    ]
