"""看板网页接口上用到终端的六样动作：对外行为的安全网（#60）。

每条用例起一份看板（`tests/support/board.py`，子进程），只经 HTTP 和假程序的状态说话：假 herdr 摆世界、问它收到了
什么；发话记录读看板数据目录里的 `sends.jsonl`。
"""

import json
import os
import shutil
import socket
import tempfile
import time
import unittest
from pathlib import Path

from tests.support import clock, fake_github, fake_herdr, run
from tests.support.board import start_board

WORKER = "orc-x7"
PANE = "w1:p3"
LEAD = "lead-demo"
LEAD_PANE = "w1:p1"

# Claude Code 画在终端里的一个单选框（照 screen_dialog.py 认的样子编）：两个选项，加一个「Type something.」。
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


def _fake_credential():
    """一个 `infer.redact` 认得的假令牌（gh 的个人令牌写法），运行时拼，不以整串出现在文件里。"""
    return "gh" + "p_" + "".join("Ab3xY9"[i % 6] for i in range(36))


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


class BoardTerminalTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="orcboard-board-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.herdr = fake_herdr.new_world(self.tmp / "herdr")
        fake_herdr.install_fake_herdr(self.herdr)
        self.project = self.tmp / "ws" / "demo"
        self.project.mkdir(parents=True)

    # ------------------------------------------------------------------ 摆世界、起看板

    def _workspace(self):
        fake_herdr.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)

    def _agent(self, tab, pane, name, status, **pane_kw):
        fake_herdr.add_tab(self.herdr, tab, ws="w1", label=name)
        fake_herdr.add_pane(self.herdr, pane, tab=tab, cwd=self.project, **pane_kw)
        fake_herdr.add_agent(self.herdr, pane, name=name, status=status)

    def _one_worker(self, status="idle", **pane_kw):
        self._workspace()
        self._agent("w1:t3", PANE, WORKER, status, **pane_kw)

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

    def _rows(self, board):
        """/api/board 里各个 AI 的行，按名字。"""
        code, payload = board.get("/api/board")
        self.assertEqual(code, 200, payload)
        rows = {}
        for project in (payload.get("board") or {}).get("projects") or []:
            for row in project.get("all_agents") or []:
                rows[row.get("name")] = row
        return rows

    def _wait_listed(self, board, *names):
        return self._wait(f"/api/board 列出 {', '.join(names)}",
                          lambda: (lambda rows: rows if all(n in rows for n in names) else None)(self._rows(board)))

    def _lead(self, board):
        code, payload = board.get("/api/board")
        self.assertEqual(code, 200, payload)
        for project in (payload.get("board") or {}).get("projects") or []:
            if (project.get("lead") or {}).get("name") == LEAD:
                return project
        return None

    def _held(self, board, pane):
        """/api/board 里发往这个窗格的发件箱条目。看板把一个工作区的发件箱挂在它的领队那一行上。"""
        code, payload = board.get("/api/board")
        self.assertEqual(code, 200, payload)
        items = []
        for project in (payload.get("board") or {}).get("projects") or []:
            held = (project.get("lead") or {}).get("held") or {}
            items += [i for i in held.get("items") or [] if i.get("pane") == pane]
        return items

    def _send_log(self, board):
        path = board.state_dir / "sends.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ------------------------------------------------------------------ 用例

    def test_reply_reaches_the_worker_and_is_logged(self):
        """1. 发一句话：工人一字不差收到一条；发话记录多一行，权限 600。"""
        self._one_worker()
        board = self._start()
        self._wait_listed(board, WORKER)
        before = self._send_log(board)
        text = "把第三段的数字再核对一遍，核完回我一句"

        code, payload = board.post("/api/reply", {"pane": PANE, "text": text})

        self.assertEqual(code, 200, payload)
        self.assertEqual(fake_herdr.received(self.herdr, WORKER), [text])
        after = self._send_log(board)
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual((after[-1]["pane"], after[-1]["text"]), (PANE, text))
        self.assertEqual(os.stat(board.state_dir / "sends.jsonl").st_mode & 0o777, 0o600)

    def test_send_log_hides_a_token(self):
        """2. 发话记录遮密钥：工人收到原话，记录里没有令牌。"""
        self._one_worker()
        board = self._start()
        self._wait_listed(board, WORKER)
        planted = _fake_credential()
        text = f"新的令牌是 {planted} 换上再跑"

        code, payload = board.post("/api/reply", {"pane": PANE, "text": text})

        self.assertEqual(code, 200, payload)
        # 不用 assertEqual：失败信息会把令牌打出来。
        self.assertTrue(fake_herdr.received(self.herdr, WORKER) == [text], "工人收到的不是原话")
        logged = [entry["text"] for entry in self._send_log(board) if entry["pane"] == PANE]
        self.assertEqual(len(logged), 1)
        self.assertFalse(planted in logged[0], "发话记录里有令牌原文")

    def test_reply_to_a_worker_waiting_for_a_key(self):
        """3. 工人在等按键时发话：话没进去，发话记录不多行，发件箱里这条没有算送到。"""
        self._one_worker(status="blocked")
        # 发件箱只挂在领队那一行上：工作区里要有领队，才看得到这条的结果。
        self._agent("w1:t1", LEAD_PANE, LEAD, "idle")
        board = self._start()
        self._wait_listed(board, WORKER, LEAD)
        before = self._send_log(board)

        board.post("/api/reply", {"pane": PANE, "text": "这一句不该进到窗格里去"})

        items = self._wait("发件箱里这条有了结果",
                           lambda: [i for i in self._held(board, PANE) if i["status"] not in ("sending", "verifying")])
        self.assertEqual([i["status"] for i in items], ["uncertain"])
        self.assertEqual(fake_herdr.received(self.herdr, WORKER), [])
        self.assertEqual(self._send_log(board), before)

    def test_peek_reads_the_visible_screen(self):
        """4. 看屏幕：读的是 visible 那一屏；读不到时说「读不到屏幕：」。"""
        visible = "第一行旧输出\n正在跑第 3 步\n第 3 步跑完了\n"
        self._one_worker(screen="别的来源的一屏\n", screens={"visible": visible})
        board = self._start()
        self._wait_listed(board, WORKER)

        code, payload = board.get(f"/api/peek?pane={PANE}&screen=1")

        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["text"].splitlines()[-2:], ["正在跑第 3 步", "第 3 步跑完了"])
        self.assertNotIn("别的来源的一屏", payload["text"])

        fake_herdr.add_failure(self.herdr, command="agent read", who=PANE, code="pane_not_found")
        code, payload = board.get(f"/api/peek?pane={PANE}&screen=1")

        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["text"].startswith("读不到屏幕："), payload["text"])

    def test_focus_switches_to_the_pane_and_refuses_a_remote_one(self):
        """5. 切窗格：本机窗格切过去；远程窗格回 400，说明是远程的，不切。"""
        self._one_worker()
        board = self._start()
        self._wait_listed(board, WORKER)

        code, payload = board.post("/api/focus", {"pane": PANE})

        self.assertEqual(code, 200, payload)
        self.assertEqual(fake_herdr.focused(self.herdr), PANE)

        code, payload = board.post("/api/focus", {"pane": f"m1/{PANE}"})

        self.assertEqual(code, 400, payload)
        # 拒远程窗格那段不在时，同一个请求也回 400（窗格编号认不出），只是说法不同：说法分得出是哪一段拒的。
        self.assertEqual(payload["error"], "远程机器上的窗格不能从看板切过去")
        self.assertEqual(fake_herdr.focused(self.herdr), PANE)

    def test_answer_dialog_presses_the_option_key(self):
        """6. 答选择框：领队窗格里画着单选框，选第 2 项（option 1），窗格里按下的恰好是一个「2」。"""
        self._workspace()
        self._agent("w1:t1", LEAD_PANE, LEAD, "blocked", screen=DIALOG_SCREEN)
        # 按了键，选择框就关了、领队接着干活：看板不会再按第二次。
        fake_herdr.add_reaction(self.herdr, on="send-keys", who=LEAD,
                                then=[{"status": "working", "screen": "接着干活\n"}])
        board = self._start()
        project = self._wait("/api/board 上领队的选择框",
                             lambda: (lambda p: p if p and (p["lead"].get("dialog") or {}).get("tool_id") else None)(
                                 self._lead(board)))
        dialog = project["lead"]["dialog"]
        self.assertEqual([o["label"] for o in dialog["options"]], ["左边", "右边"])

        code, payload = board.post("/api/answer-dialog",
                                   {"pane": LEAD_PANE, "tool_id": dialog["tool_id"], "option": 1})

        self.assertEqual(code, 200, payload)
        self._wait("按键送到", lambda: [i for i in self._held(board, LEAD_PANE) if i["status"] == "delivered"])
        self.assertEqual(fake_herdr.keys(self.herdr, LEAD), ["2"])

    def test_clean_closes_only_the_finished_workers_tab(self):
        """7. 清理页关一个窗口：盘点出做完的工人，按它的编号清理，关掉的只有它的标签页。"""
        fake_github.install_fake_gh(fake_github.new_world(self.tmp / "gh" / "state.json"))
        _canned_command(self.tmp, "ps")
        _canned_command(self.tmp, "lsof")
        _canned_command(self.tmp, "docker", exit_code=1)
        git = [["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]]
        (self.project / "README.md").write_text("demo\n", encoding="utf-8")
        for argv in git:
            done = run.run(argv, cwd=self.project)
            self.assertEqual(done.code, 0, done.err)
        coord = self.project / ".scratch" / "coord"
        coord.mkdir(parents=True)
        (coord / "lead.md").write_text("Worker prefix: orc\n", encoding="utf-8")
        (coord / "seat.json").write_text(json.dumps({"pane_id": LEAD_PANE}), encoding="utf-8")
        # 做完的工人：接力记录带合并提交和 head、没有 pid，「做完」只看这份文件，不问 GitHub。
        (coord / "relay-7.json").write_text(json.dumps({"merged_sha": "a" * 40, "head": "b" * 40}), encoding="utf-8")
        (self.tmp / "keep.json").write_text(json.dumps({"names": [], "paths": []}), encoding="utf-8")
        self._workspace()
        self._agent("w1:t1", LEAD_PANE, LEAD, "idle")
        self._agent("w1:t2", "w1:p2", WORKER, "done")
        self._agent("w1:t3", "w1:p3", "orc-x8", "working")
        board = self._start(audit_cwd=self.project)

        code, payload = board.post("/api/resources/check", {})
        self.assertEqual(code, 200, payload)
        snapshot = self._wait("盘点出条目",
                              lambda: (lambda s: s if s.get("state") == "done" and s.get("items") else None)(
                                  board.get("/api/resources")[1]))
        ids = [item["id"] for item in snapshot["items"] if item.get("name") == WORKER]
        self.assertEqual(len(ids), 1, snapshot["items"])

        code, payload = board.post("/api/resources/clean", {"ids": ids})

        self.assertEqual(code, 200, payload)
        closed = fake_herdr.closed(self.herdr)
        self.assertEqual(sorted(r["tab"] for r in closed if r["what"] == "tab"), ["w1:t2"])
        self.assertEqual(sorted(r["pane"] for r in closed if r["what"] == "pane"), ["w1:p2"])

    def test_poll_reports_each_workers_status(self):
        """8. 采集一轮：三个工人的状态和假世界一致；改了一个，下一轮跟着变。"""
        self._workspace()
        self._agent("w1:t1", "w1:p1", "orc-x1", "idle")
        self._agent("w1:t2", "w1:p2", "orc-x2", "working")
        self._agent("w1:t3", "w1:p3", "orc-x3", "done")
        board = self._start()

        rows = self._wait_listed(board, "orc-x1", "orc-x2", "orc-x3")

        self.assertEqual({name: rows[name]["status"] for name in ("orc-x1", "orc-x2", "orc-x3")},
                         {"orc-x1": "idle", "orc-x2": "working", "orc-x3": "done"})

        fake_herdr.set_status(self.herdr, "orc-x1", "working")

        self._wait("orc-x1 在 /api/board 上变成 working", lambda: self._rows(board)["orc-x1"]["status"] == "working")

    def test_a_started_board_stops(self):
        """9. 起过的看板停得下来：停了以后再等一会儿，没有谁去调 tools/fake-bin，端口也连不上。"""
        self._one_worker()
        board = self._start(watch=True, ci=True)
        self._wait("/api/board 回 200", lambda: board.get("/api/board")[0] == 200)
        for path in ("/api/issues", "/api/ci"):
            code, payload = board.get(path)
            self.assertNotEqual(code, 500, (path, payload))

        board.close()

        self.assertTrue(board.exited())
        time.sleep(3 * clock.SCALE)
        log = Path(os.environ["ORCBOARD_FAKE_BIN_LOG"])
        self.assertEqual(log.read_text(encoding="utf-8") if log.exists() else "", "")
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", board.port), timeout=clock.COMMAND_TIMEOUT).close()


if __name__ == "__main__":
    unittest.main()
