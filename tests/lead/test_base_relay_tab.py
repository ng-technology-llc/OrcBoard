"""领队开接力标签页的三条命令的对外行为，含接力标签页的拦截环境（#75）。

`roles.py tab`（只开接力的标签页）、`roles.py relay-restart`（关旧标签页、开新的、在里面重新跑接力）、
`roles.py dispatch --relay`（派工时顺带起接力）接下来要改调底座的终端口子。这里的用例在改动前把行为钉住：只经命令进
（`tests.support.run`），断言只看退出码、标准输出的整行、假 herdr 的问行为函数和协作目录里的文件。

这三条找协作目录靠进程的当前目录，不认 `--coord-dir`：命令一律以临时项目为当前目录跑，`dispatch.json`、
`relay-7.json` 放在 `<临时项目>/.scratch/coord/`，不读不写检出的协作目录。

失败信息会进公开的检查日志：比 `PATH`、新窗格环境的断言先算成真假或个数再断言，配固定的说明文字。

夹具从 #57 的模块照名字导入。前缀、单号、任务书、理由都是编的。
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.lead.test_base_dispatch import base_env, make_github, make_project, make_roles, make_world
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run

SCRIPTS = run.CHECKOUT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"

RELAY_TAB = "orc-q7"
WORKER = "orc-x7"
ISSUE = "7"
BRIEF = "ISSUE=#7 编的任务书：照单实现，交活前跑相关检查。"
NO_TESTS_FIRST_REASON = "编的理由：只改一处文案"

TAB_LINE = re.compile(r"tab: (\S+) pane: (\S+)")
RELAY_LINE = re.compile(r"relay: (\S+)")


def flag_value(argv, flag):
    """`argv` 里 `flag` 后面那一项；没有这个选项时是 None。"""
    for index, word in enumerate(argv[:-1]):
        if word == flag:
            return argv[index + 1]
    return None


class _RelayTabBase(unittest.TestCase):
    """每条用例一套：临时项目和工作树、角色表、假 herdr、假 GitHub、环境。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-relay-tab-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.worktree_root = self.tmp / "worktrees"
        self.worktree_root.mkdir()
        self.coord = self.project / ".scratch" / "coord"
        make_roles(self.tmp)
        path_before = run.fake_env()["PATH"].split(os.pathsep)
        self.herdr = make_world(self.tmp)
        self.github = make_github(self.tmp)
        self.env = base_env(self.tmp)
        # 测试装的假 herdr、假 gh 所在的目录：装之后 PATH 上多出来的那几项。
        self.fake_dirs = [entry for entry in run.fake_env()["PATH"].split(os.pathsep) if entry not in path_before]

    def write_privacy(self, value):
        (self.coord / "dispatch.json").write_text(json.dumps({"privacy": value}) + "\n", encoding="utf-8")

    def roles(self, *args):
        return run.lead("roles.py", *args, cwd=self.project, env=self.env)

    def tab_ids(self):
        return {tab["tab_id"] for tab in fh.tabs(self.herdr)}

    def relay_tabs(self):
        return [tab for tab in fh.tabs(self.herdr, ws="w1") if tab["label"] == RELAY_TAB]

    def relay_pane(self, done):
        """标准输出最后一行 `relay: <窗格>` 里的窗格。"""
        lines = done.out.splitlines()
        self.assertTrue(lines, "标准输出是空的")
        match = RELAY_LINE.fullmatch(lines[-1])
        self.assertIsNotNone(match, lines)
        return match[1]

    def relay_command(self, pane):
        """这个窗格里跑过的唯一一条命令行，拆成参数。"""
        commands = fh.commands_run(self.herdr, pane)
        self.assertEqual(len(commands), 1, "接力窗格里跑过的命令行不是恰好一条")
        return shlex.split(commands[0])

    def assert_runs_relay(self, argv, issue=ISSUE):
        self.assertTrue(len(argv) >= 2 and Path(argv[1]).name == "relay.py", "接力窗格里跑的不是 relay.py")
        self.assertEqual(flag_value(argv, "--issue"), issue, "接力命令行的 --issue 不对")

    def assert_guarded(self, pane):
        env = fh.env_of(self.herdr, pane)
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        path = env.get("PATH", "").split(os.pathsep)
        self.assertTrue(path[0] == str(SHIM), "接力标签页 PATH 的第一项不是检出里的外壳目录")

    def assert_unguarded(self, pane):
        env = fh.env_of(self.herdr, pane)
        self.assertFalse("LEAD_PRIVACY" in env, "不带拦截时接力标签页的环境里有 LEAD_PRIVACY")
        shims = [entry for entry in env.get("PATH", "").split(os.pathsep) if entry.endswith("/shim")]
        self.assertEqual(len(shims), 0, "不带拦截时接力标签页的 PATH 里有名字以 /shim 结尾的目录")

    def assert_no_path_leak(self, done):
        both = done.out + done.err
        self.assertFalse(run.fake_env()["PATH"] in both, "标准输出或标准错误里带了子进程 PATH 的整串")
        self.assertEqual(len(self.fake_dirs), 2)
        for fake_dir in self.fake_dirs:
            self.assertFalse(fake_dir in both, "标准输出或标准错误里带了测试装的假程序目录")


# ---------------------------------------------------------------------------------------------- 第 1、2 条


class TabCase(_RelayTabBase):
    """第 1、2 条：`roles.py tab` 只开接力的标签页，带不带拦截看协作目录里的 `dispatch.json`。"""

    def open_tab(self):
        return self.roles("tab", "--prefix", "orc", "--issue", ISSUE, "--cwd", str(self.project))

    def assert_opened(self, done, before):
        """退出 0，标准输出恰好一行 `tab: <标签页> pane: <窗格>`，多出来的只有这个 `orc-q7`；返回窗格。"""
        self.assertEqual(done.code, 0, done.out + done.err)
        lines = done.out.splitlines()
        self.assertEqual(len(lines), 1, lines)
        match = TAB_LINE.fullmatch(lines[0])
        self.assertIsNotNone(match, lines)
        tab_id, pane = match[1], match[2]
        self.assertEqual(self.tab_ids(), before | {tab_id})
        new = [tab for tab in fh.tabs(self.herdr, ws="w1") if tab["tab_id"] == tab_id]
        self.assertEqual([(tab["label"], tab["cwd"]) for tab in new], [(RELAY_TAB, str(self.project))])
        return pane

    # ------------------------------------------------------------------ 第 1 条

    def test_tab_opens_only_the_relay_tab(self):
        before = self.tab_ids()
        pane = self.assert_opened(self.open_tab(), before)
        self.assertEqual(fh.commands_run(self.herdr, pane), [])
        self.assertEqual(fh.closed(self.herdr), [])

    def test_tab_that_already_exists_is_refused(self):
        fh.add_tab(self.herdr, "w1:t2", ws="w1", label=RELAY_TAB)
        fh.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.project)
        before = self.tab_ids()

        done = self.open_tab()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["failed: tab exists w1:t2"])
        self.assertEqual(self.tab_ids(), before)
        self.assertEqual(fh.closed(self.herdr), [])

    # ------------------------------------------------------------------ 第 2 条

    def test_required_guards_the_relay_tab(self):
        self.write_privacy("required")
        pane = self.assert_opened(self.open_tab(), self.tab_ids())
        self.assert_guarded(pane)

    def test_off_leaves_the_relay_tab_unguarded(self):
        self.write_privacy("off")
        pane = self.assert_opened(self.open_tab(), self.tab_ids())
        self.assert_unguarded(pane)


# ---------------------------------------------------------------------------------------------- 第 3、4 条


class RelayRestartCase(_RelayTabBase):
    """第 3、4 条：`roles.py relay-restart` 关掉停住的接力原来的标签页、开新的、在里面重新跑接力。"""

    OLD_TAB = "w1:t3"

    def setUp(self):
        super().setUp()
        fh.add_tab(self.herdr, self.OLD_TAB, ws="w1", label=RELAY_TAB)
        fh.add_pane(self.herdr, "w1:p3", tab=self.OLD_TAB, cwd=self.project)
        # 一个已经结束的进程号：接力没在跑。
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait(timeout=30)
        state = {
            "pid": finished.pid,
            "step": "woken",
            "launch_args": [
                "--issue", ISSUE, "--prefix", "orc", "--repo", str(self.project), "--target", "dev",
                "--worktree-root", str(self.worktree_root), "--risk", "high", "--start", "test-writer",
            ],
        }
        (self.coord / "relay-7.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def restart_args(self):
        return ["relay-restart", "--prefix", "orc", "--issue", ISSUE]

    def assert_restarted(self, done):
        """退出 0；旧标签页关掉、开了一个新的 `orc-q7`、新窗格里跑了一遍接力；返回新窗格。"""
        self.assertEqual(done.code, 0, done.out + done.err)
        pane = self.relay_pane(done)
        closed_tabs = [record["tab"] for record in fh.closed(self.herdr) if record["what"] == "tab"]
        self.assertEqual(closed_tabs, [self.OLD_TAB])
        relay_tabs = self.relay_tabs()
        self.assertEqual(len(relay_tabs), 1, relay_tabs)
        self.assertNotEqual(relay_tabs[0]["tab_id"], self.OLD_TAB)
        self.assertEqual(relay_tabs[0]["cwd"], str(self.project))
        argv = self.relay_command(pane)
        self.assert_runs_relay(argv)
        self.assertEqual(flag_value(argv, "--start"), "test-writer", "接力命令行的 --start 不对")
        return pane

    # ------------------------------------------------------------------ 第 3 条

    def test_restart_closes_the_old_tab_and_reruns_the_relay(self):
        self.assert_restarted(self.roles(*self.restart_args()))

    # ------------------------------------------------------------------ 第 4 条

    def test_restart_guards_the_new_relay_tab(self):
        self.write_privacy("required")
        pane = self.assert_restarted(self.roles(*self.restart_args()))
        self.assert_guarded(pane)

    def test_restart_with_missing_gh_shim_keeps_the_old_tab(self):
        self.write_privacy("required")
        copy = self.tmp / "copy" / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        (copy / "shim" / "gh").unlink()
        before = self.tab_ids()

        done = run.run([sys.executable, copy / "roles.py", *self.restart_args()], cwd=self.project, env=self.env)

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertEqual(fh.closed(self.herdr), [])
        self.assertEqual(self.tab_ids(), before)
        self.assert_no_path_leak(done)


# ---------------------------------------------------------------------------------------------- 第 5、6 条


class DispatchRelayCase(_RelayTabBase):
    """第 5、6 条：`roles.py dispatch --relay` 派工时顺带在 `orc-q7` 里起接力。"""

    def dispatch_relay(self, *extra):
        return self.roles(
            "dispatch", "implement", "--new-tab", "--prefix", "orc", "--cwd", str(self.worktree), "--issue", ISSUE,
            "--prompt", BRIEF, "--coord-dir", str(self.coord), "--gate-passed", "--relay", "--target", "dev",
            "--worktree-root", str(self.worktree_root), *extra,
        )

    def assert_relay_started(self, done):
        """接力开在唯一一个 `orc-q7` 里、目录是临时项目，命令行带上派工的参数；返回拆开的命令行。"""
        pane = self.relay_pane(done)
        relay_tabs = self.relay_tabs()
        self.assertEqual([tab["cwd"] for tab in relay_tabs], [str(self.project)])
        argv = self.relay_command(pane)
        self.assert_runs_relay(argv)
        self.assertEqual(
            {flag: flag_value(argv, flag) for flag in ("--prefix", "--target", "--worktree-root", "--repo")},
            {"--prefix": "orc", "--target": "dev", "--worktree-root": str(self.worktree_root),
             "--repo": str(self.project)},
        )
        return argv

    # ------------------------------------------------------------------ 第 5 条

    def test_high_risk_starts_only_the_relay_at_test_writer(self):
        before = self.tab_ids()

        done = self.dispatch_relay("--risk", "high")

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertIn("高风险：实现者由 relay 在测试就位后派出", done.out.splitlines())
        argv = self.assert_relay_started(done)
        self.assertEqual(flag_value(argv, "--risk"), "high", "接力命令行的 --risk 不对")
        self.assertEqual(flag_value(argv, "--start"), "test-writer", "接力命令行的 --start 不对")
        # 没有起实现者：没有叫这个名字的 AI，也没开它的标签页。
        with self.assertRaises(ValueError):
            fh.env_of(self.herdr, WORKER)
        new_tabs = [tab["label"] for tab in fh.tabs(self.herdr, ws="w1") if tab["tab_id"] not in before]
        self.assertEqual(new_tabs, [RELAY_TAB])

    # ------------------------------------------------------------------ 第 6 条

    def test_normal_risk_without_tests_first_starts_implementer_then_relay(self):
        fh.add_reaction(self.herdr, on="prompt", who=WORKER, then=[{"status": "working"}])

        done = self.dispatch_relay("--risk", "normal", "--no-tests-first", NO_TESTS_FIRST_REASON)

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])
        argv = self.assert_relay_started(done)
        self.assertEqual(flag_value(argv, "--risk"), "normal", "接力命令行的 --risk 不对")
        self.assertFalse("--start" in argv, "不先写测试时接力命令行里有 --start")


class HcRelayTabCase(unittest.TestCase):
    """hc 端 `tab`、`relay-restart`、`dispatch --relay` 行为（#244）：`tab` 不带 `orc.managed`，接力与工人均一步带 `orc.managed=1` 与 `no_parent=True` 起。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-hc-relay-tab-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.worktree_root = self.tmp / "worktrees"
        self.worktree_root.mkdir()
        self.coord = self.project / ".scratch" / "coord"
        make_roles(self.tmp)
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1",
            name="lead-orc",
            template="claude",
            status="idle",
            labels={"orc.project": "orc", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "lead"},
        )
        fhc.install_fake_hc(self.hc)
        self.github = make_github(self.tmp)
        self.env = {
            "HC_TERMINAL_ID": "t1",
            "LEAD_ROLES_DEFAULT_TABLE": str(self.tmp / "roles" / "roles.json"),
            "LEAD_STATE_DIR": str(self.tmp / "state"),
        }

    def roles(self, *args, path_first=()):
        return run.lead("roles.py", *args, cwd=self.project, env=self.env, path_first=path_first)

    def test_hc_tab_opens_unmanaged_and_refuses_duplicate(self):
        done = self.roles("tab", "--prefix", "orc", "--issue", ISSUE, "--cwd", str(self.project))
        self.assertEqual(done.code, 0, done.out + done.err)
        match = TAB_LINE.fullmatch(done.out.strip())
        self.assertIsNotNone(match, done.out)
        pane = match[2]
        labels = fhc.labels_of(self.hc, pane)
        self.assertNotIn("orc.managed", labels)

        dup = self.roles("tab", "--prefix", "orc", "--issue", ISSUE, "--cwd", str(self.project))
        self.assertEqual(dup.code, 4, dup.out + dup.err)
        self.assertTrue(dup.out.startswith("failed: tab exists "), dup.out)

    def test_hc_relay_restart_closes_old_and_launches_one_step_with_orc_managed(self):
        (self.coord / "dispatch.json").write_text(json.dumps({"privacy": "required"}) + "\n", encoding="utf-8")
        old_addr = fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t2",
            name=RELAY_TAB,
            argv=[sys.executable, "relay.py"],
            labels={"orc.project": "orc", "orc.managed": "1", "orc.tab_label": RELAY_TAB},
        )
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait(timeout=30)
        state = {
            "pid": finished.pid,
            "step": "woken",
            "launch_args": [
                "--issue", ISSUE, "--prefix", "orc", "--repo", str(self.project), "--target", "dev",
                "--worktree-root", str(self.worktree_root), "--risk", "high", "--start", "test-writer",
            ],
        }
        (self.coord / "relay-7.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

        done = self.roles("relay-restart", "--prefix", "orc", "--issue", ISSUE, path_first=[SHIM])
        self.assertEqual(done.code, 0, done.out + done.err)
        pane = RELAY_LINE.fullmatch(done.out.splitlines()[-1])[1]
        self.assertEqual([k["tid"] for k in fhc.killed(self.hc)], [old_addr])
        self.assertEqual([r["tid"] for r in fhc.removed(self.hc)], [old_addr])

        rec = [r for r in fhc.launched(self.hc) if r.get("name") == RELAY_TAB][-1]
        self.assertTrue(rec["no_parent"])
        self.assertEqual(rec["labels"].get("orc.managed"), "1")
        self.assertEqual(Path(rec["argv"][1]).name, "relay.py")
        env = fhc.env_of(self.hc, pane)
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        self.assertTrue(env.get("PATH", "").split(os.pathsep)[0] == str(SHIM), "接力 PATH 第一项不是外壳目录")

    def test_hc_dispatch_relay_high_and_normal_launch_one_step(self):
        high = self.roles(
            "dispatch", "implement", "--new-tab", "--prefix", "orc", "--cwd", str(self.worktree),
            "--issue", ISSUE, "--prompt", BRIEF, "--coord-dir", str(self.coord), "--gate-passed",
            "--relay", "--target", "dev", "--worktree-root", str(self.worktree_root), "--risk", "high",
        )
        self.assertEqual(high.code, 0, high.out + high.err)
        relay_rec = [r for r in fhc.launched(self.hc) if r.get("name") == RELAY_TAB][-1]
        self.assertEqual(relay_rec["labels"].get("orc.managed"), "1")
        self.assertEqual([r for r in fhc.launched(self.hc) if r.get("name") == WORKER], [])

        # 清旧 relay 后测 normal 不先写测试：工人和接力都以 orc.managed=1 一步启动。
        run.run(["hc", "kill", relay_rec["tid"]], cwd=self.project, env=self.env)
        run.run(["hc", "rm", relay_rec["tid"]], cwd=self.project, env=self.env)
        fhc.add_reaction(self.hc, on="send", who=WORKER, then=[{"status": "working"}])

        normal = self.roles(
            "dispatch", "implement", "--new-tab", "--prefix", "orc", "--cwd", str(self.worktree),
            "--issue", ISSUE, "--prompt", BRIEF, "--coord-dir", str(self.coord), "--gate-passed",
            "--relay", "--target", "dev", "--worktree-root", str(self.worktree_root),
            "--risk", "normal", "--no-tests-first", NO_TESTS_FIRST_REASON,
        )
        self.assertEqual(normal.code, 0, normal.out + normal.err)
        worker_rec = [r for r in fhc.launched(self.hc) if r.get("name") == WORKER][-1]
        self.assertEqual(worker_rec["labels"].get("orc.managed"), "1")
        self.assertTrue(worker_rec["no_parent"])
        self.assertEqual(fhc.received(self.hc, WORKER), [BRIEF])
        relay_rec2 = [r for r in fhc.launched(self.hc) if r.get("name") == RELAY_TAB][-1]
        self.assertEqual(relay_rec2["labels"].get("orc.managed"), "1")
        self.assertTrue(relay_rec2["no_parent"])


if __name__ == "__main__":
    unittest.main()
