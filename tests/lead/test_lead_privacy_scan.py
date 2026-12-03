"""隐私扫描的退出码（issue #6）：`tree` 有命中就退出 1，带不带 `--strict` 一样。

被测的是 skills/lead/scripts/privacy_scan.py 的命令行入口，一律当子进程跑（`python3 -I`），不打桩。
仓库在临时目录里现建，不扫本仓库；名单是编出来的，用环境变量 PRIVACY_TERMS 注入（单行 JSON），HOME 指到
临时目录，不读本机的名单文件。写进仓库的句子取自 skills/lead/privacy-fiction/6.txt。
"""
from __future__ import annotations

import ast
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
