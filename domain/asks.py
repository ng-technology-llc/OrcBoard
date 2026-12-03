"""Lead questions, ask recognition, and lifecycle tracking."""

import hashlib
import re

import lead_questions
from domain import lead_asks, question_text

from common.log import _log_line
from common.timefmt import _iso_at, _parse_ts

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
    2. When report is stale or asks is empty: last question ending with '?' or '？' in lead's last reply,
       without markdown, truncated to 60 chars.
    3. When lead is blocked on a terminal prompt and the last message in transcript is a pending tool call:
       - If AskUserQuestion, take its first question.
       - If other tool, 'lead 在终端等你批准：<工具名>'.
    4. Otherwise fallback to 'lead 正在等你的回复'.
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

    if last_reply:
        q = question_text.extract_question(last_reply)
        if q:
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
                clean_q = question_text.extract_question(first_q) or first_q.strip()
                if len(clean_q) > 60:
                    clean_q = clean_q[:60] + "…"
                return f"lead 请你决定：{clean_q}"
        elif name:
            return f"lead 在终端等你批准：{name}"

    return "lead 正在等你的回复"


def lead_referred_only(text, from_at=None):
    """Whether a fixed lead message only passes along asks from other projects."""
    state = lead_asks.lead_ask_state(text, from_at)
    if not state["fixed"]:
        return False
    lines = str(text or "").lstrip().splitlines()
    first = next((line.strip() for line in lines if line.strip()), "")
    if not first.startswith("只是告诉你"):
        return False
    if not any(question_text._lead_referred_head(line) for line in lines):
        return False
    return not any(
        ask
        for ask in state["asks"]
        if not any(
            question_text.similar_questions(ask["question"], referred)
            for referred in lead_asks.referred_lead_questions(text)
        )
    )


def fallback_lead_ask(question, from_at=None, source_text=None):
    """One answerable card for a lead the board already marks as waiting on you."""
    title = _fallback_question_text(question)
    if not title:
        return None
    original = _last_lead_paragraphs(source_text) or title
    return {
        "question": title,
        "recommend": "",
        "pro": "",
        "con": "",
        "kind": "choice",
        "options": [
            {"label": "自己写", "reply": ""},
            {"label": "已处理", "reply": "已处理"},
        ],
        "recommended": None,
        "from_at": from_at,
        "fallback": "自动整理",
        "original_text": original,
    }


def fallback_waiting_ask(text, question, from_at=None):
    """The last-resort card for a lead that says it is waiting but lists no item."""
    question = _fallback_question_text(question) or "lead 在等你回复"
    original = _last_lead_paragraphs(text) or question
    return {
        "question": question,
        "recommend": "",
        "pro": "",
        "con": "",
        "kind": "choice",
        "options": [
            {"label": "自己写", "reply": ""},
            {"label": "已处理", "reply": "已处理"},
        ],
        "recommended": None,
        "from_at": from_at,
        "fallback": "自动整理",
        "original_text": original,
    }


def _last_lead_paragraphs(text, count=3):
    paragraphs = [part.strip() for part in re.split(r"\n[ \t]*\n+", str(text or "")) if part.strip()]
    return "\n\n".join(paragraphs[-count:])


def _waiting_question(text, label):
    """The words after 需要你回, then the first list item, then a project sentence."""
    lines = str(text or "").lstrip().splitlines()
    first_line = next((line.strip() for line in lines if line.strip()), "")
    if first_line.startswith("需要你回"):
        body = first_line[len("需要你回"):].lstrip("：: ").strip()
        if body:
            return body
    for line in lines:
        match = question_text._LEAD_ASK_LIST.match(line)
        if not match:
            continue
        body = question_text._plain_lead_text(match[1])
        if body and not question_text._LEAD_ASK_EMPTY.match(body):
            return body
    return f"{label} 的 lead 在等你回复"


def terminal_approval(pending_tool=None):
    """The terminal tool approval a blocked lead is waiting on, if any."""
    if not isinstance(pending_tool, dict):
        return None
    name = str(pending_tool.get("name") or "").strip()
    if not name or name == "AskUserQuestion":
        return None
    return {"name": name}


_LEAD_QUESTION_LABEL = re.compile(
    r"^(?:lead 请你决定[：:]|需要你回[：:]?|(?:这次)?要定(?:什么|的|的事)?\s*[：:])\s*"
)


def _fallback_question_text(text):
    """Normalize a fallback question to the words the answer card actually shows."""
    value = str(text or "").strip()
    while value:
        cleaned = _LEAD_QUESTION_LABEL.sub("", value).strip()
        if cleaned == value:
            break
        value = cleaned
    return value


def _only_referred_report(text):
    """A 'just telling you' message with no real ask after quoted or handed-off lines."""
    value = str(text or "")
    if not value.lstrip().startswith("只是告诉你"):
        return False
    return not question_text.extract_question(value) and not lead_asks.parse_lead_asks(value, "")


def fallback_question(lead, last_reply=None, last_lead=None):
    """The current question text for a fallback card, without the lead-prefix."""
    current = _fallback_question_text((lead or {}).get("question"))
    if current and not current.startswith("lead "):
        return current
    text = str((last_lead or {}).get("text") or last_reply or "").strip()
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if first.startswith("需要你回"):
        body = first[len("需要你回"):].lstrip("：: ").strip()
        if body:
            return _fallback_question_text(body) or body
    return current or "lead 在等你"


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


def ask_answered(ask, answers, answered_after=None):
    """Whether a click answer was already recorded for this ask after its lead message."""
    from_ts = _parse_ts((ask or {}).get("from_at"))
    later = _parse_ts(answered_after)
    for key, record in (answers or {}).items():
        if not isinstance(record, dict):
            continue
        record_ts = _parse_ts(record.get("at"))
        if record_ts is None:
            continue
        if later is not None and record_ts < later:
            continue
        if key == ask_id(ask):
            return True
        if (ask or {}).get("ask_id"):
            derived = hashlib.sha1(
                (
                    str((ask or {}).get("from_at") or "")
                    + str((ask or {}).get("question") or "")
                ).encode("utf-8")
            ).hexdigest()[:12]
            if key == derived:
                return True
        if (
            from_ts is not None
            and record_ts > from_ts
            and question_text.similar_questions(record.get("question"), (ask or {}).get("question"))
        ):
            return True
    return False


def _answered_recent(record, now):
    answered_at = _parse_ts((record or {}).get("at"))
    return answered_at is None or now - answered_at <= LEAD_ANSWERED_SECONDS


def matching_answer(question, answered, now):
    """The latest recent answer for the same decision, if any."""
    found = None
    for record in answered or ():
        if not isinstance(record, dict) or not _answered_recent(record, now):
            continue
        if question_text.similar_questions(question, record.get("question")):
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


def _with_clarification_options(ask):
    options = [
        dict(option) for option in (ask.get("options") or [])
        if isinstance(option, dict)
    ]
    if not any(option.get("label") == "请 lead 讲清楚" for option in options):
        options.append({"label": "请 lead 讲清楚", "reply": CLARIFY_REPLY})
    return options


def enrich_ask(ask, lead_messages, now, relisted=False):
    """Fill a re-listed card from its most recent complete original message."""
    result = dict(ask)
    question = str(result.get("question") or "").strip()
    if not question:
        return result
    current_at = _parse_ts(result.get("from_at"))
    incomplete = (
        result.get("relisted")
        or not str(result.get("pro") or "").strip()
        or not str(result.get("con") or "").strip()
        or str(result.get("question") or "").endswith(":")
    )
    if incomplete:
        original = None
        for message in reversed(lead_messages or []):
            if not isinstance(message, dict):
                continue
            message_at = _parse_ts(message.get("at"))
            if current_at is not None and message_at is not None and message_at >= current_at:
                continue
            for prior in lead_asks.parse_lead_asks(message.get("text"), message.get("at")):
                same_q = (
                    str(result.get("q") or "").strip()
                    and str(result.get("q") or "").strip() == str(prior.get("q") or "").strip()
                )
                if not (
                    (same_q and question_text.relisted_question_matches(result, prior))
                    or question_text.similar_questions(question, prior.get("question"))
                ):
                    continue
                if prior.get("relisted"):
                    continue
                original = (message, prior)
                break
            if original:
                break
        if original:
            message, prior = original
            result["question"] = prior.get("question") or result.get("question")
            result["title"] = prior.get("title") or result.get("title")
            result["q"] = result.get("q") or prior.get("q")
            result["recommend"] = (
                prior.get("recommend")
                if result.get("relisted")
                else result.get("recommend") or prior.get("recommend") or ""
            )
            result["recommend_reason"] = (
                prior.get("recommend_reason") or result.get("recommend_reason") or ""
            )
            result["pro"] = prior.get("pro") or result.get("pro") or ""
            result["con"] = prior.get("con") or result.get("con") or ""
            result["options"] = prior.get("options") or result.get("options")
            result["recommended"] = (
                prior.get("recommended")
                if prior.get("recommended") is not None
                else result.get("recommended")
            )
            result["first_asked_at"] = prior.get("from_at") or message.get("at")
            result["original_text"] = message.get("text") or ""
    if (
        relisted
        and question_text.ask_needs_explanation(result)
        and not str(result.get("pro") or "").strip()
        and not str(result.get("con") or "").strip()
    ):
        result["needs_explanation"] = True
        result["options"] = _with_clarification_options(result)
        result["recommended"] = (
            result.get("recommended")
            if isinstance(result.get("recommended"), int)
            and 0 <= result["recommended"] < len(result["options"])
            else None
        )
    return result


def request_recommendation(ask):
    """The exact grilling request for a card whose lead did not recommend an answer."""
    number = str((ask or {}).get("q") or "").strip()
    title = str((ask or {}).get("title") or (ask or {}).get("question") or "").strip()
    head = f"回答 Q{number.removeprefix('Q')}" if number and title else "回答"
    return f"{head}「{title}」：请按 grilling 格式重问这道题，给推荐答案和理由。"


LEAD_ASK_RECORDS_LIMIT = 100   # per lead, cleared records kept as tombstones
LEAD_ASK_CLEARED_LOG = 30      # per lead, recent clears shown beside the cards
_RUNTIME_ASK_KEYS = ("card_key", "answered")


def _stored_ask(ask):
    return {key: value for key, value in dict(ask).items() if key not in _RUNTIME_ASK_KEYS}


def _clear_ask_record(tracker, wid, key, record, reason, now):
    record["cleared"] = {"reason": reason, "at": _iso_at(now)}
    log = tracker.lead_ask_cleared.setdefault(wid, [])
    log.append({
        "question": str(record["ask"].get("question") or ""),
        "reason": reason,
        "at": _iso_at(now),
    })
    del log[:-LEAD_ASK_CLEARED_LOG]


def _asked_later(ask, earlier):
    """Whether a lead asked the same question again after the record was written."""
    later = _parse_ts((ask or {}).get("from_at"))
    before = _parse_ts((earlier or {}).get("from_at"))
    return later is not None and before is not None and later > before


def _record_key(records, ask):
    """The record a listed ask belongs to: its card key, or the same question from the same message."""
    key = card_key(ask)
    if key in records:
        return key
    for other, record in records.items():
        stored = record["ask"]
        if (
            str(stored.get("from_at") or "") == str(ask.get("from_at") or "")
            and str(stored.get("question") or "") == str(ask.get("question") or "")
        ):
            return other
    for other, record in records.items():
        # A later message repeating an open question is the same card.
        if (
            record.get("cleared") is None
            and _asked_later(ask, record["ask"])
            and question_text.similar_questions(ask.get("question"), record["ask"].get("question"))
        ):
            return other
    return key


INFERRED_ASK_SECONDS = 24 * 3600   # a question guessed from a lead's words is dropped this long after it was asked


def _brief_ask(ask):
    """A question the brief model guessed from the lead's free-form words (it quotes them), not a numbered one."""
    return bool(str((ask or {}).get("quote") or "").strip()) and not str((ask or {}).get("q") or "").strip()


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


def clear_conversation_asks(tracker, wid, now):
    """#681: a lead whose questions.json is in use has no other questions; clear every open conversation record.

    Returns the questions cleared, so the caller can log them. A record already cleared is left as it is.
    """
    gone = []
    for key, record in (tracker.lead_ask_records.get(wid) or {}).items():
        if record.get("cleared") is None:
            _clear_ask_record(tracker, wid, key, record, "questions_file", now)
            gone.append(str(record["ask"].get("question") or ""))
    return gone


def sync_ask_records(tracker, wid, listed, cleared, fixed, now, brief=False):
    """Keep one record per question. Only a write, a clear or a dismissal changes one.

    `listed` are the asks the lead lists now; `cleared` are the brief's own clears
    (chat answered, or the lead withdrew it). A fixed-format message that no longer
    lists a question clears it as "lead_no_longer_asks". With `brief` (listed is a stored
    brief's whole list) a guessed question the brief no longer lists is cleared the same way
    (#681); a guessed question older than INFERRED_ASK_SECONDS is cleared as "expired".
    """
    records = tracker.lead_ask_records.setdefault(wid, {})
    for ask in listed:
        if not isinstance(ask, dict) or not str(ask.get("question") or "").strip():
            continue
        key = _record_key(records, ask)
        record = records.get(key)
        if record is None or (record.get("cleared") and _asked_later(ask, record["ask"])):
            records[key] = {"ask": _stored_ask(ask), "cleared": None}
        elif record.get("cleared") is None:
            # A repeated question keeps the card's first source message, so its key stays.
            record["ask"] = {**_stored_ask(ask), "from_at": record["ask"].get("from_at")}
    for item in cleared or []:
        if not isinstance(item, dict):
            continue
        for key, record in records.items():
            ask = record["ask"]
            if (
                record.get("cleared") is None
                and str(ask.get("from_at") or "") == str(item.get("from_at") or "")
                and str(ask.get("question") or "") == str(item.get("question") or "")
            ):
                _clear_ask_record(tracker, wid, key, record, str(item.get("reason") or "chat_answered"), now)
                break
    answers = tracker.lead_answers.get(wid) or {}
    dismissed = tracker.lead_dismissed.get(wid) or {}
    listed_keys = {_record_key(records, ask) for ask in listed if isinstance(ask, dict)}
    for key, record in records.items():
        if record.get("cleared") is not None:
            continue
        ask = record["ask"]
        if ask_answered(ask, answers):
            _clear_ask_record(tracker, wid, key, record, "answered", now)
        elif ask_dismissed(ask, dismissed):
            _clear_ask_record(tracker, wid, key, record, "dismissed", now)
        elif fixed and key not in listed_keys:
            _clear_ask_record(tracker, wid, key, record, "lead_no_longer_asks", now)
        elif brief and _brief_ask(ask) and key not in listed_keys:
            _clear_ask_record(tracker, wid, key, record, "lead_no_longer_asks", now)
        elif _brief_ask(ask) and (asked := _parse_ts(ask.get("from_at"))) is not None and (
            now - asked >= INFERRED_ASK_SECONDS
        ):
            _clear_ask_record(tracker, wid, key, record, "expired", now)
    closed = [key for key, record in records.items() if record.get("cleared") is not None]
    for key in closed[:-LEAD_ASK_RECORDS_LIMIT]:
        records.pop(key, None)


def reopen_dismissed_ask(tracker, wid, answer_id):
    """Undoing a dismissal writes its card back; the clear stays in the log."""
    for record in (tracker.lead_ask_records.get(wid) or {}).values():
        cleared = record.get("cleared") or {}
        if cleared.get("reason") == "dismissed" and ask_id(record["ask"]) == answer_id:
            record["cleared"] = None


def active_ask_records(tracker, wid):
    """The cards the page may show: every record not cleared, in the order they were written."""
    return [
        dict(record["ask"])
        for record in (tracker.lead_ask_records.get(wid) or {}).values()
        if record.get("cleared") is None
    ]
