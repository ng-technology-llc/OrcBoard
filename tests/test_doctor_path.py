"""`orcboard doctor` 检查 PATH 上的 `orcboard` 是否指向主检出（#122）。

每条用例都在临时目录里现建 Git 仓库与工作树，把检出里的 `orcboard` 和 `tools/doctor.py` 拷进去，
经 `tests.support.run.run` 以独立子进程运行 `orcboard doctor`，只断言 `orcboard on PATH` 这一行。
"""

import shutil
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github, fake_herdr, run


def _unused_port():
    """绑定并立即释放一个本机空闲端口，避免 doctor 去问线上看板。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return str(sock.getsockname()[1])


def _copy_doctor(dest):
    """拷贝 `orcboard`、`tools/doctor.py` 及入口依赖的 `orc/`、`common/`、`readonly.py` 到临时检出。"""
    dest.mkdir(parents=True, exist_ok=True)
    orcboard_dst = dest / "orcboard"
    shutil.copy2(run.CHECKOUT / "orcboard", orcboard_dst)
    orcboard_dst.chmod(0o755)
    for pkg in ("orc", "common"):
        shutil.copytree(
            run.CHECKOUT / pkg,
            dest / pkg,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            dirs_exist_ok=True,
        )
    shutil.copy2(run.CHECKOUT / "readonly.py", dest / "readonly.py")
    tools_dir = dest / "tools"
    tools_dir.mkdir(exist_ok=True)
    shutil.copy2(run.CHECKOUT / "tools" / "doctor.py", tools_dir / "doctor.py")


def _git(cwd, *args):
    done = run.run(["git", *args], cwd=cwd)
    if done.code != 0:
        raise AssertionError(f"git {' '.join(args)} 失败（退出 {done.code}）：{done.err}")
    return done.out


def _init_repo(repo_dir):
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init")
    _copy_doctor(repo_dir)
    _git(repo_dir, "add", "orcboard", "tools/doctor.py", "orc", "common", "readonly.py")
    _git(repo_dir, "commit", "-m", "init")


def _path_lines(output):
    matches = []
    for line in output.splitlines():
        _, sep, rest = line.partition(": ")
        if sep and (rest == "orcboard on PATH" or rest.startswith("orcboard on PATH — ")):
            matches.append(line)
    return matches


class DoctorPathTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(run.clear_fakes)
        tmp_dir = tempfile.TemporaryDirectory(prefix="doctor-path-")
        self.addCleanup(tmp_dir.cleanup)
        self.tmp = Path(tmp_dir.name).resolve()
        fake_herdr.install_fake_herdr(fake_herdr.new_world(self.tmp / "herdr-state.json"))
        fake_github.install_fake_gh(fake_github.new_world(self.tmp / "gh-state.json"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.main_repo = self.tmp / "main-repo"
        _init_repo(self.main_repo)
        self.worktree = self.tmp / "worktree"
        _git(self.main_repo, "worktree", "add", "-b", "wt", str(self.worktree))

    def _run_doctor(self, start):
        done = run.run(
            [sys.executable, start / "orcboard", "doctor"],
            cwd=start,
            env={"HOME": str(self.home), "ORCBOARD_PORT": _unused_port()},
            path_first=[self.bin_dir],
        )
        lines = _path_lines(done.out)
        self.assertEqual(
            len(lines),
            1,
            f"期望恰好一行 orcboard on PATH，实际 {lines!r}\nstdout:\n{done.out}\nstderr:\n{done.err}",
        )
        return lines[0]

    def test_path_points_to_main_checkout_reports_ok(self):
        (self.bin_dir / "orcboard").symlink_to(self.main_repo / "orcboard")
        line = self._run_doctor(self.main_repo)
        self.assertEqual(line, f"ok: orcboard on PATH — {self.main_repo}")

    def test_path_points_to_main_checkout_from_worktree_reports_ok(self):
        (self.bin_dir / "orcboard").symlink_to(self.main_repo / "orcboard")
        line = self._run_doctor(self.worktree)
        self.assertEqual(line, f"ok: orcboard on PATH — {self.main_repo}")

    def test_path_points_to_worktree_reports_warn(self):
        (self.bin_dir / "orcboard").symlink_to(self.worktree / "orcboard")
        line = self._run_doctor(self.main_repo)
        self.assertTrue(line.startswith("warn: orcboard on PATH — "), line)
        self.assertIn("工作树", line)
        self.assertIn(str(self.worktree), line)
        self.assertIn(str(self.main_repo), line)

    def test_path_points_to_other_repo_reports_missing(self):
        other_repo = self.tmp / "other-repo"
        _init_repo(other_repo)
        (self.bin_dir / "orcboard").symlink_to(other_repo / "orcboard")
        line = self._run_doctor(self.main_repo)
        self.assertTrue(line.startswith("missing: orcboard on PATH — "), line)
        self.assertIn(str(other_repo), line)
        self.assertIn("不是本仓库", line)

    def test_path_points_outside_git_reports_missing(self):
        outside = self.tmp / "outside"
        _copy_doctor(outside)
        (self.bin_dir / "orcboard").symlink_to(outside / "orcboard")
        line = self._run_doctor(self.main_repo)
        self.assertTrue(line.startswith("missing: orcboard on PATH — "), line)
        self.assertIn(str(outside), line)
        self.assertIn("不是本仓库", line)

    def test_missing_orcboard_on_path_reports_warn(self):
        line = self._run_doctor(self.main_repo)
        self.assertTrue(line.startswith("warn: orcboard on PATH — "), line)
        self.assertIn("找不到", line)

    def test_non_git_checkout_cannot_resolve_main_reports_warn(self):
        export_dir = self.tmp / "export"
        _copy_doctor(export_dir)
        (self.bin_dir / "orcboard").symlink_to(self.main_repo / "orcboard")
        line = self._run_doctor(export_dir)
        self.assertEqual(line, "warn: orcboard on PATH — 算不出主检出")


class DoctorIsolationAndMultiRootTest(unittest.TestCase):
    @staticmethod
    def _load_doctor():
        import importlib.util

        repo_root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("doctor_iso_under_test", repo_root / "tools" / "doctor.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, repo_root

    def test_empty_temp_repo_does_not_leak_real_checkout(self):
        import subprocess
        from unittest import mock
        import readonly

        doctor, real_root = self._load_doctor()
        with tempfile.TemporaryDirectory(prefix="doctor-iso-") as tmp:
            root = Path(tmp)
            home = root / "home"
            empty_repo = root / "empty-repo"
            home.mkdir()
            empty_repo.mkdir()
            with mock.patch.object(readonly, "ENABLED", True):
                results = doctor.check_all(
                    home=home,
                    repo=empty_repo,
                    which_fn=lambda name: "/fake/bin/hc" if name == "hc" else None,
                    runner=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", ""),
                    python=sys.executable,
                    version_info=(3, 12, 0),
                    quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
                    http_get=lambda *args, **kwargs: None,
                    platform="linux",
                    env={"HOME": str(home), "ORCBOARD_READONLY": "1"},
                )

        by_name = {r.name: r for r in results}
        self.assertEqual(by_name["skill lead"].status, "missing")
        self.assertNotIn(str(real_root), by_name["skill lead"].detail)
        self.assertIn(str(empty_repo), by_name["skill lead"].detail)
        self.assertEqual(by_name["lead roles"].status, "missing")
        self.assertNotIn(str(real_root), by_name["lead roles"].detail)
        self.assertNotIn("skill herdr", by_name)

    def test_multi_root_pool_and_vault_hint_without_claude_dir(self):
        import subprocess

        doctor, _ = self._load_doctor()
        with tempfile.TemporaryDirectory(prefix="doctor-roots-") as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            home.mkdir()
            repo.mkdir()
            (repo / "skills" / "lead" / "scripts").mkdir(parents=True)
            (repo / "skills" / "lead" / "SKILL.md").write_text("# lead\n", encoding="utf-8")
            (repo / "skills" / "lead" / "scripts" / "roles.py").write_text("# roles\n", encoding="utf-8")
            pool = home / ".agents" / "skills" / "account-pool" / "scripts" / "pool.py"
            pool.parent.mkdir(parents=True)
            pool.write_text("# pool\n", encoding="utf-8")
            vault = home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py"
            vault.parent.mkdir(parents=True)
            vault.write_text("# vault\n", encoding="utf-8")
            (home / ".codex").mkdir(exist_ok=True)
            (home / ".codex" / "config.toml").write_text(
                'model_provider = "p"\n[model_providers.p.auth]\ncommand = "/bin/true"\n',
                encoding="utf-8",
            )

            skill_res = doctor.check_skills(home, repo=repo, env={"HOME": str(home)}, herdr_active=False)
            pool_line = next(r for r in skill_res if r.name == "skill account-pool")
            self.assertEqual((pool_line.status, pool_line.detail), ("ok", str(pool)))
            self.assertEqual(doctor.check_account_pool(home, env={"HOME": str(home)})[0].detail, str(pool))

            auth_res = doctor.check_codex_auth(
                home,
                runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""),
                quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
                which_fn=lambda n: None,
                platform="linux",
                env={"HOME": str(home)},
            )
            self.assertIn(str(vault), auth_res[0].detail)


if __name__ == "__main__":
    unittest.main()
