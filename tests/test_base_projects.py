"""orc/base/projects.py 的行为与引用约束测试（#128）。"""

import importlib
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"


def _load(name: str):
    """按名字导入模块；模块不存在时返回 None，让用例显式失败。"""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name not in ("orc", "orc.base", name):
            raise
        return None


def _make_repo(path: Path) -> Path:
    (path / ".git").mkdir(parents=True)
    return path


def _write_charter(coord_dir: Path, prefix: str) -> None:
    coord_dir.mkdir(parents=True, exist_ok=True)
    (coord_dir / "lead.md").write_text(f"Worker prefix: {prefix}\n", encoding="utf-8")


class BaseProjectsTest(unittest.TestCase):
    def _require_projects(self):
        projects = _load("orc.base.projects")
        if projects is None:
            self.fail("orc/base/projects.py 还没有：找仓库与认前缀的底座未建")
        return projects

    def _build_workspace(self):
        tmp = Path(tempfile.mkdtemp(prefix="base-projects-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        ws = tmp / "ws"
        ws.mkdir()
        alpha = _make_repo(ws / "alpha")
        beta = _make_repo(ws / "beta")
        gamma = _make_repo(ws / "gamma")
        notrepo = ws / "notrepo"
        notrepo.mkdir()

        _write_charter(alpha / ".scratch" / "coord", "orc")
        _write_charter(beta / ".claude" / "coord", "dup")
        _write_charter(beta / ".scratch" / "coord", "zzz")
        _write_charter(gamma / ".scratch" / "coord", "dup")
        return tmp, ws, alpha, beta, gamma, notrepo

    def test_workspace_repos_charter_prefixes_and_paths(self):
        """同组兄弟仓库、唯一前缀识别、协作目录选择、工作树拆解与非仓库返回 None。"""
        projects = self._require_projects()
        _tmp, ws, alpha, beta, gamma, notrepo = self._build_workspace()
        sub = alpha / ".claude" / "worktrees" / "orc-7" / "sub"
        sub.mkdir(parents=True)

        self.assertEqual(
            [repo.name for repo in projects.workspace_repos(sub)],
            ["alpha", "beta", "gamma"],
        )
        self.assertEqual(
            projects.charter_prefixes(projects.workspace_repos(alpha)),
            {"orc": alpha},
        )
        self.assertEqual(projects.coord_dir_for(beta), beta / ".claude" / "coord")
        self.assertEqual(projects.coord_dir_for(alpha), alpha / ".scratch" / "coord")
        self.assertEqual(
            projects.split_worktree_path(alpha / ".claude" / "worktrees" / "orc-7"),
            (alpha, "orc-7"),
        )
        self.assertEqual(
            projects.split_worktree_path(ws / "alpha-wt" / "orc-8"),
            (alpha, "orc-8"),
        )
        self.assertIsNone(projects.find_repo(notrepo))

    def test_linked_worktree_gitdir_resolves_main_checkout(self):
        """带 .git 文件与 commondir 的工作树能反查到主检出目录。"""
        projects = self._require_projects()
        tmp, _ws, alpha, _beta, _gamma, _notrepo = self._build_workspace()

        worktree = tmp / "w1"
        worktree.mkdir()
        git_wt_dir = alpha / ".git" / "worktrees" / "w1"
        git_wt_dir.mkdir(parents=True)
        (git_wt_dir / "commondir").write_text("../..\n", encoding="utf-8")
        (worktree / ".git").write_text(f"gitdir: {git_wt_dir}\n", encoding="utf-8")

        self.assertEqual(projects.find_main_checkout(worktree), alpha)
        self.assertEqual(projects.find_repo(worktree), alpha)

    def test_reexports_share_same_objects(self):
        """reclaim、audit 与 cleanup 转引用的函数和正则与底座是同一个对象。"""
        projects = self._require_projects()
        saved_path = list(sys.path)
        self.addCleanup(sys.path.__setitem__, slice(None), saved_path)
        if str(SCRIPTS) not in sys.path:
            sys.path.insert(0, str(SCRIPTS))

        import audit
        import cleanup
        import reclaim

        self.assertIs(reclaim.workspace_repos, projects.workspace_repos)
        self.assertIs(audit.charter_prefixes, projects.charter_prefixes)
        self.assertIs(reclaim.coord_dir_for, projects.coord_dir_for)
        self.assertIs(reclaim.CHARTER_PREFIX_RE, projects.CHARTER_PREFIX_RE)
        self.assertIs(reclaim.find_repo, projects.find_repo)
        self.assertIs(reclaim.split_worktree_path, projects.split_worktree_path)
        self.assertIs(reclaim.find_main_checkout, projects.find_main_checkout)
        self.assertIs(reclaim.charter_prefixes, projects.charter_prefixes)
        self.assertIs(reclaim.charter_prefix, projects.charter_prefix)
        self.assertIs(audit.workspace_repos, projects.workspace_repos)
        self.assertIs(cleanup.workspace_repos, projects.workspace_repos)
        self.assertIs(cleanup.charter_prefixes, projects.charter_prefixes)
        self.assertIs(cleanup.coord_dir_for, projects.coord_dir_for)


if __name__ == "__main__":
    unittest.main()
