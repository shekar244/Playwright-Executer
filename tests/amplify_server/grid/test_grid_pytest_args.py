"""Extra pytest arguments for Grid runs: an admin defines them (Admin → Grid), users pick values in the Grid tab, and the
run carries [{"flag", "style", "value"}] to the coordinator and on to the runner pods.

Covers the definitions an admin may save, how a user's pick becomes arguments, the endpoints, what reaches the
coordinator (and that an older coordinator is refused rather than silently dropping them), and that the rules are the
same in Amplify, the coordinator and the runner.
"""
import ast
import importlib
import os
from pathlib import Path

import pytest
from flask import Flask

from amplify_server import grid_args
from amplify_server.routes import grid

ROOT = Path(__file__).resolve().parents[3]
ENV = {"flag": "--env", "label": "Environment", "kind": "choice", "style": "separate",
       "values": ["qa3", "int", "prod"], "default": "qa3", "required": False}
MARKS = {"flag": "-m", "label": "Markers", "kind": "choice", "style": "separate", "values": ["smoke", "regression"],
         "default": "smoke", "required": False}
LF = {"flag": "--lf", "label": "Last failures", "kind": "switch", "style": "switch", "default": False}
SIT = {"flag": "--env", "label": "SIT environment", "kind": "toggle", "style": "separate",
       "value": "SIT", "default": True}


# ── definitions ───────────────────────────────────────────────────────────────

def test_with_nothing_saved_there_are_no_extra_arguments(data_dir):
    assert grid_args.load_definitions() == []


def test_definitions_are_saved_in_canonical_form(data_dir):
    saved = grid_args.save_definitions([
        {"flag": " --env ", "kind": "environment", "style": "joined", "label": " Env ",
         "values": ["qa3", "int"], "default": "qa3"},
        {"flag": "-m", "kind": "choice", "values": [" smoke ", "regression", "smoke"]},
        {"flag": "--lf", "kind": "switch", "default": True, "style": "joined"},
        {"flag": "-c", "kind": "choice", "values": ["config/pytest.ini"], "required": True},
    ])

    assert saved == [
        {"flag": "--env", "label": "Env", "kind": "choice", "style": "joined",
         "values": ["qa3", "int"], "required": False, "default": "qa3"},
        {"flag": "-m", "label": "-m", "kind": "choice", "style": "separate", "values": ["smoke", "regression"],
         "required": False, "default": ""},
        {"flag": "--lf", "label": "--lf", "kind": "switch", "style": "switch", "default": True},
        {"flag": "-c", "label": "-c", "kind": "choice", "style": "separate", "values": ["config/pytest.ini"],
         "required": True, "default": "config/pytest.ini"},              # required without a default: the first value
    ]
    assert grid_args.load_definitions() == saved


def test_saving_an_empty_list_means_no_extra_arguments(data_dir):
    grid_args.save_definitions([])
    assert grid_args.load_definitions() == []


def test_an_old_environment_argument_migrates_to_a_normal_choice(data_dir):
    from amplify_server import server_secrets as ss
    ss.save_grid_config(environments=["qa3", "int"], default_environment="int")

    saved = grid_args.save_definitions([
        {"flag": "--env", "label": "Environment", "kind": "environment", "style": "separate"}
    ])

    assert saved == [dict(ENV, values=["qa3", "int"], default="int")]


@pytest.mark.parametrize("items, why", [
    ([{"flag": "env", "kind": "environment"}], "not a pytest option"),
    ([{"flag": "--env value", "kind": "environment"}], "not a pytest option"),
    ([{"flag": "-m", "kind": "choice", "style": "joined", "values": ["x"]}], "short option"),
    ([{"flag": "-m", "kind": "choice", "values": []}], "give 1 to"),
    ([{"flag": "-m", "kind": "choice", "values": ["--collect-only"]}], "cannot start with '-'"),
    ([{"flag": "-m", "kind": "choice", "values": ["a\nb"]}], "printable"),
    ([{"flag": "-m", "kind": "choice", "values": ["a"], "default": "b"}], "default must be one of"),
    ([{"flag": "--lf", "kind": "switch", "default": "yes"}], r"on \(true\) or off"),
    ([dict(SIT, value="")], "write the value after the option"),
    ([dict(SIT, value="--other")], "cannot start with '-'"),
    ([dict(SIT, value="SIT\nother")], "characters"),
    ([dict(SIT, default="SIT")], r"on \(true\) or off"),
    ([{"flag": "--x", "kind": "bogus"}], "kind must be"),
    ([dict(ENV, report_environment="yes")], "use in reporting environment"),
    ([MARKS, MARKS], "defined twice"),
    ([dict(LF, flag=f"--o{i}") for i in range(101)], "At most 100"),
    ("--env", "must be a list"),
    ([None], "must be an object"),
])
def test_bad_definitions_are_refused_and_nothing_is_saved(data_dir, items, why):
    with pytest.raises(ValueError, match=why):
        grid_args.save_definitions(items)
    assert grid_args.load_definitions() == []


@pytest.mark.parametrize("flag", [
    "--alluredir", "--basetemp", "--confcutdir", "--dist", "--maxprocesses", "--numprocesses",
    "--override-ini", "--rootdir", "-n", "-o", "-p",
])
def test_runner_value_options_are_configurable(data_dir, flag):
    saved = grid_args.save_definitions([
        {"flag": flag, "label": flag, "kind": "choice", "values": ["configured"],
         "default": "configured", "visible": False}
    ])

    assert saved[0]["flag"] == flag and saved[0]["visible"] is False
    assert grid_args.resolve(saved, {flag: "ignored"}) == [
        {"flag": flag, "style": "separate", "value": "configured"}
    ]


@pytest.mark.parametrize("flag", ["--headed", "--pyargs", "-h", "--help", "-V", "--version"])
def test_runner_switch_options_are_configurable(data_dir, flag):
    saved = grid_args.save_definitions([
        {"flag": flag, "label": flag, "kind": "switch", "default": True, "visible": False}
    ])

    assert grid_args.resolve(saved, {}) == [{"flag": flag, "style": "switch", "value": None}]


def test_admin_catalog_starts_empty_without_preloaded_defaults(data_dir):
    assert grid_args.admin_definitions() == []
    assert grid_args.load_definitions() == []


def test_saving_admin_arguments_keeps_only_the_saved_rows_and_does_not_restore_removed_presets(data_dir):
    saved = grid_args.save_admin_definitions([MARKS, dict(ENV, visible=True)])

    assert saved == [MARKS, ENV]
    assert grid_args.admin_definitions() == [MARKS, ENV]
    assert grid_args.save_admin_definitions([]) == []
    assert grid_args.admin_definitions() == []


# ── a user's pick ─────────────────────────────────────────────────────────────

DEFS = [ENV, MARKS, LF]


def test_a_pick_becomes_the_runs_arguments():
    assert grid_args.resolve(DEFS, {"--env": "int", "-m": "regression", "--lf": True}) == [
        {"flag": "--env", "style": "separate", "value": "int"},
        {"flag": "-m", "style": "separate", "value": "regression"},
        {"flag": "--lf", "style": "switch", "value": None},
    ]


def test_defaults_apply_when_nothing_is_picked():
    assert grid_args.resolve(DEFS, None) == [{"flag": "--env", "style": "separate", "value": "qa3"},
                                            {"flag": "-m", "style": "separate", "value": "smoke"}]


def test_marked_arguments_form_a_reporting_environment_without_changing_pytest_args():
    definitions = [dict(ENV, report_environment=True), dict(MARKS, report_environment=True),
                   dict(LF, report_environment=True)]
    args = grid_args.resolve(definitions, {"--env": "int", "-m": "regression", "--lf": True})
    # Values only, never option names; an enabled switch contributes its label.
    assert grid_args.reporting_environment(definitions, args) == "int-regression-Last failures"
    assert grid_args.words(args) == ["--env", "int", "-m", "regression", "--lf"]
    assert grid_args.reporting_environment(definitions, grid_args.resolve(
        definitions, {"--env": "int", "-m": "", "--lf": False})) == "int"
    assert grid_args.reporting_environment(definitions, []) == ""
    assert grid_args.reporting_environment(DEFS, args) is None


def test_not_passed_and_switched_off_leave_the_option_out():
    assert grid_args.resolve(DEFS, {"--env": "", "-m": "", "--lf": False}) == []


@pytest.mark.parametrize("style, expected", [("separate", ["--env", "SIT"]), ("joined", ["--env=SIT"])])
def test_a_valued_checkbox_includes_or_omits_the_whole_argument(data_dir, style, expected):
    saved = grid_args.save_definitions([dict(SIT, style=style, report_environment=True)])
    assert grid_args.load_definitions() == saved
    included = grid_args.resolve(saved, {"--env": True})
    assert grid_args.words(included) == expected
    assert grid_args.resolve(saved, {}) == included
    assert grid_args.reporting_environment(saved, included) == "SIT"
    assert grid_args.resolve(saved, {"--env": False}) == []
    assert grid_args.reporting_environment(saved, []) == ""
    hidden = [dict(saved[0], visible=False)]
    assert grid_args.resolve(hidden, {"--env": False}) == included
    with pytest.raises(ValueError, match=r"on \(true\) or off"):
        grid_args.resolve(saved, {"--env": "SIT"})


@pytest.mark.parametrize("written, style, words", [
    ("--tracing on", "separate", ["--tracing", "on"]),
    ("  --tracing   on ", "separate", ["--tracing", "on"]),
    ("--tracing=on", "joined", ["--tracing=on"]),
    ("--tracing=retain-on-failure", "joined", ["--tracing=retain-on-failure"]),
])
def test_a_valued_checkbox_may_carry_its_value_in_the_option(data_dir, written, style, words):
    # The option text decides the format and the value; a separately sent style / value is not considered.
    saved = grid_args.save_definitions([{"flag": written, "label": "Tracing", "kind": "toggle",
                                         "style": "joined" if style == "separate" else "separate",
                                         "value": "ignored", "default": True}])
    assert saved == [{"flag": "--tracing", "label": "Tracing", "kind": "toggle", "style": style,
                      "value": words[-1].split("=")[-1], "default": True}]
    assert grid_args.words(grid_args.resolve(saved, {})) == words


@pytest.mark.parametrize("item, why", [
    ({"flag": "--tracing", "kind": "toggle"}, "write the value after the option"),
    ({"flag": "--tracing=", "kind": "toggle"}, "write the value after the option"),
    ({"flag": "-t=on", "kind": "toggle"}, "short option"),
    ({"flag": "--tracing -x", "kind": "toggle"}, "cannot start with '-'"),
    ({"flag": "--tracing on", "kind": "switch"}, "choose On/off with value"),
    ({"flag": "--tracing on", "kind": "choice", "values": ["on"]}, "choose On/off with value"),
])
def test_an_option_written_with_a_value_needs_on_off_with_value(data_dir, item, why):
    with pytest.raises(ValueError, match=why):
        grid_args.save_definitions([item])
    assert grid_args.load_definitions() == []


def test_the_words_the_runner_builds():
    args = grid_args.resolve([dict(ENV, style="joined"), MARKS, LF], {"--lf": True})
    assert grid_args.words(args) == ["--env=qa3", "-m", "smoke", "--lf"]


@pytest.mark.parametrize("selection, why", [
    ({"-m": "nightly"}, "not one of the values"),
    ({"-p": "evil"}, "not one of the pytest arguments"),
    ({"--lf": "yes"}, r"on \(true\) or off"),
    ("-m smoke", "must be an object"),
])
def test_a_pick_outside_what_the_admin_allowed_is_refused(selection, why):
    with pytest.raises(ValueError, match=why):
        grid_args.resolve(DEFS, selection)


def test_a_required_choice_must_be_made():
    with pytest.raises(ValueError, match="Choose a value for Config"):
        grid_args.resolve([{"flag": "-c", "label": "Config", "kind": "choice", "style": "separate",
                            "values": ["a.ini"], "required": True, "default": ""}], {"-c": ""})


# ── the endpoints ─────────────────────────────────────────────────────────────

@pytest.fixture
def app(data_dir):
    flask_app = Flask(__name__)
    for name in ("auth", "admin", "grid"):
        flask_app.register_blueprint(importlib.import_module(f"amplify_server.routes.{name}").bp)
    return flask_app


class Coordinator:
    def __init__(self, features=("code-delivery", "pytest-args")):
        self.features, self.calls = list(features), []

    def __call__(self, method, path, params=None, body=None, timeout=None):
        self.calls.append((method, path, body))
        if path == "/api/config":
            return {"features": self.features, "browsers": ["chromium"]}, 200
        if method == "POST" and path == "/api/runs":
            return {"run_id": "run-1", "chunks_queued": 1, "browsers": ["chromium"],
                    **{k: body.get(k) for k in ("pytest_args",)}}, 200
        return {"error": "unexpected"}, 500


@pytest.fixture
def coordinator(monkeypatch):
    fake = Coordinator()
    monkeypatch.setattr(grid, "coordinator_request", fake)
    return fake


def test_only_admins_can_change_the_arguments(admin, user):
    assert user.post("/api/admin/grid/pytest-args", json={"arguments": []}).status_code == 403
    assert user.get("/api/admin/grid/pytest-args").status_code == 403


def test_the_admin_panel_starts_empty_with_no_preloaded_arguments(admin, user):
    resp = admin.get("/api/admin/grid/pytest-args").get_json()

    assert resp["arguments"] == []
    assert resp["reserved"] == []
    assert [item["flag"] for item in resp["runner_defaults"]] == [
        "-v", "-n / --numprocesses", "-p", "-o", "--alluredir", "--headed", "--output",
    ]
    assert user.get("/api/grid/pytest-args").get_json() == {"arguments": []}


def test_an_admin_saves_them_and_users_see_them(admin, user):
    resp = admin.post("/api/admin/grid/pytest-args", json={"arguments": [ENV, MARKS]})

    assert resp.status_code == 200
    assert resp.get_json()["arguments"] == [ENV, MARKS]
    assert admin.get("/api/admin/grid/pytest-args").get_json()["arguments"] == [ENV, MARKS]
    assert resp.get_json()["reserved"] == []
    assert user.get("/api/grid/pytest-args").get_json() == {"arguments": [ENV, MARKS]}
    log = admin.get("/api/admin/activity").get_json()
    assert any(a["action"] == "admin_update_grid_pytest_args" and "--env, -m" in a["detail"] for a in log)

    cleared = admin.post("/api/admin/grid/pytest-args", json={"arguments": []})
    assert cleared.status_code == 200 and cleared.get_json()["arguments"] == []
    assert admin.get("/api/admin/grid/pytest-args").get_json()["arguments"] == []


def test_hidden_arguments_use_their_defaults_without_appearing_in_new_run(admin, user, coordinator):
    hidden = dict(MARKS, default="regression", visible=False)
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [hidden, LF]})

    visible = user.get("/api/grid/pytest-args").get_json()["arguments"]
    assert [a["flag"] for a in visible] == ["--lf"]

    start(user, pytest_args={"-m": "smoke"})

    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert sent["pytest_args"] == [{"flag": "-m", "style": "separate", "value": "regression"}]


def test_the_admin_can_select_visible_and_hidden_arguments_for_reporting(admin, user, coordinator):
    coordinator.features.append("report-environment")
    definitions = [dict(ENV, report_environment=True),
                   dict(MARKS, visible=False, default="regression", report_environment=True)]
    saved = admin.post("/api/admin/grid/pytest-args", json={"arguments": definitions})
    assert saved.status_code == 200 and saved.get_json()["arguments"] == definitions
    assert admin.get("/api/admin/grid/pytest-args").get_json()["arguments"] == definitions

    response = start(user, pytest_args={"--env": "int", "-m": "smoke"})
    assert response.status_code == 200
    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert sent["report_environment"] == "int-regression"
    assert sent["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "int"},
                                   {"flag": "-m", "style": "separate", "value": "regression"}]


def test_the_reporting_environment_requires_a_supporting_coordinator(admin, user, coordinator):
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [dict(ENV, report_environment=True)]})
    response = start(user)
    assert response.status_code == 502 and "reporting environment combinations" in response.get_json()["error"]
    assert not any(path == "/api/runs" for _, path, _ in coordinator.calls)


def test_marked_but_unselected_options_do_not_fall_back_to_an_unmarked_env(admin, user, coordinator):
    coordinator.features.append("report-environment")
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [ENV, dict(LF, report_environment=True)]})
    assert start(user).status_code == 200
    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert sent["report_environment"] == ""
    assert sent["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "qa3"}]


def test_an_oversized_combined_reporting_environment_is_rejected(admin, user, coordinator):
    definitions = [dict(ENV, values=["a" * 150], default="a" * 150, report_environment=True),
                   dict(MARKS, values=["b" * 150], default="b" * 150, report_environment=True)]
    assert admin.post("/api/admin/grid/pytest-args", json={"arguments": definitions}).status_code == 200
    response = start(user)
    assert response.status_code == 400 and "at most 200 characters" in response.get_json()["error"]
    assert not any(path == "/api/runs" for _, path, _ in coordinator.calls)


def test_a_hidden_environment_option_is_just_a_hidden_pytest_choice(admin, user, coordinator):
    hidden = dict(ENV, default="prod", visible=False)
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [hidden]})

    assert user.get("/api/grid/pytest-args").get_json() == {"arguments": []}
    start(user)
    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert "environment" not in sent
    assert sent["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "prod"}]


@pytest.mark.parametrize("body", [{"arguments": [{"flag": "--bad option", "kind": "switch"}]},
                                  {"arguments": "x"}, ["x"]])
def test_bad_admin_input_is_a_400(admin, body):
    resp = admin.post("/api/admin/grid/pytest-args", json=body)

    assert resp.status_code == 400 and resp.get_json()["error"]


def start(client, **extra):
    return client.post("/api/grid/runs", json={"tests": ["tests/test_a.py"], "browsers": ["chromium"], **extra})


def test_a_run_carries_the_picked_arguments_to_the_coordinator(admin, user, coordinator):
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [ENV, MARKS, LF]})

    resp = start(user, pytest_args={"-m": "regression", "--lf": True})

    assert resp.status_code == 200
    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert sent["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "qa3"},
                                   {"flag": "-m", "style": "separate", "value": "regression"},
                                   {"flag": "--lf", "style": "switch", "value": None}]
    assert "environment" not in sent


@pytest.mark.parametrize("surface", ["grid", "scheduler"])
def test_a_valued_checkbox_sends_both_words_when_checked_and_neither_when_unchecked(admin, user, coordinator, surface):
    playwright = pytest.importorskip("playwright.sync_api")
    assert admin.post("/api/admin/grid/pytest-args", json={"arguments": [SIT]}).status_code == 200
    definitions = user.get("/api/grid/pytest-args").get_json()["arguments"]
    html = (ROOT / f"src/amplify_server/templates/partials/{surface}.html").read_text()
    script = (ROOT / f"src/amplify_server/static/js/{surface}.js").read_text()
    with playwright.sync_playwright() as driver:
        executable = os.environ.get("PLAYWRIGHT_TEST_BROWSER_PATH", driver.chromium.executable_path)
        if not Path(executable).is_file():
            pytest.skip("Chromium is not installed")
        browser = driver.chromium.launch(headless=True, executable_path=executable)
        try:
            page = browser.new_page()
            page.set_content(html)
            page.add_script_tag(content=script)
            if surface == "grid":
                page.evaluate("""defs => {
                    document.getElementById('page-grid').classList.add('active');
                    _gridArgDefs = defs; _gridRenderArgs(defs); _gridUpdateArgPreview();
                }""", definitions)
                selection = "_gridArgSelection()"
                preview = page.locator("#gridEnvArg")
            else:
                page.evaluate("""defs => {
                    document.getElementById('page-scheduler').classList.add('active');
                    _sArgDefs = defs; _sRenderArgs(); _sUpdatePreview();
                }""", definitions)
                selection = "_sArgSelection()"
                preview = page.locator("#schedConfigPreview")
            checkbox = page.get_by_role("checkbox", name="pass --env SIT", exact=True)
            assert checkbox.is_checked() and "--env SIT" in preview.inner_text()
            selected = page.evaluate(selection)
            assert selected == {"--env": True}
            assert start(user, pytest_args=selected).status_code == 200
            sent = next(body for _, path, body in coordinator.calls if path == "/api/runs")
            assert sent["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "SIT"}]
            coordinator.calls.clear()
            checkbox.uncheck()
            assert "--env" not in preview.inner_text() and "SIT" not in preview.inner_text()
            selected = page.evaluate(selection)
            assert selected == {"--env": False}
            assert start(user, pytest_args=selected).status_code == 200
            sent = next(body for _, path, body in coordinator.calls if path == "/api/runs")
            assert "pytest_args" not in sent
            if surface == "scheduler":
                page.evaluate("values => _sRenderArgs(values)", selected)
                assert not checkbox.is_checked()
            checkbox.check()
            assert "--env SIT" in preview.inner_text()
        finally:
            browser.close()


def test_environment_is_passed_only_as_an_admin_configured_pytest_option(admin, user, coordinator):
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [ENV]})

    start(user)

    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert sent["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "qa3"}]


def test_a_bad_pick_is_a_400_and_nothing_is_sent(admin, user, coordinator):
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [MARKS]})

    resp = start(user, pytest_args={"-m": "nightly"})

    assert resp.status_code == 400 and "not one of the values" in resp.get_json()["error"]
    assert not any(path == "/api/runs" for _, path, _ in coordinator.calls)


def test_an_older_coordinator_is_refused_instead_of_dropping_the_arguments(admin, user, coordinator):
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [ENV]})
    coordinator.features = ["code-delivery"]

    resp = start(user)

    assert resp.status_code == 502 and "too old for pytest arguments" in resp.get_json()["error"]
    assert not any(path == "/api/runs" for _, path, _ in coordinator.calls)


def test_without_arguments_nothing_extra_is_sent_or_checked(user, coordinator):
    coordinator.features = []

    assert start(user).status_code == 200
    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert "pytest_args" not in sent and not any(path == "/api/config" for _, path, _ in coordinator.calls)


# ── the same rules in all three places ────────────────────────────────────────

def _constants(path: Path) -> dict:
    tree = ast.parse(path.read_text())
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("MAX_ARGS", "MAX_VALUE", "STYLES", "FLAG", "RESERVED"):
                out[name] = ast.unparse(node.value)
    return out


def test_amplify_the_coordinator_and_the_runner_apply_the_same_rules():
    amplify_rules = _constants(ROOT / "src" / "amplify_server" / "grid_args.py")

    assert set(amplify_rules) == {"MAX_ARGS", "MAX_VALUE", "STYLES", "FLAG", "RESERVED"}
    assert _constants(ROOT / "src" / "coordinator" / "pytest_args.py") == amplify_rules
    assert _constants(ROOT / "src" / "runner" / "pytest_args.py") == amplify_rules


def test_environment_is_not_offered_as_coordinator_configuration(admin, user, monkeypatch):
    monkeypatch.setattr(grid, "coordinator_request",
                        lambda m, p, *a, **k: ({"environments": ["dev", "qa"], "default_environment": "qa", "features": []}, 200))
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [ENV]})

    cfg = user.get("/api/grid/config").get_json()

    assert "environments" not in cfg and "default_environment" not in cfg


def test_the_coordinator_receives_environment_only_as_a_pytest_argument(admin, user, coordinator):
    admin.post("/api/admin/grid/pytest-args", json={"arguments": [ENV]})

    assert start(user, environment="dev", pytest_args={"--env": "int"}).status_code == 200
    sent = next(body for method, path, body in coordinator.calls if path == "/api/runs")
    assert "environment" not in sent
    assert sent["pytest_args"] == [{"flag": "--env", "style": "separate", "value": "int"}]
