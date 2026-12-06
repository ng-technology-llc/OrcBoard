"""隐私扫描的退出码（issue #6）：`tree` 有命中就退出 1，带不带 `--strict` 一样。

被测的是 skills/lead/scripts/privacy_scan.py 的命令行入口，一律当子进程跑（`python3 -I`），不打桩。
仓库在临时目录里现建，不扫本仓库；名单是编出来的，用环境变量 PRIVACY_TERMS 注入（单行 JSON），HOME 指到
临时目录，不读本机的名单文件。写进仓库的句子取自 skills/lead/privacy-fiction/6.txt。
"""
from __future__ import annotations

import ast
from collections import Counter
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from typing import Callable, Iterable, NamedTuple
import unittest
import zipfile
import zlib

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "skills" / "lead" / "scripts"
SCAN = SCRIPTS / "privacy_scan.py"
CORPUS = SCRIPTS / "privacy_corpus.py"
GATE = REPO_ROOT / "tools" / "privacy_gate.py"
FICTION = REPO_ROOT / "skills" / "lead" / "privacy-fiction" / "6.txt"
TERMS_FILE = Path(".config") / "orcboard" / "privacy-terms.json"

# 只防卡死：结论不看跑得快慢。
TIMEOUT = 300

# 编出来的名单。PROJECT 写在文件内容里，PROJECT_IN_NAME 写在文件名里，ACCOUNT 写在文件内容和标准输入里，
# MACHINE 只写在提交说明里。
PROJECT, PROJECT_IN_NAME, ACCOUNT, MACHINE = "tidewater-ledger", "saltmarsh-atlas", "quillmarsh", "brasslantern"
TERMS = {
    "project": [{"term": PROJECT}, {"term": PROJECT_IN_NAME}],
    "account": [{"term": ACCOUNT}],
    "machine": [{"term": MACHINE}],
}
TERMS_JSON = json.dumps(TERMS)
VALUES = (PROJECT, PROJECT_IN_NAME, ACCOUNT, MACHINE)

# 有命中的仓库里 `tree` 该打印的行：`类别 文件:行 规则序号`。文件名里的命中打成 ***，行号写 0。
TREE_ROWS = frozenset({
    "project notes/watering.txt:2 L1",
    "project plans/***-rollout.md:0 L2",
    "account plans/***-rollout.md:2 L1",
})
ROW_RE = re.compile(r"[a-z]+ \S+:\d+ \S+")
COUNT_RE = re.compile(r"([a-z]+) (\d+)")
RANGE = "HEAD~1..HEAD"


class World:
    """整个模块共用的临时目录。扫描只读，所以两个仓库各建一次。"""

    tmp: Path
    home: Path  # 空的，里面没有名单
    gitconfig: Path
    rows: list[str]  # 6.txt 里的句子
    hit: Path  # 有命中的仓库
    clean: Path  # 干净的仓库
    hit_text: str
    clean_text: str


def tagged(sentence: str, term: str) -> str:
    """把名单里的一个词写进一句话。"""
    return f"{sentence}，这件事记在 {term} 名下"


def child_env(terms: str | None = TERMS_JSON, home: Path | None = None) -> dict[str, str]:
    """子进程的环境从头搭：不带调用者的 GIT_*、HERDR_*，HOME 不是本机的。"""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home or World.home),
        "GIT_CONFIG_GLOBAL": str(World.gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        # git 找检出时不许走出临时目录：临时目录就算建在某个检出里面，「不是 git 检出」的那几条也照样成立。
        "GIT_CEILING_DIRECTORIES": os.pathsep.join((str(World.tmp), str(World.tmp.parent))),
    }
    if terms is not None:
        env["PRIVACY_TERMS"] = terms
    return env


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], env=child_env(None), capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if res.returncode != 0:
        raise RuntimeError(f"夹具里的 git {args[0]} 没跑成：{res.stderr.strip()}")
    return res.stdout


def new_repo(name: str, commits: tuple[tuple[str, dict[str, list[str]]], ...]) -> Path:
    """每个提交：说明，加上这次写下的文件（路径对每一行）。"""
    repo = World.tmp / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for message, files in commits:
        for relative, lines in files.items():
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", message)
    return repo


def home_with_list(name: str, mode: int) -> Path:
    """一个放了名单文件的 HOME，文件权限是 mode。"""
    home = World.tmp / name
    path = home / TERMS_FILE
    path.parent.mkdir(parents=True)
    path.write_text(TERMS_JSON, encoding="utf-8")
    path.chmod(mode)
    return home


def run_python(*argv: object, cwd: Path | None = None, stdin: str = "", terms: str | None = TERMS_JSON,
               home: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", *map(str, argv)], cwd=str(cwd or World.tmp),
                          env=child_env(terms, home), input=stdin, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=TIMEOUT)


def scan(*args: object, **how) -> subprocess.CompletedProcess:
    """跑一次被测的扫描程序。默认在临时目录（不是 git 检出）里跑，带编出来的名单。"""
    return run_python(SCAN, *args, **how)


def shown(res: subprocess.CompletedProcess) -> str:
    return f"\n退出码 {res.returncode}\n标准输出：\n{res.stdout}标准错误：\n{res.stderr}"


def lines_of(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def setUpModule() -> None:
    World.tmp = Path(tempfile.mkdtemp(prefix="privacy-scan-6-")).resolve()
    unittest.addModuleCleanup(shutil.rmtree, World.tmp, ignore_errors=True)
    World.home = World.tmp / "home"
    World.home.mkdir()
    World.gitconfig = World.tmp / "gitconfig"
    World.gitconfig.write_text(
        "[user]\n\tname = lead-test\n\temail = lead-test@example.invalid\n[commit]\n\tgpgsign = false\n",
        encoding="utf-8")
    rows = World.rows = [line.strip() for line in FICTION.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(rows) < 12:
        raise RuntimeError(f"{FICTION.name} 里的句子不够 12 句")
    # 0 到 4、10、11 写进仓库，5 到 7 走标准输入，8、9 不进任何仓库（原话比对那一条要用）。
    start = ("start the garden notes", {"notes/watering.txt": rows[0:3], "notes/tools.txt": rows[10:12]})
    World.hit = new_repo("hit", (start, (f"rollout notes, checked on {MACHINE}", {
        "notes/watering.txt": [rows[0], tagged(rows[1], PROJECT), rows[2]],
        f"plans/{PROJECT_IN_NAME}-rollout.md": [rows[3], tagged(rows[4], ACCOUNT)],
    })))
    World.clean = new_repo("clean", (start, ("rollout notes", {
        "notes/watering.txt": rows[0:4],
        "plans/spring-rollout.md": rows[3:5],
    })))
    World.hit_text = "".join(f"{line}\n" for line in (rows[5], tagged(rows[6], ACCOUNT), rows[7]))
    World.clean_text = "".join(f"{line}\n" for line in rows[5:8])


class TreeExitCodeTests(unittest.TestCase):
    """验收第 1 到 3 条，要做的事第 1、2 条：`tree` 的退出码只看有没有命中，带不带 `--strict` 一样。"""

    def test_hits_without_strict_exit_1(self):
        res = scan("tree", "--repo-dir", World.hit)
        self.assertEqual(res.returncode, 1, "`tree` 有命中、不带 `--strict`，要退出 1" + shown(res))

    def test_hits_with_strict_exit_1(self):
        res = scan("tree", "--strict", "--repo-dir", World.hit)
        self.assertEqual(res.returncode, 1, "`tree` 有命中、带 `--strict`，要退出 1" + shown(res))

    def test_counts_with_hits_exit_1(self):
        for name, flags in (("不带 `--strict`", ("--counts",)), ("带 `--strict`", ("--counts", "--strict"))):
            with self.subTest(name):
                res = scan("tree", *flags, "--repo-dir", World.hit)
                self.assertEqual(res.returncode, 1, f"`tree --counts` 有命中、{name}，要退出 1" + shown(res))

    def test_clean_exits_0_with_or_without_strict(self):
        places = (
            ("干净的仓库", ("--repo-dir", World.clean)),
            ("有命中的仓库里只扫干净的那个文件", ("--repo-dir", World.hit, "notes/tools.txt")),
            ("有命中的仓库里只查没有命中的两类", ("--repo-dir", World.hit, "--classes", "email,path")),
        )
        for place, args in places:
            for flags in ((), ("--strict",), ("--counts",), ("--counts", "--strict")):
                with self.subTest(place, flags=" ".join(flags)):
                    res = scan("tree", *flags, *args)
                    self.assertEqual(res.returncode, 0, f"`tree` 干净（{place}），要退出 0" + shown(res))

    def test_strict_changes_nothing(self):
        cases = (
            ("有命中", ("--repo-dir", World.hit)),
            ("有命中，只打印条数", ("--counts", "--repo-dir", World.hit)),
            ("有命中，只扫一个目录", ("--repo-dir", World.hit, "plans")),
            ("干净", ("--repo-dir", World.clean)),
            ("干净，只打印条数", ("--counts", "--repo-dir", World.clean)),
        )
        for name, args in cases:
            with self.subTest(name):
                plain = scan("tree", *args)
                strict = scan("tree", "--strict", *args)
                self.assertEqual(
                    (plain.returncode, plain.stdout, plain.stderr), (strict.returncode, strict.stdout, strict.stderr),
                    f"{name}：带不带 `--strict`，退出码和输出都要一样")
                self.assertIn(strict.returncode, (0, 1), "`--strict` 要照旧接受" + shown(strict))


class TextAndCommitsExitCodeTests(unittest.TestCase):
    """验收第 4 条（现有行为，各一条）：`text`、`commits` 有命中退出 1，干净退出 0。"""

    def test_text_hits_exit_1_clean_exits_0(self):
        hit = scan("text", stdin=World.hit_text)
        self.assertEqual(hit.returncode, 1, "`text` 有命中，要退出 1" + shown(hit))
        clean = scan("text", stdin=World.clean_text)
        self.assertEqual(clean.returncode, 0, "`text` 干净，要退出 0" + shown(clean))

    def test_commits_hits_exit_1_clean_exits_0(self):
        hit = scan("commits", "--repo-dir", World.hit, RANGE)
        self.assertEqual(hit.returncode, 1, "`commits` 有命中，要退出 1" + shown(hit))
        clean = scan("commits", "--repo-dir", World.clean, RANGE)
        self.assertEqual(clean.returncode, 0, "`commits` 干净，要退出 0" + shown(clean))


class NoVerdictExitCodeTests(unittest.TestCase):
    """验收第 5 条和不变式第 1 条：名单读不了、用法不对都退出 2，哪怕要扫的东西里明明有命中。"""

    def test_unreadable_terms_exit_2(self):
        # 对照：同一份名单放在同一个位置、权限是 600 时读得了，所以下面 644 那一条拦的是权限。
        control = scan("tree", "--strict", "--repo-dir", World.hit, terms=None, home=home_with_list("home-600", 0o600))
        self.assertEqual(control.returncode, 1, "对照没成立：权限 600 的名单文件应该读得了" + shown(control))
        cases = (
            ("没有名单", {"terms": None}),
            ("名单文件的权限不是 600", {"terms": None, "home": home_with_list("home-644", 0o644)}),
            ("名单不是合法的 JSON", {"terms": "{not json"}),
            ("名单的格式不对", {"terms": json.dumps({"people": [{"term": PROJECT}]})}),
            ("名单里一条都没有", {"terms": json.dumps({"project": []})}),
        )
        for name, how in cases:
            runs = (
                ("tree", scan("tree", "--repo-dir", World.hit, **how)),
                ("tree --strict", scan("tree", "--strict", "--repo-dir", World.hit, **how)),
                ("tree --counts", scan("tree", "--counts", "--repo-dir", World.hit, **how)),
                ("text", scan("text", stdin=World.hit_text, **how)),
                ("commits", scan("commits", "--repo-dir", World.hit, RANGE, **how)),
            )
            for command, res in runs:
                with self.subTest(name, command=command):
                    self.assertEqual(res.returncode, 2, f"{name}，`{command}` 要退出 2" + shown(res))

    def test_usage_problems_exit_2(self):
        cases = (
            ("没给子命令", ()),
            ("不认识的子命令", ("sweep",)),
            ("不认识的参数", ("tree", "--repo-dir", World.hit, "--loud")),
            ("不认识的类别", ("tree", "--repo-dir", World.hit, "--classes", "weather")),
            ("给的目录不是 git 检出", ("tree", "--repo-dir", World.home)),
            ("给的路径对不上受版本控制的文件", ("tree", "--repo-dir", World.hit, "notes/missing.txt")),
            ("`commits` 没给修订范围", ("commits", "--repo-dir", World.hit)),
        )
        for name, args in cases:
            with self.subTest(name):
                res = scan(*args)
                self.assertEqual(res.returncode, 2, f"{name}，要退出 2" + shown(res))


class OutputTests(unittest.TestCase):
    """验收第 6、7 条和不变式第 2 条：命中行照旧打印，任何输出都不带命中的值。"""

    def assert_no_values(self, res: subprocess.CompletedProcess, where: str) -> None:
        printed = (res.stdout + res.stderr).lower()
        for value in VALUES:
            self.assertNotIn(value, printed, f"{where} 的输出里带了命中的值")

    def test_output_never_shows_the_values(self):
        runs = (
            ("tree", scan("tree", "--repo-dir", World.hit)),
            ("tree --strict", scan("tree", "--strict", "--repo-dir", World.hit)),
            ("tree --counts", scan("tree", "--counts", "--repo-dir", World.hit)),
            ("text", scan("text", stdin=World.hit_text)),
            ("commits", scan("commits", "--repo-dir", World.hit, RANGE)),
        )
        for command, res in runs:
            with self.subTest(command):
                self.assertTrue(lines_of(res.stdout), f"`{command}` 没有报出命中，这一条就没查到东西" + shown(res))
                self.assert_no_values(res, f"`{command}`")
        # 参数里带着名单上的词、程序拒绝的时候也一样。
        refused = (
            ("路径对不上", scan("tree", "--repo-dir", World.hit, f"plans/{PROJECT}.md")),
            ("参数不认识", scan("tree", "--repo-dir", World.hit, f"--{ACCOUNT}")),
            ("修订范围认不出", scan("commits", "--repo-dir", World.hit, f"{MACHINE}..HEAD")),
        )
        for name, res in refused:
            with self.subTest(name):
                self.assertEqual(res.returncode, 2, f"{name}，要退出 2" + shown(res))
                self.assert_no_values(res, name)

    def test_tree_prints_one_line_per_hit(self):
        for flags in ((), ("--strict",)):
            with self.subTest(flags=" ".join(flags)):
                res = scan("tree", *flags, "--repo-dir", World.hit)
                rows = lines_of(res.stdout)
                for row in rows:
                    self.assertRegex(row, f"^{ROW_RE.pattern}$", "命中行的格式是 `类别 文件:行 规则序号`")
                self.assertEqual(sorted(rows), sorted(TREE_ROWS), "有命中时标准输出里要照旧有每一处的命中行" + shown(res))

    def test_tree_counts_prints_one_line_per_class(self):
        expected = Counter(row.split()[0] for row in TREE_ROWS)
        for flags in (("--counts",), ("--counts", "--strict")):
            with self.subTest("有命中", flags=" ".join(flags)):
                res = scan("tree", *flags, "--repo-dir", World.hit)
                counts = self.counts_of(res)
                self.assertEqual({cls: count for cls, count in counts.items() if count}, dict(expected),
                                 "命中的那几类条数不是 0，其余各类是 0" + shown(res))
                self.assertGreater(len(counts), len(expected), "没命中的类也要各占一行")
            with self.subTest("有命中，只查三类", flags=" ".join(flags)):
                res = scan("tree", *flags, "--classes", "account,machine,project", "--repo-dir", World.hit)
                self.assertEqual(self.counts_of(res), {"account": 1, "machine": 0, "project": 2}, shown(res))
            with self.subTest("干净", flags=" ".join(flags)):
                # tools/privacy_gate.py:77-78 的 report 模式靠「有没有不是 0 的条数」判断。
                res = scan("tree", *flags, "--repo-dir", World.clean)
                counts = self.counts_of(res)
                self.assertTrue(counts, "干净时也要每类一行" + shown(res))
                self.assertEqual(set(counts.values()), {0}, "干净时每一类的条数都是 0" + shown(res))

    def counts_of(self, res: subprocess.CompletedProcess) -> dict[str, int]:
        """`--counts` 的输出：每类一行 `类别 条数`，同一类不出现两次。"""
        counts: dict[str, int] = {}
        for row in lines_of(res.stdout):
            match = COUNT_RE.fullmatch(row)
            self.assertIsNotNone(match, f"`--counts` 的每一行是 `类别 条数`，这一行不是：{row}")
            self.assertNotIn(match[1], counts, f"{match[1]} 这一类出现了两行")
            counts[match[1]] = int(match[2])
        return counts


class InvariantTests(unittest.TestCase):
    """不变式第 3、4 条：只读，不改被扫的文件；只用标准库。"""

    @staticmethod
    def snapshot(repo: Path) -> tuple:
        files = {}
        for path in sorted(repo.rglob("*")):
            relative = path.relative_to(repo)
            if relative.parts[0] == ".git":
                continue
            info = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if stat.S_ISREG(info.st_mode) else ""
            files[relative.as_posix()] = (info.st_mode, info.st_mtime_ns, digest)
        return files, git(repo, "status", "--porcelain=v1"), git(repo, "rev-parse", "HEAD"), git(repo, "for-each-ref")

    def test_scans_leave_the_scanned_files_alone(self):
        before = self.snapshot(World.hit)
        self.assertEqual(before[1], "", "夹具不对：仓库一开始就有没提交的改动")
        runs = (
            ("tree", ("tree", "--repo-dir", World.hit), {}),
            ("tree --strict", ("tree", "--strict", "--repo-dir", World.hit), {}),
            ("tree --counts", ("tree", "--counts", "--repo-dir", World.hit), {}),
            ("commits", ("commits", "--repo-dir", World.hit, RANGE), {}),
            ("text", ("text",), {"stdin": World.hit_text, "cwd": World.hit}),
        )
        for command, args, how in runs:
            with self.subTest(command):
                res = scan(*args, **how)
                self.assertTrue(lines_of(res.stdout), f"`{command}` 没有报出命中，这一条就没查到东西" + shown(res))
                self.assertEqual(self.snapshot(World.hit), before, f"`{command}` 之后被扫的仓库变了")

    def test_only_standard_library(self):
        imported = set()
        for node in ast.walk(ast.parse(SCAN.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add("." * node.level + (node.module or "").split(".")[0])
        self.assertTrue(imported, "没读出任何导入，这一条就没查到东西")
        self.assertEqual(sorted(imported - set(sys.stdlib_module_names)), [], "扫描程序只许用标准库")


class UsageTextTests(unittest.TestCase):
    """要做的事第 3 条：文件头的用法说明和参数帮助同步成新规矩，不再说「带了 `--strict` 才退出 1」。"""

    def test_file_header_no_longer_ties_exit_1_to_strict(self):
        header = ast.get_docstring(ast.parse(SCAN.read_text(encoding="utf-8"))) or ""
        tree_lines = [line.strip() for line in header.splitlines() if line.strip().startswith("tree")]
        self.assertEqual(len(tree_lines), 1, "文件头的子命令说明里要有一行讲 `tree`")
        # 旧说法是这一行末尾单独的一小句「`--strict` 有命中退出 1」，意思是不带就不退出 1。
        self.assertNotRegex(tree_lines[0], r"[；;，,。]\s*`--strict` 有命中退出 1\s*$",
                            "文件头讲 `tree` 的那一行还是旧规矩：有命中退出 1 不再取决于 `--strict`")

    def test_strict_help_no_longer_ties_exit_1_to_strict(self):
        res = scan("tree", "--help")
        self.assertEqual(res.returncode, 0, shown(res))
        strict_lines = [line.strip() for line in res.stdout.splitlines() if line.strip().startswith("--strict")]
        self.assertEqual(len(strict_lines), 1, "`tree --help` 里要有 `--strict` 这一项的说明" + shown(res))
        # 旧说法整句就是「有命中退出 1」，意思是不带就不退出 1。
        self.assertNotRegex(strict_lines[0], r"^--strict\s+有命中退出 1$",
                            "`--strict` 的参数帮助还是旧规矩：有命中退出 1 不再取决于它")


# 照 skills/lead/scripts/gh_guard.py:278-287 的用法：导入模块，自己建 Scanner 和 Report，看 report.rows。
LIBRARY_USE = """\
import json, sys
sys.path.insert(0, sys.argv[1])
import privacy_scan
try:
    scanner = privacy_scan.Scanner(privacy_scan.CLASSES, privacy_scan.load_terms(), None)
except privacy_scan.Refuse:
    print("refused")
    raise SystemExit(0)
report = privacy_scan.Report(scanner)
report.add_text(sys.stdin.buffer.read().decode("utf-8"), "body")
print(json.dumps([list(row) for row in report.rows]))
"""


class SameRuleElsewhereTests(unittest.TestCase):
    """单子「同一规则的其他地方」列的每一处：改完以后，它们拿到的结论和现在一样。"""

    def test_commit_gate_blocks_on_hits_and_shows_the_lines(self):
        """tools/privacy_gate.py:37,66-67,77-84（docs/testing.md:73 讲的提交前检查）：真跑一次闸。"""
        for name, repo, code in (("有命中", World.hit, 1), ("干净", World.clean, 0)):
            with self.subTest(name):
                checkout = World.tmp / f"gate-{repo.name}"
                shutil.copytree(repo, checkout)
                # 闸跑的是检出里的那一份扫描程序。放进去不提交，所以不在被扫的文件里。
                (checkout / "skills" / "lead" / "scripts").mkdir(parents=True)
                shutil.copyfile(SCAN, checkout / "skills" / "lead" / "scripts" / SCAN.name)
                res = run_python(GATE, cwd=checkout)
                self.assertEqual(res.returncode, code, f"提交前的隐私闸，{name}，要退出 {code}" + shown(res))
                printed = set(lines_of(res.stdout + res.stderr))
                self.assertEqual(printed & TREE_ROWS, TREE_ROWS if code else frozenset(),
                                 "闸拦下时要把命中行原样转出来，干净时一行都没有" + shown(res))
                for value in VALUES:
                    self.assertNotIn(value, (res.stdout + res.stderr).lower(), "闸的输出里带了命中的值")

    def test_callers_get_the_verdict_they_rely_on(self):
        """每一处调用照它自己的写法跑一次：有命中退出 1，干净退出 0。"""
        callers = (
            ("tools/privacy_gate.py:66-67（block 模式）", ("tree", "--repo-dir", "{repo}", "--strict")),
            ("tools/privacy_gate.py:66-69（report 模式）", ("tree", "--repo-dir", "{repo}", "--strict", "--counts")),
            ("tools/export_fresh.py:134", ("tree", "--strict", "--counts", "--repo-dir", "{repo}")),
        )
        for where, argv in callers:
            for name, repo, code in (("有命中", World.hit, 1), ("干净", World.clean, 0)):
                with self.subTest(where, case=name):
                    res = scan(*(part.format(repo=repo) for part in argv))
                    self.assertEqual(res.returncode, code, f"{where}，{name}，要退出 {code}" + shown(res))
        # skills/lead/scripts/ticket-gate.py:1094（skills/lead/DISPATCH.md:205）：`text` 读标准输入，不给别的参数；
        # 它只认「退出 0 且没有类别」和「退出 1 且有类别」。
        for name, text, code, classes in (("有命中", World.hit_text, 1, ["account"]), ("干净", World.clean_text, 0, [])):
            with self.subTest("skills/lead/scripts/ticket-gate.py:1094", case=name):
                res = scan("text", stdin=text)
                found = list(dict.fromkeys(line.split()[0] for line in lines_of(res.stdout)))
                self.assertEqual((res.returncode, found), (code, classes), shown(res))

    def test_library_use_reads_rows_not_exit_codes(self):
        """skills/lead/scripts/gh_guard.py:278-287：导入模块自己判断，不走命令行入口，不看退出码。"""
        cases = (
            ("有命中", {"stdin": World.hit_text}, [["account", "body", 2, "L1"]]),
            ("干净", {"stdin": World.clean_text}, []),
            ("没有名单", {"stdin": World.hit_text, "terms": None}, "refused"),
        )
        for name, how, expected in cases:
            with self.subTest(name):
                res = run_python("-B", "-c", LIBRARY_USE, SCRIPTS, **how)
                self.assertEqual(res.returncode, 0, shown(res))
                answer = res.stdout.strip()
                self.assertEqual(answer if answer == "refused" else json.loads(answer), expected, shown(res))

    def test_corpus_check_computes_its_own_exit_code(self):
        """skills/lead/scripts/privacy_corpus.py:32-33：把扫描程序当工具库用，退出码是它自己算的。"""
        rows = World.rows
        cases = (
            ("仓库里有摘录里的一句", (rows[0], rows[9]), 1, ["corpus notes/watering.txt:1"]),
            ("仓库里没有摘录里的话", (rows[8], rows[9]), 0, []),
        )
        for number, (name, said, code, found) in enumerate(cases, 1):
            with self.subTest(name):
                extract = World.tmp / f"extract-{number}.jsonl"
                extract.write_text("".join(
                    json.dumps({"kind": "message", "at": f"2026-11-0{day}", "text": text}, ensure_ascii=False) + "\n"
                    for day, text in enumerate(said, 1)), encoding="utf-8")
                extract.chmod(0o600)
                res = run_python(CORPUS, "check", "--against", extract, "--repo-dir", World.clean, terms=None)
                self.assertEqual(res.returncode, code, f"原话比对，{name}，要退出 {code}" + shown(res))
                printed = [line for line in lines_of(res.stdout) if line.startswith("corpus ")]
                self.assertEqual(printed, found, shown(res))

    def test_names_fingerprint_is_untouched(self):
        """docs/testing.md:93 的另一种用法：只打印各类条数和整份名单的 sha256，退出 0。"""
        res = scan("names", "--fingerprint")
        self.assertEqual(res.returncode, 0, shown(res))
        self.assertEqual(dict(line.split() for line in lines_of(res.stdout)), {
            "account": "1", "machine": "1", "project": "2", "allow": "0",
            "sha256": hashlib.sha256(TERMS_JSON.encode("utf-8")).hexdigest(),
        }, shown(res))



# ====================================================================================================
# issue #13：通用规则补五处漏扫，去一处误报。
#
# 被测的还是命令行入口（`python3 -I`），不打桩。下面的名字、主机、域名都是编出来的，而且在运行时才拼成整串：
# 用户目录、带主机的地址、名字加井号加数字、内网后缀的主机名，都不在本文件里连着出现，扫描程序扫这个文件
# 本身时不会命中。名单用上面那份编出来的（PRIVACY_TERMS），或者带 `--rules-only`。
# ====================================================================================================


def glue(*parts: str) -> str:
    """把几段拼成一个编出来的值。"""
    return "".join(parts)


def host(*labels: str) -> str:
    return ".".join(labels)


def at(local: str, domain: str) -> str:
    return glue(local, "@", domain)


def ref(name: str, number: object) -> str:
    """别的仓库的单号写法：名字、井号、数字。"""
    return glue(name, "#", str(number))


LOGIN = glue("quor", "nel")  # 用户目录名，也当邮箱 @ 前面的那一段
HOME_DIR = glue("/", "home", "/", LOGIN)
USERS_DIR = glue("/", "Users", "/", LOGIN)
REPO = glue("brindle", "wick")  # 别的仓库的名字
ORG = glue("oskerry", "-", "labs")  # 别的组织
ORG_REPO = glue(ORG, "/", REPO)
OTHER_ORG = glue("tamsi", "vale")
BOX = glue("cor", "vane")  # 内网里的一台机器
COMPANY = host(ORG, "net")  # 公司域名
CODE_HOST = host("git", ORG, "net")  # 私有的代码主机
LISTED = glue("pellow", "mere")  # 示例文件里列的光名字
LISTED_PAIR = glue("dun", "marrow", "/", "fen", "whistle")  # 示例文件里整条列出的「组织/名字」
LISTED_PAIR_NAME = LISTED_PAIR.partition("/")[2]
COMMENTED = glue("yarrow", "fen")  # 只写在示例文件的注释里
LISTED_BOX = glue("ebb", "wick")  # 示例文件里列的主机
PRIVATE_IP = host("10", "20", "30", "40")
LISTED_IP = host("10", "9", "8", "7")
# 任何输出里都不许出现的值。
NEW_VALUES = (LOGIN, REPO, glue("osk", "erry"), OTHER_ORG, BOX)

EXAMPLES_PATH = "config/privacy-examples.txt"
REAL_EXAMPLES = REPO_ROOT / "config" / "privacy-examples.txt"
# 工单点名的 21 个内置通用词：不带组织时不报，不分大小写。
COMMON_WORDS = ("pr", "mr", "issue", "issues", "pull", "gh", "pkcs", "fix", "fixes", "fixed", "close", "closes",
                "closed", "resolve", "resolves", "resolved", "bug", "ticket", "task", "step", "item")
# 带实例的单元名的七种后缀；`target` 是真实的顶级域名，不在里面。
UNIT_KINDS = ("service", "socket", "timer", "mount", "path", "slice", "scope")
# 工单给了规则序号的只有 `project` 和 `machine`；`email`、`path` 的新写法只比类别。
LOOSE_CLASSES = ("email", "path")
STDIN_ROW_RE = re.compile(r"([a-z]+) stdin:(\d+) (\S+)")


class Line(NamedTuple):
    """`text` 的一行输入和它该报的东西。want 的每一项是 `类别` 或 `类别 规则序号`；空着就是这一行不许报。"""

    name: str
    text: str
    want: tuple[str, ...] = ()


def found_by_line(case: unittest.TestCase, res: subprocess.CompletedProcess) -> dict[int, set[tuple[str, str]]]:
    """`text` 的输出按行号归好：行号对（类别，规则序号）。扫描没给出结论、输出格式不对都算失败。"""
    case.assertIn(res.returncode, (0, 1), "扫描没给出结论" + shown(res))
    found: dict[int, set[tuple[str, str]]] = {}
    for row in lines_of(res.stdout):
        match = STDIN_ROW_RE.fullmatch(row)
        case.assertIsNotNone(match, f"`text` 的命中行是 `类别 stdin:行 规则序号`，这一行不是：{row}")
        found.setdefault(int(match[2]), set()).add((match[1], match[3]))
    case.assertEqual(res.returncode, 1 if found else 0, "退出码只看有没有命中" + shown(res))
    return found


def as_wanted(rows: Iterable[tuple[str, str]], want: tuple[str, ...]) -> list[str]:
    """把报出来的（类别，规则序号）写成 want 的写法：want 里只写了类别的那几类不比规则序号。"""
    return sorted({cls if cls in want else f"{cls} {rule}" for cls, rule in rows})


def check_lines(case: unittest.TestCase, table: Iterable[Line], *args: object, **how) -> None:
    """表里每一条各占一行，一次喂给 `text`，再逐行比报出来的东西。每一行都是单独的一例。"""
    table = tuple(table)
    case.assertFalse([line.name for line in table if "\n" in line.text], "夹具不对：一例只能占一行")
    res = scan("text", *args, stdin="".join(f"{line.text}\n" for line in table), **how)
    found = found_by_line(case, res)
    case.assertLessEqual(max(found, default=0), len(table), "报了一个不存在的行号" + shown(res))
    for number, line in enumerate(table, 1):
        with case.subTest(line.name, text=line.text):
            verdict = "该报 " + "、".join(line.want) if line.want else "不该报"
            case.assertEqual(as_wanted(found.get(number, ()), line.want), sorted(line.want), f"{line.name}：{verdict}")


def normal(case: unittest.TestCase, rows: Iterable[str]) -> set[str]:
    """命中行去掉会变的部分再比：提交号写成 <提交>，没定规则序号的两类去掉序号。先验每一行的格式。"""
    out = set()
    for row in rows:
        case.assertRegex(row, f"^{ROW_RE.pattern}$", "命中行的格式是 `类别 文件:行 规则序号`")
        cls, where, rule = row.split(" ")
        where = re.sub(r"^[0-9a-f]{12}/", "<提交>/", where)
        out.add(f"{cls} {where}" if cls in LOOSE_CLASSES else f"{cls} {where} {rule}")
    return out


def assert_no_new_values(case: unittest.TestCase, res: subprocess.CompletedProcess, where: str) -> None:
    printed = (res.stdout + res.stderr).lower()
    for value in NEW_VALUES:
        case.assertNotIn(value.lower(), printed, f"{where} 的输出里带了命中的值")


_BUILT: dict[tuple[Path, str], Path] = {}


def once(name: str, build: Callable[[], Path]) -> Path:
    """用到才建、这一次运行只建一次的夹具仓库。"""
    key = (World.tmp, name)
    if key not in _BUILT:
        _BUILT[key] = build()
    return _BUILT[key]


def write_lines(repo: Path, files: dict[str, list[str]]) -> None:
    for relative, lines in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def fresh_checkout() -> Path:
    """只有新规则才查全的仓库：第二个提交的说明、作者邮箱、新增的行里各有新规则该报的东西。"""
    def build() -> Path:
        rows = World.rows
        repo = new_repo("fresh", (("start the shed notes", {"notes/tools.txt": rows[10:12]}),))
        write_lines(repo, {
            # 第一行就在文件的最开头：紧贴选项的用户路径前面什么都没有。
            "compile_flags.txt": [f"-I{HOME_DIR}/proj/include", f"-L{USERS_DIR}/lib"],
            "notes/remotes.txt": [f"origin  {at('git', CODE_HOST)}:team/repo.git (fetch)", rows[1],
                                  f"From: nightly builds <{at('noreply', COMPANY)}>"],
            "notes/hosts.txt": [f"wiki: http://{host(BOX, 'corp')}/x", rows[2], f"tracked in {ref(ORG_REPO, 45)}"],
        })
        git(repo, "add", "-A")
        git(repo, "-c", f"user.email={at('noreply', COMPANY)}", "commit", "-q", "-m",
            f"sync the shed notes with {ref(REPO, 123)}")
        return repo
    return once("fresh", build)


# fresh_checkout() 里 `tree` 该打印的行（已经过 normal()）。
FRESH_TREE = frozenset({
    "path compile_flags.txt:1",
    "path compile_flags.txt:2",
    "email notes/remotes.txt:1",
    "email notes/remotes.txt:3",
    "machine notes/hosts.txt:1 4",
    "project notes/hosts.txt:3 1",
})
# 同一个仓库里 `commits HEAD~1..HEAD` 该打印的行：上面每一行前面多一段提交号，再加说明和两个邮箱。
FRESH_COMMITS = frozenset({re.sub(r"^(\S+) ", r"\1 <提交>/", row) for row in FRESH_TREE} | {
    "project <提交>/message:1 1",
    "email <提交>/author:1",
    "email <提交>/committer:1",
})


def named_checkout() -> Path:
    """命中只在文件名里的仓库：两个文件名是别的仓库的单号写法，一个是内网后缀的主机名。文件内容都干净。"""
    def build() -> Path:
        rows = World.rows
        return new_repo("named", (("add the named files", {
            f"{ref(REPO, 123)}.md": rows[3:5],
            f"{ref(ORG_REPO, 45)}.txt": rows[0:2],
            f"inventory/{host(BOX, 'lan')}": rows[1:3],
        }),))
    return once("named", build)


def examples_checkout() -> Path:
    """带示例文件的检出。示例文件开头是注释，后面一行一个；光名字故意写成首字母大写。"""
    def build() -> Path:
        return new_repo("examples", (("add the examples file", {
            EXAMPLES_PATH: [
                "# 测试用的示例文件：下面的名字都是编出来的。",
                f"# {COMMENTED}",
                LISTED.capitalize(),
                LISTED_PAIR,
                host(LISTED_BOX, "lan"),
                host(LISTED_BOX, "internal"),
                LISTED_IP,
            ],
            "notes/tools.txt": World.rows[10:12],
        }),))
    return once("examples", build)


def units_checkout() -> Path:
    """放单元文件的仓库：文件名和文件内容里都有带实例的单元名。"""
    def build() -> Path:
        tunnel, nightly = at("getty", host("tty1", "service")), at("backup", host("nightly", "timer"))
        return new_repo("units", (("add the unit files", {
            f"units/{tunnel}": ["[Unit]", "Description=console for the shed"],
            f"units/{nightly}": ["[Timer]", "OnCalendar=daily"],
            "notes/units.txt": [f"systemctl enable --now {tunnel}", f"systemctl list-timers {nightly}"],
        }),))
    return once("units", build)


class OptionGluedUserPathTests(unittest.TestCase):
    """要做的事第 1 条、验收「用户路径」：紧贴选项的用户路径，选项的连字符在文字最开头、或者它前面不是字母、
    数字、下划线、连字符时都报 `path`；前面是字母或数字的照旧不报。"""

    def test_reported_after_any_character_that_cannot_be_part_of_a_name(self):
        table = (
            Line("逗号后面", f"gcc,-I{HOME_DIR}/x", ("path",)),
            Line("括号后面", f"(-L{USERS_DIR}/lib)", ("path",)),
            Line("冒号后面", f"flags:-I{HOME_DIR}", ("path",)),
            Line("反引号后面", f"`-I{HOME_DIR}/include`", ("path",)),
            Line("方括号后面", f"[-L{USERS_DIR}/lib]", ("path",)),
            Line("分号后面", f"make;-I{HOME_DIR}/x", ("path",)),
            Line("空白后面（现有行为）", f"cc -I{HOME_DIR}/x", ("path",)),
            Line("制表符后面（现有行为）", f"cc\t-I{HOME_DIR}/x", ("path",)),
            Line("一行的开头，前面是换行（现有行为）", f"-I{HOME_DIR}/x", ("path",)),
            Line("双引号后面（现有行为）", f'"-I{HOME_DIR}/x"', ("path",)),
            Line("单引号后面（现有行为）", f"'-L{USERS_DIR}/lib'", ("path",)),
            Line("等号后面（现有行为）", f"CFLAGS=-I{HOME_DIR}/include", ("path",)),
            Line("不带选项的用户路径（现有行为）", f"cd {HOME_DIR}/x", ("path",)),
            Line("连字符前面是字母：仓库里的相对路径", f"x-y{HOME_DIR}/index"),
            Line("连字符前面是数字", f"r2-d{HOME_DIR}/index"),
            Line("连字符前面是下划线", f"cc_-I{HOME_DIR}/x"),
            Line("连字符前面还是连字符", f"cc--I{HOME_DIR}/x"),
            Line("仓库里的相对路径", f"src{HOME_DIR}"),
            Line("目录名是放行的 runner", "gcc,-I/home/runner/x"),
            Line("目录名是放行的 user", "(-L/Users/user/lib)"),
            Line("目录名是放行的 runner，空白后面（现有行为）", "cc -I/home/runner/x"),
        )
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)

    def test_reported_at_the_very_start_of_the_text(self):
        cases = (
            ("文字最开头的 -I", f"-I{HOME_DIR}/x\n", ["path"]),
            ("文字最开头的 -L，后面没有换行", f"-L{USERS_DIR}/lib", ["path"]),
            ("文字最开头，目录名是放行的 runner", "-I/home/runner/x\n", []),
        )
        for name, text, want in cases:
            for flags in ((), ("--rules-only",)):
                with self.subTest(name, flags=" ".join(flags)):
                    found = found_by_line(self, scan("text", *flags, stdin=text))
                    self.assertEqual(sorted({cls for cls, _rule in found.get(1, ())}), want, name)
                    self.assertEqual(sorted(set(found) - {1}), [], "只有第 1 行有东西")
        # 文件的第一行也是「文字最开头」：compile_flags.txt 每行一个选项。
        res = scan("tree", "--rules-only", "--repo-dir", fresh_checkout(), "compile_flags.txt")
        self.assertEqual(normal(self, lines_of(res.stdout)), {"path compile_flags.txt:1", "path compile_flags.txt:2"},
                         "文件第 1 行开头的选项也要报" + shown(res))
        assert_no_new_values(self, res, "`tree`")


class GitAndNoreplyAddressTests(unittest.TestCase):
    """要做的事第 2、3 条、验收「`git@` 和 `noreply@`」：这两种地址只对点了名的主机和域名放行，别的报 `email`。"""

    def test_git_at_host_passes_only_for_public_code_hosts(self):
        public = ("github.com", "ssh.github.com", "gist.github.com", "gitlab.com", "bitbucket.org", "codeberg.org")
        table = [Line(f"公共代码托管站 {name}", f"{at('git', name)}:a/b.git") for name in public]
        table += [
            Line("公共代码托管站，ssh:// 写法", f"ssh://{at('git', 'github.com')}/a/b.git"),
            Line("现有的示例域名", f"{at('git', 'git.example.com')}:team/repo.git"),
            Line("私有的代码主机", f"{at('git', CODE_HOST)}:team/repo.git", ("email",)),
            Line("私有的代码主机，ssh:// 写法", f"ssh://{at('git', CODE_HOST)}/team/repo.git", ("email",)),
            Line("名字以 github.com 结尾、但不是它的子域", f"{at('git', glue(BOX, 'github.com'))}:a/b.git", ("email",)),
            Line("把 github.com 当前缀的别的域名", f"{at('git', host('github.com', COMPANY))}:a/b.git", ("email",)),
            Line("gitlab.com 的子域没点名", f"{at('git', host(BOX, 'gitlab.com'))}:a/b.git", ("email",)),
            Line("只对 noreply 放行的域名", f"{at('git', 'anthropic.com')}:a/b.git", ("email",)),
            Line("@ 前面不是 git（现有行为）", at(LOGIN, "github.com"), ("email",)),
        ]
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)

    def test_noreply_at_domain_passes_only_for_the_named_domains(self):
        table = (
            Line("GitHub", f"Co-authored-by: bot <{at('noreply', 'github.com')}>"),
            Line("Anthropic", f"Co-Authored-By: Claude <{at('noreply', 'anthropic.com')}>"),
            Line("GitHub 给的隐藏邮箱", at(f"12345+{LOGIN}", "users.noreply.github.com")),
            Line("现有的示例域名", at("noreply", "example.com")),
            Line("公司域名", at("noreply", COMPANY), ("email",)),
            Line("公司域名，写在尖括号里", f"From: nightly builds <{at('noreply', COMPANY)}>", ("email",)),
            Line("放行域名的子域没点名", at("noreply", host(BOX, "anthropic.com")), ("email",)),
            Line("名字以 github.com 结尾、但不是它", at("noreply", glue(BOX, "github.com")), ("email",)),
            Line("把 github.com 当前缀的别的域名", at("noreply", host("github.com", COMPANY)), ("email",)),
            Line("只对 git 放行的域名", at("noreply", "gitlab.com"), ("email",)),
            Line("@ 前面只是像 noreply（现有行为）", at("no-reply", COMPANY), ("email",)),
        )
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)


class UnitNameTests(unittest.TestCase):
    """要做的事第 6 条、验收「systemd 的单元名」：带实例的单元名不当邮箱；真实的顶级域名照旧当邮箱。"""

    def test_unit_names_with_an_instance_are_not_emails(self):
        table = [
            Line("终端登录的服务，带 tty1 实例", f"systemctl restart {at('getty', host('tty1', 'service'))}"),
            Line("定时器", f"systemctl list-timers {at('backup', host('nightly', 'timer'))}"),
        ]
        table += [Line(f"后缀 {kind}", f"After={at('shed-sync', host('east', kind))}") for kind in UNIT_KINDS]
        table += [
            Line("真实的邮箱照旧报", at(LOGIN, host(glue("osk", "erry"), "com")), ("email",)),
            Line("target 是真实的顶级域名，照旧报", at(LOGIN, host(BOX, "target")), ("email",)),
            Line("services 是另一个后缀，照旧报", at(LOGIN, host(BOX, "services")), ("email",)),
            Line("单元后缀夹在真实域名中间，照旧报", at(LOGIN, host(BOX, "service", COMPANY)), ("email",)),
        ]
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)

    def test_unit_files_in_a_repo_scan_clean(self):
        repo = units_checkout()
        for command, args in (("tree", ("tree", "--rules-only", "--repo-dir", repo)),
                              ("commits", ("commits", "--rules-only", "--repo-dir", repo, "HEAD"))):
            with self.subTest(command):
                res = scan(*args)
                self.assertEqual((res.returncode, lines_of(res.stdout)), (0, []),
                                 f"`{command}`：单元文件的文件名和内容里的单元名都不该报" + shown(res))


class OtherRepoRefTests(unittest.TestCase):
    """要做的事第 4 条、验收「别的仓库的单号写法」：新的通用规则，类别 `project`，规则序号 `1`。"""

    # 该报的写法。每一条不报的测试都拿第一条当对照：对照报了，才说明规则在跑。
    CONTROL = Line("对照：别的仓库的单号", ref(REPO, 123), ("project 1",))
    REPORTED = (
        CONTROL,
        Line("带组织", ref(ORG_REPO, 45), ("project 1",)),
        Line("带组织，名字里有点", ref(f"{ORG_REPO}.js", 12), ("project 1",)),
        Line("名字里有点", ref(f"{REPO}.io", 12), ("project 1",)),
        Line("名字只有两个字符", ref(glue("q", "x"), 1), ("project 1",)),
        Line("名字里有下划线和数字", ref(glue("brindle", "_", "wick2"), 9), ("project 1",)),
        Line("写在句子里", f"已开 {ref(REPO, 12)} ← 「等回音」", ("project 1",)),
        Line("写在括号里", f"（见 {ref(ORG_REPO, 7)}）", ("project 1",)),
        Line("数字后面是句号", f"see {ref(REPO, 12)}.", ("project 1",)),
        Line("名字前面紧挨着汉字", f"见{ref(REPO, 12)}", ("project 1",)),
    )

    def test_refs_to_other_repos_are_reported_as_project_rule_1(self):
        table = self.REPORTED + (
            Line("名单里的词照旧按名单的序号报", tagged(World.rows[6], PROJECT), ("project L1",)),
        )
        check_lines(self, table)

    def test_rules_only_still_runs_the_generic_project_rule(self):
        table = self.REPORTED + (
            Line("名单里的词：`--rules-only` 不查名单", tagged(World.rows[6], PROJECT)),
        )
        check_lines(self, table, "--rules-only")
        with self.subTest("没有名单也照跑"):
            check_lines(self, table, "--rules-only", terms=None)
        text = f"{self.CONTROL.text}\n"
        with self.subTest("只查 project 这一类"):
            res = scan("text", "--rules-only", "--classes", "project", stdin=text)
            self.assertEqual((res.returncode, lines_of(res.stdout)), (1, ["project stdin:1 1"]), shown(res))
        with self.subTest("只打印条数"):
            res = scan("text", "--rules-only", "--counts", stdin=text)
            self.assertEqual(res.returncode, 1, shown(res))
            self.assertIn("project 1", lines_of(res.stdout), "`--rules-only --counts` 里要有 project 这一类的条数" + shown(res))
        with self.subTest("只查 account：这一类只有名单规则，照旧没有规则可跑"):
            res = scan("text", "--rules-only", "--classes", "account", stdin=text)
            self.assertEqual(res.returncode, 2, shown(res))

    def test_bare_numbers_and_common_words_are_not_refs(self):
        table = [
            self.CONTROL,
            Line("只有井号加数字", "见 #12"),
            Line("括号里的井号加数字", "合入了 (#10)"),
            Line("PR", "PR#4"),
            Line("issue", "issue#7"),
            Line("Fixes", "Fixes#12"),
            Line("step", "step#2"),
            Line("bug", "bug#12"),
            Line("密钥格式的名字", "RSA PKCS#8 and PKCS#1"),
            Line("井号后面没有数字", "C# 写的"),
            Line("名字只有一个字符", "a#1"),
            Line("颜色", "color: #ff0012"),
            Line("井号后面不是数字", "item#name"),
            Line("井号后面是带字母的行号锚点", "src/app.py#L12"),
            Line("数字后面紧跟字母", ref(REPO, "12abc")),
        ]
        for word in COMMON_WORDS:
            table += [Line(f"内置通用词 {form}", f"{form}#5") for form in (word, word.upper(), word.capitalize())]
        table += [
            Line("通用词只认整词：加长了的不是通用词", ref(glue("step", "wise"), 2), ("project 1",)),
            Line("通用词只认整词：别的缺陷库的名字", ref(glue("bug", "zilla"), 12), ("project 1",)),
        ]
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)

    def test_common_words_behind_an_org_are_reported(self):
        table = [Line("内置通用词前面带了组织", ref(f"{ORG}/issues", 3), ("project 1",))]
        table += [Line(f"内置通用词 {word} 前面带了组织", ref(f"{ORG}/{word}", 3), ("project 1",)) for word in COMMON_WORDS]
        table += [Line("对照：不带组织的不报", "issues#3")]
        check_lines(self, table, "--rules-only")

    def test_han_right_before_the_number_is_not_a_ref(self):
        check_lines(self, (
            self.CONTROL,
            Line("汉字紧挨着井号", "见#12"),
            Line("汉字紧挨着井号，一行两处", "修了#6和#10"),
            Line("汉字后面是 ASCII 名字：名字照旧算", f"修了{ref(REPO, 6)}和#10", ("project 1",)),
        ), "--rules-only")

    def test_urls_are_not_refs_but_a_one_slash_path_is(self):
        check_lines(self, (
            self.CONTROL,
            Line("网址，路径里两个斜杠", "https://docs.example.com/team/repo#12"),
            Line("不带协议的网址，三个斜杠", "docs.example.com/a/b/c#12"),
            Line("网址，紧跟在 :// 的主机后面只有一个斜杠", "https://docs.example.com/page#3"),
            Line("相对路径，两个斜杠", "src/docs/guide.md#12"),
            Line("一个斜杠的相对路径加数字锚点", ref("docs/guide.md", 12), ("project 1",)),
        ), "--rules-only")

    def test_examples_file_lets_through_exactly_what_it_lists(self):
        checkout = examples_checkout()
        table = (
            self.CONTROL,
            Line("列了光名字：不带组织的写法不报", ref(LISTED, 123)),
            Line("列了光名字：大小写不同也不报", ref(LISTED.upper(), 7)),
            Line("列了光名字：前面带了组织照报", ref(f"{ORG}/{LISTED}", 3), ("project 1",)),
            Line("列了整条「组织/名字」：这个写法不报", ref(LISTED_PAIR, 8)),
            Line("列了整条「组织/名字」：大小写不同也不报", ref(LISTED_PAIR.upper(), 8)),
            Line("同名但别的组织的照报", ref(f"{OTHER_ORG}/{LISTED_PAIR_NAME}", 8), ("project 1",)),
            Line("更长的名字不是列出的那个名字", ref(f"{LISTED}-fork", 5), ("project 1",)),
            Line("只写在注释里的名字照报", ref(COMMENTED, 5), ("project 1",)),
            Line("内置通用词照旧放行", "PR#4"),
            Line("内置通用词前面带了组织照报", ref(f"{ORG}/issues", 3), ("project 1",)),
        )
        runs = (
            ("在检出里跑", (), {"cwd": checkout}),
            ("用 --repo-dir 指到检出", ("--repo-dir", checkout), {}),
            ("--rules-only", ("--rules-only",), {"cwd": checkout}),
        )
        for name, args, how in runs:
            with self.subTest(name):
                check_lines(self, table, *args, **how)

    def test_text_outside_a_checkout_knows_only_the_builtin_words(self):
        examples_checkout()  # 示例文件在别处的检出里：这一次不在检出里跑，读不到它
        table = (
            self.CONTROL,
            Line("内置通用词照旧放行", "PR#4 issue#7 Fixes#12 PKCS#8"),
            Line("别处的示例文件里列的名字，这里照报", ref(LISTED, 123), ("project 1",)),
            Line("别处整条列出的「组织/名字」，这里照报", ref(LISTED_PAIR, 8), ("project 1",)),
        )
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)

    def test_a_ref_in_a_file_name_is_masked_up_to_the_hash(self):
        """命中的范围是井号前面那一段（带组织时连组织一起），所以文件名里那一段整个打成 `***`。"""
        repo = named_checkout()
        runs = (
            ("tree", ("tree", "--rules-only", "--repo-dir", repo), ""),
            ("commits", ("commits", "--rules-only", "--repo-dir", repo, "HEAD"), "<提交>/"),
        )
        for command, args, prefix in runs:
            with self.subTest(command):
                res = scan(*args)
                rows = normal(self, lines_of(res.stdout))
                self.assertEqual({row for row in rows if row.startswith("project ")},
                                 {f"project {prefix}***#123.md:0 1", f"project {prefix}***#45.txt:0 1"},
                                 f"`{command}`：文件名里的命中打成 ***，行号写 0" + shown(res))
                self.assertEqual(res.returncode, 1, shown(res))
                assert_no_new_values(self, res, f"`{command}`")


class InternalHostTests(unittest.TestCase):
    """要做的事第 5 条、验收「内网后缀的主机名」：新的 `machine` 通用规则，规则序号 `4`。"""

    CONTROL = Line("对照：内网后缀的主机名", f"http://{host(BOX, 'corp')}/x", ("machine 4",))

    def test_hosts_with_an_internal_suffix_are_reported_as_machine_rule_4(self):
        table = (
            self.CONTROL,
            Line("光主机名", host(BOX, "lan"), ("machine 4",)),
            Line("多一级", host("db", BOX, "intranet"), ("machine 4",)),
            Line("两段的后缀", host(BOX, "home", "arpa"), ("machine 4",)),
            Line("localdomain", host(BOX, "localdomain"), ("machine 4",)),
            Line("带端口，写在句子里", f"部署在 {host(BOX, 'lan')}:8080 上", ("machine 4",)),
            Line("两边紧挨着汉字", f"登到{host(BOX, 'lan')}上再看", ("machine 4",)),
            Line("后缀只是更长的词的开头：语料", "from nltk.corpus import words"),
            Line("后缀只是更长的词的开头：语言", "i18n.lang"),
            Line("只写后缀，前面没有名字", "后缀 .lan、.corp、.home.arpa 都算内网"),
            Line("公开的示例域名", "foo.example.com"),
        )
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)

    def test_local_and_internal_count_only_right_after_a_scheme(self):
        table = (
            self.CONTROL,
            Line("local，紧跟在 :// 后面", f"http://{host(BOX, 'local')}/", ("machine 4",)),
            Line("internal，紧跟在 :// 后面，带端口", f"https://{host(BOX, 'internal')}:8443/x", ("machine 4",)),
            Line("internal，多一级", f"http://{host('api', BOX, 'internal')}/v1", ("machine 4",)),
            Line("local，前面没有 ://", f"ping {host(BOX, 'local')}"),
            Line("internal，前面没有 ://", f"连 {host(BOX, 'internal')} 的库"),
            Line("代码：线程局部变量", "state = threading.local()"),
            Line("代码：本机的设置文件", "settings.local.json"),
            Line("代码：本机的环境文件", ".env.local"),
            Line("代码：内置模块的写法", "at node:internal/modules/cjs/loader"),
            Line("代码：装饰器", "@pytest.mark.internal"),
            Line("现有放行的示例域名", "http://test.local/"),
            Line("公共的固定名字 host", "http://host.docker.internal:3000"),
            Line("公共的固定名字 gateway", "http://gateway.docker.internal:8080/health"),
            Line("公开的示例域名", "foo.example.com"),
        )
        for flags in ((), ("--rules-only",)):
            with self.subTest(flags=" ".join(flags)):
                check_lines(self, table, *flags)
        # `<用户>@<名>.internal` 现在就报 email，照旧；不要求这条新规则再报一次 machine。
        found = found_by_line(self, scan("text", stdin=f"ssh {at(LOGIN, host(BOX, 'internal'))}\n"))
        classes = {cls for cls, _rule in found.get(1, ())}
        self.assertIn("email", classes, "带用户的内网主机照旧报 email")
        self.assertLessEqual(classes, {"email", "machine"})

    def test_examples_file_lets_listed_hosts_through(self):
        checkout = examples_checkout()
        table = (
            self.CONTROL,
            Line("示例文件里列的主机", f"挂在 {host(LISTED_BOX, 'lan')} 上"),
            Line("示例文件里列的主机，紧跟在 :// 后面", f"http://{host(LISTED_BOX, 'internal')}/"),
            Line("没列的主机照报", f"http://{host(BOX, 'internal')}/", ("machine 4",)),
            Line("示例文件里列的私网地址（现有行为）", f"连 {LISTED_IP} 的端口"),
            Line("没列的私网地址照报（现有行为）", f"连 {PRIVATE_IP} 的端口", ("machine 1",)),
        )
        for name, args, how in (("在检出里跑", (), {"cwd": checkout}),
                                ("--rules-only，用 --repo-dir 指到检出", ("--rules-only", "--repo-dir", checkout), {})):
            with self.subTest(name):
                check_lines(self, table, *args, **how)
        with self.subTest("不在检出里跑：没有示例文件，列过的也照报"):
            check_lines(self, (self.CONTROL, Line("别处列的主机", host(LISTED_BOX, "lan"), ("machine 4",))))


class NewRuleOutputTests(unittest.TestCase):
    """验收「整体」第 2、3 条和不变式第 2 条：新规则命中时输出行还是 `类别 文件:行 规则序号`，任何输出都不带命中的值；
    退出码的规矩不变。"""

    def test_tree_rows_keep_the_shape_and_hide_the_values(self):
        repo = fresh_checkout()
        for name, flags in (("带名单", ()), ("--rules-only", ("--rules-only",)), ("--strict", ("--strict",))):
            with self.subTest(name):
                res = scan("tree", *flags, "--repo-dir", repo)
                self.assertEqual(normal(self, lines_of(res.stdout)), FRESH_TREE, shown(res))
                self.assertEqual(res.returncode, 1, shown(res))
                assert_no_new_values(self, res, "`tree`")

    def test_commits_rows_cover_message_emails_and_added_lines(self):
        repo = fresh_checkout()
        for name, flags in (("带名单", ()), ("--rules-only", ("--rules-only",))):
            with self.subTest(name):
                res = scan("commits", *flags, "--repo-dir", repo, RANGE)
                self.assertEqual(normal(self, lines_of(res.stdout)), FRESH_COMMITS, shown(res))
                self.assertEqual(res.returncode, 1, shown(res))
                assert_no_new_values(self, res, "`commits`")
        with self.subTest("干净的一段提交照旧退出 0"):
            res = scan("commits", "--rules-only", "--repo-dir", World.clean, RANGE)
            self.assertEqual((res.returncode, lines_of(res.stdout)), (0, []), shown(res))

    def test_exit_codes_stay_0_1_2(self):
        hit = "".join(f"{line}\n" for line in (ref(REPO, 123), f"http://{host(BOX, 'corp')}/x"))
        cases = (
            ("新规则有命中，带名单", ("text",), {"stdin": hit}, 1),
            ("新规则有命中，`--rules-only`", ("text", "--rules-only"), {"stdin": hit}, 1),
            ("新规则有命中，只打印条数", ("text", "--rules-only", "--counts"), {"stdin": hit}, 1),
            ("干净，`--rules-only`", ("text", "--rules-only"), {"stdin": World.clean_text}, 0),
            ("干净的仓库，`--rules-only`", ("tree", "--rules-only", "--repo-dir", World.clean), {}, 0),
            ("没有名单、也没带 `--rules-only`", ("text",), {"stdin": hit, "terms": None}, 2),
            ("不认识的类别", ("text", "--rules-only", "--classes", "project,weather"), {"stdin": hit}, 2),
        )
        for name, args, how, code in cases:
            with self.subTest(name):
                res = scan(*args, **how)
                self.assertEqual(res.returncode, code, f"{name}，要退出 {code}" + shown(res))
                assert_no_new_values(self, res, name)


class ExistingRulesTests(unittest.TestCase):
    """不变式第 1 条：现有规则一条不放松，现在会报的改完还报；唯一的例外是带实例的单元名。"""

    def test_existing_rules_still_report_and_only_unit_names_are_let_go(self):
        quote = glue("Own", "er", " 说", "「先把东边那块地翻一遍」")
        table = [
            Line("邮箱", f"发给 {at(LOGIN, COMPANY)}", ("email",)),
            Line("用户目录", f"cd {HOME_DIR}/work", ("path",)),
            Line("挂进来的另一个系统的用户目录", f"/mnt/c{USERS_DIR}/work", ("path",)),
            Line("数据盘上的用户目录", f"/Volumes/Data{USERS_DIR}", ("path",)),
            Line("写成目录名的用户目录", f"-home-{LOGIN}-proj", ("path",)),
            Line("转义过的用户目录", f"%2Fhome%2F{LOGIN}", ("path",)),
            Line("私网地址", f"连 {PRIVATE_IP} 的端口", ("machine 1",)),
            Line("本地 IPv6 地址", glue("fd", "12:3456:789a::1"), ("machine 2",)),
            Line("组网域名", host(BOX, "tail1234", "ts", "net"), ("machine 3",)),
            Line("引了交办人的原话", quote, ("speech",)),
            Line("题号", glue("Q", "-", "RIVER7"), ("qid",)),
            Line("名单里的词", tagged(World.rows[6], ACCOUNT), ("account L1",)),
            Line("现有的放行：倍率图的文件名", "icon@2x.png"),
            Line("现有的放行：示例域名的邮箱", "lead-test@example.invalid 和 user@example.com"),
            Line("现有的放行：目录名 runner", "/home/runner/work"),
            Line("现有的放行：公网地址", "8.8.8.8"),
            Line("现有的放行：示例题号", "Q-DEMO-1"),
        ]
        table += [Line(f"唯一的例外：带实例的单元名（{kind}）", at("shed-sync", host("east", kind))) for kind in UNIT_KINDS]
        check_lines(self, table)

    def test_quoted_words_in_json_are_still_reported(self):
        """`said` 只查 .json、.jsonl 文件，走 `tree`。同一个仓库里放一个带实例的单元名，它是唯一不再报的。"""
        def build() -> Path:
            return new_repo("legacy", (("add the log", {
                "notes/log.json": ['{"at": "2026-11-02", "said": "先把东边那块地翻一遍再播种"}',
                                   '{"at": "2026-11-03", "note": "watered"}'],
                "notes/units.txt": [f"systemctl restart {at('getty', host('tty1', 'service'))}"],
            }),))
        res = scan("tree", "--rules-only", "--repo-dir", once("legacy", build))
        self.assertEqual(lines_of(res.stdout), ["said notes/log.json:1 1"], shown(res))
        self.assertEqual(res.returncode, 1, shown(res))


class ExamplesFileTests(unittest.TestCase):
    """要做的事第 7 条、验收「整体」第 1 条：检出里新建 `config/privacy-examples.txt`；这张单动到的文件和仓库里
    现有的几处写法，带着它用 `--rules-only` 扫是干净的。"""

    def test_examples_file_is_in_the_checkout_and_opens_with_a_comment(self):
        self.assertTrue(REAL_EXAMPLES.is_file(), f"检出里要有 {EXAMPLES_PATH}")
        lines = [line.strip() for line in REAL_EXAMPLES.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(lines and lines[0].startswith("#"), "文件开头要用注释写明规矩")
        entries = [line for line in lines if not line.startswith("#")]
        self.assertTrue(entries, "注释后面要有放行的名字，一行一个")
        for entry in entries:
            self.assertNotRegex(entry, r"\s", "一行一个，中间没有空白")

    def test_files_this_ticket_touches_scan_clean_with_the_examples_file(self):
        self.assertTrue(REAL_EXAMPLES.is_file(), f"检出里要有 {EXAMPLES_PATH}")
        # 这张单动到的三个文件，加上仓库里现有的「名字加井号加数字」所在的文件（挪走了的不管）。
        touched = ("skills/lead/scripts/privacy_scan.py", "tests/lead/test_lead_privacy_scan.py", EXAMPLES_PATH)
        known = ("docs/lead-reply-format.md", "jobs/timing.py", "redaction.py")
        repo = World.tmp / "selfscan"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        for relative in touched + tuple(name for name in known if (REPO_ROOT / name).is_file()):
            (repo / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / relative, repo / relative)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "copy the files to scan")
        res = scan("tree", "--rules-only", "--repo-dir", repo)
        self.assertEqual((res.returncode, lines_of(res.stdout)), (0, []),
                         "这些文件带着检出里的示例文件扫，要一行都不报" + shown(res))
        # 对照：同一个检出里，没列进示例文件的名字照报。上面那次干净不是因为规则没在跑。
        control = scan("text", "--rules-only", "--repo-dir", repo, stdin=f"{ref(REPO, 123)}\n")
        self.assertEqual((control.returncode, lines_of(control.stdout)), (1, ["project stdin:1 1"]), shown(control))


class HeaderTextTests(unittest.TestCase):
    """要做的事第 8 条：文件头的说明同步，写明示例文件的新用途。"""

    def test_file_header_says_the_examples_file_also_serves_the_project_rule(self):
        header = (ast.get_docstring(ast.parse(SCAN.read_text(encoding="utf-8"))) or "").splitlines()
        mentions = [index for index, line in enumerate(header) if "privacy-examples.txt" in line]
        self.assertTrue(mentions, f"文件头要照旧讲到 {EXAMPLES_PATH}")
        # 旧说法只讲「machine 的通用规则遇到它们放行」。讲示例文件的那几行（连同上一行、下两行）里要讲到 project。
        near = "\n".join(line for at_line in mentions for line in header[max(at_line - 1, 0):at_line + 3])
        self.assertIn("project", near, "文件头讲示例文件的地方还是旧用途：`project` 的通用规则也看它")


# 照 skills/lead/scripts/gh_guard.py:278-287 的原样：导入模块，按当前目录找检出的根，自己建 Scanner 和 Report。
LIBRARY_USE_IN_PLACE = """\
import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import privacy_scan
probe = subprocess.run(privacy_scan.git_argv(Path("."), "rev-parse", "--show-toplevel"),
                       stdin=subprocess.DEVNULL, capture_output=True, env=privacy_scan.git_env())
root = Path(os.fsdecode(probe.stdout.removesuffix(b"\\n"))) if probe.returncode == 0 else None
scanner = privacy_scan.Scanner(privacy_scan.CLASSES, privacy_scan.load_terms(), root)
report = privacy_scan.Report(scanner)
report.add_text(sys.stdin.buffer.read().decode("utf-8"), "body")
print(json.dumps([list(row) for row in report.rows]))
"""

# 不变式第 4 条点名的、别的程序按名字引用的东西；`quotePath` 指 git_argv 里那一项设置，调用者靠后写的同名设置盖过它。
NAMES_OTHERS_USE = ("Scanner", "Report", "CLASSES", "load_terms", "Refuse", "Parser", "git", "git_argv", "git_env",
                    "toplevel", "tracked", "read_tracked", "is_binary", "in_checkout", "HAN_RE", "NOT_WORD_RE", "_WHO")
NAMES_CHECK = """\
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import privacy_scan
argv = privacy_scan.git_argv(Path("."), "-c", "core.quotePath=true", "diff")
print(json.dumps({
    "missing": [name for name in sys.argv[2:] if not hasattr(privacy_scan, name)],
    "quote_path": [item for item in argv if "quotePath" in item],
    "tail": argv[-3:],
}))
"""


class SameRuleElsewhereNewRulesTests(unittest.TestCase):
    """单子「同一规则的其他地方」列的五处调用，加上合进目标分支后搜索命令多出来的一处（tools/public_audit.py）：
    新规则对每一处都自动生效。每一处照它自己的用法跑一次。"""

    def test_library_use_sees_the_new_rules(self):
        """skills/lead/scripts/gh_guard.py:278-287：导入模块自己建 Scanner，看 report.rows。"""
        text = "".join(f"{line}\n" for line in (
            ref(REPO, 123),
            f"wiki: http://{host(BOX, 'corp')}/x",
            f"{at('git', CODE_HOST)}:team/repo.git",
            f"gcc,-I{HOME_DIR}/x",
            ref(LISTED, 9),
            tagged(World.rows[6], ACCOUNT),
            f"systemctl restart {at('getty', host('tty1', 'service'))}",
        ))
        everywhere = [("project", 1, "1"), ("machine", 2, "4"), ("email", 3, ""), ("path", 4, ""), ("account", 6, "L1")]
        cases = (
            ("不在检出里：没有示例文件", World.tmp, everywhere + [("project", 5, "1")]),
            ("在带示例文件的检出里：列出的名字不报", examples_checkout(), everywhere),
        )
        for name, cwd, expected in cases:
            with self.subTest(name):
                res = run_python("-B", "-c", LIBRARY_USE_IN_PLACE, SCRIPTS, cwd=cwd, stdin=text)
                self.assertEqual(res.returncode, 0, shown(res))
                rows = json.loads(res.stdout)
                self.assertEqual({where for _cls, where, _line, _rule in rows} - {"body"}, set(), shown(res))
                found = sorted((cls, line, "" if cls in LOOSE_CLASSES else rule) for cls, _where, line, rule in rows)
                self.assertEqual(found, sorted(expected), shown(res))
                assert_no_new_values(self, res, name)

    def test_corpus_check_still_loads_its_names_and_masks_new_hits_in_file_names(self):
        """skills/lead/scripts/privacy_corpus.py:33-34：把扫描程序当工具库用，打印文件名前先过 `safe_name`。"""
        names = run_python("-B", "-c", NAMES_CHECK, SCRIPTS, *NAMES_OTHERS_USE)
        self.assertEqual(names.returncode, 0, shown(names))
        answer = json.loads(names.stdout)
        self.assertEqual(answer["missing"], [], "别的程序按名字引用的东西不改名、不删")
        self.assertEqual(answer["quote_path"], ["core.quotePath=false", "core.quotePath=true"],
                         "git_argv 自己的 quotePath 设置在前，调用者的在后")
        self.assertEqual(answer["tail"], ["-c", "core.quotePath=true", "diff"], "调用者的参数原样接在后面")
        rows = World.rows
        extract = World.tmp / "extract-named.jsonl"
        extract.write_text("".join(
            json.dumps({"kind": "message", "at": f"2026-11-0{day}", "text": text}, ensure_ascii=False) + "\n"
            for day, text in enumerate((rows[3], rows[9]), 1)), encoding="utf-8")
        extract.chmod(0o600)
        res = run_python(CORPUS, "check", "--against", extract, "--repo-dir", named_checkout(), terms=None)
        self.assertEqual(res.returncode, 1, shown(res))
        printed = [line for line in lines_of(res.stdout) if line.startswith("corpus ")]
        self.assertEqual(printed, ["corpus ***#123.md:1"], "原话比对打印的文件名里，新规则的命中也要打成 ***" + shown(res))
        assert_no_new_values(self, res, "原话比对")

    def test_ticket_scan_reports_the_new_classes(self):
        """skills/lead/scripts/ticket-gate.py:86、1134：`text` 读「标题、空行、正文」，不给别的参数，只认类别。"""
        cases = (
            ("新规则都有命中", f"跟进 {ref(ORG_REPO, 45)}\n\nwiki 在 http://{host(BOX, 'corp')}/x\n"
                               f"拉代码：{at('git', CODE_HOST)}:team/repo.git\n编译参数：`-I{HOME_DIR}/include`\n",
             1, ["project", "machine", "email", "path"]),
            ("只有放行的写法", f"合入了 PR#4\n\n拉代码：{at('git', 'github.com')}:a/b.git\n"
                               f"重启 {at('getty', host('tty1', 'service'))}\n见 http://host.docker.internal:3000\n",
             0, []),
        )
        for name, text, code, classes in cases:
            with self.subTest(name):
                res = scan("text", stdin=text)
                found = list(dict.fromkeys(line.split()[0] for line in lines_of(res.stdout)))
                self.assertEqual((res.returncode, found), (code, classes), shown(res))
                assert_no_new_values(self, res, name)

    def test_public_audit_scan_reports_the_new_classes(self):
        """tools/public_audit.py:31、652-674：在检出根下跑 `text --repo-dir <检出>`，几段文字用换行连起来、末尾
        不带换行；有命中就对半拆，拆到只剩一段时那一段就在文字的最开头。它只认退出码和类别。"""
        checkout = examples_checkout()
        units = (ref(REPO, 123), f"wiki: http://{host(BOX, 'corp')}/x", f"{at('git', CODE_HOST)}:team/repo.git",
                 f"-I{HOME_DIR}/include")
        cases = [("拆到只剩一段：" + cls, (unit,), 1, [cls])
                 for unit, cls in zip(units, ("project", "machine", "email", "path"))]
        cases += [
            ("几段连在一起", units, 1, ["project", "machine", "email", "path"]),
            ("示例文件里列的名字和主机", (ref(LISTED, 9), f"挂在 {host(LISTED_BOX, 'lan')} 上"), 0, []),
            ("只有放行的写法", ("合入了 PR#4", f"重启 {at('getty', host('tty1', 'service'))}"), 0, []),
            ("一段都没有（它开工前的自检）", (), 0, []),
        ]
        for name, chunk, code, classes in cases:
            with self.subTest(name):
                res = scan("text", "--repo-dir", checkout, cwd=checkout, stdin="\n".join(chunk))
                found = list(dict.fromkeys(line.split()[0] for line in lines_of(res.stdout)))
                self.assertEqual((res.returncode, found), (code, classes), shown(res))
                assert_no_new_values(self, res, name)

    def test_commit_gate_blocks_what_the_new_rules_find(self):
        """tools/privacy_gate.py:37：真跑一次提交前的闸，它起子进程扫受版本控制的文件。"""
        cases = (
            ("新规则有命中", fresh_checkout(), 1, FRESH_TREE),
            ("只有单元文件", units_checkout(), 0, frozenset()),
        )
        for name, repo, code, expected in cases:
            with self.subTest(name):
                checkout = World.tmp / f"gate-{repo.name}"
                shutil.copytree(repo, checkout)
                # 闸跑的是检出里的那一份扫描程序。放进去不提交，所以不在被扫的文件里。
                (checkout / "skills" / "lead" / "scripts").mkdir(parents=True)
                shutil.copyfile(SCAN, checkout / "skills" / "lead" / "scripts" / SCAN.name)
                res = run_python(GATE, cwd=checkout)
                self.assertEqual(res.returncode, code, f"提交前的隐私闸，{name}，要退出 {code}" + shown(res))
                printed = [line for line in lines_of(res.stdout + res.stderr) if ROW_RE.fullmatch(line)]
                self.assertEqual(normal(self, printed), expected, "闸拦下时要把新规则的命中行原样转出来" + shown(res))
                assert_no_new_values(self, res, "提交前的隐私闸")

    def test_export_scan_counts_the_new_rules(self):
        """tools/export_fresh.py:36、134：`tree --strict --counts`，它只看退出码是 0 还是 1。"""
        cases = (
            ("内容里有新规则的命中", fresh_checkout(), 1, {"email", "path", "machine", "project"}),
            ("只有文件名里有新规则的命中", named_checkout(), 1, {"machine", "project"}),
            ("只有单元文件", units_checkout(), 0, set()),
        )
        for name, repo, code, classes in cases:
            with self.subTest(name):
                res = scan("tree", "--strict", "--counts", "--repo-dir", repo)
                self.assertEqual(res.returncode, code, f"{name}，要退出 {code}" + shown(res))
                counts = dict(COUNT_RE.fullmatch(row).groups() for row in lines_of(res.stdout))
                self.assertEqual({cls for cls, count in counts.items() if count != "0"}, classes, shown(res))



# ====================================================================================================
# issue #286：扫引用名时剥掉 refs/heads/ 这类层级前缀；`tree --staged` 读暂存区；UTF-16 和夹带 NUL 的文本照扫，
# 真二进制照旧跳过。
#
# 被测的还是命令行入口（`python3 -I`），不打桩。别的仓库的名字、组织沿用上面 #13 那一段（REPO、ORG_REPO），
# 「名字加井号加数字」照旧运行时才拼成整串。正文规则 REF_RE 不放宽（OtherRepoRefTests 守着），这里只看引用名。
# ====================================================================================================

ZERO = "0" * 40
CLEAN_BRANCH = "issue-286-tidy"
COMMON_BRANCH = "fix#3"  # 内置通用词，不带组织时不报


def heads(name: str) -> str:
    return glue("refs/heads/", name)


def tags(name: str) -> str:
    return glue("refs/tags/", name)


def remotes(name: str, remote: str = "origin") -> str:
    return glue("refs/remotes/", remote, "/", name)


def scan_bytes(*args: object, stdin: bytes, cwd: Path | None = None,
               terms: str | None = TERMS_JSON) -> subprocess.CompletedProcess:
    """和 scan 一样，只是标准输入是原样的字节（UTF-16 那几条用）。"""
    res = subprocess.run([sys.executable, "-I", str(SCAN), *map(str, args)], cwd=str(cwd or World.tmp),
                         env=child_env(terms), input=stdin, capture_output=True, timeout=TIMEOUT)
    return subprocess.CompletedProcess(res.args, res.returncode, res.stdout.decode("utf-8", "replace"),
                                       res.stderr.decode("utf-8", "replace"))


def refs_checkout() -> Path:
    """main 上一个提交。第二个提交在分支「名字#1」上；「组织/名字#1」、干净的分支、通用词分支、标签「名字#2」、
    远端分支「组织/名字#3」都指着第二个提交。HEAD 回到 main。"""
    def build() -> Path:
        rows = World.rows
        repo = new_repo("refnames", (("start the shed notes", {"notes/tools.txt": rows[10:12]}),))
        git(repo, "checkout", "-q", "-b", ref(REPO, 1))
        write_lines(repo, {"notes/watering.txt": rows[0:3]})
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "water the east beds")
        for name in (ref(ORG_REPO, 1), CLEAN_BRANCH, COMMON_BRANCH):
            git(repo, "branch", name)
        git(repo, "tag", ref(REPO, 2))
        git(repo, "update-ref", remotes(ref(ORG_REPO, 3)), "HEAD")
        git(repo, "checkout", "-q", "main")
        return repo
    return once("refnames", build)


def worktree_of(label: str, *where: str) -> Path:
    """refs_checkout() 的一个工作树：where 是 `git worktree add` 在路径后面要的参数（分支名，或 --detach 加提交）。"""
    def build() -> Path:
        repo = refs_checkout()
        path = World.tmp / f"wt-{label}"
        if where[:1] == ("--detach",):
            git(repo, "worktree", "add", "-q", "--detach", str(path), *where[1:])
        else:
            git(repo, "worktree", "add", "-q", str(path), *where)
        return path
    return once(f"wt-{label}", build)


class RefNameTests(unittest.TestCase):
    """要做的事「修死角 2」、验收第 2 条：引用名去掉 refs/heads/、refs/tags/、refs/remotes/<远端>/ 以后再送扫，
    「名字#数字」「组织/名字#数字」照通用规则 project 1 报；推送钩子给的引用行、当前分支、修订里写的引用名、
    `--ref` 给的引用名四处都一样。"""

    HITS = (
        ("分支：名字#数字", heads(ref(REPO, 1))),
        ("分支：组织/名字#数字", heads(ref(ORG_REPO, 1))),
        ("标签：名字#数字", tags(ref(REPO, 2))),
    )
    CLEAN = (
        ("对照（保持）：普通分支", heads(CLEAN_BRANCH)),
        ("对照（保持）：内置通用词的分支", heads(COMMON_BRANCH)),
    )

    def assert_verdict(self, res: subprocess.CompletedProcess, hit: bool, what: str) -> None:
        rows = lines_of(res.stdout)
        if hit:
            self.assertEqual(res.returncode, 1, f"{what}：引用名去掉层级前缀后是别的仓库的单号写法，要报" + shown(res))
            self.assertTrue([row for row in rows if re.fullmatch(r"project \S+ 1", row)],
                            f"{what}：要有一行 project 的通用规则 1" + shown(res))
        else:
            self.assertEqual((res.returncode, rows), (0, []), f"{what}：不该报" + shown(res))
        assert_no_new_values(self, res, what)

    def test_pre_push_ref_lines_are_scanned_without_the_ref_prefix(self):
        """`commits --pre-push`（推送钩子、tools/privacy_gate.py push 都走这里）：查的是远端引用名那一列。"""
        repo = refs_checkout()
        tip = git(repo, "rev-parse", heads(ref(REPO, 1))).strip()
        cases = [(name, remote, remote, True) for name, remote in self.HITS]
        cases += [("本地是 main，推成远端的「组织/名字#数字」", heads("main"), heads(ref(ORG_REPO, 4)), True)]
        cases += [(name, remote, remote, False) for name, remote in self.CLEAN]
        for name, local, remote, hit in cases:
            with self.subTest(name):
                res = scan("commits", "--rules-only", "--parts", "message,ref", "--pre-push", "--repo-dir", repo,
                           stdin=f"{local} {tip} {remote} {ZERO}\n")
                self.assert_verdict(res, hit, name)

    def test_current_branch_is_scanned_without_the_ref_prefix(self):
        """`commits <范围>` 在分支上：git symbolic-ref 给的是 refs/heads/<分支>，剥掉再扫。"""
        cases = (
            ("当前分支：名字#数字", worktree_of("plain", ref(REPO, 1)), True),
            ("当前分支：组织/名字#数字", worktree_of("org", ref(ORG_REPO, 1)), True),
            ("对照（保持）：当前分支是普通分支", worktree_of("clean", CLEAN_BRANCH), False),
            ("对照（保持）：当前分支是 main", refs_checkout(), False),
        )
        for name, checkout, hit in cases:
            with self.subTest(name):
                res = scan("commits", "--rules-only", "--repo-dir", checkout, "HEAD")
                self.assert_verdict(res, hit, name)

    def test_ref_names_in_the_revisions_are_scanned_on_a_detached_head(self):
        """分离头（CI 的检出就是这样）：没有当前分支可查，修订里写的引用名（范围两端、^ 后面）剥掉前缀再扫；
        纯提交号和 HEAD 不算引用名。"""
        tip = git(refs_checkout(), "rev-parse", heads(ref(REPO, 1))).strip()
        checkout = worktree_of("detached", "--detach", tip)
        cases = (
            ("范围的右端是分支「名字#数字」", (glue("main..", ref(REPO, 1)),), True),
            ("范围的右端写全了 refs/heads/「组织/名字#数字」", (glue("main..", heads(ref(ORG_REPO, 1))),), True),
            ("^main 加上标签「名字#数字」", ("^main", tags(ref(REPO, 2))), True),
            ("三个点的范围，右端是远端分支", (glue("main...", remotes(ref(ORG_REPO, 3))),), True),
            ("只写一个分支名「组织/名字#数字」", (ref(ORG_REPO, 1),), True),
            ("对照（保持）：普通分支", (glue("main..", CLEAN_BRANCH),), False),
            ("对照（保持）：提交号", (glue("main..", tip),), False),
            ("对照（保持）：HEAD 的范围", ("HEAD~1..HEAD",), False),
        )
        for name, revs, hit in cases:
            with self.subTest(name):
                res = scan("commits", "--rules-only", "--repo-dir", checkout, *revs)
                self.assertNotEqual(res.returncode, 2, f"{name}：这一段修订认得出，不该拒绝" + shown(res))
                self.assert_verdict(res, hit, name)

    def test_ref_option_names_refs_to_scan(self):
        """新参数 `commits --ref <引用名>`，可以给多次：只当名字扫（CI 给的 REF 本地不一定有这个引用），
        剥掉层级前缀；`refs/pull/<编号>/merge` 这种照旧不报。
        检出用停在第二个提交的普通分支（`HEAD~1..HEAD` 要有父提交可取；当前分支名干净，不掺进结论）。"""
        repo = worktree_of("clean", CLEAN_BRANCH)
        cases = [(name, (value,), True) for name, value in self.HITS]
        cases += [
            ("远端分支「组织/名字#数字」", (remotes(ref(ORG_REPO, 3)),), True),
            ("本地没有的分支名", (heads(ref(ORG_REPO, 9)),), True),
            ("给两次，第二个带井号", (heads("main"), heads(ref(REPO, 1))), True),
            ("对照：合并请求的引用", ("refs/pull/7/merge",), False),
        ]
        cases += [(name, (value,), False) for name, value in self.CLEAN]
        for name, values, hit in cases:
            with self.subTest(name):
                flags = [part for value in values for part in ("--ref", value)]
                res = scan("commits", "--rules-only", *flags, "--repo-dir", repo, "HEAD~1..HEAD")
                self.assert_verdict(res, hit, name)


# ---------- `tree --staged` ----------


def staged_checkout(name: str) -> Path:
    """两份干净的笔记、一个指着本目录文件的符号链接、一个子模块（暂存区里的 160000 项），都已提交。
    之后只按路径 git add：`git add -A` 会把没检出的子模块当成删掉。"""
    rows = World.rows
    repo = new_repo(name, (("start the shed notes", {"notes/watering.txt": rows[0:3],
                                                     "notes/tools.txt": rows[10:12]}),))
    os.symlink("watering.txt", repo / "notes" / "current")
    (repo / "vendor" / "seed-catalog").mkdir(parents=True)
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/seed-catalog")
    git(repo, "add", "notes/current")
    git(repo, "commit", "-q", "-m", "link the current notes")
    modes = {line.split()[0] for line in git(repo, "ls-files", "-s").splitlines()}
    if not {"120000", "160000"} <= modes:
        raise RuntimeError("夹具不对：暂存区里要有符号链接和子模块")
    return repo


def utf16(lines: Iterable[str], codec: str, bom: bytes = b"", newline: str = "\n") -> bytes:
    """几行字照 codec（utf-16-le 或 utf-16-be）写成字节，每行以 newline 结尾；bom 给了就放在最前面。"""
    return bom + "".join(f"{line}{newline}" for line in lines).encode(codec)


class StagedTreeTests(unittest.TestCase):
    """要做的事「修死角 3」、验收第 2 条：`tree --staged` 读暂存区里的内容（子模块跳过、符号链接读链接本身），
    工作区怎么样不影响它；不带 `--staged` 的 `tree` 照旧读工作区（保持）。"""

    serial = 0

    def fresh(self) -> Path:
        StagedTreeTests.serial += 1
        return staged_checkout(f"staged-{StagedTreeTests.serial}")

    def verdict(self, repo: Path, *flags: str) -> tuple[int, set[str]]:
        res = scan("tree", *flags, "--repo-dir", repo)
        self.assertIn(res.returncode, (0, 1), "扫描没给出结论" + shown(res))
        assert_no_new_values(self, res, "tree " + " ".join(flags))
        return res.returncode, normal(self, lines_of(res.stdout))

    def test_clean_index_with_a_submodule_and_a_symlink_passes(self):
        repo = self.fresh()
        self.assertEqual(self.verdict(repo, "--staged"), (0, set()), "暂存区干净：子模块跳过，符号链接照读，不报")

    def test_only_the_index_is_read(self):
        rows = World.rows
        dirty = tagged(rows[4], ACCOUNT)
        with self.subTest("暂存区里有、工作区已经改回去"):
            repo = self.fresh()
            write_lines(repo, {"notes/watering.txt": [*rows[0:3], dirty]})
            git(repo, "add", "notes/watering.txt")
            write_lines(repo, {"notes/watering.txt": rows[0:3]})
            self.assertEqual(self.verdict(repo, "--staged"), (1, {"account notes/watering.txt:4 L1"}))
            self.assertEqual(self.verdict(repo), (0, set()), "保持：不带 --staged 读工作区")
            self.assertEqual(self.verdict(repo, "--staged", "notes/tools.txt"), (0, set()),
                             "只扫给的路径：带词的那份不在里面")
        with self.subTest("工作区有、没有暂存"):
            repo = self.fresh()
            write_lines(repo, {"notes/tools.txt": [*rows[10:12], dirty]})
            self.assertEqual(self.verdict(repo, "--staged"), (0, set()), "没暂存的改动不会被提交，不该报")
            self.assertEqual(self.verdict(repo), (1, {"account notes/tools.txt:3 L1"}), "保持：不带 --staged 读工作区")
        with self.subTest("新文件暂存以后在工作区删掉了"):
            repo = self.fresh()
            write_lines(repo, {"notes/rollout.md": [rows[3], dirty]})
            git(repo, "add", "notes/rollout.md")
            (repo / "notes" / "rollout.md").unlink()
            self.assertEqual(self.verdict(repo, "--staged"), (1, {"account notes/rollout.md:2 L1"}))
            self.assertEqual(self.verdict(repo), (0, set()), "保持：不带 --staged 读工作区，文件不在就不读")
        with self.subTest("暂存的符号链接指着用户目录，工作区里已经改指别处"):
            repo = self.fresh()
            os.symlink(glue(HOME_DIR, "/backup"), repo / "notes" / "backup")
            git(repo, "add", "notes/backup")
            (repo / "notes" / "backup").unlink()
            os.symlink("watering.txt", repo / "notes" / "backup")
            self.assertEqual(self.verdict(repo, "--staged"), (1, {"path notes/backup:1"}), "符号链接读的是链接本身")
            self.assertEqual(self.verdict(repo), (0, set()), "保持：不带 --staged 读工作区里的链接")
        with self.subTest("暂存的 UTF-16 文件，工作区里已经删掉"):
            repo = self.fresh()
            (repo / "notes" / "export.txt").write_bytes(
                utf16(["Weekly export of the shed inventory", f"Checked by {ACCOUNT}"], "utf-16-le", b"\xff\xfe"))
            git(repo, "add", "notes/export.txt")
            (repo / "notes" / "export.txt").unlink()
            self.assertEqual(self.verdict(repo, "--staged"), (1, {"account notes/export.txt:2 L1"}))


# ---------- UTF-16、夹带 NUL 的文本、真二进制 ----------


def noise(label: str, size: int) -> bytes:
    """确定的一串「压缩过的数据」：每次一样，里面有 NUL 和不成 UTF-8 的字节。"""
    out = b""
    counter = 0
    while len(out) < size:
        out += hashlib.sha256(f"{label}-{counter}".encode("ascii")).digest()
        counter += 1
    return b"\x00\x9c" + out[:size]


def png_bytes(text: str) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 48, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Author\x00" + text.encode("ascii")) + chunk(b"IDAT", noise("png", 600))
            + chunk(b"IEND", b""))


def jpeg_bytes(text: str) -> bytes:
    remark = text.encode("ascii")
    return (b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            + b"\xff\xfe" + struct.pack(">H", len(remark) + 2) + remark + b"\xff\xda" + noise("jpeg", 600) + b"\xff\xd9")


def pdf_bytes(text: str) -> bytes:
    stream = noise("pdf", 600)
    return (b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Author (" + text.encode("ascii") + b") /Producer (shed scanner) >>\n"
            b"endobj\n2 0 obj\n<< /Length " + str(len(stream)).encode("ascii") + b" /Filter /FlateDecode >>\nstream\n"
            + stream + b"\nendstream\nendobj\ntrailer\n<< /Info 1 0 R >>\n%%EOF\n")


def zip_bytes(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{text}/inventory.txt", "spring bulbs, seed trays, two hoes\n" * 20)
    return buffer.getvalue()


def elf_bytes(text: str) -> bytes:
    header = b"\x7fELF\x02\x01\x01" + b"\x00" * 9 + struct.pack("<HHIQQQIHHHHHH", 2, 0x3E, 1, 0x401000, 64, 0, 0, 64,
                                                                56, 1, 64, 0, 0)
    return header + noise("elf", 400) + b"\x00GCC: (shed) 13.2\x00" + text.encode("ascii") + b"\x00" + noise("elf2", 200)


BINARIES = {
    "assets/photo.png": png_bytes,
    "assets/scan.jpg": jpeg_bytes,
    "docs/manual.pdf": pdf_bytes,
    "dist/bundle.zip": zip_bytes,
    "bin/shed-tool": elf_bytes,
}
NUL_LOG = [f"step {index}: copied batch {index} of the shed notes" for index in range(1, 31)]
NUL_LOG[1] = "artifact id\x00 7f3a91c2\x00"
NUL_LOG[26] = f"approved by {ACCOUNT}"
LEDGER = ["Ledger export", "Spring bulbs sorted", "Seed packets labelled", "Tools oiled"]
HAN_EXPORT = ["种子交换日改到月底的周日上午，通知一起改掉", "菜园的浇水排班表先按地块编号排好再贴出来", f"钥匙交给 {ACCOUNT} 保管"]


def encoded_files() -> dict[str, bytes]:
    """第二个提交加进来的文件：各种 UTF-16、夹带 NUL 的日志、一份普通的 UTF-8，加上五种真二进制。"""
    files = {
        "notes/export-le-bom.txt": utf16(["Weekly export of the shed inventory", f"Checked by {ACCOUNT} before the sale",
                                          "Totals match the paper ledger"], "utf-16-le", b"\xff\xfe", "\r\n"),
        "notes/export-be-bom.txt": utf16(["Inventory export for the east beds", "Seed trays counted twice",
                                          f"Tracked in {ref(REPO, 123)} until the audit", f"Signed off by {ACCOUNT}"],
                                         "utf-16-be", b"\xfe\xff"),
        "notes/export-le-plain.txt": utf16(["Plain export without a byte order mark", f"Handed over to {ACCOUNT}",
                                            "End of export"], "utf-16-le"),
        "notes/export-be-plain.txt": utf16(["Big endian export without a byte order mark", f"Copied to {ACCOUNT}",
                                            "End of export"], "utf-16-be"),
        "notes/export-le-han.txt": utf16(HAN_EXPORT, "utf-16-le", b"\xff\xfe"),
        "notes/build-log.txt": "".join(f"{line}\n" for line in NUL_LOG).encode("utf-8"),
        "notes/handover.txt": f"Keys handed to {ACCOUNT}\n".encode("utf-8"),
    }
    files.update({path: build(ACCOUNT) for path, build in BINARIES.items()})
    return files


# 第二个提交加的文件里该报的行（已经过 normal()）。真二进制一行都不报。
ENCODED_ADDED = frozenset({
    "account notes/export-le-bom.txt:2 L1",
    "project notes/export-be-bom.txt:3 1",
    "account notes/export-be-bom.txt:4 L1",
    "account notes/export-le-plain.txt:2 L1",
    "account notes/export-be-plain.txt:2 L1",
    "account notes/build-log.txt:27 L1",
    "account notes/handover.txt:1 L1",
})
HAN_ROW = "account notes/export-le-han.txt:3 L1"
LEDGER_ROW = "account notes/ledger.txt:3 L1"


def encoded_checkout() -> Path:
    """三个提交：一、一份 UTF-16LE（带 BOM、CRLF）的台账，干净；二、加进 encoded_files()；三、台账中间插一行带词的
    （多行增量：git 按 0x0a 切出来的行，开头是上一行换行符剩下的 NUL）。"""
    def build() -> Path:
        repo = World.tmp / "encoded"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "notes").mkdir()
        (repo / "notes" / "ledger.txt").write_bytes(utf16(LEDGER, "utf-16-le", b"\xff\xfe", "\r\n"))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "start the ledger")
        for relative, data in encoded_files().items():
            (repo / relative).parent.mkdir(parents=True, exist_ok=True)
            (repo / relative).write_bytes(data)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "add the exports")
        ledger = [*LEDGER[:2], f"Loaned the hoe to {ACCOUNT}", *LEDGER[2:]]
        (repo / "notes" / "ledger.txt").write_bytes(utf16(ledger, "utf-16-le", b"\xff\xfe", "\r\n"))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "record the loan")
        return repo
    return once("encoded", build)


class EncodedTextTests(unittest.TestCase):
    """要做的事「修死角 4」、验收第 2 条：UTF-16LE/BE（带不带 BOM 都算）和夹带少量 NUL 的文本，在 `tree`、`commits`、
    `text` 里照扫，行号是解码以后的行；按 0x0a 切出来的奇数长度、行首错位的 UTF-16 片段不许让扫描退出 2。
    PNG、JPEG、PDF、ZIP、可执行文件照旧跳过（保持）。"""

    def setUp(self) -> None:
        files = encoded_files()
        for path in BINARIES:
            self.assertIn(b"\x00", files[path][:8000], f"夹具不对：{path} 的前 8000 字节里要有 NUL，今天就是跳过的")
            self.assertIn(ACCOUNT.encode("ascii"), files[path], f"夹具不对：{path} 里要带名单词")
        split = [line for line in HAN_EXPORT if b"\x0a" in line.encode("utf-16-le")]
        if split != HAN_EXPORT[:1]:
            raise RuntimeError("夹具不对：只有第一行该在 UTF-16LE 里带 0x0a 字节")

    def test_tree_reads_utf16_and_text_with_nul(self):
        repo = encoded_checkout()
        with self.subTest("整个检出"):
            res = scan("tree", "--repo-dir", repo)
            self.assertEqual(res.returncode, 1, shown(res))
            self.assertEqual(normal(self, lines_of(res.stdout)), ENCODED_ADDED | {HAN_ROW, LEDGER_ROW}, shown(res))
            assert_no_new_values(self, res, "tree")
        with self.subTest("--rules-only：UTF-16 里的别的仓库单号照报"):
            res = scan("tree", "--rules-only", "--repo-dir", repo, "notes/export-be-bom.txt")
            self.assertEqual((res.returncode, lines_of(res.stdout)), (1, ["project notes/export-be-bom.txt:3 1"]),
                             shown(res))
        with self.subTest("保持：rewrite 只改 UTF-8 文本，UTF-16 和真二进制一个字节都不动"):
            copy = World.tmp / "encoded-rewrite"
            shutil.copytree(repo, copy, symlinks=True)
            mapping = World.tmp / "map-286.json"
            mapping.write_text(json.dumps({ACCOUNT: "harborline"}), encoding="utf-8")
            untouched = [path for path in encoded_files() if "export" in path] + list(BINARIES) + ["notes/ledger.txt"]
            before = {path: (copy / path).read_bytes() for path in untouched}
            res = scan("rewrite", "--map", mapping, "--repo-dir", copy)
            self.assertEqual(res.returncode, 0, shown(res))
            self.assertEqual({path: (copy / path).read_bytes() for path in untouched}, before,
                             "rewrite 改坏了 UTF-16 或二进制文件")
            self.assertEqual((copy / "notes" / "handover.txt").read_text(encoding="utf-8"), "Keys handed to harborline\n")

    def test_commits_read_utf16_slices_and_text_with_nul(self):
        repo = encoded_checkout()
        with self.subTest("加进各种文件的那个提交"):
            res = scan("commits", "--repo-dir", repo, "HEAD~2..HEAD~1")
            self.assertEqual(res.returncode, 1, "奇数长度、行首错位的 UTF-16 片段也要给出结论，有命中退出 1" + shown(res))
            rows = normal(self, lines_of(res.stdout))
            expected = {re.sub(r"^(\S+) ", r"\1 <提交>/", row) for row in ENCODED_ADDED}
            han = {row for row in rows if "/notes/export-le-han.txt:" in row}
            self.assertEqual(rows - han, expected, shown(res))
            # 中文的 UTF-16LE 里有的字自带 0x0a 字节，git 在字中间切行，行号对不上解码后的行：只要求报出来。
            self.assertTrue(han and all(re.fullmatch(r"account <提交>/notes/export-le-han\.txt:\d+ L1", row) for row in han),
                            "中文的 UTF-16LE 文件里带名单词，要报" + shown(res))
            assert_no_new_values(self, res, "commits")
        with self.subTest("UTF-16 文件中间插了一行"):
            res = scan("commits", "--repo-dir", repo, "HEAD~1..HEAD")
            self.assertEqual((res.returncode, normal(self, lines_of(res.stdout))),
                             (1, {re.sub(r"^(\S+) ", r"\1 <提交>/", LEDGER_ROW)}), shown(res))

    def test_text_reads_utf16_from_stdin(self):
        lines = ["Inventory note for the shed", f"Keys held by {ACCOUNT}"]
        cases = (
            ("UTF-16LE，带 BOM", utf16(lines, "utf-16-le", b"\xff\xfe")),
            ("UTF-16BE，带 BOM", utf16(lines, "utf-16-be", b"\xfe\xff")),
            ("UTF-16LE，不带 BOM", utf16(lines, "utf-16-le")),
        )
        for name, data in cases:
            with self.subTest(name):
                res = scan_bytes("text", stdin=data)
                self.assertEqual((res.returncode, lines_of(res.stdout)), (1, ["account stdin:2 L1"]), shown(res))
                assert_no_new_values(self, res, name)
        with self.subTest("--rules-only：别的仓库的单号"):
            res = scan_bytes("text", "--rules-only", stdin=utf16([f"tracked in {ref(REPO, 123)}"], "utf-16-le", b"\xff\xfe"))
            self.assertEqual((res.returncode, lines_of(res.stdout)), (1, ["project stdin:1 1"]), shown(res))


if __name__ == "__main__":
    unittest.main()
