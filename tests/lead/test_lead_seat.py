"""外发拦截在异常情况下不放行（#3）：接班领队开窗口（`seat.py:450`）。

`seat.py` 的 `open_successor_pane` 调 `roles.privacy_guard_env`，接住它的拒绝后不开窗口、把原因交回去。
这张单不改 `seat.py`，但 `privacy_guard_env` 多了「缺文件也拒绝」，这里要看到新的拒绝真的传到了。

拦截目录经 `roles.SHIM_DIR` 注入（临时目录里的一份拷贝，`gh`、`git` 拷自检出里的 `skills/lead/scripts/shim/`）。
`herdr` 是桩（记下每次调用），`git` 是本机真的 git：协调目录是从临时仓库里找出来的。
标着「保持」的行今天就是通过的；其余的行今天不通过，等实现。
"""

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
import seat  # noqa: E402

REAL_RUN = subprocess.run
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300
# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# 项目的 dispatch.json 里除了 privacy 还有别的设置，照真的样子写两项。
DISPATCH_SETTINGS = {"privacy": "required", "required_checks": ["test", "drive"], "skippable_checks": ["lead-slow"]}


def names_file(name):
    """报错里出现了这个文件名（整词：前后不是字母、数字、下划线）。"""
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")


def path_without_shims():
    """当前 PATH 去掉各份技能副本的外壳目录：测试不经过本机已安装的那份。"""
    return [directory for directory in os.environ.get("PATH", "").split(os.pathsep)
            if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))]


def tab_env(cmd):
    """`herdr tab create` 里用 --env 带给新窗口的变量。"""
    env = {}
    for index, word in enumerate(cmd[:-1]):
        if word == "--env":
            key, _, value = cmd[index + 1].partition("=")
            env[key] = value
    return env


class SuccessorTabTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-seat-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.made = 0
        # 环境里和本机有关的都拿掉：已装的外壳目录、LEAD_*（含 LEAD_PRIVACY）、钩子带进来的 GIT_*。
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith("LEAD_")}
        env["PATH"] = os.pathsep.join(path_without_shims())
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["HERDR_WORKSPACE_ID"] = "w1"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        git = shutil.which("git")
        if git is None:
            self.fail("PATH 里没有 git，测试建不了仓库")
        # 项目的主检出：协调目录在它的 .scratch/coord 里。
        self.repo = self.tmp / "storefront"
        coord = self.repo / ".scratch" / "coord"
        coord.mkdir(parents=True)
        done = REAL_RUN([git, "init", "-q", "-b", "main"], cwd=self.repo, capture_output=True, text=True,
                        timeout=TIMEOUT)
        if done.returncode != 0:
            self.fail(f"测试自己的 git init 失败：{done.stderr.strip()}")
        (coord / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")
        (coord / "seat.json").write_text(
            json.dumps({"workspace_id": "w1", "pane": "w1:p1", "name": "lead"}, indent=2), encoding="utf-8")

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

    def open_successor(self, shim, path=None):
        """开一次接班领队的窗口，返回（窗格, 原因, 记下的 herdr 调用）。"""
        calls = []

        def run(cmd, *args, **kwargs):
            if not isinstance(cmd, (list, tuple)) or not cmd or cmd[0] != "herdr":
                return REAL_RUN(cmd, *args, **kwargs)
            calls.append([str(part) for part in cmd])
            reply = {"result": {"tab": {"tab_id": "w1:t9"}, "root_pane": {"pane_id": "w1:p9"}}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(reply), "")

        changed = {} if path is None else {"PATH": path}
        with mock.patch.dict(os.environ, changed), mock.patch.object(seat.roles, "SHIM_DIR", shim), \
                mock.patch.object(subprocess, "run", run):
            pane, reason = seat.open_successor_pane(str(self.repo), "lead-next")
        return pane, reason, calls

    def test_successor_tab_is_not_opened_when_a_shim_file_is_missing(self):
        """验收：拦截目录缺文件时，接班领队开窗口这一处也被拒。不开窗口，交回的原因里有缺的文件名。"""
        for name in ("gh", "git"):
            with self.subTest(拦截目录=f"缺 {name}"):
                shim = self.shim(drop=(name,))
                pane, reason, calls = self.open_successor(shim)
                opened = [cmd for cmd in calls if cmd[:3] == ["herdr", "tab", "create"]]
                self.assertEqual(len(opened), 0, f"缺 {name}：拦截目录不起作用，接班领队的窗口不许开")
                self.assertIsNone(pane)
                self.assertRegex((reason or "").replace(str(shim), "<拦截目录>"), names_file(name),
                                 f"交回的原因里要有文件名 {name}")

        # 保持：拦截目录完整时窗口照开，带上 LEAD_PRIVACY，PATH 以拦截目录开头且只出现一次。
        with self.subTest(拦截目录="完整（保持）"):
            shim = self.shim()
            already = os.pathsep.join([*path_without_shims(), str(shim)])
            pane, reason, calls = self.open_successor(shim, already)
            self.assertEqual((pane, reason), ("w1:p9", None))
            opened = [cmd for cmd in calls if cmd[:3] == ["herdr", "tab", "create"]]
            self.assertEqual(len(opened), 1)
            self.assertEqual(tab_env(opened[0]), {
                "LEAD_PRIVACY": "required",
                "PATH": os.pathsep.join([str(shim), *path_without_shims()]),
            })


if __name__ == "__main__":
    unittest.main()
