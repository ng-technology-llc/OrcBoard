"""测试 tools/check_test_timing.py 及其在快检、整套检查与 AGENTS.md 中的接入（#264）。"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CHECK_TIMING = ROOT / "tools" / "check_test_timing.py"
FAST_RUNNER = ROOT / "tools" / "check_fast_runner.py"
CHECK_SH = ROOT / "tools" / "check.sh"
AGENTS_MD = ROOT / "AGENTS.md"
TIMEOUT = 60


def load_fast_runner():
    """按路径载入 tools/check_fast_runner.py。"""
    spec = importlib.util.spec_from_file_location("check_fast_runner_timing_test", FAST_RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TempTimingCase(unittest.TestCase):
    """在临时目录中构造测试仓库并运行 check_test_timing.py。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="check-test-timing-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make_repo(
        self,
        name: str,
        files: dict[str, str],
        baseline: dict[str, int] | None = None,
    ) -> tuple[Path, Path]:
        repo = self.tmp / name
        repo.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        baseline_path = repo / "tools" / "test_timing_baseline.json"
        if baseline is not None:
            baseline_path.parent.mkdir(parents=True, exist_ok=True)
            baseline_path.write_text(
                json.dumps(baseline, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        return repo, baseline_path

    def run_timing(
        self,
        repo: Path,
        baseline: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-I", str(CHECK_TIMING), "--root", str(repo)]
        if baseline is not None:
            cmd.extend(["--baseline", str(baseline)])
        return subprocess.run(
            cmd,
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )


class RealCheckoutTimingTest(unittest.TestCase):
    """真实检出上跑 tools/check_test_timing.py 应当退出 0。"""

    def test_real_checkout_passes(self):
        res = subprocess.run(
            [sys.executable, "-I", str(CHECK_TIMING)],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )
        combined = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, combined)
        self.assertIn("通过", res.stdout, combined)


class CheckTestTimingRuleTest(TempTimingCase):
    """验证 <1s sleep/timeout 拦截、放行规则与基线棘轮比对。"""

    def test_intercepts_direct_sleep_timeout_and_scoped_constants(self):
        cases = (
            ("time.sleep(0.2)", "import time\n\ndef test_x():\n    time.sleep(0.2)\n", "tests/test_x.py:4:"),
            ("bare sleep(0.2)", "from time import sleep\n\ndef test_x():\n    sleep(0.2)\n", "tests/test_x.py:4:"),
            (
                "timeout=0.05",
                "import subprocess\n\ndef test_x():\n    subprocess.run(['true'], timeout=0.05)\n",
                "tests/test_x.py:4:",
            ),
            (
                "module constant SHORT = 0.3",
                "import time\n\nSHORT = 0.3\n\ndef test_x():\n    time.sleep(SHORT)\n",
                "tests/test_x.py:6:",
            ),
            (
                "local constant wait = 0.25",
                "def run_cmd(**kw):\n    pass\n\ndef test_x():\n    wait = 0.25\n    run_cmd(timeout=wait)\n",
                "tests/test_x.py:6:",
            ),
            (
                "module constant defined after function",
                "import time\n\ndef test_x():\n    time.sleep(LATE)\n\nLATE = 0.4\n",
                "tests/test_x.py:4:",
            ),
            (
                "clock.sleep with timeout=0.5 still intercepted",
                "def test_x(clock):\n    clock.sleep(0.2, timeout=0.5)\n",
                "tests/test_x.py:2:",
            ),
        )
        for index, (label, source, expected_prefix) in enumerate(cases):
            with self.subTest(label):
                repo, baseline = self.make_repo(f"intercept-{index}", {"tests/test_x.py": source})
                res = self.run_timing(repo, baseline)
                combined = res.stdout + res.stderr
                self.assertEqual(res.returncode, 1, combined)
                self.assertIn(expected_prefix, res.stderr, combined)

    def test_allows_pseudo_clock_zero_one_or_more_shadowing_and_strings(self):
        source = """\
import time

SHORT = 0.3


class ClockCase:
    def __init__(self, clock):
        self.clock = clock

    def test_ok(self, clock, fake_clock):
        clock.sleep(0.2)
        self.clock.sleep(0.1)
        fake_clock.sleep(0.25)
        time.sleep(0)
        time.sleep(0.0)
        time.sleep(1)
        time.sleep(2.5)
        self.helper(timeout=1)
        self.helper(timeout=0)
        self.helper(timeout=None)
        self.helper(timeout=False)
        self.helper(timeout=True)
        self.helper(timeout=-0.5)
        msg = "time.sleep(0.2)"
        cli = ["--timeout", "0.5"]
        return msg, cli

    def test_shadowed_by_arg(self, SHORT):
        time.sleep(SHORT)

    def test_shadowed_by_local(self):
        SHORT = 2
        time.sleep(SHORT)

    def test_shadowed_by_comp(self):
        return [time.sleep(SHORT) for SHORT in (1, 2)]

    def helper(self, **kwargs):
        return kwargs
"""
        repo, baseline = self.make_repo(
            "allowed",
            {
                "tests/test_ok.py": source,
                "tests/__pycache__/test_cached.py": "import time\ntime.sleep(0.2)\n",
            },
        )
        res = self.run_timing(repo, baseline)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_baseline_ratchet_behavior(self):
        two_hits = "import time\n\ndef test_a():\n    time.sleep(0.2)\n    time.sleep(0.3)\n"
        one_hit = "import time\n\ndef test_a():\n    time.sleep(0.2)\n"

        # 命中数等于基线上限 → 放行退出 0
        repo_eq, base_eq = self.make_repo(
            "base-eq",
            {"tests/test_a.py": two_hits},
            baseline={"tests/test_a.py": 2},
        )
        res_eq = self.run_timing(repo_eq, base_eq)
        self.assertEqual(res_eq.returncode, 0, res_eq.stdout + res_eq.stderr)

        # 命中数小于基线上限 → 放行退出 0（兼容并行工单清理）
        repo_lt, base_lt = self.make_repo(
            "base-lt",
            {"tests/test_a.py": one_hit},
            baseline={"tests/test_a.py": 2},
        )
        res_lt = self.run_timing(repo_lt, base_lt)
        self.assertEqual(res_lt.returncode, 0, res_lt.stdout + res_lt.stderr)

        # 命中数超过基线上限 → 拦截退出 1 且打印 文件:行号:
        repo_gt, base_gt = self.make_repo(
            "base-gt",
            {"tests/test_a.py": two_hits},
            baseline={"tests/test_a.py": 1},
        )
        res_gt = self.run_timing(repo_gt, base_gt)
        self.assertEqual(res_gt.returncode, 1, res_gt.stdout + res_gt.stderr)
        self.assertIn("tests/test_a.py:4:", res_gt.stderr)
        self.assertIn("tests/test_a.py:5:", res_gt.stderr)

        # 未登记文件有命中且已有基线文件保持在上限内 → 只报未登记文件并退出 1
        repo_unreg, base_unreg = self.make_repo(
            "base-unreg",
            {"tests/test_a.py": one_hit, "tests/test_new.py": one_hit},
            baseline={"tests/test_a.py": 1},
        )
        res_unreg = self.run_timing(repo_unreg, base_unreg)
        self.assertEqual(res_unreg.returncode, 1, res_unreg.stdout + res_unreg.stderr)
        self.assertIn("tests/test_new.py:4:", res_unreg.stderr)
        self.assertNotIn("tests/test_a.py:", res_unreg.stderr)


class FastRunnerAndCheckShIntegrationTest(TempTimingCase):
    """验证 check_fast_runner.py、tools/check.sh 与 AGENTS.md 接线。"""

    def _run_fast_main(self, files: list[str], timing_ok: bool) -> tuple[int | None, list[str], str]:
        runner = load_fast_runner()
        calls: list[str] = []

        def stub(name: str, answer: bool):
            def called(*_args, **_kwargs):
                calls.append(name)
                return answer

            return called

        output = io.StringIO()
        code: int | None = None
        other_funcs = (
            "run_contract_manifest",
            "run_lead_contract_copy",
            "run_import_scan",
            "run_check_copy",
            "run_contract_self",
            "run_check_ruff",
            "run_check_layers",
            "run_tests",
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "argv", ["check_fast_runner.py"]))
            stack.enter_context(mock.patch.object(runner, "changed_files", lambda _range=None: list(files)))
            stack.enter_context(mock.patch.object(runner, "run_test_timing", stub("run_test_timing", timing_ok)))
            for name in other_funcs:
                stack.enter_context(mock.patch.object(runner, name, stub(name, True)))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(output))
            try:
                runner.main()
            except SystemExit as stop:
                code = 0 if stop.code is None else int(stop.code)
        return code, calls, output.getvalue()

    def test_always_checks_and_aliases_register_timing_check(self):
        runner = load_fast_runner()
        self.assertIn("check_test_timing", runner.ALWAYS_CHECKS)
        self.assertEqual(
            runner.FILE_TEST_ALIASES.get("tools/test_timing_baseline.json"),
            ["tests/test_check_test_timing.py"],
        )
        self.assertFalse(runner.is_doc_only(["tools/test_timing_baseline.json"]))
        selected, _ = runner.select_tests(["tools/test_timing_baseline.json"])
        self.assertIn("tests/test_check_test_timing.py", selected)

    def test_fast_runner_main_runs_timing_on_code_and_skips_on_doc_only(self):
        code_fail, calls_fail, out_fail = self._run_fast_main(["tests/test_sample.py"], timing_ok=False)
        self.assertEqual(code_fail, 1, out_fail)
        self.assertIn("run_test_timing", calls_fail)
        self.assertIn("check-fast: FAIL check_test_timing", out_fail)

        code_ok, calls_ok, out_ok = self._run_fast_main(["tests/test_sample.py"], timing_ok=True)
        self.assertIsNone(code_ok, out_ok)
        self.assertIn("run_test_timing", calls_ok)
        self.assertNotIn("FAIL check_test_timing", out_ok)

        code_doc, calls_doc, out_doc = self._run_fast_main(["README.md"], timing_ok=False)
        self.assertIsNone(code_doc, out_doc)
        self.assertNotIn("run_test_timing", calls_doc)

    def test_run_test_timing_tolerates_missing_script_in_temp_root(self):
        runner = load_fast_runner()
        empty_root = self.tmp / "empty-checkout"
        empty_root.mkdir()
        with mock.patch.object(runner, "ROOT", empty_root):
            self.assertTrue(runner.run_test_timing(sys.executable))

    def test_check_sh_calls_check_test_timing_before_first_exit_0(self):
        lines = [
            (lineno, line)
            for lineno, line in enumerate(CHECK_SH.read_text(encoding="utf-8").splitlines(), 1)
            if not line.lstrip().startswith("#")
        ]
        first_exit = next((lineno for lineno, line in lines if re.search(r"\bexit 0\b", line)), None)
        self.assertIsNotNone(first_exit, "tools/check.sh 中未找到 exit 0")
        calls = [lineno for lineno, line in lines if "tools/check_test_timing.py" in line]
        self.assertTrue(calls, "tools/check.sh 中未调用 tools/check_test_timing.py")
        self.assertLess(
            calls[0],
            first_exit,
            f"tools/check_test_timing.py（第 {calls[0]} 行）必须位于首个 exit 0（第 {first_exit} 行）之前",
        )

    def test_agents_md_lists_timing_check_in_always_checks(self):
        lines = [line for line in AGENTS_MD.read_text(encoding="utf-8").splitlines() if "始终要跑的快检" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("短时限等待检查", lines[0])
        self.assertIn("只改了文档时只跑这两项比对", lines[0])


if __name__ == "__main__":
    unittest.main()
