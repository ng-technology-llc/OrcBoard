"""Tests for layer-1 lead monitor rules, metrics collection, isolated store, and planned_count (#249)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collect import lead_metrics
from domain import lead_monitor
from store import lead_monitor as monitor_store
from tools import contract_check

ROOT = Path(__file__).resolve().parents[1]
REQUESTS_SCRIPT = ROOT / "skills" / "lead" / "scripts" / "requests.py"
SCHEMA_PATHS = (
    ROOT / "docs" / "contract" / "schemas" / "requests.schema.json",
    ROOT / "skills" / "lead" / "contract" / "docs" / "contract" / "schemas" / "requests.schema.json",
)


def _valid_requests_doc(requests_list: list[dict]) -> dict:
    return {
        "version": 1,
        "lead": {
            "name": "lead-test",
            "pane": "w1:p1",
            "updated_at": "2026-12-01T10:00:00+00:00",
        },
        "updated_at": "2026-12-01T10:00:00+00:00",
        "requests": requests_list,
    }


def _run_requests_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REQUESTS_SCRIPT), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


class LeadMonitorDomainTest(unittest.TestCase):
    def test_auto_wake_due_and_post_wake_red_escalation(self):
        base_now = 1_764_600_000.0
        blocked_start = lead_monitor.format_utc_z(base_now)

        below = lead_monitor.evaluate(
            now=base_now + 1199,
            waiting_blocked=True,
            waiting_since=blocked_start,
            wake_sent_at=None,
        )
        self.assertFalse(below["auto_wake_due"])
        self.assertEqual(below["level"], "normal")

        due = lead_monitor.evaluate(
            now=base_now + 1200,
            waiting_blocked=True,
            waiting_since=blocked_start,
            wake_sent_at=None,
        )
        self.assertTrue(due["auto_wake_due"])
        self.assertEqual(due["level"], "normal")

        non_wait = lead_monitor.evaluate(
            now=base_now + 3600,
            waiting_blocked=False,
            waiting_since=blocked_start,
            wake_sent_at=None,
        )
        self.assertFalse(non_wait["auto_wake_due"])
        self.assertEqual(non_wait["level"], "normal")

        wake_ts = base_now + 1200
        wake_iso = lead_monitor.format_utc_z(wake_ts)
        recheck_wait = lead_monitor.evaluate(
            now=wake_ts + 599,
            waiting_blocked=True,
            waiting_since=blocked_start,
            wake_sent_at=wake_iso,
            last_response_at=lead_monitor.format_utc_z(wake_ts - 60),
        )
        self.assertFalse(recheck_wait["auto_wake_due"])
        self.assertEqual(recheck_wait["level"], "normal")

        for resp_ts in (None, wake_ts - 1, wake_ts):
            resp_iso = None if resp_ts is None else lead_monitor.format_utc_z(resp_ts)
            escalated = lead_monitor.evaluate(
                now=wake_ts + 600,
                waiting_blocked=True,
                waiting_since=blocked_start,
                wake_sent_at=wake_iso,
                last_response_at=resp_iso,
            )
            self.assertFalse(escalated["auto_wake_due"])
            self.assertEqual(escalated["level"], "red")
            self.assertEqual(
                [r["key"] for r in escalated["reasons"]],
                [lead_monitor.REASON_WAKE_UNRESPONSIVE],
            )

        recovered = lead_monitor.evaluate(
            now=wake_ts + 600,
            waiting_blocked=True,
            waiting_since=blocked_start,
            wake_sent_at=wake_iso,
            last_response_at=lead_monitor.format_utc_z(wake_ts + 1),
        )
        self.assertFalse(recovered["auto_wake_due"])
        self.assertEqual(recovered["level"], "normal")
        self.assertEqual(recovered["reasons"], [])

    def test_consecutive_review_fail_streak_and_project_isolation(self):
        now_ts = 1_764_600_000.0
        records_two = [
            {"project": "proj-a", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 300), "issue": 1},
            {"project": "proj-b", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 250), "issue": 99},
            {"project": "proj-a", "round": 2, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 200), "issue": 1},
            {"project": "proj-a", "kind": "delivery", "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 100), "issue": 1},
        ]
        res_two = lead_monitor.evaluate(
            now=now_ts,
            project="proj-a",
            review_records=records_two,
            min_first_round_samples=10,
        )
        self.assertEqual(res_two["metrics"]["consecutive_review_fails"], 2)
        self.assertEqual(res_two["level"], "normal")

        records_reset = list(records_two) + [
            {"project": "proj-a", "round": 3, "verdict": "PASS", "timestamp": lead_monitor.format_utc_z(now_ts - 150), "issue": 1},
            {"project": "proj-a", "round": 2, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 50), "issue": 2},
            {"project": "proj-a", "round": 2, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 20), "issue": 3},
        ]
        res_reset = lead_monitor.evaluate(
            now=now_ts,
            project="proj-a",
            review_records=records_reset,
            min_first_round_samples=10,
        )
        self.assertEqual(res_reset["metrics"]["consecutive_review_fails"], 2)
        self.assertEqual(res_reset["level"], "normal")

        # Out-of-order timestamps: 3rd chronological FAIL pushes streak to 3 -> red.
        records_three = [
            {"project": "proj-a", "round": 2, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 10), "issue": 4},
            {"project": "proj-a", "round": 2, "verdict": "PASS", "timestamp": lead_monitor.format_utc_z(now_ts - 500), "issue": 1},
            {"project": "proj-a", "round": 2, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 20), "issue": 3},
            {"project": "proj-a", "round": 2, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 30), "issue": 2},
        ]
        res_three = lead_monitor.evaluate(
            now=now_ts,
            project="proj-a",
            review_records=records_three,
        )
        self.assertEqual(res_three["metrics"]["consecutive_review_fails"], 3)
        self.assertEqual(res_three["level"], "red")
        self.assertEqual(
            [r["key"] for r in res_three["reasons"]],
            [lead_monitor.REASON_CONSECUTIVE_FAIL],
        )

    def test_first_round_fail_rate_boundaries_and_sample_guard(self):
        now_ts = 1_764_600_000.0
        single = [
            {"project": "proj-a", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 60), "issue": 1}
        ]
        self.assertEqual(lead_monitor.evaluate(now=now_ts, project="proj-a", review_records=single)["level"], "normal")

        half = [
            {"project": "proj-a", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 120), "issue": 1},
            {"project": "proj-a", "round": 1, "verdict": "PASS", "timestamp": lead_monitor.format_utc_z(now_ts - 60), "issue": 2},
            {"project": "proj-a", "round": 2, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 30), "issue": 2},
            {"project": "proj-a", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 10 * 86400), "issue": 3},
        ]
        res_half = lead_monitor.evaluate(now=now_ts, project="proj-a", review_records=half)
        self.assertEqual(res_half["metrics"]["first_round_total"], 2)
        self.assertEqual(res_half["metrics"]["first_round_failed"], 1)
        self.assertEqual(res_half["level"], "normal")

        over_half = half[:2] + [
            {"project": "proj-a", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 10), "issue": 4},
        ]
        res_amber = lead_monitor.evaluate(now=now_ts, project="proj-a", review_records=over_half)
        self.assertEqual(res_amber["metrics"]["first_round_total"], 3)
        self.assertEqual(res_amber["metrics"]["first_round_failed"], 2)
        self.assertEqual(res_amber["level"], "amber")
        self.assertEqual(
            [r["key"] for r in res_amber["reasons"]],
            [lead_monitor.REASON_FIRST_ROUND_FAIL_RATE],
        )

    def test_first_round_fail_rate_excludes_invalid_timestamps_when_windowed(self):
        now_ts = 1_764_600_000.0
        records = [
            {"project": "proj-a", "round": 1, "verdict": "FAIL", "issue": 1},
            {"project": "proj-a", "round": 1, "verdict": "FAIL", "timestamp": "bad-ts", "issue": 2},
        ]

        windowed = lead_monitor.evaluate_review_stats(
            records,
            now=now_ts,
            project="proj-a",
            recent_window_seconds=3600,
        )
        self.assertEqual(windowed["first_round_total"], 0)
        self.assertEqual(windowed["first_round_failed"], 0)
        self.assertIsNone(windowed["first_round_fail_rate"])
        self.assertFalse(windowed["first_round_fail_triggered"])

        evaluated = lead_monitor.evaluate(
            now=now_ts,
            project="proj-a",
            review_records=records,
            recent_window_seconds=3600,
        )
        self.assertEqual(evaluated["metrics"]["first_round_total"], 0)
        self.assertEqual(evaluated["metrics"]["first_round_failed"], 0)
        self.assertEqual(evaluated["level"], "normal")

        unwindowed = lead_monitor.evaluate_review_stats(
            records,
            now=now_ts,
            project="proj-a",
            recent_window_seconds=None,
        )
        self.assertEqual(unwindowed["first_round_total"], 2)
        self.assertEqual(unwindowed["first_round_failed"], 2)
        self.assertEqual(unwindowed["first_round_fail_rate"], 1.0)
        self.assertTrue(unwindowed["first_round_fail_triggered"])

    def test_issue_expansion_boundaries_dedupe_and_ended_requests(self):
        now_ts = 1_764_600_000.0
        requests = [
            {"id": "R1", "state": "doing", "planned_count": 2, "issues": [1, 1, 2, 3]},
            {"id": "R2", "state": "done", "planned_count": 1, "issues": [10, 11, 12]},
            {"id": "R3", "state": "doing", "issues": [20, 21, 22, 23]},
        ]
        exact_half = lead_monitor.evaluate(now=now_ts, requests=requests)
        self.assertEqual(exact_half["level"], "normal")
        self.assertEqual(exact_half["metrics"]["expanded_requests"], [])

        requests[0]["issues"] = [1, 2, 3, 4]
        expanded = lead_monitor.evaluate(now=now_ts, requests=requests)
        self.assertEqual(expanded["level"], "amber")
        self.assertEqual([r["key"] for r in expanded["reasons"]], [lead_monitor.REASON_ISSUE_EXPANSION])
        self.assertEqual(expanded["metrics"]["expanded_requests"][0]["actual_count"], 4)

    def test_stale_pr_boundaries_and_awaiting_approval_exclusion(self):
        now_ts = 1_764_600_000.0
        prs = [
            {"number": 10, "state": "OPEN", "updated_at": lead_monitor.format_utc_z(now_ts - 5400)},
            {
                "number": 11,
                "state": "OPEN",
                "updated_at": lead_monitor.format_utc_z(now_ts - 36000),
                "awaiting_approval": True,
            },
            {
                "number": 12,
                "state": "OPEN",
                "updated_at": lead_monitor.format_utc_z(now_ts - 36000),
                "labels": ["awaiting-approval"],
            },
            {
                "number": 13,
                "state": "MERGED",
                "updated_at": lead_monitor.format_utc_z(now_ts - 36000),
            },
        ]
        at_limit = lead_monitor.evaluate(now=now_ts, open_prs=prs)
        self.assertEqual(at_limit["level"], "normal")

        prs[0]["updated_at"] = lead_monitor.format_utc_z(now_ts - 5401)
        stale = lead_monitor.evaluate(now=now_ts, open_prs=prs)
        self.assertEqual(stale["level"], "amber")
        self.assertEqual([r["key"] for r in stale["reasons"]], [lead_monitor.REASON_STALE_PR])
        self.assertEqual([p["number"] for p in stale["metrics"]["stale_prs"]], [10])

    def test_precedence_and_ignore_fingerprint_reset(self):
        now_ts = 1_764_600_000.0
        base_prs = [{"number": 10, "state": "OPEN", "updated_at": lead_monitor.format_utc_z(now_ts - 7200)}]
        first = lead_monitor.evaluate(now=now_ts, open_prs=base_prs)
        stale_fp = first["raw_reasons"][0]["fingerprint"]

        suppressed = lead_monitor.evaluate(
            now=now_ts,
            open_prs=base_prs,
            ignored={lead_monitor.REASON_STALE_PR: {"fingerprint": stale_fp}},
        )
        self.assertEqual(suppressed["raw_level"], "amber")
        self.assertEqual(suppressed["level"], "normal")
        self.assertEqual(suppressed["reasons"], [])
        self.assertEqual([r["key"] for r in suppressed["suppressed_reasons"]], [lead_monitor.REASON_STALE_PR])
        self.assertEqual(suppressed["reset_ignored_keys"], [])

        more_prs = base_prs + [{"number": 15, "state": "OPEN", "updated_at": lead_monitor.format_utc_z(now_ts - 7200)}]
        changed = lead_monitor.evaluate(
            now=now_ts,
            open_prs=more_prs,
            ignored={lead_monitor.REASON_STALE_PR: {"fingerprint": stale_fp}},
        )
        self.assertEqual(changed["level"], "amber")
        self.assertEqual(changed["reset_ignored_keys"], [lead_monitor.REASON_STALE_PR])

        both = lead_monitor.evaluate(
            now=now_ts,
            open_prs=more_prs,
            waiting_blocked=True,
            waiting_since=lead_monitor.format_utc_z(now_ts - 2000),
            wake_sent_at=lead_monitor.format_utc_z(now_ts - 600),
        )
        self.assertEqual(both["level"], "red")


class LeadMetricsCollectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-metrics-test-")).resolve()
        self.addCleanup(lambda: self._cleanup())

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_collect_uses_lead_state_dir_and_reads_local_coord_files(self):
        lead_state = self.tmp / "lead-state"
        lead_state.mkdir()
        now_ts = 1_764_600_000.0
        stats_lines = [
            json.dumps({"project": "orc", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 300), "issue": 1}),
            json.dumps({"project": "orc", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 200), "issue": 2}),
            json.dumps({"project": "other", "round": 1, "verdict": "FAIL", "timestamp": lead_monitor.format_utc_z(now_ts - 100), "issue": 3}),
            "not-json-line",
        ]
        (lead_state / "review-stats.jsonl").write_text("\n".join(stats_lines) + "\n", encoding="utf-8")

        coord = self.tmp / "repo" / ".claude" / "coord"
        coord.mkdir(parents=True)
        (coord / "requests.json").write_text(
            json.dumps(
                _valid_requests_doc([
                    {
                        "id": "R1",
                        "said": "Owner request",
                        "said_at": "2026-12-01T08:00:00+00:00",
                        "state": "doing",
                        "title": "Demo",
                        "now": "In progress",
                        "next": "Continue",
                        "issues": [1, 2, 3, 4],
                        "planned_count": 2,
                    }
                ])
            ),
            encoding="utf-8",
        )
        (coord / "decisions.md").write_text("# Decisions\n- Decision 1\n- Decision 2\n", encoding="utf-8")
        (coord / "dispatch-paused.json").write_text(
            json.dumps({"paused": True, "pause_merge": False, "reason": "manual check"}),
            encoding="utf-8",
        )
        (coord / "relay-12.json").write_text(
            json.dumps({
                "issue": 12,
                "step": "woken",
                "stage_times": {
                    "wakes": [{"reason": "blocked", "woken_at": lead_monitor.format_utc_z(now_ts - 1500)}]
                },
            }),
            encoding="utf-8",
        )
        (coord / "relay-13.json").write_text(
            json.dumps({
                "issue": 13,
                "step": "woken",
                "stage_times": {
                    "wakes": [{"reason": "awaiting-approval", "woken_at": lead_monitor.format_utc_z(now_ts - 10000)}]
                },
            }),
            encoding="utf-8",
        )

        prs = [
            {"number": 213, "issue": 13, "state": "OPEN", "updated_at": lead_monitor.format_utc_z(now_ts - 10000)},
        ]

        with mock.patch.dict(os.environ, {"LEAD_STATE_DIR": str(lead_state)}):
            metrics = lead_metrics.collect_project_metrics(
                project="orc",
                coord_dir=coord,
                prefix="orc",
                open_prs=prs,
            )

        self.assertEqual(len(metrics["review_records"]), 2)
        self.assertEqual(metrics["decisions_count"], 2)
        self.assertTrue(metrics["dispatch_paused"]["paused"])
        self.assertFalse(metrics["dispatch_paused"]["pause_merge"])
        self.assertTrue(metrics["waiting_blocked"])
        self.assertEqual(metrics["waiting_since"], lead_monitor.format_utc_z(now_ts - 1500))
        self.assertTrue(metrics["open_prs"][0]["awaiting_approval"])

        evaluated = lead_monitor.evaluate(metrics, now=now_ts)
        self.assertTrue(evaluated["auto_wake_due"])
        self.assertEqual(evaluated["level"], "amber")
        keys = {r["key"] for r in evaluated["reasons"]}
        self.assertIn(lead_monitor.REASON_ISSUE_EXPANSION, keys)
        self.assertIn(lead_monitor.REASON_FIRST_ROUND_FAIL_RATE, keys)
        self.assertNotIn(lead_monitor.REASON_STALE_PR, keys)

    def test_dispatch_paused_fail_closed_cases(self):
        coord = self.tmp / "coord"
        coord.mkdir()
        for raw in ("{bad json", "[]", json.dumps({"paused": "yes"}), json.dumps({"pause_merge": 1})):
            (coord / "dispatch-paused.json").write_text(raw, encoding="utf-8")
            state = lead_metrics.read_dispatch_paused(coord)
            self.assertTrue(state["paused"], raw)
            self.assertTrue(state["pause_merge"], raw)
            self.assertIsNotNone(state["error"], raw)
        broken = coord / "dispatch-paused.json"
        broken.unlink()
        broken.symlink_to(self.tmp / "does-not-exist.json")
        sym_state = lead_metrics.read_dispatch_paused(coord)
        self.assertTrue(sym_state["paused"])
        self.assertTrue(sym_state["pause_merge"])
        self.assertIsNotNone(sym_state["error"])

    def test_dispatch_paused_unreadable_redacts_local_path(self):
        coord = self.tmp / "secret-coord-dir"
        coord.mkdir()
        pause_file = coord / "dispatch-paused.json"
        pause_file.write_text(json.dumps({"paused": False}), encoding="utf-8")
        if os.geteuid() != 0:
            pause_file.chmod(0o000)
            self.addCleanup(lambda: pause_file.exists() and pause_file.chmod(0o644))
            state = lead_metrics.read_dispatch_paused(coord)
            expected_exc = "PermissionError"
        else:
            with mock.patch.object(
                Path,
                "read_text",
                side_effect=PermissionError(13, "Permission denied", str(pause_file)),
            ):
                state = lead_metrics.read_dispatch_paused(coord)
            expected_exc = "PermissionError"

        self.assertTrue(state["paused"])
        self.assertTrue(state["pause_merge"])
        self.assertEqual(state["error"], expected_exc)
        self.assertIn(expected_exc, state["reason"])
        self.assertIn("dispatch-paused.json", state["reason"])
        self.assertNotIn(str(coord), state["reason"])
        self.assertNotIn(str(coord), state["error"])
        self.assertNotIn(str(self.tmp), state["reason"])
        self.assertNotIn(str(self.tmp), state["error"])

        evaluated = lead_monitor.evaluate(
            {"project": "orc", "dispatch_paused": state},
            now=1_764_600_000.0,
        )
        self.assertTrue(evaluated["dispatch_paused"])
        self.assertTrue(evaluated["merge_paused"])
        self.assertEqual(evaluated["pause_reason"], state["reason"])
        self.assertNotIn(str(coord), evaluated["pause_reason"])
        self.assertIn(expected_exc, evaluated["pause_reason"])

        if os.geteuid() != 0:
            pause_file.chmod(0o644)
        for writer, exc_name in (
            (lambda p: p.write_bytes(b"\xff\xfe\x00"), "UnicodeDecodeError"),
            (lambda p: p.write_text("{bad json", encoding="utf-8"), "JSONDecodeError"),
        ):
            writer(pause_file)
            bad_state = lead_metrics.read_dispatch_paused(coord)
            self.assertTrue(bad_state["paused"])
            self.assertTrue(bad_state["pause_merge"])
            self.assertEqual(bad_state["error"], exc_name)
            self.assertIn(exc_name, bad_state["reason"])
            self.assertIn("dispatch-paused.json", bad_state["reason"])
            self.assertNotIn(str(coord), bad_state["reason"])
            self.assertNotIn(str(coord), bad_state["error"])


class LeadMonitorStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-monitor-store-")).resolve()
        self.addCleanup(lambda: self._cleanup())

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_isolated_persistence_ack_ignore_and_reset(self):
        state_dir = self.tmp / "monitor-state"
        now_ts = 1_764_600_000.0
        prs = [{"number": 10, "state": "OPEN", "updated_at": lead_monitor.format_utc_z(now_ts - 7000)}]

        snap1 = lead_monitor.evaluate(now=now_ts, project="OrcBoard", open_prs=prs)
        with mock.patch.dict(os.environ, {"ORCBOARD_LEAD_MONITOR_DIR": str(state_dir)}):
            monitor_store.save_snapshot("OrcBoard", snap1, now=now_ts)
            saved_path = monitor_store.project_state_path("OrcBoard")
            self.assertTrue(saved_path.is_file())
            self.assertEqual(saved_path.parent, state_dir)
            self.assertEqual(stat.S_IMODE(saved_path.stat().st_mode), 0o600)

            monitor_store.acknowledge_alert("OrcBoard", lead_monitor.REASON_STALE_PR, by="owner", now=now_ts + 5)
            self.assertIn(lead_monitor.REASON_STALE_PR, monitor_store.get_acknowledged("OrcBoard"))

            monitor_store.ignore_alert("OrcBoard", lead_monitor.REASON_STALE_PR, by="owner", now=now_ts + 10)
            after_ignore = monitor_store.get_snapshot("OrcBoard")
            self.assertEqual(after_ignore["level"], "normal")

            ignored_now = monitor_store.get_ignored("OrcBoard")
            snap2 = lead_monitor.evaluate(now=now_ts + 60, project="OrcBoard", open_prs=prs, ignored=ignored_now)
            monitor_store.save_snapshot("OrcBoard", snap2, now=now_ts + 60)
            self.assertIn(lead_monitor.REASON_STALE_PR, monitor_store.get_ignored("OrcBoard"))

            # Change fingerprint (new stale PR) -> ignore resets automatically.
            prs_changed = prs + [{"number": 20, "state": "OPEN", "updated_at": lead_monitor.format_utc_z(now_ts - 7000)}]
            snap3 = lead_monitor.evaluate(
                now=now_ts + 120,
                project="OrcBoard",
                open_prs=prs_changed,
                ignored=monitor_store.get_ignored("OrcBoard"),
            )
            self.assertEqual(snap3["level"], "amber")
            monitor_store.save_snapshot("OrcBoard", snap3, now=now_ts + 120)
            self.assertEqual(monitor_store.get_ignored("OrcBoard"), {})

            # Re-ignore and then recover -> cleared from ignored on recovery.
            monitor_store.ignore_alert("OrcBoard", lead_monitor.REASON_STALE_PR, by="owner", now=now_ts + 130)
            self.assertIn(lead_monitor.REASON_STALE_PR, monitor_store.get_ignored("OrcBoard"))
            snap4 = lead_monitor.evaluate(now=now_ts + 180, project="OrcBoard", open_prs=[], ignored=monitor_store.get_ignored("OrcBoard"))
            monitor_store.save_snapshot("OrcBoard", snap4, now=now_ts + 180)
            self.assertEqual(monitor_store.get_ignored("OrcBoard"), {})
            self.assertEqual(monitor_store.get_acknowledged("OrcBoard"), {})
            self.assertEqual(len(monitor_store.list_states()), 1)


class RequestsPlannedCountContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="requests-planned-test-")).resolve()
        self.addCleanup(lambda: self._cleanup())

    def _cleanup(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_schema_validates_old_new_and_invalid_planned_count(self):
        base_item = {
            "id": "R1",
            "said": "Owner request",
            "said_at": "2026-12-01T08:00:00+00:00",
            "state": "doing",
            "title": "Title",
            "now": "Working",
            "next": "Ship",
            "issues": [1],
        }
        for schema_path in SCHEMA_PATHS:
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            validator = contract_check.Validator(schema, base_dir=schema_path.parent, schema_path=schema_path)

            old_doc = _valid_requests_doc([dict(base_item)])
            self.assertEqual(validator.validate(old_doc), [], schema_path)

            new_item = dict(base_item, planned_count=3)
            new_doc = _valid_requests_doc([new_item])
            self.assertEqual(validator.validate(new_doc), [], schema_path)

            for bad_val in (0, -2, True, "3"):
                bad_item = dict(base_item, planned_count=bad_val)
                findings = validator.validate(_valid_requests_doc([bad_item]))
                errors = [f for f in findings if f[0] == "error"]
                self.assertTrue(errors, f"{schema_path} should reject planned_count={bad_val!r}")

    def test_cli_add_and_update_planned_count(self):
        coord = self.tmp / "coord"
        coord.mkdir()
        res1 = _run_requests_cli(
            "add",
            "--coord-dir", str(coord),
            "--pane", "w1:p1",
            "--name", "lead-test",
            "--said", "First owner task",
            "--title", "First task",
            "--now", "Queued",
            "--next", "Start",
            "--issue", "10",
            "--planned-count", "3",
        )
        self.assertEqual(res1.returncode, 0, res1.stdout + res1.stderr)

        res2 = _run_requests_cli(
            "add",
            "--coord-dir", str(coord),
            "--pane", "w1:p1",
            "--name", "lead-test",
            "--said", "Legacy style task",
            "--title", "Second task",
            "--now", "Queued",
            "--next", "Start",
            "--issue", "11",
        )
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)

        doc = json.loads((coord / "requests.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["requests"][0]["planned_count"], 3)
        self.assertNotIn("planned_count", doc["requests"][1])

        res_upd = _run_requests_cli(
            "update",
            "--coord-dir", str(coord),
            "--pane", "w1:p1",
            "--name", "lead-test",
            "--id", "R1",
            "--planned-count", "5",
        )
        self.assertEqual(res_upd.returncode, 0, res_upd.stdout + res_upd.stderr)
        doc_after = json.loads((coord / "requests.json").read_text(encoding="utf-8"))
        self.assertEqual(doc_after["requests"][0]["planned_count"], 5)

        res_bad = _run_requests_cli(
            "update",
            "--coord-dir", str(coord),
            "--pane", "w1:p1",
            "--name", "lead-test",
            "--id", "R1",
            "--planned-count", "0",
        )
        self.assertEqual(res_bad.returncode, 2, res_bad.stdout + res_bad.stderr)
        doc_unchanged = json.loads((coord / "requests.json").read_text(encoding="utf-8"))
        self.assertEqual(doc_unchanged["requests"][0]["planned_count"], 5)


if __name__ == "__main__":
    unittest.main()
