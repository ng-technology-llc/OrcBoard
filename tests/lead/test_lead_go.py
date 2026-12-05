"""`go.py start` 对低、普通风险的单不需要 `--no-tests-first`（#46）。

被测的是 `go.py start` 这条命令，经 `tests/support/run.py` 起。`go.py` 按「自己旁边的文件」找 `roles.py` 和过闸
脚本，所以每条用例把检出里的领队脚本、角色表和任务书拷进临时目录再跑那份拷贝：过闸脚本一律换成放行的桩（过闸
不是这张单的事）；`roles.py` 在第一条用例里换成只记参数的桩，在第二条里留着真的那份，一路跑到假 `herdr`。
假 `herdr`、假 `gh`、假账号池和临时仓库的搭法在 `tests/lead/test_lead_roles.py` 的 `DispatchWorld` 里，这里只
补 `go.py` 多要的：带 `origin/dev` 的仓库、`dispatch.json`、工单正文。

标着「保持」的行今天就是通过的，是不许改坏的现有行为；其余的行今天不通过，等实现。
"""

import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.lead.test_lead_roles import (
    HIGH_RISK_LINE,
    NO_TESTS_REASON,
    ROOT,
    TESTS_FIRST_WORDS,
    DispatchWorld,
    WorldCase,
    lines_starting,
    option_values,
)
from tests.support import fake_hc
from tests.support.run import run

LEAD = ROOT / "skills" / "lead"
if str(LEAD / "scripts") not in sys.path:
    sys.path.insert(0, str(LEAD / "scripts"))
import go  # noqa: E402

# 三张单各占一档风险；正文照工单的写法，开头几行是来源、风险、目标分支。
NORMAL_ISSUE = 46
HIGH_ISSUE = 47
LOW_ISSUE = 48
ISSUE_BODIES = {
    str(NORMAL_ISSUE): "来源：R180\n风险：普通\n动已有能力：是\n目标分支：dev\n\n"
                       "## 要解决的问题\n\n购物车为空时，结账页的运费显示成负数。\n",
    str(HIGH_ISSUE): "来源：R181\n风险：高\n动已有能力：是\n目标分支：dev\n\n"
                     "## 要解决的问题\n\n导出订单时把收货电话写进了公开的下载链接。\n",
    str(LOW_ISSUE): "来源：R182\n风险：低\n动已有能力：否\n目标分支：dev\n\n"
                    "## 要解决的问题\n\n订单列表的空状态少一句说明。\n",
}
# 三张单都已经挂在交办事项上。
REQUESTS = {
    "requests": [
        {"id": "R180", "title": "运费显示成负数", "state": "doing", "issues": [NORMAL_ISSUE]},
        {"id": "R181", "title": "下载链接带出收货电话", "state": "doing", "issues": [HIGH_ISSUE]},
        {"id": "R182", "title": "订单列表空状态的说明", "state": "doing", "issues": [LOW_ISSUE]},
    ]
}

# 过闸脚本的桩：放行。
STUB_GATE = r"""
import sys

print("startable: #" + sys.argv[sys.argv.index("--check") + 1])
"""

# roles.py 的桩：记下收到的参数，照真的样子打两行，退出 0。
STUB_ROLES = r"""
import json
import os
import sys

with open(os.environ["STUB_ROLES_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
print("started: name=orc-x46 agent=claude account=2 model=claude-haiku-5-5")
print("relay: w1:p10")
"""


class GoWorld(DispatchWorld):
    """`DispatchWorld` 加上 `go.py start` 要的：仓库有 `origin/dev`，协作目录在仓库里、有 `dispatch.json`，
    假 gh 认得三张单，领队脚本是一份拷贝。"""

    def __init__(self, case, *, real_roles):
        super().__init__(case)
        origin = self.tmp / "origin.git"
        self.git("init", "-q", "--bare", "-b", "main", str(origin), cwd=self.tmp)
        self.write(self.repo / "README.md", "# storefront\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "first commit")
        self.git("remote", "add", "origin", str(origin))
        self.git("push", "-q", "origin", "main:dev")

        self.write(self.world / "issues.json", json.dumps(ISSUE_BODIES, ensure_ascii=False))
        self.write(self.coord / "dispatch.json", json.dumps({
            "repo": "example-org/storefront",
            "target": "dev",
            "worktree_root": str(self.worktrees),
            "fast_check_cmd": None,
            "required_checks": ["test", "drive"],
        }, ensure_ascii=False, indent=2))
        self.write(self.coord / "requests.json", json.dumps(REQUESTS, ensure_ascii=False, indent=2))

        self.skill = self.tmp / "skill"
        shutil.copytree(LEAD / "scripts", self.skill / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(LEAD / "briefs", self.skill / "briefs")
        shutil.copy2(LEAD / "roles.json", self.skill / "roles.json")
        self.write(self.skill / "scripts" / "ticket-gate.py", STUB_GATE)
        if not real_roles:
            self.write(self.skill / "scripts" / "roles.py", STUB_ROLES)
        self.roles_log = self.tmp / "roles-calls.jsonl"

    def make_coord(self):
        directory = self.repo / ".scratch" / "coord"
        directory.mkdir(parents=True)
        return directory

    def start(self, issue, *extra, coord_dir=None):
        """跑一次 `go.py start --prefix orc --issue <N>`，返回（退出码, 两路输出合在一起）。"""
        target_coord = self.coord if coord_dir is None else coord_dir
        done = run(
            [sys.executable, self.skill / "scripts" / "go.py", "start", "--prefix", "orc", "--issue", str(issue),
             "--coord-dir", target_coord, *extra],
            cwd=self.repo, env={**self.env, "STUB_ROLES_LOG": str(self.roles_log)},
        )
        return done.code, done.out + done.err

    def roles_calls(self):
        """桩 roles.py 每次被调收到的参数。"""
        if not self.roles_log.is_file():
            return []
        return [json.loads(line) for line in self.roles_log.read_text(encoding="utf-8").splitlines() if line.strip()]


class GoStartTest(WorldCase):
    def test_start_passes_no_tests_first_on_only_when_the_lead_gives_it(self):
        """验收 5：`go.py start` 对普通风险单不需要 `--no-tests-first`，桩 `roles.py` 收到的参数里没有它。
        两行都是「保持」：`go.py` 今天就只是原样转这个开关。它们拦的是把这件事做在 `go.py` 里的改法
        （替领队补上这个开关），和把开关从 `go.py` 删掉的改法（`roles.py` 的参数这张单不删不改名）。"""
        rows = (
            ("领队没给（保持）", (), []),
            ("领队给了（保持）", ("--no-tests-first", NO_TESTS_REASON), [NO_TESTS_REASON]),
        )
        for label, extra, forwarded in rows:
            with self.subTest(开关=label):
                world = GoWorld(self, real_roles=False)
                code, text = world.start(NORMAL_ISSUE, *extra)
                self.assertEqual(code, 0, text)
                calls = world.roles_calls()
                self.assertEqual(len(calls), 1, f"要正好调一次 roles.py；输出：{text!r}")
                self.assertEqual(calls[0][:2], ["dispatch", "implement"])
                self.assertEqual(option_values(calls[0], "--issue"), [str(NORMAL_ISSUE)])
                self.assertEqual(option_values(calls[0], "--risk"), ["normal"])
                self.assertEqual(calls[0].count("--no-tests-first"), len(forwarded))
                self.assertEqual(option_values(calls[0], "--no-tests-first"), forwarded)

    def test_start_sends_a_ticket_below_high_risk_straight_to_the_implementer(self):
        """验收 5 说的「不需要」落到实处：`go.py start` 不带 `--no-tests-first`，经真的 `roles.py` 一路跑下去，
        低、普通风险的单当场起写代码的人，接力不从测试写手起、不打印「先写测试」；高风险单照旧先派测试写手。"""
        for issue, risk in ((LOW_ISSUE, "low"), (NORMAL_ISSUE, "normal")):
            worker = f"orc-x{issue}"
            world = GoWorld(self, real_roles=True)
            code, text = world.start(issue)
            with self.subTest(风险=risk, 看="接力从哪一步起"):
                self.assertEqual(code, 0, text)
                self.assertTrue((world.worktrees / worker).is_dir(), f"go.py 要先建好工作树；输出：{text!r}")
                relay = self.the_relay(world, text, issue)
                self.assertEqual(option_values(relay, "--risk"), [risk])
                starts = option_values(relay, "--start")
                self.assertNotIn("test-writer", starts, f"{risk} 风险不先派测试写手；输出：{text!r}")
                self.assertNotIn("queued-implement", starts, "有空位，不该排队")
            with self.subTest(风险=risk, 看="不打印「先写测试」"):
                self.assertEqual(lines_starting(text, TESTS_FIRST_WORDS), [])
                self.assertNotIn(HIGH_RISK_LINE, text)
            with self.subTest(风险=risk, 看="写代码的人当场起"):
                self.assertEqual(sorted(world.opened_tabs()), sorted([worker, f"orc-q{issue}"]), f"输出：{text!r}")
                self.assertEqual(world.started(), [(worker, world.pane_of(worker))], "要起在它自己的新窗口里")
                self.assertEqual([name for name, _ in world.prompted()], [worker])

        # 保持（不变式）：高风险单先派测试写手。
        with self.subTest(风险="high（保持）"):
            world = GoWorld(self, real_roles=True)
            code, text = world.start(HIGH_ISSUE)
            self.assertEqual(code, 0, text)
            relay = self.the_relay(world, text, HIGH_ISSUE)
            self.assertEqual(option_values(relay, "--risk"), ["high"])
            self.assertEqual(option_values(relay, "--start"), ["test-writer"])
            self.assertIn(HIGH_RISK_LINE, text)
            self.assertEqual(world.started(), [], "高风险单写代码的人由接力在测试就位后派，不在这里起")
            self.assertEqual(world.opened_tabs(), [f"orc-q{HIGH_ISSUE}"])

    def test_start_below_high_risk_works_under_hc_backend(self):
        world = GoWorld(self, real_roles=True)
        hc_state = world.tmp / "hc" / "state.json"
        fake_hc.init_state(hc_state)
        fake_hc.add_terminal(
            hc_state,
            str(world.repo),
            tid="t1",
            name="lead-orc",
            template="claude",
            status="idle",
            labels={"orc.project": "orc", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "lead"},
        )
        fake_hc.add_reaction(hc_state, on="send", who=f"orc-x{NORMAL_ISSUE}", then=[{"status": "working"}])
        fake_hc.install_fake_hc(hc_state)
        world.env = {k: v for k, v in world.env.items() if k != "HERDR_WORKSPACE_ID"}
        world.env["HC_TERMINAL_ID"] = "t1"

        code, text = world.start(NORMAL_ISSUE)

        self.assertEqual(code, 0, text)
        launched_names = [rec.get("name") for rec in fake_hc.launched(hc_state)]
        self.assertEqual(launched_names, [f"orc-x{NORMAL_ISSUE}", f"orc-q{NORMAL_ISSUE}"], text)
        for rec in fake_hc.launched(hc_state):
            self.assertEqual(rec["labels"].get("orc.managed"), "1")
            self.assertTrue(rec["no_parent"])


class GoDispatchPausedBrakeTest(WorldCase):
    """dispatch-paused.json 物理刹车：paused=true 时 go.py start 在建 worktree 前即拒绝（#249）。"""

    def test_start_refused_before_worktree_when_paused(self):
        for real_roles in (False, True):
            with self.subTest(real_roles=real_roles):
                world = GoWorld(self, real_roles=real_roles)
                world.write(
                    world.coord / "dispatch-paused.json",
                    json.dumps(
                        {
                            "paused": True,
                            "pause_merge": False,
                            "reason": "monitor red brake",
                            "paused_at": "2026-12-01T10:00:00Z",
                            "by": "owner",
                        }
                    ),
                )

                code, text = world.start(NORMAL_ISSUE)

                self.assertEqual(code, 4, text)
                self.assertIn("dispatch_paused", text)
                self.assertIn("monitor red brake", text)
                self.assertFalse(
                    (world.worktrees / f"orc-x{NORMAL_ISSUE}").exists(),
                    f"paused 时不应创建 worktree；输出：{text!r}",
                )
                self.assert_nothing_started(world, text)
                if not real_roles:
                    self.assertEqual(world.roles_calls(), [])

    def test_start_refused_on_corrupt_dispatch_paused_file(self):
        world = GoWorld(self, real_roles=False)
        world.write(world.coord / "dispatch-paused.json", "{not-json")

        code, text = world.start(NORMAL_ISSUE)

        self.assertEqual(code, 4, text)
        self.assertIn("dispatch_paused", text)
        self.assertFalse((world.worktrees / f"orc-x{NORMAL_ISSUE}").exists())
        self.assert_nothing_started(world, text)
        self.assertEqual(world.roles_calls(), [])

    def test_start_proceeds_when_only_pause_merge_is_true(self):
        world = GoWorld(self, real_roles=True)
        world.write(
            world.coord / "dispatch-paused.json",
            json.dumps({"paused": False, "pause_merge": True, "reason": "merge hold only"}),
        )

        code, text = world.start(NORMAL_ISSUE)

        self.assertEqual(code, 0, text)
        self.assertTrue((world.worktrees / f"orc-x{NORMAL_ISSUE}").is_dir())
        self.assertTrue(world.started())

    def test_read_dispatch_paused_unreadable_redacts_coord_dir(self):
        world = GoWorld(self, real_roles=False)
        pause_file = world.coord / "dispatch-paused.json"
        world.write(pause_file, json.dumps({"paused": False}))
        if os.geteuid() != 0:
            pause_file.chmod(0o000)
            self.addCleanup(lambda: pause_file.exists() and pause_file.chmod(0o644))
            state = go.read_dispatch_paused(world.coord)
        else:
            with mock.patch.object(
                Path,
                "read_text",
                side_effect=PermissionError(13, "Permission denied", str(pause_file)),
            ):
                state = go.read_dispatch_paused(world.coord)
        self.assertTrue(state["paused"])
        self.assertTrue(state["pause_merge"])
        self.assertEqual(state["error"], "PermissionError")
        self.assertIn("PermissionError", state["reason"])
        self.assertIn("dispatch-paused.json", state["reason"])
        self.assertNotIn(str(world.coord), state["reason"])
        self.assertNotIn(str(world.coord), state["error"])
        self.assertNotIn(str(world.tmp), state["reason"])
        self.assertNotIn(str(world.tmp), state["error"])

        if os.geteuid() != 0:
            code, text = world.start(NORMAL_ISSUE)
            self.assertEqual(code, 4, text)
            self.assertIn("dispatch_paused", text)
            self.assertIn("PermissionError", text)
            self.assertNotIn(str(world.coord), text)

    def test_start_forwards_coord_dir_to_roles_and_ignores_paused_main_coord(self):
        with self.subTest(mode="stub-roles"):
            world = GoWorld(self, real_roles=False)
            custom_coord = world.tmp / "custom-coord-stub"
            custom_coord.mkdir(parents=True)
            shutil.copy2(world.coord / "dispatch.json", custom_coord / "dispatch.json")
            shutil.copy2(world.coord / "requests.json", custom_coord / "requests.json")
            world.write(
                world.coord / "dispatch-paused.json",
                json.dumps({"paused": True, "pause_merge": False, "reason": "main coord paused"}),
            )

            code, text = world.start(NORMAL_ISSUE, coord_dir=custom_coord)

            self.assertEqual(code, 0, text)
            calls = world.roles_calls()
            self.assertEqual(len(calls), 1, text)
            self.assertEqual(option_values(calls[0], "--coord-dir"), [str(custom_coord)])

        with self.subTest(mode="real-roles"):
            world = GoWorld(self, real_roles=True)
            custom_coord = world.tmp / "custom-coord-real"
            custom_coord.mkdir(parents=True)
            shutil.copy2(world.coord / "dispatch.json", custom_coord / "dispatch.json")
            shutil.copy2(world.coord / "requests.json", custom_coord / "requests.json")
            world.write(
                world.coord / "dispatch-paused.json",
                json.dumps({"paused": True, "pause_merge": False, "reason": "main coord paused"}),
            )

            code, text = world.start(NORMAL_ISSUE, coord_dir=custom_coord)

            self.assertEqual(code, 0, text)
            self.assertNotIn("dispatch_paused", text)
            self.assertNotIn("kept worktree:", text)
            self.assertTrue((world.worktrees / f"orc-x{NORMAL_ISSUE}").is_dir())
            self.assertTrue(world.started())


if __name__ == "__main__":
    unittest.main()
