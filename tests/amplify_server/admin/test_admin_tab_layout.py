"""The Admin Portal displays each configuration area in a separate tab."""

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
