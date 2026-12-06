"""Background polling loop for fast telemetry and board updates."""

import errno
import logging
import threading
import time
from datetime import datetime, timezone

import board
from common.names import is_lead_name
from domain.screen import (
    parse_context,
    parse_context_used,
    parse_model,
    parse_usage_limit,
)
from domain.workers import NO_FACTS, POLLED
from orc.base import terminal
from orc.base.terminal import TerminalError
import infer
import jobs.llm_count
import jobs.timing
import perf
import store.state
import domain.chat
import common.beats as beats
from domain import lead_asks, owner_answers
import watcher

LOG = logging.getLogger("server")

ACTIVITY_BUDGET_SECONDS = 0.3

MODEL_BUDGET_SECONDS = 1.0

MODEL_REFRESH_SECONDS = 120

CONTEXT_REFRESH_SECONDS = 30

NOT_RUNNING_WORDS = ("server_not_running", "no herdr server is running", "not running", "没启动", "没有启动")



def herdr_state_of(error):
    """"missing", "not_running", or "error": what the page should tell the person."""
    kind = getattr(error, "kind", None)
    if kind in ("missing", "not_running"):
        return kind
    if isinstance(error, OSError) and error.errno == errno.ENOENT:
        return "missing"
    message = str(error)
    if any(word in message for word in NOT_RUNNING_WORDS):
        return "not_running"
    return "error"



def _cached_body_loader(body_cache, fetch):
    """A loader that reuses this pass's bodies and goes through the cache otherwise."""
    def load(repo, number):
        if number in body_cache:
            return body_cache[number]
        detail = fetch(repo, number)
        body_cache[number] = detail
        return detail
    return load


def _request_issues_by_repo(facts):
    """Collect issue numbers referenced by lead requests for each repository slug (#2383)."""
    if not isinstance(facts, dict):
        return {}
    repos = (facts.get("github") or {}).get("repos") or {}
    reqs = facts.get("lead_requests") or {}
    if not repos or not reqs:
        return {}
    by_repo = {}
    for wid, entry in reqs.items():
        slug = repos.get(wid)
        if not slug or not isinstance(entry, dict) or not entry.get("present"):
            continue
        nums = by_repo.setdefault(slug, set())
        for row in entry.get("rows") or ():
            if not isinstance(row, dict):
                continue
            for n in row.get("issues") or ():
                if type(n) is int and n > 0:
                    nums.add(n)
            waiting_issue = row.get("waiting_issue")
            if type(waiting_issue) is int and waiting_issue > 0:
                nums.add(waiting_issue)
    return by_repo



class PollLoop(threading.Thread):
    # #428: class-level defaults so a Poller built without __init__ (tests do that) still reports them.
    facts_at = None  # when the slow Watch collection last finished a round; None until the first one
    error_type = None  # the exception class name of the last failed round, for the page wording (#454)
    started_at = time.time()  # when this process started, for the page's "刚启动" hint
    _activity_turn = 0  # class-level default for a Poller built without __init__ (#444)
    _model_turn = 0  # how many status-line reads the poll has made (#631)
    _tick_stats = None  # how the last round spent its time, for the slow-round line in server.log (#630)

    def run(self):
        while True:
            with perf.round("poll"):
                began, failed = jobs.timing._clock(), False
                self._tick_stats = None
                try:
                    self.tick()
                except Exception as e:  # keep the last good board; show the error on the page
                    failed = True
                    with self.lock:
                        self.error = infer.redact(str(e))
                        self.error_type = type(e).__name__  # the page says which kind of failure it was (#454)
                took = jobs.timing._clock() - began
                if took > jobs.timing.TICK_LOG_SECONDS:
                    jobs.timing.log_timing(jobs.timing.tick_line(took, self._tick_stats, failed))
            time.sleep(jobs.timing.POLL_SECONDS)


    def tick(self):
        try:
            available_models = infer.available_models()
            self.cached_models = available_models
        except Exception:
            available_models = self.cached_models or []
        beats.step("poll", "herdr.snapshot")
        try:
            snap = terminal.snapshot()
        except Exception as e:  # classify what herdr itself reported before the generic handler sees it
            with self.lock:
                self.herdr_state = herdr_state_of(e)
            raise
        self.herdr_state = None
        now = time.time()
        stats = self._tick_stats = {
            "lock_held": 0.0,
            "lock_stages": {"observe": 0.0, "leads": 0.0, "build": 0.0},
            "refresh_model": 0,
            "refresh_seconds": 0.0,
        }
        with self.lock:
            beats.step("poll", "observe")
            held = jobs.timing._clock()
            self.tracker.prune_lead_answers(now)
            self.tracker.prune_lead_answered(now)
            previous_panes = {pane: dict(seen) for pane, seen in self.tracker.panes.items()}
            changed = set(self.tracker.observe(snap, now))
            self._brief_round_end = {}
            owed = self._model_owed_panes(snap, changed)
            due = []
            for a in snap.get("agents", []):
                pane = a["pane_id"]
                previous = previous_panes.get(pane)
                if (
                    a.get("agent_status") in ("done", "idle")
                    and previous
                    and previous.get("status") == "working"
                ):
                    self._brief_round_end[pane] = True
            tried = self._model_tried_dict()
            for a in snap.get("agents", []):
                pane = a["pane_id"]
                age = self.tracker.model_age(pane, now)
                tried_at = tried.get(pane)
                if age is None and tried_at is not None:
                    # Unreadable panes leave nothing in Tracker.models; throttle retries by last try (#2699).
                    age = now - tried_at
                # Working agents fill their context as they go, so re-read their status line more often.
                stale = MODEL_REFRESH_SECONDS if a["agent_status"] != "working" else CONTEXT_REFRESH_SECONDS
                if pane in owed or age is None or age > stale:
                    due.append(a)
                if pane in changed or (self.first_tick and not self.tracker.project(a["workspace_id"])["inferred_at"]):
                    self.inferrer.mark(a["workspace_id"], now)
            self.first_tick = False
            self.snap = snap
            coord_dirs = self._merged_coord_dirs()
            dur = jobs.timing._clock() - held
            stats["lock_held"] += dur
            stats["lock_stages"]["observe"] += dur
        beats.step("poll", "_model_round")
        self._model_round(due, now)
        beats.step("poll", "_resume_leads")
        self._resume_leads(snap, now, coord_dirs=coord_dirs)
        lead_facts = {}
        lead_updates = []
        lead_paths = {}
        inf = self.inferrer
        if not hasattr(self, "_lead_chat_state"):
            self._lead_chat_state = {}
        if inf:
            current_wids = set()
            for a in snap.get("agents", []):
                if is_lead_name(a.get("name")):
                    wid = a["workspace_id"]
                    current_wids.add(wid)
                    pane_id = a["pane_id"]
                    path = inf.locator.find(a)
                    chat = inf.reader.chat(path, a["agent"], n=None) if path else []
                    fp = domain.chat.chat_fingerprint(chat)

                    path_str = str(path) if path else None
                    lead_paths[pane_id] = path_str
                    offset = 0
                    if path and hasattr(inf.reader, "_files"):
                        offset = inf.reader._files.get(str(path), {}).get("offset", 0)
                    msg_count = len(chat)
                    last_at = chat[-1].get("at") if chat else None
                    last_who = chat[-1].get("who") if chat else None
                    curr_state = (pane_id, path_str, offset, msg_count, last_at, last_who)

                    prev_state = self._lead_chat_state.get(wid)
                    conv_changed = (curr_state != prev_state)

                    answers = []
                    if conv_changed:
                        answers = owner_answers.answered_questions(chat, now)
                        self._lead_chat_state[wid] = curr_state

                    lead_updates.append((wid, pane_id, fp, answers))

                    you_ats = [item["at"] for item in chat if item.get("who") == "you" and item.get("at")]
                    last_you_at = you_ats[-1] if you_ats else None
                    lead_facts[wid] = {
                        "fp": fp,
                        "last_you_at": last_you_at,
                        "last_exchange": domain.chat.last_exchange(chat),
                        "last_lead": domain.chat.latest_lead(chat),
                        "messages": owner_answers.recent_leads(chat, now),
                        "pane": pane_id,
                    }
                    if chat and chat[-1].get("who") == "you":
                        if self._last_you_at.get(wid) != last_you_at:
                            inf.idle_until = 0
                            self._last_you_at[wid] = last_you_at
                    else:
                        self._last_you_at.pop(wid, None)
            for w in list(self._lead_chat_state):
                if w not in current_wids:
                    self._lead_chat_state.pop(w, None)

        if lead_updates:
            with self.lock:
                beats.step("poll", "leads")
                held = jobs.timing._clock()
                for wid, pane_id, fp, answers in lead_updates:
                    entry = self.tracker.lead_reports.get(wid)
                    if isinstance(entry, dict) and entry.get("pane") == pane_id:
                        if domain.chat.fingerprints_match(entry.get("fp"), fp):
                            entry.pop("queued_at", None)
                        elif not entry.get("queued_at"):
                            entry["queued_at"] = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
                    for record in answers:
                        self.tracker.record_answered(
                            wid,
                            record.get("question"),
                            record.get("answer"),
                            record.get("at"),
                        )
                dur = jobs.timing._clock() - held
                stats["lock_held"] += dur
                stats["lock_stages"]["leads"] += dur
        screen_dialogs = self._screen_dialogs(snap, lead_facts)
        with self.lock:
            # Where the coord directories were last found is kept in the state file, so a restart reads the
            # lead's files before the slow scan has run again (#429). A fresh answer from the scan wins.
            fresh = (self.facts or {}).get("coord_dirs") or {}
            self.tracker.coord_dirs = {**self.tracker.coord_dirs, **fresh}
            coord_dirs = dict(self.tracker.coord_dirs)
        lead_questions_found = self._lead_questions(snap, coord_dirs)
        lead_requests_found = self._lead_requests(snap, coord_dirs)
        lead_coord_found = self._lead_coord(snap, coord_dirs)
        activity_found = self._activity_round(snap, now)
        machines = self.machines_snapshot()  # Machines' own lock, never Poller.lock (#2612)
        with self.lock:
            beats.step("poll", "build")
            held = jobs.timing._clock()
            self._keep_poll_reads({
                "leads": lead_facts,
                "screen_dialogs": screen_dialogs,
                "lead_questions": lead_questions_found,
                "lead_requests": lead_requests_found,
                "lead_coord": lead_coord_found,
            })
            live ={a["pane_id"] for a in snap.get("agents", [])}
            kept = {pane: value for pane, value in (self.facts.get("activity") or {}).items() if pane in live}
            self.facts["activity"] = {**kept, **activity_found}
            running_brief = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
            self._publish_hook_asks(now)
            self.board = board.build_board(snap, self.tracker, now, self.facts, running_brief=running_brief, available_models=available_models,
                                          machines=machines)
            live_state = getattr(self, "live", None)
            if live_state is not None:
                leads_map = {}
                board_contexts = {}
                for p in (self.board or {}).get("projects") or []:
                    lead_row = p.get("lead") if isinstance(p, dict) else None
                    lead_pane = lead_row.get("pane") if isinstance(lead_row, dict) else None
                    if lead_pane:
                        leads_map[lead_pane] = lead_paths.get(lead_pane)
                        herdr_since = (self.tracker.panes.get(lead_pane) or {}).get("since")
                        raw_act = ((self.facts or {}).get("activity") or {}).get(lead_pane) or {}
                        act = lead_row.get("activity")
                        board_lead = {
                            "status": lead_row.get("status"),
                            "label": lead_row.get("label"),
                            "for_seconds": lead_row.get("for_seconds"),
                            "quota": dict(lead_row["quota"]) if isinstance(lead_row.get("quota"), dict) else lead_row.get("quota"),
                            "inferred_wait": lead_row.get("inferred_wait"),
                            "waiting_background": lead_row.get("waiting_background", 0),
                            "activity": dict(act) if isinstance(act, dict) else None,
                        }
                        board_contexts[lead_pane] = {
                            "board_lead": board_lead,
                            "herdr_since": herdr_since,
                            "transcript_tool_at": raw_act.get("tool_at"),
                        }
                live_state.set_leads(leads_map, board_contexts=board_contexts)
            self.updated_at, self.error, self.error_type, self.herdr_state = now, None, None, None
            store.state.save_tracker(self.tracker)
            request_issues = _request_issues_by_repo(self.facts)
            dur = jobs.timing._clock() - held
            stats["lock_held"] += dur
            stats["lock_stages"]["build"] += dur
        watcher_inst = getattr(self, "watcher", None)
        if watcher_inst is not None and hasattr(watcher_inst, "set_request_issues"):
            watcher_inst.set_request_issues(request_issues)
        _flush_mirror()
        on_board_built = getattr(self, "_on_board_built", None)
        if callable(on_board_built):
            try:
                on_board_built()
            except Exception:
                LOG.exception("on_board_built callback failed")
        beats.step("poll", "notify")
        self._notify_leads(snap, now)
        self._deliver_held(snap, now)
        lead_wake = getattr(self, "lead_wake", None)
        if lead_wake is not None and hasattr(lead_wake, "wake"):
            lead_wake.wake()
        handover_cb = getattr(self, "_on_handover_check", None)
        if callable(handover_cb):
            try:
                handover_cb(now=now)
            except Exception:
                LOG.exception("on_handover_check callback failed")


    def _keep_poll_reads(self, found):
        """Put what this poll round read itself (the POLL_FACTS) into the facts; the caller holds the lock.

        Only here is POLLED set: facts built any other way (a Watch round before the first poll round, a
        refresh from NO_FACTS) hold no lead files yet, so a board built from them must not forget anomalies (#619)."""
        if self.facts is None:
            self.facts = dict(NO_FACTS)
        self.facts.update(found)
        self.facts[POLLED] = True


    def _activity_round(self, snap, now):
        """What each working agent is doing, read from its transcript's new lines (#444). Runs outside the lock.

        A round stops reading once ACTIVITY_BUDGET_SECONDS are spent. The next round starts at the first agent
        this one did not reach, so every working agent is read in turn and none waits behind the others.
        A transcript read for the first time is left to the slow collection, whose whole first read can take longer
        than the budget; the poll then reads only what is new."""
        working = [a for a in snap.get("agents", []) if a.get("agent_status") == "working"]
        found = {}
        reader = getattr(self, "watcher", None)  # a Poller built without __init__ has no watcher
        if not working or reader is None:
            return found
        start = self._activity_turn % len(working)
        began = time.monotonic()
        for step in range(len(working)):
            index = (start + step) % len(working)
            if time.monotonic() - began > ACTIVITY_BUDGET_SECONDS:
                self._activity_turn = index
                break
            agent = working[index]
            if not reader.activity_ready(agent, now):
                continue
            try:
                found[agent["pane_id"]] = reader.activity_of(agent, now)
            except Exception:
                LOG.exception("activity read failed for %s", agent.get("pane_id"))
                found[agent["pane_id"]] = None
        else:
            self._activity_turn = (start + 1) % len(working)
        return found


    def _model_tried_dict(self):
        """In-memory pane -> last refresh_model attempt timestamp, lazily initialized (#2699)."""
        if "_model_tried_at" not in vars(self):  # a Poller built without __init__ (tests do that)
            self._model_tried_at = {}
        return self._model_tried_at


    def _model_owed_panes(self, snap, changed):
        """The panes whose status changed since their status line was last read. Call under the lock (#631)."""
        if "_model_owed" not in vars(self):  # a Poller built without __init__ (tests do that)
            self._model_owed, self._model_read_turn = set(), {}
        live = {a["pane_id"] for a in snap.get("agents", [])}
        self._model_owed = (self._model_owed & live) | set(changed)
        self._model_read_turn = {pane: turn for pane, turn in self._model_read_turn.items() if pane in live}
        self._model_tried_at = {pane: at for pane, at in self._model_tried_dict().items() if pane in live}
        return set(self._model_owed)


    def _model_round(self, due, now):
        """Re-read the status line of each agent that is due: its model, context and usage limit (#631).

        Runs outside the lock: each read is a Herdr call, which took seconds apiece on a loaded machine, and the
        lock is what /api/board waits for. A round stops reading once MODEL_BUDGET_SECONDS are spent. The agents
        read longest ago go first, so the ones a round did not reach lead the next one; an agent whose status
        changed stays due until it has been read."""
        due = sorted(due, key=lambda a: self._model_read_turn.get(a["pane_id"], -1))
        stats = self._tick_stats
        began = time.monotonic()
        for a in due:
            if time.monotonic() - began > MODEL_BUDGET_SECONDS:
                break
            pane = a["pane_id"]
            self._model_turn += 1
            self._model_read_turn[pane] = self._model_turn
            read_began = jobs.timing._clock()
            self.refresh_model(pane, a["agent"], now, agent_info=a)
            if stats is not None:  # counted for the slow-round line in server.log (#630)
                stats["refresh_model"] += 1
                stats["refresh_seconds"] += jobs.timing._clock() - read_began
            self._model_owed.discard(pane)


    def _merged_coord_dirs(self):
        """Return tracker.coord_dirs merged with latest facts['coord_dirs']; caller holds self.lock."""
        fresh = (self.facts or {}).get("coord_dirs") or {}
        stored = getattr(self.tracker, "coord_dirs", None) or {}
        return {**stored, **fresh}

    def _resume_leads(self, snap, now, coord_dirs=None):
        """Wake leads and their workers that stopped on usage limits once recovered. Runs outside the lock."""
        auto = getattr(self, "autoresume", None)  # a Poller built without __init__ has no wake-ups
        if auto is None:
            return
        locator = self.inferrer.locator if self.inferrer else None
        if coord_dirs is None:
            with self.lock:
                coord_dirs = self._merged_coord_dirs()
        try:
            resume = auto.check(snap.get("agents", []), locator, now, coord_dirs=coord_dirs)
        except Exception:
            LOG.exception("auto-wake check failed")
            return
        if resume is not None:
            with self.lock:
                self.tracker.resume = resume


    def _notify_leads(self, snap, now):
        """Tell a lead about the two kinds of trouble the board watches for (#491). Runs outside the lock: a send calls Herdr."""
        auto = getattr(self, "auto_notify", None)  # a Poller built without __init__ sends nothing
        if auto is None:
            return
        with self.lock:
            projects = (self.board or {}).get("projects") or []
        try:
            auto.check(projects, snap.get("agents", []), now)
        except Exception:
            LOG.exception("auto-notify check failed")
            return
        self._keep_auto_notify(auto)


    def _keep_auto_notify(self, auto):
        saved = auto.to_dict()
        try:
            import store.db as store_db
            store_db.notify_save(saved)
        except Exception:
            LOG.exception("store.db.notify_save failed")
        with self.lock:
            if getattr(self.tracker, "auto_notify", None) != saved:
                self.tracker.auto_notify = saved
                store.state.save_tracker(self.tracker)
        _flush_mirror()


    def refresh_model(self, pane, kind, now, agent_info=None):
        """Read one agent's status line and remember what it shows. Reads outside the lock, writes under it."""
        try:
            screen = terminal.read(pane, source="detection")
        except TerminalError:
            screen = ""
        model, effort = parse_model(kind, screen)
        if not model and kind in ("agy", "codex") and agent_info:
            model = watcher.read_agent_model(agent_info)
        with self.lock:
            self._model_tried_dict()[pane] = now
            self.tracker.remember_model(
                pane,
                kind,
                model,
                effort,
                now,
                parse_context(kind, screen),
                parse_context_used(kind, screen),
                parse_usage_limit(kind, screen, now),
            )


    def _rebuild_board(self):
        if self.snap:
            rb = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
            self.board = board.build_board(
                self.snap,
                self.tracker,
                time.time(),
                self.facts or NO_FACTS,
                running_brief=rb,
                available_models=self.cached_models,
                machines=self.machines_snapshot(),
            )
            self.updated_at = time.time()

    def machines_snapshot(self):
        """What the remote machines thread knows (#2612), or None for a poller without one. Every build_board passes
        this, so no rebuild drops the machines. Takes only the Machines lock, never Poller.lock."""
        machines = getattr(self, "machines", None)
        return machines.snapshot() if machines is not None else None


    def _fresh_lead_state(self, pane):
        """Read the lead transcript once and return its latest lead/owner messages."""
        inf = self.inferrer
        if inf is None:
            return None
        agent = next(
            (
                item for item in (self.snap or {}).get("agents", [])
                if item.get("pane_id") == pane
            ),
            None,
        )
        if agent is None:
            return None
        path = inf.locator.find(agent)
        if path is None:
            return None
        chat = inf.reader.chat(path, agent.get("agent"), n=None)
        latest_lead = domain.chat.latest_lead(chat)
        latest_owner = next(
            (
                item.get("at")
                for item in reversed(chat)
                if isinstance(item, dict) and item.get("who") == "you"
            ),
            None,
        )
        state = (
            lead_asks.lead_ask_state(latest_lead.get("text"), latest_lead.get("at"))
            if latest_lead else {"fixed": False, "asks": []}
        )
        return {
            "latest_lead": latest_lead,
            "latest_owner_at": latest_owner,
            "fixed": state["fixed"],
            "asks": state["asks"],
        }


    def project_slug(self, ws):
        with self.lock:
            gh = (self.facts or {}).get("github") or {}
            slug = gh.get("repos", {}).get(ws)
            snap = self.snap or {}
            panes_and_agents = list(snap.get("panes", [])) + list(snap.get("agents", []))
            cwds = [
                p.get("foreground_cwd") or p.get("cwd")
                for p in panes_and_agents
                if p.get("workspace_id") == ws
            ]
        if slug:
            return slug
        for cwd in cwds:
            if cwd:
                s = self.watcher._slug_of(cwd)
                if s:
                    return s
        return None


    def known_slugs(self):
        with self.lock:
            gh = (self.facts or {}).get("github") or {}
            repos = list(gh.get("repos", {}).values())
            issues = list(gh.get("issues", {}).keys())
            snap = self.snap or {}
            panes_and_agents = list(snap.get("panes", [])) + list(snap.get("agents", []))
            cwds = [p.get("foreground_cwd") or p.get("cwd") for p in panes_and_agents]
        slugs = set(repos) | set(issues) | set(self.watcher._github.keys())
        for cwd in cwds:
            if cwd:
                s = self.watcher._slug_of(cwd)
                if s:
                    slugs.add(s)
        return slugs


    def refresh(self, slugs):
        res = self.watcher.refresh_repos(slugs)
        with self.lock:
            if self.facts is None:
                self.facts = dict(NO_FACTS)
            gh = self.facts.setdefault("github", {"repos": {}, "issues": {}, "prs": {}, "closing": {}, "checked": {}})
            gh.setdefault("checked", {})
            for slug in slugs:
                cached = self.watcher._github.get(slug)
                if cached:
                    gh.setdefault("issues", {})[slug] = cached["issues"]
                    gh.setdefault("prs", {})[slug] = cached["prs"]
                    gh.setdefault("closing", {})[slug] = cached["closing"]
                    gh["checked"][slug] = {
                        "checked_at": cached.get("checked_at"),
                        "stale": cached.get("stale", False),
                    }
            if self.snap:
                rb = self.inferrer.briefer.get_running_brief() if self.inferrer and getattr(self.inferrer, "briefer", None) else {}
                self.board = board.build_board(self.snap, self.tracker, time.time(), self.facts, running_brief=rb, available_models=self.cached_models,
                                              machines=self.machines_snapshot())
                self.updated_at = time.time()
        return res


    def summary_stale(self, repo, number):
        with self.lock:
            cached = self.tracker.issue_summaries.get(f"{repo}#{number}")
            issue = ((self.facts or {}).get("github") or {}).get("issues", {}).get(repo, {}).get(number)
        if cached is None:
            return True
        if issue is not None:
            return cached.get("updated_at") != issue.get("updated_at")
        return time.time() - cached.get("at", 0) > 3600


def _flush_mirror():
    """Commit the meta.mirror hash save_tracker noted inside the lock; called after leaving the lock (#783)."""
    try:
        import store.db as store_db
        store_db.flush_mirror()
    except Exception:
        LOG.exception("store.db.flush_mirror failed")
