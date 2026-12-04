"""手工重跑 `rerun.py` 对 GitHub 的对外行为，和它起的每一次 `gh` 都经 `PATH` 上的外壳（#78）。

接下来领队脚本起 `gh` 要改成经底座一处起。重跑会对 GitHub 写（`gh run rerun`），发出去收不回；底座必须按名字经
`PATH` 找 `gh`，不能先解析成绝对路径，否则开了拦截的窗口里排在 `PATH` 第一位的外壳就被绕过了。这里的用例在
改动前把行为钉住：只重跑失败的、次数用完拒绝、重跑失败不记账、每一次 `gh` 都经外壳。

脚本经 `tests.support.run.lead` 从命令行起，`gh` 是 `tests.support.fake_github` 的假 gh。断言只看退出码、
输出的整行、假 GitHub 的状态和调用记录、协作目录的文件、替身的记录。仓库名、单子、提交、日志都是编的。

当前目录是一个临时目录（不是 git 仓库），协作目录就是它的 `.scratch/coord`，先建好：记账要在里面拿锁。
每条用例各有一个临时 `HOME`，没有事故灯的配置，也没有隐私名单。
"""

import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github as fg
from tests.support.run import CHECKOUT, clear_fakes, lead

SCRIPTS = CHECKOUT / "skills" / "lead" / "scripts"

# 运行 11 的头提交（编的）。
HEAD = "5e1f0c2a7b9d4e6f8a1b3c5d7e9f0a2b4c6d8e0f"
RUN = "11"
# 运行 11 的三个任务：两个失败，一个成功。
JOBS = (("unit", "failure"), ("drive", "failure"), ("lint", "success"))
FAILED_JOBS = ("unit", "drive")
LOG_FAILED = "unit\tRun tests\tFAIL: test_demo (tests.test_demo.DemoCase)\n"

DONE_LINE = "已重跑 run 11 的失败任务（第 2 次尝试），记为手工重跑；这个提交的重跑次数已用完。"
RERUN_ARGS = ["run", "rerun", "11", "--failed"]

# 测试写的 gh_guard.py 替身：收到的参数（`gh`、外壳找到的真 gh、原参数…）记成一行 JSON，再 execv 那个真 gh。
# REFUSE 为真时遇到 `run rerun` 只记一行、退出 3、不转（照真守卫拒发的样子）。
STAND_IN = """\
import json
import os
import sys

LOG = {log!r}
REFUSE = {refuse!r}

args = sys.argv[1:]
with open(LOG, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args, ensure_ascii=False) + "\\n")
if REFUSE and args[2:4] == ["run", "rerun"]:
    sys.stderr.write("stand-in guard refused\\n")
    sys.exit(3)
os.execv(args[1], [args[1], *args[2:]])
"""


class RerunCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-github-rerun-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = self.tmp / "work"
        self.coord = self.work / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = fg.new_world(self.tmp / "world" / "state.json", repo="example-org/demo")
        fg.add_issue(self.state, 7, title="编的修复单", body="编的正文")
        fg.add_run(self.state, int(RUN), name="ci", head_sha=HEAD, branch="issue-7", conclusion="failure",
                   attempt=1, jobs=JOBS, log_failed=LOG_FAILED)
        self.fake_gh_dir = fg.install_fake_gh(self.state)
        self.ledger = self.coord / "ci-reruns.json"
        self.stand_in_log = self.tmp / "stand-in.jsonl"

    # ------------------------------------------------------------------ 夹具

    def place_shim(self, *, guard="stand-in", refuse=False):
        """拷外壳到 <tmp>/g/scripts/shim/gh，旁边放守卫：替身或检出里真的 gh_guard.py；返回外壳目录。"""
        scripts = self.tmp / "g" / "scripts"
        shim_dir = scripts / "shim"
        shim_dir.mkdir(parents=True)
        shutil.copy2(SCRIPTS / "shim" / "gh", shim_dir / "gh")
        self.assertTrue(os.stat(shim_dir / "gh").st_mode & stat.S_IXUSR, "拷来的外壳没有可执行位")
        if guard == "stand-in":
            (scripts / "gh_guard.py").write_text(
                STAND_IN.format(log=str(self.stand_in_log), refuse=refuse), encoding="utf-8")
        else:
            shutil.copy2(SCRIPTS / "gh_guard.py", scripts / "gh_guard.py")
            shutil.copy2(SCRIPTS / "privacy_scan.py", scripts / "privacy_scan.py")
        return shim_dir

    def rerun(self, *, path_first=(), privacy=False):
        env = {"HOME": str(self.home)}
        if privacy:
            env["LEAD_PRIVACY"] = "required"
        return lead("rerun.py", RUN, "--issue", "7", cwd=self.work, env=env, path_first=path_first)

    def write_ledger(self, records):
        self.ledger.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")

    def stand_in_records(self):
        lines = self.stand_in_log.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def gh_calls(self):
        return [call["argv"] for call in fg.calls(self.state)]

    def run_11(self):
        return fg.load(self.state)["runs"][RUN]

    # ------------------------------------------------------------------ 断言

    def assert_rerun_once(self, done):
        """第 1 条的结果：退出 0、那一行、只有失败的两个任务回到排队、账本多一条手工重跑。"""
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [DONE_LINE])
        run = self.run_11()
        self.assertEqual(run["attempt"], 2)
        jobs = {job["name"]: (job["status"], job["conclusion"]) for job in run["attempts"]["2"]["jobs"]}
        self.assertEqual(jobs, {"unit": ("queued", None), "drive": ("queued", None),
                                "lint": ("completed", "success")})
        self.assertEqual([argv for argv in self.gh_calls() if argv[:2] == ["run", "rerun"]], [RERUN_ARGS])
        records = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(len(records), 1, records)
        record = records[0]
        self.assertEqual(
            {key: record.get(key) for key in ("kind", "attempt", "run", "head", "issue")},
            {"kind": "manual", "attempt": 2, "run": 11, "head": HEAD, "issue": 7},
        )
        self.assertNotIn("restore", record)

    # ------------------------------------------------------------------ 用例

    def test_1_reruns_only_the_failed_jobs_and_records_it(self):
        """只重跑失败的：`rerun.py:256` 起 `gh run rerun 11 --failed`，`:261-277` 记一条 manual，`:287-289` 那一行。"""
        done = self.rerun()
        self.assert_rerun_once(done)

    def test_2_refuses_when_the_commit_used_its_rerun(self):
        """次数用完拒绝：`rerun.py:182-189` 用 `reruns.count` 数到这个提交已有第 2 次尝试的重跑，不起 `run rerun`。"""
        earlier = [{"kind": "manual", "attempt": 2, "files": [], "issue": 7, "pr": None, "head": HEAD,
                    "run": 11, "at": "2026-11-30T08:00:00+00:00"}]
        self.write_ledger(earlier)
        done = self.rerun()
        self.assertEqual(done.code, 1, done.out + done.err)
        lines = done.out.splitlines()
        self.assertEqual(len(lines), 1, done.out)
        self.assertTrue(lines[0].startswith("拒绝：这个提交已重跑过 "), lines[0])
        self.assertIn("名额已用完", lines[0])
        self.assertEqual([argv for argv in self.gh_calls() if argv[:2] == ["run", "rerun"]], [])
        self.assertEqual(self.run_11()["attempt"], 1)
        self.assertEqual(json.loads(self.ledger.read_text(encoding="utf-8")), earlier)

    def test_3_failed_rerun_is_not_recorded(self):
        """重跑失败不记账：守卫拒发 `run rerun`（退出 3）时 `rerun.py:258-259` 报拒绝，不走 `:274-284` 的记账。"""
        shim_dir = self.place_shim(refuse=True)
        self.assertEqual(sorted(os.listdir(self.coord)), [])
        done = self.rerun(path_first=[shim_dir], privacy=True)
        self.assertEqual(done.code, 1, done.out + done.err)
        lines = done.out.splitlines()
        self.assertEqual(len(lines), 1, done.out)
        self.assertTrue(lines[0].startswith("拒绝：gh run rerun 失败"), lines[0])
        self.assertFalse(self.ledger.exists())
        self.assertEqual(sorted(os.listdir(self.coord)), [])
        self.assertEqual(self.run_11()["attempt"], 1)
        refused = [args for args in self.stand_in_records() if args[2:] == RERUN_ARGS]
        self.assertEqual(len(refused), 1, self.stand_in_records())

    def test_4_every_gh_call_goes_through_the_shim(self):
        """每一次 gh 都经外壳：`rerun.py:256` 和它前面的读（`:79`、`:114`，`reruns.py:294`、`:367`）按名字起 gh。"""
        shim_dir = self.place_shim()
        done = self.rerun(path_first=[shim_dir], privacy=True)
        self.assert_rerun_once(done)
        records = self.stand_in_records()
        fake_gh = str(self.fake_gh_dir / "gh")
        self.assertEqual([args[2:] for args in records if args[2:] == RERUN_ARGS], [RERUN_ARGS])
        for args in records:
            self.assertEqual(args[:2], ["gh", fake_gh], args)
        self.assertEqual(len(records), len(self.gh_calls()), (records, self.gh_calls()))

    def test_5_real_guard_lets_the_rerun_through(self):
        """用检出里真的 `gh_guard.py` 和 `privacy_scan.py`（只拷不改）：`run rerun` 是不带文字的写，没有隐私名单也放行。"""
        shim_dir = self.place_shim(guard="real")
        done = self.rerun(path_first=[shim_dir], privacy=True)
        self.assert_rerun_once(done)

    def test_6_without_the_shim_the_stand_in_is_not_called(self):
        """不放外壳时替身没被调到，重跑照常：第 4 条看的确实是外壳这条路。"""
        self.place_shim()
        done = self.rerun(privacy=True)
        self.assert_rerun_once(done)
        self.assertFalse(self.stand_in_log.exists())


if __name__ == "__main__":
    unittest.main()
