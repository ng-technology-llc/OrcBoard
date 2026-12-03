"""Background inference threads: lead briefs and task inference."""

import threading
import time
from datetime import datetime, timezone

import board
from common.models import model_display_name
from common.names import is_lead_name
from common.timefmt import _age, _parse_ts
from domain.glance import RECENT_CLOSED_SECONDS
from domain.workers import agent_row
import infer
import jobs.llm_count
import jobs.poll
import jobs.timing
import perf
import store.state
from collect import transcript_locate, transcript_reader
from jobs.locate import CachedLocator
import domain.chat

INFER_DEBOUNCE_SECONDS = 20   # let a burst of status changes in one project settle into one call
INFER_RETRY_SECONDS = 300
TITLE_BATCH = 30
INFER_CLOSED_SECONDS = 48 * 3600
INFER_ISSUE_LIMIT = 60


class Briefer(threading.Thread):
    """Generates lead brief reports on an independent line, not blocked by task inference or idle work."""

    def __init__(self, poller=None, locator=None, reader=None):
        super().__init__(name="brief", daemon=True)
        self.poller = poller
        self.locator = locator or CachedLocator()
        self.reader = reader or transcript_reader.Reader()
        self.running = None
        self.brief_lock = threading.Lock()
        self.running_brief = {}  # ws -> {"model": display_name, "since": ISO}
        self.error = None
        self._stop_event = threading.Event()

    def get_running_brief(self):
        with self.brief_lock:
            return dict(self.running_brief)

    def set_running_brief(self, ws, info):
        with self.brief_lock:
            if info is None:
                self.running_brief.pop(ws, None)
            else:
                self.running_brief[ws] = info

    def stop(self):
        self._stop_event.set()

    def run(self):
        while not self._stop_event.is_set():
            self._stop_event.wait(jobs.timing.POLL_SECONDS)
            if self._stop_event.is_set():
                break
            with perf.round("brief"):
                try:
                    self.brief_work()
                    self.error = None
                except Exception as e:
                    self.error = infer.redact(str(e))

    def brief_work(self):
        lock, tracker = self.poller.lock, self.poller.tracker
        with lock:
            snap = self.poller.snap or {}
            agents = list(snap.get("agents", []))
            ws_list = list(snap.get("workspaces", []))
            workspaces = {w["workspace_id"]: w.get("label", w["workspace_id"]) for w in ws_list}
            ws_order = {w["workspace_id"]: i for i, w in enumerate(ws_list)}
        leads = [a for a in agents if is_lead_name(a.get("name"))]
        now = time.time()
        candidates = []
        for idx, a in enumerate(leads):
            ws = a["workspace_id"]
            lead_pane = a["pane_id"]
            path = self.locator.find(a)
            if not path:
                continue
            chat = self.reader.chat(path, a["agent"], n=None)
            if not chat:
                continue
            last_msg = chat[-1]
            last_at = last_msg.get("at")
            last_age = _age(last_at, now)
            if last_age is not None and last_age > 3 * 86400:
                continue

            fp = domain.chat.chat_fingerprint(chat)
            with lock:
                entry = tracker.lead_reports.get(ws) or {}
                brief_model = tracker.model_choice.get("brief", "claude:haiku")
                fallback_model = tracker.model_choice.get("fallback")
            if entry.get("pane") != lead_pane:
                entry = {}

            saved_model = entry.get("model_id") or "claude:haiku"
            model_changed = (saved_model != brief_model)
            saved_version = entry.get("version")
            version_changed = (saved_version != infer.COPY_VERSION)

            saved_fp = entry.get("fp")
            fingerprints_match = domain.chat.fingerprints_match(saved_fp, fp)
            attempt_at = entry.get("attempt_at")
            retry_requested = bool(entry.get("retry_at"))
            if not model_changed and not retry_requested and entry.get("error") and attempt_at and (now - attempt_at < INFER_RETRY_SECONDS):
                continue

            if last_msg.get("who") == "you":
                if hasattr(self.poller, "inferrer") and self.poller.inferrer:
                    self.poller.inferrer.idle_until = 0

            has_report = entry.get("report") is not None
            covered_at = (entry.get("report") or {}).get("covered_at") or entry.get("made_at")
            new_items = infer._new_since(chat, covered_at) if has_report else chat
            has_new_you = any(item.get("who") == "you" for item in new_items)
            has_new_lead = any(infer._is_lead_message(item) for item in new_items)
            pane = tracker.panes.get(lead_pane) or {}
            round_ended = (
                last_msg.get("who") != "you"
                and a.get("agent_status") in ("done", "idle")
                and (
                    getattr(self.poller, "_brief_round_end", {}).get(lead_pane)
                    or pane.get("status") == "working"
                )
            )
            full_rebuilt_at = _parse_ts(entry.get("full_rebuilt_at") or entry.get("made_at"))
            too_old = full_rebuilt_at is not None and now - full_rebuilt_at > infer.BRIEF_FULL_REBUILD_SECONDS
            too_many = int(entry.get("delta_count") or 0) > infer.BRIEF_DELTA_REBUILD_COUNT
            full_rebuild = (
                not has_report
                or model_changed
                or version_changed
                or too_old
                or too_many
                or retry_requested
            )
            is_legacy_entry = (
                has_report
                and "full_rebuilt_at" not in entry
                and "delta_count" not in entry
                and not pane
                and a.get("agent_status") == "working"
            )
            if too_many:
                should_run = True
            elif is_legacy_entry:
                rep_age = _age(entry.get("made_at"), now)
                if fingerprints_match:
                    should_run = (
                        model_changed
                        or version_changed
                        or too_old
                        or retry_requested
                    )
                else:
                    should_run = (
                        model_changed
                        or version_changed
                        or has_new_you
                        or rep_age is None
                        or rep_age >= 300
                        or retry_requested
                    )
            else:
                should_run = full_rebuild or has_new_you or (round_ended and has_new_lead)

            if not should_run:
                continue

            candidates.append({
                "agent": a,
                "ws": ws,
                "lead_pane": lead_pane,
                "chat": chat,
                "fp": fp,
                "entry": entry,
                "brief_model": brief_model,
                "fallback_model": fallback_model,
                "full_rebuild": full_rebuild,
                "delta_count": int(entry.get("delta_count") or 0),
                "covered_at": covered_at,
                "chat": chat,
                "order": ws_order.get(ws, 999999 + idx),
            })

        if not candidates:
            return False

        def _sort_key(c):
            entry = c["entry"]
            has_report = entry.get("report") is not None
            made_at = entry.get("made_at")
            ts = _parse_ts(made_at) if made_at else None
            # 没有简报的排在最前；有简报的按 made_at 从早到晚；相同按工作区顺序
            if not has_report or ts is None:
                return (0, 0.0, c["order"])
            return (1, ts, c["order"])

        candidates.sort(key=_sort_key)
        chosen = candidates[0]
        a = chosen["agent"]
        ws = chosen["ws"]
        lead_pane = chosen["lead_pane"]
        chat = chosen["chat"]
        fp = chosen["fp"]
        entry = chosen["entry"]
        brief_model = chosen["brief_model"]
        fallback_model = chosen["fallback_model"]
        full_rebuild = chosen["full_rebuild"]
        prior_delta_count = chosen["delta_count"]
        prior_covered_at = chosen["covered_at"]

        label = workspaces.get(ws, ws)
        self.running = f"简报 {label}"
        now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
        cached_models = getattr(self.poller, "cached_models", None)
        if not isinstance(cached_models, list):
            cached_models = None
        display_name = model_display_name(brief_model, available=cached_models)
        self.set_running_brief(ws, {"model": display_name, "since": now_iso})
        previous = entry.get("report")
        previous_for_call = previous
        if full_rebuild and isinstance(previous, dict):
            previous_for_call = dict(previous)
            previous_for_call["_full_rebuild"] = True
        try:
            brief_kwargs = {"project": label, "model": brief_model}
            if fallback_model:
                brief_kwargs["fallback_model"] = fallback_model
            report, cost = infer.brief_lead(chat, previous_for_call, now, **brief_kwargs)
            if not report.get("covered_at"):
                report["covered_at"] = last_at or ""
            if report.get("fallback"):
                fallback_to = report["fallback"].get("to") or fallback_model or "claude:haiku"
                report["model"] = model_display_name(fallback_to, available=cached_models)
            else:
                report["model"] = display_name
            with lock:
                latest = tracker.lead_reports.get(ws) or {}
                retry_at = latest.get("retry_at")
                retry_ts = _parse_ts(retry_at) if retry_at else None
                report_meta = dict(report.get("meta") or {})
                delta_items = infer._new_since(chat, prior_covered_at)
                full_rebuilt_at = latest.get("full_rebuilt_at")
                if full_rebuild:
                    full_rebuilt_at = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                    delta_count = 0
                else:
                    delta_count = int(latest.get("delta_count") or 0) + len(delta_items)
                completed = {
                    "pane": lead_pane,
                    "fp": list(fp),
                    "model_id": brief_model,
                    "version": infer.COPY_VERSION,
                    "attempt_at": None,
                    "error": None,
                    "made_at": datetime.fromtimestamp(now).astimezone().isoformat(),
                    "report": report,
                    "full_rebuilt_at": full_rebuilt_at,
                    "delta_count": delta_count,
                }
                if retry_ts is not None and retry_ts > now:
                    completed["retry_at"] = retry_at
                tracker.lead_reports[ws] = completed
                jobs.llm_count._count_llm_call(
                    tracker, cost, brief_model, time.strftime("%Y-%m-%d"), job="brief",
                )
                store.state.save_tracker(tracker)
                if self.poller.snap:
                    rb = self.get_running_brief()
                    self.poller.board = board.build_board(self.poller.snap, tracker, time.time(), getattr(self.poller, "facts", None), running_brief=rb, available_models=cached_models,
                                                         machines=jobs.poll.PollLoop.machines_snapshot(self.poller))
        except Exception as e:
            with lock:
                existing = tracker.lead_reports.get(ws) or {}
                if existing.get("pane") == lead_pane:
                    rec = dict(existing)
                else:
                    rec = {}
                rec["pane"] = lead_pane
                rec["attempt_at"] = now
                rec["error"] = infer.redact(str(e))
                retry_ts = _parse_ts(rec.get("retry_at")) if rec.get("retry_at") else None
                if retry_ts is None or retry_ts <= now:
                    rec["retry_at"] = None
                tracker.lead_reports[ws] = rec
                store.state.save_tracker(tracker)
        finally:
            self.set_running_brief(ws, None)
            self.running = None
        return True


class Inferrer(threading.Thread):
    """Updates one project's task list at a time, after its agents change status."""

    def __init__(self, poller=None):
        super().__init__(name="infer", daemon=True)
        self.poller = poller
        self.due = {}  # workspace id -> time it may run
        self.locator = CachedLocator()
        self.reader = transcript_reader.Reader()
        self.running = None
        self.error = None
        self.idle_until = 0
        self._stop_event = threading.Event()
        self.briefer = Briefer(poller, locator=self.locator, reader=self.reader)

    def stop(self):
        self._stop_event.set()

    def mark(self, ws, now):
        self.due[ws] = now + INFER_DEBOUNCE_SECONDS

    def step(self, now=None):
        if now is None:
            now = time.time()
        with self.poller.lock:
            ready = sorted((t, ws) for ws, t in self.due.items() if t <= now)
        if not ready:
            if now >= self.idle_until:
                try:
                    self.idle_work()
                    return "idle"
                except Exception as e:
                    self.error = infer.redact(f"翻译 issue：{e}")
                    self.idle_until = time.time() + INFER_RETRY_SECONDS
                finally:
                    self.running = None
            return None
        ws = ready[0][1]
        try:
            self.update(ws)
            self.error = None
            return "update"
        except Exception as e:
            self.error = infer.redact(f"{ws}: {e}")
            with self.poller.lock:
                self.due[ws] = time.time() + INFER_RETRY_SECONDS
        finally:
            self.running = None
        return "update_error"

    def run(self):
        while not self._stop_event.is_set():
            self._stop_event.wait(jobs.timing.POLL_SECONDS)
            if self._stop_event.is_set():
                break
            with perf.round("infer"):
                try:
                    self.step()
                except Exception as e:
                    self.error = infer.redact(str(e))

    def brief_work(self):
        if not hasattr(self, "briefer") or self.briefer is None:
            self.briefer = Briefer(getattr(self, "poller", None), locator=getattr(self, "locator", None), reader=getattr(self, "reader", None))
        if hasattr(self, "locator") and self.locator is not None:
            self.briefer.locator = self.locator
        if hasattr(self, "reader") and self.reader is not None:
            self.briefer.reader = self.reader
        if hasattr(self, "poller") and self.poller is not None:
            self.briefer.poller = self.poller
        return self.briefer.brief_work()

    def idle_work(self):
        """With no project to update: translate one batch of issue titles, else prepare one summary someone will open."""
        lock, tracker = self.poller.lock, self.poller.tracker
        with lock:
            gh = (self.poller.facts or {}).get("github") or {}
            board_now = self.poller.board or {}
            now = time.time()
            todo = []
            for repo, issues in (gh.get("issues") or {}).items():
                for n, i in issues.items():
                    recent = i["state"] == "OPEN" or (_age(i.get("closed_at"), now) or 1e12) < RECENT_CLOSED_SECONDS
                    known = tracker.issue_titles.get(f"{repo}#{n}")
                    if recent and (not known or known.get("src") != i["title"] or not known.get("plain") or known.get("version") != infer.COPY_VERSION):
                        todo.append({"key": f"{repo}#{n}", "title": i["title"]})
            wanted = []
            for p in board_now.get("projects", []):
                for r in p["rows"]:
                    if r.get("number") and r.get("repo") and r.get("group") in ("decide", "alert", "glance", "working"):
                        wanted.append((r["repo"], r["number"]))
        if todo:
            batch = todo[:TITLE_BATCH]
            self.running = f"翻译 {len(batch)} 个 issue 标题（还剩 {len(todo)}）"
            with lock:
                titles_model = tracker.model_choice.get("titles", "claude:haiku")
                fallback_model = tracker.model_choice.get("fallback")
            title_kwargs = {"model": titles_model}
            if fallback_model:
                title_kwargs["fallback_model"] = fallback_model
            titles, cost = infer.translate_titles(batch, **title_kwargs)
            with lock:
                for item in batch:
                    if item["key"] in titles:
                        t = titles[item["key"]]
                        tracker.issue_titles[item["key"]] = {
                            "src": item["title"],
                            "zh": t["zh"],
                            "plain": t.get("plain") or t["zh"],
                            "version": infer.COPY_VERSION,
                        }
                jobs.llm_count._count_llm_call(
                    tracker, cost, titles_model, time.strftime("%Y-%m-%d"), job="titles",
                )
                store.state.save_tracker(tracker)
            missing = [item["key"] for item in batch if item["key"] not in titles]
            if missing:
                self.idle_until = time.time() + INFER_RETRY_SECONDS
            return
        for repo, n in wanted:
            if self.poller.summary_stale(repo, n):
                self.running = f"准备 {repo.split('/')[-1]}#{n} 的摘要"
                self.poller.issue_summary(repo, n)
                return
        self.idle_until = time.time() + 30  # nothing to do; look again in half a minute

    def update(self, ws):
        lock, tracker = self.poller.lock, self.poller.tracker
        with lock:
            self.due.pop(ws, None)
            snap, now = self.poller.snap, time.time()
            label = next((w["label"] for w in snap["workspaces"] if w["workspace_id"] == ws), ws)
            agents = [(a, agent_row(a, tracker, now)) for a in snap["agents"] if a["workspace_id"] == ws]
            proj = tracker.project(ws)
            items, cursors = list(proj["items"]), dict(proj["cursors"])
            gh = (self.poller.facts or {}).get("github") or {}
            slug = (gh.get("repos") or {}).get(ws)
            cached_issues = (gh.get("issues") or {}).get(slug, {}) if slug else {}
            issues = []
            for raw_number, issue in cached_issues.items():
                state = issue.get("state")
                if state == "OPEN":
                    state = "open"
                elif state == "CLOSED":
                    closed_age = _age(issue.get("closed_at"), now)
                    if closed_age is None or closed_age >= INFER_CLOSED_SECONDS:
                        continue
                    state = "closed"
                else:
                    continue
                number = int(raw_number)
                issues.append({"number": f"#{number}", "title": issue.get("title") or "", "state": state})
            issues.sort(key=lambda issue: int(issue["number"][1:]), reverse=True)
            issues = issues[:INFER_ISSUE_LIMIT]
        self.running = label

        live_names = {row["name"] for _, row in agents}
        payload, new_cursors, fresh = [], {}, False
        for a, row in agents:
            path = self.locator.find(a)
            messages, children = self.reader.read(path, a["agent"])
            key = str(path) if path else None
            seen = cursors.get(key) if key else None
            new = messages if seen is None else messages[seen:]
            asks = [m.text for m in new if m.role == "user"][-infer.MAX_ASKS:]
            replies = [m.text for m in new if m.role == "agent"]
            fresh = fresh or bool(asks or replies)
            if key:
                new_cursors[key] = len(messages)
            payload.append({
                "name": row["name"], "harness": row["harness"], "model": row["model"],
                "status": row["label"], "title": row["title"],
                "started": [c for c in children if c in live_names and c != row["name"]],
                "new_instructions": asks, "last_reply": replies[-1] if replies else None,
            })
        if not fresh:
            return

        with lock:
            tasks_model = tracker.model_choice.get("tasks", "claude:haiku")
            fallback_model = tracker.model_choice.get("fallback")
        task_kwargs = {
            "system": infer.SYSTEM,
            "schema": infer.SCHEMA,
        }
        if fallback_model:
            task_kwargs["fallback_model"] = fallback_model
        result, meta = infer.call_with_fallback(
            tasks_model,
            infer.build_input(label, items, payload, issues),
            **task_kwargs,
        )
        cost = meta.get("cost") or 0.0
        with lock:
            proj = tracker.project(ws)
            proj["items"], proj["next_id"] = infer.merge(proj["items"], result, proj["next_id"], time.time())
            proj["summary"] = infer.format_cjk_spacing(result.get("summary") or "")[:80]
            proj["inferred_at"] = time.time()
            proj["cursors"].update(new_cursors)
            proj["children"] = {p["name"]: p["started"] for p in payload if p["started"]}
            jobs.llm_count._count_llm_call(
                tracker, meta, tasks_model, time.strftime("%Y-%m-%d"), job="tasks",
            )
            store.state.save_tracker(tracker)

_exported = (INFER_DEBOUNCE_SECONDS, INFER_RETRY_SECONDS, TITLE_BATCH, RECENT_CLOSED_SECONDS, INFER_CLOSED_SECONDS, INFER_ISSUE_LIMIT, Briefer, Inferrer)
