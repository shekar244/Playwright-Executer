"""Persistent Grid schedules and concurrent calendar/webhook execution."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Mapping
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from amplify_server.models.db import get_db_connection
from amplify_server.models.user import User
from amplify_server.scheduler_email import (
    SchedulerEmailError, clipboard_html, completion_message, normalize_recipients, send_completion,
)

log = logging.getLogger(__name__)

ALLOWED_HOOK_INPUTS = ("tests", "browsers", "pytest_args", "chunk_size")
POLL_SECONDS = 5
RECOVERY_MINUTES = 2
MAX_WORKERS = 4
_UTC = timezone.utc


class SchedulerValidationError(ValueError):
    """A schedule or external trigger input is invalid."""


class SchedulerEmailPending(SchedulerEmailError):
    """A completed run is still uploading the per-test results needed for its email."""


class SchedulerReportError(RuntimeError):
    """A completed hook's Grid report is not ready or could not be shared."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def _json(value: object, fallback):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return fallback


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _definition(row) -> dict:
    data = _json(row["definition"], {})
    return data if isinstance(data, dict) else {}


def _new_hook() -> tuple[str, str, str]:
    token = secrets.token_urlsafe(32)
    return token, _hash_token(token), f"…{token[-6:]}"


def _utc_now() -> datetime:
    return datetime.now(_UTC)


def _zone(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise SchedulerValidationError("timezone must be a valid IANA time zone")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise SchedulerValidationError("timezone must be a valid IANA time zone") from None


def validate_job(body, user) -> dict:
    """Return a canonical schedule definition, with its Grid config checked through the shared Grid rules."""
    if not isinstance(body, dict):
        raise SchedulerValidationError("Schedule must be an object")
    name = body.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
        raise SchedulerValidationError("name must be 1-100 characters")
    name = name.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise SchedulerValidationError("name must contain printable characters")
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        raise SchedulerValidationError("enabled must be true or false")

    calendar = body.get("calendar") or {}
    if not isinstance(calendar, dict):
        raise SchedulerValidationError("calendar must be an object")
    calendar_enabled = calendar.get("enabled", True)
    if not isinstance(calendar_enabled, bool):
        raise SchedulerValidationError("calendar.enabled must be true or false")
    timezone_name = str(calendar.get("timezone") or "UTC").strip()
    _zone(timezone_name)
    weekdays = calendar.get("weekdays")
    times = calendar.get("times")
    if calendar_enabled:
        if not isinstance(weekdays, list) or not weekdays or len(weekdays) > 7:
            raise SchedulerValidationError("Choose at least one weekday for the schedule")
        if any(isinstance(day, bool) or not isinstance(day, int) or day < 0 or day > 6 for day in weekdays):
            raise SchedulerValidationError("weekdays must be numbers 0-6 (Monday-Sunday)")
        weekdays = sorted(set(weekdays))
        if not isinstance(times, list) or not times or len(times) > 24:
            raise SchedulerValidationError("Add at least one time for the schedule")
        clean_times = []
        for value in times:
            if not isinstance(value, str) or len(value) != 5:
                raise SchedulerValidationError("times must use 24-hour HH:MM values")
            hour, sep, minute = value.partition(":")
            if sep != ":" or not hour.isdigit() or not minute.isdigit() \
                    or not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
                raise SchedulerValidationError("times must use 24-hour HH:MM values")
            if value not in clean_times:
                clean_times.append(value)
        times = sorted(clean_times)
    else:
        weekdays, times = [], []

    hook = body.get("hook") or {}
    if not isinstance(hook, dict):
        raise SchedulerValidationError("hook must be an object")
    hook_enabled = hook.get("enabled", False)
    if not isinstance(hook_enabled, bool):
        raise SchedulerValidationError("hook.enabled must be true or false")
    allowed_inputs = hook.get("allowed_inputs") or []
    if not isinstance(allowed_inputs, list) or any(v not in ALLOWED_HOOK_INPUTS for v in allowed_inputs):
        raise SchedulerValidationError(
            "allowed_inputs may contain only tests, browsers, pytest_args and chunk_size"
        )
    allowed_inputs = [v for v in ALLOWED_HOOK_INPUTS if v in set(allowed_inputs)]
    if not calendar_enabled and not hook_enabled:
        raise SchedulerValidationError("Enable a weekly schedule, an external hook, or both")

    notifications = body.get("notifications") or {}
    if not isinstance(notifications, dict):
        raise SchedulerValidationError("notifications must be an object")
    email_notification = notifications.get("email") or {}
    if not isinstance(email_notification, dict):
        raise SchedulerValidationError("notifications.email must be an object")
    email_enabled = email_notification.get("enabled", False)
    if not isinstance(email_enabled, bool):
        raise SchedulerValidationError("notifications.email.enabled must be true or false")
    recipients = email_notification.get("recipients") or []
    if isinstance(recipients, str):
        recipients = [v.strip() for v in re.split(r"[\n,;]", recipients) if v.strip()]
    try:
        recipients = normalize_recipients(recipients)
    except ValueError as exc:
        raise SchedulerValidationError(str(exc)) from None
    email_mode = email_notification.get("on") or "always"
    if email_mode not in ("always", "failure", "success"):
        raise SchedulerValidationError("email 'on' must be always, failure or success")
    if email_enabled and not recipients:
        raise SchedulerValidationError("Add at least one email recipient, or disable email notifications")
    report_name = email_notification.get("report_name", "")
    if not isinstance(report_name, str) or len(report_name.strip()) > 100:
        raise SchedulerValidationError("email report_name must be 1-100 characters")
    report_name = report_name.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in report_name):
        raise SchedulerValidationError("email report_name must contain printable characters")

    config = body.get("config")
    if not isinstance(config, dict):
        raise SchedulerValidationError("config must be an object")
    repo_path = config.get("repo_path")
    if not isinstance(repo_path, str) or not repo_path.strip() or len(repo_path) > 4096:
        raise SchedulerValidationError("Choose a repository for this schedule")
    config = dict(config)
    config["repo_path"] = repo_path.strip()
    from amplify_server.routes.grid import _selection
    selected, problem = _selection(config, user)
    if selected is None:
        raise SchedulerValidationError(problem)
    if len(selected["tests"]) > 1000:
        raise SchedulerValidationError("A schedule can contain at most 1000 test selections")

    return {
        "name": name,
        "enabled": enabled,
        "calendar": {
            "enabled": calendar_enabled, "timezone": timezone_name, "weekdays": weekdays, "times": times,
        },
        "hook": {"enabled": hook_enabled, "allowed_inputs": allowed_inputs},
        "notifications": {
            "email": {
                "enabled": email_enabled, "recipients": recipients, "on": email_mode,
                "report_name": report_name,
            },
        },
        "config": config,
    }


def next_run(definition: Mapping, now: datetime | None = None) -> str | None:
    if not definition.get("enabled") or not definition.get("calendar", {}).get("enabled"):
        return None
    calendar = definition["calendar"]
    zone = _zone(calendar.get("timezone") or "UTC")
    current = (now or _utc_now()).astimezone(zone)
    weekdays = set(calendar.get("weekdays") or [])
    for offset in range(8):
        day = current.date() + timedelta(days=offset)
        if day.weekday() not in weekdays:
            continue
        for value in sorted(calendar.get("times") or []):
            hour, minute = map(int, value.split(":"))
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            if candidate > current:
                return candidate.astimezone(_UTC).isoformat()
    return None


def public_job(row) -> dict:
    definition = _definition(row)
    hook = definition.get("hook") or {}
    return {
        "id": row["id"],
        "name": definition.get("name", row["name"]),
        "enabled": bool(row["enabled"]),
        "calendar": definition.get("calendar") or {},
        "hook": {
            "enabled": bool(hook.get("enabled")),
            "allowed_inputs": list(hook.get("allowed_inputs") or []),
            "has_secret": bool(row["hook_token_hash"]),
            "token_hint": row["hook_token_hint"] or "",
        },
        "notifications": definition.get("notifications") or {
            "email": {"enabled": False, "recipients": [], "on": "always", "report_name": ""},
        },
        "config": definition.get("config") or {},
        "next_run": next_run({**definition, "enabled": bool(row["enabled"])}),
        "last_run_at": row["last_run_at"],
        "last_run_id": row["last_run_id"],
        "last_error": row["last_error"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _job_for_viewer(row, viewer_id: int, owner_username: str) -> dict:
    job = public_job(row)
    is_owner = row["user_id"] == viewer_id
    tests = job["config"].get("tests")
    selection_count = len(tests) if isinstance(tests, list) else 0
    if not is_owner:
        calendar = job["calendar"]
        hook = job["hook"]
        job = {
            "id": job["id"],
            "name": job["name"],
            "enabled": job["enabled"],
            "calendar": {key: calendar.get(key) for key in ("enabled", "timezone", "weekdays", "times")},
            "hook": {"enabled": hook["enabled"], "has_secret": hook["has_secret"]},
            "next_run": job["next_run"],
            "last_run_at": job["last_run_at"],
        }
    job.update(owner_username=owner_username, is_owner=is_owner, selection_count=selection_count)
    return job


def list_jobs(user_id: int) -> list[dict]:
    conn = get_db_connection()
    rows = conn.execute(
        """SELECT j.*, u.username AS owner_username
           FROM scheduler_jobs j JOIN users u ON u.id = j.user_id
           ORDER BY j.updated_at DESC, j.id"""
    ).fetchall()
    conn.close()
    return [_job_for_viewer(row, user_id, row["owner_username"]) for row in rows]


def get_job(job_id: str, user_id: int) -> dict | None:
    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM scheduler_jobs WHERE id = ? AND user_id = ?", (job_id, user_id)
    ).fetchone()
    conn.close()
    return public_job(row) if row else None


def _insert_job(user, body: dict) -> tuple[dict, str | None]:
    definition = validate_job(body, user)
    job_id = str(uuid.uuid4())
    raw_token = token_hash = token_hint = None
    if definition["hook"]["enabled"]:
        raw_token, token_hash, token_hint = _new_hook()
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_jobs
           (id, user_id, name, enabled, definition, hook_token_hash, hook_token_hint)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (job_id, user.id, definition["name"], int(definition["enabled"]), json.dumps(definition),
         token_hash, token_hint),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM scheduler_jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()
    return _job_for_viewer(row, user.id, user.username), raw_token


def create_job(user, body: dict) -> tuple[dict, str | None]:
    return _insert_job(user, body)


def update_job(job_id: str, user, body: dict) -> tuple[dict, str | None]:
    conn = get_db_connection()
    try:
        current = conn.execute(
            "SELECT * FROM scheduler_jobs WHERE id = ? AND user_id = ?", (job_id, user.id)
        ).fetchone()
        if not current:
            raise KeyError(job_id)
        definition = validate_job(body, user)
        raw_token = None
        token_hash, token_hint = current["hook_token_hash"], current["hook_token_hint"]
        if not definition["hook"]["enabled"]:
            token_hash = token_hint = None
        elif not token_hash:
            raw_token, token_hash, token_hint = _new_hook()
        cursor = conn.execute(
            """UPDATE scheduler_jobs
               SET name = ?, enabled = ?, definition = ?, hook_token_hash = ?, hook_token_hint = ?,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND user_id = ?""",
            (definition["name"], int(definition["enabled"]), json.dumps(definition),
             token_hash, token_hint, job_id, user.id),
        )
        if cursor.rowcount != 1:
            raise KeyError(job_id)
        row = conn.execute("SELECT * FROM scheduler_jobs WHERE id = ?", (job_id,)).fetchone()
        conn.commit()
    finally:
        conn.close()
    return _job_for_viewer(row, user.id, user.username), raw_token


def delete_job(job_id: str, user_id: int) -> bool:
    conn = get_db_connection()
    cursor = conn.execute("DELETE FROM scheduler_jobs WHERE id = ? AND user_id = ?", (job_id, user_id))
    conn.commit()
    changed = cursor.rowcount == 1
    conn.close()
    return changed


def rotate_hook(job_id: str, user_id: int) -> str:
    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM scheduler_jobs WHERE id = ? AND user_id = ?", (job_id, user_id)
    ).fetchone()
    if not row:
        conn.close()
        raise KeyError(job_id)
    definition = _definition(row)
    if not definition.get("hook", {}).get("enabled") or not row["enabled"]:
        conn.close()
        raise SchedulerValidationError("Enable this schedule's external hook before rotating its token")
    raw_token, token_hash, token_hint = _new_hook()
    conn.execute(
        "UPDATE scheduler_jobs SET hook_token_hash = ?, hook_token_hint = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (token_hash, token_hint, job_id),
    )
    conn.commit()
    conn.close()
    return raw_token


def list_executions(user_id: int, limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit), 200))
    conn = get_db_connection()
    rows = conn.execute(
        """SELECT e.*, j.name AS job_name, j.user_id AS owner_id, u.username AS owner_username
           FROM scheduler_executions e
           JOIN scheduler_jobs j ON j.id = e.job_id
           JOIN users u ON u.id = j.user_id
           ORDER BY e.created_at DESC LIMIT ?""", (limit,)
    ).fetchall()
    conn.close()
    executions = []
    for row in rows:
        is_owner = row["owner_id"] == user_id
        if is_owner:
            execution = dict(row)
            del execution["owner_id"]
        else:
            execution = {key: row[key] for key in (
                "id", "job_id", "job_name", "owner_username", "trigger_type", "status",
                "run_id", "run_status", "outcome", "notification_status", "created_at",
            )}
            execution["has_error"] = bool(row["error"])
            execution["has_notification_error"] = bool(row["notification_error"])
        execution["is_owner"] = is_owner
        executions.append(execution)
    return executions


def failed_email_content(execution_id: str, user_id: int) -> dict:
    """Reconstruct a failed notification for its owner without sending email."""
    return execution_email_content(execution_id, user_id, failed_only=True)


def execution_email_content(execution_id: str, user_id: int, *, failed_only: bool = False,
                            public_url: str | None = None, report_links: dict | None = None,
                            wait_for_results: bool = False) -> dict:
    """Compose the same portable HTML for Copy email and an authenticated pipeline."""
    conn = get_db_connection()
    try:
        execution = conn.execute(
            """SELECT e.* FROM scheduler_executions e
               JOIN scheduler_jobs j ON j.id = e.job_id
               WHERE e.id = ? AND e.user_id = ? AND j.user_id = ?
                 AND (? = 0 OR e.notification_status = 'failed')""",
            (execution_id, user_id, user_id, int(failed_only)),
        ).fetchone()
        job = conn.execute("SELECT * FROM scheduler_jobs WHERE id = ? AND user_id = ?",
                           (execution["job_id"], user_id)).fetchone() if execution else None
    finally:
        conn.close()
    if not execution or not job:
        raise KeyError(execution_id)
    execution_payload = dict(execution)
    detail = {}
    warning = ""
    if execution["run_id"]:
        from amplify_server import grid_data
        from amplify_server.routes.grid import _ID
        if not _ID.fullmatch(execution["run_id"]):
            raise SchedulerEmailError("The Grid run ID is invalid")
        detail, error = grid_data.get_run(execution["run_id"])
        if not isinstance(detail, dict):
            raise SchedulerEmailError(f"Could not load the Grid run: {error or 'invalid response'}")
        if wait_for_results and grid_data.test_results_pending(detail):
            raise SchedulerEmailPending("Waiting for the runner's uploaded test results.")
        if public_url is None:
            from amplify_server.server_secrets import load_smtp_config
            public_url = str(load_smtp_config().get("public_url") or "").rstrip("/")
        links = report_links
        if links is None and public_url:
            try:
                links = public_grid_report_links(execution["run_id"], user_id, public_url)
            except SchedulerReportError as exc:
                log.warning("Could not create a report link for copied email %s: %s", execution_id, exc)
        if links:
            execution_payload.update(report_url=links["report_url"],
                                     download_url=links["report_download_url"])
        else:
            warning = ("Report links could not be created and are not included." if public_url
                       else "Report links are not included because the public URL is not configured.")
    definition = _definition(job)
    message = completion_message(definition, execution_payload, detail, [], copy_only=True)
    return {"subject": str(message["Subject"]),
            "body": message.get_body(preferencelist=("plain",)).get_content(),
            "html": clipboard_html(message), "warning": warning}


def hook_execution_status(execution_id: str) -> dict:
    """Minimal state a caller may read after its authenticated hook request."""
    conn = get_db_connection()
    row = conn.execute(
        """SELECT status, run_id, run_status, outcome, error, user_id
           FROM scheduler_executions WHERE id = ?""",
        (execution_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else {}


def authenticated_hook_execution(token: str, execution_id: str) -> dict:
    """State for one execution belonging to the schedule selected by this hook token."""
    job = _job_from_hook(token)
    if not job:
        raise KeyError(token)
    conn = get_db_connection()
    row = conn.execute(
        """SELECT status, run_id, run_status, outcome, error, user_id
           FROM scheduler_executions WHERE id = ? AND job_id = ?""",
        (execution_id, job["id"]),
    ).fetchone()
    conn.close()
    if not row:
        raise KeyError(execution_id)
    return dict(row)


def public_grid_report_links(run_id: str, user_id: int, public_url: str) -> dict:
    """Create an anonymous, expiring view/download capability for one Grid run."""
    base_url = str(public_url or "").rstrip("/")
    if not base_url:
        raise SchedulerReportError("Amplify public URL is not configured", 503)
    from amplify_server import grid_reports, report_viewer
    try:
        report_file = grid_reports.fetch_report(run_id)
        shared = report_viewer.create_share(report_file, user_id)
    except grid_reports.ReportError as exc:
        raise SchedulerReportError(exc.message, exc.status) from exc
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        raise SchedulerReportError("The Grid report could not be shared", 502) from exc
    share_base = f"{base_url}/shared-report/{shared['token']}"
    return {
        "report_url": f"{share_base}/{quote(shared['entry'])}",
        "report_download_url": f"{share_base}/download",
        "report_expires_at": shared["expires_at"],
        "report_file": shared["entry"],
    }


def _claim_execution(job_id: str, user_id: int, trigger_type: str, trigger_key: str,
                     created_at: str | None = None) -> str | None:
    execution_id = str(uuid.uuid4())
    conn = get_db_connection()
    cursor = conn.execute(
        """INSERT OR IGNORE INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, created_at)
           VALUES (?, ?, ?, ?, ?, 'queued', ?)""",
        (execution_id, job_id, user_id, trigger_type, trigger_key, created_at or _utc_now().isoformat()),
    )
    conn.commit()
    claimed = cursor.rowcount == 1
    conn.close()
    return execution_id if claimed else None


def _raw_job(job_id: str):
    conn = get_db_connection()
    row = conn.execute("SELECT * FROM scheduler_jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()
    return row


def _job_from_hook(token: str):
    if not isinstance(token, str) or len(token) < 20 or len(token) > 200:
        return None
    digest = _hash_token(token)
    conn = get_db_connection()
    row = conn.execute("SELECT * FROM scheduler_jobs WHERE hook_token_hash = ?", (digest,)).fetchone()
    conn.close()
    return row


class SchedulerEngine:
    def __init__(self):
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._notification_pool: ThreadPoolExecutor | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="scheduler")
        self._notification_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="scheduler-email")
        self._thread = threading.Thread(target=self._loop, name="grid-scheduler", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        from amplify_server.models.db import init_db
        try:
            init_db()
        except Exception:
            log.exception("Could not initialize the Grid scheduler database")
        while not self._stop.wait(POLL_SECONDS):
            try:
                self.poll_calendar()
                self.poll_completions()
                self.poll_notifications()
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower() or "no such column" in str(exc).lower():
                    log.warning("Grid scheduler schema is not ready; initializing it now")
                    try:
                        init_db()
                    except Exception:
                        log.exception("Could not initialize the Grid scheduler schema")
                else:
                    log.exception("Grid scheduler database poll failed")
            except Exception:
                log.exception("Grid scheduler poll failed")

    def poll_calendar(self, now: datetime | None = None) -> list[str]:
        now = (now or _utc_now()).astimezone(_UTC)
        conn = get_db_connection()
        rows = conn.execute(
            "SELECT * FROM scheduler_jobs WHERE enabled = 1 ORDER BY id"
        ).fetchall()
        conn.close()
        executions = []
        for row in rows:
            definition = _definition(row)
            calendar = definition.get("calendar") or {}
            if not calendar.get("enabled"):
                continue
            zone = _zone(calendar.get("timezone") or "UTC")
            for minute in range(RECOVERY_MINUTES + 1):
                local = (now - timedelta(minutes=minute)).astimezone(zone).replace(second=0, microsecond=0)
                if local.weekday() not in set(calendar.get("weekdays") or []):
                    continue
                if local.strftime("%H:%M") not in set(calendar.get("times") or []):
                    continue
                created_at = row["created_at"]
                try:
                    created = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=_UTC)
                    if local.astimezone(_UTC) < created - timedelta(seconds=1):
                        continue
                except (TypeError, ValueError):
                    pass
                trigger_key = f"calendar:{local.date().isoformat()}T{local.strftime('%H:%M')}:{calendar['timezone']}"
                execution_id = _claim_execution(
                    row["id"], row["user_id"], "calendar", trigger_key, local.astimezone(_UTC).isoformat()
                )
                if execution_id:
                    executions.append(execution_id)
                    self._submit(execution_id)
        return executions

    def _submit(self, execution_id: str, inputs: dict | None = None) -> None:
        if self._pool is None:
            self.start()
        self._pool.submit(self.execute, execution_id, inputs or {})

    def manual(self, job_id: str, user_id: int) -> str:
        row = get_raw_job(job_id, user_id)
        if row is None:
            raise KeyError(job_id)
        execution_id = _claim_execution(
            job_id, user_id, "manual", f"manual:{uuid.uuid4().hex}"
        )
        self._submit(execution_id)
        return execution_id

    def hook(self, token: str, inputs: dict | None, idempotency_key: str | None) -> tuple[str, bool]:
        row = _job_from_hook(token)
        if not row:
            raise KeyError(token)
        definition = _definition(row)
        hook = definition.get("hook") or {}
        if not row["enabled"] or not hook.get("enabled"):
            raise SchedulerValidationError("This external trigger is disabled")
        clean = validate_hook_inputs(hook, inputs)
        owner = User.get_by_id(row["user_id"])
        if not owner or not owner.is_active:
            raise SchedulerValidationError("The schedule owner is inactive")
        definition_config = dict(definition.get("config") or {})
        definition_config.update(clean)
        from amplify_server.routes.grid import _selection
        selected, problem = _selection(definition_config, owner)
        if selected is None:
            raise SchedulerValidationError(problem)
        if idempotency_key:
            if len(idempotency_key) > 128:
                raise SchedulerValidationError("Idempotency-Key must be at most 128 characters")
            key = "hook:" + _hash_token(idempotency_key)
        else:
            key = f"hook:{uuid.uuid4().hex}"
        execution_id = _claim_execution(row["id"], row["user_id"], "hook", key)
        if not execution_id:
            conn = get_db_connection()
            existing = conn.execute(
                "SELECT id FROM scheduler_executions WHERE job_id = ? AND trigger_key = ?",
                (row["id"], key),
            ).fetchone()
            conn.close()
            return (existing["id"] if existing else key), False
        self._submit(execution_id, clean)
        return execution_id, True

    def execute(self, execution_id: str, inputs: dict | None = None) -> None:
        conn = get_db_connection()
        execution = conn.execute(
            "SELECT * FROM scheduler_executions WHERE id = ?", (execution_id,)
        ).fetchone()
        if execution:
            conn.execute(
                "UPDATE scheduler_executions SET status = 'running', started_at = ? WHERE id = ?",
                (_utc_now().isoformat(), execution_id),
            )
            conn.commit()
        conn.close()
        if not execution:
            return
        try:
            row = _raw_job(execution["job_id"])
            if not row:
                raise RuntimeError("The schedule was deleted before it ran")
            user = User.get_by_id(row["user_id"])
            if not user or not user.is_active:
                raise RuntimeError("The schedule owner is inactive or no longer exists")
            definition = _definition(row)
            config = dict(definition.get("config") or {})
            config.update(inputs or {})
            from amplify_server.routes.grid import start_run_for_user
            answer, status = start_run_for_user(config, user)
            if status >= 300:
                raise RuntimeError(str(answer.get("error") or f"Grid returned HTTP {status}"))
            run_id = answer.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                raise RuntimeError("The coordinator did not return a run id")
            self._record_launch(execution_id, run_id)
        except Exception as exc:
            log.exception("Scheduled Grid execution %s failed", execution_id)
            self._finish_launch_error(execution_id, execution["job_id"], str(exc))

    @staticmethod
    def _record_launch(execution_id: str, run_id: str) -> None:
        conn = get_db_connection()
        conn.execute(
            """UPDATE scheduler_executions
               SET status = 'running', run_id = ?, run_status = 'queued', error = NULL
               WHERE id = ?""",
            (run_id, execution_id),
        )
        conn.commit()
        conn.close()

    def _finish_launch_error(self, execution_id: str, job_id: str, error: str) -> None:
        finished = _utc_now().isoformat()
        row = _raw_job(job_id)
        notification_status = self._notification_state(row, "failed", None)
        conn = get_db_connection()
        conn.execute(
            """UPDATE scheduler_executions
               SET status = 'failed', run_status = 'not_started', outcome = 'failed', error = ?,
                   notification_status = ?, finished_at = ?
               WHERE id = ?""",
            (error, notification_status, finished, execution_id),
        )
        conn.execute(
            """UPDATE scheduler_jobs
               SET last_run_at = ?, last_run_id = ?, last_error = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (finished, None, error, job_id),
        )
        conn.commit()
        conn.close()
        if notification_status == "pending":
            self._submit_notification(execution_id)

    @staticmethod
    def _notification_state(row, outcome: str, run: dict | None) -> str:
        if not row:
            return "not_requested"
        email = _definition(row).get("notifications", {}).get("email") or {}
        if not email.get("enabled") or not email.get("recipients"):
            return "not_requested"
        mode = email.get("on") or "always"
        failed = outcome == "failed" or (run or {}).get("status") == "cancelled"
        return "pending" if mode == "always" or (mode == "failure" and failed) or (
            mode == "success" and not failed
        ) else "not_requested"

    def poll_completions(self) -> list[str]:
        """Read coordinator terminal states and queue completion email tasks."""
        conn = get_db_connection()
        rows = conn.execute(
            """SELECT e.id, e.run_id, e.job_id
               FROM scheduler_executions e
               WHERE e.status = 'running' AND e.run_id IS NOT NULL
               ORDER BY e.started_at LIMIT ?""", (100,)
        ).fetchall()
        conn.close()
        from amplify_server import grid_data
        finished = []
        for row in rows:
            detail, _error = grid_data.get_run(row["run_id"])
            if not isinstance(detail, dict) or detail.get("status") not in ("completed", "cancelled"):
                continue
            if detail.get("status") == "cancelled":
                outcome = "failed"
            else:
                outcome = str(detail.get("outcome") or "passed").lower()
            status = "failed" if detail.get("status") == "cancelled" or outcome == "failed" else "completed"
            job = _raw_job(row["job_id"])
            notification_status = self._notification_state(job, status, detail)
            if notification_status == "pending" and (
                grid_data.test_results_pending(detail)
                or (_shared_report_urls_enabled() and not _has_report_results(detail))
            ):
                notification_status = "waiting_report"
            completed = _utc_now().isoformat()
            conn = get_db_connection()
            claimed = conn.execute(
                """UPDATE scheduler_executions
                   SET status = ?, run_status = ?, outcome = ?, notification_status = ?, finished_at = ?
                   WHERE id = ? AND status = 'running'""",
                (status, detail.get("status"), outcome, notification_status, completed, row["id"]),
            ).rowcount
            if claimed:
                conn.execute(
                    """UPDATE scheduler_jobs
                       SET last_run_at = ?, last_run_id = ?, last_error = NULL, updated_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (completed, row["run_id"], row["job_id"]),
                )
            conn.commit()
            conn.close()
            if claimed:
                finished.append(row["id"])
                if notification_status == "pending":
                    self._submit_notification(row["id"])
        return finished

    def poll_notifications(self) -> list[str]:
        """Recover pending email work after a normal poll or process restart."""
        conn = get_db_connection()
        rows = conn.execute(
            """SELECT id, run_id, finished_at, notification_status
               FROM scheduler_executions
               WHERE notification_status IN ('pending', 'waiting_report')
               ORDER BY finished_at LIMIT 50"""
        ).fetchall()
        conn.close()
        claimed = []
        for row in rows:
            if row["notification_status"] == "waiting_report":
                from amplify_server import grid_data
                detail, _error = grid_data.get_run(row["run_id"]) if row["run_id"] else (None, None)
                if isinstance(detail, dict) and grid_data.test_results_pending(detail):
                    continue
                if _shared_report_urls_enabled() and isinstance(detail, dict) and not _has_report_results(detail):
                    try:
                        finished_at = datetime.fromisoformat(str(row["finished_at"]).replace("Z", "+00:00"))
                        if finished_at.tzinfo is None:
                            finished_at = finished_at.replace(tzinfo=_UTC)
                    except (TypeError, ValueError):
                        finished_at = _utc_now()
                    if (_utc_now() - finished_at).total_seconds() < grid_data.ALLURE_GRACE_SECONDS + 60:
                        continue
            conn = get_db_connection()
            changed = conn.execute(
                """UPDATE scheduler_executions
                   SET notification_status = 'sending'
                   WHERE id = ? AND notification_status = ?""",
                (row["id"], row["notification_status"]),
            ).rowcount
            conn.commit()
            conn.close()
            if changed:
                claimed.append(row["id"])
                self._submit_notification(row["id"], already_claimed=True)
        return claimed

    def _submit_notification(self, execution_id: str, already_claimed: bool = False) -> None:
        if self._notification_pool is None:
            self.start()
        if not already_claimed:
            conn = get_db_connection()
            changed = conn.execute(
                """UPDATE scheduler_executions
                   SET notification_status = 'sending'
                   WHERE id = ? AND notification_status = 'pending'""",
                (execution_id,),
            ).rowcount
            conn.commit()
            conn.close()
            if not changed:
                return
        self._notification_pool.submit(self._send_notification, execution_id)

    def _send_notification(self, execution_id: str) -> None:
        conn = get_db_connection()
        execution = conn.execute(
            "SELECT * FROM scheduler_executions WHERE id = ?", (execution_id,)
        ).fetchone()
        job = conn.execute(
            "SELECT * FROM scheduler_jobs WHERE id = ?", (execution["job_id"] if execution else "",)
        ).fetchone()
        conn.close()
        if not execution or not job:
            return
        recipients = (_definition(job).get("notifications", {}).get("email") or {}).get("recipients") or []
        detail = {}
        execution_payload = dict(execution)
        if execution["run_id"]:
            from amplify_server import grid_data
            detail, _error = grid_data.get_run(execution["run_id"])
            try:
                from amplify_server.server_secrets import load_smtp_config
                public_url = str(load_smtp_config().get("public_url") or "").rstrip("/")
                if public_url:
                    links = public_grid_report_links(
                        execution["run_id"], execution["user_id"], public_url
                    )
                    execution_payload["report_url"] = links["report_url"]
                    execution_payload["download_url"] = links["report_download_url"]
            except SchedulerReportError:
                log.warning("Could not create a public Grid report link for %s", execution_id, exc_info=True)
        try:
            send_completion(_definition(job), execution_payload, detail if isinstance(detail, dict) else {}, recipients)
            state, error = "sent", None
        except SchedulerEmailError as exc:
            log.exception("Scheduler completion email failed for %s", execution_id)
            state, error = "failed", str(exc)
        conn = get_db_connection()
        conn.execute(
            """UPDATE scheduler_executions
               SET notification_status = ?, notification_error = ?, notified_at = ?
               WHERE id = ?""",
            (state, error, _utc_now().isoformat(), execution_id),
        )
        conn.commit()
        conn.close()


def _has_report_results(detail: dict) -> bool:
    chunks = detail.get("chunk_details")
    return isinstance(chunks, list) and any(
        isinstance(chunk, dict) and chunk.get("has_allure") is True for chunk in chunks
    )


def _shared_report_urls_enabled() -> bool:
    from amplify_server.server_secrets import load_smtp_config
    return bool(str(load_smtp_config().get("public_url") or "").strip())


def get_raw_job(job_id: str, user_id: int):
    conn = get_db_connection()
    row = conn.execute(
        "SELECT * FROM scheduler_jobs WHERE id = ? AND user_id = ?", (job_id, user_id)
    ).fetchone()
    conn.close()
    return row


def validate_hook_inputs(hook: Mapping, inputs: dict | None) -> dict:
    if inputs is None:
        return {}
    if not isinstance(inputs, dict):
        raise SchedulerValidationError("inputs must be an object")
    allowed = set(hook.get("allowed_inputs") or [])
    unknown = [key for key in inputs if key not in ALLOWED_HOOK_INPUTS]
    if unknown:
        raise SchedulerValidationError(f"{unknown[0]} is not a supported external input")
    denied = [key for key in inputs if key not in allowed]
    if denied:
        raise SchedulerValidationError(f"{denied[0]} is not enabled for this hook")
    return dict(inputs)


engine = SchedulerEngine()


def start_scheduler() -> None:
    engine.start()
