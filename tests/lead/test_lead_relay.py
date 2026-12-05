"""外发拦截在异常情况下不放行（#3）：自动流程给工人开窗口（`relay.py:2705`）。

`relay.py` 的 `load_guard_env` 调 `roles.privacy_guard_env`，接住它的拒绝后叫醒领队、不开窗口。
这张单不改 `relay.py`，但 `privacy_guard_env` 多了「缺文件也拒绝」，这里要看到新的拒绝真的传到了。

拦截目录经 `roles.SHIM_DIR` 注入（临时目录里的一份拷贝，`gh`、`git` 拷自检出里的 `skills/lead/scripts/shim/`）。
接力对象是真的 `relay.Relay`，只有它跑命令的 `run_cmd` 换成桩（记下 `herdr tab create`）。
标着「保持」的行今天就是通过的；其余的行今天不通过，等实现。

文件后半是 #45：合入时转记工人交活留言里的 `测试问题：` 行，以及评审打回分类认到第 6 类。
"""

import argparse
import contextlib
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

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"

sys.path.insert(0, str(SCRIPTS))
import relay  # noqa: E402

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# 项目的 dispatch.json 里除了 privacy 还有别的设置，照真的样子写两项。
DISPATCH_SETTINGS = {"privacy": "required", "required_checks": ["test", "drive"], "skippable_checks": ["lead-slow"]}


def names_file(name):
    """报错里出现了这个文件名（整词：前后不是字母、数字、下划线）。"""
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")


def tab_env(cmd):
    """`herdr tab create` 里用 --env 带给新窗口的变量。"""
    env = {}
    for index, word in enumerate(cmd[:-1]):
        if word == "--env":
            key, _, value = cmd[index + 1].partition("=")
            env[key] = value
    return env


class WorkerTabTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.made = 0
        # 环境里和本机有关的都拿掉：已装的外壳目录、LEAD_*（含 LEAD_PRIVACY）、钩子带进来的 GIT_*。
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith("LEAD_")}
        env["PATH"] = os.pathsep.join(["/usr/local/bin", "/usr/bin", "/bin"])
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def relay_for_issue(self, issue):
        """一个刚起步的接力：协调目录、仓库、工作树都在临时目录里；run_cmd 换成记账的桩。"""
        self.made += 1
        base = self.tmp / f"relay{self.made}"
        repo = base / "storefront"
        coord = base / "coord"
        worktrees = base / "worktrees"
        for directory in (repo, coord, worktrees / f"orc-x{issue}"):
            directory.mkdir(parents=True)
        (coord / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")
        args = argparse.Namespace(
            issue=issue, prefix="orc", repo=repo, target="dev", worktree_root=worktrees, risk="high",
            impl_agent="", impl_account="", impl_model="", impl_effort="", pin=None, pick=None,
            start="test-writer", max_rounds=2, coord_dir=coord, workspace="w1", poll_interval=10.0,
            dispatch_max_retries=12,
        )
        runner = relay.Relay(args)
        commands = []

        def run_cmd(cmd, *_args, **_kwargs):
            commands.append([str(part) for part in cmd])
            reply = {"result": {"tab": {"tab_id": "w1:t9"}, "root_pane": {"pane_id": "w1:p9"}}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(reply), "")

        runner.run_cmd = run_cmd
        return runner, commands, coord, worktrees / f"orc-x{issue}"

    def test_worker_tab_is_not_opened_when_a_shim_file_is_missing(self):
        """验收：拦截目录缺文件时，自动流程给工人开窗口这一处也被拒。
        不开窗口，叫醒领队（`wake: error …`，退出非 0），叫醒的话里有缺的文件名。"""
        for issue, name in ((7, "gh"), (8, "git")):
            with self.subTest(拦截目录=f"缺 {name}"):
                runner, commands, coord, worktree = self.relay_for_issue(issue)
                shim = self.shim(drop=(name,))
                printed = io.StringIO()
                stopped = None
                with mock.patch.object(relay.lead_roles, "SHIM_DIR", shim), contextlib.redirect_stdout(printed):
                    try:
                        runner.open_tab(f"orc-t{issue}", worktree)
                    except SystemExit as error:
                        stopped = error
                opened = [cmd for cmd in commands if cmd[:3] == ["herdr", "tab", "create"]]
                self.assertEqual(len(opened), 0, f"缺 {name}：拦截目录不起作用，工人的窗口不许开")
                self.assertIsNotNone(stopped, f"缺 {name}：接力要停下来叫醒领队")
                self.assertNotIn(stopped.code, (0, None))
                woke = [line for line in printed.getvalue().splitlines() if line.startswith("wake: error")]
                self.assertEqual(len(woke), 1, f"要有一行 wake: error；输出：{printed.getvalue()!r}")
                self.assertRegex(woke[0].replace(str(shim), "<拦截目录>"), names_file(name),
                                 f"叫醒的话里要有文件名 {name}")
                state = json.loads((coord / f"relay-{issue}.json").read_text(encoding="utf-8"))
                self.assertEqual(state.get("step"), "woken")

        # 保持：拦截目录完整时窗口照开，带上 LEAD_PRIVACY，PATH 以拦截目录开头且只出现一次。
        with self.subTest(拦截目录="完整（保持）"):
            runner, commands, _coord, worktree = self.relay_for_issue(9)
            shim = self.shim()
            already = os.pathsep.join(["/usr/local/bin", str(shim), "/usr/bin", "/bin"])
            with mock.patch.dict(os.environ, {"PATH": already}), \
                    mock.patch.object(relay.lead_roles, "SHIM_DIR", shim):
                done = runner.open_tab("orc-t9", worktree)
            self.assertEqual(done.returncode, 0)
            opened = [cmd for cmd in commands if cmd[:3] == ["herdr", "tab", "create"]]
            self.assertEqual(len(opened), 1)
            self.assertEqual(tab_env(opened[0]), {
                "LEAD_PRIVACY": "required",
                "PATH": os.pathsep.join([str(shim), "/usr/local/bin", "/usr/bin", "/bin"]),
            })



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


if __name__ == "__main__":
    unittest.main()
