"""Static assets and frontend versioning."""

import os
from pathlib import Path
import time

import readonly
import web.ui_dist

PAGE = Path(__file__).resolve().parent.parent / "index.html"
STATIC = Path(__file__).resolve().parent.parent / "static"
if readonly.ENABLED and os.environ.get("ORCBOARD_STATIC_DIR"):
    STATIC = Path(os.environ["ORCBOARD_STATIC_DIR"]).resolve()

ALLOWED_EXTENSIONS = {
    ".js",
    ".css",
    ".webmanifest",
    ".png",
    ".svg",
    ".woff2",
    ".ico",
    ".map",
}

MIME_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
    ".map": "application/json; charset=utf-8",
}


def frontend_version():
    """Return the frontend version: the directory name `current` points to.

    Empty string when `current` does not exist.
    """
    return web.ui_dist.current_version()


def __getattr__(name):
    if name == "UI_VERSION":
        return frontend_version()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_exported = (PAGE, STATIC, frontend_version, ALLOWED_EXTENSIONS, MIME_TYPES)
