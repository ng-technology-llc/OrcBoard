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


if __name__ == "__main__":
    unittest.main()
