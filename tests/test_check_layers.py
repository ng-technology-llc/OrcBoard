"""分层检查（tools/check_layers.py）与快检触发判定（tools/check_fast_runner.py）的测试（#119、#120）。

覆盖：
- 真检出通过并输出基线总数与底座外 herdr/hc/gh 总数；
- 新增越界、基线放行、过期基线报错；
- 分文件基线的四种红（来源不符、源文件不存在、空基线文件、旧基线文件还在）与缺清零报错；
- orc/ 登记为 orc.base（含 _ 开头文件与 __init__.py）、同层只放行 orc.base -> common、上层可用 orc.base、orc/ 下未登记文件报错；
- orc/entry/** 与 orc/<块>/cli.py 登记为最顶层 orc.entry（高过 web），外壳可用 orc.entry 与下层公开模块，但不可用 orc.base._*，下层不可引用 orc.entry 或 cli.py；
- 八个旧包保持跳过 _ 开头文件（跨层/禁用调用仍跳过，herdr/gh 起法照扫）；
- orc.base._* 私有模块在 orc/base/ 外导入报错（含领队脚本、orcboard、web/），领队脚本与 orcboard 不查层号；
- herdr 只许在 orc/base/ 下起、gh 只许在 orc/base/github.py 里起，按文件次数进基线（超基线、归零和缺次数都红，减少未归零给提示放行）；
- tools/check.sh 在只改领队技能提前结束之前调用 tools/check_layers.py；
- check_fast_runner.layers_check_needed 覆盖新旧触发路径，且只改基线文件时快检真的跑分层检查。
"""

import importlib.util
import io
import re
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

# #120 合入时底座外起法总数上限；只往下调、不往上调，后面的改动不用跟着改它。
# 测试只保证总数不超过它，不保证总数一路变小（单调变小由评审看基线文件的改动守着）。
MAX_OUTSIDE_HERDR_STARTS = 90
MAX_OUTSIDE_GH_STARTS = 93


def load_check_fast_runner():
    """照 test_contract_sync_checks.py 用 spec_from_file_location 载入快检脚本。"""
    spec = importlib.util.spec_from_file_location("check_fast_runner", CHECK_FAST_RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RealCheckoutTest(unittest.TestCase):
    """第一条：在真检出根下运行 tools/check_layers.py，确认现有代码与基线全部通过。"""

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
        self.assertGreaterEqual(
            len(lines),
            3,
            f"最后三行应当给出基线总数、底座外起法总数与 OK，实际：\n{res.stdout}",
        )
        baseline_line, starts_line, ok_line = lines[-3:]
        self.assertIsNotNone(
            re.fullmatch(r"check_layers: baseline \d+ entries in \d+ files", baseline_line),
            f"第一行汇总应当匹配基线总数格式，实际：{baseline_line!r}\nstdout:\n{res.stdout}",
        )
        starts_match = re.fullmatch(
            r"check_layers: starts outside the base: herdr (\d+), hc (\d+), gh (\d+)",
            starts_line,
        )
        self.assertIsNotNone(
            starts_match,
            f"第二行汇总应当匹配底座外起法总数格式，实际：{starts_line!r}\nstdout:\n{res.stdout}",
        )
        self.assertEqual(
            ok_line,
            "check_layers: OK",
            f"最后一行应当为 check_layers: OK，实际：{ok_line!r}\nstdout:\n{res.stdout}",
        )
        herdr_starts = int(starts_match.group(1))
        gh_starts = int(starts_match.group(2))
        self.assertLessEqual(
            herdr_starts,
            MAX_OUTSIDE_HERDR_STARTS,
            f"底座外起 herdr 总数 {herdr_starts} 超过上限 {MAX_OUTSIDE_HERDR_STARTS}",
        )
        self.assertLessEqual(
            gh_starts,
            MAX_OUTSIDE_GH_STARTS,
            f"底座外起 gh 总数 {gh_starts} 超过上限 {MAX_OUTSIDE_GH_STARTS}",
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
            err.splitlines()[-3:],
            [
                "check_layers: baseline 0 entries in 0 files",
                "check_layers: starts outside the base: herdr 0, hc 0, gh 0",
                "check_layers: FAILED",
            ],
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
            out.splitlines()[-3:],
            [
                "check_layers: baseline 1 entries in 1 files",
                "check_layers: starts outside the base: herdr 0, hc 0, gh 0",
                "check_layers: OK",
            ],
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
            err.splitlines()[-3:],
            [
                "check_layers: baseline 1 entries in 1 files",
                "check_layers: starts outside the base: herdr 0, hc 0, gh 0",
                "check_layers: FAILED",
            ],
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
                "orc/other/x.py": "OTHER = 1\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("unregistered package file 'orc/other/x.py'", combined)
        self.assertEqual(
            err.splitlines()[-2:],
            ["check_layers: baseline 0 entries in 0 files", "check_layers: FAILED"],
        )

    def test_entry_layer_and_block_cli_can_import_entry_and_lower_public_modules(self):
        repo = self.make_repo(
            "entry-layer-allowed",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/terminal.py": "X = 1\n",
                "orc/entry/__init__.py": "from orc.base import terminal\nfrom . import table\nOK = 0\n",
                "orc/entry/table.py": "GROUPS = {'term': 'orc.base.cli'}\n",
                "orc/base/cli.py": "from orc import entry\nfrom orc.base import terminal\n",
                "orc/dispatch/cli.py": "from orc import entry\nfrom orc.base import terminal\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: OK", out)

    def test_block_cli_importing_private_orc_base_fails(self):
        repo = self.make_repo(
            "block-cli-private-base",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/_herdr.py": "H = 1\n",
                "orc/base/cli.py": "from orc.base import _herdr\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("private module 'orc.base._herdr' imported outside orc/base", combined)
        self.assertIn("orc/base/cli.py:1: private module 'orc.base._herdr' imported outside orc/base", combined)

    def test_lower_tier_importing_orc_entry_fails(self):
        cases = (
            (
                "orc-base-to-orc-entry",
                {
                    "orc/__init__.py": "",
                    "orc/base/__init__.py": "",
                    "orc/entry/__init__.py": "OK = 0\n",
                    "orc/base/terminal.py": "from orc import entry\n",
                },
                "orc/base/terminal.py:1: upward reference: orc.base (tier 1) -> orc.entry (tier 6) (orc.entry)",
            ),
            (
                "web-to-orc-entry",
                {
                    "orc/__init__.py": "",
                    "orc/entry/__init__.py": "OK = 0\n",
                    "web/x.py": "import orc.entry\n",
                },
                "web/x.py:1: upward reference: web (tier 5) -> orc.entry (tier 6) (orc.entry)",
            ),
        )
        for label, files, expected in cases:
            with self.subTest(label):
                repo = self.make_repo(label, files)
                rc, out, err = self.run_check(repo)
                combined = out + err
                self.assertEqual(rc, 1, combined)
                self.assertIn(expected, combined)

    def test_orc_base_importing_block_cli_fails(self):
        repo = self.make_repo(
            "orc-base-to-block-cli",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/cli.py": "WORDS = {}\n",
                "orc/base/terminal.py": "from orc.base import cli\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn(
            "orc/base/terminal.py:1: upward reference: orc.base (tier 1) -> orc.entry (tier 6) (orc.base.cli)",
            combined,
        )

    def test_block_cli_starting_herdr_fails(self):
        repo = self.make_repo(
            "block-cli-starts-herdr",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/cli.py": "CMD = ['herdr', 'pane', 'list']\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("orc/base/cli.py: starts herdr 1 times outside the base", combined)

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
            out.splitlines()[-3:],
            [
                "check_layers: baseline 1 entries in 1 files",
                "check_layers: starts outside the base: herdr 0, hc 0, gh 0",
                "check_layers: OK",
            ],
        )

    def test_starts_outside_base_unbaselined_fails(self):
        repo = self.make_repo(
            "starts-unbaselined",
            {
                "web/x.py": "import subprocess\nsubprocess.run(['gh', 'api', 'x'])\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("web/x.py: starts gh 1 times outside the base, baseline allows 0 (lines 2)", combined)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 0, gh 1", combined)

    def test_starts_outside_base_matching_baseline_passes(self):
        repo = self.make_repo(
            "starts-baselined-match",
            {
                "web/x.py": "import subprocess\nsubprocess.run(['gh', 'api', 'x'])\n",
                "tools/layers_baseline/web/x.py.txt": "web/x.py -> run gh | 次数：1 | 清零：B11b | 测试放行\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 0, gh 1", out)
        self.assertNotIn("check_layers: note:", out)

    def test_starts_outside_base_fewer_than_baseline_passes_with_note(self):
        repo = self.make_repo(
            "starts-baselined-fewer",
            {
                "web/x.py": "import subprocess\nsubprocess.run(['gh', 'api', 'x'])\n",
                "tools/layers_baseline/web/x.py.txt": "web/x.py -> run gh | 次数：2 | 清零：B11b | 测试减数\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn(
            "check_layers: note: web/x.py -> run gh: baseline says 2, now 1 — may lower 次数 to 1",
            out,
        )
        self.assertEqual(err, "")
        self.assertEqual(
            out.splitlines()[-3:],
            [
                "check_layers: baseline 1 entries in 1 files",
                "check_layers: starts outside the base: herdr 0, hc 0, gh 1",
                "check_layers: OK",
            ],
        )

    def test_starts_outside_base_exceeding_baseline_fails(self):
        repo = self.make_repo(
            "starts-baselined-exceed",
            {
                "web/x.py": "import subprocess\nsubprocess.run(['gh', 'api', 'x'])\nsubprocess.run(['gh', 'api', 'y'])\n",
                "tools/layers_baseline/web/x.py.txt": "web/x.py -> run gh | 次数：1 | 清零：B11b | 测试超标\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("web/x.py: starts gh 2 times outside the base, baseline allows 1 (lines 2, 3)", combined)
        self.assertNotIn("stale baseline entries", combined)

    def test_starts_outside_base_zero_with_baseline_fails_with_delete_hint(self):
        repo = self.make_repo(
            "starts-baselined-zero",
            {
                "web/x.py": "VALUE = 1\n",
                "tools/layers_baseline/web/x.py.txt": "web/x.py -> run gh | 次数：2 | 清零：B11b | 测试清零\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("web/x.py -> run gh: baseline says 2, now 0", combined)
        self.assertIn("delete", combined)

    def test_starts_baseline_missing_count_fails(self):
        repo = self.make_repo(
            "starts-missing-count",
            {
                "web/x.py": "import subprocess\nsubprocess.run(['gh', 'api', 'x'])\n",
                "tools/layers_baseline/web/x.py.txt": "web/x.py -> run gh | 清零：B11b | 缺次数\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("次数：", out + err)

    def test_herdr_allowed_in_orc_base_underscore_file(self):
        repo = self.make_repo(
            "orc-base-herdr-allowed",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/_impl.py": "CMD = ['herdr', 'pane', 'list']\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 0, gh 0", out)

    def test_gh_in_orc_base_other_file_fails(self):
        repo = self.make_repo(
            "orc-base-other-gh-fails",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/_impl.py": "CMD = ['gh', 'api']\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("orc/base/_impl.py: starts gh 1 times outside the base", combined)

    def test_gh_allowed_in_orc_base_github_py(self):
        repo = self.make_repo(
            "orc-base-github-allowed",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/github.py": "def run(*args):\n    return ['gh', *args]\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 0, gh 0", out)

    def test_for_loop_comprehension_single_tuple_and_strings_not_counted(self):
        repo = self.make_repo(
            "non-starts-ignored",
            {
                "web/x.py": (
                    "needles = ('gh',)\n"
                    "for name in ('gh', 'git'):\n"
                    "    pass\n"
                    "items = [name for name in ('herdr', 'gh')]\n"
                    "text = 'gh api and herdr pane list'\n"
                    "concat = ['gh'] + items\n"
                ),
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 0, gh 0", out)

    def test_which_herdr_and_direct_which_gh_are_counted(self):
        repo = self.make_repo(
            "which-counted",
            {
                "web/x.py": "import shutil\nshutil.which('herdr')\n",
                "web/y.py": "from shutil import which\nwhich('gh')\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("web/x.py: starts herdr 1 times outside the base", combined)
        self.assertIn("web/y.py: starts gh 1 times outside the base", combined)
        self.assertIn("check_layers: starts outside the base: herdr 1, hc 0, gh 1", combined)

    def test_which_hc_and_start_hc_are_checked_and_allowed_in_base(self):
        repo_ok = self.make_repo(
            "hc-in-base",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/_hc.py": "import shutil\nshutil.which('hc')\nCMD = ['hc', 'ls', '--json']\n",
            },
        )
        rc_ok, out_ok, err_ok = self.run_check(repo_ok)
        self.assertEqual(rc_ok, 0, out_ok + err_ok)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 0, gh 0", out_ok)

        repo_bad = self.make_repo(
            "hc-outside-base",
            {
                "web/x.py": "import shutil\nshutil.which('hc')\n",
                "orc/__init__.py": "CMD = ['hc', 'ls']\n",
            },
        )
        rc_bad, out_bad, err_bad = self.run_check(repo_bad)
        combined_bad = out_bad + err_bad
        self.assertEqual(rc_bad, 1, combined_bad)
        self.assertIn("web/x.py: starts hc 1 times outside the base", combined_bad)
        self.assertIn("orc/__init__.py: starts hc 1 times outside the base", combined_bad)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 2, gh 0", combined_bad)

    def test_lead_scripts_and_orcboard_starts_are_checked(self):
        repo = self.make_repo(
            "lead-and-orcboard-starts",
            {
                "skills/lead/scripts/demo.py": "CMD = ['herdr', 'tab', 'list']\n",
                "orcboard": "CMD = ['herdr', 'tab', 'list']\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("skills/lead/scripts/demo.py: starts herdr 1 times outside the base", combined)
        self.assertIn("orcboard: starts herdr 1 times outside the base", combined)
        self.assertIn("check_layers: starts outside the base: herdr 2, hc 0, gh 0", combined)

    def test_eight_legacy_packages_underscore_files_scan_starts(self):
        repo = self.make_repo(
            "legacy-underscore-starts",
            {
                "domain/_helper.py": "CMD = ['gh', 'api']\n",
            },
        )
        rc, out, err = self.run_check(repo)
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("domain/_helper.py: starts gh 1 times outside the base", combined)

    def test_tests_tools_ui_docs_are_not_scanned_for_starts(self):
        repo = self.make_repo(
            "non-product-dirs-ignored",
            {
                "tests/test_x.py": "CMD = ['gh', 'api']\n",
                "tools/x.py": "CMD = ['gh', 'api']\n",
                "ui/x.py": "CMD = ['gh', 'api']\n",
                "docs/x.py": "CMD = ['gh', 'api']\n",
            },
        )
        rc, out, err = self.run_check(repo)
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: starts outside the base: herdr 0, hc 0, gh 0", out)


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


class CheckShLayersOrderTest(unittest.TestCase):
    """第 7 条：tools/check.sh 在只改领队技能提前结束之前调用 tools/check_layers.py。"""

    def test_check_layers_runs_before_lead_early_exit(self):
        lines = (ROOT / "tools" / "check.sh").read_text(encoding="utf-8").splitlines()
        layers_lines = [idx for idx, line in enumerate(lines, 1) if "tools/check_layers.py" in line]
        lead_exit_lines = [idx for idx, line in enumerate(lines, 1) if "只改了领队技能" in line and "echo" in line]
        self.assertTrue(layers_lines, "tools/check.sh 里找不到 tools/check_layers.py")
        self.assertTrue(lead_exit_lines, "tools/check.sh 里找不到 只改了领队技能 的 echo 行")
        self.assertLess(
            layers_lines[0],
            lead_exit_lines[0],
            f"tools/check_layers.py（第 {layers_lines[0]} 行）必须排在 只改了领队技能 echo（第 {lead_exit_lines[0]} 行）之前",
        )


class SendExitRulesTest(unittest.TestCase):
    """#142：验证 orc.base.terminal.send/press 与 act.sendlog.prompt/send_keys 的出口限制。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="check-layers-send-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run_repo(self, name: str, files: dict[str, str]) -> tuple[int, str, str]:
        repo = self.tmp / name
        repo.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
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

    def test_allowed_send_exits_and_other_apis_pass(self):
        rc, out, err = self._run_repo(
            "allowed-send-exits",
            {
                "orc/__init__.py": "",
                "orc/base/__init__.py": "",
                "orc/base/terminal.py": "def send(t, x): pass\ndef press(t, *k): pass\ndef read(t, **kw): pass\n",
                "orc/base/_herdr.py": "from . import terminal\nX = terminal.read\n",
                "orc/base/cli.py": "from orc.base import terminal\nterminal.send('w1:p1', 'hi')\nterminal.press('w1:p1', '1')\n",
                "orc/entry/__init__.py": "",
                "act/sendlog.py": "from orc.base import terminal\nterminal.send('w1:p1', 'hi')\nterminal.press('w1:p1', 'esc')\n",
                "act/send.py": "from act import sendlog\nsendlog.prompt('w1:p1', 'hi')\nsendlog.send_keys('w1:p1', '1')\n",
                "auto_notify.py": "from act import sendlog\nX = sendlog.sending_from\n",
                "web/handler.py": "import act.sendlog\nfrom orc.base import terminal\nX = act.sendlog.MAX_PROMPT\nY = terminal.read\n",
            },
        )
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: OK", out)

    def test_forbidden_terminal_send_and_press_outside_allowed_files(self):
        base = {
            "orc/__init__.py": "",
            "orc/base/__init__.py": "",
            "orc/base/terminal.py": "def send(t, x): pass\ndef press(t, *k): pass\n",
            "orc/entry/__init__.py": "",
        }
        cases = (
            (
                "web-attr-send",
                {"web/handler.py": "from orc.base import terminal\nterminal.send('w1:p1', 'x')\n"},
                "web/handler.py:2: forbidden reference to 'terminal.send' outside act",
            ),
            (
                "web-alias-press",
                {"web/handler.py": "from orc.base import terminal as term\nterm.press('w1:p1', '1')\n"},
                "web/handler.py:2: forbidden reference to 'terminal.press' outside act",
            ),
            (
                "web-dotted-import-send",
                {"web/handler.py": "import orc.base.terminal\norc.base.terminal.send('w1:p1', 'x')\n"},
                "web/handler.py:2: forbidden reference to 'terminal.send' outside act",
            ),
            (
                "web-from-import-send",
                {"web/handler.py": "from orc.base.terminal import send\n"},
                "web/handler.py:1: forbidden reference to 'terminal.send' outside act",
            ),
            (
                "web-from-import-press",
                {"web/handler.py": "from orc.base.terminal import press as p\n"},
                "web/handler.py:1: forbidden reference to 'terminal.press' outside act",
            ),
            (
                "act-send-calling-terminal-send",
                {"act/send.py": "from orc.base import terminal\nterminal.send('w1:p1', 'x')\n"},
                "act/send.py:2: forbidden reference to 'terminal.send' outside act",
            ),
            (
                "other-cli-calling-terminal-press",
                {"orc/dispatch/cli.py": "from orc.base import terminal\nterminal.press('w1:p1', '1')\n"},
                "orc/dispatch/cli.py:2: forbidden reference to 'terminal.press' outside act",
            ),
            (
                "orc-base-impl-calling-terminal-send",
                {"orc/base/_herdr.py": "from . import terminal\nterminal.send('w1:p1', 'x')\n"},
                "orc/base/_herdr.py:2: forbidden reference to 'terminal.send' outside act",
            ),
        )
        for label, extra, expected in cases:
            with self.subTest(label):
                rc, out, err = self._run_repo(label, {**base, **extra})
                combined = out + err
                self.assertEqual(rc, 1, combined)
                self.assertIn(expected, combined)

    def test_forbidden_sendlog_prompt_and_send_keys_outside_act_send(self):
        base = {
            "orc/__init__.py": "",
            "orc/base/__init__.py": "",
            "orc/base/terminal.py": "def send(t, x): pass\ndef press(t, *k): pass\n",
            "act/sendlog.py": "def prompt(p, t): pass\ndef send_keys(p, k): pass\n",
        }
        cases = (
            (
                "outbox-attr-prompt",
                {"act/outbox.py": "from act import sendlog\nsendlog.prompt('w1:p1', 'x')\n"},
                "act/outbox.py:2: forbidden reference to 'sendlog.prompt' outside act",
            ),
            (
                "outbox-rel-send-keys",
                {"act/outbox.py": "from . import sendlog\nsendlog.send_keys('w1:p1', '1')\n"},
                "act/outbox.py:2: forbidden reference to 'sendlog.send_keys' outside act",
            ),
            (
                "web-import-act-sendlog-prompt",
                {"web/handler.py": "import act.sendlog\nact.sendlog.prompt('w1:p1', 'x')\n"},
                "web/handler.py:2: forbidden reference to 'sendlog.prompt' outside act",
            ),
            (
                "web-alias-sendlog-send-keys",
                {"web/handler.py": "from act import sendlog as sl\nsl.send_keys('w1:p1', '1')\n"},
                "web/handler.py:2: forbidden reference to 'sendlog.send_keys' outside act",
            ),
            (
                "web-from-import-prompt",
                {"web/handler.py": "from act.sendlog import prompt\n"},
                "web/handler.py:1: forbidden reference to 'sendlog.prompt' outside act",
            ),
            (
                "sendlog-from-import-self",
                {"act/sendlog.py": "from act.sendlog import send_keys\n"},
                "act/sendlog.py:1: forbidden reference to 'sendlog.send_keys' outside act",
            ),
            (
                "cli-calling-sendlog-prompt",
                {"orc/base/cli.py": "sendlog.prompt('w1:p1', 'x')\n"},
                "orc/base/cli.py:1: forbidden reference to 'sendlog.prompt' outside act",
            ),
        )
        for label, extra, expected in cases:
            with self.subTest(label):
                rc, out, err = self._run_repo(label, {**base, **extra})
                combined = out + err
                self.assertEqual(rc, 1, combined)
                self.assertIn(expected, combined)

    def test_restricted_send_reference_baseline_and_stale(self):
        base = {
            "orc/__init__.py": "",
            "orc/base/__init__.py": "",
            "orc/base/terminal.py": "def send(t, x): pass\n",
            "tools/layers_baseline/web/handler.py.txt": "web/handler.py -> terminal.send | 清零：R1 | 过渡放行\n",
        }
        rc, out, err = self._run_repo(
            "send-baselined",
            {**base, "web/handler.py": "from orc.base import terminal\nterminal.send('w1:p1', 'x')\n"},
        )
        self.assertEqual(rc, 0, out + err)
        self.assertIn("check_layers: OK", out)

        rc, out, err = self._run_repo(
            "send-stale",
            {**base, "web/handler.py": "from orc.base import terminal\n"},
        )
        combined = out + err
        self.assertEqual(rc, 1, combined)
        self.assertIn("web/handler.py -> terminal.send：已修好，请删掉这一行", combined)


if __name__ == "__main__":
    unittest.main()
