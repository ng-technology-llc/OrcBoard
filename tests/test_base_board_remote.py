"""看板网页接口上的远程机器和自动消息：对外行为的安全网（#138）。

接 #60 的 `tests/test_base_board_terminal.py`：那边只护着本机的几条路。这里每条用例起一份看板（子进程），开远程
机器的采集（`machines=True`）、远程发件箱的发送（`remote_send=True`）或让自动消息不等就发（`notify_now=True`），
只经 HTTP、假 herdr 的函数和看板数据目录里的 `sends.jsonl` 说话。
"""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.support import clock, fake_hc, fake_herdr, run
from tests.support.board import start_board

REMOTE = "orc-r1"
REMOTE_PANE = "w1:p5"
LEAD = "lead-demo"
LEAD_PANE = "w1:p1"

# domain/screen.py 认得的状态行：型号和思考档位。
STATUS_LINE = "上一轮的输出\nDemo Model 9 · effort high\n"
# 远程 AI 的 visible 那一屏：和状态行不一样，读错来源时看得出来。
VISIBLE = "第一行旧输出\n正在跑第 4 步\n第 4 步跑完了\n"

# Claude Code 画在终端里的一个单选框（照 tests/test_base_board_terminal.py 的 DIALOG_SCREEN 抄）。
DIALOG_SCREEN = """\
上一轮的输出
☐ 方向
│ 先做哪一边？

❯ 1. 左边
     先做左边那块
  2. 右边
     先做右边那块
  3. Type something.
Enter to select · ↑/↓ to navigate · Esc to cancel
"""

# act/outbox.py 的 LIVE：还在路上的发件箱条目。
LIVE = ("withdraw_window", "held_for_idle", "sending", "pending_retry", "verifying")


def _canned_command(tmp, name, *, stdout="", exit_code=0):
    """装一个替身命令：不管参数，打出固定的标准输出、以固定的码退出。脚本和应答都现写在测试的临时目录里。"""
    directory = tmp / "stand-ins"
    directory.mkdir(exist_ok=True)
    state_env = f"ORCBOARD_STANDIN_{name.upper()}_STATE"
    spec = directory / f"{name}.json"
    spec.write_text(json.dumps({"stdout": stdout, "exit": exit_code}), encoding="utf-8")
    script = directory / f"{name}.py"
    script.write_text(
        "import json, os, sys\n"
        f"spec = json.load(open(os.environ[{state_env!r}], encoding='utf-8'))\n"
        "sys.stdout.write(spec['stdout'])\n"
        "sys.exit(spec['exit'])\n",
        encoding="utf-8",
    )
    run.install_fake(name, script, state_env, spec)


class BoardRemoteTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="orcboard-remote-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.herdr = fake_herdr.new_world(self.tmp / "herdr")
        fake_herdr.install_fake_herdr(self.herdr)
        self.project = self.tmp / "ws" / "demo"
        self.project.mkdir(parents=True)
        self.far = self.tmp / "far"
        self.far.mkdir()

    # ------------------------------------------------------------------ 摆世界、起看板

    def _local_workspace(self):
        fake_herdr.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)

    def _local_agent(self, tab, pane, name, status, **agent_kw):
        fake_herdr.add_tab(self.herdr, tab, ws="w1", label=name)
        fake_herdr.add_pane(self.herdr, pane, tab=tab, cwd=self.project)
        fake_herdr.add_agent(self.herdr, pane, name=name, status=status, **agent_kw)

    def _remote_agent(self, status, screens):
        """m1 上一个工作区 far、一个标签页、一个窗格，上面是 orc-r1。"""
        s = self.herdr
        fake_herdr.add_machine(s, "m1")
        fake_herdr.add_workspace(s, "w1", label="far", cwd=self.far, machine="m1")
        fake_herdr.add_tab(s, "w1:t5", ws="w1", label=REMOTE, machine="m1")
        fake_herdr.add_pane(s, REMOTE_PANE, tab="w1:t5", cwd=self.far, screens=screens, machine="m1")
        fake_herdr.add_agent(s, REMOTE_PANE, name=REMOTE, status=status, machine="m1")

    def _offline_machine(self, name):
        """一台登记了、启用了、但快照总是失败的机器。"""
        fake_herdr.add_machine(self.herdr, name)
        fake_herdr.add_failure(self.herdr, command="api snapshot", machine=name, code="server_not_running")

    def _start(self, **kw):
        # 先登记的后跑：看板停掉以后再查它确实退出了。
        holder = []
        self.addCleanup(lambda: holder and self.assertTrue(holder[0].exited(), "用例结束后看板子进程还在"))
        board = start_board(self, tmp=self.tmp, **kw)
        holder.append(board)
        return board

    def _wait(self, what, probe):
        """反复调 probe 直到它回真值，上限 clock.COMMAND_TIMEOUT；回那个值。"""
        deadline = time.monotonic() + clock.COMMAND_TIMEOUT
        while True:
            value = probe()
            if value:
                return value
            if time.monotonic() > deadline:
                self.fail(f"{clock.COMMAND_TIMEOUT} 秒内没等到：{what}")
            time.sleep(clock.POLL)

    def _board(self, board):
        code, payload = board.get("/api/board")
        self.assertEqual(code, 200, payload)
        return payload.get("board") or {}

    def _machines(self, board):
        """/api/board 里各台远程机器的行，按 herdr machine list 的顺序。"""
        return self._board(board).get("machines") or []

    def _machine(self, board, label):
        return next((row for row in self._machines(board) if row.get("label") == label), None)

    def _wait_states(self, board, states):
        """等到各台机器的 state 依次是 states；回那时的机器行。"""
        return self._wait(f"机器依次是 {states}",
                          lambda: (lambda rows: rows if [r.get("state") for r in rows] == states else None)(
                              self._machines(board)))

    def _remote_row(self, board):
        """m1 上 orc-r1 那一行，没有就 None。"""
        row = self._machine(board, "m1") or {}
        return next((a for a in row.get("agents") or [] if a.get("name") == REMOTE), None)

    def _send_log(self, board):
        path = board.state_dir / "sends.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ------------------------------------------------------------------ 用例

    def test_remote_machines_are_collected(self):
        """1. 远程机器的采集：一台在线、一台连不上、一台停用；在线那台的 AI 和它状态行里的型号都上了 /api/board。"""
        self._local_workspace()
        self._remote_agent("working", {"detection": STATUS_LINE, "visible": VISIBLE})
        self._offline_machine("m2")
        fake_herdr.add_machine(self.herdr, "m3", enabled=False)
        board = self._start(machines=True)

        rows = self._wait_states(board, ["online", "offline", "disabled"])

        self.assertEqual([r["label"] for r in rows], ["m1", "m2", "m3"])
        m1, m2 = rows[0], rows[1]
        self.assertEqual(m1["agent_count"], 1)
        self.assertEqual([(a["pane"], a["name"], a["status"]) for a in m1["agents"]],
                         [("m1/w1:p5", REMOTE, "working")])
        self.assertTrue(m2["error"], m2)
        # 状态行在快照之后读：可能晚一轮才有。
        agent = self._wait("m1 的状态行读过", lambda: (lambda a: a if a and a.get("model") else None)(
            self._remote_row(board)))
        self.assertEqual((agent["model"], agent["effort"]), ("Demo Model 9", "high"))

    def test_peek_reads_a_remote_screen(self):
        """2. 远程窗格看屏幕：在线那台读 visible 那一屏；连不上那台不读，说「读不到屏幕：m2 连不上」。"""
        self._local_workspace()
        self._remote_agent("working", {"detection": STATUS_LINE, "visible": VISIBLE})
        self._offline_machine("m2")
        board = self._start(machines=True)
        self._wait_states(board, ["online", "offline"])

        code, payload = board.get("/api/peek?pane=m1/w1:p5&screen=1")

        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["text"].splitlines()[-2:], ["正在跑第 4 步", "第 4 步跑完了"])

        code, payload = board.get("/api/peek?pane=m2/w1:p5&screen=1")

        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["text"], "读不到屏幕：m2 连不上")

    def test_reply_to_a_remote_worker(self):
        """3. 远程发话：远程那台的 AI 一字不差收到；发话记录一行，记着机器、窗格、挂在机器下的项目和来源。"""
        self._local_workspace()
        self._remote_agent("idle", {"detection": STATUS_LINE, "visible": VISIBLE})
        board = self._start(machines=True)
        self._wait_states(board, ["online"])
        text = "远处那台把第二段的表格再核一遍"

        code, payload = board.post("/api/reply", {"pane": "m1/w1:p5", "text": text})

        self.assertEqual(code, 200, payload)
        self.assertEqual(fake_herdr.received(self.herdr, REMOTE, machine="m1"), [text])
        logged = self._send_log(board)
        self.assertEqual(len(logged), 1, logged)
        self.assertEqual([logged[0].get(k) for k in ("machine", "pane", "project", "source", "text")],
                         ["m1", REMOTE_PANE, "m1/", "/api/reply", text])

    def test_answer_a_remote_dialog(self):
        """4. 远程答选择框：选第 2 项（option 1），远程窗格里按下的恰好是一个「2」，发件箱里那一项送到。"""
        self._local_workspace()
        self._remote_agent("blocked", {"detection": STATUS_LINE, "visible": DIALOG_SCREEN})
        # 按了键，选择框就关了、AI 接着干活：看板不会再按第二次。
        fake_herdr.add_reaction(self.herdr, on="send-keys", who=REMOTE,
                                then=[{"status": "working", "screen": "接着干活\n"}])
        board = self._start(machines=True, remote_send=True)
        agent = self._wait("m1 上的选择框", lambda: (lambda a: a if a and (a.get("dialog") or {}).get("tool_id") else None)(
            self._remote_row(board)))
        dialog = agent["dialog"]
        self.assertEqual([o["label"] for o in dialog["options"]], ["左边", "右边"])

        code, payload = board.post("/api/answer-dialog",
                                   {"pane": "m1/w1:p5", "tool_id": dialog["tool_id"], "option": 1})

        self.assertEqual(code, 200, payload)

        def settled():
            held = (self._machine(board, "m1") or {}).get("held") or {}
            items = [i for i in held.get("items") or [] if i.get("pane") == "m1/w1:p5"]
            return items if items and all(i["status"] not in LIVE for i in items) else None

        items = self._wait("发往 m1/w1:p5 的那一项有了结果", settled)
        self.assertEqual([i["status"] for i in items], ["delivered"])
        self.assertEqual(fake_herdr.keys(self.herdr, REMOTE, machine="m1"), ["2"])
        logged = self._send_log(board)
        self.assertEqual(len(logged), 1, logged)
        self.assertEqual([logged[0].get(k) for k in ("machine", "pane", "source", "text")],
                         ["m1", REMOTE_PANE, "/api/answer-dialog", "2"])

    def test_auto_notify_is_logged_as_auto_notify(self):
        """5. 自动消息：看守没在跑、项目还有在干的活，领队收到一条看板自动消息；发话记录记它的来源和项目。"""
        # 看守采集读进程表：不放替身就经系统 PATH 读本机真的进程。
        _canned_command(self.tmp, "ps")
        _canned_command(self.tmp, "lsof")
        (self.project / "README.md").write_text("demo\n", encoding="utf-8")
        for argv in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
            done = run.run(argv, cwd=self.project)
            self.assertEqual(done.code, 0, done.err)
        coord = self.project / ".scratch" / "coord"
        coord.mkdir(parents=True)
        (coord / "lead.md").write_text("Worker prefix: orc\n", encoding="utf-8")
        # 座位文件的会话和快照里的一致，座位才算对。
        (coord / "seat.json").write_text(json.dumps({"pane_id": LEAD_PANE, "agent_session": "sess-lead"}),
                                         encoding="utf-8")
        self._local_workspace()
        self._local_agent("w1:t1", LEAD_PANE, LEAD, "idle", session="sess-lead")
        self._local_agent("w1:t2", "w1:p2", "orc-x2", "working")
        board = self._start(watch=True, notify_now=True)

        received = self._wait("领队收到自动消息", lambda: fake_herdr.received(self.herdr, LEAD))

        self.assertEqual(len(received), 1, received)
        self.assertTrue(received[0].startswith("【看板自动消息】"), received[0])
        # 看板是领队收到以后才写发话记录的：等它写下来再看。
        logged = self._wait("发话记录有一行", lambda: self._send_log(board))
        self.assertEqual(len(logged), 1, logged)
        self.assertEqual([logged[0].get(k) for k in ("pane", "project", "source", "text")],
                         [LEAD_PANE, "w1", "auto-notify", received[0]])
        self.assertNotIn("machine", logged[0])
        recent = self._board(board)["auto_notify"]["recent"]
        self.assertEqual([(r["kind"], r["state"]) for r in recent], [("watchdog", "sent")])

    def test_hc_remote_machine_snapshot_and_read(self):
        hc_state = self.tmp / "hc-remote.json"
        fake_hc.init_state(hc_state)
        fake_hc.install_fake_hc(hc_state)
        fake_hc.add_machine(hc_state, "rbox", "rbox.example.com", state="connected")
        fake_hc.add_terminal(
            hc_state,
            "/srv/demo/remote-hc",
            tid="t1b",
            machine="rbox",
            name="orc-rhc",
            template="claude",
            status="idle",
            screen=VISIBLE,
        )
        fake_hc.add_machine(hc_state, "downbox", "downbox.example.com", state="unreachable")

        from orc.base import terminal

        terminal._reset_hc_cooldown()
        with mock.patch.dict(os.environ, run.fake_env()):
            snap = terminal.snapshot(machine="rbox")
            self.assertEqual([p["pane_id"] for p in snap["panes"]], ["t1b"])
            self.assertEqual(terminal.read("rbox/t1b", source="visible"), VISIBLE)
            with self.assertRaises(terminal.TerminalError):
                terminal.snapshot(machine="downbox")


if __name__ == "__main__":
    unittest.main()
