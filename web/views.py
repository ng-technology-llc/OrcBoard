"""Views and aggregations prepared for web clients and API endpoints."""

from datetime import datetime, timezone
import logging
import re
import time

import board
from common.timefmt import _parse_ts, _utc_z
from domain import catchup
from domain.lead import BRIEF_DONE_SECONDS, DONE_LOG_SECONDS
from domain.workers import NO_FACTS, NO_GITHUB, POLLED
import infer
import jobs.timing
import jobs.ui_publish
import perf
import readonly
import replies
import store.state
import watcher
import web.events
import web.static
import web.ui_dist

LOG = logging.getLogger("server")

CONCLUSION_TTL = 300


class BoardNotReady(RuntimeError):
    """push_inputs() before the board is built, the first slow collection has named the projects and a fast poll
    round has read the lead's files (#2554)."""



class BoardViews:
    def issues(self):
        """The issue list for /api/issues; None until the first slow collection has read GitHub (#2080).
        Before that the list would be empty only because nothing was read yet, not because there are no issues.
        Facts that already carry GitHub repos (a refresh, or facts handed in directly) count as read."""
        with self.lock:
            gh = (self.facts or {}).get("github") or NO_GITHUB
            if self.facts_at is None and not gh.get("repos"):
                return None
            return board.issues_view(self.board or {}, gh, self.tracker, time.time())


    def set_rail_pin(self, ws, pinned):
        """Pin or unpin a lead at the top of the 左栏 (#1503). Kept in the state file, so phone and computer share it.
        Only a project the board shows can be pinned; unpinning is always allowed, so a project that went away can go."""
        if not isinstance(ws, str) or not ws:
            raise ValueError("ws required")
        if not isinstance(pinned, bool):
            raise ValueError("pinned 必须是 true 或 false")
        with self.lock:
            shown = {p.get("id") for p in ((self.board or {}).get("projects") or []) if isinstance(p, dict)}
            if pinned and ws not in shown:
                raise KeyError("没有这个项目")
            self.tracker.set_rail_pin(ws, pinned, time.time())
            store.state.save_tracker(self.tracker)
            if self.snap:
                rb = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
                self.board = board.build_board(
                    self.snap, self.tracker, time.time(), self.facts or NO_FACTS,
                    running_brief=rb, available_models=self.cached_models, machines=self.machines_snapshot(),
                )
            return {"rail_pins": self.tracker.rail_pin_order()}


    def issue_summary(self, repo, number):
        """The AI summary of one issue, made when first asked for and again only when the issue changes."""
        key = f"{repo}#{number}"
        if not self.summary_stale(repo, number):
            with self.lock:
                return self.tracker.issue_summaries[key]
        detail = watcher.issue_detail(repo, number)
        if detail is None:
            return {"error": "GitHub 读不到这个 issue"}
        with self.lock:
            summary_model = self.tracker.model_choice.get("summaries", "claude:haiku")
            fallback_model = self.tracker.model_choice.get("fallback")
        summary_kwargs = {"model": summary_model}
        if fallback_model:
            summary_kwargs["fallback_model"] = fallback_model
        result, cost = infer.summarize_issue(detail, **summary_kwargs)
        entry = {**result, "updated_at": detail["updated_at"], "url": detail["url"], "at": time.time()}
        with self.lock:
            self.tracker.issue_summaries.pop(key, None)
            self.tracker.issue_summaries[key] = entry
            jobs.llm_count._count_llm_call(
                self.tracker, cost, summary_model, time.strftime("%Y-%m-%d"), job="summaries",
            )
            store.state.save_tracker(self.tracker)
        return entry


    def conclusion(self, repo, number):
        key, now = f"{repo}#{number}", time.time()
        cached = self._conclusions.get(key)
        if cached is None or now - cached[0] > CONCLUSION_TTL:
            found = watcher.issue_conclusion(repo, number)
            if found is None:
                return {"error": "GitHub 读不到这个 issue"} if cached is None else cached[1]
            cached = (now, found)
            self._conclusions[key] = cached
        return cached[1]


    def asks(self, panes, snippet):
        """Your full messages behind a task: the ones in its agents' transcripts that contain the quoted words."""
        probe = re.sub(r"\s+", "", snippet.strip("「」\"'…. "))
        if len(probe) < 4:
            return []
        with self.lock:
            agents = [a for a in (self.snap or {}).get("agents", []) if a["pane_id"] in panes]
        found = []
        for length in (24, 12):
            for a in agents:
                path = self.inferrer.locator.find(a)
                messages, _ = self.inferrer.reader.read(path, a["agent"])
                for m in messages:
                    if m.role == "user" and probe[:length] in re.sub(r"\s+", "", m.text) and m.text not in found:
                        found.append(m.text)
            if found:
                break
        return found[-3:]


    def last_reply(self, pane):
        """The agent's last reply from its transcript, as the markdown it wrote."""
        with self.lock:
            agent = next((a for a in (self.snap or {}).get("agents", []) if a["pane_id"] == pane), None)
        if agent is None:
            return None
        inf = self.inferrer
        path = inf.locator.find(agent)
        if path is None:
            return None
        inf.reader.read(path, agent["agent"])
        return inf.reader.last_reply(path)


    def peek_steps(self, pane):
        """What the dock lists for a pane (#1418): where it comes from ("transcript", or "screen" when the pane has
        no readable transcript with tool calls), the tool calls joined by id, oldest first, and a revision that
        grows when one comes or finishes."""
        with self.lock:
            agent = next((a for a in (self.snap or {}).get("agents", []) if a["pane_id"] == pane), None)
        if agent is None:
            return {"source": "screen", "steps": [], "revision": 0}
        inf = self.inferrer
        found = inf.reader.steps(inf.locator.find(agent), agent["agent"], time.time())
        if found is None:
            return {"source": "screen", "steps": [], "revision": 0}
        steps, revision = found
        return {"source": "transcript", "steps": steps, "revision": revision}


    def reply_summary(self, pane):
        """A short Chinese summary of an agent's latest reply or screen."""
        return replies.get_reply_summary(self, pane)


    def exchanges(self, pane):
        """The agent's most recent questions and replies, oldest first."""
        with self.lock:
            agent = next((a for a in (self.snap or {}).get("agents", []) if a["pane_id"] == pane), None)
        if agent is None:
            return []
        inf = self.inferrer
        path = inf.locator.find(agent)
        if path is None:
            return []
        return inf.reader.exchanges(path, agent["agent"])


    def chat(self, pane, n=30):
        """The agent's recent conversation, oldest first."""
        with self.lock:
            agent = next((a for a in (self.snap or {}).get("agents", []) if a["pane_id"] == pane), None)
        if agent is None:
            return []
        inf = self.inferrer
        path = inf.locator.find(agent)
        if path is None:
            return []
        # #2633: each item keeps its `turn` (#2222), which the page compares with a writing text's chat_turn.
        return inf.reader.chat(path, agent["agent"], n=n)

    def stream_turn_at(self, path, length):
        """(chat_turn, via) of a lead's transcript as it was `length` bytes long, for the text it is writing (#2633).
        None while there is no reader or it cannot tell."""
        inf = self.inferrer
        turn_at = getattr(getattr(inf, "reader", None), "turn_at", None)
        if not callable(turn_at):
            return None
        return turn_at(path, "claude", length)


    def _with_auto_notices(self, project):
        """The project with what the board sent its lead put in the lead's health block (#491)."""
        auto = getattr(self, "auto_notify", None)
        lead = project.get("lead")  # copy-ok: 接口字段
        if auto is None or not isinstance(lead, dict) or not isinstance(lead.get("health"), dict):
            return project
        health = {**lead["health"], "auto_notify": auto.notices(project["id"])}
        return {**project, "lead": {**lead, "health": health}}  # copy-ok: 接口字段

    def _with_lead_monitor(self, project):
        """Attach the project's Layer-2 lead monitor view inside lead.health (#250)."""
        lm = getattr(self, "lead_monitor", None)
        lead = project.get("lead")  # copy-ok: 接口字段
        if lm is None or not isinstance(lead, dict) or not isinstance(lead.get("health"), dict):
            return project
        pid = project.get("id")
        mon = lm.view(pid)
        if mon is None and pid:
            coord_tracker = dict(getattr(self.tracker, "coord_dirs", None) or {})
            mon = lm.ensure_view_from_board_project(
                project,
                snap=self.snap,
                facts=self.facts,
                coord_tracker=coord_tracker,
            )
        if mon is None:
            return project
        health = {**lead["health"], "monitor": mon}
        return {**project, "lead": {**lead, "health": health}}  # copy-ok: 接口字段


    def _with_held(self, project):
        """The project with its lead's held 单聊 messages put on the lead as ``held`` (#596). Call with the lock held."""
        lead = project.get("lead")  # copy-ok: 接口字段
        if not isinstance(lead, dict):
            return project
        view = self.held_view(project.get("id"))
        if view is None:
            return project
        return {**project, "lead": {**lead, "held": view}}  # copy-ok: 接口字段


    def _with_live_lead(self, project, now):
        """Overlay live hook-event status and tool onto the project's lead (#2224): one live_lead_fields result goes
        over both `lead` and the lead's own row in `all_agents`, so the lead never shows two states."""
        live = getattr(self, "live", None)
        lead = project.get("lead")  # copy-ok: 接口字段
        if live is None or not isinstance(lead, dict):
            return project
        pane = lead.get("pane")
        if not pane:
            return project
        herdr_since = (self.tracker.panes.get(pane) or {}).get("since")
        raw_act = ((self.facts or {}).get("activity") or {}).get(pane) or {}
        fields = live.live_lead_fields(pane, now, lead, herdr_since, raw_act.get("tool_at"))
        if not fields:
            return project
        shown = {**project, "lead": {**lead, **fields}}  # copy-ok: 接口字段
        agents = project.get("all_agents")
        if isinstance(agents, list):
            shown["all_agents"] = [
                {**row, **fields} if isinstance(row, dict) and row.get("pane") == pane else row for row in agents
            ]
        return shown


    @staticmethod
    def _done_log_from(project, floor):
        """A project's done_log trimmed to what finished at or after `floor` (#613)."""
        log = project.get("done_log")
        if not isinstance(log, list):
            return {}
        return {"done_log": [
            r for r in log
            if isinstance(r, dict) and (_parse_ts(r.get("at")) or 0) >= floor
        ]}


    def catchup_projects(self, now=None):
        """Board projects with auto_notify, outbox held, and live lead attached (#2199). Call with self.lock held."""
        board_data = self.board
        if not isinstance(board_data, dict):
            return []
        ts = time.time() if now is None else now
        return [
            self._with_live_lead(
                self._with_held(self._with_lead_monitor(self._with_auto_notices(project))),
                ts,
            )
            for project in board_data.get("projects", [])
        ]

    @staticmethod
    def _catchup_via(body, default):
        """Validate POST catchup body dict and return its `via` channel (#2199)."""
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        via = body.get("via", default)
        if via is None:
            via = default
        if via not in ("chat", "board"):
            raise ValueError("via must be 'chat' or 'board'")
        return via

    def _catchup_items(self):
        """Compute all catch-up items and UTC timestamp under self.lock (#2199)."""
        now_ts = time.time()
        now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
        projects = self.catchup_projects(now=now_ts)
        relay_steps = getattr(self.tracker, "catchup_relay_steps", None) or {}
        seen = getattr(self.tracker, "owner_seen", None) or {}
        return catchup.items(projects, relay_steps, seen, now_dt), now_dt

    def _build_catchup(self, include_all=False):
        """Compute catch-up items and rendered chat brief under self.lock (#2199)."""
        all_items, now_dt = self._catchup_items()
        last_shown_at = (
            self.tracker.last_owner_shown_at()
            if hasattr(self.tracker, "last_owner_shown_at")
            else None
        )
        rendered = catchup.render_chat(all_items, {"last_shown_at": last_shown_at}, now_dt)
        items = all_items if include_all else [item for item in all_items if not item.get("all")]
        updated_at = None if self.updated_at is None else _utc_z(self.updated_at)
        return {
            "items": items,
            "text": rendered["text"],
            "keys": rendered["keys"],
            "more": rendered["more"],
            "problems": rendered["problems"],
            "last_shown_at": last_shown_at,
            "updated_at": updated_at,
        }, now_dt

    @staticmethod
    def _attach_catchup_sig(full, include_all=False):
        """Attach the full-brief `sig` and trim `items` unless `include_all` is true (#2700)."""
        sig = web.events.fingerprint(full, drop=("updated_at",))
        if include_all:
            return {**full, "sig": sig}
        return {
            **full,
            "items": [item for item in full["items"] if not item.get("all")],
            "sig": sig,
        }

    def catchup_sig(self):
        """Compute the catch-up fingerprint over the full brief (excluding `updated_at`) for SSE board events (#2700)."""
        with self.lock:
            full, _ = self._build_catchup(include_all=True)
        return web.events.fingerprint(full, drop=("updated_at",))

    def catchup(self, include_all=False):
        """Read-only catch-up brief for GET /api/catchup (#2199)."""
        with self.lock:
            full, _ = self._build_catchup(include_all=True)
        return self._attach_catchup_sig(full, include_all=include_all)

    def push_inputs(self):
        """Items waiting on the Owner for the web-push thread, plus project name to id (#2554).

        Raises BoardNotReady until the board is built, the first slow collection has read GitHub (same test as
        issues()) and a fast poll round has read the lead's files (POLLED, as board.py does for anomalies, #619):
        before that the list is empty or short (after a restart the slow collection can finish first, and its board
        has no questions or requests yet), or projects still carry their workspace label instead of the repository
        name, so item ids differ and the thread would prune its pushed record and push everything again."""
        with self.lock:
            facts = self.facts or {}
            gh = facts.get("github") or NO_GITHUB
            if (
                not isinstance(self.board, dict)
                or (self.facts_at is None and not gh.get("repos"))
                or not facts.get(POLLED)
            ):
                raise BoardNotReady("board not ready")
            all_items, _ = self._catchup_items()
            board_data = self.board if isinstance(self.board, dict) else {}
            project_ids = {}
            for project in board_data.get("projects", []):
                if not isinstance(project, dict):
                    continue
                pid = str(project.get("id") or "").strip()
                name = str(project.get("name") or project.get("label") or pid).strip()
                project_ids[name] = pid
            return {
                "items": [i for i in all_items if i.get("section") == "wait" and not i.get("all")],
                "project_ids": project_ids,
            }

    def catchup_mark(self, body, include_all=False):
        """Compute catch-up brief and mark its rendered keys as seen for POST /api/catchup (#2199)."""
        via = self._catchup_via(body, "chat")
        with self.lock:
            full, now_dt = self._build_catchup(include_all=True)
            if full["keys"]:
                added = self.tracker.record_owner_seen(full["keys"], now_dt.isoformat(), via)
                if added:
                    store.state.save_tracker(self.tracker)
        return self._attach_catchup_sig(full, include_all=include_all)

    def catchup_shown(self, body):
        """Mark rendered keys from the board as seen for POST /api/catchup/shown (#2199)."""
        via = self._catchup_via(body, "board")
        keys = body.get("keys")
        if not isinstance(keys, list) or any(not isinstance(k, str) for k in keys):
            raise ValueError("keys must be a list of strings")
        if len(keys) > 200:
            raise ValueError("keys must have at most 200 items")
        with self.lock:
            all_items, now_dt = self._catchup_items()
            known_keys = {item["key"] for item in all_items}
            valid_keys = [k for k in keys if k in known_keys]
            added = self.tracker.record_owner_seen(valid_keys, now_dt.isoformat(), via)
            if added:
                store.state.save_tracker(self.tracker)
            return {"ok": True, "marked": added}

    def payload(self, since=None):
        """The board for the page. `since` (epoch seconds) picks how far back each project's done_log goes;
        without it the log covers the last day, and it never reaches past DONE_LOG_SECONDS (#613)."""
        t_wait0 = time.monotonic()
        with self.lock:
            perf.record_stage("lock_wait", time.monotonic() - t_wait0)
            t_build0 = time.monotonic()
            now = time.time()
            done_floor = max(
                now - BRIEF_DONE_SECONDS if since is None else since,
                now - DONE_LOG_SECONDS,
            )
            inf = self.inferrer
            brief = getattr(inf, "briefer", None) if inf else None
            gh = (self.facts or {}).get("github") or {}
            checked = gh.get("checked") or {}
            board_data = self.board
            if isinstance(board_data, dict):
                board_data = dict(board_data)
                board_data["projects"] = [
                    {
                        **project,
                        **self._done_log_from(project, done_floor),
                    }
                    for project in self.catchup_projects(now=now)
                ]
                if isinstance(board_data.get("machines"), list):
                    # A remote item no project with a lead takes hangs under its machine (#2622), once.
                    board_data["machines"] = [
                        {**row, "held": self.held_view(f"{row.get('label')}/", now)}
                        for row in board_data["machines"]
                    ]
                auto = getattr(self, "auto_notify", None)
                if auto is not None:
                    board_data["auto_notify"] = auto.view()
            payload = {
                "board": board_data,
                "ui_version": web.ui_dist.current_version(),
                "ui_publish": jobs.ui_publish.get_status(),
                "github": {"checked": checked},
                "updated_seconds": None if self.updated_at is None else time.time() - self.updated_at,
                # #428: the page judges freshness from these two. collected is null until the slow
                # collection has finished its first round; started counts from this process's start.
                "collected_seconds": None if self.facts_at is None else time.time() - self.facts_at,
                "started_seconds": time.time() - self.started_at,
                # #613: the moment each project's done_log starts from (UTC, ...Z).
                "done_since": _utc_z(done_floor),
                "error": self.error,
                "error_type": self.error_type,
                "herdr_state": getattr(self, "herdr_state", None),
                "infer": {
                    "running": inf.running if inf else None,
                    "error": inf.error if inf else None,
                    "brief_running": brief.running if brief else None,
                    "brief_error": brief.error if brief else None,
                },
                "watch": None if self.facts is None else {
                    k: len(v) if hasattr(v, "__len__") else v for k, v in self.facts.items()  # POLLED is a bool
                },
            }
            if readonly.ENABLED:
                payload["readonly"] = True
            perf.record_stage("payload_build", time.monotonic() - t_build0)
            return payload

