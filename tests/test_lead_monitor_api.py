"""监控动作接口 `POST /api/lead-inspect`、`POST /api/lead-monitor` 的对外行为（#250）。

每条用例起一份看板（`tests/support/board.py`，子进程，带看守采集），只经 HTTP 和假程序的状态说话：假 herdr 摆一个
有领队的项目，假 `hc` 接巡检的一次性终端，假 gh 防看守碰到 `tools/fake-bin/gh`。

这份测试定下的接口（实现照这个来；`act/lead_monitor.py` 的名字见 `tests/test_lead_monitor_inspector.py`）：

- 两个接口和别的动作一样要同源（`Origin`），另外和发话接口一样拦跨站：`Sec-Fetch-Site` 不是 `same-origin`、
  `none` 时回 403；只读实例（`ORCBOARD_READONLY=1`）回 403。被拒的请求什么也不改。
- `POST /api/lead-inspect`，入参 `{"project": <看板项目 id>}`：回 200 和
  `{"started": bool, "inspect_status": str}`。巡检经假 `hc` 起一个和领队不同家族的模型（领队是 Codex，就起
  `claude`），不带 `--rm`；结论只存进监控目录（`ORCBOARD_LEAD_MONITOR_DIR`），检出和协调目录不多一个字节。
- `POST /api/lead-monitor`，入参 `{"project", "action", "pause_merge"?, "reason_key"?}`，`action` 是
  `pause`、`resume`、`ignore`、`handover` 之一：`pause`/`resume`/`ignore` 回 200 和 `{"ok": true, ...}`；
  `handover` 回 200 和交接服务（`act/handover.py` 的 `request_handover`）给的结果，里面有 `status`。
- 入参不对（缺字段、类型不对、动作不认得、`project` 是空串）回 400；`project` 不认得回 404。
- 看板（`tests/support/board_server.py` 起的这份不起巡检线程）每轮采集就在 `lead.health.monitor` 里给出 `level`、
  `reasons`、`dispatch_paused`、`merge_paused`、`inspect_status`、`checked_at`，忽略的原因不再列出；所以
  `LeadMonitor` 要建在 `web/app.py` 的 `Poller` 上（和 `handover` 一样），线程在 `main()` 里起。

今天每条都不通过：两个接口回 404，看板上没有 `monitor`。
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from common.dispatch_pause import read_dispatch_paused
from tests.support import clock, fake_github, run
from tests.support import fake_hc as fhc
from tests.support import fake_herdr
from tests.support.board import start_board

WS = "w1"
LEAD = "lead-demo"
LEAD_PANE = "w1:p1"
REPO_NAME = "harbor-ledger"
INSPECT = "/api/lead-inspect"
MONITOR = "/api/lead-monitor"

CONCLUSION = "巡检结论：近三张单都跳过了首轮评审，建议先停派单再拆小"
HANDOVER_STATUSES = {
    "triggered", "already_pending", "not_managed", "herdr_protected", "busy", "send_failed", "project_not_found",
}
WAIT_CEILING = 60 * clock.SCALE


def mentions(text, phrase):
    """text 里有没有 phrase：原样的，或者按 JSON 转义（\\uXXXX）写的。"""
    return phrase in text or json.dumps(phrase)[1:-1] in text


def files_under(root):
    """root 下所有文件（不含 .git）的 {相对路径: 内容}。"""
    out = {}
    root = Path(root)
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*")):
        if path.is_file() and ".git" not in path.relative_to(root).parts:
            out[str(path.relative_to(root))] = path.read_bytes()
    return out


def request_row(rid, title, issues, planned):
    return {
        "id": rid, "said": "tidy the meeting room ledger", "said_at": "2025-06-15T08:00:00+00:00",
        "state": "doing", "title": title, "now": "dispatching", "next": "review", "issues": issues,
        "planned_count": planned,
    }


class ApiCase(unittest.TestCase):
    """一个项目：工作区 w1，领队 lead-demo（Codex）在 w1:p1；协调目录里的 requests.json 有一条拆单超出计划一半以上。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-monitor-api-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "ws" / REPO_NAME
        self.coord = self.project / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        (self.project / "README.md").write_text("# 台账\n\n活动室的借还记录。\n", encoding="utf-8")
        doc = {
            "version": 1,
            "lead": {"name": LEAD, "pane": LEAD_PANE, "updated_at": "2025-06-15T10:00:00+00:00"},
            "updated_at": "2025-06-15T10:00:00+00:00",
            "requests": [request_row("R1", "活动室台账", [11, 12, 13, 14], 2),
                         request_row("R2", "借还登记", [21, 22], 3)],
        }
        (self.coord / "requests.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.monitor_dir = self.tmp / "monitor-state"

        self.herdr = fake_herdr.new_world(self.tmp / "herdr")
        fake_herdr.install_fake_herdr(self.herdr)
        fake_herdr.add_workspace(self.herdr, WS, label=REPO_NAME, cwd=self.project)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws=WS, label=LEAD)
        fake_herdr.add_pane(self.herdr, LEAD_PANE, tab="w1:t1", cwd=self.project)
        fake_herdr.add_agent(self.herdr, LEAD_PANE, name=LEAD, kind="codex", status="idle")

        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        gh_state = self.tmp / "gh" / "state.json"
        fake_github.new_world(gh_state, repo=f"example-org/{REPO_NAME}")
        fake_github.install_fake_gh(gh_state)

    # ------------------------------------------------------------------ 起看板、发请求

    def start(self, name="board", *, read_only=False):
        holder = []
        self.addCleanup(lambda: holder and self.assertTrue(holder[0].exited(), "用例结束后看板子进程还在"))
        env = {"HOME": str(self.home), "ORCBOARD_LEAD_MONITOR_DIR": str(self.monitor_dir)}
        if read_only:
            env["ORCBOARD_READONLY"] = "1"
        with mock.patch.dict(os.environ, env):
            board = start_board(self, tmp=self.tmp / name, watch=True)
        holder.append(board)
        return board

    def post(self, board, path, body, *, site=None, origin=None):
        """照页面的样子发 POST：JSON、同源的 Origin；site 给了就带上 Sec-Fetch-Site，origin 给了就换掉 Origin。"""
        headers = {"Content-Type": "application/json", "Origin": origin or board.url}
        if site is not None:
            headers["Sec-Fetch-Site"] = site
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", board.port, timeout=clock.COMMAND_TIMEOUT)
        try:
            connection.request("POST", path, body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read()
        finally:
            connection.close()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return response.status, payload

    def wait(self, what, probe):
        """反复调 probe 直到它回真值，上限 WAIT_CEILING；回那个值。"""
        deadline = time.monotonic() + WAIT_CEILING
        while True:
            value = probe()
            if value:
                return value
            if time.monotonic() > deadline:
                self.fail(f"{WAIT_CEILING} 秒内没等到：{what}")
            time.sleep(clock.POLL)

    def lead_project(self, board):
        code, payload = board.get("/api/board")
        self.assertEqual(code, 200, payload)
        for project in (payload.get("board") or {}).get("projects") or []:
            if (project.get("lead") or {}).get("name") == LEAD:
                return project
        return None

    def monitor(self, board):
        project = self.lead_project(board)
        health = ((project or {}).get("lead") or {}).get("health")
        return health.get("monitor") if isinstance(health, dict) else None

    def wait_lead(self, board):
        """等看板列出这个项目的领队和它的健康块。"""
        return self.wait("看板列出领队 lead-demo", lambda: (lambda p: p if p and isinstance(
            (p.get("lead") or {}).get("health"), dict) else None)(self.lead_project(board)))

    def wait_monitor(self, board, what, check):
        return self.wait(what, lambda: (lambda m: m if isinstance(m, dict) and check(m) else None)(self.monitor(board)))

    @staticmethod
    def keys(monitor):
        return [r.get("key") for r in monitor.get("reasons") or []]


class ActionTest(ApiCase):
    def test_pause_and_resume_change_the_brake_file_and_the_board(self):
        board = self.start()
        self.wait_lead(board)

        code, payload = self.post(board, MONITOR, {"project": WS, "action": "pause", "pause_merge": True})
        self.assertEqual(code, 200, payload)
        self.assertIs(payload.get("ok"), True, payload)
        brake = read_dispatch_paused(self.coord)
        self.assertEqual((brake["paused"], brake["pause_merge"], brake["error"]), (True, True, None), brake)
        self.wait_monitor(board, "monitor 显示派单和合入都停了",
                          lambda m: m.get("dispatch_paused") is True and m.get("merge_paused") is True)

        code, payload = self.post(board, MONITOR, {"project": WS, "action": "resume"})
        self.assertEqual(code, 200, payload)
        brake = read_dispatch_paused(self.coord)
        self.assertEqual((brake["paused"], brake["pause_merge"], brake["error"]), (False, False, None), brake)
        self.wait_monitor(board, "monitor 显示恢复派单",
                          lambda m: m.get("dispatch_paused") is False and m.get("merge_paused") is False)

    def test_ignore_takes_the_reason_off_the_board_and_writes_only_to_the_monitor_dir(self):
        board = self.start()
        self.wait_monitor(board, "monitor 报拆单超出计划",
                          lambda m: m.get("level") == "amber" and "issue_expansion" in self.keys(m))
        before = files_under(self.project)

        code, payload = self.post(board, MONITOR, {"project": WS, "action": "ignore", "reason_key": "issue_expansion"})
        self.assertEqual(code, 200, payload)
        self.wait_monitor(board, "忽略以后 monitor 回到正常",
                          lambda m: m.get("level") == "normal" and "issue_expansion" not in self.keys(m))
        self.assertEqual(files_under(self.project), before, "忽略往检出或协调目录里写了东西")
        self.assertTrue(files_under(self.monitor_dir), "忽略没记进监控目录")

    def test_handover_is_handed_to_the_handover_service(self):
        """领队是 Herdr 里的旧式窗格：交接服务不会给它发 /exit。接口回交接服务的结果，窗格什么也没收到。"""
        board = self.start()
        self.wait_lead(board)
        code, payload = self.post(board, MONITOR, {"project": WS, "action": "handover"})
        self.assertEqual(code, 200, payload)
        self.assertIn(payload.get("status"), HANDOVER_STATUSES, payload)
        self.assertEqual(fake_herdr.received(self.herdr, LEAD), [], "交接动作往旧式领队窗格里发了话")
        self.assertEqual(fake_herdr.keys(self.herdr, LEAD), [])


class InspectTest(ApiCase):
    def test_manual_inspect_runs_through_hc_and_keeps_results_out_of_the_checkout(self):
        fhc.add_reaction(self.hc, on="run", who=None,
                         then=[{"screen": f"{CONCLUSION}\n", "state": "finished", "exit_code": 0}])
        board = self.start()
        self.wait_monitor(board, "monitor 的巡检状态是 idle", lambda m: m.get("inspect_status") == "idle")
        before = files_under(self.project)

        code, payload = self.post(board, INSPECT, {"project": WS})
        self.assertEqual(code, 200, payload)
        self.assertIs(payload.get("started"), True, payload)
        self.assertIn(payload.get("inspect_status"), ("running", "done"), payload)
        self.wait_monitor(board, "巡检结束", lambda m: m.get("inspect_status") == "done")

        runs = fhc.launched(self.hc)
        self.assertEqual(len(runs), 1, runs)
        rec = runs[0]
        self.assertEqual(Path(rec["argv"][4]).name, "claude", f"领队是 Codex，巡检该换 Claude：{rec['argv']}")
        self.assertFalse(rec["rm"], "巡检终端带了有竞态的 --rm")
        self.assertTrue(rec["no_parent"], "巡检终端没加 --no-parent")
        self.assertEqual([r["tid"] for r in fhc.removed(self.hc)], [rec["tid"]], "巡检终端结束后没删掉")
        self.assertEqual(files_under(self.project), before, "巡检往检出或协调目录里写了东西")
        stored = [data.decode("utf-8", "replace") for data in files_under(self.monitor_dir).values()]
        self.assertTrue(any(mentions(text, CONCLUSION) for text in stored), "巡检结论没存进监控目录")


# #284：巡检程序按约定写出结构化结论（格式见 tests/test_lead_monitor_inspector.py 的 #284 一节）。
DRIFT_SUMMARY = "方向偏离：最近三张单都在改导出模板，需求里的借还登记两天没有推进"
DRIFT_FACTS = ["第 41、42、43 号单都只改了导出模板", "借还登记那条需求两天没有新单"]
DRIFT_NUDGE = "先停下导出相关的单，回到借还登记需求，拆成两张单再派"
DRIFT_OUTPUT = (f"定级：red\n结论：{DRIFT_SUMMARY}\n"
                + "".join(f"依据：{fact}\n" for fact in DRIFT_FACTS)
                + f"纠偏草稿：{DRIFT_NUDGE}\n")


def monitor_errors(monitor):
    """monitor 那一块对 board/lead.json 的约定（严格）报的错。"""
    from tools import contract_check

    schemas = Path(__file__).resolve().parents[1] / "docs" / "contract" / "schemas" / "board"
    validator = contract_check.Validator(
        {"$ref": "lead.json#/$defs/lead/properties/health/properties/monitor"}, base_dir=schemas, strict=True)
    return [p for p in validator.validate(monitor) if p[0] == "error"]


class InspectProjectionTest(ApiCase):
    """#284：立即巡检判出方向偏离以后，`/api/board` 的 `lead.health.monitor` 亮红灯（原因里有 direction_drift，
    一层的 issue_expansion 照旧在），带出 last_inspect_at、inspect_summary、inspect_reasons、draft_nudge，
    巡检前后都合 `board/lead.json` 的约定。"""

    def test_drift_verdict_reaches_the_board_with_the_locked_fields(self):
        fhc.add_reaction(self.hc, on="run", who=None,
                         then=[{"screen": DRIFT_OUTPUT, "state": "finished", "exit_code": 0}])
        board = self.start()
        before = self.wait_monitor(board, "monitor 的巡检状态是 idle", lambda m: m.get("inspect_status") == "idle")
        self.assertEqual(monitor_errors(before), [], f"巡检前的 monitor 不合约定：{before}")

        code, payload = self.post(board, INSPECT, {"project": WS})
        self.assertEqual(code, 200, payload)
        self.assertIs(payload.get("started"), True, payload)
        self.wait_monitor(board, "巡检结束", lambda m: m.get("inspect_status") == "done")
        after = self.wait_monitor(board, "巡检判出方向偏离以后 monitor 亮红灯",
                                  lambda m: m.get("level") == "red" and "direction_drift" in self.keys(m))

        self.assertIn("issue_expansion", self.keys(after), "一层的原因被巡检结论顶掉了")
        self.assertEqual(after.get("inspect_summary"), DRIFT_SUMMARY, after)
        self.assertEqual(after.get("inspect_reasons"), DRIFT_FACTS, after)
        self.assertEqual(after.get("draft_nudge"), DRIFT_NUDGE, after)
        self.assertIsInstance(after.get("last_inspect_at"), str, after)
        self.assertEqual(monitor_errors(after), [], f"巡检后的 monitor 不合约定：{after}")


class GuardTest(ApiCase):
    def assert_nothing_changed(self):
        self.assertFalse((self.coord / "dispatch-paused.json").exists(), "被拒的请求写了刹车文件")
        self.assertEqual(fhc.launched(self.hc), [], "被拒的请求开了巡检")
        self.assertEqual(fake_herdr.received(self.herdr, LEAD), [])

    def test_bad_bodies_get_400_and_unknown_projects_404(self):
        board = self.start()
        self.wait_lead(board)
        cases = (
            (INSPECT, {}, 400),
            (INSPECT, {"project": 5}, 400),
            (INSPECT, {"project": ""}, 400),
            (INSPECT, {"project": "w9"}, 404),
            (MONITOR, {"project": WS}, 400),
            (MONITOR, {"action": "pause"}, 400),
            (MONITOR, {"project": WS, "action": "explode"}, 400),
            (MONITOR, {"project": WS, "action": "pause", "pause_merge": "yes"}, 400),
            (MONITOR, {"project": WS, "action": "ignore", "reason_key": 5}, 400),
            (MONITOR, {"project": "w9", "action": "pause"}, 404),
        )
        for path, body, expected in cases:
            with self.subTest(path=path, body=body):
                code, payload = self.post(board, path, body)
                self.assertEqual(code, expected, payload)
        self.assert_nothing_changed()

    def test_cross_site_foreign_origin_and_read_only_requests_are_refused(self):
        board = self.start()
        self.wait_lead(board)
        bodies = ((INSPECT, {"project": WS}), (MONITOR, {"project": WS, "action": "pause", "pause_merge": True}))
        for path, body in bodies:
            for site in ("cross-site", "same-site"):
                with self.subTest(path=path, site=site):
                    code, payload = self.post(board, path, body, site=site)
                    self.assertEqual(code, 403, payload)
            with self.subTest(path=path, origin="foreign"):
                code, payload = self.post(board, path, body, origin="http://board.example.com")
                self.assertEqual(code, 403, payload)
        self.assert_nothing_changed()

        read_only = self.start("board-readonly", read_only=True)
        for path, body in bodies:
            with self.subTest(path=path, instance="read-only"):
                code, payload = self.post(read_only, path, body)
                self.assertEqual(code, 403, payload)
        self.assert_nothing_changed()


if __name__ == "__main__":
    unittest.main()
