"""看守 `watch.py --once`（含它读 GitHub 的 3 处）、醒来 `wake.py` 的 `watch:` 那一行、在跑列表
`ticket-gate.py --inflight` 的对外行为（#77）。

接下来这几个脚本要改调底座：读 `HERDR_WORKSPACE_ID` 的地方换成底座的「我是谁」，看守读 GitHub 的 3 处换成条件读。
这里在改动前把行为钉住：卡住的工人报一行、只报本工作区的、屏幕一变就不报；醒来时看守没在跑要说；看守读 GitHub 读哪几样、
读过就缓存住；在跑列表每份记录一行。

脚本经 `tests.support.run.lead` 从命令行起；假 herdr 是 `tests.support.fake_herdr`，假 gh 是 `tests.support.fake_github`。
断言只看退出码、输出的整行、协作目录里的文件、假 GitHub 的调用记录。

夹具：
- 项目是一个临时 git 仓库，一律以它为当前目录跑，协作目录是它的 `.scratch/coord`。除读 GitHub 那条外，项目没有远程：
  看守只在远程是 github.com 时读 GitHub，醒来一轮里起的别的脚本也按当前目录的远程走。
- 子进程环境带 `LEAD_LOAD_ALERT=off`（看守默认查本机负载，机器忙时会多一行），`HOME` 是每条用例自己的临时目录。
- 单号用 9001 这类大号、接力记录不写 `pid`：看守判接力活着时按本机真的 `ps` 对命令行，本机正跑着的接力会撞上小单号。
- 「我是谁」（`HERDR_WORKSPACE_ID`）只经子进程环境给，测试进程自己的 `os.environ` 不动。
"""

import json
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.support import fake_github as fg
from tests.support import fake_herdr as fh
from tests.support.run import clear_fakes, lead, run

PREFIX = "orc"
REPO = "example-org/demo"
REMOTE = "https://github.com/example-org/demo.git"
SCREEN = "编的屏幕：第一段\n等下一步\n"
OTHER_SCREEN = "编的屏幕：换了一段\n"
STUCK_9001 = re.compile(r"^stuck: orc-x9001 空闲 \d+ 分钟，没有 relay 管$")
BLOCKED_TEXT = "BLOCKED: 编的原因，等领队答"
PR = 9004
WATCH_NOT_RUNNING = "watch: not running"
HERDR_NOT_JSON = "error: watch herdr agent list did not print JSON"


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(minutes):
    return datetime.now(timezone.utc) - timedelta(minutes=minutes)


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-watch-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.coord = self.project / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.pool_state = self.tmp / "pool-state"
        self.pool_state.mkdir()
        self.git("init", "-q")
        self.herdr = fh.new_world(self.tmp / "herdr" / "state.json")
        fh.install_fake_herdr(self.herdr)

    # ------------------------------------------------------------------ 夹具

    def git(self, *args):
        done = run(["git", *args], cwd=self.project, env={"HOME": str(self.home)})
        self.assertEqual(done.code, 0, done.err)

    def env(self, workspace=None):
        env = {
            "HOME": str(self.home),
            "LEAD_LOAD_ALERT": "off",
            "ACCOUNT_POOL_STATE_DIR": str(self.pool_state),
        }
        if workspace is not None:
            env["HERDR_WORKSPACE_ID"] = workspace
        return env

    def add_worker(self, ws, name, *, status="idle", screen=SCREEN, with_workspace=True):
        """在 `ws` 里放一个标签页、一个窗格、一个叫 `name` 的工人；返回窗格编号。"""
        if with_workspace:
            fh.add_workspace(self.herdr, ws, label=f"编的工作区 {ws}", cwd=self.project)
        tab, pane = f"{ws}:t1", f"{ws}:p1"
        fh.add_tab(self.herdr, tab, ws=ws, label=name)
        fh.add_pane(self.herdr, pane, tab=tab, cwd=self.project, screen=screen)
        fh.add_agent(self.herdr, pane, name=name, status=status)
        return pane

    def write_relay(self, issue, state):
        (self.coord / f"relay-{issue}.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def watch_json(self):
        return json.loads((self.coord / "watch.json").read_text(encoding="utf-8"))

    def age_workers(self, minutes):
        """把 `watch.json` 里每个工人的 `last_changed_at` 往前拨 `minutes` 分钟，`screen_hash` 不动；返回拨了的名字。"""
        data = self.watch_json()
        for record in data["workers"].values():
            moment = datetime.strptime(record["last_changed_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            record["last_changed_at"] = iso(moment - timedelta(minutes=minutes))
        (self.coord / "watch.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return sorted(data["workers"])

    def watch(self, workspace=None):
        return lead("watch.py", "--prefix", PREFIX, "--coord-dir", self.coord, "--once",
                    cwd=self.project, env=self.env(workspace))

    def wake(self, workspace=None):
        return lead("wake.py", "--prefix", PREFIX, "--coord-dir", self.coord,
                    cwd=self.project, env=self.env(workspace))

    def stuck_lines(self, done):
        return [line for line in done.out.splitlines() if line.startswith("stuck:")]


class WatchWorkerCase(BaseCase):
    """看守一轮里的工人：`watch.py` 的 `scan_once`。"""

    def two_workers(self, status="idle"):
        """`w1` 里 `orc-x9001`、`w2` 里 `orc-x9002`，状态、屏幕一样；两份 `step: merged` 的接力记录，不写 `pid`。"""
        self.add_worker("w1", "orc-x9001", status=status)
        self.add_worker("w2", "orc-x9002", status=status)
        self.write_relay(9001, {"issue": 9001, "step": "merged"})
        self.write_relay(9002, {"issue": 9002, "step": "merged"})

    def first_round_then_age(self):
        """第一轮建出 `watch.json`、不报；再把记下的工人往前拨 11 分钟。"""
        done = self.watch("w1")
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out, "")
        self.age_workers(11)

    def test_1_reports_the_idle_worker_of_this_workspace_once(self):
        """`watch.py:1244-1249` 按工作区筛，`:1330-1374` 判卡住，`:1366-1372` 那句；已报过的不重报。"""
        self.two_workers()
        self.first_round_then_age()

        done = self.watch("w1")
        self.assertEqual(done.code, 0, done.err)
        lines = done.out.splitlines()
        self.assertEqual(len(lines), 1, done.out)
        self.assertRegex(lines[0], STUCK_9001)
        self.assertNotIn("orc-x9002", done.out)

        again = self.watch("w1")
        self.assertEqual(again.code, 0, again.err)
        self.assertEqual(again.out, "")

    def test_2_a_changed_screen_is_not_stuck(self):
        """`watch.py:1302-1306`：屏幕的指纹一变，`last_changed_at` 就重算成现在。"""
        self.two_workers()
        self.first_round_then_age()
        fh.set_screen(self.herdr, "w1:p1", OTHER_SCREEN)

        done = self.watch("w1")
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(self.stuck_lines(done), [])

    def test_3_working_workers_are_not_stuck(self):
        """`watch.py:1330`：只有 `idle`、`done`、`blocked` 的工人才判卡住。"""
        self.two_workers(status="working")
        self.first_round_then_age()

        done = self.watch("w1")
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(self.stuck_lines(done), [])


class WakeWatchLineCase(BaseCase):
    """醒来一轮里 `watch:` 那一行：`wake.py` 的 `watch_lines`、`prefixed_workers`。"""

    def test_4a_says_watch_not_running_for_an_open_relay(self):
        """`wake.py` 的 `has_open_relay`：有没合并的接力记录、没有看守在跑时，输出 `watch: not running`。"""
        self.write_relay(9001, {"issue": 9001, "step": "waiting_implementer"})

        done = self.wake()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertIn(WATCH_NOT_RUNNING, done.out.splitlines())

    def test_4b_workers_of_another_workspace_do_not_count(self):
        """`wake.py` 的 `prefixed_workers`：给了工作区，只算本工作区同前缀的工人；`w1` 里没有，就不说看守没在跑。"""
        fh.add_workspace(self.herdr, "w1", label="编的工作区 w1", cwd=self.project)
        self.add_worker("w2", "orc-x9002")

        done = self.wake("w1")
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertNotIn(WATCH_NOT_RUNNING, done.out.splitlines())

    def test_6_herdr_down_is_an_error_line(self):
        """`wake.py` 的 `prefixed_workers` → `command_error("watch herdr", …)`：herdr 调不通是一行 `error: watch herdr …`。"""
        fh.set_down(self.herdr)

        done = self.wake()
        self.assertEqual(done.code, 0, done.out + done.err)
        errors = [line for line in done.out.splitlines() if line.startswith("error: watch herdr ")]
        self.assertEqual(len(errors), 1, done.out)
        # herdr 退出非零时报它自己的错，不是「没吐 JSON」那句（`wake.py:155`、`:161` 是另一种情况）。
        self.assertNotEqual(errors[0], HERDR_NOT_JSON)


class WatchGithubCase(BaseCase):
    """看守读 GitHub 的 3 处：`issue_state`（经 `hold_pass` → `issue_closed`）、`wake_github_facts` 的两次读。"""

    def setUp(self):
        super().setUp()
        self.git("remote", "add", "origin", REMOTE)
        self.github = fg.new_world(self.tmp / "github" / "state.json", repo=REPO)
        fg.add_issue(self.github, 9001, title="编的单 9001")
        fg.add_issue(self.github, 9003, title="编的单 9003")
        fg.add_pr(self.github, PR, title="编的合并请求", head_ref="issue-9001",
                  head_sha="0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c", closes=[9001])
        woken_at = ago(11)
        fg.add_comment(self.github, 9001, author="worker-1", body=BLOCKED_TEXT + "\n编的第二行",
                       created_at=woken_at + timedelta(minutes=5))
        fg.install_fake_gh(self.github)
        self.write_relay(9001, {
            "issue": 9001,
            "step": "woken",
            "pr": PR,
            "stage_times": {"wakes": [{"reason": "blocked", "woken_at": iso(woken_at)}]},
        })
        (self.coord / "holds.json").write_text(
            json.dumps({"9002": {"until_merged": [9003], "reason": "编的挂起原因"}}, ensure_ascii=False),
            encoding="utf-8",
        )

    def gh_reads(self):
        return [call["argv"] for call in fg.calls(self.github)]

    def test_5_reads_three_things_from_github_and_caches_them(self):
        """`watch.py:353-362` `issue_state`、`:618-670` `wake_github_facts`；读过的记进 `watch.json`，5 分钟内不再读。"""
        issue_state = ["api", f"repos/{REPO}/issues/9003", "--jq", ".state"]
        issue_comments = ["issue", "view", "9001", "--repo", REPO, "--json", "comments"]
        pr_view = ["pr", "view", str(PR), "--repo", REPO, "--json", "comments,headRefOid"]

        done = self.watch()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertTrue(any("BLOCKED 未答：" in line for line in done.out.splitlines()), done.out)
        reads = self.gh_reads()
        for argv in (issue_state, issue_comments, pr_view):
            self.assertEqual(reads.count(argv), 1, reads)

        again = self.watch()
        self.assertEqual(again.code, 0, again.out + again.err)
        reads = self.gh_reads()
        for argv in (issue_state, issue_comments, pr_view):
            self.assertEqual(reads.count(argv), 1, reads)


class InflightCase(BaseCase):
    """在跑列表：`ticket-gate.py:1400-1404` 起，`:419-480` 每份记录一行。"""

    def inflight(self):
        return lead("ticket-gate.py", "--inflight", "--coord-dir", self.coord, cwd=self.project, env=self.env())

    def test_7_one_line_per_relay_that_is_not_merged(self):
        self.write_relay(9001, {"issue": 9001, "step": "waiting_review", "round": 2, "pr": 12})
        self.write_relay(9002, {"issue": 9002, "step": "merged"})
        self.write_relay(9003, {"issue": 9003})

        done = self.inflight()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["在跑：#9001 评审中（第 2 轮，PR #12）", "在跑：#9003 未知"])

    def test_7_no_relay_says_none(self):
        done = self.inflight()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["在跑：无"])


if __name__ == "__main__":
    unittest.main()
