import io
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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


@pytest.mark.parametrize("space", ["grid", "repo"])
def test_users_can_read_and_save_json_in_the_selected_test_data_space(app, user, admin, space):
    from amplify_server.storage import get_user_grid_test_data_dir
    root = (_set_active_repo("plain") if space == "repo"
            else get_user_grid_test_data_dir(User.get_by_username("plain").id))
    target = root / "records.json"
    original = [{"tag": "smoke", "account": {"name": "Ada", "active": "true", "count": "2", "optional": "null"}}]
    target.write_text(json.dumps(original))
    query = {"space": space, "folder": ".", "name": "records.json"}
    loaded = user.get("/api/testdata/json", query_string=query)
    assert loaded.status_code == 200 and loaded.headers["Cache-Control"] == "no-store"
    assert json.loads(loaded.get_json()["content"]) == original
    assert admin.get("/api/testdata/json", query_string=query).status_code in (400, 404)
    original[0]["account"]["name"] = "Grace"
    updated = user.put("/api/testdata/json", json={
        **query, "version": loaded.get_json()["version"], "content": json.dumps(original),
    })
    assert updated.status_code == 200
    assert json.loads(target.read_text()) == original
    assert updated.get_json()["version"] != loaded.get_json()["version"]
    stale = user.put("/api/testdata/json", json={
        **query, "version": loaded.get_json()["version"], "content": "[]",
    })
    assert stale.status_code == 409
    assert json.loads(target.read_text()) == original


@pytest.mark.parametrize("content", ['{broken', '{"x":1,"x":2}', '{"x":NaN}'])
def test_the_json_editor_rejects_data_that_cannot_be_edited_without_loss(app, user, content):
    from amplify_server.storage import get_user_grid_test_data_dir
    root = get_user_grid_test_data_dir(User.get_by_username("plain").id)
    target = root / "bad.json"
    target.write_text(content)
    response = user.get("/api/testdata/json", query_string={"space": "grid", "folder": ".", "name": "bad.json"})
    assert response.status_code == 422
    assert target.read_text() == content


def test_the_editor_saves_every_scalar_as_a_string_without_rounding_or_truncation(app, user):
    from amplify_server.storage import get_user_grid_test_data_dir
    root = get_user_grid_test_data_dir(User.get_by_username("plain").id)
    target = root / "values.json"
    text = '  001\n' + 'Long text "quoted" \\ \u00e9 ' * 1000 + '\nend  '
    original = (
        '{"id":9007199254740993123456789,"decimal":1.234567890123456789,"exponent":1e999,'
        '"enabled":true,"disabled":false,"empty":null,"array":[42,"002"],"text":'
        + json.dumps(text) + '}'
    )
    target.write_text(original)
    query = {"space": "grid", "folder": ".", "name": target.name}
    loaded = user.get("/api/testdata/json", query_string=query)
    assert loaded.status_code == 200
    payload = loaded.get_json()
    expected = {
        "id": "9007199254740993123456789", "decimal": "1.234567890123456789", "exponent": "1e999",
        "enabled": "true", "disabled": "false", "empty": "null", "array": ["42", "002"], "text": text,
    }
    assert payload["converted"] is True and json.loads(payload["content"]) == expected
    assert target.read_text() == original
    saved = user.put("/api/testdata/json", json={**query, "version": payload["version"], "content": original})
    assert saved.status_code == 200 and json.loads(target.read_text()) == expected
    reopened = user.get("/api/testdata/json", query_string=query)
    assert reopened.get_json()["converted"] is False
    assert json.loads(reopened.get_json()["content"]) == expected


def test_the_json_editor_rejects_path_traversal_links_and_invalid_saves(app, user, monkeypatch):
    from amplify_server.routes import testdata
    from amplify_server.storage import get_user_grid_test_data_dir
    root = get_user_grid_test_data_dir(User.get_by_username("plain").id)
    target = root / "data.json"
    target.write_text('{"value": 1}')
    (root / "link.json").symlink_to(target)
    query = {"space": "grid", "folder": ".", "name": "data.json"}
    version = user.get("/api/testdata/json", query_string=query).get_json()["version"]
    for change in ({"name": "../data.json"}, {"name": "link.json"}, {"folder": ".."}, {"name": "data.txt"}):
        assert user.get("/api/testdata/json", query_string={**query, **change}).status_code == 400
    invalid = user.put("/api/testdata/json", json={**query, "version": version, "content": "{bad"})
    assert invalid.status_code == 422 and target.read_text() == '{"value": 1}'
    assert user.put("/api/testdata/json", json=[]).status_code == 400
    assert app.test_client().get("/api/testdata/json", query_string=query).status_code == 401
    monkeypatch.setattr(testdata, "MAX_JSON_BYTES", 5)
    assert user.get("/api/testdata/json", query_string=query).status_code == 413


@pytest.mark.parametrize("layout", ["array", "named-records"])
def test_json_records_and_sections_expand_and_string_edits_persist_in_full(app, user, layout):
    playwright = pytest.importorskip("playwright.sync_api")
    from amplify_server.storage import get_user_grid_test_data_dir
    root = get_user_grid_test_data_dir(User.get_by_username("plain").id)
    target = root / "records.json"
    original = [
        {"name": "<img src=x onerror=alert(1)>", "account": {"code": "001", "count": 2, "active": True, "note": None}},
        {"tag": "second", "settings": {"mode": "qa"}},
    ]
    document = original if layout == "array" else {"primary": original[0], "secondary": original[1]}
    target.write_text(json.dumps(document))
    source = Path(__file__).resolve().parents[3] / "src/amplify_server"
    with playwright.sync_playwright() as driver:
        executable = os.environ.get("PLAYWRIGHT_TEST_BROWSER_PATH", driver.chromium.executable_path)
        if not Path(executable).is_file():
            pytest.skip("Chromium is not installed")
        browser = driver.chromium.launch(headless=True, executable_path=executable)
        try:
            page = browser.new_page()
            def respond(route):
                parts = urlsplit(route.request.url)
                if parts.path.startswith("/api/testdata/"):
                    if route.request.method == "PUT":
                        response = user.put(parts.path, json=route.request.post_data_json)
                    else:
                        response = user.get(parts.path, query_string={k: v[0] for k, v in parse_qs(parts.query).items()})
                    route.fulfill(status=response.status_code, content_type="application/json", body=response.get_data(as_text=True))
                else:
                    route.fulfill(content_type="text/html", body=(source / "templates/partials/testdata.html").read_text())
            page.route("**/*", respond)
            page.goto("http://testdata.test/")
            page.add_script_tag(content=(source / "static/js/testdata.js").read_text())
            page.evaluate("""() => {
              window.escHtml = value => {
                const text = document.createElement('span');
                text.textContent = value;
                return text.innerHTML.replace(/"/g, '&quot;');
              };
              document.getElementById('page-testdata').style.display = 'flex';
              initTestData();
            }""")
            page.get_by_role("button", name="View / edit JSON").click()
            records = page.locator("#tdJsonRows > details")
            records.nth(0).wait_for(state="visible")
            assert page.get_by_role("button", name="Save JSON").is_enabled()
            page.get_by_text("Existing scalar values will be saved as strings. Save JSON to apply.", exact=True).wait_for()
            assert json.loads(target.read_text()) == document
            assert records.count() == 2
            assert records.nth(0).get_attribute("open") is None
            assert page.locator("#tdJsonRows img").count() == 0
            records.nth(0).locator("summary").click()
            section = records.nth(0).locator("details")
            assert section.get_attribute("open") is None
            section.locator("summary").click()
            page.get_by_label("Value for code", exact=True).wait_for(state="visible")
            assert page.locator("#tdJsonRows select").count() == 0
            assert section.locator(".td-json-field").first.evaluate("row => row.children.length") == 2
            page.get_by_label("Value for code", exact=True).fill("002")
            page.get_by_label("Value for count", exact=True).fill("0003")
            page.get_by_label("Value for active", exact=True).fill("false")
            note = '  Leading spaces\n' + 'Full multiline value "quoted" \\ ' * 500 + '\ntrailing  '
            page.get_by_label("Value for note", exact=True).fill(note)
            page.get_by_label("Key code", exact=True).fill("count")
            page.get_by_role("button", name="Save JSON").click()
            page.get_by_text("Correct invalid fields before saving.", exact=True).wait_for()
            assert json.loads(target.read_text()) == document
            page.get_by_label("Key code", exact=True).fill("__proto__")
            page.get_by_role("button", name="Save JSON").click()
            page.get_by_text("JSON saved.", exact=True).wait_for()
            saved = json.loads(target.read_text())
            if layout == "named-records":
                saved = list(saved.values())
            assert saved[0]["account"] == {"__proto__": "002", "count": "0003", "active": "false", "note": note}
            assert saved[1] == original[1]
            page.get_by_role("button", name="Close", exact=True).click()
            page.get_by_role("button", name="View / edit JSON").click()
            records.nth(0).wait_for(state="visible")
            records.nth(0).locator("summary").click()
            records.nth(0).locator("details summary").click()
            assert page.get_by_label("Value for note", exact=True).input_value() == note
            assert page.get_by_label("Value for __proto__", exact=True).input_value() == "002"
            page.get_by_role("button", name="Collapse all").click()
            assert records.nth(0).get_attribute("open") is None
        finally:
            browser.close()
