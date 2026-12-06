"""Tracker persistence: remembers what Herdr does not."""

import time
from datetime import datetime, timezone

from common.timefmt import _parse_ts
from domain.asks import LEAD_ANSWER_SECONDS, _answered_recent

# 近期失败记录（#1076）：每个用途最多留 50 条，超过 24 小时的写入时丢掉。
FAILURE_WINDOW_SECONDS = 24 * 3600
FAILURE_KEEP = 50
OWNER_SEEN_MAX = 2000
OWNER_SEEN_VIAS = frozenset({"chat", "board", "seed"})
OWNER_SEEN_HUMAN_VIAS = frozenset({"chat", "board"})
# 状态文件里另存在 state.parts/ 的大键（#2697）；读法在 store/state.py。
PART_KEYS = (
    "owner_asks",
    "issue_titles",
    "issue_summaries",
    "lead_requests_good",
    "projects",
    "lead_answered",
    "lead_answers",
    "owner_seen",
)


def _failure_recent(row, now):
    at = row.get("at") if isinstance(row, dict) else None
    return isinstance(at, (int, float)) and at >= now - FAILURE_WINDOW_SECONDS


def _clean_rail_pins(raw):
    """The state file's pinned leads (#1503), keeping only ws ids that are strings and times that are numbers."""
    if not isinstance(raw, dict):
        return {}
    return {
        ws: float(at)
        for ws, at in raw.items()
        if isinstance(ws, str) and ws and isinstance(at, (int, float)) and not isinstance(at, bool)
    }


def _clean_owner_seen(raw):
    """The state file's catch-up seen records (#2199): {key: {shown_at, via}}."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not key or not isinstance(entry, dict):
            continue
        shown_at = entry.get("shown_at")
        via = entry.get("via")
        if isinstance(shown_at, str) and shown_at.strip() and via in OWNER_SEEN_VIAS:
            out[key] = {"shown_at": shown_at, "via": via}
    return out


def _clean_owner_seen_projects(raw):
    """Projects already seeded for catch-up (#2199): {project_id: seeded_at_iso}."""
    if not isinstance(raw, dict):
        return {}
    return {
        pid: at
        for pid, at in raw.items()
        if isinstance(pid, str) and pid and isinstance(at, str) and at.strip()
    }


def remember_failure(llm, job, model, error, now):
    """Keep one failed call of job's model in llm["recent_failures"] (#1076). Old rows are dropped here; the
    error text is cut to one line."""
    rows = llm.setdefault("recent_failures", {})
    line = " ".join(str(error or "").split())[:120] or "未记录原因"
    kept = [r for r in rows.get(job) or () if _failure_recent(r, now)]
    kept.append({"at": round(now, 3), "model": model, "error": line})
    rows[job] = [r for r in kept if _failure_recent(r, now)][-FAILURE_KEEP:]


def failures_within(llm, model, now, job=None):
    """The failed calls of model in the last 24 hours: [{at, model, error}]. Of one 用途 when job is given, else of all."""
    rows = (llm or {}).get("recent_failures") or {}
    jobs = [job] if job else list(rows)
    return [
        r for j in jobs if isinstance(rows.get(j), list)
        for r in rows[j] if _failure_recent(r, now) and r.get("model") == model
    ]


class Tracker:
    """Remembers what Herdr does not: when things changed and what we last read."""

    def __init__(self, data=None):
        data = data or {}
        self.panes = data.get("panes", {})
        self.workspace_seen = data.get("workspace_seen", {})
        self.pane_seen = data.get("pane_seen", {})
        self.models = data.get("models", {})
        self.resume = {}  # pane -> lead auto-wake state; kept in memory only, set by the poller
        self.projects = data.get("projects", {})
        self.llm = data.get("llm", {})
        if isinstance(self.llm, dict):
            by_model = self.llm.get("by_model")
            if isinstance(by_model, dict):
                for mid, bm in by_model.items():
                    if isinstance(bm, dict) and "timed_calls" not in bm:
                        bm["seconds"] = 0.0
                        bm["timed_calls"] = 0
            by_job = self.llm.get("by_job")
            if isinstance(by_job, dict):
                for jobs in by_job.values():
                    if not isinstance(jobs, dict):
                        continue
                    for jm in jobs.values():
                        if isinstance(jm, dict):
                            jm.setdefault("seconds", 0.0)
                            jm.setdefault("timed_calls", 0)
                            jm.setdefault("failed", 0)
        self.model_choice = dict(data.get("model_choice", {}))
        self.model_choice_at = dict(data.get("model_choice_at", {}))
        if self.model_choice:
            now_iso = datetime.now(timezone.utc).isoformat()
            for job in self.model_choice:
                if job not in self.model_choice_at:
                    self.model_choice_at[job] = now_iso
        self.issue_titles = data.get("issue_titles", {})        # "owner/name#n" -> {"src", "zh"}
        self.issue_summaries = data.get("issue_summaries", {})  # "owner/name#n" -> {"updated_at", "summary", "checks"}
        self.lead_reports = data.get("lead_reports", {})        # ws_id -> {pane, fp, attempt_at, error, made_at, report}
        self.lead_answers = (
            data.get("lead_answers", {})
            if isinstance(data.get("lead_answers", {}), dict)
            else {}
        )  # ws_id -> ask_id -> {option|text, at}
        self.lead_dismissed = (
            data.get("lead_dismissed", {})
            if isinstance(data.get("lead_dismissed", {}), dict)
            else {}
        )  # ws_id -> ask_id -> {question, from_at, at}
        self.lead_answered = (
            data.get("lead_answered", {})
            if isinstance(data.get("lead_answered", {}), dict)
            else {}
        )  # ws_id -> [{question, answer, at}]
        self.lead_ask_records = (
            data.get("lead_ask_records", {})
            if isinstance(data.get("lead_ask_records", {}), dict)
            else {}
        )  # ws_id -> card_key -> {ask, cleared: {reason, at} | None}
        self.lead_ask_cleared = (
            data.get("lead_ask_cleared", {})
            if isinstance(data.get("lead_ask_cleared", {}), dict)
            else {}
        )  # ws_id -> [{question, reason, at}] recent clears
        self.lead_operate = (
            data.get("lead_operate", {})
            if isinstance(data.get("lead_operate", {}), dict)
            else {}
        )  # ws_id -> {text, at}: the 待你操作 card last shown (#692)
        # #2463：老账本已停读停写，但 state 文件由 to_dict() 整份重写，这里原样带过已有内容以免删掉记录
        self.owner_asks = (
            data.get("owner_asks", {})
            if isinstance(data.get("owner_asks", {}), dict)
            else {}
        )
        self.coord_dirs = (
            data.get("coord_dirs", {})
            if isinstance(data.get("coord_dirs", {}), dict)
            else {}
        )                                                       # ws_id -> [coord dir] (#429): read files before the slow scan
        self.lead_requests_good = (
            data.get("lead_requests_good", {})
            if isinstance(data.get("lead_requests_good", {}), dict)
            else {}
        )                                                       # ws_id -> the last readable requests.json (#472)
        self.lead_requests_broken = (
            data.get("lead_requests_broken", {})
            if isinstance(data.get("lead_requests_broken", {}), dict)
            else {}
        )                                                       # ws_id -> {error, since}: when it turned unreadable (#472)
        saved = data.get("anomalies")
        self.anomalies = {                                      # "ws|what" -> epoch seconds it was first seen (#619)
            key: at for key, at in (saved.items() if isinstance(saved, dict) else ())
            if isinstance(key, str) and isinstance(at, (int, float)) and not isinstance(at, bool)
        }
        self.lead_models = (
            dict(data.get("lead_models", {}))
            if isinstance(data.get("lead_models", {}), dict)
            else {}
        )  # ws_id -> {"model": model, "since": iso_str, "prev": model_before_change (optional, #1179)}
        self.rail_pins = _clean_rail_pins(data.get("rail_pins"))  # ws_id -> epoch seconds it was pinned (#1503)
        self.owner_seen = _clean_owner_seen(data.get("owner_seen"))
        raw_seen_since = data.get("owner_seen_since")
        self.owner_seen_since = (
            raw_seen_since
            if isinstance(raw_seen_since, str) and raw_seen_since.strip()
            else None
        )
        self.owner_seen_projects = _clean_owner_seen_projects(data.get("owner_seen_projects"))
        self.prune_owner_seen()
        self.catchup_relay_steps = {}  # ws_id -> {issue_str: relay_step}; in-memory only, set by build_board

    def to_dict(self):
        out = {"panes": self.panes, "workspace_seen": self.workspace_seen, "pane_seen": self.pane_seen,
                "models": self.models,
                "projects": self.projects, "llm": self.llm, "model_choice": self.model_choice,
                "model_choice_at": self.model_choice_at,
                "issue_titles": self.issue_titles,
                "issue_summaries": dict(list(self.issue_summaries.items())[-300:]),
                "lead_reports": dict(list(self.lead_reports.items())[-30:]),
                "lead_answers": self.lead_answers,
                "lead_dismissed": self.lead_dismissed,
                "lead_answered": self.lead_answered,
                "lead_ask_records": self.lead_ask_records,
                "lead_ask_cleared": self.lead_ask_cleared,
                "lead_operate": self.lead_operate,
                "owner_asks": self.owner_asks,
                "coord_dirs": self.coord_dirs,
                "lead_requests_good": self.lead_requests_good,
                "lead_requests_broken": self.lead_requests_broken,
                "anomalies": self.anomalies}
        # 只在有记录时写出：没有领队换模型记录的状态，输出与改前逐字一致（#766 快照）
        if self.lead_models:
            out["lead_models"] = self.lead_models
        if self.rail_pins:
            out["rail_pins"] = self.rail_pins
        if self.owner_seen:
            self.prune_owner_seen()
            out["owner_seen"] = self.owner_seen
        if self.owner_seen_since is not None:
            out["owner_seen_since"] = self.owner_seen_since
        if self.owner_seen_projects:
            out["owner_seen_projects"] = self.owner_seen_projects
        return out

    def prune_owner_seen(self, limit=OWNER_SEEN_MAX):
        """Keep at most `limit` most recent owner_seen entries, dropping the oldest first (#2199)."""
        if len(self.owner_seen) <= limit:
            return
        indexed = []
        for idx, (key, entry) in enumerate(self.owner_seen.items()):
            ts = _parse_ts(entry.get("shown_at")) if isinstance(entry, dict) else None
            indexed.append((ts if ts is not None else float("-inf"), idx, key))
        indexed.sort(key=lambda row: (row[0], row[1]))
        for _, _, key in indexed[: len(indexed) - limit]:
            self.owner_seen.pop(key, None)

    def record_owner_seen(self, keys, shown_at, via):
        """Record keys as seen once; never overwrites an existing record (#2199). Returns newly added count."""
        if via not in OWNER_SEEN_VIAS:
            raise ValueError(f"invalid via {via!r}")
        added = 0
        for key in keys:
            if isinstance(key, str) and key and key not in self.owner_seen:
                self.owner_seen[key] = {"shown_at": shown_at, "via": via}
                added += 1
        if added and len(self.owner_seen) > OWNER_SEEN_MAX:
            self.prune_owner_seen()
        return added

    def last_owner_shown_at(self):
        """Most recent shown_at among chat/board entries (seed excluded), or None (#2199)."""
        best_ts = None
        best_iso = None
        for entry in self.owner_seen.values():
            if not isinstance(entry, dict) or entry.get("via") not in OWNER_SEEN_HUMAN_VIAS:
                continue
            shown_at = entry.get("shown_at")
            ts = _parse_ts(shown_at)
            if ts is not None and (best_ts is None or ts >= best_ts):
                best_ts = ts
                best_iso = shown_at
        return best_iso

    def rail_pin_order(self):
        """The pinned leads' ws ids in the 左栏 order (#1503): the one pinned first comes first."""
        return [ws for ws, _at in sorted(self.rail_pins.items(), key=lambda kv: (kv[1], kv[0]))]

    def set_rail_pin(self, ws, pinned, now):
        """Pin or unpin a lead. Pinning one that is already pinned keeps its place; unpinning a stranger is a no-op."""
        if pinned:
            self.rail_pins.setdefault(ws, now)
        else:
            self.rail_pins.pop(ws, None)

    def first_seen(self, keys, now, settled):
        """{key: epoch seconds} for this round's anomalies: when each was first seen (#619).

        A key not seen before starts now. A settled round (built from facts the watcher has collected) forgets every
        key it did not see, so an anomaly that clears and comes back starts again. Before the first collection some
        anomalies cannot be judged yet (a failed CI, a stopped relay), so an unsettled round only adds."""
        for key in keys:
            self.anomalies.setdefault(key, now)
        if settled:
            self.anomalies = {key: at for key, at in self.anomalies.items() if key in keys}
        return {key: self.anomalies[key] for key in keys}

    def short_title(self, repo, number, title):
        t = self.issue_titles.get(f"{repo}#{number}")
        return t["zh"] if t and t.get("src") == title else title

    def plain_title(self, repo, number, title):
        t = self.issue_titles.get(f"{repo}#{number}")
        if t and t.get("src") == title:
            return t.get("plain") or t.get("zh") or title
        return title

    def project(self, ws):
        return self.projects.setdefault(ws, {"items": [], "next_id": 1, "summary": "", "cursors": {}, "inferred_at": None})

    def correct(self, ws, item_id, action, now):
        """Your corrections: "done", "delete", or "undo". Later inference never overrides them."""
        for it in self.projects.get(ws, {}).get("items", []):
            if it["id"] == item_id:
                if action == "undo":
                    it.pop("user", None)
                else:
                    it["user"], it["changed_at"] = action, now
                return True
        return False

    def prune_lead_answers(self, now):
        """Keep only answer clicks from the last three days."""
        for ws in list(self.lead_answers):
            records = self.lead_answers.get(ws)
            if not isinstance(records, dict):
                self.lead_answers.pop(ws, None)
                continue
            for answer_id in list(records):
                record = records.get(answer_id)
                answered_at = _parse_ts(record.get("at")) if isinstance(record, dict) else None
                if answered_at is None or now - answered_at > LEAD_ANSWER_SECONDS:
                    records.pop(answer_id, None)
            if not records:
                self.lead_answers.pop(ws, None)

    def record_answered(self, ws, question, answer, at, ask_id=None):
        """Remember one Owner answer for seven-day suppression and desk annotations."""
        record = {
            "question": str(question or "").strip(),
            "answer": str(answer or "").strip(),
            "at": at,
        }
        if ask_id:
            record["ask_id"] = str(ask_id)
        if not record["question"] or not record["answer"]:
            return False
        records = self.lead_answered.setdefault(ws, [])
        for prior in records:
            if (
                isinstance(prior, dict)
                and str(prior.get("answer") or "").strip() == record["answer"]
                and abs((_parse_ts(prior.get("at")) or 0) - (_parse_ts(at) or 0)) <= 60
                and (
                    (bool(record.get("ask_id")) and str(prior.get("ask_id") or "") == record["ask_id"])
                    or str(prior.get("question") or "").strip() == record["question"]
                )
            ):
                return False
        records.append(record)
        records[:] = [
            item for item in records
            if isinstance(item, dict) and _answered_recent(item, _parse_ts(at) or time.time())
        ]
        return True

    def prune_lead_answered(self, now):
        """Keep answers that are still inside the seven-day suppression window."""
        for ws in list(self.lead_answered):
            records = self.lead_answered.get(ws)
            if not isinstance(records, list):
                self.lead_answered.pop(ws, None)
                continue
            kept = [
                item for item in records
                if isinstance(item, dict) and _answered_recent(item, now)
            ]
            if kept:
                self.lead_answered[ws] = kept
            else:
                self.lead_answered.pop(ws, None)

    def count_call(self, cost, today, model="claude:haiku", seconds=0.0, job=None, failed=False, error=None, now=None):
        if self.llm.get("date") != today:
            # The 24-hour failure records outlive the day's counts (#1076).
            kept = self.llm.get("recent_failures", {})
            self.llm = {"date": today, "calls": 0, "cost": 0.0, "by_model": {}, "by_job": {}, "recent_failures": kept}
        self.llm.setdefault("by_model", {})
        self.llm.setdefault("by_job", {})
        self.llm["calls"] += 1
        c = cost if (cost is not None and isinstance(cost, (int, float))) else 0.0
        self.llm["cost"] = round(self.llm["cost"] + c, 6)
        bm = self.llm["by_model"].setdefault(model, {"calls": 0, "cost": 0.0, "seconds": 0.0, "timed_calls": 0})
        bm["calls"] += 1
        bm["cost"] = round(bm["cost"] + c, 6)
        bm.setdefault("timed_calls", 0)
        s = float(seconds) if (seconds is not None and isinstance(seconds, (int, float))) else 0.0
        if s > 0:
            bm["seconds"] = round(bm.get("seconds", 0.0) + s, 3)
            bm["timed_calls"] += 1
        if job:
            job_models = self.llm["by_job"].setdefault(job, {})
            jm = job_models.setdefault(model, {"calls": 0, "seconds": 0.0, "timed_calls": 0, "failed": 0})
            jm["calls"] += 1
            if s > 0:
                jm["seconds"] = round(jm.get("seconds", 0.0) + s, 3)
                jm["timed_calls"] += 1
            if failed:
                jm["failed"] += 1
                remember_failure(self.llm, job, model, error, time.time() if now is None else now)

    def observe(self, snapshot, now):
        """Record status changes and focus. Return the pane ids whose status changed."""
        changed = []
        live = set()
        for a in snapshot.get("agents", []):
            pane, status, kind = a["pane_id"], a["agent_status"], a["agent"]
            live.add(pane)
            prev = self.panes.get(pane)
            if prev is None:
                # First sight: we don't know how long it has been in this status.
                self.panes[pane] = {"status": status, "agent": kind, "since": now, "exact": False}
                changed.append(pane)
            elif prev["status"] != status or prev["agent"] != kind:
                self.panes[pane] = {"status": status, "agent": kind, "since": now, "exact": True}
                changed.append(pane)
        for pane in list(self.panes):
            if pane not in live:
                del self.panes[pane]
                self.models.pop(pane, None)
        focused = snapshot.get("focused_workspace_id")
        if focused:
            self.workspace_seen[focused] = now
        return changed

    def settle(self, stopped):
        """Date first-sight stops from the transcript: pane -> when it last wrote.
        A pane we first saw already stopped has an unknown start; its last write is the true one."""
        for pane, at in stopped.items():
            seen = self.panes.get(pane)
            if at and seen and not seen["exact"] and seen["status"] != "working" and at <= seen["since"]:
                seen["since"], seen["exact"] = at, True

    def mark_pane_seen(self, pane, now):
        """Remember that the page showed this pane's finished turn."""
        self.pane_seen[pane] = now

    def remember_model(self, pane, kind, model, effort, now, context=None, context_used=None, quota=None):
        if model:
            self.models[pane] = {
                "agent": kind,
                "model": model,
                "effort": effort,
                "read_at": now,
                "context": context,
                "context_used": context_used,
                "quota": quota,
            }
        elif pane in self.models:
            self.models[pane].update(read_at=now, context=context, context_used=context_used, quota=quota)
        elif context is not None or context_used is not None or quota is not None:
            self.models[pane] = {
                "agent": kind,
                "model": None,
                "effort": None,
                "read_at": now,
                "context": context,
                "context_used": context_used,
                "quota": quota,
            }

    def model_for(self, pane, kind):
        m = self.models.get(pane)
        if m and m["agent"] == kind:
            return m["model"], m.get("effort")
        return None, None

    def context_for(self, pane, kind):
        m = self.models.get(pane)
        return m.get("context") if m and m["agent"] == kind else None

    def context_used_for(self, pane, kind):
        m = self.models.get(pane)
        return m.get("context_used") if m and m["agent"] == kind else None

    def quota_for(self, pane, kind):
        m = self.models.get(pane)
        return m.get("quota") if m and m["agent"] == kind else None

    def resume_for(self, pane):
        return self.resume.get(pane)

    def model_age(self, pane, now):
        m = self.models.get(pane)
        return now - m["read_at"] if m else None

