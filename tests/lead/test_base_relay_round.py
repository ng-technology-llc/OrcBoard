"""接力 `relay.py` 从实现者交 `DONE` 到合并、关单的一整轮对外行为，和这一轮 gh 调用数的基线（#62）。

接下来接力起 herdr、起 gh 要改调底座，读留言要改成条件读、几个进程共用缓存。接力的写（合并、关单）发出去收不回，
这里在改之前把一整轮钉住：合并带着评审过的提交、关单留言、评审收到的任务书，以及这一轮一共调了几次 gh。

世界由 `tests.support.relay_world` 摆：假 GitHub（#56）、假 herdr（#55）、临时目录里的真 git 仓库；假评审收到
任务书就发一条通过的结论。接力从检出直接起，断言只看退出码、输出的整行、协作目录里的状态文件、假 GitHub 的状态
和调用记录、假 herdr 的标签页和收到的话。一轮只跑一次，三条用例看同一轮。
"""

import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github, fake_hc, fake_herdr, relay_world
from tests.support.run import clear_fakes, run

# 这一轮所有进程（接力自己，加它起的 roles.py、cleanup.py、stats.py）的 gh 调用总数、扣了额度的次数。
# 在 dev 的 40a17b9 上量的。「省调用」的单把数改小时只改这两个常量，不改断言。
BASELINE_TOTAL = 17
BASELINE_SPENT = 16

_TOKEN_VALUE = re.compile(r"(REVIEW_TOKEN=)\S+")


def _hide_token(text):
    return _TOKEN_VALUE.sub(r"\1***", text)


class RelayRoundCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(clear_fakes)
        cls.tmp = Path(tempfile.mkdtemp(prefix="base-relay-round-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.world = relay_world.build(cls.tmp)
        cls.done = run(cls.world.relay_argv(), cwd=cls.world.proj, env=cls.world.env)

    def explain(self):
        """断言失败时附上的排查材料：接力的输出尾巴、假评审脚本的输出。"""
        exec_log = self.world.herdr_state.parent / "exec.log"
        exec_text = exec_log.read_text(encoding="utf-8", errors="replace") if exec_log.exists() else ""
        return _hide_token(
            f"\n--- relay stdout ---\n{self.done.out[-2000:]}\n--- relay stderr ---\n{self.done.err[-4000:]}"
            f"\n--- exec.log ---\n{exec_text[-2000:]}"
        )

    def gh_argvs(self):
        return [call["argv"] for call in fake_github.calls(self.world.github_state)]

    def test_round_merges_and_closes_issue(self):
        head = self.world.head
        self.assertEqual(self.done.code, 0, self.explain())
        self.assertIn(f"merged: #7 PR #12 {head}", self.done.out.splitlines(), self.explain())

        relay_state = json.loads((self.world.coord / "relay-7.json").read_text(encoding="utf-8"))
        self.assertEqual(relay_state.get("step"), "merged")
        self.assertEqual(relay_state.get("merged_sha"), head)

        github = fake_github.load(self.world.github_state)
        self.assertEqual(github["prs"]["12"]["state"], "MERGED")
        merges = [argv for argv in self.gh_argvs() if argv[:2] == ["pr", "merge"]]
        self.assertEqual(merges, [["pr", "merge", "12", "--squash", "--match-head-commit", head]])

        issue = github["issues"]["7"]
        self.assertEqual(issue["state"], "CLOSED")
        self.assertIn("Merged in PR #12", [comment["body"] for comment in issue["comments"]])

    def test_reviewer_receives_review_brief(self):
        labels = [tab["label"] for tab in fake_herdr.tabs(self.world.herdr_state)]
        self.assertIn("orc-r7", labels, self.explain())

        got = fake_herdr.received(self.world.herdr_state, "orc-r7")
        shown = [_hide_token(text) for text in got]
        self.assertEqual(len(got), 1, shown)
        text = got[0]
        self.assertTrue(text.startswith("Read and follow "), shown)
        self.assertTrue("ISSUE=7 PR=12 " in text, shown)

    def test_gh_calls_not_above_baseline(self):
        self.assertEqual(self.done.code, 0, self.explain())
        total = len(fake_github.calls(self.world.github_state))
        spent = fake_github.spent(self.world.github_state)
        sys.stderr.write(f"gh-calls: total={total} spent={spent}\n")
        self.assertLessEqual(total, BASELINE_TOTAL, self.gh_argvs())
        self.assertLessEqual(spent, BASELINE_SPENT, self.gh_argvs())


class HcRelayRoundCase(unittest.TestCase):
    """hc 世界里一轮接力（#244）：从实现者 DONE 到一步起评审、通过、合并、关单与收窗。"""

    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(clear_fakes)
        cls.tmp = Path(tempfile.mkdtemp(prefix="base-hc-relay-round-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.world = relay_world.build(cls.tmp, backend="hc")
        cls.done = run(cls.world.relay_argv(), cwd=cls.world.proj, env=cls.world.env)

    def explain(self):
        exec_log = self.world.hc_state.parent / "exec.log"
        exec_text = exec_log.read_text(encoding="utf-8", errors="replace") if exec_log.exists() else ""
        return _hide_token(
            f"\n--- relay stdout ---\n{self.done.out[-2000:]}\n--- relay stderr ---\n{self.done.err[-4000:]}"
            f"\n--- exec.log ---\n{exec_text[-2000:]}"
        )

    def test_hc_round_merges_closes_and_retires_workers(self):
        head = self.world.head
        self.assertEqual(self.done.code, 0, self.explain())
        self.assertIn(f"merged: #7 PR #12 {head}", self.done.out.splitlines(), self.explain())

        relay_state = json.loads((self.world.coord / "relay-7.json").read_text(encoding="utf-8"))
        self.assertEqual(relay_state.get("step"), "merged")
        self.assertEqual(relay_state.get("merged_sha"), head)

        github = fake_github.load(self.world.github_state)
        self.assertEqual(github["prs"]["12"]["state"], "MERGED")
        issue = github["issues"]["7"]
        self.assertEqual(issue["state"], "CLOSED")
        self.assertIn("Merged in PR #12", [comment["body"] for comment in issue["comments"]])

        launched = [rec for rec in fake_hc.launched(self.world.hc_state) if rec.get("name") == "orc-r7"]
        self.assertEqual(len(launched), 1, launched)
        self.assertTrue(launched[0]["no_parent"])
        self.assertEqual(launched[0]["labels"].get("orc.managed"), "1")
        got = fake_hc.received(self.world.hc_state, "orc-r7")
        self.assertEqual(len(got), 1, [_hide_token(t) for t in got])
        self.assertTrue(got[0].startswith("Read and follow "))

        removed_tids = {r["tid"] for r in fake_hc.removed(self.world.hc_state)}
        self.assertIn(self.world.implementer_pane, removed_tids)
        self.assertNotIn(launched[0]["tid"], removed_tids)


if __name__ == "__main__":
    unittest.main()
