"""提交前快检选择器（tools/check_fast_runner.py）与 AST 依赖解析（tools/test_deps.py）测试（#266）。"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TEST_DEPS = ROOT / "tools" / "test_deps.py"
FAST_RUNNER = ROOT / "tools" / "check_fast_runner.py"
RUN_PY_SHARDS = ROOT / "tools" / "run_py_shards.py"
CHECK_FAST = ROOT / "tools" / "check-fast.sh"
CHECK_ENV = ROOT / "tools" / "check-env.sh"
TIMEOUT = 120

GIT_HOOK_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

ISOLATION_ENV_VARS = (
    "LEAD_GROUP_SKIP",
    "PYTHONPATH",
    "PY_RESULTS_FILE",
    "PY_SHARDS_JOBS",
    "ORCBOARD_FAKE_BIN_LOG",
    "ORCBOARD_TEST_HOME",
    "ORCBOARD_STATE",
)


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _clean_child_env(tmp: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in GIT_HOOK_VARS + ISOLATION_ENV_VARS:
        env.pop(key, None)
    for key in [name for name in env if name.startswith("GIT_CONFIG")]:
        env.pop(key)
    (tmp / "home").mkdir(exist_ok=True)
    (tmp / "tmp").mkdir(exist_ok=True)
    env.update({
        "HOME": str(tmp / "home"),
        "XDG_CONFIG_HOME": str(tmp / "xdg-config"),
        "TMPDIR": str(tmp / "tmp"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHON": sys.executable,
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


class TempRepoCase(unittest.TestCase):
    """为每个测试用例提供隔离的临时目录。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-check-fast-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = _clean_child_env(self.tmp)

    def write(self, root: Path, rel: str, text: str) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class TestDepsTest(TempRepoCase):
    """tools/test_deps.py 的传递闭包、路径字面量引用、回退判定与真仓库校验。"""

    def _run_cli(self, group: str, root: Path, *changed: str) -> subprocess.CompletedProcess[str]:
        self.assertTrue(TEST_DEPS.is_file(), f"缺少 {TEST_DEPS}")
        return subprocess.run(
            [sys.executable, "-I", str(TEST_DEPS), "--group", group, "--root", str(root), *changed],
            cwd=str(ROOT),
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )

    def test_transitive_closure_and_init_edges(self):
        repo = self.tmp / "transitive"
        files = {
            "tests/__init__.py": "",
            "tests/support/__init__.py": '"""support package"""\n',
            "tests/support/leaf.py": "VALUE = 1\n",
            "tests/support/mid.py": (
                "from . import leaf\n\n"
                "def read_value():\n"
                "    import tests.support.leaf as mod\n"
                "    return mod.VALUE + leaf.VALUE\n"
            ),
            "tests/support/unused.py": "UNUSED = True\n",
            "tests/test_direct.py": "import unittest\nimport tests.support.leaf\n",
            "tests/test_trans.py": "import unittest\nfrom tests.support.mid import read_value\n",
            "tests/test_unrelated.py": "import unittest\n",
            "tests/lead/__init__.py": "",
            "tests/lead/test_lead_helper.py": "import unittest\nimport tests.support.mid\n",
            "tests/lead/test_lead_trans.py": "import unittest\nfrom tests.lead import test_lead_helper\n",
            "tests/lead/test_lead_plain.py": "import unittest\n",
        }
        for rel, text in files.items():
            self.write(repo, rel, text)

        self.assertTrue(TEST_DEPS.is_file(), f"缺少 {TEST_DEPS}")
        deps = _load_module(TEST_DEPS, "test_deps_transitive")

        root_tests, lead_tests, fallback = deps.select_dependents(["tests/support/leaf.py"], root=repo)
        self.assertFalse(fallback)
        self.assertEqual(root_tests, ["tests/test_direct.py", "tests/test_trans.py"])
        self.assertEqual(lead_tests, ["tests/lead/test_lead_helper.py", "tests/lead/test_lead_trans.py"])

        root_unused, lead_unused, fallback_unused = deps.select_dependents(["tests/support/unused.py"], root=repo)
        self.assertFalse(fallback_unused)
        self.assertEqual(root_unused, [])
        self.assertEqual(lead_unused, [])

        root_init, lead_init, fallback_init = deps.select_dependents(["tests/support/__init__.py"], root=repo)
        self.assertFalse(fallback_init)
        self.assertEqual(root_init, ["tests/test_direct.py", "tests/test_trans.py"])
        self.assertEqual(lead_init, ["tests/lead/test_lead_helper.py", "tests/lead/test_lead_trans.py"])

    def test_sibling_filename_string_literal_reference_without_docstring_false_positive(self):
        repo = self.tmp / "literal-ref"
        files = {
            "tests/__init__.py": "",
            "tests/support/__init__.py": "",
            "tests/support/board_server.py": (
                '"""仅由 tests/support/board.py 启动，测试 docstring 不算反向依赖。"""\n\n'
                "def serve():\n"
                "    return 0\n"
            ),
            "tests/support/board.py": (
                "from pathlib import Path\n\n"
                '_SERVER = Path(__file__).resolve().with_name("board_server.py")\n'
            ),
            "tests/support/other.py": "X = 1\n",
            "tests/test_board_a.py": "import unittest\nfrom tests.support.board import _SERVER\n",
            "tests/test_other.py": "import unittest\nfrom tests.support import other\n",
        }
        for rel, text in files.items():
            self.write(repo, rel, text)

        self.assertTrue(TEST_DEPS.is_file(), f"缺少 {TEST_DEPS}")
        deps = _load_module(TEST_DEPS, "test_deps_literal")

        root_tests, lead_tests, fallback = deps.select_dependents(["tests/support/board_server.py"], root=repo)
        self.assertFalse(fallback)
        self.assertEqual(root_tests, ["tests/test_board_a.py"])
        self.assertEqual(lead_tests, [])

        res_root = self._run_cli("root", repo, "tests/support/board_server.py")
        self.assertEqual(res_root.returncode, 0, res_root.stderr)
        self.assertEqual(res_root.stdout.splitlines(), ["tests/test_board_a.py"])

        res_lead = self._run_cli("lead", repo, "tests/support/board_server.py")
        self.assertEqual(res_lead.returncode, 0, res_lead.stderr)
        self.assertEqual(res_lead.stdout.splitlines(), [])

    def test_fallback_on_deleted_non_py_and_root_harness_files(self):
        repo = self.tmp / "fallback"
        files = {
            "tests/__init__.py": "",
            "tests/_isolation.py": "",
            "tests/support/clock.py": "POLL = 1\n",
            "tests/support/data.json": "{}\n",
            "tests/test_a.py": "import unittest\n",
        }
        for rel, text in files.items():
            self.write(repo, rel, text)

        self.assertTrue(TEST_DEPS.is_file(), f"缺少 {TEST_DEPS}")
        deps = _load_module(TEST_DEPS, "test_deps_fallback")

        for changed in (
            ["tests/support/deleted.py"],
            ["tests/support/data.json"],
            ["tests/__init__.py"],
            ["tests/_isolation.py"],
            ["tests/support/clock.py", "tests/support/deleted.py"],
        ):
            with self.subTest(changed=changed):
                _, _, fallback = deps.select_dependents(changed, root=repo)
                self.assertTrue(fallback, f"{changed} 应当触发回退")
                for group in ("root", "lead"):
                    res = self._run_cli(group, repo, *changed)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertEqual(res.stdout.splitlines(), ["__FALLBACK__"])

    def test_real_checkout_relay_world_and_board_server_selections(self):
        self.assertTrue(TEST_DEPS.is_file(), f"缺少 {TEST_DEPS}")
        deps = _load_module(TEST_DEPS, "test_deps_real")

        rw_root, rw_lead, rw_fb = deps.select_dependents(["tests/support/relay_world.py"], root=ROOT)
        self.assertFalse(rw_fb)
        self.assertEqual(rw_root, [])
        self.assertEqual(
            rw_lead,
            [
                "tests/lead/test_base_relay_guard.py",
                "tests/lead/test_base_relay_round.py",
                "tests/lead/test_base_relay_wake.py",
            ],
        )

        bs_root, bs_lead, bs_fb = deps.select_dependents(["tests/support/board_server.py"], root=ROOT)
        self.assertFalse(bs_fb)
        self.assertEqual(
            bs_root,
            [
                "tests/test_base_board_github.py",
                "tests/test_base_board_remote.py",
                "tests/test_base_board_terminal.py",
                "tests/test_board_focus.py",
                "tests/test_lead_monitor_api.py",
            ],
        )
        self.assertEqual(bs_lead, [])

        cli_rw_root = self._run_cli("root", ROOT, "tests/support/relay_world.py")
        cli_rw_lead = self._run_cli("lead", ROOT, "tests/support/relay_world.py")
        self.assertEqual(cli_rw_root.stdout.splitlines(), [])
        self.assertEqual(cli_rw_lead.stdout.splitlines(), rw_lead)

        cli_bs_root = self._run_cli("root", ROOT, "tests/support/board_server.py")
        cli_bs_lead = self._run_cli("lead", ROOT, "tests/support/board_server.py")
        self.assertEqual(cli_bs_root.stdout.splitlines(), bs_root)
        self.assertEqual(cli_bs_lead.stdout.splitlines(), [])


class CheckFastRunnerSelectTestsTest(TempRepoCase):
    """check_fast_runner.select_tests 对领队测试、支撑模块、根底座和别名的选测逻辑。"""

    def test_lead_paths_skip_all_root_tests(self):
        runner = _load_module(FAST_RUNNER, "check_fast_runner_select_lead")
        for changed in (
            ["tests/lead/test_lead_relay.py"],
            ["tests/lead/__init__.py"],
            ["tests/lead/helper.py"],
        ):
            with self.subTest(changed=changed):
                tests, reasons = runner.select_tests(changed)
                self.assertEqual(tests, [], f"改 {changed} 不应拉入根测试，实际：{tests}")
                self.assertTrue(reasons, "应当说明跳过全量根测试的原因")

    def test_support_files_select_only_transitive_root_tests_on_real_checkout(self):
        runner = _load_module(FAST_RUNNER, "check_fast_runner_select_support")

        rw_tests, rw_reasons = runner.select_tests(["tests/support/relay_world.py"])
        self.assertEqual(rw_tests, [])
        self.assertTrue(rw_reasons)

        bs_tests, _ = runner.select_tests(["tests/support/board_server.py"])
        self.assertEqual(
            bs_tests,
            [
                "tests/test_base_board_github.py",
                "tests/test_base_board_remote.py",
                "tests/test_base_board_terminal.py",
                "tests/test_board_focus.py",
                "tests/test_lead_monitor_api.py",
            ],
        )

    def test_root_harness_and_fallback_cases_select_all_root_tests(self):
        runner = _load_module(FAST_RUNNER, "check_fast_runner_select_fallback")
        all_root = sorted(
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / "tests").glob("test_*.py")
            if p.is_file()
        )
        for changed in (
            ["tests/__init__.py"],
            ["tests/_isolation.py"],
            ["tests/support/missing_helper.py"],
            ["tests/support/data.json"],
        ):
            with self.subTest(changed=changed):
                tests, _ = runner.select_tests(changed)
                self.assertEqual(tests, all_root)

    def test_missing_test_deps_falls_back_to_all_root_tests(self):
        runner = _load_module(FAST_RUNNER, "check_fast_runner_missing_deps")
        repo = self.tmp / "no-deps"
        self.write(repo, "tests/__init__.py", "")
        self.write(repo, "tests/support/clock.py", "TICK = 1\n")
        self.write(repo, "tests/test_one.py", "import unittest\n")
        self.write(repo, "tests/test_two.py", "import unittest\n")

        with mock.patch.object(runner, "ROOT", repo):
            tests, reasons = runner.select_tests(["tests/support/clock.py"])
        self.assertEqual(tests, ["tests/test_one.py", "tests/test_two.py"])
        self.assertTrue(reasons)

    def test_file_test_aliases_include_check_fast_and_test_deps(self):
        runner = _load_module(FAST_RUNNER, "check_fast_runner_aliases")
        self.assertEqual(
            runner.FILE_TEST_ALIASES["tools/check_fast_runner.py"],
            ["tests/test_check_fast.py", "tests/test_check_fast_lead.py"],
        )
        self.assertEqual(
            runner.FILE_TEST_ALIASES["tools/test_deps.py"],
            ["tests/test_check_fast.py", "tests/test_check_fast_lead.py"],
        )
        tests, _ = runner.select_tests(["tools/test_deps.py"])
        self.assertEqual(tests, ["tests/test_check_fast.py", "tests/test_check_fast_lead.py"])


class CheckFastRunnerRunTestsTest(TempRepoCase):
    """check_fast_runner.run_tests 多文件分片、单文件 unittest 与命令参数验证。"""

    def _make_run_repo(self, name: str, *, with_shards: bool, fail_beta: bool = False) -> tuple[Path, Path]:
        repo = self.tmp / name
        log_path = self.tmp / f"{name}.jsonl"
        self.write(repo, "tests/__init__.py", "")
        template = (
            "import json\n"
            "import os\n"
            "import unittest\n\n\n"
            "class SampleTest(unittest.TestCase):\n"
            "    def test_record(self):\n"
            "        row = {{\n"
            '            "module": __name__,\n'
            '            "pid": os.getpid(),\n'
            '            "home": os.environ.get("HOME", ""),\n'
            '            "test_home": os.environ.get("ORCBOARD_TEST_HOME", ""),\n'
            '            "state": os.environ.get("ORCBOARD_STATE", ""),\n'
            "        }}\n"
            '        with open(os.environ["FAST_RUN_LOG"], "a", encoding="utf-8") as fh:\n'
            '            fh.write(json.dumps(row) + "\\n")\n'
            "        {body}\n"
        )
        self.write(repo, "tests/test_alpha.py", template.format(body="self.assertTrue(True)"))
        self.write(
            repo,
            "tests/test_beta.py",
            template.format(body="self.fail('boom')" if fail_beta else "self.assertTrue(True)"),
        )
        if with_shards:
            self.assertTrue(RUN_PY_SHARDS.is_file(), f"缺少 {RUN_PY_SHARDS}")
            (repo / "tools").mkdir(exist_ok=True)
            shutil.copyfile(RUN_PY_SHARDS, repo / "tools" / "run_py_shards.py")
        return repo, log_path

    def _read_rows(self, log_path: Path) -> list[dict[str, object]]:
        if not log_path.is_file():
            return []
        return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _invoke_run_tests(
        self,
        repo: Path,
        test_files: list[str],
        *,
        extra_env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        script = (
            "import importlib.util, sys\n"
            "from pathlib import Path\n"
            "spec = importlib.util.spec_from_file_location('runner', sys.argv[1])\n"
            "runner = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(runner)\n"
            "runner.ROOT = Path(sys.argv[2])\n"
            "ok = runner.run_tests(sys.executable, sys.argv[3:])\n"
            "sys.exit(0 if ok else 1)\n"
        )
        return subprocess.run(
            [sys.executable, "-I", "-c", script, str(FAST_RUNNER), str(repo), *test_files],
            cwd=str(ROOT),
            env={**self.env, **extra_env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )

    def test_multi_file_runs_real_shards_with_isolated_homes(self):
        repo, log_path = self._make_run_repo("run-multi", with_shards=True)
        res = self._invoke_run_tests(
            repo,
            ["tests/test_alpha.py", "tests/test_beta.py"],
            extra_env={"FAST_RUN_LOG": str(log_path), "PY_SHARDS_JOBS": "2"},
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = self._read_rows(log_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row["pid"] for row in rows}), 2, f"多文件应由 2 个分片进程并发执行：{rows}")
        tmp_dir = Path(self.env["TMPDIR"]).resolve()
        for row in rows:
            home = Path(str(row["home"]))
            self.assertTrue(home.resolve().is_relative_to(tmp_dir))
            self.assertEqual(row["test_home"], str(home))
            self.assertEqual(row["state"], f"{home}/.local/state/orcboard/state.json")
            self.assertFalse(home.exists(), f"分片 HOME 应当已清理：{home}")
        self.assertEqual(list(tmp_dir.iterdir()), [], f"临时目录下不应残留测试目录：{list(tmp_dir.iterdir())}")

    def test_multi_file_shard_failure_returns_false(self):
        repo, log_path = self._make_run_repo("run-fail", with_shards=True, fail_beta=True)
        res = self._invoke_run_tests(
            repo,
            ["tests/test_alpha.py", "tests/test_beta.py"],
            extra_env={"FAST_RUN_LOG": str(log_path), "PY_SHARDS_JOBS": "2"},
        )
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("run_py_shards:", res.stderr)
        self.assertEqual(len(self._read_rows(log_path)), 2)

    def test_single_file_and_missing_shards_use_unittest_directly(self):
        repo_single, log_single = self._make_run_repo("run-single", with_shards=True)
        res_single = self._invoke_run_tests(
            repo_single,
            ["tests/test_alpha.py"],
            extra_env={"FAST_RUN_LOG": str(log_single)},
        )
        self.assertEqual(res_single.returncode, 0, res_single.stdout + res_single.stderr)
        rows_single = self._read_rows(log_single)
        self.assertEqual(len(rows_single), 1)
        self.assertEqual(Path(str(rows_single[0]["home"])).resolve().parent, Path(self.env["TMPDIR"]).resolve())
        self.assertFalse(Path(str(rows_single[0]["home"])).exists())

        repo_no_shards, log_no_shards = self._make_run_repo("run-no-shards", with_shards=False)
        res_no_shards = self._invoke_run_tests(
            repo_no_shards,
            ["tests/test_alpha.py", "tests/test_beta.py"],
            extra_env={"FAST_RUN_LOG": str(log_no_shards)},
        )
        self.assertEqual(res_no_shards.returncode, 0, res_no_shards.stdout + res_no_shards.stderr)
        rows_no_shards = self._read_rows(log_no_shards)
        self.assertEqual(len(rows_no_shards), 2)
        self.assertEqual(len({row["pid"] for row in rows_no_shards}), 1, "无 run_py_shards.py 时应由单进程 unittest 执行")

    def test_run_tests_command_invocation_shape(self):
        runner = _load_module(FAST_RUNNER, "check_fast_runner_cmd_shape")
        repo, _ = self._make_run_repo("cmd-shape", with_shards=True)
        recorded: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            recorded.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(runner, "ROOT", repo), mock.patch.object(runner.subprocess, "run", side_effect=fake_run):
            self.assertTrue(runner.run_tests(sys.executable, ["tests/test_alpha.py", "tests/test_beta.py"]))
            self.assertTrue(runner.run_tests(sys.executable, ["tests/test_alpha.py"]))
            (repo / "tools" / "run_py_shards.py").unlink()
            self.assertTrue(runner.run_tests(sys.executable, ["tests/test_alpha.py", "tests/test_beta.py"]))

        shards_cmd = [sys.executable, str(repo / "tools" / "run_py_shards.py"), "tests/test_alpha.py", "tests/test_beta.py", "-v"]
        single_cmd = [sys.executable, "-m", "unittest", "tests/test_alpha.py", "-v"]
        fallback_cmd = [sys.executable, "-m", "unittest", "tests/test_alpha.py", "tests/test_beta.py", "-v"]
        self.assertEqual(recorded, [shards_cmd, single_cmd, fallback_cmd])


class CheckFastRunnerRenameFallbackTest(TempRepoCase):
    """支撑文件改名后暂存区、工作树、提交范围都保留旧路径并回退整组（根测试与领队两边）。"""

    CLOCK_MODULE = (
        '"""虚构的共用测试帮手：时钟桩。"""\n\n\n'
        "def tick():\n"
        "    return 1\n\n\n"
        "def tock():\n"
        "    return 2\n"
    )

    def _git(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )
        self.assertEqual(res.returncode, 0, f"git {' '.join(args)} 失败：{res.stdout}\n{res.stderr}")
        return res

    def _test_body(self, suite: str, *, import_clock: bool) -> str:
        imp = "from tests.support import clock\n" if import_clock else ""
        check = "self.assertEqual(clock.tick(), 1)" if import_clock else "self.assertEqual(1 + 1, 2)"
        return (
            "import json\n"
            "import os\n"
            "import unittest\n"
            f"{imp}\n\n"
            "class SampleTest(unittest.TestCase):\n"
            "    def test_sample(self):\n"
            '        log_path = os.environ.get("RENAME_RUN_LOG")\n'
            "        if log_path:\n"
            '            with open(log_path, "a", encoding="utf-8") as fh:\n'
            f'                fh.write(json.dumps({{"suite": {suite!r}, "module": __name__}}) + "\\n")\n'
            f"        {check}\n"
        )

    def _make_rename_repo(
        self,
        name: str,
        *,
        import_clock_in_root: bool,
        import_clock_in_lead: bool,
    ) -> Path:
        repo = self.tmp / name
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        for key, value in (
            ("user.name", "Fast Check Tester"),
            ("user.email", "fast-check-tester@example.invalid"),
            ("commit.gpgsign", "false"),
            ("diff.renames", "true"),
        ):
            self._git(repo, "config", key, value)
        (repo / "tools").mkdir()
        for src in (CHECK_FAST, CHECK_ENV, FAST_RUNNER, TEST_DEPS, RUN_PY_SHARDS):
            self.assertTrue(src.is_file(), f"缺少 {src}")
            shutil.copyfile(src, repo / "tools" / src.name)
        (repo / "tools" / CHECK_FAST.name).chmod(0o755)
        self.write(repo, "tests/__init__.py", "")
        self.write(repo, "tests/support/__init__.py", "")
        self.write(repo, "tests/support/clock.py", self.CLOCK_MODULE)
        self.write(repo, "tests/test_clock_user.py", self._test_body("root", import_clock=import_clock_in_root))
        self.write(repo, "tests/test_plain.py", self._test_body("root", import_clock=False))
        self.write(repo, "tests/lead/__init__.py", "")
        self.write(repo, "tests/lead/test_lead_clock.py", self._test_body("lead", import_clock=import_clock_in_lead))
        self.write(repo, "tests/lead/test_lead_plain.py", self._test_body("lead", import_clock=False))
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "baseline")
        return repo

    def _run_check_fast(
        self,
        repo: Path,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(repo / "tools" / "check-fast.sh"), *args],
            cwd=str(repo),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )

    def _read_suite_runs(self, log_path: Path) -> tuple[list[str], list[str]]:
        if not log_path.is_file():
            return [], []
        rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        root_mods = sorted(str(r["module"]) for r in rows if r["suite"] == "root")
        lead_mods = sorted(str(r["module"]) for r in rows if r["suite"] == "lead")
        return root_mods, lead_mods

    def test_changed_files_includes_old_path_on_support_rename_across_all_modes(self):
        runner = _load_module(FAST_RUNNER, "check_fast_runner_rename_modes")
        cases = (
            ("staged", True, ["tests/test_clock_user.py", "tests/test_plain.py"]),
            ("worktree", True, ["tests/test_clock_user.py", "tests/test_plain.py"]),
            ("commit_range", True, ["tests/test_clock_user.py", "tests/test_plain.py"]),
            ("staged_only_index", False, ["tests/test_clock_user.py"]),
        )
        for mode, expect_deleted, expected_root in cases:
            with self.subTest(mode=mode):
                repo = self._make_rename_repo(
                    f"runner-rename-{mode}",
                    import_clock_in_root=True,
                    import_clock_in_lead=True,
                )
                commit_range = None
                if mode == "staged":
                    self._git(repo, "mv", "tests/support/clock.py", "tests/support/timer.py")
                elif mode == "worktree":
                    shutil.move(repo / "tests/support/clock.py", repo / "tests/support/timer.py")
                    self._git(repo, "add", "--", "tests/support/timer.py")
                elif mode == "commit_range":
                    base = self._git(repo, "rev-parse", "HEAD").stdout.strip()
                    self._git(repo, "mv", "tests/support/clock.py", "tests/support/timer.py")
                    self._git(repo, "commit", "-q", "-m", "rename clock to timer")
                    head = self._git(repo, "rev-parse", "HEAD").stdout.strip()
                    commit_range = f"{base}..{head}"
                elif mode == "staged_only_index":
                    self._git(repo, "mv", "tests/support/clock.py", "tests/support/timer.py")
                    self.write(repo, "tests/support/clock.py", self.CLOCK_MODULE)

                with mock.patch.object(runner, "ROOT", repo):
                    files = runner.changed_files(commit_range)
                    selected, _ = runner.select_tests(files)
                self.assertIn("tests/support/clock.py", files, f"{mode} 应当包含旧路径：{files}")
                self.assertIn("tests/support/timer.py", files, f"{mode} 应当包含新路径：{files}")
                self.assertEqual(selected, expected_root, f"{mode} 选测结果不对：{selected}")
                if expect_deleted:
                    self.assertFalse((repo / "tests/support/clock.py").exists())

    def test_renamed_support_file_falls_back_to_whole_root_and_lead_groups(self):
        for mode in ("staged", "worktree", "commit_range"):
            with self.subTest(mode=mode):
                repo = self._make_rename_repo(
                    f"e2e-rename-{mode}",
                    import_clock_in_root=False,
                    import_clock_in_lead=False,
                )
                log_path = self.tmp / f"e2e-rename-{mode}.jsonl"
                args: list[str] = []
                if mode == "staged":
                    self._git(repo, "mv", "tests/support/clock.py", "tests/support/timer.py")
                elif mode == "worktree":
                    shutil.move(repo / "tests/support/clock.py", repo / "tests/support/timer.py")
                    self._git(repo, "add", "--", "tests/support/timer.py")
                else:
                    base = self._git(repo, "rev-parse", "HEAD").stdout.strip()
                    self._git(repo, "mv", "tests/support/clock.py", "tests/support/timer.py")
                    self._git(repo, "commit", "-q", "-m", "rename clock to timer")
                    head = self._git(repo, "rev-parse", "HEAD").stdout.strip()
                    args.append(f"{base}..{head}")

                res = self._run_check_fast(
                    repo,
                    *args,
                    extra_env={"RENAME_RUN_LOG": str(log_path), "PY_SHARDS_JOBS": "2"},
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                root_mods, lead_mods = self._read_suite_runs(log_path)
                self.assertEqual(root_mods, ["tests.test_clock_user", "tests.test_plain"])
                self.assertEqual(lead_mods, ["tests.lead.test_lead_clock", "tests.lead.test_lead_plain"])

        broken_repo = self._make_rename_repo(
            "e2e-rename-broken-import",
            import_clock_in_root=True,
            import_clock_in_lead=True,
        )
        broken_log = self.tmp / "e2e-rename-broken.jsonl"
        self._git(broken_repo, "mv", "tests/support/clock.py", "tests/support/timer.py")
        res_broken = self._run_check_fast(
            broken_repo,
            extra_env={"RENAME_RUN_LOG": str(broken_log), "PY_SHARDS_JOBS": "2"},
        )
        self.assertNotEqual(res_broken.returncode, 0, res_broken.stdout + res_broken.stderr)
        self.assertIn("ImportError", res_broken.stdout + res_broken.stderr)
        root_mods, lead_mods = self._read_suite_runs(broken_log)
        self.assertIn("tests.test_plain", root_mods, "根测试应回退整组并跑未导入方")
        self.assertIn("tests.lead.test_lead_plain", lead_mods, "领队测试应回退整组并跑未导入方")


if __name__ == "__main__":
    unittest.main()
