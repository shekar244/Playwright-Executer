"""
Blueprint: Test Data routes
  GET    /api/testdata/tree   - list folders and files in the repo or the user's Grid data folder
  POST   /api/testdata/upload - upload files to the selected space/folder
  DELETE /api/testdata/file   - delete a file from the selected space/folder
  GET/PUT /api/testdata/json  - read or edit an existing JSON file in that space
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import threading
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
MAX_JSON_BYTES = 2 * 1024 * 1024
_json_lock = threading.Lock()


def _editor_json(content: str) -> tuple[str, bool]:
    converted = False

    def number(text):
        nonlocal converted
        converted = True
        return text

    def invalid_constant(_text):
        raise ValueError("JSON numbers must be finite")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON keys cannot be edited safely")
            result[key] = value
        return result

    data = json.loads(content, object_pairs_hook=pairs, parse_int=number, parse_float=number,
                      parse_constant=invalid_constant)
    holder = {"value": data}
    pending = [(holder, "value", 0)]
    count = 0
    while pending:
        parent, key, depth = pending.pop()
        value = parent[key]
        count += 1
        if depth > 40 or count > 10000:
            raise ValueError("The JSON editor supports up to 40 levels and 10,000 values")
        if isinstance(value, dict):
            pending.extend((value, child, depth + 1) for child in value)
        elif isinstance(value, list):
            pending.extend((value, child, depth + 1) for child in range(len(value)))
        elif not isinstance(value, str):
            parent[key] = "null" if value is None else "true" if value else "false"
            converted = True
    return json.dumps(holder["value"], indent=2) + "\n", converted


@bp.route("/api/testdata/json", methods=["GET", "PUT"])
@require_auth
def testdata_json():
    if request.method == "PUT":
        body, error = json_object()
        if error:
            return error
    else:
        body = request.args
    for field in ("space", "folder", "name"):
        if not isinstance(body.get(field), str):
            return jsonify({"error": f"{field} must be text"}), 400
    space = _space(body["space"])
    root, space, error = _root_for(g.user.id, space)
    if error:
        return jsonify({"error": error}), 400
    folder, error = _folder_path(root, body["folder"], repository=space == REPO_SPACE)
    if error:
        return jsonify({"error": error}), 400
    name = body["name"]
    if _safe_filename(name) != name or not name.lower().endswith(".json"):
        return jsonify({"error": "Select a JSON file name without a path"}), 400
    target = folder / name
    if target.is_symlink():
        return jsonify({"error": "Symbolic links cannot be edited"}), 400
    temp_path = None
    try:
        with _json_lock:
            if not target.is_file():
                return jsonify({"error": "JSON file not found"}), 404
            with target.open("rb") as source:
                raw = source.read(MAX_JSON_BYTES + 1)
            if len(raw) > MAX_JSON_BYTES:
                return jsonify({"error": "The JSON editor supports files up to 2 MiB"}), 413
            version = hashlib.sha256(raw).hexdigest()
            if request.method == "GET":
                content, converted = _editor_json(raw.decode("utf-8-sig"))
            else:
                content = body.get("content")
                if not isinstance(content, str) or not isinstance(body.get("version"), str):
                    return jsonify({"error": "content and version must be text"}), 400
                if body["version"] != version:
                    return jsonify({"error": "This file changed. Reopen it before saving your edits."}), 409
                saved = content.encode("utf-8")
                if len(saved) > MAX_JSON_BYTES or _total_bytes(root) - len(raw) + len(saved) > MAX_TOTAL_BYTES:
                    return jsonify({"error": "Saving exceeds the Test Data size limit"}), 413
                content, converted = _editor_json(content)
                saved = content.encode("utf-8")
                if len(saved) > MAX_JSON_BYTES or _total_bytes(root) - len(raw) + len(saved) > MAX_TOTAL_BYTES:
                    return jsonify({"error": "Saving exceeds the Test Data size limit"}), 413
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as temp:
                    temp_path = Path(temp.name)
                    temp.write(saved)
                temp_path.chmod(stat.S_IMODE(target.stat().st_mode))
                os.replace(temp_path, target)
                version = hashlib.sha256(saved).hexdigest()
    except (ValueError, RecursionError) as exc:
        return jsonify({"error": f"Cannot edit JSON: {exc}"}), 422
    except OSError:
        return jsonify({"error": "Could not read or save the JSON file"}), 500
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
    if request.method == "PUT":
        ActivityLog.record(g.user.id, "testdata_edit", f"Edited JSON in {space} Test Data", request.remote_addr)
    response = jsonify({"content": content, "version": version, "converted": converted})
    response.headers["Cache-Control"] = "no-store"
    return response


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
