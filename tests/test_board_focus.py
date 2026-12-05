"""`/api/focus` 对本机校验与错误映射的 HTTP 安全网（#141）。"""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import act.window
from tests.support import clock, fake_hc, fake_herdr, run
from tests.support.board import start_board

WORKER = "orc-x7"
PANE = "w1:p3"


class BoardFocusTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="orcboard-focus-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.herdr = fake_herdr.new_world(self.tmp / "herdr")
        fake_herdr.install_fake_herdr(self.herdr)
        self.hc = self.tmp / "hc" / "state.json"
        fake_hc.init_state(self.hc)
        fake_hc.install_fake_hc(self.hc)
        fake_hc.add_terminal(self.hc, str(self.tmp / "ws" / "demo"), tid="t7", name="orc-hc1", template="claude", status="idle")
        fake_hc.add_terminal(self.hc, str(self.tmp / "ws" / "demo"), tid="t1b", name="orc-hc2", template="claude", status="idle")
        self.project = self.tmp / "ws" / "demo"
        self.project.mkdir(parents=True)
        fake_herdr.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)
        fake_herdr.add_tab(self.herdr, "w1:t3", ws="w1", label=WORKER)
        fake_herdr.add_pane(self.herdr, PANE, tab="w1:t3", cwd=self.project)
        fake_herdr.add_agent(self.herdr, PANE, name=WORKER, status="idle")

    def _start(self):
        holder = []
        self.addCleanup(lambda: holder and self.assertTrue(holder[0].exited(), "用例结束后看板子进程还在"))
        board = start_board(self, tmp=self.tmp)
        holder.append(board)
        self._wait_worker(board)
        return board

    def _wait_worker(self, board):
        deadline = time.monotonic() + clock.COMMAND_TIMEOUT
        while True:
            code, payload = board.get("/api/board")
            self.assertEqual(code, 200, payload)
            for project in (payload.get("board") or {}).get("projects") or []:
                for row in project.get("all_agents") or []:
                    if row.get("name") == WORKER:
                        return
            if time.monotonic() > deadline:
                self.fail(f"{clock.COMMAND_TIMEOUT} 秒内没等到 /api/board 列出 {WORKER}")
            time.sleep(clock.POLL)

    def test_focus_refuses_nonexistent_local_pane_with_400(self):
        """不存在的本机窗格编号与无 AI 窗格均回 400（由 web/errors.py 映射 TerminalError），不切窗格。"""
        fake_herdr.add_tab(self.herdr, "w1:t2", ws="w1", label="empty")
        fake_herdr.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.project)
        board = self._start()

        for pane in ("w9:p9", "w1:p2"):
            with self.subTest(pane=pane):
                code, payload = board.post("/api/focus", {"pane": pane})
                self.assertEqual(code, 400, payload)
                self.assertEqual(
                    payload,
                    {"error": "这个 pane 里已经没有 agent 了", "code": "BadRequest"},
                )
                self.assertEqual(fake_herdr.focused(self.herdr), "")

    def test_focus_refuses_agent_name_with_400_and_original_message(self):
        """只认窗格编号：传在场 AI 名字或不存在的 AI 名字都回 400 和 `not a pane id:`，不切窗格。"""
        board = self._start()

        for target, expected_error in (
            ("orc-x7", "not a pane id: 'orc-x7'"),
            ("nobody-here", "not a pane id: 'nobody-here'"),
        ):
            with self.subTest(target=target):
                code, payload = board.post("/api/focus", {"pane": target})
                self.assertEqual(code, 400, payload)
                self.assertEqual(
                    payload,
                    {"error": expected_error, "code": "BadRequest"},
                )
                self.assertEqual(fake_herdr.focused(self.herdr), "")

    def test_focus_refuses_malformed_or_missing_pane_id_and_allows_valid_pane(self):
        """写错格式或缺省窗格编号回 400 和 `not a pane id:`；合法本机窗格仍可正常切换。"""
        board = self._start()

        for body, expected_error in (
            ({"pane": "abc def"}, "not a pane id: 'abc def'"),
            ({"pane": ""}, "not a pane id: ''"),
            ({}, "not a pane id: None"),
        ):
            with self.subTest(body=body):
                code, payload = board.post("/api/focus", body)
                self.assertEqual(code, 400, payload)
                self.assertEqual(
                    payload,
                    {"error": expected_error, "code": "BadRequest"},
                )
                self.assertEqual(fake_herdr.focused(self.herdr), "")

        code, payload = board.post("/api/focus", {"pane": PANE})
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(fake_herdr.focused(self.herdr), PANE)

    def test_focus_and_reply_summary_accept_hc_pane_shape_and_reject_words(self):
        """`t7`/`t1b`/`t1v`/`t1q` 过正则校验到 hc 不支持聚焦，词类串与尾部换行被拒。"""
        board = self._start()
        for tid in ("t7", "t1b", "t1v", "t1q"):
            with self.subTest(focus_tid=tid):
                code, payload = board.post("/api/focus", {"pane": tid})
                self.assertEqual(code, 400, payload)
                self.assertEqual(payload.get("error"), "hc does not support focus")
            with self.subTest(reply_tid=tid):
                code, payload = board.get(f"/api/reply-summary?pane={tid}")
                self.assertEqual(code, 200, payload)

        for bad in ("tab", "tea", "tee", "test"):
            with self.subTest(focus_bad=bad):
                code, payload = board.post("/api/focus", {"pane": bad})
                self.assertEqual(code, 400, payload)
                self.assertEqual(payload.get("error"), f"not a pane id: {bad!r}")
            with self.subTest(reply_bad=bad):
                code, payload = board.get(f"/api/reply-summary?pane={bad}")
                self.assertEqual(code, 400, payload)
                self.assertEqual(payload, {"error": "not a pane id"})

        code, payload = board.get("/api/reply-summary?pane=t7%0A")
        self.assertEqual(code, 400, payload)
        self.assertEqual(payload, {"error": "not a pane id"})

    def test_raise_terminal_recognizes_hc_tui_and_ignores_non_tui_subcommands(self):
        """`raise_terminal` 认出 `hc` / `hc attach` 所在终端应用，忽略 `hc connect` / `hc ls` 等子命令。"""
        cases = (
            (
                "attach",
                "\n".join([
                    "  100     1 /Applications/Wrong.app/Contents/MacOS/wrong",
                    "  101   100 /usr/local/bin/hc connect",
                    "  102   100 hc ls --json",
                    "  200     1 /Applications/Ghostty.app/Contents/MacOS/ghostty",
                    "  201   200 /usr/local/bin/hc attach",
                ]) + "\n",
                ["/Applications/Ghostty.app"],
            ),
            (
                "bare_hc",
                "\n".join([
                    "  300     1 /Applications/iTerm.app/Contents/MacOS/iTerm2",
                    "  301   300 hc --theme=dark",
                ]) + "\n",
                ["/Applications/iTerm.app"],
            ),
        )
        for label, ps_out, expected_apps in cases:
            with self.subTest(case=label):
                opened = []

                def fake_run(argv, *, _ps_out=ps_out, _opened=opened, **kwargs):
                    if argv[:2] == ["ps", "-axo"]:
                        return subprocess.CompletedProcess(argv, 0, _ps_out, "")
                    if argv[:2] == ["open", "-a"]:
                        _opened.append(argv[2])
                        return subprocess.CompletedProcess(argv, 0, "", "")
                    raise AssertionError(f"unexpected subprocess.run: {argv}")

                with mock.patch.dict(os.environ, {}, clear=False), \
                     mock.patch.object(act.window.sys, "platform", "darwin"), \
                     mock.patch.object(act.window.subprocess, "run", side_effect=fake_run):
                    os.environ.pop("ORCBOARD_NO_RAISE", None)
                    act.window.raise_terminal()
                self.assertEqual(opened, expected_apps)


if __name__ == "__main__":
    unittest.main()
