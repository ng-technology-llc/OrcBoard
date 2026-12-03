"""把各块判定拼成整份看板；判定在 domain/，记录在 store/tracker.py。"""

import re
from datetime import datetime, timezone

import infer
from domain import catchup, chat, hook_asks, lead_asks, owner_answers, question_text
from collect.relays import running_relays
from collect.seat import _workspace_seat
from common.log import _log_line
from common.models import model_display_name
from common.names import is_lead_name
from common.timefmt import _age, _parse_ts
from domain.anomalies import stamp_anomaly_since, watchdog_view
from domain.ask_cards import (
    _mark_conversation_cards,
    _shown_file_cards,
    clean_summary,
    file_answer_cards,
    open_file_question_ids,
    operate_steps,
    owner_turn,
    resolve_lead_dialog,
    split_answered_asks,
    track_operate,
)
from domain.asks import (
    OPERATE_PREFIX,
    SHELVE_SECONDS,
    WAIT_ALERT_SECONDS,
    _brief_operate,
    _only_referred_report,
    _waiting_question,
    active_ask_records,
    ask_answered,
    ask_dismissed,
    ask_id,
    card_key,
    clear_conversation_asks,
    enrich_ask,
    fallback_lead_ask,
    fallback_question,
    fallback_waiting_ask,
    lead_referred_only,
    resolve_lead_question,
    sync_ask_records,
    terminal_approval,
)
from domain.glance import (
    _answerable_lead_entry,
    _decide_ask,
    _is_working,
    _issue_progress,
    _lead_asks,
    _lead_waiting,
    _task_stage,
    project_glance,
    questions_file_view,
)
from domain.issues import (
    _annotate,
    _issue_prs,
    _pr_stage,
    _project_last_activity,
    _run_row,
    _sort,
    _task_rows,
    _unanswered,
    quota_stopped,
)
from domain.lead import (
    DONE_LOG_SECONDS,
    _blank_lead_report,
    _brief_done,
    _clear_inferred_lead_ask,
    _lead_mode,
    done_log,
    lead_health_view,
    resolve_workspace_lead,
)
from domain.lead_model import lead_model_prev, record_lead_model
import domain.remote
from domain.relays import (
    RELAY_APPROVAL,
    RELAY_QUEUED,
    _approval_ask,
    relay_line,
    relay_waits,
)
from domain.requests import requests_view
from domain.workers import (
    NO_FACTS,
    NO_GITHUB,
    POLLED,
    STATUS_LABEL,
    _lead_card_title,
    agent_role,
    agent_row,
)

def project_names(workspaces, repos, panes=None, agents=None):
    """The name the board shows for each workspace's project (#657, #745), by workspace id.

    A workspace whose GitHub repository the board knows is named after the repository
    (example-org/flower-shop -> flower-shop); one without a known
    repository keeps its Herdr workspace label. Anyone can rename a workspace, so the label is only
    the fallback. Two workspaces that would share a name add their workspace label, and the
    workspace number when the labels match as well, so no two projects read the same.

    When workspaces without a repository share a label (#745):
    - unique across all projects: keeps the workspace label without parentheses.
    - clash: uses "workspace_label · short_suffix", where suffix is prioritized from the last
      segment of the first window's working directory; falls back to the workspace number when
      still clashing or unavailable. Never writes the same name twice."""
    if isinstance(panes, dict):
        snap = panes
        panes = snap.get("panes")
        agents = snap.get("agents")

    workspaces = [w for w in workspaces or () if isinstance(w, dict) and w.get("workspace_id")]
    repos = repos or {}
    panes_list = [p for p in (panes or ()) if isinstance(p, dict)]
    agents_list = [a for a in (agents or ()) if isinstance(a, dict)]

    def label_of(ws):
        label = ws.get("label")
        return label.strip() if isinstance(label, str) and label.strip() else ws["workspace_id"]

    def has_repo(ws):
        slug = repos.get(ws["workspace_id"])
        return isinstance(slug, str) and bool(slug.strip())

    def base_of(ws):
        if has_repo(ws):
            slug = repos[ws["workspace_id"]]
            name = slug.rstrip("/").split("/")[-1]
            return name or label_of(ws)
        return label_of(ws)

    def first_cwd_tail(ws):
        wid = ws["workspace_id"]
        for p in panes_list:
            if p.get("workspace_id") == wid:
                cwd = p.get("foreground_cwd") or p.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    tail = cwd.rstrip("/").split("/")[-1].strip()
                    if tail:
                        return tail
        for a in agents_list:
            if a.get("workspace_id") == wid:
                cwd = a.get("foreground_cwd") or a.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    tail = cwd.rstrip("/").split("/")[-1].strip()
                    if tail:
                        return tail
        return None

    def shared(current_names):
        counts = {}
        for name in current_names.values():
            counts[name] = counts.get(name, 0) + 1
        return {wid for wid, name in current_names.items() if counts[name] > 1}

    names = {ws["workspace_id"]: base_of(ws) for ws in workspaces}
    clash = shared(names)

    # 1. 有仓库的项目保持原有消歧规则
    for ws in workspaces:
        wid = ws["workspace_id"]
        if has_repo(ws) and wid in clash and label_of(ws) != names[wid]:
            names[wid] = f"{base_of(ws)}（{label_of(ws)}）"
    clash = shared(names)
    for ws in workspaces:
        wid = ws["workspace_id"]
        if has_repo(ws) and wid in clash:
            names[wid] = f"{base_of(ws)}（{label_of(ws)} · {ws.get('number')}）"

    # 2. 没有仓库且重名的项目：用「工作区名 · 能区分的短后缀」（#745）
    clash = shared(names)
    no_repo_clash = [ws for ws in workspaces if not has_repo(ws) and ws["workspace_id"] in clash]
    if no_repo_clash:
        candidates = {}
        fixed_names = {names[ws["workspace_id"]] for ws in workspaces if ws not in no_repo_clash}
        for ws in no_repo_clash:
            wid = ws["workspace_id"]
            lbl = label_of(ws)
            tail = first_cwd_tail(ws)
            if tail and tail != lbl:
                candidates[wid] = f"{lbl} · {tail}"
            else:
                candidates[wid] = None

        cand_counts = {}
        for c in candidates.values():
            if c:
                cand_counts[c] = cand_counts.get(c, 0) + 1

        for ws in no_repo_clash:
            wid = ws["workspace_id"]
            lbl = label_of(ws)
            cand = candidates.get(wid)
            if cand and cand_counts.get(cand, 0) == 1 and cand not in fixed_names:
                names[wid] = cand
            else:
                num = ws.get("number")
                suffix = num if num is not None else wid
                names[wid] = f"{lbl} · {suffix}"

    return names


def build_board(snapshot, tracker, now, facts=None, running_brief=None, available_models=None, machines=None):
    facts = facts or NO_FACTS
    gh = facts.get("github") or NO_GITHUB
    tab_labels = {}
    for tab in snapshot.get("tabs") or []:
        if not isinstance(tab, dict) or not tab.get("tab_id"):
            continue
        label = tab.get("label")
        tab_labels[tab["tab_id"]] = label.strip() if isinstance(label, str) and label.strip() else None
    by_ws = {}
    agents_by_pane = {a["pane_id"]: a for a in snapshot.get("agents") or [] if a.get("pane_id")}
    for a in snapshot.get("agents", []):
        slug = gh["repos"].get(a["workspace_id"])
        by_ws.setdefault(a["workspace_id"], []).append(
            agent_row(a, tracker, now, slug, gh, tracker, tab_labels.get(a.get("tab_id")),
                      windows=facts.get("windows"),
                      background=(facts.get("background") or {}).get(a["pane_id"]),
                      activity=(facts.get("activity") or {}).get(a["pane_id"]))
        )

    ws_leads = {}
    ws_conflicts = {}
    lead_panes = {}
    for ws in snapshot.get("workspaces") or []:
        wid = ws["workspace_id"]
        rows = by_ws.get(wid, [])
        seat = _workspace_seat(facts, wid)
        lead_cand, conflict, fallback = resolve_workspace_lead(rows, agents_by_pane, seat)
        if lead_cand:
            if fallback:
                lead_cand["seat_fallback"] = True
            ws_leads[wid] = lead_cand
            lead_panes[wid] = lead_cand["pane"]
        if conflict:
            ws_conflicts[wid] = conflict

    # #2615: the remote agents, after the leads are settled (a remote agent never becomes a lead) and before the
    # projects are built, so the ones a project's prefix takes go through the same steps as its local agents.
    remote_loose, remote_pointers = _add_remote_rows(by_ws, snapshot, machines, tracker, now, gh, facts)

    claimed_questions = open_file_question_ids(facts, lead_panes)

    names = project_names(snapshot.get("workspaces"), gh.get("repos"),
                          panes=snapshot.get("panes"), agents=snapshot.get("agents"))
    projects, idle = [], []
    stopped_on_quota = {}  # project id: [(agent row, its quota)] of the agents other than the lead (#1835)
    for ws in sorted(snapshot.get("workspaces", []), key=lambda w: w["number"]):
        wid = ws["workspace_id"]
        rows = by_ws.get(wid, [])
        if not rows:
            idle.append(names.get(wid) or ws["label"])
            continue
        panes = [r["pane"] for r in rows if r.get("pane")]
        last_activity_at = _project_last_activity(wid, panes, tracker, now, facts, gh)
        state = tracker.projects.get(wid) or {}
        herdr_status = {r["pane"]: r["status"] for r in rows}
        _unanswered(rows, facts.get("replies") or {})
        _annotate(rows, facts, state.get("children") or {})
        lead = ws_leads.get(wid)
        lead_conflict = ws_conflicts.get(wid, [])
        if lead:
            _lead_mode(rows, lead)
        # A limit is one entry in the lead's health, not one anomaly per agent (#1835): the page counts every agent
        # of all_agents that carries a quota, so the stopped ones carry none here. Tickets keep theirs (_item_row).
        # Without a lead there is no lead health to hold the entry, so those agents keep theirs.
        stopped = [(r, q) for r, q in quota_stopped(rows, facts) if r is not lead] if lead else []
        stopped_on_quota[wid] = stopped
        all_agents = _sort([dict(r, type="agent") for r in rows])
        stopped_panes = {r["pane"] for r, _ in stopped}
        for a in all_agents:
            if a["pane"] in stopped_panes:
                a.pop("quota", None)
                a.update(anomaly=None, level=None, detail="", anomaly_kind=None)
        agent_count = len(rows)
        working = sum(r["status"] == "working" for r in rows)
        done_count = total = None
        batch = {}
        if state.get("items"):
            rows, done_count, total, batch = _task_rows(state["items"], rows, now, facts["github"], wid,
                                                        facts["runs"].get(wid, ()), lead, tracker)
            for r in rows:
                if r.get("type") == "item":
                    for a in r.get("agents", []):
                        a["role"] = agent_role(a.get("name"), named=True, inferred_role=a.get("role"))
        else:
            extra = [r for r in (_run_row(x, now) for x in facts["runs"].get(wid, ())) if r]
            rows = _sort([dict(r, type="agent") for r in rows if r is not lead] + extra)
        # Count what the page shows: one task waiting on you is one, however many agents worked on it.
        need = sum(r["group"] == "decide" for r in rows)
        askers = {(r.get("waiting_on") or {}).get("pane") or r.get("pane") for r in rows if r.get("needs_you")} - {None}
        glance_count = sum(r["group"] == "glance" for r in rows)
        lead_row = None
        lead_report = None
        if lead:
            lead["terminal_title"] = lead.get("title")
            lead["model_since"] = record_lead_model(tracker, wid, lead.get("model"), now)
            prev_model = lead_model_prev(tracker, wid)
            if prev_model:
                lead["model_prev"] = prev_model  # 只在换过模型后出现（#1179）
            lead_facts = (facts.get("leads") or {}).get(wid) or {} if facts else {}
            current_fp = lead_facts.get("fp")
            last_you_at = lead_facts.get("last_you_at")
            last_lead = lead_facts.get("last_lead") or {}
            recent_leads = lead_facts.get("messages") or []
            lead_turns = (facts.get("lead_turns") or {}).get(wid) or {} if facts else {}
            last_reply = lead_turns.get("last_reply")
            pending_tool = lead_turns.get("pending_tool")
            screen_dialogs = facts.get("screen_dialogs") or {}
            # A question the hook registered is the card, ahead of the screen and the transcript (#1380).
            hook_entry = (facts.get("hook_asks") or {}).get(lead.get("pane"))
            if hook_entry:
                dialog = hook_asks.dialog_from_entry(hook_entry)
            else:
                dialog = resolve_lead_dialog(
                    lead.get("status"), pending_tool, screen_dialogs.get(wid),
                )
                if dialog:
                    dialog = {**dialog, "source": "screen" if dialog["tool_id"].startswith("screen:") else "transcript"}
            latest_asks = lead_asks.lead_ask_state(
                last_lead.get("text"),
                last_lead.get("at"),
            )
            parsed_asks = [
                {**ask, "ask_id": ask_id(ask)}
                for ask in latest_asks["asks"]
            ]
            latest_asks["asks"] = parsed_asks
            referred_only = lead_referred_only(last_lead.get("text"), last_lead.get("at"))
            no_real_ask = _only_referred_report(last_lead.get("text"))
            if no_real_ask:
                _clear_inferred_lead_ask(lead, herdr_status[lead["pane"]])
            # #546/#681: a usable questions.json of this lead is the only source of its questions. Every card guessed
            # from its words is cleared (once, logged) and none is written while the file is in use.
            takeover = file_answer_cards(
                (facts.get("lead_questions") or {}).get(wid), lead.get("pane"),
            )
            file_in_use = takeover is not None
            if file_in_use:
                gone = clear_conversation_asks(tracker, wid, now)
                if gone:
                    _log_line(f"#681 {wid}: questions.json in use, cleared {len(gone)} guessed question(s): "
                              + " | ".join(gone))
            entry = tracker.lead_reports.get(wid)
            lead_report = None
            from_brief = False
            operate = ""
            if referred_only:
                rep = {
                    "headline": "",
                    "asks": [],
                    "done": [],
                    "next": "",
                    "covered_at": last_lead.get("at") or "",
                }
                entry = {}
            elif entry and entry.get("pane") == lead["pane"] and entry.get("report"):
                rep = dict(entry["report"])
                from_brief = True
            elif parsed_asks or (lead.get("status") == "blocked" and not dialog):
                entry = {}
                rep = {
                    "headline": "",
                    "asks": [],
                    "done": [],
                    "next": "",
                    "covered_at": last_lead.get("at") or "",
                }
            else:
                rep = None
            waits_for_reply = lead_asks.lead_waits_for_owner(last_lead.get("text"))
            if rep is None and waits_for_reply:
                entry = {}
                rep = {
                    "headline": "",
                    "asks": [],
                    "done": [],
                    "next": "",
                    "covered_at": last_lead.get("at") or "",
                }
            if rep is not None:
                covered_at = rep.get("covered_at") or ""
                stale = not chat.fingerprints_match(entry.get("fp"), current_fp)
                answers = tracker.lead_answers.get(wid) or {}
                answer_times = [
                    answer_ts
                    for record in answers.values()
                    if isinstance(record, dict)
                    and (answer_ts := _parse_ts(record.get("at"))) is not None
                ]
                last_you_ts = _parse_ts(last_you_at)
                if answer_times:
                    last_you_ts = max(
                        [ts for ts in (last_you_ts, *answer_times) if ts is not None],
                        default=None,
                    )
                covered_ts = _parse_ts(covered_at)
                clicked_after_covered = any(
                    isinstance(record, dict)
                    and (answer_ts := _parse_ts(record.get("at"))) is not None
                    and covered_ts is not None
                    and answer_ts > covered_ts
                    for record in answers.values()
                )
                # The Owner's newest message, a click included, that the brief has not covered yet.
                owner_replied = (
                    covered_ts is not None
                    and last_you_ts is not None
                    and last_you_ts > covered_ts
                )
                answered_by_message = owner_replied and not clicked_after_covered
                if not latest_asks["fixed"] and not owner_replied:
                    operate = _brief_operate(rep, last_lead.get("at"), covered_ts, now)
                if not file_in_use:
                    sync_ask_records(
                        tracker,
                        wid,
                        [dict(ask) for ask in parsed_asks] if latest_asks["fixed"]
                        else [
                            dict(ask) for ask in rep.get("asks", [])
                            if isinstance(ask, dict) and not infer.asks_owner_to_operate(ask)
                        ],
                        None if latest_asks["fixed"] else rep.get("cleared"),
                        latest_asks["fixed"],
                        now,
                        brief=from_brief and not latest_asks["fixed"],
                    )
                merged_asks = (
                    [dict(ask) for ask in parsed_asks]
                    if latest_asks["fixed"]
                    else active_ask_records(tracker, wid)
                )
                if latest_asks["fixed"]:
                    merged_asks = [
                        ask for ask in merged_asks
                        if last_you_ts is None
                        or (
                            ask.get("q")
                            and str(ask.get("from_at") or "") == str(last_lead.get("at") or "")
                        )
                        or (
                            ask.get("q")
                            and ask_id(ask) in answers
                        )
                        or _parse_ts(ask.get("from_at")) is None
                        or _parse_ts(ask.get("from_at")) > last_you_ts
                    ]
                elif owner_replied:
                    # A free-form lead message keeps its brief cards until the brief has
                    # read the Owner's newer message; they come back unless it resolved them.
                    merged_asks = []
                dismissed = tracker.lead_dismissed.get(wid) or {}
                merged_asks = [
                    ask for ask in merged_asks
                    if not ask_dismissed(ask, dismissed)
                ]
                ask_again = lead_asks.asks_again(last_lead.get("text"))
                merged_asks, answered_notes = split_answered_asks(
                    merged_asks,
                    tracker.lead_answered.get(wid),
                    now,
                    ask_again=ask_again,
                )
                merged_asks = [
                    enrich_ask(
                        {**ask, "ask_id": ask_id(ask)},
                        recent_leads,
                        now,
                        relisted=(
                            bool(ask.get("relisted"))
                            or any(
                                question_text.same_question(ask, prior)
                                for prior in parsed_asks
                            )
                        ),
                    )
                    for ask in merged_asks
                ]
                asks = [
                    {
                        **ask,
                        "ask_id": ask_id(ask),
                        "card_key": card_key(ask),
                        "answered": False,
                    }
                    for ask in merged_asks
                ]
                if waits_for_reply and not asks and not lead.get("dialog") and not answered_notes and not operate:
                    question = _waiting_question(last_lead.get("text"), names.get(wid) or wid)
                    fallback = fallback_waiting_ask(last_lead.get("text"), question, last_lead.get("at"))
                    dismissed = tracker.lead_dismissed.get(wid) or {}
                    if (
                        not ask_answered(fallback, tracker.lead_answers.get(wid), last_lead.get("at"))
                        and not ask_dismissed(fallback, dismissed)
                        and not lead.get("answered_notes")
                    ):
                        asks = [{
                            **fallback,
                            "ask_id": ask_id(fallback),
                            "card_key": card_key(fallback),
                            "answered": False,
                        }]
                # #2310: a lead using questions.json asks only through that file, never through waiting_on_owner.
                waiting_on_owner = (
                    "" if latest_asks["fixed"] or file_in_use
                    else str(rep.get("waiting_on_owner") or "").strip()
                )
                waiting_answered = bool(waiting_on_owner and answered_by_message)
                if waiting_on_owner and not waiting_answered and not owner_replied and not asks and not operate:
                    # The lead waits on something no card lists: one card answers it.
                    fallback = fallback_lead_ask(waiting_on_owner, last_lead.get("at"), last_lead.get("text"))
                    dismissed = tracker.lead_dismissed.get(wid) or {}
                    if (
                        fallback
                        and not ask_answered(fallback, tracker.lead_answers.get(wid), last_lead.get("at"))
                        and not ask_dismissed(fallback, dismissed)
                    ):
                        asks = [{
                            **fallback,
                            "ask_id": ask_id(fallback),
                            "card_key": card_key(fallback),
                            "answered": False,
                        }]
                if not asks:
                    # 需要你回 is only written beside a card the Owner can answer.
                    waiting_on_owner = ""
                rep_model = rep.get("model")
                if rep_model:
                    rep_model = model_display_name(rep_model, available=available_models)
                elif rep.get("fallback"):
                    fallback_to = (rep.get("fallback") or {}).get("to")
                    fallback_to = fallback_to or (tracker.model_choice or {}).get("fallback", "claude:haiku")
                    rep_model = model_display_name(fallback_to, available=available_models)
                lead_report = {
                    "headline": rep.get("headline", ""),
                    "waiting_on_owner": waiting_on_owner,
                    "waiting_answered": waiting_answered,
                    "asks": asks,
                    "done": _brief_done(
                        (gh.get("repos") or {}).get(wid), gh, tracker, now
                    ),
                    "next": [],
                    "covered_at": covered_at,
                    "made_at": entry.get("made_at"),
                    "stale": stale,
                    "model": rep_model,
                    "fallback": rep.get("fallback"),
                }
                lead["answered_notes"] = answered_notes
                if isinstance(rep.get("meta"), dict):
                    lead_report["meta"] = dict(rep["meta"])
            lead["report"] = lead_report
            lead["recently_cleared"] = list(reversed((tracker.lead_ask_cleared.get(wid) or [])[-10:]))
            lead["last_exchange"] = lead_facts.get("last_exchange")
            # A wait only the transcript's words suggest (#425) names no question and gets no card.
            guessed = (
                bool(lead.get("inferred_wait")) and not dialog and not waits_for_reply
                and not (lead_report or {}).get("asks")
            )
            lead["question"] = "" if guessed else resolve_lead_question(
                lead_report,
                last_reply,
                pending_tool,
                lead.get("status")
            )
            lead["dialog"] = dialog
            lead["terminal_approval"] = (
                terminal_approval(pending_tool) if lead.get("status") == "blocked" else None
            )
            question_decides = str(lead.get("question") or "").startswith("lead 请你决定：")
            if question_decides and lead_report is None and not lead.get("dialog"):
                lead_report = _blank_lead_report((gh.get("repos") or {}).get(wid), gh, tracker, now)
            if referred_only or no_real_ask:
                _clear_inferred_lead_ask(lead, herdr_status[lead["pane"]])
            if lead_report is not None:
                report_asks = lead_report.get("asks") or []
                if lead.get("answered_notes") and not report_asks and not lead.get("dialog"):
                    lead["decide"] = False
                    lead["needs_you"] = False
                    lead["alert"] = False
                    lead["question"] = ""
                waits_on_you = (
                    lead["decide"]
                    or waits_for_reply
                    or str(lead.get("question") or "").startswith("lead 请你决定：")
                )
                if (
                    waits_on_you
                    and not report_asks
                    and not lead.get("dialog")
                    and not lead.get("terminal_approval")
                    and not referred_only
                    and not no_real_ask
                    and not operate
                ):
                    question = fallback_question(lead, last_reply, last_lead)
                    fallback = fallback_lead_ask(
                        question, last_lead.get("at"), last_lead.get("text"),
                    )
                    dismissed = tracker.lead_dismissed.get(wid) or {}
                    if (
                        fallback
                        and not ask_answered(fallback, tracker.lead_answers.get(wid), last_lead.get("at"))
                        and not ask_dismissed(fallback, dismissed)
                        and not lead.get("answered_notes")
                    ):
                        lead_report["asks"] = [{
                            **fallback,
                            "ask_id": ask_id(fallback),
                            "card_key": card_key(fallback),
                            "answered": False,
                        }]
                        lead["report"] = lead_report
            # #546: a usable questions.json replaces conversation cards, including the fallbacks above.
            if takeover and lead_report is None:
                # #650: the file's open questions are cards whether or not a brief was made: a successor lead with no
                # brief yet used to show none of them, while its questions were open on file.
                lead_report = _blank_lead_report((gh.get("repos") or {}).get(wid), gh, tracker, now)
            if lead_report is not None and takeover is not None:
                lead_report["asks"] = _shown_file_cards(takeover, tracker, wid, last_lead.get("at"))
                lead["report"] = lead_report
            elif lead_report is not None:
                lead_report["asks"] = _mark_conversation_cards(
                    lead_report.get("asks") or [], claimed_questions,
                )
                lead["report"] = lead_report
            report_asks = (lead_report or {}).get("asks") or []
            # #692: a card the Owner already answered (已回答待确认) waits on the lead, not on the Owner. It stays in
            # the report for its gray line, but it is neither counted nor the lead's question.
            open_report_asks = [ask for ask in report_asks if owner_turn(ask)]
            if file_in_use:
                # #681: the question line names a file question or a sure wait (a dialog, a terminal approval,
                # Herdr's blocked), never a question guessed from the lead's words.
                file_view = {"asks": open_report_asks}
                lead["question"] = "" if guessed and not report_asks else resolve_lead_question(
                    file_view, None, pending_tool, lead.get("status"),
                )
            lead["open_asks"] = len(open_report_asks) + (1 if lead.get("dialog") else 0)
            lead["title"] = _lead_card_title(
                lead.get("terminal_title"),
                lead.get("dialog"),
                open_report_asks,
            )
            for row in rows:
                if row.get("type") == "item" and row.get("waits_for_owner"):
                    has_entry = _answerable_lead_entry(
                        row, open_report_asks, bool(lead.get("dialog")),
                    )
                    if has_entry and row.get("for_seconds", 0) >= SHELVE_SECONDS:
                        row.update(shelved=True, stage="搁置")
            lead["report_error"] = entry.get("error") if entry else None
            lead["questions_file"] = questions_file_view(
                (facts.get("lead_questions") or {}).get(wid), lead.get("pane"),
            )
            lead["waiting_owner"] = owner_answers.parse_lead_waiting(last_lead.get("text"))
            chosen_brief = (tracker.model_choice or {}).get("brief", "claude:haiku")
            saved_model = (entry.get("model_id") or "claude:haiku") if entry else "claude:haiku"
            rb = (running_brief or {}).get(wid) if running_brief else ((facts.get("running_brief") or {}).get(wid) if facts else None)
            if entry and entry.get("retry_at"):
                lead["report_status"] = {
                    "state": "queued",
                    "since": entry["retry_at"],
                    "model": model_display_name(chosen_brief, available=available_models),
                    "reason": "retry",
                }
            elif rb:
                lead["report_status"] = {
                    "state": "running",
                    "since": rb.get("since") or datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
                    "model": model_display_name(rb.get("model") or chosen_brief, available=available_models),
                }
            elif chosen_brief != saved_model:
                since = getattr(tracker, "model_choice_at", {}).get("brief")
                if not since:
                    since = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                lead["report_status"] = {
                    "state": "queued",
                    "since": since,
                    "model": model_display_name(chosen_brief, available=available_models),
                    "reason": "model_changed",
                }
            elif (
                not chat.fingerprints_match((entry or {}).get("fp"), current_fp)
                and chat.fingerprint_at(current_fp) is not None
            ):
                since = (entry or {}).get("queued_at")
                if not since:
                    since = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                lead["report_status"] = {
                    "state": "queued",
                    "since": since,
                    "model": model_display_name(chosen_brief, available=available_models),
                    "reason": "new_messages",
                }
            else:
                lead["report_status"] = None
            if (
                operate and not lead["open_asks"] and not lead.get("terminal_approval")
                and not referred_only and not no_real_ask
            ):
                # #681: the lead asked the Owner to act (run a command): 待你操作, no card, not in 待你回答.
                lead.pop("inferred_wait", None)
                lead.update(needs_you=True, decide=True, question=f"{OPERATE_PREFIX}{operate}")
                # #692: the 待你操作 card: what to do as its title, and the lead's own words with the command under it.
                lead["operate"] = {
                    "text": operate,
                    "said": operate_steps(last_lead.get("text")),
                    "at": last_lead.get("at") or "",
                }
            if track_operate(tracker, wid, lead.get("operate"), now):
                lead["recently_cleared"] = list(reversed((tracker.lead_ask_cleared.get(wid) or [])[-10:]))
            if (
                lead.get("status") == "blocked"
                and not lead.get("dialog")
                and not lead["open_asks"]
                and not lead.get("operate")
            ):
                # #2239: blocked lead with no dialog/card/operate still waits on the Owner in its terminal;
                # placed after track_operate so routine terminal approvals do not clutter recently_cleared.
                approval = lead.get("terminal_approval")
                name = approval.get("name") if isinstance(approval, dict) else None
                lead["operate"] = {
                    "text": f"在终端批准「{name}」" if name else "在终端回应领队",
                    "said": operate_steps(last_lead.get("text")),
                    "at": last_lead.get("at") or "",
                }
            if lead["open_asks"] and not referred_only:
                if lead.pop("inferred_wait", None):
                    # A sure card answers the wait the words only hinted at: shown as the card always was (asked keeps
                    # the prompt box live, alert after the usual half hour).
                    lead.update(
                        status="blocked",
                        asked=True,
                        alert=lead["for_seconds"] >= WAIT_ALERT_SECONDS,
                    )
                lead.update(
                    needs_you=True,
                    decide=True,
                    label=STATUS_LABEL["blocked"],
                )
            lead_row = _sort([dict(lead, type="agent")])[0]
            need += lead_row["group"] == "decide"
            if lead_row["needs_you"]:
                askers.add(lead_row["pane"])
            glance_count += lead_row["group"] == "glance"
        bad = sum(r.get("level") == "bad" for r in rows)
        warn = sum(r.get("level") == "warn" for r in rows)
        if lead_row and lead_row.get("level") == "bad":
            bad += 1
        elif lead_row and lead_row.get("level") == "warn":
            warn += 1
        last_seen = tracker.workspace_seen.get(wid)
        inferred = state.get("inferred_at")
        slug = (gh.get("repos") or {}).get(wid)
        lead_watchdog = {}
        if lead:
            # Only a project with a lead has a watchdog (#395). Live work: a running relay or a working worker.
            live_workers = any(_is_working(r) and not is_lead_name(r.get("name") or "") and r.get("pane") != (lead or {}).get("pane") for r in all_agents)
            # facts without "watchdog" are from before the first collection (#524): read as unknown, never as stopped.
            watch_all = facts.get("watchdog")
            found = {"running": None, "unknown": True} if watch_all is None else watch_all.get(wid)
            lead_watchdog = {"watchdog": watchdog_view(
                found, now,
                has_live_work=bool(running_relays((gh.get("relays") or {}).get(wid))) or live_workers,
            )}
        projects.append({
            "id": wid,
            "label": ws["label"],
            "name": names.get(wid) or ws["label"],
            "number": ws["number"],
            "focused": ws.get("focused", False),
            "rows": rows,
            "need": need,
            "glance": None,
            "glance_count": glance_count,
            "asking": len(askers),
            "working": working,
            "alerts": bad,
            "warnings": warn,
            "agents": agent_count,
            "all_agents": all_agents,
            "lead": lead_row,
            **lead_watchdog,
            "lead_conflict": lead_conflict,
            "repo": slug,
            "done_log": done_log(slug, gh, tracker, now - DONE_LOG_SECONDS),
            "done": done_count,
            "total": total,
            "batch": batch,
            "summary": (lead_report.get("headline")
                        if lead and lead_report and lead_report.get("headline")
                        else clean_summary(state.get("summary") or "")),
            "inferred_seconds": None if inferred is None else now - inferred,
            "seen_seconds": None if last_seen is None else now - last_seen,
            "quiet": need == 0 and glance_count == 0 and working == 0 and bad == 0 and warn == 0 and not lead_conflict,
            "last_activity_at": last_activity_at,
        })

    all_rows = [row for project in projects for row in project["rows"]]
    relay_steps = {}
    for project in projects:
        slug = (gh.get("repos") or {}).get(project["id"])
        stages = {}
        project["glance"] = project_glance(
            slug, gh, all_rows, tracker, now, project["rows"],
            _lead_asks(project["lead"]), _lead_waiting(project["lead"]),
            bool((project.get("lead") or {}).get("dialog")), workers=project["all_agents"],
            relays=running_relays((gh.get("relays") or {}).get(project["id"])), index=stages,
            relay_records=(gh.get("relays") or {}).get(project["id"]),
        )
        proj_relays = {
            str(num): st["relay_step"]
            for num, st in stages.items()
            if isinstance(st, dict) and st.get("relay_step")
        }
        if proj_relays:
            relay_steps[project["id"]] = proj_relays
        if project["lead"] is None:
            project["requests"] = None
        else:
            project["requests"] = requests_view(
                (facts.get("lead_requests") or {}).get(project["id"]),
                project["lead"].get("pane"),
                (gh.get("issues") or {}).get(slug, {}) if slug else {},
                stages,
                (facts.get("lead_questions") or {}).get(project["id"]),
            )
            project["lead"]["health"] = lead_health_view(project, snapshot, facts, gh, slug, now,
                                                     quota_stopped=stopped_on_quota.get(project["id"]))
    # #1449: a question the terminal answered first keeps its card for a while, saying so. Put on last, so the counts,
    # titles and glance above never see it: it carries no options, so nothing is waiting on the Owner for it.
    terminal_closed = (facts or {}).get("hook_asks_terminal") or {}
    for project in projects:
        lead = project.get("lead")  # copy-ok: 接口字段
        if isinstance(lead, dict) and not lead.get("dialog"):
            linger = terminal_linger_dialog(terminal_closed.get(lead.get("pane")), now)
            if linger is not None:
                lead["dialog"] = linger
    # A missing anomaly is gone only once both halves of the facts are in: "watchdog", from a finished watcher round
    # (#524), and POLLED, from a poll round's own reads of the lead's files. After a restart the watcher can finish
    # first, and its board must not forget the lead's problems the state file brought back (#619).
    stamp_anomaly_since(projects, tracker, now, settled="watchdog" in facts and bool(facts.get(POLLED)))
    tracker.catchup_relay_steps = relay_steps
    if bool((facts or {}).get(POLLED)) and hasattr(tracker, "owner_seen") and hasattr(tracker, "owner_seen_projects"):
        _seed_owner_seen(projects, relay_steps, tracker, now)

    return {
        "summary": {
            "need": sum(p["need"] for p in projects),
            "asking": sum(p["asking"] for p in projects),
            "glance": sum(p["glance_count"] for p in projects),
            "alerts": sum(p["alerts"] for p in projects),
            "working": sum(p["working"] for p in projects),
            "agents": sum(p["agents"] for p in projects),
            "llm_calls": tracker.llm.get("calls", 0),
        },
        "projects": projects,
        "idle": idle,
        "workspace_labels": {w["workspace_id"]: w["label"] for w in snapshot.get("workspaces", [])},
        "workspace_names": names,
        # #1503: the leads the Owner pinned to the top of the 左栏, in pin order (ws ids; a project id is its ws id)
        "rail_pins": tracker.rail_pin_order(),
        # #2612: the remote Herdr machines, from jobs.machines (Machines.snapshot()); [] when none is passed
        "machines": domain.remote.machines_view(machines, now, unassigned=remote_loose, assigned=remote_pointers),
    }


def _add_remote_rows(by_ws, snapshot, machines, tracker, now, gh, facts):
    """Append to by_ws the remote agents a local project takes by their worker prefix (#2615), and return
    ({machine label: rows of the agents no project takes}, {machine label: [{"pane", "project"}] of those taken}).
    The prefix table comes with the machines (Machines.snapshot()), so nothing is read from disk here."""
    if not machines:
        return {}, {}
    local = {ws["workspace_id"] for ws in snapshot.get("workspaces") or [] if ws.get("workspace_id")}
    prefixes = {p: wid for p, wid in domain.remote.prefixes_of(machines).items() if wid in local}
    taken, loose = domain.remote.remote_rows(machines, prefixes, now, tracker, gh)
    pointers = {}
    for wid, rows in taken.items():
        # Ahead of the local rows: the steps after this look agents up by name, the later row winning, so a local
        # worker keeps its ticket, its loose row and its anomaly when a remote agent has the same name.
        by_ws[wid] = rows + by_ws.get(wid, [])
        for r in rows:
            pointers.setdefault(r["machine"], []).append({"pane": r["pane"], "project": wid})
    shown = {}
    for label, rows in loose.items():
        _annotate(rows, facts, {})
        shown[label] = _sort([dict(r, type="agent") for r in rows])
    return shown, pointers


def _seed_owner_seen(projects, relay_steps, tracker, now):
    """Set launch baseline and seed non-wait items once per project when polled lead files arrive (#2199)."""
    now_dt = datetime.fromtimestamp(now, tz=timezone.utc)
    now_iso = now_dt.isoformat()
    if getattr(tracker, "owner_seen_since", None) is None:
        tracker.owner_seen_since = now_iso
    to_seed = [
        p for p in projects
        if isinstance(p.get("requests"), dict)
        and p["requests"].get("present")
        and p["id"] not in tracker.owner_seen_projects
    ]
    if not to_seed:
        return
    # Only the projects being seeded go into items(), so a project sharing another's name is not seeded through it.
    # The keys must also show on the whole board: a handoff another project already took is not an item there.
    shown = {item["key"] for item in catchup.items(projects, relay_steps, tracker.owner_seen, now_dt)}
    keys = [
        item["key"]
        for item in catchup.items(to_seed, relay_steps, tracker.owner_seen, now_dt)
        if item.get("section") != "wait" and item["key"] in shown
    ]
    tracker.record_owner_seen(keys, now_iso, "seed")
    for p in to_seed:
        tracker.owner_seen_projects[p["id"]] = now_iso


def terminal_linger_dialog(entry, now):
    """The lead.dialog of a question the terminal answered first, while its card lingers (#1449); None once it is over."""
    if not entry or now - float(entry.get("closed_at") or 0) > hook_asks.TERMINAL_LINGER_SECONDS:
        return None
    return {**hook_asks.dialog_from_entry(entry), "options": [], "abandon_reason": entry["abandon_reason"]}


_CHROME_LINE = re.compile(r"^[\s─━│┃▄▀█░▔▁•·…⠀-⣿]*$")
_RULE_LINE = re.compile(r"^\s*─{3,}\s*$")
_PROMPT_LINE = re.compile(r"^\s*❯")


def _cut_input_box(lines):
    """Drop Claude Code's input box and everything under it (#1424).

    The box sits at the foot of the screen: a ─ rule, the ❯ input line, another rule, then the status bar
    (ctx, 5h, 7d, permissions). Keep only the lines above the rule that opens the box; with no rule above
    the prompt, cut at the prompt. A screen with no ❯ prompt is returned whole.
    """
    prompts = [i for i, l in enumerate(lines) if _PROMPT_LINE.match(l)]
    if not prompts:
        return lines
    last = prompts[-1]
    rules = [i for i, l in enumerate(lines[:last]) if _RULE_LINE.match(l)]
    return lines[:rules[-1] if rules else last]


def tail_text(screen, limit=30):
    """Last meaningful lines of a pane, without blank, box-drawing, or input-box lines."""
    lines = _cut_input_box([l.rstrip() for l in screen.splitlines()])
    kept = [l for l in lines if not _CHROME_LINE.match(l)]
    return "\n".join(kept[-limit:])


PROGRESS_RANK = {"decide": 0, "working": 1, "pr": 2, "nobody": 3, "closed": 4}


def issues_view(result, gh, tracker, now):
    """Every open issue (and those closed within 7 days) of the projects' repos, with how far each has got.

    Progress comes from the board's own rows when a task covers the issue, else from GitHub:
    decide (on you) · working (an agent is on it) · pr (an open PR, no agent) · nobody · closed."""
    ws_of = {}
    for ws, slug in gh.get("repos", {}).items():
        ws_of.setdefault(slug, ws)
    labels_of = {p["id"]: p.get("name") or p["label"] for p in result.get("projects", [])}
    labels_of.update(result.get("workspace_names") or result.get("workspace_labels") or {})
    rows_by_issue = {}
    for p in result.get("projects", []):
        for r in p["rows"]:
            if r.get("type") == "item" and r.get("number") and r.get("repo"):
                rows_by_issue.setdefault((r["repo"], r["number"]), (p["id"], r))
    asks_of = {p["id"]: _lead_asks(p.get("lead")) for p in result.get("projects", [])}
    # The issues a local worker window is on, by (repository, number): only these are 进行中.
    windows_of = {}
    for p in result.get("projects", []):
        slug = (gh.get("repos") or {}).get(p["id"])
        for w in p.get("all_agents") or []:
            if slug and w.get("worker") and w.get("worker_issue") is not None:
                windows_of.setdefault((slug, w["worker_issue"]), []).append(w)
    # The issues a running relay (接力) is on, by (repository, number): these are 进行中 too (#393).
    relays_of = {}
    waits_of = {}  # (repository, number) -> (queued | approval, relay record) (#626)
    for ws, found in (gh.get("relays") or {}).items():
        slug = (gh.get("repos") or {}).get(ws)
        if not slug:
            continue
        waits = relay_waits(found)
        for n, wait in waits.items():
            waits_of[(slug, n)] = (wait, found.get(n))
        for n, step in running_relays(found).items():
            if waits.get(n) != "queued":
                relays_of[(slug, n)] = step
    out = []
    for slug, issues in gh.get("issues", {}).items():
        for n, i in issues.items():
            hit = rows_by_issue.get((slug, n))
            prs = _issue_prs(slug, n, gh)
            open_prs = [x for x in prs if x["state"] == "OPEN"]
            row = hit[1] if hit else None
            project_asks = asks_of.get(hit[0]) if hit else ()
            project = next(
                (p for p in result.get("projects", []) if p.get("id") == hit[0]),
                None,
            ) if hit else None
            dialog = bool(((project or {}).get("lead") or {}).get("dialog"))
            windows = windows_of.get((slug, n)) if i.get("state") == "OPEN" else None
            relay = relays_of.get((slug, n)) if i.get("state") == "OPEN" else None
            progress, _ = _issue_progress(
                i, row, open_prs, now, asks=project_asks, dialog=dialog,
            )
            if progress is None:
                continue
            wait, record = waits_of.get((slug, n), (None, None)) if i.get("state") == "OPEN" else (None, None)
            approval = False
            if progress in ("working", "pr", "nobody"):
                progress = "working" if relay is not None or any(_is_working(w) for w in windows or ()) \
                    else "pr" if open_prs else "nobody"
                approval = progress != "working" and wait == "approval"
                progress = "decide" if approval else progress
            if progress == "working":
                stage = None
            elif approval:
                stage = RELAY_APPROVAL
            elif wait == "queued" and progress in ("pr", "nobody"):
                stage = RELAY_QUEUED
            elif progress == "pr":
                stage = _pr_stage(open_prs)
            elif progress == "nobody":
                stage = "未开始"
            else:
                stage = _task_stage(progress, row, open_prs)
            # An issue belongs to its repository's project; its task may live in another project (a lead there tracks it).
            ws = ws_of.get(slug) or (hit[0] if hit else None)
            ask = None
            if progress == "decide":
                ask = _approval_ask(record) if approval else _decide_ask(n, row, project_asks)
            out.append({
                "key": f"{slug}#{n}", "repo": slug, "number": n, "ws": ws, "project": labels_of.get(ws, slug.split("/")[-1]),
                "title": tracker.short_title(slug, n, i["title"]), "title_src": i["title"], "url": i["url"],
                "state": i["state"], "labels": i.get("labels") or [], "updated_ago": _age(i.get("updated_at"), now),
                "progress": progress, "task": f"item:{row['id']}" if row else None, "task_ws": hit[0] if hit else None,
                "chain": row["chain"] if row else [], "harness": row["harness"] if row else None,
                "model": row["model"] if row else None, "cross": row["cross"] if row else False,
                "stage": stage, "ask": ask,
                "relay": relay_line(relay) if relay is not None and progress == "working" else None,
                "prs": [{"number": x["number"], "state": x["state"], "ci": x.get("ci"), "url": x["url"]} for x in (open_prs or prs)[:2]],
            })
    out.sort(key=lambda x: x["updated_ago"] if x["updated_ago"] is not None else 1e12)
    return out
