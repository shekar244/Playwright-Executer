"""Scheduler tab registration and compact UI contract."""
import os
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("viewport", [
    {"width": 1280, "height": 800}, {"width": 375, "height": 500}, {"width": 320, "height": 360},
])
def test_failed_email_preview_is_centered_with_a_visible_copy_button(viewport):
    playwright = pytest.importorskip("playwright.sync_api")
    html = (ROOT / "src/amplify_server/templates/partials/scheduler.html").read_text()
    script = (ROOT / "src/amplify_server/static/js/scheduler.js").read_text()
    with playwright.sync_playwright() as driver:
        executable = os.environ.get("PLAYWRIGHT_TEST_BROWSER_PATH", driver.chromium.executable_path)
        if not Path(executable).is_file():
            pytest.skip("Chromium is not installed")
        browser = driver.chromium.launch(headless=True, executable_path=executable)
        try:
            page = browser.new_page(viewport=viewport)
            page.set_content(html)
            page.add_script_tag(content=script)
            page.evaluate("""() => {
              window.fetch = async () => ({ok:true, json:async () => ({
                subject:'Subject', body:'Body', html:'<h1>Preview</h1>', warning:''
              })});
              window.ClipboardItem = class { constructor(items) { this.items = items; } };
              Object.defineProperty(navigator, 'clipboard', {value: {write: async items => {
                window.copied = Object.keys(items[0].items);
              }}});
              _sExecutions = [{id:'run', job_name:'Smoke', is_owner:true,
                               status:'completed', notification_status:'failed'}];
              _sRenderExecutions(); _sBind();
              document.getElementById('page-scheduler').classList.add('active');
            }""")
            page.get_by_role("button", name="Copy email").click()
            dialog = page.locator("#schedEmailCopyDialog")
            copy = page.get_by_role("button", name="Copy content")
            copy.wait_for(state="visible")
            page.wait_for_function("!document.getElementById('schedEmailCopyButton').disabled")
            box = dialog.bounding_box()
            button = copy.bounding_box()
            assert box and button
            assert abs(box["x"] + box["width"] / 2 - viewport["width"] / 2) <= 1
            assert abs(box["y"] + box["height"] / 2 - viewport["height"] / 2) <= 1
            assert button["y"] >= 0 and button["y"] + button["height"] <= viewport["height"]
            copy.click()
            assert page.evaluate("window.copied") == ["text/html", "text/plain"]
        finally:
            browser.close()
