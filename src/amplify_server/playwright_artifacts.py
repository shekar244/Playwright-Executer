"""Short-lived capabilities for serving one stored Playwright trace or video."""
from __future__ import annotations

import re
import time

import jwt

from amplify_server.config import settings

AUDIENCE = "amplify-playwright-artifact"
TTL_SECONDS = 3600
_RUN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


def _safe_path(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 1000 \
            or value.startswith("/") or "\\" in value:
        return False
    return all(part not in ("", ".", "..") and not any(ord(c) < 32 or ord(c) == 127 for c in part)
               for part in value.split("/"))


def mint(user_id: int, run_id: str, chunk_id: str, path: str, kind: str) -> str:
    if not (isinstance(run_id, str) and _RUN.fullmatch(run_id)
            and isinstance(chunk_id, str) and _RUN.fullmatch(chunk_id)
            and _safe_path(path) and kind in ("trace", "video")):
        raise ValueError("Invalid Playwright artifact reference")
    now = int(time.time())
    return jwt.encode(
        {
            "uid": int(user_id),
            "run": run_id,
            "chunk": chunk_id,
            "path": path,
            "kind": kind,
            "aud": AUDIENCE,
            "iat": now,
            "exp": now + TTL_SECONDS,
        },
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )


def verify(token: str) -> dict | None:
    try:
        claims = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            audience=AUDIENCE,
            options={"require": ["exp", "aud", "uid", "run", "chunk", "path", "kind"]},
        )
        if int(claims["exp"]) <= int(time.time()):
            return None
        result = {
            "uid": int(claims["uid"]),
            "run": str(claims["run"]),
            "chunk": str(claims["chunk"]),
            "path": str(claims["path"]),
            "kind": str(claims["kind"]),
        }
        if not (_RUN.fullmatch(result["run"]) and _RUN.fullmatch(result["chunk"])
                and _safe_path(result["path"]) and result["kind"] in ("trace", "video")):
            return None
        return result
    except (jwt.InvalidTokenError, ValueError, TypeError):
        return None
