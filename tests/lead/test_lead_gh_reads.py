"""`ledger.py`、`stats.py`、`scope-closure.py` 经底座起 `gh` 读 GitHub 的对外行为（#164）。

补上此前没有测试看着的三处 `gh` 读调用（`ledger.py` 的 `fetch_page`、`stats.py` 的
`fetch_merged_prs`、`scope-closure.py` 的 `read_body`），以及 `scope-closure.py` 只在
需要起 `gh` 时才局部导入 `_product` 和底座的设计。

脚本全部经 `tests.support.run` 从命令行启动，假 `gh` 使用 `tests.support.fake_github`。
断言只看退出码、输出和假 `gh` 的调用记录（`calls`），不导入被测脚本。仓库名、单号、
合并请求和文件都是虚构的。
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github as fg
from tests.support.run import CHECKOUT, clear_fakes, run

SCRIPTS = CHECKOUT / "skills" / "lead" / "scripts"
REPO = "example-org/demo"
SCOPE_FILE = "src/demo.py"
SCOPE_BODY = f"## 可写的文件\n\n- `{SCOPE_FILE}`\n"
MISSING_CHECKOUT_MSG = "error: 找不到 OrcBoard 检出"


def shown(done):
    return f"\n退出码 {done.code}\n标准输出：\n{done.out}标准错误：\n{done.err}"


class GhReadsCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-gh-reads-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.coord = self.work / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        self.state_dir = self.tmp / "lead-state"
        self.state = fg.new_world(self.tmp / "world" / "state.json", repo=REPO)
        fg.install_fake_gh(self.state)

    def env(self, **extra):
        values = {
            "HOME": str(self.home),
            "LEAD_STATE_DIR": str(self.state_dir),
        }
        values.update(extra)
        return values

    def gh_calls(self):
        return [call["argv"] for call in fg.calls(self.state)]

    def init_repo(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        for args in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "config", "commit.gpgsign", "false"],
        ):
            done = run(args, cwd=repo)
            self.assertEqual(done.code, 0, shown(done))
        target = repo / SCOPE_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# demo\n", encoding="utf-8")
        for args in (
            ["git", "add", SCOPE_FILE],
            ["git", "commit", "-q", "-m", "init"],
        ):
            done = run(args, cwd=repo)
            self.assertEqual(done.code, 0, shown(done))
        return repo

    def copy_scope_closure(self):
        deployed = self.tmp / "deployed"
        deployed.mkdir()
        shutil.copy2(SCRIPTS / "scope-closure.py", deployed / "scope-closure.py")
        shutil.copy2(SCRIPTS / "_product.py", deployed / "_product.py")
        return deployed / "scope-closure.py"

    def test_1_ledger_sync_reads_closed_issues_via_gh(self):
        """关单账本：无账本时跑 `ledger.py sync`，退出 0、无 error: ledger sync、假 gh 记下 api -i 读。"""
        done = run(
            [
                sys.executable, "-I", str(SCRIPTS / "ledger.py"),
                "sync", "--repo", REPO, "--coord-dir", str(self.coord),
            ],
            cwd=self.work,
            env=self.env(),
        )
        self.assertEqual(done.code, 0, shown(done))
        combined = done.out + done.err
        self.assertNotIn("error: ledger sync", combined, shown(done))
        calls = self.gh_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][:2], ["api", "-i"], calls)
        self.assertTrue(calls[0][2].startswith(f"repos/{REPO}/issues?"), calls)

        with self.subTest("带 ETag 再同步一次：HTTP 304 返回退出码 1 也照常成功"):
            again = run(
                [
                    sys.executable, "-I", str(SCRIPTS / "ledger.py"),
                    "sync", "--repo", REPO, "--coord-dir", str(self.coord),
                ],
                cwd=self.work,
                env=self.env(),
            )
            self.assertEqual(again.code, 0, shown(again))
            self.assertNotIn("error: ledger sync", again.out + again.err, shown(again))
            calls = self.gh_calls()
            self.assertEqual(len(calls), 2, calls)
            self.assertIn("-H", calls[1], calls[1])
            self.assertEqual(fg.spent(self.state), 1, "304 不应扣额度")

    def test_2_stats_rounds_lists_merged_prs_via_gh(self):
        """统计：假仓库有一个已合并 PR，跑 `stats.py rounds --days 7`，退出 0、假 gh 记下 pr list。"""
        fg.add_pr(
            self.state, 12,
            title="编的合并请求",
            head_ref="issue-7",
            head_sha="a" * 40,
            base="dev",
            state="MERGED",
        )
        done = run(
            [
                sys.executable, "-I", str(SCRIPTS / "stats.py"),
                "rounds", "--days", "7", "--repo", REPO,
            ],
            cwd=self.work,
            env=self.env(),
        )
        self.assertEqual(done.code, 0, shown(done))
        self.assertIn("0 次退回：1 个", done.out, shown(done))
        calls = self.gh_calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertEqual(calls[0][:5], ["pr", "list", "--state", "merged", "--search"], calls)
        self.assertTrue(calls[0][5].startswith("merged:>="), calls)

    def test_3_scope_closure_reads_issue_body_via_gh(self):
        """范围核对：假仓库放一张可写文件在临时仓库存在的单，跑 `--issue`，退出 0、closure 收尾、记下 issue view。"""
        repo = self.init_repo()
        fg.add_issue(self.state, 7, title="编的范围核对单", body=SCOPE_BODY)
        done = run(
            [
                sys.executable, "-I", str(SCRIPTS / "scope-closure.py"),
                "--repo-dir", str(repo), "--issue", "7", "--repo", REPO,
            ],
            cwd=self.work,
            env=self.env(),
        )
        self.assertEqual(done.code, 0, shown(done))
        lines = done.out.splitlines()
        self.assertTrue(lines and lines[-1].startswith("closure:"), shown(done))
        self.assertEqual(
            self.gh_calls(),
            [["issue", "view", "7", "--json", "body", "--jq", ".body", "--repo", REPO]],
        )

    def test_4_scope_closure_with_body_runs_without_checkout(self):
        """局部导入：副本目录 + 无检出的 ORCBOARD_HOME + 无 orcboard PATH，拿 `--body` 跑退出 0 且不起 gh。"""
        repo = self.init_repo()
        copied_script = self.copy_scope_closure()
        not_checkout = self.tmp / "not-checkout"
        not_checkout.mkdir()
        body_file = self.tmp / "body.md"
        body_file.write_text(SCOPE_BODY, encoding="utf-8")
        done = run(
            [
                sys.executable, "-I", str(copied_script),
                "--repo-dir", str(repo), "--body", str(body_file),
            ],
            cwd=self.work,
            env=self.env(ORCBOARD_HOME=str(not_checkout)),
        )
        self.assertEqual(done.code, 0, shown(done))
        lines = done.out.splitlines()
        self.assertTrue(lines and lines[-1].startswith("closure:"), shown(done))
        self.assertEqual(self.gh_calls(), [])

    def test_5_scope_closure_with_issue_in_deployed_copy_uses_product_checkout(self):
        """不变式：`scope-closure.py --issue` 从副本跑时，找不到检出由 `_product` 退出 2；给对检出则照常起 gh。"""
        repo = self.init_repo()
        fg.add_issue(self.state, 7, title="编的范围核对单", body=SCOPE_BODY)
        copied_script = self.copy_scope_closure()
        not_checkout = self.tmp / "not-checkout"
        not_checkout.mkdir()

        missing_done = run(
            [
                sys.executable, "-I", str(copied_script),
                "--repo-dir", str(repo), "--issue", "7", "--repo", REPO,
            ],
            cwd=self.work,
            env=self.env(ORCBOARD_HOME=str(not_checkout)),
        )
        self.assertEqual(missing_done.code, 2, shown(missing_done))
        self.assertIn(MISSING_CHECKOUT_MSG, missing_done.err, shown(missing_done))
        self.assertEqual(self.gh_calls(), [])

        ok_done = run(
            [
                sys.executable, "-I", str(copied_script),
                "--repo-dir", str(repo), "--issue", "7", "--repo", REPO,
            ],
            cwd=self.work,
            env=self.env(ORCBOARD_HOME=str(CHECKOUT)),
        )
        self.assertEqual(ok_done.code, 0, shown(ok_done))
        lines = ok_done.out.splitlines()
        self.assertTrue(lines and lines[-1].startswith("closure:"), shown(ok_done))
        self.assertEqual(
            self.gh_calls(),
            [["issue", "view", "7", "--json", "body", "--jq", ".body", "--repo", REPO]],
        )


if __name__ == "__main__":
    unittest.main()
