"""Layer-1 fail-closed reader for <coord-dir>/dispatch-paused.json (#271).

Pure standard library, tier-1 common module: never leaks local absolute paths
in error strings or reasons.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DISPATCH_PAUSED_FILE = "dispatch-paused.json"


def _absent_state() -> dict[str, Any]:
    return {
        "present": False,
        "paused": False,
        "pause_merge": False,
        "reason": "",
        "paused_at": None,
        "by": None,
        "error": None,
    }


def _fail_closed(reason: str, error: str) -> dict[str, Any]:
    return {
        "present": True,
        "paused": True,
        "pause_merge": True,
        "reason": reason,
        "paused_at": None,
        "by": None,
        "error": error,
    }


def read_dispatch_paused(coord_dir: Path | str | None) -> dict[str, Any]:
    """Read <coord-dir>/dispatch-paused.json; fail closed when unreadable/invalid."""
    if coord_dir is None or coord_dir == "":
        return _absent_state()
    path = Path(coord_dir) / DISPATCH_PAUSED_FILE
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        try:
            is_link = path.is_symlink()
        except OSError as exc:
            exc_name = type(exc).__name__
            return _fail_closed(f"{DISPATCH_PAUSED_FILE} unreadable ({exc_name})", exc_name)
        if is_link:
            return _fail_closed(f"{DISPATCH_PAUSED_FILE} broken symlink", "broken symlink")
        return _absent_state()
    except (OSError, UnicodeDecodeError) as exc:
        exc_name = type(exc).__name__
        return _fail_closed(f"{DISPATCH_PAUSED_FILE} unreadable ({exc_name})", exc_name)

    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        exc_name = type(exc).__name__
        return _fail_closed(f"{DISPATCH_PAUSED_FILE} malformed ({exc_name})", exc_name)
    if not isinstance(data, dict):
        return _fail_closed(
            f"{DISPATCH_PAUSED_FILE} root must be an object",
            "root must be an object",
        )

    paused_raw = data.get("paused", False)
    pause_merge_raw = data.get("pause_merge", False)
    if not isinstance(paused_raw, bool):
        return _fail_closed(
            f"{DISPATCH_PAUSED_FILE} paused must be a boolean",
            "paused must be a boolean",
        )
    if not isinstance(pause_merge_raw, bool):
        return _fail_closed(
            f"{DISPATCH_PAUSED_FILE} pause_merge must be a boolean",
            "pause_merge must be a boolean",
        )

    reason = data.get("reason")
    return {
        "present": True,
        "paused": paused_raw,
        "pause_merge": pause_merge_raw,
        "reason": reason.strip() if isinstance(reason, str) else "",
        "paused_at": data.get("paused_at") if isinstance(data.get("paused_at"), str) else None,
        "by": data.get("by") if isinstance(data.get("by"), str) else None,
        "error": None,
    }
