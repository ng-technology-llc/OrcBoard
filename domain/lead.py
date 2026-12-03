"""Lead status, done log, health reporting, and seat resolution."""

import lead_health
from collect.relays import running_relays
from common.names import _OLD_LEAD_SUFFIX, is_lead_name
from common.timefmt import _parse_ts, _utc_z
from domain.glance import _is_working
from domain.issues import relays_held_after
from domain.screen import quota_label
from domain.relays import (
    CHECKS_FAILED_REASON,
    relay_checks,
    relay_waits,
    relay_wake,
)
from domain.workers import NO_GITHUB, STATUS_LABEL, _waits_on_background

LEAD_LABEL = {"blocked": "等待回复", "done": "已回复，请查看", "working": "工作中", "idle": "空闲", "unknown": "状态不明"}


BRIEF_DONE_SECONDS = 24 * 3600


DONE_LOG_SECONDS = 7 * 86400


def done_log(slug, gh, tracker, since):
    """Every PR merged and every issue closed in a project's repo at or after `since`, newest first (#613).

    Each record carries its own moment, so the page can count what finished since the Owner last looked:
    {"kind": "pr" | "issue", "number", "title", "at" (UTC, ...Z), "url"}; a PR adds "closes" (the issue
    numbers it closes) and an issue adds "reason" (GitHub's stateReason, e.g. NOT_PLANNED). No cap on the count.
    """
    if not slug:
        return []
    github_facts = gh or NO_GITHUB
    found = []
    for number, pr in (github_facts.get("prs") or {}).get(slug, {}).items():
        if not isinstance(pr, dict) or pr.get("state") != "MERGED":
            continue
        merged_at = _parse_ts(pr.get("merged_at"))
        if merged_at is None or merged_at < since:
            continue
        found.append((merged_at, number, {
            "kind": "pr", "number": number, "title": str(pr.get("title") or "").strip(),
            "at": _utc_z(merged_at), "url": pr.get("url"),
            "closes": [n for n in pr.get("closes") or () if isinstance(n, int)],
        }))
    for number, issue in (github_facts.get("issues") or {}).get(slug, {}).items():
        if not isinstance(issue, dict) or issue.get("state") == "OPEN":
            continue
        closed_at = _parse_ts(issue.get("closed_at"))
        if closed_at is None or closed_at < since:
            continue
        found.append((closed_at, number, {
            "kind": "issue", "number": number,
            "title": str(tracker.plain_title(slug, number, issue.get("title") or "")).strip(),
            "at": _utc_z(closed_at), "url": issue.get("url"), "reason": issue.get("state_reason"),
        }))
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [record for _, _, record in found]


def _brief_done(slug, gh, tracker, now):
    """The lead report's three newest completions of the last day, as text (#613 keeps this shape)."""
    return [
        f"#{r['number']} {r['title']}".strip()
        for r in done_log(slug, gh, tracker, now - BRIEF_DONE_SECONDS)[:3]
    ]


def _blank_lead_report(slug, gh, tracker, now):
    """A lead report with no brief behind it: it only carries cards the board knows without a model (#650).
    no_brief tells the page not to present it as a brief (no 「根据…的对话整理」 line)."""
    return {
        "no_brief": True,
        "headline": "",
        "waiting_on_owner": "",
        "waiting_answered": False,
        "asks": [],
        "done": _brief_done(slug, gh, tracker, now),
        "next": [],
        "covered_at": "",
        "made_at": None,
        "stale": False,
        "model": None,
        "fallback": None,
    }


def _lead_mode(rows, lead):
    """One lead per project: only the lead waits on you; the workers' waits become the lead's to handle."""
    for r in rows:
        if r is lead:
            if not r.get("quota") and not r.get("inferred_wait") and not _waits_on_background(r):
                r["label"] = LEAD_LABEL.get(r["status"], r["label"])
            continue
        # The board's guess about a worker (#427) gives way to a finished turn that waits on its own background tasks.
        inferred = r.pop("inferred_wait", None)
        if _waits_on_background(r):
            # It waits on its own subagents or Monitors, not on the lead: nothing for the lead to handle yet.
            continue
        if inferred:
            # The lead answers its workers' waits; a guess the board made about a worker shows no note.
            r["label"] = STATUS_LABEL.get(r["status"], r["label"])
        r["owner"] = "lead"
        if r["needs_you"]:
            r["label"] = "等待领队处理"
        r["needs_you"] = r["decide"] = r["alert"] = False


def _clear_inferred_lead_ask(lead, herdr_status):
    """Undo the board's question upgrade while keeping the status Herdr reported."""
    lead.pop("inferred_wait", None)
    lead.update(
        status=herdr_status,
        label=LEAD_LABEL.get(herdr_status, lead.get("label")),
        needs_you=False,
        decide=False,
        alert=False,
        asked=False,
    )


def _quota_problem(stopped):
    """One line for every agent stopped on the usage limit: all Claude agents of the machine share one login, so it is
    one thing to do, not one per ticket or per agent (#1835). The reset shown is the earliest one any of them reads."""
    if not stopped:
        return None
    resets = [q["reset_at"] for _, q in stopped if isinstance(q.get("reset_at"), (int, float))]
    quota = {"reset_at": min(resets)} if resets else {}
    return f"{len(stopped)} 个工人停在额度提示：{quota_label(quota)}"


def lead_health_view(project, snapshot, facts, gh, slug, now, quota_stopped=None):
    """The health block of a project's lead (#457), from what the board already holds. Nothing is sent or polled.

    A relay counts as stopped when its record is open, its process is gone and its issue is still open on GitHub.
    quota_stopped: [(agent row, its quota)] of the agents other than the lead that are stopped on a usage limit (#1835).
    """
    wid = project["id"]
    lead = project["lead"]
    coord = (facts.get("lead_coord") or {}).get(wid) or {}
    relays = (gh.get("relays") or {}).get(wid) or {}
    alive = running_relays(relays)
    issues = (gh.get("issues") or {}).get(slug, {}) if slug else {}
    gone = [n for n in relays if n not in alive and (issues.get(n) or {}).get("state") == "OPEN"]
    # #626: a stop that is not trouble is held, with why; the others count as stopped, each with its last wake.
    waits = relay_waits(relays)
    # #1592: a relay the lead holds for open issues waits on them; it is not stopped and is not trouble.
    after = relays_held_after(relays, issues)
    working = {w.get("worker_issue") for w in project.get("all_agents") or () if w.get("worker") and _is_working(w)}
    stopped, held, notes = [], [], []
    for n in gone:
        relay = relays.get(n) or {}
        wake = relay_wake(relay)
        if after.get(n):
            held.append({"issue": n, "why": "after", "after": after[n],
                         "text": lead_health.after_text(n, after[n])})
            continue
        reason = (wake or {}).get("reason")
        checks = relay_checks(relay, n, slug, gh) if reason == CHECKS_FAILED_REASON else None
        why = waits.get(n) or ("worker" if n in working else "checks" if checks == "pending" else None)
        if why:
            held.append({"issue": n, "why": why})
            continue
        stopped.append(n)
        notes.append({"issue": n, "reason": reason, "detail": (wake or {}).get("detail"),
                      "woken_at": (wake or {}).get("woken_at"), "checks": checks,
                      # One stop is one wake; a stop with no wake on record is one run of the relay process.
                      "key": (wake or {}).get("woken_at") or f"pid:{relay.get('pid')}"})
    # A relay whose record says woken stopped on purpose, after it woke the lead (#510).
    woken = [n for n in stopped if (relays.get(n) or {}).get("step") == "woken"]
    relay_times = (gh.get("relay_times") or {}).get(wid) or {}
    last_lead = ((facts.get("leads") or {}).get(wid) or {}).get("last_lead") or {}
    has_old_lead = any(
        isinstance(a.get("name"), str) and a["name"].startswith("lead-") and bool(_OLD_LEAD_SUFFIX.search(a["name"]))
        for a in (snapshot or {}).get("agents") or ()
        if a.get("workspace_id") == wid
    )
    return lead_health.health(
        quota_problem=_quota_problem(quota_stopped),
        seat=coord.get("seat"),
        panes=lead_health.panes_of((snapshot or {}).get("agents")),
        handoff=coord.get("handoff"),
        now=now,
        watchdog=project.get("watchdog"),
        relays_stopped=stopped,
        relays_woken=woken,
        relay_notes=notes,
        relays_held=held,
        relay_times=relay_times,
        questions=lead.get("questions_file"),
        requests=project.get("requests"),
        open_asks=lead.get("open_asks") or 0,
        context_used=lead.get("context_used"),
        chat_at=last_lead.get("at"),
        handover=True if has_old_lead else None,
        seat_fallback=bool((lead or {}).get("seat_fallback")),
    )


def resolve_workspace_lead(rows, agents_by_pane, seat):
    """Determine the lead agent row for a workspace (#716).

    1. Any agent with is_lead_name() takes precedence. Multiple leads trigger lead_conflict.
    2. Fallback when no agent has a lead-* name: if seat.json's pane_id and agent_session
       both match one live agent session in the workspace, recognize it as lead.
    Returns (lead_row, lead_conflict_names, seat_fallback_bool).
    """
    leads = [r for r in rows if is_lead_name(r.get("name"))]
    if leads:
        lead = leads[0]
        conflict = [r["name"] for r in leads] if len(leads) > 1 else []
        return lead, conflict, False

    if isinstance(seat, dict) and seat.get("present", True) and not seat.get("error"):
        seat_pane = seat.get("pane")
        seat_session = seat.get("session")
        if seat_pane and seat_session:
            matched = []
            for r in rows:
                p = r.get("pane")
                if p == seat_pane:
                    ag = agents_by_pane.get(p)
                    sess = lead_health.session_of(ag)
                    if sess and sess == seat_session:
                        matched.append(r)
            if matched:
                lead = matched[0]
                conflict = [r["name"] for r in matched] if len(matched) > 1 else []
                return lead, conflict, True

    return None, [], False
