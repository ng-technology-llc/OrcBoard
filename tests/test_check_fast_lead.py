"""提交前的快检里，领队这组测试每份只跑一遍（#27）：tools/check-fast.sh 里补跑领队测试的那一段。只写验收和不变式。

每个测试在临时目录里建一个小仓库：tools/check-fast.sh、tools/check-env.sh 是检出里的原样副本，
tools/check_fast_runner.py 换成直接退出的替身，tests/lead/ 下是两份虚构的领队测试，每跑一次往记录文件里写一行。
被测的是真的 check-fast.sh：收改动、选测试、起 unittest 都由它自己做，测试只看记录文件里有几行、是谁写的。

两份虚构的测试照真实的样子各取一种：
- test_lead_shift_notes.py 的夹具目录名固定（tests/lead/test_lead_privacy_scan.py 就是这样），同一进程里跑第二遍
  会撞名，报 FileExistsError；
- test_lead_badge_ledger.py 跑第二遍不报错，只是白跑。

SkipSwitchTest、WholeGroupTest 和 DeletedTestFileTest 的第一条守的是现有行为（验收里标了「现有行为」的三条），
ReferencedLineTest 守的是别的测试注释里引用的那一行；这四条去重前后都得通过。其余每条都要求「同一份只跑一遍」。

不真跑检出里的领队测试，不联网，不依赖本机装了什么。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECK_FAST = ROOT / "tools" / "check-fast.sh"
CHECK_ENV = ROOT / "tools" / "check-env.sh"
TEST_DEPS = ROOT / "tools" / "test_deps.py"
RUN_PY_SHARDS = ROOT / "tools" / "run_py_shards.py"
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

SKIP_NOTE = "check-fast: LEAD_GROUP_SKIP=1，跳过领队测试（tests/lead）；整组由 CI 的 lead-slow 任务跑。"

SHIFT_SCRIPT = "skills/lead/scripts/shift_notes.py"
SHIFT_TEST = "tests/lead/test_lead_shift_notes.py"
BADGE_SCRIPT = "skills/lead/scripts/badge_ledger.py"
BADGE_TEST = "tests/lead/test_lead_badge_ledger.py"
# 对不上测试的两种文件：没有同名测试的脚本，和 skills/lead/ 下不是脚本的文件。
PROBE_SCRIPT = "skills/lead/scripts/pane_probe.py"
SKILL_DOC = "skills/lead/SKILL.md"
LEAD_INIT = "tests/lead/__init__.py"
SUPPORT_CLOCK = "tests/support/clock.py"
UNDERSCORE_GUARD = "tests/_guard.py"
ORC_BASE = "orc/base/seat.py"
REGULAR_TEST = "tests/test_badge_ledger.py"

RUNNER_STUB = '''"""快检选择器（tools/check_fast_runner.py）的替身：什么都不跑，直接退出。"""

import sys

sys.exit({code})
'''

CHECKQ_STUB = """#!/bin/sh
# 排队工具（tools/checkq.sh）的替身：记下收到的命令行（一行一个词，空行收尾），再原样执行。
{
  for word in "$@"; do printf '%s\\n' "$word"; done
  printf '\\n'
} >> "$LEAD_CHECKQ_LOG"
LEAD_VIA_CHECKQ=1
export LEAD_VIA_CHECKQ
exec "$@"
"""

# 两份虚构的领队测试共用的开头：跑一次，往记录文件里写一行（谁跑的、当时的环境）。
RECORD_RUN = '''
import json
import os
import tempfile
import unittest
from pathlib import Path


def record_run():
    row = {"test": __name__, "home": os.environ.get("HOME", ""),
           "test_home": os.environ.get("ORCBOARD_TEST_HOME", ""), "state": os.environ.get("ORCBOARD_STATE", ""),
           "checkq": os.environ.get("LEAD_VIA_CHECKQ", "")}
    with open(os.environ["LEAD_RUN_RECORD"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\\n")
'''

SHIFT_NOTES_TEST = '"""虚构的领队测试：交接班记录。夹具目录名固定，同一进程里跑第二遍会撞名。"""\n' + RECORD_RUN + '''

class World:
    """整个进程共用一个临时目录，夹具按固定的名字建在里面。"""

    tmp = Path(tempfile.mkdtemp(prefix="lead-shift-notes-"))


class ShiftNotesTest(unittest.TestCase):
    def test_open_tickets_are_counted_per_shift(self):
        record_run()
        handover = World.tmp / "handover"
        handover.mkdir()
        (handover / "notes.txt").write_text("early open\\nearly done\\nlate open\\n", encoding="utf-8")
        rows = [line.split() for line in (handover / "notes.txt").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(1 for _shift, state in rows if state == "open"), 2)
'''


def badge_ledger_test(total=5):
    """虚构的领队测试：门禁台账。total 不是 5 时这份测试不过（用来造一份真不过的领队测试）。"""
    return '"""虚构的领队测试：门禁台账。跑第二遍不报错，只是白跑。"""\n' + RECORD_RUN + f'''

class BadgeLedgerTest(unittest.TestCase):
    def test_entries_are_summed_across_gates(self):
        record_run()
        rows = [("north-gate", 2), ("south-gate", 3)]
        self.assertEqual(sum(count for _gate, count in rows), {total})
'''


BASELINE_FILES = {
    "README.md": "# demo checkout\n\nA small checkout used by the fast-check lead tests.\n",
    "tests/__init__.py": "",
    LEAD_INIT: "",
    SHIFT_TEST: SHIFT_NOTES_TEST,
    BADGE_TEST: badge_ledger_test(),
    SHIFT_SCRIPT: '"""交接班记录：按班次数还开着的单。"""\n\n\n'
                  "def open_by_shift(rows):\n"
                  "    counts = {}\n"
                  "    for shift, state in rows:\n"
                  '        if state == "open":\n'
                  "            counts[shift] = counts.get(shift, 0) + 1\n"
                  "    return counts\n",
    BADGE_SCRIPT: '"""门禁台账：把各个门的进出次数加起来。"""\n\n\n'
                  "def total_entries(rows):\n"
                  "    return sum(count for _gate, count in rows)\n",
    PROBE_SCRIPT: '"""窗格探针：没有同名的测试。"""\n\n\n'
                  "def pane_is_idle(lines):\n"
                  '    return bool(lines) and lines[-1].rstrip().endswith("$")\n',
    SKILL_DOC: "# lead\n\n- shift notes: who holds which ticket at handover\n- badge ledger: entries per gate\n",
    SUPPORT_CLOCK: '"""虚构的共用测试帮手：时钟桩。"""\n\n\ndef tick():\n    return 1\n',
    UNDERSCORE_GUARD: '"""虚构的共用根下守卫：检查临时状态。"""\n\n\ndef check_clean():\n    return True\n',
    ORC_BASE: '"""虚构的底座模块：位子状态。"""\n\n\ndef seat_ready():\n    return True\n',
    REGULAR_TEST: '"""虚构的普通根下测试：不触发领队整组。"""\n\nimport unittest\n\n\nclass PlainTest(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n',
}


def shown(res):
    return f"\n退出码 {res.returncode}\n标准输出：\n{res.stdout}标准错误：\n{res.stderr}"


def run(argv, cwd, env):
    return subprocess.run([str(part) for part in argv], cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)


def short(module):
    """tests.lead.test_lead_shift_notes → shift_notes。"""
    return module.rsplit(".", 1)[-1].removeprefix("test_lead_")


class FastCheckLeadCase(unittest.TestCase):
    """每个测试一个临时目录：自己的 HOME 和临时文件目录，不读全局和系统的 git 设置，不带钩子和 CI 的那几个变量。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="check-fast-lead-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = dict(os.environ)
        for name in GIT_HOOK_VARS:
            env.pop(name, None)
        for name in [n for n in env if n.startswith("GIT_CONFIG")]:
            env.pop(name)
        # CI 的 test 任务带着 LEAD_GROUP_SKIP=1 跑这份测试，整套检查还给 unittest 进程挂了记录器：都不带进小仓库。
        for name in ("LEAD_GROUP_SKIP", "PYTHONPATH", "PY_RESULTS_FILE", "PY_SHARDS_JOBS"):
            env.pop(name, None)
        (self.tmp / "home").mkdir()
        (self.tmp / "scratch").mkdir()
        env.update({
            "HOME": str(self.tmp / "home"),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "TMPDIR": str(self.tmp / "scratch"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHON": sys.executable,
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self.env = env
        self.record = self.tmp / "lead-runs.jsonl"

    # ── 小仓库 ────────────────────────────────────────────

    def git(self, repo, *args):
        res = run(["git", *args], cwd=repo, env=self.env)
        if res.returncode != 0:
            raise AssertionError(f"git {' '.join(map(str, args))} 失败{shown(res)}")
        return res

    def write(self, repo, rel, text):
        path = Path(repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def make_repo(self, name="repo", runner_exit=0, checkq=False, with_deps=False, with_shards=False):
        """一个只有基线提交的小仓库。runner_exit 是快检选择器替身的退出码；checkq 为真时带上排队工具的替身。"""
        repo = self.tmp / name
        repo.mkdir()
        self.record = self.tmp / f"{name}-lead-runs.jsonl"
        self.git(repo, "init", "-q", "-b", "main")
        for key, value in (("user.name", "Fast Check Tester"), ("user.email", "fast-check-tester@example.invalid"),
                           ("commit.gpgsign", "false"), ("diff.renames", "true")):
            self.git(repo, "config", key, value)
        (repo / "tools").mkdir()
        for source in (CHECK_FAST, CHECK_ENV):
            shutil.copyfile(source, repo / "tools" / source.name)
        (repo / "tools" / CHECK_FAST.name).chmod(0o755)
        if with_deps:
            self.assertTrue(TEST_DEPS.is_file(), f"缺少 {TEST_DEPS}")
            shutil.copyfile(TEST_DEPS, repo / "tools" / TEST_DEPS.name)
        if with_shards:
            self.assertTrue(RUN_PY_SHARDS.is_file(), f"缺少 {RUN_PY_SHARDS}")
            shutil.copyfile(RUN_PY_SHARDS, repo / "tools" / RUN_PY_SHARDS.name)
        self.write(repo, "tools/check_fast_runner.py", RUNNER_STUB.format(code=runner_exit))
        if checkq:
            self.write(repo, "tools/checkq.sh", CHECKQ_STUB)
            (repo / "tools" / "checkq.sh").chmod(0o755)
        for rel, text in BASELINE_FILES.items():
            self.write(repo, rel, text)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "baseline")
        return repo

    def change(self, repo, *rels, note="复核过"):
        """在每个文件末尾加一行，算一次改动（测试照旧能过）。"""
        for rel in rels:
            path = Path(repo) / rel
            line = f"<!-- {note} -->" if rel.endswith(".md") else f"# {note}"
            path.write_text(path.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")

    def stage(self, repo, *rels):
        self.change(repo, *rels)
        self.git(repo, "add", "--", *rels)

    def names(self, repo, *args):
        """git diff --name-only <args> 列出的文件。"""
        return self.git(repo, "diff", "--name-only", *args).stdout.split()

    def head(self, repo):
        return self.git(repo, "rev-parse", "HEAD").stdout.strip()

    # ── 被测脚本 ──────────────────────────────────────────

    def check_fast(self, repo, *args, **extra):
        """在小仓库里按钩子的方式直接执行 tools/check-fast.sh。"""
        env = dict(self.env, LEAD_RUN_RECORD=str(self.record), **extra)
        return run([repo / "tools" / "check-fast.sh", *args], cwd=repo, env=env)

    def lead_runs(self):
        """记录文件里的每一行：一份领队测试跑了一次。"""
        if not self.record.is_file():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines() if line.strip()]

    def assertLeadEnvironment(self, res):
        """不变式：领队测试在自己的临时 HOME 里跑，HOME、ORCBOARD_TEST_HOME、ORCBOARD_STATE 三个对得上，跑完删掉。"""
        for row in self.lead_runs():
            home = row["home"]
            self.assertTrue(home, f"领队测试没拿到 HOME{shown(res)}")
            self.assertNotEqual(home, self.env["HOME"], f"领队测试用了调用者的 HOME{shown(res)}")
            self.assertTrue(
                Path(home).resolve().is_relative_to(Path(self.env["TMPDIR"]).resolve()),
                f"领队测试的 HOME 不在 TMPDIR 下{shown(res)}",
            )
            self.assertEqual(row["test_home"], home, f"ORCBOARD_TEST_HOME 和 HOME 不是同一个目录{shown(res)}")
            self.assertEqual(row["state"], f"{home}/.local/state/orcboard/state.json",
                             f"ORCBOARD_STATE 不在领队测试的 HOME 下{shown(res)}")
            self.assertFalse(os.path.exists(home), f"领队测试的临时 HOME 跑完没删：{home}")

    def assertLeadRuns(self, res, expected, ordered=True):
        """领队测试跑了哪几份、各几遍：expected 里每份一遍，不多不少；ordered 时先后也要对。"""
        self.assertLeadEnvironment(res)
        ran = [short(row["test"]) for row in self.lead_runs()]
        if not ordered:
            ran, expected = sorted(ran), sorted(expected)
        self.assertEqual(ran, list(expected),
                         f"领队测试应当只跑 {list(expected)}、每份一遍，实际跑了 {ran}{shown(res)}")


class ChangedScriptsAndTestsTest(FastCheckLeadCase):
    """验收前五条，加上「先后按第一次出现的顺序」：同一份测试不管被几个改动文件、几份清单点到，只跑一遍。"""

    def test_one_staged_script_runs_its_test_once(self):
        """改一份脚本并暂存：它在「已暂存」和「和 HEAD 比有改动」两份清单里都有，对应的测试只跑一遍，快检通过。"""
        repo = self.make_repo()
        self.stage(repo, SHIFT_SCRIPT)
        self.assertEqual(self.names(repo, "--cached"), [SHIFT_SCRIPT])
        self.assertEqual(self.names(repo, "HEAD"), [SHIFT_SCRIPT])
        res = self.check_fast(repo)
        self.assertLeadRuns(res, ["shift_notes"])
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_staged_script_and_its_test_run_once(self):
        """同时改脚本和它的测试并暂存：两个文件对到同一份测试、两份清单各点一次，仍只跑一遍。"""
        repo = self.make_repo()
        self.stage(repo, SHIFT_SCRIPT, SHIFT_TEST)
        self.assertEqual(self.names(repo, "--cached"), [SHIFT_SCRIPT, SHIFT_TEST])
        self.assertEqual(self.names(repo, "HEAD"), [SHIFT_SCRIPT, SHIFT_TEST])
        res = self.check_fast(repo)
        self.assertLeadRuns(res, ["shift_notes"])
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_staged_then_edited_again_in_the_work_tree_runs_once(self):
        """暂存之后又在工作区改了一次：暂存区、工作区都和 HEAD 不同，只跑一遍。"""
        repo = self.make_repo()
        self.stage(repo, SHIFT_SCRIPT)
        self.change(repo, SHIFT_SCRIPT, note="暂存之后又改了一次")
        self.assertEqual(self.names(repo, "--cached"), [SHIFT_SCRIPT])
        self.assertEqual(self.names(repo), [SHIFT_SCRIPT], "工作区应当和暂存区不同")
        self.assertEqual(self.names(repo, "HEAD"), [SHIFT_SCRIPT])
        res = self.check_fast(repo)
        self.assertLeadRuns(res, ["shift_notes"])
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_two_staged_scripts_run_each_test_once(self):
        """改两份脚本：两份测试各跑一遍。"""
        repo = self.make_repo()
        self.stage(repo, BADGE_SCRIPT, SHIFT_SCRIPT)
        self.assertEqual(self.names(repo, "--cached"), [BADGE_SCRIPT, SHIFT_SCRIPT])
        res = self.check_fast(repo)
        self.assertLeadRuns(res, ["badge_ledger", "shift_notes"], ordered=False)
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_commit_range_with_a_script_and_its_test_runs_once(self):
        """带范围参数（<from>..<to>）的用法：范围里同时改了脚本和它的测试，只跑一遍。"""
        repo = self.make_repo()
        base = self.head(repo)
        self.stage(repo, SHIFT_SCRIPT, SHIFT_TEST)
        self.git(repo, "commit", "-q", "-m", "shift notes: count open tickets per shift")
        head = self.head(repo)
        self.assertEqual(self.names(repo, base, head), [SHIFT_SCRIPT, SHIFT_TEST])
        self.assertEqual(self.names(repo, "HEAD"), [], "范围用法的工作区应当是干净的")
        res = self.check_fast(repo, f"{base}..{head}")
        self.assertLeadRuns(res, ["shift_notes"])
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_tests_run_in_the_order_they_are_first_named(self):
        """先后按第一次出现的顺序，不按名字排：两种情形里先点到的都是 shift_notes，按名字排它在后。"""
        cases = (
            ("脚本对到的测试在前，直接改的测试在后", (SHIFT_SCRIPT, BADGE_TEST), ()),
            ("暂存的在前，只在工作区改了的在后", (SHIFT_SCRIPT,), (BADGE_SCRIPT,)),
        )
        for index, (label, staged, unstaged) in enumerate(cases):
            with self.subTest(label):
                repo = self.make_repo(f"order-{index}")
                self.stage(repo, *staged)
                self.change(repo, *unstaged)
                self.assertEqual(self.names(repo, "--cached"), list(staged))
                self.assertEqual(self.names(repo, "HEAD"), sorted(staged + unstaged))
                res = self.check_fast(repo)
                self.assertLeadRuns(res, ["shift_notes", "badge_ledger"])
                self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_staged_script_and_unstaged_script_each_run_once(self):
        """一份脚本暂存了、另一份只在工作区改了：两份清单都还算数，两份测试各跑一遍。"""
        repo = self.make_repo()
        self.stage(repo, BADGE_SCRIPT)
        self.change(repo, SHIFT_SCRIPT)
        self.assertEqual(self.names(repo, "--cached"), [BADGE_SCRIPT])
        self.assertEqual(self.names(repo, "HEAD"), [BADGE_SCRIPT, SHIFT_SCRIPT])
        res = self.check_fast(repo)
        self.assertLeadRuns(res, ["badge_ledger", "shift_notes"], ordered=False)
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")


class SkipSwitchTest(FastCheckLeadCase):
    """验收第六条（现有行为）：LEAD_GROUP_SKIP=1 时整组不跑，输出里有那句说明。"""

    def test_lead_group_skip_runs_no_lead_test_and_says_so(self):
        cases = (
            ("点到单份测试", (SHIFT_SCRIPT, SHIFT_TEST)),
            ("点到整组", (SKILL_DOC,)),
        )
        for index, (label, rels) in enumerate(cases):
            with self.subTest(label):
                repo = self.make_repo(f"skip-{index}")
                self.stage(repo, *rels)
                res = self.check_fast(repo, LEAD_GROUP_SKIP="1")
                self.assertEqual(self.lead_runs(), [], f"设了 LEAD_GROUP_SKIP=1 还是跑了领队测试{shown(res)}")
                self.assertIn(SKIP_NOTE, res.stdout, f"输出里没有跳过的说明{shown(res)}")
                self.assertEqual(res.returncode, 0, f"跳过领队测试不算失败{shown(res)}")


class WholeGroupTest(FastCheckLeadCase):
    """验收第七条（现有行为）：改到 skills/lead/ 下对不上测试的文件，跑整组，两份测试各一遍。"""

    def test_file_without_a_matching_test_runs_the_whole_group_once(self):
        cases = (
            ("skills/lead/ 下不是脚本的文件", (SKILL_DOC,)),
            ("没有同名测试的脚本", (PROBE_SCRIPT,)),
            ("tests/lead/ 下不是测试的文件", (LEAD_INIT,)),
            ("对不上的文件和对得上的脚本、测试一起改", (PROBE_SCRIPT, SHIFT_SCRIPT, SHIFT_TEST)),
        )
        for index, (label, rels) in enumerate(cases):
            with self.subTest(label):
                repo = self.make_repo(f"whole-{index}")
                self.stage(repo, *rels)
                res = self.check_fast(repo)
                self.assertLeadRuns(res, ["badge_ledger", "shift_notes"], ordered=False)
                self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_shared_support_file_runs_only_referencing_lead_tests_and_shards(self):
        """只暂存 tests/support/clock.py，仅 shift_notes 导入它：只跑 ["shift_notes"]。"""
        repo = self.make_repo("support-deps", with_deps=True, with_shards=True)
        self.write(repo, SHIFT_TEST, "from tests.support import clock\n\n" + SHIFT_NOTES_TEST)
        self.git(repo, "add", "--", SHIFT_TEST)
        self.git(repo, "commit", "-q", "-m", "shift_notes imports clock")
        self.stage(repo, SUPPORT_CLOCK)
        res = self.check_fast(repo)
        self.assertLeadRuns(res, ["shift_notes"])
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_unused_support_file_skips_lead_group(self):
        """只暂存无人引用的 tests/support/ 文件：不跑任何领队测试。"""
        repo = self.make_repo("support-unused", with_deps=True, with_shards=True)
        self.stage(repo, SUPPORT_CLOCK)
        res = self.check_fast(repo)
        self.assertEqual(self.lead_runs(), [], f"无人引用的支撑文件不该跑领队测试{shown(res)}")
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_support_fallback_on_deleted_or_non_py_runs_whole_group(self):
        """已删除支撑文件或非 .py 支撑文件回退整组 tests/lead。"""
        for index, (label, action) in enumerate((
            ("deleted", lambda r: self.git(r, "rm", "-q", "--", SUPPORT_CLOCK)),
            ("non_py", lambda r: (self.write(r, "tests/support/data.json", "{}\n"),
                                  self.git(r, "add", "--", "tests/support/data.json"))),
        )):
            with self.subTest(label):
                repo = self.make_repo(f"support-fb-{index}", with_deps=True, with_shards=True)
                action(repo)
                res = self.check_fast(repo)
                self.assertLeadRuns(res, ["badge_ledger", "shift_notes"], ordered=False)
                self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_renamed_support_file_falls_back_to_whole_group(self):
        """改名 tests/support/*.py 后暂存区、工作树、提交范围都保留旧路径并回退整组 tests/lead。"""
        for mode in ("staged", "worktree", "commit_range"):
            with self.subTest(mode=mode):
                repo = self.make_repo(f"support-rename-{mode}", with_deps=True, with_shards=True)
                args = ()
                if mode == "staged":
                    self.git(repo, "mv", SUPPORT_CLOCK, "tests/support/timer.py")
                elif mode == "worktree":
                    shutil.move(repo / SUPPORT_CLOCK, repo / "tests/support/timer.py")
                    self.git(repo, "add", "--", "tests/support/timer.py")
                else:
                    base = self.head(repo)
                    self.git(repo, "mv", SUPPORT_CLOCK, "tests/support/timer.py")
                    self.git(repo, "commit", "-q", "-m", "rename clock to timer")
                    args = (f"{base}..{self.head(repo)}",)
                res = self.check_fast(repo, *args)
                self.assertLeadRuns(res, ["badge_ledger", "shift_notes"], ordered=False)
                self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

        with self.subTest(mode="staged_only_index"):
            repo = self.make_repo("support-rename-index", with_deps=True, with_shards=True)
            self.write(repo, SHIFT_TEST, "from tests.support import clock\n\n" + SHIFT_NOTES_TEST)
            self.git(repo, "add", "--", SHIFT_TEST)
            self.git(repo, "commit", "-q", "-m", "shift_notes imports clock")
            self.git(repo, "mv", SUPPORT_CLOCK, "tests/support/timer.py")
            self.write(repo, SUPPORT_CLOCK, BASELINE_FILES[SUPPORT_CLOCK])
            res = self.check_fast(repo)
            self.assertLeadRuns(res, ["shift_notes"])
            self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

        with self.subTest(mode="broken_importer"):
            repo = self.make_repo("support-rename-broken", with_deps=True, with_shards=True)
            self.write(repo, SHIFT_TEST, "from tests.support import clock\n\n" + SHIFT_NOTES_TEST)
            self.git(repo, "add", "--", SHIFT_TEST)
            self.git(repo, "commit", "-q", "-m", "shift_notes imports clock")
            self.git(repo, "mv", SUPPORT_CLOCK, "tests/support/timer.py")
            res = self.check_fast(repo)
            self.assertNotEqual(res.returncode, 0, f"漏改引用方时快检应当失败{shown(res)}")
            self.assertIn("ImportError", res.stdout + res.stderr)
            self.assertLeadRuns(res, ["badge_ledger"])

    def test_shared_root_harness_files_run_the_whole_group_once(self):
        """改了 tests/__init__.py 或 tests/_*.py，同样跑整个 tests/lead 一遍。"""
        for index, (label, rel) in enumerate((("tests/__init__.py", "tests/__init__.py"), ("tests/_*.py", UNDERSCORE_GUARD))):
            with self.subTest(label):
                repo = self.make_repo(f"whole-shared-{index}")
                self.stage(repo, rel)
                res = self.check_fast(repo)
                self.assertLeadRuns(res, ["badge_ledger", "shift_notes"], ordered=False)
                self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_orc_and_regular_test_files_do_not_run_lead_group(self):
        """改了 orc/ 或普通 tests/test_*.py：提交前快检不跑领队那组。"""
        for index, (label, rel) in enumerate((("orc/", ORC_BASE), ("tests/test_*.py", REGULAR_TEST))):
            with self.subTest(label):
                repo = self.make_repo(f"non-lead-{index}")
                self.stage(repo, rel)
                res = self.check_fast(repo)
                self.assertEqual(self.lead_runs(), [], f"改 {rel} 不该跑领队测试{shown(res)}")
                self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")


class DeletedTestFileTest(FastCheckLeadCase):
    """验收第八条：改到的测试文件已经删掉（暂存的是删除），不传给 unittest。"""

    def test_staged_deletion_alone_passes_nothing_to_unittest(self):
        """只暂存了一份测试的删除（现有行为）：没有可跑的，领队测试一份不跑，也不因为找不到模块而失败。"""
        repo = self.make_repo()
        self.git(repo, "rm", "-q", "--", BADGE_TEST)
        self.assertEqual(self.names(repo, "--cached"), [BADGE_TEST])
        self.assertFalse((repo / BADGE_TEST).exists())
        res = self.check_fast(repo)
        self.assertEqual(self.lead_runs(), [], f"删掉的测试不该让别的领队测试跑起来{shown(res)}")
        self.assertNotIn("test_lead_badge_ledger", res.stdout + res.stderr,
                         f"删掉的测试被传给了 unittest{shown(res)}")
        self.assertEqual(res.returncode, 0, f"暂存一份测试的删除不算失败{shown(res)}")

    def test_staged_deletion_is_left_out_while_the_other_changed_test_runs_once(self):
        """删一份测试、同时改另一份脚本：unittest 真的被调起来时，删掉的那份不在里面，另一份只跑一遍。"""
        repo = self.make_repo()
        self.git(repo, "rm", "-q", "--", BADGE_TEST)
        self.stage(repo, SHIFT_SCRIPT)
        self.assertEqual(self.names(repo, "--cached"), [SHIFT_SCRIPT, BADGE_TEST])
        res = self.check_fast(repo)
        self.assertNotIn("test_lead_badge_ledger", res.stdout + res.stderr,
                         f"删掉的测试被传给了 unittest{shown(res)}")
        self.assertLeadRuns(res, ["shift_notes"])
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")


class LeadRunInvariantTest(FastCheckLeadCase):
    """不变式：领队测试那一段照旧经 tools/checkq.sh 跑；退出码照旧先看快检选择器、再看领队测试。"""

    def checkq_calls(self, log):
        """排队工具的替身收到的每条命令行（词的列表）。"""
        if not log.is_file():
            return []
        blocks = log.read_text(encoding="utf-8").split("\n\n")
        return [block.splitlines() for block in blocks if block.strip()]

    def test_checkq_wraps_the_lead_run_and_gets_each_test_once(self):
        """检出里有 tools/checkq.sh 时领队测试经它跑，传过去的命令行里同一份测试只出现一次。"""
        repo = self.make_repo(checkq=True)
        log = self.tmp / "checkq.log"
        self.stage(repo, SHIFT_SCRIPT, SHIFT_TEST)
        res = self.check_fast(repo, LEAD_CHECKQ_LOG=str(log))
        calls = self.checkq_calls(log)
        self.assertTrue(calls, f"领队测试没经 tools/checkq.sh 跑{shown(res)}")
        rows = self.lead_runs()
        self.assertTrue(rows, f"领队测试一份没跑{shown(res)}")
        self.assertEqual({row["checkq"] for row in rows}, {"1"}, f"有领队测试绕开了 tools/checkq.sh{shown(res)}")
        named = [word for call in calls for word in call if "test_lead_shift_notes" in word]
        self.assertEqual(len(named), 1, f"同一份测试传给 unittest 应当只传一次，实际传了 {named}{shown(res)}")
        self.assertLeadRuns(res, ["shift_notes"])
        self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_failing_lead_test_fails_the_check_after_one_run(self):
        """快检选择器通过、领队测试真不过：退出码是 unittest 的 1，这份测试也只跑一遍。"""
        repo = self.make_repo()
        self.write(repo, BADGE_TEST, badge_ledger_test(total=6))
        self.git(repo, "add", "--", BADGE_TEST)
        res = self.check_fast(repo)
        self.assertEqual(res.returncode, 1, f"领队测试不过时快检应当以 1 退出{shown(res)}")
        self.assertLeadRuns(res, ["badge_ledger"])

    def test_runner_exit_code_wins_and_the_lead_test_still_runs_once(self):
        """快检选择器不过（退出 7）：领队测试照跑一遍，不管它过不过，退出码都是选择器的 7。"""
        cases = (
            ("领队测试通过", 5),
            ("领队测试不过", 6),
        )
        for label, total in cases:
            with self.subTest(label):
                repo = self.make_repo(f"runner-fails-{total}", runner_exit=7)
                self.write(repo, BADGE_TEST, badge_ledger_test(total=total))
                self.change(repo, BADGE_SCRIPT)
                self.git(repo, "add", "--", BADGE_SCRIPT, BADGE_TEST)
                res = self.check_fast(repo)
                self.assertEqual(res.returncode, 7, f"退出码应当是快检选择器的{shown(res)}")
                self.assertLeadRuns(res, ["badge_ledger"])

    def test_multiple_lead_tests_use_run_py_shards_when_present(self):
        """有 tools/run_py_shards.py 且待跑 2+ 份领队测试时经 $CHECKQ 调 run_py_shards.py；单份回退 -m unittest。"""
        cases = (
            ("两份显式领队测试走分片", (SHIFT_SCRIPT, BADGE_SCRIPT), ["badge_ledger", "shift_notes"], True),
            ("整组 2+ 份领队测试走分片", (SKILL_DOC,), ["badge_ledger", "shift_notes"], True),
            ("单份领队测试回退 unittest", (SHIFT_SCRIPT,), ["shift_notes"], False),
        )
        for index, (label, rels, expected, expect_shards) in enumerate(cases):
            with self.subTest(label):
                repo = self.make_repo(f"lead-shards-{index}", checkq=True, with_deps=True, with_shards=True)
                log = self.tmp / f"checkq-shards-{index}.log"
                self.stage(repo, *rels)
                res = self.check_fast(repo, LEAD_CHECKQ_LOG=str(log))
                calls = self.checkq_calls(log)
                self.assertEqual(len(calls), 1, f"应当经 checkq 调用 1 次，实际 {calls}{shown(res)}")
                cmd_words = calls[0]
                if expect_shards:
                    self.assertTrue(
                        any("run_py_shards.py" in word for word in cmd_words),
                        f"2+ 份领队测试应当调用 run_py_shards.py，实际命令：{cmd_words}{shown(res)}",
                    )
                    self.assertNotIn("unittest", cmd_words, f"走分片时不应直接调 -m unittest：{cmd_words}")
                else:
                    self.assertIn("unittest", cmd_words, f"单份测试应回退 -m unittest：{cmd_words}{shown(res)}")
                    self.assertFalse(
                        any("run_py_shards.py" in word for word in cmd_words),
                        f"单份测试不应走 run_py_shards.py：{cmd_words}",
                    )
                self.assertLeadRuns(res, expected, ordered=False)
                self.assertEqual(res.returncode, 0, f"快检应当通过{shown(res)}")

    def test_failing_lead_test_in_shards_fails_the_check(self):
        """走 run_py_shards.py 分片跑 2+ 份领队测试且其中一份失败时，check-fast.sh 必须退出非 0。"""
        cases = (
            ("两份显式领队测试走分片且一份失败", (SHIFT_SCRIPT,)),
            ("整组领队测试走分片且一份失败", (SKILL_DOC,)),
        )
        for index, (label, extra_stage) in enumerate(cases):
            with self.subTest(label):
                repo = self.make_repo(f"lead-shards-fail-{index}", checkq=True, with_deps=True, with_shards=True)
                log = self.tmp / f"checkq-shards-fail-{index}.log"
                self.write(repo, BADGE_TEST, badge_ledger_test(total=6))
                self.git(repo, "add", "--", BADGE_TEST)
                self.stage(repo, *extra_stage)
                res = self.check_fast(repo, LEAD_CHECKQ_LOG=str(log), PY_SHARDS_JOBS="2")
                calls = self.checkq_calls(log)
                self.assertEqual(len(calls), 1, f"应当经 checkq 调用 1 次，实际 {calls}{shown(res)}")
                cmd_words = calls[0]
                self.assertTrue(
                    any("run_py_shards.py" in word for word in cmd_words),
                    f"2+ 份领队测试应当调用 run_py_shards.py，实际命令：{cmd_words}{shown(res)}",
                )
                self.assertNotIn("unittest", cmd_words, f"走分片时不应直接调 -m unittest：{cmd_words}")
                self.assertLeadRuns(res, ["badge_ledger", "shift_notes"], ordered=False)
                self.assertNotEqual(res.returncode, 0, f"分片领队测试不过时快检应当退出非 0{shown(res)}")
                self.assertEqual(res.returncode, 1, f"分片领队测试不过时快检应当以 1 退出{shown(res)}")


class ReferencedLineTest(unittest.TestCase):
    """多份测试的注释写着「tools/check-fast.sh 第 11 行」：那一行仍是去掉钩子变量的那句。"""

    def test_line_11_still_drops_the_hook_variables(self):
        line = CHECK_FAST.read_text(encoding="utf-8").splitlines()[10]
        self.assertEqual(line.split(), ["unset", *GIT_HOOK_VARS])


if __name__ == "__main__":
    unittest.main()
