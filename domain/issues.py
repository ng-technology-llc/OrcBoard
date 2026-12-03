"""Issue and PR progress, status rows, and task grouping."""

import re
from datetime import datetime, timezone

from common.models import is_cross_model
from common.names import _ROLE_TAGS, is_lead_name, parse_worker_name
from common.timefmt import _age, _parse_ts
from domain.anomalies import progress_anomaly
from domain.asks import INFERRED_WAIT_LABEL, SHELVE_SECONDS, WAIT_ALERT_SECONDS
from domain.screen import CONTEXT_WARN, quota_label
from domain.workers import (
    NO_GITHUB,
    _dispatch_issue_title,
    _number,
    _still_going,
    _waits_on_background,
    resolve_github,
)

STALE_SECONDS = 15 * 60          # no transcript write and no git change for this long...


STALE_WORKING_SECONDS = 20 * 60  # ...while working at least this long


HANDOFF_SECONDS = 10 * 60        # a finished child its lead hasn't looked at for this long


QUEUED_SECONDS = 2 * 3600        # asked for, nobody working, nobody started it


RUN_FAILED_SHOWN = 6 * 3600


RUN_OK_SHOWN = 30 * 60


RUN_STATUS = {"running": "working", "died": "done", "failed": "done", "ok": "done"}


RUN_LABEL = {"running": "后台运行中", "died": "已中断", "ok": "已完成"}


CI_MARK = {"pass": "CI ✓", "fail": "CI ✗", "pending": "CI …"}


def _bare_title(title, issue):
    """The issue number has its own tag; drop it (and the word "issue") from the title."""
    if issue:
        title = title.replace(issue, "")
    title = re.sub(r"\bissue\b", "", title, flags=re.I)
    return re.sub(r"\s+", " ", title).strip(" ：:") or title


def _project_last_activity(wid, panes, tracker, now, facts, gh):
    candidates = []
    # 1. Tracker 里 pane 的 since
    for pane in panes:
        seen = tracker.panes.get(pane)
        if seen:
            since = seen.get("since")
            if isinstance(since, (int, float)):
                candidates.append(float(since))
    # 2. facts["wrote"] 里各 agent transcript 的绝对 mtime
    wrote_map = facts.get("wrote") or {}
    for pane in panes:
        w = wrote_map.get(pane)
        if w is not None and isinstance(w, (int, float)):
            candidates.append(float(w))
    # 3. 该项目仓库 issue/PR 的 updated_at
    slug = (gh.get("repos") or {}).get(wid)
    if slug:
        for it in (gh.get("issues") or {}).get(slug, {}).values():
            ts = _parse_ts(it.get("updated_at"))
            if ts is not None:
                candidates.append(ts)
        for it in (gh.get("prs") or {}).get(slug, {}).values():
            ts = _parse_ts(it.get("updated_at"))
            if ts is not None:
                candidates.append(ts)
    if not candidates:
        return None
    max_ts = max(candidates)
    return datetime.fromtimestamp(max_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _short(cmd, limit=24):
    return cmd if len(cmd) <= limit else cmd[:limit] + "…"


def _unanswered(rows, replies):
    """Herdr's "done" means a finished turn you haven't focused yet, and "idle" one you have; neither says whether
    the agent asked you something. The transcript's words can only guess that: a stopped agent whose last reply
    reads like a question may be waiting for you, or may only mention one (#425). So the guess keeps Herdr's status
    and is shown as a muted note: not red, not counted as a decision, and it makes no card. Only a sure source
    (a card, a dialog, a terminal approval, or Herdr's own blocked) puts an agent under 待你决定. Questions
    untouched for half a day are left alone, like shelved tasks."""
    for r in rows:
        rep = replies.get(r["pane"])
        if (not rep or not rep["asks"] or r.get("quota") or _waits_on_background(r)
                or r["status"] not in ("idle", "done") or r["for_seconds"] >= SHELVE_SECONDS):
            # A finished turn waiting on its own background tasks is waiting on those, not on you (#431 over #425).
            continue
        r.update(inferred_wait=True, label=INFERRED_WAIT_LABEL)


def screen_quota_of(row, facts):
    """The limit a working agent's stall screen shows (domain/screen.py parse_stall_screen), else None."""
    progress = (facts.get("progress") or {}).get(row["pane"]) if row["status"] == "working" else None
    return ((progress or {}).get("screen") or {}).get("quota")


def quota_stopped(rows, facts):
    """The agents other than the lead that are stopped on a usage limit, with the limit each shows (#1835).

    One login serves every Claude agent on the machine, so the board reports these as one entry in the lead's health
    (lead_health_view), not as one anomaly per agent and per ticket. An agent whose screen has gone on from the limit
    prompt has no quota here (domain/screen.py parse_usage_limit) and is not in the list."""
    out = []
    for r in rows:
        if is_lead_name(r.get("name") or ""):
            continue
        quota = r.get("quota") or screen_quota_of(r, facts)
        if quota:
            out.append((r, quota))
    return out


def _annotate(rows, facts, children):
    """Give each agent row at most one anomaly: the most actionable one. The page does not list a limit once per
    agent or ticket: board.py takes it off the copies it shows and the lead's health counts it once (#1835)."""
    by_name = {r["name"]: r for r in rows}
    parent_of = {c: p for p, cs in children.items() for c in cs}
    for r in rows:
        r["anomaly"], r["level"], r["detail"], r["anomaly_kind"] = None, None, "", None
        fail = facts["fails"].get(r["pane"])
        quiet = facts["quiet"].get(r["pane"])
        progress = (facts.get("progress") or {}).get(r["pane"]) if r["status"] == "working" else None
        stall = progress_anomaly(progress, r.get("waiting_background", 0)) if progress else None
        screen_quota = screen_quota_of(r, facts)
        parent = by_name.get(parent_of.get(r["name"]))
        if r.get("quota") or screen_quota:
            r["anomaly"], r["level"], r["anomaly_kind"] = quota_label(r.get("quota") or screen_quota), "bad", "quota"
        elif fail and (r["status"] == "working" or r["needs_you"]):
            r["anomaly"], r["level"] = f"{_short(fail['cmd'])} 连续失败 {fail['count']} 次", "bad"
            r["anomaly_kind"] = "command_failed"
            r["detail"] = fail["error"]
        elif stall:
            r["anomaly"], r["level"], r["detail"], r["anomaly_kind"] = stall
        # Without tool events to go by (other harnesses, or a call that runs another agent), fall back to file writes.
        elif ((not progress or progress.get("idle") is None and progress.get("pending") is None)
              and r["status"] == "working" and quiet is not None and quiet >= STALE_SECONDS
              and r["for_seconds"] >= STALE_WORKING_SECONDS):
            r["anomaly"] = f"{int(quiet // 60)} 分钟无进展"
            r["level"] = "bad" if quiet >= 3600 else "warn"
            r["anomaly_kind"] = "no_progress"
        elif (parent and r["exact"] and r["status"] in ("done", "idle") and parent["status"] in ("done", "idle")
              and parent["for_seconds"] >= r["for_seconds"] and HANDOFF_SECONDS <= r["for_seconds"] <= 86400
              and not _waits_on_background(r)):
            # The lead stopped before this child finished and hasn't run since.
            r["anomaly"], r["level"] = f"{parent['name']} 未接收结果", "bad"
            r["anomaly_kind"] = "lead_missed"
        elif r["status"] == "working" and (r.get("context") or 0) >= CONTEXT_WARN:
            r["anomaly"], r["level"] = f"上下文 {r['context']:.0f}%，即将用尽", "warn"
            r["anomaly_kind"] = "context_low"


def _is_unticketed(row, now=None):
    if not isinstance(row, dict) or row.get("type") != "item":
        return False
    if row.get("owner") != "lead" or not row.get("repo"):
        return False
    if row.get("number"):
        return False
    if row.get("status") == "done":
        return False
    sec = row.get("updated_seconds")
    if sec is None and now is not None and row.get("changed_at") is not None:
        sec = int(now - row["changed_at"])
    if sec is None:
        return False
    return sec <= 7200


def _item_row(item, agents_by_name, github, now, project_working, slug=None, lead_mode=False,
              suppress_wait=False, require_answerable=False, held_after=None):
    # held_after (#1592): {issue: open issues its relay holds for}. Failed CI there is the lead's plan, not trouble.
    ags = [agents_by_name[n] for n in item["agents"] if n in agents_by_name]
    waiting = [a for a in ags if a["needs_you"]]
    running = [a for a in ags if _still_going(a)]
    status = item["status"]
    label = item.get("state") or ""
    finished_ago = None
    github = github or {"repo": None, "number": None, "issue": None, "prs": []}
    issue, prs = github["issue"], github["prs"]
    open_prs = [p for p in prs if p["state"] == "OPEN"]
    merged = [p for p in prs if p["state"] == "MERGED"]
    pr = open_prs[0] if open_prs else (merged[0] if merged else None)
    if item.get("user") == "done":
        status, label = "done", "你已标记完成"
    # GitHub is the record of what is finished; it overrides whatever the conversation last said.
    elif issue and issue["state"] == "CLOSED":
        status, label, finished_ago = "done", "工单已关闭", _age(issue.get("closed_at"), now)
    elif merged and not open_prs:
        status, label = "done", f"PR #{merged[0]['number']} 已合并 · 工单未关闭" if issue else f"PR #{merged[0]['number']} 已合并"
        finished_ago = _age(merged[0].get("merged_at"), now)
    waits_for_owner = status != "done" and (item["status"] == "need" or item.get("stuck_on") == "你")
    # Herdr is the live truth for the rest. Only an answerable question is a decision; the model
    # saying it's on you is useful context but has no control to act on it.
    # Only a stopped agent can be waiting on you: while one of its agents works, the task is in progress
    # whatever the conversation last said, and a "need" with no agent at all waits on no one.
    stopped = [a for a in ags if not _still_going(a)]
    asks = any(a["decide"] for a in ags) if require_answerable else (
        status == "need" or item.get("stuck_on") == "你" or any(a["decide"] for a in ags)
    )
    decide = status != "done" and not running and bool(stopped) and asks
    glance = status != "done" and not decide and not running and bool(waiting)
    if suppress_wait and decide:
        decide = False
    if decide or glance:
        status = "need"
    elif status == "need":
        status = "working" if running else "idle"
    asker = (waiting or stopped)[0] if decide or glance else None
    if waiting or ((decide or glance) and stopped):
        clock = max(waiting or stopped, key=lambda a: a["for_seconds"])
    elif running and status == "working":
        clock = min(running, key=lambda a: a["for_seconds"])
    elif finished_ago is not None:
        clock = {"for_seconds": finished_ago, "exact": True}
    else:
        clock = {"for_seconds": now - item.get("changed_at", now), "exact": True}
    # Nobody answered for half a day: the conversation has most likely moved on. Keep it, out of the way.
    shelved = (decide or glance) and clock["for_seconds"] >= SHELVE_SECONDS
    if shelved:
        decide = glance = False
        status, asker = "idle", None
    # The lead's own limit is the lead row's anomaly, not each ticket's (#1835).
    shown = [a for a in ags if a.get("anomaly_kind") != "quota"]
    flagged = next((a for a in shown if a["level"] == "bad"), None) or next((a for a in shown if a["level"] == "warn"), None)
    anomaly, level, detail = (flagged["anomaly"], flagged["level"], flagged["detail"]) if flagged else (None, None, "")
    anomaly_kind = flagged.get("anomaly_kind") if flagged else None
    # The ticket shows its own worker's stop (the Owner sees which ticket waits on the limit), but it is not an
    # anomaly of its own: the one entry is in the lead's health (#1835). A ticket with only the lead on it has none.
    quota_agent = next((a for a in ags if a.get("quota") and not is_lead_name(a.get("name") or "")), None)
    if status == "done":
        anomaly, level, detail, anomaly_kind = None, None, "", None
    elif not anomaly and pr and pr["state"] == "OPEN" and pr.get("ci") == "fail" and not (
            held_after and github["number"] in held_after):
        anomaly, level = f"PR #{pr['number']} CI 未通过", "bad"
        anomaly_kind = "ci_failed"
    elif not anomaly and not lead_mode and status == "queued" and not project_working:
        waited = now - item.get("created_at", now)
        if waited >= QUEUED_SECONDS:
            anomaly, level = f"{int(waited // 3600)} 小时无人处理", "warn"
            anomaly_kind = "unattended"
    if pr and pr["state"] == "OPEN" and pr.get("ci") and status != "done":
        label = f"{label} · {CI_MARK[pr['ci']]}" if label else CI_MARK[pr["ci"]]
    lead = ags[0] if ags else None
    alert = decide and clock["for_seconds"] >= WAIT_ALERT_SECONDS
    stage = "搁置" if shelved else _stage(item, status, decide, glance, ags, running, pr, issue, merged)
    role_of = dict(zip(item["agents"], item.get("roles") or []))
    if lead_mode:
        # With a lead, the user's one counterpart is the lead: tasks keep their stage but wait on the lead, not on you.
        decide = glance = alert = False
        if status == "need":
            status = "working"
    links = []
    if github["number"] and github["repo"]:
        prefix = "" if github["repo"] == slug else github["repo"].split("/")[-1]
        url = issue["url"] if issue else f"https://github.com/{github['repo']}/issues/{github['number']}"
        links.append({"label": f"{prefix}#{github['number']}", "url": url})
    links += [{"label": f"PR #{p['number']}", "url": p["url"]} for p in (open_prs + merged)[:3]]
    row_agents = []
    for a in ags:
        agent = {
            "name": a["name"], "pane": a["pane"], "status": a["status"], "asked": a.get("asked", False),
            "role": role_of.get(a["name"]), "harness": a["harness"], "model": a["model"], "cross": a["cross"],
            "waiting_background": a.get("waiting_background", 0),
        }
        if a.get("quota"):
            agent["quota"] = a["quota"]
        row_agents.append(agent)
    row = {
        "type": "item",
        "id": item["id"],
        "corrected": bool(item.get("user")),
        "title": _bare_title(item["title"], item.get("issue")),
        "title_src": item.get("src_title"),
        "issue": item.get("issue"),
        "status": status,
        "needs_you": status == "need",
        "shelved": shelved,
        # The one conversation the user answers to clear this: several tasks often wait on the same agent.
        "waiting_on": {"name": asker["name"], "pane": asker["pane"]} if asker and not lead_mode else None,
        "decide": decide,
        "stage": stage,
        "owner": "lead" if lead_mode else None,
        "number": github["number"],
        "synthetic": bool(item.get("synthetic")),
        "links": links,
        "chain": item["agents"],
        "harness": lead["harness"] if lead else None,
        "model": lead["model"] if lead else None,
        "effort": lead["effort"] if lead else None,
        "cross": lead["cross"] if lead else False,
        "label": label,
        "source": item.get("source") or "",
        "agents": row_agents,
        "repo": github["repo"],
        "issue_state": issue["state"] if issue else None,
        "issue_closed_ago": _age(issue.get("closed_at"), now) if issue else None,
        "prs": [{"number": p["number"], "state": p["state"], "ci": p.get("ci"), "url": p["url"],
                 "merged_ago": _age(p.get("merged_at"), now)} for p in (open_prs + merged)[:3]],
        "for_seconds": clock["for_seconds"],
        "exact": clock["exact"],
        "alert": alert,
        "anomaly": anomaly,
        "anomaly_kind": anomaly_kind,
        # A long wait shows as a bold time, not as an anomaly: it's the same fact as "要你决定".
        "level": level,
        "detail": detail,
        "updated_seconds": int(now - item["changed_at"]) if item.get("changed_at") is not None else None,
    }
    if quota_agent and status != "done":
        row["quota"] = quota_agent["quota"]
    if lead_mode:
        row["waits_for_owner"] = waits_for_owner
    row["unticketed"] = _is_unticketed(row, now)
    return row


def _stage(item, status, decide, glance, ags, running, pr, issue, merged):
    """One word for where the task stands. Built only from GitHub and Herdr facts, plus the agent roles inference named."""
    role_of = dict(zip(item["agents"], item.get("roles") or []))
    roles = {role_of.get(a["name"], "implement") for a in running}
    if status == "done":
        return "已关闭" if issue and issue["state"] == "CLOSED" else "已合并" if merged else "已完成"
    if decide:
        return "待你决定"
    if status != "queued" and "review" in roles:
        return "评审中"
    if status != "queued" and "implement" in roles:
        return "实现中"
    if pr and pr["state"] == "OPEN":
        return _pr_stage([pr])
    if status == "queued":
        return "排队中" if ags else "未开始"  # its agents may be busy with something else
    if roles:
        return "协调中"
    if glance:
        return "待查看"
    if not ags:
        return "未开始"
    return "排队中" if status == "queued" else "空闲"


def _run_row(run, now):
    state = run["state"]
    ended = run["ended"]
    if state == "failed" and now - ended > RUN_FAILED_SHOWN or state == "ok" and now - ended > RUN_OK_SHOWN:
        return None
    label = f"失败（{run['failure']}）" if state == "failed" and run.get("failure") else RUN_LABEL.get(state, "失败")
    bad = state in ("died", "failed")
    kind = "codex" if run["harness"] == "Codex" else "grok"
    return {
        "type": "run", "id": run["id"], "title": run["title"] or run["mode"] or "后台运行",
        "status": RUN_STATUS[state], "needs_you": False, "chain": [f"{kind}-p"],
        "harness": run["harness"], "model": run.get("model"), "effort": None,
        "cross": is_cross_model(kind, run.get("model")), "label": label,
        "for_seconds": now - (run["started"] if state == "running" else ended), "exact": True,
        "alert": False, "anomaly": label if bad else None, "level": "bad" if bad else None, "detail": "",
        "anomaly_kind": "run_failed" if bad else None,
    }


GROUP_RANK = {"decide": 0, "alert": 1, "glance": 2, "working": 3, "queued": 4, "outside": 5, "idle": 6, "done": 7}


def _group(r):
    if r["needs_you"]:
        return "decide" if r.get("decide") else "glance"
    if r.get("shelved"):
        return "idle"
    if _waits_on_background(r):
        return "working"
    if r.get("level") == "bad":
        return "alert"
    if r.get("outside") and r["status"] in ("working", "queued"):
        return "outside"
    if r["status"] in ("working", "queued", "done"):
        return r["status"]
    return "idle"


def _seq(r):
    """Creation order: tasks by id, then headless runs, then agents by name. Never changes while you look."""
    if r["type"] == "item":
        n = r["id"][1:]
        return (0, int(n) if n.isdigit() else 0, "")
    return (1 if r["type"] == "run" else 2, 0, r.get("id") or r.get("name") or "")


def _sort(rows):
    """Group, then a fixed order inside each group so rows don't jump on every status change.
    Only the rows waiting on you are ordered by urgency: questions first, then the longest wait."""
    for r in rows:
        r["group"] = _group(r)
    return sorted(rows, key=lambda r: (
        GROUP_RANK[r["group"]],
        -r["for_seconds"] if r["group"] in ("decide", "glance") else 0,
        _seq(r)))


def _pr_only_items(items, slug, gh, now, titles=None, excluded=None):
    """Open issues of the project's repo with an open PR but no task yet: GitHub shows work the conversations didn't."""
    if not slug:
        return []
    excluded = excluded or set()
    known = {_number(it.get("issue")) for it in items}
    issues, prs = gh["issues"].get(slug, {}), gh["prs"].get(slug, {})
    out = []
    for n, pr_nums in sorted(gh["closing"].get(slug, {}).items()):
        if n in known or n in excluded or n not in issues or issues[n]["state"] != "OPEN":
            continue
        if any(prs.get(p, {}).get("state") == "OPEN" for p in pr_nums):
            title = titles.short_title(slug, n, issues[n]["title"]) if titles else issues[n]["title"]
            out.append({"id": f"g{n}", "title": title, "src_title": issues[n]["title"], "issue": f"#{n}",
                        "status": "working", "agents": [],
                        "state": "", "source": "", "created_at": now, "changed_at": now, "synthetic": True})
    return out


def _open_prs_for(slug, number, gh):
    """Open PRs linked to an issue number, plus an open PR with that number itself."""
    if not slug:
        return []
    prs = gh["prs"].get(slug, {})
    numbers = set(gh["closing"].get(slug, {}).get(number, []))
    numbers.update(n for n, pr in prs.items() if number in (pr.get("closes") or []))
    if number in prs:
        numbers.add(number)
    return [n for n in sorted(numbers) if prs.get(n, {}).get("state") == "OPEN"]


def _worker_has_open_issue_or_pr(slug, number, gh):
    issue = gh["issues"].get(slug, {}).get(number) if slug else None
    return bool(issue and issue["state"] == "OPEN") or bool(_open_prs_for(slug, number, gh))


def _worker_item(number, slug, gh, now, titles=None):
    issue = gh["issues"].get(slug, {}).get(number) if slug else None
    title = issue["title"] if issue else f"工单 #{number}"
    if issue and titles:
        title = titles.short_title(slug, number, issue["title"])
    out = {"id": f"g{number}", "title": title, "src_title": issue["title"] if issue else title,
           "issue": f"#{number}", "status": "working", "agents": [], "roles": [],
           "state": "", "source": "", "created_at": now, "changed_at": now, "synthetic": True}
    if not issue:
        prs = _open_prs_for(slug, number, gh)
        if prs:
            out["pr"] = f"#{prs[0]}"
    return out


def _move_agent_to(item, name, role):
    """Add an agent to a task, keeping agents and roles parallel."""
    agents = item["agents"]
    roles = list(item.get("roles") or [])
    if len(roles) < len(agents):
        roles.extend([None] * (len(agents) - len(roles)))
    if name in agents:
        roles[agents.index(name)] = role
    else:
        agents.append(name)
        roles.append(role)
    item["roles"] = roles


def _remove_agent_from(item, name):
    """Remove an agent and its role from a task without touching the stored item."""
    agents = item["agents"]
    if name not in agents:
        return
    roles = list(item.get("roles") or [])
    keep = [i for i, agent in enumerate(agents) if agent != name]
    item["agents"] = [agents[i] for i in keep]
    if "roles" in item or roles:
        item["roles"] = [roles[i] if i < len(roles) else None for i in keep]


def _place_named_workers(items, agent_rows, slug, gh, now, titles=None, deleted=None):
    """Move named issue workers to their issue's row, adding a row when needed."""
    if not slug:
        return items, set()
    deleted = deleted or set()
    by_number = {}
    placed = set()
    for it in items:
        number = _number(it.get("issue"))
        if number:
            by_number.setdefault(number, []).append(it)
    for agent in agent_rows:
        if not agent.get("named"):
            continue
        parsed = parse_worker_name(agent["name"])
        if not parsed:
            continue
        number, role = parsed
        if number in deleted or not _worker_has_open_issue_or_pr(slug, number, gh):
            continue
        target = next((it for it in by_number.get(number, ())
                       if it.get("status") != "done" and it.get("user") != "done"), None)
        if target is None:
            if agent["status"] not in ("working", "blocked", "done"):
                continue
            target = _worker_item(number, slug, gh, now, titles)
            items.append(target)
            by_number.setdefault(number, []).append(target)
        for it in items:
            if it is not target:
                _remove_agent_from(it, agent["name"])
        _move_agent_to(target, agent["name"], role)
        placed.add(agent["name"])
    return items, placed


def _task_rows(items, agent_rows, now, gh=None, ws="", runs=(), lead=None, titles=None):
    """Rows for a project that has a task list: tasks first, then live agents no task covers.
    Returns (rows shown, done, total, batch): batch counts the GitHub issues this round of work touched."""
    gh = gh or NO_GITHUB
    slug = gh["repos"].get(ws)
    # The tracker saves these items after the board is built, so relocate agents on copies.
    deleted = {_number(it.get("issue")) for it in items if it.get("user") == "delete"}
    deleted.discard(None)
    items = [dict(it, agents=list(it.get("agents") or []), roles=list(it.get("roles") or []))
             for it in items if it.get("user") != "delete"]
    items = items + _pr_only_items(items, slug, gh, now, titles, deleted)
    items, relocated = _place_named_workers(items, agent_rows, slug, gh, now, titles, deleted)
    # Show the issue's title in place of a dispatch placeholder. These are copies, so state keeps the placeholder.
    for it in items:
        shown = _dispatch_issue_title(it, slug, gh, titles)
        if shown:
            it["title"], it["src_title"] = shown
    by_name = {r["name"]: r for r in agent_rows}
    working = any(r["status"] == "working" for r in agent_rows)
    held_after = relays_held_after((gh.get("relays") or {}).get(ws) or {},
                                   (gh.get("issues") or {}).get(slug, {}) if slug else {})
    rows = [_item_row(it, by_name, resolve_github(it, slug, gh), now, working, slug,
                      lead_mode=lead is not None, require_answerable=True, held_after=held_after)
            for it in items]
    if lead is None:
        # Several inferred rows often share one stopped agent. Only its newest row waits on you;
        # rebuild the rest so needs_you, status and the derived group all agree.
        def age_and_id(pair):
            i, it = pair
            match = re.fullmatch(r"t(\d+)", it["id"])
            return (it.get("changed_at", 0), int(match[1]) if match else -1, it["id"]), i

        latest = {}
        for i, (it, row) in enumerate(zip(items, rows)):
            pane = (row.get("waiting_on") or {}).get("pane")
            if not pane or not row["decide"]:
                continue
            key, index = age_and_id((i, it))
            if pane not in latest or key > latest[pane][0]:
                latest[pane] = (key, index)
        rows = [
            row if (row.get("waiting_on") or {}).get("pane") in latest
            and latest[row["waiting_on"]["pane"]][1] == i
            else _item_row(it, by_name, resolve_github(it, slug, gh), now, working, slug,
                           suppress_wait=True, require_answerable=True, held_after=held_after)
            for i, (it, row) in enumerate(zip(items, rows))
        ]
    # Work with no issue goes to its own group, unless most of this project's work has no issue anyway.
    open_rows = [r for r in rows if r["status"] != "done"]
    if sum(bool(r["number"]) for r in open_rows) * 2 >= len(open_rows):
        for r in open_rows:
            r["outside"] = not r["number"]
    covered = {n for it in items if it["status"] != "done" and it.get("user") != "done" for n in it["agents"]}
    loose = [dict(r, type="agent") for r in agent_rows if r is not lead
             and r["name"] not in covered and r["name"] not in relocated
             and (r["needs_you"] or _still_going(r) or r.get("level"))]
    done = sorted((r for r in rows if r["status"] == "done"), key=lambda r: r["for_seconds"])
    extra = [r for r in (_run_row(x, now) for x in runs) if r]
    shown = _sort([r for r in rows if r["status"] != "done"] + loose + extra) + _sort(done[:1])
    batch = {r["number"] for r in rows if r["number"]}
    batch_done = {r["number"] for r in rows if r["number"] and r["status"] == "done"} - {r["number"] for r in open_rows if r["number"]}
    open_issues = {n for n, i in gh["issues"].get(slug, {}).items() if i["state"] == "OPEN"} if slug else set()
    return shown, len(done), len(rows), {
        "issues": len(batch), "issues_done": len(batch_done), "other_open": len(open_issues - batch),
        "issues_url": f"https://github.com/{slug}/issues" if slug else None,
    }


HELD_FOR = "held_for"  # the issues the lead holds a relay for (#1592); a relay that waits on open ones is not stopped


def relay_held_for(relay, issues):
    """The issues a relay record holds for that are still not closed (#1592), in the order the lead wrote them.

    held_for is a list of issue numbers the lead writes into relay-<N>.json. An issue counts as open unless its GitHub
    state is CLOSED, so an issue the board does not know yet keeps the relay waiting. [] when the field is missing or
    every issue in it is closed."""
    held = relay.get(HELD_FOR) if isinstance(relay, dict) else None
    if not isinstance(held, list):
        return []
    return [
        n for n in held
        if isinstance(n, int) and not isinstance(n, bool) and (issues.get(n) or {}).get("state") != "CLOSED"
    ]


def relays_held_after(relays, issues):
    """{issue: [open issues it holds for]} for each of one project's relay records that holds for open issues (#1592)."""
    found = {}
    for number, relay in (relays or {}).items():
        open_held = relay_held_for(relay, issues or {})
        if open_held:
            found[number] = open_held
    return found


def _issue_prs(slug, number, gh):
    """PRs linked to an issue, with their number included on each record."""
    prs = (gh.get("prs") or {}).get(slug, {})
    numbers = (gh.get("closing") or {}).get(slug, {}).get(number, [])
    return [dict(prs[n], number=n) for n in numbers if n in prs]


def _pr_stage(open_prs):
    """The stage of a task whose PR is open: its CI state, else that the PR is open."""
    ci = open_prs[0].get("ci") if open_prs else None
    return {"fail": "CI 未通过", "pending": "CI 运行中", "pass": "待合并"}.get(ci, "PR 已开")


def _role_word(role):
    if isinstance(role, dict):
        return role.get("word")
    return (_ROLE_TAGS.get(role) or {}).get("word")
