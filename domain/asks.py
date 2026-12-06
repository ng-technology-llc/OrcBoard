"""Lead question cards, identifiers, and lifecycle constants."""

import hashlib

from common.timefmt import _parse_ts

NEEDS_YOU = {"done", "blocked"}
WAIT_ALERT_SECONDS = 30 * 60
SHELVE_SECONDS = 12 * 3600  # a question untouched this long is shelved: kept, but out of the 等你 count
LEAD_ANSWER_SECONDS = 3 * 86400
LEAD_ANSWERED_SECONDS = 7 * 86400
CLARIFY_REPLY = "没看懂，请按 要定什么→建议→好处→坏处 重新问，并说明选是和选不是各会发生什么。"

# A wait the board only guessed from the words of a stopped agent's last reply (#425): shown, never red, never counted.
INFERRED_WAIT_LABEL = "看板推断：可能在等你"


def resolve_lead_question(report=None, last_reply=None, pending_tool=None, status=None):
    """Determine what question lead is waiting on you for.

    Order:
    1. First unanswered ask in lead report (if report exists and is not stale).
    2. When lead is blocked on a terminal prompt and the last message in transcript is a pending tool call:
       - If AskUserQuestion, take its first question.
       - If other tool, 'lead 在终端等你批准：<工具名>'.
    3. Otherwise fallback to 'lead 正在等你的回复'.
    """
    if report and not report.get("stale"):
        asks = report.get("asks") or []
        unanswered = [
            a for a in asks
            if isinstance(a, dict) and not a.get("answered") and a.get("question") and a["question"].strip()
        ]
        if unanswered:
            q = unanswered[0]["question"].strip()
            return f"lead 请你决定：{q}"

    if status == "blocked" and pending_tool:
        name = pending_tool.get("name")
        if name == "AskUserQuestion":
            inp = pending_tool.get("input") or {}
            questions = inp.get("questions") or []
            first_q = None
            if isinstance(questions, list) and questions:
                first_q = questions[0].get("question") if isinstance(questions[0], dict) else str(questions[0])
            elif isinstance(inp.get("question"), str):
                first_q = inp["question"]
            if first_q and first_q.strip():
                clean_q = first_q.strip()
                if len(clean_q) > 60:
                    clean_q = clean_q[:60] + "…"
                return f"lead 请你决定：{clean_q}"
        elif name:
            return f"lead 在终端等你批准：{name}"

    return "lead 正在等你的回复"


def terminal_approval(pending_tool=None):
    """The terminal tool approval a blocked lead is waiting on, if any."""
    if not isinstance(pending_tool, dict):
        return None
    name = str(pending_tool.get("name") or "").strip()
    if not name or name == "AskUserQuestion":
        return None
    return {"name": name}


def ask_id(ask):
    """Stable identifier for one question in a report."""
    existing = str((ask or {}).get("ask_id") or "")
    if existing:
        return existing
    from_at = str((ask or {}).get("from_at") or "")
    question = str((ask or {}).get("question") or "")
    return hashlib.sha1((from_at + question).encode("utf-8")).hexdigest()[:12]


def card_key(ask):
    """Stable identifier for one question card, kept when the lead re-lists it.

    `ask_id` changes with every lead message that lists the question, so the
    browser keys its own card state (expanded details, drafts, later) by this.
    """
    ask = ask or {}
    base = str(ask.get("first_asked_at") or ask.get("from_at") or "")
    q = str(ask.get("q") or "").strip()
    identity = f"{q}\n{str(ask.get('title') or '').strip()}" if q else str(ask.get("question") or "")
    return hashlib.sha1((base + "\n" + identity).encode("utf-8")).hexdigest()[:12]


def ask_dismissed(ask, dismissed):
    """Whether an ask was manually dismissed by id or by its source and exact question."""
    if ask_id(ask) in dismissed:
        return True
    from_at = str(ask.get("from_at") or "")
    question = str(ask.get("question") or "")
    return any(
        isinstance(record, dict)
        and str(record.get("from_at") or "") == from_at
        and str(record.get("question") or "") == question
        for record in dismissed.values()
    )


def _answered_recent(record, now):
    answered_at = _parse_ts((record or {}).get("at"))
    return answered_at is None or now - answered_at <= LEAD_ANSWERED_SECONDS


def matching_answer(question, answered, now):
    """The latest recent answer for the same decision, if any."""
    target = str(question or "").strip()
    if not target:
        return None
    found = None
    for record in answered or ():
        if not isinstance(record, dict) or not _answered_recent(record, now):
            continue
        if str(record.get("question") or "").strip() == target:
            found = record
    return found


def _answer_text(record):
    """The answer as the Owner said it, not the ask-card reply payload."""
    for key in ("text", "option"):
        value = (record or {}).get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    label = (record or {}).get("label")
    if isinstance(label, str) and label.strip():
        return label.strip()
    option = (record or {}).get("option")
    if isinstance(option, int) and not isinstance(option, bool):
        return f"选项 {option + 1}"
    return ""


def request_recommendation(ask):
    """The exact grilling request for a card whose lead did not recommend an answer."""
    number = str((ask or {}).get("q") or "").strip()
    title = str((ask or {}).get("title") or (ask or {}).get("question") or "").strip()
    head = f"回答 Q{number.removeprefix('Q')}" if number and title else "回答"
    return f"{head}「{title}」：请按 grilling 格式重问这道题，给推荐答案和理由。"


LEAD_ASK_CLEARED_LOG = 30      # per lead, recent clears shown beside the cards
INFERRED_ASK_SECONDS = 24 * 3600   # a question guessed from a lead's words is dropped this long after it was asked
OPERATE_PREFIX = "待你操作："


def _brief_operate(report, last_lead_at, covered_ts, now):
    """What the brief says the lead asked the Owner to do, while it still holds (#681).

    The brief's own `operate`; else a request to act that a brief from before #681 still lists as an ask, but only
    when it is the lead's latest message (a carried one is old). Nothing once the brief is INFERRED_ASK_SECONDS old.
    """
    if covered_ts is not None and now - covered_ts >= INFERRED_ASK_SECONDS:
        return ""
    operate = str((report or {}).get("operate") or "").strip()
    if operate:
        return operate
    import infer
    for ask in (report or {}).get("asks") or ():
        if (
            isinstance(ask, dict) and infer.asks_owner_to_operate(ask)
            and str(ask.get("from_at") or "") == str(last_lead_at or "")
        ):
            return infer.operate_text(ask)
    return ""


def reopen_dismissed_ask(tracker, wid, answer_id):
    """Undoing a dismissal writes its card back; the clear stays in the log."""
    for record in (tracker.lead_ask_records.get(wid) or {}).values():
        cleared = record.get("cleared") or {}
        if cleared.get("reason") == "dismissed" and ask_id(record["ask"]) == answer_id:
            record["cleared"] = None
