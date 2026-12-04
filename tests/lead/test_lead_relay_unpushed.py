"""接力不把分离头上评审的试合入当成未推送提交（#179）。

测试在临时目录里用真实 git 建一个裸仓库和克隆，`Relay` 照 `tests/lead/test_lead_relay.py`
的 `relay_for_issue` 搭建并保留真实的 `run_cmd`（不打桩），验证 `_worktree_has_unpushed_changes`
对分离头上四种情况的返回值：
- 仅做了目标分支试合入（合并提交）：返回 `(False, "")`；
- 分离头上做了普通提交：返回 `(True, "unpushed commits")`；
- 试合入以后又做了普通提交：返回 `(True, "unpushed commits")`；
- 试合入以后有未提交的改动：返回 `(True, "uncommitted changes")`。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"

sys.path.insert(0, str(SCRIPTS))
import relay  # noqa: E402

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
DISPATCH_SETTINGS = {
    "privacy": "required",
    "required_checks": ["test", "drive"],
    "skippable_checks": ["lead-slow"],
}


def path_without_shims():
    """当前 PATH 去掉各份技能副本的外壳目录，避免测试经过本机已安装的 shim。"""
    return [
        directory
        for directory in os.environ.get("PATH", "").split(os.pathsep)
        if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))
    ]


class DetachedUnpushedChangesTest(unittest.TestCase):
    """验证 `_worktree_has_unpushed_changes` 在分离头上区分试合入与真实改动。"""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-unpushed-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.made = 0
        xdg_dir = self.tmp / "xdg"
        xdg_dir.mkdir()
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in GIT_HOOK_VARS and not key.startswith(("LEAD_", "HERDR_", "GIT_CONFIG"))
        }
        env["PATH"] = os.pathsep.join(path_without_shims() or ["/usr/local/bin", "/usr/bin", "/bin"])
        env["HOME"] = str(self.tmp)
        env["XDG_CONFIG_HOME"] = str(xdg_dir)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.git_env = {
            **env,
            "GIT_AUTHOR_NAME": "relay-test",
            "GIT_AUTHOR_EMAIL": "relay-test@example.invalid",
            "GIT_COMMITTER_NAME": "relay-test",
            "GIT_COMMITTER_EMAIL": "relay-test@example.invalid",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        }

    def _git(self, cwd, *args):
        """以固定作者和提交者环境变量运行真实 git，不读本机 git 配置。"""
        res = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=self.git_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode != 0:
            self.fail(f"git {' '.join(args)} 失败（退出 {res.returncode}）：{res.stderr.strip()}")
        return res.stdout.strip()

    def relay_for_issue(self, issue):
        """照 `test_lead_relay.py` 的 `relay_for_issue` 搭建接力对象，保留真实的 `run_cmd`。"""
        self.made += 1
        base = self.tmp / f"relay{self.made}"
        repo = base / "storefront"
        coord = base / "coord"
        worktrees = base / "worktrees"
        for directory in (repo, coord, worktrees / f"orc-x{issue}"):
            directory.mkdir(parents=True)
        (coord / "dispatch.json").write_text(json.dumps(DISPATCH_SETTINGS, indent=2), encoding="utf-8")
        args = argparse.Namespace(
            issue=issue,
            prefix="orc",
            repo=repo,
            target="dev",
            worktree_root=worktrees,
            risk="high",
            impl_agent="",
            impl_account="",
            impl_model="",
            impl_effort="",
            pin=None,
            pick=None,
            start="test-writer",
            max_rounds=2,
            coord_dir=coord,
            workspace="w1",
            poll_interval=10.0,
            dispatch_max_retries=12,
        )
        return relay.Relay(args), base

    def _commit_file(self, repo, filename, content, message):
        """在仓库里写一个文件并提交。"""
        (repo / filename).write_text(content, encoding="utf-8")
        self._git(repo, "add", filename)
        self._git(repo, "commit", "-m", message)

    def _setup_detached_clone(self, issue):
        """建一个含 `issue-<单号>` 与 `dev` 分叉远端的裸仓库，以及停在 `origin/issue-<单号>` 分离头上的克隆。"""
        runner, base = self.relay_for_issue(issue)
        origin = base / "origin.git"
        seed = base / "seed"
        clone = base / "clone"
        self._git(base, "init", "--bare", "-b", "dev", str(origin))
        self._git(base, "init", "-b", "dev", str(seed))
        self._commit_file(seed, "base.txt", "base\n", "base commit")
        self._git(seed, "remote", "add", "origin", str(origin))
        self._git(seed, "push", "-u", "origin", "dev")

        self._git(seed, "checkout", "-b", f"issue-{issue}")
        self._commit_file(seed, "issue.txt", "issue\n", "issue commit")
        self._git(seed, "push", "-u", "origin", f"issue-{issue}")

        self._git(seed, "checkout", "dev")
        self._commit_file(seed, "dev.txt", "dev\n", "dev commit")
        self._git(seed, "push", "origin", "dev")

        self._git(base, "clone", str(origin), str(clone))
        self._git(clone, "checkout", "--detach", f"origin/issue-{issue}")
        return runner, clone

    def test_trial_merge_on_detached_head_is_not_unpushed(self):
        """试合入不算：分离头停在 `origin/issue-<单号>` 上合入 `origin/dev`，返回 `(False, "")`。"""
        runner, clone = self._setup_detached_clone(179)
        self._git(clone, "merge", "--no-edit", "origin/dev")
        self.assertEqual(runner._worktree_has_unpushed_changes(clone), (False, ""))

    def test_normal_commit_on_detached_head_is_unpushed(self):
        """自己的提交照旧算：分离头上做一个普通提交，返回 `(True, "unpushed commits")`。"""
        runner, clone = self._setup_detached_clone(180)
        self._commit_file(clone, "local.txt", "local\n", "local commit")
        self.assertEqual(runner._worktree_has_unpushed_changes(clone), (True, "unpushed commits"))

    def test_normal_commit_after_trial_merge_is_unpushed(self):
        """试合入以后又提交：先试合入再做一个普通提交，返回 `(True, "unpushed commits")`。"""
        runner, clone = self._setup_detached_clone(181)
        self._git(clone, "merge", "--no-edit", "origin/dev")
        self._commit_file(clone, "local.txt", "local\n", "local commit after merge")
        self.assertEqual(runner._worktree_has_unpushed_changes(clone), (True, "unpushed commits"))

    def test_uncommitted_change_after_trial_merge_is_dirty(self):
        """试合入以后有未提交的改动：先试合入再改一个文件不提交，返回 `(True, "uncommitted changes")`。"""
        runner, clone = self._setup_detached_clone(182)
        self._git(clone, "merge", "--no-edit", "origin/dev")
        (clone / "issue.txt").write_text("edited without commit\n", encoding="utf-8")
        self.assertEqual(runner._worktree_has_unpushed_changes(clone), (True, "uncommitted changes"))


if __name__ == "__main__":
    unittest.main()
