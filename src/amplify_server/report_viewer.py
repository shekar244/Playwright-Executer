"""Private signed links and opaque public-share capabilities for HTML reports.

The dashboard never accepts a file path from the browser. It names a run (and optionally a test); the
server looks the report up in that user's own run history and returns a link containing a signed token:

    /rv/<token>/<file>      → the report, served from the directory the token names

The token carries the user id, the report's directory and its entry file, expires after an hour, and is
signed with JWT_SECRET_KEY under its own audience (so it is neither a session nor a sign-in token). The
route that serves it still requires the logged-in session to be that same user.

Sharing uses a separate capability route. The random token is stored only as a SHA-256 hash in
Amplify's database; the server resolves the report directory from that record. Public report
content never receives a session-origin or a user identifier.
"""
from __future__ import annotations

import hashlib
import secrets
import time
import zipfile
from pathlib import Path
from tempfile import SpooledTemporaryFile

import jwt

from amplify_server.config import settings
from amplify_server.models.db import get_db_connection

AUDIENCE = "amplify-report-view"
TTL_SECONDS = 3600
SHARE_TTL_SECONDS = 7 * 86400
SHARE_FILE_LIMIT = 20000
SHARE_BYTE_LIMIT = 200 * 1024 * 1024
REPORT_EXTENSIONS = {".html", ".htm"}
# Served with grid reports: the page gets an opaque origin, so its scripts cannot use Amplify's cookies or reach
# its pages. Grid reports are built from whatever the tests (from any repo) wrote — names, steps, HTML attachments.
SANDBOX_CSP = "sandbox allow-scripts allow-popups allow-downloads; frame-ancestors 'self'"
DEFAULT_CSP = "frame-ancestors 'self'"
# What a report may load besides its pages: scripts, styles, data, images, fonts, attachments.
ASSET_EXTENSIONS = REPORT_EXTENSIONS | {
    ".js", ".mjs", ".css", ".json", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".woff", ".woff2",
    ".ttf", ".eot", ".txt", ".log", ".xml", ".csv", ".map", ".webm", ".mp4", ".zip", ".attach"}


def resolve_report_file(raw_path: str) -> tuple[Path | None, str]:
    """(an existing .html file, the #anchor that was on the path) — or (None, "") when there is no such report."""
    path, _, frag = (raw_path or "").partition("#")
    candidate = Path(path)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None, ""
    if not resolved.is_file() or resolved.suffix.lower() not in REPORT_EXTENSIONS:
        return None, ""
    return resolved, f"#{frag}" if frag else ""


def mint(user_id: int, report_file: Path, sandbox: bool = False) -> str:
    now = int(time.time())
    return jwt.encode({"uid": int(user_id), "dir": str(report_file.parent), "entry": report_file.name,
                       "sbx": bool(sandbox), "aud": AUDIENCE, "iat": now, "exp": now + TTL_SECONDS},
                      settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def verify(token: str) -> dict | None:
    try:
        claims = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM],
                            audience=AUDIENCE, options={"require": ["exp", "aud", "uid", "dir", "entry"]})
        return {"uid": int(claims["uid"]), "dir": str(claims["dir"]), "entry": str(claims["entry"]),
                "sandbox": bool(claims.get("sbx"))}
    except (jwt.InvalidTokenError, ValueError, TypeError):
        return None


def create_share(report_file: Path, user_id: int | None = None, *,
                 ttl_seconds: int = SHARE_TTL_SECONDS) -> dict:
    """Store an expiring, opaque capability for a report directory and return it."""
    resolved, _anchor = resolve_report_file(str(report_file))
    if resolved is None:
        raise ValueError("Report file is not available")
    ttl = SHARE_TTL_SECONDS if not isinstance(ttl_seconds, int) or ttl_seconds <= 0 else min(
        ttl_seconds, 30 * 86400
    )
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    now = int(time.time())
    conn = get_db_connection()
    conn.execute("DELETE FROM report_shares WHERE expires_at <= ?", (now,))
    conn.execute(
        """INSERT INTO report_shares
           (token_hash, directory, entry_file, sandbox, created_by, expires_at, created_at)
           VALUES (?, ?, ?, 1, ?, ?, ?)""",
        (digest, str(resolved.parent), resolved.name, user_id, now + ttl, now),
    )
    conn.commit()
    conn.close()
    return {
        "token": token, "entry": resolved.name, "expires_at": now + ttl,
        "sandbox": True,
    }


def resolve_share(token: str) -> dict | None:
    """Resolve an unexpired public report capability. Never exposes the stored path to the browser."""
    if not isinstance(token, str) or len(token) < 20 or len(token) > 200:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conn = get_db_connection()
    row = conn.execute(
        "SELECT directory, entry_file, sandbox, expires_at FROM report_shares WHERE token_hash = ?",
        (digest,),
    ).fetchone()
    if row and int(row["expires_at"]) <= int(time.time()):
        conn.execute("DELETE FROM report_shares WHERE token_hash = ?", (digest,))
        conn.commit()
        row = None
    conn.close()
    if not row:
        return None
    root = Path(row["directory"])
    entry = str(row["entry_file"])
    if servable(str(root), entry) is None:
        return None
    return {
        "dir": str(root), "entry": entry, "sandbox": bool(row["sandbox"]),
        "expires_at": int(row["expires_at"]),
    }


def zip_share(claims: dict) -> SpooledTemporaryFile:
    """Create a bounded report archive containing only permitted web assets."""
    root = Path(claims["dir"]).resolve(strict=True)
    archive = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    files = 0
    size = 0
    try:
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as output:
            for path in sorted(root.rglob("*")):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    resolved = path.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if root not in resolved.parents or resolved.suffix.lower() not in ASSET_EXTENSIONS:
                    continue
                file_size = resolved.stat().st_size
                files += 1
                size += file_size
                if files > SHARE_FILE_LIMIT or size > SHARE_BYTE_LIMIT:
                    raise ValueError("Report archive exceeds the download limit")
                output.write(resolved, resolved.relative_to(root).as_posix())
        archive.seek(0)
        return archive
    except BaseException:
        archive.close()
        raise


def servable(directory: str, relative: str) -> Path | None:
    """The file to send for `relative` inside `directory`, or None. Blocks anything that is not a plain
    web asset, and anything that resolves (through `..` or a symlink) outside the report directory."""
    root = Path(directory)
    try:
        root = root.resolve(strict=True)
        target = (root / relative).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if root != target and root not in target.parents:
        return None
    if not target.is_file() or target.suffix.lower() not in ASSET_EXTENSIONS:
        return None
    return target
