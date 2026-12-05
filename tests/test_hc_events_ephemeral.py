"""针对 #246 `hc events`、`run_ephemeral`、`github` 条件查询及消息隔离的集中测试。"""

from __future__ import annotations

import itertools
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import asks_ledger
from act import verify
from collect import transcript_formats
from orc.base import _hc as hc_backend
from orc.base import github, terminal
from tests.support import fake_github as fg
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run


class HcEventsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="hc-events-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj_a = self.tmp / "alpha"
        self.proj_b = self.tmp / "beta"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t1b",
            name="orc-a1",
            template="claude",
            status="idle",
            labels={"orc.managed": "1", "orc.project": "alpha", "orc.kind": "claude"},
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_b),
            tid="t2b",
            name="orc-b1",
            template="codex",
            status="idle",
            labels={"orc.managed": "0", "orc.project": "beta", "orc.kind": "codex"},
        )
        env = mock.patch.dict(os.environ, {**run.fake_env(), "HC_TERMINAL_ID": "t1b"})
        env.start()
        self.addCleanup(env.stop)
        terminal._reset_hc_cooldown()
        hc_backend.forget_caches()

    def test_events_cli_passes_only_real_options_and_normalizes_standard_events(self) -> None:
        fhc.set_status(self.hc, "t1b", "working")
        fhc.set_status(self.hc, "t1b", "blocked")
        fhc.set_status(self.hc, "t1b", "working")
        fhc.set_status(self.hc, "t1b", "idle")
        fhc.finish_terminal(self.hc, "t1b", exit_code=0, reason="exited")

        events = list(itertools.islice(terminal.events(labels={"orc.managed": "1"}, project="alpha", doc="spec*"), 7))
        calls = fhc.events_calls(self.hc)
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertIn("--json", argv)
        self.assertIn("--label", argv)
        self.assertIn("orc.managed=1", argv)
        self.assertIn("--doc", argv)
        self.assertIn("spec*", argv)
        for forbidden in ("--status", "--state", "--project", "--type", "--follow", "--since"):
            self.assertNotIn(forbidden, argv)

        # Fake hc itself must reject bogus CLI flags that don't exist in real `hc events`.
        bad_cli = run.run(["hc", "events", "--json", "--status", "idle"], cwd=self.tmp)
        self.assertEqual(bad_cli.code, 2)

        kinds = [e.type for e in events]
        self.assertEqual(kinds, ["status", "blocked", "turn", "status", "status", "turn", "exit"])
        self.assertEqual(events[0].status, "working")
        self.assertEqual(events[1].status, "blocked")
        self.assertEqual(events[1].state, "blocked")
        # Real `hc` `turn` omits status_ms inside `turn.data`; client inherits last status timestamp.
        self.assertEqual(events[2].turn, 1)
        self.assertIsNotNone(events[2].changed_at_ms)
        self.assertIsNotNone(events[2].changed_at)
        self.assertEqual(events[5].turn, 2)
        self.assertGreater(events[5].changed_at_ms or 0, events[2].changed_at_ms or 0)
        self.assertEqual((events[6].exit_code, events[6].reason, events[6].state), (0, "exited", "finished"))

    def test_events_client_side_filters_and_invalid_args(self) -> None:
        fhc.set_status(self.hc, "t1b", "working")
        fhc.set_status(self.hc, "t1b", "blocked")
        fhc.set_status(self.hc, "t2b", "working")
        fhc.finish_terminal(self.hc, "t2b", exit_code=9, reason="exited")

        only_blocked = list(itertools.islice(terminal.events(types=("blocked",), project="alpha"), 1))
        self.assertEqual([(e.ref, e.type, e.status) for e in only_blocked], [("t1b", "blocked", "blocked")])

        only_exit = list(itertools.islice(terminal.events(types=("finished",), state="finished"), 1))
        self.assertEqual([(e.ref, e.type, e.exit_code) for e in only_exit], [("t2b", "exit", 9)])

        only_b = list(itertools.islice(terminal.events(agent="orc-b1", status="working"), 1))
        self.assertEqual([(e.ref, e.name, e.status) for e in only_b], [("t2b", "orc-b1", "working")])

        for bad_kwargs in (
            {"unknown_flag": True},
            {"status": "not_a_status"},
            {"state": "not_a_state"},
            {"doc": True},
            {"reconnect": "yes"},
            {"max_reconnects": -1},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(terminal.TerminalError) as ctx:
                    terminal.events(**bad_kwargs)
                self.assertEqual(ctx.exception.kind, "invalid")

    def test_events_reconnects_and_aligns_snapshot_and_handles_missed(self) -> None:
        # Script 1 disconnects with mutations occurring while offline; Script 2 reconnects cleanly and delivers follow-up.
        fhc.configure_events(
            self.hc,
            scripts=[
                {
                    "events": [
                        {
                            "jsonrpc": "2.0",
                            "method": "heartbeat",
                            "params": {"seq": 1},
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "seq": 2,
                                "terminal": "t1b",
                                "type": "status",
                                "data": {"status": {"state": "working"}, "status_ms": 1700000001000},
                            },
                        },
                    ],
                    "disconnect": True,
                    "apply_on_exit": [
                        {"op": "set_status", "who": "t1b", "status": "working"},
                        {"op": "set_status", "who": "t1b", "status": "blocked"},
                        {"op": "rm", "who": "t2b"},
                        {
                            "op": "add_terminal",
                            "tid": "t3b",
                            "name": "orc-new",
                            "cwd": str(self.proj_a),
                            "labels": {"orc.managed": "1", "orc.project": "alpha"},
                            "status": "idle",
                            "status_ms": 1700000002000,
                        },
                    ],
                },
                {
                    "events": [
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "seq": 5,
                                "terminal": "t3b",
                                "type": "status",
                                "data": {"status": {"state": "done"}, "status_ms": 1700000003000},
                            },
                        },
                    ],
                    "disconnect": False,
                },
            ],
        )

        got: list[terminal.TerminalEvent] = []
        for ev in terminal.events(reconnect_delay=0.0):
            got.append(ev)
            if ev.ref == "t3b" and ev.type == "status" and ev.status == "done":
                break
        summary = [(e.ref, e.type, e.status, e.turn) for e in got]
        self.assertEqual(summary[0], ("t1b", "status", "working", 0))
        # Reconnect snapshot reconciliation detects blocked + turn on t1b, removed t2b, and created t3b.
        self.assertIn(("t1b", "blocked", "blocked", 1), summary)
        self.assertIn(("t1b", "turn", "blocked", 1), summary)
        self.assertIn(("t2b", "removed", None, None), summary)
        self.assertIn(("t3b", "created", "idle", 0), summary)
        self.assertEqual(summary[-1], ("t3b", "status", "done", 0))
        self.assertEqual(len(fhc.events_calls(self.hc)), 2)

        # Also test in-stream `missed` resync via read-only `hc ls --all --json` + `hc get`.
        fhc.configure_events(
            self.hc,
            scripts=[
                {
                    "snapshot": [],
                    "snapshot_seq": 10,
                    "events": [
                        {"jsonrpc": "2.0", "method": "missed", "params": {"seq": 11}},
                    ],
                }
            ],
        )
        missed_resynced = list(itertools.islice(terminal.events(reconnect_delay=0.0), 3))
        self.assertTrue(any(e.ref == "t3b" and e.type == "created" for e in missed_resynced))

    def test_events_reconnects_on_clean_eof_resets_counter_and_raises_when_exhausted(self) -> None:
        # Even when max_reconnects=1, a long subscription surviving 3 clean-EOF (rc=0, empty stderr)
        # disconnects recovers each time because healthy reconnect resets reconnects_used.
        scripts = [
            {
                "events": [
                    {
                        "jsonrpc": "2.0",
                        "method": "event",
                        "params": {"seq": i + 1, "terminal": "t1b", "type": "status", "data": {"status": {"state": st}}},
                    }
                ],
                "apply_on_exit": [{"op": "set_status", "who": "t1b", "status": st}],
                "disconnect": True,
                "exit_code": 0,
            }
            for i, st in enumerate(("working", "idle", "working", "done"))
        ]
        fhc.configure_events(self.hc, scripts=scripts)
        recovered = list(itertools.islice(terminal.events(types=("status",), max_reconnects=1, reconnect_delay=0.0), 4))
        self.assertEqual([e.status for e in recovered], ["working", "idle", "working", "done"])
        self.assertEqual(len(fhc.events_calls(self.hc)), 4)

        # Exhausting max_reconnects raises TerminalError even if disconnects ended with rc=0 and empty stderr.
        fhc.configure_events(
            self.hc,
            scripts=[
                {"events": [], "disconnect": True, "exit_code": 0},
                {"events": [], "disconnect": True, "exit_code": 0},
                {"events": [], "disconnect": True, "exit_code": 0},
            ],
        )
        with self.assertRaises(terminal.TerminalError) as ctx:
            list(terminal.events(max_reconnects=1, reconnect_delay=0.0))
        self.assertEqual(ctx.exception.kind, "not_running")
        self.assertEqual(len(fhc.events_calls(self.hc)), 4 + 2)

        # reconnect=False also raises rather than silently pretending the stream ended normally.
        fhc.configure_events(self.hc, scripts=[{"events": [], "disconnect": True, "exit_code": 0}])
        with self.assertRaises(terminal.TerminalError) as no_rec:
            list(terminal.events(reconnect=False))
        self.assertEqual(no_rec.exception.kind, "not_running")

    def test_events_missed_respects_children_of_and_doc_events_are_yielded(self) -> None:
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t3b",
            name="child-1",
            parent="t1b",
            status="idle",
            labels={"orc.managed": "1", "orc.project": "alpha"},
        )
        fhc.configure_events(
            self.hc,
            scripts=[
                {
                    "snapshot": [],
                    "snapshot_seq": 20,
                    "events": [{"jsonrpc": "2.0", "method": "missed", "params": {"seq": 21}}],
                }
            ],
        )
        child_events = list(itertools.islice(terminal.events(children_of="t1b", reconnect_delay=0.0), 1))
        self.assertEqual([(e.ref, e.type) for e in child_events], [("t3b", "created")])

        fhc.configure_events(self.hc, scripts=None, follow=False)
        fhc.add_event(self.hc, "doc", None, data={"name": "spec-1", "version": 2})
        doc_events = list(itertools.islice(terminal.events(doc="spec*", reconnect_delay=0.0), 1))
        self.assertEqual([(e.type, e.ref, e.name) for e in doc_events], [("doc", "spec-1", "spec-1")])
        self.assertEqual(doc_events[0].data.get("version"), 2)

    def test_events_missed_resolves_children_of_parent_name_with_label_filter(self) -> None:
        # Parent does NOT carry the child label (`orc.role=child`), so `hc ls --all --label orc.role=child` omits it.
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t30",
            name="orc-probe-parent",
            status="idle",
            labels={"orc.probe": "1", "orc.project": "alpha"},
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t31",
            name="child-role-1",
            parent="t30",
            status="idle",
            labels={"orc.probe": "1", "orc.role": "child", "orc.project": "alpha"},
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t32",
            name="other-child",
            parent="t1b",
            status="idle",
            labels={"orc.probe": "1", "orc.role": "child", "orc.project": "alpha"},
        )
        fhc.configure_events(
            self.hc,
            scripts=[
                {
                    "snapshot": [],
                    "snapshot_seq": 30,
                    "events": [
                        {"jsonrpc": "2.0", "method": "missed", "params": {"seq": 31}},
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "seq": 32,
                                "terminal": "t31",
                                "type": "status",
                                "data": {"status": {"state": "working"}, "status_ms": 1700000005000},
                            },
                        },
                    ],
                }
            ],
        )
        got = list(
            itertools.islice(
                terminal.events(
                    children_of="orc-probe-parent",
                    label="orc.role=child",
                    reconnect=False,
                    timeout=5.0,
                ),
                2,
            )
        )
        self.assertEqual(
            [(e.ref, e.type, e.name, dict(e.labels)) for e in got],
            [
                ("t31", "created", "child-role-1", {"orc.probe": "1", "orc.role": "child", "orc.project": "alpha"}),
                ("t31", "status", "child-role-1", {"orc.probe": "1", "orc.role": "child", "orc.project": "alpha"}),
            ],
        )

        # Ambiguous finished parents sharing the same name cause `hc get <name>` to fail;
        # `_fetch_ls_snapshot` falls back to `hc ls --all --json` (unfiltered) to resolve parent addresses.
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t33",
            name="dup-parent",
            state="finished",
            labels={"orc.probe": "1", "orc.project": "alpha"},
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t34",
            name="dup-parent",
            state="finished",
            labels={"orc.probe": "1", "orc.project": "alpha"},
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t35",
            name="dup-child",
            parent="t34",
            status="idle",
            labels={"orc.probe": "1", "orc.role": "dup-child", "orc.project": "alpha"},
        )
        fhc.configure_events(
            self.hc,
            scripts=[
                {
                    "snapshot": [],
                    "snapshot_seq": 40,
                    "events": [{"jsonrpc": "2.0", "method": "missed", "params": {"seq": 41}}],
                }
            ],
        )
        dup_got = list(
            itertools.islice(
                terminal.events(
                    children_of="dup-parent",
                    label="orc.role=dup-child",
                    reconnect=False,
                    timeout=5.0,
                ),
                1,
            )
        )
        self.assertEqual([(e.ref, e.type, e.name) for e in dup_got], [("t35", "created", "dup-child")])

    def test_events_foreground_preserves_terminal_name_and_labels_replaces_deleted_keys(self) -> None:
        # 1) Reproduce real `hc`: run -> foreground("sh") -> `hc label <tid> k=` -> `hc kill <tid>`.
        launched = run.run(
            [
                "hc",
                "run",
                "--bg",
                "--no-parent",
                "--name",
                "orc-probe-ev",
                "--label",
                "orc.probe=1",
                "--label",
                "orc.tmp=keep",
                "--json",
                "--",
                "sh",
                "-c",
                "sleep 2",
            ],
            cwd=self.proj_a,
        )
        self.assertEqual(launched.code, 0, launched.err)
        tid = json.loads(launched.out)["address"]

        relabeled = run.run(["hc", "label", tid, "orc.tmp="], cwd=self.proj_a)
        self.assertEqual(relabeled.code, 0, relabeled.err)

        killed = run.run(["hc", "kill", tid], cwd=self.proj_a)
        self.assertEqual(killed.code, 0, killed.err)

        all_probe_events = list(
            itertools.islice(terminal.events(label="orc.probe=1", reconnect=False, timeout=5.0), 4)
        )
        self.assertEqual(
            [(e.type, e.ref, e.name, dict(e.labels), e.state) for e in all_probe_events],
            [
                ("created", tid, "orc-probe-ev", {"orc.probe": "1", "orc.tmp": "keep"}, "live"),
                ("foreground", tid, "orc-probe-ev", {"orc.probe": "1", "orc.tmp": "keep"}, "live"),
                ("labels", tid, "orc-probe-ev", {"orc.probe": "1"}, "live"),
                ("exit", tid, "orc-probe-ev", {"orc.probe": "1"}, "finished"),
            ],
        )

        # Filtering by `name="orc-probe-ev"` must NOT lose `labels` or `exit` after `foreground`.
        named_events = list(
            itertools.islice(
                terminal.events(label="orc.probe=1", name="orc-probe-ev", reconnect=False, timeout=5.0),
                4,
            )
        )
        self.assertEqual(
            [(e.type, e.name, dict(e.labels)) for e in named_events],
            [
                ("created", "orc-probe-ev", {"orc.probe": "1", "orc.tmp": "keep"}),
                ("foreground", "orc-probe-ev", {"orc.probe": "1", "orc.tmp": "keep"}),
                ("labels", "orc-probe-ev", {"orc.probe": "1"}),
                ("exit", "orc-probe-ev", {"orc.probe": "1"}),
            ],
        )

        # 2) Unnamed terminal must NOT adopt foreground process name `"sh"` as `ev.name`.
        anon = run.run(
            ["hc", "run", "--bg", "--no-parent", "--label", "orc.probe=anon", "--json", "--", "sh", "-c", "sleep 1"],
            cwd=self.proj_a,
        )
        self.assertEqual(anon.code, 0, anon.err)
        anon_tid = json.loads(anon.out)["address"]
        anon_evs = list(itertools.islice(terminal.events(label="orc.probe=anon", reconnect=False, timeout=5.0), 2))
        self.assertEqual([(e.type, e.ref, e.name) for e in anon_evs], [("created", anon_tid, None), ("foreground", anon_tid, None)])

        # 3) Deleting `orc.project` via `hc label` updates `ev.project`, and `status`/`turn` cannot overwrite `name`.
        proj_run = run.run(
            [
                "hc",
                "run",
                "--bg",
                "--no-parent",
                "--name",
                "orc-proj-ev",
                "--label",
                "orc.probe=proj",
                "--label",
                "orc.project=custom",
                "--json",
                "--",
                "sh",
                "-c",
                "sleep 1",
            ],
            cwd=self.proj_b,
        )
        self.assertEqual(proj_run.code, 0, proj_run.err)
        proj_tid = json.loads(proj_run.out)["address"]
        self.assertEqual(run.run(["hc", "label", proj_tid, "orc.project="], cwd=self.proj_b).code, 0)
        proj_evs = list(itertools.islice(terminal.events(label="orc.probe=proj", reconnect=False, timeout=5.0), 3))
        self.assertEqual(
            [(e.type, e.name, e.project, dict(e.labels)) for e in proj_evs],
            [
                ("created", "orc-proj-ev", "custom", {"orc.probe": "proj", "orc.project": "custom"}),
                ("foreground", "orc-proj-ev", "custom", {"orc.probe": "proj", "orc.project": "custom"}),
                ("labels", "orc-proj-ev", "beta", {"orc.probe": "proj"}),
            ],
        )

        fhc.configure_events(
            self.hc,
            scripts=[
                {
                    "events": [
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "seq": 50,
                                "terminal": "t1b",
                                "type": "status",
                                "data": {"name": "rogue-proc", "status": {"state": "working"}},
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "event",
                            "params": {
                                "seq": 51,
                                "terminal": "t1b",
                                "type": "turn",
                                "data": {"name": "rogue-turn", "turn": 1, "state": "idle"},
                            },
                        },
                    ],
                }
            ],
        )
        non_rename_evs = list(
            itertools.islice(terminal.events(terminal="t1b", reconnect=False, timeout=5.0), 2)
        )
        self.assertEqual([(e.type, e.name) for e in non_rename_evs], [("status", "orc-a1"), ("turn", "orc-a1")])

    def test_events_follow_stream_stops_cleanly_on_timeout(self) -> None:
        # 1) Follow stream receives live status change once subscribed (no wall-clock race or sleep loop).
        fhc.configure_events(self.hc, follow=True)
        seen: list[terminal.TerminalEvent] = []
        orig_read = hc_backend._read_lines_queued
        triggered = [False]

        def _read_and_trigger(proc, *, deadline, timed_out_flag=None):
            for idx, line in enumerate(orig_read(proc, deadline=deadline, timed_out_flag=timed_out_flag)):
                yield line
                if idx == 0 and not triggered[0]:
                    triggered[0] = True
                    fhc.set_status(self.hc, "t1b", "working")

        with mock.patch("orc.base._hc._read_lines_queued", side_effect=_read_and_trigger):
            for ev in terminal.events(timeout=5.0):
                seen.append(ev)
                if ev.ref == "t1b" and ev.type == "status" and ev.status == "working":
                    break
        self.assertTrue(triggered[0])
        self.assertTrue(any(e.ref == "t1b" and e.type == "status" and e.status == "working" for e in seen))

        # 2) Timeout exit stops cleanly (no disconnect error, no reconnect) without depending on wall-clock sleep.
        before_calls = len(fhc.events_calls(self.hc))

        def _fake_read_timeout(proc, *, deadline, timed_out_flag=None):
            if proc.stdout is not None:
                first_line = proc.stdout.readline()
                if first_line:
                    yield first_line
            if timed_out_flag is not None:
                timed_out_flag[0] = True

        with mock.patch("orc.base._hc._read_lines_queued", side_effect=_fake_read_timeout):
            timed_out_events = list(terminal.events(timeout=1.5))
        self.assertEqual(timed_out_events, [])
        self.assertEqual(len(fhc.events_calls(self.hc)), before_calls + 1)

    def test_events_unsupported_in_pure_herdr_world(self) -> None:
        herdr_state = self.tmp / "herdr" / "state.json"
        fh.new_world(herdr_state)
        fh.install_fake_herdr(herdr_state)
        fh.add_workspace(herdr_state, "w1", label="alpha", cwd=str(self.proj_a))
        fh.add_tab(herdr_state, "w1:t1", ws="w1", label="build")
        fh.add_pane(herdr_state, "w1:p1", tab="w1:t1", cwd=str(self.proj_a))
        with mock.patch.dict(os.environ, run.fake_env(), clear=False):
            os.environ.pop("HC_TERMINAL_ID", None)
            with mock.patch("shutil.which", side_effect=lambda cmd, *a, **kw: None if cmd == "hc" else "/bin/" + cmd):
                with self.assertRaises(terminal.TerminalError) as ctx:
                    terminal.events()
                self.assertEqual(ctx.exception.kind, "unsupported")


class EphemeralAndRmContrastTest(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="hc-ephem-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        env = mock.patch.dict(os.environ, {**run.fake_env(), "HC_TERMINAL_ID": "t1b"})
        env.start()
        self.addCleanup(env.stop)
        terminal._reset_hc_cooldown()
        hc_backend.forget_caches()

    def test_rm_no_parent_deletes_before_read_while_no_rm_preserves_until_explicit_rm(self) -> None:
        # Simulate real `hc --rm`: terminal finishes and auto-deletes -> subsequent `hc read` fails with not_found/gone.
        fhc.add_reaction(
            self.hc,
            on="run",
            who=None,
            then=[{"screen": "lost output\n", "state": "finished", "exit_code": 0}],
        )
        res_rm = run.run(["hc", "run", "--bg", "--rm", "--no-parent", "--json", "--", "echo", "x"], cwd=self.tmp)
        self.assertEqual(res_rm.code, 0, res_rm.err)
        tid_rm = json.loads(res_rm.out)["address"]
        read_after_rm = run.run(["hc", "read", tid_rm, "--json"], cwd=self.tmp)
        self.assertEqual(read_after_rm.code, 3)

        # Contrast with `--bg --no-parent` (no `--rm`): terminal stays readable until explicit `rm`.
        fhc.add_reaction(
            self.hc,
            on="run",
            who=None,
            then=[{"screen": "kept output\n", "state": "finished", "exit_code": 0}],
        )
        res_keep = run.run(["hc", "run", "--bg", "--no-parent", "--json", "--", "echo", "x"], cwd=self.tmp)
        self.assertEqual(res_keep.code, 0, res_keep.err)
        tid_keep = json.loads(res_keep.out)["address"]
        read_after_keep = run.run(["hc", "read", tid_keep, "--json"], cwd=self.tmp)
        self.assertEqual(read_after_keep.code, 0, read_after_keep.err)
        self.assertEqual(json.loads(read_after_keep.out)["text"], "kept output\n")
        rm_res = run.run(["hc", "rm", tid_keep, "--json"], cwd=self.tmp)
        self.assertEqual(rm_res.code, 0, rm_res.err)

    def test_run_ephemeral_nonzero_exit_and_finally_cleanup(self) -> None:
        fhc.add_reaction(
            self.hc,
            on="run",
            who=None,
            then=[{"screen": "diff --git a/x b/x\n", "state": "finished", "exit_code": 2}],
        )
        res = terminal.run_ephemeral(["git", "diff", "--exit-code"], cwd=self.tmp, timeout=5)
        self.assertEqual((res.output, res.exit_code, res.reason, res.cleaned), ("diff --git a/x b/x\n", 2, "exit", True))
        self.assertEqual(len(fhc.removed(self.hc)), 1)


class GitHubConditionalChangesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="gh-cond-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = self.tmp / "gh" / "state.json"
        fg.new_world(self.state, repo="o/r")
        fg.set_quota(self.state, "core", remaining=50)
        fg.install_fake_gh(self.state)
        env = mock.patch.dict(os.environ, {**run.fake_env(), "HOME": str(self.tmp / "home")})
        env.start()
        self.addCleanup(env.stop)

    def test_conditional_get_and_recent_changes_preserve_cache_on_304(self) -> None:
        fg.add_issue(self.state, 10, title="issue ten", state="OPEN", labels=("triage", "ci"))
        fg.add_pr(self.state, 11, title="pr eleven", state="OPEN", head_ref="b1", head_sha="a" * 40)

        r1 = github.recent_changes(repo="o/r", state="all")
        self.assertFalse(r1.not_modified)
        self.assertEqual(r1.status, 200)
        self.assertEqual(set(r1.labels), {"triage", "ci"})
        self.assertEqual(fg.spent(self.state, "core"), 1)

        r2 = github.recent_changes(repo="o/r", state="all")
        self.assertTrue(r2.not_modified)
        self.assertTrue(r2.from_cache)
        self.assertEqual(r2.status, 304)
        self.assertEqual(r2.etag, r1.etag)
        self.assertEqual(r2.items, r1.items)
        self.assertEqual(fg.spent(self.state, "core"), 1)

        fg.add_issue(self.state, 12, title="new issue", state="OPEN", labels=("bug",))
        r3 = github.recent_changes(repo="o/r", state="all")
        self.assertFalse(r3.not_modified)
        self.assertEqual(r3.status, 200)
        self.assertIn(12, [i["number"] for i in r3.items])
        self.assertEqual(fg.spent(self.state, "core"), 2)


class TranscriptAndAsksIsolationTest(unittest.TestCase):
    def test_transcript_formats_strips_hc_tags_and_preserves_board_auto_wake(self) -> None:
        auto_msg = {
            "type": "user",
            "origin": {"kind": "human"},
            "message": {"content": "【看板自动消息】请汇报最新进度"},
        }
        parsed_auto = list(transcript_formats.PARSERS["claude"](auto_msg))
        self.assertEqual(parsed_auto, [transcript_formats.Message("user", "【看板自动消息】请汇报最新进度")])

        hc_injected = {
            "type": "user",
            "origin": {"kind": "human"},
            "message": {"content": '<hc event="status" from="t1">working -> idle</hc>'},
        }
        self.assertEqual(list(transcript_formats.PARSERS["claude"](hc_injected)), [transcript_formats.Message("event", "")])

        hc_wrapped_board = {
            "type": "user",
            "origin": {"kind": "human"},
            "message": {"content": '<hc-meta seq="1"/>\n【看板自动消息】请检查测试'},
        }
        self.assertEqual(
            list(transcript_formats.PARSERS["claude"](hc_wrapped_board)),
            [transcript_formats.Message("user", "【看板自动消息】请检查测试")],
        )

        non_human_event = {
            "type": "user",
            "origin": {"kind": "hc"},
            "message": {"content": "background worker exited"},
        }
        self.assertEqual(list(transcript_formats.PARSERS["claude"](non_human_event)), [transcript_formats.Message("event", "")])

        queued_hc = {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "commandMode": "prompt",
                "origin": {"kind": "human"},
                "prompt": '<hc type="turn"/>',
            },
        }
        self.assertEqual(list(transcript_formats.PARSERS["claude"](queued_hc)), [transcript_formats.Message("event", "")])

        codex_hc = {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "item": {"type": "UserMessage", "content": '<hc type="event">done</hc>'},
            },
        }
        self.assertEqual(list(transcript_formats.PARSERS["codex"](codex_hc)), [transcript_formats.Message("event", "")])

    def test_verify_and_asks_ledger_handle_hc_send_and_auto_wake_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "claude.jsonl"
            sent = "【看板自动消息】请确认进度并提交检查结果"
            records = [
                {
                    "type": "user",
                    "uuid": "u-hc",
                    "timestamp": "2026-01-01T00:00:05Z",
                    "origin": {"kind": "hc"},
                    "message": {"content": f'<hc event="note">{sent}</hc>'},
                },
                {
                    "type": "user",
                    "uuid": "u-real",
                    "timestamp": "2026-01-01T00:00:10Z",
                    "origin": {"kind": "human"},
                    "message": {"content": f'<hc-wrap seq="2"/>\r\n{sent}\r\n'},
                },
            ]
            tf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

            class _FakeLocator:
                def find(self, _agent):
                    return str(tf)

            class _FakeInferrer:
                locator = _FakeLocator()

            class _FakePoller:
                inferrer = _FakeInferrer()
                snap = {"agents": [{"pane_id": "t1b", "agent": "claude"}]}

            res = verify.check_transcript(
                {"pane": "t1b", "sent_text": sent, "sending_ts": 1767225600.0},
                poller=_FakePoller(),
            )
            self.assertEqual(res["proof"], "b")
            self.assertEqual(res["uuid"], "u-real")

            # Clean transcript line matched against sent_text carrying <hc> tags, \r\n, and padding.
            res_dirty_sent = verify.check_transcript(
                {
                    "pane": "t1b",
                    "sent_text": f'  <hc-meta seq="3"/>\r\n{sent}\r\n  ',
                    "sending_ts": 1767225600.0,
                },
                poller=_FakePoller(),
            )
            self.assertEqual(res_dirty_sent["proof"], "b")
            self.assertEqual(res_dirty_sent["uuid"], "u-real")

            # Clean sent_text matched against a human transcript record carrying \r\n and padding (no <hc> tag).
            tf_crlf = Path(td) / "claude-crlf.jsonl"
            clean_multiline = "第一行说明\n第二行请核对结果"
            tf_crlf.write_text(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u-crlf",
                        "timestamp": "2026-01-01T00:00:15Z",
                        "origin": {"kind": "human"},
                        "message": {"content": "  第一行说明\r\n第二行请核对结果\r\n  "},
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            class _CrlfLocator:
                def find(self, _agent):
                    return str(tf_crlf)

            class _CrlfInferrer:
                locator = _CrlfLocator()

            class _CrlfPoller:
                inferrer = _CrlfInferrer()
                snap = {"agents": [{"pane_id": "t1b", "agent": "claude"}]}

            res_crlf = verify.check_transcript(
                {"pane": "t1b", "sent_text": clean_multiline, "sending_ts": 1767225600.0},
                poller=_CrlfPoller(),
            )
            self.assertEqual(res_crlf["proof"], "b")
            self.assertEqual(res_crlf["uuid"], "u-crlf")

            # Raw length >= 10 only because of <hc> tag + whitespace; _clean_verify_text must reject as too short.
            too_short = verify.check_transcript(
                {"pane": "t1b", "sent_text": '<hc-meta seq="9"/>  short  ', "sending_ts": 1767225600.0},
                poller=_CrlfPoller(),
            )
            self.assertIsNone(too_short["proof"])
            self.assertEqual(too_short["reason"], "短句或按键，核对不了")

        # Codex non-owner metadata injection without <hc>/non-human origin stays skipped (no event turn).
        codex_meta_ctx = {
            "type": "event_msg",
            "internal_chat_message_metadata_passthrough": {
                "content_item_metadata": [{"provenance": {"type": "context"}}],
            },
            "payload": {
                "type": "item_completed",
                "item": {"type": "UserMessage", "content": "AGENTS instructions"},
            },
        }
        self.assertEqual(list(transcript_formats.PARSERS["codex"](codex_meta_ctx)), [])

        # asks_ledger preserves NON_OWNER_PREFIXES contract parity while excluding board/notice/<hc>/non-human.
        self.assertEqual(asks_ledger.NON_OWNER_PREFIXES, ("TAKEOVER ", "RESUME：", "<task-notification>", "<bash-input>", "!"))
        self.assertFalse(asks_ledger.is_owner_message({"text": "【看板自动消息】自动唤醒"}))
        self.assertFalse(asks_ledger.is_owner_message({"text": "来自 worker 的通知：已完成"}))
        self.assertFalse(asks_ledger.is_owner_message({"text": '<hc event="turn">1</hc>'}))
        self.assertFalse(asks_ledger.is_owner_message({"text": "system note", "origin": {"kind": "hc"}}))
        self.assertFalse(asks_ledger.is_owner_message({"text": "event text", "role": "event"}))
        self.assertTrue(asks_ledger.is_owner_message({"text": "帮我看看测试结果", "origin": {"kind": "human"}, "role": "user"}))
        self.assertEqual(asks_ledger.not_new_words('<hc event="status"/>'), "other_source")
        self.assertEqual(asks_ledger.not_new_words("【看板自动消息】你好"), "other_source")


if __name__ == "__main__":
    unittest.main()
