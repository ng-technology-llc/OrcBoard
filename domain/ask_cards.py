"""Lead question cards, dialogs, and summary cleanup."""

import re

import lead_questions

from common.timefmt import _iso_at, _parse_ts
from domain.asks import (
    CLARIFY_REPLY,
    LEAD_ASK_CLEARED_LOG,
    OPERATE_PREFIX,
    _answer_text,
    _answered_recent,
    ask_dismissed,
    ask_id,
    card_key,
    matching_answer,
)

_SUMMARY_SPLIT = re.compile(r"([，。；,;])")
_SUMMARY_REF = re.compile(r"#\d+")
_SUMMARY_COUNT = re.compile(r"\d|多项|几项|若干|部分|多个|多件|[一两二三四五六七八九十百千万零几数]+\s*[项件个张条]")
_SUMMARY_WAIT = re.compile(r"等你|待你|要你|待合|待决定|待处理|等待你")


def split_answered_asks(asks, answered, now, ask_again=False):
    """Remove recently answered asks and return the notes the desk should show."""
    kept, notes = [], []
    for ask in asks or ():
        if not isinstance(ask, dict):
            continue
        if ask.get("q"):
            match = None
            if not ask_again:
                match = next(
                    (
                        record for record in answered or ()
                        if isinstance(record, dict)
                        and (
                            (
                                record.get("ask_id")
                                and record.get("ask_id") == ask_id(ask)
                            )
                            or str(record.get("question") or "") == str(ask.get("question") or "")
                        )
                        and _answered_recent(record, now)
                    ),
                    None,
                )
            if not match:
                kept.append(ask)
                continue
        else:
            match = None if ask_again else matching_answer(ask.get("question"), answered, now)
        if match:
            notes.append({
                "question": str(ask.get("question") or ""),
                "answer": str(match.get("answer") or _answer_text(match)),
                "at": match.get("at"),
            })
        else:
            kept.append(ask)
    return kept, notes


def resolve_lead_dialog(status=None, pending_tool=None, screen=None):
    """Return the single-choice dialog a lead is blocked on.

    The transcript is authoritative when it carries the pending tool. Recent
    Claude Code versions can draw the terminal dialog before writing that
    tool_use, so a parsed screen is the fallback.
    """
    def from_screen():
        if not isinstance(screen, dict):
            return None
        screen_id = screen.get("tool_id")
        screen_question = str(screen.get("question") or "").strip()
        screen_options = screen.get("options")
        if (
            not isinstance(screen_id, str)
            or not screen_id.startswith("screen:")
            or not screen_question
            or not isinstance(screen_options, list)
            or not 1 <= len(screen_options) <= 9
        ):
            return None
        normalized = []
        for raw in screen_options:
            if not isinstance(raw, dict):
                return None
            label = str(raw.get("label") or "").strip()
            if not label:
                return None
            normalized.append({
                "label": label,
                "description": str(raw.get("description") or "").strip(),
            })
        return {
            "tool_id": screen_id,
            "question": screen_question,
            "options": normalized,
        }

    if status != "blocked":
        return None
    if not isinstance(pending_tool, dict):
        return from_screen()
    if pending_tool.get("name") != "AskUserQuestion":
        return from_screen()

    tool_id = pending_tool.get("id")
    inp = pending_tool.get("input")
    if not isinstance(tool_id, str) or not tool_id or not isinstance(inp, dict):
        return from_screen()
    questions = inp.get("questions")
    if not isinstance(questions, list) or len(questions) != 1 or not isinstance(questions[0], dict):
        return from_screen()

    question = questions[0]
    if question.get("multiSelect"):
        return None
    text = str(question.get("question") or "").strip()
    raw_options = question.get("options")
    if not text or not isinstance(raw_options, list) or not 1 <= len(raw_options) <= 9:
        return None

    options = []
    for raw in raw_options:
        if not isinstance(raw, dict):
            return from_screen()
        label = str(raw.get("label") or "").strip()
        if not label:
            return from_screen()
        options.append({
            "label": label,
            "description": str(raw.get("description") or "").strip(),
        })
    return {"tool_id": tool_id, "question": text, "options": options}


def file_answer_cards(found, pane):
    """Open file cards when this lead's questions.json takes over the answer list.

    None: missing, unreadable, written by another lead, or the status-only stubs
    #414 stores (those must not change the report). []: the file is in use and
    nothing is open, so cards guessed from the conversation stay hidden.
    """
    if not isinstance(found, dict) or not found.get("present") or found.get("error"):
        return None
    if found.get("lead_pane") != pane:
        return None
    raw = found.get("cards")
    if not isinstance(raw, list):
        return None
    file_cards = [
        card for card in raw
        if isinstance(card, dict)
        and card.get("source") == "file"
        and str(card.get("question") or "").strip()
    ]
    if file_cards:
        return file_cards
    return []


def open_file_question_ids(facts, lead_panes):
    """(number, title) pairs a usable questions.json already shows, across projects.

    Question numbers are chosen inside one lead's file, so another lead's card
    is the same question only when the number and the title both match.
    A file that is not the current lead's does not claim its questions.
    """
    claimed = set()
    for wid, found in (facts.get("lead_questions") or {}).items():
        cards = file_answer_cards(found, (lead_panes or {}).get(wid))
        if not cards:
            continue
        for card in cards:
            number = str(card.get("q") or "").strip()
            title = str(card.get("title") or "").strip()
            if number and title:
                claimed.add((number, title))
    return claimed


def _shown_file_cards(cards, tracker, wid, last_lead_at=None):
    """File cards for the report. A sent one stays until the file marks it answered.

    #595: when the lead rewrote the question after the answer went out, the card is open again
    (`reasked`) and carries the answer it replaced.
    #692: a reply that is not an answer (`lead_questions.reply_answers`) holds 已回答待确认 only until the lead
    speaks again; a newer lead message with the question still open puts it back to 待你回答
    (`reasked_reason: "lead_spoke"`).
    #1768: a card set to 「不回答」 stays where it was, with `dismissed: true` and `dismissed_at`, so the
    desk can show 「不回答 · 恢复」 in place and list it under 「不回答的问题」. It is not the Owner's turn (`owner_turn`).
    """
    remembered = tracker.lead_answers.get(wid) or {}
    dismissed = tracker.lead_dismissed.get(wid) or {}
    shown = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        item = dict(card)
        item["answered"] = False
        item["awaiting_confirm"] = False
        if ask_dismissed(card, dismissed):
            item.update(dismissed=True, dismissed_at=_dismissed_at(item, dismissed))
            shown.append(item)
            continue
        record = remembered.get(item.get("ask_id"))
        if isinstance(record, dict):
            sent = str(record.get("reply") or record.get("text") or record.get("answer") or "").strip()
            at = record.get("at") if isinstance(record.get("at"), str) else ""
            if lead_questions.answer_outdated(record, item):
                item.update(reasked=True, reasked_reason="rewritten", previous_answer=sent, previous_answer_at=at)
            elif _lead_spoke_after(last_lead_at, at) and not lead_questions.reply_answers(record, item):
                item.update(reasked=True, reasked_reason="lead_spoke", previous_answer=sent, previous_answer_at=at)
            else:
                item.update(awaiting_confirm=True, confirm_status="已回答待确认", sent_answer=sent, sent_at=at)
        shown.append(item)
    return shown


def _dismissed_at(card, dismissed):
    """When the Owner dismissed this card: the record named by its id, else the one with its source and question."""
    record = dismissed.get(ask_id(card))
    if not isinstance(record, dict):
        record = next(
            (
                rec for rec in dismissed.values()
                if isinstance(rec, dict)
                and str(rec.get("from_at") or "") == str(card.get("from_at") or "")
                and str(rec.get("question") or "") == str(card.get("question") or "")
            ),
            {},
        )
    at = record.get("at")
    return at if isinstance(at, str) else ""


_STEP_HINT = re.compile(r"`|(?:^|\s)[!$]\s*\S|/[A-Za-z]|(?:请你|麻烦你|你来|你在|你去|你把|你先|请在|请到|请把|请用|需要你|要你|等你|命令|终端)")
OPERATE_SAID_MAX = 1200


def operate_steps(text, limit=OPERATE_SAID_MAX):
    """The paragraphs of the lead's message that tell the Owner what to do, word for word (#692).

    A fenced code block is one paragraph. Paragraphs with a command, a path or a request to the Owner are kept in
    order; with none, the last paragraph. Clipped at `limit` characters on a paragraph boundary when it can be.
    """
    paragraphs = []
    current = []
    fenced = False
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        if line.strip().startswith("```"):
            fenced = not fenced
            current.append(line)
            continue
        if not fenced and not line.strip():
            if current:
                paragraphs.append("\n".join(current))
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append("\n".join(current))
    kept = [part for part in paragraphs if _STEP_HINT.search(part)] or paragraphs[-1:]
    out = ""
    for part in kept:
        joined = f"{out}\n\n{part}" if out else part
        if len(joined) > limit:
            return out or part[:limit].rstrip() + "…"
        out = joined
    return out


def track_operate(tracker, wid, shown, now):
    """Remember the 待你操作 card shown; once it is gone, log it with the recent clears (#692, rule two).

    Returns True when a card ended (the brief cleared it, the lead no longer asks, or the Owner wrote after it).
    """
    previous = tracker.lead_operate.get(wid)
    if shown:
        tracker.lead_operate[wid] = {"text": str(shown.get("text") or ""), "at": str(shown.get("at") or "")}
        return False
    if not isinstance(previous, dict):
        return False
    del tracker.lead_operate[wid]
    log = tracker.lead_ask_cleared.setdefault(wid, [])
    log.append({"question": f"{OPERATE_PREFIX}{previous.get('text') or ''}", "reason": "operate_done", "at": _iso_at(now)})
    del log[:-LEAD_ASK_CLEARED_LOG]
    return True


def owner_turn(ask):
    """Whether a card waits on the Owner: open, not 已回答待确认 (#692) and not 不回答 (#1768). The one rule the
    counts use."""
    return (
        isinstance(ask, dict) and not ask.get("answered") and not ask.get("awaiting_confirm")
        and not ask.get("dismissed")
    )


def _lead_spoke_after(last_lead_at, sent_at):
    """Whether the lead's latest message is newer than the answer sent at `sent_at`."""
    spoke = _parse_ts(last_lead_at)
    sent = _parse_ts(sent_at)
    return spoke is not None and sent is not None and spoke > sent


def _mark_conversation_cards(asks, claimed):
    """Keep conversation cards, drop a question a file already shows, and name the source."""
    marked = []
    for ask in asks:
        if not isinstance(ask, dict):
            marked.append(ask)
            continue
        number = str(ask.get("q") or "").strip()
        title = str(ask.get("title") or "").strip()
        if number and title and (number, title) in claimed:
            continue
        source = str(ask.get("source") or "").strip()
        if source:
            marked.append(ask)
            continue
        marked.append({**ask, "source": "conversation"})
    return marked


def clean_summary(text):
    """Remove clauses whose self-reported work count conflicts with the board's facts."""
    if not text.strip():
        return ""
    pieces = _SUMMARY_SPLIT.split(text)
    clauses = []
    remove_seen = False
    for i in range(0, len(pieces), 2):
        content = pieces[i].strip()
        sep = pieces[i + 1] if i + 1 < len(pieces) else ""
        remove = bool(_SUMMARY_COUNT.search(_SUMMARY_REF.sub("", content)) and _SUMMARY_WAIT.search(content))
        remove_seen = remove_seen or remove
        if content and not remove:
            clauses.append((content, sep))
    if not remove_seen:
        return text
    if not clauses:
        return ""
    out = []
    for i, (content, sep) in enumerate(clauses):
        out.append(content)
        if i < len(clauses) - 1:
            out.append(sep if sep in "，；,;" else "。")
        else:
            out.append("。" if sep != "。" else sep)
    return "".join(out)
