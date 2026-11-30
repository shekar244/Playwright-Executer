"""SMTP composition and recipient validation for Scheduler completion emails."""
import pytest

from amplify_server import scheduler_email as email


def message_config(monkeypatch):
    config = {
        "host": "smtp.example.com", "port": 587, "username": "mailer", "password": "secret",
        "from_email": "qa@example.com", "from_name": "QA Automation", "security": "starttls",
        "timeout": 20, "public_url": "https://amplify.example.com",
    }
    monkeypatch.setattr(email, "load_smtp_config", lambda: dict(config))
    monkeypatch.setattr(email, "load_branding",
                        lambda: {"project_name": "Amplify QEA Grid", "has_logo": False})
    monkeypatch.setattr(email, "logo_details", lambda: (None, None))
    return config


def test_the_completion_message_contains_run_status_totals_and_public_link(monkeypatch):
    message_config(monkeypatch)
    job = {"name": "Weekday smoke"}
    execution = {
        "run_id": "run-123", "status": "failed", "run_status": "completed",
        "outcome": "failed", "error": None,
        "report_url": "https://amplify.example.com/shared-report/token/report.html",
        "download_url": "https://amplify.example.com/shared-report/token/download",
    }
    run = {
        "status": "completed", "outcome": "failed", "environment": "qa3",
        "browsers": ["chromium", "firefox"], "tests": ["tests/test_login.py::test_login"],
        "passed": 8, "failed": 2, "skipped": 1, "chunks": {"completed": 3, "total": 3},
        "chunk_details": [{
            "browser": "chromium",
            "results": [{"test_results": [
                {"nodeid": "tests/test_login.py::test_login", "outcome": "passed"},
                {"nodeid": "tests/test_checkout.py::test_checkout", "outcome": "failed"},
            ]}],
        }],
    }

    message = email.completion_message(job, execution, run, ["one@example.com", "two@example.com"])

    body = message.get_body(preferencelist=("plain",)).get_content()
    assert message["Subject"] == "[Amplify QEA Grid Scheduler] Weekday smoke: FAILED"
    assert "run-123" in body and "Passed: 8" in body and "Failed: 2" in body
    assert "Environment: qa3" in body and "Browser(s): chromium, firefox" in body
    assert "Test case results (2):" in body and "Test cases (" not in body
    assert "https://amplify.example.com/" in body
    assert "View report: https://amplify.example.com/shared-report/token/report.html" in body
    assert "Download report: https://amplify.example.com/shared-report/token/download" in body
    assert message["To"] == "one@example.com, two@example.com"
    html = message.get_body(preferencelist=("html",)).get_content()
    assert '<td style="padding:0 5px;">' in html
    assert ">View report<" not in html
    assert "View report" in html and "Download ZIP" in html
    assert "<h1" in html and ">Weekday smoke</h1>" in html
    assert "https://amplify.example.com/shared-report/token/report.html" in html
    assert "PASSED" not in html
    assert "FAILED" in html
    assert "qa3" in html and "chromium, firefox" in html
    assert "tests/test_login.py::test_login" in html
    assert "Test cases <span" not in html
    assert html.count("tests/test_checkout.py::test_checkout") == 1
    assert 'aria-label="Test case results"' in html
    assert "<th scope=\"col\"" in html and ">Environment</th>" in html and ">Status</th>" in html
    assert "tests/test_login.py::test_login | qa3 | chromium | Passed" in body
    assert "tests/test_checkout.py::test_checkout | qa3 | chromium | Failed" in body
    assert "Report links are read-only and expire after seven days." in html


def test_email_report_title_is_configurable_per_schedule(monkeypatch):
    message_config(monkeypatch)
    job = {
        "name": "Nightly smoke",
        "notifications": {"email": {"report_name": "Retail regression report"}},
    }

    message = email.completion_message(
        job, {"run_id": "r1", "outcome": "passed"},
        {"status": "completed", "environment": "prod", "browsers": ["webkit"], "tests": ["tests/a.py::test_a"],
         "chunks": {}}, ["one@example.com"],
    )

    assert message["Subject"] == "[Amplify QEA Grid Scheduler] Retail regression report: PASSED"
    plain = message.get_body(preferencelist=("plain",)).get_content()
    html = message.get_body(preferencelist=("html",)).get_content()
    assert "Report: Retail regression report" in plain and "Schedule: Nightly smoke" in plain
    assert ">Retail regression report</h1>" in html
    assert "tests/a.py::test_a" in html


def test_html_completion_message_escapes_user_and_untrusted_run_text(monkeypatch):
    message_config(monkeypatch)
    job = {"name": "<Weekend & Smoke>"}
    execution = {
        "run_id": "</td><script>alert(1)</script>",
        "outcome": "failed",
        "finished_at": "not-a-date",
        "error": "<img src=x onerror=alert(1)>",
        "report_url": "javascript:alert(1)",
    }
    run = {
        "status": "</td><b>bad</b>", "environment": "<script>env</script>",
        "browsers": ["<img src=x>"], "tests": ["<b>tests/a.py</b>"],
        "passed": {"hostile": True}, "failed": "9", "skipped": float("nan"),
        "chunks": {"completed": [], "total": -3},
    }

    message = email.completion_message(job, execution, run, ["one@example.com"])
    html = message.get_body(preferencelist=("html",)).get_content()

    assert "&lt;Weekend &amp; Smoke&gt;" in html
    assert "&lt;/td&gt;&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "<script>" not in html and "<img src=x" not in html
    assert "javascript:" not in html
    assert "&lt;script&gt;env&lt;/script&gt;" in html
    assert "&lt;img src=x&gt;" in html
    assert "&lt;b&gt;tests/a.py&lt;/b&gt;" in html
    assert ">9</td>" in html and ">0</td>" in html
    assert "Pass rate" in html
    assert "Not recorded" in html


def test_html_completion_message_bounds_large_test_lists(monkeypatch):
    message_config(monkeypatch)
    tests = [f"tests/example.py::test_case_{index:03d}" for index in range(email.MAX_EMAIL_TEST_CASES + 7)]

    message = email.completion_message(
        {"name": "Large suite"}, {"outcome": "passed", "run_id": "r2"},
        {"tests": tests, "chunks": {}}, ["one@example.com"],
    )
    html = message.get_body(preferencelist=("html",)).get_content()
    plain = message.get_body(preferencelist=("plain",)).get_content()

    assert "Test case results" in html and f"({len(tests)})" in html
    assert f"Showing the first {email.MAX_EMAIL_TEST_CASES} of {len(tests)} test results." in html
    assert tests[email.MAX_EMAIL_TEST_CASES - 1] in html
    assert tests[email.MAX_EMAIL_TEST_CASES] not in html
    assert "open the report for the complete list." in plain.lower()


def test_email_result_rows_keep_browser_outcomes_separate_and_do_not_infer_missing_statuses(monkeypatch):
    message_config(monkeypatch)
    nodeid = "tests/a.py::test_a"
    run = {
        "status": "completed", "environment": "<SIT>", "passed": 1, "failed": 1,
        "chunk_details": [
            {"browser": "chromium", "results": [{"test_results": [
                {"nodeid": nodeid, "outcome": "passed"},
                {"nodeid": "tests/a.py::test_skipped", "outcome": "skipped"},
                {"nodeid": "tests/<script>.py", "outcome": "<img src=x>"},
                None,
            ]}, "invalid"]},
            {"browser": "firefox", "results": [{"test_results": [
                {"nodeid": nodeid, "outcome": "failed"},
                {"nodeid": "tests/a.py::test_error", "outcome": "error"},
            ]}]},
            {"results": "invalid"},
            None,
        ],
    }
    message = email.completion_message(
        {"name": "Smoke"}, {"outcome": "failed"}, run, [], copy_only=True,
    )
    body = message.get_body(preferencelist=("plain",)).get_content()
    html = email.clipboard_html(message)
    assert f"{nodeid} | <SIT> | chromium | Passed" in body
    assert f"{nodeid} | <SIT> | firefox | Failed" in body
    assert "test_skipped | <SIT> | chromium | Skipped" in body
    assert "test_error | <SIT> | firefox | Error" in body
    assert "tests/<script>.py | <SIT> | chromium | Not recorded" in body
    assert "Test case results (5)" in html and "Test cases (" not in body
    assert "<script>" not in html and "<img src=x>" not in html
    assert "&lt;SIT&gt;" in html and "tests/&lt;script&gt;.py" in html


def test_email_result_tables_are_bounded_independently_of_unique_test_names(monkeypatch):
    message_config(monkeypatch)
    results = [{"nodeid": "tests/a.py::test_a", "outcome": "passed"}] * (email.MAX_EMAIL_TEST_CASES + 1)
    message = email.completion_message(
        {"name": "Smoke"}, {"outcome": "passed"},
        {"environment": "SIT", "chunk_details": [{"browser": "chromium", "results": [{"test_results": results}]}]},
        [], copy_only=True,
    )
    html = email.clipboard_html(message)
    assert "Test case results (201)" in html
    assert "Showing the first 200 of 201 test results." in html
    result_table = html.split('aria-label="Test case results"', 1)[1].split("</table>", 1)[0]
    assert result_table.count(">Passed</td>") == email.MAX_EMAIL_TEST_CASES


def test_email_tables_show_allure_fallbacks_and_keep_unreported_browser_rows(monkeypatch):
    message_config(monkeypatch)
    nodeid = "tests/a.py::test_a"
    message = email.completion_message(
        {"name": "Smoke"}, {"outcome": "failed"},
        {"environment": "SIT", "chunk_details": [
            {"browser": "chromium", "tests": [nodeid], "results": [{
                "test_results_source": "allure",
                "test_results": [{"nodeid": "tests.a#<script>test_a</script>",
                                  "outcome": "failed", "duration": 1.25}],
            }]},
            {"browser": "firefox", "tests": [nodeid], "results": []},
        ]}, [], copy_only=True,
    )

    plain = message.get_body(preferencelist=("plain",)).get_content()
    html = email.clipboard_html(message)
    assert "Test case results (2)" in plain
    assert "tests.a#<script>test_a</script> | SIT | chromium | Failed | 1.250s" in plain
    assert f"{nodeid} | SIT | firefox | Not recorded | Not recorded" in plain
    assert email.ALLURE_RESULT_NOTE in plain and email.ALLURE_RESULT_NOTE in html
    assert "<script>" not in html and "&lt;script&gt;test_a&lt;/script&gt;" in html
    assert "background:#fef2f2; color:#b91c1c;" in html


@pytest.mark.parametrize("duration, expected", [
    (1.234, "1.234s"), (0, "0.000s"), (None, "Not recorded"), (-1, "Not recorded"),
    (True, "Not recorded"), ("1.2", "Not recorded"), (float("nan"), "Not recorded"),
    (float("inf"), "Not recorded"), ("<script>alert(1)</script>", "Not recorded"),
])
def test_email_tables_show_reported_duration_without_inventing_missing_or_invalid_times(monkeypatch, duration, expected):
    message_config(monkeypatch)
    message = email.completion_message(
        {"name": "Smoke"}, {"outcome": "passed"},
        {"environment": "SIT", "chunk_details": [{"browser": "chromium", "results": [{"test_results": [
            {"nodeid": "tests/a.py::test_a", "outcome": "passed", "duration": duration},
        ]}]}]}, [], copy_only=True,
    )
    html = email.clipboard_html(message)
    plain = message.get_body(preferencelist=("plain",)).get_content()
    assert ">Duration</th>" in html and f">{expected}</td>" in html
    assert f"tests/a.py::test_a | SIT | chromium | Passed | {expected}" in plain
    assert "<script>" not in html and "NaN" not in html and "Infinity" not in html


def test_completion_email_embeds_the_configured_logo_and_brand_name(monkeypatch, tmp_path):
    message_config(monkeypatch)
    logo = tmp_path / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\nlogo")
    monkeypatch.setattr(email, "load_branding",
                        lambda: {"project_name": "Retail QA", "has_logo": True})
    monkeypatch.setattr(email, "logo_details", lambda: (logo, "image/png"))

    message = email.completion_message(
        {"name": "Nightly"}, {"outcome": "passed", "run_id": "r3"},
        {"status": "completed", "chunks": {}}, ["one@example.com"],
    )

    assert message["Subject"] == "[Retail QA Scheduler] Nightly: PASSED"
    assert "Open Retail QA: https://amplify.example.com/" in (
        message.get_body(preferencelist=("plain",)).get_content()
    )
    html = message.get_body(preferencelist=("html",)).get_content()
    assert "Retail QA Scheduler" in html
    assert 'src="cid:amplify-brand-logo"' in html
    assert "This is an automated message from Retail QA." in html
    assert any(
        part.get_content_type() == "image/png"
        and part.get_content_disposition() == "inline"
        for part in message.walk()
    )


@pytest.mark.parametrize("values, why", [
    ("not-a-list", "list"),
    (["bad"], "Invalid"),
    (["one@example.com\nBcc: victim@example.com"], "Invalid"),
    ([f"user{i}@example.com" for i in range(51)], "50"),
])
def test_invalid_recipient_lists_are_refused(values, why):
    with pytest.raises(ValueError, match=why):
        email.normalize_recipients(values)


def test_recipient_lists_are_trimmed_deduplicated_and_preserve_order():
    assert email.normalize_recipients(
        [" one@example.com ", "ONE@example.com", "two@example.com"]
    ) == ["one@example.com", "two@example.com"]


def test_smtp_without_a_host_fails_explicitly(monkeypatch):
    monkeypatch.setattr(email, "load_smtp_config",
                        lambda: {"host": "", "from_email": "qa@example.com"})
    with pytest.raises(email.SchedulerEmailError, match="not configured"):
        email.completion_message({"name": "Nightly"}, {}, {}, ["one@example.com"])


def test_plain_text_can_be_reconstructed_when_smtp_is_not_configured(monkeypatch):
    monkeypatch.setattr(email, "load_smtp_config", lambda: {"host": "", "from_email": ""})
    message = email.completion_message(
        {"name": "Nightly"}, {"outcome": "failed", "error": "Grid offline"}, {}, [], copy_only=True,
    )
    assert "Nightly: FAILED" in message["Subject"]
    assert "Error: Grid offline" in message.get_body(preferencelist=("plain",)).get_content()
    assert "Grid offline" in message.get_body(preferencelist=("html",)).get_content()


def test_copied_email_uses_the_same_html_layout_with_an_embedded_logo(monkeypatch, tmp_path):
    message_config(monkeypatch)
    logo = tmp_path / "logo.png"
    logo.write_bytes(b"logo bytes")
    monkeypatch.setattr(email, "logo_details", lambda: (logo, "image/png"))
    job = {"name": "Nightly"}
    execution = {"outcome": "failed", "run_id": "r3"}
    run = {"status": "completed", "passed": 3, "chunks": {}}
    sent = email.completion_message(job, execution, run, ["qa@example.com"])
    copied = email.completion_message(job, execution, run, [], copy_only=True)
    sent_html = sent.get_body(preferencelist=("html",)).get_content()
    copied_html = email.clipboard_html(copied)
    assert copied_html == sent_html.replace(
        "cid:amplify-brand-logo", "data:image/png;base64,bG9nbyBieXRlcw=="
    )
    assert copied.get_body(preferencelist=("plain",)).get_content() == (
        sent.get_body(preferencelist=("plain",)).get_content()
    )


def test_delivery_uses_starttls_and_auth(monkeypatch):
    message_config(monkeypatch)
    calls = []

    class SMTP:
        def __init__(self, host, port, timeout):
            calls.append(("connect", host, port, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def ehlo(self):
            calls.append(("ehlo",))

        def starttls(self, context):
            calls.append(("starttls", context is not None))

        def login(self, username, password):
            calls.append(("login", username, password))

        def send_message(self, message):
            calls.append(("send", message["Subject"]))

    monkeypatch.setattr(email.smtplib, "SMTP", SMTP)
    message = email.completion_message(
        {"name": "Smoke"}, {"outcome": "passed", "run_id": "r1"},
        {"outcome": "passed", "status": "completed", "chunks": {}}, ["one@example.com"],
    )

    email.send_message(message)

    assert ("connect", "smtp.example.com", 587, 20) in calls
    assert ("starttls", True) in calls
    assert ("login", "mailer", "secret") in calls
    assert any(call[0] == "send" for call in calls)
