"""领队接班 `seat.py successor`：新窗口带的拦截环境（#3）、改调底座的终端口子以后的行为（#145）；座位检查顺带报欠账（#42）。

接班两组都从命令行跑真的 `seat.py`（经 `tests.support.run`：子进程的环境从零拼，调用者有没有 `HERDR_*` 变量都一样），
`herdr` 是 `tests/support/fake_herdr.py` 的假 herdr。断言只看退出码、输出的整行和假 herdr 的问行为函数
（`env_of`、`tabs`、`closed`、`received`）与状态。

- `SuccessorTabTest`（#3）：拦截目录缺文件时，接班领队的窗口不开，交回的原因里有缺的文件名；要拦截时，新窗口恰好带上
  `LEAD_PRIVACY` 和以外壳目录开头的 `PATH`，不拦截时什么都不带。缺文件的几行跑 `scripts` 的一份拷贝（删掉一个外壳文件），
  完整的那一行跑检出里那份，外壳目录经 `path_first` 事先已在 `PATH` 上。
- `SuccessorViaBaseTest`（#145）：名字被占（真 herdr 报 `agent_name_taken`）时，在同一个窗格里换下一个候选名重起；
  一个没有 AI、名字是第一个候选名的旧标签页不挡接班；只读实例下开不了窗口。

夹具：一个临时 git 仓库当项目（没有远程），一律以它为当前目录跑，协作目录是 `<项目>/.scratch/coord/`。假 herdr 里
工作区 `w1`（标签和项目同名）上是调用者窗格 `w1:p1`，接班确认要读的那一行一开始就在它的屏幕上；工作区 `w2` 是另一个
项目的领队。接班的等待经环境压小，值从 `clock.POLL` 推。
标着「保持」的今天就是通过的；其余的今天不通过，等实现。

座位检查顺带报冷读过还没发的答复（#42）：`seat.py mine` 在 `mine` 或 `lost:` 那一行之后打 `owed:` 行，
第一行和退出码都不变。这一组的夹具和注入方式见 `tests/lead/test_lead_owed.py` 的文件头。

收旧领队窗格（#147）：`RetireViaBaseTest` 验证 `seat.py retire` 拒绝传入 AI 名字、识别全路径前台进程以及忽略输入框灰色建议字。
"""

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"
SHIM = str(SCRIPTS / "shim")

sys.path.insert(0, str(SCRIPTS))
import seat  # noqa: E402

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests.lead import test_lead_owed as kit  # noqa: E402
from tests.support import clock  # noqa: E402
from tests.support import fake_herdr as fh  # noqa: E402
from tests.support.run import clear_fakes, fake_env, lead, run  # noqa: E402

# 调用者（要找接班人的领队）的窗格。
CALLER = "w1:p1"
# 项目的 dispatch.json 里除了 privacy 还有别的设置，照真的样子写两项。
DISPATCH_SETTINGS = {"privacy": "required", "required_checks": ["test", "drive"], "skippable_checks": ["lead-slow"]}
# 接班确认读的那一行（编的话）。一开始就在调用者的屏幕上：新领队一起来，第一次看就算接上了。
TAKEOVER_SCREEN = "编的上一段输出\nTAKEOVER 新领队接上了，编号 编的-31\n"
# 假世界里没有叫 `lead-next…` 的 AI，也没有这样名字的标签页：第一个候选名是序号 0 的那个。
FIRST_CANDIDATE = 0


def names_file(name):
    """报错里出现了这个文件名（整词：前后不是字母、数字、下划线）。"""
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")


def shown(done):
    return f"\n退出码 {done.code}\n标准输出：\n{done.out}\n标准错误：\n{done.err}"


class SuccessorWorld(unittest.TestCase):
    """接班几组共用的假世界和问法；自己不带用例。"""

    maxDiff = None

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-seat-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "storefront"
        self.project.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        done = run(["git", "init", "-q", str(self.project)], cwd=self.tmp)
        self.assertEqual(done.code, 0, f"测试自己的 git init 失败：{done.err}")
        self.coord = self.project / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        other = self.tmp / "billing"
        self.state = fh.new_world(self.tmp / "world")
        fh.add_workspace(self.state, "w1", label="storefront", cwd=self.project)
        fh.add_workspace(self.state, "w2", label="billing", cwd=other)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="storefront")
        fh.add_pane(self.state, CALLER, tab="w1:t1", cwd=self.project, screens={"recent-unwrapped": TAKEOVER_SCREEN})
        fh.add_agent(self.state, CALLER, name="lead-storefront", status="idle")
        fh.add_tab(self.state, "w2:t1", ws="w2", label="billing")
        fh.add_pane(self.state, "w2:p1", tab="w2:t1", cwd=other, screen="编的另一个项目的输出\n")
        fh.add_agent(self.state, "w2:p1", name="lead-billing", status="working")
        fh.install_fake_herdr(self.state)

    # ------------------------------------------------------------------ 夹具

    def env(self, **extra):
        env = {
            "HOME": str(self.home),
            "HERDR_PANE_ID": CALLER,
            "HERDR_WORKSPACE_ID": "w1",
            "LEAD_SUCCESSOR_POLL_SECONDS": str(clock.POLL),
            "LEAD_SUCCESSOR_TIMEOUT_SECONDS": str(clock.POLL * 20),
        }
        env.update(extra)
        return env

    def seat(self, *args, path_first=(), **extra):
        """跑检出里的 `seat.py`。"""
        return lead("seat.py", *args, cwd=self.project, env=self.env(**extra), path_first=path_first)

    def write_dispatch(self, privacy):
        (self.coord / "dispatch.json").write_text(
            json.dumps({**DISPATCH_SETTINGS, "privacy": privacy}, indent=2) + "\n", encoding="utf-8")

    # ------------------------------------------------------------------ 问假 herdr

    def panes(self):
        return set(fh.load(self.state)["machines"][""]["panes"])

    def only_new_pane(self, before, done):
        new = sorted(self.panes() - before)
        self.assertEqual(len(new), 1, f"跑完以后新窗格要正好一个：{new}{shown(done)}")
        return new[0]

    def agent_name_on(self, pane):
        agent = fh.load(self.state)["machines"][""]["agents"].get(pane)
        self.assertIsNotNone(agent, f"新窗格 {pane} 上没有起 AI")
        return agent.get("name")

    def prompted_panes(self):
        return [r["pane"] for r in fh.load(self.state)["records"] if r["action"] == "prompt"]

    def assert_one_tab_added(self, before, done):
        after = fh.tabs(self.state, ws="w1")
        added = [tab for tab in after if tab not in before]
        self.assertEqual(len(added), 1, f"新开的标签页要正好一个：{added}{shown(done)}")
        self.assertEqual(len(after), len(before) + 1, f"原来的标签页一个都不能少：{after}{shown(done)}")
        self.assertEqual(added[0]["cwd"], str(self.project))


class SuccessorTabTest(SuccessorWorld):
    """接班领队的新窗口带不带拦截、带的是不是恰好那两个变量（#3）。

    改调底座（#145）以后桩答不上 `api snapshot`，所以跑真的 `seat.py`，看假 herdr 里新窗格实际的环境。
    """

    def scripts_without(self, name):
        """`scripts` 的一份拷贝，删掉外壳文件 `name`。跑它时拦截目录就是这份拷贝里的 `shim`。"""
        copy = self.tmp / f"copy-without-{name}" / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        (copy / "shim" / name).unlink()
        return copy

    def test_successor_tab_is_not_opened_when_a_shim_file_is_missing(self):
        """验收：拦截目录缺文件时，接班领队开窗口这一处也被拒。不开窗口，交回的原因里有缺的文件名。"""
        self.write_dispatch("required")
        for name in ("gh", "git"):
            with self.subTest(拦截目录=f"缺 {name}"):
                copy = self.scripts_without(name)
                before = fh.tabs(self.state)
                done = run([sys.executable, copy / "seat.py", "successor"], cwd=self.project, env=self.env())
                self.assertEqual(done.code, 1, shown(done))
                lines = done.out.splitlines()
                self.assertEqual(len(lines), 1, f"只打一行失败{shown(done)}")
                self.assertTrue(lines[0].startswith("failed: successor "), shown(done))
                self.assertRegex(lines[0].replace(str(copy), "<脚本拷贝>"), names_file(name),
                                 f"交回的原因里要有文件名 {name}")
                self.assertEqual(fh.tabs(self.state), before, f"缺 {name}：拦截目录不起作用，接班领队的窗口不许开")
                self.assertEqual(self.prompted_panes(), [])

        # 保持：拦截目录完整时窗口照开，恰好带上 LEAD_PRIVACY 和 PATH；PATH 以拦截目录开头且只出现一次。
        with self.subTest(拦截目录="完整（保持）"):
            before_tabs = fh.tabs(self.state, ws="w1")
            before = self.panes()
            done = self.seat("successor", path_first=[SHIM])
            self.assertEqual(done.code, 0, shown(done))
            pane = self.only_new_pane(before, done)
            self.assertEqual(done.out.splitlines(), [f"ok: successor {pane}"])
            self.assert_one_tab_added(before_tabs, done)
            self.assertEqual(fh.env_of(self.state, pane), {
                "LEAD_PRIVACY": "required",
                "PATH": SHIM + os.pathsep + fake_env()["PATH"],
            })

    def test_successor_tab_carries_nothing_when_privacy_is_not_required(self):
        """保持：项目没要拦截时，新窗口不带任何变量（多带一个键就红）。"""
        cases = (
            ("privacy=off（保持）", lambda: self.write_dispatch("off")),
            ("没有 dispatch.json（保持）", lambda: (self.coord / "dispatch.json").unlink(missing_ok=True)),
        )
        for label, arrange in cases:
            with self.subTest(拦截设置=label):
                arrange()
                before_tabs = fh.tabs(self.state, ws="w1")
                before = self.panes()
                done = self.seat("successor")
                self.assertEqual(done.code, 0, shown(done))
                pane = self.only_new_pane(before, done)
                self.assertEqual(done.out.splitlines(), [f"ok: successor {pane}"])
                self.assert_one_tab_added(before_tabs, done)
                self.assertEqual(fh.env_of(self.state, pane), {})


class SuccessorViaBaseTest(SuccessorWorld):
    """接班开窗口、起领队、发 `/lead succeed` 改调底座的终端口子以后的行为（#145）。"""

    def test_name_taken_retries_in_the_same_pane(self):
        """名字被占（`agent_name_taken`）：在同一个窗格里换下一个候选名重起，不关窗口、不另开标签页。"""
        fh.add_failure(self.state, command="agent start", code="agent_name_taken", times=1)
        before_tabs = fh.tabs(self.state, ws="w1")
        before = self.panes()
        done = self.seat("successor")
        self.assertEqual(done.code, 0, shown(done))
        pane = self.only_new_pane(before, done)
        self.assertEqual(done.out.splitlines(), [f"ok: successor {pane}"])
        self.assert_one_tab_added(before_tabs, done)
        self.assertEqual(fh.closed(self.state), [],
                         f"名字被占时要在同一个窗格里换名字，不关窗口重开{shown(done)}")
        self.assertEqual(self.agent_name_on(pane), seat.successor_name(FIRST_CANDIDATE + 1),
                         "新窗格上的 AI 要叫第二个候选名")
        self.assertEqual(fh.received(self.state, pane), [f"/lead succeed {CALLER}"])

    def test_empty_tab_with_the_candidate_name_does_not_block(self):
        """保持：一个 AI 已退出、标签页还叫第一个候选名的旧窗口，不挡接班。不断言新标签页和新 AI 的名字。"""
        leftover = seat.successor_name(FIRST_CANDIDATE)
        fh.add_tab(self.state, "w1:t2", ws="w1", label=leftover)
        fh.add_pane(self.state, "w1:p2", tab="w1:t2", cwd=self.project, screen="编的旧领队退出后的提示符\n$ \n")
        before_tabs = fh.tabs(self.state, ws="w1")
        before = self.panes()
        done = self.seat("successor")
        self.assertEqual(done.code, 0, shown(done))
        pane = self.only_new_pane(before, done)
        self.assertEqual(done.out.splitlines(), [f"ok: successor {pane}"])
        self.assert_one_tab_added(before_tabs, done)
        self.assertIn({"tab_id": "w1:t2", "label": leftover, "cwd": str(self.project)}, fh.tabs(self.state, ws="w1"),
                      "原来那个标签页要还在")
        self.assertEqual(fh.closed(self.state), [], shown(done))

    def test_empty_tab_in_a_same_named_workspace_does_not_block(self):
        """保持：另一个和这里同名的工作区里，有一个没有 AI、标签页叫第一个候选名的旧窗口，也不挡接班。

        开窗口前按工作区的名字查同名终端，所以选候选名要看所有终端的名字，不只看当前这一处。"""
        leftover = seat.successor_name(FIRST_CANDIDATE)
        fh.add_workspace(self.state, "w3", label="storefront", cwd=self.project)
        fh.add_tab(self.state, "w3:t1", ws="w3", label=leftover)
        fh.add_pane(self.state, "w3:p1", tab="w3:t1", cwd=self.project, screen="编的旧领队退出后的提示符\n$ \n")
        before_other = fh.tabs(self.state, ws="w3")
        before_tabs = fh.tabs(self.state, ws="w1")
        before = self.panes()
        done = self.seat("successor")
        self.assertEqual(done.code, 0, shown(done))
        pane = self.only_new_pane(before, done)
        self.assertEqual(done.out.splitlines(), [f"ok: successor {pane}"])
        self.assert_one_tab_added(before_tabs, done)
        self.assertEqual(fh.tabs(self.state, ws="w3"), before_other, "另一处的旧标签页要原样还在")
        self.assertEqual(fh.closed(self.state), [], shown(done))

    def test_readonly_opens_no_successor_tab(self):
        """只读实例（`ORCBOARD_READONLY=1`）下开不了接班窗口：退出 1，失败行和今天开窗口失败时一样。"""
        before = fh.tabs(self.state)
        done = self.seat("successor", ORCBOARD_READONLY="1")
        self.assertEqual(done.code, 1, shown(done))
        self.assertIn("failed: successor herdr tab create", done.out.splitlines(), shown(done))
        self.assertEqual(fh.tabs(self.state), before, f"只读实例下不许开标签页{shown(done)}")


class MineOwedTest(kit.OwedCase):
    """`seat.py mine` 顺带报欠着的答复（#42 验收第三条、第八条）。跑的是真的 `seat.py`，`herdr` 是假的。"""

    def test_mine_keeps_its_first_line_and_exit_code_and_adds_owed_lines(self):
        """验收：座位还是自己的。第一行仍是 `mine`、退出码仍是 0；超过 2 分钟没发的每份草稿，后面各跟一行 `owed:`。"""
        self.seat(kit.SESSION_A)
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        limit = self.draft(kit.LIMIT_NAME, kit.LIMIT_TEXT)
        self.cold_read(borrow, kit.T0)

        early = self.mine(kit.T0 + kit.minutes(1))
        with self.subTest("不到 2 分钟不报（保持）"):
            self.assertEqual((early.returncode, early.stdout), (0, "mine\n"), self.shown(early))

        one = self.mine(kit.T0 + kit.minutes(3))
        self.assertEqual((one.returncode, one.stdout.splitlines()), (0, ["mine", kit.owed_line(kit.BORROW_NAME, 3)]),
                         f"第一行仍是 mine，第二行是那份草稿的 owed 行，退出码不变{self.shown(one)}")

        self.cold_read(limit, kit.T0 + kit.minutes(7))
        both = self.mine(kit.T0 + kit.minutes(12))
        lines = both.stdout.splitlines()
        self.assertEqual((both.returncode, lines[:1]), (0, ["mine"]), self.shown(both))
        self.assertEqual(sorted(lines[1:]),
                         sorted([kit.owed_line(kit.BORROW_NAME, 12), kit.owed_line(kit.LIMIT_NAME, 5)]),
                         f"两份都超过 2 分钟：mine 之后各一行{self.shown(both)}")

    def test_lost_keeps_its_first_line_and_exit_code_and_adds_owed_lines(self):
        """验收：座位不是自己的。第一行仍是 `lost:`、退出码仍是 1（`SKILL.md` 靠它停手），第二行是 `owed:`。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, kit.T0)

        # 别的窗格接走了座位。
        self.seat(kit.SESSION_B, pane="w7:p3")
        early = self.mine(kit.T0 + kit.minutes(1))
        with self.subTest("不到 2 分钟不报（保持）"):
            self.assertEqual((early.returncode, early.stdout), (1, "lost: w7:p3\n"), self.shown(early))
        with self.subTest("别的窗格接走了座位"):
            taken = self.mine(kit.T0 + kit.minutes(3))
            self.assertEqual((taken.returncode, taken.stdout.splitlines()),
                             (1, ["lost: w7:p3", kit.owed_line(kit.BORROW_NAME, 3)]),
                             f"第一行仍是 lost: w7:p3，第二行是那份草稿的 owed 行，退出码不变{self.shown(taken)}")

        with self.subTest("没有 seat.json"):
            (self.coord / "seat.json").unlink()
            unclaimed = self.mine(kit.T0 + kit.minutes(4))
            self.assertEqual((unclaimed.returncode, unclaimed.stdout.splitlines()),
                             (1, ["lost: none", kit.owed_line(kit.BORROW_NAME, 4)]),
                             f"第一行仍是 lost: none，第二行是那份草稿的 owed 行，退出码不变{self.shown(unclaimed)}")

    def test_owed_line_still_follows_when_session_or_transcript_is_missing(self):
        """验收：会话号取不到、会话记录不存在时，`seat.py mine` 照常运行，欠账照报。"""
        self.seat(kit.SESSION_A)
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, kit.T0)
        self.assertFalse(self.config.exists(), "夹具：这时 Claude 配置目录还不存在")

        with self.subTest("会话号有、会话记录不存在"):
            known = self.mine(kit.T0 + kit.minutes(3))
            self.assertNotIn("Traceback", known.stderr, self.shown(known))
            self.assertEqual((known.returncode, known.stdout.splitlines()),
                             (0, ["mine", kit.owed_line(kit.BORROW_NAME, 3)]), self.shown(known))

        with self.subTest("herdr 问不到，会话号取不到"):
            self.herdr(None, down=True)
            unknown = self.mine(kit.T0 + kit.minutes(4))
            self.assertNotIn("Traceback", unknown.stderr, self.shown(unknown))
            self.assertEqual((unknown.returncode, unknown.stdout.splitlines()),
                             (1, [f"lost: {self.PANE}", kit.owed_line(kit.BORROW_NAME, 4)]), self.shown(unknown))

        with self.subTest("没有窗格号，也没有 seat.json"):
            (self.coord / "seat.json").unlink()
            nothing = self.mine(kit.T0 + kit.minutes(5), pane=None)
            self.assertNotIn("Traceback", nothing.stderr, self.shown(nothing))
            self.assertEqual((nothing.returncode, nothing.stdout.splitlines()),
                             (1, ["lost: none", kit.owed_line(kit.BORROW_NAME, 5)]), self.shown(nothing))


class RetireViaBaseTest(SuccessorWorld):
    """`seat.py retire` 改调底座终端口子后的边界行为（#147）。"""

    OLD_PANE = "w1:p2"
    OLD_NAME = "lead-storefront-old"
    OLD_PID = fh.PID_MAX + 102
    SEP = "─" * 40
    IDLE_VISIBLE = f"编的上一段输出\n{SEP}\n❯ \n{SEP}\n  ? for shortcuts\n"
    RECENT_HANDED_OFF = "编的接班话 MK1\nHANDED-OFF\n"

    def add_old_lead(self, *, argv=("claude",), screen=IDLE_VISIBLE, ansi=None):
        fh.add_tab(self.state, "w1:t2", ws="w1", label=self.OLD_NAME)
        fh.add_pane(
            self.state,
            self.OLD_PANE,
            tab="w1:t2",
            cwd=self.project,
            screen=screen,
            screens={"recent-unwrapped": self.RECENT_HANDED_OFF},
            ansi=ansi,
            foreground=[(self.OLD_PID, "claude", list(argv))],
        )
        fh.add_agent(self.state, self.OLD_PANE, name=self.OLD_NAME, status="idle")

    def closed_panes(self):
        return [r["pane"] for r in fh.closed(self.state) if r.get("what") == "pane"]

    def test_retire_rejects_agent_name_and_closes_nothing(self):
        """传 AI 名字而非窗格编号时，`cmd_retire` 按 `kept: <名> unknown` 退出 1 且不关窗口。"""
        self.add_old_lead()
        done = self.seat("retire", self.OLD_NAME, "--marker", "MK1")
        self.assertEqual(done.code, 1, shown(done))
        self.assertEqual(done.out.splitlines(), [f"kept: {self.OLD_NAME} unknown"])
        self.assertIn(self.OLD_PANE, self.panes())
        self.assertEqual(fh.closed(self.state), [])

    def test_retire_closes_when_foreground_argv0_is_full_path(self):
        """前台进程 `argv[0]` 为全路径时仍认得出 `claude` 并按条件关闭旧领队窗格。"""
        self.add_old_lead(argv=("/usr/local/bin/claude",))
        done = self.seat("retire", self.OLD_PANE, "--marker", "MK1")
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.out.splitlines(), [f"closed: {self.OLD_PANE}"])
        self.assertEqual(self.closed_panes(), [self.OLD_PANE])

    def test_retire_closes_when_input_box_only_has_gray_suggestion(self):
        """输入框只有灰色建议字（纯文本有字、ANSI 带灰色序列）时按空输入框处理并关闭。"""
        plain = f"编的上一段输出\n{self.SEP}\n❯ 编的建议字\n{self.SEP}\n  ? for shortcuts\n"
        ansi = f"编的上一段输出\n{self.SEP}\n❯ \x1b[90m编的建议字\x1b[39m\n{self.SEP}\n  ? for shortcuts\n"
        self.add_old_lead(screen=plain, ansi=ansi)
        done = self.seat("retire", self.OLD_PANE, "--marker", "MK1")
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.out.splitlines(), [f"closed: {self.OLD_PANE}"])
        self.assertEqual(self.closed_panes(), [self.OLD_PANE])


# ---------------------------------------------------------------------------
# #210：`seat.py` 的「我是谁」经底座 `terminal.current_ref()`、`terminal.current_place()` 取，并裁掉两头空白。
#
# 跑法：子进程里先把底座的这两个口子换成固定的值（`BASE_STUB`），再照命令行原样跑检出里的 `seat.py`；子进程的环境
# 从零拼（`tests.support.run`），不带 `HERDR_PANE_ID`、`HERDR_WORKSPACE_ID`，除非用例明说。改动前 `seat.py` 直接读
# 环境变量，所以「底座报了窗格／工作区、环境里没有」的几条今天都红。底座报全空白时以底座为准：环境里另留着一个值
# 也不用（和 #209 钩子的做法一样），所以这几条也是今天红。标「真路径」的子用例不打桩，经真的底座读环境变量，今天就绿，
# 守的是空白照旧拒停。
#
# 接班开新窗口时底座自己按当前工作区找位置（`_herdr._find_place` 读 `HERDR_WORKSPACE_ID`，不经被换掉的口子），
# 所以接班几条照常给 `HERDR_WORKSPACE_ID=w1`，只把窗格交给底座桩。
# ---------------------------------------------------------------------------

# 子进程里先换掉底座的两个口子，再按 `__main__` 跑脚本。参数：检出根目录、脚本、当前窗格（JSON）、当前工作区（JSON）、
# 脚本自己的参数……
BASE_STUB = (
    "import json, runpy, sys\n"
    "root, script, ref, place = sys.argv[1:5]\n"
    "sys.path.insert(0, root)\n"
    "from orc.base import terminal\n"
    "terminal.current_ref = lambda: json.loads(ref)\n"
    "terminal.current_place = lambda: json.loads(place)\n"
    "sys.argv = [script, *sys.argv[5:]]\n"
    "runpy.run_path(script, run_name='__main__')\n"
)

MISSING_PANE_CLAIM = "missing: HERDR_PANE_ID environment variable"
MISSING_PANE = "missing: HERDR_PANE_ID"
MISSING_WORKSPACE = "missing: HERDR_WORKSPACE_ID"


class SeatViaBaseTest(SuccessorWorld):
    """`seat.py` 的 `check`、`claim`、`mine`、`successor`、`retire-leftovers` 经底座认「我是谁」（#210）。

    夹具沿用 `SuccessorWorld`：项目 `storefront`，调用者 `w1:p1`（AI `lead-storefront`），`w2` 是另一个项目的领队。
    """

    OLD_PID = fh.PID_MAX + 202
    OLD2_PID = fh.PID_MAX + 203
    CALLER_PID = fh.PID_MAX + 201
    SEP = "─" * 40
    IDLE_VISIBLE = f"编的上一段输出\n{SEP}\n❯ \n{SEP}\n  ? for shortcuts\n"

    # ------------------------------------------------------------------ 跑

    def base_env(self, **extra):
        """子进程的环境：只有家目录和接班的等待，不带 `HERDR_*`；extra 明说要带的。"""
        env = {
            "HOME": str(self.home),
            "LEAD_SUCCESSOR_POLL_SECONDS": str(clock.POLL),
            "LEAD_SUCCESSOR_TIMEOUT_SECONDS": str(clock.POLL * 20),
        }
        env.update(extra)
        return env

    def seat_via_base(self, *args, ref, place, **extra):
        """跑检出里的 `seat.py`，底座的当前窗格是 `ref`、当前工作区是 `place`（`None` 表示底座说不在终端里）。"""
        argv = [sys.executable, "-I", "-c", BASE_STUB, ROOT, SCRIPTS / "seat.py", json.dumps(ref), json.dumps(place),
                *args]
        return run(argv, cwd=self.project, env=self.base_env(**extra))

    def seat_real(self, *args, **extra):
        """真路径：不打桩，底座照常读子进程环境里的 `HERDR_*`。"""
        return lead("seat.py", *args, cwd=self.project, env=self.base_env(**extra))

    # ------------------------------------------------------------------ 摆、问

    def seat_file(self):
        return self.coord / "seat.json"

    def seat_record(self):
        return json.loads(self.seat_file().read_text(encoding="utf-8"))

    def write_seat(self, **record):
        self.seat_file().write_text(json.dumps(record) + "\n", encoding="utf-8")

    def add_settled_lead(self, pane, *, tab, ws, name, pid):
        """一个能关的旧领队：目录在项目下、idle、前台是 claude（号大于 4194304）、输入框空。"""
        fh.add_tab(self.state, tab, ws=ws, label=name)
        fh.add_pane(self.state, pane, tab=tab, cwd=self.project, screen=self.IDLE_VISIBLE,
                    foreground=[(pid, "claude", ["claude"])])
        fh.add_agent(self.state, pane, name=name, status="idle")

    def closed_panes(self):
        return [r["pane"] for r in fh.closed(self.state) if r.get("what") == "pane"]

    def tab_count(self):
        return len(fh.tabs(self.state))

    # ------------------------------------------------------------------ check（seat.py `cmd_check`）

    def test_check_skips_the_caller_pane_named_by_the_base(self):
        """没有 seat.json：底座报的调用者窗格 `w1:p1`（AI 名字是 `lead-…`、目录在项目下）不算「可能的领队」，结果 free。"""
        done = self.seat_via_base("check", ref=CALLER, place="w1")
        self.assertEqual((done.code, done.out.splitlines()), (0, ["free"]), shown(done))

    # ------------------------------------------------------------------ claim（seat.py `cmd_claim`）

    def test_claim_records_the_pane_named_by_the_base(self):
        """占座：窗格取底座报的 `w1:p1`，工作区取那个 AI 所在的 `w1`（底座说不在任何工作区也一样）。"""
        done = self.seat_via_base("claim", ref=CALLER, place=None)
        self.assertEqual((done.code, done.out.splitlines()), (0, [f"claimed: {CALLER}"]), shown(done))
        record = self.seat_record()
        self.assertEqual((record["pane_id"], record["workspace_id"]), (CALLER, "w1"))

    def test_claim_trims_the_pane_named_by_the_base(self):
        """底座报的窗格两头带空白（`"  w1:p1  "`）：裁成 `w1:p1` 记进 seat.json。"""
        done = self.seat_via_base("claim", ref=f"  {CALLER}  ", place="w1")
        self.assertEqual((done.code, done.out.splitlines()), (0, [f"claimed: {CALLER}"]), shown(done))
        self.assertEqual(self.seat_record()["pane_id"], CALLER)

    def test_claim_refuses_a_blank_pane(self):
        """底座报全空白窗格：拒停，报错原文、退出码不变，不写 seat.json；环境里另留着的 `w1:p1` 不用。"""
        done = self.seat_via_base("claim", ref="   ", place="w1", HERDR_PANE_ID=CALLER, HERDR_WORKSPACE_ID="w1")
        self.assertEqual((done.code, done.out), (1, ""), shown(done))
        self.assertIn(MISSING_PANE_CLAIM, done.err.splitlines(), shown(done))
        self.assertFalse(self.seat_file().exists(), "拒停时不许写 seat.json")

        with self.subTest("真路径：HERDR_PANE_ID 全空白"):
            real = self.seat_real("claim", HERDR_PANE_ID="   ", HERDR_WORKSPACE_ID="w1")
            self.assertEqual((real.code, real.out), (1, ""), shown(real))
            self.assertIn(MISSING_PANE_CLAIM, real.err.splitlines(), shown(real))
            self.assertFalse(self.seat_file().exists(), "拒停时不许写 seat.json")

    def test_claim_takes_the_workspace_from_the_base_when_the_pane_has_no_ai(self):
        """调用者窗格上还认不出 AI 时，工作区退回底座报的当前工作区：记进 seat.json，并把它的名字钉住。

        环境里给了 `HERDR_PANE_ID=w1:p5`（和底座报的一样），没给 `HERDR_WORKSPACE_ID`。"""
        fh.add_tab(self.state, "w1:t5", ws="w1", label="storefront-2")
        fh.add_pane(self.state, "w1:p5", tab="w1:t5", cwd=self.project, screen="编的提示符\n$ \n")
        cases = (
            ("底座报 w1", "w1", {}, "w1"),
            ("底座报 \"  w1  \"：裁成 w1", "  w1  ", {}, "w1"),
            ("底座报全空白：记空串，环境里另留着的 w1 不用", "   ", {"HERDR_WORKSPACE_ID": "w1"}, ""),
        )
        for label, place, extra, expected in cases:
            with self.subTest(label):
                self.seat_file().unlink(missing_ok=True)
                done = self.seat_via_base("claim", ref="w1:p5", place=place, HERDR_PANE_ID="w1:p5", **extra)
                self.assertEqual((done.code, done.out.splitlines()), (0, ["claimed: w1:p5"]), shown(done))
                self.assertEqual(self.seat_record()["workspace_id"], expected, shown(done))
                pinned = [line for line in done.err.splitlines() if line.startswith("label: pinned ")]
                self.assertEqual(pinned, [f"label: pinned {expected} storefront"] if expected else [], shown(done))

    # ------------------------------------------------------------------ mine（seat.py `cmd_mine`、`restore_lead_name`）

    def test_mine_matches_the_pane_named_by_the_base(self):
        """seat.json 记的是 `w1:p1` 和它的会话：底座报的调用者窗格也是 `w1:p1`，结果 mine、退出 0。"""
        fh.set_session(self.state, CALLER, "s-7")
        self.write_seat(pane_id=CALLER, workspace_id="w1", agent_session="s-7")
        done = self.seat_via_base("mine", ref=CALLER, place="w1")
        self.assertEqual((done.code, done.out.splitlines()), (0, ["mine"]), shown(done))

    def test_mine_restores_the_lead_name_with_the_workspace_from_the_base(self):
        """重启后 AI 名字被清掉、这一下 herdr 没答上来（第一次读快照失败）：座位仍判 mine，名字按底座报的工作区 `w4`
        的名字 `checkout` 改回 `lead-checkout`。

        领队在另一处 `w4`（同一项目），窗格 `w4:p1`。环境里给了 `HERDR_PANE_ID=w4:p1`（和底座报的一样），没给
        `HERDR_WORKSPACE_ID`。"""
        fh.add_workspace(self.state, "w4", label="checkout", cwd=self.project)
        fh.add_tab(self.state, "w4:t1", ws="w4", label="checkout")
        fh.add_pane(self.state, "w4:p1", tab="w4:t1", cwd=self.project, screen="编的输出\n")
        fh.add_agent(self.state, "w4:p1", name=None, status="idle")
        self.write_seat(pane_id="w4:p1", workspace_id="w4", agent_session=None)
        fh.add_failure(self.state, command="api snapshot", code="server_not_running", times=1)
        done = self.seat_via_base("mine", ref="w4:p1", place="w4", HERDR_PANE_ID="w4:p1")
        self.assertEqual((done.code, done.out.splitlines()), (0, ["mine"]), shown(done))
        self.assertIn("renamed: lead-checkout", done.err.splitlines(), shown(done))
        self.assertEqual(fh.load(self.state)["machines"][""]["agents"]["w4:p1"].get("name"), "lead-checkout")

    # ------------------------------------------------------------------ successor（seat.py `cmd_successor`）

    def test_successor_hands_over_from_the_pane_named_by_the_base(self):
        """接班：新领队收到的 `/lead succeed` 带的是底座报的调用者窗格 `w1:p1`。"""
        before = self.panes()
        done = self.seat_via_base("successor", ref=CALLER, place="w1", HERDR_WORKSPACE_ID="w1")
        self.assertEqual(done.code, 0, shown(done))
        pane = self.only_new_pane(before, done)
        self.assertEqual(done.out.splitlines(), [f"ok: successor {pane}"])
        self.assertEqual(fh.received(self.state, pane), [f"/lead succeed {CALLER}"])

    def test_successor_refuses_a_blank_pane(self):
        """底座报全空白窗格：不接班，报错原文、退出码不变，不开窗口；环境里另留着的 `w1:p1` 不用。"""
        tabs = self.tab_count()
        done = self.seat_via_base("successor", ref="   ", place="w1", HERDR_PANE_ID=CALLER, HERDR_WORKSPACE_ID="w1")
        self.assertEqual((done.code, done.out.splitlines()), (1, [MISSING_PANE]), shown(done))
        self.assertEqual(self.tab_count(), tabs, f"拒停时不许开窗口{shown(done)}")
        self.assertEqual(self.prompted_panes(), [])

    # ------------------------------------------------------------------ retire-leftovers（`cmd_retire_leftovers`）

    def add_leftovers(self):
        """本工作区 `w1` 里一个能关的旧领队 `w1:p2`；同一项目的另一处 `w3` 里也有一个（不归 `w1` 的这次收）。"""
        self.add_settled_lead("w1:p2", tab="w1:t2", ws="w1", name="lead-storefront-old", pid=self.OLD_PID)
        fh.add_workspace(self.state, "w3", label="storefront", cwd=self.project)
        self.add_settled_lead("w3:p1", tab="w3:t1", ws="w3", name="lead-storefront-old2", pid=self.OLD2_PID)

    def test_retire_leftovers_closes_only_in_the_workspace_from_the_base(self):
        """底座报当前工作区 `w1`（环境里没有）：只关 `w1` 里的旧领队，`w3` 的不碰。"""
        self.add_leftovers()
        done = self.seat_via_base("retire-leftovers", ref=CALLER, place="w1")
        self.assertEqual((done.code, done.out.splitlines()), (0, ["closed: w1:p2 lead-storefront-old"]), shown(done))
        self.assertEqual(self.closed_panes(), ["w1:p2"])

    def test_retire_leftovers_trims_the_workspace_from_the_base(self):
        """底座报的工作区两头带空白（`"  w1  "`）：裁成 `w1`，照样只关 `w1` 里的。"""
        self.add_leftovers()
        done = self.seat_via_base("retire-leftovers", ref=CALLER, place="  w1  ")
        self.assertEqual((done.code, done.out.splitlines()), (0, ["closed: w1:p2 lead-storefront-old"]), shown(done))
        self.assertEqual(self.closed_panes(), ["w1:p2"])

    def test_retire_leftovers_refuses_a_blank_workspace(self):
        """底座报全空白工作区：拒停，报错原文、退出码不变，什么都不关；环境里另留着的 `w1` 不用。"""
        self.add_leftovers()
        done = self.seat_via_base("retire-leftovers", ref=CALLER, place="   ", HERDR_WORKSPACE_ID="w1")
        self.assertEqual((done.code, done.out.splitlines()), (1, [MISSING_WORKSPACE]), shown(done))
        self.assertEqual(fh.closed(self.state), [])

        with self.subTest("真路径：HERDR_WORKSPACE_ID 全空白"):
            real = self.seat_real("retire-leftovers", HERDR_PANE_ID=CALLER, HERDR_WORKSPACE_ID="   ")
            self.assertEqual((real.code, real.out.splitlines()), (1, [MISSING_WORKSPACE]), shown(real))
            self.assertEqual(fh.closed(self.state), [])

    def assert_caller_survives(self, ref):
        """调用者自己是一个名字像旧领队（`lead-storefront-old`）的窗格 `w1:p2`：不关它，只关另一个旧领队 `w1:p3`。

        环境里给了 `HERDR_WORKSPACE_ID=w1`，没给 `HERDR_PANE_ID`。"""
        self.add_settled_lead("w1:p2", tab="w1:t2", ws="w1", name="lead-storefront-old", pid=self.OLD_PID)
        self.add_settled_lead("w1:p3", tab="w1:t3", ws="w1", name="lead-storefront-old2", pid=self.OLD2_PID)
        done = self.seat_via_base("retire-leftovers", ref=ref, place="w1", HERDR_WORKSPACE_ID="w1")
        self.assertEqual(self.closed_panes(), ["w1:p3"], f"调用者自己的窗格 w1:p2 不许关{shown(done)}")
        self.assertEqual((done.code, done.out.splitlines()), (0, ["closed: w1:p3 lead-storefront-old2"]), shown(done))
        self.assertIn("w1:p2", self.panes())

    def test_retire_leftovers_never_closes_the_caller_named_by_the_base(self):
        """防误杀：底座报的调用者窗格 `w1:p2` 名字像旧领队，也不关。"""
        self.assert_caller_survives("w1:p2")

    def test_retire_leftovers_never_closes_the_caller_named_with_spaces(self):
        """防误杀：底座报的调用者窗格两头带空白（`"  w1:p2  "`），裁掉以后认出是自己，不关。"""
        self.assert_caller_survives("  w1:p2  ")

    def test_handover_refuses_legacy_herdr_pane(self):
        """双轨红线：旧版 herdr 窗格调 `seat.py handover` 必须拒绝，不写标记、不发 `/exit`。"""
        coord_dir = self.project / ".scratch" / "coord"
        coord_dir.mkdir(parents=True, exist_ok=True)
        (coord_dir / "HANDOFF.md").write_text("正在想：旧窗口\n下一步：继续\n", encoding="utf-8")
        res = self.seat_real("handover", HERDR_PANE_ID=CALLER, HERDR_WORKSPACE_ID="w1", ORCBOARD_LEAD_LOOP="1")
        self.assertEqual(res.code, 1, shown(res))
        self.assertIn("refused:", res.out)
        self.assertFalse((coord_dir / "handover-exit.json").exists())
        self.assertEqual(fh.received(self.state, CALLER), [])


if __name__ == "__main__":
    unittest.main()
