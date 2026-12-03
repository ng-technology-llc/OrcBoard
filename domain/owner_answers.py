"""Recognition of Owner answers and lead waiting lists from conversation."""

from __future__ import annotations

import re
from datetime import datetime

from common import timefmt
from domain.chat import same_lead_turn
from domain.lead_asks import is_clarification_answer, lead_ask_state
from domain.question_text import (
    _LEAD_ASK_LIST,
    _LEAD_WAITING_ISSUE,
    _MARKDOWN_HEADING,
    _OWNER_ANSWER,
    _OWNER_ANSWER_LINE,
    _lead_waiting_head,
    _plain_lead_text,
    similar_questions,
)

CHAT_RETENTION_SECONDS = 7 * 86400
ANSWER_LEAD_SECONDS = 7 * 86400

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


def _answer_record(question, answer, at):
    question = str(question or "").strip()
    answer = str(answer or "").strip()
    if not question or not answer or is_clarification_answer(answer):
        return None
    return {"question": question, "answer": answer, "at": at}


def owner_answers(text):
    """Each ``回答「Q」：A`` line of one Owner message, as (question, answer).

    A line without the prefix continues the answer above it, so a multi-line
    answer stays whole and a batch of answers gives one pair per line.
    """
    found = []
    for line in str(text or "").split("\n"):
        match = _OWNER_ANSWER_LINE.match(line)
        if match:
            found.append([match.group("question"), match.group("answer")])
        elif found:
            found[-1][1] = f"{found[-1][1]}\n{line}"
    return [(question, answer.strip()) for question, answer in found]


def answered_questions(chat, now=None):
    """Recover explicit and chat-only answers from one lead conversation.

    Explicit ``回答「Q」：A`` messages are answers. A normal Owner message also
    answers the lead's open asks when the next lead reply no longer lists them.
    """
    now = timefmt.utc_now().timestamp() if now is None else float(now)
    cutoff = now - ANSWER_LEAD_SECONDS
    items = [item for item in (chat or []) if isinstance(item, dict)]
    records = []
    previous_asks = []
    owner_reply = None

    def remember(question, answer, at):
        record = _answer_record(question, answer, at)
        if record and record not in records:
            records.append(record)

    def flush_lead(item):
        nonlocal previous_asks, owner_reply
        state = lead_ask_state(item.get("text"), item.get("at"))
        current = state["asks"] if state["fixed"] else []
        if owner_reply is not None and previous_asks:
            for ask in previous_asks:
                question = str(ask.get("question") or "").strip()
                if question and not any(
                    similar_questions(question, listed.get("question"))
                    for listed in current
                ):
                    remember(question, "（聊天中回复）", owner_reply.get("at"))
        previous_asks = [dict(ask) for ask in current]
        owner_reply = None

    pending_lead = None
    for item in items:
        who = item.get("who")
        text = item.get("text")
        at = item.get("at")
        ts = _message_ts(item)
        if ts is not None and ts < cutoff:
            pending_lead = None
            previous_asks = []
            owner_reply = None
            continue
        if who == "lead" and isinstance(text, str):
            if pending_lead is not None and not same_lead_turn(pending_lead, item):
                flush_lead(pending_lead)
            pending_lead = item
            continue
        if pending_lead is not None:
            flush_lead(pending_lead)
            pending_lead = None
        if who == "you" and isinstance(text, str):
            explicit = _OWNER_ANSWER.match(text)
            if explicit:
                for question, answer in owner_answers(text):
                    if not is_clarification_answer(answer):
                        remember(question, answer, at)
                owner_reply = None
            elif not is_clarification_answer(text):
                owner_reply = {"text": text, "at": at}
    if pending_lead is not None:
        flush_lead(pending_lead)
    return records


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
