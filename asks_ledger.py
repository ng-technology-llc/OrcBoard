"""Prefix rules that tell Owner words from board or lead-skill messages.

The old asks ledger itself was deleted in #2463; only these prefix matchers
remain for contract checks and copies in tools/hooks/catchup_hook.py and the UI.
"""

from __future__ import annotations

import re

NON_OWNER_PREFIXES = (
    "TAKEOVER ",
    "RESUME：",
    "<task-notification>",
    "<bash-input>",
    "!",
)

_FROM_LEAD = re.compile(
    r"^来自\s*[^\n：:（(]{1,30}?(?:lead|领队)\s*(?:[：:（(])",
    re.I,
)


_HC_PREFIX = re.compile(r"^<hc(?:[-_][a-z0-9_-]+)?(?:\s|>|/>|$)", re.I)


def is_owner_message(message):
    """True when the message was typed by the Owner rather than injected by another source."""
    if not isinstance(message, dict) or message.get("isMeta") is True:
        return False
    role = message.get("role")
    if role is not None and role != "user":
        return False
    origin = message.get("origin")
    if isinstance(origin, dict) and origin.get("kind") and origin.get("kind") != "human":
        return False
    text = str(message.get("text") or "").lstrip()
    if not text:
        return False
    if text.startswith(BOARD_PREFIXES) or _NOTICE.match(text) or _HC_PREFIX.match(text):
        return False
    if any(text.startswith(prefix) for prefix in NON_OWNER_PREFIXES):
        return False
    return not _FROM_LEAD.match(text)


# #486: rules that tell a message opening is not new Owner words to track.
# #672: the board sends the Owner's words with nothing in front, so they go the way words typed in the terminal go.
# 【看板 · 单聊】 is the opening it used before; lines that carry it are skipped as before, so nothing old comes back.
BOARD_PREFIXES = ("【看板 · 单聊】", "【看板 · 群发】", "【看板 · 查询】", "【看板自动消息】")
_NOTICE = re.compile(r"^来自\s*[^\n：:（(]{1,60}?\s*的通知\s*[（(：:]")
_ANSWER_CARD = re.compile(r"^(?:回答\s*Q\s*\d+|回答\s*[「“]|选\s*[A-Za-z0-9]+\s*[：:]|按建议\s*[：:])", re.I)


def not_new_words(text):
    """Why this whole Owner message is not something to track, or None.

    "answer_card": a reply to one of the lead's questions. "other_source": the Owner did not type it (another lead's
    notice, the board's own messages, a relay prefix). Decided from the message's opening only.
    """
    opening = str(text or "").lstrip()
    if not opening:
        return None
    if _ANSWER_CARD.match(opening):
        return "answer_card"
    if (
        opening.startswith(BOARD_PREFIXES)
        or _NOTICE.match(opening)
        or _HC_PREFIX.match(opening)
        or any(opening.startswith(prefix) for prefix in NON_OWNER_PREFIXES)
        or _FROM_LEAD.match(opening)
    ):
        return "other_source"
    return None
