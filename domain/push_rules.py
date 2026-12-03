"""Pure-function Web Push notification decision rules (#2553).

This module is strictly pure: no clock access, no external process execution,
no file I/O, and no global state.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TZ = "America/Los_Angeles"
NIGHT_START_HOUR = 22
NIGHT_END_HOUR = 8
COOLDOWN_SECONDS = 600
MAX_PUSHED = 500
SINGLE_TITLE_LIMIT = 60
MULTI_TITLE_LIMIT = 30
MULTI_MAX_LINES = 3

_UNRESERVED_BYTES = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-~"
)


def _pacific_tz():
    try:
        return ZoneInfo(DEFAULT_TZ)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=-8))


def _parse_dt(val) -> datetime | None:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _is_night(now_dt: datetime) -> bool:
    pt_dt = now_dt.astimezone(_pacific_tz())
    return pt_dt.hour >= NIGHT_START_HOUR or pt_dt.hour < NIGHT_END_HOUR


def _percent_encode(text: str) -> str:
    """Percent-encode UTF-8 bytes matching urllib.parse.quote(text, safe='')."""
    out: list[str] = []
    for byte in text.encode("utf-8"):
        if byte in _UNRESERVED_BYTES:
            out.append(chr(byte))
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def _normalize_state(state) -> tuple[dict[str, str], str | None]:
    if not isinstance(state, dict):
        return {}, None
    raw_pushed = state.get("pushed")
    if isinstance(raw_pushed, dict):
        pushed = {
            k: v
            for k, v in raw_pushed.items()
            if isinstance(k, str) and k and isinstance(v, str) and v
        }
    else:
        pushed = {}
    raw_last = state.get("last_sent_at")
    last_sent_at = (
        raw_last
        if isinstance(raw_last, str) and _parse_dt(raw_last) is not None
        else None
    )
    return pushed, last_sent_at


def ident(item: dict) -> str:
    """Extract the identifier segment from an item's key and project only."""
    if not isinstance(item, dict):
        return ""
    key = item.get("key")
    project = item.get("project")
    if not isinstance(key, str) or not isinstance(project, str):
        return ""
    prefix = f"{project}:"
    last_colon = key.rfind(":")
    if key.startswith(prefix) and last_colon >= len(prefix):
        return key[len(prefix) : last_colon]
    if last_colon > 0:
        head = key[:last_colon]
        first_colon = head.find(":")
        return head[first_colon + 1 :] if first_colon >= 0 else ""
    return ""


def kind(item: dict) -> str:
    """Classify an item purely from the identifier segment of its key."""
    id_part = ident(item)
    if id_part == "operate":
        return "operate"
    if id_part.startswith("dialog:"):
        return "dialog"
    if id_part.startswith("held:"):
        return "held"
    if id_part.startswith("held-ans:"):
        return "held-ans"
    return "decide"


def stable_id(item: dict) -> str:
    """Return the deduplication identity: full key for operate, key without version otherwise."""
    if not isinstance(item, dict):
        return ""
    key = item.get("key")
    if not isinstance(key, str) or not key:
        return ""
    if kind(item) == "operate":
        return key
    return key.rsplit(":", 1)[0]


def prune(state, items) -> dict:
    """Return a new state keeping only pushed entries still in wait (all != True)."""
    pushed, last_sent_at = _normalize_state(state)
    active_ids = {
        sid
        for item in (items or ())
        if isinstance(item, dict)
        and item.get("section") == "wait"
        and not item.get("all")
        and (sid := stable_id(item))
    }
    return {
        "pushed": {sid: ts for sid, ts in pushed.items() if sid in active_ids},
        "last_sent_at": last_sent_at,
    }


def _is_unseen_wait(item: dict, pushed: dict[str, str]) -> bool:
    if item.get("section") != "wait" or item.get("all"):
        return False
    seen_at = item.get("seen_at")
    if isinstance(seen_at, str):
        seen_at = seen_at.strip()
    if seen_at:
        return False
    sid = stable_id(item)
    return bool(sid) and sid not in pushed


def _clip_title(text: str, limit: int) -> str:
    if len(text) > limit:
        return f"{text[: limit - 1]}…"
    return text


def _item_line(item: dict, title_limit: int) -> str:
    project = str(item.get("project") or "")
    title = _clip_title(str(item.get("title") or ""), title_limit)
    return f"{project}：{title}"


def _single_body(item: dict) -> str:
    item_kind = kind(item)
    if item_kind == "operate":
        return "待你操作"
    if item_kind == "held":
        return str(item.get("blocker") or "")
    return "待你决定"


def _single_url(item: dict, project_ids) -> str:
    item_kind = kind(item)
    if item_kind in ("operate", "held"):
        project = item.get("project")
        pid = (
            project_ids.get(project)
            if isinstance(project_ids, dict) and isinstance(project, str)
            else None
        )
        if isinstance(pid, str) and pid.strip():
            return f"/#leads/{_percent_encode(pid.strip())}"
        return "/#inbox"
    id_part = ident(item)
    if item_kind == "dialog":
        target = id_part[len("dialog:") :]
    elif item_kind == "held-ans":
        target = id_part[len("held-ans:") :]
    else:
        target = id_part
    if not target:
        return "/#inbox"
    return f"/#inbox/{_percent_encode(target)}"


def plan(items, project_ids, state, now, board_open) -> dict | None:
    """Decide whether to push this round and build the notification payload."""
    now_dt = _parse_dt(now)
    if now_dt is None:
        raise ValueError("now must be a datetime or ISO timestamp")
    pushed, last_sent_at = _normalize_state(state)
    candidates = [
        item
        for item in (items or ())
        if isinstance(item, dict) and _is_unseen_wait(item, pushed)
    ]
    if not candidates or board_open or _is_night(now_dt):
        return None
    if last_sent_at is not None:
        last_dt = _parse_dt(last_sent_at)
        if last_dt is not None and (now_dt - last_dt).total_seconds() < COOLDOWN_SECONDS:
            return None

    ids = [stable_id(item) for item in candidates]
    if len(candidates) == 1:
        item = candidates[0]
        return {
            "title": _item_line(item, SINGLE_TITLE_LIMIT),
            "body": _single_body(item),
            "url": _single_url(item, project_ids),
            "ids": ids,
        }

    lines = [_item_line(item, MULTI_TITLE_LIMIT) for item in candidates[:MULTI_MAX_LINES]]
    if len(candidates) > MULTI_MAX_LINES:
        lines.append(f"另有 {len(candidates) - MULTI_MAX_LINES} 项")
    return {
        "title": f"{len(candidates)} 项待你处理",
        "body": "\n".join(lines),
        "url": "/#inbox",
        "ids": ids,
    }


def _ts_sort_key(iso: str) -> tuple[int, float]:
    dt = _parse_dt(iso)
    if dt is None:
        return (0, 0.0)
    return (1, dt.timestamp())


def mark_sent(state, message, now) -> dict:
    """Return a new state recording sent ids and last_sent_at, capped at 500."""
    now_dt = _parse_dt(now)
    if now_dt is None:
        raise ValueError("now must be a datetime or ISO timestamp")
    now_iso = now_dt.isoformat()
    pushed, _ = _normalize_state(state)
    new_pushed = dict(pushed)
    msg_ids = message.get("ids") if isinstance(message, dict) else None
    if isinstance(msg_ids, (list, tuple, set)):
        for sid in msg_ids:
            if isinstance(sid, str) and sid:
                if sid in new_pushed:
                    del new_pushed[sid]
                new_pushed[sid] = now_iso
    if len(new_pushed) > MAX_PUSHED:
        excess = len(new_pushed) - MAX_PUSHED
        ranked = sorted(
            enumerate(new_pushed.items()),
            key=lambda entry: (_ts_sort_key(entry[1][1]), entry[0]),
        )
        drop_keys = {entry[1][0] for entry in ranked[:excess]}
        new_pushed = {k: v for k, v in new_pushed.items() if k not in drop_keys}
    return {
        "pushed": new_pushed,
        "last_sent_at": now_iso,
    }
