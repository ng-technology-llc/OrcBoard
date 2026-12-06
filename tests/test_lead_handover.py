"""主动上下文交接与双轨兼容综合测试（#248）。

覆盖：
1. collect/transcript_reader.py token 用量（含 compact_boundary、sidechain 过滤、Codex token_count）与连续闲置时长；
2. hc + orcboard lead-loop：>=320k 且未满 30 分钟不触发；>=320k 且 >=30 分钟触发；
3. busy / blocked / open dialog / pending_tool 阻断交接；
4. 整批工单刚全部收尾（含忙碌推迟至下一空闲轮）触发交接；
5. 交接交互协议（seat.py handover 写当轮有效标记 + 确认 HANDOFF.md 非空且 idle/done 后经底座发 /exit + 超时安全清理；
   #282 起不再要求 HANDOFF.md 比交接开始时新，交接提示里的 seat.py 命令给绝对路径）；
6. seat.json + lead_health.py（read_seat / seat_state / _is_handover / health）在换签过渡窗口内不误报 taken「已接班」；
7. 同 act/lead_wake.py（begin_handover_suppression / end_handover_suppression）互斥联动，交接期间阻止并发唤醒；
8. 手动即时触发入口 request_handover 复用同一套校验与安全红线；
9. 双轨红线：fake_herdr 旧版 TUI 窗格或未托管 hc 窗格绝不收到 /exit，仅记提示。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import unittest
from unittest import mock

import act.handover as handover_mod
import act.lead_wake as lead_wake_act
from act import outbox, sendlog
import collect.transcript_reader as tx_reader
import domain.screen as ds
import lead_health
from orc.base import terminal
import readonly
import store.db as store_db
import store.state
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh

# 看板检出里的 seat.py：异仓项目没有自己的那份、家目录下也没装技能时，交接提示回退到它（#282）。
BOARD_SEAT_PY = Path(__file__).resolve().parent.parent / "skills" / "lead" / "scripts" / "seat.py"


class _IsolatedBoardEnv:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.old_state_path = store.state.STATE_PATH
        self.old_send_log = sendlog.SEND_LOG
        self.old_readonly = readonly.ENABLED
        self.old_last_prune = outbox._last_prune
        self.old_recovered_gen = outbox._recovered_generation
        self.old_path = os.environ.get("PATH")
        self.old_hc_state = os.environ.get(fhc.STATE_ENV)
        self.old_herdr_state = os.environ.get(fh.STATE_ENV)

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
        if self.old_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = self.old_path
        if self.old_hc_state is None:
            os.environ.pop(fhc.STATE_ENV, None)
        else:
            os.environ[fhc.STATE_ENV] = self.old_hc_state
        if self.old_herdr_state is None:
            os.environ.pop(fh.STATE_ENV, None)
        else:
            os.environ[fh.STATE_ENV] = self.old_herdr_state


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def _write_claude_transcript(
    path: Path,
    *,
    ended_at: float,
    input_tokens: int = 300_000,
    cache_read: int = 25_000,
    output_tokens: int = 6_000,
    reopened_at: float | None = None,
    pending_tool_at: float | None = None,
    compacted_at: float | None = None,
) -> None:
    lines = [
        {
            "type": "user",
            "timestamp": _iso(ended_at - 30.0),
            "message": {"role": "user", "content": "请总结当前进展"},
        },
        {
            "type": "assistant",
            "timestamp": _iso(ended_at - 5.0),
            "isSidechain": True,
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 900_000, "output_tokens": 5_000},
                "content": [{"type": "text", "text": "sidechain ignore"}],
            },
        },
        {
            "type": "assistant",
            "timestamp": _iso(ended_at),
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": input_tokens,
                    "cache_read_input_tokens": cache_read,
                    "output_tokens": output_tokens,
                },
                "content": [{"type": "text", "text": "本轮已完成。"}],
            },
        },
        {
            "type": "system",
            "subtype": "turn_duration",
            "timestamp": _iso(ended_at),
        },
    ]
    if compacted_at is not None:
        lines.append({
            "type": "system",
            "subtype": "compact_boundary",
            "timestamp": _iso(compacted_at),
        })
    if reopened_at is not None:
        lines.append({
            "type": "user",
            "timestamp": _iso(reopened_at),
            "message": {"role": "user", "content": "继续下一项"},
        })
    if pending_tool_at is not None:
        lines.append({
            "type": "assistant",
            "timestamp": _iso(pending_tool_at),
            "message": {
                "role": "assistant",
                "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "tool-1", "name": "Bash", "input": {"command": "echo hi"}}],
            },
        })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in lines) + "\n", encoding="utf-8")


class _FakeTracker:
    def __init__(self, panes=None, coord_dirs=None):
        self.panes = dict(panes or {})
        self.coord_dirs = dict(coord_dirs or {})


class _FakePoller:
    def __init__(self, snap=None, facts=None, panes=None, coord_dirs=None, board_data=None):
        self.snap = snap
        self.facts = dict(facts or {})
        self.tracker = _FakeTracker(panes=panes, coord_dirs=coord_dirs)
        self.board = board_data
        self.lock = None
        self.live = None


class _FakeLocator:
    def __init__(self, mapping: dict[str, Path]):
        self._mapping = mapping

    def find(self, agent):
        return self._mapping.get(agent.get("pane_id"))


class LeadHandoverTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.env = _IsolatedBoardEnv(self.tmp)
        self.env.__enter__()
        self.addCleanup(self._tmpdir.cleanup)
        self.addCleanup(self.env.__exit__, None, None, None)

        self.repo = self.tmp / "alpha"
        self.coord_dir = self.repo / ".scratch" / "coord"
        self.coord_dir.mkdir(parents=True, exist_ok=True)

        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        self.hc_bin = fhc.install_fake_hc(self.hc)
        os.environ["PATH"] = f"{self.hc_bin}{os.pathsep}{os.environ.get('PATH', '')}"
        os.environ[fhc.STATE_ENV] = str(self.hc)

        self.herdr = self.tmp / "herdr" / "state.json"
        fh.new_world(self.herdr)
        self.herdr_bin = fh.install_fake_herdr(self.herdr)

    def _add_hc_lead(self, *, tid="t1", sid="sid-old", status="idle", screen="", fg_argv=None):
        full_tid = fhc.add_terminal(
            self.hc,
            str(self.repo),
            tid=tid,
            name="lead-alpha",
            template="claude",
            status=status,
            fg_name="python3",
            fg_argv=fg_argv or ["python3", "orcboard", "lead-loop"],
            screen=screen,
            labels={
                "orc.project": "alpha",
                "orc.kind": "claude",
                "orc.managed": "1",
                "orc.session_id": sid,
                "orc.lead_loop": "1",
            },
        )
        (self.coord_dir / "seat.json").write_text(
            json.dumps({"pane_id": full_tid, "workspace_id": "alpha", "agent_session": sid, "claimed_at": _iso(1000.0)}),
            encoding="utf-8",
        )
        handoff_file = self.coord_dir / "HANDOFF.md"
        handoff_file.write_text("正在想：初始\n下一步：继续\n", encoding="utf-8")
        os.utime(handoff_file, (1000.0, 1000.0))
        return full_tid

    def _make_poller(self, *, snap=None, tracker_panes=None):
        cur_snap = snap or terminal.snapshot()
        return _FakePoller(
            snap=cur_snap,
            facts={"coord_dirs": {"alpha": [str(self.coord_dir)]}},
            panes=tracker_panes or {},
            coord_dirs={"alpha": [str(self.coord_dir)]},
        )

    def test_transcript_token_usage_and_idle_duration(self):
        tx = self.tmp / "tx.jsonl"
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=300_000, cache_read=25_000, output_tokens=6_000)

        reader = tx_reader.Reader()
        usage = reader.token_usage(tx, "claude")
        self.assertIsNotNone(usage)
        self.assertEqual(usage["context_tokens"], 331_000)
        self.assertAlmostEqual(reader.idle_duration(tx, "claude", now=2900.0), 1900.0)
        self.assertTrue(ds.is_context_over_limit(None, transcript_tokens=usage["context_tokens"]))

        # 新一轮用户提问后，连续闲置立即归零（working）
        _write_claude_transcript(
            tx,
            ended_at=1000.0,
            input_tokens=300_000,
            cache_read=25_000,
            output_tokens=6_000,
            reopened_at=2800.0,
        )
        self.assertEqual(reader.idle_duration(tx, "claude", now=2900.0), 0.0)

        # compact_boundary 触发后重置上下文 token 计数
        _write_claude_transcript(
            tx,
            ended_at=1000.0,
            input_tokens=300_000,
            cache_read=25_000,
            output_tokens=6_000,
            compacted_at=1500.0,
        )
        self.assertEqual(reader.token_usage(tx, "claude")["context_tokens"], 0)

        # Codex token_count 兼容
        codex_tx = self.tmp / "codex.jsonl"
        codex_tx.write_text(
            json.dumps({
                "type": "event_msg",
                "timestamp": _iso(1000.0),
                "payload": {
                    "type": "token_count",
                    "info": {"last_token_usage": {"input_tokens": 310_000, "cached_input_tokens": 12_000, "output_tokens": 3_000}},
                },
            }) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(tx_reader.read_token_usage(codex_tx, "codex")["context_tokens"], 325_000)

    def test_context_320k_under_30m_no_trigger_and_over_30m_triggers_via_fake_hc(self):
        tid = self._add_hc_lead(
            sid="sid-1",
            screen="Opus · effort high │ alpha │ dev\nctx ████░░  33% · 331k/1M\n",
        )
        tx = self.tmp / "lead.jsonl"
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=305_000, cache_read=20_000, output_tokens=6_000)
        poller = self._make_poller(tracker_panes={tid: {"since": 1000.0, "context_used": "331k/1M"}})
        clock = [2799.0]  # 1799s < 30m
        ho = handover_mod.LeadHandover(
            poller,
            locator=_FakeLocator({tid: tx}),
            clock=lambda: clock[0],
        )

        # 1) >=320k 但连续闲置未满 30 分钟：不触发
        r1 = ho.tick(now=2799.0)
        self.assertEqual(r1["triggered"], [])
        self.assertEqual(fhc.received(self.hc, tid), [])
        self.assertFalse(lead_wake_act.is_handover_suppressed("alpha", now=2799.0))

        # 2) >=320k 且连续闲置 >= 30 分钟：触发交接、写抑制锁、发指令提示
        clock[0] = 2800.0
        r2 = ho.tick(now=2800.0)
        self.assertEqual(len(r2["triggered"]), 1)
        self.assertEqual(r2["triggered"][0]["reason"], "context_limit")
        self.assertTrue(lead_wake_act.is_handover_suppressed("alpha", now=2810.0))
        sent = fhc.received(self.hc, tid)
        self.assertEqual(len(sent), 1)
        self.assertIn("HANDOFF.md", sent[0])
        self.assertIn("seat.py handover", sent[0])

        # 3) 交接抑制期间，act.lead_wake 自动唤醒被互斥阻断（避免并发注入）
        suppressed_wake = lead_wake_act.send_lead_wake("alpha", tid, "测试并发唤醒", now=2815.0)
        self.assertIsNone(suppressed_wake)
        self.assertEqual(len(fhc.received(self.hc, tid)), 1)

        # 4a) 陈旧标记一律拦截 "/exit"（#282）：requested_epoch 早于本轮交接开始时刻（2800），或标记里根本没有
        #     requested_epoch（也没有 requested_at）。HANDOFF.md 保持原样且非空，拦下它的只能是标记本身。
        stale_markers = (
            (2818.0, {"requested_at": _iso(2790.0), "requested_epoch": 2790.0}),
            (2819.0, {}),
        )
        for at, requested in stale_markers:
            (self.coord_dir / "handover-exit.json").write_text(
                json.dumps({
                    "version": 1,
                    "pane_id": tid,
                    "session_id": "sid-1",
                    "reason": "context_limit",
                    **requested,
                    "handoff_mtime": 1000.0,
                    "expires_epoch": 3120.0,
                }),
                encoding="utf-8",
            )
            clock[0] = at
            r_stale = ho.tick(now=at)
            self.assertEqual(r_stale["actions"], [], f"陈旧标记 {requested} 不该放行 /exit")
            self.assertEqual(len(fhc.received(self.hc, tid)), 1)

        # 4b) 领队刷新 HANDOFF.md 且当轮有效 handover-exit.json（requested_epoch >= 2800）在场且处于 idle -> 底座递送 "/exit"
        handoff_file = self.coord_dir / "HANDOFF.md"
        handoff_file.write_text("正在想：已整理交接\n下一步：新会话 /lead 接续\n", encoding="utf-8")
        os.utime(handoff_file, (2820.0, 2820.0))
        (self.coord_dir / "handover-exit.json").write_text(
            json.dumps({
                "version": 1,
                "pane_id": tid,
                "session_id": "sid-1",
                "reason": "context_limit",
                "requested_at": _iso(2820.0),
                "requested_epoch": 2820.0,
                "handoff_mtime": 2820.0,
                "expires_epoch": 3120.0,
            }),
            encoding="utf-8",
        )
        clock[0] = 2825.0
        r3 = ho.tick(now=2825.0)
        self.assertEqual(r3["actions"], [{"action": "exit_sent", "project": "alpha", "pane": tid}])
        self.assertEqual(fhc.received(self.hc, tid)[-1], "/exit")

        # 5) lead-loop 换新 session 后，自动解除交接抑制锁
        fhc.set_labels(self.hc, tid, {"orc.session_id": "sid-2"})
        poller.snap = terminal.snapshot()
        clock[0] = 2835.0
        r4 = ho.tick(now=2835.0)
        self.assertEqual(r4["actions"][0]["action"], "completed")
        self.assertFalse(lead_wake_act.is_handover_suppressed("alpha", now=2835.0))

    def test_busy_blocked_dialog_and_pending_tool_prevent_trigger(self):
        tid = self._add_hc_lead(sid="sid-1")
        tx = self.tmp / "lead-busy.jsonl"
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=330_000, cache_read=0, output_tokens=5_000)
        poller = self._make_poller(tracker_panes={tid: {"since": 1000.0, "context_used": "335k/1M"}})
        ho = handover_mod.LeadHandover(poller, locator=_FakeLocator({tid: tx}), clock=lambda: 3500.0)

        # working 状态阻断
        fhc.set_status(self.hc, tid, "working")
        poller.snap = terminal.snapshot()
        self.assertEqual(ho.tick(now=3500.0)["triggered"], [])
        self.assertEqual(ho.request_handover("alpha", now=3500.0)["status"], "busy")

        # blocked 状态阻断
        fhc.set_status(self.hc, tid, "blocked")
        poller.snap = terminal.snapshot()
        self.assertEqual(ho.tick(now=3500.0)["triggered"], [])

        # pending_tool 阻断
        fhc.set_status(self.hc, tid, "idle")
        _write_claude_transcript(
            tx,
            ended_at=1000.0,
            input_tokens=330_000,
            cache_read=0,
            output_tokens=5_000,
            pending_tool_at=3490.0,
        )
        poller.snap = terminal.snapshot()
        res_tool = ho.request_handover("alpha", now=3500.0)
        self.assertFalse(res_tool["ok"])
        self.assertEqual(res_tool["reason"], "pending_tool")
        self.assertEqual(fhc.received(self.hc, tid), [])

        # 未决问答弹窗（screen_dialog）阻断
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=330_000, cache_read=0, output_tokens=5_000)
        fhc.set_screen(
            self.hc,
            tid,
            "\n".join([
                "☐ 部署策略",
                "选择哪一种继续？",
                "❯ 1. 保留现有设置",
                "   沿用原方案继续",
                "  2. 切换设置",
                "   采用新配置重试",
                "Enter to select · Esc to cancel",
            ]),
        )
        res_dialog = ho.request_handover("alpha", now=3500.0)
        self.assertFalse(res_dialog["ok"])
        self.assertEqual(res_dialog["reason"], "dialog_open")
        self.assertEqual(fhc.received(self.hc, tid), [])

    def test_batch_completion_triggers_and_timeout_cleans_up_safely(self):
        tid = self._add_hc_lead(sid="sid-b1", status="working")
        tx = self.tmp / "lead-batch.jsonl"
        # 上下文远低于 320k（例如 45k），验证"整批工单刚全部收尾"独立触发条件
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=40_000, cache_read=0, output_tokens=5_000)
        relay_file = self.coord_dir / "relay-101.json"
        relay_file.write_text(json.dumps({"issue": 101, "step": "review"}), encoding="utf-8")

        poller = self._make_poller(tracker_panes={tid: {"since": 1000.0, "context_used": "45k/1M"}})
        clock = [2000.0]
        ho = handover_mod.LeadHandover(
            poller,
            locator=_FakeLocator({tid: tx}),
            clock=lambda: clock[0],
            execution_timeout=60.0,
        )

        # Tick 1: 接力进行中
        self.assertEqual(ho.tick(now=2000.0)["triggered"], [])

        # Tick 2: 接力刚变为 merged，但此刻领队还在 working 收尾回复 -> 暂不打断，记入延迟触发
        relay_file.write_text(json.dumps({"issue": 101, "step": "merged"}), encoding="utf-8")
        clock[0] = 2010.0
        self.assertEqual(ho.tick(now=2010.0)["triggered"], [])
        self.assertEqual(fhc.received(self.hc, tid), [])

        # Tick 3: 领队转 idle -> 补发 batch_done 交接指令
        fhc.set_status(self.hc, tid, "idle")
        poller.snap = terminal.snapshot()
        clock[0] = 2020.0
        res = ho.tick(now=2020.0)
        self.assertEqual(len(res["triggered"]), 1)
        self.assertEqual(res["triggered"][0]["reason"], "batch_done")
        self.assertTrue(lead_wake_act.is_handover_suppressed("alpha", now=2020.0))

        # Tick 4: 领队未在超时内写 handover-exit.json 标记 -> 超时安全收尾（不强发 /exit，解除抑制锁）
        clock[0] = 2090.0
        t_out = ho.tick(now=2090.0)
        self.assertEqual(t_out["actions"], [{"action": "timed_out", "project": "alpha", "pane": tid}])
        self.assertFalse(lead_wake_act.is_handover_suppressed("alpha", now=2090.0))
        self.assertEqual(len(fhc.received(self.hc, tid)), 1)  # 仅最初一条提示，绝无 /exit

    def test_manual_handover_and_dual_world_herdr_protection(self):
        # 1) 旧版 herdr 窗格：命中条件或手动触发均绝不发 /exit，仅记提示
        fh.add_workspace(self.herdr, "w1", label="alpha", cwd=str(self.repo))
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label="alpha")
        fh.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=str(self.repo), screen="ctx 90% 350k/1M\n")
        fh.add_agent(self.herdr, "w1:p1", name="lead-alpha", status="idle", kind="claude", session="herdr-sid-1")
        (self.coord_dir / "seat.json").write_text(
            json.dumps({"pane_id": "w1:p1", "workspace_id": "w1", "agent_session": "herdr-sid-1", "claimed_at": _iso(1000.0)}),
            encoding="utf-8",
        )
        tx_herdr = self.tmp / "herdr.jsonl"
        _write_claude_transcript(tx_herdr, ended_at=1000.0, input_tokens=340_000, cache_read=0, output_tokens=5_000)

        os.environ["PATH"] = f"{self.herdr_bin}{os.pathsep}{self.env.old_path or ''}"
        os.environ[fh.STATE_ENV] = str(self.herdr)
        os.environ.pop(fhc.STATE_ENV, None)

        herdr_snap = terminal.snapshot()
        poller = _FakePoller(
            snap=herdr_snap,
            facts={"coord_dirs": {"w1": [str(self.coord_dir)]}},
            panes={"w1:p1": {"since": 1000.0, "context_used": "345k/1M"}},
            coord_dirs={"w1": [str(self.coord_dir)]},
        )
        ho_herdr = handover_mod.LeadHandover(
            poller,
            locator=_FakeLocator({"w1:p1": tx_herdr}),
            clock=lambda: 4000.0,
        )
        auto_res = ho_herdr.tick(now=4000.0)
        self.assertEqual(auto_res["triggered"], [])
        self.assertEqual(len(auto_res["notices"]), 1)
        self.assertEqual(auto_res["notices"][0]["status"], "herdr_protected")
        self.assertEqual(fh.received(self.herdr, "w1:p1"), [])

        manual_herdr = ho_herdr.request_handover("alpha", now=4010.0)
        self.assertFalse(manual_herdr["ok"])
        self.assertEqual(manual_herdr["status"], "herdr_protected")
        self.assertEqual(fh.received(self.herdr, "w1:p1"), [])
        self.assertIn("alpha", ho_herdr.herdr_notices())

        # 2) 切回 hc 但无 orcboard lead-loop 托管标记：同样拒绝发 /exit
        os.environ.pop(fh.STATE_ENV, None)
        os.environ["PATH"] = f"{self.hc_bin}{os.pathsep}{self.env.old_path or ''}"
        os.environ[fhc.STATE_ENV] = str(self.hc)
        bare_tid = fhc.add_terminal(
            self.hc,
            str(self.repo),
            tid="t9",
            name="lead-alpha",
            template="claude",
            status="idle",
            fg_name="claude",
            fg_argv=["claude"],
            labels={"orc.project": "alpha", "orc.kind": "claude", "orc.session_id": "bare-1"},
        )
        (self.coord_dir / "seat.json").write_text(
            json.dumps({"pane_id": bare_tid, "workspace_id": "alpha", "agent_session": "bare-1", "claimed_at": _iso(1000.0)}),
            encoding="utf-8",
        )
        poller_bare = self._make_poller(snap=terminal.snapshot(), tracker_panes={bare_tid: {"since": 1000.0}})
        ho_bare = handover_mod.LeadHandover(poller_bare, locator=_FakeLocator({bare_tid: tx_herdr}), clock=lambda: 4020.0)
        bare_res = ho_bare.request_handover("alpha", now=4020.0)
        self.assertFalse(bare_res["ok"])
        self.assertEqual(bare_res["status"], "not_managed")
        self.assertEqual(fhc.received(self.hc, bare_tid), [])

    def test_seat_json_and_lead_health_never_misreport_taken_during_handover_transition(self):
        # 情况 A：lead-loop 已换 orc.session_id 为 sid-2，seat.json 仍是 sid-1，但有有效期内的 handover-exit.json
        seat_path = self.coord_dir / "seat.json"
        seat_path.write_text(
            json.dumps({"pane_id": "t1", "workspace_id": "alpha", "agent_session": "sid-1", "claimed_at": _iso(1000.0)}),
            encoding="utf-8",
        )
        (self.coord_dir / "handover-exit.json").write_text(
            json.dumps({
                "version": 1,
                "pane_id": "t1",
                "session_id": "sid-1",
                "reason": "context_limit",
                "requested_epoch": 2000.0,
                "expires_epoch": 2300.0,
            }),
            encoding="utf-8",
        )
        seat_a, err_a = lead_health.read_seat(seat_path)
        self.assertIsNone(err_a)
        seat_a_view = {"present": True, "error": None, **seat_a}
        self.assertEqual(lead_health.seat_state(seat_a_view, {"t1": "sid-2"}, now=2050.0), "ok")
        lh_a = lead_health.health(
            seat=seat_a_view,
            panes={"t1": "sid-2"},
            handoff={"present": True, "mtime": 1995.0, "issues": []},
            now=2050.0,
            watchdog={"state": "running"},
            relays_stopped=[],
            questions=None,
            requests=None,
            open_asks=0,
            context_used="12k/1M",
            chat_at=None,
        )
        self.assertEqual(lh_a["seat"]["state"], "ok")
        self.assertNotIn(lead_health.SEAT_PROBLEMS["taken"], lh_a["problems"])
        self.assertTrue(lead_health._is_handover(seat_a_view, lh_a["seat"]["state"], "unknown", "unknown", 2050.0, {}, 1995.0))

        # 情况 B：lead-loop 消费 handover-exit.json 并已写新 seat.json（previous_session=sid-1），快照缓存仍显示 sid-1
        (self.coord_dir / "handover-exit.json").unlink()
        seat_path.write_text(
            json.dumps({
                "pane_id": "t1",
                "workspace_id": "alpha",
                "agent_session": "sid-2",
                "claimed_at": _iso(2060.0),
                "previous_session": "sid-1",
                "handover_until": _iso(2180.0),
            }),
            encoding="utf-8",
        )
        seat_b, err_b = lead_health.read_seat(seat_path)
        self.assertIsNone(err_b)
        seat_b_view = {"present": True, "error": None, **seat_b}
        lh_b = lead_health.health(
            seat=seat_b_view,
            panes={"t1": "sid-1"},
            handoff={"present": True, "mtime": 2055.0, "issues": []},
            now=2070.0,
            watchdog={"state": "running"},
            relays_stopped=[],
            questions=None,
            requests=None,
            open_asks=0,
            context_used="12k/1M",
            chat_at=None,
        )
        self.assertEqual(lh_b["seat"]["state"], "ok")
        self.assertEqual(lh_b["problems"], [])

        # 非同窗交接或宽限过期时，别的未授权会话仍判 taken
        lh_hijack = lead_health.health(
            seat=seat_b_view,
            panes={"t1": "rogue-sid-999"},
            handoff={"present": True, "mtime": 2055.0, "issues": []},
            now=2070.0,
            watchdog={"state": "running"},
            relays_stopped=[],
            questions=None,
            requests=None,
            open_asks=0,
            context_used="12k/1M",
            chat_at=None,
        )
        self.assertEqual(lh_hijack["seat"]["state"], "taken")
        self.assertIn(lead_health.SEAT_PROBLEMS["taken"], lh_hijack["problems"])

    # ── #282 Bug C2：放行 /exit 只看「当轮有效标记 + 非空 HANDOFF.md」，不再要求 HANDOFF.md 比交接开始时新 ──────────

    def _marker(self, tid: str, **fields) -> dict:
        """一份当轮有效的 handover-exit.json（交接开始于 3000）；字段给 None 表示从标记里拿掉。"""
        data = {
            "version": 1,
            "pane_id": tid,
            "session_id": "sid-u1",
            "reason": "manual",
            "requested_at": _iso(3006.0),
            "requested_epoch": 3006.0,
            "expires_epoch": 3300.0,
        }
        data.update(fields)
        return {key: value for key, value in data.items() if value is not None}

    def _start_manual_handover(self, sid: str) -> tuple[str, handover_mod.LeadHandover, list[float]]:
        tid = self._add_hc_lead(sid=sid)
        tx = self.tmp / f"lead-{sid}.jsonl"
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=330_000, cache_read=0, output_tokens=5_000)
        poller = self._make_poller(tracker_panes={tid: {"since": 1000.0, "context_used": "335k/1M"}})
        clock = [3000.0]
        ho = handover_mod.LeadHandover(poller, locator=_FakeLocator({tid: tx}), clock=lambda: clock[0])
        trig = ho.request_handover("alpha", reason="manual", now=3000.0)
        self.assertTrue(trig["ok"], trig)
        self.assertEqual(len(fhc.received(self.hc, tid)), 1)
        return tid, ho, clock

    def test_invalid_marker_or_blank_handoff_blocks_exit_even_after_handoff_edit(self):
        """标记缺/旧 requested_epoch、缺/过期 expires_epoch、pane_id 不对，即使 HANDOFF.md 刚改过也拦 /exit；
        标记有效但 HANDOFF.md 只剩空白或不在，同样拦。

        把 `requested_epoch` 的两道校验或 `expires_epoch is not None` 去掉，前三个子用例会放行 /exit 变红；
        把非空判断去掉，最后两个变红。
        """
        tid, ho, clock = self._start_manual_handover("sid-u1")
        marker_file = self.coord_dir / "handover-exit.json"
        handoff_file = self.coord_dir / "HANDOFF.md"
        # 领队已经改过 HANDOFF.md：非空，mtime 晚于交接开始（3000）。
        handoff_file.write_text("正在想：手动交接收尾\n下一步：新会话继续\n", encoding="utf-8")
        os.utime(handoff_file, (3005.0, 3005.0))

        bad_markers = (
            ("缺 requested_epoch", self._marker(tid, requested_at=None, requested_epoch=None)),
            ("requested_epoch 早于交接开始", self._marker(tid, requested_at=_iso(2990.0), requested_epoch=2990.0)),
            ("缺 expires_epoch", self._marker(tid, expires_epoch=None)),
            ("expires_epoch 已过", self._marker(tid, expires_epoch=3008.0)),
            ("pane_id 不是这个领队", self._marker(tid, pane_id="t9")),
        )
        at = 3010.0
        for label, marker in bad_markers:
            with self.subTest(label):
                marker_file.write_text(json.dumps(marker), encoding="utf-8")
                clock[0] = at
                self.assertEqual(ho.tick(now=at)["actions"], [])
                self.assertNotIn("/exit", fhc.received(self.hc, tid))
                at += 1.0

        valid = self._marker(tid)
        with self.subTest("HANDOFF.md 只剩空白"):
            handoff_file.write_text("   \n", encoding="utf-8")
            os.utime(handoff_file, (3020.0, 3020.0))
            marker_file.write_text(json.dumps(valid), encoding="utf-8")
            clock[0] = 3021.0
            self.assertEqual(ho.tick(now=3021.0)["actions"], [])
            self.assertNotIn("/exit", fhc.received(self.hc, tid))
        with self.subTest("HANDOFF.md 不在"):
            handoff_file.unlink()
            marker_file.write_text(json.dumps(valid), encoding="utf-8")
            clock[0] = 3022.0
            self.assertEqual(ho.tick(now=3022.0)["actions"], [])
            self.assertNotIn("/exit", fhc.received(self.hc, tid))

    def test_unchanged_nonempty_handoff_with_current_marker_sends_exit_immediately(self):
        """HANDOFF.md 内容和 mtime 都没动（本来就是对的，不用改），领队写下当轮有效标记后，下一轮立刻发 /exit，不卡满 180 秒。

        照旧要求 HANDOFF.md 的 mtime 或摘要比交接开始时新，这条就红。
        """
        tid, ho, clock = self._start_manual_handover("sid-u2")
        handoff_file = self.coord_dir / "HANDOFF.md"
        before = (handoff_file.read_bytes(), handoff_file.stat().st_mtime)

        # 领队还没写标记：不发。
        clock[0] = 3002.0
        self.assertEqual(ho.tick(now=3002.0)["actions"], [])
        self.assertEqual(len(fhc.received(self.hc, tid)), 1)

        (self.coord_dir / "handover-exit.json").write_text(
            json.dumps(self._marker(tid, session_id="sid-u2", requested_at=_iso(3004.0), requested_epoch=3004.0)),
            encoding="utf-8",
        )
        clock[0] = 3005.0
        r_ok = ho.tick(now=3005.0)
        self.assertEqual(r_ok["actions"], [{"action": "exit_sent", "project": "alpha", "pane": tid}])
        self.assertEqual(fhc.received(self.hc, tid)[-1], "/exit")
        self.assertEqual((handoff_file.read_bytes(), handoff_file.stat().st_mtime), before)

    # ── #282 Bug C1：交接提示里的 seat.py 命令是存在的绝对路径，路径带空格也能照抄执行 ─────────────────────────

    def _seat_argv_in_prompt(self, tid: str) -> list[str]:
        """取最近一条交接提示里反引号包着的 `… handover --reason … --mark-only` 命令，按 shell 规则切开。"""
        prompt = fhc.received(self.hc, tid)[-1]
        found = re.findall(r"`([^`]*\shandover --reason [^`]*)`", prompt)
        self.assertEqual(len(found), 1, prompt)
        return shlex.split(found[0])

    def _request_prompt(self, ho: handover_mod.LeadHandover, tid: str) -> list[str]:
        res = ho.request_handover("alpha", reason="manual", now=3000.0)
        self.assertTrue(res["ok"], res)
        return self._seat_argv_in_prompt(tid)

    def _empty_home(self) -> Path:
        home = Path(tempfile.mkdtemp(prefix="handover-empty-home-")).resolve()
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        return home

    def test_prompt_uses_board_checkout_seat_py_for_foreign_project_without_installed_skills(self):
        """异仓项目自己没有 `skills/lead/scripts/seat.py`、家目录下也没装技能：回退到看板检出里的那份，给绝对路径。

        照旧写死相对路径 `skills/lead/scripts/seat.py` 时这条红（在异仓目录里跑会找不到文件）。
        """
        tid = self._add_hc_lead(sid="sid-p1")
        tx = self.tmp / "lead-p1.jsonl"
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=40_000, cache_read=0, output_tokens=5_000)
        self.assertFalse((self.repo / "skills").exists())
        with mock.patch.dict(os.environ, {"HOME": str(self._empty_home())}):
            os.environ.pop("ORCBOARD_SEAT_PY", None)
            ho = handover_mod.LeadHandover(self._make_poller(), locator=_FakeLocator({tid: tx}), clock=lambda: 3000.0)
            argv = self._request_prompt(ho, tid)
        self.assertEqual(argv, ["python3", str(BOARD_SEAT_PY), "handover", "--reason", "manual", "--mark-only"])
        self.assertTrue(Path(argv[1]).is_file())

    def test_prompt_resolves_relative_coord_dir_to_project_seat_py(self):
        """协作目录以相对路径登记、项目自带 `skills/lead/scripts/seat.py`：先把协作目录 resolve 成绝对路径再找，命令里是绝对路径。"""
        project_seat = self.repo / "skills" / "lead" / "scripts" / "seat.py"
        project_seat.parent.mkdir(parents=True)
        project_seat.write_text("# 项目自带的 seat.py\n", encoding="utf-8")
        tid = self._add_hc_lead(sid="sid-p2")
        tx = self.tmp / "lead-p2.jsonl"
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=40_000, cache_read=0, output_tokens=5_000)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        rel_coord = "alpha/.scratch/coord"
        poller = _FakePoller(
            snap=terminal.snapshot(),
            facts={"coord_dirs": {"alpha": [rel_coord]}},
            coord_dirs={"alpha": [rel_coord]},
        )
        with mock.patch.dict(os.environ, {"HOME": str(self._empty_home())}):
            os.environ.pop("ORCBOARD_SEAT_PY", None)
            ho = handover_mod.LeadHandover(poller, locator=_FakeLocator({tid: tx}), clock=lambda: 3000.0)
            argv = self._request_prompt(ho, tid)
        self.assertEqual(
            argv,
            ["python3", str(self.repo.resolve() / "skills" / "lead" / "scripts" / "seat.py"),
             "handover", "--reason", "manual", "--mark-only"],
        )

    def test_prompt_honours_override_and_explicit_seat_script_with_spaces(self):
        """`ORCBOARD_SEAT_PY` 覆盖和显式 `seat_script=` 入参都照用，路径里有空格时整段加引号，切开后仍是一个参数。"""
        tid = self._add_hc_lead(sid="sid-p3")
        tx = self.tmp / "lead-p3.jsonl"
        _write_claude_transcript(tx, ended_at=1000.0, input_tokens=40_000, cache_read=0, output_tokens=5_000)
        base = self.tmp.resolve()
        override = base / "custom seat" / "seat.py"
        override.parent.mkdir(parents=True)
        override.write_text("# 覆盖用的 seat.py\n", encoding="utf-8")
        explicit = base / "pinned tools" / "seat.py"

        with self.subTest("ORCBOARD_SEAT_PY 覆盖"):
            with mock.patch.dict(os.environ, {"HOME": str(self._empty_home()), "ORCBOARD_SEAT_PY": str(override)}):
                ho = handover_mod.LeadHandover(self._make_poller(), locator=_FakeLocator({tid: tx}), clock=lambda: 3000.0)
                argv = self._request_prompt(ho, tid)
            self.assertEqual(argv, ["python3", str(override), "handover", "--reason", "manual", "--mark-only"])

        with self.subTest("显式 seat_script= 入参"):
            ho = handover_mod.LeadHandover(
                self._make_poller(), locator=_FakeLocator({tid: tx}), clock=lambda: 3000.0, seat_script=explicit,
            )
            argv = self._request_prompt(ho, tid)
            self.assertEqual(argv, ["python3", str(explicit), "handover", "--reason", "manual", "--mark-only"])

if __name__ == "__main__":
    unittest.main()
