"""Liveness monitoring, /api/health, and LeadWakeRunner lifecycle tests (#247)."""

from __future__ import annotations

import importlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import act.lead_wake as lead_wake_act
from act import sendlog
import common.beats as beats
import jobs.liveness
import jobs.timing
import store.db as store_db
import store.state
import web.health


class _FakeClock:
    def __init__(self, initial: float = 1000.0):
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class TestLiveness(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.old_state_path = store.state.STATE_PATH
        self.old_send_log = sendlog.SEND_LOG
        self.old_clock = beats._clock

        store_db.close_db()
        state_dir = self.tmp / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store.state.STATE_PATH = state_dir / "state.json"
        sendlog.SEND_LOG = state_dir / "sends.jsonl"
        store_db.open_db()

        self.clock = _FakeClock(1000.0)
        beats._clock = self.clock
        beats.reset()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        beats._clock = self.old_clock
        beats.reset()
        store_db.close_db()
        store.state.STATE_PATH = self.old_state_path
        sendlog.SEND_LOG = self.old_send_log
        self._tmpdir.cleanup()

    def test_lead_wake_registered_in_beats_and_health_payload(self):
        self.assertIn("lead-wake", beats.KNOWN_THREADS)
        self.assertIn("lead-wake", beats.THREAD_LIMITS)
        self.assertEqual(beats.THREAD_LIMITS["lead-wake"]["step"], 300.0)
        self.assertEqual(beats.THREAD_LIMITS["lead-wake"]["between_rounds"], 120.0)

        poller = mock.Mock()
        poller.lock = beats.TrackedLock()
        payload = web.health.health_payload(poller)
        self.assertTrue(payload["ok"])
        self.assertIn("lead-wake", payload["threads"])
        lw = payload["threads"]["lead-wake"]
        self.assertEqual(
            set(lw.keys()),
            {"state", "step", "step_seconds", "since_round_end_seconds", "limit_seconds"},
        )
        self.assertEqual(lw["state"], "waiting")

    def test_liveness_detects_lead_wake_stall_and_recovery(self):
        poller = mock.Mock()
        poller.lock = beats.TrackedLock()
        live = jobs.liveness.Liveness(poller, interval=5.0)
        logs = []

        beats.begin("lead-wake", step="github")
        self.clock.advance(305.0)

        with mock.patch.object(jobs.timing, "log_timing", side_effect=logs.append):
            live.check_once()

        self.assertTrue(any("stall lead-wake" in line and "step=github" in line for line in logs), logs)
        unhealthy = web.health.health_payload(poller)
        self.assertFalse(unhealthy["ok"])
        self.assertEqual(unhealthy["threads"]["lead-wake"]["state"], "stalled")

        beats.end("lead-wake")
        self.clock.advance(5.0)
        logs.clear()
        with mock.patch.object(jobs.timing, "log_timing", side_effect=logs.append):
            live.check_once()

        self.assertTrue(any("stall over lead-wake" in line for line in logs), logs)
        recovered = web.health.health_payload(poller)
        self.assertTrue(recovered["ok"])
        self.assertEqual(recovered["threads"]["lead-wake"]["state"], "waiting")

    def test_liveness_reports_poller_lock_held_over_limit_once(self):
        poller = mock.Mock()
        poller.lock = beats.TrackedLock()
        live = jobs.liveness.Liveness(poller, interval=5.0)
        logs = []

        poller.lock.acquire()
        try:
            self.clock.advance(beats.LOCK_HELD_LIMIT + 10.0)
            with mock.patch.object(jobs.timing, "log_timing", side_effect=logs.append):
                live.check_once()
                live.check_once()
        finally:
            poller.lock.release()

        held_logs = [line for line in logs if line.startswith("lock held by ")]
        self.assertEqual(len(held_logs), 1, logs)

    def test_lead_wake_runner_thread_lifecycle_and_clean_stop(self):
        scanned = threading.Event()

        def fake_snapshot():
            scanned.set()
            return {"agents": [], "panes": [], "workspaces": []}

        runner = lead_wake_act.LeadWakeRunner(
            use_events=False,
            interval=5.0,
            snapshot_fn=fake_snapshot,
            projects_provider=lambda _s, _p: [],
        )
        runner.start()
        try:
            self.assertTrue(scanned.wait(timeout=3.0))
        finally:
            runner.stop()
            runner.join(timeout=3.0)
        self.assertFalse(runner.is_alive())
        payload = web.health.health_payload(None)
        self.assertTrue(payload["ok"])
        self.assertIn(payload["threads"]["lead-wake"]["state"], ("ok", "waiting"))

    # -- 领队监控线程（#250）：登进看门表，/api/health 里有它，起得来、停得下 --------------------------

    def test_lead_monitor_registered_in_beats_and_health_payload(self):
        self.assertIn("lead-monitor", beats.KNOWN_THREADS)
        limits = beats.THREAD_LIMITS.get("lead-monitor") or {}
        for key in ("step", "between_rounds"):
            value = limits.get(key)
            self.assertTrue(isinstance(value, (int, float)) and value > 0, f"lead-monitor 的 {key} 上限没定：{limits}")

        poller = mock.Mock()
        poller.lock = beats.TrackedLock()
        payload = web.health.health_payload(poller)
        self.assertTrue(payload["ok"])
        self.assertIn("lead-monitor", payload["threads"])
        self.assertEqual(payload["threads"]["lead-monitor"]["state"], "waiting")

    def test_lead_monitor_thread_runs_rounds_and_stops_cleanly(self):
        try:
            lead_monitor = importlib.import_module("act.lead_monitor")
        except ModuleNotFoundError as exc:
            if exc.name != "act.lead_monitor":
                raise
            self.fail("act/lead_monitor.py 还没有：领队监控线程没做")
        rounds = threading.Event()

        def projects():
            rounds.set()
            return []

        monitor = lead_monitor.LeadMonitor(
            projects_fn=projects, available_models_fn=lambda: [], state_dir=self.tmp / "monitor", interval=5.0)
        monitor.start()
        try:
            self.assertTrue(rounds.wait(timeout=30.0), "领队监控线程起来以后没跑一轮")
        finally:
            monitor.stop()
            monitor.join(timeout=30.0)
        self.assertFalse(monitor.is_alive(), "领队监控线程停不下来")
        payload = web.health.health_payload(None)
        self.assertTrue(payload["ok"])
        self.assertIn(payload["threads"]["lead-monitor"]["state"], ("ok", "waiting"))


if __name__ == "__main__":
    unittest.main()
