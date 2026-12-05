"""领队接班 `seat.py successor`、收旧领队窗格 `seat.py retire`、`retire-leftovers` 的对外行为（#76）。

接下来 `seat.py` 调 herdr 和读「我是谁」的地方要改成经底座的终端口子。最危险的两处：接班开的新领队窗口要带拦截环境
（少带一个变量，新领队发出去的文字就不过扫描）；收旧领队窗格会关窗格，工作区认错了就会关到别的工作区里的领队。这里
的用例在改动前把行为钉住。

脚本经 `tests.support.run` 从命令行起，`herdr` 是 `tests.support.fake_herdr` 的假 herdr。断言只看退出码、输出的整行、
假 herdr 的问行为函数（`received`、`env_of`、`tabs`、`closed`）和状态。

夹具：一个临时 git 仓库当项目（没有远程），一律以它为当前目录跑，协作目录是 `<项目>/.scratch/coord/`。假 herdr 里
工作区 `w1`（标签 `demo`，目录是项目）和 `w2`；调用者窗格 `w1:p1`。「我是谁」只经子进程环境给；接班的等待经环境压小，
值从 `clock.POLL` 推。窗格里的进程号都大于 4194304，`ps` 查不到它们的子进程，就是没有后台任务。
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import clock
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support.run import CHECKOUT, clear_fakes, fake_env, lead, run

SCRIPTS = CHECKOUT / "skills" / "lead" / "scripts"
SHIM = str(SCRIPTS / "shim")

CALLER = "w1:p1"
OLD = "w1:p2"
OTHER_WS = "w2:p1"

# 接班确认读的那一行（编的话）。
TAKEOVER_SCREEN = "编的上一段输出\nTAKEOVER 新领队接上了，编号 编的-17\n"
NO_TAKEOVER_SCREEN = "编的上一段输出\n还在等新领队\n"

# 空输入框：两条分隔线之间只有提示符；分隔线下面没有「N shells」。
SEP = "─" * 40
IDLE_VISIBLE = f"编的上一段输出\n{SEP}\n❯ \n{SEP}\n  ? for shortcuts\n"

# 窗格前台进程的号（假的，大于 4194304）。
CALLER_PID = fh.PID_MAX + 101
OLD_PID = fh.PID_MAX + 102
OTHER_PID = fh.PID_MAX + 103


class SeatCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-successor-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "demo"
        self.project.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        done = run(["git", "init", "-q", str(self.project)], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.coord = self.project / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        self.state = fh.new_world(self.tmp / "world")
        fh.add_workspace(self.state, "w1", label="demo", cwd=self.project)
        fh.add_workspace(self.state, "w2", label="other", cwd=self.project)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="demo")
        fh.install_fake_herdr(self.state)

    # ------------------------------------------------------------------ 夹具

    def env(self, *, pane=CALLER, workspace="w1"):
        env = {
            "HOME": str(self.home),
            "LEAD_SUCCESSOR_POLL_SECONDS": str(clock.POLL),
            "LEAD_SUCCESSOR_TIMEOUT_SECONDS": str(clock.POLL * 20),
        }
        if pane is not None:
            env["HERDR_PANE_ID"] = pane
        if workspace is not None:
            env["HERDR_WORKSPACE_ID"] = workspace
        return env

    def seat(self, *args, **env_kw):
        return lead("seat.py", *args, cwd=self.project, env=self.env(**env_kw))

    def add_caller(self, *, name="lead-demo", recent=TAKEOVER_SCREEN, settled=False):
        """调用者自己的窗格 `w1:p1`。`settled` 时摆成和能关的旧领队一样：idle、前台是 claude、输入框空。"""
        foreground = [(CALLER_PID, "claude", ["claude"])] if settled else ()
        fh.add_pane(self.state, CALLER, tab="w1:t1", cwd=self.project, screen=IDLE_VISIBLE if settled else "",
                    screens={"recent-unwrapped": recent}, foreground=foreground)
        fh.add_agent(self.state, CALLER, name=name, status="idle")

    def add_settled_lead(self, pane, *, tab, ws, name, pid, recent=""):
        """一个能关的旧领队：目录在项目下、idle、前台是 claude（号大于 4194304）、输入框空。"""
        fh.add_tab(self.state, tab, ws=ws, label=name)
        fh.add_pane(self.state, pane, tab=tab, cwd=self.project, screen=IDLE_VISIBLE,
                    screens={"recent-unwrapped": recent}, foreground=[(pid, "claude", ["claude"])])
        fh.add_agent(self.state, pane, name=name, status="idle")

    def write_dispatch(self, privacy):
        (self.coord / "dispatch.json").write_text(json.dumps({"privacy": privacy}) + "\n", encoding="utf-8")

    def panes(self):
        return fh.load(self.state)["machines"][""]["panes"]

    def new_panes(self, before):
        return sorted(set(self.panes()) - set(before))

    def closed_panes(self):
        return [r["pane"] for r in fh.closed(self.state) if r.get("what") == "pane"]

    def prompted_panes(self):
        return [r["pane"] for r in fh.load(self.state)["records"] if r["action"] == "prompt"]

    # ------------------------------------------------------------------ 断言

    def assert_successor_ok(self):
        """第 1 条的结果，返回新窗格。"""
        before_tabs = fh.tabs(self.state, ws="w1")
        before_panes = dict(self.panes())
        done = self.seat("successor")
        self.assertEqual(done.code, 0, done.out + done.err)
        new = self.new_panes(before_panes)
        self.assertEqual(len(new), 1, new)
        pane = new[0]
        self.assertEqual(done.out.splitlines(), [f"ok: successor {pane}"])
        after_tabs = fh.tabs(self.state, ws="w1")
        added = [tab for tab in after_tabs if tab not in before_tabs]
        self.assertEqual(len(after_tabs), len(before_tabs) + 1, after_tabs)
        self.assertEqual([tab["cwd"] for tab in added], [str(self.project)])
        agent = fh.load(self.state)["machines"][""]["agents"].get(pane)
        self.assertIsNotNone(agent, f"新窗格 {pane} 上没有起 AI")
        self.assertEqual(agent["kind"], "claude")
        self.assertEqual(fh.received(self.state, pane), [f"/lead succeed {CALLER}"])
        self.assertEqual(self.closed_panes(), [])
        return pane

    def assert_unguarded(self, pane):
        env = fh.env_of(self.state, pane)
        self.assertNotIn("LEAD_PRIVACY", env)
        entries = env.get("PATH", "").split(":")
        self.assertEqual([entry for entry in entries if entry.endswith("/shim")], [])

    # ------------------------------------------------------------------ 用例

    def test_1_successor_opens_a_tab_starts_claude_and_hands_over(self):
        """接班成功：`seat.py` 的 `open_successor_pane` 开标签页、`start_successor_agent` 起 claude、
        `run_successor_attempt` 发 `/lead succeed`、`successor_takeover_seen` 读调用者窗格见到 TAKEOVER。"""
        self.add_caller()
        self.assert_successor_ok()

    def test_2_successor_closes_each_attempt_when_takeover_never_comes(self):
        """接班失败：`wait_for_successor` 超时，`run_successor_attempt` 关掉这次的窗格，`cmd_successor` 重试 2 次。"""
        self.add_caller(recent=NO_TAKEOVER_SCREEN)
        before_tabs = fh.tabs(self.state, ws="w1")
        done = self.seat("successor")
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["failed: successor timeout"])
        opened = self.prompted_panes()
        self.assertEqual(len(opened), 2, opened)
        self.assertEqual(len(set(opened)), 2, opened)
        self.assertEqual(sorted(self.closed_panes()), sorted(opened))
        self.assertEqual(fh.tabs(self.state, ws="w1"), before_tabs)

    def test_3_successor_needs_to_know_who_it_is(self):
        """不知道我是谁：`cmd_successor` 没有 `HERDR_PANE_ID` 就停。"""
        self.add_caller()
        before_tabs = fh.tabs(self.state)
        done = self.seat("successor", pane=None)
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["missing: HERDR_PANE_ID"])
        self.assertEqual(fh.tabs(self.state), before_tabs)

    def test_4a_successor_tab_carries_the_guard_when_privacy_is_required(self):
        """接班带拦截：`open_successor_pane` 按 `default_coord_dir(cwd)` 的 `dispatch.json` 给新标签页带拦截环境。"""
        self.write_dispatch("required")
        self.add_caller()
        pane = self.assert_successor_ok()
        env = fh.env_of(self.state, pane)
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        self.assertEqual(env.get("PATH", "").split(":")[0], SHIM)

    def test_4b_successor_tab_has_no_guard_when_privacy_is_off(self):
        self.write_dispatch("off")
        self.add_caller()
        self.assert_unguarded(self.assert_successor_ok())

    def test_4c_successor_tab_has_no_guard_without_dispatch_json(self):
        self.add_caller()
        self.assert_unguarded(self.assert_successor_ok())

    def test_4d_successor_opens_nothing_when_the_shim_is_incomplete(self):
        """拦截目录缺文件：`privacy_guard_env` 报错，`open_successor_pane` 不开窗格；输出里不带 `PATH` 的值。"""
        copy = self.tmp / "copy" / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        (copy / "shim" / "gh").unlink()
        self.write_dispatch("required")
        self.add_caller()
        before_tabs = fh.tabs(self.state)
        done = run([sys.executable, copy / "seat.py", "successor"], cwd=self.project, env=self.env())
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [
            f"failed: successor dispatch.json privacy=required，但外壳文件不存在 gh：{copy / 'shim' / 'gh'}"])
        self.assertEqual(fh.tabs(self.state), before_tabs)
        self.assertEqual(self.prompted_panes(), [])
        child_path = fake_env()["PATH"]
        self.assertNotIn(child_path, done.out)
        self.assertNotIn(child_path, done.err)

    def test_5a_retire_leftovers_closes_only_this_workspace_and_not_itself(self):
        """收遗留领队窗格：`cmd_retire_leftovers` 只看本工作区（列表那处和 `agent get` 复核那处）、跳过调用者自己。"""
        self.add_caller(name="lead-demo-old2", settled=True)
        self.add_settled_lead(OLD, tab="w1:t2", ws="w1", name="lead-demo-old", pid=OLD_PID)
        self.add_settled_lead(OTHER_WS, tab="w2:t1", ws="w2", name="lead-demo-old3", pid=OTHER_PID)
        done = self.seat("retire-leftovers")
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"closed: {OLD} lead-demo-old"])
        self.assertEqual(self.closed_panes(), [OLD])

    def test_5b_retire_leftovers_needs_the_workspace(self):
        """`cmd_retire_leftovers` 没有 `HERDR_WORKSPACE_ID` 就停，什么都不关。"""
        self.add_caller(name="lead-demo-old2", settled=True)
        self.add_settled_lead(OLD, tab="w1:t2", ws="w1", name="lead-demo-old", pid=OLD_PID)
        done = self.seat("retire-leftovers", workspace=None)
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["missing: HERDR_WORKSPACE_ID"])
        self.assertEqual(fh.closed(self.state), [])

    def test_6a_retire_keeps_a_pane_that_is_not_a_lead(self):
        """`cmd_retire` 的名字检查：AI 名字不以 `lead-` 开头就留着（其余三条都满足也一样）。"""
        self.add_caller()
        self.add_settled_lead(OLD, tab="w1:t2", ws="w1", name="worker-demo", pid=OLD_PID,
                              recent="编的接班话 M7\nHANDED-OFF\n")
        done = self.seat("retire", OLD, "--marker", "M7")
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"kept: {OLD} not-a-lead"])
        self.assertIn(OLD, self.panes())
        self.assertEqual(fh.closed(self.state), [])

    def test_6b_retire_closes_a_handed_off_settled_lead(self):
        """`cmd_retire` 三条都满足（标记之后有 HANDED-OFF、没有后台任务、输入框空）才关。"""
        self.add_caller()
        self.add_settled_lead(OLD, tab="w1:t2", ws="w1", name="lead-demo-old", pid=OLD_PID,
                              recent="编的接班话 M7\n⏺ HANDED-OFF\n")
        done = self.seat("retire", OLD, "--marker", "M7")
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"closed: {OLD}"])
        self.assertEqual(self.closed_panes(), [OLD])

    def test_6c_retire_keeps_a_lead_that_did_not_hand_off(self):
        """`cmd_retire` 标记之后没有 HANDED-OFF：留着，原因里有 handed-off。"""
        self.add_caller()
        self.add_settled_lead(OLD, tab="w1:t2", ws="w1", name="lead-demo-old", pid=OLD_PID,
                              recent="HANDED-OFF\n编的接班话 M7\n还没交完\n")
        done = self.seat("retire", OLD, "--marker", "M7")
        self.assertEqual(done.code, 1, done.out + done.err)
        lines = done.out.splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith(f"kept: {OLD} "), lines)
        self.assertIn("handed-off", lines[0].split()[2:])
        self.assertIn(OLD, self.panes())
        self.assertEqual(fh.closed(self.state), [])


class InPlaceSuccessorHcTest(unittest.TestCase):
    """`ORCBOARD_LEAD_LOOP=1` 在 hc 下原地等 idle/done 后发 `/exit`，不新开窗口。"""

    maxDiff = None

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-seat-hc-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "storefront"
        self.project.mkdir()
        done = run(["git", "init", "-q", str(self.project)], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        self.tid = fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1",
            name="lead-storefront",
            template="claude",
            status="working",
            labels={"orc.project": "storefront", "orc.kind": "claude", "orc.managed": "1"},
        )

    def test_in_place_waits_for_idle_or_done_and_sends_exit(self):
        fhc.add_reaction(self.hc, on="wait", who=self.tid, then=[{"status": "done"}])
        done = lead(
            "seat.py",
            "successor",
            cwd=self.project,
            env={"HC_TERMINAL_ID": self.tid, "ORCBOARD_LEAD_LOOP": "1"},
        )
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"ok: in-place {self.tid}"])
        self.assertEqual(fhc.received(self.hc, self.tid), ["/exit"])
        self.assertEqual(fhc.launched(self.hc), [])
        marker = self.project / ".scratch" / "coord" / "handover-exit.json"
        self.assertTrue(marker.is_file())
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["reason"], "successor")

    def test_in_place_missing_caller_keeps_herdr_missing_message(self):
        done = lead(
            "seat.py",
            "successor",
            cwd=self.project,
            env={"ORCBOARD_LEAD_LOOP": "1"},
        )
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["missing: HERDR_PANE_ID"])

    def test_in_place_timeout_fails_without_sending_exit(self):
        done = lead(
            "seat.py",
            "successor",
            cwd=self.project,
            env={
                "HC_TERMINAL_ID": self.tid,
                "ORCBOARD_LEAD_LOOP": "1",
                "LEAD_SUCCESSOR_TIMEOUT_SECONDS": str(max(2.0, 2.0 * clock.SCALE)),
            },
        )
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertTrue(done.out.startswith("failed: successor timeout"), done.out)
        self.assertEqual(fhc.received(self.hc, self.tid), [])
        self.assertFalse((self.project / ".scratch" / "coord" / "handover-exit.json").exists())


if __name__ == "__main__":
    unittest.main()
