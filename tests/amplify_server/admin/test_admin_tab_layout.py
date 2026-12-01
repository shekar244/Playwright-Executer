"""The Admin Portal displays each configuration area in a separate tab."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest


@pytest.fixture
def app(data_dir):
    from amplify_server.server import app as real_app
    return real_app


def test_admin_portal_renders_a_tab_for_every_section(admin):
    page = admin.get("/admin").get_data(as_text=True)

    for tab in ("overview", "users", "server", "grid", "tabs", "insights", "activity"):
        assert f'data-admin-tab="{tab}"' in page
        assert f'id="admin-pane-{tab}"' in page

    assert 'function switchAdminTab(tab)' in page
    assert "admin-tab-pane active" in page


def test_admin_portal_separates_reserved_runner_defaults_and_project_specific_pytest_arguments(admin):
    page = admin.get("/admin").get_data(as_text=True)

    reserved_pos = page.index('id="gridReservedArgsSection"')
    custom_pos = page.index('id="gridCustomArgsSection"')
    assert reserved_pos < custom_pos
    assert 'id="gridReservedArgsTable"' in page
    assert 'id="gridArgsTable"' in page
    assert "Reserved — runner-managed defaults" in page
    assert "Project-specific &amp; custom pytest arguments" in page


def test_admins_can_configure_and_edit_a_checkbox_that_passes_an_option_with_a_value(admin):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        executable = os.environ.get("PLAYWRIGHT_TEST_BROWSER_PATH", driver.chromium.executable_path)
        if not Path(executable).is_file():
            pytest.skip("Chromium is not installed")
        browser = driver.chromium.launch(headless=True, executable_path=executable)
        try:
            page = browser.new_page()
            def respond(route):
                parts = urlsplit(route.request.url)
                path = parts.path + ("?" + parts.query if parts.query else "")
                response = (admin.post(path, json=route.request.post_data_json) if route.request.method == "POST"
                            else admin.get(path))
                route.fulfill(status=response.status_code, content_type=response.content_type,
                              body=response.get_data())
            page.route("**/*", respond)
            page.goto("http://admin.test/admin")
            page.locator('[data-admin-tab="grid"]').click()
            page.get_by_text("0 arguments", exact=True).wait_for()
            page.get_by_role("button", name="+ Add argument", exact=True).click()
            row = page.locator("#gridArgsBody tr").first
            row.locator("td").nth(0).locator("input").fill("SIT environment")
            row.locator("td").nth(1).locator("input").fill("--env")
            row.locator("td").nth(4).locator("input").fill("SIT, UAT")
            row.locator("td").nth(4).locator("input").press("Tab")
            row.locator("td").nth(5).locator("select").select_option("SIT")
            row.locator("td").nth(2).locator("select").select_option("toggle")
            # On/off with value: the option carries its value; Format and Value are greyed out and not used.
            assert row.locator("td").nth(1).locator("input").input_value() == "--env SIT"
            assert row.locator("td").nth(3).locator("select").is_disabled()
            assert row.locator("td").nth(4).locator("input").is_disabled()
            assert row.locator("td").nth(5).locator("input").is_checked()
            row.locator("td").nth(2).locator("select").select_option("choice")
            assert row.locator("td").nth(1).locator("input").input_value() == "--env"
            assert row.locator("td").nth(4).locator("input").input_value() == "SIT, UAT"
            assert row.locator("td").nth(5).locator("select").input_value() == "SIT"
            row.locator("td").nth(5).locator("select").select_option("UAT")
            row.locator("td").nth(2).locator("select").select_option("toggle")
            assert row.locator("td").nth(1).locator("input").input_value() == "--env UAT"
            row.locator("td").nth(1).locator("input").fill("--env SIT")
            page.get_by_role("button", name="Save pytest arguments", exact=True).click()
            page.wait_for_function("document.getElementById('gridArgsStatus').style.color === 'var(--green)'")
            expected = {"flag": "--env", "label": "SIT environment", "kind": "toggle", "style": "separate",
                        "value": "SIT", "default": True}
            assert admin.get("/api/admin/grid/pytest-args").get_json()["arguments"] == [expected]
            row = page.locator("#gridArgsBody tr").first
            row.locator("td").nth(1).locator("input").fill("--env=UAT")
            assert row.locator("td").nth(3).locator("select").input_value() == "joined"
            row.locator("td").nth(5).locator("input").uncheck()
            page.get_by_role("button", name="Save pytest arguments", exact=True).click()
            page.wait_for_function("document.getElementById('gridArgsStatus').style.color === 'var(--green)'")
            assert admin.get("/api/admin/grid/pytest-args").get_json()["arguments"] == [
                dict(expected, value="UAT", style="joined", default=False)]
            # "--tracing on" typed under Pick from values, then switched to On/off with value, saves as option + value.
            page.get_by_role("button", name="+ Add argument", exact=True).click()
            row = page.locator("#gridArgsBody tr").nth(1)
            row.locator("td").nth(1).locator("input").fill("--tracing on")
            row.locator("td").nth(2).locator("select").select_option("toggle")
            assert row.locator("td").nth(1).locator("input").input_value() == "--tracing on"
            page.get_by_role("button", name="Save pytest arguments", exact=True).click()
            page.wait_for_function("document.getElementById('gridArgsStatus').style.color === 'var(--green)'")
            assert admin.get("/api/admin/grid/pytest-args").get_json()["arguments"][1] == {
                "flag": "--tracing", "label": "--tracing", "kind": "toggle", "style": "separate", "value": "on",
                "default": False}
        finally:
            browser.close()
