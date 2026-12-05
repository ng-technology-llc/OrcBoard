"""Tests for parallel Python test sharding (tools/run_py_shards.py) and tools/check.sh wiring."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN_PY_SHARDS = ROOT / "tools" / "run_py_shards.py"
CHECK_SH = ROOT / "tools" / "check.sh"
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
ISOLATION_VARS = (
    "LEAD_GROUP_SKIP",
    "PYTHONPATH",
    "PY_RESULTS_FILE",
    "PY_SHARDS_JOBS",
    "ORCBOARD_FAKE_BIN_LOG",
    "ORCBOARD_TEST_HOME",
    "ORCBOARD_STATE",
    "GITHUB_EVENT_NAME",
    "EVENT",
    "BASE_REF",
    "HEAD_REF",
    "REF_NAME",
    "FULL",
    "SKIP_PYTHON_UNITTEST",
    "SKIP_PYTHON_TESTS",
)

RECORDING_TEST_TEMPLATE = '''{padding}import os
import unittest
from pathlib import Path


class SampleTest(unittest.TestCase):
    def test_record(self):
        log_path = os.environ.get("SHARD_RUN_LOG")
        if log_path:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"{{os.getpid()}} {{__name__}}\\n")
        {extra_body}
'''

NODE_STUB = """#!/bin/sh
cat >/dev/null
case "$*" in
  *"--get python.run"*) printf '%s\\n' "${PLAN_PYTHON_RUN:-true}" ;;
  *"--get python.scope"*) printf '%s\\n' "${PLAN_PYTHON_SCOPE:-all}" ;;
  *"--get python.leadSlow"*) printf '%s\\n' "${PLAN_PYTHON_LEAD_SLOW:-true}" ;;
  *) exit 1 ;;
esac
"""


def _clean_env(tmp: Path) -> dict[str, str]:
    env = dict(os.environ)
    for name in GIT_HOOK_VARS + ISOLATION_VARS:
        env.pop(name, None)
    for name in [k for k in env if k.startswith("GIT_CONFIG")]:
        env.pop(name, None)
    (tmp / "home").mkdir(exist_ok=True)
    (tmp / "scratch").mkdir(exist_ok=True)
    env.update(
        {
            "HOME": str(tmp / "home"),
            "XDG_CONFIG_HOME": str(tmp / "xdg-config"),
            "TMPDIR": str(tmp / "scratch"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def _shown(res: subprocess.CompletedProcess[str]) -> str:
    return f"\nexit={res.returncode}\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}"


class RunPyShardsTest(unittest.TestCase):
    """Behavior tests for tools/run_py_shards.py."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="run-py-shards-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = _clean_env(self.tmp)

    def write(self, root: Path, rel: str, text: str) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_shards(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.assertTrue(RUN_PY_SHARDS.is_file(), f"missing {RUN_PY_SHARDS}")
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(RUN_PY_SHARDS), *args],
            cwd=str(cwd or self.tmp),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )

    def read_log(self, log_path: Path) -> list[tuple[str, str]]:
        if not log_path.is_file():
            return []
        rows = []
        for line in log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            pid, mod = line.split(" ", 1)
            rows.append((pid, mod))
        return rows

    def make_recording_suite(
        self,
        name: str,
        files: dict[str, tuple[str, str]],
    ) -> tuple[Path, Path]:
        repo = self.tmp / name
        repo.mkdir(parents=True, exist_ok=True)
        self.write(repo, "tests/__init__.py", "")
        log_path = self.tmp / f"{name}.log"
        for rel, (padding, extra_body) in files.items():
            self.write(
                repo,
                rel,
                RECORDING_TEST_TEMPLATE.format(padding=padding, extra_body=extra_body),
            )
        return repo, log_path

    def test_empty_input_and_empty_discover_exit_zero_without_running_tests(self):
        repo, log_path = self.make_recording_suite(
            "empty-case",
            {
                "tests/test_should_not_run.py": ("", "self.fail('must not discover repo')"),
                "empty_dir/.keep": ("", ""),
            },
        )
        existing = self.tmp / "existing.json"
        prior = {"tests": [{"id": "tests.prior.PriorTest.test_kept", "status": "passed"}]}
        existing.write_text(json.dumps(prior), encoding="utf-8")

        for label, args in (
            ("no args", []),
            ("discover empty dir", ["discover", "-s", "empty_dir", "-t", "."]),
        ):
            with self.subTest(label):
                res = self.run_shards(
                    args,
                    cwd=repo,
                    extra_env={"SHARD_RUN_LOG": str(log_path), "PY_RESULTS_FILE": str(existing)},
                )
                self.assertEqual(res.returncode, 0, _shown(res))
                self.assertEqual(self.read_log(log_path), [], _shown(res))
                self.assertEqual(json.loads(existing.read_text(encoding="utf-8")), prior)

    def test_single_file_runs_and_records_results(self):
        repo, log_path = self.make_recording_suite(
            "single-file",
            {"tests/test_only.py": ("", "self.assertEqual(2 + 2, 4)")},
        )
        results_file = repo / "ui" / ".reports" / "python.json"
        res = self.run_shards(
            ["tests.test_only", "-q"],
            cwd=repo,
            extra_env={"SHARD_RUN_LOG": str(log_path), "PY_RESULTS_FILE": str(results_file)},
        )
        self.assertEqual(res.returncode, 0, _shown(res))
        rows = self.read_log(log_path)
        self.assertEqual([mod for _, mod in rows], ["tests.test_only"])
        data = json.loads(results_file.read_text(encoding="utf-8"))
        self.assertEqual(
            data,
            {"tests": [{"id": "tests.test_only.SampleTest.test_record", "status": "passed"}]},
        )

    def test_multi_file_balanced_sharding_and_size_distribution(self):
        # 5 equal-sized files across 2 jobs -> balanced [2, 3] split across 2 worker PIDs.
        equal_files = {
            f"tests/test_eq_{i}.py": ("", "self.assertTrue(True)")
            for i in range(5)
        }
        repo_eq, log_eq = self.make_recording_suite("equal-shards", equal_files)
        res = self.run_shards(
            ["discover", "-s", "tests", "-t", ".", "-q"],
            cwd=repo_eq,
            extra_env={"SHARD_RUN_LOG": str(log_eq), "PY_SHARDS_JOBS": "2"},
        )
        self.assertEqual(res.returncode, 0, _shown(res))
        rows = self.read_log(log_eq)
        self.assertEqual(
            sorted(mod for _, mod in rows),
            [f"tests.test_eq_{i}" for i in range(5)],
        )
        by_pid: dict[str, list[str]] = {}
        for pid, mod in rows:
            by_pid.setdefault(pid, []).append(mod)
        self.assertEqual(sorted(len(v) for v in by_pid.values()), [2, 3], by_pid)

        # 2 heavy files + 2 tiny files across 2 jobs -> the 2 heavy files must land in distinct shards.
        heavy_pad = "# " + ("x" * 78 + "\n# ") * 300 + "pad\n"
        weighted_files = {
            "tests/test_heavy_a.py": (heavy_pad, "self.assertTrue(True)"),
            "tests/test_heavy_b.py": (heavy_pad, "self.assertTrue(True)"),
            "tests/test_tiny_c.py": ("", "self.assertTrue(True)"),
            "tests/test_tiny_d.py": ("", "self.assertTrue(True)"),
        }
        repo_w, log_w = self.make_recording_suite("weighted-shards", weighted_files)
        res_w = self.run_shards(
            ["discover", "-s", "tests", "-t", ".", "-q"],
            cwd=repo_w,
            extra_env={"SHARD_RUN_LOG": str(log_w), "PY_SHARDS_JOBS": "2"},
        )
        self.assertEqual(res_w.returncode, 0, _shown(res_w))
        rows_w = self.read_log(log_w)
        pid_by_mod = {mod: pid for pid, mod in rows_w}
        self.assertEqual(len(set(pid_by_mod.values())), 2, pid_by_mod)
        self.assertNotEqual(
            pid_by_mod["tests.test_heavy_a"],
            pid_by_mod["tests.test_heavy_b"],
            f"heavy files landed in same shard: {pid_by_mod}",
        )

    def test_default_jobs_cap_and_env_override(self):
        import importlib.util

        self.assertTrue(RUN_PY_SHARDS.is_file(), f"missing {RUN_PY_SHARDS}")
        spec = importlib.util.spec_from_file_location("run_py_shards_test_mod", RUN_PY_SHARDS)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod.resolve_jobs(None, env={}, cpu_count=32), 4)
        self.assertEqual(mod.resolve_jobs(None, env={"PY_SHARDS_JOBS": ""}, cpu_count=32), 4)
        self.assertEqual(mod.resolve_jobs(None, env={}, cpu_count=2), 2)
        self.assertEqual(mod.resolve_jobs(None, env={}, cpu_count=None), 1)
        self.assertEqual(mod.resolve_jobs(None, env={"PY_SHARDS_JOBS": "3"}, cpu_count=32), 3)
        self.assertEqual(mod.resolve_jobs(None, env={"PY_SHARDS_JOBS": "6"}, cpu_count=32), 6)
        self.assertEqual(mod.resolve_jobs(2, env={"PY_SHARDS_JOBS": "5"}, cpu_count=32), 2)

        bad_res = self.run_shards(
            ["discover", "-s", "."],
            extra_env={"PY_SHARDS_JOBS": "0"},
        )
        self.assertNotEqual(bad_res.returncode, 0, _shown(bad_res))

    def test_lead_group_skip_excludes_lead_in_discover_but_allows_explicit_module(self):
        # Intentionally leave tests/lead/__init__.py without load_tests so exclusion must come from run_py_shards.py.
        repo, log_path = self.make_recording_suite(
            "lead-skip",
            {
                "tests/test_root.py": ("", "self.assertTrue(True)"),
                "tests/lead/__init__.py": ("", ""),
                "tests/lead/test_lead_one.py": ("", "self.assertTrue(True)"),
                "tests/lead/test_lead_test_rules.py": ("", "self.assertTrue(True)"),
            },
        )
        # Write clean __init__.py for tests/lead (make_recording_suite wrote test template into it above; overwrite).
        self.write(repo, "tests/lead/__init__.py", "")

        # 1. discover tests with LEAD_GROUP_SKIP=1 excludes tests/lead/*
        res_skip = self.run_shards(
            ["discover", "-s", "tests", "-t", ".", "-q"],
            cwd=repo,
            extra_env={"SHARD_RUN_LOG": str(log_path), "LEAD_GROUP_SKIP": "1"},
        )
        self.assertEqual(res_skip.returncode, 0, _shown(res_skip))
        self.assertEqual([mod for _, mod in self.read_log(log_path)], ["tests.test_root"])

        # 2. discover tests/lead with LEAD_GROUP_SKIP=1 runs nothing and exits 0
        log_path.unlink()
        res_lead_only = self.run_shards(
            ["discover", "-s", "tests/lead", "-t", ".", "-q"],
            cwd=repo,
            extra_env={"SHARD_RUN_LOG": str(log_path), "LEAD_GROUP_SKIP": "1"},
        )
        self.assertEqual(res_lead_only.returncode, 0, _shown(res_lead_only))
        self.assertEqual(self.read_log(log_path), [])

        # 3. discover tests without LEAD_GROUP_SKIP runs both root and lead
        res_all = self.run_shards(
            ["discover", "-s", "tests", "-t", ".", "-q"],
            cwd=repo,
            extra_env={"SHARD_RUN_LOG": str(log_path)},
        )
        self.assertEqual(res_all.returncode, 0, _shown(res_all))
        self.assertEqual(
            sorted(mod for _, mod in self.read_log(log_path)),
            ["tests.lead.test_lead_one", "tests.lead.test_lead_test_rules", "tests.test_root"],
        )

        # 4. explicit module under tests/lead runs even when LEAD_GROUP_SKIP=1
        log_path.unlink()
        res_explicit = self.run_shards(
            ["-t", ".", "tests.test_root", "tests.lead.test_lead_test_rules", "-q"],
            cwd=repo,
            extra_env={"SHARD_RUN_LOG": str(log_path), "LEAD_GROUP_SKIP": "1"},
        )
        self.assertEqual(res_explicit.returncode, 0, _shown(res_explicit))
        self.assertEqual(
            sorted(mod for _, mod in self.read_log(log_path)),
            ["tests.lead.test_lead_test_rules", "tests.test_root"],
        )

    def test_single_shard_failure_forwards_exit_code_stdout_and_stderr(self):
        repo, log_path = self.make_recording_suite(
            "fail-pass-through",
            {
                "tests/test_pass.py": (
                    "",
                    'import sys; print("PASS_STDOUT_MARKER"); print("PASS_STDERR_MARKER", file=sys.stderr)',
                ),
                "tests/test_fail.py": (
                    "",
                    'import sys; print("FAIL_STDOUT_MARKER"); print("FAIL_STDERR_MARKER", file=sys.stderr); sys.stdout.flush(); sys.stderr.flush(); os._exit(3)',
                ),
            },
        )
        res = self.run_shards(
            ["discover", "-s", "tests", "-t", "."],
            cwd=repo,
            extra_env={"SHARD_RUN_LOG": str(log_path), "PY_SHARDS_JOBS": "2"},
        )
        self.assertEqual(res.returncode, 3, _shown(res))
        self.assertIn("PASS_STDOUT_MARKER", res.stdout)
        self.assertIn("FAIL_STDOUT_MARKER", res.stdout)
        self.assertIn("PASS_STDERR_MARKER", res.stderr)
        self.assertIn("FAIL_STDERR_MARKER", res.stderr)

    def test_results_file_merges_existing_entries_across_runs_atomically(self):
        repo = self.tmp / "results-merge"
        repo.mkdir()
        self.write(repo, "tests/__init__.py", "")
        self.write(
            repo,
            "tests/test_one.py",
            (
                "import os\n"
                "import unittest\n\n\n"
                "class OneTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                '        self.assertNotIn("PY_RESULTS_FILE", os.environ)\n'
                "    @unittest.skip('expected skip')\n"
                "    def test_skipped(self):\n"
                "        pass\n"
            ),
        )
        self.write(
            repo,
            "tests/test_two.py",
            (
                "import unittest\n\n\n"
                "class TwoTest(unittest.TestCase):\n"
                "    def test_bad(self):\n"
                "        self.fail('boom')\n"
                "    @unittest.expectedFailure\n"
                "    def test_xfail(self):\n"
                "        self.fail('expected')\n"
            ),
        )
        self.write(
            repo,
            "tests/test_three.py",
            (
                "import unittest\n\n\n"
                "class ThreeTest(unittest.TestCase):\n"
                "    def test_also_ok(self):\n"
                "        self.assertEqual(1, 1)\n"
            ),
        )

        results_file = repo / "ui" / ".reports" / "python.json"
        # First invocation runs test_three; second invocation runs test_one + test_two in parallel.
        r1 = self.run_shards(
            ["tests.test_three", "-q"],
            cwd=repo,
            extra_env={"PY_RESULTS_FILE": str(results_file), "PY_SHARDS_JOBS": "2"},
        )
        self.assertEqual(r1.returncode, 0, _shown(r1))
        r2 = self.run_shards(
            ["-t", ".", "tests.test_one", "tests.test_two", "-q"],
            cwd=repo,
            extra_env={"PY_RESULTS_FILE": str(results_file), "PY_SHARDS_JOBS": "2"},
        )
        self.assertEqual(r2.returncode, 1, _shown(r2))

        data = json.loads(results_file.read_text(encoding="utf-8"))
        self.assertEqual(
            data,
            {
                "tests": [
                    {"id": "tests.test_one.OneTest.test_ok", "status": "passed"},
                    {"id": "tests.test_one.OneTest.test_skipped", "status": "skipped"},
                    {"id": "tests.test_three.ThreeTest.test_also_ok", "status": "passed"},
                    {"id": "tests.test_two.TwoTest.test_bad", "status": "failed"},
                    {"id": "tests.test_two.TwoTest.test_xfail", "status": "expected_failure"},
                ]
            },
        )
        leftover_tmps = [p.name for p in results_file.parent.iterdir() if p.name != "python.json"]
        self.assertEqual(leftover_tmps, [], f"unexpected temp files left: {leftover_tmps}")

    def test_missing_shard_results_file_fails_explicitly_without_clobbering_target(self):
        repo, log_path = self.make_recording_suite(
            "missing-shard-results",
            {
                "tests/test_ok.py": ("", "self.assertTrue(True)"),
                "tests/test_abrupt.py": ("", "os._exit(0)"),
            },
        )
        results_file = repo / "ui" / ".reports" / "python.json"
        results_file.parent.mkdir(parents=True, exist_ok=True)
        prior = {"tests": [{"id": "tests.prior.PriorTest.test_ok", "status": "passed"}]}
        results_file.write_text(json.dumps(prior), encoding="utf-8")

        res = self.run_shards(
            ["discover", "-s", "tests", "-t", ".", "-q"],
            cwd=repo,
            extra_env={
                "SHARD_RUN_LOG": str(log_path),
                "PY_RESULTS_FILE": str(results_file),
                "PY_SHARDS_JOBS": "2",
            },
        )
        self.assertNotEqual(res.returncode, 0, _shown(res))
        self.assertIn("PY_RESULTS_FILE", res.stderr)
        # Must not clobber existing target results on missing shard file.
        self.assertEqual(json.loads(results_file.read_text(encoding="utf-8")), prior)

    def test_shard_does_not_leak_top_dir_into_child_process_pythonpath(self):
        repo = self.tmp / "no-pythonpath-leak"
        repo.mkdir()
        outside_cwd = self.tmp / "outside-cwd"
        outside_cwd.mkdir()

        self.write(repo, "root_pkg/__init__.py", 'MARKER = "from-root"\n')
        probe = self.write(repo, "scripts/probe.py", "import root_pkg\nprint(root_pkg.MARKER)\n")
        self.write(repo, "tests/__init__.py", "")
        self.write(
            repo,
            "tests/test_peer.py",
            "import unittest\n\n\nclass PeerTest(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
        )
        self.write(
            repo,
            "tests/test_child_import.py",
            (
                "import os\n"
                "import subprocess\n"
                "import sys\n"
                "import unittest\n"
                "import root_pkg\n\n\n"
                "class ChildImportIsolationTest(unittest.TestCase):\n"
                "    def test_shard_imports_root_but_child_process_cannot(self):\n"
                '        self.assertEqual(root_pkg.MARKER, "from-root")\n'
                "        res = subprocess.run(\n"
                f"            [sys.executable, {str(probe)!r}],\n"
                f"            cwd={str(outside_cwd)!r},\n"
                "            env=dict(os.environ),\n"
                "            capture_output=True,\n"
                "            text=True,\n"
                "            timeout=30,\n"
                "        )\n"
                "        self.assertNotEqual(\n"
                "            res.returncode,\n"
                "            0,\n"
                '            f"child process unexpectedly imported root_pkg: stdout={res.stdout!r} stderr={res.stderr!r}",\n'
                "        )\n"
                '        self.assertIn("No module named \'root_pkg\'", res.stderr)\n'
            ),
        )

        results_file = repo / "ui" / ".reports" / "python.json"
        for label, args, cwd, extra in (
            (
                "discover without PY_RESULTS_FILE",
                ["discover", "-s", "tests", "-t", ".", "-q"],
                repo,
                {"PY_SHARDS_JOBS": "2"},
            ),
            (
                "explicit module with PY_RESULTS_FILE",
                ["-t", ".", "tests.test_child_import", "tests.test_peer", "-q"],
                repo,
                {"PY_RESULTS_FILE": str(results_file), "PY_SHARDS_JOBS": "2"},
            ),
            (
                "discover from outside cwd with -t repo",
                ["discover", "-s", str(repo / "tests"), "-t", str(repo), "-q"],
                outside_cwd,
                {"PY_SHARDS_JOBS": "2"},
            ),
        ):
            with self.subTest(label):
                if results_file.exists():
                    results_file.unlink()
                res = self.run_shards(args, cwd=cwd, extra_env=extra)
                self.assertEqual(res.returncode, 0, _shown(res))
                if "PY_RESULTS_FILE" in extra:
                    data = json.loads(results_file.read_text(encoding="utf-8"))
                    self.assertEqual(
                        data,
                        {
                            "tests": [
                                {
                                    "id": "tests.test_child_import.ChildImportIsolationTest.test_shard_imports_root_but_child_process_cannot",
                                    "status": "passed",
                                },
                                {
                                    "id": "tests.test_peer.PeerTest.test_ok",
                                    "status": "passed",
                                },
                            ]
                        },
                    )


class CheckShIntegrationTest(unittest.TestCase):
    """Verify all three Python branches of tools/check.sh in a temporary git repository."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="check-sh-shards-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = _clean_env(self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        node = bin_dir / "node"
        node.write_text(NODE_STUB, encoding="utf-8")
        node.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env.get('PATH', '')}"

    def make_repo(self, *, with_shards: bool = True) -> tuple[Path, Path]:
        repo = self.tmp / f"repo-{len(list(self.tmp.iterdir()))}"
        repo.mkdir()
        log_path = self.tmp / f"{repo.name}.log"
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.name", "Shards Tester"],
            ["config", "user.email", "shards-tester@example.invalid"],
            ["config", "commit.gpgsign", "false"],
        ):
            subprocess.run(["git", *args], cwd=repo, env=self.env, check=True)

        (repo / "tools").mkdir()
        shutil.copyfile(CHECK_SH, repo / "tools" / "check.sh")
        shutil.copyfile(CHECK_ENV, repo / "tools" / "check-env.sh")
        (repo / "tools" / "check.sh").chmod(0o755)
        if with_shards:
            shutil.copyfile(RUN_PY_SHARDS, repo / "tools" / "run_py_shards.py")

        files = {
            "tests/__init__.py": "",
            "tests/lead/__init__.py": "",
            "tests/test_alpha.py": RECORDING_TEST_TEMPLATE.format(padding="", extra_body="self.assertTrue(True)"),
            "tests/test_beta.py": RECORDING_TEST_TEMPLATE.format(padding="", extra_body="self.assertTrue(True)"),
            "tests/test_contract_one.py": RECORDING_TEST_TEMPLATE.format(padding="", extra_body="self.assertTrue(True)"),
            "tests/test_contract_two.py": RECORDING_TEST_TEMPLATE.format(padding="", extra_body="self.assertTrue(True)"),
            "tests/lead/test_lead_one.py": RECORDING_TEST_TEMPLATE.format(padding="", extra_body="self.assertTrue(True)"),
            "tests/lead/test_lead_two.py": RECORDING_TEST_TEMPLATE.format(padding="", extra_body="self.assertTrue(True)"),
            "tests/lead/test_lead_test_rules.py": RECORDING_TEST_TEMPLATE.format(padding="", extra_body="self.assertTrue(True)"),
        }
        for rel, content in files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

        subprocess.run(["git", "add", "-A"], cwd=repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=repo, env=self.env, check=True)
        return repo, log_path

    def run_check_sh(self, repo: Path, log_path: Path, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = dict(self.env, SHARD_RUN_LOG=str(log_path), PY_SHARDS_JOBS="2", **extra_env)
        return subprocess.run(
            [str(repo / "tools" / "check.sh")],
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )

    def test_lead_scope_merges_lead_and_contract_results(self):
        self.assertTrue(RUN_PY_SHARDS.is_file(), f"missing {RUN_PY_SHARDS}")
        repo, log_path = self.make_repo(with_shards=True)
        (repo / "tests" / "test_alpha.py").write_text(
            RECORDING_TEST_TEMPLATE.format(padding="# changed\n", extra_body="self.assertTrue(True)"),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "-A"], cwd=repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=repo, env=self.env, check=True)

        res = self.run_check_sh(
            repo,
            log_path,
            {
                "EVENT": "pull_request",
                "GITHUB_EVENT_NAME": "pull_request",
                "PLAN_PYTHON_RUN": "true",
                "PLAN_PYTHON_SCOPE": "lead",
            },
        )
        self.assertEqual(res.returncode, 0, _shown(res))
        rows = [
            line.split(" ", 1)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        ran = sorted(mod for _, mod in rows)
        self.assertEqual(
            ran,
            [
                "tests.lead.test_lead_one",
                "tests.lead.test_lead_test_rules",
                "tests.lead.test_lead_two",
                "tests.test_contract_one",
                "tests.test_contract_two",
            ],
        )
        pids_by_group = {
            "lead": {pid for pid, mod in rows if mod.startswith("tests.lead.")},
            "contract": {pid for pid, mod in rows if mod.startswith("tests.test_contract_")},
        }
        self.assertEqual(len(pids_by_group["lead"]), 2, pids_by_group)
        self.assertEqual(len(pids_by_group["contract"]), 2, pids_by_group)
        report = json.loads((repo / "ui" / ".reports" / "python.json").read_text(encoding="utf-8"))
        self.assertEqual([e["id"] for e in report["tests"]], [f"{m}.SampleTest.test_record" for m in ran])

        # With LEAD_GROUP_SKIP=1 and leadSlow=false, runs LEAD_MODULES + explicit tests.lead.test_lead_test_rules in parallel.
        log_path.unlink()
        (repo / "ui" / ".reports" / "python.json").unlink()
        res_skip_slow = self.run_check_sh(
            repo,
            log_path,
            {
                "EVENT": "pull_request",
                "GITHUB_EVENT_NAME": "pull_request",
                "PLAN_PYTHON_RUN": "true",
                "PLAN_PYTHON_SCOPE": "lead",
                "PLAN_PYTHON_LEAD_SLOW": "false",
                "LEAD_GROUP_SKIP": "1",
            },
        )
        self.assertEqual(res_skip_slow.returncode, 0, _shown(res_skip_slow))
        rows_skip_slow = [
            line.split(" ", 1)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(
            sorted(mod for _, mod in rows_skip_slow),
            ["tests.lead.test_lead_test_rules", "tests.test_contract_one", "tests.test_contract_two"],
        )
        self.assertEqual(len({pid for pid, _ in rows_skip_slow}), 2, rows_skip_slow)

    def test_without_lead_and_all_branches_respect_lead_group_skip(self):
        self.assertTrue(RUN_PY_SHARDS.is_file(), f"missing {RUN_PY_SHARDS}")
        repo, log_path = self.make_repo(with_shards=True)
        (repo / "tests" / "test_alpha.py").write_text(
            RECORDING_TEST_TEMPLATE.format(padding="# changed\n", extra_body="self.assertTrue(True)"),
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "-A"], cwd=repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=repo, env=self.env, check=True)

        res_wo = self.run_check_sh(
            repo,
            log_path,
            {
                "EVENT": "pull_request",
                "GITHUB_EVENT_NAME": "pull_request",
                "PLAN_PYTHON_RUN": "true",
                "PLAN_PYTHON_SCOPE": "without-lead",
            },
        )
        self.assertEqual(res_wo.returncode, 0, _shown(res_wo))
        rows_wo = [
            line.split(" ", 1)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        ran_wo = sorted(mod for _, mod in rows_wo)
        self.assertEqual(
            ran_wo,
            ["tests.test_alpha", "tests.test_beta", "tests.test_contract_one", "tests.test_contract_two"],
        )
        self.assertEqual(len({pid for pid, _ in rows_wo}), 2, rows_wo)

        # Full *) branch with LEAD_GROUP_SKIP=1 excludes tests/lead/*
        log_path.unlink()
        res_all_skip = self.run_check_sh(
            repo,
            log_path,
            {
                "EVENT": "push",
                "GITHUB_EVENT_NAME": "push",
                "LEAD_GROUP_SKIP": "1",
            },
        )
        self.assertEqual(res_all_skip.returncode, 0, _shown(res_all_skip))
        rows_all_skip = [
            line.split(" ", 1)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        ran_all_skip = sorted(mod for _, mod in rows_all_skip)
        self.assertEqual(
            ran_all_skip,
            ["tests.test_alpha", "tests.test_beta", "tests.test_contract_one", "tests.test_contract_two"],
        )
        self.assertEqual(len({pid for pid, _ in rows_all_skip}), 2, rows_all_skip)

        # Full *) branch without LEAD_GROUP_SKIP includes tests/lead/*
        log_path.unlink()
        res_all = self.run_check_sh(
            repo,
            log_path,
            {
                "EVENT": "push",
                "GITHUB_EVENT_NAME": "push",
            },
        )
        self.assertEqual(res_all.returncode, 0, _shown(res_all))
        rows_all = [
            line.split(" ", 1)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        ran_all = sorted(mod for _, mod in rows_all)
        self.assertEqual(
            ran_all,
            [
                "tests.lead.test_lead_one",
                "tests.lead.test_lead_test_rules",
                "tests.lead.test_lead_two",
                "tests.test_alpha",
                "tests.test_beta",
                "tests.test_contract_one",
                "tests.test_contract_two",
            ],
        )
        self.assertEqual(len({pid for pid, _ in rows_all}), 2, rows_all)

    def test_single_process_fallback_when_run_py_shards_absent(self):
        repo, log_path = self.make_repo(with_shards=False)
        res = self.run_check_sh(
            repo,
            log_path,
            {"EVENT": "push", "GITHUB_EVENT_NAME": "push"},
        )
        self.assertEqual(res.returncode, 0, _shown(res))
        ran = sorted(line.split(" ", 1)[1] for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip())
        self.assertEqual(len(ran), 7, ran)
        report = json.loads((repo / "ui" / ".reports" / "python.json").read_text(encoding="utf-8"))
        self.assertEqual(len(report["tests"]), 7)


if __name__ == "__main__":
    unittest.main()
