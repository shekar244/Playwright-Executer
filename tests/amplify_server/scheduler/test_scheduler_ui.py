"""Scheduler tab registration and compact UI contract."""
import os
from pathlib import Path

import pytest

from amplify_server import scheduler_email, server_secrets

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


@pytest.mark.parametrize("clipboard", ["modern", "legacy"])
def test_pasting_copied_email_keeps_one_readable_table_and_colored_status_cells(monkeypatch, clipboard):
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(scheduler_email, "load_smtp_config", lambda: {"public_url": ""})
    monkeypatch.setattr(scheduler_email, "load_branding", lambda: {"project_name": "QA", "has_logo": False})
    monkeypatch.setattr(scheduler_email, "logo_details", lambda: (None, None))
    name = "tests/web/locale/test_analytics.py::TestLocaleAnalytics::test_" + "long_analytics_name_" * 8
    run = {
        "status": "completed", "environment": "prod", "passed": 1, "failed": 1, "skipped": 1,
        "chunk_details": [{"browser": "chromium", "results": [{"test_results": [
            {"nodeid": name + outcome, "outcome": outcome, "duration": 1.234}
            for outcome in ("passed", "failed", "skipped")
        ]}]}],
    }
    message = scheduler_email.completion_message({"name": "Smoke"}, {"outcome": "failed"}, run, [], copy_only=True)
    content = {"subject": str(message["Subject"]),
               "body": message.get_body(preferencelist=("plain",)).get_content(),
               "html": scheduler_email.clipboard_html(message), "warning": ""}
    html = (ROOT / "src/amplify_server/templates/partials/scheduler.html").read_text()
    script = (ROOT / "src/amplify_server/static/js/scheduler.js").read_text()
    with playwright.sync_playwright() as driver:
        executable = os.environ.get("PLAYWRIGHT_TEST_BROWSER_PATH", driver.chromium.executable_path)
        if not Path(executable).is_file():
            pytest.skip("Chromium is not installed")
        browser = driver.chromium.launch(headless=True, executable_path=executable)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 1000})
            page.set_content(html)
            page.add_script_tag(content=script)
            page.evaluate("""({content, clipboard}) => {
              window.fetch = async () => ({ok:true, json:async () => content});
              window.ClipboardItem = class { constructor(items) { this.items = items; } };
              Object.defineProperty(navigator, 'clipboard', {value: clipboard === 'modern' ? {
                write: async items => { window.copied = {
                  html: await items[0].items['text/html'].text(),
                  plain: await items[0].items['text/plain'].text(),
                }; }
              } : undefined});
              const nativeExec = document.execCommand.bind(document);
              document.execCommand = command => {
                if (command !== 'copy') return nativeExec(command);
                const data = new DataTransfer();
                document.dispatchEvent(new ClipboardEvent('copy', {clipboardData:data}));
                window.copied = {html:data.getData('text/html'), plain:data.getData('text/plain')};
                return true;
              };
              _sExecutions = [{id:'run', job_name:'Smoke', is_owner:true,
                               status:'completed', notification_status:'failed'}];
              _sRenderExecutions(); _sBind();
              document.getElementById('page-scheduler').classList.add('active');
              window.pasteEmail = () => {
                document.getElementById('schedEmailCopyDialog').close();
                const editor = document.createElement('div');
                editor.id = 'emailEditor'; editor.contentEditable = 'true';
                editor.style.width = '640px';
                document.body.append(editor); editor.focus();
                nativeExec('insertHTML', false, window.copied.html);
                editor.querySelectorAll('style').forEach(style => style.remove());
              };
            }""", {"content": content, "clipboard": clipboard})
            page.get_by_role("button", name="Copy email").click()
            page.wait_for_function("!document.getElementById('schedEmailCopyButton').disabled")
            page.get_by_role("button", name="Copy content").click()
            page.wait_for_function("window.copied && document.getElementById('schedEmailCopyStatus').textContent === 'Formatted email copied.'")
            copied = page.evaluate("window.copied")
            assert copied["html"] == content["html"]
            assert "<table" not in copied["plain"] and "Test cases (" not in copied["plain"]
            assert "Test case results (3):" in copied["plain"]
            page.evaluate("window.pasteEmail()")
            editor = page.locator("#emailEditor")
            table = editor.get_by_role("table", name="Test case results")
            assert table.count() == 1 and "Test cases (" not in editor.inner_text()
            assert "<table" not in editor.inner_text()
            headers = table.locator('th[scope="col"]')
            assert headers.all_text_contents() == ["Test case", "Environment", "Browser", "Status", "Duration"]
            for cell in headers.all():
                assert cell.evaluate("""cell => {
                  const range = document.createRange(); range.selectNodeContents(cell);
                  return range.getClientRects().length;
                }""") == 1
            rows = table.locator("tbody tr")
            assert rows.count() == 3
            expected_colors = [
                ("rgb(236, 253, 245)", "rgb(4, 120, 87)"),
                ("rgb(254, 242, 242)", "rgb(185, 28, 28)"),
                ("rgb(254, 249, 195)", "rgb(161, 98, 7)"),
            ]
            for index, (background, color) in enumerate(expected_colors):
                cells = rows.nth(index).locator("td")
                assert cells.all_text_contents() == [name + ("passed", "failed", "skipped")[index],
                                                    "prod", "chromium", ("Passed", "Failed", "Skipped")[index], "1.234s"]
                for cell in cells.all()[1:]:
                    assert cell.evaluate("""cell => {
                      const range = document.createRange(); range.selectNodeContents(cell);
                      return range.getClientRects().length;
                    }""") == 1
                assert cells.nth(3).evaluate("cell => getComputedStyle(cell).backgroundColor") == background
                assert cells.nth(3).evaluate("cell => getComputedStyle(cell).color") == color
                assert cells.nth(0).bounding_box()["width"] >= table.bounding_box()["width"] * .4
        finally:
            browser.close()
