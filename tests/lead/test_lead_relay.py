"""接力给工人开窗口（`Relay.open_tab`）：拦截环境原样带进新窗口，开完拿到真的窗格和标签页编号（#3、#154）。

`relay.py` 的 `load_guard_env` 调 `roles.privacy_guard_env`，接住它的拒绝后叫醒领队、不开窗口（#3）。
#154 起开窗口改调底座的 `terminal.launch`：要求拦截时 `LEAD_PRIVACY` 和以外壳目录打头的 `PATH` 原样带进新窗口；
开窗口失败时叫醒的那一行不带环境的值；同一处已有同名的标签页时不再叠开一个。

拦截目录经 `roles.SHIM_DIR` 注入（临时目录里的一份拷贝，`gh`、`git` 拷自检出里的 `skills/lead/scripts/shim/`）。
接力对象是真的 `relay.Relay`，不换它的方法；它经底座起的 herdr 是 #55 的假 herdr，断言对着假 herdr 的结果写。

文件后半是 #45：合入时转记工人交活留言里的 `测试问题：` 行，以及评审打回分类认到第 6 类。
"""

import argparse
import contextlib
import dataclasses
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import fake_github, fake_hc, fake_herdr, run

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"

sys.path.insert(0, str(SCRIPTS))
import relay  # noqa: E402
from orc.base import terminal  # noqa: E402

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# 项目的 dispatch.json 里除了 privacy 还有别的设置，照真的样子写两项。
DISPATCH_SETTINGS = {"privacy": "required", "required_checks": ["test", "drive"], "skippable_checks": ["lead-slow"]}

# 假账号池（#284 软刹车用例让真的 roles.py 一路派通）：`pick` 发一个 Claude 账号，别的子命令什么都不做。
FAKE_POOL = r"""
import sys
if sys.argv[1:2] == ["pick"]:
    print("agent=claude account=2 model=claude-haiku-5-5 env=none "
          "args='--model claude-haiku-5-5 --permission-mode auto' lock=held-2")
"""


def names_file(name):
    """报错里出现了这个文件名（整词：前后不是字母、数字、下划线）。"""
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")


class WorkerTabTest(unittest.TestCase):
    """接力给工人开窗口（`Relay.open_tab` 和 `_create_worker_tab`）：经 #55 的假 herdr 看结果（#154）。

    一处 `w1`（名字 `proj`）里已有一个在干活的工人，另一处 `w2` 里有别的项目的工人；接力的窗口只开在 `w1`。
    失败信息会进公开的检查日志：比 `PATH`、新窗口环境、叫醒的话的断言先算成真假或个数，配固定的说明文字。
    """

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(run.clear_fakes)
        self.made = 0
        self.repo = self.tmp / "storefront"
        other = self.tmp / "other"
        for directory in (self.repo, other):
            directory.mkdir(parents=True)

        self.herdr = fake_herdr.new_world(self.tmp / "herdr" / "herdr-state.json")
        fake_herdr.add_workspace(self.herdr, "w1", label="proj", cwd=self.repo)
        fake_herdr.add_workspace(self.herdr, "w2", label="other", cwd=other)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label="orc-x7")
        fake_herdr.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.repo)
        fake_herdr.add_agent(self.herdr, "w1:p1", name="orc-x7", kind="claude", status="working")
        fake_herdr.add_tab(self.herdr, "w2:t1", ws="w2", label="other-x3")
        fake_herdr.add_pane(self.herdr, "w2:p1", tab="w2:t1", cwd=other)
        fake_herdr.add_agent(self.herdr, "w2:p1", name="other-x3", kind="codex", status="idle")
        fake_herdr.install_fake_herdr(self.herdr)

        # 环境里和本机有关的都拿掉：已装的外壳目录、LEAD_*（含 LEAD_PRIVACY）、HERDR_*、钩子带进来的 GIT_*。
        # PATH 换成 run 给子进程的那一串：接力按名字找 herdr，找到的必须是假的。
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith(("LEAD_", "HERDR_"))}
        env.update(run.fake_env())
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # 测试进程自己的 PATH，拆成一项一项（里面没有外壳目录）。
        self.test_path = os.environ["PATH"].split(os.pathsep)
        # 关标签页前清理脚本要读本机进程表：换成空表，不依赖本机的 ps，也不碰本机的进程。
        table = mock.patch.object(relay.lead_cleanup, "get_process_table", return_value={})
        table.start()
        self.addCleanup(table.stop)

    # ---- 摆东西

    def shim(self, drop=()):
        """临时目录里的一份拦截目录，`gh`、`git` 拷自检出；drop 里的不拷。"""
        self.made += 1
        directory = self.tmp / f"copy{self.made}" / "scripts" / "shim"
        directory.mkdir(parents=True)
        for name in ("gh", "git"):
            if name not in drop:
                shutil.copy2(SHIM / name, directory / name)
                (directory / name).chmod(0o755)
        return directory

    def use_shim(self, shim):
        """本条用例余下的部分，派工脚本认的外壳目录是 `shim`。"""
        patcher = mock.patch.object(relay.lead_roles, "SHIM_DIR", shim)
        patcher.start()
        self.addCleanup(patcher.stop)

    def relay_for_issue(self, issue, settings=DISPATCH_SETTINGS):
        """一个刚起步的接力：协调目录、仓库、工作树都在临时目录里，认的那一处是 `w1`。不换任何方法。"""
        self.made += 1
        base = self.tmp / f"relay{self.made}"
        repo = base / "storefront"
        coord = base / "coord"
        worktrees = base / "worktrees"
        for directory in (repo, coord, worktrees / f"orc-x{issue}"):
            directory.mkdir(parents=True)
        (coord / "dispatch.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")
        args = argparse.Namespace(
            issue=issue, prefix="orc", repo=repo, target="dev", worktree_root=worktrees, risk="high",
            impl_agent="", impl_account="", impl_model="", impl_effort="", pin=None, pick=None,
            start="test-writer", max_rounds=2, coord_dir=coord, workspace="w1", poll_interval=10.0,
            dispatch_max_retries=12,
        )
        return relay.Relay(args), coord, worktrees / f"orc-x{issue}"

    def guarded_path(self, shim):
        """要求拦截时新窗口该收到的 PATH：外壳目录，加测试进程的 PATH 去掉外壳目录以后的整串。"""
        return os.pathsep.join([str(shim), *[entry for entry in self.test_path if entry != str(shim)]])

    # ---- 调接力

    @staticmethod
    def attempt(call, *args):
        """调接力的方法：返回 (返回值, 退出时的 SystemExit 或 None, 标准输出)。"""
        printed = io.StringIO()
        result = stopped = None
        with contextlib.redirect_stdout(printed):
            try:
                result = call(*args)
            except SystemExit as error:
                stopped = error
        return result, stopped, printed.getvalue()

    # ---- 读假 herdr

    def tab_ids(self):
        return {tab["tab_id"] for tab in fake_herdr.tabs(self.herdr)}

    def panes_of(self, tab_id):
        world = fake_herdr.load(self.herdr)["machines"][""]
        return [pane for pane, entry in world["panes"].items() if entry["tab"] == tab_id]

    def only_new_tab(self, before):
        """比 before 多出来的唯一一个标签页和它唯一的窗格：(标签页, 窗格编号)。"""
        added = [tab for tab in fake_herdr.tabs(self.herdr) if tab["tab_id"] not in before]
        self.assertEqual(len(added), 1, f"应当恰好多出一个标签页，多出了 {len(added)} 个")
        tab = added[0]
        self.assertIn(tab["tab_id"], {t["tab_id"] for t in fake_herdr.tabs(self.herdr, ws="w1")},
                      "新标签页不在接力认的那一处 w1")
        panes = self.panes_of(tab["tab_id"])
        self.assertEqual(len(panes), 1, f"新标签页里应当恰好一个窗格，有 {len(panes)} 个")
        return tab, panes[0]

    def closed_tabs(self):
        return [record["tab"] for record in fake_herdr.closed(self.herdr) if record["what"] == "tab"]

    def woke(self, printed):
        return [line for line in printed.splitlines() if line.startswith("wake: error")]

    # ---- 改写的三条（今天绿、改完也绿）

    def test_worker_tab_is_not_opened_when_a_shim_file_is_missing(self):
        """拦截目录缺文件时不开窗口，叫醒领队；拦截目录完整时窗口带着拦截环境开在 w1。"""
        for issue, name in ((7, "gh"), (8, "git")):
            with self.subTest(拦截目录=f"缺 {name}"):
                runner, coord, worktree = self.relay_for_issue(issue)
                shim = self.shim(drop=(name,))
                before = self.tab_ids()
                with mock.patch.object(relay.lead_roles, "SHIM_DIR", shim):
                    _, stopped, printed = self.attempt(runner.open_tab, f"orc-t{issue}", worktree)
                shown = printed.replace(str(shim), "<拦截目录>")
                self.assertEqual(self.tab_ids(), before, f"缺 {name}：拦截目录不起作用，工人的窗口不许开")
                self.assertIsNotNone(stopped, f"缺 {name}：接力要停下来叫醒领队")
                self.assertNotIn(stopped.code, (0, None))
                woke = self.woke(shown)
                self.assertEqual(len(woke), 1, f"要恰好一行 wake: error；输出：{shown!r}")
                self.assertRegex(woke[0], names_file(name), f"叫醒的话里要有文件名 {name}")
                state = json.loads((coord / f"relay-{issue}.json").read_text(encoding="utf-8"))
                self.assertEqual(state.get("step"), "woken")

        with self.subTest(拦截目录="完整"):
            runner, _coord, worktree = self.relay_for_issue(9)
            shim = self.shim()
            # 测试进程的 PATH 里已经夹着一份外壳目录（工人窗口里再起接力就是这样）：新窗口里它只能出现一次。
            already = os.pathsep.join([self.test_path[0], str(shim), *self.test_path[1:]])
            expected = os.pathsep.join([str(shim), *self.test_path])
            before = self.tab_ids()
            with mock.patch.dict(os.environ, {"PATH": already}), \
                    mock.patch.object(relay.lead_roles, "SHIM_DIR", shim):
                _, stopped, _printed = self.attempt(runner.open_tab, "orc-t9", worktree)
            self.assertIsNone(stopped, "拦截目录完整时接力不该停下")
            tab, pane = self.only_new_tab(before)
            self.assertEqual((tab["label"], tab["cwd"]), ("orc-t9", str(worktree)))
            env = fake_herdr.env_of(self.herdr, pane)
            self.assertEqual(list(env), ["LEAD_PRIVACY", "PATH"], "新窗口的环境只能是 LEAD_PRIVACY、PATH 两项")
            self.assertEqual(env["LEAD_PRIVACY"], "required")
            self.assertTrue(env["PATH"] == expected,
                            "新窗口的 PATH 不是外壳目录加测试进程 PATH 去掉外壳目录以后的整串")
            self.assertEqual(env["PATH"].split(os.pathsep).count(str(shim)), 1, "外壳目录在新窗口的 PATH 里不止一次")

    def test_off_opens_without_guard(self):
        """项目不要求拦截（`dispatch.json` 是 `{}`）：新窗口照开，不带 LEAD_PRIVACY，也不带 PATH。"""
        runner, _coord, worktree = self.relay_for_issue(8, settings={})
        before = self.tab_ids()
        _, stopped, _printed = self.attempt(runner.open_tab, "orc-f8", worktree)
        self.assertIsNone(stopped, "不要求拦截时接力不该停下")
        _tab, pane = self.only_new_tab(before)
        env = fake_herdr.env_of(self.herdr, pane)
        self.assertFalse("LEAD_PRIVACY" in env, "不要求拦截时新窗口的环境里有 LEAD_PRIVACY")
        self.assertFalse("PATH" in env, "不要求拦截时新窗口的环境里有 PATH")

    # ---- 今天红

    def test_open_tab_returns_terminal(self):
        """`open_tab` 返回底座的终端信息：`ref` 是新窗口的窗格，`group` 是新标签页。"""
        runner, _coord, worktree = self.relay_for_issue(8)
        self.use_shim(self.shim())
        before = self.tab_ids()
        info, stopped, _printed = self.attempt(runner.open_tab, "orc-f8", worktree)
        self.assertIsNone(stopped, "拦截目录完整时接力不该停下")
        tab, pane = self.only_new_tab(before)
        # 不用 assertIsInstance：它的失败信息会把返回值整个打出来，今天的返回值里有 --env PATH=<整串>。
        self.assertTrue(isinstance(info, terminal.TermInfo), "open_tab 要返回底座的 TermInfo")
        self.assertEqual(info.ref, pane)
        self.assertEqual(info.group, tab["tab_id"])

    def test_create_worker_tab_gives_tab_id(self):
        """`_create_worker_tab` 返回的标签页编号不空，就是假 herdr 里新开的那个标签页。"""
        runner, _coord, worktree = self.relay_for_issue(8)
        self.use_shim(self.shim())
        before = self.tab_ids()
        made, stopped, _printed = self.attempt(runner._create_worker_tab, "orc-f8", worktree)
        self.assertIsNone(stopped, "拦截目录完整时接力不该停下")
        tab, pane = self.only_new_tab(before)
        pane_id, tab_id = made
        self.assertNotEqual(tab_id, "", "开窗口拿到的标签页编号是空的")
        self.assertEqual(tab_id, tab["tab_id"])
        self.assertEqual(pane_id, pane)

    def test_unstarted_tab_is_closed(self):
        """派工报 agent_not_ready 时，`close_unstarted_tab` 用开窗口拿到的编号收走刚开的标签页，别的标签页不动。"""
        runner, _coord, worktree = self.relay_for_issue(8)
        self.use_shim(self.shim())
        before = self.tab_ids()
        made, stopped, _printed = self.attempt(runner._create_worker_tab, "orc-f8", worktree)
        self.assertIsNone(stopped, "拦截目录完整时接力不该停下")
        tab, _pane = self.only_new_tab(before)
        _pane_id, tab_id = made
        runner.close_unstarted_tab(tab_id, "agent_not_ready")
        self.assertIn(tab["tab_id"], self.closed_tabs(), "刚开的标签页没有被收走")
        self.assertEqual(self.tab_ids(), before, "收走以后应当只剩开窗口以前就有的标签页")

    def test_same_name_refused(self):
        """w1 里已有一个叫 orc-t9、上面没有 AI 的标签页：不再开同名的，叫醒领队，报错里说名字已有。"""
        fake_herdr.add_tab(self.herdr, "w1:t5", ws="w1", label="orc-t9")
        fake_herdr.add_pane(self.herdr, "w1:p5", tab="w1:t5", cwd=self.repo)
        runner, coord, worktree = self.relay_for_issue(9)
        self.use_shim(self.shim())
        before = self.tab_ids()
        _, stopped, printed = self.attempt(runner._create_worker_tab, "orc-t9", worktree)
        self.assertEqual(len(self.tab_ids()), len(before), "同名的标签页已在，不许再开一个同名的")
        self.assertIsNotNone(stopped, "名字重了要停下来叫醒领队")
        self.assertNotIn(stopped.code, (0, None))
        woke = self.woke(printed)
        self.assertEqual(len(woke), 1, f"要恰好一行 wake: error，有 {len(woke)} 行")
        self.assertTrue(woke[0].startswith("wake: error tab _create_worker_tab: herdr tab create failed: "),
                        "叫醒的那一行开头不是 tab _create_worker_tab: herdr tab create failed:")
        self.assertIn("already exists", woke[0])
        state = json.loads((coord / "relay-9.json").read_text(encoding="utf-8"))
        self.assertEqual(state.get("step"), "woken")

    def test_failure_does_not_echo_env(self):
        """herdr 开窗口失败、报错里回显了 `--env PATH=<整串>`：叫醒的话和接力日志里都没有这串，也没有外壳目录。"""
        runner, _coord, worktree = self.relay_for_issue(8)
        shim = self.shim()
        self.use_shim(shim)
        full_path = self.guarded_path(shim)
        echoed = (f"tab create --workspace w1 --cwd {worktree} --label orc-f8 --no-focus "
                  f"--env LEAD_PRIVACY=required --env PATH={full_path}")
        stderr = json.dumps({"error": {"code": "invalid_request", "message": echoed}, "id": "cli:tab:create"})
        fake_herdr.add_failure(self.herdr, command="tab create", stderr=stderr + "\n", exit=1)
        before = self.tab_ids()
        _, stopped, printed = self.attempt(runner._create_worker_tab, "orc-f8", worktree)
        self.assertEqual(self.tab_ids(), before, "开窗口失败了，不该多出标签页")
        self.assertIsNotNone(stopped, "开窗口失败要停下来叫醒领队")
        woke = self.woke(printed)
        self.assertEqual(len(woke), 1, f"要恰好一行 wake: error，有 {len(woke)} 行")
        line = woke[0]
        self.assertTrue(line.startswith("wake: error tab _create_worker_tab: herdr tab create failed: "),
                        "叫醒的那一行开头不是 tab _create_worker_tab: herdr tab create failed:")
        self.assertFalse(full_path in line, "叫醒的话里带了新窗口 PATH 的整串")
        self.assertFalse(str(shim) in line, "叫醒的话里带了外壳目录的路径")
        self.assertTrue("<env>" in line, "叫醒的话里没有把环境的值换成 <env>")
        log = runner.log_file.read_text(encoding="utf-8")
        self.assertFalse(full_path in log, "接力日志里带了新窗口 PATH 的整串")
        self.assertFalse(str(shim) in log, "接力日志里带了外壳目录的路径")

    def test_open_tab_log_has_no_env(self):
        """开窗口成功时接力日志记一行 `opened tab <名字> pane=<窗格> tab=<标签页>`，不写环境的值。"""
        runner, _coord, worktree = self.relay_for_issue(8)
        shim = self.shim()
        self.use_shim(shim)
        before = self.tab_ids()
        _, stopped, _printed = self.attempt(runner.open_tab, "orc-f8", worktree)
        self.assertIsNone(stopped, "拦截目录完整时接力不该停下")
        tab, pane = self.only_new_tab(before)
        log = runner.log_file.read_text(encoding="utf-8")
        self.assertFalse(self.guarded_path(shim) in log, "接力日志里带了新窗口 PATH 的整串")
        self.assertFalse(str(shim) in log, "接力日志里带了外壳目录的路径")
        opened = [line for line in log.splitlines() if f"opened tab orc-f8 pane={pane} tab={tab['tab_id']}" in line]
        self.assertEqual(len(opened), 1, f"接力日志里 opened tab orc-f8 那一行应当恰好一行，有 {len(opened)} 行")


# ---- #45：合入时把工人交活留言里的「测试问题：」行转记进统计 ----

STATS_FILE = "review-stats.jsonl"
SHA_IMPL = "3f1c9a7be0d24e6a8c5b1f0e9d7a6c4b2e1f0a98"
SHA_FIX = "a81e2c3d4b5f60718293a4b5c6d7e8f901a2b3c4"
SHA_MERGED = "0c9d8e7f6a5b4c3d2e1f0a9b8c7d6e5f4a3b2c1d"


def worker_comment(cid, created, sha, *defect_lines):
    """一条工人交活留言：首行 DONE <sha>，正文几行说明，末尾是若干 `测试问题：` 行。"""
    body = "\n".join([f"DONE {sha}", "", "改动：按工单改了统计和接力。", "检查：相关单测通过。", *defect_lines])
    return {"id": cid, "author": {"login": "worker-bot"}, "createdAt": created, "body": body}


class TestDefectRelayTest(unittest.TestCase):
    """接力合入时（`finish_merged`，`relay.py:4087` 记交付统计的同一处）读这张单上工人交活留言里的
    `测试问题：` 行，逐行交给 `stats.py record-test-defect`，在统计里追加 `kind` 为 `test-defect` 的记录。

    接力对象是真的 `relay.Relay`；它跑命令的 `run_cmd` 和 `gh` 换成桩：`gh` 读留言时回桩出的留言，`stats.py`
    照真的跑（`LEAD_STATE_DIR` 指到临时目录），别的命令一律回成功。只断言统计文件里的记录和接力日志。
    """

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-defect-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state_dir = self.tmp / "state"
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith("LEAD_") and not key.startswith("HERDR_")}
        env["PATH"] = os.pathsep.join(["/usr/local/bin", "/usr/bin", "/bin"])
        env["LEAD_STATE_DIR"] = str(self.state_dir)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def relay_with_comments(self, issue, comments):
        base = self.tmp / f"relay{issue}"
        repo = base / "storefront"
        coord = base / "coord"
        worktrees = base / "worktrees"
        for directory in (repo, coord, worktrees):
            directory.mkdir(parents=True)
        # 没有 required_checks：合入后不等主干检查。
        (coord / "dispatch.json").write_text(json.dumps({"privacy": "required"}), encoding="utf-8")
        args = argparse.Namespace(
            issue=issue, prefix="orc", repo=repo, target="dev", worktree_root=worktrees, risk="normal",
            impl_agent="", impl_account="", impl_model="", impl_effort="", pin=None, pick=None,
            start="test-writer", max_rounds=2, coord_dir=coord, workspace="w1", poll_interval=10.0,
            dispatch_max_retries=12,
        )
        runner = relay.Relay(args)
        issue_view = {"comments": comments, "state": "CLOSED"}

        def run_cmd(cmd, *_args, **_kwargs):
            cmd = [str(part) for part in cmd]
            if len(cmd) > 1 and Path(cmd[1]).name == "stats.py":
                return subprocess.run(cmd, capture_output=True, text=True, timeout=60, cwd=str(self.tmp))
            if cmd and cmd[0] == "gh":
                if cmd[1:3] == ["issue", "view"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(issue_view), "")
                if cmd[1] == "api" and any("comments" in part for part in cmd):
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(comments), "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        runner.run_cmd = run_cmd
        runner.gh = lambda args, **_kwargs: run_cmd(["gh", *args])
        return runner

    def merge(self, runner, pr):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            with self.assertRaises(SystemExit) as stopped:
                runner.finish_merged(pr, SHA_MERGED)
        self.assertIn(stopped.exception.code, (0, None), printed.getvalue())

    def records(self, kind):
        path = self.state_dir / STATS_FILE
        if not path.is_file():
            return []
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row for row in rows if row.get("kind") == kind]

    def assert_defect(self, record, issue, path, kind, cause):
        values = {str(value) for value in record.values()}
        self.assertEqual(record.get("project"), "orc", record)
        self.assertEqual(record.get("issue"), issue, record)
        for wanted in (path, kind, cause):
            self.assertIn(wanted, values, record)
        self.assertTrue(str(record.get("timestamp") or ""), f"记录要带时间：{record}")

    def test_merge_records_each_valid_line_once(self):
        """验收：两条工人交活留言、共三行 `测试问题：`、其中一行格式不对：统计里新增两条 `test-defect`；
        格式不对的那行接力日志里记一行；同一接力再走一次合入记录，不重复记。"""
        comments = [
            worker_comment("IC_1", "2026-11-30T08:00:00Z", SHA_IMPL,
                           "测试问题：tests/test_board_rows.py 漏报 第4条",
                           "测试问题：tests/lead/test_lead_wake.py 不稳 没管到"),
            {"id": "IC_2", "author": {"login": "review-bot"}, "createdAt": "2026-11-30T09:00:00Z",
             "body": f"REVIEW FAIL {SHA_IMPL}\n\n类别 6：改坏判定后没有测试变红。"},
            worker_comment("IC_3", "2026-11-30T10:00:00Z", SHA_FIX,
                           "测试问题：tests/test_relay_merge_zz.py 偶尔 第7条"),
        ]
        runner = self.relay_with_comments(45, comments)
        log_before = runner.log_file.read_text(encoding="utf-8") if runner.log_file.is_file() else ""
        self.merge(runner, 412)

        defects = self.records("test-defect")
        self.assertEqual(len(defects), 2, defects)
        by_path = {next(v for v in map(str, r.values()) if v.startswith("tests/")): r for r in defects}
        self.assertEqual(sorted(by_path), ["tests/lead/test_lead_wake.py", "tests/test_board_rows.py"])
        self.assert_defect(by_path["tests/test_board_rows.py"], 45, "tests/test_board_rows.py", "漏报", "第4条")
        self.assert_defect(by_path["tests/lead/test_lead_wake.py"], 45, "tests/lead/test_lead_wake.py", "不稳", "没管到")
        self.assertEqual(len(self.records("delivery")), 1)

        log_new = runner.log_file.read_text(encoding="utf-8")[len(log_before):]
        bad = [line for line in log_new.splitlines() if "tests/test_relay_merge_zz.py" in line]
        self.assertTrue(bad, f"格式不对的那行要在接力日志里记一行：\n{log_new}")

        self.merge(runner, 412)
        self.assertEqual(len(self.records("test-defect")), 2, "再走一次合入记录不许重复记")
        self.assertEqual(len(self.records("delivery")), 1)

    def test_same_line_in_two_comments_is_recorded_once(self):
        """要做的事 2：同一单同一行只记一次（两轮交活留言里重复写了同一行）。"""
        line = "测试问题：tests/test_board_rows.py 误报 第1条"
        comments = [
            worker_comment("IC_5", "2026-12-01T08:00:00Z", SHA_IMPL, line),
            worker_comment("IC_6", "2026-12-01T10:00:00Z", SHA_FIX, line,
                           "测试问题：tests/test_wake_poll.py 漏报 第9条"),
        ]
        self.merge(self.relay_with_comments(46, comments), 413)
        defects = self.records("test-defect")
        self.assertEqual(len(defects), 2, defects)
        paths = sorted(next(v for v in map(str, r.values()) if v.startswith("tests/")) for r in defects)
        self.assertEqual(paths, ["tests/test_board_rows.py", "tests/test_wake_poll.py"])

    def test_merge_without_defect_lines_records_nothing(self):
        """保持：留言里没有 `测试问题：` 行时不记 `test-defect`，交付统计照记一条。"""
        comments = [worker_comment("IC_7", "2026-12-02T08:00:00Z", SHA_IMPL)]
        self.merge(self.relay_with_comments(47, comments), 414)
        self.assertEqual(self.records("test-defect"), [])
        self.assertEqual(len(self.records("delivery")), 1)


class FailCategoryParseTest(unittest.TestCase):
    def test_parse_review_fail_categories(self):
        """验收：`parse_review_fail_categories` 认 `类别 6：`，仍不认 `类别 0`、`类别 7`；
        原来 1 到 5 的解析结果不变（表驱动，标「保持」的今天就通过）。"""
        cases = (
            ("类别 6（新）", "REVIEW FAIL abc1234\n\n类别 6：改坏实现后没有测试变红", ["6"]),
            ("列表里的类别 6（新）", "REVIEW FAIL abc1234\n- 类别 6：测试该报没报\n2. 类别 1：验收第二条", ["1", "6"]),
            ("6 和 1 到 5 混在一起（新）", "类别 6：a\n类别 3：b\n类别 6：c\n类别 5：d", ["3", "5", "6"]),
            ("类别 1（保持）", "类别 1：验收第一条没做", ["1"]),
            ("类别 2 半角冒号（保持）", "* 类别 2: 清单外改动没列", ["2"]),
            ("类别 3 4 5（保持）", "类别 5：泄露\n类别 3：检查失败\n• 类别 4 回归", ["3", "4", "5"]),
            ("类别 0（保持不认）", "类别 0：不存在的类", []),
            ("类别 7（不认）", "类别 7：不存在的类", []),
            ("类别 6 不在行首（保持不认）", "这一条不算 类别 6：说明", []),
            ("类别 16（不认）", "类别 16：两位数", []),
        )
        for name, body, expected in cases:
            with self.subTest(情形=name):
                self.assertEqual(relay.parse_review_fail_categories(body), expected)


class RelayReadsTest(unittest.TestCase):
    """接力只读 herdr 与当前工作区查找改调底座终端口子（#153）。"""

    maxDiff = None
    SCREEN_LINE = "fixed screen line for orc-x7"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-reads-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(run.clear_fakes)

        self.repo = self.tmp / "storefront"
        self.coord = self.tmp / "coord"
        self.worktrees = self.tmp / "worktrees"
        self.other = self.tmp / "other"
        for directory in (self.repo, self.coord, self.worktrees / "orc-x7", self.other):
            directory.mkdir(parents=True)
        (self.coord / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")

        self.herdr = fake_herdr.new_world(self.tmp / "herdr" / "herdr-state.json")
        fake_herdr.add_workspace(self.herdr, "w1", label="proj", cwd=self.repo)
        fake_herdr.add_workspace(self.herdr, "w2", label="other", cwd=self.other)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label="orc-x7")
        fake_herdr.add_pane(
            self.herdr,
            "w1:p1",
            tab="w1:t1",
            cwd=self.worktrees / "orc-x7",
            screen=self.SCREEN_LINE,
        )
        fake_herdr.add_agent(
            self.herdr,
            "w1:p1",
            name="orc-x7",
            kind="claude",
            status="working",
            completion_seq=3,
        )
        fake_herdr.add_tab(self.herdr, "w1:t2", ws="w1", label="orc-r7")
        fake_herdr.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.repo)
        fake_herdr.add_tab(self.herdr, "w2:t1", ws="w2", label="orc-t7")
        fake_herdr.add_pane(self.herdr, "w2:p1", tab="w2:t1", cwd=self.other)
        fake_herdr.add_agent(self.herdr, "w2:p1", name="orc-f7", kind="codex", status="idle")
        fake_herdr.install_fake_herdr(self.herdr)

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in GIT_HOOK_VARS and not key.startswith(("HERDR_", "LEAD_"))
        }
        env.update(run.fake_env())
        env["HERDR_WORKSPACE_ID"] = "w1"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.runner = self._make_relay(workspace=None)

    def _make_relay(self, *, workspace=None, coord=None):
        args = argparse.Namespace(
            issue=7,
            prefix="orc",
            repo=self.repo,
            target="dev",
            worktree_root=self.worktrees,
            risk="normal",
            impl_agent="",
            impl_account="",
            impl_model="",
            impl_effort="",
            pin=None,
            pick=None,
            start="implement",
            max_rounds=2,
            coord_dir=coord or self.coord,
            workspace=workspace,
            poll_interval=10.0,
            dispatch_max_retries=12,
        )
        runner = relay.Relay(args)
        now = [1000.0]
        sleeps = [0]

        def fake_clock():
            return now[0]

        def fake_sleep(seconds):
            sleeps[0] += 1
            if sleeps[0] > 500:
                raise AssertionError(f"fake_sleep exceeded 500 calls (last={seconds})")
            now[0] += max(0.0, float(seconds))

        runner.clock = fake_clock
        runner.sleep = fake_sleep
        return runner

    def test_workspace_from_place(self):
        self.assertEqual(self.runner.workspace, "w1")
        with self.subTest("无环境变量与 seat.json 时退回 default"):
            no_ws_coord = self.tmp / "coord-default"
            no_ws_coord.mkdir()
            with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": ""}):
                os.environ.pop("HERDR_WORKSPACE_ID", None)
                self.assertEqual(self._make_relay(coord=no_ws_coord).workspace, "default")
        with self.subTest("seat.json 覆盖环境变量，--workspace 覆盖 seat.json"):
            seat_coord = self.tmp / "coord-seat"
            seat_coord.mkdir()
            (seat_coord / "seat.json").write_text(json.dumps({"workspace_id": "w2"}), encoding="utf-8")
            self.assertEqual(self._make_relay(coord=seat_coord).workspace, "w2")
            self.assertEqual(self._make_relay(workspace="w9", coord=seat_coord).workspace, "w9")

    def test_worker_status(self):
        self.assertEqual(self.runner.worker_status("orc-x7"), (True, "working", 3))
        self.assertEqual(self.runner.worker_status("orc-missing"), (False, "", None))
        with self.subTest("herdr 不可用时返回停用三元组"):
            fake_herdr.set_down(self.herdr, True)
            self.addCleanup(fake_herdr.set_down, self.herdr, False)
            self.assertEqual(self.runner.worker_status("orc-x7"), (False, "", None))

    def test_worker_kind(self):
        self.assertEqual(self.runner.worker_agent_kind("orc-f7"), "codex")
        self.assertEqual(self.runner.worker_agent_kind("orc-missing"), "")

    def test_resolve_pane(self):
        self.assertEqual(self.runner.resolve_worker_pane("implement", "orc-missing"), (None, "orc-missing"))
        self.assertEqual(self.runner.resolve_worker_pane("implement", "orc-x7"), ("w1:p1", "w1:p1"))
        self.assertEqual(self.runner.state["workers"]["implement"]["pane"], "w1:p1")
        saved = json.loads(self.runner.state_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["workers"]["implement"]["pane"], "w1:p1")
        self.assertEqual(self.runner.resolve_worker_pane("implement", "orc-missing"), ("w1:p1", "w1:p1"))

    def test_screen(self):
        by_pane = self.runner.get_pane_content(pane_id="w1:p1")
        by_name = self.runner.get_pane_content(name="orc-x7")
        self.assertIn(self.SCREEN_LINE, by_pane)
        self.assertIn(self.SCREEN_LINE, by_name)
        log_text = self.runner.log_file.read_text(encoding="utf-8")
        self.assertNotIn(self.SCREEN_LINE, log_text)
        self.assertIn("bytes", log_text)
        self.assertIn("lines", log_text)
        with self.subTest("目标不存在时返回空串"):
            self.assertEqual(self.runner.get_pane_content(pane_id="w1:p999"), "")
            self.assertEqual(self.runner.get_pane_content(name="orc-missing"), "")

    def test_tab_of_worker(self):
        self.assertEqual(self.runner.worker_tab_id("orc-x7"), "w1:t1")
        self.assertEqual(self.runner.worker_tab_id("orc-r7"), "w1:t2")
        self.assertIsNone(self.runner.worker_tab_id("orc-f7"))
        self.assertIsNone(self.runner.worker_tab_id("orc-t7"))

    def test_worker_tab_id_recorded_tab_must_exist_in_workspace(self):
        with self.subTest("第 1 步记录的标签页仍在当前工作区时直接返回"):
            self.runner.state["workers"] = {"review": {"name": "orc-r7", "tab_id": "w1:t2"}}
            self.assertEqual(self.runner.worker_tab_id("orc-r7"), "w1:t2")
        with self.subTest("第 1 步记录了已不存在的标签页编号时不直接返回它"):
            self.runner.state["workers"] = {"implement": {"name": "orc-ghost", "tab_id": "w1:t999"}}
            self.assertIsNone(self.runner.worker_tab_id("orc-ghost"))
        with self.subTest("第 1 步记录了别处工作区的标签页编号时不返回"):
            self.runner.state["workers"] = {"fixer": {"name": "orc-t7", "tab_id": "w2:t1"}}
            self.assertIsNone(self.runner.worker_tab_id("orc-t7"))

    def test_other_claude_stuck(self):
        other_states = {}
        fake_herdr.set_status(self.herdr, "orc-x7", "idle")
        self.assertFalse(self.runner._poll_other_claude_working("orc-r7", None, 1000.0, other_states))
        fake_herdr.set_status(self.herdr, "orc-x7", "working")
        self.assertFalse(self.runner._poll_other_claude_working("orc-r7", None, 1001.0, other_states))
        self.assertTrue(
            self.runner._poll_other_claude_working(
                "orc-r7",
                None,
                1001.0 + relay.QUOTA_WAIT_STUCK_SECONDS,
                other_states,
            )
        )

    def test_probe_agy(self):
        fake_herdr.add_tab(self.herdr, "w1:t3", ws="w1", label="orc-a7")
        fake_herdr.add_pane(self.herdr, "w1:p3", tab="w1:t3", cwd=self.worktrees / "orc-x7")
        fake_herdr.add_agent(self.herdr, "w1:p3", name="orc-a7", kind="agy", status="idle")
        probed = self.runner._probe_pane_agy("w1:p3")
        self.assertIsNotNone(probed)
        self.assertEqual(probed.kind, "agy")
        self.assertEqual(probed.ref, "w1:p3")
        self.assertIsNone(self.runner._probe_pane_agy("w1:p1"))
        with self.subTest("别处工作区的 agy 窗格返回 None"):
            fake_herdr.add_tab(self.herdr, "w2:t2", ws="w2", label="other-agy")
            fake_herdr.add_pane(self.herdr, "w2:p2", tab="w2:t2", cwd=self.other)
            fake_herdr.add_agent(self.herdr, "w2:p2", name="other-agy", kind="agy", status="idle")
            self.assertIsNone(self.runner._probe_pane_agy("w2:p2"))

    def test_term_here_follows_workspace_rename(self):
        runner = self._make_relay(workspace="w1")
        self.assertEqual(runner.worker_tab_id("orc-x7"), "w1:t1")
        # 模拟工作区标签在运行期间被改名，且 w2 改成了旧名字；不应命中缓存的旧名字。
        run.run(["herdr", "workspace", "rename", "w1", "proj-renamed"], cwd=self.repo)
        run.run(["herdr", "workspace", "rename", "w2", "proj"], cwd=self.repo)
        self.assertEqual(runner.worker_tab_id("orc-x7"), "w1:t1")
        self.assertIsNone(runner.worker_tab_id("orc-f7"))

    def test_close_worker_tab_status_skips_other_workspace_and_handles_herdr_down(self):
        self.assertEqual(
            self.runner._close_worker_tab_status("orc-f7", check_active=False, check_dirty=False),
            (False, False),
        )
        self.assertIn("w2:t1", {t["tab_id"] for t in fake_herdr.tabs(self.herdr)})

        fake_herdr.set_down(self.herdr, True)
        self.addCleanup(fake_herdr.set_down, self.herdr, False)
        self.assertEqual(
            self.runner._close_worker_tab_status("orc-x7", check_active=False, check_dirty=False),
            (False, False),
        )
        log_text = self.runner.log_file.read_text(encoding="utf-8")
        self.assertIn("keeping orc-x7 tab: worker status unavailable", log_text)

    def test_close_worker_tab_status_checks_dirty_pane_cwd(self):
        dirty_wt = self.tmp / "dirty-wt"
        dirty_wt.mkdir()
        subprocess.run(["git", "-C", str(dirty_wt), "init", "-q"], check=True)
        (dirty_wt / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

        fake_herdr.add_tab(self.herdr, "w1:t4", ws="w1", label="orc-d7")
        fake_herdr.add_pane(self.herdr, "w1:p4", tab="w1:t4", cwd=dirty_wt)
        fake_herdr.add_agent(
            self.herdr,
            "w1:p4",
            name="orc-d7",
            kind="claude",
            status="idle",
            foreground_cwd=self.repo,
        )
        self.runner.state["workers"] = {"implement": {"name": "orc-d7", "tab_id": "w1:t4"}}

        self.assertEqual(
            self.runner._close_worker_tab_status("orc-d7", check_dirty=True),
            (False, True),
        )
        self.assertIn("w1:t4", {t["tab_id"] for t in fake_herdr.tabs(self.herdr)})
        self.assertIn("uncommitted changes", self.runner.log_file.read_text(encoding="utf-8"))

    def test_close_worker_tab_status_records_claude_session_id(self):
        fake_herdr.set_status(self.herdr, "orc-x7", "idle")
        self.runner.state["workers"] = {"implement": {"name": "orc-x7", "tab_id": "w1:t1"}}

        fake_herdr.add_tab(self.herdr, "w1:t5", ws="w1", label="orc-c7")
        fake_herdr.add_pane(self.herdr, "w1:p5", tab="w1:t5", cwd=self.repo)
        fake_herdr.add_agent(self.herdr, "w1:p5", name="orc-c7", kind="codex", status="idle")
        self.runner.state["workers"]["review"] = {"name": "orc-c7", "tab_id": "w1:t5"}
        self.runner.save_state()

        real_get = terminal.get
        sessions = {"orc-x7": "sess-claude-42", "orc-c7": "sess-codex-99"}

        def get_with_session(target):
            term = real_get(target)
            if term is not None and term.name in sessions:
                return dataclasses.replace(term, session_id=sessions[term.name])
            return term

        with mock.patch.object(terminal, "get", side_effect=get_with_session):
            with self.subTest("claude 工人带非空 session_id 时记下并保存"):
                self.assertEqual(
                    self.runner._close_worker_tab_status("orc-x7", check_active=False, check_dirty=False),
                    (True, False),
                )
                self.assertEqual(self.runner.state["workers"]["implement"].get("session_id"), "sess-claude-42")
                saved = json.loads(self.runner.state_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["workers"]["implement"].get("session_id"), "sess-claude-42")
                self.assertNotIn("w1:t1", {t["tab_id"] for t in fake_herdr.tabs(self.herdr)})

            with self.subTest("非 claude 工人带 session_id 时不记"):
                self.assertEqual(
                    self.runner._close_worker_tab_status("orc-c7", check_active=False, check_dirty=False),
                    (True, False),
                )
                self.assertNotIn("session_id", self.runner.state["workers"]["review"])
                saved = json.loads(self.runner.state_file.read_text(encoding="utf-8"))
                self.assertNotIn("session_id", saved["workers"]["review"])

    def test_reclaim_agy_swap_worker_reads_term_ref_and_pane_cwd(self):
        agy_wt = self.tmp / "agy-wt"
        agy_wt.mkdir()
        subprocess.run(["git", "-C", str(agy_wt), "init", "-q"], check=True)
        fake_herdr.add_tab(self.herdr, "w1:t3", ws="w1", label="orc-a7")
        fake_herdr.add_pane(
            self.herdr,
            "w1:p3",
            tab="w1:t3",
            cwd=agy_wt,
            screen="Do you trust this folder?\n1. Yes, I trust this folder\n",
        )
        fake_herdr.add_agent(self.herdr, "w1:p3", name=None, kind="agy", status="idle")
        self.runner.state["workers"] = {"implement": {"name": "orc-x7", "pane": "w1:p3"}}
        self.assertTrue(self.runner.reclaim_agy_swap_worker("implement", "orc-x7-hop", "w1:p3"))
        self.assertEqual(self.runner.state["workers"]["implement"]["pane"], "w1:p3")
        self.assertEqual(fake_herdr.keys(self.herdr, "orc-x7-hop"), ["enter"])

    def test_handoff_fixer_to_test_writer_checks_workspace(self):
        wt = self.worktrees / "orc-x7"
        self.runner.state["workers"] = {"test-writer": {"name": "orc-x7", "pane": "w1:p1", "tab_id": "w1:t1"}}
        with mock.patch.object(self.runner, "_post_test_writer_handoff_note"):
            name, pane, detail = self.runner.handoff_fixer_to_test_writer(
                test_files=["tests/test_demo.py"],
                old_worker_name="",
                old_role="fixer",
                worktree=wt,
                review_link="https://example.invalid/pr/12",
                curr_round=1,
            )
        self.assertEqual((name, pane, detail), ("orc-x7", "w1:p1", "w1:p1"))
        self.assertEqual(len(fake_herdr.received(self.herdr, "orc-x7")), 1)

        with self.subTest("别处工作区的测试写手不算活着"):
            self.runner.state["workers"] = {"test-writer": {"name": "orc-f7", "pane": "w2:p1"}}
            with mock.patch.object(
                self.runner, "_create_worker_tab", side_effect=RuntimeError("dispatched-fresh")
            ):
                with self.assertRaisesRegex(RuntimeError, "dispatched-fresh"):
                    self.runner.handoff_fixer_to_test_writer(
                        test_files=["tests/test_demo.py"],
                        old_worker_name="",
                        old_role="fixer",
                        worktree=wt,
                        review_link="https://example.invalid/pr/12",
                        curr_round=1,
                        post_note=False,
                    )
            self.assertEqual(fake_herdr.received(self.herdr, "orc-f7"), [])

    def test_prompt_or_dispatch_repair_worker_prompts_live_impl(self):
        wt = self.worktrees / "orc-x7"
        self.runner.state["workers"] = {"implement": {"name": "orc-x7", "pane": "w1:p1", "worktree": str(wt)}}
        role, name, pane, detail = self.runner._prompt_or_dispatch_repair_worker(
            worktree=wt,
            review_link="https://example.invalid/pr/12",
        )
        self.assertEqual((role, name, pane, detail), ("implement", "orc-x7", "w1:p1", "w1:p1"))
        self.assertEqual(len(fake_herdr.received(self.herdr, "orc-x7")), 1)

    def test_step_merge_detects_other_workspace_and_live_merge_main_worker(self):
        head = "a" * 40
        (self.worktrees / "orc-m7").mkdir(parents=True)

        def setup_step_merge(runner):
            runner.state["pr"] = 12
            runner.state["merge_update_done"] = True
            runner.current_pr_head_and_state = lambda pr, rev: (head, "OPEN")
            runner.get_trial_merge_conflicts = lambda target, cur: ["memory/note.md"]
            runner.read_check_rollup = lambda pr: []

            def fake_gh(args, **_kw):
                if "--json" in args and "isDraft" in args:
                    return subprocess.CompletedProcess(["gh", *args], 0, json.dumps({"isDraft": False}), "")
                if "--json" in args and "mergeable" in args:
                    return subprocess.CompletedProcess(["gh", *args], 0, json.dumps({"mergeable": "CONFLICTING"}), "")
                return subprocess.CompletedProcess(["gh", *args], 0, "", "")

            runner.gh = fake_gh

        with self.subTest("合并工人在别处工作区时唤醒"):
            fake_herdr.add_tab(self.herdr, "w2:t2", ws="w2", label="orc-m7")
            fake_herdr.add_pane(self.herdr, "w2:p2", tab="w2:t2", cwd=self.other)
            fake_herdr.add_agent(self.herdr, "w2:p2", name="orc-m7", kind="claude", status="working")
            setup_step_merge(self.runner)

            def fail_handle(reviewed_head, mm_name, mm_pane):
                self.fail(f"别处工作区的合并工人不应接上 handle_merge_main: {mm_name} ({mm_pane})")

            def fail_dispatch(*_args, **_kwargs):
                self.fail("别处工作区的合并工人不应新开 merge-main 窗口")

            self.runner.handle_merge_main = fail_handle
            self.runner.dispatch_worker_new_tab = fail_dispatch
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                with self.assertRaises(SystemExit) as stopped:
                    self.runner.step_merge(head)
            self.assertEqual(stopped.exception.code, 1)
            self.assertIn("wake: no-start", printed.getvalue())

        with self.subTest("合并工人在本工作区干活时直接接上"):
            # 改换新世界让 orc-m7 改放在 w1（同一个名字不能在 w2 和 w1 冲突时被 herdr get 认成两个）
            herdr2 = fake_herdr.new_world(self.tmp / "herdr2" / "herdr-state.json")
            fake_herdr.add_workspace(herdr2, "w1", label="proj", cwd=self.repo)
            fake_herdr.add_tab(herdr2, "w1:t3", ws="w1", label="orc-m7")
            fake_herdr.add_pane(herdr2, "w1:p3", tab="w1:t3", cwd=self.worktrees / "orc-m7")
            fake_herdr.add_agent(herdr2, "w1:p3", name="orc-m7", kind="claude", status="working")
            fake_herdr.install_fake_herdr(herdr2)
            env2 = {
                key: value
                for key, value in os.environ.items()
                if key not in GIT_HOOK_VARS and not key.startswith(("HERDR_", "LEAD_"))
            }
            env2.update(run.fake_env())
            env2["HERDR_WORKSPACE_ID"] = "w1"
            with mock.patch.dict(os.environ, env2, clear=True):
                coord2 = self.tmp / "coord2"
                coord2.mkdir()
                (coord2 / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")
                runner2 = self._make_relay(coord=coord2)
                setup_step_merge(runner2)
                seen = []

                def stop_handle(reviewed_head, mm_name, mm_pane):
                    seen.append((reviewed_head, mm_name, mm_pane))
                    raise RuntimeError("handled-live-mm")

                runner2.handle_merge_main = stop_handle
                with self.assertRaisesRegex(RuntimeError, "handled-live-mm"):
                    runner2.step_merge(head)
            self.assertEqual(seen, [(head, "orc-m7", "w1:p3")])

    def test_heal_prompt_arrives(self):
        self.runner._send_heal_prompt("orc-x7", "继续")
        self.assertEqual(fake_herdr.received(self.herdr, "orc-x7")[-1], "继续")
        log_text = self.runner.log_file.read_text(encoding="utf-8")
        self.assertIn("send orc-x7: 继续", log_text)
        self.assertIn("send orc-x7: ok", log_text)

    def test_send_reports_failure(self):
        self.assertFalse(self.runner._send("orc-z7", "继续"))
        log_text = self.runner.log_file.read_text(encoding="utf-8")
        self.assertIn("send orc-z7: failed", log_text)
        with self.subTest("AI 被权限弹窗拦住时 _send 返回假不抛"):
            fake_herdr.set_status(self.herdr, "orc-x7", "blocked")
            self.assertFalse(self.runner._send("orc-x7", "继续"))

    def test_wait_reports_done(self):
        fake_herdr.set_status(self.herdr, "orc-x7", "done")
        self.runner.poll_interval = 1.0
        status, pane_text = self.runner.wait_worker("orc-x7", "w1:p1")
        self.assertEqual(status, "done")
        self.assertIn(self.SCREEN_LINE, pane_text)
        with self.subTest("blocked 与 idle 状态原样返回"):
            for wanted in ("blocked", "idle"):
                fake_herdr.set_status(self.herdr, "orc-x7", wanted)
                got_status, got_pane = self.runner.wait_worker("orc-x7", "w1:p1")
                self.assertEqual(got_status, wanted)
                self.assertIn(self.SCREEN_LINE, got_pane)

    def test_wait_times_out_while_working(self):
        self.runner.poll_interval = 0.5
        status, pane_text = self.runner.wait_worker("orc-x7", "w1:p1")
        self.assertEqual(status, "working")
        self.assertIn(self.SCREEN_LINE, pane_text)

    def test_wait_gone_worker(self):
        status, pane_text = self.runner.wait_worker("orc-z7", None)
        self.assertEqual(status, "timeout")
        self.assertEqual(pane_text, "")

    def test_leave_working(self):
        fake_herdr.set_status(self.herdr, "orc-x7", "idle")
        self.runner.worker_loop_esc_timeout = 0.5
        status, _elapsed = self.runner.wait_worker_leave_working("orc-x7")
        self.assertEqual(status, "idle")
        with self.subTest("仍在 working 或已不在时返回 working"):
            fake_herdr.set_status(self.herdr, "orc-x7", "working")
            self.assertEqual(self.runner.wait_worker_leave_working("orc-x7")[0], "working")
            self.assertEqual(self.runner.wait_worker_leave_working("orc-z7")[0], "working")

    def test_rename_after_agy_hop(self):
        fake_herdr.add_tab(self.herdr, "w1:t3", ws="w1", label="orc-m7")
        fake_herdr.add_pane(self.herdr, "w1:p3", tab="w1:t3", cwd=self.worktrees / "orc-m7")
        fake_herdr.add_agent(self.herdr, "w1:p3", name="agy-tmp", kind="agy", status="idle")
        self.runner.state["workers"]["merge-main"] = {"name": "orc-m7", "pane": "w1:p3"}
        self.assertTrue(self.runner.reclaim_agy_swap_worker("merge-main", "orc-m7", "w1:p3"))
        self.assertEqual(self.runner.worker_agent_kind("orc-m7"), "agy")
        with self.subTest("改名失败时记错并在宽限期满后返回假"):
            self.assertFalse(self.runner.reclaim_agy_swap_worker("merge-main", "orc-x7", "w1:p3"))
            log_text = self.runner.log_file.read_text(encoding="utf-8")
            self.assertIn("already taken", log_text)

    def test_interrupt_presses_esc(self):
        self.runner._interrupt("orc-x7")
        self.assertEqual(fake_herdr.keys(self.herdr, "orc-x7")[-1], "esc")
        with self.subTest("目标不存在时记日志且不抛"):
            self.runner._interrupt("orc-z7")
            self.assertIn("interrupt orc-z7: failed", self.runner.log_file.read_text(encoding="utf-8"))


class CheckOutcomeTest(unittest.TestCase):
    """#205：conclusion 非空时只按 conclusion 判，不再因 status 仍写着在跑而返回 pending。"""

    def setUp(self):
        self.runner = relay.Relay.__new__(relay.Relay)

    def test_01_in_progress_with_success_conclusion_passes(self):
        cases = (
            ("大写", {"name": "test", "status": "IN_PROGRESS", "conclusion": "SUCCESS"}),
            ("小写", {"name": "test", "status": "in_progress", "conclusion": "success"}),
        )
        for label, check in cases:
            with self.subTest(情形=label):
                self.assertEqual(self.runner._check_outcome(check), ("passed", "test"))

    def test_02_in_progress_with_empty_conclusion_is_pending(self):
        cases = (
            ("空串", {"name": "test", "status": "IN_PROGRESS", "conclusion": ""}, ("pending", "test:IN_PROGRESS")),
            ("None", {"name": "test", "status": "IN_PROGRESS", "conclusion": None}, ("pending", "test:IN_PROGRESS")),
            ("缺字段", {"name": "test", "status": "IN_PROGRESS"}, ("pending", "test:IN_PROGRESS")),
            ("空白串", {"name": "test", "status": "QUEUED", "conclusion": "   "}, ("pending", "test:QUEUED")),
        )
        for label, check, expected in cases:
            with self.subTest(情形=label):
                self.assertEqual(self.runner._check_outcome(check), expected)

    def test_03_in_progress_with_failure_conclusion_fails(self):
        cases = (
            ("FAILURE", {"name": "test", "status": "IN_PROGRESS", "conclusion": "FAILURE"}, ("failed", "test:FAILURE")),
            ("CANCELLED", {"name": "test", "status": "QUEUED", "conclusion": "CANCELLED"}, ("failed", "test:CANCELLED")),
            ("TIMED_OUT", {"name": "test", "status": "IN_PROGRESS", "conclusion": "TIMED_OUT"}, ("failed", "test:TIMED_OUT")),
        )
        for label, check, expected in cases:
            with self.subTest(情形=label):
                self.assertEqual(self.runner._check_outcome(check), expected)

    def test_04_skipped_conclusion_rules(self):
        check = {"name": "lead-slow", "status": "COMPLETED", "conclusion": "SKIPPED"}
        cases = (
            ("required_checks 为 None", None, None, ("passed", "lead-slow")),
            ("required_checks 为空列表", [], [], ("passed", "lead-slow")),
            ("在必需里且不在可跳过里", ["lead-slow"], [], ("failed", "lead-slow:SKIPPED")),
            ("配置了必需项且可跳过为 None", ["test"], None, ("failed", "lead-slow:SKIPPED")),
            ("在可跳过里", ["test"], ["lead-slow"], ("passed", "lead-slow")),
        )
        for label, req, skip, expected in cases:
            with self.subTest(情形=label):
                self.assertEqual(
                    self.runner._check_outcome(check, required_checks=req, skippable_checks=skip),
                    expected,
                )

    def test_05_legacy_state_only(self):
        cases = (
            ("PENDING", {"context": "ci/legacy", "state": "PENDING"}, ("pending", "ci/legacy:PENDING")),
            ("SUCCESS", {"context": "ci/legacy", "state": "SUCCESS"}, ("passed", "ci/legacy")),
            ("ERROR", {"context": "ci/legacy", "state": "ERROR"}, ("failed", "ci/legacy:ERROR")),
            ("失败 state 优先于在跑 status", {"context": "ci/legacy", "status": "IN_PROGRESS", "state": "ERROR"}, ("failed", "ci/legacy:ERROR")),
        )
        for label, check, expected in cases:
            with self.subTest(情形=label):
                self.assertEqual(self.runner._check_outcome(check), expected)

    def test_06_non_dict_input_fails(self):
        for bad in (None, "not-a-dict", 42, ["check"]):
            with self.subTest(输入=bad):
                self.assertEqual(self.runner._check_outcome(bad), ("failed", "unreadable"))

    def test_07_non_empty_conclusions_ignore_status_and_empty_completed_fails(self):
        self.assertEqual(
            self.runner._check_outcome({"name": "test", "status": "IN_PROGRESS", "conclusion": "NEUTRAL"}),
            ("passed", "test"),
        )
        skipped_in_progress = {"name": "lead-slow", "status": "IN_PROGRESS", "conclusion": "SKIPPED"}
        self.assertEqual(
            self.runner._check_outcome(skipped_in_progress, required_checks=[]),
            ("passed", "lead-slow"),
        )
        self.assertEqual(
            self.runner._check_outcome(skipped_in_progress, required_checks=["lead-slow"], skippable_checks=[]),
            ("failed", "lead-slow:SKIPPED"),
        )
        self.assertEqual(
            self.runner._check_outcome({"name": "test", "status": "IN_PROGRESS", "conclusion": "UNKNOWN_NEW"}),
            ("failed", "test:UNKNOWN_NEW"),
        )
        self.assertEqual(
            self.runner._check_outcome({"name": "test", "status": "COMPLETED", "conclusion": "UNKNOWN_NEW"}),
            ("failed", "test:UNKNOWN_NEW"),
        )
        self.assertEqual(
            self.runner._check_outcome({"name": "test", "status": "COMPLETED", "conclusion": ""}),
            ("failed", "test:COMPLETED"),
        )
        self.assertEqual(
            self.runner._check_outcome({}),
            ("failed", "check:unknown"),
        )


class RelayWorkspaceTrimTest(unittest.TestCase):
    """接力认的工作区（`Relay.workspace`）：底座报的当前工作区裁掉两头空白，全空白时退回 seat.json 或 `default`（#210）。

    优先次序不变：`--workspace` 最先，其次协作目录 seat.json 的 `workspace_id`（有且非空），再次底座报的当前工作区，
    兜底 `default`。都不给底座打桩，用 `mock.patch.dict(os.environ, …)` 设好 `HERDR_WORKSPACE_ID`，经真的底座读；
    改动前底座原样交回 `"  w9  "`、`"   "`，接力不裁，所以今天红。构造接力不起 herdr。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-ws-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "storefront"
        self.worktrees = self.tmp / "worktrees"
        for directory in (self.repo, self.worktrees / "orc-x7"):
            directory.mkdir(parents=True)
        self.made = 0
        # 环境里和本机有关的都拿掉：LEAD_*、HERDR_*、钩子带进来的 GIT_*。
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith(("LEAD_", "HERDR_"))}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def coord(self, seat=None):
        """一个新的协作目录；seat 给了就写成 seat.json。"""
        self.made += 1
        coord = self.tmp / f"coord{self.made}"
        coord.mkdir()
        (coord / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")
        if seat is not None:
            (coord / "seat.json").write_text(json.dumps(seat), encoding="utf-8")
        return coord

    def workspace(self, *, coord, flag=None):
        args = argparse.Namespace(
            issue=7, prefix="orc", repo=self.repo, target="dev", worktree_root=self.worktrees, risk="normal",
            impl_agent="", impl_account="", impl_model="", impl_effort="", pin=None, pick=None, start="implement",
            max_rounds=2, coord_dir=coord, workspace=flag, poll_interval=10.0, dispatch_max_retries=12,
        )
        return relay.Relay(args).workspace

    def test_current_workspace_with_spaces_is_trimmed(self):
        """没给 `--workspace`、没有 seat.json，`HERDR_WORKSPACE_ID="  w9  "`：接力认 `w9`。"""
        with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "  w9  "}):
            self.assertEqual(self.workspace(coord=self.coord()), "w9")
        with self.subTest("seat.json 的 workspace_id 是空串：退回当前工作区，也裁成 w9"):
            coord = self.coord(seat={"pane_id": "w2:p1", "workspace_id": ""})
            with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "  w9  "}):
                self.assertEqual(self.workspace(coord=coord), "w9")
        with self.subTest("保持：给了 --workspace w5 就用它，seat.json 和当前工作区都不看"):
            coord = self.coord(seat={"pane_id": "w2:p1", "workspace_id": "w2"})
            with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "  w9  "}):
                self.assertEqual(self.workspace(coord=coord, flag="w5"), "w5")

    def test_blank_current_workspace_falls_back(self):
        """`HERDR_WORKSPACE_ID="   "`：没有 seat.json 时退回 `default`；有 seat.json 时用它的 `workspace_id`。"""
        with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "   "}):
            self.assertEqual(self.workspace(coord=self.coord()), "default")
            with self.subTest("seat.json 记着 w2"):
                self.assertEqual(self.workspace(coord=self.coord(seat={"pane_id": "w2:p1", "workspace_id": "w2"})),
                                 "w2")
            with self.subTest("seat.json 的 workspace_id 是空串：仍退回 default"):
                self.assertEqual(self.workspace(coord=self.coord(seat={"pane_id": "w2:p1", "workspace_id": ""})),
                                 "default")


class RunCmdGuardEnvTest(unittest.TestCase):
    """#212：`Relay.run_cmd` 拆掉 `gh` 限额分支后，别的命令照旧叠上拦截环境、记 `RUN:` 和 `EXIT`。"""

    # 子进程把收到的三样原样打出来。
    PROBE = ("import json, os; print(json.dumps([os.environ.get('LEAD_PRIVACY'), os.environ.get('PROBE_MARK'), "
             "os.environ.get('PATH', '').split(os.pathsep)[0]]))")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-cmd-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith(("LEAD_", "HERDR_"))}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def runner(self):
        repo, worktrees, coord = self.tmp / "storefront", self.tmp / "worktrees", self.tmp / "coord"
        for directory in (repo, worktrees / "orc-x7", coord):
            directory.mkdir(parents=True)
        (coord / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")
        args = argparse.Namespace(
            issue=7, prefix="orc", repo=repo, target="dev", worktree_root=worktrees, risk="normal",
            impl_agent="", impl_account="", impl_model="", impl_effort="", pin=None, pick=None, start="implement",
            max_rounds=2, coord_dir=coord, workspace="w1", poll_interval=10.0, dispatch_max_retries=12,
        )
        return relay.Relay(args)

    def test_non_gh_command_carries_guard_env_and_is_logged(self):
        runner = self.runner()
        logged = []
        runner.log = logged.append
        runner.load_guard_env()
        cases = (("继承当前进程", None, None), ("调用方给了环境", {"PROBE_MARK": "given"}, "given"))
        for label, env, mark in cases:
            with self.subTest(label):
                logged.clear()
                done = runner.run_cmd([sys.executable, "-c", self.PROBE], env=env)
                self.assertEqual(done.returncode, 0, "子进程没有跑成")
                self.assertTrue(json.loads(done.stdout) == ["required", mark, str(SHIM)],
                                "子进程收到的不是调用方环境叠上拦截环境")
                self.assertEqual([line.split()[0] for line in logged], ["RUN:", "EXIT"])


class HcRelayUnitTest(unittest.TestCase):
    """hc 下 Relay 行为（#244）：`Relay.open_tab` 两步不改、`_dispatch_worker_with_tab` 一步派工、`done` 兼容、`reclaim` 遇 `set_alias` unsupported 直恢复。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-hc-relay-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(run.clear_fakes)
        self.repo = self.tmp / "storefront"
        self.coord = self.tmp / "coord"
        self.worktrees = self.tmp / "worktrees"
        for directory in (self.repo, self.coord, self.worktrees / "orc-x7"):
            directory.mkdir(parents=True)
        (self.coord / "dispatch.json").write_text(json.dumps({"privacy": "off"}), encoding="utf-8")

        self.hc = self.tmp / "hc" / "state.json"
        fake_hc.init_state(self.hc)
        fake_hc.add_terminal(
            self.hc,
            str(self.repo),
            tid="t1",
            name="lead-proj",
            template="claude",
            status="idle",
            labels={"orc.project": "proj", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "lead"},
        )
        fake_hc.add_terminal(
            self.hc,
            str(self.worktrees / "orc-x7"),
            tid="t2",
            name="orc-x7",
            template="claude",
            status="idle",
            labels={"orc.project": "proj", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "orc-x7"},
        )
        fake_hc.install_fake_hc(self.hc)

        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith(("LEAD_", "HERDR_"))}
        env.update(run.fake_env())
        env["HC_TERMINAL_ID"] = "t1"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        args = argparse.Namespace(
            issue=7, prefix="orc", repo=self.repo, target="dev", worktree_root=self.worktrees, risk="normal",
            impl_agent="", impl_account="", impl_model="", impl_effort="", pin=None, pick=None,
            start="implement", max_rounds=2, coord_dir=self.coord, workspace=None, poll_interval=1.0,
            dispatch_max_retries=12,
        )
        self.runner = relay.Relay(args)

    def test_open_tab_stays_unmanaged_and_wait_worker_accepts_done_and_finished(self):
        info = self.runner.open_tab("orc-t7", self.worktrees / "orc-x7")
        self.assertTrue(isinstance(info, terminal.TermInfo))
        self.assertNotIn("orc.managed", fake_hc.labels_of(self.hc, info.ref))

        fake_hc.set_status(self.hc, "orc-x7", "done")
        status, _ = self.runner.wait_worker("orc-x7", "t2")
        self.assertEqual(status, "done")

        # 终端 state=finished 时 worker_status 报 alive=False，不再把已退出终端当成活着去发话。
        fake_hc.add_terminal(
            self.hc,
            str(self.repo),
            tid="t9",
            name="orc-f7",
            state="finished",
            labels={"orc.project": "proj", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "orc-f7"},
        )
        self.assertEqual(self.runner.worker_status("orc-f7"), (False, "", None))

    def test_reclaim_agy_swap_worker_recovers_on_unsupported_set_alias(self):
        agy_wt = self.tmp / "agy-wt"
        agy_wt.mkdir()
        subprocess.run(["git", "-C", str(agy_wt), "init", "-q"], check=True)
        tid = fake_hc.add_terminal(
            self.hc,
            str(agy_wt),
            name="orc-x7-hop",
            template="agy",
            status="idle",
            screen="Do you trust this folder?\n1. Yes, I trust this folder\n",
            labels={"orc.project": "proj", "orc.managed": "1", "orc.kind": "agy", "orc.tab_label": "orc-x7-hop"},
        )
        self.runner.state["workers"] = {"implement": {"name": "orc-x7-hop", "pane": tid}}
        self.assertTrue(self.runner.reclaim_agy_swap_worker("implement", "orc-x7-hop", tid))
        self.assertEqual(self.runner.state["workers"]["implement"]["pane"], tid)
        self.assertEqual(fake_hc.keys(self.hc, "orc-x7-hop"), ["enter"])

    def test_hc_backend_dispatches_via_dispatch_worker_new_tab(self):
        self.assertTrue(self.runner._uses_hc_backend())
        wt = self.worktrees / "orc-x7"
        with mock.patch.object(self.runner, "open_tab", side_effect=AssertionError("hc 不应走 open_tab")), \
             mock.patch.object(
                 self.runner,
                 "dispatch_worker_new_tab",
                 return_value={"tab_id": "ws1:orc-t7", "pane": "t5", "name": "orc-t7", "agent": "sonnet"},
             ) as new_tab_mock:
            self.runner.state["workers"] = {"test-writer": {"name": "orc-t7", "session_id": "sid-tw-9"}}
            name, pane, detail = self.runner.handoff_fixer_to_test_writer(
                test_files=["tests/test_demo.py"],
                old_worker_name="",
                old_role="fixer",
                worktree=wt,
                review_link="https://example.invalid/pr/12",
                curr_round=1,
                post_note=False,
            )
        self.assertEqual((name, pane, detail), ("orc-t7", "t5", "t5"))
        new_tab_mock.assert_called_once()
        self.assertEqual(new_tab_mock.call_args.kwargs.get("resume_session"), "sid-tw-9")


class RelayMultiRootResolutionTest(unittest.TestCase):
    def test_find_script_and_checkq_wrap_multi_root(self):
        with tempfile.TemporaryDirectory(prefix="relay-multi-root-") as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            agents_pool = home / ".agents" / "skills" / "account-pool" / "scripts" / "pool.py"
            agents_pool.parent.mkdir(parents=True)
            agents_pool.write_text("# agents\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                os.environ.pop("LEAD_POOL_SCRIPT", None)
                os.environ.pop("ORCBOARD_SKILLS_CONFIG", None)
                self.assertEqual(relay.find_script("pool.py"), agents_pool)

            custom_checkq = root / "custom-checkq.py"
            custom_checkq.write_text("# checkq\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"LEAD_CHECKQ": str(custom_checkq)}, clear=False):
                self.assertEqual(
                    relay.checkq_wrap(["echo", "ok"]),
                    [sys.executable, str(custom_checkq), "run", "--priority", "merge", "--", "echo", "ok"],
                )
            with mock.patch.dict(os.environ, {"LEAD_CHECKQ": "off"}, clear=False):
                self.assertEqual(relay.checkq_wrap(["echo", "ok"]), ["echo", "ok"])

            codex_checkq = home / ".codex" / "skills" / "lead" / "scripts" / "checkq.py"
            codex_checkq.parent.mkdir(parents=True)
            codex_checkq.write_text("# codex checkq\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False), \
                    mock.patch.object(relay, "CHECKQ_SCRIPT", root / "missing-checkq.py"):
                os.environ.pop("LEAD_CHECKQ", None)
                wrapped = relay.checkq_wrap(["echo", "ok"])
            self.assertEqual(
                wrapped,
                [sys.executable, str(SCRIPTS / "checkq.py"), "run", "--priority", "merge", "--", "echo", "ok"],
            )

            detached_skill = root / "detached-lead"
            (detached_skill / "scripts").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False), \
                    mock.patch.object(relay, "CHECKQ_SCRIPT", root / "missing-checkq.py"), \
                    mock.patch.object(relay._product, "_infer_repo_dir", return_value=None):
                os.environ.pop("LEAD_CHECKQ", None)
                detached_wrapped = relay.checkq_wrap(["echo", "detached"])
            self.assertEqual(
                detached_wrapped,
                [sys.executable, str(codex_checkq), "run", "--priority", "merge", "--", "echo", "detached"],
            )


class RelayPauseBrakeTest(unittest.TestCase):
    """dispatch-paused.json 在 relay.py 的合入刹车与派工拒发传播（#249），以及默认软刹车只拦新单（#284）。

    #284 起：`paused=true, pause_merge=false`（默认软刹车）只拦新单，接力给已在途的单派或重派
    review、fixer、merge-main、test-writer、implement 照常放行（接力调 `roles.py dispatch` 时带 `--in-flight`），
    窗口不关；`pause_merge=true` 时 merge-main 仍被拦，`step_merge` 在派 merge-main 前就原地等，`step` 一直是
    `merging`，解除后再派。派工经检出里真的 `roles.py`（子进程），外部只换假 herdr、假账号池（`LEAD_POOL_SCRIPT`）。
    """

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-brake-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(run.clear_fakes)

        self.repo = self.tmp / "storefront"
        self.coord = self.tmp / "coord"
        self.worktrees = self.tmp / "worktrees"
        for directory in (self.repo, self.coord, self.worktrees / "orc-x7"):
            directory.mkdir(parents=True)
        (self.coord / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")

        self.herdr = fake_herdr.new_world(self.tmp / "herdr" / "herdr-state.json")
        fake_herdr.add_workspace(self.herdr, "w1", label="proj", cwd=self.repo)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label="orc-x7")
        fake_herdr.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.worktrees / "orc-x7")
        fake_herdr.add_agent(self.herdr, "w1:p1", name="orc-x7", kind="claude", status="working", completion_seq=1)
        fake_herdr.install_fake_herdr(self.herdr)

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in GIT_HOOK_VARS and not key.startswith(("HERDR_", "LEAD_", "HC_"))
        }
        env.update(run.fake_env())
        env["HERDR_WORKSPACE_ID"] = "w1"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        table = mock.patch.object(relay.lead_cleanup, "get_process_table", return_value={})
        table.start()
        self.addCleanup(table.stop)

        self.runner = self._make_runner(issue=7)

    def _make_runner(self, issue: int = 7) -> relay.Relay:
        args = argparse.Namespace(
            issue=issue,
            prefix="orc",
            repo=self.repo,
            target="dev",
            worktree_root=self.worktrees,
            risk="normal",
            impl_agent="",
            impl_account="",
            impl_model="",
            impl_effort="",
            pin=None,
            pick=None,
            start="implement",
            max_rounds=2,
            coord_dir=self.coord,
            workspace="w1",
            poll_interval=10.0,
            dispatch_max_retries=12,
        )
        runner = relay.Relay(args)
        runner.clock = lambda: 1000.0
        runner.sleep = lambda _sec: None
        return runner

    def _pause(self, *, paused, pause_merge, reason="lead unresponsive"):
        (self.coord / "dispatch-paused.json").write_text(
            json.dumps({"paused": paused, "pause_merge": pause_merge, "reason": reason}),
            encoding="utf-8",
        )

    def _real_dispatch_env(self):
        """真的 roles.py 能一路派通要的环境（一条用例只调一次）：假账号池、本机角色表（全机上限放宽，不碰名额）、
        隔离的状态目录、假 gh（派单前查 GitHub 额度，额度充足）；假 herdr 里新起的工人一收到提示词就开始干活。"""
        pool = self.tmp / "pool.py"
        pool.write_text(FAKE_POOL, encoding="utf-8")
        local = self.tmp / "roles.local.json"
        local.write_text(json.dumps({"max_working_workers": 20}), encoding="utf-8")
        gh_world = fake_github.new_world(self.tmp / "gh" / "world.json")
        gh_dir = fake_github.install_fake_gh(gh_world)
        # 第 N 次发提示词走第 N 步：一条用例最多派十次。
        fake_herdr.add_reaction(self.herdr, on="prompt", who=None, then=[{"status": "working"}] * 10)
        return {
            "LEAD_ROLES_LOCAL": str(local),
            "LEAD_STATE_DIR": str(self.tmp / "lead-state"),
            "LEAD_POOL_SCRIPT": str(pool),
            "CLAUDE_CONFIG_PATH": str(self.tmp / "no-claude.json"),
            fake_github.STATE_ENV: str(gh_world),
            "PATH": f"{gh_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        }

    @staticmethod
    def _attempt(call, env):
        """在 env 下调接力的方法：回 (返回值, SystemExit 的退出码或 None, 标准输出)。"""
        printed = io.StringIO()
        result, code = None, None
        with contextlib.redirect_stdout(printed), mock.patch.dict(os.environ, env):
            try:
                result = call()
            except SystemExit as stopped:
                code = stopped.code
        return result, code, printed.getvalue()

    def _new_tab_labels(self, before):
        return [t["label"] for t in fake_herdr.tabs(self.herdr) if t["tab_id"] not in before]

    def _agents_by_name(self):
        """假 herdr 里现有的 AI：{名字: 窗格}。"""
        agents = fake_herdr.load(self.herdr)["machines"][""]["agents"]
        return {agent.get("name"): pane for pane, agent in agents.items()}

    def _drive_step_merge_until_resumed(
        self,
        runner: relay.Relay,
        head: str,
        *,
        clear_on_sleep: int,
        clear_pause,
        label: str = "pause_merge",
    ) -> tuple[list[list[str]], list[str], int]:
        from tools import contract_check

        runner.state["pr"] = 12
        runner.state["step"] = "merging"
        runner.state["merge_update_done"] = True
        runner.state["stage_times"] = {
            "first_implement_dispatched_at": "2026-12-01T08:50:00Z",
            "merging": {"entered_at": "2026-12-01T09:00:00Z"},
        }
        runner.save_state()

        schema_validator = contract_check.load_validator("relay.schema.json")
        pr_state = {"state": "OPEN"}
        gh_calls = []
        sleep_count = [0]
        cleared = [False]

        def fake_sleep(_seconds):
            sleep_count[0] += 1
            saved = json.loads(runner.state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["step"], "merging", label)
            findings = schema_validator.validate(saved)
            self.assertEqual(findings, [], f"{label}: unexpected schema findings while paused: {findings}")
            self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh_calls), label)
            if sleep_count[0] >= clear_on_sleep:
                clear_pause()
                cleared[0] = True

        def fake_gh(args, **_kwargs):
            cmd = [str(x) for x in args]
            gh_calls.append(cmd)
            if cmd[:2] == ["pr", "view"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps(
                        {
                            "state": pr_state["state"],
                            "mergeable": "MERGEABLE",
                            "mergeStateStatus": "CLEAN",
                            "headRefOid": head,
                        }
                    ),
                    "",
                )
            if cmd[:2] == ["pr", "merge"]:
                self.assertTrue(cleared[0], f"{label}: must not call gh pr merge before pause clears")
                paused_now = runner.read_dispatch_paused()["pause_merge"]
                self.assertFalse(paused_now, "must never call gh pr merge while pause_merge=true")
                pr_state["state"] = "MERGED"
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        runner.sleep = fake_sleep
        runner.gh = fake_gh
        runner.current_pr_head_and_state = lambda pr, rev: (head, pr_state["state"])
        runner.get_trial_merge_conflicts = lambda *_a: []
        runner.wait_for_checks = lambda *_a: False
        post_merge_calls = []

        def fake_post_merge():
            post_merge_calls.append(runner.state.get("step"))
            runner.state["step"] = "merged"
            runner.save_state()
            raise SystemExit(0)

        runner.post_merge_check = fake_post_merge

        with self.assertRaises(SystemExit) as stopped:
            runner.step_merge(head)

        self.assertEqual(stopped.exception.code, 0, label)
        self.assertTrue(cleared[0], label)
        return gh_calls, post_merge_calls, sleep_count[0]

    def test_dispatch_commands_include_coord_dir_and_in_flight_fixer_passes_soft_brake(self):
        """派工命令都带 --coord-dir；默认软刹车（paused=true, pause_merge=false）下，接力给在途的单开新窗口派 fixer，
        真的 roles.py 放行：工人起来了，接力不叫醒领队、不睡等（#249 的旧用例在这里断言拒发，#284 改成放行）。"""
        seen_cmds = []

        def fake_run_cmd(cmd, *_args, **_kwargs):
            cmd_strs = [str(part) for part in cmd]
            seen_cmds.append(cmd_strs)
            return subprocess.CompletedProcess(
                cmd_strs,
                0,
                "started: name=orc-r7 agent=codex model=gpt-5-codex pane=w1:p2\n",
                "",
            )

        with mock.patch.object(self.runner, "run_cmd", side_effect=fake_run_cmd):
            meta1 = self.runner.dispatch_worker(
                "review", "orc-r7", "w1:p2", "normal", "review prompt", []
            )
            self.assertEqual(meta1.get("name"), "orc-r7")
            meta2 = self.runner.dispatch_worker_new_tab(
                "fixer", "orc-v7", self.worktrees / "orc-x7", "normal", "fix prompt", []
            )
            self.assertEqual(meta2.get("name"), "orc-r7")

        self.assertEqual(len(seen_cmds), 2)
        for cmd in seen_cmds:
            self.assertIn("--coord-dir", cmd)
            idx = cmd.index("--coord-dir")
            self.assertEqual(cmd[idx + 1], str(self.coord))

        # 默认软刹车打开，再经真的 roles.py 给在途的单派 fixer。
        self._pause(paused=True, pause_merge=False)
        env = self._real_dispatch_env()
        tabs_before = {t["tab_id"] for t in fake_herdr.tabs(self.herdr)}
        sleep_calls = []
        self.runner.sleep = lambda sec: sleep_calls.append(sec)
        info, code, printed = self._attempt(
            lambda: self.runner.dispatch_worker_new_tab(
                "fixer", "orc-f7", self.worktrees / "orc-x7", "normal", "fix prompt", []
            ),
            env,
        )

        self.assertIsNone(code, f"默认软刹车拦下了在途的 fixer：{printed!r}")
        self.assertNotIn("dispatch_paused", printed)
        self.assertNotIn("wake:", printed)
        self.assertEqual((info or {}).get("name"), "orc-f7", info)
        self.assertTrue((info or {}).get("pane"), info)
        self.assertEqual(self._new_tab_labels(tabs_before), ["orc-f7"])
        self.assertIn("orc-f7", self._agents_by_name(), "fixer 没在新窗口里起来")
        self.assertEqual(sleep_calls, [])

    def test_dispatch_worker_in_flight_review_passes_soft_brake_and_keeps_its_tab(self):
        """dispatch_worker 带 unstarted_tab_id（接力先开好窗口再派）：默认软刹车下给在途的单派 review 放行，
        工人在给的窗格里起来，那个窗口不关（#249 的旧用例在这里断言拒发并关窗，#284 改成放行）。"""
        fake_herdr.add_tab(self.herdr, "w1:t2", ws="w1", label="orc-r7")
        fake_herdr.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.worktrees / "orc-x7")
        self._pause(paused=True, pause_merge=False)
        env = self._real_dispatch_env()
        sleep_calls = []
        self.runner.sleep = lambda sec: sleep_calls.append(sec)
        info, code, printed = self._attempt(
            lambda: self.runner.dispatch_worker(
                "review",
                "orc-r7",
                "w1:p2",
                "normal",
                "review prompt",
                [],
                unstarted_tab_id="w1:t2",
            ),
            env,
        )

        self.assertIsNone(code, f"默认软刹车拦下了在途的 review：{printed!r}")
        self.assertNotIn("dispatch_paused", printed)
        self.assertNotIn("wake:", printed)
        self.assertEqual((info or {}).get("name"), "orc-r7", info)
        closed_tabs = [r["tab"] for r in fake_herdr.closed(self.herdr) if r["what"] == "tab"]
        self.assertNotIn("w1:t2", closed_tabs, "放行的在途派工把已开好的窗口关了")
        self.assertIn("w1:t2", {t["tab_id"] for t in fake_herdr.tabs(self.herdr)})
        self.assertEqual(self._agents_by_name().get("orc-r7"), "w1:p2", "review 没在给的窗格里起来")
        self.assertEqual(sleep_calls, [])

    def test_every_in_flight_role_is_dispatched_under_the_soft_brake(self):
        """默认软刹车下，接力给在途的单开新窗口派的每一种工人都放行：验收点名的 review、fixer、merge-main，
        以及 step_test_writer、start_queued_implementer、handoff_fixer_to_test_writer 经同一入口派的 test-writer、
        implement。每一行开出一个以该角色命名的新窗口，工人起来，接力不叫醒领队。"""
        (self.worktrees / "orc-x9").mkdir(parents=True)
        runner = self._make_runner(issue=9)
        self._pause(paused=True, pause_merge=False)
        env = self._real_dispatch_env()
        rows = (
            ("review", "orc-r9", "normal"),
            ("fixer", "orc-f9", "normal"),
            ("merge-main", "orc-m9", "normal"),
            ("test-writer", "orc-t9", "high"),
            ("implement", "orc-x9", "high"),
        )
        for role, label, risk in rows:
            with self.subTest(role=role):
                tabs_before = {t["tab_id"] for t in fake_herdr.tabs(self.herdr)}
                info, code, printed = self._attempt(
                    lambda role=role, label=label, risk=risk: runner.dispatch_worker_new_tab(
                        role, label, self.worktrees / "orc-x9", risk, f"{role} prompt", []
                    ),
                    env,
                )
                self.assertIsNone(code, f"{role}：默认软刹车拦下了在途派工：{printed!r}")
                self.assertNotIn("dispatch_paused", printed, role)
                self.assertNotIn("wake:", printed, role)
                self.assertEqual((info or {}).get("name"), label, f"{role}: {info}")
                self.assertEqual(self._new_tab_labels(tabs_before), [label], role)
                self.assertIn(label, self._agents_by_name(), f"{role} 没起来")

    def test_redispatch_worker_passes_soft_brake(self):
        """工人因额度停下、接力在同一工作树里重派接班的：默认软刹车下 fixer、review、merge-main 都放行，
        redispatch_worker 回新窗格，接力不叫醒领队。"""
        mm_worktree = self.worktrees / "orc-m7"
        mm_worktree.mkdir(parents=True)
        self._pause(paused=True, pause_merge=False)
        env = self._real_dispatch_env()
        rows = (
            ("fixer", "orc-f7", self.worktrees / "orc-x7"),
            ("review", "orc-r7", self.worktrees / "orc-x7"),
            ("merge-main", "orc-m7", mm_worktree),
        )
        for role, name, worktree in rows:
            with self.subTest(role=role):
                self.runner.state.setdefault("workers", {})[role] = {"name": name, "worktree": str(worktree)}
                tabs_before = {t["tab_id"] for t in fake_herdr.tabs(self.herdr)}
                pane, code, printed = self._attempt(
                    lambda role=role: self.runner.redispatch_worker(role, "quota", error_line="usage limit reached"),
                    env,
                )
                self.assertIsNone(code, f"{role}：默认软刹车拦下了重派：{printed!r}")
                self.assertNotIn("dispatch_paused", printed, role)
                self.assertNotIn("wake:", printed, role)
                self.assertTrue(pane, f"{role}：重派没回窗格")
                self.assertEqual(self._new_tab_labels(tabs_before), [name], role)
                self.assertIn(name, self._agents_by_name(), f"{role} 没重派起来")

    def test_merge_main_is_still_refused_while_merge_is_paused_and_its_empty_tab_closed(self):
        """pause_merge=true 时在途的 merge-main 照样被拒：接力叫醒领队（no-start，带 dispatch_paused），
        刚开好的空窗口关掉，没有工人起来。开新窗口派的那条路同样被拒、不多开窗口。
        对照：把 pause_merge 改回 false（只剩默认软刹车），同一个 merge-main 就派得出去。"""
        fake_herdr.add_tab(self.herdr, "w1:t2", ws="w1", label="orc-m7")
        fake_herdr.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.worktrees / "orc-x7")
        self._pause(paused=True, pause_merge=True, reason="owner pause merge")
        env = self._real_dispatch_env()
        sleep_calls = []
        self.runner.sleep = lambda sec: sleep_calls.append(sec)

        _, code, printed = self._attempt(
            lambda: self.runner.dispatch_worker(
                "merge-main", "orc-m7", "w1:p2", "normal", "merge prompt", [], unstarted_tab_id="w1:t2"
            ),
            env,
        )
        self.assertEqual(code, 1, printed)
        self.assertIn("wake: no-start", printed)
        self.assertIn("dispatch_paused", printed)
        closed_tabs = [r["tab"] for r in fake_herdr.closed(self.herdr) if r["what"] == "tab"]
        self.assertIn("w1:t2", closed_tabs)
        self.assertNotIn("orc-m7", self._agents_by_name())

        tabs_before = {t["tab_id"] for t in fake_herdr.tabs(self.herdr)}
        _, code, printed = self._attempt(
            lambda: self.runner.dispatch_worker_new_tab(
                "merge-main", "orc-m7", self.worktrees / "orc-x7", "normal", "merge prompt", []
            ),
            env,
        )
        self.assertEqual(code, 1, printed)
        self.assertIn("dispatch_paused", printed)
        self.assertEqual(self._new_tab_labels(tabs_before), [])
        self.assertNotIn("orc-m7", self._agents_by_name())
        self.assertEqual(sleep_calls, [])

        self._pause(paused=True, pause_merge=False)
        tabs_before = {t["tab_id"] for t in fake_herdr.tabs(self.herdr)}
        info, code, printed = self._attempt(
            lambda: self.runner.dispatch_worker_new_tab(
                "merge-main", "orc-m7", self.worktrees / "orc-x7", "normal", "merge prompt", []
            ),
            env,
        )
        self.assertIsNone(code, f"只剩默认软刹车时在途的 merge-main 该放行：{printed}")
        self.assertNotIn("dispatch_paused", printed)
        self.assertEqual(self._new_tab_labels(tabs_before), ["orc-m7"])
        self.assertIn("orc-m7", self._agents_by_name())

    def test_step_merge_holds_before_merge_main_while_merge_is_paused(self):
        """PR 冲突只在 memory/ 里、要派 merge-main 时 pause_merge=true：step_merge 先原地等（每轮睡一下，
        存下的 step 一直是 merging），不派 merge-main、不叫醒领队；刹车解除后才派 merge-main（真的 roles.py 开出
        orc-m<单号> 窗口），再往下走到合入。两行：派单和合入一起停、只停合入。"""
        env = self._real_dispatch_env()
        head = "d" * 40
        for issue, paused in ((21, True), (22, False)):
            with self.subTest(paused=paused):
                runner = self._make_runner(issue=issue)
                mm_name = f"orc-m{issue}"
                (self.worktrees / mm_name).mkdir(parents=True)
                self._pause(paused=paused, pause_merge=True, reason="owner pause merge")
                runner.state["pr"] = 12
                runner.state["step"] = "merging"
                runner.state["merge_update_done"] = True
                runner.state["stage_times"] = {
                    "first_implement_dispatched_at": "2026-12-01T08:50:00Z",
                    "merging": {"entered_at": "2026-12-01T09:00:00Z"},
                }
                runner.save_state()
                pr_state = {"state": "OPEN"}
                gh_calls = []
                sleeps = [0]
                handled = []
                post_merge_calls = []
                tabs_before = {t["tab_id"] for t in fake_herdr.tabs(self.herdr)}

                def fake_gh(args, **_kwargs):
                    cmd = [str(x) for x in args]
                    gh_calls.append(cmd)
                    if cmd[:2] == ["pr", "view"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({
                            "state": pr_state["state"], "mergeable": "CONFLICTING",
                            "mergeStateStatus": "DIRTY", "headRefOid": head,
                        }), "")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                def fake_sleep(_seconds, runner=runner, mm_name=mm_name, sleeps=sleeps,
                               tabs_before=tabs_before):
                    sleeps[0] += 1
                    saved = json.loads(runner.state_file.read_text(encoding="utf-8"))
                    self.assertEqual(saved["step"], "merging", "合入暂停时 step 要停在 merging")
                    self.assertNotIn(mm_name, self._new_tab_labels(tabs_before), "合入暂停时派了 merge-main")
                    if sleeps[0] >= 2:
                        self._pause(paused=False, pause_merge=False, reason="")

                def fake_handle(reviewed, name, pane, runner=runner, handled=handled, pr_state=pr_state):
                    self.assertFalse(runner.read_dispatch_paused()["pause_merge"], "合入暂停还没解除就派了 merge-main")
                    handled.append((name, bool(pane)))
                    pr_state["state"] = "MERGED"

                def fake_post_merge(runner=runner, post_merge_calls=post_merge_calls):
                    post_merge_calls.append(runner.state.get("step"))
                    raise SystemExit(0)

                runner.sleep = fake_sleep
                runner.gh = fake_gh
                runner.current_pr_head_and_state = lambda pr, rev, pr_state=pr_state: (head, pr_state["state"])
                runner.get_trial_merge_conflicts = lambda *_a: ["memory/notes.md"]
                runner.wait_for_checks = lambda *_a: False
                runner.handle_merge_main = fake_handle
                runner.post_merge_check = fake_post_merge

                _, code, printed = self._attempt(lambda runner=runner: runner.step_merge(head), env)

                self.assertEqual(code, 0, f"合入暂停时 step_merge 没有原地等到解除：{printed!r}")
                self.assertNotIn("wake:", printed)
                self.assertGreaterEqual(sleeps[0], 2, "pause_merge=true 时派 merge-main 前没有原地等")
                self.assertEqual(handled, [(mm_name, True)])
                self.assertEqual(self._new_tab_labels(tabs_before), [mm_name])
                self.assertEqual(post_merge_calls, ["post_merge_check"])
                self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh_calls))

    def test_step_merge_holds_under_pause_merge_and_resumes_cleanly(self):
        head = "a" * 40
        pause_file = self.coord / "dispatch-paused.json"
        pause_file.write_text(
            json.dumps({"paused": False, "pause_merge": True, "reason": "owner pause merge"}),
            encoding="utf-8",
        )
        gh_calls, post_merge_calls, sleeps = self._drive_step_merge_until_resumed(
            self.runner,
            head,
            clear_on_sleep=2,
            clear_pause=lambda: pause_file.write_text(
                json.dumps({"paused": False, "pause_merge": False, "reason": ""}),
                encoding="utf-8",
            ),
        )

        self.assertGreaterEqual(sleeps, 2)
        self.assertTrue(any(c[:2] == ["pr", "merge"] for c in gh_calls))
        self.assertEqual(post_merge_calls, ["post_merge_check"])

    def test_step_merge_holds_on_corrupt_dispatch_paused_file(self):
        """刹车文件损坏（坏 JSON、非对象、非布尔标志、断掉的软链、非法字节）时，step_merge 按暂停处理、不调 gh pr merge。"""
        pause_file = self.coord / "dispatch-paused.json"
        cases = (
            ("invalid-json", lambda p: p.write_text("{bad json", encoding="utf-8")),
            ("non-object-json", lambda p: p.write_text("[1, 2]", encoding="utf-8")),
            (
                "non-bool-pause-merge",
                lambda p: p.write_text(json.dumps({"paused": False, "pause_merge": "yes"}), encoding="utf-8"),
            ),
            (
                "non-bool-paused",
                lambda p: p.write_text(json.dumps({"paused": "yes", "pause_merge": False}), encoding="utf-8"),
            ),
            ("broken-symlink", lambda p: p.symlink_to(p.parent / "nonexistent.json")),
            ("invalid-utf8", lambda p: p.write_bytes(b"\xff\xfe\x00")),
        )
        for idx, (label, writer) in enumerate(cases, start=100):
            with self.subTest(case=label):
                if pause_file.is_symlink() or pause_file.exists():
                    pause_file.unlink()
                writer(pause_file)
                runner = self._make_runner(issue=idx)
                pause_state = runner.read_dispatch_paused()
                self.assertTrue(pause_state["pause_merge"], f"{label}: {pause_state}")
                self.assertTrue(pause_state["paused"], f"{label}: {pause_state}")

                def clear_pause():
                    if pause_file.is_symlink() or pause_file.exists():
                        pause_file.unlink()

                gh_calls, post_merge_calls, sleeps = self._drive_step_merge_until_resumed(
                    runner,
                    "c" * 40,
                    clear_on_sleep=1,
                    clear_pause=clear_pause,
                    label=label,
                )
                self.assertGreaterEqual(sleeps, 1, label)
                self.assertTrue(any(c[:2] == ["pr", "merge"] for c in gh_calls), label)
                self.assertEqual(post_merge_calls, ["post_merge_check"], label)

    def test_read_dispatch_paused_unreadable_redacts_coord_dir(self):
        pause_file = self.coord / "dispatch-paused.json"
        pause_file.write_text(json.dumps({"paused": False}), encoding="utf-8")
        if os.geteuid() != 0:
            pause_file.chmod(0o000)
            self.addCleanup(lambda: pause_file.exists() and pause_file.chmod(0o644))
            state = self.runner.read_dispatch_paused()
        else:
            with mock.patch.object(
                Path,
                "read_text",
                side_effect=PermissionError(13, "Permission denied", str(pause_file)),
            ):
                state = self.runner.read_dispatch_paused()
        self.assertTrue(state["paused"])
        self.assertTrue(state["pause_merge"])
        self.assertEqual(state["error"], "PermissionError")
        self.assertIn("PermissionError", state["reason"])
        self.assertIn("dispatch-paused.json", state["reason"])
        self.assertNotIn(str(self.coord), state["reason"])
        self.assertNotIn(str(self.coord), state["error"])
        self.assertNotIn(str(self.tmp), state["reason"])
        self.assertNotIn(str(self.tmp), state["error"])

    def test_step_merge_transitions_when_pr_merged_externally_during_pause(self):
        head = "b" * 40
        pause_file = self.coord / "dispatch-paused.json"
        pause_file.write_text(
            json.dumps({"paused": True, "pause_merge": True, "reason": "manual merge pending"}),
            encoding="utf-8",
        )
        self.runner.state["pr"] = 18
        self.runner.state["step"] = "merging"
        self.runner.state["merge_update_done"] = True
        self.runner.state["stage_times"] = {
            "first_implement_dispatched_at": "2026-12-01T08:50:00Z",
            "merging": {"entered_at": "2026-12-01T09:00:00Z"},
        }

        pr_state = {"state": "OPEN"}
        gh_calls = []

        def fake_sleep(seconds):
            # PR merges externally while pause_merge remains True
            pr_state["state"] = "MERGED"

        def fake_gh(args, **_kwargs):
            cmd = [str(x) for x in args]
            gh_calls.append(cmd)
            if cmd[:2] == ["pr", "view"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps(
                        {
                            "state": pr_state["state"],
                            "mergeable": "MERGEABLE",
                            "mergeStateStatus": "CLEAN",
                            "headRefOid": head,
                        }
                    ),
                    "",
                )
            return subprocess.CompletedProcess(cmd, 0, "", "")

        self.runner.sleep = fake_sleep
        self.runner.gh = fake_gh
        self.runner.current_pr_head_and_state = lambda pr, rev: (head, pr_state["state"])
        self.runner.get_trial_merge_conflicts = lambda *_a: []
        self.runner.wait_for_checks = lambda *_a: False
        post_merge_calls = []

        def fake_post_merge():
            post_merge_calls.append(self.runner.state.get("step"))
            self.runner.state["step"] = "merged"
            raise SystemExit(0)

        self.runner.post_merge_check = fake_post_merge

        with self.assertRaises(SystemExit) as stopped:
            self.runner.step_merge(head)

        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(post_merge_calls, ["post_merge_check"])
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in gh_calls))


class FinishMergedTargetCiTest(unittest.TestCase):
    """非 main 合入后立刻写 step="merged" 并异步盯目标分支 CI，main 保持同步等待（#265）。"""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-target-ci-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(run.clear_fakes)

        self.repo = self.tmp / "storefront"
        self.coord = self.tmp / "coord"
        self.worktrees = self.tmp / "worktrees"
        self.home = self.tmp / "home"
        self.lead_state = self.tmp / "lead-state"
        for directory in (self.repo, self.coord, self.worktrees / "orc-x7", self.home, self.lead_state):
            directory.mkdir(parents=True)

        self.sha_a, self.sha_b, self.sha_c = self._init_git_repo()

        self.herdr = fake_herdr.new_world(self.tmp / "herdr" / "herdr-state.json")
        fake_herdr.add_workspace(self.herdr, "w1", label="proj", cwd=self.repo)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label="orc-x7")
        fake_herdr.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.worktrees / "orc-x7")
        fake_herdr.add_agent(self.herdr, "w1:p1", name="orc-x7", kind="claude", status="done")
        fake_herdr.install_fake_herdr(self.herdr)

        self.github = fake_github.new_world(self.tmp / "github" / "state.json", repo="example-org/demo")
        fake_github.add_issue(self.github, 7, title="编的修复单")
        fake_github.add_pr(self.github, 12, title="编的合并请求", head_ref="issue-7", head_sha=self.sha_b, closes=[7])
        fake_github.install_fake_gh(self.github)

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in GIT_HOOK_VARS and not key.startswith(("HERDR_", "LEAD_", "HC_"))
        }
        env.update(run.fake_env())
        env["HOME"] = str(self.home)
        env["HERDR_WORKSPACE_ID"] = "w1"
        env["LEAD_STATE_DIR"] = str(self.lead_state)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        table = mock.patch.object(relay.lead_cleanup, "get_process_table", return_value={})
        table.start()
        self.addCleanup(table.stop)

    def _init_git_repo(self):
        for args in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "config", "user.name", "Relay Test"],
            ["git", "config", "user.email", "relay-test@example.invalid"],
            ["git", "config", "commit.gpgsign", "false"],
        ):
            done = run.run(args, cwd=self.repo)
            self.assertEqual(done.code, 0, done.err)
        shas = []
        for idx in ("a", "b", "c"):
            (self.repo / "file.txt").write_text(f"step {idx}\n", encoding="utf-8")
            run.run(["git", "add", "file.txt"], cwd=self.repo)
            done = run.run(["git", "commit", "-q", "-m", f"commit {idx}"], cwd=self.repo)
            self.assertEqual(done.code, 0, done.err)
            shas.append(run.run(["git", "rev-parse", "HEAD"], cwd=self.repo).out.strip())
        return tuple(shas)

    def _start_fake_parent_relay(self, issue=7):
        """起一个仍在跑且命令行含 relay.py --issue <issue> 的假父进程，并在测试结束时回收。"""
        fake_script = self.tmp / f"fake-parent-{issue}" / "relay.py"
        fake_script.parent.mkdir(parents=True, exist_ok=True)
        fake_script.write_text(
            "import sys\nsys.stdout.write('ready\\n')\nsys.stdout.flush()\nsys.stdin.read()\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [sys.executable, str(fake_script), "--issue", str(issue)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )

        def cleanup():
            for stream in (proc.stdin, proc.stdout):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            else:
                proc.wait(timeout=5)

        self.addCleanup(cleanup)
        self.assertEqual(proc.stdout.readline(), "ready\n")
        self.assertIsNone(proc.poll())
        return proc

    def _make_runner(self, target="dev", required_checks=("test",), *, watch_target_ci=False, waiting_sha=""):
        (self.coord / "dispatch.json").write_text(
            json.dumps({"privacy": "off", "required_checks": list(required_checks), "skippable_checks": []}),
            encoding="utf-8",
        )
        args = argparse.Namespace(
            issue=7,
            prefix="orc",
            repo=self.repo,
            target=target,
            worktree_root=self.worktrees,
            risk="normal",
            impl_agent="",
            impl_account="",
            impl_model="",
            impl_effort="",
            pin=None,
            pick=None,
            start="implement",
            max_rounds=2,
            coord_dir=self.coord,
            workspace="w1",
            poll_interval=10.0,
            dispatch_max_retries=12,
            watch_target_ci=watch_target_ci,
            waiting_main_sha=waiting_sha,
        )
        runner = relay.Relay(args)
        runner.clock = lambda: 1000.0
        runner.sleep = lambda _sec: None
        return runner

    def test_non_main_finish_merged_saves_merged_immediately_and_spawns_watcher(self):
        runner = self._make_runner(target="dev", required_checks=("test",))
        runner.state["step"] = "post_merge_check"
        runner.state["waiting_main_sha"] = self.sha_b
        runner.save_state("post_merge_check")

        popen_calls = []
        step_at_popen = []

        def fake_popen(cmd, **kwargs):
            saved = json.loads(runner.state_file.read_text(encoding="utf-8"))
            step_at_popen.append(saved.get("step"))
            popen_calls.append((list(cmd), dict(kwargs)))
            return mock.MagicMock()

        runner.popen = fake_popen
        runner.wait_main_ci = lambda *_a, **_kw: self.fail("非 main 合入不应同步阻塞在 wait_main_ci")

        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            with self.assertRaises(SystemExit) as stopped:
                runner.finish_merged(12, self.sha_b, target_sha=self.sha_b)

        self.assertEqual(stopped.exception.code, 0, printed.getvalue())
        self.assertIn(f"merged: #7 PR #12 {self.sha_b}", printed.getvalue().splitlines())
        self.assertEqual(step_at_popen, ["merged"], "拉起异步盯 CI 前必须先落盘 step='merged'")
        saved_final = json.loads(runner.state_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_final.get("step"), "merged")

        self.assertEqual(len(popen_calls), 1)
        cmd, kwargs = popen_calls[0]
        self.assertEqual(cmd[0], sys.executable)
        self.assertNotIn("-I", cmd)
        self.assertEqual(Path(cmd[1]).resolve(), Path(relay.__file__).resolve())
        self.assertIn("--watch-target-ci", cmd)
        self.assertEqual(cmd[cmd.index("--waiting-main-sha") + 1], self.sha_b)
        for flag, expected in (
            ("--issue", "7"),
            ("--prefix", "orc"),
            ("--repo", str(self.repo.resolve())),
            ("--target", "dev"),
            ("--worktree-root", str(self.worktrees.resolve())),
            ("--risk", "normal"),
            ("--coord-dir", str(self.coord.resolve())),
            ("--workspace", "w1"),
            ("--poll-interval", "10.0"),
            ("--main-ci-poll-interval", "15.0"),
            ("--main-ci-max-wait", "3600.0"),
        ):
            self.assertIn(flag, cmd, cmd)
            self.assertEqual(cmd[cmd.index(flag) + 1], expected, flag)

        self.assertEqual(Path(kwargs["cwd"]).resolve(), self.repo.resolve())
        self.assertIs(kwargs["start_new_session"], True)
        self.assertIs(kwargs["close_fds"], True)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)

    def test_non_main_finish_merged_logs_spawn_oserror_without_blocking_exit(self):
        runner = self._make_runner(target="dev", required_checks=("test",))
        runner.state["step"] = "post_merge_check"
        runner.save_state("post_merge_check")

        def failing_popen(*_a, **_kw):
            raise OSError("spawn unavailable")

        runner.popen = failing_popen
        runner.wait_main_ci = lambda *_a, **_kw: self.fail("非 main 合入不应同步调 wait_main_ci")

        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            with self.assertRaises(SystemExit) as stopped:
                runner.finish_merged(12, self.sha_b, target_sha=self.sha_b)

        self.assertEqual(stopped.exception.code, 0, printed.getvalue())
        self.assertIn(f"merged: #7 PR #12 {self.sha_b}", printed.getvalue().splitlines())
        self.assertEqual(json.loads(runner.state_file.read_text(encoding="utf-8")).get("step"), "merged")
        self.assertIn("spawn unavailable", runner.log_file.read_text(encoding="utf-8"))

    def test_main_finish_merged_waits_main_ci_before_saving_merged(self):
        runner = self._make_runner(target="main", required_checks=("test",))
        runner.state["step"] = "post_merge_check"
        runner.save_state("post_merge_check")

        runner.popen = lambda *_a, **_kw: self.fail("main 目标不得改为异步 spawn")
        observed_steps = []

        def fake_wait_main_ci(sha, req, skip):
            observed_steps.append(json.loads(runner.state_file.read_text(encoding="utf-8")).get("step"))
            self.assertEqual(sha, self.sha_b)
            self.assertEqual(req, ["test"])
            self.assertEqual(skip, [])
            return "passed", None

        runner.wait_main_ci = fake_wait_main_ci

        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            with self.assertRaises(SystemExit) as stopped:
                runner.finish_merged(12, self.sha_b, target_sha=self.sha_b)

        self.assertEqual(stopped.exception.code, 0, printed.getvalue())
        self.assertEqual(observed_steps, ["post_merge_check"])
        self.assertEqual(json.loads(runner.state_file.read_text(encoding="utf-8")).get("step"), "merged")
        self.assertIn(f"merged: #7 PR #12 {self.sha_b}", printed.getvalue().splitlines())

    def test_watch_target_ci_writes_and_clears_red_marker_without_creating_state_file(self):
        runner = self._make_runner(target="dev", required_checks=("test",), watch_target_ci=True, waiting_sha=self.sha_b)
        self.assertFalse(runner.state_file.exists(), "--watch-target-ci 初始化不应写 relay-7.json")

        fake_github.add_run(
            self.github,
            101,
            name="ci",
            head_sha=self.sha_b,
            branch="dev",
            event="push",
            status="completed",
            conclusion="failure",
            jobs=[("test", "failure")],
        )
        runner.watch_target_ci(self.sha_b)
        red_file = self.coord / "dev-ci-red"
        self.assertTrue(red_file.is_file(), "dev CI 失败应写出 dev-ci-red")
        red_data = json.loads(red_file.read_text(encoding="utf-8"))
        self.assertEqual(red_data.get("sha"), self.sha_b)
        self.assertIn("test failed", red_data.get("failure", ""))
        self.assertFalse(runner.state_file.exists(), "watch_target_ci 失败后不应创建 relay-7.json")

        fake_github.add_run(
            self.github,
            102,
            name="ci",
            head_sha=self.sha_c,
            branch="dev",
            event="push",
            status="completed",
            conclusion="success",
            jobs=[("test", "success")],
        )
        runner.watch_target_ci(self.sha_c)
        self.assertFalse(red_file.exists(), "后继提交 CI 通过后应清除 dev-ci-red")
        self.assertFalse(runner.state_file.exists(), "watch_target_ci 通过后不应创建 relay-7.json")

        # 已有未清理的 relay-7.json（如仍在跑、命令行含 relay.py --issue 7 的父接力）时，
        # --watch-target-ci 初始化不得误判 relay-running，也不得改写状态文件。
        parent_proc = self._start_fake_parent_relay(issue=7)
        original_state = json.dumps({"pid": parent_proc.pid, "step": "merged"})
        runner.state_file.write_text(original_state, encoding="utf-8")
        runner2 = self._make_runner(target="dev", required_checks=("test",), watch_target_ci=True, waiting_sha=self.sha_c)
        runner2.watch_target_ci(self.sha_c)
        self.assertEqual(runner.state_file.read_text(encoding="utf-8"), original_state)

        # cancelled / timeout 仅记日志退出，不写红灯也不建 relay-7.json。
        runner.state_file.unlink()
        runner.wait_main_ci = lambda *_a, **_kw: ("cancelled", None)
        runner.watch_target_ci(self.sha_b)
        self.assertFalse(red_file.exists())
        self.assertFalse(runner.state_file.exists())
        runner.wait_main_ci = lambda *_a, **_kw: ("timeout", None)
        runner.watch_target_ci(self.sha_b)
        self.assertFalse(red_file.exists())
        self.assertFalse(runner.state_file.exists())
        log_text = runner.log_file.read_text(encoding="utf-8")
        self.assertIn("cancelled", log_text)
        self.assertIn("timed out", log_text)

    def _run_watch_target_ci_cli(self, waiting_sha):
        return run.run(
            [
                sys.executable,
                str(SCRIPTS / "relay.py"),
                "--watch-target-ci",
                "--waiting-main-sha",
                waiting_sha,
                "--issue",
                "7",
                "--prefix",
                "orc",
                "--repo",
                str(self.repo),
                "--target",
                "dev",
                "--worktree-root",
                str(self.worktrees),
                "--risk",
                "normal",
                "--coord-dir",
                str(self.coord),
                "--workspace",
                "w1",
            ],
            cwd=self.repo,
        )

    def test_cli_watch_target_ci_with_empty_checks_exits_zero_without_state_file(self):
        (self.coord / "dispatch.json").write_text(
            json.dumps({"privacy": "off", "required_checks": [], "skippable_checks": []}),
            encoding="utf-8",
        )
        self.assertFalse((self.coord / "relay-7.json").exists())
        done = self._run_watch_target_ci_cli(self.sha_b)
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertFalse((self.coord / "relay-7.json").exists(), "CLI --watch-target-ci 不得创建 relay-7.json")

        # 配非空 required_checks 且假 GitHub 上该提交已失败时，CLI 跑完退出 0、写出 dev-ci-red 且仍不建 relay-7.json。
        (self.coord / "dispatch.json").write_text(
            json.dumps({"privacy": "off", "required_checks": ["test"], "skippable_checks": []}),
            encoding="utf-8",
        )
        fake_github.add_run(
            self.github,
            201,
            name="ci",
            head_sha=self.sha_b,
            branch="dev",
            event="push",
            status="completed",
            conclusion="failure",
            jobs=[("test", "failure")],
        )
        done_fail = self._run_watch_target_ci_cli(self.sha_b)
        self.assertEqual(done_fail.code, 0, done_fail.out + done_fail.err)
        self.assertTrue((self.coord / "dev-ci-red").is_file())
        self.assertFalse((self.coord / "relay-7.json").exists(), "CLI --watch-target-ci 写红灯后也不得建 relay-7.json")

    def test_cli_watch_target_ci_ignores_live_parent_relay_state_file(self):
        """relay-7.json 记着仍在跑的父接力进程（命令行含 relay.py --issue 7）时，CLI --watch-target-ci 仍退出 0、写出 dev-ci-red 且不改写状态文件。"""
        parent_proc = self._start_fake_parent_relay(issue=7)
        state_file = self.coord / "relay-7.json"
        original_state = json.dumps({"pid": parent_proc.pid, "step": "merged"}, indent=2) + "\n"
        state_file.write_text(original_state, encoding="utf-8")

        (self.coord / "dispatch.json").write_text(
            json.dumps({"privacy": "off", "required_checks": ["test"], "skippable_checks": []}),
            encoding="utf-8",
        )
        fake_github.add_run(
            self.github,
            301,
            name="ci",
            head_sha=self.sha_b,
            branch="dev",
            event="push",
            status="completed",
            conclusion="failure",
            jobs=[("test", "failure")],
        )

        done = self._run_watch_target_ci_cli(self.sha_b)

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertNotIn("relay-running", done.out)
        red_file = self.coord / "dev-ci-red"
        self.assertTrue(red_file.is_file(), "存在存活父接力状态文件时，CLI --watch-target-ci 仍应写出 dev-ci-red")
        red_data = json.loads(red_file.read_text(encoding="utf-8"))
        self.assertEqual(red_data.get("sha"), self.sha_b)
        self.assertIn("test failed", red_data.get("failure", ""))
        self.assertEqual(state_file.read_text(encoding="utf-8"), original_state)


class DoneStallTimeoutTest(unittest.TestCase):
    """done 态无结论工人 90 秒触发 stalled，idle 保持 600 秒，working 与后台任务豁免不触发（#265）。"""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-done-stall-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(run.clear_fakes)

        self.repo = self.tmp / "storefront"
        self.coord = self.tmp / "coord"
        self.worktrees = self.tmp / "worktrees"
        for directory in (self.repo, self.coord, self.worktrees / "orc-x7"):
            directory.mkdir(parents=True)
        (self.coord / "dispatch.json").write_text(json.dumps({"privacy": "off"}), encoding="utf-8")

        self.herdr = fake_herdr.new_world(self.tmp / "herdr" / "herdr-state.json")
        fake_herdr.add_workspace(self.herdr, "w1", label="proj", cwd=self.repo)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label="orc-x7")
        fake_herdr.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.worktrees / "orc-x7", screen="done screen\n")
        fake_herdr.add_agent(self.herdr, "w1:p1", name="orc-x7", kind="claude", status="done")
        fake_herdr.install_fake_herdr(self.herdr)

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in GIT_HOOK_VARS and not key.startswith(("HERDR_", "LEAD_", "HC_"))
        }
        env.update(run.fake_env())
        env["HERDR_WORKSPACE_ID"] = "w1"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_runner(self, *, poll_interval=10.0, done_stall_timeout=None, worker_stall_timeout=None):
        args = argparse.Namespace(
            issue=7,
            prefix="orc",
            repo=self.repo,
            target="dev",
            worktree_root=self.worktrees,
            risk="normal",
            impl_agent="",
            impl_account="",
            impl_model="",
            impl_effort="",
            pin=None,
            pick=None,
            start="implement",
            max_rounds=2,
            coord_dir=self.coord,
            workspace="w1",
            poll_interval=poll_interval,
            dispatch_max_retries=12,
            done_stall_timeout=done_stall_timeout,
            worker_stall_timeout=worker_stall_timeout,
        )
        return relay.Relay(args)

    def _attach_fake_clock(self, runner, on_sleep=None):
        state = {"now": 1000.0, "sleeps": []}

        def fake_clock():
            return state["now"]

        def fake_sleep(seconds):
            state["sleeps"].append(seconds)
            state["now"] += seconds
            if len(state["sleeps"]) > 100:
                raise AssertionError(f"wait_for_conclusion slept too many times: {state['sleeps']}")
            if on_sleep is not None:
                on_sleep(state["now"] - 1000.0, len(state["sleeps"]))

        runner.clock = fake_clock
        runner.sleep = fake_sleep
        return state

    def test_done_stall_timeout_initialization_rules(self):
        self.assertEqual(relay.DONE_STALL_TIMEOUT, 90.0)
        self.assertEqual(relay.WORKER_STALL_TIMEOUT, 600.0)

        r_default = self._make_runner(poll_interval=10.0)
        self.assertEqual(r_default.done_stall_timeout, 90.0)
        self.assertEqual(r_default.worker_stall_timeout, 600.0)

        r_fast = self._make_runner(poll_interval=0.05)
        self.assertAlmostEqual(r_fast.done_stall_timeout, 0.45)
        self.assertAlmostEqual(r_fast.worker_stall_timeout, 3.0)

        r_tiny = self._make_runner(poll_interval=0.001)
        self.assertEqual(r_tiny.done_stall_timeout, 0.05)

        r_worker_small = self._make_runner(poll_interval=10.0, worker_stall_timeout=30.0)
        self.assertEqual(r_worker_small.done_stall_timeout, 30.0)

        r_worker_large = self._make_runner(poll_interval=10.0, worker_stall_timeout=300.0)
        self.assertEqual(r_worker_large.done_stall_timeout, 90.0)

        r_explicit_done = self._make_runner(poll_interval=0.05, done_stall_timeout=15.0, worker_stall_timeout=5.0)
        self.assertEqual(r_explicit_done.done_stall_timeout, 15.0)

    def test_done_stalls_at_90s_while_idle_waits_until_600s(self):
        runner_done = self._make_runner(poll_interval=10.0)
        clock_done = self._attach_fake_clock(runner_done)
        fake_herdr.set_status(self.herdr, "orc-x7", "done")
        res_done = runner_done.wait_for_conclusion("orc-x7", "w1:p1", lambda: None, "implement")
        self.assertEqual(res_done.kind, "stalled")
        self.assertEqual(clock_done["sleeps"], [60.0, 30.0])
        self.assertEqual(sum(clock_done["sleeps"]), 90.0)
        self.assertIn("stalled in done for 90.0s", runner_done.log_file.read_text(encoding="utf-8"))

        runner_idle = self._make_runner(poll_interval=10.0)
        clock_idle = self._attach_fake_clock(runner_idle)
        fake_herdr.set_status(self.herdr, "orc-x7", "idle")
        res_idle = runner_idle.wait_for_conclusion("orc-x7", "w1:p1", lambda: None, "implement")
        self.assertEqual(res_idle.kind, "stalled")
        self.assertGreater(sum(clock_idle["sleeps"]), 90.0)
        self.assertEqual(sum(clock_idle["sleeps"]), 600.0)
        self.assertIn("stalled in idle for 600.0s", runner_idle.log_file.read_text(encoding="utf-8"))

    def test_status_change_between_idle_and_done_resets_stall_timer(self):
        runner = self._make_runner(poll_interval=10.0)
        fake_herdr.set_status(self.herdr, "orc-x7", "idle")

        def flip_to_done(elapsed, _count):
            if elapsed >= 120.0:
                fake_herdr.set_status(self.herdr, "orc-x7", "done")

        clock_state = self._attach_fake_clock(runner, on_sleep=flip_to_done)
        res = runner.wait_for_conclusion("orc-x7", "w1:p1", lambda: None, "implement")
        self.assertEqual(res.kind, "stalled")
        # 120s idle + fresh 90s done = 210s total
        self.assertEqual(clock_state["sleeps"], [60.0, 60.0, 60.0, 30.0])
        self.assertEqual(sum(clock_state["sleeps"]), 210.0)

        # done 态下屏幕文本变化也重置 90s 计时（60s + 新屏幕 90s = 150s）。
        runner_change = self._make_runner(poll_interval=10.0)
        fake_herdr.set_status(self.herdr, "orc-x7", "done")
        fake_herdr.set_screen(self.herdr, "w1:p1", "initial done screen\n")

        def update_screen(elapsed, _count):
            if elapsed >= 60.0:
                fake_herdr.set_screen(self.herdr, "w1:p1", "updated done screen\n")

        clock_change = self._attach_fake_clock(runner_change, on_sleep=update_screen)
        res_change = runner_change.wait_for_conclusion("orc-x7", "w1:p1", lambda: None, "implement")
        self.assertEqual(res_change.kind, "stalled")
        self.assertEqual(clock_change["sleeps"], [60.0, 60.0, 30.0])
        self.assertEqual(sum(clock_change["sleeps"]), 150.0)

    def test_working_and_done_with_background_tasks_do_not_trigger_stall(self):
        # working 不触发 stall（走过 650s 仍等，直到交出结论）
        runner_work = self._make_runner(poll_interval=10.0)
        clock_work = self._attach_fake_clock(runner_work)
        fake_herdr.set_status(self.herdr, "orc-x7", "working")
        res_work = runner_work.wait_for_conclusion(
            "orc-x7",
            "w1:p1",
            lambda: "DONE abc" if (clock_work["now"] - 1000.0) >= 650.0 else None,
            "implement",
        )
        self.assertEqual(res_work.kind, "conclusion")
        self.assertEqual(res_work.payload, "DONE abc")

        # done 但带 Claude 后台任务豁免，在 90s 和 600s 均不触发 stall
        runner_bg = self._make_runner(poll_interval=10.0)
        clock_bg = self._attach_fake_clock(runner_bg)
        fake_herdr.set_status(self.herdr, "orc-x7", "done")
        fake_herdr.set_screen(self.herdr, "w1:p1", "working\n───\n⏵⏵ 1 shell\n")
        res_bg = runner_bg.wait_for_conclusion(
            "orc-x7",
            "w1:p1",
            lambda: "DONE def" if (clock_bg["now"] - 1000.0) >= 660.0 else None,
            "implement",
        )
        self.assertEqual(res_bg.kind, "conclusion")
        self.assertEqual(res_bg.payload, "DONE def")


if __name__ == "__main__":
    unittest.main()
