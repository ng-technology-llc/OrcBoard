"""重跑名额与修复单挂起共用的七处 gh 读改走调用方给的底座入口（#165）。

手工重跑（`rerun.py`）与接力（`relay.py`）共用 `reruns.py` 里的 3 处读和
`relay.py` 模块级的 4 处读。这里盯住这 7 处：
- 手工重跑一侧在临时 git 仓库和假 GitHub 里跑 `rerun.py` 与 `reruns.py check`；
- 接力一侧在进程里用 `Relay.__new__(Relay)` 接上桩读法 `Reader`，把 `run_cmd` 和
  `wake` 换成一调就失败的函数，确认这几处改走 `Relay.gh` 且命令不再带开头 `"gh"`。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from tests.lead import test_base_github_rerun as base
from tests.support import fake_github as fg
from tests.support.run import CHECKOUT, clear_fakes, lead, run

if str(base.SCRIPTS) not in sys.path:
    sys.path.insert(0, str(base.SCRIPTS))
import relay  # noqa: E402


class Reader:
    """按参数前缀答 JSON 的桩读法，签名与 `Relay.gh` 一致。"""

    def __init__(self, answers: dict[tuple[str, ...], Any]) -> None:
        self.answers = sorted(answers.items(), key=lambda item: len(item[0]), reverse=True)
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = [str(arg) for arg in args]
        self.calls.append(argv)
        if argv and argv[0] == "gh":
            return subprocess.CompletedProcess(argv, 2, "", "unexpected leading gh")
        for prefix, payload in self.answers:
            if tuple(argv[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(argv, 0, json.dumps(payload, ensure_ascii=False), "")
        return subprocess.CompletedProcess(argv, 1, "", f"unmatched args: {argv}")


class CoveredFailureTest(base.RerunCase):
    """手工重跑一侧：修复单覆盖、补跑判定、事故灯查任务与 `reruns.py check` 均走底座读法。"""

    test_1_reruns_only_the_failed_jobs_and_records_it = None
    test_2_refuses_when_the_commit_used_its_rerun = None
    test_3_failed_rerun_is_not_recorded = None
    test_4_every_gh_call_goes_through_the_shim = None
    test_5_real_guard_lets_the_rerun_through = None
    test_6_without_the_shim_the_stand_in_is_not_called = None

    def setUp(self):
        super().setUp()
        for args in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "config", "commit.gpgsign", "false"],
        ):
            done = run(args, cwd=self.work)
            self.assertEqual(done.code, 0, done.err)
        (self.work / "tests").mkdir()
        (self.work / "tests" / "test_demo.py").write_text(
            "def test_demo():\n    assert True\n", encoding="utf-8"
        )
        for args in (
            ["git", "add", "tests/test_demo.py"],
            ["git", "commit", "-q", "-m", "init"],
        ):
            done = run(args, cwd=self.work)
            self.assertEqual(done.code, 0, done.err)
        sha_done = run(["git", "rev-parse", "HEAD"], cwd=self.work)
        self.assertEqual(sha_done.code, 0, sha_done.err)
        self.sha = sha_done.out.strip()

        clear_fakes()
        self.state = fg.new_world(self.tmp / "fix-world" / "state.json", repo="example-org/demo")
        fg.add_issue(self.state, 7, title="编的修复单", body="编的正文")
        fg.add_run(
            self.state,
            int(base.RUN),
            name="ci",
            head_sha=self.sha,
            branch="issue-7",
            conclusion="failure",
            attempt=1,
            jobs=base.JOBS,
            log_failed="unit\tRun tests\tFAILED tests/test_demo.py::test_demo - AssertionError\n",
        )
        fg.add_pr(
            self.state,
            21,
            title="编的合并请求",
            head_ref="issue-7",
            head_sha=self.sha,
            files=("src/app.py",),
        )
        self.fake_gh_dir = fg.install_fake_gh(self.state)

    def test_covered_failure_is_not_rerun(self):
        """失败的测试文件都在开着的修复单「修的测试」里时，拒绝重跑并等该单合入。"""
        fg.add_issue(
            self.state,
            9,
            title="修测试",
            body="## 修的测试\n\n- `tests/test_demo.py`\n",
        )
        done = self.rerun()
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(
            done.out.splitlines(),
            ["拒绝：失败的测试文件都在开着的 #9 的「修的测试」里，没有重跑：等 #9 合入。"],
        )
        calls = self.gh_calls()
        self.assertIn(
            ["issue", "list", "--state", "open", "--limit", "500", "--json", "number,title,body,state"],
            calls,
        )
        self.assertEqual([argv for argv in calls if argv[:2] == ["run", "rerun"]], [])

    def test_uncovered_failure_is_rerun(self):
        """开着的修复单没覆盖这次失败文件时，照常重跑。"""
        fg.add_issue(
            self.state,
            9,
            title="修别的测试",
            body="## 修的测试\n\n- `tests/test_other.py`\n",
        )
        done = self.rerun()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual([argv for argv in self.gh_calls() if argv[:2] == ["run", "rerun"]], [base.RERUN_ARGS])

    def test_check_command_counts_through_its_own_reader(self):
        """`reruns.py check` 不传读法时走 `_default_run_gh` 查 `run list --commit`。"""
        done = lead(
            "reruns.py",
            "check",
            "--head",
            self.sha,
            "--coord-dir",
            str(self.coord),
            cwd=self.work,
            env={"HOME": str(self.home)},
        )
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(
            done.out.splitlines(),
            [f"ok: {self.sha} was rerun 0 time(s); the limit is 1"],
        )
        self.assertTrue(
            any(argv[:4] == ["run", "list", "--commit", self.sha] for argv in self.gh_calls()),
            self.gh_calls(),
        )

    def test_cancelled_unstarted_rerun_is_restore_and_free(self):
        """运行与任务均 `cancelled` 且无步骤时，补跑判定走 `run_gh` 调底座（无开头 `"gh"`）且不占名额。"""
        fg.add_run(
            self.state,
            12,
            name="ci",
            head_sha=self.sha,
            branch="issue-7",
            conclusion="cancelled",
            attempt=1,
            jobs=(("unit", "cancelled"), ("drive", "cancelled")),
            log_failed="",
        )
        done = lead("rerun.py", "12", "--issue", "7", cwd=self.work, env={"HOME": str(self.home)})
        self.assertEqual(done.code, 0, done.out + done.err)
        lines = done.out.splitlines()
        self.assertEqual(len(lines), 1, done.out)
        self.assertTrue(lines[0].endswith("补跑让掉的检查，不占名额。"), lines[0])
        self.assertEqual(
            lines,
            ["已重跑 run 12 的失败任务（第 2 次尝试），记为手工重跑；补跑让掉的检查，不占名额。"],
        )
        records = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 1, records)
        self.assertIs(records[0].get("restore"), True)
        self.assertEqual(records[0].get("files"), [])
        calls = self.gh_calls()
        self.assertIn(["api", "repos/{owner}/{repo}/actions/runs/12/attempts/1"], calls)
        self.assertIn(["api", "repos/{owner}/{repo}/actions/runs/12/attempts/1/jobs?per_page=100"], calls)

    def test_pool_incident_light_reads_job_runners_without_warning(self):
        """亮着 `pool:` 事故灯时，`rerun()` 经 `run_gh` 查任务列表，不打「读不到」提示行。"""
        now_iso = datetime.now(timezone.utc).isoformat()
        signal_file = self.tmp / "ci-signal.json"
        signal_file.write_text(
            json.dumps(
                {
                    "signalAt": now_iso,
                    "lights": [{"scope": "pool:ubuntu-latest", "kind": "offline", "since": now_iso}],
                    "hosts": {},
                }
            ),
            encoding="utf-8",
        )
        config_file = self.tmp / "ci-signal-config.json"
        config_file.write_text(json.dumps({"url": signal_file.as_uri()}), encoding="utf-8")
        done = lead(
            "rerun.py",
            base.RUN,
            "--issue",
            "7",
            cwd=self.work,
            env={
                "HOME": str(self.home),
                "LEAD_CI_SIGNAL_CONFIG": str(config_file),
                "LEAD_STATE_DIR": str(self.tmp / "lead-state"),
            },
        )
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertNotIn("读不到", done.out)
        self.assertEqual(done.out.splitlines(), [base.DONE_LINE])
        self.assertIn(
            ["api", f"repos/{{owner}}/{{repo}}/actions/runs/{base.RUN}/attempts/1/jobs?per_page=100"],
            self.gh_calls(),
        )

    def test_check_exits_2_when_gh_is_missing_from_path(self):
        """`PATH` 上没有 `gh` 时，`reruns.py check` 由 `_default_run_gh` 接住 `GitHubError` 并退出 2。"""
        empty_bin = self.tmp / "empty-bin"
        empty_bin.mkdir()
        self.assertIsNone(shutil.which("gh", path=str(empty_bin)))
        fake_bin_log = self.tmp / "fake-bin.log"
        fake_bin_log.write_text("", encoding="utf-8")
        child_env = {
            "PATH": str(empty_bin),
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "ORCBOARD_HOME": str(CHECKOUT),
            "ORCBOARD_FAKE_BIN_LOG": str(fake_bin_log),
        }
        if "ORCBOARD_NO_RAISE" in os.environ:
            child_env["ORCBOARD_NO_RAISE"] = os.environ["ORCBOARD_NO_RAISE"]
        done = subprocess.run(
            [
                sys.executable,
                str(base.SCRIPTS / "reruns.py"),
                "check",
                "--head",
                self.sha,
                "--coord-dir",
                str(self.coord),
            ],
            cwd=self.work,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 2, done.stdout + done.stderr)
        self.assertEqual(done.stdout, "", done.stdout)
        self.assertIn("run list failed", done.stderr)
        self.assertEqual(fake_bin_log.read_text(encoding="utf-8"), "")


class RelayFixTicketTest(unittest.TestCase):
    """接力一侧：修复单挂起与重跑名额读取均经 `Relay.gh`（不带开头 `"gh"`），不走 `run_cmd`。"""

    def make_relay(self, reader: Reader, *, state: dict[str, Any] | None = None) -> relay.Relay:
        runner = relay.Relay.__new__(relay.Relay)
        runner.state = {} if state is None else state
        runner.issue = 7
        runner.gh = reader
        logs: list[str] = []
        runner.log = logs.append
        runner.save_state = lambda *_args, **_kwargs: None
        runner.run_cmd = lambda cmd, *_args, **_kwargs: self.fail(f"不应再走 run_cmd：{cmd}")
        runner.wake = lambda kind, detail="": self.fail(f"不应叫醒领队：{kind} {detail}")
        return runner

    def test_open_fix_ticket_holds_the_pr(self):
        """`_start_fix_wait` 经 `self.gh` 调 `open_fix_ticket_covering`，挂起 PR 不走 `run_cmd`。"""
        reader = Reader(
            {
                ("issue", "list"): [
                    {
                        "number": 9,
                        "title": "修测试",
                        "body": "## 修的测试\n\n- `tests/test_demo.py`\n",
                        "state": "OPEN",
                    }
                ]
            }
        )
        runner = self.make_relay(reader)
        runner._read_red_failure = lambda *_args: (["tests/test_demo.py"], ["tests/test_demo.py"], set())

        self.assertTrue(runner._start_fix_wait(21, "abc"))
        self.assertEqual(runner.state["waiting_fix"]["issue"], 9)
        self.assertEqual(
            reader.calls,
            [["issue", "list", "--state", "open", "--limit", "500", "--json", "number,title,body,state"]],
        )

    def test_waiting_pr_reads_the_fix_ticket(self):
        """`_continue_fix_wait` 经 `self.gh` 调 `fix_ticket_outcome`，不走 `run_cmd`。"""
        reader = Reader({("issue", "view", "9"): {"state": "OPEN", "closedByPullRequestsReferences": []}})
        runner = self.make_relay(
            reader,
            state={
                "waiting_fix": {"issue": 9, "since": datetime.now(timezone.utc).isoformat()},
                "fix_wait_head": "abc",
            },
        )

        self.assertEqual(runner._continue_fix_wait(21, "abc"), "wait")
        self.assertEqual(
            reader.calls,
            [["issue", "view", "9", "--json", "state,closedByPullRequestsReferences"]],
        )

    def test_fix_ticket_merged_through_a_listed_pr(self):
        """`fix_ticket_outcome` 的三处读都不带开头 `"gh"`，依次为 `issue view`、`pr view`、`pr list`。"""
        reader = Reader(
            {
                ("issue", "view", "9"): {
                    "state": "CLOSED",
                    "closedByPullRequestsReferences": [{"number": 30}],
                },
                ("pr", "view", "30"): {"state": "CLOSED", "mergedAt": None},
                ("pr", "list"): [
                    {
                        "number": 31,
                        "mergedAt": "2026-12-04T00:00:00Z",
                        "body": "closes #9",
                        "closingIssuesReferences": [],
                    }
                ],
            }
        )

        self.assertEqual(relay.fix_ticket_outcome(reader, 9), "merged")
        self.assertEqual(
            [call[:2] for call in reader.calls],
            [["issue", "view"], ["pr", "view"], ["pr", "list"]],
        )

    def test_rerun_budget_reads_runs_through_gh(self):
        """`_failed_attempts_key` 经 `self.gh` 调 `reruns.list_runs`，不走 `run_cmd`。"""
        reader = Reader(
            {
                ("run", "list"): [
                    {"databaseId": 11, "conclusion": "failure", "name": "ci", "attempt": 1}
                ]
            }
        )
        runner = self.make_relay(reader)

        attempts, _listed = runner._failed_attempts_key("abc")
        self.assertEqual(attempts, ((11, 1),))
        self.assertTrue(reader.calls, "没有收到任何 gh 调用")
        self.assertEqual(reader.calls[0][:3], ["run", "list", "--commit"])


if __name__ == "__main__":
    unittest.main()
