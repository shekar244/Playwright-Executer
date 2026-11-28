"""Immutable per-user Grid test-data snapshots.

Users upload files to <workspace>/grid_test_data through the Test Data tab. A run packages
the current files into a bounded tar.gz before it starts; runners receive that snapshot
at their fixed /tmp/grid_test_data path. The server folder itself is never sent into a
repository snapshot or exposed to a runner directly.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from amplify_server.grid_snapshot import check_archive
from amplify_server.storage import get_user_grid_test_data_dir

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
MAX_FILES = 100_000
RUNNER_PATH = "/tmp/grid_test_data"
_READ_BLOCK = 1024 * 1024


class GridTestDataError(ValueError):
    """A test-data snapshot cannot be prepared or delivered."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Snapshot:
    path: Path
    size: int
    sha256: str
    files: int
    unpacked_bytes: int


def root_for(user_id: int) -> Path:
    try:
        return get_user_grid_test_data_dir(user_id)
    except OSError as exc:
        raise GridTestDataError("Grid test data storage is unavailable", 500) from exc


def _scan(root: Path) -> list[tuple[str, Path, os.stat_result]]:
    entries: list[tuple[str, Path, os.stat_result]] = []
    total = 0
    for base, dirs, files in os.walk(root, topdown=True, followlinks=False):
        path = Path(base)
        kept = []
        for name in sorted(dirs):
            child = path / name
            try:
                mode = child.lstat().st_mode
            except OSError as exc:
                raise GridTestDataError("Could not read Grid test data while preparing the run", 500) from exc
            if stat.S_ISLNK(mode):
                raise GridTestDataError("Grid test data contains a symbolic link; remove it before starting a run")
            if stat.S_ISDIR(mode):
                kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            child = path / name
            try:
                info = child.lstat()
            except OSError as exc:
                raise GridTestDataError("Could not read Grid test data while preparing the run", 500) from exc
            if not stat.S_ISREG(info.st_mode):
                kind = "symbolic link" if stat.S_ISLNK(info.st_mode) else "special file"
                raise GridTestDataError(f"Grid test data contains a {kind}: {child.relative_to(root).as_posix()}")
            total += info.st_size
            if info.st_size > MAX_UNPACKED_BYTES or total > MAX_UNPACKED_BYTES:
                raise GridTestDataError("Grid test data is larger than the 1 GiB runner limit")
            if len(entries) >= MAX_FILES:
                raise GridTestDataError(f"Grid test data has more than {MAX_FILES} files")
            entries.append((child.relative_to(root).as_posix(), child, info))
    return entries


def has_files(user_id: int) -> bool:
    root = root_for(user_id)
    for base, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            if (Path(base) / name).is_symlink():
                return True
        if files:
            return True
    return False


def _add_file(archive: tarfile.TarFile, rel: str, path: Path, expected: os.stat_result) -> int:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_UNPACKED_BYTES:
            os.close(fd)
            raise GridTestDataError(f"Grid test data changed while packaging: {rel}")
        stream = os.fdopen(fd, "rb", closefd=True)
    except OSError as exc:
        raise GridTestDataError(f"Could not read Grid test data file: {rel}", 500) from exc
    member = tarfile.TarInfo(rel)
    member.size = info.st_size
    member.mtime = int(info.st_mtime)
    member.mode = 0o755 if expected.st_mode & 0o100 else 0o644
    try:
        with stream:
            archive.addfile(member, stream)
    except (OSError, tarfile.TarError) as exc:
        raise GridTestDataError(f"Could not package Grid test data file: {rel}", 500) from exc
    return info.st_size


@contextlib.contextmanager
def build_snapshot(user_id: int) -> Iterator[Snapshot | None]:
    """Yield one immutable archive, or None when the user's Grid data folder is empty."""
    root = root_for(user_id)
    entries = _scan(root)
    if not entries:
        yield None
        return
    fd, name = tempfile.mkstemp(prefix="amplify-grid-test-data-", suffix=".tar.gz")
    os.close(fd)
    path = Path(name)
    unpacked = 0
    try:
        try:
            with tarfile.open(path, mode="w:gz") as archive:
                for rel, file_path, expected in entries:
                    unpacked += _add_file(archive, rel, file_path, expected)
            if unpacked > MAX_UNPACKED_BYTES:
                raise GridTestDataError("Grid test data is larger than the 1 GiB runner limit")
        except GridTestDataError:
            raise
        except (OSError, tarfile.TarError) as exc:
            raise GridTestDataError("Could not package Grid test data", 500) from exc
        size = path.stat().st_size
        if size > MAX_ARCHIVE_BYTES:
            raise GridTestDataError("Grid test data is larger than the 100 MiB packed limit")
        try:
            check_archive(path, max_members=MAX_FILES, max_bytes=MAX_UNPACKED_BYTES)
        except ValueError as exc:
            raise GridTestDataError(f"Grid test data cannot be sent to runners: {exc}") from None
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(_READ_BLOCK), b""):
                digest.update(block)
        yield Snapshot(path, size, digest.hexdigest(), len(entries), unpacked)
    finally:
        path.unlink(missing_ok=True)
