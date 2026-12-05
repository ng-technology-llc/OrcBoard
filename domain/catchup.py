"""Pure-function catch-up brief algorithm: sections, step/blocker facts, why, one-screen chat render, and plain-talk check.

This module is strictly pure: no clock access, no external process execution, no file I/O, and no global state.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import common.timefmt

DONE_WINDOW_HOURS = 72
DEFAULT_TZ = "America/Los_Angeles"
SECTION_LABELS = {"wait": "待你决定", "doing": "进行中", "done": "已完成"}
STEP_NAMES = {1: "定方案", 2: "写代码", 3: "审查合入", 4: "装上去核对"}

# Module-owned blocker table (copy-words.json and INTERNAL_WORDS clean).
BLOCKER_WORDS: dict[str, tuple[int, str]] = {
    "waiting_test_writer": (2, "等人写测试"),
    "waiting_implementer": (2, "等人写代码"),
    "waiting_fixer": (2, "等人按审查意见改"),
    "implementer_done": (3, "等审查"),
    "waiting_review": (3, "等审查"),
    "reviewed": (3, "审查完，等合入"),
    "merging": (3, "审查完，等合入"),
    "waiting_main_red": (3, "主干检查未通过，等修好再合入"),
    "waiting_fix": (3, "等修复合入"),
    "waiting_merge_main": (3, "等把主干的新改动合进来"),
    "merged": (4, "已合入，等装上去核对"),
    "post_merge_check": (4, "已合入，等装上去核对"),
}

# Tie-break order when a request names multiple open issues (smaller = slower/higher priority).
_RELAY_SUB_RANK: dict[str, int] = {
    "woken": 0,
    "waiting_test_writer": 1,
    "waiting_implementer": 2,
    "waiting_fixer": 3,
    "waiting_main_red": 0,
    "waiting_merge_main": 1,
    "waiting_fix": 2,
    "implementer_done": 3,
    "waiting_review": 4,
    "reviewed": 5,
    "merging": 6,
    "merged": 1,
    "post_merge_check": 2,
}

_PROBLEM_RELAY_STEPS = frozenset({"woken", "waiting_main_red"})
_PROBLEM_BLOCKERS = frozenset({"卡住了，等领队处理", "主干检查未通过，等修好再合入"})

# Same 3 regexes as skills/lead/scripts/requests.py text_problem (copied here to avoid cross-boundary import).
_ISSUE_REF = re.compile(r"#\d")
_PANE_REF = re.compile(r"(?<![0-9A-Za-z])(?:w[0-9A-Za-z]+:p[0-9A-Za-z]+|t[a-z]*[0-9][0-9a-z]*)(?![0-9A-Za-z])")
_PATH_REF = re.compile(r"[\w.~-]*/[\w.~-]+|\.md(?![0-9A-Za-z])")
_STEP_FRAC_RE = re.compile(r"(?<!\S)[0-4]/4(?=\s|$)")
_HELD_ANSWER_TITLE_RE = re.compile(r"^回答\s+\S+「([^」]+)」")

INTERNAL_WORDS: tuple[str, ...] = (
    "接力",
    "工人",
    "单号",
    "派工",
    "RESUME",
    "implement",
    "review",
    "relay",
    "worker",
    "ticket",
    "dispatch",
    "rebase",
    "drain",
    "canary",
    "slot",
    "bake",
    "垫片",
    "转接",
)

# A4: 内部词 → 白话替换表（单子正文的箭头）。
_PLAIN_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("工人", "干活的会话"),
    ("派工", "派人去办"),
)


def _owner_quote_end(text: str, start: int) -> int:
    """Given `text.startswith('说：「', start)`, return the index just past the matching `」`."""
    i = start + 3
    depth = 1
    n = len(text)
    while i < n and depth > 0:
        if text[i] == "「":
            depth += 1
        elif text[i] == "」":
            depth -= 1
        i += 1
    return i


def _map_outside_owner_quotes(text: str, transform, quote_replacement: str | None = None) -> str:
    """Apply `transform` to non-quote segments, optionally replacing `说：「…」` spans."""
    if not text:
        return text
    out: list[str] = []
    plain_start = 0
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("说：「", i):
            out.append(transform(text[plain_start:i]))
            end = _owner_quote_end(text, i)
            out.append(quote_replacement if quote_replacement is not None else text[i:end])
            plain_start = i = end
        else:
            i += 1
    out.append(transform(text[plain_start:]))
    return "".join(out)


def _replace_plain(text: str) -> str:
    """Replace internal words with plain words outside Owner verbatim quotes (`说：「…」`)."""
    def _sub(seg: str) -> str:
        for old, new in _PLAIN_REPLACEMENTS:
            seg = seg.replace(old, new)
        return seg

    return _map_outside_owner_quotes(text, _sub)


def _tz(tz_name: str = DEFAULT_TZ):
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=-8))


def _parse_dt(val) -> datetime | None:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _fmt_pt(dt: datetime, now_dt: datetime, tz_obj) -> str:
    return common.timefmt.clock_text(dt.timestamp(), now_dt.timestamp(), tz_obj)


def _one_line(text) -> str:
    return re.sub(r"[\r\n]+", " ", str(text or "")).strip()


def _sentence(text: str) -> str:
    """Ensure `text` ends with Chinese sentence punctuation without doubling `。`."""
    s = str(text or "").strip()
    if not s:
        return ""
    return s if s.endswith(("。", "？", "！")) else f"{s}。"


def _clip_ellipsis(text: str, limit: int = 30) -> str:
    if len(text) > limit:
        return f"{text[:limit]}…"
    return text


def _field(item, name: str, default=None):
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _version_hash(section: str, state: str, step: int, blocker: str, eta: str | None, ended_at: str | None) -> str:
    payload = f"{section}|{state}|{step}|{blocker}|{eta or ''}|{ended_at or ''}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]


def _make_item(
    *,
    project: str,
    key_prefix: str,
    ident: str,
    section: str,
    state: str,
    title: str,
    step: int,
    blocker: str,
    eta: str | None,
    why: str,
    seen: dict,
    ended_at: str | None,
    all_only: bool,
    waiting_since: str | None = None,
    problem: bool = False,
    plain_title: bool = True,
    advice: str | None = None,
    hash_blocker: str | None = None,
) -> dict:
    # A4: version hash uses original eta/blocker before plain-word replacement.
    ver = _version_hash(
        section,
        state,
        step,
        hash_blocker if hash_blocker is not None else blocker,
        eta,
        ended_at,
    )
    key = f"{key_prefix}:{ident}:{ver}"
    seen_entry = seen.get(key) if isinstance(seen, dict) else None
    if isinstance(seen_entry, dict):
        changed = False
        seen_at = seen_entry.get("shown_at")
    elif seen_entry:
        changed = False
        seen_at = str(seen_entry)
    else:
        changed = True
        seen_at = None
    return {
        "project": project,
        "key": key,
        "section": section,
        "title": _replace_plain(title) if (plain_title and title) else title,
        "step": step,
        "blocker": blocker,
        "eta": _replace_plain(eta) if eta else eta,
        "why": _replace_plain(why) if why else why,
        "changed": changed,
        "seen_at": seen_at,
        "ended_at": ended_at,
        "all": all_only,
        "waiting_since": waiting_since,
        "problem": problem,
        "advice": advice,
    }


def _request_title_info(row: dict) -> tuple[str, bool]:
    """Return `(title, is_owner_fallback_quote)` for a request row."""
    shown = _one_line(row.get("shown_title") or row.get("title"))
    if shown:
        return shown, False
    said = _one_line(row.get("said"))
    return (f"「{said[:24]}…」" if len(said) > 24 else f"「{said}」"), True


def _request_title(row: dict) -> str:
    return _request_title_info(row)[0]


def _why_for_request(row: dict, now_dt: datetime, tz_obj) -> str:
    origin = str(row.get("origin") or "owner").strip()
    said = _one_line(row.get("said"))
    if origin == "lead":
        text = said or _request_title(row)
        return f"领队发现：{_clip_ellipsis(text, 30)}"
    said_dt = _parse_dt(row.get("said_at"))
    quoted = _clip_ellipsis(said, 30)
    if said_dt is not None:
        return f"你 {_fmt_pt(said_dt, now_dt, tz_obj)} 说：「{quoted}」"
    return f"你说：「{quoted}」"


def _issue_fact_step_and_blocker(fact: dict, proj_relays: dict) -> tuple[int, int, str, bool]:
    """Return (step, sub_rank, blocker, is_problem) for one open issue fact."""
    num = fact.get("number")
    relay_step = None
    if num is not None:
        relay_step = proj_relays.get(str(num))
        if not relay_step:
            relay_step = proj_relays.get(num)
    if isinstance(relay_step, str):
        relay_step = relay_step.strip() or None
    else:
        relay_step = None

    workers = [w for w in (fact.get("workers") or []) if w]
    is_problem = relay_step in _PROBLEM_RELAY_STEPS

    if relay_step in BLOCKER_WORDS:
        step, blocker = BLOCKER_WORDS[relay_step]
        return step, _RELAY_SUB_RANK.get(relay_step, 5), blocker, is_problem
    if relay_step == "woken":
        step = 2 if workers else 1
        return step, 0, "卡住了，等领队处理", True
    if relay_step is not None:
        step = 2 if workers else 1
        return step, 9, "领队处理中", False
    if workers:
        return 2, 4, "写代码中", False
    return 1, 5, "未开始", False


def _steps_for_request(row: dict, proj_relays: dict) -> tuple[int, str, bool]:
    """Compute (step, blocker, has_problem_relay) purely from issue/relay facts."""
    issue_facts = row.get("issue_facts") or []
    if not issue_facts:
        return 1, "未开始", False

    all_closed = all(isinstance(f, dict) and f.get("state") == "closed" for f in issue_facts)
    if all_closed:
        return 4, "改动都已合入，等领队确认", False

    open_facts = [f for f in issue_facts if isinstance(f, dict) and f.get("state") != "closed"]
    candidates = [_issue_fact_step_and_blocker(f, proj_relays) for f in open_facts]
    has_problem = any(c[3] for c in candidates)
    step, _, blocker, _ = min(candidates, key=lambda c: (c[0], c[1]))
    if has_problem:
        _, _, blocker, _ = min((c for c in candidates if c[3]), key=lambda c: (c[0], c[1]))
    return step, blocker, has_problem


def _valid_dialog(lead: dict) -> dict | None:
    dialog = lead.get("dialog")
    if not isinstance(dialog, dict):
        return None
    question = dialog.get("question")
    tool_id = dialog.get("tool_id")
    options = dialog.get("options")
    if (
        isinstance(question, str)
        and question.strip()
        and isinstance(tool_id, str)
        and tool_id.strip()
        and isinstance(options, list)
        and len(options) > 0
    ):
        return dialog
    return None


def _ask_question_id(ask: dict) -> str:
    for key in ("ask_id", "card_key", "question"):
        val = ask.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _open_report_asks(lead: dict) -> list[dict]:
    report = lead.get("report")
    asks = report.get("asks") if isinstance(report, dict) else None
    if not isinstance(asks, list):
        return []
    out = []
    for ask in asks:
        if not isinstance(ask, dict):
            continue
        question = ask.get("question")
        if not isinstance(question, str) or not question.strip():
            continue
        if bool(ask.get("answered")) or ask.get("awaiting_confirm") is True or ask.get("dismissed") is True:
            continue
        out.append(ask)
    return out


def _linked_waiting_row(ask: dict, rows: list[dict]) -> dict | None:
    candidates = set()
    for field in ("q", "ask_id", "card_key"):
        val = ask.get(field)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            candidates.add(s)
            if s.startswith("file:"):
                candidates.add(s[len("file:"):])
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("state") != "waiting_owner" and row.get("group") != "waiting_owner":
            continue
        wq = row.get("waiting_question")
        if isinstance(wq, str) and wq.strip() in candidates:
            return row
    return None


def _ask_title(ask: dict) -> str:
    title = _one_line(ask.get("title"))
    if title:
        return title
    question = str(ask.get("question") or "").strip()
    first_line = next((line.strip() for line in question.splitlines() if line.strip()), "")
    return first_line


def _ask_advice(ask: dict) -> str:
    """Format recommendation text and first reason clause for a report ask."""
    options = ask.get("options")
    recommended = ask.get("recommended")
    if (
        not isinstance(options, list)
        or isinstance(recommended, bool)
        or not isinstance(recommended, int)
        or not 0 <= recommended < len(options)
        or not isinstance(options[recommended], dict)
    ):
        return "还没有建议。"
    opt = options[recommended]
    opt_text = _one_line(opt.get("name") or opt.get("label"))
    if not opt_text:
        return "还没有建议。"
    recommend = _one_line(ask.get("recommend"))
    clause = ""
    if "理由：" in recommend:
        reason = recommend.split("理由：", 1)[1].strip()
        clause = re.split(r"[，；]", reason, maxsplit=1)[0].strip().rstrip("。")
        if len(clause) > 25:
            clause = f"{clause[:24].rstrip()}…"
    if clause:
        return f"建议：{opt_text}（{clause}）。"
    return f"建议：{opt_text}。"


def _claimed_handoffs(projects: list[dict]) -> set[tuple[str, str]]:
    claimed: set[tuple[str, str]] = set()
    for project in projects or ():
        if not isinstance(project, dict):
            continue
        req = project.get("requests")
        rows = req.get("rows") if isinstance(req, dict) else None
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            tf = row.get("taken_from")
            if isinstance(tf, dict):
                proj = str(tf.get("project") or "").strip()
                rid = str(tf.get("id") or "").strip()
                if proj and rid:
                    claimed.add((proj, rid))
    return claimed


def items(projects, relay_steps, seen, now, tz: str = DEFAULT_TZ) -> list[dict]:
    """Compute catch-up items from board project views, relay steps, seen map, and now."""
    tz_obj = _tz(tz)
    now_dt = _parse_dt(now)
    if now_dt is None:
        raise ValueError("now must be a datetime or ISO timestamp")
    relay_map = relay_steps if isinstance(relay_steps, dict) else {}
    seen_map = seen if isinstance(seen, dict) else {}
    claimed = _claimed_handoffs(projects or [])
    out: list[dict] = []

    for project in projects or ():
        if not isinstance(project, dict):
            continue
        proj_id = str(project.get("id") or "").strip()
        proj_name = str(project.get("name") or project.get("label") or proj_id).strip()
        proj_relays = relay_map.get(proj_id) or {}
        if not isinstance(proj_relays, dict):
            proj_relays = {}

        req = project.get("requests")
        rows = req.get("rows") if isinstance(req, dict) and isinstance(req.get("rows"), list) else []
        lead = project.get("lead") if isinstance(project.get("lead"), dict) else {}

        # Track open ask IDs (same rule as ui/src/model/counts.ts openAskCountOf & asks.ts extractProjectAsks).
        open_ask_ids: set[str] = set()
        open_ask_count = 0

        # 1. Dialog ask
        dialog = _valid_dialog(lead)
        if dialog is not None:
            open_ask_count += 1
            tool_id = dialog["tool_id"].strip()
            open_ask_ids.add(tool_id)
            title = _one_line(dialog["question"].splitlines()[0] if dialog["question"].splitlines() else dialog["question"])
            since = dialog.get("from_at") or dialog.get("asked_at")
            out.append(_make_item(
                project=proj_name,
                key_prefix=proj_name,
                ident=f"dialog:{tool_id}",
                section="wait",
                state="dialog",
                title=title,
                step=0,
                blocker=f"卡在「{title}」",
                eta=None,
                why=f"领队问：{_clip_ellipsis(title, 30)}",
                seen=seen_map,
                ended_at=None,
                all_only=False,
                waiting_since=since if isinstance(since, str) else None,
            ))

        # 2. Report asks (file or conversation asks)
        report_asks = _open_report_asks(lead)
        for ask in report_asks:
            open_ask_count += 1
            ask_id = _ask_question_id(ask)
            if ask_id:
                open_ask_ids.add(ask_id)
            title = _ask_title(ask)
            linked = _linked_waiting_row(ask, rows)
            if linked is not None:
                why = _why_for_request(linked, now_dt, tz_obj)
            else:
                why = f"领队问：{_clip_ellipsis(title, 30)}"
            q_num = str(ask.get("q") or "").strip()
            ident = q_num or ask_id or hashlib.sha1(title.encode("utf-8")).hexdigest()[:8]
            from_at = ask.get("from_at")
            out.append(_make_item(
                project=proj_name,
                key_prefix=proj_name,
                ident=ident,
                section="wait",
                state="ask",
                title=title,
                step=0,
                blocker=f"卡在「{title}」",
                eta=None,
                why=why,
                seen=seen_map,
                ended_at=None,
                all_only=False,
                waiting_since=from_at if isinstance(from_at, str) else None,
                advice=_ask_advice(ask),
            ))

        # 3. Lead operate (only when project has 0 open asks, matching counts.ts projectActionEntries)
        operate = lead.get("operate") if isinstance(lead.get("operate"), dict) else None
        if operate is not None and open_ask_count == 0:
            op_text = _one_line(operate.get("text"))
            if op_text:
                op_said = _one_line(operate.get("said"))
                op_at = operate.get("at")
                why_text = op_said or op_text
                out.append(_make_item(
                    project=proj_name,
                    key_prefix=proj_name,
                    ident="operate",
                    section="wait",
                    state="operate",
                    title=op_text,
                    step=0,
                    blocker=f"待你操作：{op_text}",
                    eta=None,
                    why=f"领队发现：{_clip_ellipsis(why_text, 30)}",
                    seen=seen_map,
                    ended_at=None,
                    all_only=False,
                    waiting_since=op_at if isinstance(op_at, str) and op_at else None,
                ))

        # 4. Outbox held items (uncertain or undelivered chat -> action; undelivered answer -> asking)
        held = lead.get("held") if isinstance(lead.get("held"), dict) else None
        held_items = held.get("items") if isinstance(held, dict) and isinstance(held.get("items"), list) else []
        undelivered_answer_qids: set[str] = set()
        for h in held_items:
            if not isinstance(h, dict):
                continue
            status = h.get("status")
            kind = h.get("kind")
            raw_text = _one_line(h.get("text"))
            ts = h.get("created_at") or h.get("status_at")
            ts_dt = _parse_dt(ts)
            if raw_text and ts_dt is not None:
                why = f"你 {_fmt_pt(ts_dt, now_dt, tz_obj)} 说：「{_clip_ellipsis(raw_text, 30)}」"
            elif raw_text:
                why = f"你说：「{_clip_ellipsis(raw_text, 30)}」"
            else:
                why = "领队发现：发出的消息未确认送达"

            if status == "uncertain" or (status == "undelivered" and kind == "chat"):
                held_id = str(h.get("id") or "").strip() or hashlib.sha1(raw_text.encode("utf-8")).hexdigest()[:8]
                title = _clip_ellipsis(raw_text, 24) if raw_text else "发出的消息"
                out.append(_make_item(
                    project=proj_name,
                    key_prefix=proj_name,
                    ident=f"held:{held_id}",
                    section="wait",
                    state=f"held:{status}",
                    title=title,
                    step=0,
                    blocker="发出的话未确认送达",
                    eta=None,
                    why=why,
                    seen=seen_map,
                    ended_at=None,
                    all_only=False,
                    waiting_since=ts if isinstance(ts, str) else None,
                ))
            elif kind == "answer" and status == "undelivered":
                qid = h.get("question_id")
                if not isinstance(qid, str) or not qid.strip():
                    continue
                qid = qid.strip()
                if qid in open_ask_ids or qid in undelivered_answer_qids:
                    continue
                undelivered_answer_qids.add(qid)
                m = _HELD_ANSWER_TITLE_RE.match(raw_text)
                title = m.group(1) if m else (_clip_ellipsis(raw_text, 24) if raw_text else "待重答的问题")
                out.append(_make_item(
                    project=proj_name,
                    key_prefix=proj_name,
                    ident=f"held-ans:{qid}",
                    section="wait",
                    state="held:undelivered-answer",
                    title=title,
                    step=0,
                    blocker="答案未送达，要重答",
                    eta=None,
                    why=why,
                    seen=seen_map,
                    ended_at=None,
                    all_only=False,
                    waiting_since=ts if isinstance(ts, str) else None,
                ))

        # 5. Request rows
        for row in rows:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("id") or "").strip()
            if not rid:
                continue
            state = str(row.get("state") or "").strip()
            group = str(row.get("group") or "").strip()
            title, title_is_quote = _request_title_info(row)
            plain_title = not title_is_quote
            why = _why_for_request(row, now_dt, tz_obj)
            eta = _one_line(row.get("next")) or None

            # Handoff: skip if claimed by any project; otherwise attribute to handed_to project.
            if state == "handed_off" or group == "handed_off":
                if (proj_name, rid) in claimed or (proj_id, rid) in claimed:
                    continue
                target = str(row.get("handed_to") or "").strip() or proj_name
                out.append(_make_item(
                    project=target,
                    key_prefix=proj_name,
                    ident=rid,
                    section="doing",
                    state="handed_off",
                    title=title,
                    step=0,
                    blocker=f"已转给 {target} 领队，未接手",
                    eta=eta,
                    why=why,
                    seen=seen_map,
                    ended_at=None,
                    all_only=False,
                    plain_title=plain_title,
                ))
                continue

            if state == "declined" or group == "declined":
                continue

            # Wait branch first (matches counts.ts: isActionWaitingRow, excluding question_open and question_answered)
            if (group == "waiting_owner" or state in ("waiting_owner", "pending")) and row.get("question_answered") is not True:
                if row.get("question_open") is True:
                    # Already represented by its open question item.
                    continue
                now_text = _one_line(row.get("now") or row.get("shown_now")) or "待你回复"
                since = row.get("updated_at") or row.get("said_at")
                step = 0
                if row.get("issue_facts"):
                    step, _, _ = _steps_for_request(row, proj_relays)
                out.append(_make_item(
                    project=proj_name,
                    key_prefix=proj_name,
                    ident=rid,
                    section="wait",
                    state=state,
                    title=title,
                    step=step,
                    blocker=f"卡在「{now_text}」",
                    eta=eta,
                    why=why,
                    seen=seen_map,
                    ended_at=None,
                    all_only=False,
                    waiting_since=since if isinstance(since, str) else None,
                    plain_title=plain_title,
                ))
                continue

            if state == "done" or group == "done":
                ended_at = row.get("updated_at") if isinstance(row.get("updated_at"), str) else None
                ended_dt = _parse_dt(ended_at)
                if ended_dt is not None:
                    blocker = f"已完成（{_fmt_pt(ended_dt, now_dt, tz_obj)}）"
                    age = now_dt - ended_dt
                    in_window = timedelta(0) <= age <= timedelta(hours=DONE_WINDOW_HOURS)
                else:
                    blocker = "已完成"
                    in_window = False
                item = _make_item(
                    project=proj_name,
                    key_prefix=proj_name,
                    ident=rid,
                    section="done",
                    state="done",
                    title=title,
                    step=4,
                    blocker=blocker,
                    eta=eta,
                    why=why,
                    seen=seen_map,
                    ended_at=ended_at,
                    all_only=False,
                    plain_title=plain_title,
                    hash_blocker="已完成",
                )
                item["all"] = (not item["changed"]) or (not in_window)
                out.append(item)
                continue

            if state == "unplanned" or group == "unplanned":
                out.append(_make_item(
                    project=proj_name,
                    key_prefix=proj_name,
                    ident=rid,
                    section="doing",
                    state="unplanned",
                    title=title,
                    step=0,
                    blocker="未安排",
                    eta=eta,
                    why=why,
                    seen=seen_map,
                    ended_at=None,
                    all_only=False,
                    plain_title=plain_title,
                ))
                continue

            if state in ("doing", "queued") or group in ("doing", "queued", "awaiting_lead") or row.get("question_answered") is True:
                step, blocker, has_problem = _steps_for_request(row, proj_relays)
                item_state = "doing" if row.get("question_answered") is True and group in ("", "waiting_owner") else (group or state)
                out.append(_make_item(
                    project=proj_name,
                    key_prefix=proj_name,
                    ident=rid,
                    section="doing",
                    state=item_state,
                    title=title,
                    step=step,
                    blocker=blocker,
                    eta=eta,
                    why=why,
                    seen=seen_map,
                    ended_at=None,
                    all_only=False,
                    problem=has_problem,
                    plain_title=plain_title,
                ))

    return out


def _is_seen_unplanned(item) -> bool:
    return (
        _field(item, "section") == "doing"
        and _field(item, "step") == 0
        and _field(item, "blocker") == "未安排"
        and not _field(item, "changed")
    )


def _wait_seconds(item, now_dt: datetime) -> float:
    since_dt = _parse_dt(_field(item, "waiting_since"))
    if since_dt is None:
        return -1.0
    return max(0.0, (now_dt - since_dt).total_seconds())


def _wait_hours(item, now_dt: datetime) -> int:
    secs = _wait_seconds(item, now_dt)
    if secs < 0:
        return 0
    return int(secs // 3600)


def _is_problem(item) -> bool:
    return bool(_field(item, "problem")) or _field(item, "blocker") in _PROBLEM_BLOCKERS


def _wait_newest_key(item) -> tuple:
    chg = 0 if _field(item, "changed") else 1
    since_dt = _parse_dt(_field(item, "waiting_since"))
    if since_dt is None:
        return (chg, 1, 0.0, _field(item, "key"))
    return (chg, 0, -since_dt.timestamp(), _field(item, "key"))


def _group_projects(selected: list, now_dt: datetime, last_dt: datetime | None = None) -> list[tuple[str, list]]:
    by_proj: dict[str, list] = {}
    for item in selected:
        by_proj.setdefault(_field(item, "project"), []).append(item)

    section_rank = {"wait": 0, "doing": 1, "done": 2}

    def item_sort_key(item):
        sec = _field(item, "section")
        if sec == "wait":
            return (0, *_wait_newest_key(item))
        if sec == "doing":
            prob = 0 if _is_problem(item) else 1
            chg = 0 if _field(item, "changed") else 1
            return (1, prob, chg, _field(item, "step"), _field(item, "key"))
        ended_dt = _parse_dt(_field(item, "ended_at"))
        ended_ts = -ended_dt.timestamp() if ended_dt is not None else 0.0
        return (2, ended_ts, _field(item, "key"))

    def proj_sort_key(pair: tuple[str, list]):
        name, plist = pair
        if any(_is_problem(i) for i in plist):
            return (0, 0, 0.0, name)
        waits = [i for i in plist if _field(i, "section") == "wait"]
        changed_waits = [i for i in waits if _field(i, "changed")]
        if changed_waits:
            if last_dt is not None:
                fresh_ts = [
                    dt.timestamp()
                    for i in changed_waits
                    if (dt := _parse_dt(_field(i, "waiting_since"))) is not None and dt > last_dt
                ]
                if fresh_ts:
                    return (1, 0, -max(fresh_ts), name)
            oldest = max(_wait_seconds(i, now_dt) for i in changed_waits)
            return (1, 1, -oldest, name)
        changed_doing = any(_field(i, "section") == "doing" and _field(i, "changed") for i in plist)
        if changed_doing:
            return (2, 0, 0.0, name)
        if waits:
            oldest = max(_wait_seconds(i, now_dt) for i in waits)
            return (3, 0, -oldest, name)
        has_done = any(_field(i, "section") == "done" for i in plist)
        if has_done:
            return (4, 0, 0.0, name)
        return (5, 0, 0.0, name)

    grouped = []
    for name, plist in by_proj.items():
        sorted_items = sorted(plist, key=item_sort_key)
        # Ensure section order wait -> doing -> done strictly.
        sorted_items.sort(key=lambda i: section_rank.get(_field(i, "section"), 9))
        grouped.append((name, sorted_items))
    grouped.sort(key=proj_sort_key)
    return grouped


_DONE_STAMP_RE = re.compile(r"已完成（((?:\d\d-\d\d |(?:\d{4}年)?\d{1,2}月\d{1,2}日 )?\d\d:\d\d)）")


def _first_lines(
    all_items: list,
    visible: list,
    last_dt: datetime | None,
    unseen: int,
    now_dt: datetime,
    tz_obj,
) -> list[str]:
    has_problem = any(_is_problem(i) for i in all_items)
    wait_count = sum(1 for i in visible if _field(i, "section") == "wait")
    doing_count = sum(1 for i in visible if _field(i, "section") == "doing")
    done_count = sum(1 for i in visible if _field(i, "section") == "done")

    if has_problem:
        tier = "出问题"
    elif wait_count > 0:
        tier = "需要关注"
    else:
        tier = "正常"

    stamp = _fmt_pt(last_dt, now_dt, tz_obj) if last_dt is not None else None
    since_line = f"自你 {stamp} 上次查看以来" if stamp is not None else None

    if since_line is not None and unseen == 0:
        rest = []
        if wait_count:
            rest.append(f"{wait_count} 件事等你决定")
        if doing_count:
            rest.append(f"{doing_count} 件事在进行")
        body = f"{'，'.join(rest)}，没有新进展。" if rest else "没有新进展。"
        return [f"**{tier}**：{body}", since_line]

    halves = []
    if wait_count:
        halves.append(f"{wait_count} 件事等你决定")
    elif doing_count:
        halves.append(f"{doing_count} 件事在进行")
    if done_count:
        halves.append(f"{done_count} 件已完成")

    if since_line is not None:
        body = f"{'，'.join(halves)}。" if halves else "没有新进展。"
        return [f"**{tier}**：{body}", since_line]

    if halves:
        return [f"**{tier}**：{'，'.join(halves)}。"]
    return [f"**{tier}**：现在没有要处理的事。"]


def _wait_detail(item) -> str:
    advice = _field(item, "advice")
    if advice:
        return advice
    key = str(_field(item, "key") or "")
    blocker = str(_field(item, "blocker") or "")
    if ":dialog:" in key:
        return "终端等待你选择。"
    if ":operate:" in key or blocker.startswith("待你操作："):
        return "需要你操作。"
    if ":held:" in key or ":held-ans:" in key:
        return _sentence(blocker)
    if blocker.startswith("卡在「") and blocker.endswith("」"):
        now_text = blocker[3:-1]
        return _sentence(f"现状：{now_text}")
    return _sentence(blocker)


def _doing_detail(item) -> str:
    step = int(_field(item, "step") or 0)
    blocker = str(_field(item, "blocker") or "")
    eta = _field(item, "eta")
    if step >= 1:
        step_name = STEP_NAMES.get(step, "")
        progress = f"进度：第 {step}/4 步，{step_name}。"
    elif blocker == "未安排":
        progress = "进度：还没开始。"
    elif blocker.startswith("已转给 ") and blocker.endswith("，未接手"):
        target_prefix = blocker[:-len("，未接手")]
        progress = f"进度：{target_prefix}，对方还没接手。"
    else:
        progress = f"进度：{_sentence(blocker)}" if blocker else "进度：还没开始。"

    if _is_problem(item):
        stuck = f"{blocker}；{eta}" if eta else blocker
        return f"{progress}{_sentence(stuck)}" if stuck else progress
    if step >= 1:
        nxt = eta or blocker
        return f"{progress}下一步：{_sentence(nxt)}" if nxt else progress
    return f"{progress}下一步：{_sentence(eta)}" if eta else progress


def _done_stamp(item, now_dt: datetime, tz_obj) -> str:
    ended_dt = _parse_dt(_field(item, "ended_at"))
    if ended_dt is not None:
        return _fmt_pt(ended_dt, now_dt, tz_obj)
    blocker = str(_field(item, "blocker") or "")
    match = _DONE_STAMP_RE.search(blocker)
    return match.group(1) if match else ""


def _markdown_item_lines(item, now_dt: datetime, tz_obj) -> list[str]:
    sec = _field(item, "section")
    title = str(_field(item, "title") or "").strip()
    if sec == "wait":
        hours = _wait_hours(item, now_dt)
        tail = f"已等 {hours} 小时" if hours >= 1 else "刚提出"
        lines = [f"- **{SECTION_LABELS['wait']}** {title}　{tail}"]
        detail = _wait_detail(item)
        if detail:
            lines.append(f"  {detail}")
        return lines
    if sec == "done":
        stamp = _done_stamp(item, now_dt, tz_obj)
        suffix = f"　完成于 {stamp}" if stamp else ""
        return [f"- **{SECTION_LABELS['done']}** {title}{suffix}"]
    label = SECTION_LABELS.get(sec, sec)
    lines = [f"- **{label}** {title}"]
    detail = _doing_detail(item)
    if detail:
        lines.append(f"  {detail}")
    return lines


def _show_project_headers(proj_count: int, more: int, multi_source: bool = False) -> bool:
    if proj_count <= 0:
        return False
    return multi_source or proj_count > 1 or more > 0


def _format_markdown_groups(
    groups: list[tuple[str, list]],
    first_lines: list[str],
    total_visible: int,
    *,
    now_dt: datetime,
    tz_obj,
    multi_source: bool = False,
) -> tuple[list[str], list[str], int]:
    lines = list(first_lines)
    keys: list[str] = []
    shown_count = sum(len(plist) for _, plist in groups)
    more = total_visible - shown_count
    show_headers = _show_project_headers(len(groups), more, multi_source=multi_source)
    if groups:
        lines.append("")
    for idx, (proj_name, plist) in enumerate(groups):
        if idx > 0:
            lines.append("")
        if show_headers:
            lines.append(f"**{proj_name}**")
        for item in plist:
            keys.append(_field(item, "key"))
            lines.extend(_markdown_item_lines(item, now_dt, tz_obj))
    if more > 0:
        lines.append("")
        lines.append(f"另有 {more} 件，在看板首页。")
    return lines, keys, more


def _two_line_virtual_rows(groups: list[tuple[str, list]], total_visible: int, *, multi_source: bool = False) -> int:
    shown_count = sum(len(plist) for _, plist in groups)
    more = total_visible - shown_count
    headers = len(groups) if _show_project_headers(len(groups), more, multi_source=multi_source) else 0
    more_line = 1 if more > 0 else 0
    return 1 + headers + 2 * shown_count + more_line


def _count_one_line_rows(selected: list, total_visible: int, *, multi_source: bool = False) -> int:
    if not selected:
        return 2 + (1 if total_visible > 0 else 0)
    proj_count = len({_field(i, "project") for i in selected})
    more = total_visible - len(selected)
    headers = proj_count if _show_project_headers(proj_count, more, multi_source=multi_source) else 0
    more_line = 1 if more > 0 else 0
    return 1 + headers + len(selected) + more_line + 1


def _select_one_line(
    writable: list,
    total_visible: int,
    limit: int,
    *,
    multi_source: bool = False,
) -> list:
    waits = sorted(
        [i for i in writable if _field(i, "section") == "wait"],
        key=_wait_newest_key,
    )
    doings = sorted(
        [i for i in writable if _field(i, "section") == "doing"],
        key=lambda i: (
            0 if _is_problem(i) else 1,
            0 if _field(i, "changed") else 1,
            0 if int(_field(i, "step") or 0) >= 1 else 1,
            0 if _field(i, "blocker") != "未安排" else 1,
            _field(i, "step"),
            _field(i, "key"),
        ),
    )
    dones = sorted(
        [i for i in writable if _field(i, "section") == "done"],
        key=lambda i: (
            -(_parse_dt(_field(i, "ended_at")).timestamp() if _parse_dt(_field(i, "ended_at")) else 0.0),
            _field(i, "key"),
        ),
    )

    t1_stuck = [i for i in doings if _is_problem(i)]
    t2_new_wait = [i for i in waits if _field(i, "changed")][:3]
    t3_doing = [
        i for i in doings
        if not _is_problem(i) and _field(i, "changed") and int(_field(i, "step") or 0) >= 1
    ]
    t4_old_wait = [] if t2_new_wait else [i for i in waits if not _field(i, "changed")][:1]
    t5_done = list(dones)
    t3_keys = {_field(i, "key") for i in t3_doing}
    t6_rest = [i for i in doings if not _is_problem(i) and _field(i, "key") not in t3_keys]

    def current():
        return t1_stuck + t2_new_wait + t3_doing + t4_old_wait + t5_done + t6_rest

    def over():
        return _count_one_line_rows(current(), total_visible, multi_source=multi_source) > limit

    # Cut from the last tier up so stuck items, new questions, and active doing stay.
    while over() and t6_rest:
        t6_rest.pop()
    while over() and t5_done:
        t5_done.pop()
    while over() and t4_old_wait:
        t4_old_wait.pop()
    while over() and len(t3_doing) > 1:
        t3_doing.pop()
    while over() and len(t2_new_wait) > 1:
        t2_new_wait.pop()
    while over() and len(t1_stuck) > 1:
        t1_stuck.pop()
    while over() and (t3_doing or t2_new_wait or t1_stuck):
        if t3_doing:
            t3_doing.pop()
        elif t2_new_wait:
            t2_new_wait.pop()
        elif t1_stuck:
            t1_stuck.pop()

    return current()


def render_chat(items, seen_info, now, tz: str = DEFAULT_TZ, limit: int = 10) -> dict:
    """Render project-grouped catch-up brief text within one screen (`limit` virtual rows)."""
    tz_obj = _tz(tz)
    now_dt = _parse_dt(now)
    if now_dt is None:
        raise ValueError("now must be a datetime or ISO timestamp")

    all_items = list(items or [])
    visible = [i for i in all_items if not _field(i, "all")]
    writable = [i for i in visible if not _is_seen_unplanned(i)]
    multi_source = len({_field(i, "project") for i in all_items}) > 1
    last_dt = _parse_dt(seen_info.get("last_shown_at") if isinstance(seen_info, dict) else None)
    unseen = sum(1 for i in visible if _field(i, "changed"))
    no_new_progress = last_dt is not None and unseen == 0

    first_lines = _first_lines(all_items, visible, last_dt, unseen, now_dt, tz_obj)
    display_pool = [i for i in writable if _is_problem(i)] if no_new_progress else writable

    groups = _group_projects(display_pool, now_dt, last_dt=last_dt)

    # Keep the removed legend row in the two-line/one-line budget so selection stays unchanged.
    if _two_line_virtual_rows(groups, len(visible), multi_source=multi_source) + 1 > limit:
        selected = _select_one_line(display_pool, len(visible), limit, multi_source=multi_source)
        groups = _group_projects(selected, now_dt, last_dt=last_dt)

    lines, keys, more = _format_markdown_groups(
        groups, first_lines, len(visible), now_dt=now_dt, tz_obj=tz_obj, multi_source=multi_source,
    )

    text = "\n".join(lines)
    return {
        "text": text,
        "keys": keys,
        "more": more,
        "problems": plain_problems(text),
    }


def _strip_owner_quotes(text: str) -> str:
    """Strip Owner's verbatim quote after `说：` per line (supports nested quotes without leaking past EOL)."""
    return "\n".join(
        _map_outside_owner_quotes(line, lambda seg: seg, quote_replacement="说：「」")
        for line in text.splitlines()
    )


def plain_problems(text: str) -> list[str]:
    """Check brief text for issue numbers, Herdr pane IDs, file paths, and internal words."""
    if not text:
        return []
    stripped = _strip_owner_quotes(str(text))
    no_steps = _STEP_FRAC_RE.sub(" ", stripped)
    problems: list[str] = []
    if _ISSUE_REF.search(stripped):
        problems.append("文字里出现了工单编号（#数字）")
    if _PANE_REF.search(stripped):
        problems.append("文字里出现了窗格号")
    if _PATH_REF.search(no_steps):
        problems.append("文字里出现了文件路径")
    for word in INTERNAL_WORDS:
        if re.fullmatch(r"[A-Za-z]+", word):
            m = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(word)}(?![A-Za-z0-9_-])", stripped, re.IGNORECASE)
            if m:
                problems.append(f"文字里出现了内部名词「{m.group(0)}」")
        elif word in stripped:
            problems.append(f"文字里出现了内部名词「{word}」")
    return problems
