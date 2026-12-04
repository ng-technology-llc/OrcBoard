"""Project glance items, ordering, and questions file view."""

import re

from common.timefmt import _age
from domain.issues import _is_unticketed, _issue_prs, _pr_stage, _role_word
from domain.relays import (
    ENDED,
    RELAY_APPROVAL,
    RELAY_QUEUED,
    WORKING,
    _approval_ask,
    relay_line,
    relay_waits,
)
from domain.workers import NO_GITHUB, _waits_on_background

RECENT_CLOSED_SECONDS = 7 * 86400


GLANCE_LIMIT = 5


def _is_lead_agent(agent):
    role = agent.get("role") if isinstance(agent, dict) else None
    return isinstance(role, dict) and role.get("kind") == "lead"


def _answerable_lead_entry(row, asks, dialog):
    """Whether a lead-owned task has a real control the Owner can use right now."""
    if not row or not row.get("waits_for_owner"):
        return False
    if dialog:
        return True
    number = row.get("number")
    if number is None:
        return False
    pattern = re.compile(rf"#{number}(?!\d)")
    return any(
        isinstance(ask, dict)
        and not ask.get("answered")
        and pattern.search(str(ask.get("question") or ""))
        for ask in asks or ()
    )


def _issue_progress(issue, row, open_prs, now, asks=(), dialog=False):
    """Shared issue classification: closed · decide · working · pr · nobody."""
    closed_ago = _age(issue.get("closed_at"), now)
    if issue.get("state") != "OPEN":
        if closed_ago is None or closed_ago > RECENT_CLOSED_SECONDS:
            return None, closed_ago
        return "closed", closed_ago
    if row and row.get("group") == "decide":
        return "decide", closed_ago
    agents = row.get("agents") if row else []
    if row and agents and all(_is_lead_agent(a) for a in agents) and _answerable_lead_entry(row, asks, dialog):
        return "decide", closed_ago
    if row and row.get("status") != "done" and any(not _is_lead_agent(a) for a in agents):
        return "working", closed_ago
    if open_prs:
        return "pr", closed_ago
    return "nobody", closed_ago


def closed_in_window(slug, gh, now):
    """The closed issues shared by the project glance and completion summaries."""
    if not slug:
        return {}
    found = {}
    issues = (gh or NO_GITHUB).get("issues") or {}
    for number, issue in issues.get(slug, {}).items():
        progress, _ = _issue_progress(issue, None, (), now)
        if progress == "closed":
            if issue.get("state_reason") in ("NOT_PLANNED", "DUPLICATE"):
                continue
            found[number] = issue
    return found


def excluded_closed_in_window(slug, gh, now):
    """Closed issues in the window that were not completed: declined or duplicate."""
    if not slug:
        return {}
    found = {}
    issues = (gh or NO_GITHUB).get("issues") or {}
    for number, issue in issues.get(slug, {}).items():
        progress, _ = _issue_progress(issue, None, (), now)
        if progress == "closed" and issue.get("state_reason") in ("NOT_PLANNED", "DUPLICATE"):
            found[number] = issue
    return found


def _work_stage(stage, open_prs, roles):
    """A task on an agent or a PR never reads as waiting on you: say what it is doing instead."""
    if stage not in ("待你决定", "等你"):
        return stage
    if open_prs:
        return _pr_stage(open_prs)
    words = {_role_word(role) for role in roles or []}
    return "评审中" if "评审" in words else "实现中" if "实现" in words else "进行中"


def _task_stage(progress, row, open_prs):
    """The stage an issue shows on the project glance and the issues page."""
    if progress == "nobody":
        return "未开始"
    if row:
        stage = row.get("stage")
        if progress in ("working", "pr"):
            stage = _work_stage(stage, open_prs, [a.get("role") for a in row.get("agents") or []])
        return stage
    if progress == "pr":
        return _pr_stage(open_prs)
    return "已关闭" if progress == "closed" else "未开始"


def _lead_asks(lead):
    """The asks in the lead's current report, answered or not."""
    return [ask for ask in ((lead or {}).get("report") or {}).get("asks") or [] if isinstance(ask, dict)]


def _lead_waiting(lead):
    """What the lead listed under 「在等你、现在不用回的」 in its latest message."""
    return [item for item in (lead or {}).get("waiting_owner") or [] if isinstance(item, dict) and item.get("text")]


def _decide_ask(number, row, asks):
    """What the Owner has to decide: the open lead ask that names this issue, else the task's label, else its source."""
    pattern = re.compile(rf"#{number}(?!\d)")
    for ask in asks or []:
        question = str(ask.get("question") or "").strip()
        if question and not ask.get("answered") and pattern.search(question):
            return question
    return str((row or {}).get("label") or (row or {}).get("source") or "")


def _waiting_owner_items(number, waiting):
    """The lead's 「在等你、现在不用回的」 entries that name this issue, in the lead's order."""
    return [item for item in waiting or () if item.get("issue") == number]


def _glance_item(number, issue, row, progress, tracker, open_prs=(), asks=(), waiting=()):
    agents = row.get("agents") if row else []
    names = [a.get("name") for a in (agents or []) if a.get("name")]
    roles = [a.get("role") for a in (agents or [])]
    if not any(roles):
        roles = []
    if progress == "nobody":
        stage = _pr_stage(open_prs) if open_prs else "未开始"
        names = []
        roles = []
    elif progress == "decide":
        stage = "待你决定"
    else:
        stage = _task_stage(progress, row, list(open_prs))
    item = {
        "number": number,
        "title": tracker.short_title(issue["_repo"], number, issue["title"]),
        "plain": tracker.plain_title(issue["_repo"], number, issue["title"]),
        "stage": stage,
        "agents": names,
        "roles": roles,
        "url": issue.get("url"),
    }
    if progress == "closed":
        item["closed_at"] = issue.get("closed_at")
        item["closed_ago"] = issue.get("_closed_ago")
    if progress == "decide":
        item["waiting_on"] = ((row or {}).get("waiting_on") or {}).get("pane")  # no row: a relay waits (#626)
        item["ask"] = _decide_ask(number, row, asks)
    action = _waiting_owner_items(number, waiting)
    if action:
        # Every entry naming this issue keeps its own line: one issue can wait on several things
        # (upload the statements, confirm the skips, fill in the owner), and each must stay readable.
        item["waiting_owner"] = True
        item["waiting_owner_texts"] = [entry["text"] for entry in action]
    return item


def _glance_order(group, number, issue, row, closed_ago, now):
    """Newest closures first; longest-running task rows first; otherwise newest issue updates first."""
    updated_ago = _age(issue.get("updated_at"), now)
    if group == "closed":
        return (closed_ago is None, closed_ago if closed_ago is not None else 0, number)
    if group == "doing" and row and isinstance(row.get("for_seconds"), (int, float)):
        return (0, -row["for_seconds"], updated_ago if updated_ago is not None else 1e12, number)
    return (1 if group == "doing" else 0, updated_ago if updated_ago is not None else 1e12, number)


def _is_working(worker):
    """Herdr says the window is working and no anomaly stops it: 正在进行. Anything else is 结束 (#385)."""
    return (worker.get("status") == "working" and not worker.get("anomaly")) or _waits_on_background(worker)


def _worker_model(worker):
    """The model a worker runs on, else its harness, else "" (#397)."""
    return worker.get("model") or worker.get("harness") or ""


def _window_line(worker):
    """A window under its issue: its name, its role word, its model, and whether it is 正在进行 or 结束."""
    return {"name": worker["name"], "role": _role_word(worker.get("role")), "model": _worker_model(worker),
            "status": WORKING if _is_working(worker) else ENDED}


def _attach_windows(item, workers):
    """An issue in 进行中 has no stage of its own: every window on it is listed with its state."""
    item.update(
        stage=None,
        windows=[_window_line(w) for w in workers],
        workers=[w["name"] for w in workers],
        agents=[w["name"] for w in workers],
        roles=[w.get("role") for w in workers],
    )


def _loose_worker(worker, issues):
    """A working window on no open issue: its own line under 进行中. A closed issue it names is kept for the line."""
    number = worker.get("worker_issue")
    closed = number is not None and (issues.get(number) or {}).get("state") != "OPEN"
    line = {"name": worker["name"], "title": worker.get("title") or "", "issue": number if closed else None,
            "model": _worker_model(worker)}
    if _waits_on_background(worker):
        # Finished, but its own subagents or Monitors are still out (#431): the line says so instead of 正在进行.
        line["waiting"] = worker["waiting_background"]
    return line


def project_glance(slug, gh, rows, tracker, now, no_issue_rows=None, asks=(), waiting=(), dialog=False, workers=None,
                   relays=None, index=None, relay_records=None):
    """The project's GitHub issues at a glance, using the same groups as issues_view.

    asks: the lead's asks. waiting: what the lead listed under 「在等你、现在不用回的」.
    dialog: whether the lead has an answerable terminal dialog.
    workers: the project's agents of every status. A worker window names its issue (worker_issue). An open issue
    with a working window is 进行中, listing every window on it; any other open issue is 没人在做. A working
    window on no open issue is loose: listed under 进行中 on its own. Ended windows on no issue are not listed.
    relays: {issue: step} for the relays still running (running_relays). An open issue with one is 进行中 too, with
    a line saying what the relay waits on (#393). Defaults to the project's rows.
    index: when a dict is passed, it is filled with {issue: {stage, workers}} for every issue listed, cut short or not
    (#429: the lead's requests read the same stage the glance shows). The return dict also carries relay_steps:
    {str(issue): step} for every 进行中 issue with a running relay, not truncated by GLANCE_LIMIT (#41).
    relay_records: the watcher's {issue: fact} for the project's relay records (#626). An issue whose relay queues
    for a worker slot (relay_waits: queued) reads 排队中 under 没人在做 unless a window works on it; an issue whose
    relay stopped for the Owner's approval reads 待你批准 under 待你决定."""
    if not slug:
        return None
    gh = gh or NO_GITHUB
    recently_closed = closed_in_window(slug, gh, now)
    rows_by_issue = {}
    for row in rows:
        if row.get("type") == "item" and row.get("number") and row.get("repo") == slug:
            rows_by_issue.setdefault(row["number"], row)
    if workers is None:
        workers = rows if no_issue_rows is None else no_issue_rows
    workers = [w for w in workers or () if w.get("worker")]
    github_issues = (gh.get("issues") or {}).get(slug, {})
    issues = dict(github_issues)
    for w in workers:
        if w.get("worker_issue") is not None:
            issues.setdefault(w["worker_issue"], {"state": "OPEN", "title": "", "url": None, "closed_at": None, "updated_at": None})
    # A window on an open issue is linked to it. A working window on no open issue is loose: its own line.
    linked, loose = {}, []
    for w in workers:
        number = w.get("worker_issue")
        if number is not None and issues[number].get("state") == "OPEN":
            linked.setdefault(number, []).append(w)
        elif _is_working(w):
            loose.append(w)
    relays = relays or {}
    waits = relay_waits(relay_records)
    relay_numbers = {number for number in relays
                     if (issues.get(number) or {}).get("state") == "OPEN" and waits.get(number) != "queued"}
    doing_numbers = {number for number, ws in linked.items() if any(_is_working(w) for w in ws)} | relay_numbers
    buckets = {key: [] for key in ("you", "doing", "nobody", "closed")}
    counts = {"open": 0, "you": 0, "doing": 0, "nobody": 0, "closed_7d": 0}
    relay_steps = {}
    for number, issue in issues.items():
        open_prs = [pr for pr in _issue_prs(slug, number, gh) if pr.get("state") == "OPEN"]
        progress, closed_ago = _issue_progress(
            issue, rows_by_issue.get(number), open_prs, now, asks=asks, dialog=dialog,
        )
        if progress is None:
            continue
        if progress == "closed":
            if number not in recently_closed:
                continue
            group = "closed"
            counts["closed_7d"] += 1
        else:
            counts["open"] += 1
            if progress == "decide":
                group = "you"
            elif number in doing_numbers:
                group, progress = "doing", "working"
            elif waits.get(number) == "approval":
                group, progress = "you", "approval"
            else:
                group, progress = "nobody", "nobody"
            counts[group] += 1
        issue = dict(issue, _repo=slug, _closed_ago=closed_ago)
        row = rows_by_issue.get(number)
        order = _glance_order(group, number, issue, row, closed_ago, now)
        approval = progress == "approval"
        if approval:
            progress = "decide"
        item = _glance_item(number, issue, row, progress, tracker, open_prs, asks, waiting)
        if number not in github_issues:
            item["title"] = item["plain"] = f"#{number}（标题暂时取不到）"
        wait = waits.get(number) if group in ("you", "doing", "nobody") else None
        if approval:
            item.update(stage=RELAY_APPROVAL, ask=_approval_ask((relay_records or {}).get(number)), relay_wait=wait)
        elif wait == "queued" and group == "nobody":
            item.update(stage=RELAY_QUEUED, relay_wait=wait)
        if group == "doing":
            _attach_windows(item, linked.get(number, []))
            if number in relays:
                item["relay"] = "接力 · " + RELAY_QUEUED if wait == "queued" else relay_line(relays[number])
        relay_step = relays.get(number) if group == "doing" else None
        if isinstance(relay_step, str) and relay_step:
            relay_steps[str(number)] = relay_step
        if index is not None:
            index[number] = {"stage": item["stage"], "relay": item.get("relay"),
                             "relay_step": relay_step,
                             "workers": [w["name"] for w in linked.get(number, []) if _is_working(w)]}
        buckets[group].append((order, item))
    groups = {}
    for key, entries in buckets.items():
        entries.sort(key=lambda entry: entry[0])
        items = [item for _, item in entries]
        groups[key] = {"items": items[:GLANCE_LIMIT], "more": max(0, len(items) - GLANCE_LIMIT)}
    tagged = {
        item["number"] for group in groups.values() for item in group["items"]
        if item.get("waiting_owner")
    }
    leftover = _waiting_owner_group(
        (gh.get("issues") or {}).get(slug, {}), tagged, tracker, slug, waiting,
    )
    if leftover["items"]:
        groups["waiting"] = leftover
    no_issue_rows = rows if no_issue_rows is None else no_issue_rows
    is_lead_project = any(r.get("owner") == "lead" for r in no_issue_rows)
    if is_lead_project and slug:
        no_issue = sum(1 for row in no_issue_rows if _is_unticketed(row, now))
    else:
        no_issue = sum(row.get("type") == "item" and not row.get("number") and row.get("status") != "done"
                       for row in no_issue_rows)
    loose_items = [_loose_worker(w, issues) for w in loose]
    return {**counts, "no_issue": no_issue, "groups": groups, "loose": loose_items, "relay_steps": relay_steps}


def _waiting_owner_group(issues, tagged, tracker, slug, waiting):
    """What the lead listed under 「在等你、现在不用回的」, except entries already tagged onto a shown row.

    An entry that names an issue the checklist shows with its tag is not repeated here: that issue's
    own row carries the tag. The others keep the lead's wording in the lead's order."""
    items = []
    for item in waiting or ():
        number = item.get("issue")
        if number is not None and number in tagged:
            continue
        entry = {"text": item.get("text") or "", "issue": number, "number": number, "url": None}
        issue = (issues or {}).get(number)
        if issue:
            entry["url"] = issue.get("url")
            if slug:
                entry["title"] = tracker.plain_title(slug, number, issue.get("title") or "")
        items.append(entry)
    return {"items": items[:GLANCE_LIMIT], "more": max(0, len(items) - GLANCE_LIMIT)}


def questions_file_view(found, lead_pane):
    """What the board shows of a project's lead questions.json (#414). Read-only: the file only decides its status line."""
    found = found or {}
    present = bool(found.get("present"))
    return {
        "present": present,
        "error": found.get("error") if present else None,
        "updated_at": found.get("updated_at") if present else None,
        "lead_pane": found.get("lead_pane") if present else None,
        "mine": present and found.get("lead_pane") is not None and found.get("lead_pane") == lead_pane,
        "open": len(found.get("cards") or []) if present else 0,
    }
