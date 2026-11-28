"""Server-wide project name and safe logo branding."""
from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import zlib

import pytest
from flask import Flask, render_template

from amplify_server import branding, server_secrets

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4"
    "DwABBAEAX+XDSwAAAABJRU5ErkJggg=="
)


@pytest.fixture
def app(data_dir):
    from amplify_server.server import app as real_app
    real_app.config["TESTING"] = True
    return real_app


def upload(client, content=PNG, filename="logo.png", content_type="image/png"):
    return client.post(
        "/api/admin/branding/logo",
        data={"logo": (BytesIO(content), filename, content_type)},
    )


def test_a_new_install_uses_the_default_brand_name_and_logo(app):
    result = app.test_client().get("/api/branding")
    assert result.status_code == 200
    assert result.get_json() == {
        "project_name": "Amplify QEA Grid",
        "has_logo": False,
        "logo_url": "",
        "logo_mime": "",
    }


def test_an_admin_can_save_a_server_wide_project_name(admin, data_dir):
    result = admin.post("/api/admin/branding", json={"project_name": "  Retail QA Portal  "})
    assert result.status_code == 200
    assert result.get_json()["branding"]["project_name"] == "Retail QA Portal"
    assert server_secrets._load_server_file()["branding"]["project_name"] == "Retail QA Portal"


def test_only_an_admin_can_change_product_branding(admin, user, app):
    assert user.get("/api/admin/branding").status_code == 403
    assert user.post("/api/admin/branding", json={"project_name": "Other"}).status_code == 403
    assert user.delete("/api/admin/branding/logo").status_code == 403
    assert app.test_client().get("/api/admin/branding").status_code == 401
    assert app.test_client().post(
        "/api/admin/branding", json={"project_name": "Other"}
    ).status_code == 401


@pytest.mark.parametrize("name", ["", "x" * 81, "bad\nname", "bad\u202ename", 42, ["name"]])
def test_an_invalid_project_name_is_rejected_without_changing_the_brand(admin, name):
    assert admin.post("/api/admin/branding", json={"project_name": name}).status_code == 400
    assert branding.load_branding()["project_name"] == branding.DEFAULT_PROJECT_NAME


def test_a_non_object_branding_request_is_a_json_400(admin):
    result = admin.post(
        "/api/admin/branding",
        data='["Retail QA"]',
        content_type="application/json",
    )
    assert result.status_code == 400
    assert result.get_json()["error"].startswith("The request body")


def test_an_admin_can_upload_serve_and_remove_a_valid_logo(admin):
    uploaded = upload(admin)
    assert uploaded.status_code == 200
    value = uploaded.get_json()["branding"]
    assert value["has_logo"] is True
    assert value["logo_url"] == "/branding/logo"

    served = admin.get(value["logo_url"])
    assert served.status_code == 200
    assert served.data == PNG
    assert served.content_type == "image/png"
    assert served.headers["X-Content-Type-Options"] == "nosniff"
    assert served.headers["Cache-Control"] == "no-cache"

    removed = admin.delete("/api/admin/branding/logo")
    assert removed.status_code == 200
    assert removed.get_json()["branding"]["has_logo"] is False
    assert admin.get("/branding/logo").status_code == 404


def test_replacing_a_logo_removes_only_the_previous_stored_file(admin):
    first = upload(admin)
    old_name = server_secrets._load_server_file()["branding"]["logo_file"]
    old_path = branding.branding_dir() / old_name
    assert old_path.exists()

    second = upload(admin)
    new_name = server_secrets._load_server_file()["branding"]["logo_file"]
    assert second.status_code == 200
    assert new_name != old_name
    assert not old_path.exists()
    assert (branding.branding_dir() / new_name).read_bytes() == PNG


@pytest.mark.parametrize("content, filename, mime", [
    (b"<svg><script>alert(1)</script></svg>", "logo.svg", "image/svg+xml"),
    (b"not an image", "logo.png", "image/png"),
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 40, "logo.png", "image/png"),
    (b"x" * (branding.LOGO_MAX_BYTES + 1), "logo.png", "image/png"),
])
def test_disguised_malformed_and_oversized_uploads_are_refused(admin, content, filename, mime):
    result = upload(admin, content, filename, mime)
    assert result.status_code in (400, 413)
    assert branding.load_branding()["has_logo"] is False
    assert not list(branding.branding_dir().glob("logo-*"))


def test_a_valid_png_with_unsafe_dimensions_is_refused(admin):
    unsafe = bytearray(PNG)
    unsafe[16:24] = (8192).to_bytes(4, "big") + (8192).to_bytes(4, "big")
    unsafe[29:33] = (zlib.crc32(unsafe[12:29]) & 0xFFFFFFFF).to_bytes(4, "big")
    result = upload(admin, bytes(unsafe))
    assert result.status_code == 400
    assert "dimensions" in result.get_json()["error"].lower()


def test_a_symlinked_logo_configured_on_disk_is_never_served(admin, data_dir):
    filename = f"logo-{'a' * 32}.png"
    outside = data_dir / "outside.png"
    outside.write_bytes(PNG)
    root = branding.branding_dir()
    (root / filename).symlink_to(outside)
    server_secrets.save_server_config({"branding": {"logo_file": filename}})

    assert admin.get("/branding/logo").status_code == 404
    assert branding.load_branding()["has_logo"] is False


def test_saving_branding_does_not_erase_other_server_configuration(admin):
    server_secrets.save_server_config({"grid": {"coordinator_url": "http://coordinator.test"}})
    assert admin.post(
        "/api/admin/branding", json={"project_name": "Quality Cloud"}
    ).status_code == 200
    assert server_secrets._load_server_file()["grid"] == {
        "coordinator_url": "http://coordinator.test"
    }


def test_every_branding_template_escapes_the_project_name_and_uses_the_uploaded_logo(
    admin, data_dir
):
    project_name = '<Retail & "QA">'
    assert admin.post(
        "/api/admin/branding", json={"project_name": project_name}
    ).status_code == 200
    assert upload(admin).status_code == 200

    template_root = Path(__file__).resolve().parents[3] / "src/amplify_server/templates"
    app = Flask(__name__, template_folder=str(template_root))
    app.context_processor(lambda: {"branding": branding.load_branding()})
    user = SimpleNamespace(username="boss", is_admin=True, must_change_password=False)
    with app.test_request_context("/"):
        pages = (
            render_template("base.html", user=user),
            render_template("admin.html", user=user),
            render_template("login.html"),
            render_template("register.html"),
            render_template("change_password.html", user=user, forced=False),
        )

    escaped = "&lt;Retail &amp; &#34;QA&#34;&gt;"
    for page in pages:
        assert escaped in page
        assert project_name not in page
        assert 'src="/branding/logo"' in page


def test_the_real_app_uses_branding_on_public_admin_and_signed_in_pages(admin, app):
    assert admin.post(
        "/api/admin/branding", json={"project_name": "Platform QA"}
    ).status_code == 200
    assert upload(admin).status_code == 200

    anonymous = app.test_client()
    for path in ("/login", "/register"):
        page = anonymous.get(path).get_data(as_text=True)
        assert page.count("Platform QA") >= 2
        assert 'src="/branding/logo"' in page
    for path in ("/", "/admin"):
        page = admin.get(path).get_data(as_text=True)
        assert "Platform QA" in page
        assert 'src="/branding/logo"' in page


def test_the_environment_project_name_is_used_until_an_admin_saves_one(monkeypatch, data_dir):
    monkeypatch.setenv("AMPLIFY_PROJECT_NAME", "Environment QA")
    assert branding.load_branding()["project_name"] == "Environment QA"
    branding.save_project_name("Saved QA")
    monkeypatch.setenv("AMPLIFY_PROJECT_NAME", "Ignored Environment QA")
    assert branding.load_branding()["project_name"] == "Saved QA"


def test_scheduler_defaults_and_jira_hub_setup_text_follow_the_project_name(
    monkeypatch, data_dir
):
    from jira_insights import settings as insights_settings

    monkeypatch.delenv("SMTP_FROM_NAME", raising=False)
    branding.save_project_name("Commerce Quality")
    assert server_secrets.load_smtp_config()["from_name"] == "Commerce Quality Scheduler"
    assert "Commerce Quality" in insights_settings.setup_by_admin_message()
