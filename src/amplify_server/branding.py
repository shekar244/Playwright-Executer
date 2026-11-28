"""Server-wide product branding: project name and a bounded, validated logo image."""
from __future__ import annotations

import os
import re
import struct
import uuid
import zlib
from pathlib import Path

from amplify_server.config import settings
from amplify_server.server_secrets import _load_server_file, save_server_config

DEFAULT_PROJECT_NAME = "Amplify QEA Grid"
LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_MAX_WIDTH = 4096
LOGO_MAX_HEIGHT = 4096
LOGO_MAX_PIXELS = 16_777_216
_LOGO_NAME = re.compile(r"^logo-[0-9a-f]{32}\.(?:png|jpg|webp)$")


class BrandingError(ValueError):
    """A branding update is invalid or cannot be stored."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def branding_dir() -> Path:
    path = settings.DATABASE_PATH.parent / "branding"
    path.mkdir(parents=True, exist_ok=True)
    return path


def normalize_project_name(value) -> str:
    if not isinstance(value, str):
        raise BrandingError("Project name must be text")
    name = value.strip()
    if not name or len(name) > 80 or any(not character.isprintable() for character in name):
        raise BrandingError("Project name must be 1-80 printable characters")
    return name


def logo_file_path(file_name) -> Path | None:
    if not isinstance(file_name, str) or not _LOGO_NAME.fullmatch(file_name):
        return None
    try:
        root = branding_dir().resolve()
        raw = root / file_name
        if raw.is_symlink():
            return None
        candidate = raw.resolve()
    except (OSError, RuntimeError):
        return None
    if candidate.parent != root or candidate.is_symlink() or not candidate.is_file():
        return None
    return candidate


def logo_details() -> tuple[Path, str] | tuple[None, None]:
    saved = _load_server_file().get("branding", {})
    saved = saved if isinstance(saved, dict) else {}
    path = logo_file_path(saved.get("logo_file"))
    if path is None:
        return None, None
    suffix = path.suffix.lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}[suffix]
    return path, mime


def load_branding() -> dict:
    saved = _load_server_file().get("branding", {})
    saved = saved if isinstance(saved, dict) else {}
    raw_name = saved.get("project_name") or os.getenv("AMPLIFY_PROJECT_NAME", "")
    try:
        project_name = normalize_project_name(raw_name) if raw_name else DEFAULT_PROJECT_NAME
    except BrandingError:
        project_name = DEFAULT_PROJECT_NAME
    path, mime = logo_details()
    return {
        "project_name": project_name,
        "has_logo": path is not None,
        "logo_url": "/branding/logo" if path is not None else "",
        "logo_mime": mime or "",
    }


def save_project_name(value) -> dict:
    name = normalize_project_name(value)
    data = _load_server_file()
    current = data.get("branding")
    merged = dict(current) if isinstance(current, dict) else {}
    merged["project_name"] = name
    data["branding"] = merged
    save_server_config(data)
    return load_branding()


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 45 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    offset = 8
    dimensions = None
    first = True
    saw_image_data = False
    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        chunk_type = data[offset + 4:offset + 8]
        end = offset + 8 + length
        if end + 4 > len(data) or length > LOGO_MAX_BYTES:
            return None
        chunk = data[offset + 8:end]
        expected_crc = struct.unpack(">I", data[end:end + 4])[0]
        if zlib.crc32(chunk_type + chunk) & 0xFFFFFFFF != expected_crc:
            return None
        if first and (chunk_type != b"IHDR" or length != 13):
            return None
        if chunk_type == b"IHDR":
            width, height = struct.unpack(">II", chunk[:8])
            allowed_depths = {
                0: (1, 2, 4, 8, 16),
                2: (8, 16),
                3: (1, 2, 4, 8),
                4: (8, 16),
                6: (8, 16),
            }
            bit_depth, color_type, compression, filtering, interlace = chunk[8:13]
            if bit_depth not in allowed_depths.get(color_type, ()) \
                    or compression != 0 or filtering != 0 or interlace not in (0, 1):
                return None
            dimensions = width, height
        elif chunk_type == b"IDAT":
            saw_image_data = True
        elif chunk_type == b"IEND":
            return dimensions if length == 0 and saw_image_data and end + 4 == len(data) else None
        first = False
        offset = end + 4
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9":
        return None
    index = 2
    sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while index + 1 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        while index < len(data) and data[index] == 0xFF:
            index += 1
        if index >= len(data):
            return None
        marker = data[index]
        index += 1
        if marker in (0x01, 0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if index + 2 > len(data):
            return None
        length = int.from_bytes(data[index:index + 2], "big")
        if length < 2 or index + length > len(data):
            return None
        if marker in sof:
            if length < 7:
                return None
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            return width, height
        index += length
    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 20 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    if int.from_bytes(data[4:8], "little") + 8 != len(data):
        return None
    offset = 12
    dimensions = None
    saw_image = False
    while offset + 8 <= len(data):
        chunk = data[offset:offset + 4]
        length = int.from_bytes(data[offset + 4:offset + 8], "little")
        start = offset + 8
        end = start + length
        if end > len(data):
            return None
        payload = data[start:end]
        if chunk == b"VP8X" and length >= 10:
            dimensions = (
                1 + int.from_bytes(payload[4:7], "little"),
                1 + int.from_bytes(payload[7:10], "little"),
            )
        elif chunk == b"VP8 " and length >= 10 and payload[3:6] == b"\x9d\x01\x2a":
            dimensions = (
                int.from_bytes(payload[6:8], "little") & 0x3FFF,
                int.from_bytes(payload[8:10], "little") & 0x3FFF,
            )
            saw_image = True
        elif chunk == b"VP8L" and length >= 5 and payload[0] == 0x2F:
            bits = int.from_bytes(payload[1:5], "little")
            dimensions = 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
            saw_image = True
        offset = end + (length & 1)
        if offset > len(data):
            return None
    return dimensions if saw_image and offset == len(data) else None


def validate_logo(data: bytes) -> tuple[str, str, int, int]:
    if not isinstance(data, bytes) or not data:
        raise BrandingError("Choose a logo image")
    if len(data) > LOGO_MAX_BYTES:
        raise BrandingError("Logo image must be at most 2 MiB", 413)
    dimensions = _png_dimensions(data)
    if dimensions is not None:
        extension, mime = "png", "image/png"
    else:
        dimensions = _jpeg_dimensions(data)
        if dimensions is not None:
            extension, mime = "jpg", "image/jpeg"
        else:
            dimensions = _webp_dimensions(data)
            if dimensions is not None:
                extension, mime = "webp", "image/webp"
            else:
                raise BrandingError("Logo must be a valid PNG, JPEG, or WebP image")
    width, height = dimensions
    if not (1 <= width <= LOGO_MAX_WIDTH and 1 <= height <= LOGO_MAX_HEIGHT) \
            or width * height > LOGO_MAX_PIXELS:
        raise BrandingError("Logo dimensions must be within 4096 x 4096 and 16 megapixels")
    return extension, mime, width, height


def save_logo(data: bytes) -> dict:
    extension, _mime, _width, _height = validate_logo(data)
    root = branding_dir()
    file_name = f"logo-{uuid.uuid4().hex}.{extension}"
    new_path = root / file_name
    temporary = root / f".{file_name}.part"
    try:
        temporary.write_bytes(data)
        os.replace(temporary, new_path)
        config = _load_server_file()
        current = config.get("branding")
        merged = dict(current) if isinstance(current, dict) else {}
        old_name = merged.get("logo_file")
        merged["logo_file"] = file_name
        config["branding"] = merged
        try:
            save_server_config(config)
        except OSError:
            new_path.unlink(missing_ok=True)
            raise
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise BrandingError("The logo could not be stored", 500) from exc
    old_path = logo_file_path(old_name)
    if old_path and old_path != new_path:
        old_path.unlink(missing_ok=True)
    return load_branding()


def remove_logo() -> dict:
    data = _load_server_file()
    current = data.get("branding")
    merged = dict(current) if isinstance(current, dict) else {}
    old_path = logo_file_path(merged.pop("logo_file", None))
    data["branding"] = merged
    save_server_config(data)
    if old_path:
        old_path.unlink(missing_ok=True)
    return load_branding()
