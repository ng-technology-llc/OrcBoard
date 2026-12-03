"""Slow background collection of facts behind anomalies."""

import json
import logging
import threading
import time

import board
from domain.workers import POLLED
import infer
import jobs.poll
import jobs.timing
import perf

LOG = logging.getLogger("server")

WATCH_SECONDS = 30

POLL_FACTS = ("leads", "lead_questions", "lead_requests", "lead_coord", "screen_dialogs")



class Watch(threading.Thread):
    """Refreshes the slow facts behind anomalies: failing commands, silent agents, headless runs, PRs."""

    def __init__(self, poller):
        super().__init__(name="watch", daemon=True)
        self.poller = poller
        self.watcher = poller.watcher
        self.rounds = 0  # finished collections, for the timing line (#630)
        if poller.inferrer:
            self.watcher.locator = poller.inferrer.locator
            self.watcher.reader = poller.inferrer.reader


    def run(self):
        while True:
            time.sleep(WATCH_SECONDS if self.poller.facts is not None else 5)
            with perf.round("watch"):
                asked = jobs.timing._clock()
                with self.poller.lock:
                    wait_lock = jobs.timing._clock() - asked
                    snap = self.poller.snap
                    projects = json.loads(json.dumps(self.poller.tracker.projects))
                if snap is None:
                    continue
                try:
                    facts = self.watcher.collect(snap, projects, time.time())
                except Exception as e:
                    with self.poller.lock:
                        self.poller.error = infer.redact(f"异常检测失败：{e}")
                    continue
                collected = jobs.timing._clock()
                first = getattr(self.poller, "facts_at", None) is None
                with self.poller.lock:
                    self.poller.tracker.settle(facts.get("stopped", {}))
                    if self.poller.facts is not None:
                        # What the fast poll reads itself stays until its next round brings newer (#620: the board is
                        # now rebuilt from these facts at once, so a lead's dialog or coord files must not drop out; #619:
                        # nor the lead's problems, or their first-seen moments restart).
                        for key in POLL_FACTS:
                            facts[key] = self.poller.facts.get(key, {})
                        if self.poller.facts.get(POLLED):
                            facts[POLLED] = True
                    self.watcher.overlay_latest(facts)
                    self.poller.facts = facts
                    self.poller.facts_at = time.time()
                    self._rebuild()
                self._log_round(asked, wait_lock, collected, first)
                try:
                    import store.db as store_db
                    store_db.backup_if_due()
                except Exception:
                    LOG.exception("backup_if_due failed")


    def _log_round(self, asked, wait_lock, collected, first):
        """The timing lines of a finished collection (#630): every step of the first round and of any slow one."""
        self.rounds += 1
        done = jobs.timing._clock()
        total = done - asked
        if self.rounds == 1 or total > jobs.timing.COLLECT_LOG_SECONDS:
            timing = getattr(self.watcher, "timing", None)
            jobs.timing.log_timing(jobs.timing.collect_line(self.rounds, total, wait_lock, done - collected,
                                                            timing if isinstance(timing, dict) else {}))
        if first:
            jobs.timing.log_timing(f"first collect done after {jobs.timing._secs(time.time() - jobs.poll.PollLoop.started_at)} since start")


    def _rebuild(self):
        """Rebuild the board from the facts just collected; the caller holds the poller's lock (#620).

        The page reads the board, not the facts. Left to the fast poll, the new facts showed only when the poll round
        in flight ended, which on the live board took minutes: every project had no repo and an empty done_log
        although the collection had finished. updated_at stays the poll's, since the agents on the board are still
        the ones that poll last saw. A failure keeps the last board and never ends this thread."""
        poller = self.poller
        if not poller.snap:
            return
        try:
            inf = poller.inferrer
            rb = inf.briefer.get_running_brief() if inf and getattr(inf, "briefer", None) else {}
            poller.board = board.build_board(poller.snap, poller.tracker, time.time(), poller.facts,
                                             running_brief=rb, available_models=poller.cached_models,
                                             machines=jobs.poll.PollLoop.machines_snapshot(poller))
        except Exception:
            LOG.exception("board rebuild after the slow collection failed")

