"""Worker status, roles, brief, and activity rendering."""

import os
import re

import redaction
from common.models import harness_name, is_cross_model
from common.names import (
    _ROLE_TAGS,
    _is_worker_window,
    _parse_worker_name,
    is_lead_name,
    parse_worker_name,
    worker_issue,
)
from domain.asks import WAIT_ALERT_SECONDS

NEEDS_YOU = {"done", "blocked"}


STATUS_RANK = {"blocked": 0, "done": 1, "working": 2, "unknown": 3, "idle": 4}


STATUS_LABEL = {
    "blocked": "等待回复",
    "done": "已完成，待查看",
    "working": "工作中",
    "idle": "空闲",
    "unknown": "状态不明",
}


NO_TOOL_SECONDS = 8 * 60         # working with no tool call or result for this long is stuck (shown within 10 minutes)


BACKGROUND_WAIT_SECONDS = 30 * 60  # only waiting on one command for this long


STOPPED_SECONDS = 90             # the transcript's turn ended this long ago while Herdr still says working


NO_GITHUB = {"repos": {}, "issues": {}, "prs": {}, "closing": {}}


POLLED = "polled"  # set in the facts by a poll round that stored its own reads of the lead's files (#619)


NO_FACTS = {"fails": {}, "quiet": {}, "progress": {}, "background": {}, "activity": {}, "replies": {}, "runs": {},
            "wrote": {}, "lead_turns": {}, "github": NO_GITHUB, "leads": {},
            "coord_dirs": {}, "lead_questions": {}, "lead_requests": {}}


_DISPATCH_TITLE = re.compile(r"执行 (\S+) 派发任务")


ACTIVITY_TOOL_LIMIT = 80   # the object of a tool call, as the page shows it (#444)


ACTIVITY_SAID_LIMIT = 120  # the first line of what an agent last wrote


def _number(ref):
    m = re.search(r"\d+", str(ref or ""))
    return int(m[0]) if m else None


def resolve_github(item, slug, gh):
    """What GitHub says about a task's issue and PRs: {"repo", "number", "issue", "prs"}.
    A number missing from the project's own repo is looked up in the other projects' repos,
    since a lead in one project may track another repo's issue."""
    num, pr_num = _number(item.get("issue")), _number(item.get("pr"))
    repo = slug
    if num and slug and num not in gh["issues"].get(slug, {}):
        others = [r for r, issues in gh["issues"].items() if r != slug and num in issues]
        if len(others) == 1:
            repo = others[0]
    issue = gh["issues"].get(repo, {}).get(num) if num and repo else None
    pr_nums = list(gh["closing"].get(repo, {}).get(num, [])) if issue else []
    if pr_num and pr_num not in pr_nums and pr_num in gh["prs"].get(repo, {}):
        pr_nums.append(pr_num)
    prs = [dict(gh["prs"][repo][n], number=n) for n in pr_nums if n in gh["prs"].get(repo, {})]
    return {"repo": repo, "number": num, "issue": issue, "prs": prs}


def _dispatch_issue_title(item, slug, gh, titles):
    """(short title, issue title) for a dispatch placeholder ("执行 <工人名> 派发任务") whose issue GitHub knows, else None."""
    match = _DISPATCH_TITLE.fullmatch(str(item.get("title") or "").strip())
    if not match or parse_worker_name(match[1]) is None or not slug or not gh:
        return None
    github = resolve_github(item, slug, gh)
    if not github["issue"]:
        return None
    src = github["issue"]["title"]
    return (titles.short_title(github["repo"], github["number"], src) if titles else src), src


def _title(agent):
    title = (agent.get("terminal_title_stripped") or "").strip()
    generic = {"", harness_name(agent["agent"]).lower(), agent["agent"]}
    if title.lower() in generic:
        cwd = agent.get("foreground_cwd") or agent.get("cwd") or ""
        return f"未命名会话 · {os.path.basename(cwd.rstrip('/')) or '~'}"
    return title


def _lead_card_title(terminal_title, dialog, asks):
    """The current thing a lead is asking, falling back to its terminal title."""
    dialog_question = str((dialog or {}).get("question") or "").strip()
    if dialog_question:
        return dialog_question
    for ask in asks or ():
        if not isinstance(ask, dict) or ask.get("answered"):
            continue
        title = str(ask.get("title") or ask.get("question") or "").strip()
        if title:
            return title
    return terminal_title


def _agent_task_title(tracker, workspace_id, name, slug=None, gh=None, titles=None):
    candidates = [
        item for item in tracker.projects.get(workspace_id, {}).get("items", [])
        if item.get("user") != "delete" and name in (item.get("agents") or [])
    ]
    candidates.sort(key=lambda item: (
        item.get("status") == "done" or item.get("user") == "done",
        -(item.get("changed_at") or 0),
    ))
    if not candidates:
        return ""
    shown = _dispatch_issue_title(candidates[0], slug, gh, titles)
    return shown[0] if shown else str(candidates[0].get("title") or "").strip()


def _agent_task_role(tracker, workspace_id, name):
    if not tracker or not workspace_id or not name:
        return None
    items = (tracker.projects.get(workspace_id) or {}).get("items") or []
    for it in items:
        agents = it.get("agents") or []
        if name in agents:
            roles = it.get("roles") or []
            idx = agents.index(name)
            if idx < len(roles):
                return roles[idx]
    return None


def agent_role(name, named=True, inferred_role=None):
    """Determine role tag for an agent: {"kind": "lead"|"worker"|"reviewer", "word": "..."} or None."""
    if not named or not name:
        return None
    name = str(name).strip()
    if is_lead_name(name):
        return {"kind": "lead", "word": "领队"}
    parsed = _parse_worker_name(name)
    if parsed:
        tag = _ROLE_TAGS[parsed[1]]
        if tag["kind"] != "process":
            return dict(tag)
    if inferred_role == "implement":
        return {"kind": "worker", "word": "实现"}
    elif inferred_role == "review":
        return {"kind": "reviewer", "word": "评审"}
    return None


def _agent_brief(agent, tracker, slug, gh, titles):
    name = agent.get("name") or agent["pane_id"].split(":")[-1]
    if is_lead_name(name):
        return ""
    if agent.get("name"):
        parsed = _parse_worker_name(name)
        if parsed:
            number, role, _ = parsed
            tag = _ROLE_TAGS[role]
            if tag["kind"] == "process":
                return _title(agent)
            issue = (gh or {}).get("issues", {}).get(slug, {}).get(number) if slug else None
            source_title = (issue.get("title") or "") if issue else ""
            plain = None
            if titles:
                t_dict = getattr(titles, "issue_titles", None)
                if t_dict is None and isinstance(titles, dict):
                    t_dict = titles
                if t_dict and f"{slug}#{number}" in t_dict:
                    entry = t_dict[f"{slug}#{number}"]
                    if isinstance(entry, dict):
                        plain = entry.get("plain")
                        if not source_title and entry.get("src"):
                            source_title = entry["src"]
            action = tag["word"]
            if plain:
                return f"{action} #{number}：{plain.strip()}".strip()
            elif source_title:
                t_str = source_title.strip()
                if len(t_str) > 24:
                    t_str = t_str[:24] + "…"
                return f"{action} #{number}：{t_str}".strip()
            elif issue is not None:
                return f"{action} #{number}".strip()
    task_title = _agent_task_title(tracker, agent["workspace_id"], name, slug, gh, titles)
    if task_title:
        verb = "正在处理" if agent.get("agent_status") == "working" else "上次任务"
        return f"{verb}：{task_title}"
    return _title(agent)


def waiting_background(background):
    """How many of an agent's subagents and Monitors are still out (#423 counts). Background shells do not count:
    the lead's wait scripts and dev servers run for a long time without being unfinished work (diag #421 Q5).
    None means unknown, so nothing is waited on."""
    if not background:
        return 0
    return int(background.get("agents") or 0) + int(background.get("monitors") or 0)


def _waits_on_background(row):
    """A finished turn (Herdr done or idle) still waiting on its own subagents or Monitors: not a question to you."""
    return row.get("waiting_background", 0) > 0 and row.get("status") in ("done", "idle") and not row.get("quota")


def _still_going(row):
    """Herdr says working, or the turn is finished but its own background tasks have not come back (#423 counts)."""
    return row["status"] == "working" or _waits_on_background(row)


def _activity_text(text, limit):
    """A line for the page (#444): secrets masked first, then cut to `limit` characters, the ellipsis counted.
    Masking before the cut keeps a secret that straddles the cut from showing its first half."""
    text = redaction.redact(str(text or "")).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def activity_view(raw, now):
    """An agent's activity as the page reads it (#444): what it last called and last wrote, and how many seconds
    ago each happened or was read. `raw` is collect.transcript_reader.Reader.activity's record; None when that is None."""
    if not raw:
        return None

    def ago(at):
        return None if at is None else max(0, round(now - at))

    return {
        "tool": raw.get("tool"),
        "what": _activity_text(raw.get("what"), ACTIVITY_TOOL_LIMIT) or None,
        "tool_seconds": ago(raw.get("tool_at")),
        "tool_running": bool(raw.get("tool_running")) and raw.get("tool") is not None,
        "said": _activity_text(raw.get("said"), ACTIVITY_SAID_LIMIT) or None,
        "said_seconds": ago(raw.get("said_at")),
        "read_seconds": ago(raw.get("read_at")),
    }


def agent_row(agent, tracker, now, slug=None, gh=None, titles=None, tab_label=None, windows=None, background=None,
              activity=None):
    pane, kind, status = agent["pane_id"], agent["agent"], agent["agent_status"]
    seen = tracker.panes.get(pane, {"since": now, "exact": False})
    pane_seen = tracker.pane_seen.get(pane)
    if status == "done" and isinstance(pane_seen, (int, float)) and pane_seen >= seen["since"]:
        status = "idle"
    model, effort = tracker.model_for(pane, kind)
    quota = tracker.quota_for(pane, kind) if status != "working" else None
    resume = tracker.resume_for(pane) if status != "working" else None
    if resume:
        # The transcript says the lead stopped on its usage limit; that reset time is the one to show.
        quota = {"reset_at": resume["reset_at"], "auto": {"state": resume["state"], "at": resume.get("at")}}
    waited = now - seen["since"]
    named = bool(agent.get("name"))
    name = agent.get("name") or pane.split(":")[-1]
    inferred_role = _agent_task_role(tracker, agent.get("workspace_id"), name)
    worker = _is_worker_window(name, named)
    waiting = waiting_background(background)
    waits = waiting > 0 and status in ("done", "idle") and not quota
    row = {
        "pane": pane,
        "name": name,
        "named": named,
        "worker": worker,
        "worker_issue": worker_issue(agent, name, windows) if worker else None,
        "role": agent_role(name, named=named, inferred_role=inferred_role),
        "kind": kind,
        "harness": harness_name(kind),
        "model": model,
        "effort": effort,
        "cross": is_cross_model(kind, model),
        "title": _title(agent),
        "brief": _agent_brief(agent, tracker, slug, gh, titles),
        "status": status,
        "label": f"在等后台任务（{waiting} 个）" if waits else STATUS_LABEL.get(status, status),
        "needs_you": status in NEEDS_YOU and not quota and not waits,
        # A question (blocked) needs a decision; a finished turn (done) only needs a look.
        "decide": status == "blocked" and not quota,
        "for_seconds": waited,
        "exact": seen["exact"],
        "alert": status == "blocked" and not quota and waited >= WAIT_ALERT_SECONDS,
        "asked": False,
        "context": tracker.context_for(pane, kind),
        "context_used": tracker.context_used_for(pane, kind),
        "tab_label": tab_label,
        # Background tasks still out by kind; None when the transcript is unknown (not zero).
        "background": background,
        "waiting_background": waiting,
        # What the agent is doing now (#444); None when its transcript is unknown.
        "activity": activity_view(activity, now),
    }
    if quota:
        row["quota"] = quota
    return row
