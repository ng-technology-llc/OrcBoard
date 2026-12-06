"""Single-backend lead waking, watchdog guard passes, and outage catch-up tests (#247)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import act.lead_wake as lead_wake_act
from act import owner_nudge, sendlog, web_push_runner
import auto_notify
import collect.relays
import domain.anomalies as anomalies
import domain.lead_wake as domain_lead_wake
import lead_health
from orc.base import _hc, _herdr, github
from orc.base.terminal import TerminalError, TerminalEvent
import readonly
import store.db as store_db
import store.state
import watcher as watcher_mod


# `_make_runner(pid_alive=_DEFAULT_PROBE)` leaves `pid_alive_fn` out, so the runner uses its default probe.
_DEFAULT_PROBE = object()


class _DummyPoller:
    def __init__(self, snap=None):
        import threading

        self.lock = threading.Lock()
        self.snap = snap or {}

    def _held_state(self):
        return {"idle_since": {}}


def _gh_ok(payload) -> github.Result:
    return github.Result(
        argv=(),
        returncode=0,
        stdout=json.dumps(payload, ensure_ascii=False),
        stderr="",
        kind=None,
    )


class TestLeadWake(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.old_state_path = store.state.STATE_PATH
        self.old_send_log = sendlog.SEND_LOG
        self.old_readonly = readonly.ENABLED

        store_db.close_db()
        state_dir = self.tmp / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store.state.STATE_PATH = state_dir / "state.json"
        sendlog.SEND_LOG = state_dir / "sends.jsonl"
        readonly.ENABLED = False
        store_db.open_db()

        self.repo_dir = self.tmp / "repo-alpha"
        self.coord_dir = self.repo_dir / ".scratch" / "coord"
        self.coord_dir.mkdir(parents=True)
        (self.coord_dir / "lead-wake.json").write_text('{"enabled": true}\n', encoding="utf-8")

        self.addCleanup(self._cleanup)

    def _cleanup(self):
        store_db.close_db()
        readonly.ENABLED = self.old_readonly
        store.state.STATE_PATH = self.old_state_path
        sendlog.SEND_LOG = self.old_send_log
        self._tmpdir.cleanup()

    def _project_ctx(self, *, lead_pane="t1", extra_agents=()):
        agents = [
            {
                "pane_id": lead_pane,
                "name": "lead-alpha",
                "agent_status": "idle",
                "workspace": "alpha",
                "path": str(self.repo_dir),
                "backend": "hc",
            },
            *[dict(a) for a in extra_agents],
        ]
        return agents, [
            {
                "project_key": "alpha",
                "checkout": self.repo_dir,
                "coord_dir": self.coord_dir,
                "coord_dirs": [self.coord_dir],
                "prefix": "alp",
                "repo": "example-org/alpha",
                "agents": agents,
                "lead_pane": lead_pane,
            }
        ]

    def _make_runner(self, *, snap_state, sent_list, gh_recent=None, gh_call=None, read_screen=None,
                     run_cmd=None, pid_alive=None, load_reader=None, sync_home=None,
                     ntfy_calls=None, push_calls=None, events_fn=None, env=None, snapshot_fn=None):
        def _send_now(raw, now=None, poller=None, reader=None):
            sent_list.append(dict(raw))
            return {"id": f"lw-{len(sent_list)}", "status": "delivered", **raw}

        def _default_recent(**_kwargs):
            return github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag=None, body="", data=None, items=()
            )

        def _default_call(argv, **_kwargs):
            return github.Result(argv=tuple(argv), returncode=0, stdout="{}", stderr="", kind=None)

        def _default_cmd(argv, **_kwargs):
            if "remote" in argv:
                return 0, "https://example.com/example-org/alpha.git", ""
            if "rev-parse" in argv:
                return 1, "", ""
            return 0, "", ""

        probe_kwargs = {} if pid_alive is _DEFAULT_PROBE else {"pid_alive_fn": pid_alive or (lambda _pid: False)}
        return lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=snapshot_fn or (lambda: {"agents": list(snap_state["agents"]), "panes": [], "workspaces": []}),
            events_fn=events_fn,
            read_screen_fn=read_screen or (lambda _pane: ""),
            github_recent_fn=gh_recent or _default_recent,
            github_call_fn=gh_call or _default_call,
            send_now_fn=_send_now,
            send_ntfy_fn=(lambda t, b: (ntfy_calls.append((t, b)) or True)) if ntfy_calls is not None else None,
            send_push_fn=(lambda t, b: (push_calls.append((t, b)) or {"sent": 1, "total": 1})) if push_calls is not None else None,
            **probe_kwargs,
            run_cmd_fn=run_cmd or _default_cmd,
            load_reader=load_reader,
            load_alert_enabled_fn=lambda: load_reader is not None,
            sync_home=sync_home or (self.tmp / "missing-ng-skill-sync"),
            roles_script_fn=lambda _d: self.tmp / "roles.py",
            projects_provider=lambda snap, _p: [{
                "project_key": "alpha",
                "checkout": self.repo_dir,
                "coord_dir": self.coord_dir,
                "coord_dirs": [self.coord_dir],
                "prefix": "alp",
                "repo": "example-org/alpha",
                "agents": snap["agents"],
                "lead_pane": "t1",
            }],
            env=env or {"ORCBOARD_LEAD_WAKE": "1"},
        )

    def test_signal1_blocked_error_exit_ephemeral_and_handover_suppression(self):
        (self.coord_dir / "relay-12.json").write_text(
            json.dumps({"issue": 12, "step": "waiting_implementer"}), encoding="utf-8"
        )
        agents, _ = self._project_ctx()
        snap_state = {"agents": agents}
        sent = []
        runner = self._make_runner(snap_state=snap_state, sent_list=sent)

        # Blocked, error, and unexpected exit wake immediately
        runner.push_event(TerminalEvent(type="status", ref="t2", project="alpha",
                                        name="alp-x12", status="blocked", changed_at=100.0))
        runner.push_event(TerminalEvent(type="exit", ref="t3", project="alpha",
                                        name="alp-c12", state="finished", exit_code=1, reason="signal", changed_at=101.0))
        # Ephemeral probe & normal zero exit without waiting relay must NOT wake
        runner.push_event(TerminalEvent(type="exit", ref="t4", project="alpha",
                                        name="probe-99", labels={"ephemeral": "1"},
                                        state="finished", exit_code=1, reason="killed", changed_at=102.0))
        runner.push_event(TerminalEvent(type="exit", ref="t5", project="alpha",
                                        name="alp-x99", state="finished", exit_code=0, reason="exited", changed_at=103.0))

        runner.run_once(now=110.0)
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(s["kind"] == "lead_wake" for s in sent))
        self.assertIn("卡在阻塞状态", sent[0]["text"])
        self.assertIn("未预期退出", sent[1]["text"])

        # Handover suppression suppresses unexpected exit, respects end & TTL expiry
        lead_wake_act.begin_handover_suppression("alpha", ttl_seconds=60.0, reason="handover", now=200.0)
        self.assertTrue(lead_wake_act.is_handover_suppressed("alpha", now=220.0))
        runner.push_event(TerminalEvent(type="exit", ref="t6", project="alpha",
                                        name="alp-c12", state="finished", exit_code=1, reason="killed", changed_at=210.0))
        runner.run_once(now=220.0)
        self.assertEqual(len(sent), 2)  # suppressed

        # After TTL expiration, unexpected exit resumes waking
        runner.push_event(TerminalEvent(type="exit", ref="t7", project="alpha",
                                        name="alp-c12", state="finished", exit_code=1, reason="killed", changed_at=270.0))
        runner.run_once(now=270.0)
        self.assertEqual(len(sent), 3)

        # Explicit end_handover_suppression lifts active suppression
        lead_wake_act.begin_handover_suppression("alpha", ttl_seconds=300.0, now=300.0)
        self.assertTrue(lead_wake_act.is_handover_suppressed("alpha", now=310.0))
        lead_wake_act.end_handover_suppression("alpha")
        self.assertFalse(lead_wake_act.is_handover_suppressed("alpha", now=310.0))

    def test_signal2_working_60m_stall_wakes_once_without_screen_read_and_dedups(self):
        worker = {
            "pane_id": "t2",
            "name": "alp-x7",
            "agent": "claude",
            "agent_status": "working",
            "completion_seq": 1,
            "workspace": "alpha",
            "path": str(self.repo_dir),
            "backend": "hc",
        }
        agents, _ = self._project_ctx(extra_agents=[worker])
        snap_state = {"agents": agents}
        sent = []
        screen_reads = []

        def fake_read(pane):
            screen_reads.append(pane)
            return "$ "

        runner = self._make_runner(snap_state=snap_state, sent_list=sent, read_screen=fake_read)

        runner.run_once(now=1000.0)
        runner.run_once(now=4540.0)  # 59m
        self.assertEqual(screen_reads, [])
        self.assertEqual(sent, [])

        # At >= 60m with status/turn unchanged, wakes once directly without reading screen
        runner.run_once(now=4601.0)
        self.assertEqual(screen_reads, [])
        self.assertEqual(len(sent), 1)
        self.assertIn("alp-x7", sent[0]["text"])
        self.assertIn("60 分钟无变化", sent[0]["text"])
        self.assertNotIn("读屏", sent[0]["text"])

        # Subsequent rounds (even across runner restart) in same stall interval do not double-wake
        runner.run_once(now=4960.0)
        runner.run_once(now=8200.0)
        self.assertEqual(screen_reads, [])
        self.assertEqual(len(sent), 1)

        sent_restarted = []
        runner_restarted = self._make_runner(
            snap_state=snap_state, sent_list=sent_restarted, read_screen=fake_read
        )
        runner_restarted.run_once(now=8500.0)
        self.assertEqual(screen_reads, [])
        self.assertEqual(sent_restarted, [])

        # Advancing turn starts a new interval; unchanged for another 60m wakes once again
        snap_state["agents"][1]["completion_seq"] = 2
        runner_restarted.run_once(now=9000.0)
        runner_restarted.run_once(now=12540.0)  # 59m
        self.assertEqual(sent_restarted, [])
        runner_restarted.run_once(now=12601.0)  # 60m1s
        self.assertEqual(len(sent_restarted), 1)
        runner_restarted.run_once(now=13000.0)
        self.assertEqual(len(sent_restarted), 1)
        self.assertEqual(screen_reads, [])

    def test_signal2_working_status_turn_or_event_change_resets_stall_timer(self):
        agents, _ = self._project_ctx(
            extra_agents=[
                {
                    "pane_id": "t2",
                    "name": "alp-x7",
                    "agent_status": "working",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
                {
                    "pane_id": "t3",
                    "name": "alp-x8",
                    "agent_status": "working",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
                {
                    "pane_id": "t4",
                    "name": "alp-x9",
                    "agent_status": "working",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
            ]
        )
        snap_state = {"agents": agents}
        sent = []
        screen_reads = []

        def track_read(pane):
            status = next((a["agent_status"] for a in snap_state["agents"] if a["pane_id"] == pane), None)
            screen_reads.append((pane, status))
            return ""

        runner = self._make_runner(
            snap_state=snap_state,
            sent_list=sent,
            read_screen=track_read,
        )

        # Baseline at t=1000
        runner.run_once(now=1000.0)

        # At t=4000 (50m): alp-x7 turn changes 1 -> 2; alp-x8 switches working -> idle -> working;
        # alp-x9 receives only non-status/non-turn events (labels, created)
        snap_state["agents"][1]["turn"] = 2
        snap_state["agents"][2]["agent_status"] = "idle"
        runner.push_event(TerminalEvent(type="labels", ref="t4", project="alpha", name="alp-x9", changed_at=4000.0))
        runner.push_event(TerminalEvent(type="created", ref="t4", project="alpha", name="alp-x9"))
        runner.run_once(now=4000.0)

        snap_state["agents"][2]["agent_status"] = "working"
        runner.run_once(now=4060.0)

        # At t=4601 (60m1s since 1000): ONLY unchanged alp-x9 wakes; alp-x7 and alp-x8 stay silent
        runner.run_once(now=4601.0)
        self.assertEqual([s["text"] for s in sent if "alp-x9" in s["text"]], [sent[0]["text"]])
        self.assertEqual(len(sent), 1)

        # At t=7540 (59m since t=4000): alp-x7 and alp-x8 still stay silent
        runner.run_once(now=7540.0)
        self.assertEqual(len(sent), 1)

        # At t=7601 (60m1s since t=4000): alp-x7 wakes once; alp-x8 still < 60m since 4060
        runner.run_once(now=7601.0)
        self.assertEqual(len(sent), 2)
        self.assertIn("alp-x7", sent[1]["text"])

        # At t=7661 (60m1s since t=4060): alp-x8 wakes once; alp-x7 & alp-x9 do not repeat
        runner.run_once(now=7661.0)
        self.assertEqual(len(sent), 3)
        self.assertIn("alp-x8", sent[2]["text"])

        # Transient turn/status event between identical snapshots also resets timer
        sent.clear()
        runner.push_event(
            TerminalEvent(type="turn", ref="t2", project="alpha", name="alp-x7", turn=3, changed_at=7700.0)
        )
        snap_state["agents"][1]["turn"] = 3
        runner.run_once(now=7710.0)
        # Another transient status toggle back to working at t=11000 resets timer before 60m
        runner.push_event(
            TerminalEvent(type="status", ref="t2", project="alpha", name="alp-x7", status="working", changed_at=11000.0)
        )
        runner.run_once(now=11010.0)
        runner.run_once(now=11500.0)  # > 60m since 7710, only ~8m since 11010
        self.assertEqual(sent, [])
        self.assertFalse(any(st == "working" for _p, st in screen_reads), screen_reads)

        # Direct domain check: turn None -> 1 counts as change, transient 1 -> None -> 1 does not reset
        tracker, alerts = domain_lead_wake.update_working_tracker(
            None,
            [{"pane_id": "p1", "name": "alp-x10", "agent_status": "working"}],
            prefix="alp",
            project_key="alpha",
            now=1000.0,
        )
        self.assertEqual(alerts, [])
        tracker, alerts = domain_lead_wake.update_working_tracker(
            tracker,
            [{"pane_id": "p1", "name": "alp-x10", "agent_status": "working", "turn": 1}],
            prefix="alp",
            project_key="alpha",
            now=4000.0,
        )
        self.assertEqual(alerts, [])
        tracker, alerts = domain_lead_wake.update_working_tracker(
            tracker,
            [{"pane_id": "p1", "name": "alp-x10", "agent_status": "working"}],
            prefix="alp",
            project_key="alpha",
            now=5000.0,
        )
        self.assertEqual(alerts, [])
        tracker, alerts = domain_lead_wake.update_working_tracker(
            tracker,
            [{"pane_id": "p1", "name": "alp-x10", "agent_status": "working", "turn": 1}],
            prefix="alp",
            project_key="alpha",
            now=7601.0,
        )
        self.assertEqual(len(alerts), 1)
        tracker, alerts = domain_lead_wake.update_working_tracker(
            tracker,
            [{"pane_id": "p1", "name": "alp-x10", "agent_status": "working", "turn": 1}],
            prefix="alp",
            project_key="alpha",
            now=8000.0,
        )
        self.assertEqual(alerts, [])

    def test_signal3_woken_red_markers_and_merge_batch_window(self):
        agents, _ = self._project_ctx()
        snap_state = {"agents": agents}
        sent = []
        runner = self._make_runner(snap_state=snap_state, sent_list=sent)

        # First round establishes baseline without waking on historical state
        (self.coord_dir / "relay-5.json").write_text(
            json.dumps({"issue": 5, "step": "merged", "merged_sha": "1111111111111111111111111111111111111111"}),
            encoding="utf-8",
        )
        runner.run_once(now=1000.0)
        self.assertEqual(sent, [])

        # Two merged relays within 5s batch window coalesce and flush after deadline
        (self.coord_dir / "relay-6.json").write_text(
            json.dumps({"issue": 6, "step": "merged", "merged_sha": "2222222222222222222222222222222222222222"}),
            encoding="utf-8",
        )
        runner.run_once(now=1010.0)
        self.assertEqual(sent, [])  # batching inside 5s window

        (self.coord_dir / "relay-7.json").write_text(
            json.dumps({"issue": 7, "step": "merged", "merged_sha": "3333333333333333333333333333333333333333"}),
            encoding="utf-8",
        )
        runner.run_once(now=1012.0)
        self.assertEqual(sent, [])  # still within 5s of first event at 1010

        runner.run_once(now=1016.0)
        self.assertEqual(len(sent), 1)
        self.assertIn("#6", sent[0]["text"])
        self.assertIn("#7", sent[0]["text"])

        # Relay woken + red marker trigger immediate wakes
        (self.coord_dir / "relay-8.json").write_text(
            json.dumps({
                "issue": 8,
                "step": "woken",
                "stage_times": {"wakes": [{"reason": "blocked", "woken_at": "2026-01-01T00:00:00Z"}]},
            }),
            encoding="utf-8",
        )
        (self.coord_dir / "relay-8.log").write_text("WAKE EMITTED: wake: blocked missing decision\n", encoding="utf-8")
        (self.coord_dir / "main-red").write_text("main 检查红了 2026-01-01\nRun URL: https://example.com/1\n", encoding="utf-8")
        runner.run_once(now=1020.0)
        self.assertEqual(len(sent), 3)
        self.assertTrue(any("#8" in s["text"] and "blocked" in s["text"] for s in sent))
        self.assertTrue(any("main-red" in s["text"] for s in sent))

    def test_signal4_github_conditional_read_replaces_wait_new(self):
        agents, _ = self._project_ctx()
        snap_state = {"agents": agents}
        sent = []
        recent_calls = []
        mode = {"step": 0}

        def fake_recent(**kwargs):
            recent_calls.append(kwargs)
            if mode["step"] == 0:
                return github.ConditionalResult(
                    status=200, not_modified=False, from_cache=False, etag='"v1"', body="[]", data=[],
                    items=({"number": 10, "title": "Old issue", "labels": [], "updated_at": "2026-01-01T00:00:00Z"},),
                )
            if mode["step"] == 1:
                return github.ConditionalResult(
                    status=304, not_modified=True, from_cache=True, etag='"v1"', body="", data=None, items=()
                )
            return github.ConditionalResult(
                status=200, not_modified=False, from_cache=False, etag='"v2"', body="[]", data=[],
                items=(
                    {"number": 10, "title": "Old issue", "labels": [{"name": "ready-for-agent"}], "updated_at": "2026-01-01T00:05:00Z"},
                    {"number": 11, "title": "Brand new", "labels": [{"name": "bug"}], "updated_at": "2026-01-01T00:06:00Z"},
                ),
            )

        runner = self._make_runner(snap_state=snap_state, sent_list=sent, gh_recent=fake_recent)

        runner.run_once(now=100.0)
        self.assertEqual(sent, [])  # baseline open issues quiet

        mode["step"] = 1
        runner.run_once(now=120.0)
        self.assertEqual(sent, [])  # 304 not_modified quiet

        mode["step"] = 2
        runner.run_once(now=140.0)
        self.assertEqual(len(sent), 2)
        self.assertTrue(any("#10" in s["text"] and "ready-for-agent" in s["text"] for s in sent))
        self.assertTrue(any("#11" in s["text"] and "Brand new" in s["text"] for s in sent))
        # Constant query params (no varying since) so ETag 304 works
        self.assertTrue(all("since" not in c for c in recent_calls))

    def test_watch_lock_transition_safety_and_stale_lock(self):
        agents, _ = self._project_ctx()
        snap_state = {"agents": agents}
        sent = []

        # Alive watch.py PID suppresses wakes cleanly
        (self.coord_dir / "watch.lock").write_text("99999\n", encoding="utf-8")
        runner_suppressed = self._make_runner(
            snap_state=snap_state, sent_list=sent, pid_alive=lambda pid: pid == 99999
        )
        runner_suppressed.push_event(
            TerminalEvent(type="status", ref="t2", project="alpha", name="alp-x1", status="blocked", changed_at=10.0)
        )
        runner_suppressed.run_once(now=20.0)
        self.assertEqual(sent, [])

        # Stale watch.lock (dead PID) lets single-backend wake proceed
        runner_active = self._make_runner(
            snap_state=snap_state, sent_list=sent, pid_alive=lambda _pid: False
        )
        runner_active.push_event(
            TerminalEvent(type="status", ref="t2", project="alpha", name="alp-x1", status="blocked", changed_at=30.0)
        )
        runner_active.run_once(now=40.0)
        self.assertEqual(len(sent), 1)

    def test_watchdog_running_status_across_watcher_anomalies_lead_health_auto_notify(self):
        store_db.lead_wake_heartbeat_set(1000.0)
        w = watcher_mod.Watcher()
        with mock.patch.object(w, "_watch_procs_now", return_value=(None, False)):
            found = w._watchdogs({str(self.repo_dir): "alpha"}, now=1010.0)

        self.assertTrue(found["alpha"]["running"])
        self.assertTrue(found["alpha"]["single_backend"])
        self.assertNotIn("unknown", found["alpha"])

        view = anomalies.watchdog_view(found["alpha"], now=1010.0, has_live_work=True)
        self.assertEqual(view["state"], "running")
        self.assertEqual(set(view.keys()), {"state", "last_scan_at", "reported", "has_live_work"})

        lh = lead_health.health(
            seat={"present": True, "pane": "t1", "session": "s1"},
            panes={"t1": "s1"},
            questions={},
            requests=None,
            handoff={},
            now=1010.0,
            watchdog=found["alpha"],
            relays_stopped=[],
            open_asks=0,
            context_used=None,
            chat_at=None,
        )
        self.assertEqual(lh["watchdog"]["state"], "running")
        self.assertEqual(lh["problems"], [])

        lh_sb = lead_health.health(
            seat={"present": True, "pane": "t1", "session": "s1"},
            panes={"t1": "s1"},
            questions={},
            requests=None,
            handoff={},
            now=1010.0,
            watchdog={"state": "stopped", "has_live_work": True, "single_backend": True},
            relays_stopped=[],
            open_asks=0,
            context_used=None,
            chat_at=None,
        )
        self.assertEqual(lh_sb["watchdog"]["state"], "running")
        self.assertEqual(lh_sb["problems"], [])

        proj = {"id": "alpha", "lead": {"name": "lead-alpha", "health": lh}, "watchdog": view}
        self.assertEqual(auto_notify.problems_of(proj), [])
        self.assertEqual(auto_notify.held_of(proj), [])
        # Also if stale stopped snapshot flagged single_backend, no false watchdog alarm:
        proj_sb = {
            "id": "alpha",
            "lead": {"name": "lead-alpha", "health": lh},
            "watchdog": {"state": "stopped", "has_live_work": True, "single_backend": True},
        }
        self.assertEqual(auto_notify.problems_of(proj_sb), [])
        self.assertEqual(auto_notify.held_of(proj_sb), [])

    def test_migrated_passes_holds_relay_restart_unhandled_unsure_load_bg_gate(self):
        # Holds: release expired time hold, keep open issue hold
        (self.coord_dir / "holds.json").write_text(
            json.dumps({
                "10": {"until": "2026-01-01T00:00:00Z", "reason": "window elapsed"},
                "11": {"until_merged": [99], "reason": "wait #99"},
            }),
            encoding="utf-8",
        )
        # Dead relay #20 twice -> relay-restart invoked via roles_script_fn, capped at 2/hr
        (self.coord_dir / "relay-20.json").write_text(
            json.dumps({"issue": 20, "step": "waiting_implementer", "pid": 424242}),
            encoding="utf-8",
        )
        (self.coord_dir / "relay-20.log").write_text("last line ok\n", encoding="utf-8")
        # 10-min unhandled wake on #21 (alive relay, lead hasn't answered, not #250 woken)
        (self.coord_dir / "relay-21.json").write_text(
            json.dumps({
                "issue": 21,
                "step": "waiting_review",
                "pid": 515151,
                "pr": 210,
                "stage_times": {"wakes": [{"reason": "review-failed", "woken_at": "1970-01-01T00:00:00Z"}]},
            }),
            encoding="utf-8",
        )
        # Another 10-min unhandled wake on #22, already woken by #250 -> conflict avoided!
        (self.coord_dir / "relay-22.json").write_text(
            json.dumps({
                "issue": 22,
                "step": "waiting_review",
                "pid": 525252,
                "pr": 220,
                "stage_times": {"wakes": [{"reason": "blocked", "woken_at": "1970-01-01T00:00:00Z"}]},
            }),
            encoding="utf-8",
        )
        # unsure-summary > 10
        (self.coord_dir / "unsure-summary.json").write_text(
            json.dumps({"count": 12, "dirs": ["a", "b"], "line": "unsure-summary: 已关单 12 个"}),
            encoding="utf-8",
        )
        # Synthetic roles.py script file (exists check)
        (self.tmp / "roles.py").write_text("# stub\n", encoding="utf-8")
        # Synthetic ~/.ng-skill-sync dir
        sync_home = self.tmp / "ng-skill-sync"
        sync_home.mkdir()
        sha_main = "a" * 40
        sha_old = "b" * 40
        (sync_home / "sources.json").write_text(
            json.dumps({
                "sources": {
                    "s1": {
                        "local": str(self.repo_dir),
                        "delivered_commit": sha_old,
                        "failed": {"commit": sha_main, "reason": "smoke fail", "log": "/tmp/gate.log"},
                    }
                }
            }),
            encoding="utf-8",
        )
        (sync_home / "full-gate.json").write_text(
            json.dumps({
                "current": {"commit": sha_main, "state": "failed", "reason": "unit fail", "log": "/tmp/full.log",
                            "layers": [{"result": "failed"}]}
            }),
            encoding="utf-8",
        )
        (sync_home / "verified.json").write_text("{}", encoding="utf-8")

        agents, _ = self._project_ctx()
        snap_state = {"agents": agents}
        sent = []
        cmd_calls = []

        def fake_cmd(argv, **_kwargs):
            cmd_calls.append(argv)
            if "relay-restart" in argv:
                return 0, "restarted", ""
            if "rev-parse" in argv:
                return 0, sha_main, ""
            if "cat-file" in argv:
                return 0, "", ""
            if "merge-base" in argv:
                return 0, "", ""
            if "log" in argv:
                return 0, "1000", ""
            return 0, "", ""

        def fake_gh(argv, **_kwargs):
            if argv[0] == "issue":
                num = argv[2]
                if num in ("21", "22"):
                    return _gh_ok({"state": "OPEN", "comments": []})
                return _gh_ok({"state": "OPEN", "comments": []})
            if argv[0] == "pr":
                return _gh_ok({
                    "headRefOid": "deadbeef" * 5,
                    "comments": [{"id": "c1", "body": "REVIEW FAIL syntax\ndetails", "createdAt": "2026-01-01T00:00:00Z"}],
                })
            return _gh_ok({})

        def fake_load():
            return (45.0, 45.0), 10.0, (lambda: (2, 4.0)), (lambda: ["pid 1 90.0% test"])

        runner = self._make_runner(
            snap_state=snap_state,
            sent_list=sent,
            gh_call=fake_gh,
            run_cmd=fake_cmd,
            pid_alive=lambda pid: pid in (515151, 525252),
            load_reader=fake_load,
            sync_home=sync_home,
        )

        # Record a #250 20-min wait wake for issue 22 to verify conflict avoidance
        lead_wake_act.send_lead_wake(
            "alpha", "t1", "wait #22", dedup_key="wait:alpha:22", kind="wait_20m", issue=22, now=1767226000.0,
            send_now_fn=lambda raw, **_kw: {"id": "w22", "status": "delivered", **raw},
        )
        self.assertTrue(lead_wake_act.was_woken("", project="alpha", issue=22, within_seconds=600.0, now=1767226200.0))

        # Round 1 (baseline + first dead sight of relay #20)
        now1 = 1767226200.0
        runner.run_once(now=now1)
        # Holds #10 released
        remaining_holds = json.loads((self.coord_dir / "holds.json").read_text(encoding="utf-8"))
        self.assertNotIn("10", remaining_holds)
        self.assertIn("11", remaining_holds)
        self.assertTrue(any("挂起条件已满足" in s["text"] for s in sent))
        # Unhandled #21 woken, #22 suppressed by wait:alpha:22
        self.assertTrue(any("relay-21" in s["text"] and "REVIEW FAIL" in s["text"] for s in sent))
        self.assertFalse(any("relay-22" in s["text"] for s in sent))
        # Unsure, load alert, full-gate, project-gate emitted once
        self.assertTrue(any("清理积压提醒" in s["text"] for s in sent))
        self.assertTrue(any("本机负载过高" in s["text"] for s in sent))
        self.assertTrue(any("full-gate:" in s["text"] for s in sent))
        self.assertTrue(any("project-gate:" in s["text"] for s in sent))
        # Relay #20 was NOT restarted on first dead sight
        self.assertFalse(any("relay-restart" in c for c in cmd_calls))

        # Round 2 (< 300s must NOT restart yet; >= 300s triggers first restart via roles.py!)
        sent.clear()
        runner.run_once(now=now1 + 30.0)
        runner.run_once(now=now1 + 299.0)
        self.assertEqual([c for c in cmd_calls if "relay-restart" in c], [])
        runner.run_once(now=now1 + 300.0)
        restart_cmds = [c for c in cmd_calls if "relay-restart" in c]
        self.assertEqual(len(restart_cmds), 1)
        self.assertIn(str(self.tmp / "roles.py"), restart_cmds[0])
        self.assertEqual(sent, [])  # non-load/unhandled alerts deduped!

        # 2nd restart after >= 300s hits AUTO_RESTART_LIMIT=2 -> 3rd streak after >= 300s wakes lead!
        cmd_calls.clear()
        runner.run_once(now=now1 + 330.0)  # 1st dead sight of round 2
        runner.run_once(now=now1 + 630.0)  # 2nd restart
        runner.run_once(now=now1 + 660.0)  # 1st dead sight after 2nd
        runner.run_once(now=now1 + 960.0)  # hits 2/hour limit -> alert!
        self.assertEqual(len([c for c in cmd_calls if "relay-restart" in c]), 1)
        self.assertTrue(any("relay 已停，自动重启 2 次仍停" in s["text"] for s in sent))

    def test_dual_world_herdr_fallback_and_reconnect_reconciliation(self):
        herdr_worker = {
            "pane_id": "w1:p2",
            "name": "alp-x4",
            "agent_status": "working",
            "completion_seq": 1,
            "workspace": "alpha",
            "path": str(self.repo_dir),
            "backend": "herdr",
        }
        agents, _ = self._project_ctx(extra_agents=[herdr_worker])
        snap_state = {"agents": agents}
        sent = []
        runner = self._make_runner(snap_state=snap_state, sent_list=sent)

        runner.run_once(now=100.0)
        self.assertEqual(sent, [])

        # herdr pane transitions to blocked without events() support -> caught via diff_snapshot_alerts!
        snap_state["agents"][1]["agent_status"] = "blocked"
        runner.run_once(now=110.0)
        self.assertEqual(len(sent), 1)
        self.assertIn("alp-x4", sent[0]["text"])

    def test_outage_over_5min_catchup_ntfy_and_web_push_once(self):
        # Live instance check & 404/410 subscription removal in web_push_runner.broadcast_push
        live_root = Path("~/.local/state/orcboard").expanduser().resolve()
        self.assertFalse(
            owner_nudge.send_urgent_ntfy("t", "b", detect_kind=lambda: "copy")
        )
        removed = []

        class _Subs:
            def all(self):
                return [
                    {"device": "d1", "endpoint": "https://example.com/1", "p256dh": "k1", "auth": "a1"},
                    {"device": "d2", "endpoint": "https://example.com/2", "p256dh": "k2", "auth": "a2"},
                ]

            def remove(self, ep):
                removed.append(ep)

        push_res = web_push_runner.send_urgent_push(
            "title",
            "body",
            detect_kind=lambda: "live",
            public_key=lambda: "PUB",
            subs=_Subs(),
            send=lambda sub, _p: {"status": 410, "gone": True} if sub["endpoint"].endswith("/1") else {"status": 201},
        )
        self.assertEqual(push_res["sent"], 1)
        self.assertEqual(push_res["removed"], 1)
        self.assertEqual(removed, ["https://example.com/1"])
        self.assertTrue(live_root.is_absolute())

        # Outage > 5min triggers ONE catch-up phone push when catch-up produces wakes
        store_db.lead_wake_heartbeat_set(1000.0)
        agents, _ = self._project_ctx()
        snap_state = {"agents": agents}
        sent = []
        ntfy_calls = []
        push_calls = []

        runner = self._make_runner(
            snap_state=snap_state, sent_list=sent, ntfy_calls=ntfy_calls, push_calls=push_calls
        )
        runner.push_event(
            TerminalEvent(type="status", ref="t2", project="alpha", name="alp-x3", status="blocked", changed_at=1350.0)
        )
        res1 = runner.run_once(now=1360.0)
        self.assertTrue(res1["outage_push"])
        self.assertEqual(len(ntfy_calls), 1)
        self.assertEqual(len(push_calls), 1)

        # Next round stays silent on phone push
        res2 = runner.run_once(now=1375.0)
        self.assertFalse(res2["outage_push"])
        self.assertEqual(len(ntfy_calls), 1)
        self.assertEqual(len(push_calls), 1)

    @staticmethod
    def _init_git_repo(path: Path, slug: str) -> None:
        path.mkdir(parents=True, exist_ok=True)
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, env=clean_env)
        subprocess.run(
            ["git", "-C", str(path), "remote", "add", "origin", f"https://github.com/{slug}.git"],
            check=True,
            env=clean_env,
        )

    def test_project_discovery_hc_herdr_real_shapes_and_watcher_heartbeat(self):
        # 1) Real _hc._snapshot_from_list shape (cwd=/tmp, foreground.cwd=repo, NO path/workspace fields)
        hc_repo = self.tmp / "repo-hc"
        self._init_git_repo(hc_repo, "example-org/repo-hc")
        (hc_repo / ".scratch" / "coord").mkdir(parents=True)
        (hc_repo / ".scratch" / "coord" / "lead.md").write_text("Worker prefix: hcw\n", encoding="utf-8")
        (hc_repo / ".scratch" / "coord" / "lead-wake.json").write_text('{"enabled": true}\n', encoding="utf-8")

        terminals = [
            {
                "address": "t-hc-lead",
                "state": "live",
                "cwd": "/tmp",
                "foreground": {"cwd": str(hc_repo), "name": "codex", "pid": 1001},
                "name": "lead-hcw",
                "labels": {"orc.project": "repo-hc", "orc.name": "lead-hcw", "orc.kind": "lead"},
                "status": {"app": "codex", "state": "idle"},
                "turn": 1,
            },
            {
                "address": "t-hc-work",
                "state": "live",
                "cwd": "",
                "foreground": {"cwd": str(hc_repo), "name": "codex", "pid": 1002},
                "name": "hcw-x5",
                "labels": {"orc.project": "repo-hc", "orc.name": "hcw-x5", "orc.kind": "worker"},
                "status": {"app": "codex", "state": "working"},
                "turn": 1,
            },
        ]
        sent_hc: list[dict] = []
        runner_hc = lead_wake_act.LeadWakeRunner(
            use_events=False,
            snapshot_fn=lambda: _hc._snapshot_from_list(terminals),
            read_screen_fn=lambda _p: "stable screen",
            github_recent_fn=lambda **_kw: github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag=None, body="", data=None, items=()
            ),
            send_now_fn=lambda raw, **_kw: (sent_hc.append(dict(raw)) or {"id": "hc-1", "status": "delivered", **raw}),
            sync_home=self.tmp / "missing-sync-hc",
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )
        now = 1767300000.0
        res1 = runner_hc.run_once(now=now)
        self.assertEqual(res1["projects"], 1)
        terminals[1]["status"] = {"app": "codex", "state": "blocked"}
        runner_hc.run_once(now=now + 15.0)
        self.assertTrue(any("hcw-x5" in s["text"] and s["pane"] == "t-hc-lead" for s in sent_hc), sent_hc)

        # Watcher._watchdogs validates heartbeat freshness, projects membership, and beats state
        w = watcher_mod.Watcher()
        repos = {str(hc_repo): "ws-hc"}
        with mock.patch.object(watcher_mod, "_process_table", return_value=[]):
            with mock.patch.object(watcher_mod.beats, "snapshot", return_value={"lead-wake": {"state": "running"}}):
                ok_view = w._watchdogs(repos, now + 20.0)
                self.assertTrue(ok_view["ws-hc"]["running"])
                self.assertTrue(ok_view["ws-hc"]["single_backend"])
                stale_view = w._watchdogs(repos, now + 400.0)
                self.assertFalse(stale_view["ws-hc"]["running"])
            with mock.patch.object(watcher_mod.beats, "snapshot", return_value={"lead-wake": {"state": "stalled"}}):
                stalled_view = w._watchdogs(repos, now + 20.0)
                self.assertFalse(stalled_view["ws-hc"]["running"])
            store_db.lead_wake_heartbeat_set(now + 20.0, projects=["/unrelated/other-repo"])
            with mock.patch.object(watcher_mod.beats, "snapshot", return_value={"lead-wake": {"state": "running"}}):
                other_view = w._watchdogs(repos, now + 20.0)
                self.assertFalse(other_view["ws-hc"]["running"])

        # 2) Real _herdr.normalize_agents shape (workspace_id + foreground_cwd, NO path/workspace)
        hr_repo = self.tmp / "repo-herdr"
        self._init_git_repo(hr_repo, "example-org/repo-herdr")
        (hr_repo / ".claude" / "coord").mkdir(parents=True)
        (hr_repo / ".claude" / "coord" / "lead.md").write_text("Worker prefix: hrd\n", encoding="utf-8")
        (hr_repo / ".claude" / "coord" / "lead-wake.json").write_text('{"enabled": true}\n', encoding="utf-8")

        herdr_raw = {
            "workspaces": [{"workspace_id": "ws-hr", "label": "ws-hr"}],
            "agents": [
                {
                    "pane_id": "p-hr-lead",
                    "workspace_id": "ws-hr",
                    "agent": "codex",
                    "agent_status": "idle",
                    "name": "lead-hrd",
                    "cwd": "",
                    "foreground_cwd": str(hr_repo),
                    "completion_seq": 1,
                },
                {
                    "pane_id": "p-hr-work",
                    "workspace_id": "ws-hr",
                    "agent": "codex",
                    "agent_status": "working",
                    "name": "hrd-x8",
                    "cwd": "",
                    "foreground_cwd": str(hr_repo),
                    "completion_seq": 2,
                },
            ],
        }
        sent_hr: list[dict] = []
        runner_hr = lead_wake_act.LeadWakeRunner(
            use_events=False,
            snapshot_fn=lambda: _herdr.normalize_agents(herdr_raw),
            read_screen_fn=lambda _p: "stable screen",
            github_recent_fn=lambda **_kw: github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag=None, body="", data=None, items=()
            ),
            send_now_fn=lambda raw, **_kw: (sent_hr.append(dict(raw)) or {"id": "hr-1", "status": "delivered", **raw}),
            sync_home=self.tmp / "missing-sync-hr",
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )
        res_hr = runner_hr.run_once(now=now + 50.0)
        self.assertEqual(res_hr["projects"], 1)
        herdr_raw["agents"][1]["agent_status"] = "blocked"
        runner_hr.run_once(now=now + 65.0)
        self.assertTrue(any("hrd-x8" in s["text"] and s["pane"] == "p-hr-lead" for s in sent_hr), sent_hr)

    def test_delivery_failure_preserves_state_and_retries_all_signals(self):
        agents, _ = self._project_ctx(
            extra_agents=[
                {
                    "pane_id": "t2",
                    "name": "alp-x10",
                    "agent_status": "idle",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
                {
                    "pane_id": "t3",
                    "name": "alp-x15",
                    "agent_status": "working",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
            ]
        )
        snap_state = {"agents": agents}
        sent: list[dict] = []
        deliver_mode = {"fail": False}
        gh_mode = {"phase": "baseline"}
        load_state = {"high": False}

        def send_now_toggle(raw, **_kw):
            if deliver_mode["fail"]:
                raise TerminalError("pane unavailable", kind="transport")
            sent.append(dict(raw))
            return {"id": f"lw-{len(sent)}", "status": "delivered", **raw}

        def gh_recent(**_kw):
            if gh_mode["phase"] == "baseline":
                return github.ConditionalResult(
                    status=200,
                    not_modified=False,
                    from_cache=False,
                    etag='"b1"',
                    body="[]",
                    data=[],
                    items=[{"number": 30, "state": "open", "title": "Existing", "labels": []}],
                )
            if gh_mode["phase"] == "new_issue":
                return github.ConditionalResult(
                    status=200,
                    not_modified=False,
                    from_cache=False,
                    etag='"b2"',
                    body="[]",
                    data=[],
                    items=[
                        {"number": 30, "state": "open", "title": "Existing", "labels": []},
                        {"number": 31, "state": "open", "title": "Pending retry issue", "labels": ["ready-for-agent"]},
                    ],
                )
            return github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag='"b2"', body="", data=None, items=()
            )

        def gh_call(argv, **_kw):
            joined = " ".join(argv)
            if "issue" in joined and "view" in joined:
                num = argv[argv.index("view") + 1]
                return github.Result(
                    argv=tuple(argv),
                    returncode=0,
                    stdout=json.dumps({"state": "CLOSED" if num == "10" else "OPEN"}),
                    stderr="",
                    kind=None,
                )
            return github.Result(argv=tuple(argv), returncode=0, stdout="{}", stderr="", kind=None)

        runner = lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=lambda: {"agents": list(snap_state["agents"]), "panes": [], "workspaces": []},
            read_screen_fn=lambda _pane: "› idle prompt waiting",
            github_recent_fn=gh_recent,
            github_call_fn=gh_call,
            send_now_fn=send_now_toggle,
            load_reader=lambda: (
                ((45.0, 45.0), 10.0, (lambda: (2, 4.0)), (lambda: ["pid 1 90.0% t"]))
                if load_state["high"]
                else ((1.0, 1.0), 60.0, (lambda: (0, 1.0)), (lambda: []))
            ),
            load_alert_enabled_fn=lambda: load_state["high"],
            sync_home=self.tmp / "missing-sync-fail",
            projects_provider=lambda snap, _p: [{
                "project_key": "alpha",
                "checkout": self.repo_dir,
                "coord_dir": self.coord_dir,
                "coord_dirs": [self.coord_dir],
                "prefix": "alp",
                "repo": "example-org/alpha",
                "agents": snap["agents"],
                "lead_pane": next((a["pane_id"] for a in snap["agents"] if a["name"] == "lead-alpha"), None),
            }],
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )

        # Baseline at t=1000
        runner.run_once(now=1000.0)
        self.assertEqual(sent, [])

        holds_path = self.coord_dir / "holds.json"
        holds_path.write_text(
            json.dumps({
                "10": {"reason": "blocked", "until_merged": [10]},
                "11": {"reason": "keep", "until_merged": [11]},
            }),
            encoding="utf-8",
        )
        os.chmod(holds_path, 0o600)
        (self.coord_dir / "main-red").write_text("deadbeef failed CI", encoding="utf-8")
        (self.coord_dir / "relay-40.json").write_text(
            json.dumps({"step": "merged", "issue": 40, "merged_at": "2026-01-01T00:00:00Z"}),
            encoding="utf-8",
        )
        snap_state["agents"][1]["agent_status"] = "blocked"  # Signal 1 on alp-x10
        gh_mode["phase"] = "new_issue"
        load_state["high"] = True
        deliver_mode["fail"] = True

        # t=4600: t3 hits 60m working stall (Signal 2) + Signal 1/3/4/holds/load, while send fails -> nothing lost!
        runner.run_once(now=4600.0)
        self.assertEqual(sent, [])
        self.assertEqual(set(json.loads(holds_path.read_text(encoding="utf-8")).keys()), {"10", "11"})
        self.assertIsNotNone(store_db.lead_wake_state_get("s3_batch:alpha"))
        self.assertTrue(bool((store_db.lead_wake_state_get("s4:alpha") or {}).get("pending")))

        # t=4608: send recovers, but lead_pane is temporarily absent -> still queued safely
        deliver_mode["fail"] = False
        gh_mode["phase"] = "not_modified"
        lead_entry = snap_state["agents"].pop(0)
        runner.run_once(now=4608.0)
        self.assertEqual(sent, [])

        # t=4615: lead_pane returns (even while GitHub stays 304 not_modified) -> all 4 signals + holds + load retry!
        snap_state["agents"].insert(0, lead_entry)
        runner.run_once(now=4615.0)
        joined = "\n".join(s["text"] for s in sent)
        self.assertIn("alp-x10", joined)
        self.assertIn("alp-x15", joined)
        self.assertIn("main-red", joined)
        self.assertIn("#40", joined)
        self.assertIn("#31", joined)
        self.assertIn("挂起条件已满足", joined)
        self.assertIn("本机负载过高", joined)
        remaining_holds = json.loads(holds_path.read_text(encoding="utf-8"))
        self.assertEqual(list(remaining_holds.keys()), ["11"])
        self.assertEqual(stat.S_IMODE(os.stat(holds_path).st_mode), 0o600)

    def test_restart_outage_catchup_signal1_and_herdr_unavailable(self):
        self._init_git_repo(self.repo_dir, "example-org/alpha")
        (self.coord_dir / "lead.md").write_text("Worker prefix: alp\n", encoding="utf-8")
        agents = [
            {
                "pane_id": "t1",
                "name": "lead-alp",
                "agent_status": "idle",
                "workspace": "alpha",
                "cwd": str(self.repo_dir),
                "backend": "hc",
            },
            {
                "pane_id": "t2",
                "name": "alp-x20",
                "agent_status": "working",
                "turn": 1,
                "workspace": "alpha",
                "cwd": str(self.repo_dir),
                "backend": "hc",
            },
        ]
        snap_state = {"agents": agents}
        sent1: list[dict] = []
        r1 = lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=lambda: {"agents": list(snap_state["agents"]), "panes": [], "workspaces": []},
            read_screen_fn=lambda _p: "stable screen",
            github_recent_fn=lambda **_kw: github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag=None, body="", data=None, items=()
            ),
            send_now_fn=lambda raw, **_kw: (sent1.append(dict(raw)) or {"id": f"r1-{len(sent1)}", "status": "delivered", **raw}),
            sync_home=self.tmp / "missing-sync-r1",
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )
        res1 = r1.run_once(now=1000.0)
        self.assertEqual(res1["projects"], 1)

        # Simulate process restart with snapshot failure on first two ticks after >5m outage
        sent2: list[dict] = []
        ntfy2: list[tuple[str, str]] = []
        push2: list[tuple[str, str]] = []
        snap_fail = {"down": True}

        def _snap_or_fail():
            if snap_fail["down"]:
                raise TerminalError("herdr unreachable", kind="transport")
            return {"agents": list(snap_state["agents"]), "panes": [], "workspaces": []}

        r2 = lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=_snap_or_fail,
            read_screen_fn=lambda _p: "stable screen",
            github_recent_fn=lambda **_kw: github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag=None, body="", data=None, items=()
            ),
            send_now_fn=lambda raw, **_kw: (sent2.append(dict(raw)) or {"id": f"r2-{len(sent2)}", "status": "delivered", **raw}),
            send_ntfy_fn=lambda t, b: (ntfy2.append((t, b)) or True),
            send_push_fn=lambda t, b: (push2.append((t, b)) or {"sent": 1, "total": 1}),
            sync_home=self.tmp / "missing-sync-r2",
            env={"ORCBOARD_LEAD_WAKE": "1", "ORCBOARD_OUTAGE_NTFY": "1"},
        )
        r2.run_once(now=1400.0)
        self.assertEqual(len([s for s in sent2 if "herdr 调不通" in s["text"]]), 1, sent2)
        self.assertEqual(ntfy2, [])
        r2.run_once(now=1415.0)
        self.assertEqual(len([s for s in sent2 if "herdr 调不通" in s["text"]]), 1)

        # Snapshot recovers at t=1450 with alp-x20 blocked while offline -> Signal 1 catchup + phone push!
        snap_state["agents"][1]["agent_status"] = "blocked"
        snap_fail["down"] = False
        res_rec = r2.run_once(now=1450.0)
        self.assertTrue(res_rec["outage_push"], res_rec)
        self.assertEqual(len(ntfy2), 1)
        self.assertEqual(len(push2), 1)
        self.assertTrue(any("alp-x20" in s["text"] for s in sent2), sent2)

    def test_watch_duties_idle_blocked_no_relay_adhoc_load_regex_relay_ps_and_issue_ttl(self):
        agents, _ = self._project_ctx(
            extra_agents=[
                {
                    "pane_id": "t-idle-relay",
                    "name": "alp-x31",
                    "agent_status": "idle",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
                {
                    "pane_id": "t-adhoc-blocked",
                    "name": "alp-x32",
                    "agent_status": "blocked",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
                {
                    "pane_id": "t-adhoc-idle",
                    "name": "alp-x33",
                    "agent_status": "idle",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
                {
                    "pane_id": "t-herdr-done",
                    "name": "alp-x34",
                    "agent_status": "done",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                    "backend": "herdr",
                },
            ]
        )
        snap_state = {"agents": agents}
        sent: list[dict] = []
        # relay-31 is not merged and pid is NOT running; alp-x32 has no relay yet is blocked; alp-x33 has no relay & is idle (silent)
        (self.coord_dir / "relay-31.json").write_text(
            json.dumps({
                "step": "implement",
                "issue": 31,
                "pid": 99031,
                "stage_times": {"wakes": [{"reason": "reply", "woken_at": "2026-01-01T00:00:00Z"}]},
            }),
            encoding="utf-8",
        )
        # Active relay for 32? No relay file; alp-x32 stays blocked >= 10m -> blocked_no_relay
        gh_views: list[int] = []

        def fake_gh(argv, **_kw):
            if "issue" in argv and "view" in argv:
                gh_views.append(int(argv[argv.index("view") + 1]))
                return github.Result(argv=tuple(argv), returncode=0, stdout='{"state":"OPEN"}', stderr="", kind=None)
            return github.Result(argv=tuple(argv), returncode=0, stdout="{}", stderr="", kind=None)

        def fake_ps_cmd(argv, **_kw):
            if argv[:2] == ["ps", "-ax"] or argv[:2] == ["ps", "ax"]:
                return 0, "99031 sleep 999\n55555 python3 scripts/relay.py --prefix alp --issue 99\n", ""
            return 0, "", ""

        (self.tmp / "roles.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        runner = self._make_runner(
            snap_state=snap_state,
            sent_list=sent,
            gh_call=fake_gh,
            run_cmd=fake_ps_cmd,
            read_screen=lambda _p: "stable screen",
        )
        now0 = 1767300000.0
        runner.run_once(now=now0)
        # Remove ad-hoc idle/done herdr worker t-herdr-done -> silent; dead relay-31 auto-restarts silently at 500s
        snap_state["agents"] = [a for a in snap_state["agents"] if a["pane_id"] != "t-herdr-done"]
        sent.clear()
        runner.run_once(now=now0 + 500.0)
        self.assertEqual(sent, [])

        # At +610s (>= 10m): alp-x31 -> idle_no_relay, alp-x32 -> blocked_no_relay; ad-hoc idle alp-x33 stays silent
        runner.run_once(now=now0 + 610.0)
        guard_texts = [s["text"] for s in sent]
        self.assertTrue(any("alp-x31" in t and "没有 relay 管" in t for t in guard_texts), guard_texts)
        self.assertTrue(any("alp-x32" in t and "没有 relay 管" in t for t in guard_texts), guard_texts)
        self.assertFalse(any("alp-x33" in t for t in guard_texts), guard_texts)

        # Verify _relay_alive cmdline match, PID-reuse rejection, and empty-ps fallback
        procs = [(99031, "sleep 999"), (77777, "python3 skills/lead/scripts/relay.py --prefix alp --issue 99")]
        self.assertFalse(runner._relay_alive(31, 99031, procs, prefix="alp"))
        self.assertTrue(runner._relay_alive(99, 11111, procs, prefix="alp"))
        self.assertTrue(runner._relay_alive(99, 77777, procs, prefix=""))
        self.assertFalse(runner._relay_alive(12, 99031, (), prefix="alp"))

        # Verify _issue_state 5m TTL cache
        gh_views.clear()
        runner._issue_state(99, "example-org/alpha", self.repo_dir, now=now0 + 1000.0)
        runner._issue_state(99, "example-org/alpha", self.repo_dir, now=now0 + 1060.0)
        self.assertEqual(len(gh_views), 1)
        runner._issue_state(99, "example-org/alpha", self.repo_dir, now=now0 + 1301.0)
        self.assertEqual(len(gh_views), 2)

        # Verify _default_load_reader parses actual checkq.py status line format
        fake_checkq = self.tmp / "checkq.py"
        fake_checkq.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

        def fake_load_cmd(argv, **_kw):
            if len(argv) >= 2 and str(argv[1]).endswith("checkq.py"):
                return 0, "queue: running=3 queued=2 cores=8.5/12.0 mem=40/100GB\n", ""
            return 0, "", ""

        _ld, _fp, q_fn, _top = lead_wake_act._default_load_reader(fake_load_cmd, lambda _c: fake_checkq, self.repo_dir)
        self.assertEqual(q_fn(), (3, 8.5))

    def test_signal4_dispatch_privacy_required_masks_hits_and_inconclusive(self):
        secret_email = "@".join(("clerk7", ".".join(("mossgate-ferry", "org"))))
        secret_title = f"Contact {secret_email} urgently"
        inconclusive_title = "Need review of edge token path"
        (self.coord_dir / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")

        agents, _ = self._project_ctx()
        sent: list[dict] = []
        phase = {"step": "baseline"}

        def fake_recent(**_kw):
            if phase["step"] == "baseline":
                return github.ConditionalResult(
                    status=200, not_modified=False, from_cache=False, etag='"p1"', body="[]", data=[], items=[]
                )
            if phase["step"] == "issues":
                return github.ConditionalResult(
                    status=200,
                    not_modified=False,
                    from_cache=False,
                    etag='"p2"',
                    body="[]",
                    data=[],
                    items=[
                        {"number": 41, "state": "open", "title": secret_title, "body": secret_title, "labels": []},
                        {"number": 42, "state": "open", "title": inconclusive_title, "body": "plain", "labels": []},
                        {"number": 43, "state": "open", "title": "Safe bugfix title", "body": "plain text", "labels": []},
                    ],
                )
            if phase["step"] == "ready_added":
                return github.ConditionalResult(
                    status=200,
                    not_modified=False,
                    from_cache=False,
                    etag='"p3"',
                    body="[]",
                    data=[],
                    items=[
                        {
                            "number": 41,
                            "state": "open",
                            "title": secret_title,
                            "body": secret_title,
                            "labels": ["ready-for-agent"],
                            "updated_at": "2026-01-01T00:05:00Z",
                        },
                        {
                            "number": 42,
                            "state": "open",
                            "title": inconclusive_title,
                            "body": "plain",
                            "labels": ["ready-for-agent"],
                            "updated_at": "2026-01-01T00:05:00Z",
                        },
                        {"number": 43, "state": "open", "title": "Safe bugfix title", "body": "plain text", "labels": []},
                    ],
                )
            return github.ConditionalResult(
                status=200,
                not_modified=False,
                from_cache=False,
                etag='"p4"',
                body="[]",
                data=[],
                items=[
                    {
                        "number": 41,
                        "state": "open",
                        "title": "Clean bug title 41",
                        "body": "plain text",
                        "labels": ["ready-for-agent"],
                        "updated_at": "2026-01-01T00:10:00Z",
                    },
                    {
                        "number": 42,
                        "state": "open",
                        "title": inconclusive_title,
                        "body": "plain",
                        "labels": ["ready-for-agent"],
                        "updated_at": "2026-01-01T00:10:00Z",
                    },
                    {"number": 43, "state": "open", "title": "Safe bugfix title", "body": "plain text", "labels": []},
                ],
            )

        # Real privacy_scan.py subprocess for #41 hit and #43 clean; mock script exit=2 initially for #42 inconclusive
        inconclusive_active = {"on": True}

        def run_privacy_via_runner():
            return lead_wake_act.LeadWakeRunner(
                _DummyPoller(),
                use_events=False,
                snapshot_fn=lambda: {"agents": list(agents), "panes": [], "workspaces": []},
                github_recent_fn=fake_recent,
                send_now_fn=lambda raw, **_kw: (sent.append(dict(raw)) or {"id": f"p-{len(sent)}", "status": "delivered", **raw}),
                sync_home=self.tmp / "missing-sync-priv",
                projects_provider=lambda snap, _p: [{
                    "project_key": "alpha",
                    "checkout": self.repo_dir,
                    "coord_dir": self.coord_dir,
                    "coord_dirs": [self.coord_dir],
                    "prefix": "alp",
                    "repo": "example-org/alpha",
                    "agents": snap["agents"],
                    "lead_pane": "t1",
                }],
                env={"ORCBOARD_LEAD_WAKE": "1", "PRIVACY_TERMS": json.dumps({"account": [{"term": "forbidden-term"}]})},
            )

        runner_sub = run_privacy_via_runner()
        runner_sub.run_once(now=1000.0)
        phase["step"] = "issues"
        orig_run = subprocess.run

        def wrapped_run(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and any("privacy_scan.py" in str(x) for x in cmd):
                payload = (kwargs.get("input") or b"").decode("utf-8", "replace")
                if inconclusive_active["on"] and inconclusive_title in payload:
                    return subprocess.CompletedProcess(cmd, 2, b"", b"inconclusive\n")
            return orig_run(cmd, *args, **kwargs)

        with mock.patch("act.lead_wake.subprocess.run", side_effect=wrapped_run):
            runner_sub.run_once(now=1020.0)

            by_text = "\n".join(s["text"] for s in sent)
            self.assertIn("#41「***」", by_text)
            self.assertIn("#42「***」", by_text)
            self.assertIn("#43「Safe bugfix title」", by_text)
            self.assertNotIn(secret_email, by_text)
            self.assertNotIn(inconclusive_title, by_text)
            # Masked & inconclusive issues must still be remembered in seen (with labels)
            s4_state = store_db.lead_wake_state_get("s4:alpha") or {}
            self.assertIn("41", s4_state.get("seen", {}))
            self.assertIn("42", s4_state.get("seen", {}))
            self.assertIn("43", s4_state.get("seen", {}))

            # Repeat poll without changes emits nothing extra
            sent.clear()
            runner_sub.run_once(now=1030.0)
            self.assertEqual(sent, [])

            # Adding ready-for-agent to masked/inconclusive issues still notifies (keeping title masked!)
            phase["step"] = "ready_added"
            runner_sub.run_once(now=1040.0)
            ready_texts = "\n".join(s["text"] for s in sent)
            self.assertEqual(len(sent), 2, sent)
            self.assertIn("#41「***」", ready_texts)
            self.assertIn("#42「***」", ready_texts)
            self.assertIn("ready-for-agent", ready_texts)
            self.assertNotIn(secret_email, ready_texts)
            self.assertNotIn(inconclusive_title, ready_texts)

            # Cleaning #41's title AND resolving #42's inconclusive verdict each notify once with real titles
            sent.clear()
            inconclusive_active["on"] = False
            phase["step"] = "resolved"
            runner_sub.run_once(now=1060.0)
            resolved_texts = "\n".join(s["text"] for s in sent)
            self.assertEqual(len(sent), 2, sent)
            self.assertIn("#41", resolved_texts)
            self.assertIn("Clean bug title 41", resolved_texts)
            self.assertIn("#42", resolved_texts)
            self.assertIn(inconclusive_title, resolved_texts)

            # Subsequent poll with same clean state stays silent
            sent.clear()
            runner_sub.run_once(now=1080.0)
            self.assertEqual(sent, [])

    def test_signal4_inconclusive_to_hit_masked_clean_without_label_and_retry_safety(self):
        secret_email = "@".join(("warden9", ".".join(("birchvale-port", "net"))))
        (self.coord_dir / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")
        agents, _ = self._project_ctx()
        sent: list[dict] = []
        fail_send = {"on": False}
        scan_mode = {"44": "inconclusive", "45": "hit"}
        gh_mode = {"step": "baseline"}

        def fake_recent(**_kw):
            if gh_mode["step"] == "baseline":
                return github.ConditionalResult(
                    status=200, not_modified=False, from_cache=False, etag='"v0"', body="[]", data=[], items=[]
                )
            if gh_mode["step"] == "open":
                return github.ConditionalResult(
                    status=200,
                    not_modified=False,
                    from_cache=False,
                    etag='"v1"',
                    body="[]",
                    data=[],
                    items=[
                        {"number": 44, "state": "open", "title": "Issue 44 title", "body": "plain", "labels": []},
                        {"number": 45, "state": "open", "title": f"Reach {secret_email}", "body": "plain", "labels": []},
                    ],
                )
            if gh_mode["step"] == "resolved":
                return github.ConditionalResult(
                    status=200,
                    not_modified=False,
                    from_cache=False,
                    etag='"v2"',
                    body="[]",
                    data=[],
                    items=[
                        {"number": 44, "state": "open", "title": f"Leak {secret_email}", "body": "plain", "labels": []},
                        {"number": 45, "state": "open", "title": "Clean issue 45 title", "body": "plain", "labels": []},
                    ],
                )
            return github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag='"v2"', body="", data=None, items=()
            )

        def fake_scan(iss, _checkout):
            num = str(iss["number"])
            mode = scan_mode[num]
            if mode == "inconclusive":
                raise RuntimeError("scanner temp error")
            if mode == "hit":
                return ["contact"]
            return []

        def toggle_send(raw, **_kw):
            if fail_send["on"]:
                raise TerminalError("pane offline", kind="transport")
            sent.append(dict(raw))
            return {"id": f"s4-{len(sent)}", "status": "delivered", **raw}

        runner = lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=lambda: {"agents": list(agents), "panes": [], "workspaces": []},
            github_recent_fn=fake_recent,
            privacy_scan_fn=fake_scan,
            send_now_fn=toggle_send,
            sync_home=self.tmp / "missing-sync-s4v",
            projects_provider=lambda snap, _p: [{
                "project_key": "alpha",
                "checkout": self.repo_dir,
                "coord_dir": self.coord_dir,
                "coord_dirs": [self.coord_dir],
                "prefix": "alp",
                "repo": "example-org/alpha",
                "agents": snap["agents"],
                "lead_pane": "t1",
            }],
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )

        runner.run_once(now=100.0)
        gh_mode["step"] = "open"
        runner.run_once(now=110.0)
        self.assertEqual(len(sent), 2)
        self.assertTrue(any("#44「***」" in s["text"] and "隐私=没有结论" in s["text"] for s in sent), sent)
        self.assertTrue(any("#45「***」" in s["text"] and "隐私=contact" in s["text"] for s in sent), sent)

        # Now #44 changes from inconclusive -> hit, #45 changes from hit -> clean (without ready-for-agent).
        # First delivery attempt fails -> must retain previous seen state and succeed on 304 retry!
        sent.clear()
        scan_mode["44"] = "hit"
        scan_mode["45"] = "clean"
        gh_mode["step"] = "resolved"
        fail_send["on"] = True
        runner.run_once(now=120.0)
        self.assertEqual(sent, [])

        fail_send["on"] = False
        gh_mode["step"] = "304"
        runner.run_once(now=130.0)
        self.assertEqual(len(sent), 2, sent)
        self.assertTrue(any("#44「***」" in s["text"] and "隐私=contact" in s["text"] for s in sent), sent)
        self.assertTrue(any("#45" in s["text"] and "Clean issue 45 title" in s["text"] for s in sent), sent)

        # Next poll stays silent
        sent.clear()
        gh_mode["step"] = "resolved"
        runner.run_once(now=140.0)
        self.assertEqual(sent, [])

    def test_signal1_unified_exit_dedup_red_marker_reappear_and_was_woken_empty_db(self):
        # 1) Unified Signal 1 exit dedup_key across event + same-round snapshot vanish
        agents, _ = self._project_ctx(
            extra_agents=[{
                "pane_id": "t2",
                "name": "alp-x50",
                "agent_status": "working",
                "turn": 1,
                "workspace": "alpha",
                "path": str(self.repo_dir),
            }]
        )
        snap_state = {"agents": agents}
        sent: list[dict] = []
        runner = self._make_runner(
            snap_state=snap_state,
            sent_list=sent,
        )
        runner.run_once(now=1000.0)
        # Remove t2 from snapshot in the very same round as the exit event
        snap_state["agents"] = [agents[0]]
        runner.push_event(
            TerminalEvent(
                type="exit",
                ref="t2",
                name="alp-x50",
                status="exited",
                exit_code=1,
                changed_at=1010.0,
            )
        )
        runner.run_once(now=1015.0)
        exit_wakes = [s for s in sent if "alp-x50" in s["text"]]
        self.assertEqual(len(exit_wakes), 1, exit_wakes)
        self.assertEqual(domain_lead_wake.SIGNAL_WORKER_ALERT, "worker_alert")

        # 2) main-red pre-seeded wake dedups cleanly without freezing s3_cursor, and clear->reappear wakes again!
        sent.clear()
        red_file = self.coord_dir / "main-red"
        red_file.write_text("abc123 failed", encoding="utf-8")
        mark, _summary, _detail = domain_lead_wake.parse_red_marker("main-red", "abc123 failed")
        store_db.lead_wake_record(
            f"s3:red:alpha:main-red:{mark}:1",
            project="alpha",
            kind="red_marker",
            woken_at=1010.0,
        )
        runner.run_once(now=1025.0)
        self.assertEqual(sent, [])
        red_file.unlink()
        runner.run_once(now=1035.0)
        red_file.write_text("abc123 failed", encoding="utf-8")
        runner.run_once(now=1045.0)
        self.assertTrue(any("main-red" in s["text"] for s in sent), sent)

        # 3) store.db.lead_wake_recent / was_woken on missing board.db directory must return False, not TypeError
        store_db.close_db()
        missing_db_state = self.tmp / "uncreated-state-dir"
        with mock.patch.object(store.state, "STATE_PATH", missing_db_state / "state.json"):
            self.assertFalse(lead_wake_act.was_woken("missing-key", project="alpha", issue=1))

    # -- #283 ①: unconfirmed sends and a blocked lead pane keep the wake unrecorded and every cursor in place --

    def _confirm_runner(self, *, send_now, lead_status="idle"):
        """Runner for project alpha whose lead pane `t1` reports `lead_status`; `send_now` stands in for outbox.send_now."""
        agents, _ = self._project_ctx()
        agents[0]["agent_status"] = lead_status
        return lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=lambda: {"agents": [dict(a) for a in agents], "panes": [], "workspaces": []},
            read_screen_fn=lambda _pane: "",
            github_recent_fn=lambda **_kw: github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag=None, body="", data=None, items=()
            ),
            send_now_fn=send_now,
            pid_alive_fn=lambda _pid: False,
            run_cmd_fn=lambda _argv, **_kw: (0, "", ""),
            sync_home=self.tmp / "missing-sync-confirm",
            projects_provider=lambda snap, _p: [{
                "project_key": "alpha",
                "checkout": self.repo_dir,
                "coord_dir": self.coord_dir,
                "coord_dirs": [self.coord_dir],
                "prefix": "alp",
                "repo": "example-org/alpha",
                "agents": snap["agents"],
                "lead_pane": "t1",
            }],
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )

    def test_deliver_wake_status_fails_when_send_is_not_confirmed_delivered(self):
        def raise_transport(_raw):
            raise TerminalError("pane unavailable", kind="transport")

        cases = (
            ("verifying", 51, lambda raw: {"id": "lw-v", "status": "verifying", **raw}),
            ("uncertain", 52, lambda raw: {"id": "lw-u", "status": "uncertain", **raw}),
            ("no status", 53, lambda raw: {"id": "lw-n", **raw}),
            ("not a mapping", 54, lambda _raw: None),
            ("TerminalError", 55, raise_transport),
        )
        for label, issue, reply in cases:
            with self.subTest(send_now=label):
                attempts: list[dict] = []

                def send_now(raw, *, _reply=reply, _attempts=attempts, **_kw):
                    _attempts.append(dict(raw))
                    return _reply(raw)

                runner = self._confirm_runner(send_now=send_now)
                dkey = f"s1:alpha:t2:blocked:{label}"
                wake = {
                    "project_key": "alpha",
                    "lead_pane": "t1",
                    "text": f"工人 alp-x{issue} 卡在阻塞状态",
                    "dedup_key": dkey,
                    "kind": "worker_alert",
                    "issue": issue,
                }
                self.assertEqual(runner._deliver_wake_status(**wake, now=2000.0), "failed")
                self.assertFalse(runner._deliver_wake(**wake, now=2015.0))
                # Both attempts reached the sender: nothing was taken as already woken.
                self.assertEqual(len(attempts), 2, attempts)
                self.assertIsNone(lead_wake_act.get_wake_record(dkey))
                self.assertFalse(lead_wake_act.was_woken(dkey))
                self.assertFalse(lead_wake_act.was_woken("", project="alpha", issue=issue))

    def test_deliver_wake_status_retries_after_unconfirmed_send_then_dedups(self):
        reply = {"status": "uncertain"}
        attempts: list[dict] = []

        def send_now(raw, **_kw):
            attempts.append(dict(raw))
            return {"id": f"lw-{len(attempts)}", "status": reply["status"], **raw}

        runner = self._confirm_runner(send_now=send_now)
        dkey = "s3:red:alpha:main-red:deadbeef:1"
        wake = {
            "project_key": "alpha",
            "lead_pane": "t1",
            "text": "红标告警（main-red）：deadbeef failed CI",
            "dedup_key": dkey,
            "kind": "red_event",
        }
        self.assertEqual(runner._deliver_wake_status(**wake, now=3000.0), "failed")
        self.assertIsNone(lead_wake_act.get_wake_record(dkey))

        reply["status"] = "delivered"
        self.assertEqual(runner._deliver_wake_status(**wake, now=3015.0), "sent")
        record = lead_wake_act.get_wake_record(dkey)
        self.assertIsNotNone(record)
        self.assertEqual(record["meta"]["outbox_id"], "lw-2")

        # A real ledger hit stays "deduped" and does not reach the sender again.
        self.assertEqual(runner._deliver_wake_status(**wake, now=3030.0), "deduped")
        self.assertFalse(runner._deliver_wake(**wake, now=3045.0))
        self.assertEqual(len(attempts), 2, attempts)

    def test_deliver_wake_status_skips_send_while_lead_pane_is_blocked(self):
        attempts: list[dict] = []

        def send_now(raw, **_kw):
            attempts.append(dict(raw))
            return {"id": f"lw-{len(attempts)}", "status": "delivered", **raw}

        runner = self._confirm_runner(send_now=send_now, lead_status="blocked")
        dkey = "s1:alpha:t2:blocked:4000"
        wake = {
            "project_key": "alpha",
            "lead_pane": "t1",
            "text": "工人 alp-x6 卡在阻塞状态",
            "dedup_key": dkey,
            "kind": "worker_alert",
        }
        self.assertEqual(runner._deliver_wake_status(**wake, now=4000.0), "failed")
        self.assertFalse(runner._deliver_wake(**wake, now=4015.0))
        self.assertEqual(attempts, [])
        self.assertIsNone(lead_wake_act.get_wake_record(dkey))

    def _hold_every_signal_until_delivered(self, mode):
        """Baseline, then one round where every signal fires while delivery is not confirmed (`mode`), then recovery.

        `mode` is a send_now status ("verifying", "uncertain") or "lead-blocked" (the lead pane reports blocked
        while sends would succeed). Nothing may be recorded or advanced in that round; recovery delivers each
        signal once and the round after it repeats none of them.
        """
        agents, _ = self._project_ctx(
            extra_agents=[
                {
                    "pane_id": "t2",
                    "name": "alp-x10",
                    "agent_status": "idle",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
                {
                    "pane_id": "t3",
                    "name": "alp-x15",
                    "agent_status": "working",
                    "turn": 1,
                    "workspace": "alpha",
                    "path": str(self.repo_dir),
                },
            ]
        )
        snap_state = {"agents": agents}
        reply = {"status": "delivered"}
        attempts: list[dict] = []
        delivered: list[dict] = []
        gh_mode = {"phase": "baseline"}
        load_state = {"high": False}

        def send_now(raw, **_kw):
            attempts.append(dict(raw))
            if reply["status"] == "delivered":
                delivered.append(dict(raw))
            return {"id": f"lw-{len(attempts)}", "status": reply["status"], **raw}

        def gh_recent(**_kw):
            if gh_mode["phase"] == "baseline":
                return github.ConditionalResult(
                    status=200, not_modified=False, from_cache=False, etag='"c1"', body="[]", data=[],
                    items=[{"number": 30, "state": "open", "title": "Existing", "labels": []}],
                )
            if gh_mode["phase"] == "new_issue":
                return github.ConditionalResult(
                    status=200, not_modified=False, from_cache=False, etag='"c2"', body="[]", data=[],
                    items=[
                        {"number": 30, "state": "open", "title": "Existing", "labels": []},
                        {"number": 31, "state": "open", "title": "Pending retry issue", "labels": ["ready-for-agent"]},
                    ],
                )
            return github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag='"c2"', body="", data=None, items=()
            )

        def gh_call(argv, **_kw):
            if "issue" in argv and "view" in argv:
                num = argv[argv.index("view") + 1]
                return github.Result(
                    argv=tuple(argv), returncode=0,
                    stdout=json.dumps({"state": "CLOSED" if num == "10" else "OPEN"}), stderr="", kind=None,
                )
            return github.Result(argv=tuple(argv), returncode=0, stdout="{}", stderr="", kind=None)

        runner = lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=lambda: {"agents": [dict(a) for a in snap_state["agents"]], "panes": [], "workspaces": []},
            read_screen_fn=lambda _pane: "› idle prompt waiting",
            github_recent_fn=gh_recent,
            github_call_fn=gh_call,
            send_now_fn=send_now,
            pid_alive_fn=lambda _pid: False,
            run_cmd_fn=lambda _argv, **_kw: (0, "", ""),
            load_reader=lambda: (
                ((45.0, 45.0), 10.0, (lambda: (2, 4.0)), (lambda: ["pid 1 90.0% t"]))
                if load_state["high"]
                else ((1.0, 1.0), 60.0, (lambda: (0, 1.0)), (lambda: []))
            ),
            load_alert_enabled_fn=lambda: load_state["high"],
            sync_home=self.tmp / "missing-sync-unconfirmed",
            projects_provider=lambda snap, _p: [{
                "project_key": "alpha",
                "checkout": self.repo_dir,
                "coord_dir": self.coord_dir,
                "coord_dirs": [self.coord_dir],
                "prefix": "alp",
                "repo": "example-org/alpha",
                "agents": snap["agents"],
                "lead_pane": "t1",
            }],
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )

        runner.run_once(now=1000.0)
        self.assertEqual(attempts, [])

        holds_path = self.coord_dir / "holds.json"
        holds_path.write_text(
            json.dumps({
                "10": {"reason": "blocked", "until_merged": [10]},
                "11": {"reason": "keep", "until_merged": [11]},
            }),
            encoding="utf-8",
        )
        (self.coord_dir / "main-red").write_text("deadbeef failed CI", encoding="utf-8")
        (self.coord_dir / "relay-40.json").write_text(
            json.dumps({"step": "merged", "issue": 40, "merged_sha": "4040404040404040404040404040404040404040"}),
            encoding="utf-8",
        )
        (self.coord_dir / "relay-41.json").write_text(
            json.dumps({
                "step": "woken",
                "issue": 41,
                "stage_times": {"wakes": [{"reason": "review-failed", "woken_at": "1970-01-01T01:15:00Z"}]},
            }),
            encoding="utf-8",
        )
        (self.coord_dir / "relay-41.log").write_text(
            "WAKE EMITTED: wake: review-failed 编的评审意见\n", encoding="utf-8"
        )
        snap_state["agents"][1]["agent_status"] = "blocked"  # Signal 1 on alp-x10
        gh_mode["phase"] = "new_issue"
        load_state["high"] = True
        if mode == "lead-blocked":
            snap_state["agents"][0]["agent_status"] = "blocked"
        else:
            reply["status"] = mode

        # t=4600: holds, Signals 1-4 (alp-x15 has worked 60m unchanged) and the load alert all fire unconfirmed.
        runner.run_once(now=4600.0)
        if mode == "lead-blocked":
            self.assertEqual(attempts, [])
        else:
            self.assertTrue(attempts)
        self.assertEqual(delivered, [])
        self.assertEqual(store_db.lead_wake_recent("alpha"), [])
        self.assertEqual(set(json.loads(holds_path.read_text(encoding="utf-8")).keys()), {"10", "11"})

        # t=4615: sends are confirmed and the lead is idle again (GitHub stays 304) -> every signal arrives once.
        reply["status"] = "delivered"
        snap_state["agents"][0]["agent_status"] = "idle"
        gh_mode["phase"] = "not_modified"
        runner.run_once(now=4615.0)
        joined = "\n".join(s["text"] for s in delivered)
        self.assertIn("alp-x10", joined)
        self.assertIn("alp-x15", joined)
        self.assertIn("红标告警（main-red）", joined)
        self.assertIn("#40", joined)
        self.assertIn("接力唤醒（#41）", joined)
        self.assertIn("#31", joined)
        self.assertIn("挂起条件已满足", joined)
        self.assertIn("本机负载过高", joined)
        self.assertEqual(list(json.loads(holds_path.read_text(encoding="utf-8")).keys()), ["11"])

        # t=4630: everything above is now recorded; the next round repeats none of it.
        before = len(delivered)
        runner.run_once(now=4630.0)
        self.assertEqual(delivered[before:], [])

    def test_verifying_send_holds_every_signal_and_guard_until_delivered(self):
        self._hold_every_signal_until_delivered("verifying")

    def test_uncertain_send_holds_every_signal_and_guard_until_delivered(self):
        self._hold_every_signal_until_delivered("uncertain")

    def test_blocked_lead_pane_holds_every_signal_and_guard_without_sending(self):
        self._hold_every_signal_until_delivered("lead-blocked")

    # -- #283 ②: watch.lock counts only when its PID still runs watch.py (default probe) --

    def _spawn_idle_process(self, argv):
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        def _reap():
            if proc.poll() is None:
                proc.kill()
            proc.wait()

        self.addCleanup(_reap)
        return proc

    def _live_non_watch_and_watch_pids(self):
        """A live process whose command line has no watch.py, and a live one started as `.../watch.py`."""
        other = self._spawn_idle_process([sys.executable, "-c", "import time; time.sleep(300)"])
        script = self.tmp / "lead-scripts" / "watch.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
        watcher = self._spawn_idle_process(
            [sys.executable, str(script), "--prefix", "alp", "--coord-dir", str(self.coord_dir)]
        )
        return other.pid, watcher.pid

    def test_is_legacy_watch_active_default_probe_checks_watch_py_command_line(self):
        other_pid, watch_pid = self._live_non_watch_and_watch_pids()
        lock = self.coord_dir / "watch.lock"
        for label, probe in (("None", None), ("collect.relays.alive", collect.relays.alive)):
            with self.subTest(pid_alive_fn=label, holder="reused pid, not watch.py"):
                lock.write_text(f"{other_pid}\n", encoding="utf-8")
                self.assertFalse(lead_wake_act.is_legacy_watch_active([self.coord_dir], pid_alive_fn=probe))
            with self.subTest(pid_alive_fn=label, holder="watch.py"):
                lock.write_text(f"{watch_pid}\n", encoding="utf-8")
                self.assertTrue(lead_wake_act.is_legacy_watch_active([self.coord_dir], pid_alive_fn=probe))

        # A custom hook keeps its contract: its answer alone decides, whatever the command line is.
        with self.subTest(pid_alive_fn="custom hook says alive"):
            lock.write_text(f"{other_pid}\n", encoding="utf-8")
            self.assertTrue(
                lead_wake_act.is_legacy_watch_active([self.coord_dir], pid_alive_fn=lambda pid: pid == other_pid)
            )
        with self.subTest(pid_alive_fn="custom hook says dead"):
            lock.write_text(f"{watch_pid}\n", encoding="utf-8")
            self.assertFalse(lead_wake_act.is_legacy_watch_active([self.coord_dir], pid_alive_fn=lambda _pid: False))

    def test_runner_default_probe_wakes_through_watch_lock_of_reused_pid(self):
        other_pid, watch_pid = self._live_non_watch_and_watch_pids()
        lock = self.coord_dir / "watch.lock"
        lock.write_text(f"{other_pid}\n", encoding="utf-8")
        agents, _ = self._project_ctx()
        snap_state = {"agents": agents}
        snap_ok = {"on": True}

        def snapshot():
            if not snap_ok["on"]:
                raise TerminalError("herdr unreachable", kind="transport")
            return {"agents": list(snap_state["agents"]), "panes": [], "workspaces": []}

        sent: list[dict] = []
        runner = self._make_runner(
            snap_state=snap_state, sent_list=sent, pid_alive=_DEFAULT_PROBE, snapshot_fn=snapshot
        )

        # Snapshot path (`run_once` project loop): the stale lock of a reused PID does not hold the wake back.
        runner.push_event(
            TerminalEvent(type="status", ref="t2", project="alpha", name="alp-x1", status="blocked", changed_at=30.0)
        )
        runner.run_once(now=40.0)
        self.assertEqual(len([s for s in sent if "alp-x1" in s["text"]]), 1, sent)

        # Snapshot-failure path: the same lock does not hold back "herdr 调不通".
        snap_ok["on"] = False
        runner.run_once(now=55.0)
        self.assertEqual(len([s for s in sent if "herdr 调不通" in s["text"]]), 1, sent)

        # A live watch.py still owns the project: the single backend stays out of its way.
        snap_ok["on"] = True
        lock.write_text(f"{watch_pid}\n", encoding="utf-8")
        before = len(sent)
        runner.push_event(
            TerminalEvent(type="status", ref="t3", project="alpha", name="alp-x2", status="blocked", changed_at=60.0)
        )
        runner.run_once(now=70.0)
        self.assertEqual(sent[before:], [])

    # -- #283 ③: first takeover inherits watch.json's seen_* cursor instead of swallowing a fresh baseline --

    def _write_coord_json(self, name, data, coord=None):
        (coord or self.coord_dir).joinpath(name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def _texts_with(sent, needle):
        return [s["text"] for s in sent if needle in s["text"]]

    # 1767300000.0 is 2026-01-01T20:40:00Z; the relay wakes below are a few minutes older, so the
    # 10-minute unhandled-wake guard stays quiet and only Signal 3 speaks about them.
    _T0 = 1767300000.0
    _OLD_WAKE_AT = "2026-01-01T20:36:00Z"
    _NEW_WAKE_AT = "2026-01-01T20:38:00Z"
    _OLD_MERGE_SHA = "7070707070707070707070707070707070707070"
    _NEW_MERGE_SHA = "7171717171717171717171717171717171717171"
    _OLD_RED_SHA = "a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7"
    _NEW_RED_SHA = "b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8b8"

    def _seed_switch_relays(self, coord=None):
        """Relay #70 merged and #72 woken were already seen by watch.py; #71 merged and #73 woken came after."""
        self._write_coord_json("relay-70.json", {"issue": 70, "step": "merged", "merged_sha": self._OLD_MERGE_SHA}, coord)
        self._write_coord_json("relay-71.json", {"issue": 71, "step": "merged", "merged_sha": self._NEW_MERGE_SHA}, coord)
        self._write_coord_json("relay-72.json", {
            "issue": 72,
            "step": "woken",
            "stage_times": {"wakes": [{"reason": "blocked", "woken_at": self._OLD_WAKE_AT}]},
        }, coord)
        self._write_coord_json("relay-73.json", {
            "issue": 73,
            "step": "woken",
            "stage_times": {"wakes": [{"reason": "review-failed", "woken_at": self._NEW_WAKE_AT}]},
        }, coord)
        self._write_coord_json("main-red", {"last_sha": self._OLD_RED_SHA, "failure": "编的失败：单元测试"}, coord)
        self._write_coord_json("dev-ci-red", {"last_sha": self._NEW_RED_SHA, "failure": "编的失败：格式检查"}, coord)

    def test_first_takeover_inherits_watch_json_seen_and_wakes_new_reds_and_relay_wakes(self):
        self._seed_switch_relays()
        # Only the merged relays differ in this case: #71 is treated as seen so the merge batch stays out of it.
        self._write_coord_json("watch.json", {
            "updated_at": "2026-01-01T20:39:00Z",
            "seen_wakes": {"72": self._OLD_WAKE_AT},
            "seen_merged": {"70": self._OLD_MERGE_SHA, "71": self._NEW_MERGE_SHA},
            "seen_red": {"main-red": self._OLD_RED_SHA},
        })
        agents, _ = self._project_ctx()
        sent: list[dict] = []
        runner = self._make_runner(snap_state={"agents": agents}, sent_list=sent)

        runner.run_once(now=self._T0)
        self.assertEqual(len(self._texts_with(sent, "接力唤醒（#73）")), 1, sent)
        self.assertEqual(len(self._texts_with(sent, "红标告警（dev-ci-red）")), 1, sent)
        self.assertEqual(self._texts_with(sent, "接力唤醒（#72）"), [])
        self.assertEqual(self._texts_with(sent, "红标告警（main-red）"), [])
        self.assertEqual(self._texts_with(sent, "接力已合入"), [])
        self.assertEqual(self._texts_with(sent, "接力批合入汇总"), [])

        # The next round repeats nothing.
        sent.clear()
        runner.run_once(now=self._T0 + 15.0)
        self.assertEqual(self._texts_with(sent, "接力唤醒"), [])
        self.assertEqual(self._texts_with(sent, "红标告警"), [])

        # Once the board holds its own cursor, watch.json is not imported again.
        self._write_coord_json("watch.json", {"seen_wakes": {}, "seen_merged": {}, "seen_red": {}})
        runner.run_once(now=self._T0 + 30.0)
        self.assertEqual(self._texts_with(sent, "接力唤醒"), [])
        self.assertEqual(self._texts_with(sent, "红标告警"), [])
        self.assertEqual(self._texts_with(sent, "接力已合入"), [])

    def test_first_takeover_batches_a_standalone_new_merge_from_watch_json_cursor(self):
        self._write_coord_json("relay-70.json", {"issue": 70, "step": "merged", "merged_sha": self._OLD_MERGE_SHA})
        self._write_coord_json("relay-71.json", {"issue": 71, "step": "merged", "merged_sha": self._NEW_MERGE_SHA})
        self._write_coord_json("watch.json", {
            "seen_wakes": {},
            "seen_merged": {"70": self._OLD_MERGE_SHA},
            "seen_red": {},
        })
        agents, _ = self._project_ctx()
        sent: list[dict] = []
        runner = self._make_runner(snap_state={"agents": agents}, sent_list=sent)

        runner.run_once(now=self._T0)
        runner.run_once(now=self._T0 + 3.0)
        self.assertEqual(self._texts_with(sent, "合入"), [])  # waiting inside the 5 s batch window

        runner.run_once(now=self._T0 + 5.0)
        merged = self._texts_with(sent, "合入")
        self.assertEqual(len(merged), 1, sent)
        self.assertIn("接力已合入：merged: #71 717171717", merged[0])
        self.assertNotIn("#70", merged[0])

        runner.run_once(now=self._T0 + 20.0)
        self.assertEqual(len(self._texts_with(sent, "合入")), 1, sent)

    def test_first_takeover_with_all_empty_watch_json_seen_wakes_everything_present(self):
        self._seed_switch_relays()
        self._write_coord_json("watch.json", {"seen_wakes": {}, "seen_merged": {}, "seen_red": {}})
        agents, _ = self._project_ctx()
        sent: list[dict] = []
        runner = self._make_runner(snap_state={"agents": agents}, sent_list=sent)

        runner.run_once(now=self._T0)
        self.assertEqual(len(self._texts_with(sent, "接力唤醒（#72）")), 1, sent)
        self.assertEqual(len(self._texts_with(sent, "接力唤醒（#73）")), 1, sent)
        self.assertEqual(len(self._texts_with(sent, "红标告警（main-red）")), 1, sent)
        self.assertEqual(len(self._texts_with(sent, "红标告警（dev-ci-red）")), 1, sent)
        # The red and relay wakes flush the merge batch at once: #70 and #71 arrive in one summary.
        merged = self._texts_with(sent, "接力批合入汇总")
        self.assertEqual(len(merged), 1, sent)
        self.assertIn("#70", merged[0])
        self.assertIn("#71", merged[0])

    def test_first_takeover_fills_missing_or_malformed_watch_json_seen_keys_with_empty(self):
        self._write_coord_json("relay-72.json", {
            "issue": 72,
            "step": "woken",
            "stage_times": {"wakes": [{"reason": "blocked", "woken_at": self._OLD_WAKE_AT}]},
        })
        self._write_coord_json("main-red", {"last_sha": self._OLD_RED_SHA, "failure": "编的失败：单元测试"})
        # seen_wakes is not a mapping and seen_merged is missing: both count as empty, seen_red is kept.
        self._write_coord_json("watch.json", {"seen_wakes": ["72"], "seen_red": {"main-red": self._OLD_RED_SHA}})
        agents, _ = self._project_ctx()
        sent: list[dict] = []
        runner = self._make_runner(snap_state={"agents": agents}, sent_list=sent)

        runner.run_once(now=self._T0)
        self.assertEqual(len(self._texts_with(sent, "接力唤醒（#72）")), 1, sent)
        self.assertEqual(self._texts_with(sent, "红标告警（main-red）"), [])

    def test_first_takeover_picks_scratch_coord_with_watch_json_over_empty_claude_coord(self):
        repo = self.tmp / "repo-beta"
        (repo / ".claude" / "coord").mkdir(parents=True)
        scratch = repo / ".scratch" / "coord"
        scratch.mkdir(parents=True)
        self._write_coord_json("watch.json", {"seen_wakes": {}, "seen_merged": {}, "seen_red": {}}, scratch)
        self._write_coord_json("dev-ci-red", {"last_sha": self._NEW_RED_SHA, "failure": "编的失败：格式检查"}, scratch)
        agents = [{
            "pane_id": "t1",
            "name": "lead-beta",
            "agent_status": "idle",
            "workspace": "beta",
            "path": str(repo),
            "backend": "hc",
        }]
        sent: list[dict] = []

        def send_now(raw, **_kw):
            sent.append(dict(raw))
            return {"id": f"b-{len(sent)}", "status": "delivered", **raw}

        runner = lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=lambda: {"agents": [dict(a) for a in agents], "panes": [], "workspaces": []},
            read_screen_fn=lambda _pane: "",
            github_recent_fn=lambda **_kw: github.ConditionalResult(
                status=304, not_modified=True, from_cache=False, etag=None, body="", data=None, items=()
            ),
            send_now_fn=send_now,
            pid_alive_fn=lambda _pid: False,
            run_cmd_fn=lambda _argv, **_kw: (0, "", ""),
            sync_home=self.tmp / "missing-sync-beta",
            # No coord_dir given: the runner picks the coordination directory itself.
            projects_provider=lambda snap, _p: [{
                "project_key": "beta",
                "checkout": repo,
                "prefix": "bet",
                "repo": "example-org/beta",
                "agents": snap["agents"],
                "lead_pane": "t1",
            }],
            env={"ORCBOARD_LEAD_WAKE": "1"},
        )
        runner.run_once(now=self._T0)
        self.assertEqual(len(self._texts_with(sent, "红标告警（dev-ci-red）")), 1, sent)


if __name__ == "__main__":
    unittest.main()
