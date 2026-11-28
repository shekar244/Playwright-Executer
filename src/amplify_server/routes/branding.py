"""Server-wide product branding configuration and logo delivery."""
from __future__ import annotations

from flask import Blueprint, current_app, g, jsonify, request, send_file

from amplify_server import branding
from amplify_server.auth_utils import require_admin
from amplify_server.models.user import ActivityLog
from amplify_server.request_body import json_object

bp = Blueprint("branding", __name__)


@bp.route("/branding/logo")
def branding_logo():
    path, mime = branding.logo_details()
    if path is None:
        return "", 404
    response = send_file(path, mimetype=mime, conditional=True, max_age=0)
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.route("/api/branding")
def branding_summary():
    return jsonify(branding.load_branding())


@bp.route("/api/admin/branding", methods=["GET", "POST"])
@require_admin
def admin_branding():
    if request.method == "GET":
        return jsonify(branding.load_branding())
    body, bad = json_object()
    if bad:
        return bad
    try:
        result = branding.save_project_name(body.get("project_name"))
    except branding.BrandingError as exc:
        return jsonify({"error": str(exc)}), exc.status
    except OSError:
        current_app.logger.exception("Could not save product branding")
        return jsonify({"error": "Branding settings could not be saved"}), 500
    ActivityLog.record(
        g.user.id, "admin_update_branding",
        f"Updated project name to {result['project_name']}", request.remote_addr,
    )
    return jsonify({"ok": True, "branding": result})


@bp.route("/api/admin/branding/logo", methods=["POST", "DELETE"])
@require_admin
def admin_brand_logo():
    try:
        if request.method == "DELETE":
            result = branding.remove_logo()
            action = "Removed project logo"
        else:
            storage = request.files.get("logo")
            if storage is None:
                return jsonify({"error": "Choose a logo image"}), 400
            length = request.content_length
            if isinstance(length, int) and length > branding.LOGO_MAX_BYTES + 64 * 1024:
                return jsonify({"error": "Logo upload must be at most 2 MiB"}), 413
            data = storage.stream.read(branding.LOGO_MAX_BYTES + 1)
            result = branding.save_logo(data)
            action = "Updated project logo"
    except branding.BrandingError as exc:
        return jsonify({"error": str(exc)}), exc.status
    except OSError:
        current_app.logger.exception("Could not update the project logo")
        return jsonify({"error": "The project logo could not be updated"}), 500
    ActivityLog.record(g.user.id, "admin_update_branding", action, request.remote_addr)
    return jsonify({"ok": True, "branding": result})
