"""Grid Scheduler persistence, ownership, external hooks and execution."""
import importlib
from datetime import datetime, timezone

import pytest
from flask import Flask

from amplify_server import scheduler
from amplify_server.models.user import User
from amplify_server.models.db import init_db
from amplify_server.models.db import get_db_connection
from amplify_server.routes import grid


@pytest.fixture
def app(data_dir):
    flask_app = Flask(__name__)
    for name in ("auth", "grid", "scheduler"):
        flask_app.register_blueprint(importlib.import_module(f"amplify_server.routes.{name}").bp)
    return flask_app


def job_body(**overrides):
    body = {
        "name": "Nightly smoke",
        "enabled": True,
        "calendar": {
            "enabled": False, "timezone": "UTC", "weekdays": [0], "times": ["09:00"],
        },
        "hook": {"enabled": True, "allowed_inputs": ["tests", "browsers", "pytest_args", "chunk_size"]},
        "config": {
            "tests": ["tests/test_login.py"], "repo_path": "/tmp/shop-tests",
            "browsers": ["chromium"], "chunk_size": 3, "pytest_args": {},
        },
    }
    body.update(overrides)
    return body


def create(client, **overrides):
    return client.post("/api/scheduler/jobs", json=job_body(**overrides))


def test_all_users_can_see_schedule_summaries_without_other_users_private_settings(app, admin, user):
    response = create(
        admin,
        calendar={"enabled": True, "timezone": "UTC", "weekdays": [0], "times": ["09:00"]},
        notifications={"email": {"enabled": True, "recipients": ["private@example.com"], "on": "always"}},
        config={"tests": ["tests/private.py::test_private"], "repo_path": "/private/owner/repo",
                "browsers": ["chromium"], "chunk_size": 3, "pytest_args": {}},
    )
    assert response.status_code == 201
    own = response.get_json()["job"]
    token = response.get_json()["hook_token"]
    assert own["owner_username"] == "boss" and own["is_owner"] is True
    other = create(user, name="User schedule").get_json()["job"]

    conn = get_db_connection()
    conn.execute("UPDATE scheduler_jobs SET last_error = ? WHERE id = ?", ("private failure", own["id"]))
    conn.commit()
    conn.close()
    admin_jobs = {job["id"]: job for job in admin.get("/api/scheduler/jobs").get_json()["jobs"]}
    user_jobs = {job["id"]: job for job in user.get("/api/scheduler/jobs").get_json()["jobs"]}

    assert set(admin_jobs) == set(user_jobs) == {own["id"], other["id"]}
    assert admin_jobs[own["id"]]["config"]["repo_path"] == "/private/owner/repo"
    assert admin_jobs[own["id"]]["notifications"]["email"]["recipients"] == ["private@example.com"]
    assert admin_jobs[own["id"]]["last_error"] == "private failure"
    assert user_jobs[other["id"]]["is_owner"] is True
    shared = user_jobs[own["id"]]
    assert shared["is_owner"] is False and shared["owner_username"] == "boss"
    assert shared["calendar"]["times"] == ["09:00"] and shared["next_run"]
    assert shared["selection_count"] == 1
    assert shared["hook"] == {"enabled": True, "has_secret": True}
    assert {"config", "notifications", "last_error"}.isdisjoint(shared)
    assert all(value not in str(shared) for value in (
        token, "/private/owner/repo", "tests/private.py", "private@example.com", "private failure",
    ))
    assert admin_jobs[other["id"]]["owner_username"] == "plain"
    assert admin_jobs[other["id"]]["is_owner"] is False
    assert "config" not in admin_jobs[other["id"]]
    assert app.test_client().get("/api/scheduler/jobs").status_code == 401


def test_only_the_owner_can_edit_delete_run_or_rotate_a_schedule_even_for_admins(admin, user, monkeypatch):
    boss = create(admin).get_json()
    plain = create(user, name="User schedule").get_json()
    submitted = []
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: submitted.append(execution_id))

    for intruder, job in ((user, boss["job"]), (admin, plain["job"])):
        base = f"/api/scheduler/jobs/{job['id']}"
        assert intruder.put(base, json={"is_owner": True}).status_code == 404
        assert intruder.put(base, json=job_body()).status_code == 404
        assert intruder.post(f"{base}/run").status_code == 404
        assert intruder.post(f"{base}/hook/rotate").status_code == 404
        assert intruder.delete(base).status_code == 404
    assert submitted == []
    conn = get_db_connection()
    assert conn.execute("SELECT COUNT(*) FROM scheduler_executions").fetchone()[0] == 0
    conn.close()
    assert scheduler._job_from_hook(boss["hook_token"])["id"] == boss["job"]["id"]
    assert scheduler._job_from_hook(plain["hook_token"])["id"] == plain["job"]["id"]

    for owner, result in ((admin, boss), (user, plain)):
        base = f"/api/scheduler/jobs/{result['job']['id']}"
        updated = owner.put(base, json=job_body(name="Updated by owner"))
        assert updated.status_code == 200 and updated.get_json()["job"]["is_owner"] is True
        assert owner.post(f"{base}/run").status_code == 202
        rotated = owner.post(f"{base}/hook/rotate")
        assert rotated.status_code == 200 and rotated.get_json()["hook_token"] != result["hook_token"]
        assert owner.delete(base).status_code == 200
    assert len(submitted) == 2


def test_recent_triggers_are_shared_without_other_users_error_details_or_trigger_keys(app, admin, user):
    boss_job = create(admin).get_json()["job"]
    plain_job = create(user, name="User schedule").get_json()["job"]
    boss_id = User.get_by_username("boss").id
    plain_id = User.get_by_username("plain").id
    conn = get_db_connection()
    for execution_id, job_id, owner_id, created in (
        ("boss-execution", boss_job["id"], boss_id, "2026-01-01T10:00:00+00:00"),
        ("plain-execution", plain_job["id"], plain_id, "2026-01-02T10:00:00+00:00"),
    ):
        conn.execute(
            """INSERT INTO scheduler_executions
               (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status,
                error, notification_status, notification_error, created_at)
               VALUES (?, ?, ?, 'manual', ?, 'failed', 'shared-grid-run', 'completed',
                       'private run error', 'failed', 'private smtp error', ?)""",
            (execution_id, job_id, owner_id, f"manual:private-{execution_id}", created),
        )
    conn.commit()
    conn.close()

    boss_history = {item["id"]: item for item in admin.get("/api/scheduler/executions").get_json()["executions"]}
    plain_history = {item["id"]: item for item in user.get("/api/scheduler/executions").get_json()["executions"]}
    assert set(boss_history) == set(plain_history) == {"boss-execution", "plain-execution"}
    assert boss_history["boss-execution"]["error"] == "private run error"
    assert plain_history["plain-execution"]["notification_error"] == "private smtp error"
    for foreign, owner in ((boss_history["plain-execution"], "plain"), (plain_history["boss-execution"], "boss")):
        assert foreign["owner_username"] == owner and foreign["is_owner"] is False
        assert foreign["run_id"] == "shared-grid-run"
        assert foreign["has_error"] is True and foreign["has_notification_error"] is True
        assert {"error", "notification_error", "trigger_key", "user_id"}.isdisjoint(foreign)
        assert "private" not in str(foreign)
    limited = user.get("/api/scheduler/executions?limit=1").get_json()["executions"]
    assert [item["id"] for item in limited] == ["plain-execution"]
    assert app.test_client().get("/api/scheduler/executions").status_code == 401


def test_users_get_only_non_secret_scheduler_email_status(admin):
    response = admin.get("/api/scheduler/email-status")
    assert response.status_code == 200
    assert set(response.get_json()) == {"configured", "public_url"}


def test_existing_scheduler_execution_tables_gain_email_columns_safely(data_dir):
    conn = get_db_connection()
    conn.execute("DROP TABLE scheduler_executions")
    conn.execute("""
        CREATE TABLE scheduler_executions (
            id TEXT PRIMARY KEY, job_id TEXT NOT NULL, user_id INTEGER NOT NULL,
            trigger_type TEXT NOT NULL, trigger_key TEXT NOT NULL, status TEXT NOT NULL,
            run_id TEXT, error TEXT, created_at TEXT, started_at TEXT, finished_at TEXT
        )
    """)
    conn.commit()
    conn.close()

    init_db()
    init_db()

    conn = get_db_connection()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(scheduler_executions)")}
    conn.close()
    assert {
        "run_status", "outcome", "notification_status", "notification_error", "notified_at",
    } <= columns


def test_a_created_hook_is_returned_once_and_only_its_hash_is_persisted(admin):
    response = create(admin)
    data = response.get_json()
    path = data["hook_path"]
    token = data["hook_token"]

    assert path == "/api/scheduler/hooks/trigger" and token
    assert data["job"]["hook"]["has_secret"] is True
    assert "token" not in data["job"]["hook"]
    listed = admin.get("/api/scheduler/jobs").get_json()["jobs"]
    assert len(listed) == 1 and listed[0]["hook"]["token_hint"].startswith("…")
    assert token not in str(listed) and "hook_token" not in listed[0]["hook"]
    conn = get_db_connection()
    row = conn.execute("SELECT hook_token_hash FROM scheduler_jobs").fetchone()
    conn.close()
    assert row[0] and token not in row[0]


@pytest.mark.parametrize("patch, message", [
    ({"name": ""}, "name"),
    ({"calendar": {"enabled": True, "timezone": "Not/AZone", "weekdays": [0], "times": ["09:00"]}}, "timezone"),
    ({"calendar": {"enabled": True, "timezone": "UTC", "weekdays": [], "times": ["09:00"]}}, "weekday"),
    ({"calendar": {"enabled": True, "timezone": "UTC", "weekdays": [7], "times": ["09:00"]}}, "weekdays"),
    ({"calendar": {"enabled": True, "timezone": "UTC", "weekdays": [0], "times": ["24:00"]}}, "HH:MM"),
    ({"calendar": {"enabled": False, "timezone": "UTC", "weekdays": [], "times": []},
      "hook": {"enabled": False, "allowed_inputs": []}}, "Enable"),
    ({"hook": {"enabled": True, "allowed_inputs": ["repo_path"]}}, "allowed_inputs"),
])
def test_bad_schedules_are_rejected_as_json_400(admin, patch, message):
    body = job_body()
    body.update(patch)
    response = admin.post("/api/scheduler/jobs", json=body)

    assert response.status_code == 400 and message.lower() in response.get_json()["error"].lower()


def test_the_calendar_summary_has_a_next_run_in_its_timezone(admin):
    body = job_body(calendar={
        "enabled": True, "timezone": "America/New_York", "weekdays": [0, 1, 2, 3, 4],
        "times": ["07:15", "15:30"],
    }, hook={"enabled": False, "allowed_inputs": []})
    job = create(admin, **body).get_json()["job"]

    assert job["next_run"].endswith("+00:00")
    assert job["calendar"]["times"] == ["07:15", "15:30"]


def test_an_external_hook_accepts_only_configured_inputs_and_is_idempotent(app, admin, monkeypatch):
    response = create(admin)
    token = response.get_json()["hook_token"]
    submitted = []
    monkeypatch.setattr(scheduler.engine, "_submit",
                        lambda execution_id, inputs=None: submitted.append((execution_id, inputs)))

    denied = app.test_client().post(
        "/api/scheduler/hooks/trigger", json={"inputs": {"repo_path": "/tmp/other"}},
        headers={"X-Scheduler-Token": token},
    )
    assert denied.status_code == 400 and "repo_path" in denied.get_json()["error"]

    headers = {"Idempotency-Key": "pipeline-build-42"}
    first = app.test_client().post(
        "/api/scheduler/hooks/trigger",
        json={"inputs": {"browsers": ["firefox"], "chunk_size": 2}},
        headers={**headers, "X-Scheduler-Token": token},
    )
    again = app.test_client().post(
        "/api/scheduler/hooks/trigger",
        json={"inputs": {"browsers": ["firefox"], "chunk_size": 2}},
        headers={**headers, "X-Scheduler-Token": token},
    )

    assert first.status_code == 202 and again.status_code == 200
    assert first.get_json()["execution_id"] == again.get_json()["execution_id"]
    assert first.get_json()["reused"] is False and again.get_json()["reused"] is True
    assert first.get_json()["status"] in ("queued", "running")
    assert again.get_json()["status"] in ("queued", "running")
    assert submitted == [(first.get_json()["execution_id"], {"browsers": ["firefox"], "chunk_size": 2})]


def test_an_external_hook_rejects_invalid_grid_inputs_before_queueing(app, admin, monkeypatch):
    token = create(admin).get_json()["hook_token"]
    submitted = []
    monkeypatch.setattr(scheduler.engine, "_submit",
                        lambda execution_id, inputs=None: submitted.append(execution_id))

    response = app.test_client().post(
        "/api/scheduler/hooks/trigger",
        json={"inputs": {"chunk_size": "two", "pytest_args": {"-m": "nightly"}}},
        headers={"X-Scheduler-Token": token},
    )

    assert response.status_code == 400 and submitted == []


def test_an_idempotent_replay_reports_the_existing_execution_state(app, admin, monkeypatch):
    token = create(admin).get_json()["hook_token"]
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: None)
    monkeypatch.setattr("amplify_server.grid_data.get_run",
                        lambda _run: ({"status": "completed", "environment": "SIT", "chunks": {}}, None))
    monkeypatch.setattr(
        scheduler, "public_grid_report_links",
        lambda run_id, user_id, public_url: {
            "report_url": f"{public_url}/shared-report/share-token/report.html",
            "report_download_url": f"{public_url}/shared-report/share-token/download",
            "report_expires_at": 9_999_999_999,
            "report_file": "report.html",
        },
    )
    headers = {"X-Scheduler-Token": token, "Idempotency-Key": "pipeline-build-finished"}
    first = app.test_client().post("/api/scheduler/hooks/trigger", json={}, headers=headers)
    execution_id = first.get_json()["execution_id"]
    conn = get_db_connection()
    conn.execute(
        """UPDATE scheduler_executions
           SET status = 'failed', run_id = 'run-finished', run_status = 'completed',
               outcome = 'failed'
           WHERE id = ?""",
        (execution_id,),
    )
    conn.commit()
    conn.close()

    replay = app.test_client().post("/api/scheduler/hooks/trigger", json={}, headers=headers)

    assert replay.status_code == 200
    payload = replay.get_json()
    content = payload.pop("email")
    assert "SIT" in content["html"] and "Nightly smoke: FAILED" in content["subject"]
    assert payload == {
        "ok": True, "execution_id": execution_id, "status": "failed", "reused": True,
        "run_id": "run-finished", "run_status": "completed", "outcome": "failed",
        "report_status": "ready",
        "email_status": "ready",
        "report_url": "http://localhost/shared-report/share-token/report.html",
        "report_download_url": "http://localhost/shared-report/share-token/download",
        "report_expires_at": 9_999_999_999,
        "report_file": "report.html",
        "status_url": f"http://localhost/api/scheduler/hooks/executions/{execution_id}",
    }


@pytest.mark.parametrize("source", ["pytest", "allure"])
def test_completed_hooks_return_the_copy_email_content_with_results_without_requiring_smtp(app, user, monkeypatch, source):
    created = create(user).get_json()
    token = created["hook_token"]
    owner_id = User.get_by_username("plain").id
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: None)
    monkeypatch.setattr("amplify_server.scheduler_email.load_smtp_config",
                        lambda: {"host": "", "from_email": "", "public_url": "https://example.test"})
    monkeypatch.setattr("amplify_server.server_secrets.load_smtp_config",
                        lambda: {"public_url": "https://example.test"})
    run = {"status": "completed", "environment": "SIT", "passed": 1, "failed": 1, "chunks": {},
           "chunk_details": [{"browser": "chromium", "results": [{"test_results_source": source, "test_results": [
               {"nodeid": "tests/a.py::test_pass", "outcome": "passed"},
               {"nodeid": "tests/a.py::test_fail", "outcome": "failed"},
           ]}]}]}
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda _run: (run, None))
    monkeypatch.setattr(scheduler, "public_grid_report_links", lambda *args: {
        "report_url": "https://example.test/shared-report/token/report.html",
        "report_download_url": "https://example.test/shared-report/token/download",
    })
    headers = {"X-Scheduler-Token": token, "Idempotency-Key": "email-pipeline"}
    client = app.test_client()
    started = client.post("/api/scheduler/hooks/trigger", json={}, headers=headers)
    assert started.status_code == 202 and started.get_json()["email_status"] == "pending"
    assert "email" not in started.get_json() and started.headers["Retry-After"] == "5"
    execution_id = started.get_json()["execution_id"]
    conn = get_db_connection()
    conn.execute(
        """UPDATE scheduler_executions SET status = 'failed', run_id = 'run-email', run_status = 'completed',
           outcome = 'failed', notification_status = 'failed', finished_at = '2026-11-29T12:00:00Z'
           WHERE id = ?""", (execution_id,),
    )
    conn.commit()
    conn.close()
    copied = user.post(f"/api/scheduler/executions/{execution_id}/email-content").get_json()
    polled = client.get(started.get_json()["status_url"], headers=headers)
    replayed = client.post("/api/scheduler/hooks/trigger", json={}, headers=headers)
    for response in (polled, replayed):
        assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
        payload = response.get_json()
        assert payload["email_status"] == "ready" and payload["email"] == copied
        assert "tests/a.py::test_pass | SIT | chromium | Passed" in payload["email"]["body"]
        assert "tests/a.py::test_fail | SIT | chromium | Failed" in payload["email"]["body"]
        assert payload["email"]["html"].startswith("<!doctype html>")
    other_token = create(user, name="Different schedule").get_json()["hook_token"]
    assert client.get(started.get_json()["status_url"],
                      headers={"X-Scheduler-Token": other_token}).status_code == 404
    assert client.get(started.get_json()["status_url"]).status_code == 401
    assert scheduler.failed_email_content(execution_id, owner_id) == copied
    user.post(f"/api/scheduler/jobs/{created['job']['id']}/hook/rotate")
    assert client.get(started.get_json()["status_url"], headers=headers).status_code == 404


def test_hook_emails_wait_for_fallback_results_then_return_the_recovered_table(app, user, monkeypatch):
    token = create(user).get_json()["hook_token"]
    monkeypatch.setattr(scheduler.engine, "_submit", lambda *args, **kwargs: None)
    monkeypatch.setattr(scheduler, "public_grid_report_links", lambda *args: {})
    pending = {"status": "completed", "environment": "SIT", "chunk_details": [{
        "status": "completed", "browser": "chromium", "tests": ["tests/a.py::test_a"],
        "updated_at": scheduler._utc_now().isoformat(), "test_results_pending": True,
    }]}
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda _run: (pending, None))
    client = app.test_client()
    headers = {"X-Scheduler-Token": token}
    started = client.post("/api/scheduler/hooks/trigger", json={}, headers=headers).get_json()
    conn = get_db_connection()
    conn.execute(
        """UPDATE scheduler_executions SET status = 'completed', run_id = 'run-allure',
           run_status = 'completed', outcome = 'passed' WHERE id = ?""",
        (started["execution_id"],),
    )
    conn.commit()
    conn.close()

    response = client.get(started["status_url"], headers=headers)
    assert response.get_json()["email_status"] == "pending"
    assert "email" not in response.get_json() and response.headers["Retry-After"] == "5"

    pending["chunk_details"][0]["updated_at"] = "2000-01-01T00:00:00Z"
    expired = client.get(started["status_url"], headers=headers).get_json()
    assert expired["email_status"] == "ready"
    assert "tests/a.py::test_a | SIT | chromium | Not recorded | Not recorded" in expired["email"]["body"]

    pending["chunk_details"][0].update(test_results_pending=False, results=[{
        "test_results_source": "allure",
        "test_results": [{"nodeid": "tests.a#test_a", "outcome": "passed", "duration": 2}],
    }])
    ready = client.get(started["status_url"], headers=headers).get_json()
    assert ready["email_status"] == "ready"
    assert "tests.a#test_a | SIT | chromium | Passed | 2.000s" in ready["email"]["body"]


def test_hook_email_errors_are_explicit_and_failed_launches_still_have_an_email(app, admin, monkeypatch):
    token = create(admin).get_json()["hook_token"]
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: None)
    monkeypatch.setattr(scheduler, "public_grid_report_links", lambda *args: (_ for _ in ()).throw(
        scheduler.SchedulerReportError("No report available", 404)))
    headers = {"X-Scheduler-Token": token}
    client = app.test_client()
    started = client.post("/api/scheduler/hooks/trigger", json={}, headers=headers).get_json()
    execution_id = started["execution_id"]
    conn = get_db_connection()
    conn.execute(
        """UPDATE scheduler_executions SET status = 'failed', outcome = 'failed', error = 'Grid offline'
           WHERE id = ?""", (execution_id,),
    )
    conn.commit()
    response = client.get(started["status_url"], headers=headers).get_json()
    assert response["email_status"] == "ready" and response["report_status"] == "unavailable"
    assert "Error: Grid offline" in response["email"]["body"]
    conn.execute(
        """UPDATE scheduler_executions SET run_id = 'run-email', run_status = 'completed'
           WHERE id = ?""", (execution_id,),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda _run: (None, "coordinator offline"))
    response = client.get(started["status_url"], headers=headers).get_json()
    assert response["email_status"] == "error" and "email" not in response
    assert "coordinator offline" in response["email_error"]
    monkeypatch.setattr("amplify_server.grid_data.get_run",
                        lambda _run: ({"status": "completed", "environment": "SIT", "chunks": {}}, None))
    response = client.get(started["status_url"], headers=headers).get_json()
    assert response["email_status"] == "ready" and response["report_status"] == "pending"
    assert "not included" in response["email"]["warning"]
    assert "View report:" not in response["email"]["body"]


def test_a_hook_execution_can_be_polled_by_id_with_the_same_token(app, admin, monkeypatch):
    token = create(admin).get_json()["hook_token"]
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: None)
    monkeypatch.setattr("amplify_server.grid_data.get_run",
                        lambda _run: ({"status": "completed", "environment": "SIT", "chunks": {}}, None))
    headers = {"X-Scheduler-Token": token, "Idempotency-Key": "pipeline-status-poll"}
    started = app.test_client().post("/api/scheduler/hooks/trigger", json={}, headers=headers)
    execution_id = started.get_json()["execution_id"]
    conn = get_db_connection()
    conn.execute(
        """UPDATE scheduler_executions
           SET status = 'completed', run_id = 'run-ready', run_status = 'completed',
               outcome = 'passed'
           WHERE id = ?""",
        (execution_id,),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        scheduler, "public_grid_report_links",
        lambda run_id, user_id, public_url: {
            "report_url": f"{public_url}/shared-report/{run_id}/report.html",
            "report_download_url": f"{public_url}/shared-report/{run_id}/download",
            "report_expires_at": 1_999_999_999,
            "report_file": "report.html",
        },
    )

    response = app.test_client().get(
        f"/api/scheduler/hooks/executions/{execution_id}",
        headers={"X-Scheduler-Token": token},
    )

    assert response.status_code == 200
    assert response.get_json()["execution_id"] == execution_id
    assert response.get_json()["report_status"] == "ready"
    assert response.get_json()["email_status"] == "ready"
    assert "Nightly smoke: PASSED" in response.get_json()["email"]["subject"]
    assert response.get_json()["report_url"].endswith("/shared-report/run-ready/report.html")
    assert app.test_client().get(
        f"/api/scheduler/hooks/executions/{execution_id}",
        headers={"X-Scheduler-Token": "wrong"},
    ).status_code == 401
    assert app.test_client().get(
        f"/api/scheduler/hooks/executions/{execution_id}"
    ).status_code == 401
    assert app.test_client().get(
        f"/api/scheduler/hooks/executions/{execution_id}",
        headers={"X-Scheduler-Token": "x" * 43},
    ).status_code == 404


def test_a_completed_hook_waits_briefly_when_the_report_is_not_ready(app, admin, monkeypatch):
    token = create(admin).get_json()["hook_token"]
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: None)
    headers = {"X-Scheduler-Token": token, "Idempotency-Key": "pipeline-report-pending"}
    started = app.test_client().post("/api/scheduler/hooks/trigger", json={}, headers=headers)
    execution_id = started.get_json()["execution_id"]
    conn = get_db_connection()
    conn.execute(
        """UPDATE scheduler_executions
           SET status = 'completed', run_id = 'run-pending', run_status = 'completed',
               outcome = 'passed'
           WHERE id = ?""",
        (execution_id,),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        scheduler, "public_grid_report_links",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            scheduler.SchedulerReportError("Report data is still arriving", 404)
        ),
    )

    response = app.test_client().get(
        f"/api/scheduler/hooks/executions/{execution_id}",
        headers={"X-Scheduler-Token": token},
    )

    assert response.status_code == 200
    assert response.get_json()["report_status"] == "pending"
    assert response.headers["Retry-After"] == "5"


def test_rotating_a_hook_invalidates_the_old_token(admin, app, monkeypatch):
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: None)
    first = create(admin).get_json()
    old = first["hook_token"]
    rotated = admin.post(f"/api/scheduler/jobs/{first['job']['id']}/hook/rotate").get_json()
    new = rotated["hook_token"]

    assert old != new
    endpoint = "/api/scheduler/hooks/trigger"
    assert app.test_client().post(
        endpoint, json={}, headers={"X-Scheduler-Token": old}
    ).status_code == 404
    assert app.test_client().post(
        endpoint, json={}, headers={"X-Scheduler-Token": new}
    ).status_code == 202


def test_two_schedules_due_at_the_same_minute_are_claimed_independently(admin, monkeypatch, data_dir):
    body = job_body(
        calendar={"enabled": True, "timezone": "UTC", "weekdays": [0], "times": ["09:15"]},
        hook={"enabled": False, "allowed_inputs": []},
    )
    assert create(admin, **body).status_code == 201
    second = {**body, "name": "Second lane"}
    assert admin.post("/api/scheduler/jobs", json=second).status_code == 201
    conn = get_db_connection()
    conn.execute("UPDATE scheduler_jobs SET created_at = '2000-01-01 00:00:00'")
    conn.commit()
    conn.close()
    submitted = []
    monkeypatch.setattr(scheduler.engine, "_submit", lambda execution_id, inputs=None: submitted.append(execution_id))
    now = datetime(2026, 1, 5, 9, 15, 5, tzinfo=timezone.utc)  # Monday

    claimed = scheduler.engine.poll_calendar(now)

    assert len(claimed) == 2 and set(submitted) == set(claimed)
    assert scheduler.engine.poll_calendar(now) == []                # atomic trigger-key claim prevents duplicates


def test_execution_uses_the_shared_grid_launcher_and_persists_the_result(admin, monkeypatch):
    job = create(admin).get_json()["job"]
    conn = get_db_connection()
    execution_id = "execution-1"
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status)
           VALUES (?, ?, 1, 'manual', 'manual:test', 'queued')""",
        (execution_id, job["id"]),
    )
    conn.commit()
    conn.close()
    seen = []
    monkeypatch.setattr(grid, "start_run_for_user",
                        lambda config, user: (seen.append((config, user.id)) or
                                               {"run_id": "run-scheduled"}, 200))

    scheduler.engine.execute(execution_id, {"browsers": ["firefox"]})

    assert seen[0][0]["browsers"] == ["firefox"] and seen[0][1] == 1
    history = admin.get("/api/scheduler/executions").get_json()["executions"]
    assert history[0]["status"] == "running" and history[0]["run_id"] == "run-scheduled"
    assert history[0]["finished_at"] is None


def test_a_finished_grid_run_updates_the_execution_and_sends_email(admin, monkeypatch):
    body = job_body(notifications={
        "email": {"enabled": True, "recipients": ["qa@example.com"], "on": "always"},
    })
    job = create(admin, **body).get_json()["job"]
    execution_id = "execution-email"
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status, started_at)
           VALUES (?, ?, 1, 'manual', 'manual:email', 'running', 'run-email', 'running', CURRENT_TIMESTAMP)""",
        (execution_id, job["id"]),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda run_id: ({
        "status": "completed", "outcome": "failed", "passed": 4, "failed": 1, "skipped": 0,
        "chunks": {"total": 1, "completed": 1},
        "chunk_details": [{"status": "completed", "has_allure": True}], "run_id": run_id,
    }, None))
    monkeypatch.setattr(scheduler, "_shared_report_urls_enabled", lambda: True)
    submitted = []
    monkeypatch.setattr(scheduler.engine, "_submit_notification", lambda eid: submitted.append(eid))

    assert scheduler.engine.poll_completions() == [execution_id]

    item = admin.get("/api/scheduler/executions").get_json()["executions"][0]
    assert item["status"] == "failed" and item["run_status"] == "completed"
    assert item["outcome"] == "failed" and item["notification_status"] == "pending"
    assert submitted == [execution_id]


@pytest.mark.parametrize("mode,outcome,notify", [
    ("always", "passed", True),
    ("always", "failed", True),
    ("success", "passed", True),
    ("success", "failed", False),
    ("failure", "failed", True),
    ("failure", "passed", False),
])
def test_notification_mode_matches_the_grid_outcome(admin, monkeypatch, mode, outcome, notify):
    body = job_body(notifications={
        "email": {"enabled": True, "recipients": ["qa@example.com"], "on": mode},
    })
    job = create(admin, **body).get_json()["job"]
    execution_id = f"execution-{mode}-{outcome}"
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status)
           VALUES (?, ?, 1, 'manual', ?, 'running', 'run-x', 'running')""",
        (execution_id, job["id"], execution_id),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda run_id: ({
        "status": "completed", "outcome": outcome, "chunks": {},
        "chunk_details": [{"status": "completed", "has_allure": True}], "run_id": run_id,
    }, None))
    sent = []
    monkeypatch.setattr(scheduler.engine, "_submit_notification", lambda eid: sent.append(eid))

    scheduler.engine.poll_completions()

    item = admin.get("/api/scheduler/executions?limit=200").get_json()["executions"]
    item = next(row for row in item if row["id"] == execution_id)
    expected = "pending" if notify else "not_requested"
    assert item["notification_status"] == expected and (sent == [execution_id]) is notify


def test_email_send_records_success_or_failure_without_changing_run_result(admin, monkeypatch):
    body = job_body(notifications={
        "email": {"enabled": True, "recipients": ["qa@example.com"], "on": "always"},
    })
    job = create(admin, **body).get_json()["job"]
    execution_id = "execution-notify"
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status, outcome,
            notification_status, finished_at)
           VALUES (?, ?, 1, 'manual', 'manual:notify', 'completed', 'run-notify', 'completed',
                   'passed', 'sending', CURRENT_TIMESTAMP)""",
        (execution_id, job["id"]),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda run_id: ({
        "status": "completed", "outcome": "passed", "chunks": {},
        "chunk_details": [{"status": "completed", "has_allure": True}], "run_id": run_id,
    }, None))
    sent = []
    monkeypatch.setattr(scheduler, "send_completion",
                        lambda job_def, execution, detail, recipients: sent.append(
                            (job_def["name"], execution["id"], detail["status"], recipients)
                        ))

    scheduler.engine._send_notification(execution_id)

    item = next(row for row in admin.get("/api/scheduler/executions").get_json()["executions"]
                if row["id"] == execution_id)
    assert sent == [("Nightly smoke", execution_id, "completed", ["qa@example.com"])]
    assert item["status"] == "completed" and item["notification_status"] == "sent"
    assert item["notification_error"] is None and item["notified_at"]


def test_scheduler_email_includes_public_report_links(admin, monkeypatch, tmp_path):
    body = job_body(notifications={
        "email": {"enabled": True, "recipients": ["qa@example.com"], "on": "always"},
    })
    job = create(admin, **body).get_json()["job"]
    execution_id = "execution-report-link"
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status, outcome,
            notification_status, finished_at)
           VALUES (?, ?, 1, 'manual', 'manual:report-link', 'completed', 'run-report-link',
                   'completed', 'passed', 'sending', CURRENT_TIMESTAMP)""",
        (execution_id, job["id"]),
    )
    conn.commit()
    conn.close()
    report = tmp_path / "report.html"
    report.write_text("<html>report</html>")
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda run_id: ({
        "status": "completed", "outcome": "passed", "chunks": {}, "run_id": run_id,
    }, None))
    monkeypatch.setattr("amplify_server.grid_reports.fetch_report", lambda run_id: report)
    monkeypatch.setattr("amplify_server.report_viewer.create_share",
                        lambda path, user_id: {"token": "opaque-share-token", "entry": "report.html",
                                               "expires_at": 9_999_999_999})
    monkeypatch.setattr("amplify_server.server_secrets.load_smtp_config",
                        lambda: {"public_url": "https://amplify.example.com"})
    sent = []
    monkeypatch.setattr(scheduler, "send_completion",
                        lambda _job, execution, _detail, _recipients: sent.append(execution))

    scheduler.engine._send_notification(execution_id)

    assert sent[0]["report_url"] == (
        "https://amplify.example.com/shared-report/opaque-share-token/report.html"
    )
    assert sent[0]["download_url"] == (
        "https://amplify.example.com/shared-report/opaque-share-token/download"
    )


@pytest.mark.parametrize("shared_urls, pending_results", [(True, False), (False, True), (True, True)])
def test_completion_waits_briefly_for_allure_before_queuing_email(admin, monkeypatch, shared_urls, pending_results):
    job = create(admin, notifications={
        "email": {"enabled": True, "recipients": ["qa@example.com"], "on": "always"},
    }).get_json()["job"]
    execution_id = "execution-wait-allure"
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status)
           VALUES (?, ?, 1, 'manual', 'manual:wait-allure', 'running', 'run-wait', 'running')""",
        (execution_id, job["id"]),
    )
    conn.commit()
    conn.close()
    detail = {
        "status": "completed", "outcome": "passed", "chunks": {},
        "chunk_details": [{"status": "completed", "has_allure": False,
                           "test_results_pending": pending_results,
                           "updated_at": scheduler._utc_now().isoformat()}], "run_id": "run-wait",
    }
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda run_id: (detail, None))
    monkeypatch.setattr(scheduler, "_shared_report_urls_enabled", lambda: shared_urls)
    submitted = []
    monkeypatch.setattr(scheduler.engine, "_submit_notification", lambda eid, **kwargs: submitted.append(eid))

    assert scheduler.engine.poll_completions() == [execution_id]
    item = next(row for row in admin.get("/api/scheduler/executions").get_json()["executions"]
                if row["id"] == execution_id)
    assert item["status"] == "completed" and item["notification_status"] == "waiting_report"
    assert submitted == []
    assert scheduler.engine.poll_notifications() == [] and submitted == []
    detail["chunk_details"][0].update(has_allure=True, test_results_pending=False)
    assert scheduler.engine.poll_notifications() == [execution_id]
    assert submitted == [execution_id]


def test_email_delivery_failure_is_persisted_separately_from_the_test_result(admin, monkeypatch):
    body = job_body(notifications={
        "email": {"enabled": True, "recipients": ["qa@example.com"], "on": "always"},
    })
    job = create(admin, **body).get_json()["job"]
    conn = get_db_connection()
    execution_id = "execution-smtp-error"
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status, outcome,
            notification_status, finished_at)
           VALUES (?, ?, 1, 'manual', 'manual:smtp-error', 'completed', 'run-smtp-error',
                   'completed', 'passed', 'sending', CURRENT_TIMESTAMP)""",
        (execution_id, job["id"]),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr("amplify_server.grid_data.get_run",
                        lambda run_id: ({"status": "completed", "outcome": "passed", "run_id": run_id}, None))
    from amplify_server.scheduler_email import SchedulerEmailError
    monkeypatch.setattr(scheduler, "send_completion",
                        lambda *args: (_ for _ in ()).throw(SchedulerEmailError("SMTP refused")))

    scheduler.engine._send_notification(execution_id)

    item = next(row for row in admin.get("/api/scheduler/executions").get_json()["executions"]
                if row["id"] == execution_id)
    assert item["status"] == "completed" and item["outcome"] == "passed"
    assert item["notification_status"] == "failed" and item["notification_error"] == "SMTP refused"


def test_only_the_owner_can_reconstruct_failed_email_content_even_without_smtp(app, admin, user, monkeypatch):
    job = create(user, notifications={
        "email": {"enabled": True, "recipients": ["private@example.com"], "on": "always",
                  "report_name": "Regression"},
    }).get_json()["job"]
    owner_id = User.get_by_username("plain").id
    conn = get_db_connection()
    for execution_id, state, run_id in (
        ("failed-email", "failed", "run-copy"),
        ("sent-email", "sent", "run-copy"),
        ("not-started", "failed", None),
    ):
        conn.execute(
            """INSERT INTO scheduler_executions
               (id, job_id, user_id, trigger_type, trigger_key, status, run_id, outcome, error,
                notification_status)
               VALUES (?, ?, ?, 'manual', ?, 'failed', ?, 'failed', 'launch failure', ?)""",
            (execution_id, job["id"], owner_id, f"manual:{execution_id}", run_id, state),
        )
    conn.commit()
    conn.close()
    monkeypatch.setattr("amplify_server.scheduler_email.load_smtp_config",
                        lambda: {"host": "", "from_email": "", "public_url": "https://example.test"})
    monkeypatch.setattr("amplify_server.server_secrets.load_smtp_config",
                        lambda: {"public_url": "https://example.test"})
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda _run: ({
        "status": "completed", "environment": "<qa>", "passed": 3,
        "tests": ["tests/<script>.py"], "chunks": {},
    }, None))
    links = []
    def share(run_id, user_id, url):
        links.append((run_id, user_id, url))
        return {"report_url": "https://example.test/shared-report/token/report.html",
                "report_download_url": "https://example.test/shared-report/token/download"}
    monkeypatch.setattr(scheduler, "public_grid_report_links", share)
    endpoint = "/api/scheduler/executions/failed-email/email-content"
    assert app.test_client().post(endpoint).status_code == 401
    assert admin.post(endpoint).status_code == 404
    assert user.post("/api/scheduler/executions/sent-email/email-content").status_code == 404
    assert links == []
    response = user.post(endpoint)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    content = response.get_json()
    assert "Regression: FAILED" in content["subject"]
    assert "Environment: <qa>" in content["body"] and "Passed: 3" in content["body"]
    assert "tests/<script>.py" in content["body"] and "View report: https://example.test/" in content["body"]
    assert "&lt;qa&gt;" in content["html"] and "tests/&lt;script&gt;.py" in content["html"]
    assert "<script>" not in content["html"] and "View report" in content["html"]
    assert links == [("run-copy", owner_id, "https://example.test")]
    assert content["warning"] == ""
    not_started = user.post("/api/scheduler/executions/not-started/email-content").get_json()
    assert "Grid run: not started" in not_started["body"] and "Error: launch failure" in not_started["body"]


def test_reconstructing_failed_email_reports_unavailable_grid_data_and_report_links(admin, monkeypatch):
    job = create(admin).get_json()["job"]
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, notification_status)
           VALUES ('copy-error', ?, 1, 'manual', 'manual:copy-error', 'completed', 'run-copy', 'failed')""",
        (job["id"],),
    )
    conn.commit()
    conn.close()
    endpoint = "/api/scheduler/executions/copy-error/email-content"
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda _run: (None, "offline"))
    response = admin.post(endpoint)
    assert response.status_code == 502 and "offline" in response.get_json()["error"]
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda _run: ({"chunks": {}}, None))
    monkeypatch.setattr("amplify_server.server_secrets.load_smtp_config",
                        lambda: {"public_url": "https://example.test"})
    def fail_share(*_args):
        raise scheduler.SchedulerReportError("not ready", 404)
    monkeypatch.setattr(scheduler, "public_grid_report_links", fail_share)
    response = admin.post(endpoint)
    assert response.status_code == 200
    assert "not included" in response.get_json()["warning"]
    assert "View report:" not in response.get_json()["body"]


def test_pending_notifications_are_claimed_only_once(admin, monkeypatch):
    job = create(admin).get_json()["job"]
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, notification_status, finished_at)
           VALUES ('execution-pending', ?, 1, 'manual', 'manual:pending', 'completed',
                   'pending', CURRENT_TIMESTAMP)""",
        (job["id"],),
    )
    conn.commit()
    conn.close()
    sent = []
    monkeypatch.setattr(scheduler.engine, "_submit_notification",
                        lambda execution_id, already_claimed=False: sent.append(
                            (execution_id, already_claimed)
                        ))

    assert scheduler.engine.poll_notifications() == ["execution-pending"]
    assert scheduler.engine.poll_notifications() == []
    assert sent == [("execution-pending", True)]


def test_waiting_notification_is_released_when_allure_arrives(admin, monkeypatch):
    job = create(admin).get_json()["job"]
    execution_id = "execution-waiting-ready"
    conn = get_db_connection()
    conn.execute(
        """INSERT INTO scheduler_executions
           (id, job_id, user_id, trigger_type, trigger_key, status, run_id, run_status,
            notification_status, finished_at)
           VALUES (?, ?, 1, 'manual', 'manual:waiting-ready', 'completed', 'run-ready',
                   'completed', 'waiting_report', CURRENT_TIMESTAMP)""",
        (execution_id, job["id"]),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr("amplify_server.grid_data.get_run", lambda run_id: ({
        "status": "completed",
        "chunk_details": [{"status": "completed", "has_allure": True}],
    }, None))
    sent = []
    monkeypatch.setattr(scheduler.engine, "_submit_notification",
                        lambda execution_id, already_claimed=False: sent.append((execution_id, already_claimed)))

    assert scheduler.engine.poll_notifications() == [execution_id]
    assert sent == [(execution_id, True)]


@pytest.mark.parametrize("notification,valid", [
    ({"enabled": True, "recipients": [], "on": "always"}, False),
    ({"enabled": True, "recipients": ["bad"], "on": "always"}, False),
    ({"enabled": True, "recipients": ["qa@example.com"], "on": "sometimes"}, False),
    ({"enabled": False, "recipients": [], "on": "always", "report_name": "Retail regression report"}, True),
    ({"enabled": False, "recipients": [], "on": "always", "report_name": "x" * 101}, False),
    ({"enabled": False, "recipients": [], "on": "always", "report_name": "bad\nheader"}, False),
    ({"enabled": False, "recipients": [], "on": "failure"}, True),
])
def test_notification_configuration_is_validated(admin, notification, valid):
    response = create(admin, notifications={"email": notification})
    assert (response.status_code == 201) is valid


def test_the_email_report_title_is_persisted_and_defaults_to_blank(admin):
    custom = create(admin, notifications={
        "email": {"enabled": True, "recipients": ["qa@example.com"], "on": "always",
                  "report_name": "Retail regression report"},
    }).get_json()["job"]
    plain = create(admin, name="Second schedule").get_json()["job"]

    assert custom["notifications"]["email"]["report_name"] == "Retail regression report"
    assert plain["notifications"]["email"]["report_name"] == ""


def test_background_grid_errors_are_plain_data_without_a_flask_context(data_dir, monkeypatch):
    user = User.create("scheduler-user", "secret123")
    monkeypatch.setattr(grid, "_coordinator_url", lambda: "http://coordinator:8000")
    monkeypatch.setattr(grid, "coordinator_request",
                        lambda *args, **kwargs: ({"error": "Coordinator unavailable"}, 502))

    answer, status = grid.start_run_for_user(job_body()["config"], user)

    assert status == 502 and "Could not check" in answer["error"]
