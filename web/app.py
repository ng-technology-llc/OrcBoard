"""HTTP server application setup, polling orchestration, and main entrypoint."""

from http.server import ThreadingHTTPServer
import logging
import os
import sys
import threading
import time
from pathlib import Path

from act import outbox
import act.handover
import act.lead_monitor
import act.lead_wake
import act.owner_nudge
import act.remote_send
import act.web_push_runner
from act.send import SendActions
import auto_notify
import autoresume
import ci_queue
from common.models import model_display_name
from domain import hook_asks
import infer
import common.beats as beats
import jobs.inferrer
import jobs.liveness
import jobs.machines
from jobs.lead_reads import LeadReads
import jobs.live_state
import jobs.live_stream
import jobs.llm_count
from jobs.owner import OwnerActions
from jobs.poll import PollLoop
import jobs.timing
import jobs.ui_publish
import jobs.usage
from jobs.watch import Watch
import perf
import readonly
import replies
import resources
import store.instance_lock
import store.state
from store.tracker import Tracker
import watcher
import web.access
import web.events
import web.handler
from web.views import BoardViews

LOG = logging.getLogger("server")


class Poller(BoardViews, OwnerActions, SendActions, LeadReads, PollLoop):
    def __init__(self):
        super().__init__(name="poll", daemon=True)
        self.tracker = store.state.load_tracker()
        self.lock = beats.TrackedLock()
        self.board = None
        self.snap = None
        self.updated_at = None
        self.error = None
        self.herdr_state = None
        self.inferrer = None
        self.reply_summarizer = replies.ReplySummarizer(self, count_call_fn=jobs.llm_count._count_llm_call, save_tracker_fn=store.state.save_tracker)
        self.facts = None
        self.hook_asks = hook_asks.HookAsks()  # questions the hooks registered for the leads (#1380)
        self.live = jobs.live_state.LiveState()  # immediate lead status/tool from hook events (#2224)
        self.stream = jobs.live_stream.LiveStream(self.live)  # text a lead is writing, from MessageDisplay (#2590)
        self._on_board_built = None
        web.events.attach(self)
        self.cached_models = []
        self.first_tick = True
        self._conclusions = {}  # "owner/name#n" -> (fetched_at, conclusion)
        self._owner_ask_created_at = {}  # repo slug -> (fetched_at, {number: createdAt})
        self._ask_bodies = {}  # (repo, number) -> (updatedAt, detail or None, failures, retry_at)
        self._last_you_at = {}  # ws_id -> last_you_at
        self._questions_cache = {}  # questions.json path -> ((mtime_ns, size), parsed, error) (#414)
        self._requests_cache = {}  # requests.json path -> ((mtime_ns, size), parsed, error) (#429)
        self._brief_round_end = {}  # pane_id -> True only for the poll that observed working -> done/idle
        self._activity_turn = 0  # index of the working agent the next activity round starts from (#444)
        self._model_read_turn = {}  # pane_id -> the _model_turn its status line was last read on (#631)
        self._model_owed = set()  # panes whose status changed and whose status line has not been read since (#631)
        self.watcher = watcher.Watcher()
        self.autoresume = autoresume.Autoresume(
            usage=lambda: web.handler.Handler.usage.snapshot() if web.handler.Handler.usage is not None else None
        )
        db_notify = None
        try:
            import store.db as store_db
            db_notify = store_db.notify_load()
        except Exception:
            pass
        an_data = db_notify or getattr(self.tracker, "auto_notify", None)
        if an_data and getattr(self.tracker, "auto_notify", None):
            if isinstance(self.tracker.auto_notify, dict) and "enabled" in self.tracker.auto_notify:
                an_data["enabled"] = self.tracker.auto_notify["enabled"]
        self.auto_notify = auto_notify.AutoNotify(data=an_data)
        self.machines = jobs.machines.Machines(self)  # the remote Herdr machines (#2612); main() starts it
        self.remote_send = act.remote_send.RemoteSend(self)  # sends the remote outbox items (#2622); main() starts it
        self.lead_wake = act.lead_wake.LeadWakeRunner(self)  # single-backend lead wake thread (#247); main() starts it
        self.handover = act.handover.LeadHandover(self)  # proactive context & batch-end handover (#248)
        self.lead_monitor = act.lead_monitor.LeadMonitor(self, handover=self.handover)  # Layer-2 monitor (#250)
        self._on_handover_check = self._after_poll

    def _after_poll(self, now=None):
        """Run handover checks and refresh Layer-1 lead monitor state after each poll cycle."""
        self.handover.tick(now=now)
        self.lead_monitor.sync_views(now=now)

    def hook_ask(self, body):
        """POST /api/hook/ask (#1380): a question the Claude Code hook registers. Only a current lead's pane is
        tracked; any other pane gets track false and the hook exits. An answer the Owner gave comes back here once.
        Before the first board round the leads are not known yet (a restart): the beat is registered as it is, because
        a track false now would end a hook that the restarted board should keep; the board only draws a lead's pane."""
        beat = hook_asks.checked_beat(body)
        now = time.time()
        with self.lock:
            if self.hook_asks.is_cancelled(beat["id"]):
                return {"track": False}  # the lead cancelled this question (#1465): the hook has nothing left to do
            if self.board is not None and beat["pane"] not in self._lead_panes():
                return {"track": False}
            answer = self.hook_asks.beat(beat, now)
            if answer:  # the hook took an answer: its outbox item is "handed", and a close after this cannot undo it
                item_id = self.hook_asks.handed_item(beat["id"])
                if item_id:
                    outbox.mark_handed(item_id, now)
            self._publish_hook_asks(now)
        return {"track": True, **answer}

    def hook_ask_close(self, body):
        """POST /api/hook/ask-close (#1380): the question ended (answered in the terminal, gone, closed by the board,
        or cancelled by the lead with Esc, #1465)."""
        ask_id, by = hook_asks.checked_close(body)
        with self.lock:
            now = time.time()
            reason = None
            if by == "terminal":  # the terminal answered first: an answer not handed out yet is not handed out now
                outbox.terminal_closed(ask_id, body.get("answers"), self)
                # the owner's answer was given up for the terminal's one: the card stays a while, saying so (#1449)
                reason = outbox.terminal_first_reason(ask_id)
            if by == "cancelled":  # the lead cancelled: same for the answer, and the card goes now, not at the next round
                outbox.cancelled_close(ask_id, self)
                self.hook_asks.cancel(ask_id, now)  # not kept as a "terminal answered first" card (#1449)
            else:
                self.hook_asks.close(ask_id, now, abandon_reason=reason)
            self._publish_hook_asks(now)
            if by == "cancelled" and getattr(self, "snap", None):
                self._rebuild_board()
        return {"ok": True}

    def _lead_panes(self):
        """The panes of the projects' current leads, as the board shows them (the caller holds the lock)."""
        projects = (self.board or {}).get("projects") or []
        return {(p.get("lead") or {}).get("pane") for p in projects} - {None}

    def _publish_hook_asks(self, now):
        """Put the live questions into the facts the next board build reads (the caller holds the lock)."""
        registry = getattr(self, "hook_asks", None)  # a Poller built without __init__ has no registry
        if self.facts is not None and registry is not None:
            self.facts["hook_asks"] = registry.live(now)
            self.facts["hook_asks_terminal"] = registry.terminal_closed(now)



def _board_repos(poller):
    """The "owner/name" repositories of the board's projects, as the last Watch pass found them; None before that
    pass, so the CI queue does not mistake "not read yet" for "no repositories" (#570)."""
    with poller.lock:
        if poller.facts is None:
            return None
        github = poller.facts.get("github") or {}
        return sorted(set((github.get("repos") or {}).values()))



def setup_profiling(env=None, state_dir=None):
    if env is None:
        env = os.environ
    profile_secs = env.get("ORCBOARD_PROFILE_SECONDS")
    if not profile_secs:
        return
    if not readonly.ENABLED:
        msg = "ORCBOARD_PROFILE_SECONDS 仅在只读实例生效，已忽略"
        LOG.warning(msg)
        sys.stderr.write(f"server: {msg}\n")
        return
    try:
        secs = float(profile_secs)
        target_dir = state_dir or str(store.state.STATE_PATH.parent)
        perf.init_profile(secs, target_dir)
    except ValueError:
        msg = f"ORCBOARD_PROFILE_SECONDS 不是有效秒数: {profile_secs}"
        LOG.warning(msg)
        sys.stderr.write(f"server: {msg}\n")



def _claim_state_dir():
    """Acquire the state directory lock for writable server instances."""
    if readonly.ENABLED:
        return
    state_dir = store.state.STATE_PATH.parent
    try:
        store.instance_lock.acquire(state_dir)
    except store.instance_lock.Busy as busy:
        for line in store.instance_lock.refusal_lines(busy):
            sys.stderr.write(f"server: {line}\n")
        sys.stderr.flush()
        sys.exit(3)
    except OSError as exc:
        msg = f"无法为数据目录（{state_dir}）加锁（{exc}），照常启动"
        LOG.warning("%s", msg)
        sys.stderr.write(f"server: {msg}\n")
        sys.stderr.flush()


def main():
    setup_profiling()
    if readonly.ENABLED:
        problems = readonly.startup_problems(os.environ)
        if problems:
            for p in problems:
                sys.stderr.write(f"readonly startup: {p}\n")
            sys.exit(2)
    _claim_state_dir()
    print(jobs.timing.start_line(), flush=True)
    try:
        import store.db as store_db
        store_db.open_db()
        store_db.record_run()
    except Exception as e:
        LOG.warning("store.db open/record_run failed: %s", e)
    poller = Poller()
    poller.inferrer = jobs.inferrer.Inferrer(poller)
    poller.start()
    poller.inferrer.start()
    poller.inferrer.briefer.start()
    poller.reply_summarizer.start()
    Watch(poller).start()
    poller.machines.start()  # read-only commands only, so a read-only board runs it too (#2612)
    if not readonly.ENABLED:
        poller.remote_send.start()  # it types on remote panes: a read-only board sends nothing (#2622)
        poller.lead_wake.start()  # wakes leads via outbox: read-only board sends nothing (#247)
        poller.lead_monitor.start()  # Layer-2 cross-model monitor & auto-wake (#250)
        jobs.ui_publish.start_publisher()
    liveness = jobs.liveness.Liveness(poller)
    liveness.start()
    web.handler.Handler.poller = poller
    resource_board = resources.Resources(seen_path=resources.ready_seen_path())
    resource_board.start_background()  # the background check (#702): first 10 minutes after start, then every 2 hours
    web.handler.Handler.resources = resource_board
    web.handler.Handler.ci = ci_queue.CIQueue(lambda: _board_repos(poller), store=store.state.STATE_PATH.parent / "ci-repos.json")
    web.handler.Handler.ci.start()
    web.handler.Handler.usage = jobs.usage.UsageCollector()
    web.handler.Handler.usage.start()
    if not readonly.ENABLED:
        def _save_owner_nudge(data):
            with poller.lock:
                if getattr(poller.tracker, "owner_nudge", None) != data:
                    poller.tracker.owner_nudge = data
                    store.state.save_tracker(poller.tracker)

        act.owner_nudge.OwnerNudgeRunner(
            get_catchup=poller.catchup,
            initial_data=getattr(poller.tracker, "owner_nudge", None),
            save_state=_save_owner_nudge,
        ).start()

        def _save_web_push(data):
            with poller.lock:
                if getattr(poller.tracker, "web_push", None) != data:
                    poller.tracker.web_push = data
                    store.state.save_tracker(poller.tracker)

        act.web_push_runner.WebPushRunner(
            poller.push_inputs,
            initial_data=getattr(poller.tracker, "web_push", None),
            save_state=_save_web_push,
        ).start()
    server = ThreadingHTTPServer((web.access.HOST, web.access.PORT), web.handler.Handler)
    print(f"OrcBoard: http://{web.access.HOST}:{web.access.PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        liveness.stop()
        poller.lead_monitor.stop()
        poller.lead_wake.stop()
        web.events.close_all()

