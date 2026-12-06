"""Recognition of lead waiting lists and recent lead turns from conversation."""

from __future__ import annotations

import re
from datetime import datetime

from common import timefmt

CHAT_RETENTION_SECONDS = 7 * 86400

_LEAD_ASK_LIST = re.compile(r"^\s*(?:\d+[.、)]|[-*+])\s+(.+)$")
_LEAD_WAITING_HEAD = re.compile(
    r"^(在等你、现在不用回的|在等你|等你动手)\s*[：:]\s*(.*)$"
)
_LEAD_WAITING_ISSUE = re.compile(r"#(\d+)")
_MARKDOWN_HEADING = re.compile(r"^\s{0,3}#{1,6}\s")


def _plain_lead_text(text):
    text = str(text or "").strip()
    text = re.sub(r"^\s*[-*+]\s+", "", text)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"^`([^`]*)`$", r"\1", text)
    return text.strip()


def _lead_waiting_head(line):
    """The text after a 「在等你、现在不用回的：」 heading, or None when the line is something else."""
    raw = str(line or "").strip()
    if not raw:
        return None
    if raw.startswith(">"):
        raw = raw.lstrip(">").strip()
    raw = _MARKDOWN_HEADING.sub("", raw)
    match = _LEAD_WAITING_HEAD.match(_plain_lead_text(raw))
    return match[2] if match else None


def _message_ts(message):
    value = (message or {}).get("at")
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def recent_leads(chat, now=None):
    """Lead messages from the last seven days, oldest first."""
    now = timefmt.utc_now().timestamp() if now is None else float(now)
    cutoff = now - CHAT_RETENTION_SECONDS
    found = []
    for item in chat or []:
        if not isinstance(item, dict) or item.get("who") != "lead":
            continue
        if not isinstance(item.get("text"), str):
            continue
        ts = _message_ts(item)
        if ts is not None and ts < cutoff:
            continue
        found.append({"text": item["text"], "at": item.get("at")})
    return found


def parse_lead_waiting(text):
    """Items listed after 「在等你、现在不用回的：」 in one lead message.

    Each item is {"text": the item as written, "issue": its first #N or None}. The list ends at
    a blank line, the next heading, or a line that is neither a list item nor an indented
    continuation. Only the lead's latest message is passed in by the caller.
    """
    if not isinstance(text, str):
        return []
    lines = text.splitlines()
    start = None
    inline = ""
    for index, line in enumerate(lines):
        rest = _lead_waiting_head(line)
        if rest is not None:
            start, inline = index, rest.strip()
            break
    if start is None:
        return []

    raw_items = []
    current = inline
    for line in lines[start + 1:]:
        if not line.strip():
            break
        if _MARKDOWN_HEADING.match(line) or _lead_waiting_head(line) is not None:
            break
        match = _LEAD_ASK_LIST.match(line)
        if match:
            if current:
                raw_items.append(current)
            current = match[1].strip()
        elif current and line[:1].isspace():
            current += " " + line.strip()
        else:
            break
    if current:
        raw_items.append(current)

    items = []
    for raw in raw_items:
        body = _plain_lead_text(raw)
        if not body:
            continue
        found = _LEAD_WAITING_ISSUE.search(body)
        items.append({"text": body, "issue": int(found[1]) if found else None})
    return items
