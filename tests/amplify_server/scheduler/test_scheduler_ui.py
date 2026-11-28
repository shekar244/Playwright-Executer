"""Scheduler tab registration and compact UI contract."""
from pathlib import Path

from amplify_server import server_secrets

ROOT = Path(__file__).resolve().parents[3]


def test_the_scheduler_is_registered_as_a_main_tab():
    entry = next(item for item in server_secrets.UI_TAB_CATALOG if item["key"] == "scheduler")
    assert entry["group"] == "main" and entry["default"] is True


def test_base_html_loads_the_scheduler_tab_and_script():
    base = (ROOT / "src/amplify_server/templates/base.html").read_text()
    assert 'id="navbtn-scheduler"' in base
    assert base.index('id="navbtn-scheduler"') > base.index('id="navbtn-tools"')
    assert "{% include 'partials/scheduler.html' %}" in base
    assert "/static/js/scheduler.js" in base
    assert "'scheduler'" in base and "loadScheduler()" in base


def test_scheduler_ui_contains_weekdays_multiple_times_tests_and_external_inputs():
    body = (ROOT / "src/amplify_server/templates/partials/scheduler.html").read_text()
    for marker in (
        'id="schedDays"', 'id="schedTimes"', 'id="schedTestTree"', 'id="schedArgs"',
        'id="schedHookEnabled"', 'id="schedHookInputs"', 'id="schedExecutionBody"',
        'id="schedEmailEnabled"', 'id="schedEmailRecipients"', 'id="schedEmailOn"',
        'id="schedEmailReportName"', 'id="schedArgsHint"',
        'id="schedEditorOwner"', 'id="schedSharedCard" hidden', 'id="schedSharedOwner"',
        '<th>Execution ID</th>', '<th>Grid run / report</th>',
    ):
        assert marker in body
    script = (ROOT / "src/amplify_server/static/js/scheduler.js").read_text()
    assert "const selections = _sArgSelection();" in script
    assert "_sRenderArgs({ ...(currentJob?.config?.pytest_args || {}), ...selections });" in script
    assert "input.style.width = `${Math.min(56, longest + 4)}ch`;" in script
    assert "reportButton.dataset.schedReport = item.run_id;" in script
    assert "dashViewReport(reportButton.dataset.schedReport, '', 'grid');" in script
    assert "run.dataset.schedRunNow = job.id;" in script
    assert "_sRunJob(run.dataset.schedRunNow, run);" in script
    assert ".sched-item-actions .btn-sm" in body
    assert ".sched-editor-card[hidden] { display:none; }" in body
    assert ".sched-args { display:flex; flex-wrap:wrap;" in body
    assert ".sched-arg-choice select { box-sizing:border-box; max-width:100%; }" in body


def test_admin_server_config_contains_scheduler_smtp_controls():
    body = (ROOT / "src/amplify_server/templates/admin.html").read_text()
    for marker in (
        'id="smtp_host"', 'id="smtp_port"', 'id="smtp_username"', 'id="smtp_password"',
        'id="smtp_from_email"', 'id="smtp_security"', 'id="smtp_public_url"',
    ):
        assert marker in body
