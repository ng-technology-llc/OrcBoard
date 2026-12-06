"""The health of a project's lead, as the board shows it (#457).

Everything here is read from what the poller already has: the seat file, HANDOFF.md's modification time and the issues
it names, the relay records' times, the watchdog, questions.json and requests.json. Nothing here sends a message,
starts a process or polls.
`read_seat` and `read_handoff` are the only functions that touch the disk, and each read failure becomes the
reason on its own item, so one bad file never stops the board.

A problem is one plain sentence for the Owner. A value that is only sometimes wrong (the questions file's
modification time against the chat, a context number) is shown but never becomes a problem.
"""

import json
import re
from datetime import datetime
from pathlib import Path


SEAT_PROBLEMS = {
    "gone": "领队的窗格已经不在了",
    "taken": "座位已被别的会话接走（已接班）",
    "missing": "座位文件 seat.json 不存在",
}


def session_of(agent):
    """The agent session id of a Herdr agent entry, or of a seat file: a plain string, or {"value": ...}."""
    session = agent.get("agent_session") if isinstance(agent, dict) else None
    if isinstance(session, dict):
        session = session.get("value")
    return session if isinstance(session, str) and session else None


def panes_of(agents):
    """{pane id: agent session id or None} for every agent in the Herdr snapshot."""
    return {a["pane_id"]: session_of(a) for a in agents or () if isinstance(a, dict) and a.get("pane_id")}


def read_handover_marker(path):
    """Read handover-exit.json if present and valid; return dict or None."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    pane = data.get("pane_id")
    if not isinstance(pane, str) or not pane:
        return None
    expires = data.get("expires_epoch")
    requested = data.get("requested_epoch")
    return {
        "pane_id": pane,
        "session_id": data.get("session_id") if isinstance(data.get("session_id"), str) else None,
        "reason": data.get("reason") if isinstance(data.get("reason"), str) else None,
        "requested_epoch": float(requested) if isinstance(requested, (int, float)) and not isinstance(requested, bool) else _epoch(data.get("requested_at")),
        "expires_epoch": float(expires) if isinstance(expires, (int, float)) and not isinstance(expires, bool) else None,
    }


def read_seat(path):
    """Read seat.json. Returns ({"pane", "session", "claimed_at", ...}, None), or (None, reason) when it cannot be used."""
    seat_path = Path(path)
    try:
        data = json.loads(seat_path.read_text(encoding="utf-8"))
    except OSError:
        return None, "读取失败"
    except ValueError:
        return None, "不是合法的 JSON"
    if not isinstance(data, dict):
        return None, "不是对象"
    pane = data.get("pane_id")
    if not isinstance(pane, str) or not pane:
        return None, "没有 pane_id"
    claimed = data.get("claimed_at")
    out = {
        "pane": pane,
        "session": session_of(data),
        "claimed_at": claimed if isinstance(claimed, str) else None,
    }
    prev = data.get("previous_session")
    if isinstance(prev, str) and prev:
        out["previous_session"] = prev
    until = _epoch(data.get("handover_until"))
    if until is not None:
        out["handover_until"] = until
    marker = read_handover_marker(seat_path.with_name("handover-exit.json"))
    if marker is not None and marker["pane_id"] == pane:
        out["handover_marker"] = marker
    return out, None


ISSUE_REF = re.compile(r"#(\d+)(?!\d)")


def read_handoff(path):
    """Read HANDOFF.md's modification time and the issue numbers it names as #<n> (#647).
    Returns ({"mtime", "issues"}, None), or (None, reason)."""
    try:
        path = Path(path)
        mtime = path.stat().st_mtime
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, "读取失败"
    return {"mtime": mtime, "issues": sorted({int(n) for n in ISSUE_REF.findall(text)})}, None


HANDOVER_TRANSITION_GRACE_SECONDS = 180.0


def _in_inplace_handover(seat, pane, current=None, *, now=None):
    """Whether `seat` is inside an active in-place lead-loop handover window on the same pane (#248)."""
    if not isinstance(seat, dict) or not pane or seat.get("pane") != pane:
        return False
    marker = seat.get("handover_marker")
    if isinstance(marker, dict) and marker.get("pane_id") == pane:
        expires = marker.get("expires_epoch")
        if expires is None or now is None or float(now) <= float(expires):
            msid = marker.get("session_id")
            if not msid or current is None or msid in (seat.get("session"), current):
                return True
    prev = seat.get("previous_session")
    if isinstance(prev, str) and prev:
        until = _epoch(seat.get("handover_until"))
        claimed_at = _epoch(seat.get("claimed_at"))
        within_window = False
        if until is not None:
            within_window = True if now is None else float(now) <= until
        elif claimed_at is not None and now is not None:
            delta = float(now) - claimed_at
            within_window = -5.0 <= delta <= HANDOVER_TRANSITION_GRACE_SECONDS
        if within_window and (current is None or prev == current):
            return True
    return False


def seat_state(seat, panes, *, now=None):
    """The seat's state against the live panes: ok, gone (pane no longer there), taken (another session runs on it),
    missing, unreadable, or unknown (no session to compare)."""
    if seat is None:
        return "unknown"
    if not seat.get("present"):
        return "missing"
    if seat.get("error"):
        return "unreadable"
    pane = seat.get("pane")
    if pane not in panes:
        return "gone"
    current = panes[pane]
    if not current or not seat.get("session"):
        return "unknown"
    if current == seat["session"]:
        return "ok"
    if _in_inplace_handover(seat, pane, current, now=now):
        return "ok"
    return "taken"


# Why a relay woke the lead, in words for the lead (#626), by the reason of the last item of stage_times.wakes.
# A reason not listed here reads as 「唤醒原因 <reason>」 and is reminded like any other stop.
WAKE_WORDS = {
    "checks-failed": "检查未通过",
    "checks-pending": "检查长时间未完成",
    "blocked": "工人报告被卡住",
    "error": "接力出错",
    "worker-error": "工人报错",
    "busy": "没有空闲的工人账号",
    "conflict": "与主干有冲突",
    "main-red": "主干的检查未通过",
    "main-red-waiting": "主干的检查长时间未恢复",
    "merge-failed": "合并失败",
    "review-failed": "评审未通过",
    "sha-mismatch": "PR 的提交与工人报告的不一致",
    "stalled": "工人长时间无输出",
    "timeout": "等待工人超时",
    "loop": "工人反复重复同一步",
    "exhausted": "工人额度用完",
    "no-start": "工人未开始工作",
    "no-pr": "未找到 PR",
    "format-unrecognized": "工人的结论格式无法识别",
    "github-rate-limit": "GitHub 接口限流",
    "mergeable-unknown": "GitHub 未给出能否合并",
}
WAKE_DETAIL = {"blocked", "error", "worker-error"}  # their words carry the opening of the wake's detail
DETAIL_CHARS = 40


def after_text(issue, after):
    """What a held relay waits on, for the lead (#1592): 「#1531 等 #1569 合入」. after: the open issues it holds for."""
    return f"#{issue} 等 " + "、".join(f"#{n}" for n in after) + " 合入"


def wake_text(reason, detail=None):
    """The words for one relay stop (#626): why its relay woke the lead, or None when no wake is on record."""
    if not reason:
        return None
    detail = " ".join(str(detail or "").split())[:DETAIL_CHARS]
    if reason not in WAKE_WORDS:
        return f"唤醒原因 {reason}" + (f"：{detail}" if detail else "")
    return WAKE_WORDS[reason] + (f"：{detail}" if detail and reason in WAKE_DETAIL else "")


def file_state(view):
    """The state of a lead's questions.json or requests.json, from its view (questions_file_view / requests_view)."""
    if view is None:
        return "unknown"
    if not view.get("present"):
        return "missing"
    if view.get("error"):
        return "unreadable"
    if view.get("lead_pane") is None:
        return "unknown"
    return "current" if view.get("mine") else "previous"


def _epoch(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _behind(mtime, relay_times, named=()):
    """How many relays were dispatched and how many merged after HANDOFF.md's last change (#526).

    relay_times: {issue: {"created", "merged"}} in epoch seconds, either may be None. Only a time strictly after
    mtime counts. A file that is old but has nothing after it is not behind.
    named: the issues the file already names. A dispatch of one of them is not news to the file, as when the lead
    writes the handoff and dispatches right after (#647); a merge after the file always counts.
    """
    named = {str(n) for n in named or ()}
    dispatched = merged = 0
    for issue, times in (relay_times or {}).items():
        created, done = (times or {}).get("created"), (times or {}).get("merged")
        if created is not None and created > mtime and str(issue) not in named:
            dispatched += 1
        if done is not None and done > mtime:
            merged += 1
    return {"dispatched": dispatched, "merged": merged}


HANDOFF_LAG_PROMPT = "交接文件早于最近的派单／合并，接班前请更新"  # copy-ok: issue #718 原文提示词


def _is_handover(seat, seat_s, questions_s, requests_s, now, relay_times, handoff_mtime):
    """Whether a lead handover is in progress (#718).

    Signals from existing fields without inventing new concepts:
    - Seat being handed over: seat.state == "taken" (another session took the seat).
    - Successor lead taking over: questions.json or requests.json belongs to the previous lead (state == "previous").
    - Successor lead freshly claimed the seat (seat.claimed_at) while the handoff lags the last relay before it.
    """
    if seat_s == "taken":
        return True
    if _in_inplace_handover(seat, (seat or {}).get("pane"), None, now=now):
        return True
    if questions_s == "previous" or requests_s == "previous":
        return True
    claimed_at = _epoch((seat or {}).get("claimed_at"))
    if claimed_at is not None and now is not None and (now - claimed_at) <= 3600 and handoff_mtime is not None:
        for issue, times in (relay_times or {}).items():
            created = (times or {}).get("created")
            merged = (times or {}).get("merged")
            if created is not None and handoff_mtime < created <= claimed_at:
                return True
            if merged is not None and handoff_mtime < merged <= claimed_at:
                return True
    return False


def _file_health(view, chat_at, name, open_asks):
    """(state, older_than_chat, problems) for one of the lead's JSON files."""
    state = file_state(view)
    updated = _epoch((view or {}).get("updated_at"))
    chat = _epoch(chat_at)
    older = updated is not None and chat is not None and updated < chat
    problems = []
    if state == "unreadable":
        problems.append(f"{name} 读不了：{view['error']}")
    elif state == "previous":
        problems.append(f"{name} 是上一任领队留下的")
    elif state == "missing" and name == "questions.json" and open_asks:
        problems.append(f"有 {open_asks} 道题在等你，但没有 questions.json")
    return state, older, problems


def health(*, seat, panes, handoff, now, watchdog, relays_stopped, questions, requests, open_asks, context_used,
           chat_at, relays_woken=None, relay_times=None, relay_notes=None, relays_held=None, handover=None,
           seat_fallback=False, quota_problem=None, monitor=None):
    """The lead's health block. Inputs are what the board already holds; every one may be None.

    seat: {"present", "error", "pane", "session"} or None. panes: {pane: session} from the Herdr snapshot.
    handoff: {"present", "error", "mtime", "issues"} or None; issues are the numbers the file names (#647).
    now: epoch seconds. watchdog: watchdog_view's dict.
    relays_stopped: the issue numbers of relays that stopped while their issue is still open.
    relays_woken: the ones among relays_stopped whose record says woken (they stopped after waking the lead, #510).
    relay_times: {issue: {"created", "merged"}} for every relay record, epoch seconds or None (#526).
    relay_notes: one {"issue", "reason", "detail", "woken_at", "checks", "key"} per stopped relay: its last wake, the
    check state of its PR when the reason is checks-failed, and the key of this stop (#626).
    relays_held: one {"issue", "why"} per relay that is gone but not trouble: why is approval, checks, worker, queued
    (#626), or after (#1592: the lead holds it for open issues; "after" and "text" say which). They are not in
    relays_stopped.
    questions, requests: questions_file_view / requests_view dicts, or None. open_asks: the lead's open asks.
    context_used: the context number from the status line, shown only. chat_at: the lead's last message time.
    handover: optional bool to indicate whether a handover is in progress (#718); inferred if None.
    quota_problem: the one line for every agent stopped on the usage limit, or None (#1835).
    """
    problems = []
    has_live_work = bool((watchdog or {}).get("has_live_work"))

    seat_s = seat_state(seat, panes or {}, now=now)
    if seat_s in SEAT_PROBLEMS:
        problems.append(SEAT_PROBLEMS[seat_s])
    elif seat_s == "unreadable":
        problems.append(f"seat.json 读不了：{seat['error']}")

    questions_s, questions_older, question_problems = _file_health(questions, chat_at, "questions.json", open_asks)
    requests_s, requests_older, request_problems = _file_health(requests, chat_at, "requests.json", 0)

    handoff = handoff or {}
    error = handoff.get("error")
    age = None
    behind = None
    if handoff.get("present") and not error and handoff.get("mtime") is not None:
        age = int(now - handoff["mtime"])
        behind = _behind(handoff["mtime"], relay_times, handoff.get("issues"))
    if error:
        problems.append(f"HANDOFF.md 读不了：{error}")
    else:
        in_handover = handover if handover is not None else _is_handover(
            seat, seat_s, questions_s, requests_s, now, relay_times, handoff.get("mtime"))
        if in_handover and behind and (behind["dispatched"] or behind["merged"]):
            problems.append(HANDOFF_LAG_PROMPT)

    stopped = sorted(relays_stopped or [])
    woken = [n for n in stopped if n in set(relays_woken or [])]
    if stopped:
        problems.append("接力停了 {} 个，单还没合入：{}".format(len(stopped), "、".join(f"#{n}" for n in stopped)))

    if quota_problem:
        problems.append(quota_problem)

    watch_state = (watchdog or {}).get("state") or "unknown"
    if (watchdog or {}).get("single_backend"):
        watch_state = "running"
    if watch_state == "stopped" and has_live_work:
        problems.append("看守没在跑，但还有在途工作")
    elif watch_state == "reported":
        problems.append("看守报了问题后停了")

    problems += question_problems + request_problems

    notice = "领队会话的名字丢了，按席位记录认出" if seat_fallback and seat_s == "ok" else None

    result = {
        "seat": {"state": seat_s},
        "handoff": {"age_seconds": age, "behind": behind, "error": error},
        "relays": {"stopped": len(stopped), "issues": stopped, "woken": woken},
        # #626: why each stopped relay stopped (text: the words for the lead), and the stops that are not trouble.
        "relay_stops": {
            "stopped": [dict(note, text=wake_text(note.get("reason"), note.get("detail")))
                        for note in relay_notes or () if note.get("issue") in stopped],
            "held": [dict(item) for item in relays_held or ()],
        },
        "watchdog": {"state": watch_state},
        "questions": {"state": questions_s, "older_than_chat": questions_older},
        "requests": None if requests is None else {
            "state": requests_s, "older_than_chat": requests_older,
        },
        "context_used": context_used,
        "problems": problems,
        "notice": notice,
    }
    if monitor is not None:
        result["monitor"] = monitor
    return result
