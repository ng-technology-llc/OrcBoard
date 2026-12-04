"""分层检查（tools/check_layers.py）与快检触发判定（tools/check_fast_runner.py）的测试（#119）。

覆盖：
- 真检出通过并输出基线总数（12 条、10 个文件）；
- 新增越界、基线放行、过期基线报错；
- 分文件基线的四种红（来源不符、源文件不存在、空基线文件、旧基线文件还在）与缺清零报错；
- orc/ 登记为 orc.base（含 _ 开头文件与 __init__.py）、同层只放行 orc.base -> common、上层可用 orc.base、orc/ 下未登记文件报错；
- 八个旧包保持跳过 _ 开头文件；
- orc.base._* 私有模块在 orc/base/ 外导入报错（含领队脚本、orcboard、web/），领队脚本与 orcboard 不查层号；
- check_fast_runner.layers_check_needed 覆盖新旧触发路径，且只改基线文件时快检真的跑分层检查。
"""

import importlib.util
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
CHECK_LAYERS = ROOT / "tools" / "check_layers.py"
CHECK_FAST_RUNNER = ROOT / "tools" / "check_fast_runner.py"
TIMEOUT = 60


def load_check_fast_runner():
    """照 test_contract_sync_checks.py 用 spec_from_file_location 载入快检脚本。"""
    spec = importlib.util.spec_from_file_location("check_fast_runner", CHECK_FAST_RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RealCheckoutTest(unittest.TestCase):
    """第一条：在真检出根下运行 tools/check_layers.py，确认现有代码与 12 条基线全部通过。"""

    def test_real_checkout_passes_with_expected_baseline_summary(self):
        res = subprocess.run(
            [sys.executable, "-I", "tools/check_layers.py"],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )
        self.assertEqual(res.returncode, 0, f"真检出应当通过\nstdout:\n{res.stdout}\nstderr:\n{res.stderr}")
        lines = res.stdout.splitlines()
        self.assertEqual(
            lines[-2:],
            ["check_layers: baseline 12 entries in 10 files", "check_layers: OK"],
            f"最后两行应当给出基线总数与 OK，实际：\n{res.stdout}",
        )


class TempRepoCheckLayersTest(unittest.TestCase):
    """在临时目录构造隔离的小仓库，验证分层检查各类放行与报错。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="check-layers-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def make_repo(self, name: str, files: dict[str, str]) -> Path:
        repo = self.tmp / name
        repo.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return repo

    def run_check(self, repo: Path) -> tuple[int, str, str]:
        res = subprocess.run(
            [
                sys.executable,
                "-I",
                str(CHECK_LAYERS),
                "--root",
                str(repo),
                "--baseline",
                str(repo / "tools" / "layers_baseline"),
            ],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )
        return res.returncode, res.stdout, res.stderr

    def test_new_violation_without_baseline_fails_and_prints_count(self):
        repo = self.make_repo("new-violation", {"domain/x.py": "import subprocess\n"})
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("domain/x.py:1: domain layer forbidden import 'subprocess'", combined)
        self.assertEqual(
            err.splitlines()[-2:],
            ["check_layers: baseline 0 entries in 0 files", "check_layers: FAILED"],
        )

    def test_violation_covered_by_per_file_baseline_passes(self):
        repo = self.make_repo(
            "baselined",
            {
                "domain/x.py": "import subprocess\n",
                "tools/layers_baseline/domain/x.py.txt": "domain/x.py -> subprocess | 清零：R1 | 测试放行\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(
            out.splitlines()[-2:],
            ["check_layers: baseline 1 entries in 1 files", "check_layers: OK"],
        )

    def test_stale_baseline_entry_fails_with_delete_hint(self):
        repo = self.make_repo(
            "stale",
            {
                "domain/x.py": "VALUE = 1\n",
                "tools/layers_baseline/domain/x.py.txt": "domain/x.py -> subprocess | 清零：R1 | 测试过期\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("domain/x.py -> subprocess：已修好，请删掉这一行", combined)
        self.assertEqual(
            err.splitlines()[-2:],
            ["check_layers: baseline 1 entries in 1 files", "check_layers: FAILED"],
        )

    def test_four_new_baseline_errors(self):
        cases = (
            (
                "entry-names-another-source",
                {
                    "domain/x.py": "import subprocess\n",
                    "domain/y.py": "VALUE = 1\n",
                    "tools/layers_baseline/domain/x.py.txt": "domain/y.py -> subprocess | 清零：R1 | 写错文件名\n",
                },
                "check_layers: baseline file tools/layers_baseline/domain/x.py.txt: entry names another source: domain/y.py -> subprocess | 清零：R1 | 写错文件名",
            ),
            (
                "source-no-longer-exists",
                {
                    "tools/layers_baseline/domain/gone.py.txt": "domain/gone.py -> subprocess | 清零：R1 | 源文件已删\n",
                },
                "check_layers: baseline file tools/layers_baseline/domain/gone.py.txt: source domain/gone.py no longer exists — delete it",
            ),
            (
                "empty-baseline-file",
                {
                    "domain/x.py": "VALUE = 1\n",
                    "tools/layers_baseline/domain/x.py.txt": "# 只有注释\n\n",
                },
                "check_layers: baseline file tools/layers_baseline/domain/x.py.txt has no entries — delete it",
            ),
            (
                "old-baseline-still-exists",
                {
                    "domain/x.py": "VALUE = 1\n",
                    "tools/layers_baseline.txt": "# 旧文件未删\n",
                },
                "check_layers: old baseline tools/layers_baseline.txt still exists — move its entries into tools/layers_baseline/",
            ),
        )
        for label, files, expected_line in cases:
            with self.subTest(label):
                repo = self.make_repo(label, files)
                rc, out, err = self.run_check(repo)
                combined = out + err
                self.assertEqual(rc, 1, combined)
                self.assertIn(expected_line, combined)
                self.assertIn("check_layers: FAILED", err.splitlines())

    def test_baseline_entry_missing_clear_ticket_still_fails(self):
        repo = self.make_repo(
            "missing-clear",
            {
                "domain/x.py": "import subprocess\n",
                "tools/layers_baseline/domain/x.py.txt": "domain/x.py -> subprocess | 没写单号\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("check_layers: baseline entry missing '清零：':", out + err)

    def test_orc_base_underscore_file_upward_import_fails(self):
        repo = self.make_repo(
            "orc-base-upward",
            {
                "web/handler.py": "HANDLER = 1\n",
                "orc/base/_impl.py": "import web.handler\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("upward reference: orc.base (tier 1) -> web (tier 5)", combined)

    def test_orc_base_allows_common_and_internal_private_imports(self):
        repo = self.make_repo(
            "orc-base-allowed",
            {
                "readonly.py": "FLAG = False\n",
                "common/remote_ids.py": "REMOTE_ID = 1\n",
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/_impl.py": "IMPL = 1\n",
                "orc/base/terminal.py": (
                    "import readonly\n"
                    "from common.remote_ids import REMOTE_ID\n"
                    "from orc.base import _impl\n"
                ),
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: OK", out)

    def test_common_importing_orc_base_fails(self):
        repo = self.make_repo(
            "common-to-orc-base",
            {
                "orc/base/terminal.py": "X = 1\n",
                "common/x.py": "import orc.base.terminal\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("disallowed same-tier reference: common -> orc.base", combined)

    def test_higher_tiers_can_import_orc_base_public_modules(self):
        repo = self.make_repo(
            "web-and-domain-to-orc-base",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/terminal.py": "X = 1\n",
                "web/x.py": "from orc.base import terminal\n",
                "domain/x.py": "from orc.base import terminal\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: OK", out)

    def test_unregistered_orc_package_file_fails(self):
        repo = self.make_repo(
            "unregistered-orc",
            {
                "orc/entry/cli.py": "CLI = 1\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("unregistered package file 'orc/entry/cli.py'", combined)
        self.assertEqual(
            err.splitlines()[-2:],
            ["check_layers: baseline 0 entries in 0 files", "check_layers: FAILED"],
        )

    def test_eight_legacy_packages_still_skip_underscore_files(self):
        repo = self.make_repo(
            "legacy-skip-underscore",
            {
                "domain/_helper.py": "import subprocess\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)

    def test_private_orc_base_imports_outside_orc_base_fail(self):
        cases = (
            (
                "lead-script-import",
                {
                    "orc/base/_impl.py": "X = 1\n",
                    "skills/lead/scripts/demo.py": "import orc.base._impl\n",
                },
                "skills/lead/scripts/demo.py:1: private module 'orc.base._impl' imported outside orc/base",
            ),
            (
                "orcboard-from-private-import",
                {
                    "orc/base/_impl.py": "x = 1\n",
                    "orcboard": "from orc.base._impl import x\n",
                },
                "orcboard:1: private module 'orc.base._impl' imported outside orc/base",
            ),
            (
                "web-from-base-import-private",
                {
                    "orc/base/_impl.py": "X = 1\n",
                    "web/x.py": "from orc.base import _impl\n",
                },
                "web/x.py:1: private module 'orc.base._impl' imported outside orc/base",
            ),
        )
        for label, files, expected in cases:
            with self.subTest(label):
                repo = self.make_repo(label, files)
                rc, out, err = self.run_check(repo)
                combined = out + err
                self.assertEqual(rc, 1, combined)
                self.assertIn("private module 'orc.base._impl'", combined)
                self.assertIn(expected, combined)

    def test_lead_scripts_and_orcboard_only_check_private_base_imports(self):
        repo = self.make_repo(
            "lead-and-orcboard-no-tier-check",
            {
                "orc/base/terminal.py": "X = 1\n",
                "web/handler.py": "Y = 1\n",
                "skills/lead/scripts/demo.py": "import subprocess\nfrom orc.base import terminal\n",
                "orcboard": "import urllib.request\nimport web.handler\nfrom orc.base import terminal\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)

    def test_private_orc_base_import_can_be_baselined(self):
        repo = self.make_repo(
            "private-baselined",
            {
                "orc/base/_impl.py": "x = 1\n",
                "orcboard": "from orc.base._impl import x\n",
                "tools/layers_baseline/orcboard.txt": "orcboard -> orc.base._impl | 清零：R1 | 过渡期放行\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(
            out.splitlines()[-2:],
            ["check_layers: baseline 1 entries in 1 files", "check_layers: OK"],
        )


class FastRunnerLayersNeededTest(unittest.TestCase):
    """验证 check_fast_runner.layers_check_needed 的触发条件。"""

    def test_layers_check_needed_paths(self):
        runner = load_check_fast_runner()
        self.assertTrue(hasattr(runner, "layers_check_needed"), "check_fast_runner 缺少 layers_check_needed")

        expected_true = (
            "orc/base/x.py",
            "skills/lead/scripts/x.py",
            "orcboard",
            "tools/check_layers.py",
            "tools/layers_baseline/domain/asks.py.txt",
            "domain/asks.py",
            "server.py",
        )
        for path in expected_true:
            with self.subTest(expected=True, path=path):
                self.assertTrue(runner.layers_check_needed([path]), f"{path} 应当触发分层检查")

        expected_false = (
            "docs/testing.md",
            "tests/test_x.py",
            "skills/lead/SKILL.md",
            "skills/lead/scripts/shim/git",
            "tools/check_copy.py",
        )
        for path in expected_false:
            with self.subTest(expected=False, path=path):
                self.assertFalse(runner.layers_check_needed([path]), f"{path} 不应当触发分层检查")

    def test_baseline_only_change_still_runs_layers_check(self):
        """基线文件是 .txt：整个提交只改基线时，不能被「只改了文档」提前放走。"""
        runner = load_check_fast_runner()
        calls = []
        runner.changed_files = lambda commit_range: ["tools/layers_baseline/domain/asks.py.txt"]
        runner.run_contract_manifest = lambda python: True
        runner.run_lead_contract_copy = lambda python: True
        runner.run_check_layers = lambda python: calls.append(python) or False
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", ["check_fast_runner.py"]):
            with redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(SystemExit) as raised:
                    runner.main()
        self.assertEqual(raised.exception.code, 1, out.getvalue() + err.getvalue())
        self.assertEqual(len(calls), 1)
        self.assertIn("check-fast: FAIL check_layers", err.getvalue())


if __name__ == "__main__":
    unittest.main()
