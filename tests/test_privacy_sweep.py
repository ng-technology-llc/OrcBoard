"""GitHub 的检查里加一道不带词表的隐私规则扫描（#29）：tools/privacy_sweep.py 的 ci 用法、ci.yml 的 privacy 任务、
AGENTS.md 里列任务的那一条。只写验收和不变式。

怎么跑被测的脚本：每个测试在临时目录里建一套「世界」——origin.git（裸仓库，当作 GitHub 上的那一份）、往里放提交用的
seed 仓库，和照 actions/checkout（fetch-depth: 0）的样子建出来的检出。检出里有 tools/privacy_sweep.py 和
skills/lead/scripts/privacy_scan.py（都从本仓库原样拷进去并提交），在检出的根下跑
`python3 -I tools/privacy_sweep.py ci`，EVENT、REF、SHA、BEFORE 四个环境变量照那种事件给。「本仓库」不论按当前目录算
还是按脚本所在的仓库算，指的都是这个检出。

测试分四类：
- 用真扫描程序的（大多数）：命中是通用规则认得出的虚构内容，运行时拼出来，本文件的文本里没有整串。环境里的
  PRIVACY_TERMS 去掉、HOME 指到一个空目录：通过就说明不靠词表。
- 用替身扫描程序的（类名带 Stub）：扫描程序自己出错时怎么退出、命中是不是只听扫描程序的。替身放在检出的
  skills/lead/scripts/privacy_scan.py，记下每次调用，再照计划文件退出。
- 读文件的：ci.yml 的 privacy 任务长什么样、secrets 任务有没有被动过、AGENTS.md 那一条。
- 本仓库自查：对 origin/main 和 origin/dev 跑一遍真扫描程序。这一条和「secrets 任务没被动过」今天就通过，守的是现状；
  其余的今天不通过，等实现。
"""

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SWEEP_REL = Path("tools") / "privacy_sweep.py"
SCAN_REL = Path("skills") / "lead" / "scripts" / "privacy_scan.py"
EXAMPLES_REL = Path("config") / "privacy-examples.txt"
SWEEP = ROOT / SWEEP_REL
SCAN = ROOT / SCAN_REL
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
AGENTS = ROOT / "AGENTS.md"

SWEEP_COMMAND = "python3 -I tools/privacy_sweep.py ci"
ZERO = "0" * 40
# 一个检出里不会有的提交。
NO_SUCH_COMMIT = "f" * 40
# 只防卡死：结论不看跑得快慢。
TIMEOUT = 300

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# 不带给被测脚本的环境变量：git 的设置和身份、GitHub 运行器给的那一组、词表、被测脚本要读的四个（由每个测试自己给）。
DROPPED_PREFIXES = ("GIT_CONFIG", "GIT_AUTHOR_", "GIT_COMMITTER_", "GITHUB_", "RUNNER_")
DROPPED_NAMES = ("PRIVACY_TERMS", "EVENT", "REF", "SHA", "BEFORE", "CI")

# ── 世界里的文件 ──────────────────────────────────────────────

HOSTS_FILE = "ops/hosts.txt"
HOSTS_LINE = 4
HOST_ROWS = [
    "# staging hosts for the demo board",
    "board    board.example.net",
    "reports  reports.example.net",
    "metrics  metrics.example.net",
    "backup   backup.example.net",
]
CONTACTS = "# contacts\n\n- release desk: release-desk@example.invalid\n- docs: docs-team@example.invalid\n"
CONTACTS_MORE = CONTACTS + "- on call: see the pager rota\n"
FEATURE = "FLAG = True\nLIMIT = 3\n"
GUIDE = "# guide\n\n- install\n- run\n"
GUIDE_MORE = GUIDE + "- check\n"
HOTFIX = "# hotfix\n\n- patched on the target branch\n- not part of the pull request\n"
# 提交说明里命中所在的行：标题、空行、正文第一行。
MESSAGE_LINE = 3

# 编出来的词表：只有一个词，通用规则认不出它。
LIST_TERM = "copperkettle-almanac"
PARTNERS = f"# partners\n\n- {LIST_TERM}: yearly print run\n- {LIST_TERM}: spring reprint\n"

_notes = set()


def fake_address():
    """运行时拼出的内网网段地址（通用规则 machine 第 1 条认得出）。分段写，文件里没有整串。"""
    return ".".join(("10", "42", "7", "19"))


def fake_email():
    """运行时拼出的虚构邮箱（通用规则 email 第 1 条认得出）：域名不在保留域名里，顶级域名是不会分配出去的两个字母。"""
    return "@".join(("dock-clerk", ".".join(("tidewater-ledger", "zz"))))


def hosts_text(address=""):
    """ops/hosts.txt 的内容；address 非空时第 4 行写的是它。"""
    rows = list(HOST_ROWS)
    if address:
        rows[HOSTS_LINE - 1] = f"metrics  {address}"
    return "\n".join(rows) + "\n"


def message_with(subject, value):
    """一条提交说明：value 在第 3 行。"""
    return f"{subject}\n\nreach {value} before touching the metrics box\n"


def commit_row(category, sha, where, line):
    """扫提交那一遍报出来的一行：类别、位置（提交的前 12 位/哪一处:行号）、规则序号。"""
    return f"{category} {sha[:12]}/{where}:{line} 1"


def tree_row(category, path, line):
    """扫检出的文件那一遍报出来的一行：位置是 文件:行号，前面没有提交。"""
    return f"{category} {path}:{line} 1"


def run(argv, cwd, env, check=True):
    res = subprocess.run([str(arg) for arg in argv], cwd=cwd, env=env, input="", capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if check and res.returncode != 0:
        raise AssertionError(f"命令失败（{res.returncode}）：{shlex.join(map(str, argv))}\n{res.stdout}{res.stderr}")
    return res


def output_of(res):
    return res.stdout + res.stderr


def make_executable(path):
    path.chmod(path.stat().st_mode | 0o111)
    return path


# ═══ 替身扫描程序 ═══════════════════════════════════════

SCAN_STUB = '''#!/usr/bin/env python3
"""替身扫描程序：把每次调用记进日志，再照计划文件里写的输出和退出。"""
import json
import os
import sys

LOG = {log!r}
PLAN = {plan!r}


def run(argv):
    with open(PLAN, encoding="utf-8") as handle:
        plan = json.load(handle)
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"argv": list(argv), "cwd": os.getcwd()}}) + "\\n")
    step = plan.get(argv[0] if argv else "", {{}})
    sys.stdout.write(step.get("stdout", ""))
    sys.stderr.write(step.get("stderr", ""))
    return int(step.get("code", 2))


def main():
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
'''


# ═══ 夹具 ═══════════════════════════════════════


class World:
    """一套远端和检出。seed 的 main 上先有两个干净的提交（`self.main` 是它的头）：初始提交带着被测的脚本、扫描程序、
    示例文件和几份普通文件，第二个提交改了 README。

    scanner：real 是本仓库里真的扫描程序；stub 是记录调用的替身；None 是不放（检出里没有这个文件）。
    """

    def __init__(self, case, name, scanner="real"):
        self.case = case
        self.root = case.tmp / name
        self.root.mkdir()
        self.origin = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.plan_file = self.root / "scan-plan.json"
        self.calls_log = self.root / "scan-calls.jsonl"
        run(["git", "init", "-q", "--bare", "-b", "main", self.origin], cwd=self.root, env=case.env)
        run(["git", "init", "-q", "-b", "main", self.seed], cwd=self.root, env=case.env)
        for key, value in (("user.name", "Sweep Tester"), ("user.email", "sweep-tester@example.invalid"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            self.git("config", key, value)
        self.write(".gitignore", "__pycache__/\n*.pyc\n")
        self.write("README.md", "# demo service\n\nA small service used by the privacy sweep tests.\n")
        self.write(HOSTS_FILE, hosts_text())
        self.write("docs/contacts.md", CONTACTS)
        self.write("src/app.py", "def main():\n    return 'ok'\n\n\nif __name__ == '__main__':\n    main()\n")
        if SWEEP.is_file():
            self.copy(SWEEP, SWEEP_REL)
        if (ROOT / EXAMPLES_REL).is_file():
            self.copy(ROOT / EXAMPLES_REL, EXAMPLES_REL)
        if scanner == "real":
            self.copy(SCAN, SCAN_REL)
        elif scanner == "stub":
            self.write(SCAN_REL, SCAN_STUB.format(log=str(self.calls_log), plan=str(self.plan_file)))
            self.plan({})
        self.commit("initial commit")
        self.write("README.md", "# demo service\n\nA small service checked on every push.\n")
        self.main = self.commit("describe the checks")

    # ── seed 仓库 ──────────────────────────────────────────────

    def git(self, *args, check=True, env=None):
        return run(["git", *args], cwd=self.seed, env=env or self.case.env, check=check)

    def write(self, rel, content):
        path = self.seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def copy(self, source, rel):
        target = self.seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    def commit(self, message, author=None):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message, *([f"--author={author}"] if author else []))
        return self.head()

    def head(self, rev="HEAD"):
        return self.git("rev-parse", rev).stdout.strip()

    def parents(self, rev="HEAD"):
        return self.git("rev-list", "--parents", "-n", "1", rev).stdout.split()[1:]

    def advance(self, branch, base, files, message, author=None):
        """从 base 起（或接着已有的）branch 提交一次，返回新提交。"""
        self.git("checkout", "-q", "-B", branch, base)
        for rel, content in files.items():
            self.write(rel, content)
        return self.commit(message, author)

    def old_hits(self, branch, base, address, email):
        """branch 上接着 base 提交两次：第一次的说明第 3 行带邮箱，并在 ops/hosts.txt 第 4 行写上地址；第二次把那一行
        改回去。之后检出的文件里没有命中，命中只在第一个提交里。返回（带命中的提交，改回去的提交）。"""
        old = self.advance(branch, base, {HOSTS_FILE: hosts_text(address)},
                           message_with("point metrics at the new box", email))
        fixed = self.advance(branch, old, {HOSTS_FILE: hosts_text()}, "move the address out of the repository")
        return old, fixed

    def detached(self, base, files, message):
        """从 base 提交一次，不在任何分支上；回到 main。返回这个提交。"""
        self.git("checkout", "-q", "--detach", base)
        for rel, content in files.items():
            self.write(rel, content)
        sha = self.commit(message)
        self.git("checkout", "-q", "main")
        return sha

    def merge_for_pull(self, number, base, head, author_email=None):
        """照 GitHub 的样子给合并请求做临时的合并提交：第一个父提交是目标分支，第二个是合并请求的头，放在
        refs/pull/<number>/merge。author_email 非空时合并提交的作者邮箱是它。返回合并提交。"""
        env = dict(self.case.env)
        if author_email:
            env.update({"GIT_AUTHOR_NAME": "Dock Clerk", "GIT_AUTHOR_EMAIL": author_email})
        self.git("checkout", "-q", "--detach", base)
        self.git("merge", "-q", "--no-ff", "-m", f"Merge {head} into {base}", head, env=env)
        merge = self.head()
        self.case.assertEqual(self.parents(merge), [base, head], "夹具不对：合并提交的两个父提交应当是目标分支和合并请求的头")
        self.pull_ref(number, merge)
        self.git("checkout", "-q", "main")
        return merge

    def pull_ref(self, number, sha):
        self.git("update-ref", f"refs/pull/{number}/merge", sha)

    # ── 远端和检出 ──────────────────────────────────────────────

    def publish(self):
        """把 seed 的分支、标签和合并请求的引用原样放到 origin.git（在裸仓库里取，不用推送）。"""
        run(["git", "fetch", "-q", "--prune", self.seed, "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*",
             "+refs/pull/*:refs/pull/*"], cwd=self.origin, env=self.case.env)

    def checkout(self, name, branch=None, pull=None):
        """actions/checkout（fetch-depth: 0）之后的样子：origin 的全部分支在 refs/remotes/origin/ 下，全部标签都在；
        push、定时和手动的事件检出那个分支（本地只有这一个分支）；pull_request 事件检出 refs/pull/<编号>/merge，
        HEAD 不在任何分支上。"""
        work = self.root / name
        env = self.case.env
        run(["git", "init", "-q", "-b", "placeholder", work], cwd=self.root, env=env)
        run(["git", "remote", "add", "origin", self.origin], cwd=work, env=env)
        run(["git", "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*",
             "+refs/tags/*:refs/tags/*"], cwd=work, env=env)
        if pull is not None:
            run(["git", "fetch", "-q", "origin", f"+refs/pull/{pull}/merge:refs/remotes/pull/{pull}/merge"],
                cwd=work, env=env)
            run(["git", "checkout", "-q", "--detach", f"refs/remotes/pull/{pull}/merge"], cwd=work, env=env)
        else:
            run(["git", "checkout", "-q", "-B", branch, f"refs/remotes/origin/{branch}"], cwd=work, env=env)
        return work

    # ── 替身扫描程序 ──────────────────────────────────────────────

    def plan(self, plan):
        """替身扫描程序下一次怎么表现：{"commits" 或 "tree": {"code": 退出码, "stdout": …, "stderr": …}}。"""
        self.plan_file.write_text(json.dumps(plan), encoding="utf-8")
        self.calls_log.unlink(missing_ok=True)

    def calls(self):
        if not self.calls_log.is_file():
            return []
        return [json.loads(row)["argv"] for row in self.calls_log.read_text(encoding="utf-8").splitlines() if row.strip()]


class SweepTestCase(unittest.TestCase):
    """每个测试一个临时目录：HOME 是里面的一个空目录，环境里没有词表，不读全局和系统的 git 设置，git 只许走本地。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="privacy-sweep-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = {name: value for name, value in os.environ.items()
               if name not in GIT_HOOK_VARS and name not in DROPPED_NAMES and not name.startswith(DROPPED_PREFIXES)}
        self.home = self.tmp / "home"
        self.home.mkdir()
        env.update({
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
            # 临时目录就算放在某个仓库里面，测试里「不是仓库的目录」也不会被 git 当成那个仓库的一部分。
            "GIT_CEILING_DIRECTORIES": str(self.tmp),
        })
        self.env = env
        self.address = fake_address()
        self.email = fake_email()

    def world(self, name, scanner="real"):
        return World(self, name, scanner)

    def git(self, repo, *args, check=True):
        return run(["git", *args], cwd=repo, env=self.env, check=check)

    # ── 被测的脚本 ──────────────────────────────────────────────

    def sweep(self, work, event, ref, sha, before="", extra=None):
        """在检出的根下跑 `python3 -I tools/privacy_sweep.py ci`，四个环境变量照这次事件给。"""
        self.assertTrue(SWEEP.is_file(), "tools/privacy_sweep.py 还不存在")
        self.assertTrue((Path(work) / SWEEP_REL).is_file(), "夹具不对：检出里没有 tools/privacy_sweep.py")
        env = {**self.env, "EVENT": event, "REF": ref, "SHA": sha, "BEFORE": before, **(extra or {})}
        return run([sys.executable, "-I", str(SWEEP_REL), "ci"], cwd=work, env=env, check=False)

    def pull_request(self, work, number, sha):
        return self.sweep(work, "pull_request", f"refs/pull/{number}/merge", sha)

    def push(self, work, branch, before, sha, extra=None):
        return self.sweep(work, "push", f"refs/heads/{branch}", sha, before, extra)

    def unattended(self, work, event, sha, extra=None):
        """每天定时（schedule）和手动运行（workflow_dispatch）：检出的是 main，没有 before。"""
        return self.sweep(work, event, "refs/heads/main", sha, "", extra)

    # ── 断言 ──────────────────────────────────────────────

    def assertNoValue(self, res, values):
        """任何输出都不带命中的值：整串没有，邮箱的本地部分和域名各自也没有。"""
        output = output_of(res)
        for value in values:
            for piece in {value, *value.split("@")}:
                self.assertNotIn(piece, output, "输出里带出了命中的值")

    def assertReports(self, res, rows, values):
        """有命中：退出 1；rows 里的每一行都原样出现在输出里（类别 位置 规则序号）；输出不带命中的值。"""
        output = output_of(res)
        self.assertEqual(res.returncode, 1, f"有命中应退出 1\n{output}")
        shown = [line.strip() for line in output.splitlines()]
        for row in rows:
            self.assertIn(row, shown, f"输出里没有这一行（类别 位置 规则序号）：{row}\n{output}")
        self.assertNoValue(res, values)

    def assertPasses(self, res, values=()):
        self.assertEqual(res.returncode, 0, f"范围里和检出的文件里都没有命中，应退出 0\n{output_of(res)}")
        self.assertNoValue(res, values)

    def assertNotRun(self, results, why):
        """没跑成：每一次都退出 2，输出正好一行原因，没有堆栈；几次之间这一行一字不差（原因是固定的，不带路径、
        提交、别的程序的报错原文）。"""
        reasons = []
        for res in results:
            output = output_of(res)
            self.assertEqual(res.returncode, 2, f"{why}：应退出 2，不能当成干净，也不能当成有命中\n{output}")
            self.assertNotIn("Traceback", output, f"{why}：输出里是堆栈，不是一行原因")
            lines = [line.strip() for line in output.splitlines() if line.strip()]
            self.assertEqual(len(lines), 1, f"{why}：应当正好输出一行原因\n{output}")
            reasons.append(lines[0])
        self.assertEqual(len(set(reasons)), 1, f"{why}：原因不是固定的一行，几次跑出来不一样：{reasons}")


# ═══ 四种事件各扫哪一段 ═══════════════════════════════════════


class EventRangeTest(SweepTestCase):
    def test_pull_request_scans_the_commits_between_the_two_parents(self):
        """验收（合并请求）：检出的合并提交有两个父提交时，扫第一个父提交到第二个父提交之间新增的提交。
        范围里的提交带命中：退出 1，输出「类别 位置 规则序号」，没有命中的值。
        对照：同样的命中只在范围之外——目标分支上更早的提交里（后来删掉了）、目标分支在分叉之后的提交说明里、
        GitHub 做的那个临时合并提交的作者邮箱里；合并请求自己的提交是干净的：退出 0。"""
        with self.subTest("范围里的提交带命中"):
            world = self.world("pull-hit")
            base = world.advance("dev", world.main, {"src/feature.py": FEATURE}, "add feature flag")
            first = world.advance("issue-99", base, {HOSTS_FILE: hosts_text(self.address)}, "point metrics at the new box")
            head = world.advance("issue-99", first, {"docs/guide.md": GUIDE}, "add guide")
            merge = world.merge_for_pull(7, base, head)
            world.publish()
            work = world.checkout("checkout", pull=7)
            res = self.pull_request(work, 7, merge)
            self.assertReports(res, [commit_row("machine", first, HOSTS_FILE, HOSTS_LINE)], [self.address])
        with self.subTest("对照：命中都在范围之外"):
            world = self.world("pull-clean")
            _, fixed = world.old_hits("dev", world.main, self.address, self.email)
            fork = world.advance("dev", fixed, {"src/feature.py": FEATURE}, "add feature flag")
            first = world.advance("issue-99", fork, {"docs/guide.md": GUIDE}, "add guide")
            head = world.advance("issue-99", first, {"docs/guide.md": GUIDE_MORE}, "extend guide")
            base = world.advance("dev", fork, {"docs/hotfix.md": HOTFIX}, message_with("hotfix on the target branch", self.email))
            merge = world.merge_for_pull(7, base, head, author_email=self.email)
            world.publish()
            work = world.checkout("checkout", pull=7)
            res = self.pull_request(work, 7, merge)
            self.assertPasses(res, [self.address, self.email])

    def test_push_to_dev_and_ui_a_scans_everything_after_origin_main(self):
        """验收（推 dev、ui-a）：扫 origin/main 之后的全部提交。分支上有三个提交在 main 之后，这次推送只新增了第三个
        （BEFORE 是第二个）；命中在第一个提交新增的行里，第二个提交把它删了：照样报出，退出 1。
        对照：同样的命中只在 main 的历史里（分叉之前，后来删掉了；分叉之后的提交说明里），分支自己的三个提交干净：退出 0。"""
        for branch in ("dev", "ui-a"):
            with self.subTest(f"推 {branch}：命中在早先推上去的提交里"):
                world = self.world(f"{branch}-hit")
                first = world.advance(branch, world.main, {HOSTS_FILE: hosts_text(self.address)}, "point metrics at the new box")
                second = world.advance(branch, first, {HOSTS_FILE: hosts_text()}, "move the address out of the repository")
                third = world.advance(branch, second, {"docs/guide.md": GUIDE}, "add guide")
                world.advance("main", world.main, {"docs/hotfix.md": HOTFIX}, "hotfix on main")
                world.publish()
                work = world.checkout("checkout", branch=branch)
                res = self.push(work, branch, second, third)
                self.assertReports(res, [commit_row("machine", first, HOSTS_FILE, HOSTS_LINE)], [self.address])
            with self.subTest(f"推 {branch}，对照：命中都在 origin/main 那一边"):
                world = self.world(f"{branch}-clean")
                _, fixed = world.old_hits("main", world.main, self.address, self.email)
                first = world.advance(branch, fixed, {"src/feature.py": FEATURE}, "add feature flag")
                second = world.advance(branch, first, {"docs/guide.md": GUIDE}, "add guide")
                third = world.advance(branch, second, {"docs/guide.md": GUIDE_MORE}, "extend guide")
                world.advance("main", fixed, {"docs/hotfix.md": HOTFIX}, message_with("hotfix on main", self.email))
                world.publish()
                work = world.checkout("checkout", branch=branch)
                res = self.push(work, branch, second, third)
                self.assertPasses(res, [self.address, self.email])

    def test_push_to_main_scans_from_before_to_sha(self):
        """验收（推 main）：BEFORE 是一个存在的提交时扫 BEFORE 到 SHA。这次推送新增两个提交，第一个的说明里带命中：
        退出 1。对照：同样的命中只在 BEFORE 之前的提交里（后来删掉了），这次新增的两个提交干净：退出 0。"""
        with self.subTest("范围里的提交带命中"):
            world = self.world("main-hit")
            first = world.advance("main", world.main, {"docs/contacts.md": CONTACTS_MORE},
                                  message_with("add the on-call contact", self.email))
            second = world.advance("main", first, {"docs/guide.md": GUIDE}, "add guide")
            world.publish()
            work = world.checkout("checkout", branch="main")
            res = self.push(work, "main", world.main, second)
            self.assertReports(res, [commit_row("email", first, "message", MESSAGE_LINE)], [self.email])
        with self.subTest("对照：命中都在 BEFORE 之前"):
            world = self.world("main-clean")
            _, fixed = world.old_hits("main", world.main, self.address, self.email)
            first = world.advance("main", fixed, {"src/feature.py": FEATURE}, "add feature flag")
            second = world.advance("main", first, {"docs/guide.md": GUIDE}, "add guide")
            world.publish()
            work = world.checkout("checkout", branch="main")
            res = self.push(work, "main", fixed, second)
            self.assertPasses(res, [self.address, self.email])

    def test_schedule_and_manual_runs_scan_every_branch_and_tag(self):
        """验收（定时和手动）：扫全部分支和标签能到的提交。带命中的提交在检出的分支的历史里、只在别的分支上、
        只有一个标签指得到：三种各报出，退出 1。对照：分支和标签都在、都干净：退出 0（这种事件没有「范围之外」的提交）。"""

        def on_this_branch(world):
            old, fixed = world.old_hits("main", world.main, self.address, self.email)
            world.advance("main", fixed, {"docs/guide.md": GUIDE}, "add guide")
            return [commit_row("email", old, "message", MESSAGE_LINE), commit_row("machine", old, HOSTS_FILE, HOSTS_LINE)]

        def on_another_branch(world):
            side = world.advance("dev", world.main, {"docs/contacts.md": CONTACTS_MORE},
                                 message_with("add the on-call contact", self.email))
            world.advance("dev", side, {"src/feature.py": FEATURE}, "add feature flag")
            world.advance("main", world.main, {"docs/guide.md": GUIDE}, "add guide")
            return [commit_row("email", side, "message", MESSAGE_LINE)]

        def under_a_tag(world):
            tagged = world.detached(world.main, {"docs/contacts.md": CONTACTS_MORE},
                                    message_with("add the on-call contact", self.email))
            world.git("tag", "v0.1", tagged)
            world.advance("main", world.main, {"docs/guide.md": GUIDE}, "add guide")
            return [commit_row("email", tagged, "message", MESSAGE_LINE)]

        def all_clean(world):
            side = world.advance("dev", world.main, {"src/feature.py": FEATURE}, "add feature flag")
            world.git("tag", "v0.1", world.detached(side, {"docs/contacts.md": CONTACTS_MORE}, "add the on-call line"))
            world.advance("main", world.main, {"docs/guide.md": GUIDE}, "add guide")
            return []

        cases = (("检出的分支的历史里", "branch", on_this_branch), ("只在别的分支上", "other", on_another_branch),
                 ("只有一个标签指得到", "tag", under_a_tag), ("对照：都干净", "clean", all_clean))
        for label, name, build in cases:
            world = self.world(f"unattended-{name}")
            rows = build(world)
            world.publish()
            work = world.checkout("checkout", branch="main")
            tip = world.head("main")
            for event in ("schedule", "workflow_dispatch"):
                with self.subTest(f"{event}：{label}"):
                    res = self.unattended(work, event, tip)
                    if rows:
                        self.assertReports(res, rows, [self.address, self.email])
                    else:
                        self.assertPasses(res, [self.address, self.email])


# ═══ 命中在提交的哪一处 ═══════════════════════════════════════


class HitPlacesTest(SweepTestCase):
    """验收：命中在提交说明里、在作者邮箱里、在新增的行里、在后来又删掉的行里，各一条，都退出 1。
    事件都是推 main：这次推送新增两个提交，BEFORE 是推送前 main 的头。"""

    def pushed(self, world, first_files, first_message, second_files, author=None):
        first = world.advance("main", world.main, first_files, first_message, author)
        second = world.advance("main", first, second_files, "add guide")
        world.publish()
        work = world.checkout("checkout", branch="main")
        return first, work, self.push(work, "main", world.main, second)

    def test_hit_in_a_commit_message(self):
        world = self.world("in-message")
        first, _, res = self.pushed(world, {"docs/contacts.md": CONTACTS_MORE},
                                    message_with("add the on-call contact", self.email), {"docs/guide.md": GUIDE})
        self.assertReports(res, [commit_row("email", first, "message", MESSAGE_LINE)], [self.email])

    def test_hit_in_an_author_email(self):
        world = self.world("in-author")
        first, _, res = self.pushed(world, {"docs/contacts.md": CONTACTS_MORE}, "add the on-call line",
                                    {"docs/guide.md": GUIDE}, author=f"Dock Clerk <{self.email}>")
        self.assertReports(res, [commit_row("email", first, "author", 1)], [self.email])

    def test_hit_in_an_added_line(self):
        world = self.world("in-added-line")
        first, _, res = self.pushed(world, {HOSTS_FILE: hosts_text(self.address)}, "point metrics at the new box",
                                    {"docs/guide.md": GUIDE})
        self.assertReports(res, [commit_row("machine", first, HOSTS_FILE, HOSTS_LINE)], [self.address])

    def test_hit_in_a_line_that_a_later_commit_removed(self):
        """第一个提交新增的行带命中，第二个提交把它改回去：检出的文件里已经没有它，照样报出第一个提交。"""
        world = self.world("in-removed-line")
        first, work, res = self.pushed(world, {HOSTS_FILE: hosts_text(self.address)}, "point metrics at the new box",
                                       {HOSTS_FILE: hosts_text(), "docs/guide.md": GUIDE})
        self.assertNotIn(self.address, (work / HOSTS_FILE).read_text(encoding="utf-8"), "夹具不对：检出的文件里不该还有这个地址")
        self.assertReports(res, [commit_row("machine", first, HOSTS_FILE, HOSTS_LINE)], [self.address])
        self.assertNotIn(tree_row("machine", HOSTS_FILE, HOSTS_LINE), [line.strip() for line in output_of(res).splitlines()],
                         "检出的文件里没有命中，不该有扫文件那一遍报出来的行")


# ═══ 扫检出的文件那一遍 ═══════════════════════════════════════


class TreePassTest(SweepTestCase):
    def assertOnlyTheTreePassReports(self, res):
        self.assertReports(res, [tree_row("machine", HOSTS_FILE, HOSTS_LINE)], [self.address])
        self.assertNotRegex(output_of(res), rf"(?m)^\s*machine [0-9a-f]{{12}}/{re.escape(HOSTS_FILE)}:",
                            "夹具不对：范围里的提交是干净的，扫提交那一遍不该报这个文件")

    def test_hit_in_the_checked_out_files_is_reported_when_the_commits_are_clean(self):
        """验收：提交都干净，但检出的文件里有命中（范围判断漏掉的）：扫文件那一遍报出，退出 1。
        带命中的那一行是范围之外的提交加的，一直留在文件里。"""
        with self.subTest("推 main：那一行是 BEFORE 之前加的"):
            world = self.world("tree-main")
            kept = world.advance("main", world.main, {HOSTS_FILE: hosts_text(self.address)}, "point metrics at the new box")
            first = world.advance("main", kept, {"src/feature.py": FEATURE}, "add feature flag")
            second = world.advance("main", first, {"docs/guide.md": GUIDE}, "add guide")
            world.publish()
            work = world.checkout("checkout", branch="main")
            self.assertOnlyTheTreePassReports(self.push(work, "main", kept, second))
        with self.subTest("合并请求：那一行在目标分支上早就有"):
            world = self.world("tree-pull")
            kept = world.advance("dev", world.main, {HOSTS_FILE: hosts_text(self.address)}, "point metrics at the new box")
            first = world.advance("issue-99", kept, {"docs/guide.md": GUIDE}, "add guide")
            head = world.advance("issue-99", first, {"docs/guide.md": GUIDE_MORE}, "extend guide")
            merge = world.merge_for_pull(7, kept, head)
            world.publish()
            work = world.checkout("checkout", pull=7)
            self.assertOnlyTheTreePassReports(self.pull_request(work, 7, merge))


# ═══ 定不出范围时改扫全部 ═══════════════════════════════════════


class ScanEverythingFallbackTest(SweepTestCase):
    """「全部」是全部分支和标签能到的提交：除了检出的提交自己的历史里的旧提交，只在别的分支上的提交也要报出。"""

    def side_branch(self, world):
        """一个没并进别处的分支，上面唯一的提交说明里带命中。"""
        return world.advance("issue-41", world.main, {"docs/contacts.md": CONTACTS_MORE},
                             message_with("add the on-call contact", self.email))

    def everything_rows(self, old, side):
        return [commit_row("email", old, "message", MESSAGE_LINE), commit_row("machine", old, HOSTS_FILE, HOSTS_LINE),
                commit_row("email", side, "message", MESSAGE_LINE)]

    def test_pull_request_checkout_without_two_parents_scans_everything(self):
        """验收：合并请求的检出没有两个父提交时改扫全部，带命中的旧提交被报出（别的分支上的也报出）。
        对照：同一套提交，检出的是有两个父提交的合并提交时，这些提交都在范围之外，退出 0。"""
        world = self.world("pull-single")
        side = self.side_branch(world)
        old, fixed = world.old_hits("main", world.main, self.address, self.email)
        base = world.advance("dev", fixed, {"src/feature.py": FEATURE}, "add feature flag")
        first = world.advance("issue-99", base, {"docs/guide.md": GUIDE}, "add guide")
        head = world.advance("issue-99", first, {"docs/guide.md": GUIDE_MORE}, "extend guide")
        merge = world.merge_for_pull(8, base, head)
        world.pull_ref(7, head)
        world.publish()
        with self.subTest("对照：检出有两个父提交"):
            work = world.checkout("checkout-merge", pull=8)
            self.assertPasses(self.pull_request(work, 8, merge), [self.address, self.email])
        with self.subTest("检出没有两个父提交"):
            work = world.checkout("checkout-single", pull=7)
            self.assertEqual(len(self.git(work, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()), 2,
                             "夹具不对：这个检出的提交应当只有一个父提交")
            self.assertReports(self.pull_request(work, 7, head), self.everything_rows(old, side), [self.address, self.email])

    def test_push_to_main_with_an_unusable_before_scans_everything(self):
        """验收：推 main 时 BEFORE 全是 0、或不是一个存在的提交，改扫全部，BEFORE 之前的旧提交被报出（别的分支上的也报出）。
        对照：BEFORE 是一个存在的提交时，这些提交都在范围之外，退出 0。"""
        world = self.world("main-before")
        side = self.side_branch(world)
        old, fixed = world.old_hits("main", world.main, self.address, self.email)
        first = world.advance("main", fixed, {"src/feature.py": FEATURE}, "add feature flag")
        second = world.advance("main", first, {"docs/guide.md": GUIDE}, "add guide")
        gone = world.detached(fixed, {"docs/draft.md": "# draft\n\n- dropped by a force push\n- never kept\n"},
                              "draft that was force-pushed away")
        world.publish()
        work = world.checkout("checkout", branch="main")
        self.assertNotEqual(self.git(work, "cat-file", "-e", f"{gone}^{{commit}}", check=False).returncode, 0,
                            "夹具不对：强推掉的提交不该在检出里")
        tree = self.git(work, "rev-parse", f"{second}^{{tree}}").stdout.strip()
        with self.subTest("对照：BEFORE 是一个存在的提交"):
            self.assertPasses(self.push(work, "main", fixed, second), [self.address, self.email])
        cases = (("全是 0", ZERO), ("检出里没有这个提交（强推之后）", gone), ("是一个存在的对象，但不是提交", tree), ("是空的", ""))
        for label, before in cases:
            with self.subTest(f"BEFORE {label}"):
                self.assertReports(self.push(work, "main", before, second), self.everything_rows(old, side),
                                   [self.address, self.email])


# ═══ 扫描没跑成 ═══════════════════════════════════════


class NotRunTest(SweepTestCase):
    """验收：扫描程序没跑成，退出 2，输出一行固定的原因，不当成干净。每种情形跑两次，两次只差在不该出现在
    原因里的东西上（目录名、别的程序的报错原文）。事件用每天定时那一种，范围不用另外判断。"""

    def clean_checkout(self, name, scanner="real"):
        world = self.world(name, scanner)
        tip = world.advance("main", world.main, {"docs/guide.md": GUIDE}, "add guide")
        world.publish()
        return world, world.checkout("checkout", branch="main"), tip

    def test_missing_scanner_exits_2(self):
        """检出里没有 skills/lead/scripts/privacy_scan.py。"""
        results = []
        for name in ("no-scanner-a", "no-scanner-b-in-a-longer-folder"):
            _, work, tip = self.clean_checkout(name, scanner=None)
            self.assertFalse((work / SCAN_REL).exists(), "夹具不对：检出里不该有扫描程序")
            results.append(self.unattended(work, "schedule", tip))
        self.assertNotRun(results, "扫描程序不存在")

    def test_directory_that_is_not_a_checkout_exits_2(self):
        """git 出错：当前目录不是 git 检出（两个脚本都在，就是没有仓库）。"""
        results = []
        for name in ("plain-a", "plain-b-in-a-longer-folder"):
            plain = self.tmp / name
            for rel, source in ((SCAN_REL, SCAN), (SWEEP_REL, SWEEP)):
                if source.is_file():
                    (plain / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, plain / rel)
            results.append(self.unattended(plain, "schedule", NO_SUCH_COMMIT))
        self.assertNotRun(results, "当前目录不是 git 检出")

    def test_failing_git_exits_2(self):
        """git 出错：每一次调用 git 都以 128 退出，报错原文两次不一样。"""
        _, work, tip = self.clean_checkout("broken-git")
        results = []
        for marker in ("pack-7f3a.idx is damaged", "loose object 91c2 cannot be read"):
            shim = self.tmp / f"broken-bin-{len(results)}"
            shim.mkdir()
            (shim / "git").write_text(f"#!/bin/sh\necho 'fatal: {marker}' >&2\nexit 128\n", encoding="utf-8")
            make_executable(shim / "git")
            results.append(self.unattended(work, "schedule", tip, {"PATH": f"{shim}{os.pathsep}{self.env['PATH']}"}))
        self.assertNotRun(results, "git 出错")

    def test_range_the_scanner_cannot_resolve_exits_2(self):
        """真扫描程序自己退出 2：推 main，BEFORE 是一个存在的提交，SHA 在检出里没有，这一段它认不出。"""
        results = []
        for name in ("bad-sha-a", "bad-sha-b-in-a-longer-folder"):
            world, work, _ = self.clean_checkout(name)
            results.append(self.push(work, "main", world.main, NO_SUCH_COMMIT))
        self.assertNotRun(results, "扫描程序认不出要扫的那一段")


class StubScannerNotRunTest(SweepTestCase):
    def test_either_pass_failing_exits_2(self):
        """要做的事 1：两遍里任何一遍没跑成都退出 2。替身扫描程序的一遍退出 2（它自己说的「没跑成」）或一个认不出的码，
        另一遍干净；它在标准错误里写的那一行两次不一样。"""
        world = self.world("stub-not-run", scanner="stub")
        tip = world.advance("main", world.main, {"docs/guide.md": GUIDE}, "add guide")
        world.publish()
        work = world.checkout("checkout", branch="main")
        cases = (("扫文件那一遍退出 2", "tree", 2), ("扫提交那一遍退出 2", "commits", 2),
                 ("扫文件那一遍以认不出的码退出", "tree", 70), ("扫提交那一遍以认不出的码退出", "commits", 70))
        for label, failing, code in cases:
            with self.subTest(label):
                results = []
                for marker in ("内部错误 KeyError（第 412 行）", "内部错误 ValueError（第 96 行）"):
                    plan = {"commits": {"code": 0}, "tree": {"code": 0}}
                    plan[failing] = {"code": code, "stderr": f"privacy_scan: {marker}\n"}
                    world.plan(plan)
                    results.append(self.unattended(work, "schedule", tip))
                    self.assertTrue(world.calls(), "夹具不对：这次没有调到检出里的 skills/lead/scripts/privacy_scan.py")
                self.assertNotRun(results, label)


# ═══ 不变式 ═══════════════════════════════════════


class WordListTest(SweepTestCase):
    def test_a_word_list_that_is_present_is_not_read(self):
        """不变式：不读词表。环境里放着一份词表，范围里的提交有词表里的词（通用规则认不出它）：照样退出 0。
        词表是一段读不懂的文字时也一样：不带词表的扫描不该去碰它。"""
        world = self.world("word-list")
        first = world.advance("main", world.main, {"docs/partners.md": PARTNERS}, "list the partners")
        second = world.advance("main", first, {"docs/guide.md": GUIDE}, "add guide")
        world.publish()
        work = world.checkout("checkout", branch="main")
        terms = json.dumps({"project": [{"term": LIST_TERM}]})
        with_list = run([sys.executable, "-I", str(SCAN_REL), "commits", f"{world.main}..{second}"], cwd=work,
                        env={**self.env, "PRIVACY_TERMS": terms}, check=False)
        self.assertEqual(with_list.returncode, 1, f"夹具不对：带着词表扫，这一段应当有命中\n{output_of(with_list)}")
        for label, value in (("一份有效的词表", terms), ("一段读不懂的文字", "{not a word list")):
            with self.subTest(label):
                res = self.push(work, "main", world.main, second, {"PRIVACY_TERMS": value})
                self.assertPasses(res)


class StubScannerRulesTest(SweepTestCase):
    """不变式：通用规则只有一份，在 skills/lead/scripts/privacy_scan.py 里；被测的脚本只调它，自己不带规则。"""

    def pushed(self, name, first_files):
        world = self.world(name, scanner="stub")
        first = world.advance("main", world.main, first_files, "point metrics at the new box")
        second = world.advance("main", first, {"docs/guide.md": GUIDE}, "add guide")
        world.publish()
        return world, world.checkout("checkout", branch="main"), second

    def test_hits_come_only_from_the_scanner(self):
        """扫描程序说干净：范围里和检出的文件里明明有通用规则认得出的地址，照样退出 0。
        扫描程序说有命中（提交那一遍或文件那一遍）：范围是干净的，照样退出 1，它给的那一行原样转出来。"""
        with self.subTest("扫描程序说干净"):
            world, work, tip = self.pushed("stub-clean", {HOSTS_FILE: hosts_text(self.address)})
            world.plan({"commits": {"code": 0}, "tree": {"code": 0}})
            res = self.push(work, "main", world.main, tip)
            self.assertTrue(world.calls(), "夹具不对：这次没有调到检出里的 skills/lead/scripts/privacy_scan.py")
            self.assertPasses(res, [self.address])
        rows = {"commits": "email 0123456789ab/message:3 1", "tree": "machine ops/hosts.txt:4 1"}
        for label, saying in (("扫提交那一遍说有命中", "commits"), ("扫文件那一遍说有命中", "tree")):
            with self.subTest(label):
                world, work, tip = self.pushed(f"stub-{saying}", {"src/feature.py": FEATURE})
                plan = {"commits": {"code": 0}, "tree": {"code": 0}}
                plan[saying] = {"code": 1, "stdout": rows[saying] + "\n"}
                world.plan(plan)
                self.assertReports(self.push(work, "main", world.main, tip), [rows[saying]], [])

    def test_every_call_to_the_scanner_is_rules_only(self):
        """不变式：不读词表。每一次调扫描程序都带 --rules-only；扫提交和扫文件两遍都调了。
        两种事件各看一次：推 main（一段提交）和每天定时（全部分支和标签）。"""
        world, work, tip = self.pushed("stub-rules-only", {"src/feature.py": FEATURE})
        runs = (("推 main", lambda: self.push(work, "main", world.main, tip)),
                ("每天定时", lambda: self.unattended(work, "schedule", tip)))
        for label, sweep in runs:
            with self.subTest(label):
                world.plan({"commits": {"code": 0}, "tree": {"code": 0}})
                self.assertPasses(sweep())
                calls = world.calls()
                self.assertEqual({call[0] for call in calls if call}, {"commits", "tree"},
                                 f"应当扫提交、扫文件各调一遍：{calls}")
                for call in calls:
                    self.assertIn("--rules-only", call, f"这一次调扫描程序没带 --rules-only：{call}")


class OwnCodeTest(unittest.TestCase):
    def test_sweep_imports_only_the_standard_library(self):
        """同一规则的其他地方：范围的定法照 secrets 任务，但各写各的，不和 tools/secret_sweep.py、tools/secret_gate.py
        共用代码。tools/privacy_sweep.py 导入的都是标准库的模块。"""
        self.assertTrue(SWEEP.is_file(), "tools/privacy_sweep.py 还不存在")
        tree = ast.parse(SWEEP.read_text(encoding="utf-8"), filename=str(SWEEP))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or ".").split(".")[0] if node.level == 0 else ".")
        foreign = sorted(name for name in names if name not in sys.stdlib_module_names)
        self.assertEqual(foreign, [], "tools/privacy_sweep.py 导入了标准库以外的模块")


# ═══ 读 ci.yml：一小套只认本文件用得到的写法的读法 ═══════════════════════════════════════


class WorkflowReadError(AssertionError):
    """ci.yml 里有这套读法不认的写法：按失败报（不是测试自己出错），消息里写明是哪一行。"""


_YAML_KEY = re.compile(r"(?P<key>[A-Za-z_][\w.\-]*|'[^']*'|\"[^\"]*\")\s*:(?:\s+(?P<rest>.*))?$")
_BLOCK_SCALAR = re.compile(r"(?P<style>[|>])[+-]?(?:\s+#.*)?")


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _is_item(line):
    body = line.lstrip(" ")
    return body == "-" or body.startswith("- ")


def _skip(lines, at):
    """跳过空行和整行的注释，返回下一个有内容的行的下标。"""
    while at < len(lines) and (not lines[at].strip() or lines[at].lstrip().startswith("#")):
        at += 1
    return at


def _scalar(text):
    """一个标量：去掉引号；没加引号的去掉行尾注释。写在一行里的列表和映射不拆，原样留着。"""
    text = text.strip()
    if text[:1] == "'":
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", text)
        if not match:
            raise WorkflowReadError(f"读不懂这个带单引号的值：{text}")
        return match[1].replace("''", "'")
    if text[:1] == '"':
        match = re.fullmatch(r'("(?:[^"\\]|\\.)*")\s*(?:#.*)?', text)
        if not match:
            raise WorkflowReadError(f"读不懂这个带双引号的值：{text}")
        return json.loads(match[1])
    return re.sub(r"\s+#.*$", "", text)


def _read(lines, at):
    """从 lines[at] 起读一个节点（映射或列表），缩进以这一行为准；返回（值，读到哪一行）。"""
    indent = _indent(lines[at])
    return (_read_list if _is_item(lines[at]) else _read_map)(lines, at, indent)


def _read_map(lines, at, indent):
    result = {}
    while True:
        at = _skip(lines, at)
        if at >= len(lines) or _indent(lines[at]) < indent or (_indent(lines[at]) == indent and _is_item(lines[at])):
            return result, at
        match = _YAML_KEY.match(lines[at][indent:]) if _indent(lines[at]) == indent else None
        if not match:
            raise WorkflowReadError(f"读不懂 ci.yml 的这一行（缩进或写法不认）：{lines[at]!r}")
        key, rest = _scalar(match["key"]), (match["rest"] or "").strip()
        at += 1
        block = _BLOCK_SCALAR.fullmatch(rest)
        if block:
            result[key], at = _read_text(lines, at, indent, folded=block["style"] == ">")
        elif rest and not rest.startswith("#"):
            result[key] = _scalar(rest)
        else:
            below = _skip(lines, at)
            nested = below < len(lines) and (_indent(lines[below]) > indent
                                             or (_indent(lines[below]) == indent and _is_item(lines[below])))
            result[key], at = _read(lines, below) if nested else (None, at)


def _read_text(lines, at, indent, folded):
    """`|` 或 `>` 后面的那一段文字：比这个键缩得深的行都算，注释行也算。"""
    rows = []
    while at < len(lines) and (not lines[at].strip() or _indent(lines[at]) > indent):
        rows.append(lines[at])
        at += 1
    while rows and not rows[-1].strip():
        rows.pop()
    width = min((_indent(row) for row in rows if row.strip()), default=0)
    body = [row[width:] if row.strip() else "" for row in rows]
    return (" ".join(row.strip() for row in body if row.strip()) if folded else "\n".join(body)), at


def _read_list(lines, at, indent):
    items = []
    while True:
        at = _skip(lines, at)
        if at >= len(lines) or _indent(lines[at]) != indent or not _is_item(lines[at]):
            return items, at
        body = lines[at][indent + 1:]
        inner = indent + 1 + len(body) - len(body.lstrip(" "))
        if _YAML_KEY.match(body.strip()):
            lines[at] = " " * inner + body.strip()
            item, at = _read_map(lines, at, inner)
        else:
            item, at = _scalar(body), at + 1
        items.append(item)


def workflow_lines():
    return CI_WORKFLOW.read_text(encoding="utf-8").splitlines()


def job_lines(name):
    """ci.yml 的 jobs 下名叫 name 的任务：从 `  <name>:` 那一行到任务的最后一行（后面属于下一个任务的空行和注释不算）。
    没有这个任务返回 None。"""
    lines = workflow_lines()
    jobs_at = next((i for i, line in enumerate(lines) if re.fullmatch(r"jobs:\s*(#.*)?", line)), None)
    if jobs_at is None:
        return None
    start = next((i for i in range(jobs_at + 1, len(lines))
                  if re.fullmatch(rf"  {re.escape(name)}:\s*(#.*)?", lines[i])), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if re.match(r" {0,2}[^\s#]", lines[i])), len(lines))
    block = lines[start:end]
    while block and (not block[-1].strip() or re.match(r" {0,2}#", block[-1])):
        block.pop()
    return block


def workflow_job(name):
    """名叫 name 的任务，读成字典；没有这个任务返回 None。"""
    block = job_lines(name)
    if block is None:
        return None
    body = block[1:]
    at = _skip(body, 0)
    job = _read(body, at)[0] if at < len(body) else None
    if not isinstance(job, dict):
        raise WorkflowReadError(f"ci.yml 的 {name} 任务读出来不是一组键值")
    return job


def workflow_env():
    """ci.yml 最外层的 env（所有任务共用的那几个变量）。"""
    lines = workflow_lines()
    start = next((i for i, line in enumerate(lines) if re.fullmatch(r"env:\s*(#.*)?", line)), None)
    if start is None:
        return {}
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"[^\s#]", lines[i])), len(lines))
    body = lines[start + 1:end]
    at = _skip(body, 0)
    return _read(body, at)[0] if at < len(body) else {}


def job_steps(job, name):
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
        raise WorkflowReadError(f"ci.yml 的 {name} 任务里读不出步骤")
    return steps


def squeeze(value):
    """去掉全部空白：`${{ github.sha }}` 和 `${{github.sha}}` 算一样。"""
    return re.sub(r"\s+", "", str(value))


# 被测脚本读的四个环境变量，和 secrets 任务那一步传的同名、同值。
EVENT_VARIABLES = {
    "EVENT": "${{ github.event_name }}",
    "REF": "${{ github.ref }}",
    "SHA": "${{ github.sha }}",
    "BEFORE": "${{ github.event.before }}",
}

# #14 定下的 secrets 任务整段文字的 sha256（从 `  secrets:` 那一行到它最后一行，行与行之间用换行连起来）。
# 以后有工单要改 secrets 任务，在那张单里连这里一起改。
GITLEAKS_JOB_SHA256 = "8dd6775b165fb6ef28f63107c3cac9fec7dea8af87163b1a61f817a86b297fcd"


class CiPrivacyJobTest(unittest.TestCase):
    def test_privacy_job_always_runs_takes_the_whole_history_and_calls_the_sweep(self):
        """验收：ci.yml 里有 privacy 任务；没有 needs、没有 if、没有 continue-on-error（任务上和每一步上都没有）；
        检出取全部历史（fetch-depth: 0）；调的是 `python3 -I tools/privacy_sweep.py ci`；四个环境变量都传了。
        不变式：不读词表，不要求 GitHub 上有任何加密设置；不按改动范围跳过。"""
        secrets = workflow_job("secrets")
        if secrets is None:
            self.fail("ci.yml 里没有 secrets 这个任务")
        scan_steps = [step for step in job_steps(secrets, "secrets") if "secret_sweep" in str(step.get("run") or "")]
        self.assertEqual([{name: squeeze(value) for name, value in (step.get("env") or {}).items()} for step in scan_steps],
                         [{name: squeeze(value) for name, value in EVENT_VARIABLES.items()}],
                         "读法不对，或 secrets 任务传的四个环境变量变了：本文件按这四个名字和值核 privacy 任务")

        job = workflow_job("privacy")
        if job is None:
            self.fail("ci.yml 里没有 privacy 这个任务")
        steps = job_steps(job, "privacy")
        self.assertEqual(str(job.get("name", "privacy")), "privacy",
                         "任务显示出来的名字要是 privacy：合并请求上的检查结论按这个名字认（AGENTS.md 里列的也是它）")
        for key, why in (("needs", "它每次都跑，不等别的任务"), ("if", "它每次事件都跑，不按条件跳过"),
                         ("continue-on-error", "失败了要算失败")):
            self.assertNotIn(key, job, f"privacy 任务不能有 {key}：{why}")
        for number, step in enumerate(steps, 1):
            for key in ("if", "continue-on-error"):
                self.assertNotIn(key, step, f"privacy 任务的第 {number} 步不能有 {key}")

        checkouts = [index for index, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/checkout@")]
        self.assertEqual(len(checkouts), 1, "privacy 任务里应当正好有一步 actions/checkout")
        self.assertEqual(str((steps[checkouts[0]].get("with") or {}).get("fetch-depth")), "0",
                         "privacy 任务的检出要取全部历史（fetch-depth: 0）")

        callers = [index for index, step in enumerate(steps) if "privacy_sweep" in str(step.get("run") or "")]
        self.assertEqual(len(callers), 1, "privacy 任务里应当正好有一步调 tools/privacy_sweep.py")
        self.assertLess(checkouts[0], callers[0], "调 tools/privacy_sweep.py 的那一步要排在检出之后")
        caller = steps[callers[0]]
        commands = [line.strip() for line in str(caller["run"]).splitlines()
                    if line.strip() and not line.strip().startswith("#")]
        self.assertEqual(commands, [SWEEP_COMMAND], f"那一步只调 `{SWEEP_COMMAND}`，范围由脚本自己定")

        passed = {**workflow_env(), **(job.get("env") or {}), **(caller.get("env") or {})}
        for name, expression in EVENT_VARIABLES.items():
            with self.subTest(name):
                self.assertIn(name, passed, f"调 tools/privacy_sweep.py 的那一步没传环境变量 {name}")
                self.assertEqual(squeeze(passed[name]), squeeze(expression), f"环境变量 {name} 传的不是这次事件的值")

        whole = json.dumps(job, ensure_ascii=False)
        self.assertNotRegex(whole, r"\bsecrets\s*\.\s*[A-Za-z_]", "privacy 任务读了 GitHub 设置里的密钥（secrets.*）")
        self.assertNotIn("PRIVACY_TERMS", whole, "privacy 任务不装词表")
        for script in ("ci-plan.mjs", "ci-jobs.mjs"):
            self.assertNotIn(script, whole, f"privacy 任务不该用 tools/{script} 按改动范围决定跑不跑")

    def test_secrets_job_is_left_exactly_as_it_was(self):
        """不变式：secrets 任务一个字不动。今天就通过，守的是现状。"""
        block = job_lines("secrets")
        if block is None:
            self.fail("ci.yml 里没有 secrets 这个任务")
        self.assertEqual(hashlib.sha256("\n".join(block).encode("utf-8")).hexdigest(), GITLEAKS_JOB_SHA256,
                         "ci.yml 里 secrets 任务的文字变了；这张单（#29）不许动它")


# ═══ AGENTS.md 那一条 ═══════════════════════════════════════

FULL_CHECK_RULE = "整套检查以 PR head 上 GitHub CI 的任务结论为准"


class AgentsRuleTest(unittest.TestCase):
    def test_full_check_rule_lists_the_privacy_job(self):
        """验收：AGENTS.md 里「整套检查以 PR head 上 GitHub CI 的任务结论为准」那一条列的任务里有 `privacy`。
        原来列的 `test`、`secrets` 还在。"""
        rules = [line for line in AGENTS.read_text(encoding="utf-8").splitlines() if FULL_CHECK_RULE in line]
        self.assertEqual(len(rules), 1, f"AGENTS.md 里「{FULL_CHECK_RULE}」那一条应当恰好一条")
        listed = rules[0].split("。", 1)[0]
        for job in ("`test`", "`secrets`", "`privacy`"):
            with self.subTest(job):
                self.assertIn(job, listed, f"那一条列的任务里没有 {job}：{listed}")


# ═══ 本仓库自己是干净的 ═══════════════════════════════════════


class RepositoryIsCleanTest(unittest.TestCase):
    """验收：在当前检出里对 origin/main 和 origin/dev 跑 `privacy_scan.py commits --rules-only`，退出 0。
    只核这两个分支：这条测试每个合并请求都跑，别的在审分支有命中不该让无关的合并请求变红；全部分支那一遍由定时的
    privacy 任务做。当前目录不是 git 检出、或这个分支取不到时跳过，原因打印出来。今天就通过，守的是现状。"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="privacy-sweep-home-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.env = {name: value for name, value in os.environ.items()
                    if name not in GIT_HOOK_VARS and name != "PRIVACY_TERMS"}
        self.env["HOME"] = str(self.home)

    def skip_with_note(self, note):
        if note not in _notes:
            _notes.add(note)
            print(f"\ntest_privacy_sweep: {note}", file=sys.stderr)
        self.skipTest(note)

    def assert_branch_is_clean(self, branch):
        top = run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, env=self.env, check=False)
        if top.returncode != 0 or not top.stdout.strip() or Path(top.stdout.strip()).resolve() != ROOT:
            self.skip_with_note("本仓库自查跳过：测试所在的目录不是 git 检出的根")
        ref = f"refs/remotes/{branch}"
        if run(["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], cwd=ROOT, env=self.env, check=False).returncode != 0:
            self.skip_with_note(f"本仓库自查跳过 {branch}：这个检出里取不到这个分支")
        res = run([sys.executable, "-I", str(SCAN), "commits", "--rules-only", "--repo-dir", str(ROOT), ref],
                  cwd=ROOT, env=self.env, check=False)
        self.assertEqual(res.returncode, 0,
                         f"{branch} 能到的提交里有通用规则的命中，或扫描没跑成（类别 位置 规则序号）：\n{output_of(res)}")

    def test_origin_main_is_clean(self):
        self.assert_branch_is_clean("origin/main")

    def test_origin_dev_is_clean(self):
        self.assert_branch_is_clean("origin/dev")



# ═══ #286：引用名送扫 ═══════════════════════════════════════

# 别的仓库的名字和组织：编的，运行时才和井号、数字拼成整串（本文件自己被 CI 扫时不命中）。
OTHER_REPO = "".join(("brindle", "wick"))
OTHER_ORG = "".join(("oskerry", "-labs"))
REF_HIT = re.compile(r"^project \S+ 1$", re.MULTILINE)


def other_ref(number, org=False):
    """别的仓库的单号写法：「名字#数字」，org=True 时是「组织/名字#数字」。"""
    name = f"{OTHER_ORG}/{OTHER_REPO}" if org else OTHER_REPO
    return "#".join((name, str(number)))


class RefNameTest(SweepTestCase):
    """要做的事「修死角 2」、验收第 2 条：合并请求和推送的事件里 REF 不空时，这次的引用名剥掉 refs/heads/ 这类
    前缀以后送扫（分离头检出时也一样）；定时运行扫全部分支和标签时，带井号的分支名、标签名也报。"""

    def assertRefReported(self, res, why):
        output = output_of(res)
        self.assertEqual(res.returncode, 1, f"{why}：引用名是别的仓库的单号写法，应退出 1\n{output}")
        self.assertRegex(output, REF_HIT, f"{why}：输出里没有 project 的命中行\n{output}")
        self.assertNoValue(res, [OTHER_REPO, OTHER_ORG])

    def pull_world(self, name):
        world = self.world(name)
        base = world.advance("dev", world.main, {"src/feature.py": FEATURE}, "add feature flag")
        head = world.advance("issue-99", base, {"docs/guide.md": GUIDE}, "add guide")
        merge = world.merge_for_pull(7, base, head)
        world.publish()
        return world.checkout("checkout", pull=7), merge

    def test_pull_request_ref_is_scanned(self):
        """合并请求：检出是分离头，两个父提交之间的范围是干净的；REF 是带井号的分支名就报。"""
        cases = (
            ("REF 是分支「组织/名字#数字」", f"refs/heads/{other_ref(1, org=True)}", True),
            ("REF 是分支「名字#数字」", f"refs/heads/{other_ref(1)}", True),
            ("对照（保持）：REF 是合并请求的引用", "refs/pull/7/merge", False),
        )
        for index, (label, ref, hit) in enumerate(cases):
            with self.subTest(label):
                work, merge = self.pull_world(f"pull-ref-{index}")
                res = self.sweep(work, "pull_request", ref, merge)
                if hit:
                    self.assertRefReported(res, label)
                else:
                    self.assertPasses(res, [OTHER_REPO, OTHER_ORG])

    def test_push_ref_is_scanned_on_a_detached_checkout(self):
        """推送：分支推上去以后在远端已经删掉了（检出是分离头，origin 上也没有这个分支），REF 照样要送扫。"""
        cases = (
            ("REF 是分支「名字#数字」", other_ref(1), True),
            ("REF 是分支「组织/名字#数字」", other_ref(1, org=True), True),
            ("对照（保持）：普通分支", "issue-286-tidy", False),
        )
        for index, (label, branch, hit) in enumerate(cases):
            with self.subTest(label):
                world = self.world(f"push-ref-{index}")
                tip = world.advance(branch, world.main, {"docs/guide.md": GUIDE}, "add guide")
                world.publish()
                work = world.checkout("checkout", branch=branch)
                self.git(work, "checkout", "-q", "--detach", tip)
                self.git(work, "branch", "-q", "-D", branch)
                self.git(world.origin, "update-ref", "-d", f"refs/heads/{branch}")
                res = self.push(work, branch, ZERO, tip)
                if hit:
                    self.assertRefReported(res, label)
                else:
                    self.assertPasses(res, [OTHER_REPO, OTHER_ORG])

    def test_schedule_reports_branch_and_tag_names(self):
        """定时运行扫全部分支和标签：origin 上有带井号的分支或标签，提交都干净，照样报。"""
        cases = (
            ("分支「组织/名字#数字」", "branch", other_ref(3, org=True)),
            ("标签「名字#数字」", "tag", other_ref(4)),
        )
        for label, kind, name in cases:
            with self.subTest(label):
                world = self.world(f"schedule-ref-{kind}")
                side = world.advance("side", world.main, {"src/feature.py": FEATURE}, "add feature flag")
                if kind == "branch":
                    world.git("branch", name, side)
                else:
                    world.git("tag", name, side)
                tip = world.advance("main", world.main, {"docs/guide.md": GUIDE}, "add guide")
                world.git("branch", "-q", "-D", "side")
                world.publish()
                work = world.checkout("checkout", branch="main")
                self.assertRefReported(self.unattended(work, "schedule", tip), label)

    def test_ref_goes_to_the_single_commits_call(self):
        """替身扫描程序看调用：REF 用 `--ref <REF>` 交给唯一一次 commits；不混进范围，也不交给 tree；
        仍然只调 commits、tree 两次。"""
        world = self.world("stub-ref", scanner="stub")
        base = world.advance("dev", world.main, {"src/feature.py": FEATURE}, "add feature flag")
        head = world.advance("issue-99", base, {"docs/guide.md": GUIDE}, "add guide")
        merge = world.merge_for_pull(7, base, head)
        world.publish()
        pull = world.checkout("pull", pull=7)
        dev = world.checkout("dev", branch="dev")
        ref = f"refs/heads/{other_ref(1, org=True)}"
        runs = (
            ("合并请求", lambda: self.sweep(pull, "pull_request", ref, merge), ref, [f"{base}..{head}"]),
            ("推 dev", lambda: self.push(dev, "dev", world.main, base), "refs/heads/dev",
             [f"refs/remotes/origin/main..{base}"]),
        )
        for label, sweep, expected_ref, expected_revs in runs:
            with self.subTest(label):
                world.plan({"commits": {"code": 0}, "tree": {"code": 0}})
                self.assertPasses(sweep())
                calls = world.calls()
                self.assertEqual(sorted(call[0] for call in calls), ["commits", "tree"], f"只调 commits、tree 各一次：{calls}")
                commits = next(call for call in calls if call[0] == "commits")
                tree = next(call for call in calls if call[0] == "tree")
                flags = [commits[i + 1] for i, part in enumerate(commits[:-1]) if part == "--ref"]
                self.assertEqual(flags, [expected_ref], f"commits 没有用 --ref 带上 REF：{commits}")
                rest = [part for i, part in enumerate(commits) if part != "--ref" and (i == 0 or commits[i - 1] != "--ref")]
                self.assertEqual([part for part in rest if not part.startswith("-")], ["commits", *expected_revs],
                                 f"范围变了，或者 REF 混进了范围：{commits}")
                self.assertNotIn("--ref", tree, f"tree 不该带 --ref：{tree}")


if __name__ == "__main__":
    unittest.main()
