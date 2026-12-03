"""UI distribution resolver for compiled frontend assets."""

import os
from pathlib import Path
from urllib.parse import unquote

import jobs.ui_publish

BUILD_PENDING_MESSAGE = "新页面还没编好，看 orcboard ui-build 的输出\n"

ROOT_WHITELIST = frozenset({"manifest.webmanifest", "favicon.ico", "sw.js", "icons/*"})
ROOT_WHITELIST_FILES = frozenset({"manifest.webmanifest", "favicon.ico", "sw.js"})
ROOT_WHITELIST_PREFIXES = ("icons/",)


def is_whitelisted_root(path: str) -> bool:
    """Return True if path matches whitelisted root assets (manifest, favicon, sw.js, icons/*)."""
    if "\x00" in path:
        return False
    decoded = unquote(path)
    if "\x00" in decoded:
        return False
    clean = decoded.lstrip("/")
    if clean in ROOT_WHITELIST_FILES:
        return True
    return any(clean.startswith(p) and len(clean) > len(p) for p in ROOT_WHITELIST_PREFIXES)


def get_ui_dir() -> Path:
    # 缺省目录的规则在 jobs/ui_publish.py，发布端和服务端共用一处（#1466）
    return jobs.ui_publish.get_ui_dir()


def current_version(ui_dir: Path | None = None) -> str:
    """Return the directory name that current points to, or empty string if not present."""
    if ui_dir is None:
        ui_dir = get_ui_dir()
    current = ui_dir / "current"
    try:
        if not current.exists():
            return ""
        real_current = Path(os.path.realpath(current))
        real_ui_dir = Path(os.path.realpath(ui_dir))
        if not real_current.is_relative_to(real_ui_dir):
            return ""
        if real_current == real_ui_dir:
            return ""
        if not real_current.is_dir():
            return ""
        return real_current.name
    except (ValueError, OSError):
        return ""


def has_current(ui_dir: Path | None = None) -> bool:
    """Return True if current exists and points to a directory inside ui_dir."""
    return bool(current_version(ui_dir))


def resolve(path: str, ui_dir: Path | None = None) -> Path | None:
    """Resolve a request path to a file inside the current distribution directory.

    Maps '/' to 'current/index.html', and '/assets/<name>' to 'current/assets/<name>'.
    Uses os.path.realpath to ensure the target does not escape UI_DIR.
    Returns None for any invalid path, nonexistent file, or path escaping UI_DIR.
    """
    if ui_dir is None:
        ui_dir = get_ui_dir()

    if "\x00" in path:
        return None

    decoded = unquote(path)
    if "\x00" in decoded:
        return None

    if decoded == "/" or decoded == "":
        rel_parts = ("index.html",)
    elif decoded.startswith("/assets/"):
        name = decoded[len("/assets/"):]
        if not name or name.startswith("/"):
            return None
        rel_parts = ("assets", name)
    elif is_whitelisted_root(decoded):
        clean = decoded.lstrip("/")
        parts = clean.split("/")
        if any(p in ("", ".", "..") for p in parts):
            return None
        rel_parts = tuple(parts)
    else:
        return None

    try:
        current = ui_dir / "current"
        if not current.exists():
            return None

        real_ui_dir = Path(os.path.realpath(ui_dir))
        real_current = Path(os.path.realpath(current))
        if not real_current.is_relative_to(real_ui_dir) or real_current == real_ui_dir:
            return None

        # Resolve candidate path using realpath to prevent escape via .. or symlinks
        target = current
        for part in rel_parts:
            target = target / part

        real_target = Path(os.path.realpath(target))
        if not real_target.is_relative_to(real_ui_dir):
            return None
        if not real_target.is_file():
            return None
        return real_target
    except (ValueError, OSError):
        return None
