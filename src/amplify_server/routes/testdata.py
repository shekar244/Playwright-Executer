"""
Blueprint: Test Data routes
  GET    /api/testdata/tree   - list folders and files in the repo or the user's Grid data folder
  POST   /api/testdata/upload - upload files to the selected space/folder
  DELETE /api/testdata/file   - delete a file from the selected space/folder
"""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from flask import Blueprint, g, jsonify, request

from amplify_server.auth_utils import require_auth
from amplify_server.grid_test_data import RUNNER_PATH as RUNNER_GRID_TEST_DATA_PATH
from amplify_server.models.user import ActivityLog
from amplify_server.request_body import json_object
from amplify_server.storage import get_user_grid_test_data_dir, get_user_workspace_dir
from amplify_server.user_config_reader import UserConfigReader

bp = Blueprint("testdata", __name__)
REPO_SPACE = "repo"
GRID_SPACE = "grid"
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
_COPY_BLOCK = 1024 * 1024


def _active_repo(user_id: int) -> tuple[Path | None, str | None]:
    cfg = UserConfigReader(user_id).load()
    raw = str(cfg.get("repo_root", "")).strip()
    if not raw:
        return None, "No repo configured"

    try:
        repo = Path(raw).resolve()
        repos_root = (get_user_workspace_dir(user_id) / "repos").resolve()
    except (OSError, RuntimeError):
        return None, "Invalid repo path"

    if not repo.is_dir():
        return None, "Repo path not found"
    if not (repo / ".git").is_dir():
        return None, "Active repo is not a cloned git repository"
    try:
        repo.relative_to(repos_root)
    except ValueError:
        return None, "Active repo is outside the user workspace"
    return repo, None


def _root_for(user_id: int, raw_space: str) -> tuple[Path | None, str | None, str | None]:
    if raw_space == GRID_SPACE:
        try:
            return get_user_grid_test_data_dir(user_id), GRID_SPACE, None
        except OSError:
            return None, None, "Grid test data folder is unavailable"
    if raw_space != REPO_SPACE:
        return None, None, "Unknown Test Data space"
    repo, error = _active_repo(user_id)
    return repo, REPO_SPACE, error


def _space(raw) -> str:
    value = str(raw or REPO_SPACE).strip().lower()
    return value if value in (REPO_SPACE, GRID_SPACE) else ""


def _folder_path(root: Path, raw: str, *, repository: bool) -> tuple[Path | None, str | None]:
    raw = (raw or "").strip().replace("\\", "/")
    if raw in ("", "."):
        target = root
    else:
        if raw.startswith("/") or ".." in raw.split("/"):
            return None, "Invalid folder"
        target = root.joinpath(*[part for part in raw.split("/") if part])
        current = root
        for part in raw.split("/"):
            if not part or part == ".":
                continue
            current /= part
            if current.is_symlink():
                return None, "Symbolic-link folders are not available as Test Data"
        try:
            target = target.resolve()
        except (OSError, RuntimeError):
            return None, "Invalid folder"

    try:
        target.relative_to(root)
    except ValueError:
        return None, "Folder is outside the selected Test Data space"
    if repository and (target == root / ".git" or str(target).startswith(str(root / ".git") + os.sep)):
        return None, ".git is not available as Test Data"
    if not target.is_dir():
        return None, "Folder not found"
    return target, None


def _relative_folder(root: Path, folder: Path) -> str:
    return "." if folder == root else folder.relative_to(root).as_posix()


def _safe_filename(raw: str) -> str | None:
    value = str(raw)
    name = Path(value.replace("\\", "/")).name
    if not name or name in (".", "..") or len(name) > 255 \
            or any(ord(c) < 32 or ord(c) == 127 for c in name):
        return None
    return name


def _folders(root: Path, *, repository: bool) -> list[dict]:
    found = [{"name": ".", "path": "."}]
    for base, dirs, _files in os.walk(root, topdown=True, followlinks=False):
        dirs[:] = sorted(
            name for name in dirs
            if not (Path(base) / name).is_symlink()
            and not (repository and ".git" == name)
        )
        for name in dirs:
            path = Path(base) / name
            found.append({
                "name": path.relative_to(root).as_posix(),
                "path": path.relative_to(root).as_posix(),
            })
    return sorted(found, key=lambda entry: (entry["path"] != ".", entry["path"].lower()))


def _regular_size(path: Path) -> int:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return 0
    return info.st_size


def _total_bytes(root: Path) -> int:
    total = 0
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(base) / name).is_symlink()]
        for name in files:
            total += _regular_size(Path(base) / name)
            if total > MAX_TOTAL_BYTES:
                break
        if total > MAX_TOTAL_BYTES:
            break
    return total


@bp.route("/api/testdata/tree")
@require_auth
def testdata_tree():
    space = _space(request.args.get("space"))
    if not space:
        return jsonify({"error": "Unknown Test Data space"}), 400
    root, space, error = _root_for(g.user.id, space)
    if error:
        return jsonify({"error": error}), 400

    folder_raw = request.args.get("folder", ".").strip()
    folder, error = _folder_path(root, folder_raw, repository=space == REPO_SPACE)
    if error:
        return jsonify({"error": error}), 400

    files = []
    for child in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_file() or child.is_symlink():
            continue
        info = child.stat()
        files.append({
            "name": child.name,
            "size": info.st_size,
            "modified": int(info.st_mtime),
        })

    return jsonify({
        "space": space,
        "repo": root.name if space == REPO_SPACE else "grid_test_data",
        "label": "Repository root" if space == REPO_SPACE else "Grid test data",
        "runner_path": RUNNER_GRID_TEST_DATA_PATH if space == GRID_SPACE else None,
        "server_path": str(folder),
        "folder": _relative_folder(root, folder),
        "folders": _folders(root, repository=space == REPO_SPACE),
        "files": files,
    })


@bp.route("/api/testdata/upload", methods=["POST"])
@require_auth
def testdata_upload():
    space = _space(request.form.get("space"))
    if not space:
        return jsonify({"error": "Unknown Test Data space"}), 400
    root, space, error = _root_for(g.user.id, space)
    if error:
        return jsonify({"error": error}), 400

    folder, error = _folder_path(root, request.form.get("folder", "."), repository=space == REPO_SPACE)
    if error:
        return jsonify({"error": error}), 400

    uploads = request.files.getlist("files")
    if not uploads:
        return jsonify({"error": "Choose at least one file"}), 400

    uploaded = []
    replaced = []
    for storage in uploads:
        name = _safe_filename(storage.filename)
        if not name:
            return jsonify({"error": "Invalid file name"}), 400
        destination = folder / name
        if destination.is_symlink():
            return jsonify({"error": f"Cannot replace symbolic link: {name}"}), 400

        existed = destination.is_file()
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
                temp_path = Path(temp.name)
                written = 0
                while True:
                    block = storage.stream.read(_COPY_BLOCK)
                    if not block:
                        break
                    written += len(block)
                    if written > MAX_FILE_BYTES:
                        raise OSError("file limit exceeded")
                    temp.write(block)
            current = destination.stat().st_size if existed else 0
            if _total_bytes(root) - current + written > MAX_TOTAL_BYTES:
                raise OSError("space limit exceeded")
            os.replace(temp_path, destination)
        except OSError as exc:
            if temp_path:
                temp_path.unlink(missing_ok=True)
            if "limit exceeded" in str(exc):
                limit = "100 MiB per file" if "file limit" in str(exc) else "1 GiB total"
                return jsonify({"error": f"Test Data upload exceeds the {limit} limit"}), 413
            return jsonify({"error": f"Could not upload {name}"}), 500

        record = destination.relative_to(root).as_posix()
        (replaced if existed else uploaded).append(record)

    ActivityLog.record(
        g.user.id,
        "testdata_upload",
        f"Uploaded {len(uploaded)} file(s); replaced {len(replaced)} file(s) in "
        f"{'Grid test data' if space == GRID_SPACE else 'the repository'}",
        request.remote_addr,
    )
    return jsonify({
        "ok": True,
        "uploaded": uploaded,
        "replaced": replaced,
    })


@bp.route("/api/testdata/file", methods=["DELETE"])
@require_auth
def testdata_delete():
    body, error = json_object()
    if error:
        return error

    space = _space(body.get("space"))
    if not space:
        return jsonify({"error": "Unknown Test Data space"}), 400
    root, space, error = _root_for(g.user.id, space)
    if error:
        return jsonify({"error": error}), 400

    folder, error = _folder_path(root, str(body.get("folder", "")).strip(), repository=space == REPO_SPACE)
    if error:
        return jsonify({"error": error}), 400
    name = _safe_filename(str(body.get("name", "")).strip())
    if not name:
        return jsonify({"error": "File name required"}), 400

    raw_destination = folder / name
    if raw_destination.is_symlink():
        return jsonify({"error": "Symbolic links cannot be deleted"}), 400
    destination = raw_destination.resolve()
    try:
        destination.relative_to(root)
    except ValueError:
        return jsonify({"error": "File is outside the selected Test Data space"}), 400
    if destination.is_symlink() or not destination.is_file():
        return jsonify({"error": "File not found"}), 404

    try:
        destination.unlink()
    except OSError as exc:
        return jsonify({"error": f"Could not delete file: {exc}"}), 500

    ActivityLog.record(
        g.user.id,
        "testdata_delete",
        f"Deleted {destination.relative_to(root).as_posix()} from "
        f"{'Grid test data' if space == GRID_SPACE else 'the repository'}",
        request.remote_addr,
    )
    return jsonify({"ok": True, "deleted": destination.relative_to(root).as_posix()})
