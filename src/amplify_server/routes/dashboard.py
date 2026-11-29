"""
Blueprint: Dashboard / Report routes
  /api/dashboard                       — single-repo view (legacy)
  /api/dashboard/overview              — Grid + local runs consolidated, filtered by env / browser / pod / time
  /api/dashboard/run/<source>/<id>     — one run: chunks, pods, per-test results (the drill-down)
  /api/dashboard/report-link  (POST)   — signed link to view a run's HTML report in the dashboard:
                                         a local run's own report, or a Grid run's Allure report (source "grid")
  /rv/<token>/<file>                   — serves that report (signed, per-user, short-lived)
  /shared-report/<token>/<file>        — anonymous opaque capability: view (no Amplify login)
  /shared-report/<token>/download      — bounded ZIP of that report's safe web assets
  /api/report  /api/report/open
  /api/report/history  /api/report/history/clear
  /allure/  /allure/<path>   ← HTTP-serves the active Allure SPA directory
"""
from __future__ import annotations

import re
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote

from flask import Blueprint, Response, jsonify, request, send_file, send_from_directory, g

from amplify_server import consolidated, grid_data, grid_reports, playwright_artifacts, report_viewer
from amplify_server import payload_coerce as pc

from amplify_server.routes.history import (
    load_history, save_history,
    parse_allure_results_full, parse_allure_history_trend,
)
from amplify_server.user_config_reader import UserConfigReader
from amplify_server.auth_utils import require_admin, require_auth
from amplify_server.report_resolver import ReportResolver
from amplify_server.request_body import json_object

bp = Blueprint("dashboard", __name__)

# Report directory currently mounted at /allure/ — updated on each open.
_active_report_dir: str = ""


# ── Built-in Allure SPA HTTP server ──────────────────────────────────────────

@bp.route("/allure/")
@bp.route("/allure/<path:filepath>")
def serve_allure_spa(filepath: str = "index.html") -> object:
    """
    Serve the active Allure SPA over HTTP so the report's JavaScript can load
    its relative data/ JSON files.  Allure 3 (and full Allure 2) reports are
    SPAs that require HTTP — file:// blocks local XHR/fetch.
    """
    if not _active_report_dir or not Path(_active_report_dir).is_dir():
        return "No Allure report loaded. Open a report from the Dashboard first.", 404
    try:
        return send_from_directory(_active_report_dir, filepath)
    except Exception:
        return "File not found in report directory.", 404


def _resolve_report_path(path: str, rel_path: str) -> tuple[str, str]:
    """
    Return (abs_path_without_anchor, anchor) for the first candidate that exists.
    abs_path is empty string when nothing is found.
    """
    anchor = ""
    if "#" in path:
        path, frag = path.split("#", 1)
        anchor = "#" + frag

    cfg = UserConfigReader(g.user.id).load()
    repo_root = cfg.get("repo_root", "").strip()

    candidates: list[str] = []
    if path:
        candidates.append(path)
    if repo_root and rel_path:
        candidates.append(str(Path(repo_root) / rel_path.split("#")[0]))
    if rel_path:
        candidates.append(str(Path(__file__).parent.parent.parent / rel_path.split("#")[0]))

    for c in candidates:
        if c and Path(c).exists():
            return c, anchor
    return "", anchor


# ── Report open logic ─────────────────────────────────────────────────────────

@bp.route("/api/report/open", methods=["POST"])
@require_auth
def open_report():
    """
    Open an Allure report in the default browser.

    Decision:
      • filename == index.html  →  Allure SPA (2 or 3).  Mount the parent
        directory at /allure/ and open http://amplify-qea:7777/allure/{anchor}.
        SPA reports must be served over HTTP; file:// blocks the JS data loads.

      • any other filename      →  self-contained single-file report
        (Allure 2 complete.html, allure3 --single-file index.html copied as
        {uid}-allure3.html, Allure 2 per-run {timestamp}.html, etc.).
        Open directly as file:// — these embed all assets and need no server.
    """
    global _active_report_dir

    body     = request.json or {}
    path     = body.get("path",    "").strip()
    rel_path = body.get("relpath", "").strip()

    if not path and not rel_path:
        return jsonify({"error": "No path provided"}), 400

    abs_path, anchor = _resolve_report_path(path, rel_path)
    if not abs_path:
        tried = " | ".join(x for x in [path, rel_path] if x)
        return jsonify({"error": f"Report not found. Tried: {tried}"}), 404

    p = Path(abs_path)

    if p.name.lower() == "index.html":
        # SPA — serve via built-in HTTP server
        _active_report_dir = str(p.parent)
        url = f"http://amplify-qea:7777/allure/{anchor}"
        webbrowser.open(url)
        return jsonify({"ok": True, "url": url, "mode": "http", "dir": str(p.parent)})
    else:
        # Single-file — open directly
        url = p.as_uri() + anchor
        webbrowser.open(url)
        return jsonify({"ok": True, "url": url, "mode": "file"})


# ── Dashboard ─────────────────────────────────────────────────────────────────

@bp.route("/api/dashboard")
@require_auth
def get_dashboard():
    repo = request.args.get("repo", "").strip()
    cfg  = UserConfigReader(g.user.id).load()
    tests, allure_trend = [], []
    report_path = ""

    if repo:
        results_dir = str(Path(repo) / cfg.get("allure_results_dir", "allure/results"))
        tests = parse_allure_results_full(results_dir)
        allure_trend = parse_allure_history_trend(repo, cfg)

        try:
            resolver = ReportResolver(repo, cfg.get("report_paths", []))
            report_path = (
                resolver.find_latest_in_dir(cfg.get("report_consolidated_dir", "allure/reports/consolidated"))
                or resolver.find_latest_in_dir(cfg.get("report_individual_dir", "allure/reports"))
                or ""
            )
        except Exception:
            report_path = ""

        # Build uid → individual-report-path map from the latest history record.
        # record_run_history stores per-test individual paths after each run;
        # using them here ensures the current-run view shows both "📄 Test" and
        # "📊 Run" buttons, not just the consolidated link.
        uid_to_individual: dict = {}
        history_records = load_history(repo, user_id=g.user.id)
        if history_records:
            for ht in (history_records[0].get("tests") or []):
                uid = ht.get("uid", "")
                ind  = ht.get("report_path", "")
                cons = ht.get("consolidated_path", "")
                if uid and ind and ind != cons:
                    uid_to_individual[uid] = ind

        for t in tests:
            uid = t.get("uid", "")
            # consolidated_path = the suite-level report for this run
            if not t.get("consolidated_path"):
                t["consolidated_path"] = report_path
            # report_path = individual per-test file when available, else consolidated
            if uid and uid in uid_to_individual:
                t["report_path"] = uid_to_individual[uid]
            elif not t.get("report_path"):
                t["report_path"] = report_path

    return jsonify({
        "tests":       tests,
        "summaries":   [],
        "trend":       allure_trend,
        "run_history": load_history(repo, user_id=g.user.id),
        "report_path": report_path,
    })


# ── Consolidated view (Grid + local runs) ─────────────────────────────────────

_RUN_ID = re.compile(r"^[A-Za-z0-9._-]+$")


def _filters_or_400():
    try:
        return consolidated.parse_filters(request.args, int(time.time() * 1000)), None
    except ValueError as exc:
        return None, (jsonify({"error": str(exc)}), 400)


@bp.route("/api/dashboard/overview")
@require_auth
def dashboard_overview():
    filters, bad = _filters_or_400()
    if bad:
        return bad
    if filters.source == consolidated.LOCAL:
        grid_list, grid_status = [], {"skipped": True}
    else:
        grid_list, grid_status = grid_data.list_runs()
    return jsonify(consolidated.build_overview(
        grid_list=grid_list, fetch_grid_details=grid_data.fetch_details,
        local_records=load_history(user_id=g.user.id), filters=filters, grid_status=grid_status,
        can_delete_runs=g.user.is_admin))


@bp.route("/api/dashboard/run/<source>/<run_id>")
@require_auth
def dashboard_run(source, run_id):
    filters, bad = _filters_or_400()
    if bad:
        return bad
    if source not in (consolidated.GRID, consolidated.LOCAL) or not _RUN_ID.match(run_id):
        return jsonify({"error": "Unknown run"}), 404
    if source == consolidated.GRID:
        detail, error = grid_data.get_run(run_id)
        if detail is None:
            return jsonify({"error": error or "Run not found"}), (502 if "unreachable" in (error or "") else 404)
        run = consolidated.normalize_grid_run(detail)
    else:
        record = next((r for r in load_history(user_id=g.user.id) if consolidated.local_run_id(r) == run_id), None)
        if record is None:
            return jsonify({"error": "Run not found"}), 404
        run = consolidated.normalize_local_record(record)
    return jsonify(consolidated.build_run_detail(run, filters))


@bp.route("/api/dashboard/run/<source>/<run_id>", methods=["DELETE"])
@require_admin
def dashboard_delete_run(source, run_id):
    """Permanently remove one run and its server-side data."""
    if source not in (consolidated.GRID, consolidated.LOCAL) or not _RUN_ID.fullmatch(run_id):
        return jsonify({"error": "Unknown run"}), 404
    if source == consolidated.GRID:
        from amplify_server.routes import grid
        payload, status = grid.coordinator_request("DELETE", f"/api/runs/{run_id}")
        if status == 200:
            grid_data.clear_cache()
            grid_reports.delete_cached(run_id)
        return jsonify(payload), status

    records = load_history(user_id=g.user.id)
    records = records if isinstance(records, list) else []
    remaining = [
        record for record in records
        if not isinstance(record, dict) or consolidated.local_run_id(record) != run_id
    ]
    if len(remaining) == len(records):
        return jsonify({"error": "Run not found"}), 404
    save_history(remaining, user_id=g.user.id)
    return jsonify({"ok": True, "source": source, "run_id": run_id})


def _grid_report_link(run_id):
    """Private viewer link plus a public capability for a Grid report.

    The coordinator builds it; Amplify keeps one folder per run and version (see grid_reports), so each
    capability exposes only that report folder.
    """
    try:
        cached = grid_reports.fetch_report(run_id)
    except grid_reports.ReportError as exc:
        return jsonify({"error": exc.message}), exc.status
    report_file, _ = report_viewer.resolve_report_file(str(cached))
    if report_file is None:
        return jsonify({"error": "That report is no longer on disk"}), 404
    token = report_viewer.mint(g.user.id, report_file, sandbox=True)      # untrusted content: no same-origin access
    shared = report_viewer.create_share(report_file, g.user.id)
    share_base = f"/shared-report/{shared['token']}"
    return jsonify({
        "url": f"/rv/{token}/{quote(report_file.name)}",
        "share_url": f"{share_base}/{quote(report_file.name)}",
        "download_url": f"{share_base}/download",
        "share_expires_at": shared["expires_at"],
        "title": f"{run_id} · run report",
        "file": report_file.name,
    })


@bp.route("/api/dashboard/report-link", methods=["POST"])
@require_auth
def dashboard_report_link():
    """Private viewer plus anonymous share/download links for one run report (or local test).

    The browser names the run and test; the path comes from this user's own history (local) or from the
    coordinator's report for that run (grid) — never from the request.
    """
    body, bad = json_object()
    if bad:
        return bad
    source, run_id, uid = body.get("source"), body.get("run_id"), body.get("uid")
    if any(v is not None and not isinstance(v, str) for v in (source, run_id, uid)):      # null is the same as absent
        return jsonify({"error": "source, run_id and uid must be text"}), 400
    source, run_id, uid = source or consolidated.LOCAL, run_id or "", uid or ""
    if source not in (consolidated.GRID, consolidated.LOCAL):
        return jsonify({"error": "source must be grid or local"}), 400
    if source == consolidated.GRID:
        return _grid_report_link(run_id)                 # the report covers the whole run, so uid is ignored
    record = next((r for r in load_history(user_id=g.user.id)
                   if isinstance(r, dict) and consolidated.local_run_id(r) == run_id), None)
    if record is None:
        return jsonify({"error": "Run not found"}), 404
    raw, title = pc.text(record.get("report_path"), 4096), f"{pc.text(record.get('repo')) or 'Local run'} · run report"
    if uid:
        test = next((t for t in pc.dicts(record.get("tests")) if t.get("uid") == uid), None)
        if test is None:
            return jsonify({"error": "Test not found in that run"}), 404
        raw, title = pc.text(test.get("report_path"), 4096) or raw, pc.text(test.get("name")) or title
    report_file, anchor = report_viewer.resolve_report_file(raw)
    if report_file is None:
        return jsonify({"error": "That report is no longer on disk"}), 404
    token = report_viewer.mint(g.user.id, report_file)
    shared = report_viewer.create_share(report_file, g.user.id)
    share_base = f"/shared-report/{shared['token']}"
    return jsonify({
        "url": f"/rv/{token}/{quote(report_file.name)}{anchor}",
        "share_url": f"{share_base}/{quote(report_file.name)}{anchor}",
        "download_url": f"{share_base}/download",
        "share_expires_at": shared["expires_at"],
        "title": title,
        "file": report_file.name,
    })


@bp.route("/api/dashboard/playwright/<run_id>")
@require_auth
def dashboard_playwright(run_id):
    """List one Grid run's Playwright traces/videos and mint short-lived viewer/download URLs."""
    if not _RUN_ID.fullmatch(run_id):
        return jsonify({"error": "Unknown run"}), 404
    from amplify_server.routes import grid
    payload, status = grid.coordinator_request("GET", f"/api/runs/{quote(run_id, safe='')}/playwright")
    if status != 200 or not isinstance(payload, dict):
        return jsonify(payload), status
    chunks = []
    for chunk in pc.dicts(payload.get("chunks")):
        chunk_id = pc.text(chunk.get("chunk_id"), 200)
        if not _RUN_ID.fullmatch(chunk_id):
            continue
        files = []
        for artifact in pc.dicts(chunk.get("files")):
            path, kind = pc.text(artifact.get("path"), 1000), pc.text(artifact.get("kind"), 20)
            name = pc.text(artifact.get("name"), 500) or Path(path).name
            if kind not in ("trace", "video"):
                continue
            try:
                token = playwright_artifacts.mint(g.user.id, run_id, chunk_id, path, kind)
            except ValueError:
                continue
            files.append({
                "path": path, "name": name, "kind": kind,
                "size": pc.count(artifact.get("size")),
                "url": f"/playwright-artifact/{token}",
            })
        chunks.append({
            "chunk_id": chunk_id,
            "browser": pc.text(chunk.get("browser"), 80),
            "bytes": pc.count(chunk.get("bytes")),
            "trace_count": pc.count(chunk.get("trace_count")),
            "video_count": pc.count(chunk.get("video_count")),
            "files": files,
        })
    return jsonify({
        "run_id": run_id,
        "bytes": sum(chunk["bytes"] for chunk in chunks),
        "trace_count": sum(chunk["trace_count"] for chunk in chunks),
        "video_count": sum(chunk["video_count"] for chunk in chunks),
        "chunks": chunks,
    })


@bp.route("/api/dashboard/playwright/<run_id>", methods=["DELETE"])
@require_admin
def dashboard_delete_playwright(run_id):
    """Delete only the run's Playwright traces/videos; keep tests, Allure and reports."""
    if not _RUN_ID.fullmatch(run_id):
        return jsonify({"error": "Unknown run"}), 404
    from amplify_server.routes import grid
    payload, status = grid.coordinator_request(
        "DELETE", f"/api/runs/{quote(run_id, safe='')}/playwright"
    )
    if status == 200:
        grid_data.clear_cache()
    return jsonify(payload), status


@bp.route("/playwright-artifact/<token>", methods=["GET", "HEAD", "OPTIONS"])
def serve_playwright_artifact(token):
    """Serve an expiring trace/video capability to Amplify's self-hosted viewer."""
    if request.method == "OPTIONS":
        response = Response(status=204)
        response.headers["Access-Control-Allow-Origin"] = "https://trace.playwright.dev"
        response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Range, If-Range"
        response.headers["Vary"] = "Origin"
        return response
    claims = playwright_artifacts.verify(token)
    if claims is None:
        return "Playwright artifact not found.", 404
    from amplify_server.routes.grid import coordinator_open
    import urllib.error

    forwarded = {
        name: request.headers[name]
        for name in ("Range", "If-Range")
        if request.headers.get(name)
    }
    try:
        upstream = coordinator_open(
            "GET" if request.method == "HEAD" else request.method,
            f"/api/chunks/{quote(claims['chunk'], safe='')}/playwright/file",
            params={"path": claims["path"]},
            headers=forwarded,
            timeout=300,
        )
    except urllib.error.HTTPError as exc:
        exc.close()
        return ("Playwright artifact not found.", 404) if exc.code == 404 else (
            "Playwright artifact is unavailable.", 502
        )
    except (OSError, urllib.error.URLError):
        return "Playwright artifact is unavailable.", 502

    def stream():
        try:
            while True:
                block = upstream.read(256 * 1024)
                if not block:
                    break
                yield block
        finally:
            upstream.close()

    response = Response(
        stream() if request.method != "HEAD" else b"",
        status=upstream.status,
        content_type=upstream.headers.get("Content-Type", "application/octet-stream"),
    )
    for name in ("Content-Length", "Content-Range", "Accept-Ranges", "ETag"):
        if upstream.headers.get(name):
            response.headers[name] = upstream.headers[name]
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    response.headers["Access-Control-Allow-Origin"] = "https://trace.playwright.dev"
    response.headers["Access-Control-Expose-Headers"] = (
        "Accept-Ranges, Content-Length, Content-Range, ETag"
    )
    response.headers["Vary"] = "Origin"
    if request.method == "HEAD":
        upstream.close()
    else:
        response.call_on_close(upstream.close)
    return response


@bp.route("/rv/<token>/")
@bp.route("/rv/<token>/<path:filepath>")
@require_auth
def serve_report_view(token: str, filepath: str = ""):
    claims = report_viewer.verify(token)
    if claims is None or claims["uid"] != g.user.id:        # someone else's link is just "not found"
        return "Report not found.", 404
    target = report_viewer.servable(claims["dir"], filepath or claims["entry"])
    if target is None:
        return "Report not found.", 404
    response = send_file(target, max_age=0)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = report_viewer.SANDBOX_CSP if claims["sandbox"] else report_viewer.DEFAULT_CSP
    return response


def _shared_headers(response, sandbox: bool) -> object:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        report_viewer.SANDBOX_CSP if sandbox else report_viewer.DEFAULT_CSP
    )
    return response


@bp.route("/shared-report/<token>/download")
def download_shared_report(token: str):
    claims = report_viewer.resolve_share(token)
    if claims is None:
        return "Report not found.", 404
    try:
        archive = report_viewer.zip_share(claims)
    except (OSError, RuntimeError, ValueError):
        return "Report download is unavailable.", 404
    name = Path(claims["entry"]).stem
    response = send_file(
        archive, mimetype="application/zip", as_attachment=True,
        download_name=f"{name}-report.zip", max_age=0,
    )
    return _shared_headers(response, True)


@bp.route("/shared-report/<token>/")
@bp.route("/shared-report/<token>/<path:filepath>")
def serve_shared_report(token: str, filepath: str = ""):
    claims = report_viewer.resolve_share(token)
    if claims is None:
        return "Report not found.", 404
    target = report_viewer.servable(claims["dir"], filepath or claims["entry"])
    if target is None:
        return "Report not found.", 404
    if target.suffix.lower() in report_viewer.REPORT_EXTENSIONS and target.name == claims["entry"]:
        try:
            body = grid_reports.with_storage_shim(target.read_bytes())
        except OSError:
            return "Report not found.", 404
        response = Response(body, mimetype="text/html; charset=utf-8")
    else:
        response = send_file(target, max_age=0)
    return _shared_headers(response, True)


@bp.route("/api/report")
@require_auth
def get_report():
    repo = request.args.get("repo", "").strip()
    if not repo:
        return jsonify({"individual": None, "consolidated": None})
    cfg = UserConfigReader(g.user.id).load()
    resolver = ReportResolver(repo, cfg.get("report_paths", []))
    individual   = resolver.find_latest_in_dir(cfg.get("report_individual_dir", "allure/reports"))
    consolidated = resolver.find_latest_in_dir(cfg.get("report_consolidated_dir", ""))
    return jsonify({"individual": individual, "consolidated": consolidated})


@bp.route("/api/report/history")
@require_auth
def get_report_history():
    repo = request.args.get("repo", "").strip()
    return jsonify({"records": load_history(repo, user_id=g.user.id)})


@bp.route("/api/report/history/clear", methods=["POST"])
@require_auth
def clear_report_history():
    repo = (request.json or {}).get("repo", "").strip()
    save_history([], repo, user_id=g.user.id)
    return jsonify({"ok": True})
