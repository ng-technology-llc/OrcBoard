"""`tools/doctor.py` 的 `check_gh_auth` 经底座 `github.call` 检查 `gh auth status` 的测试（#168）。"""

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import readonly
from orc.base import github

ROOT = Path(__file__).resolve().parent.parent
DOCTOR_PATH = ROOT / "tools" / "doctor.py"


def load_doctor():
    """照 tests/test_check_layers.py 用 spec_from_file_location 载入 tools/doctor.py。"""
    spec = importlib.util.spec_from_file_location("doctor_under_test", DOCTOR_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


doctor = load_doctor()


class DoctorGhAuthTest(unittest.TestCase):
    def test_gh_missing_on_path_returns_missing_without_calling_gh_call(self):
        called = []

        def fake_gh_call(argv, **kwargs):
            called.append((argv, kwargs))
            return github.Result(argv=tuple(argv), returncode=0, stdout="", stderr="", kind=None)

        for empty in (None, ""):
            with self.subTest(empty=empty):
                results = doctor.check_gh_auth(lambda name: empty, gh_call=fake_gh_call)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0].line(), "missing: gh auth — 先装 gh，再 gh auth login")
        self.assertEqual(called, [])

    def test_gh_auth_ok_calls_github_with_bare_auth_status_args(self):
        recorded = []
        queried = []

        def which_fn(name):
            queried.append(name)
            return "/fake/bin/gh"

        def fake_gh_call(argv, **kwargs):
            recorded.append((list(argv), kwargs))
            return github.Result(argv=tuple(argv), returncode=0, stdout="", stderr="", kind=None)

        results = doctor.check_gh_auth(which_fn, gh_call=fake_gh_call)
        self.assertEqual(queried, ["gh"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].line(), "ok: gh auth — gh auth status 通过")
        self.assertEqual(recorded, [(["auth", "status"], {"timeout": doctor.TIMEOUT})])

    def test_gh_auth_nonzero_exit_returns_missing_with_exit_code(self):
        def fake_gh_call(argv, **kwargs):
            return github.Result(argv=tuple(argv), returncode=1, stdout="", stderr="not logged in", kind="auth")

        results = doctor.check_gh_auth(lambda name: "/fake/bin/gh", gh_call=fake_gh_call)
        self.assertEqual(len(results), 1)
        line = results[0].line()
        self.assertTrue(line.startswith("missing: gh auth — "), line)
        self.assertIn("退出码 1", line)

    def test_gh_auth_github_error_missing_returns_missing_unrunnable(self):
        for kind in ("missing", "timeout"):
            with self.subTest(kind=kind):
                def fake_gh_call(argv, **kwargs):
                    raise github.GitHubError("gh auth: failed", kind)

                results = doctor.check_gh_auth(lambda name: "/fake/bin/gh", gh_call=fake_gh_call)
                self.assertEqual(len(results), 1)
                line = results[0].line()
                self.assertTrue(line.startswith("missing: gh auth — "), line)
                self.assertIn("跑不起来", line)

    def test_gh_auth_github_error_readonly_returns_warn_without_missing(self):
        def fake_gh_call(argv, **kwargs):
            raise github.GitHubError("readonly: refused gh auth", "readonly")

        results = doctor.check_gh_auth(lambda name: "/fake/bin/gh", gh_call=fake_gh_call)
        self.assertEqual(len(results), 1)
        line = results[0].line()
        self.assertEqual(results[0].status, "warn")
        self.assertEqual(line, "warn: gh auth — 只读开关开着，没有查 gh 登录")
        self.assertIn("只读开关", line)
        self.assertNotIn("missing", line)

    def test_base_import_error_returns_missing_without_calling_gh_call(self):
        called = []

        def fake_gh_call(argv, **kwargs):
            called.append(argv)
            return github.Result(argv=tuple(argv), returncode=0, stdout="", stderr="", kind=None)

        with mock.patch.dict(sys.modules, {"orc.base": None, "orc.base.github": None}):
            results = doctor.check_gh_auth(lambda name: "/fake/bin/gh", gh_call=fake_gh_call)

        self.assertEqual(len(results), 1)
        line = results[0].line()
        self.assertTrue(line.startswith("missing: gh auth — "), line)
        self.assertIn("底座导入失败", line)
        self.assertEqual(called, [])

    def test_github_helper_inserts_repo_root_once_and_returns_module(self):
        root_str = str(ROOT)
        trimmed = [entry for entry in sys.path if entry != root_str]
        with mock.patch.object(sys, "path", list(trimmed)):
            mod1 = doctor._github()
            mod2 = doctor._github()
            self.assertIs(mod1, github)
            self.assertIs(mod2, github)
            self.assertEqual(sys.path.count(root_str), 1)

    def test_default_gh_call_uses_github_call_and_respects_readonly(self):
        with mock.patch.object(readonly, "ENABLED", True), contextlib.redirect_stdout(io.StringIO()):
            results = doctor.check_gh_auth(lambda name: "/fake/bin/gh")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].line(), "warn: gh auth — 只读开关开着，没有查 gh 登录")

    def test_check_all_calls_check_gh_auth_without_runner(self):
        runner_cmds = []

        def fake_runner(cmd):
            runner_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, "", "")

        with tempfile.TemporaryDirectory(prefix="doctor-check-all-") as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            home.mkdir()
            repo.mkdir()
            with mock.patch.object(readonly, "ENABLED", True), contextlib.redirect_stdout(io.StringIO()):
                results = doctor.check_all(
                    home=home,
                    repo=repo,
                    which_fn=lambda name: "/fake/bin/gh" if name == "gh" else None,
                    runner=fake_runner,
                    python=sys.executable,
                    version_info=(3, 12, 0),
                    quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
                    http_get=lambda *args, **kwargs: None,
                    platform="linux",
                )

        gh_auth_lines = [res.line() for res in results if res.name == "gh auth"]
        self.assertEqual(gh_auth_lines, ["warn: gh auth — 只读开关开着，没有查 gh 登录"])
        self.assertFalse(any(cmd and "gh" in str(cmd[0]) for cmd in runner_cmds), runner_cmds)


if __name__ == "__main__":
    unittest.main()
