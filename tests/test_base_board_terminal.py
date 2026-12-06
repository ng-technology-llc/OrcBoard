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

from unittest import mock

import collect.transcript_locate as transcript_locate
import jobs.locate as jobs_locate
from tests.support import clock, fake_github, fake_hc, fake_herdr, run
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

        fake_herdr.add_failure(self.herdr, command="pane read", who=PANE, code="pane_not_found")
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

    def test_lead_health_carries_the_monitor_block_next_to_the_old_fields(self):
        """10. 领队监控（#250）：/api/board 上领队的 lead.health 多一块 monitor（level、reasons、dispatch_paused、
        merge_paused、inspect_status、checked_at），原有各块照旧在；monitor 合 board/lead.json 的约定（不许多字段）。
        协调目录里一条拆单超出计划一半以上（琥珀）、派单已停但合入没停。这份看板不起巡检线程，monitor 由每轮采集给出。"""
        coord = self.project / ".scratch" / "coord"
        coord.mkdir(parents=True)
        rows = [
            {"id": "R1", "said": "tidy the meeting room ledger", "said_at": "2025-06-15T08:00:00+00:00",
             "state": "doing", "title": "活动室台账", "now": "dispatching", "next": "review",
             "issues": [11, 12, 13, 14], "planned_count": 2},
            {"id": "R2", "said": "log the folding chairs", "said_at": "2025-06-15T08:30:00+00:00",
             "state": "doing", "title": "借还登记", "now": "dispatching", "next": "review",
             "issues": [21, 22], "planned_count": 3},
        ]
        (coord / "requests.json").write_text(json.dumps({
            "version": 1, "lead": {"name": LEAD, "pane": LEAD_PANE, "updated_at": "2025-06-15T10:00:00+00:00"},
            "updated_at": "2025-06-15T10:00:00+00:00", "requests": rows,
        }, ensure_ascii=False), encoding="utf-8")
        (coord / "dispatch-paused.json").write_text(json.dumps({
            "paused": True, "pause_merge": False, "reason": "评审积压先消化", "paused_at": "2025-06-15T10:05:00Z",
        }, ensure_ascii=False), encoding="utf-8")
        fake_github.install_fake_gh(fake_github.new_world(self.tmp / "gh" / "state.json"))
        self._workspace()
        self._agent("w1:t1", LEAD_PANE, LEAD, "idle")
        board = self._start(watch=True)

        deadline = time.monotonic() + 60 * clock.SCALE
        project = None
        while time.monotonic() < deadline:
            project = self._lead(board)
            if isinstance(((project or {}).get("lead") or {}).get("health", {}).get("monitor"), dict):
                break
            time.sleep(clock.POLL)
        health = ((project or {}).get("lead") or {}).get("health") or {}
        monitor = health.get("monitor")
        self.assertIsInstance(monitor, dict, f"/api/board 上领队的健康块里没有 monitor：{sorted(health)}")
        self.assertEqual(monitor.get("level"), "amber", monitor)
        self.assertEqual([r.get("key") for r in monitor.get("reasons") or []], ["issue_expansion"], monitor)
        self.assertIs(monitor.get("dispatch_paused"), True)
        self.assertIs(monitor.get("merge_paused"), False)
        self.assertEqual(monitor.get("inspect_status"), "idle")
        self.assertRegex(monitor.get("checked_at") or "", r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        for key in ("seat", "handoff", "relays", "relay_stops", "watchdog", "questions", "requests", "context_used",
                    "problems", "notice"):
            self.assertIn(key, health, f"加了 monitor 以后健康块少了 {key}")

        from tools import contract_check

        schemas = Path(__file__).resolve().parents[1] / "docs" / "contract" / "schemas" / "board"
        validator = contract_check.Validator(
            {"$ref": "lead.json#/$defs/lead/properties/health/properties/monitor"}, base_dir=schemas, strict=True)
        self.assertEqual(validator.validate(monitor), [], monitor)

    # ------------------------------------------------------------------ 不再猜题（#285）

    def _project_of(self, board, lead_name):
        code, payload = board.get("/api/board")
        self.assertEqual(code, 200, payload)
        for project in (payload.get("board") or {}).get("projects") or []:
            if (project.get("lead") or {}).get("name") == lead_name:
                return project
        return None

    def _seed_state(self, data):
        """看板起来以前先写好它的状态文件（start_board 给它的 ORCBOARD_STATE 是 <tmp>/board-state/state.json）。"""
        state_dir = self.tmp / "board-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "state.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _saved_answers(self, board):
        """看板存下的「答过的题」，按工作区。"""
        import store.state

        return store.state.read_saved(board.state_dir / "state.json").get("lead_answered") or {}

    def test_answer_to_a_card_not_from_questions_file_is_refused(self):
        """11. 不再猜题（#285）：没用 questions.json 的领队，状态文件里残留的旧猜题记录不出卡，照那张旧卡回答直接
        409，发件箱里不多东西；同一份看板上用着 questions.json 的领队照常能答。"""
        notes_lead, notes_pane = "lead-notes", "w2:p1"

        def stamp(ago):
            return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - ago))

        notes = self.tmp / "ws" / "notes"
        coord = notes / ".scratch" / "coord"
        coord.mkdir(parents=True)
        (coord / "questions.json").write_text(json.dumps({
            "version": 1, "updated_at": stamp(600), "lead": {"name": notes_lead, "pane": notes_pane},
            "questions": [
                {"id": "Q5", "title": "图书角是否在周末开放", "body": "周末来借书的人多。", "reply": "choice",
                 "options": [{"key": "A", "label": "开放", "detail": "周末安排一人值班。"},
                             {"key": "B", "label": "不开放", "detail": "只在工作日开。"}],
                 "recommended": "A", "reason": "周末借书的人最多。", "asked_at": stamp(900), "status": "open",
                 "answer": None, "answered_at": None},
                {"id": "Q6", "title": "旧杂志放哪一层", "body": "", "reply": "text", "options": [],
                 "recommended": None, "reason": "", "asked_at": stamp(800), "status": "withdrawn",
                 "answer": None, "answered_at": None},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        self._seed_state({
            # 旧版本从领队的话里猜出来、存进状态文件的一道题，还没清掉。
            "lead_ask_records": {"w1": {"rec-open": {"ask": {
                "question": "旧报纸要不要一起回收？", "from_at": stamp(3600), "ask_id": "a1b2c3d4e5f6",
                "kind": "choice", "options": [{"label": "是", "reply": "是"}, {"label": "不是", "reply": "不是"}],
                "recommend": "是", "pro": "腾出地方", "con": "要多跑一趟",
            }, "cleared": None}}},
            "coord_dirs": {"w2": [str(coord)]},
        })
        self._workspace()
        self._agent("w1:t1", LEAD_PANE, LEAD, "blocked")
        fake_herdr.add_workspace(self.herdr, "w2", label="notes", cwd=notes)
        fake_herdr.add_tab(self.herdr, "w2:t1", ws="w2", label=notes_lead)
        fake_herdr.add_pane(self.herdr, notes_pane, tab="w2:t1", cwd=notes)
        fake_herdr.add_agent(self.herdr, notes_pane, name=notes_lead, status="idle")
        board = self._start()
        self._wait("questions.json 里的 Q5 出了卡", lambda: any(
            ask.get("ask_id") == "file:Q5"
            for ask in ((((self._project_of(board, notes_lead) or {}).get("lead") or {}).get("report") or {})
                        .get("asks") or [])
        ))
        self._wait_listed(board, LEAD)

        code, payload = board.post("/api/answer", {"pane": notes_pane, "ask_id": "file:Q5", "option": 0})
        self.assertEqual(code, 200, payload)

        code, payload = board.post("/api/answer", {"pane": LEAD_PANE, "ask_id": "a1b2c3d4e5f6", "option": 0})
        self.assertEqual((code, (payload or {}).get("code")), (409, "AnswerConflict"), payload)
        self.assertEqual(self._held(board, LEAD_PANE), [])
        lead = (self._lead(board) or {}).get("lead") or {}
        self.assertEqual(((lead.get("report") or {}).get("asks")) or [], [], "残留的旧猜题记录又出了卡")
        self.assertNotIn("旧报纸", str(lead.get("question") or ""))

    def test_reply_in_answer_words_is_not_kept_as_an_answer(self):
        """12. 不再猜题（#285）：对领队发一句「回答「…」：…」写法的话，领队一字不差收到；看板不把它记成哪道题的回答。"""
        self._workspace()
        self._agent("w1:t1", LEAD_PANE, LEAD, "idle")
        board = self._start()
        self._wait("领队那一行", lambda: self._lead(board))
        text = "回答「旧报纸要不要一起回收？」：是，下周一起送走"

        code, payload = board.post("/api/reply", {"pane": LEAD_PANE, "text": text})

        self.assertEqual(code, 200, payload)
        self.assertEqual(fake_herdr.received(self.herdr, LEAD), [text])
        self.assertNotIn("w1", self._saved_answers(board), "看板从发出去的话里认出了一道题的回答")

    def test_poll_keeps_no_answer_from_the_lead_chat(self):
        """13. 不再猜题（#285）：领队的对话里有一条照看板回答格式写的消息，看板每轮读对话时不再把它记成哪道题的回答。"""
        home = self.tmp / "home"
        session = "sess-shelf-285"
        transcript = home / ".claude" / "projects" / "-srv-example-demo" / f"{session}.jsonl"
        transcript.parent.mkdir(parents=True)

        def stamp(ago):
            return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - ago))

        said = [
            ("user", 2400, "先把旧书清点完"),
            ("assistant", 1800, "清点完了，四十本。旧报纸要不要一起回收？"),
            ("user", 1200, "回答「旧报纸要不要一起回收？」：是，下周一起送走"),
            ("assistant", 600, "好的，记下了，下周一起送走。"),
        ]
        lines = []
        for role, ago, text in said:
            record = {"type": role, "timestamp": stamp(ago), "message": {"role": role, "content": text}}
            if role == "user":
                record["origin"] = {"kind": "human"}  # Owner 自己打的字（不是任务通知之类的事件）
            else:
                record["message"]["content"] = [{"type": "text", "text": text}]
            lines.append(json.dumps(record, ensure_ascii=False))
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._workspace()
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label=LEAD)
        fake_herdr.add_pane(self.herdr, LEAD_PANE, tab="w1:t1", cwd=self.project)
        fake_herdr.add_agent(self.herdr, LEAD_PANE, name=LEAD, status="idle", session=session)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            board = self._start()

        self._wait("看板读到了领队的对话",
                   lambda: (((self._lead(board) or {}).get("lead") or {}).get("last_exchange")))

        self.assertNotIn("w1", self._saved_answers(board), "看板从领队的对话里认出了一道题的回答")


class ResourcesBaseCleanupTest(unittest.TestCase):
    """#166 补充安全网：覆盖多窗格关工人、空闲终端进程信息与已合入目录查 GitHub。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="orcboard-res-base-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.herdr = fake_herdr.new_world(self.tmp / "herdr")
        fake_herdr.install_fake_herdr(self.herdr)
        self.gh = fake_github.new_world(self.tmp / "gh" / "state.json")
        fake_github.install_fake_gh(self.gh)
        _canned_command(self.tmp, "ps")
        _canned_command(self.tmp, "lsof")
        _canned_command(self.tmp, "docker", exit_code=1)
        self.project = self.tmp / "ws" / "demo"
        self.project.mkdir(parents=True)
        (self.tmp / "keep.json").write_text(json.dumps({"names": [], "paths": []}), encoding="utf-8")

    def _git(self, repo, *args):
        done = run.run(
            ["git", "-c", "user.name=orcboard-test", "-c", "user.email=orcboard-test.invalid", *args],
            cwd=repo,
        )
        self.assertEqual(done.code, 0, done.err)
        return done.out.strip()

    def _init_repo_with_origin(self):
        bare = self.tmp / "origin.git"
        done = run.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        (self.project / "README.md").write_text("demo\n", encoding="utf-8")
        self._git(self.project, "init", "-q", "-b", "main")
        self._git(self.project, "add", "-A")
        self._git(self.project, "commit", "-q", "-m", "init")
        self._git(self.project, "remote", "add", "origin", str(bare))
        self._git(self.project, "push", "-q", "-u", "origin", "main")
        self._git(self.project, "remote", "set-head", "origin", "main")

    def _write_coord(self, *relays):
        coord = self.project / ".scratch" / "coord"
        coord.mkdir(parents=True)
        (coord / "lead.md").write_text("Worker prefix: orc\n", encoding="utf-8")
        (coord / "seat.json").write_text(json.dumps({"pane_id": LEAD_PANE}), encoding="utf-8")
        for issue_no, payload in relays:
            (coord / f"relay-{issue_no}.json").write_text(json.dumps(payload), encoding="utf-8")

    def _start(self):
        holder = []
        self.addCleanup(lambda: holder and self.assertTrue(holder[0].exited(), "用例结束后看板子进程还在"))
        board = start_board(self, tmp=self.tmp, audit_cwd=self.project)
        holder.append(board)
        return board

    def _wait_check_done(self, fetch):
        deadline = time.monotonic() + clock.COMMAND_TIMEOUT
        while True:
            snap = fetch()
            if snap.get("state") == "done":
                return snap
            if snap.get("state") == "error":
                self.fail(f"盘点失败：{snap.get('error')}")
            if time.monotonic() > deadline:
                self.fail(f"{clock.COMMAND_TIMEOUT} 秒内没等到盘点完成：{snap}")
            time.sleep(clock.POLL)

    def test_clean_closes_only_the_workers_pane_in_a_multi_pane_tab(self):
        """多窗格标签页里的做完工人：清理只关这个工人的窗格，不关整组标签页和同页窗格。"""
        (self.project / "README.md").write_text("demo\n", encoding="utf-8")
        self._git(self.project, "init", "-q", "-b", "main")
        self._git(self.project, "add", "-A")
        self._git(self.project, "commit", "-q", "-m", "init")
        self._write_coord((7, {"merged_sha": "a" * 40, "head": "b" * 40}))

        fake_herdr.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label=LEAD)
        fake_herdr.add_pane(self.herdr, LEAD_PANE, tab="w1:t1", cwd=self.project)
        fake_herdr.add_agent(self.herdr, LEAD_PANE, name=LEAD, status="idle")
        fake_herdr.add_tab(self.herdr, "w1:t2", ws="w1", label=WORKER)
        fake_herdr.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.project)
        fake_herdr.add_agent(self.herdr, "w1:p2", name=WORKER, status="done")
        fake_herdr.add_pane(self.herdr, "w1:p4", tab="w1:t2", cwd=self.project)
        fake_herdr.add_agent(self.herdr, "w1:p4", name="orc-x8", status="working")

        board = self._start()
        code, payload = board.post("/api/resources/check", {})
        self.assertEqual(code, 200, payload)
        snap = self._wait_check_done(lambda: board.get("/api/resources")[1])
        ids = [item["id"] for item in snap["items"] if item.get("name") == WORKER]
        self.assertEqual(len(ids), 1, snap["items"])

        code, payload = board.post("/api/resources/clean", {"ids": ids})
        self.assertEqual(code, 200, payload)

        closed = fake_herdr.closed(self.herdr)
        self.assertEqual([r["pane"] for r in closed if r["what"] == "pane"], ["w1:p2"])
        self.assertEqual([r["tab"] for r in closed if r["what"] == "tab"], [])

    def test_check_and_clean_merged_worktree_reads_github_via_base(self):
        """已合入分支的工作目录：经底座查已合并合并请求、记入 gh 次数，并放行清理目录。"""
        self._init_repo_with_origin()
        self._write_coord()
        wt = self.tmp / "ws" / "demo-wt" / "orc-x9"
        wt.parent.mkdir(parents=True)
        self._git(self.project, "worktree", "add", "-q", "-b", "issue-9", str(wt), "main")
        (wt / "feature.txt").write_text("done\n", encoding="utf-8")
        self._git(wt, "add", "-A")
        self._git(wt, "commit", "-q", "-m", "work on 9")
        head_sha = self._git(wt, "rev-parse", "HEAD")
        past = time.time() - 3 * 3600
        for root, dirs, files in os.walk(wt):
            dirs[:] = [d for d in dirs if d != ".git"]
            for name in [*dirs, *(f for f in files if f != ".git")]:
                os.utime(Path(root) / name, (past, past))
        os.utime(wt, (past, past))

        fake_github.add_issue(self.gh, 9, title="收尾单", state="CLOSED")
        fake_github.add_pr(
            self.gh,
            1,
            title="合入 9",
            head_ref="issue-9",
            head_sha=head_sha,
            base="main",
            state="MERGED",
            closes=[9],
        )
        fake_herdr.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label=LEAD)
        fake_herdr.add_pane(self.herdr, LEAD_PANE, tab="w1:t1", cwd=self.project)
        fake_herdr.add_agent(self.herdr, LEAD_PANE, name=LEAD, status="idle")

        board = self._start()
        code, payload = board.post("/api/resources/check", {})
        self.assertEqual(code, 200, payload)
        snap = self._wait_check_done(lambda: board.get("/api/resources")[1])

        wt_id = f"worktree:{wt}"
        wt_items = [item for item in snap["items"] if item.get("id") == wt_id]
        self.assertEqual(len(wt_items), 1, snap["items"])
        self.assertEqual(wt_items[0]["cleanable"], "auto", wt_items[0])

        pr_calls = [c for c in fake_github.calls(self.gh) if c["argv"][:4] == ["pr", "list", "--state", "merged"]]
        self.assertEqual(len(pr_calls), 1, fake_github.calls(self.gh))

        err_text = board.err_tail(lines=50)
        # audit.py 的 issue view、pr list --head 各 1 次，加上看板 _fetch_merged_prs 的 1 次，共 3 次。
        self.assertEqual(len(fake_github.calls(self.gh)), 3, fake_github.calls(self.gh))
        self.assertIn(" gh=3", err_text, err_text)

        code, payload = board.post("/api/resources/clean", {"ids": [wt_id]})
        self.assertEqual(code, 200, payload)
        self.assertFalse(wt.exists(), board.err_tail(lines=50))

    def test_terminal_process_info_and_worktree_agent_guard_via_base(self):
        """终端进程信息读取、TerminalError 退路，以及工作目录占用与快照失败拦截。"""
        import contextlib
        import io
        from unittest import mock

        import resources

        self._init_repo_with_origin()
        wt = self.tmp / "ws" / "demo-wt" / "orc-x10"
        wt2 = self.tmp / "ws" / "demo-wt" / "orc-x11"
        wt.parent.mkdir(parents=True)
        self._git(self.project, "worktree", "add", "-q", "-b", "issue-10", str(wt), "main")
        self._git(self.project, "worktree", "add", "-q", "-b", "issue-11", str(wt2), "main")

        fake_herdr.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)
        fake_herdr.add_tab(self.herdr, "w1:t4", ws="w1", label="idle-term")
        fake_herdr.add_pane(
            self.herdr, "w1:p4", tab="w1:t4", cwd=self.project, shell_pid=4194401, foreground=[(4194401, "zsh", ["zsh"])]
        )
        fake_herdr.add_tab(self.herdr, "w1:t5", ws="w1", label="orc-x10")
        fake_herdr.add_pane(self.herdr, "w1:p5", tab="w1:t5", cwd=wt)
        fake_herdr.add_agent(self.herdr, "w1:p5", name="orc-x10", status="working")

        audit_script = self.tmp / "stub_audit.py"
        audit_script.write_text(
            "print('reclaim: object=terminal w1:p4 name=idle-term tab=w1:t4 workspace=w1 "
            "workspace_name=demo project=demo prefix=- registered=no fg=none bg=0 last_cmd=ended "
            "idle=10m idle_s=600 tab_panes=1 evidence=empty-shell')\n"
            f"print('reclaim: object=worktree {wt} project=demo evidence=merged')\n"
            f"print('reclaim: object=worktree {wt2} project=demo evidence=merged')\n",
            encoding="utf-8",
        )

        with mock.patch.dict(os.environ, run.fake_env()):
            res = resources.Resources(
                audit=audit_script,
                audit_cwd=self.project,
                keep_path=self.tmp / "keep.json",
                seen_path=self.tmp / "seen.json",
                clean_log_path=self.tmp / "clean.jsonl",
            )
            with contextlib.redirect_stdout(io.StringIO()):
                res.check()
                snap = self._wait_check_done(res.snapshot)

            items = {item["id"]: item for item in snap["items"]}
            self.assertEqual(items["terminal:w1:p4"]["cwd"], str(self.project))
            self.assertEqual(items[f"worktree:{wt}"]["cleanable"], "no")
            self.assertEqual(items[f"worktree:{wt}"]["reason"], "有 agent 正在使用这个目录，不清理")
            self.assertEqual(items[f"worktree:{wt2}"]["cleanable"], "auto")

            fake_herdr.add_failure(
                self.herdr, command="pane process-info", who="w1:p4", nth=2, exit=1, stderr="process-info failed\n", times=1
            )
            with contextlib.redirect_stdout(io.StringIO()):
                out = res.clean(["terminal:w1:p4"])
            self.assertFalse(out["results"][0]["ok"], out)
            self.assertIn("无法读取这个终端的前台进程", out["results"][0]["message"])
            self.assertEqual(fake_herdr.closed(self.herdr), [])

            with contextlib.redirect_stdout(io.StringIO()):
                out = res.clean(["terminal:w1:p4"])
            self.assertTrue(out["results"][0]["ok"], out)
            self.assertEqual([r["pane"] for r in fake_herdr.closed(self.herdr) if r["what"] == "pane"], ["w1:p4"])

            # 无 agent 占用时，若核对前 snapshot 失败，仍应拦截删除 worktree。
            fake_herdr.add_failure(self.herdr, command="api snapshot", exit=1, stderr="snapshot boom\n", times=3)
            with contextlib.redirect_stdout(io.StringIO()):
                out = res.clean([f"worktree:{wt2}"])
            self.assertFalse(out["results"][0]["ok"], out)
            self.assertIn("核对失败", out["results"][0]["message"])
            self.assertTrue(wt2.exists())

            with contextlib.redirect_stdout(io.StringIO()):
                out = res.clean([f"worktree:{wt2}"])
            self.assertTrue(out["results"][0]["ok"], out)
            self.assertFalse(wt2.exists())


class HcBoardAndClaudeFallbackTest(unittest.TestCase):
    """看板经 hc 观测与无会话号 Claude transcript 按目录/存活 PID 兜底测试（#243）。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="orcboard-hc-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.config_dir = self.tmp / "claude-cfg"
        (self.home / ".claude" / "projects").mkdir(parents=True)
        (self.config_dir / "sessions").mkdir(parents=True)

    def test_claude_locator_fallback_checks_created_ms_cwd_and_excludes_live_other_pids(self):
        repo_dir = self.tmp / "demo-proj"
        repo_dir.mkdir()
        cwd = str(repo_dir.resolve())
        slug = cwd.replace("/", "-")
        slug_dir = self.home / ".claude" / "projects" / slug
        slug_dir.mkdir(parents=True)

        old_jsonl = slug_dir / "old-sess.jsonl"
        live_other_jsonl = slug_dir / "other-live-sess.jsonl"
        dead_other_jsonl = slug_dir / "free-dead-sess.jsonl"
        own_jsonl = slug_dir / "own-sess.jsonl"
        for p in (old_jsonl, live_other_jsonl, dead_other_jsonl, own_jsonl):
            p.write_text('{"type":"user","message":{"role":"user","content":"hi"}}\n', encoding="utf-8")

        base_ms = 1_750_000_000_000
        base_s = base_ms / 1000.0
        os.utime(old_jsonl, (base_s - 60, base_s - 60))
        os.utime(dead_other_jsonl, (base_s + 10, base_s + 10))
        os.utime(live_other_jsonl, (base_s + 20, base_s + 20))
        os.utime(own_jsonl, (base_s + 30, base_s + 30))

        # 活进程（当前测试进程 PID）占着 other-live-sess；不存活 PID 占着 free-dead-sess；另一个活 PID 4194999 走自己的 foreground_pid。
        live_pid = os.getpid()
        dead_pid = 4_999_991
        (self.config_dir / "sessions" / f"{live_pid}.json").write_text(
            json.dumps({"pid": live_pid, "sessionId": "other-live-sess"}),
            encoding="utf-8",
        )
        (self.config_dir / "sessions" / f"{dead_pid}.json").write_text(
            json.dumps({"pid": dead_pid, "sessionId": "free-dead-sess"}),
            encoding="utf-8",
        )

        locator = jobs_locate.CachedLocator(home=self.home)
        agent_base = {
            "agent": "claude",
            "cwd": cwd,
            "created_ms": base_ms,
            "pid": 4_194_998,
            "foreground_pid": 4_194_999,
        }
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.config_dir)}):
            # 没有 sid、occupied_sessions 排除 own-sess、live_pid 排除 other-live-sess、old-sess 早于 created_ms → 落到未占用最新的 dead_other_jsonl。
            found = locator.find(agent_base, occupied_sessions={"own-sess"})
            self.assertEqual(found, dead_other_jsonl)

            # 若 foreground_pid 恰好等于 live_pid（是自己的会话），不应排除自己：落到更新的 live_other_jsonl 或 own_jsonl（unoccupied 时）。
            own_agent = dict(agent_base, foreground_pid=live_pid)
            self.assertEqual(locator.find(own_agent), own_jsonl)
            self.assertEqual(locator.find(own_agent, occupied_sessions={"own-sess"}), live_other_jsonl)

            # 有 sid 但 .jsonl 未落盘时返回 None，绝不误兜底到别的会话文件。
            with_missing_sid = dict(agent_base, agent_session={"value": "not-on-disk-sid"})
            self.assertIsNone(locator.find(with_missing_sid))

            # 非正 created_ms 或空 cwd 不兜底。
            self.assertIsNone(locator.find({"agent": "claude", "cwd": cwd, "created_ms": 0}))
            self.assertIsNone(locator.find({"agent": "claude", "cwd": "", "created_ms": base_ms}))
            self.assertIsNone(transcript_locate.Locator(home=self.home).find({"agent": "claude", "cwd": cwd, "created_ms": -1}))

    def test_board_observes_hc_claude_agent_without_session_id_and_closes_pane(self):
        proj = self.tmp / "proj-hc"
        proj.mkdir()
        (proj / ".scratch" / "coord").mkdir(parents=True)
        resolved_proj = str(proj.resolve())
        slug_dir = self.home / ".claude" / "projects" / resolved_proj.replace("/", "-")
        slug_dir.mkdir(parents=True)
        transcript_path = slug_dir / "fallback-sess.jsonl"
        now_ms = int(time.time() * 1000) - 5000
        transcript_path.write_text(
            json.dumps(
                {
                    "type": "user",
                    "origin": {"kind": "human"},
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "message": {"role": "user", "content": "请检查 hc 看板"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        herdr_state = fake_herdr.new_world(self.tmp / "herdr")
        fake_herdr.install_fake_herdr(herdr_state)
        hc_state = self.tmp / "hc" / "state.json"
        fake_hc.init_state(hc_state)
        fake_hc.install_fake_hc(hc_state)
        fake_hc.add_terminal(
            hc_state,
            resolved_proj,
            tid="t7",
            name="orc-x9",
            template="claude",
            status="idle",
            created_ms=now_ms,
            fg_name="claude",
            fg_argv=["claude"],
            fg_pid=4194555,
            pid=4194554,
            argv=["zsh"],
            screen="hc idle prompt\n",
        )
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir)}):
            board = start_board(self, tmp=self.tmp / "board-run")
        deadline = time.monotonic() + 10
        agent_row = None
        while time.monotonic() < deadline:
            code, payload = board.get("/api/board")
            if code == 200:
                for p in (payload.get("board") or {}).get("projects") or ():
                    for a in p.get("all_agents") or ():
                        if a.get("name") == "orc-x9":
                            agent_row = a
                            break
            if agent_row is not None:
                break
            time.sleep(0.2)
        self.assertIsNotNone(agent_row, "看板快照未采集到 hc 工人 orc-x9")
        self.assertEqual(agent_row["pane"], "t7")

        peek_code, peek_payload = board.get("/api/peek?pane=t7")
        self.assertEqual(peek_code, 200, peek_payload)
        self.assertIn("hc idle prompt", peek_payload.get("text", ""))
        self.assertTrue(
            any("请检查 hc 看板" in (msg.get("text") or "") for msg in peek_payload.get("chat") or ()),
            peek_payload,
        )

        import resources

        with mock.patch.dict(os.environ, run.fake_env()):
            res = resources.Resources(
                audit=Path(fake_herdr.__file__),
                audit_cwd=proj,
                keep_path=self.tmp / "keep.json",
                seen_path=self.tmp / "seen.json",
                clean_log_path=self.tmp / "clean.jsonl",
            )
            ok, msg = res._close_terminal("t7")
        self.assertTrue(ok, msg)
        self.assertEqual([r["address"] for r in fake_hc.killed(hc_state)], ["t7"])
        self.assertEqual([r["address"] for r in fake_hc.removed(hc_state)], ["t7"])

    def test_lead_wake_single_backend_integration(self):
        """单后端 LeadWakeRunner 经假 hc / 假 gh / outbox.send_now 唤醒领队，并检查 /api/health 与看门状态。"""
        import act.lead_wake as lead_wake_act
        from act import outbox, sendlog
        import readonly
        import store.db as store_db
        import store.state
        import subprocess
        import web.app

        proj = self.tmp / "proj-lw"
        proj.mkdir()
        clean_git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "-C", str(proj), "init", "-q"], check=True, env=clean_git_env)
        subprocess.run(
            ["git", "-C", str(proj), "remote", "add", "origin", "https://github.com/example-org/proj-lw.git"],
            check=True,
            env=clean_git_env,
        )
        (proj / ".scratch" / "coord").mkdir(parents=True)
        (proj / ".scratch" / "coord" / "lead.md").write_text("Worker prefix: demo\n", encoding="utf-8")
        (proj / ".scratch" / "coord" / "lead-wake.json").write_text('{"enabled": true}\n', encoding="utf-8")
        resolved_proj = str(proj.resolve())

        herdr_state = fake_herdr.new_world(self.tmp / "herdr-lw")
        fake_herdr.install_fake_herdr(herdr_state)
        hc_state = self.tmp / "hc-lw" / "state.json"
        fake_hc.init_state(hc_state)
        fake_hc.install_fake_hc(hc_state)
        gh_state = self.tmp / "gh-lw" / "state.json"
        fake_github.new_world(gh_state, repo="example-org/proj-lw")
        fake_github.add_issue(gh_state, 10, title="Existing open issue", state="OPEN")
        fake_github.install_fake_gh(gh_state)

        fake_hc.add_terminal(
            hc_state,
            resolved_proj,
            tid="t1",
            name="lead-demo",
            template="claude",
            status="idle",
            fg_name="claude",
            fg_argv=["claude"],
            fg_pid=4194601,
            pid=4194600,
            argv=["zsh"],
            screen="lead idle\n",
        )
        fake_hc.add_terminal(
            hc_state,
            resolved_proj,
            tid="t2",
            name="demo-x10",
            template="claude",
            status="working",
            fg_name="claude",
            fg_argv=["claude"],
            fg_pid=4194603,
            pid=4194602,
            argv=["zsh"],
            screen="worker working\n",
        )

        old_state_path = store.state.STATE_PATH
        old_send_log = sendlog.SEND_LOG
        old_readonly = readonly.ENABLED
        old_recovered = outbox._recovered_generation
        try:
            store_db.close_db()
            state_dir = self.tmp / "lw-state"
            state_dir.mkdir(parents=True, exist_ok=True)
            store.state.STATE_PATH = state_dir / "state.json"
            sendlog.SEND_LOG = state_dir / "sends.jsonl"
            readonly.ENABLED = False
            outbox._recovered_generation = None
            store_db.open_db()

            env = {
                **run.fake_env(),
                "HOME": str(self.home),
                "CLAUDE_CONFIG_DIR": str(self.config_dir),
                "ORCBOARD_LEAD_WAKE": "1",
            }
            with mock.patch.dict(os.environ, env):
                runner = lead_wake_act.LeadWakeRunner(use_events=False)
                # Baseline round records open GitHub issue #10 without noisy wake
                runner.run_once(now=1000.0)
                self.assertEqual(fake_hc.received(hc_state, "t1"), [])

                # Simulate blocked worker t2 + new open GitHub issue #11 without projects_provider
                fake_hc.set_status(hc_state, "t2", "blocked")
                fake_github.add_issue(gh_state, 11, title="New integration ticket", state="OPEN", labels=["ready-for-agent"])
                runner.run_once(now=1010.0)
                received_msgs = fake_hc.received(hc_state, "t1")
                self.assertEqual(len(received_msgs), 2, received_msgs)
                self.assertTrue(all(m.startswith("【看板自动消息】") for m in received_msgs), received_msgs)
                combined_msgs = "\n".join(received_msgs)
                self.assertIn("卡在阻塞状态", combined_msgs)
                self.assertIn("#11", combined_msgs)
                self.assertTrue(sendlog.SEND_LOG.is_file())
        finally:
            store_db.close_db()
            readonly.ENABLED = old_readonly
            store.state.STATE_PATH = old_state_path
            sendlog.SEND_LOG = old_send_log
            outbox._recovered_generation = old_recovered

        # Verify /api/health reports lead-wake and /api/board sees running watchdog once Watch collects
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config_dir), "ORCBOARD_LEAD_WAKE": "1"}):
            board = start_board(self, tmp=self.tmp / "board-lw", watch=True)
        hcode, health = board.get("/api/health")
        self.assertEqual(hcode, 200, health)
        self.assertIn("lead-wake", health.get("threads") or {})

        deadline = time.monotonic() + 15
        lw_proj = None
        while time.monotonic() < deadline:
            bcode, bpayload = board.get("/api/board")
            if bcode == 200:
                for p in (bpayload.get("board") or {}).get("projects") or ():
                    lead = p.get("lead") or {}
                    agents = p.get("all_agents") or ()
                    if lead.get("name") == "lead-demo" or any(a.get("pane") == "t1" for a in agents):
                        lw_proj = p
                        break
            if lw_proj is not None and (lw_proj.get("watchdog") or {}).get("state") == "running":
                break
            time.sleep(1)
        self.assertIsNotNone(lw_proj, "看板未显示 proj-lw")
        self.assertEqual((lw_proj.get("watchdog") or {}).get("state"), "running")
        # Legacy watch.py & --wait-new stay preserved in #247 (deleted in #252)
        self.assertTrue((Path(web.app.__file__).resolve().parent.parent / "skills" / "lead" / "scripts" / "watch.py").is_file())


if __name__ == "__main__":
    unittest.main()
