"""Owner requests and asks view rendering."""

import lead_requests
from domain.relays import _step_text

REQUEST_RELAY_WORDS = {
    "waiting_test_writer": "有人在做",
    "waiting_implementer": "有人在做",
    "waiting_fixer": "有人在做",
    "implementer_done": "做完了，在等评审",
    "waiting_review": "做完了，在等评审",
    "reviewed": "评审过了，在等检查跑完合并",
    "merging": "评审过了，在等检查跑完合并",
    "waiting_main_red": "主干的检查没过，等它恢复再合并",
    "waiting_fix": "在等修复单合入",
    "waiting_merge_main": "在等把主干的新改动合进来",
    "post_merge_check": "已合并，在等主干的检查结果",
}


def _request_issue_facts(number, issues, stages):
    """What the board itself knows about one issue a request names (#429). Nothing here comes from the lead's file.

    progress is the sentence 工单进度 shows for the issue (#465): who is on it, the relay's line, else the stage.
    """
    issue = (issues or {}).get(number) or {}
    stage = (stages or {}).get(number) or {}
    state = {"OPEN": "open", "CLOSED": "closed"}.get(issue.get("state"))
    workers = list(stage.get("workers") or [])
    return {
        "number": number,
        "title": issue.get("title") or None,
        "state": state,
        "stage": stage.get("stage"),
        "workers": workers,
        "progress": _request_progress(stage, workers, state),
    }


def _request_progress(stage, workers, state):
    parts = []
    if workers:
        parts.append("、".join(workers) + " 在做")
    relay = _request_relay_words(stage.get("relay_step"))
    # 「有人在做」 adds nothing once a worker is named on the issue.
    if relay and not (workers and relay == REQUEST_RELAY_WORDS["waiting_implementer"]):
        parts.append(relay)
    if not parts:
        if stage.get("stage"):
            parts.append(stage["stage"])
        elif state == "closed":
            parts.append("已关闭")
    return "；".join(parts) or None


def _request_relay_words(step):
    """The Owner-words line for a running relay's step; None when no relay runs (#472)."""
    if step is None:
        return None
    return REQUEST_RELAY_WORDS.get(_step_text(step), REQUEST_RELAY_WORDS["waiting_implementer"])


def _request_mismatch(state, issues, issue_facts, questions):
    """One sentence when the lead's state plainly disagrees with what the board sees, else None (#429).

    A 在做 request with a closed issue is not a mismatch: a big piece of work done in batches stays 在做 (#465).
    """
    if state == "queued" and issues and all(f["state"] == "closed" for f in issue_facts):
        return "领队记的是还没做完，相关的单都已关闭"
    if state == "done" and any(f["state"] == "open" for f in issue_facts):
        return "领队记的是做完了，还有相关的单开着"
    if state == "unplanned" and issues:
        return "领队记的是还没安排，可相关的单已经开了"
    if state == "waiting_owner" and questions is not None:
        open_ids = {card.get("q") for card in questions.get("cards") or []}
        if questions.get("waiting_question") not in open_ids:
            return "领队记的是在等你回答，那道题已经不在等了"
    return None


def _request_shown_title(row):
    """The bold line of a request: the lead's title, else the opening of what the Owner said, quoted (#465)."""
    if row.get("title"):
        return row["title"], "lead"
    said = row["said"].strip()
    return f"「{said[:24]}…」" if len(said) > 24 else f"「{said}」", "said"


def _request_shown_now(row, question_title, issue_facts):
    """The line under the title: the lead's now, else what the row's own fields say for its state (#465).

    A 在做 or 排队 request the lead wrote nothing for reads the board's progress on its issues (#472).
    """
    if row.get("now"):
        return row["now"], "lead"
    state = row["state"]
    if state == "done":
        candidates = [("result", row["result"]), ("did", row["did"])]
    elif state in ("doing", "queued"):
        candidates = [("did", row["did"])]
    elif state in ("unplanned", "declined"):
        candidates = [("reason", row["reason"])]
    elif state == "waiting_owner":
        candidates = [("question", question_title), ("waiting", "在等你回答")]
    else:
        candidates = []
    for source, text in candidates:
        if text and text.strip():
            return text.strip(), source
    if state in ("doing", "queued"):
        return _request_unstarted_line(issue_facts)
    return "", None


def _request_unstarted_line(issue_facts):
    """What a 在做 or 排队 request with nothing written says (#472): the board's progress on its issues, never 还没动手
    while they are closed. No issue at all means the lead has not written a status."""
    if not issue_facts:
        return "领队还没写现状", "unstarted"
    texts = list(dict.fromkeys(f["progress"] for f in issue_facts if f["progress"]))
    if texts:
        return "；".join(texts), "board"
    return "看板还没取到这些单", "unseen"


def _request_gap(state, issues, issue_facts, next_step):
    """One sentence when a 在做 request's issues are all closed and the lead has no next step (#472), else None.

    Kept apart from mismatch: a batch of work can be 在做 with every issue closed while the next batch is planned.
    """
    if state == "doing" and issues and all(f["state"] == "closed" for f in issue_facts) and not next_step:
        return "相关的单都做完了，领队还没写下一步"
    return None


REQUEST_ANSWERED_NOW = "已回答，领队处理中"


REQUEST_AWAITING_LEAD = "awaiting_lead"


def request_awaiting_lead(state, issue_facts):
    """Whether a request waits for its lead to settle it (#678): the lead keeps it 在做 or 排队, it names issues, and the
    board sees every one of them closed (merged or closed). One test for every place that shows or counts the row.

    Not a verdict that the work is done: the lead may still have a next step it has not opened an issue for. An issue
    the board has no facts for is not closed, so a board that has not read GitHub yet decides nothing."""
    return state in ("doing", "queued") and bool(issue_facts) and all(f.get("state") == "closed" for f in issue_facts)


def _request_question_state(row, judged):
    """For a waiting_owner row that names a question: "open" while the lead's questions.json has it open, "closed" once
    it is answered or withdrawn there; None when the row names no question or the file cannot be used (#650)."""
    if judged is None or row.get("state") != "waiting_owner" or not row.get("waiting_question"):
        return None
    open_ids = {card.get("q") for card in judged.get("cards") or []}
    return "open" if row["waiting_question"] in open_ids else "closed"


def _request_question_title(questions, question_id):
    if questions is None or not questions.get("present") or questions.get("error") is not None:
        return None
    for card in questions.get("cards") or []:
        if card.get("q") == question_id:
            return card.get("title") or None
    return None


def _request_summary(issue_facts):
    """How many of a request's issues are closed and how many are still open, from the board's own facts (#465)."""
    return {
        "total": len(issue_facts),
        "closed": sum(1 for f in issue_facts if f["state"] == "closed"),
        "open": sum(1 for f in issue_facts if f["state"] == "open"),
    }


def requests_view(found, lead_pane, issues, stages, questions):
    """What the board shows of a project's requests.json (#429). Read-only: the lead's rows, plus what the board sees.

    found: the poller's `lead_requests` entry for the project. issues: the project's GitHub issues. stages: the glance
    index. questions: the project's `lead_questions` entry, used only to judge a waiting_owner row.
    """
    found = found or {}
    present = bool(found.get("present"))
    counts = {state: 0 for state in lead_requests.STATES}
    rows = []
    for row in (found.get("rows") or []) if present else []:
        issue_facts = [_request_issue_facts(n, issues, stages) for n in row["issues"]]
        judged = None
        if questions is not None and questions.get("present") and questions.get("error") is None:
            judged = {"cards": questions.get("cards") or [], "waiting_question": row.get("waiting_question")}
        shown_title, shown_title_from = _request_shown_title(row)
        shown_now, shown_now_from = _request_shown_now(
            row, _request_question_title(questions, row.get("waiting_question")), issue_facts)
        # Only a file whose cards the board shows for this lead (board.file_answer_cards) decides.
        asked = _request_question_state(row, judged if (questions or {}).get("lead_pane") == lead_pane else None)
        owner = {}
        if asked == "open":
            # #650: the question it waits on is already an open question on the board; 待你操作 does not count it again.
            owner = {"question_open": True}
        elif asked == "closed":
            # #650: the question is answered or withdrawn; the row waits on the lead now, whatever requests.json still says.
            owner = {"group": "doing", "question_answered": True,
                     "shown_now": REQUEST_ANSWERED_NOW, "shown_now_from": "board"}
        elif request_awaiting_lead(row["state"], issue_facts):
            # #678: shown and counted apart from 进行中; the lead's own state and counts stay what it wrote.
            owner = {"group": REQUEST_AWAITING_LEAD}
        rows.append({
            **row,
            "issue_facts": issue_facts,
            "issue_summary": _request_summary(issue_facts),
            "mismatch": _request_mismatch(row["state"], row["issues"], issue_facts, judged),
            "gap": _request_gap(row["state"], row["issues"], issue_facts, row.get("next")),
            "shown_title": shown_title,
            "shown_title_from": shown_title_from,
            "shown_now": shown_now,
            "shown_now_from": shown_now_from,
            **owner,
        })
        counts[row["state"]] += 1
    file_pane = found.get("lead_pane") if present else None
    # stale: the rows shown are the last readable file's, because this one cannot be read (#472).
    return {
        "present": present,
        "error": found.get("error") if present else None,
        "stale": bool(found.get("stale")) if present else False,
        "error_since": found.get("error_since") if present else None,
        "updated_at": found.get("updated_at") if present else None,
        "lead_pane": file_pane,
        "mine": file_pane is not None and file_pane == lead_pane,
        "counts": counts,
        "rows": rows,
    }
