"""Single-backend lead waking, watchdog guard passes, and outage catch-up tests (#247)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import act.lead_wake as lead_wake_act
from act import owner_nudge, sendlog, web_push_runner
import auto_notify
import domain.anomalies as anomalies
import lead_health
from orc.base import github
from orc.base.terminal import TerminalEvent
import readonly
import store.db as store_db
import store.state
import watcher as watcher_mod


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
                     ntfy_calls=None, push_calls=None, events_fn=None, env=None):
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

        return lead_wake_act.LeadWakeRunner(
            _DummyPoller(),
            use_events=False,
            snapshot_fn=lambda: {"agents": list(snap_state["agents"]), "panes": [], "workspaces": []},
            events_fn=events_fn,
            read_screen_fn=read_screen or (lambda _pane: ""),
            github_recent_fn=gh_recent or _default_recent,
            github_call_fn=gh_call or _default_call,
            send_now_fn=_send_now,
            send_ntfy_fn=(lambda t, b: (ntfy_calls.append((t, b)) or True)) if ntfy_calls is not None else None,
            send_push_fn=(lambda t, b: (push_calls.append((t, b)) or {"sent": 1, "total": 1})) if push_calls is not None else None,
            pid_alive_fn=pid_alive or (lambda _pid: False),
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

    def test_signal2_working_60m_stall_reads_screen_once_and_dedups(self):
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
        runner.run_once(now=1000.0 + 59 * 60)
        self.assertEqual(screen_reads, [])
        self.assertEqual(sent, [])

        # At >= 60m, reads screen once and wakes once
        runner.run_once(now=1000.0 + 60 * 60 + 1)
        self.assertEqual(screen_reads, ["t2"])
        self.assertEqual(len(sent), 1)
        self.assertIn("alp-x7", sent[0]["text"])
        self.assertIn("shell", sent[0]["text"])

        # Subsequent round inside same stall interval neither re-reads immediately nor double-wakes
        runner.run_once(now=1000.0 + 66 * 60)
        self.assertEqual(len(sent), 1)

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
            send_now_fn=lambda raw, **_kw: {"id": "w22", **raw},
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

        # Round 2 (second consecutive dead sight of #20 -> auto-restart invoked via roles.py!)
        sent.clear()
        runner.run_once(now=now1 + 30.0)
        restart_cmds = [c for c in cmd_calls if "relay-restart" in c]
        self.assertEqual(len(restart_cmds), 1)
        self.assertIn(str(self.tmp / "roles.py"), restart_cmds[0])
        self.assertEqual(sent, [])  # non-load/unhandled alerts deduped!

        # 2 more restarts hit AUTO_RESTART_LIMIT=2 -> 3rd dead-relay streak wakes lead instead of restarting!
        cmd_calls.clear()
        runner.run_once(now=now1 + 60.0)   # 1st dead sight of round 2
        runner.run_once(now=now1 + 90.0)   # 2nd restart
        runner.run_once(now=now1 + 120.0)  # 1st dead sight after 2nd
        runner.run_once(now=now1 + 150.0)  # hits 2/hour limit -> alert!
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


if __name__ == "__main__":
    unittest.main()
