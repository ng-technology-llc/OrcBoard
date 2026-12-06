"""Urgent lead_wake outbox & AutoNotify/autoresume invariants tests (#247)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

import act.lead_wake as lead_wake_act
from act import outbox, sendlog, verify
import auto_notify
import autoresume
from orc.base.terminal import TerminalError
import readonly
import store.db as store_db
import store.state


class _IsolatedBoardState:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.old_state_path = store.state.STATE_PATH
        self.old_send_log = sendlog.SEND_LOG
        self.old_readonly = readonly.ENABLED
        self.old_last_prune = outbox._last_prune
        self.old_recovered_gen = outbox._recovered_generation

    def __enter__(self):
        store_db.close_db()
        state_dir = self.tmp / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        store.state.STATE_PATH = state_dir / "state.json"
        sendlog.SEND_LOG = state_dir / "sends.jsonl"
        readonly.ENABLED = False
        outbox._last_prune = 0.0
        outbox._recovered_generation = None
        store_db.open_db()
        return self

    def __exit__(self, *_exc):
        store_db.close_db()
        readonly.ENABLED = self.old_readonly
        store.state.STATE_PATH = self.old_state_path
        sendlog.SEND_LOG = self.old_send_log
        outbox._last_prune = self.old_last_prune
        outbox._recovered_generation = self.old_recovered_gen


class TestOutboxLeadWake(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.env = _IsolatedBoardState(self.tmp)
        self.env.__enter__()
        self.addCleanup(self._tmpdir.cleanup)
        self.addCleanup(self.env.__exit__, None, None, None)

    def test_lead_wake_kind_and_held_view_exclusion(self):
        self.assertIn("lead_wake", outbox.KINDS)
        self.assertIn("lead_wake", outbox.AUTO_KINDS)
        self.assertNotIn("lead_wake", outbox.WINDOW_KINDS)
        self.assertNotIn("lead_wake", outbox.IDLE_KINDS)

        item = outbox.put_item(
            {"id": "lw-1", "project": "demo", "pane": "w1:p1", "kind": "lead_wake", "text": "【看板自动消息】test"},
            now=1000.0,
            status="held_for_idle",
        )
        self.assertEqual(item["kind"], "lead_wake")
        self.assertIsNone(outbox.held_view("demo", now=1001.0))

        with self.assertRaises(outbox.HeldGone):
            outbox.withdraw("lw-1", now=1002.0)
        with self.assertRaises(outbox.HeldGone):
            outbox.edit("lw-1", "modified", now=1003.0)

    def test_urgent_wake_bypasses_auto_notify_and_30m_throttle_via_sendlog_terminal(self):
        an = auto_notify.AutoNotify(
            data={"enabled": False, "last": {"demo|relays": 1000.0}, "episodes": {}}
        )
        self.assertFalse(an.enabled)
        self.assertLess(100.0, auto_notify.THROTTLE_SECONDS)

        sent_calls = []

        def fake_terminal_send(pane, text):
            origin = sendlog.current_origin()
            sent_calls.append((pane, text, origin))

        with mock.patch("orc.base.terminal.send", side_effect=fake_terminal_send):
            item = lead_wake_act.send_lead_wake(
                "demo",
                "w1:p1",
                "工人 orc-x1 blocked",
                dedup_key="s1:demo:w2:1",
                kind="worker_alert",
                source="lead_wake:worker_alert",
                now=1005.0,
            )

        self.assertIsNotNone(item)
        self.assertEqual(item["status"], "delivered")
        self.assertEqual(item["proof"], "a")
        self.assertEqual(len(sent_calls), 1)
        pane, text, origin = sent_calls[0]
        self.assertEqual(pane, "w1:p1")
        self.assertTrue(text.startswith("【看板自动消息】"))
        self.assertEqual(origin[0], "lead_wake:worker_alert")
        self.assertEqual(origin[1], "demo")
        self.assertTrue(sendlog.SEND_LOG.is_file())
        self.assertTrue(lead_wake_act.was_woken("s1:demo:w2:1"))

    def test_outbox_send_now_remote_stale_60s_and_verifying_120s_preserved(self):
        self.assertEqual(outbox.REMOTE_STALE_SECONDS, 60)
        self.assertEqual(verify.VERIFY_SECONDS, 120)

        # Remote item without marker respects 60s REMOTE_STALE_SECONDS ("draft_wait")
        outbox.put_item(
            {"id": "rem-1", "project": "demo", "pane": "box2/p9", "kind": "chat", "text": "hello remote"},
            now=2000.0,
            status="held_for_idle",
        )
        self.assertEqual(outbox.remote_ready(now=2060.0), [])
        stale_ready = outbox.remote_ready(now=2061.0)
        self.assertEqual([i["id"] for i in stale_ready], ["rem-1"])
        rem_res = outbox.send_remote("rem-1", now=2061.0, machines=[])
        self.assertEqual(rem_res["status"], "undelivered")
        self.assertEqual(rem_res["reason"], outbox.REMOTE_NOT_SENT)

        # Immediate typed_nothing error raises TerminalError and marks undelivered
        with mock.patch("orc.base.terminal.send", side_effect=TerminalError("missing pane", kind="missing")):
            with self.assertRaises(TerminalError):
                outbox.send_now(
                    {"id": "lw-err", "project": "demo", "pane": "w1:p1", "kind": "lead_wake", "text": "【看板自动消息】fail"},
                    now=2100.0,
                )
        err_row = outbox.get_item("lw-err")
        self.assertEqual(err_row["status"], "undelivered")

        # Ambiguous failure moves to verifying and expires to uncertain past 120s
        with mock.patch("orc.base.terminal.send", side_effect=TerminalError("timeout", kind="timeout")):
            ver_item = outbox.send_now(
                {"id": "lw-ver", "project": "demo", "pane": "w1:p1", "kind": "lead_wake", "text": "【看板自动消息】verify"},
                now=3000.0,
            )
        self.assertEqual(ver_item["status"], "verifying")

        with mock.patch.object(verify, "checkable", return_value=False), mock.patch.object(
            verify, "check_transcript", return_value={"pending": True, "proof": None}
        ):
            outbox.tick(None, now=3119.0)
            self.assertEqual(outbox.get_item("lw-ver")["status"], "verifying")
            outbox.tick(None, now=3121.0)
            self.assertEqual(outbox.get_item("lw-ver")["status"], "uncertain")

        # Transcript proof "b" within 120s promotes verifying -> delivered
        with mock.patch("orc.base.terminal.send", side_effect=TerminalError("timeout", kind="timeout")):
            ver_ok = outbox.send_now(
                {"id": "lw-ver-ok", "project": "demo", "pane": "w1:p1", "kind": "lead_wake", "text": "【看板自动消息】proof"},
                now=4000.0,
            )
        self.assertEqual(ver_ok["status"], "verifying")
        with mock.patch.object(
            verify, "check_transcript", return_value={"proof": "b", "uuid": "u-1", "matched_at": "2026-01-01T00:00:00Z"}
        ):
            outbox.tick(None, now=4010.0)
        self.assertEqual(outbox.get_item("lw-ver-ok")["status"], "delivered")
        self.assertEqual(outbox.get_item("lw-ver-ok")["proof"], "b")

    def test_readonly_isolation_blocks_lead_wake(self):
        readonly.ENABLED = True
        with mock.patch("orc.base.terminal.send") as send_mock:
            with self.assertRaises(TerminalError) as ctx1:
                outbox.put_item(
                    {"id": "lw-ro-1", "project": "demo", "pane": "w1:p1", "kind": "lead_wake", "text": "【看板自动消息】x"},
                    now=1000.0,
                )
            self.assertEqual(ctx1.exception.kind, "readonly")
            with self.assertRaises(TerminalError) as ctx2:
                lead_wake_act.send_lead_wake("demo", "w1:p1", "test wake", now=1000.0)
            self.assertEqual(ctx2.exception.kind, "readonly")
            send_mock.assert_not_called()
        self.assertEqual(outbox.list_items("demo"), [])

    def test_autoresume_signal5_and_lead_wake_co_deliver_without_throttle(self):
        self.assertIn("resume", outbox.AUTO_KINDS)
        self.assertIn("lead_wake", outbox.AUTO_KINDS)
        self.assertIsNotNone(autoresume.READING_MESSAGE)

        sent = []

        class _Poller:
            snap = {"agents": [{"pane_id": "w1:p1", "agent_status": "working"}]}

            def _held_state(self):
                return {"idle_since": {}}

        with mock.patch("orc.base.terminal.send", side_effect=lambda pane, text: sent.append((pane, text))):
            outbox.put_item(
                {"id": "res-1", "project": "demo", "pane": "w1:p2", "kind": "resume", "text": autoresume.READING_MESSAGE},
                now=5000.0,
                status="held_for_idle",
            )
            outbox.deliver_project("demo", now=5000.0, lead_idle=False, poller=_Poller())
            lead_wake_act.send_lead_wake(
                "demo",
                "w1:p1",
                "工人 blocked",
                dedup_key="s1:demo:w2:2",
                kind="worker_alert",
                now=5001.0,
            )

        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0][0], "w1:p2")
        self.assertEqual(sent[1][0], "w1:p1")
        self.assertIsNone(outbox.held_view("demo", now=5002.0))

    def test_send_lead_wake_records_only_a_confirmed_delivery(self):
        cases = (
            ("verifying", {"status": "verifying"}),
            ("uncertain", {"status": "uncertain"}),
            ("held_for_idle", {"status": "held_for_idle"}),
            ("no status", {}),
            ("not a mapping", None),
        )
        for label, extra in cases:
            with self.subTest(send_now=label):
                dkey = f"s1:demo:w2:{label}"

                def fake_send(raw, *, _extra=extra, _label=label, **_kw):
                    return None if _extra is None else {"id": f"lw-{_label}", **_extra, **raw}

                item = lead_wake_act.send_lead_wake(
                    "demo",
                    "w1:p1",
                    "工人 orc-x1 blocked",
                    dedup_key=dkey,
                    kind="worker_alert",
                    now=1100.0,
                    send_now_fn=fake_send,
                )
                self.assertIsNone(item)
                self.assertIsNone(lead_wake_act.get_wake_record(dkey))
                self.assertFalse(lead_wake_act.was_woken(dkey))

        # A confirmed delivery returns the item and records it with its outbox id.
        item = lead_wake_act.send_lead_wake(
            "demo",
            "w1:p1",
            "工人 orc-x1 blocked",
            dedup_key="s1:demo:w2:ok",
            kind="worker_alert",
            now=1110.0,
            send_now_fn=lambda raw, **_kw: {"id": "lw-ok", "status": "delivered", **raw},
        )
        self.assertEqual(item["status"], "delivered")
        self.assertEqual(lead_wake_act.get_wake_record("s1:demo:w2:ok")["meta"]["outbox_id"], "lw-ok")

    def test_blocked_terminal_send_through_real_outbox_stays_unrecorded_and_retries(self):
        # hc refuses to type into a blocked terminal with a non-typed-nothing error, so the outbox item is
        # not delivered (verifying/uncertain): the wake must not count as sent nor be deduplicated later.
        runner = lead_wake_act.LeadWakeRunner(
            use_events=False,
            snapshot_fn=lambda: {
                "agents": [{"pane_id": "w1:p1", "name": "lead-demo", "agent_status": "idle"}],
                "panes": [],
                "workspaces": [],
            },
        )
        dkey = "s1:demo:w2:3"
        wake = {
            "project_key": "demo",
            "lead_pane": "w1:p1",
            "text": "工人 orc-x3 blocked",
            "dedup_key": dkey,
            "kind": "worker_alert",
        }
        blocked = TerminalError("终端处于阻塞状态", kind="error")
        with mock.patch("orc.base.terminal.send", side_effect=blocked):
            direct = lead_wake_act.send_lead_wake(
                "demo", "w1:p1", "工人 orc-x3 blocked", dedup_key=dkey, kind="worker_alert", now=6000.0
            )
            self.assertIsNone(direct)
            self.assertFalse(lead_wake_act.was_woken(dkey))
            self.assertEqual(runner._deliver_wake_status(**wake, now=6010.0), "failed")
        self.assertFalse(lead_wake_act.was_woken(dkey))

        typed = []
        with mock.patch("orc.base.terminal.send", side_effect=lambda pane, text: typed.append((pane, text))):
            self.assertEqual(runner._deliver_wake_status(**wake, now=6020.0), "sent")
            self.assertEqual(runner._deliver_wake_status(**wake, now=6030.0), "deduped")
        self.assertEqual(len(typed), 1, typed)
        self.assertEqual(typed[0][0], "w1:p1")
        self.assertTrue(lead_wake_act.was_woken(dkey))


if __name__ == "__main__":
    unittest.main()
