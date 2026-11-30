"""SMTP delivery for Scheduler completion notifications."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from html import escape
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import parseaddr
from urllib.parse import urlsplit

from amplify_server import payload_coerce as pc
from amplify_server.branding import load_branding, logo_details
from amplify_server.server_secrets import load_smtp_config

EMAIL = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")
MAX_EMAIL_TEST_CASES = 200
ALLURE_RESULT_NOTE = (
    "Some test results were recovered from uploaded Allure data. "
    "Their durations use Allure start/stop times."
)


class SchedulerEmailError(RuntimeError):
    """A notification could not be composed or delivered."""


def _safe_url(value) -> str:
    url = pc.text(value, 2000).strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return ""
    parts = urlsplit(url)
    return url if parts.scheme in ("http", "https") and parts.netloc else ""


def _display_text(value, limit: int = 200) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", pc.text(value, limit)).strip()


def _run_context(run: dict) -> tuple[str, list[str], list[dict], int]:
    environment = _display_text(run.get("environment"), 200)
    browsers = list(dict.fromkeys(
        value for value in (
            _display_text(browser, 60) for browser in run.get("browsers", [])
        ) if value
    )) if isinstance(run.get("browsers"), list) else []
    if not browsers:
        browsers = []
        for chunk in pc.dicts(run.get("chunk_details")):
            browser = _display_text(chunk.get("browser"), 60)
            if browser and browser not in browsers:
                browsers.append(browser)

    results = []

    for chunk in pc.dicts(run.get("chunk_details")):
        browser = _display_text(chunk.get("browser"), 60)
        chunk_results = []
        for result in pc.dicts(chunk.get("results")):
            for test in pc.dicts(result.get("test_results")):
                name = _display_text(test.get("nodeid"), 500)
                if name:
                    status = {
                        "passed": "Passed", "failed": "Failed", "broken": "Broken", "error": "Error",
                        "skipped": "Skipped", "xfailed": "Expected failure", "xpassed": "Unexpected pass",
                        "cancelled": "Cancelled",
                    }.get(_display_text(test.get("outcome"), 40).lower(), "Not recorded")
                    duration = pc.duration(test.get("duration"))
                    chunk_results.append({"name": name, "environment": environment or "Not recorded",
                                          "browser": browser or "Not recorded", "status": status,
                                          "duration": f"{duration:.3f}s" if duration is not None else "Not recorded",
                                          "source": "allure" if result.get("test_results_source") == "allure" else "pytest"})
        if not chunk_results:
            names = dict.fromkeys(_display_text(selected, 500) for selected in pc.texts(chunk.get("tests")))
            chunk_results = [
                {"name": name, "environment": environment or "Not recorded",
                 "browser": browser or "Not recorded", "status": "Not recorded", "duration": "Not recorded"}
                for name in names if name
            ]
        results.extend(chunk_results)
    if not results:
        names = dict.fromkeys(_display_text(selected, 500) for selected in pc.texts(run.get("tests")))
        results = [{"name": name, "environment": environment or "Not recorded",
                    "browser": ", ".join(browsers) or "Not recorded", "status": "Not recorded",
                    "duration": "Not recorded"}
                   for name in names if name]
    return environment, browsers, results[:MAX_EMAIL_TEST_CASES], len(results)


def _finished_at(value) -> str:
    raw = pc.text(value, 80)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")
    except (ValueError, OverflowError):
        return raw


def _completion_html(job: dict, execution: dict, run: dict, report_name: str, outcome: str,
                     environment: str, browsers: list[str],
                     test_results: list[dict], test_result_total: int,
                     passed: int, failed: int, skipped: int, chunks_done: int,
                     chunks_total: int, report_url: str, download_url: str,
                     public_url: str, brand_name: str, logo_cid: str) -> str:
    name = _display_text(job.get("name") or "Scheduled Grid run", 100)
    report_name = _display_text(report_name, 100) or name
    run_id = _display_text(execution.get("run_id") or "not started", 100)
    run_status = _display_text(
        run.get("status") or execution.get("run_status") or execution.get("status") or "unknown", 40
    ).replace("_", " ").title()
    finished = _finished_at(execution.get("finished_at"))
    error = pc.text(execution.get("error"), 2000)
    total = passed + failed + skipped
    pass_rate = f"{(100 * passed / total):.1f}%" if total else "—"
    status = outcome.lower()
    palette = {
        "passed": ("#ecfdf5", "#047857", "Passed"),
        "failed": ("#fef2f2", "#b91c1c", "Failed"),
        "broken": ("#fef2f2", "#b91c1c", "Broken"),
        "cancelled": ("#fff7ed", "#c2410c", "Cancelled"),
        "completed": ("#eff6ff", "#1d4ed8", "Completed"),
    }.get(status, ("#f3f4f6", "#4b5563", "Unknown"))
    status_bg, status_color, status_label = palette
    e = lambda value: escape(str(value), quote=True)

    detail_rows = [
        ("Schedule", name),
        ("Environment", environment or "Not recorded"),
        ("Browser(s)", ", ".join(browsers) or "Not recorded"),
        ("Grid run", run_id),
        ("Run status", run_status),
        ("Chunks", f"{chunks_done} / {chunks_total} completed"),
    ]
    if finished:
        detail_rows.append(("Completed", finished))
    details = "".join(
        f"""
          <tr>
            <td style="padding:11px 14px; border-bottom:1px solid #e5e7eb; color:#64748b;
                       font:700 11px Arial, sans-serif; letter-spacing:.04em; text-transform:uppercase;
                       width:132px;">{e(label)}</td>
            <td style="padding:11px 14px; border-bottom:1px solid #e5e7eb; color:#0f172a;
                       font:14px Arial, sans-serif;">{e(value)}</td>
          </tr>"""
        for label, value in detail_rows
    )

    columns = (("name", "Test case", "45%"), ("environment", "Environment", "15%"),
               ("browser", "Browser", "14%"), ("status", "Status", "13%"), ("duration", "Duration", "13%"))
    status_colors = {
        "Passed": ("#ecfdf5", "#047857"),
        "Failed": ("#fef2f2", "#b91c1c"), "Broken": ("#fef2f2", "#b91c1c"), "Error": ("#fef2f2", "#b91c1c"),
        "Skipped": ("#fef9c3", "#a16207"), "Expected failure": ("#fef9c3", "#a16207"),
        "Cancelled": ("#fef9c3", "#a16207"),
    }

    def result_cell(test: dict, key: str, width: str) -> str:
        background, color = status_colors.get(test["status"], ("#f8fafc", "#475569")) \
            if key == "status" else ("#ffffff", "#334155")
        wrapping = "overflow-wrap:anywhere; word-break:break-word;" if key == "name" \
            else "overflow-wrap:break-word; word-break:normal;"
        weight = "700" if key == "status" else "400"
        return (
            f'<td width="{width}" style="width:{width}; padding:10px; border:1px solid #e2e8f0;'
            f' vertical-align:top; background:{background}; color:{color};'
            f' font:{weight} 12px Arial, sans-serif; line-height:1.4; {wrapping}">{e(test[key])}</td>'
        )

    result_rows = "".join(
        '<tr>' + ''.join(result_cell(test, key, width) for key, _label, width in columns) + '</tr>'
        for test in test_results
    )
    if len(test_results) < test_result_total:
        result_rows += (
            f'<tr><td colspan="{len(columns)}" style="padding:10px 12px; color:#64748b; font:12px Arial, sans-serif;">'
            f'Showing the first {len(test_results)} of {test_result_total} test results. '
            'Open the report for the complete list.</td></tr>'
        )
    result_section = f"""
      <table width="100%" cellpadding="0" cellspacing="0" aria-label="Test case results"
             style="width:100%; margin-top:18px; table-layout:fixed;
                    border-collapse:collapse; background:#ffffff;">
        <colgroup>{''.join(f'<col width="{width}" style="width:{width};">' for _key, _label, width in columns)}</colgroup>
        <thead>
          <tr><th colspan="{len(columns)}" style="padding:12px 10px; border:1px solid #e2e8f0; text-align:left;
                                    background:#f8fafc; color:#0f172a; font:700 12px Arial, sans-serif;">
            Test case results ({test_result_total})
          </th></tr>
          <tr>{''.join(
            f'<th scope="col" width="{width}" style="width:{width}; padding:10px; border:1px solid #e2e8f0;'
            f' text-align:left; white-space:nowrap; background:#f8fafc;'
            f' color:#64748b; font:700 11px Arial, sans-serif;">{e(label)}</th>'
            for _key, label, width in columns
        )}</tr></thead>
        <tbody>{result_rows or f'<tr><td colspan="{len(columns)}" style="padding:12px; color:#64748b; font:12px Arial, sans-serif;">No per-test results were returned by this run.</td></tr>'}</tbody>
      </table>
    """
    if any(test.get("source") == "allure" for test in test_results):
        result_section += (
            '<p style="color:#64748b; font:12px Arial, sans-serif; line-height:1.4;">'
            f'{e(ALLURE_RESULT_NOTE)}</p>'
        )

    metrics = "".join(
        f"""
        <td style="padding:0 5px;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
                 style="border:1px solid #e5e7eb; border-radius:10px; background:{color};">
            <tr><td align="center" style="padding:14px 8px 4px; color:{text}; font:700 24px Arial, sans-serif;">{e(value)}</td></tr>
            <tr><td align="center" style="padding:0 8px 13px; color:#64748b; font:700 10px Arial, sans-serif;
                                         letter-spacing:.05em; text-transform:uppercase;">{e(label)}</td></tr>
          </table>
        </td>"""
        for label, value, color, text in (
            ("Passed", passed, "#f0fdf4", "#15803d"),
            ("Failed", failed, "#fef2f2", "#b91c1c"),
            ("Skipped", skipped, "#fffaf0", "#b45309"),
            ("Pass rate", pass_rate, "#eff6ff", "#1d4ed8"),
        )
    )

    actions = []
    if report_url:
        actions.append(
            f"""<td style="padding:0 6px;">
              <a href="{e(report_url)}" style="display:inline-block; padding:11px 20px; border-radius:8px;
                 background:#2563eb; color:#ffffff; font:700 13px Arial, sans-serif; text-decoration:none;">
                View report
              </a>
            </td>"""
        )
    if download_url:
        actions.append(
            f"""<td style="padding:0 6px;">
              <a href="{e(download_url)}" style="display:inline-block; padding:10px 20px; border:1px solid #cbd5e1;
                 border-radius:8px; background:#ffffff; color:#334155; font:700 13px Arial, sans-serif;
                 text-decoration:none;">
                Download ZIP
              </a>
            </td>"""
        )
    action_table = f"""
      <table role="presentation" align="center" cellpadding="0" cellspacing="0" style="margin:22px auto 6px;">
        <tr>{''.join(actions)}</tr>
      </table>
    """ if actions else ""

    error_block = f"""
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
             style="margin-top:18px; border:1px solid #fecaca; border-radius:10px; background:#fef2f2;">
        <tr>
          <td style="padding:13px 15px; color:#991b1b; font:13px Arial, sans-serif; line-height:1.5;">
            <strong>Execution note</strong><br>{e(error)}
          </td>
        </tr>
      </table>
    """ if error else ""

    public_link = f"""
      <a href="{e(public_url)}" style="color:#64748b; text-decoration:underline;">Open {e(brand_name)}</a>
      <span style="color:#cbd5e1;">&nbsp;·&nbsp;</span>
    """ if public_url else ""
    email_logo = (
        f'<img src="cid:{e(logo_cid)}" alt="" '
        'style="display:block;width:100%;height:100%;object-fit:contain;">'
        if logo_cid else '<span aria-hidden="true">⚡</span>'
    )
    report_note = (
        '<p style="margin:10px 0 0; color:#94a3b8; font:11px Arial, sans-serif;">'
        'Report links are read-only and expire after seven days.</p>'
        if report_url or download_url else ""
    )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light">
  <title>{e(brand_name)} Scheduler result</title>
  <style>
    @media only screen and (max-width: 600px) {{
      .email-shell {{ width:100% !important; }}
      .email-pad {{ padding-left:20px !important; padding-right:20px !important; }}
    }}
  </style>
</head>
<body style="margin:0; padding:0; background:#eef2f7;">
  <div style="display:none; max-height:0; overflow:hidden; color:#eef2f7; opacity:0;">
    {e(report_name)}: {e(status_label)} — {passed} passed, {failed} failed, {skipped} skipped.
  </div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#eef2f7;">
    <tr>
      <td align="center" style="padding:28px 12px;">
        <table class="email-shell" role="presentation" width="640" cellpadding="0" cellspacing="0"
               style="width:640px; max-width:640px; border-collapse:collapse; overflow:hidden;
                      border:1px solid #dbe3ee; border-radius:14px; background:#ffffff;">
          <tr>
            <td class="email-pad" style="padding:18px 28px; background:#0f172a;">
              <table role="presentation" cellpadding="0" cellspacing="0">
                <tr>
                  <td style="width:34px; height:34px; border-radius:9px; background:#2563eb; color:#ffffff;
                             text-align:center; font:700 16px Arial, sans-serif;">{email_logo}</td>
                  <td style="padding-left:11px; color:#ffffff; font:700 16px Arial, sans-serif;">
                    {e(brand_name)} Scheduler
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="email-pad" style="padding:30px 28px 12px;">
              <p style="margin:0 0 8px; color:#64748b; font:700 11px Arial, sans-serif;
                        letter-spacing:.08em; text-transform:uppercase;">Grid run completed</p>
              <h1 style="margin:0; color:#0f172a; font:700 27px Arial, sans-serif; line-height:1.2;">{e(report_name)}</h1>
              <table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:16px;">
                <tr>
                  <td style="padding:7px 12px; border-radius:999px; background:{status_bg}; color:{status_color};
                             font:700 12px Arial, sans-serif;">{e(status_label.upper())}</td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="email-pad" style="padding:14px 23px 6px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                <tr>{metrics}</tr>
              </table>
            </td>
          </tr>
          <tr>
            <td class="email-pad" style="padding:14px 28px 22px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
                     style="border:1px solid #e5e7eb; border-radius:10px; border-collapse:separate;
                            overflow:hidden; background:#ffffff;">
                {details}
              </table>
              {error_block}
              {result_section}
              {action_table}
              {report_note}
            </td>
          </tr>
          <tr>
            <td class="email-pad" align="center" style="padding:16px 28px 20px; background:#f8fafc;
                                                        border-top:1px solid #e5e7eb;">
              <p style="margin:0; color:#94a3b8; font:11px Arial, sans-serif; line-height:1.5;">
                {public_link}This is an automated message from {e(brand_name)}.
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def normalize_recipients(values) -> list[str]:
    if not isinstance(values, list):
        raise ValueError("recipients must be a list of email addresses")
    if len(values) > 50:
        raise ValueError("at most 50 email recipients are allowed")
    cleaned = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("each recipient must be an email address")
        address = value.strip()
        if len(address) > 254 or any(c in address for c in "\r\n") \
                or not EMAIL.fullmatch(address) or parseaddr(address)[1] != address:
            raise ValueError(f"Invalid email address: {address or '(blank)'}")
        if address.lower() not in {item.lower() for item in cleaned}:
            cleaned.append(address)
    return cleaned


def completion_message(job: dict, execution: dict, run: dict, recipients: list[str], *,
                       copy_only: bool = False) -> EmailMessage:
    config = load_smtp_config()
    brand = load_branding()
    brand_name = _display_text(brand.get("project_name"), 80) or "Amplify QEA Grid"
    sender = str(config.get("from_email") or "").strip()
    if not copy_only and (not config.get("host") or not sender):
        raise SchedulerEmailError("Scheduler SMTP is not configured; ask an admin to set the SMTP host and From email")
    try:
        if not copy_only:
            sender = normalize_recipients([sender])[0]
        recipients = normalize_recipients(recipients)
    except ValueError as exc:
        raise SchedulerEmailError(str(exc)) from None
    name = _display_text(job.get("name") or "Scheduled Grid run", 100)
    notifications = job.get("notifications")
    email_options = notifications.get("email", {}) if isinstance(notifications, dict) else {}
    email_options = email_options if isinstance(email_options, dict) else {}
    report_name = _display_text(email_options.get("report_name") or "", 100) or name
    run_id = _display_text(execution.get("run_id") or "not started", 100)
    raw_outcome = str(execution.get("outcome") or run.get("outcome") or execution.get("status") or "unknown").lower()
    outcome = raw_outcome.upper() if raw_outcome in (
        "passed", "failed", "broken", "cancelled", "completed",
    ) else "UNKNOWN"
    subject = f"[{brand_name} Scheduler] {report_name}: {outcome}"
    passed = pc.count(run.get("passed"))
    failed = pc.count(run.get("failed"))
    skipped = pc.count(run.get("skipped"))
    chunks = run.get("chunks") if isinstance(run.get("chunks"), dict) else {}
    chunks_done = pc.count(chunks.get("completed"))
    chunks_total = pc.count(chunks.get("total"))
    environment, browsers, test_results, test_result_total = _run_context(
        run if isinstance(run, dict) else {}
    )
    lines = [
        f"Report: {report_name}",
        f"Schedule: {name}",
        f"Environment: {environment or 'Not recorded'}",
        f"Browser(s): {', '.join(browsers) or 'Not recorded'}",
        f"Grid run: {run_id}",
        f"Result: {outcome}",
        f"Run status: {run.get('status') or execution.get('run_status') or execution.get('status') or 'unknown'}",
    ]
    lines.extend([
        f"Passed: {passed}",
        f"Failed: {failed}",
        f"Skipped: {skipped}",
        f"Chunks: {chunks_done}/{chunks_total} completed",
    ])
    lines.extend(["", f"Test case results ({test_result_total}):", "Test case | Environment | Browser | Status | Duration"])
    lines.extend(
        f"{test['name']} | {test['environment']} | {test['browser']} | {test['status']} | {test['duration']}"
        for test in test_results
    )
    if len(test_results) < test_result_total:
        lines.append(
            f"Showing the first {len(test_results)} of {test_result_total}; open the report for the complete list."
        )
    if not test_results:
        lines.append("No per-test results were returned by this run.")
    if any(test.get("source") == "allure" for test in test_results):
        lines.extend(["", ALLURE_RESULT_NOTE])
    if execution.get("error"):
        lines.extend(["", f"Error: {execution['error']}"])
    if execution.get("report_url"):
        lines.extend(["", f"View report: {execution['report_url']}"])
    if execution.get("download_url"):
        lines.append(f"Download report: {execution['download_url']}")
    if execution.get("report_url") or execution.get("download_url"):
        lines.append("Report links are read-only capabilities and expire after seven days.")
    public_url = str(config.get("public_url") or "").strip().rstrip("/")
    if public_url:
        lines.extend(["", f"Open {brand_name}: {public_url}/"])
    message = EmailMessage()
    if not copy_only:
        display = str(config.get("from_name") or f"{brand_name} Scheduler").strip()
        if len(display) > 100 or any(ord(c) < 32 or ord(c) == 127 for c in display):
            raise SchedulerEmailError("SMTP From name contains invalid characters")
        message["From"] = f"{display} <{sender}>"
        message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    if not copy_only:
        message["Auto-Submitted"] = "auto-generated"
    message.set_content("\n".join(lines))
    logo_cid = ""
    logo_path, logo_mime = logo_details()
    if logo_path and logo_mime:
        logo_cid = "amplify-brand-logo"
    message.add_alternative(
        _completion_html(
            job, execution, run, report_name, outcome.lower(), environment, browsers,
            test_results, test_result_total, passed, failed, skipped, chunks_done, chunks_total,
            _safe_url(execution.get("report_url")), _safe_url(execution.get("download_url")),
            _safe_url(config.get("public_url")), brand_name, logo_cid,
        ),
        subtype="html",
    )
    if logo_path and logo_mime:
        try:
            maintype, subtype = logo_mime.split("/", 1)
            html_part = message.get_body(preferencelist=("html",))
            html_part.add_related(
                logo_path.read_bytes(),
                maintype=maintype,
                subtype=subtype,
                cid=f"<{logo_cid}>",
            )
        except OSError as exc:
            raise SchedulerEmailError("The configured project logo could not be read") from exc
    return message


def clipboard_html(message: EmailMessage) -> str:
    """Make the email's inline logo available to HTML clipboard consumers."""
    html_part = message.get_body(preferencelist=("html",))
    html = html_part.get_content()
    for part in message.walk():
        if part.get("Content-ID") == "<amplify-brand-logo>":
            encoded = base64.b64encode(part.get_payload(decode=True)).decode("ascii")
            html = html.replace(
                'src="cid:amplify-brand-logo"',
                f'src="data:{part.get_content_type()};base64,{encoded}"',
            )
    return html


def send_message(message: EmailMessage) -> None:
    config = load_smtp_config()
    host, port = str(config.get("host") or "").strip(), int(config.get("port") or 587)
    if not host:
        raise SchedulerEmailError("Scheduler SMTP host is not configured")
    security = config.get("security") or "starttls"
    timeout = int(config.get("timeout") or 20)
    try:
        client_cls = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
        with client_cls(host, port, timeout=timeout) as client:
            client.ehlo()
            if security == "starttls":
                client.starttls(context=ssl.create_default_context())
                client.ehlo()
            username, password = config.get("username") or "", config.get("password") or ""
            if username:
                if not password:
                    raise SchedulerEmailError("SMTP password is required when a username is configured")
                client.login(username, password)
            client.send_message(message)
    except SchedulerEmailError:
        raise
    except Exception as exc:
        raise SchedulerEmailError(f"SMTP delivery failed: {exc}") from exc


def send_completion(job: dict, execution: dict, run: dict, recipients: list[str]) -> None:
    send_message(completion_message(job, execution, run, recipients))
