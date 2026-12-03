"""外发拦截在异常情况下不放行（#3）：自动流程给工人开窗口（`relay.py:2705`）。

`relay.py` 的 `load_guard_env` 调 `roles.privacy_guard_env`，接住它的拒绝后叫醒领队、不开窗口。
这张单不改 `relay.py`，但 `privacy_guard_env` 多了「缺文件也拒绝」，这里要看到新的拒绝真的传到了。

拦截目录经 `roles.SHIM_DIR` 注入（临时目录里的一份拷贝，`gh`、`git` 拷自检出里的 `skills/lead/scripts/shim/`）。
接力对象是真的 `relay.Relay`，只有它跑命令的 `run_cmd` 换成桩（记下 `herdr tab create`）。
标着「保持」的行今天就是通过的；其余的行今天不通过，等实现。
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


if __name__ == "__main__":
    unittest.main()
