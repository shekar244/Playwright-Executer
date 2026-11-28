import io
from pathlib import Path

import pytest

from amplify_server.models.user import User
from amplify_server.user_config_reader import UserConfigReader


@pytest.fixture
def app(data_dir):
    from amplify_server.server import app as real_app
    return real_app


def _set_active_repo(user_name):
    user = User.get_by_username(user_name)
    repo = Path(user_name)
    from amplify_server.storage import get_user_workspace_dir
    repo = get_user_workspace_dir(user.id) / "repos" / "demo"
    (repo / "testdata" / "nested").mkdir(parents=True)
    (repo / ".git").mkdir()
    reader = UserConfigReader(user.id)
    cfg = reader.load()
    cfg["repo_root"] = str(repo)
    reader.save(cfg)
    return repo


def test_test_data_tab_is_available_to_regular_users(app, user):
    repo = _set_active_repo("plain")
    page = user.get("/").get_data(as_text=True)
    assert 'id="navbtn-testdata"' in page
    assert 'id="page-testdata"' in page
    assert 'id="tdFolderTree"' in page


def test_test_data_lists_only_files_in_the_active_cloned_repo(app, user):
    repo = _set_active_repo("plain")
    (repo / "testdata" / "nested" / "users.csv").write_text("name\nAda\n")
    r = user.get("/api/testdata/tree", query_string={"folder": "testdata/nested"})
    assert r.status_code == 200
    data = r.get_json()
    assert data["folder"] == "testdata/nested"
    assert data["files"] == [{
        "name": "users.csv",
        "size": 9,
        "modified": data["files"][0]["modified"],
    }]
    assert "testdata/nested" in [folder["path"] for folder in data["folders"]]


def test_grid_test_data_is_a_separate_user_space_without_an_active_repo(app, user):
    from amplify_server.storage import get_user_grid_test_data_dir

    root = get_user_grid_test_data_dir(User.get_by_username("plain").id)
    r = user.post(
        "/api/testdata/upload",
        data={"space": "grid", "folder": ".", "files": [(io.BytesIO(b"user,case\n"), "users.csv")]},
        content_type="multipart/form-data",
    )

    assert r.status_code == 200 and r.get_json()["uploaded"] == ["users.csv"]
    assert (root / "users.csv").read_bytes() == b"user,case\n"
    listed = user.get("/api/testdata/tree", query_string={"space": "grid"}).get_json()
    assert listed["space"] == "grid" and listed["folder"] == "."
    assert listed["server_path"] == str(root)
    assert listed["runner_path"] == "/tmp/grid_test_data"
    assert listed["files"][0]["name"] == "users.csv"
    assert user.get("/api/testdata/tree").status_code == 400


def test_grid_test_data_deletes_only_the_selected_users_file(app, user, admin):
    user_id = User.get_by_username("plain").id
    admin_id = User.get_by_username("boss").id
    from amplify_server.storage import get_user_grid_test_data_dir
    user_root = get_user_grid_test_data_dir(user_id)
    admin_root = get_user_grid_test_data_dir(admin_id)
    (user_root / "shared.csv").write_text("user")
    (admin_root / "shared.csv").write_text("admin")

    response = user.delete(
        "/api/testdata/file", json={"space": "grid", "folder": ".", "name": "shared.csv"}
    )

    assert response.status_code == 200
    assert not (user_root / "shared.csv").exists()
    assert (admin_root / "shared.csv").read_text() == "admin"


def test_test_data_ui_can_switch_between_repository_and_grid_space(app, user):
    body = user.get("/").get_data(as_text=True)
    script = (
        Path(__file__).resolve().parents[3] / "src/amplify_server/static/js/testdata.js"
    ).read_text()

    assert 'id="tdSpaceRepo"' in body and 'id="tdSpaceGrid"' in body
    assert "Runner path: /tmp/grid_test_data" in body
    assert "data.server_path ||" in script
    assert "space=${encodeURIComponent(_tdSelectedSpace)}" in script
    assert "form.append('space', _tdSelectedSpace)" in script
    assert "button.dataset.space" in script


def test_grid_test_data_is_first_and_selected_with_a_dark_active_style(app, user):
    body = user.get("/").get_data(as_text=True)
    script = (
        Path(__file__).resolve().parents[3] / "src/amplify_server/static/js/testdata.js"
    ).read_text()
    css = (
        Path(__file__).resolve().parents[3] / "src/amplify_server/static/css/amplify.css"
    ).read_text()

    grid = body.index('id="tdSpaceGrid"')
    repository = body.index('id="tdSpaceRepo"')
    assert grid < repository
    assert 'id="tdSpaceGrid" data-space="grid" class="active" aria-pressed="true"' in body
    assert "let _tdSelectedSpace = 'grid';" in script
    assert "button.setAttribute('aria-pressed', String(selected))" in script
    assert "--control-selected-bg: #303640;" in css
    assert "button[class].active" in css


def test_test_data_uploads_replaces_and_deletes_any_file_type(app, user):
    repo = _set_active_repo("plain")
    r = user.post(
        "/api/testdata/upload",
        data={"folder": "testdata", "files": [(io.BytesIO(b"first"), "accounts.any")]},
        content_type="multipart/form-data",
    )
    assert r.status_code == 200
    assert r.get_json()["uploaded"] == ["testdata/accounts.any"]
    target = repo / "testdata" / "accounts.any"
    assert target.read_bytes() == b"first"

    r = user.post(
        "/api/testdata/upload",
        data={"folder": "testdata", "files": [(io.BytesIO(b"replacement"), "accounts.any")]},
        content_type="multipart/form-data",
    )
    assert r.status_code == 200
    assert r.get_json()["replaced"] == ["testdata/accounts.any"]
    assert target.read_bytes() == b"replacement"

    r = user.delete(
        "/api/testdata/file",
        json={"folder": "testdata", "name": "accounts.any"},
    )
    assert r.status_code == 200
    assert not target.exists()


@pytest.mark.parametrize("folder", ["../outside", "/tmp", ".git", ".git/config"])
def test_test_data_rejects_paths_outside_folders(app, user, folder):
    repo = _set_active_repo("plain")
    r = user.post(
        "/api/testdata/upload",
        data={"folder": folder, "files": [(io.BytesIO(b"bad"), "bad.txt")]},
        content_type="multipart/form-data",
    )
    assert r.status_code == 400
    assert not (repo.parent / "outside" / "bad.txt").exists()


@pytest.mark.parametrize("folder", ["../outside", "/tmp", "missing"])
def test_grid_test_data_rejects_invalid_folders(app, user, folder):
    r = user.post(
        "/api/testdata/upload",
        data={"space": "grid", "folder": folder, "files": [(io.BytesIO(b"bad"), "bad.txt")]},
        content_type="multipart/form-data",
    )

    assert r.status_code == 400


def test_test_data_requires_an_active_cloned_repo(app, user):
    r = user.get("/api/testdata/tree")
    assert r.status_code == 400
