"""POST /api/dashboard/report-link: a malformed body or a wrong field type is a JSON 400 (never an HTML 500),
and a corrupt run-history file cannot make the local branch fail."""
import importlib
import time
from pathlib import Path

import pytest
from flask import Flask

from amplify_server.routes.history import save_history


def test_the_dashboard_starts_with_a_compact_expandable_pod_view():
    body = (Path(__file__).resolve().parents[3] / "src/amplify_server/templates/partials/dashboard.html").read_text()
    assert 'id="dashPodToggle" data-dash-pods-toggle' in body
    assert 'aria-expanded="false" aria-controls="dashPodView"' in body
    assert 'id="dashPodView" hidden' in body
    assert 'aria-expanded="false" aria-controls="dashRunView"' in body
    assert 'id="dashRunView" hidden' in body
    assert 'id="dashRunPicker"' in body and 'aria-label="Select a run"' in body
    assert 'id="dashTestReportSearch"' in body
    assert 'id="dashTestReportBody"' in body
    assert 'aria-expanded="false" aria-controls="dashTestReportView"' in body
    assert 'id="dashTestReportView" hidden' in body
    assert 'id="dfTestStatus"' in body
    assert 'id="dfTestSearch"' in body
    assert 'value="passed"' in body and 'value="failed"' in body and 'value="skipped"' in body
    assert "Clear local history" not in body


def test_dashboard_filters_put_test_case_last_and_share_control_alignment():
    body = (Path(__file__).resolve().parents[3] / "src/amplify_server/templates/partials/dashboard.html").read_text()

    assert body.index('id="dfTime"') < body.index('id="dfTestSearch"')
    assert "align-items:flex-start" in body
    assert "height:36px; min-width:130px" in body
    assert ".dc-actions .btn-sm { box-sizing:border-box; height:36px; }" in body
    assert ".dc-field input[type=date], .dc-field input[type=search]" in body


def test_dashboard_sections_toggle_from_the_full_bar_and_offer_playwright_viewers():
    root = Path(__file__).resolve().parents[3] / "src/amplify_server"
    body = (root / "templates/partials/dashboard.html").read_text()
    script = (root / "static/js/dashboard.js").read_text()

    for name, view in (
        ("pods", "dashPodView"),
        ("runs", "dashRunView"),
        ("test-reports", "dashTestReportView"),
    ):
        assert f'data-dash-section-toggle="{name}"' in body
        assert f'aria-controls="{view}"' in body
    assert 'id="dashArtifactModal"' in body
    assert 'id="dashTraceFrame"' in body and 'id="dashVideoPlayer"' in body
    assert 'id="dashArtifactWebViewer" href="https://trace.playwright.dev/"' in body
    assert 'rel="noopener noreferrer" referrerpolicy="no-referrer"' in body
    assert 'id="dashArtifactWebHelp"' in body
    assert "<th>Artifacts</th>" in body
    assert "_dashToggleSection(header.dataset.dashSectionToggle)" in script
    assert "data-artifacts-run" in script and "new URL('/trace-viewer/', window.location.href)" in script
    assert "data-delete-traces" in script


def test_grid_switch_arguments_are_laid_out_horizontally():
    root = Path(__file__).resolve().parents[3] / "src/amplify_server"
    body = (root / "templates/partials/grid.html").read_text()
    script = (root / "static/js/grid.js").read_text()

    assert 'id="gridArgs" class="grid-args"' in body
    assert ".grid-args { display:grid; grid-template-columns:" in body
    assert "field.className = `field grid-arg-" in script
    assert "grid-arg-choice" in body and "grid-arg-switch" in body


@pytest.fixture
def app(data_dir):
    flask_app = Flask(__name__)
    for name in ("auth", "dashboard"):
        flask_app.register_blueprint(importlib.import_module(f"amplify_server.routes.{name}").bp)
    return flask_app


def post(client, data, content_type="application/json"):
    return client.post("/api/dashboard/report-link", data=data, headers={"Content-Type": content_type})


def test_a_body_that_is_not_a_json_object_is_a_400(admin):
    for data, content_type in [("[1]", "application/json"), ('"grid"', "application/json"), ("7", "application/json"),
                               ("null", "application/json"), ("{broken", "application/json"),
                               ('{"source": "grid"}', "text/plain"), (b"\xff\xfe", "application/json")]:
        r = post(admin, data, content_type)
        assert r.status_code == 400 and r.is_json and "JSON object" in r.get_json()["error"], data


def test_wrong_field_types_are_a_400(admin):
    for body in ({"source": 5, "run_id": "x"}, {"source": ["grid"], "run_id": "x"}, {"source": "grid", "run_id": 5},
                 {"source": "grid", "run_id": ["run-1"]}, {"source": "grid", "run_id": {"a": 1}},
                 {"source": "local", "run_id": "local-1", "uid": 5}, {"source": "local", "run_id": "local-1", "uid": ["u"]},
                 {"run_id": True}, {"source": True}):
        r = admin.post("/api/dashboard/report-link", json=body)
        assert r.status_code == 400 and r.is_json and "must be text" in r.get_json()["error"], body


def test_an_unknown_source_is_a_400_and_an_unknown_run_is_a_404(admin):
    assert admin.post("/api/dashboard/report-link", json={"source": "cloud", "run_id": "x"}).status_code == 400
    assert admin.post("/api/dashboard/report-link", json={"source": "local", "run_id": "local-1"}).status_code == 404
    assert admin.post("/api/dashboard/report-link", json={"source": "grid", "run_id": "../x"}).status_code == 404
    assert admin.post("/api/dashboard/report-link", json={}).status_code == 404            # an empty object: no such local run
    assert post(admin, b"").status_code == 404


def test_a_corrupt_history_file_cannot_break_the_local_branch(admin):
    ts = int(time.time() * 1000)
    save_history(["junk", 5, None, {"ts": ts, "repo": ["x"], "report_path": {"a": 1}, "tests": 5},
                  {"ts": ts + 1, "repo": 7, "report_path": 9, "tests": ["x", None, {"uid": "u1", "name": {}, "report_path": []}]}],
                 user_id=1)
    for run, uid in ((f"local-{ts}", ""), (f"local-{ts + 1}", ""), (f"local-{ts + 1}", "u1"), (f"local-{ts + 1}", "nope"),
                     ("local-0", "")):
        r = admin.post("/api/dashboard/report-link", json={"source": "local", "run_id": run, "uid": uid})
        assert r.status_code in (404,) and r.is_json, (run, uid, r.status_code)
