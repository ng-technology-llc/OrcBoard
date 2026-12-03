"""Read-only file resolution for GET /show/<token>/<file> (#2272)."""

import os
from pathlib import Path
import re
from urllib.parse import unquote

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
DEFAULT_SHOW_DIR = "~/.local/state/orcboard/show"

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".mp4": "video/mp4",
}

# Served in pieces with HTTP Range: iPhone Safari will not play an mp4 without 206 replies (#2409).
RANGE_EXTENSIONS = frozenset({".mp4"})
RANGE_RE = re.compile(r"(\d*)-(\d*)")
UNSATISFIABLE = "unsatisfiable"

CSP_EXTENSIONS = frozenset({".html", ".svg"})
VIEW_ONLY_CSP = (
    "default-src 'self' 'unsafe-inline' data:; "
    "script-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'; "
    "frame-src 'none'"
)
BASE_HEADERS = {"X-Content-Type-Options": "nosniff"}


def get_show_dir() -> Path:
    """Return the show root directory from ORCBOARD_SHOW_DIR or the default path."""
    raw = os.environ.get("ORCBOARD_SHOW_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path(DEFAULT_SHOW_DIR).expanduser()


def _resolve_token_dir(root: Path, token: str) -> Path | None:
    """Validate token and ensure root/token is a real directory inside root."""
    if not TOKEN_RE.fullmatch(token):
        return None
    try:
        real_root = Path(os.path.realpath(root))
        if not real_root.is_dir():
            return None
        token_dir = root / token
        if token_dir.is_symlink():
            return None
        real_token = Path(os.path.realpath(token_dir))
        if not real_token.is_dir():
            return None
        if real_token.parent != real_root or not real_token.is_relative_to(real_root):
            return None
        return real_token
    except (ValueError, OSError):
        return None


def _decode_filename(raw_name: str) -> str | None:
    """Reject NUL bytes, unquote once, and validate the single decoded filename."""
    if "\x00" in raw_name:
        return None
    name = unquote(raw_name)
    if "\x00" in name:
        return None
    if not name or "/" in name or ".." in name or name.startswith("."):
        return None
    return name


def parse_range(header: str | None, total: int):
    """One Range header against a file of `total` bytes (RFC 9110 §14.1.2) → (start, end) inclusive, UNSATISFIABLE
    (416), or None (no usable range: send the whole file). Only a single `bytes=a-b`, `bytes=a-` or `bytes=-n` counts;
    several ranges, another unit or a malformed spec are ignored. Only a start at or past the end is unsatisfiable;
    an end past it is cut to the last byte."""
    if not header:
        return None
    unit, sep, spec = header.partition("=")
    if not sep or unit.strip().lower() != "bytes" or "," in spec:
        return None
    m = RANGE_RE.fullmatch(spec.strip())
    if m is None:
        return None
    first, last = m.groups()
    if not first:
        if not last:
            return None
        length = int(last)
        if length == 0 or total == 0:
            return UNSATISFIABLE
        return max(total - length, 0), total - 1
    start = int(first)
    end = int(last) if last else total - 1
    if last and end < start:
        return None
    if start >= total:
        return UNSATISFIABLE
    return start, min(end, total - 1)


def _not_found():
    return "not_found", None, None, dict(BASE_HEADERS)


def resolve(url_path: str, show_dir: Path | None = None):
    """Resolve a /show/... request path into (kind, target, content_type, headers)."""
    if "\x00" in url_path or not url_path.startswith("/show/"):
        return _not_found()
    rest = url_path[len("/show/"):]
    root = show_dir if show_dir is not None else get_show_dir()

    if "/" not in rest:
        if _resolve_token_dir(root, rest) is None:
            return _not_found()
        location = f"/show/{rest}/"
        return "redirect", location, None, {**BASE_HEADERS, "Location": location}

    token, raw_name = rest.split("/", 1)
    real_token = _resolve_token_dir(root, token)
    if real_token is None:
        return _not_found()

    name = "index.html" if raw_name == "" else _decode_filename(raw_name)
    if name is None:
        return _not_found()

    suffix = Path(name).suffix.lower()
    ctype = MIME_TYPES.get(suffix)
    if ctype is None:
        return _not_found()

    try:
        real_target = Path(os.path.realpath(real_token / name))
        if (
            real_target.parent != real_token
            or real_target.name.startswith(".")
            or real_target.suffix.lower() not in MIME_TYPES
            or not real_target.is_file()
        ):
            return _not_found()
    except (ValueError, OSError):
        return _not_found()

    headers = dict(BASE_HEADERS)
    if suffix in CSP_EXTENSIONS:
        headers["Content-Security-Policy"] = VIEW_ONLY_CSP
    return "ok", real_target, ctype, headers


_exported = (
    TOKEN_RE,
    DEFAULT_SHOW_DIR,
    MIME_TYPES,
    RANGE_EXTENSIONS,
    UNSATISFIABLE,
    parse_range,
    CSP_EXTENSIONS,
    VIEW_ONLY_CSP,
    BASE_HEADERS,
    get_show_dir,
    resolve,
)
