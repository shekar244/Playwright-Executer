"""Authenticated Grid schedules plus token-protected external pipeline triggers."""
from __future__ import annotations

from flask import Blueprint, g, jsonify, request

from amplify_server.auth_utils import require_auth
from amplify_server.models.user import ActivityLog
from amplify_server.request_body import json_object
from amplify_server import scheduler

bp = Blueprint("scheduler", __name__)


@bp.route("/api/scheduler/email-status")
@require_auth
def scheduler_email_status():
    from amplify_server.server_secrets import smtp_config_summary
    config = smtp_config_summary()
    return jsonify({"configured": config["configured"], "public_url": bool(config["public_url"])})


@bp.route("/api/scheduler/jobs")
@require_auth
def scheduler_jobs():
    return jsonify({"jobs": scheduler.list_jobs(g.user.id)})


@bp.route("/api/scheduler/jobs", methods=["POST"])
@require_auth
def scheduler_create():
    body, bad = json_object()
    if bad:
        return bad
    try:
        job, hook_token = scheduler.create_job(g.user, body)
    except scheduler.SchedulerValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    ActivityLog.record(g.user.id, "scheduler_create", f"Created schedule {job['name']}", request.remote_addr)
    return jsonify({"ok": True, "job": job, "hook_path": "/api/scheduler/hooks/trigger",
                    "hook_token": hook_token}), 201


@bp.route("/api/scheduler/jobs/<job_id>", methods=["PUT"])
@require_auth
def scheduler_update(job_id):
    body, bad = json_object()
    if bad:
        return bad
    try:
        job, hook_token = scheduler.update_job(job_id, g.user, body)
    except KeyError:
        return jsonify({"error": "Schedule not found"}), 404
    except scheduler.SchedulerValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    ActivityLog.record(g.user.id, "scheduler_update", f"Updated schedule {job['name']}", request.remote_addr)
    return jsonify({"ok": True, "job": job, "hook_path": "/api/scheduler/hooks/trigger",
                    "hook_token": hook_token})


@bp.route("/api/scheduler/jobs/<job_id>", methods=["DELETE"])
@require_auth
def scheduler_delete(job_id):
    if not scheduler.delete_job(job_id, g.user.id):
        return jsonify({"error": "Schedule not found"}), 404
    ActivityLog.record(g.user.id, "scheduler_delete", f"Deleted schedule {job_id}", request.remote_addr)
    return jsonify({"ok": True, "id": job_id})


@bp.route("/api/scheduler/jobs/<job_id>/run", methods=["POST"])
@require_auth
def scheduler_run_now(job_id):
    try:
        execution_id = scheduler.engine.manual(job_id, g.user.id)
    except KeyError:
        return jsonify({"error": "Schedule not found"}), 404
    ActivityLog.record(g.user.id, "scheduler_run_now", f"Manually ran schedule {job_id}", request.remote_addr)
    return jsonify({"ok": True, "execution_id": execution_id}), 202


@bp.route("/api/scheduler/jobs/<job_id>/hook/rotate", methods=["POST"])
@require_auth
def scheduler_rotate_hook(job_id):
    try:
        hook_token = scheduler.rotate_hook(job_id, g.user.id)
    except KeyError:
        return jsonify({"error": "Schedule not found"}), 404
    except scheduler.SchedulerValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    ActivityLog.record(g.user.id, "scheduler_rotate_hook", f"Rotated external hook for {job_id}",
                       request.remote_addr)
    return jsonify({"ok": True, "hook_path": "/api/scheduler/hooks/trigger", "hook_token": hook_token})


@bp.route("/api/scheduler/executions")
@require_auth
def scheduler_executions():
    try:
        limit = int(request.args.get("limit", "50"))
    except ValueError:
        return jsonify({"error": "limit must be a number"}), 400
    return jsonify({"executions": scheduler.list_executions(g.user.id, limit)})


@bp.route("/api/scheduler/executions/<execution_id>/email-content", methods=["POST"])
@require_auth
def scheduler_failed_email_content(execution_id):
    try:
        content = scheduler.failed_email_content(execution_id, g.user.id)
    except KeyError:
        return jsonify({"error": "Failed email notification not found"}), 404
    except scheduler.SchedulerEmailError as exc:
        return jsonify({"error": str(exc)}), 502
    response = jsonify(content)
    response.headers["Cache-Control"] = "no-store"
    return response


def _hook_public_url() -> str:
    from amplify_server.server_secrets import load_smtp_config
    configured = str(load_smtp_config().get("public_url") or "").strip().rstrip("/")
    return configured or request.url_root.rstrip("/")


def _hook_execution_response(execution_id: str, state: dict, reused: bool | None = None):
    response = {
        "ok": True,
        "execution_id": execution_id,
        "status": state.get("status") or "queued",
        "report_status": "pending",
        "email_status": "pending",
    }
    if reused is not None:
        response["reused"] = reused
    for key in ("run_id", "run_status", "outcome", "error"):
        if state.get(key) is not None:
            response[key] = state[key]
    response["status_url"] = (
        f"{_hook_public_url()}/api/scheduler/hooks/executions/{execution_id}"
    )
    terminal = state.get("run_status") in ("completed", "cancelled")
    retry_after = 5
    links = {}
    if terminal and state.get("run_id"):
        try:
            links = scheduler.public_grid_report_links(
                state["run_id"], state["user_id"], _hook_public_url()
            )
            response.update(links)
            response["report_status"] = "ready"
            retry_after = None
        except scheduler.SchedulerReportError as exc:
            if exc.status in (404, 503):
                response["report_status"] = "pending"
                retry_after = 5
            else:
                response["report_status"] = "error"
                response["report_error"] = str(exc)
                retry_after = None
    elif state.get("status") == "failed" and not state.get("run_id"):
        response["report_status"] = "unavailable"
        retry_after = None
    if terminal or (state.get("status") == "failed" and not state.get("run_id")):
        try:
            response["email"] = scheduler.execution_email_content(
                execution_id, state["user_id"], public_url=_hook_public_url(), report_links=links,
                wait_for_results=True,
            )
            response["email_status"] = "ready"
        except scheduler.SchedulerEmailPending:
            retry_after = 5
        except KeyError:
            response["email_status"] = "unavailable"
            response["email_error"] = "The schedule or execution is no longer available."
        except scheduler.SchedulerEmailError as exc:
            scheduler.log.warning("Could not compose hook email for %s: %s", execution_id, exc)
            response["email_status"] = "error"
            response["email_error"] = str(exc)
    return response, retry_after


@bp.route("/api/scheduler/hooks/trigger", methods=["POST"])
def scheduler_external_hook():
    body, bad = json_object()
    if bad:
        return bad
    inputs = body.get("inputs", {})
    if inputs is None:
        inputs = {}
    try:
        token = request.headers.get("X-Scheduler-Token", "")
        execution_id, created = scheduler.engine.hook(
            token, inputs, request.headers.get("Idempotency-Key")
        )
    except KeyError:
        return jsonify({"error": "Invalid external trigger token"}), 404
    except scheduler.SchedulerValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    state = scheduler.hook_execution_status(execution_id)
    response, retry_after = _hook_execution_response(execution_id, state, reused=not created)
    payload = jsonify(response)
    payload.headers["Cache-Control"] = "no-store"
    if retry_after:
        payload.headers["Retry-After"] = str(retry_after)
    return payload, (202 if created else 200)


@bp.route("/api/scheduler/hooks/executions/<execution_id>")
def scheduler_external_hook_status(execution_id: str):
    token = request.headers.get("X-Scheduler-Token", "")
    if not isinstance(token, str) or len(token) < 20 or len(token) > 200:
        return jsonify({"error": "X-Scheduler-Token header is required for status polling"}), 401
    try:
        state = scheduler.authenticated_hook_execution(token, execution_id)
    except KeyError:
        return jsonify({"error": "Hook token does not match this execution"}), 404
    response, retry_after = _hook_execution_response(execution_id, state)
    payload = jsonify(response)
    payload.headers["Cache-Control"] = "no-store"
    if retry_after:
        payload.headers["Retry-After"] = str(retry_after)
    return payload
