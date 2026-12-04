"""项目要求拦截时，接力把拦截环境叠到自己起的每一个 gh 上（含它起的子进程），给评审开的窗口也带上拦截（#79）。

接下来接力起 gh、开窗口要改调底座，底座给 gh 定的口子没有 `env` 参数，最容易丢的就是这层叠加；丢了以后合并、
关单这些发出去收不回的写就不再经守卫检查。这里在改之前钉住：拦截只能由接力按项目设置（`dispatch.json`）叠上去。

世界由 `tests.support.relay_world` 摆（同 #62 的一轮），`skills/lead/` 拷到临时目录，接力从拷贝跑。拷贝里的
`scripts/gh_guard.py` 换成记录替身：把收到的参数、`LEAD_PRIVACY` 和 `PATH` 第一项记一行进 `<tmp>/guard.jsonl`，
再换成外壳找到的「真 gh」（假 gh）。检出里的外壳和守卫只拷不改。接力自己的 `PATH` 里没有外壳、环境里没有
`LEAD_PRIVACY`：经 `run` 起，不给 `path_first`、不设 `LEAD_PRIVACY`。
"""

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github, fake_herdr, relay_world
from tests.support.run import clear_fakes, fake_env, run

_TOKEN_VALUE = re.compile(r"(REVIEW_TOKEN=)\S+")

# 记录替身：外壳以 `python3 <scripts>/gh_guard.py gh <真 gh> <参数…>` 调它。
_RECORDER = """\
import json
import os
import sys

LOG = {log!r}
path = os.environ.get("PATH", "")
line = json.dumps({{
    "argv": sys.argv[1:],
    "lead_privacy": os.environ.get("LEAD_PRIVACY"),
    "path_first": path.split(os.pathsep)[0],
}}) + "\\n"
fd = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
try:
    os.write(fd, line.encode("utf-8"))
finally:
    os.close(fd)
real = sys.argv[2]
os.execv(real, [real, *sys.argv[3:]])
"""


def _hide_token(text):
    return _TOKEN_VALUE.sub(r"\1***", text)


def _first_path(value):
    return value.split(os.pathsep)[0]


class _Round(unittest.TestCase):
    """摆一个世界、换上记录替身、跑一轮接力；子类给 `PRIVACY`。"""

    PRIVACY = None

    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(clear_fakes)
        cls.tmp = Path(tempfile.mkdtemp(prefix="base-relay-guard-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.world = relay_world.build(cls.tmp, privacy=cls.PRIVACY, scripts_dir=cls.tmp / "lead" / "scripts")
        cls.guard_log = cls.tmp / "guard.jsonl"
        recorder = cls.world.scripts / "gh_guard.py"
        recorder.write_text(_RECORDER.format(log=str(cls.guard_log)), encoding="utf-8")
        # 假 gh 装在 run 给子进程的 PATH 最前面；外壳跳过自己以后找到的「真 gh」就是它。
        cls.fake_gh = shutil.which("gh", path=fake_env()["PATH"])
        cls.done = run(cls.world.relay_argv(), cwd=cls.world.proj, env=cls.world.env)

    def explain(self):
        exec_log = self.world.herdr_state.parent / "exec.log"
        exec_text = exec_log.read_text(encoding="utf-8", errors="replace") if exec_log.exists() else ""
        return _hide_token(
            f"\n--- relay stdout ---\n{self.done.out[-2000:]}\n--- relay stderr ---\n{self.done.err[-4000:]}"
            f"\n--- exec.log ---\n{exec_text[-2000:]}"
        )

    def assert_round_merged(self):
        head = self.world.head
        self.assertEqual(self.done.code, 0, self.explain())
        self.assertIn(f"merged: #7 PR #12 {head}", self.done.out.splitlines(), self.explain())
        relay_state = json.loads((self.world.coord / "relay-7.json").read_text(encoding="utf-8"))
        self.assertEqual(relay_state.get("step"), "merged")
        github = fake_github.load(self.world.github_state)
        self.assertEqual(github["prs"]["12"]["state"], "MERGED")
        issue = github["issues"]["7"]
        self.assertEqual(issue["state"], "CLOSED")
        self.assertEqual([c["body"] for c in issue["comments"]].count("Merged in PR #12"), 1)

    def reviewer_env(self):
        labels = [tab["label"] for tab in fake_herdr.tabs(self.world.herdr_state)]
        self.assertIn("orc-r7", labels, self.explain())
        return fake_herdr.env_of(self.world.herdr_state, "orc-r7")


class GuardRequiredCase(_Round):
    PRIVACY = "required"

    def records(self):
        self.assertTrue(self.guard_log.exists(), "guard.jsonl 不存在：没有一次 gh 经了守卫" + self.explain())
        lines = self.guard_log.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def test_round_still_merges(self):
        self.assert_round_merged()

    def test_every_gh_goes_through_guard(self):
        self.assertEqual(self.done.code, 0, self.explain())
        records = self.records()
        calls = fake_github.calls(self.world.github_state)
        self.assertEqual(len(records), len(calls), [record["argv"] for record in records])

        shim = (self.tmp / "lead" / "scripts" / "shim").resolve()
        fake_gh = Path(self.fake_gh).resolve()
        for record in records:
            self.assertEqual(record["lead_privacy"], "required", record["argv"])
            self.assertEqual(Path(record["path_first"]).resolve(), shim, record["argv"])
            self.assertEqual(record["argv"][0], "gh", record["argv"])
            self.assertEqual(Path(record["argv"][1]).resolve(), fake_gh, record["argv"])

        originals = [record["argv"][2:] for record in records]
        head = self.world.head
        merge = ["pr", "merge", "12", "--squash", "--match-head-commit", head]
        close = ["issue", "close", "7", "--comment", "Merged in PR #12"]
        self.assertEqual(originals.count(merge), 1, originals)
        self.assertEqual(originals.count(close), 1, originals)

    def test_reviewer_tab_carries_guard(self):
        env = self.reviewer_env()
        self.assertEqual(env.get("LEAD_PRIVACY"), "required", env)
        shim = (self.tmp / "lead" / "scripts" / "shim").resolve()
        self.assertEqual(Path(_first_path(env.get("PATH", ""))).resolve(), shim, env)


class GuardNotRequiredCase(_Round):
    PRIVACY = None  # dispatch.json 写 {}

    def test_round_merges_without_guard(self):
        self.assert_round_merged()
        self.assertFalse(self.guard_log.exists(), "不要求拦截时 gh 经了守卫")
        self.assertNotIn("LEAD_PRIVACY", self.reviewer_env())


del _Round  # 基类不单独跑

if __name__ == "__main__":
    unittest.main()
