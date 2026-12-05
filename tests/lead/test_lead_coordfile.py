"""`coordfile.herdr_agent_name` 按窗格取领队名字的对外行为（#147）。

`questions.py` 不传 `--name` 时经 `coordfile.herdr_agent_name` 查窗格上的 AI 名字写进
`questions.json` 的 `lead.name`。底座 `terminal.get` 对没有 AI 的窗格仍会返回一个
`TermInfo`，其 `name` 是标签页名、`kind` 是 `None`，所以这里专门守住：有 AI 时记 AI
的名字，只有命名标签页而没有 AI 时记空串。

脚本经 `tests.support.run.lead` 从命令行跑，`herdr` 是 `tests.support.fake_herdr`
的假 herdr。
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_herdr as fh
from tests.support.run import clear_fakes, lead


class CoordfileAgentNameCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-coordfile-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.coord = self.tmp / "coord"
        self.coord.mkdir()

        self.herdr = fh.new_world(self.tmp / "herdr")
        fh.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label="tab-lead")
        fh.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.project)
        fh.add_agent(self.herdr, "w1:p1", name="lead-demo", session="s-1")
        fh.add_tab(self.herdr, "w1:t2", ws="w1", label="tab-plain")
        fh.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.project)
        fh.install_fake_herdr(self.herdr)

    def stamp_lead_name(self, pane: str) -> str:
        done = lead(
            "questions.py",
            "stamp",
            "--coord-dir",
            str(self.coord),
            "--pane",
            pane,
            cwd=self.project,
        )
        self.assertEqual(done.code, 0, done.out + done.err)
        doc = json.loads((self.coord / "questions.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["lead"]["pane"], pane)
        return doc["lead"]["name"]

    def test_1_pane_with_ai_records_agent_name(self):
        """窗格上有 AI 时，`lead.name` 记下 AI 的名字。"""
        self.assertEqual(self.stamp_lead_name("w1:p1"), "lead-demo")

    def test_2_pane_without_ai_on_named_tab_records_empty_name(self):
        """窗格上没有 AI、只有一个有名字的标签页时，`lead.name` 记空串。"""
        self.assertEqual(self.stamp_lead_name("w1:p2"), "")


# ---------------------------------------------------------------------------
# #210：`resolve_pane` 不给 `--pane` 时，当前窗格经底座 `terminal.current_ref()` 取，并裁掉两头空白。
#
# 底座只在这里打桩（`mock.patch.object(terminal, "current_ref")`），测试进程里没有任何 `HERDR_*` 变量
# （`tests/_isolation.py` 清掉了）。改动前 `resolve_pane` 直接读环境变量，所以「底座报了当前窗格」的几条今天都红。
# 底座报全空白时以底座为准：环境里另留着一个窗格号也不用（和 #209 钩子的做法一样）。
# `questions.py` 在进程里经 `main(argv)` 跑，`--name` 写死，不起 herdr；协作目录是临时目录。
# ---------------------------------------------------------------------------

import contextlib  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
from unittest import mock  # noqa: E402

from tests.support.run import CHECKOUT  # noqa: E402

_SCRIPTS = str(CHECKOUT / "skills" / "lead" / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
import coordfile  # noqa: E402
import questions  # noqa: E402
from orc.base import terminal  # noqa: E402

NO_PANE = "no pane: set HERDR_PANE_ID or pass --pane"


class ResolvePaneViaBaseCase(unittest.TestCase):
    """`coordfile.resolve_pane` 和 `questions.py` 的 `--pane`：当前窗格经底座取（#210）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-coordfile-pane-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def base_says(self, ref):
        """本条用例余下的部分，底座的当前窗格是 `ref`。"""
        patcher = mock.patch.object(terminal, "current_ref", return_value=ref)
        patcher.start()
        self.addCleanup(patcher.stop)

    def resolve(self, pane_arg=None):
        """调 `resolve_pane`；报 `UsageError` 时判失败并带上报错（不让它成为未处理的异常）。"""
        try:
            return coordfile.resolve_pane(pane_arg)
        except coordfile.UsageError as exc:
            self.fail(f"底座报了当前窗格，resolve_pane 却报错：{exc}")

    def test_1_no_pane_arg_reads_the_current_pane_from_the_base(self):
        """不给 `--pane`、环境里没有 `HERDR_PANE_ID`：用底座报的当前窗格 `w1:p9`。"""
        self.assertNotIn("HERDR_PANE_ID", os.environ, "夹具：测试进程里不该有 HERDR_PANE_ID")
        self.base_says("w1:p9")
        self.assertEqual(self.resolve(None), "w1:p9")

    def test_2_current_pane_with_spaces_is_trimmed(self):
        """底座报的当前窗格两头带空白（`"  w1:p9  "`）：裁成 `w1:p9`。"""
        self.base_says("  w1:p9  ")
        self.assertEqual(self.resolve(None), "w1:p9")

    def test_3_blank_current_pane_is_refused(self):
        """底座报全空白（`"   "`）：报 `UsageError`，原文不变；环境里另留着的窗格号 `w1:p2` 不用。"""
        self.base_says("   ")
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}):
            with self.assertRaises(coordfile.UsageError) as caught:
                got = coordfile.resolve_pane(None)
                self.fail(f"底座报全空白，resolve_pane 却给了 {got!r}")
        self.assertEqual(str(caught.exception), NO_PANE)

    def test_4_pane_option_before_and_after_the_subcommand(self):
        """`questions.py stamp` 记下的 `lead.pane`：不给 `--pane` 用底座的当前窗格；主命令、子命令的 `--pane` 照旧优先，
        两处都给时子命令那个算数（子命令解析器的默认值是 SUPPRESS，不会把主命令给的值盖成当前窗格）。"""
        self.base_says("w1:p9")
        cases = (
            ("都不给：用底座的当前窗格", [], [], "w1:p9"),
            ("只在主命令给", ["--pane", "w1:p1"], [], "w1:p1"),
            ("只在子命令给", [], ["--pane", "w1:p1"], "w1:p1"),
            ("两处都给：子命令的算数", ["--pane", "w1:p2"], ["--pane", "w1:p1"], "w1:p1"),
        )
        for index, (label, before, after, expected) in enumerate(cases):
            with self.subTest(label):
                coord = self.tmp / f"coord-{index}"
                coord.mkdir()
                argv = [*before, "stamp", "--coord-dir", str(coord), "--name", "lead-demo", *after]
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = questions.main(argv)
                self.assertEqual(code, 0, f"questions.py {' '.join(argv)} 退出 {code}：{err.getvalue()}")
                doc = json.loads((coord / "questions.json").read_text(encoding="utf-8"))
                self.assertEqual(doc["lead"], {"name": "lead-demo", "pane": expected})


if __name__ == "__main__":
    unittest.main()
