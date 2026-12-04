"""看板网页接口上读 GitHub 的两样（单子列表、CI 状态）：对外行为的安全网（#63）。

每条用例起一份看板（`tests/support/board.py`，子进程，带看守的慢采集和 CI 队列），只经 HTTP 和假 gh 的状态说话：
假 gh 摆仓库里的单子和运行、记下看板起的每一次 `gh`；看板的仓库从假 herdr 工作区目录的 git 远程地址来。
仓库名、单子、任务名都是编的；不联网，假仓库的远程地址只设不连。
"""

import json
import os
import re
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.support import clock, fake_github, fake_herdr, run
from tests.support.board import start_board

REPO = "example-org/demo"
ORG = "example-org"
LEAD = "lead-demo"
LEAD_PANE = "w1:p1"

# 看板网页接口在首轮慢采集完成前回的那句话（照 web/handler.py 的 ISSUES_NOT_READ 抄成字面值）。
ISSUES_NOT_READ = "看板启动后首轮采集未完成，工单暂未读取"
# CI 队列读到限额时页面上的那句话（ci_queue.py 的 _get）。
CI_LIMITED = "GitHub 额度暂时用完，到点再读取"

# 看板读 GitHub 的调用数上限（#63 第 5 条），在 dev 上量的：看守采完两轮（第二轮经 graphql 补老单）、CI 队列读完
# 两轮为止。14 = 看守探仓库 1、issue list 1、pr list 1、graphql 补单 1，CI 第一轮 6（运行列表、运行器、四次运行的
# 任务），CI 第二轮 4（运行列表、运行器、两次没跑完的运行的任务，都是 304）。扣额度的是除了那 4 个 304 以外的 10 个。
# 断言「不大于」：以后少了可以往下压，多了就是看板多读了。
BOARD_BASELINE_TOTAL = 14
BOARD_BASELINE_SPENT = 10

# CI 队列读的几种路径：运行列表、运行的任务、组织的运行器。
CI_PATH = re.compile(rf"^(repos/{re.escape(REPO)}/actions/runs(\?|/\d+/jobs\?)|orgs/{ORG}/actions/runners\?)")

# 单子列表的编号。老单只在领队的交办记录里引用，比它新的单超过看守读的 400 张。
OPEN_BUG, OPEN_DOCS, CLOSED_ONE, OPEN_PR, OLD_ONE = 11, 12, 13, 14, 5
FILLER_FROM, FILLER_COUNT = 100, 420

# CI 的几次运行。
QUEUED_RUN, RUNNING_RUN, FAILED_RUN, PASSED_RUN = 9001, 9002, 9003, 9004


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class BoardGithubTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="orcboard-board-gh-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.gh = fake_github.new_world(self.tmp / "gh" / "state.json", repo=REPO)
        fake_github.install_fake_gh(self.gh)
        self.herdr = fake_herdr.new_world(self.tmp / "herdr")
        fake_herdr.install_fake_herdr(self.herdr)
        self.project = self.tmp / "ws" / "demo"
        self.project.mkdir(parents=True)
        self._git_repo()
        self._home()
        fake_herdr.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)
        fake_herdr.add_tab(self.herdr, "w1:t1", ws="w1", label=LEAD)
        fake_herdr.add_pane(self.herdr, LEAD_PANE, tab="w1:t1", cwd=self.project)
        fake_herdr.add_agent(self.herdr, LEAD_PANE, name=LEAD, status="idle")
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    # ------------------------------------------------------------------ 摆世界、起看板

    def _git_repo(self):
        """工作区目录是一个 git 仓库，origin 指假仓库：看板从这里认出项目的仓库。只设地址，不联网。"""
        (self.project / "README.md").write_text("demo\n", encoding="utf-8")
        for argv in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"],
                     ["git", "commit", "-q", "-m", "init"],
                     ["git", "remote", "add", "origin", f"https://github.com/{REPO}.git"]):
            done = run.run(argv, cwd=self.project)
            self.assertEqual(done.code, 0, done.err)

    def _home(self):
        """这条用例自己的家目录：CI 队列从家目录下的设置读组织名，有了组织名才读运行器。"""
        home = self.tmp / "home"
        settings = home / ".config" / "orcboard"
        settings.mkdir(parents=True)
        (settings / "ci-pools.json").write_text(json.dumps({"org": ORG}), encoding="utf-8")
        saved = os.environ["HOME"]
        os.environ["HOME"] = str(home)
        self.addCleanup(os.environ.__setitem__, "HOME", saved)

    def _issues_world(self):
        """第 1 条的仓库：两张开着的单、一张关掉的、一张合并请求、一张只在交办记录里的老单，加 420 张填位的单。"""
        recent = self.now - timedelta(hours=1)
        fake_github.add_issue(self.gh, OLD_ONE, title="图书角的旧书单", labels=["later"],
                              created_at=_iso(self.now - timedelta(days=60)))
        # 填位的单比老单新、比上面几张旧；早就关了（七天以外），不出现在 /api/issues 上，只把老单挤出前 400 张。
        for offset in range(FILLER_COUNT):
            fake_github.add_issue(self.gh, FILLER_FROM + offset, title=f"填位的单 {offset}", state="CLOSED",
                                  created_at=_iso(self.now - timedelta(days=30, seconds=-offset)))
        fake_github.add_issue(self.gh, OPEN_BUG, title="借书登记的日期写反了", labels=["bug"],
                              created_at=_iso(recent))
        fake_github.add_issue(self.gh, OPEN_DOCS, title="补一份还书说明", labels=["docs", "ready"],
                              created_at=_iso(recent + timedelta(minutes=1)))
        fake_github.add_issue(self.gh, CLOSED_ONE, title="重复的提醒", state="CLOSED", state_reason="NOT_PLANNED",
                              labels=["duplicate"], created_at=_iso(recent + timedelta(minutes=2)))
        fake_github.add_pr(self.gh, OPEN_PR, title="改借书登记的日期", head_ref="issue-11", head_sha="a" * 40,
                           body=f"Closes #{OPEN_BUG}", created_at=_iso(recent + timedelta(minutes=3)))
        # 领队的交办记录：只有它引用老单。
        coord = self.project / ".scratch" / "coord"
        coord.mkdir(parents=True)
        (coord / "requests.json").write_text(json.dumps({
            "version": 1,
            "updated_at": _iso(self.now),
            "lead": {"name": LEAD, "pane": LEAD_PANE},
            "requests": [{
                "id": "R1", "said": "旧书单那件事接着做", "said_at": _iso(self.now), "did": "", "result": "",
                "state": "doing", "issues": [OLD_ONE], "waiting_on": None, "reason": "",
                "updated_at": _iso(self.now),
            }],
        }, ensure_ascii=False), encoding="utf-8")

    def _ci_world(self):
        """第 3 条的仓库：排队、在跑、失败、成功各一次运行；失败那次有两个任务失败。"""
        fake_github.add_run(self.gh, QUEUED_RUN, name="CI", head_sha="1" * 40, branch="issue-21",
                            status="queued", conclusion=None, jobs=[("build", None)])
        fake_github.add_run(self.gh, RUNNING_RUN, name="CI", head_sha="2" * 40, branch="issue-22",
                            status="in_progress", conclusion=None, jobs=[("build", None)])
        fake_github.add_run(self.gh, FAILED_RUN, name="CI", head_sha="3" * 40, branch="issue-23",
                            conclusion="failure",
                            jobs=[("lint", "failure"), ("unit", "failure"), ("build", "success")])
        fake_github.add_run(self.gh, PASSED_RUN, name="CI", head_sha="4" * 40, branch="issue-24",
                            jobs=[("build", "success")])

    def _start(self, **kw):
        # 先登记的后跑：看板停掉以后再查它确实退出了，也没有去调 tools/fake-bin 里的替身。
        log = Path(os.environ["ORCBOARD_FAKE_BIN_LOG"])
        logged = log.read_text(encoding="utf-8") if log.exists() else ""
        self.addCleanup(lambda: self.assertEqual(log.read_text(encoding="utf-8") if log.exists() else "", logged,
                                                 "看板调了 tools/fake-bin 里的替身"))
        holder = []
        self.addCleanup(lambda: holder and self.assertTrue(holder[0].exited(), "用例结束后看板子进程还在"))
        board = start_board(self, tmp=self.tmp, watch=True, ci=True, **kw)
        holder.append(board)
        return board

    def _wait(self, what, probe, board=None):
        """反复调 probe 直到它回真值，上限 clock.COMMAND_TIMEOUT；回那个值。"""
        deadline = time.monotonic() + clock.COMMAND_TIMEOUT
        while True:
            value = probe()
            if value:
                return value
            if time.monotonic() > deadline:
                tail = f"\n看板的标准错误：\n{board.err_tail()}" if board is not None else ""
                self.fail(f"{clock.COMMAND_TIMEOUT} 秒内没等到：{what}{tail}")
            time.sleep(clock.POLL)

    def _issues_with(self, board, number):
        """/api/issues 回 200、且列出了这个编号时，回 {编号: 行}；首轮没采完（503）或还没列出时回 None。"""
        code, payload = board.get("/api/issues")
        if code == 503:
            return None
        self.assertEqual(code, 200, payload)
        rows = {row["number"]: row for row in payload["issues"] if row["repo"] == REPO}
        return rows if number in rows else None

    def _ci(self, board):
        code, payload = board.get("/api/ci")
        self.assertEqual(code, 200, payload)
        return payload

    def _ci_round(self, board, after=None):
        """等 CI 队列读完一轮（checked_at 有了、且和 after 不同），回那时的 /api/ci。"""
        return self._wait("CI 队列读完一轮",
                          lambda: (lambda p: p if p.get("checked_at") is not None and p["checked_at"] != after
                                   else None)(self._ci(board)), board)

    def _ci_jobs(self, payload):
        """/api/ci 上列出的全部任务：(运行, 任务名, 状态, 结论)，排好序。"""
        jobs = []
        for pool in payload["pools"]:
            for group in ("running", "queued", "pending", "waiting"):
                jobs += pool[group]
        jobs += payload["recent"]
        return sorted((job["run_id"], job["job"], job["status"], job["conclusion"] or "") for job in jobs)

    def _ci_calls(self, calls):
        """调用记录里 CI 队列读的那几种路径：(路径, HTTP 码, 扣的额度)。"""
        found = []
        for call in calls:
            argv = call["argv"]
            if argv[:1] != ["api"]:
                continue
            path = argv[-1]
            if CI_PATH.match(path):
                found.append((path, call["http"], call["quota"]))
        return found

    # ------------------------------------------------------------------ 用例

    def test_issue_list_matches_the_repository(self):
        """1. 单子列表：编号、标题、状态、标签和假仓库一致；老单经 graphql 补齐；合并请求不当成单。

        老单要等看守第二轮才补（第一轮时还不知道交办记录引用了它）：等它出现，那时列表里该有的都有了。"""
        self._issues_world()
        board = self._start()

        rows = self._wait("/api/issues 列出老单", lambda: self._issues_with(board, OLD_ONE), board)

        # 填位的单关了三十天，不在列表上；合并请求也不在。
        self.assertEqual(
            {n: (row["title_src"], row["state"], row["labels"]) for n, row in rows.items()},
            {
                OPEN_BUG: ("借书登记的日期写反了", "OPEN", ["bug"]),
                OPEN_DOCS: ("补一份还书说明", "OPEN", ["docs", "ready"]),
                CLOSED_ONE: ("重复的提醒", "CLOSED", ["duplicate"]),
                OLD_ONE: ("图书角的旧书单", "OPEN", ["later"]),
            },
        )
        asked = [" ".join(call["argv"]) for call in fake_github.calls(self.gh) if call["argv"][:2] == ["api", "graphql"]]
        self.assertTrue(any(f"issueOrPullRequest(number: {OLD_ONE})" in text for text in asked),
                        "老单不是经 graphql 补来的")

    def test_issues_before_the_first_round(self):
        """2. 首轮未完成：看守首轮前要先睡 5 秒，起好立刻问，回 503 和那句说明。"""
        board = self._start()

        code, payload = board.get("/api/issues")

        self.assertEqual((code, payload), (503, {"error": ISSUES_NOT_READ}))

    def test_ci_lists_runs_and_reads_again_conditionally(self):
        """3. CI 状态：每次运行的任务各出现一次，状态、结论对；第二轮同一批路径只拿到 304、不扣额度，页面照旧。"""
        self._ci_world()
        board = self._start()

        first = self._ci_round(board)
        mark = len(fake_github.calls(self.gh))

        expected = [
            (QUEUED_RUN, "build", "queued", ""),
            (RUNNING_RUN, "build", "in_progress", ""),
            (FAILED_RUN, "build", "completed", "success"),
            (FAILED_RUN, "lint", "completed", "failure"),
            (FAILED_RUN, "unit", "completed", "failure"),
            (PASSED_RUN, "build", "completed", "success"),
        ]
        self.assertEqual(self._ci_jobs(first), expected)
        self.assertEqual(first["jobless"], [])
        self.assertEqual(first["error"], "")

        again = self._ci_round(board, after=first["checked_at"])

        # 第二轮读的是同一批路径：运行列表、运行器、两次没跑完的运行的任务；都是 304，不扣额度。
        second = self._ci_calls(fake_github.calls(self.gh)[mark:])
        self.assertEqual(
            sorted(second),
            sorted([
                (f"repos/{REPO}/actions/runs?per_page=20", 304, None),
                (f"orgs/{ORG}/actions/runners?per_page=100", 304, None),
                (f"repos/{REPO}/actions/runs/{QUEUED_RUN}/jobs?per_page=100", 304, None),
                (f"repos/{REPO}/actions/runs/{RUNNING_RUN}/jobs?per_page=100", 304, None),
            ]),
        )
        # 304 时用存着的正文：页面上的 CI 状态和第一轮一样，不丢、不报错。
        self.assertEqual(self._ci_jobs(again), expected)
        self.assertEqual(again["jobless"], [])
        self.assertEqual(again["error"], "")

    def test_ci_when_the_rate_limit_is_used_up(self):
        """4. 限额用完：/api/ci 不报 500，说额度暂时用完。"""
        self._ci_world()
        fake_github.set_quota(self.gh, "core", remaining=0)
        board = self._start()

        payload = self._wait("/api/ci 说出读取失败的原因",
                             lambda: (lambda p: p if p.get("error") else None)(self._ci(board)), board)

        self.assertEqual(payload["error"], CI_LIMITED)

    def test_calls_per_round_stay_within_the_baseline(self):
        """5. 调用数：单子列表补齐老单、CI 读完第二轮为止，总次数和扣额度的次数不超过基线。"""
        self._issues_world()
        self._ci_world()
        board = self._start()

        first = self._ci_round(board)
        self._wait("/api/issues 列出老单", lambda: self._issues_with(board, OLD_ONE), board)
        self._ci_round(board, after=first["checked_at"])
        # 量到这里为止：下一次按时间触发的读是 CI 第三轮和看守第三轮（探仓库），都在 CI 第二轮的二十多秒以后。
        calls = fake_github.calls(self.gh)

        total = len(calls)
        spent = sum(1 for call in calls if call["quota"])
        shown = "\n".join(f"{call['http']} {call['quota']} {' '.join(call['argv'])[:120]}" for call in calls)
        self.assertLessEqual(total, BOARD_BASELINE_TOTAL, shown)
        self.assertLessEqual(spent, BOARD_BASELINE_SPENT, shown)


if __name__ == "__main__":
    unittest.main()
