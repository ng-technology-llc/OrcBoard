"""GitHub 的检查里用 gitleaks 扫密钥（#14）：tools/secret_sweep.py 的 tree、refs、range 三种用法，以及 ci.yml 的
secrets 任务和 lead-slow 任务里装 gitleaks 的那一步。只写验收和不变式。

怎么跑被测的脚本：每个测试在临时目录里建一个小仓库（下面叫「世界」），把检出里 tools/ 下的 .py 和 .gitleaks.toml
拷进去并提交，再在这个仓库的根下跑 `python3 -I tools/secret_sweep.py <用法>`，和 GitHub 的检查里跑法一样。
「本仓库」不论按当前目录算还是按脚本所在的仓库算，指的都是这个世界。

测试分三类：
- 用真 gitleaks 的（类名以 RealGitleaks 开头）：可执行文件由环境变量 ORCBOARD_GITLEAKS 给。本机没设时跳过并打印原因；
  在 CI 上（GITHUB_ACTIONS=true）没设或指向的文件不能执行时失败，不跳过（和 #1 的规矩一样）。
- 用替身 gitleaks 的：找不到 gitleaks、配置缺失、gitleaks 自己出错、传给 gitleaks 的参数、tree 导出的临时目录。
- 读 ci.yml 的：把 secrets 任务的步骤读出来，在一个照 actions/checkout 的样子建的检出里按事件逐步执行
  （`uses:` 的步骤不执行，由夹具代替；`run:` 的脚本用 bash 真跑），tools/secret_sweep.py 和 tools/get_gitleaks.py
  换成记录调用的替身，看它在哪种事件下扫的是哪一段。另有两例不换替身，用真脚本和真 gitleaks 从头跑到尾。

假密钥都在运行时拼出来：本文件的文本里没有能被 gitleaks 或 GitHub 推送拦截认出的整串
（RealGitleaksSelfCheckTest 用被测的脚本自己核对）。

#31 以后密钥检查不认文件里自带的放行记号和放行清单（.gitleaksignore），放行只认 .gitleaks.toml：tree、refs、range
三个入口的用例在「不认文件里自带的放行记号和放行清单（#31）」一节，提交前、推送前两个入口的在 tests/test_secret_gate.py。
那一节里今天不通过的用例都用真 gitleaks；标着「保持」的今天就通过，是实现不许改坏的现有行为。

#49 以后 range、refs 除了改动的内容也扫提交说明（tree 不变）：用例在「提交说明也查密钥（#49）」一节，提交时、推送前
两个入口的在 tests/test_secret_gate.py。扫说明要载入 skills/lead/scripts/gh_guard.py，所以世界里现在也带着这个文件；
替身 gitleaks 的 clean 模式照真 gitleaks 的样子多写一行 `scanned ~N bytes`。这一节里除了标着「保持」的，今天都不通过。
"""

import ast
import json
import os
import re
import secrets
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
SWEEP = TOOLS / "secret_sweep.py"
GATE = TOOLS / "secret_gate.py"
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"
GH_GUARD = ROOT / "skills" / "lead" / "scripts" / "gh_guard.py"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

INSTALL_HINT = "python3 tools/get_gitleaks.py"
RULE = "github-pat"
ZERO = "0" * 40
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

LEAK_FILE = "config/deploy.env"
LEAK_LINE = 12
ENV_ROWS = [
    "# deploy settings for the staging board",
    "APP_NAME=orcboard-demo",
    "APP_ENV=staging",
    "APP_PORT=8080",
    "LOG_LEVEL=info",
    "DB_HOST=db.internal.example",
    "DB_PORT=5432",
    "DB_NAME=orcboard",
    "CACHE_TTL_SECONDS=300",
    "FEATURE_FLAGS=board,notify",
    "REGION=eu-west-1",
    "GITHUB_PAT=",
    "WORKERS=4",
]
RELEASE_FILE = "ops/release.env"
RELEASE_LINE = 2

_skip_noted = []


def fake_token():
    """运行时拼出的一串 GitHub 个人令牌样式的假密钥（gitleaks 默认规则 github-pat 认得出）。前缀分两段写，文件里没有整串。"""
    alphabet = string.ascii_letters + string.digits
    return "gh" + "p_" + "".join(secrets.choice(alphabet) for _ in range(36))


def env_text(token="", workers="4"):
    """config/deploy.env 的内容；token 非空时第 12 行带上它。"""
    rows = list(ENV_ROWS)
    rows[LEAK_LINE - 1] = f"GITHUB_PAT={token}"
    rows[-1] = f"WORKERS={workers}"
    return "\n".join(rows) + "\n"


def release_text(token=""):
    """ops/release.env 的内容；token 非空时第 2 行带上它。"""
    return f"RELEASE_CHANNEL=beta\nRELEASE_BOT_PAT={token}\nRELEASE_REGION=eu\n"


def real_gitleaks(test):
    """真 gitleaks 的路径。本机没设 ORCBOARD_GITLEAKS 时跳过并打印原因；CI 上没设或不能执行时判失败。"""
    path = os.environ.get("ORCBOARD_GITLEAKS", "")
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    reason = "没设 ORCBOARD_GITLEAKS" if not path else "ORCBOARD_GITLEAKS 指向的文件不存在或不能执行"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        test.fail(f"CI 上用真 gitleaks 的测试必须跑，不能跳过：{reason}。ci.yml 的 test 任务要在「Run checks」之前跑 "
                  f"{INSTALL_HINT}，把它打印的路径以 ORCBOARD_GITLEAKS=<路径> 写进 $GITHUB_ENV")
    note = (f"{reason}，跳过用真 gitleaks 的测试（用替身的照常跑）；要在本机跑，先 {INSTALL_HINT}，"
            "再把它打印的路径设进 ORCBOARD_GITLEAKS")
    if not _skip_noted:
        _skip_noted.append(True)
        print(f"\ntest_secret_sweep: {note}", file=sys.stderr)
    test.skipTest(note)


def run(argv, cwd, env, stdin=None, check=True):
    res = subprocess.run(argv, cwd=cwd, env=env, input=stdin if stdin is not None else "", capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if check and res.returncode != 0:
        raise AssertionError(f"命令失败（{res.returncode}）：{shlex.join(map(str, argv))}\n{res.stdout}{res.stderr}")
    return res


def make_executable(path):
    path.chmod(path.stat().st_mode | 0o111)
    return path


# ═══ 替身 gitleaks ═══════════════════════════════════════

STUB_GITLEAKS = r'''import json
import os
import sys

MODE = {mode!r}
EXIT_CODE = {exit_code!r}
LOG = {log!r}
VERSION = {version!r}

args = sys.argv[1:]
if args[:1] == ["version"]:
    print(VERSION)
    sys.exit(0)


def value_of(*names):
    for index, arg in enumerate(args):
        if arg in names and index + 1 < len(args):
            return args[index + 1]
        for name in names:
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
    return None


cwd = os.path.realpath(os.getcwd())
target, files = cwd, []
if args[:1] == ["dir"]:
    named = [os.path.realpath(arg) for arg in args[1:] if not arg.startswith("-") and os.path.isdir(arg)]
    target = named[0] if named else cwd
    for folder, names, leaves in os.walk(target):
        if ".git" in names:
            names.remove(".git")
            files.append(os.path.relpath(os.path.join(folder, ".git"), target) + "/")
        files.extend(os.path.relpath(os.path.join(folder, leaf), target) for leaf in leaves)
        if len(files) > 5000:
            break
with open(LOG, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"argv": args, "cwd": cwd, "target": target, "files": sorted(files)}}) + "\n")

report = value_of("-r", "--report-path")


def write_report(text):
    if report in (None, "-"):
        sys.stdout.write(text)
    else:
        with open(report, "w", encoding="utf-8") as handle:
            handle.write(text)


if MODE == "clean" or (MODE == "stdin-fail" and args[:1] != ["stdin"]):
    write_report("[]\n")
    sys.stderr.write("9:41AM INF scanned ~4096 bytes (4.10 KB) in 1.2ms\n")
    sys.stderr.write("9:41AM INF no leaks found\n")
    sys.exit(0)
if MODE == "error-log":
    write_report("[]\n")
    sys.stderr.write("9:41AM ERR failed to scan the target, err: permission denied\n")
    sys.exit(0)
if MODE == "garbage":
    write_report("<<< this is not a report >>>\n")
    sys.stderr.write("9:41AM WRN leaks found: 1\n")
    sys.exit(int(value_of("--exit-code") or 1))
sys.stderr.write("9:41AM FTL unable to load gitleaks config, err: permission denied\n")
sys.exit(EXIT_CODE)
'''


def make_stub_gitleaks(directory, log, mode="fail", exit_code=1, version="8.30.1"):
    """假 gitleaks：每次被调（`version` 除外）在 log 里记一行（参数、当前目录、dir 扫法的目标目录和里面的文件）。
    mode：fail 写一行 FTL、按 exit_code 退出（真 gitleaks 自己出错时退出 1，和默认的「有命中」同一个码）；
    clean 交一份空报告、退出 0，日志里有 `scanned ~N bytes`（N 大于 0）和「没有命中」两行（前一行是 #49 补的：扫文字的
    那个共用函数只在日志里看到它时才算干净）；error-log 交空报告、退出 0，但日志里有一行 ERR；
    garbage 交一份解析不了的报告、按 --exit-code 给的「有命中」码退出；
    stdin-fail 按 stdin 用法被调时和 fail 一样，别的用法（扫补丁、扫目录）和 clean 一样。"""
    directory.mkdir(parents=True, exist_ok=True)
    body = directory / "gitleaks_stub.py"
    body.write_text(STUB_GITLEAKS.format(mode=mode, exit_code=exit_code, log=str(log), version=version), encoding="utf-8")
    path = directory / "gitleaks"
    path.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(body))} \"$@\"\n", encoding="utf-8")
    return make_executable(path)


def stub_calls(log):
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


# ═══ 夹具 ═══════════════════════════════════════


class SweepTestCase(unittest.TestCase):
    """每个测试一个临时目录：自己的 HOME、空的缓存目录、自己的临时文件目录、不读全局和系统的 git 设置、git 只许走本地。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="secret-sweep-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = dict(os.environ)
        for name in GIT_HOOK_VARS:
            env.pop(name, None)
        for name in [n for n in env if n.startswith("GIT_CONFIG")]:
            env.pop(name)
        env.pop("ORCBOARD_GITLEAKS", None)
        (self.tmp / "home").mkdir()
        self.scratch = self.tmp / "scratch"
        self.scratch.mkdir()
        env.update({
            "HOME": str(self.tmp / "home"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "TMPDIR": str(self.scratch),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
            # 临时目录就算放在某个仓库里面，测试里「不是仓库的目录」也不会被 git 当成那个仓库的一部分。
            "GIT_CEILING_DIRECTORIES": str(self.tmp),
        })
        self.env = env

    def env_with(self, gitleaks=None, **extra):
        env = dict(self.env)
        if gitleaks is not None:
            env["ORCBOARD_GITLEAKS"] = str(gitleaks)
        env.update(extra)
        return env

    # ── 仓库 ──────────────────────────────────────────────

    def git(self, repo, *args, stdin=None, check=True, env=None):
        return run(["git", *args], cwd=repo, env=env or self.env, stdin=stdin, check=check)

    def write(self, repo, rel, content):
        path = Path(repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def commit(self, repo, message):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)
        return self.head(repo)

    def head(self, repo, rev="HEAD"):
        return self.git(repo, "rev-parse", rev).stdout.strip()

    def parents(self, repo, rev="HEAD"):
        return self.git(repo, "rev-list", "--parents", "-n", "1", rev).stdout.split()[1:]

    def init_repo(self, repo):
        run(["git", "init", "-q", "-b", "main", str(repo)], cwd=self.tmp, env=self.env)
        for key, value in (("user.name", "Sweep Tester"), ("user.email", "sweep-tester@example.invalid"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            self.git(repo, "config", key, value)

    def make_world(self, name="world", config=True, tools=True):
        """一个有一次初始提交的小仓库：README、部署设置（第 12 行 GITHUB_PAT 为空）、一份源码、一份文档、.gitignore
        （忽略 __pycache__ 和 local/）。tools=True 时把检出里 tools/ 下的 .py 拷进去（被测的脚本和它要用的
        secret_gate.py 都在里面），再按原来的相对路径带上 skills/lead/scripts/gh_guard.py（#49：扫提交说明时
        secret_gate.py 从自己所在的仓库里载入它）；config=True 时把检出的 .gitleaks.toml 也放进去。"""
        repo = self.tmp / name
        self.init_repo(repo)
        self.write(repo, ".gitignore", "__pycache__/\n*.pyc\nlocal/\n")
        self.write(repo, "README.md", "# demo service\n\nA small service used by the secret sweep tests.\n")
        self.write(repo, LEAK_FILE, env_text())
        self.write(repo, "src/app.py", "def main():\n    return 'ok'\n\n\nif __name__ == '__main__':\n    main()\n")
        self.write(repo, "docs/old-notes.md", "# old notes\n\n- first draft\n- second draft\n")
        if tools:
            (repo / "tools").mkdir()
            for source in sorted(TOOLS.glob("*.py")):
                shutil.copy(source, repo / "tools" / source.name)
            if GH_GUARD.is_file():
                (repo / GH_GUARD.relative_to(ROOT)).parent.mkdir(parents=True)
                shutil.copy(GH_GUARD, repo / GH_GUARD.relative_to(ROOT))
        if config and GITLEAKS_CONFIG.is_file():
            shutil.copyfile(GITLEAKS_CONFIG, repo / ".gitleaks.toml")
        self.commit(repo, "initial commit")
        return repo

    def make_plain_dir(self, name="plain", token=""):
        """一个不是仓库的目录：README、部署设置（token 非空时第 12 行带上它）、一份笔记。"""
        directory = self.tmp / name
        self.write(directory, "README.md", "# exported files\n\nA plain directory, not a git repository.\n")
        self.write(directory, LEAK_FILE, env_text(token))
        self.write(directory, "notes/todo.md", "- check the export\n- send it out\n")
        return directory

    def branch_commit(self, repo, branch, base, files, message):
        """从 base 起（或接着已有的）branch 分支提交一次，然后回到 main；返回新提交。"""
        self.git(repo, "checkout", "-q", "-B", branch, base)
        for rel, content in files.items():
            self.write(repo, rel, content)
        sha = self.commit(repo, message)
        self.git(repo, "checkout", "-q", "main")
        return sha

    def diverge(self, repo, side_files, main_files):
        """从 main 现在的提交分出 side 分支，两边各提交一次，停在 main 上；返回分叉点。"""
        base = self.head(repo)
        self.branch_commit(repo, "side", base, side_files, "side work")
        for rel, content in main_files.items():
            self.write(repo, rel, content)
        self.commit(repo, "main work")
        return base

    def merge_resolving_a_conflict(self, name, token):
        """两边都改了 config/deploy.env 的同一行，合并冲突；解决冲突时写下整份文件（token 非空时第 12 行带上它）。
        两边各自的提交都是干净的，假密钥只在合并提交的解决结果里。返回（世界，分叉点，合并提交）。"""
        repo = self.make_world(name)
        base = self.diverge(repo, {LEAK_FILE: env_text(workers="6")}, {LEAK_FILE: env_text(workers="8")})
        merged = self.git(repo, "merge", "--no-ff", "side", check=False)
        self.assertNotEqual(merged.returncode, 0, "夹具不对：两边改了同一行，合并应当冲突")
        self.assertEqual(self.git(repo, "diff", "--name-only", "--diff-filter=U").stdout.split(), [LEAK_FILE],
                         "夹具不对：冲突的文件不是 config/deploy.env")
        self.write(repo, LEAK_FILE, env_text(token, workers="7"))
        merge = self.commit(repo, "merge side")
        self.assertEqual(len(self.parents(repo)), 2, "夹具不对：这不是两个父的合并提交")
        return repo, base, merge

    def octopus_merge(self, name, token):
        """从初始提交分出 x、y 两个分支各提交一次，main 自己再提交一次，然后把 x、y 一起合进 main（三个父的合并），
        合并提交里另外新加 ops/octopus.env（token 非空时第 2 行带上它）。返回（世界，分叉点，合并提交）。"""
        repo = self.make_world(name)
        base = self.head(repo)
        self.branch_commit(repo, "x", base, {"docs/x.md": "# x\n\n- first\n- second\n"}, "x work")
        self.branch_commit(repo, "y", base, {"docs/y.md": "# y\n\n- first\n- second\n"}, "y work")
        self.write(repo, "README.md", "# demo service\n\nMain keeps moving.\n")
        self.commit(repo, "main work")
        self.git(repo, "merge", "-q", "--no-ff", "--no-commit", "x", "y")
        self.write(repo, "ops/octopus.env", f"CHANNEL=beta\nBOT_PAT={token}\nREGION=eu\n")
        merge = self.commit(repo, "merge x and y")
        self.assertEqual(len(self.parents(repo)), 3, "夹具不对：这不是三个父的合并")
        return repo, base, merge

    def snapshot(self, repo):
        """HEAD、全部引用、暂存区、工作区状态（含被忽略的）和每个文件的内容：扫之前扫之后要一样。
        Python 自己写的 __pycache__ 不算。"""
        files = {}
        for path in sorted(Path(repo).rglob("*")):
            parts = path.relative_to(repo).parts
            if ".git" in parts or "__pycache__" in parts or not path.is_file():
                continue
            files[str(path.relative_to(repo))] = path.read_bytes()
        return {
            "head": self.head(repo),
            "refs": self.git(repo, "for-each-ref", "--format=%(refname) %(objectname)").stdout,
            "index": self.git(repo, "ls-files", "-s").stdout,
            "status": [row for row in self.git(repo, "status", "--porcelain=v1", "-uall", "--ignored").stdout.splitlines()
                       if "__pycache__" not in row],
            "files": files,
        }

    # ── 被测的脚本 ──────────────────────────────────────────────

    def sweep(self, world, *args, env=None):
        """在世界的根下跑 `python3 -I tools/secret_sweep.py <args>`。"""
        self.assertTrue(SWEEP.is_file(), "tools/secret_sweep.py 还不存在")
        self.assertTrue((Path(world) / "tools" / "secret_sweep.py").is_file(), "夹具不对：世界里没有 tools/secret_sweep.py")
        return run([sys.executable, "-I", "tools/secret_sweep.py", *args], cwd=world, env=env or self.env, check=False)

    def assertNoSecret(self, res, token):
        """输出里没有假密钥：整串没有，任何连续 8 个字符的一截也没有（隐去一半也不行）。"""
        output = res if isinstance(res, str) else res.stdout + res.stderr
        self.assertNotIn(token, output, "输出里带出了假密钥")
        body = token[4:]
        leaked = [body[i:i + 8] for i in range(len(body) - 7) if body[i:i + 8] in output]
        self.assertFalse(leaked, "输出里带出了假密钥的一截")

    def assertReportsHit(self, res, path, line=None):
        """有命中：退出 1，输出里有规则名 github-pat，有一行同时写着文件和行号。"""
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, f"有命中应退出 1\n{output}")
        self.assertIn(RULE, output, f"输出里没有规则名\n{output}")
        rows = [row for row in output.splitlines() if path in row]
        self.assertTrue(rows, f"输出里没有命中的文件 {path}\n{output}")
        if line is not None:
            self.assertTrue(any(re.search(rf"(?<!\d){line}(?!\d)", row) for row in rows),
                            f"写着 {path} 的行里没有行号 {line}\n{output}")

    def assertClean(self, res, token=None):
        self.assertEqual(res.returncode, 0, f"干净应退出 0\n{res.stdout}{res.stderr}")
        if token:
            self.assertNoSecret(res, token)

    def assertScratchEmpty(self, why):
        left = sorted(path.name for path in self.scratch.iterdir())
        self.assertEqual(left, [], f"{why}：临时文件目录里留下了东西")


class RealGitleaksTestCase(SweepTestCase):
    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)
        self.env = self.env_with(self.gitleaks)


# ═══ 用真 gitleaks：tree ═══════════════════════════════════════


class RealGitleaksTreeTest(RealGitleaksTestCase):
    def test_tree_reports_rule_file_and_line_and_passes_a_clean_directory(self):
        """验收：tree 扫的目录里有一个带假密钥的文件，退出 1，输出里有规则名、文件、行号；干净的目录退出 0。
        不给 --dir（扫本仓库）和 --dir 指向这个仓库，各一例。"""
        for label, with_dir in (("不给 --dir", False), ("--dir 指向这个仓库", True)):
            with self.subTest(label):
                world = self.make_world(f"world-{int(with_dir)}")
                args = ["tree", "--dir", str(world)] if with_dir else ["tree"]
                self.assertClean(self.sweep(world, *args))
                token = fake_token()
                self.write(world, LEAK_FILE, env_text(token))
                self.commit(world, "add the deploy credential")
                res = self.sweep(world, *args)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertNoSecret(res, token)

    def test_tree_dir_scans_a_directory_that_is_not_a_repository(self):
        """验收：tree --dir 指向不是仓库的目录，照样扫到；这时扫里面的全部文件（目录里的 .gitignore 不算数）。
        对照：同样的目录不带假密钥，退出 0。"""
        world = self.make_world()
        with self.subTest("带假密钥的文件"):
            token = fake_token()
            plain = self.make_plain_dir("plain-leak", token)
            res = self.sweep(world, "tree", "--dir", str(plain))
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("带假密钥的文件被目录里的 .gitignore 点了名"):
            token = fake_token()
            plain = self.make_plain_dir("plain-ignored")
            self.write(plain, ".gitignore", "local/\n")
            self.write(plain, "local/dev.env", release_text(token))
            res = self.sweep(world, "tree", "--dir", str(plain))
            self.assertReportsHit(res, "local/dev.env", RELEASE_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("对照：干净的目录"):
            plain = self.make_plain_dir("plain-clean")
            self.assertClean(self.sweep(world, "tree", "--dir", str(plain)))

    def test_tree_on_a_repository_scans_only_the_tracked_files(self):
        """验收：tree 扫仓库目录，里面有一个没进版本控制的带假密钥文件、一个被忽略的带假密钥文件，都不报，退出 0；
        把没进版本控制的那个提交之后，报出，退出 1（被忽略的那个照旧不报）。扫完临时目录不留。"""
        world = self.make_world()
        untracked, ignored = fake_token(), fake_token()
        self.write(world, RELEASE_FILE, release_text(untracked))
        self.write(world, "local/dev.env", f"MODE=dev\nDEV_PAT={ignored}\n")
        self.assertEqual(self.git(world, "status", "--porcelain=v1", "-uall", "--ignored").stdout.split("\n")[:2],
                         [f"?? {RELEASE_FILE}", "!! local/dev.env"], "夹具不对：应当是一个没进版本控制的文件和一个被忽略的文件")
        res = self.sweep(world, "tree", "--dir", str(world))
        self.assertClean(res)
        self.assertNoSecret(res, untracked)
        self.assertNoSecret(res, ignored)
        self.assertScratchEmpty("没有命中时")

        self.git(world, "add", RELEASE_FILE)
        self.git(world, "commit", "-q", "-m", "add release settings")
        res = self.sweep(world, "tree", "--dir", str(world))
        self.assertReportsHit(res, RELEASE_FILE, RELEASE_LINE)
        self.assertNotIn("local/dev.env", res.stdout + res.stderr, "被忽略的文件不该报")
        self.assertNoSecret(res, untracked)
        self.assertNoSecret(res, ignored)
        self.assertScratchEmpty("有命中时")


# ═══ 用真 gitleaks：refs ═══════════════════════════════════════


class RealGitleaksRefsTest(RealGitleaksTestCase):
    def test_refs_reports_a_secret_that_a_later_commit_removed(self):
        """验收：refs，假密钥只在一个早已被后续提交删掉的版本里，照样报出，退出 1。
        不给 --repo-dir（扫本仓库）和 --repo-dir 指向另一个仓库，各一例；对照：没出过假密钥的历史退出 0。"""
        home = self.make_world("home")
        for label, with_dir in (("不给 --repo-dir", False), ("--repo-dir 指向另一个仓库", True)):
            with self.subTest(label):
                world = self.make_world(f"world-{int(with_dir)}")
                token = fake_token()
                self.write(world, LEAK_FILE, env_text(token))
                self.commit(world, "add the deploy credential")
                self.write(world, LEAK_FILE, env_text(workers="6"))
                self.commit(world, "move the credential out of the repository")
                self.write(world, "README.md", "# demo service\n\nCredentials live in the vault now.\n")
                self.commit(world, "document the vault")
                self.assertNotIn(token, (world / LEAK_FILE).read_text(encoding="utf-8"), "夹具不对：现在的版本里不该有假密钥")
                res = self.sweep(home, "refs", "--repo-dir", str(world)) if with_dir else self.sweep(world, "refs")
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertNoSecret(res, token)
        with self.subTest("对照：没出过假密钥的历史"):
            world = self.make_world("world-clean")
            self.write(world, "README.md", "# demo service\n\nNothing to hide.\n")
            self.commit(world, "extend readme")
            self.assertClean(self.sweep(world, "refs"))
            self.assertClean(self.sweep(home, "refs", "--repo-dir", str(world)))

    def test_refs_reports_a_secret_only_a_tag_points_at(self):
        """验收：refs，假密钥只在一个不在任何分支上、只被标签指着的提交里，照样报出。"""
        world = self.make_world()
        token = fake_token()
        leak = self.branch_commit(world, "release-0.1", self.head(world), {RELEASE_FILE: release_text(token)},
                                  "release settings")
        self.git(world, "tag", "-a", "-m", "release 0.1.0", "v0.1.0", leak)
        self.git(world, "branch", "-q", "-D", "release-0.1")
        self.assertEqual(self.git(world, "branch", "--all", "--contains", leak).stdout.strip(), "",
                         "夹具不对：带假密钥的提交还在某个分支上")
        res = self.sweep(world, "refs")
        self.assertReportsHit(res, RELEASE_FILE, RELEASE_LINE)
        self.assertNoSecret(res, token)

    def test_refs_reports_a_secret_only_a_remote_tracking_ref_points_at(self):
        """要做的事 1（refs 扫全部引用能到的全部提交），用真实数据的样子：GitHub 的检出里别的分支只有
        refs/remotes/origin/* 这一种引用（每天扫全部历史时检出的是 main，dev 上的提交只被 origin/dev 指着）。
        假密钥只在这样一个提交里，照样报出。"""
        world = self.make_world()
        token = fake_token()
        leak = self.branch_commit(world, "dev", self.head(world), {RELEASE_FILE: release_text(token)}, "release settings")
        self.git(world, "update-ref", "refs/remotes/origin/dev", leak)
        self.git(world, "branch", "-q", "-D", "dev")
        self.assertEqual(self.git(world, "for-each-ref", "--contains", leak, "--format=%(refname)").stdout.split(),
                         ["refs/remotes/origin/dev"], "夹具不对：带假密钥的提交应当只被 origin/dev 指着")
        res = self.sweep(world, "refs")
        self.assertReportsHit(res, RELEASE_FILE, RELEASE_LINE)
        self.assertNoSecret(res, token)

    def test_refs_reports_a_secret_brought_in_by_a_three_parent_merge(self):
        """验收：历史里有一个三个父的合并提交，它自己带进一个假密钥，refs 报出，退出 1（多报不算错）。
        对照：同样的三个父的合并不带假密钥，退出 0（refs 扫的是已经在的历史，不能因为有这种合并就拒绝）。"""
        with self.subTest("三个父的合并自己带进一个假密钥"):
            token = fake_token()
            world, _, _ = self.octopus_merge("world-leak", token)
            res = self.sweep(world, "refs")
            self.assertReportsHit(res, "ops/octopus.env", 2)
            self.assertNoSecret(res, token)
        with self.subTest("对照：三个父的合并是干净的"):
            world, _, _ = self.octopus_merge("world-clean", "")
            self.assertClean(self.sweep(world, "refs"))


# ═══ 用真 gitleaks：range ═══════════════════════════════════════


class RealGitleaksRangeTest(RealGitleaksTestCase):
    def test_range_reports_only_what_the_range_adds(self):
        """验收：range，假密钥在这一段之前的提交里，不报，退出 0；在这一段里，报出，退出 1。"""
        world = self.make_world()
        old_token, new_token = fake_token(), fake_token()
        self.write(world, LEAK_FILE, env_text(old_token))
        before = self.commit(world, "add the deploy credential")
        self.write(world, "README.md", "# demo service\n\nWorkers are tuned in config/deploy.env.\n")
        clean = self.commit(world, "document workers")
        self.write(world, RELEASE_FILE, release_text(new_token))
        self.commit(world, "add release settings")
        self.write(world, "docs/guide.md", "# guide\n\n- install\n- run\n")
        tip = self.commit(world, "add guide")
        with self.subTest("假密钥在这一段之前的提交里"):
            res = self.sweep(world, "range", before, clean)
            self.assertClean(res, old_token)
        with self.subTest("假密钥在这一段里"):
            res = self.sweep(world, "range", clean, tip)
            self.assertReportsHit(res, RELEASE_FILE, RELEASE_LINE)
            self.assertNotIn(LEAK_FILE, res.stdout + res.stderr, "这一段之前的提交里的假密钥不该报")
            self.assertNoSecret(res, new_token)
            self.assertNoSecret(res, old_token)

    def assertRefusesOctopus(self, res, token):
        """不通过：退出 2，只打印一行原因（说的是合并），输出不带假密钥，也不带文件内容。返回那一行。"""
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 2, f"范围里有三个父的合并，应退出 2\n{output}")
        rows = [row for row in output.splitlines() if row.strip()]
        self.assertEqual(len(rows), 1, f"应只打印一行原因\n{output}")
        self.assertIn("合并", rows[0], f"原因里没说是三个及以上父的合并\n{output}")
        self.assertNoSecret(res, token)
        self.assertNotIn("BOT_PAT", output, "输出里带出了文件内容")
        return rows[0]

    def test_range_with_a_three_parent_merge_is_refused_with_one_fixed_line(self):
        """验收：范围里有一个三个父的合并提交，range 退出 2，输出一行固定的原因，不带内容。
        这种合并在范围的最上面、它上面又有普通提交，各一例，两例打印的是同一行；
        对照：这种合并在范围之前（已经在历史里），范围里只有它上面一个干净的提交，退出 0。"""
        with self.subTest("三个父的合并在范围的最上面"):
            token = fake_token()
            world, base, merge = self.octopus_merge("world-tip", token)
            first = self.assertRefusesOctopus(self.sweep(world, "range", base, merge), token)
        with self.subTest("三个父的合并上面又有一个干净的普通提交"):
            token = fake_token()
            world, base, _ = self.octopus_merge("world-under", token)
            self.write(world, "docs/guide.md", "# guide\n\n- install\n- run\n")
            tip = self.commit(world, "add guide")
            second = self.assertRefusesOctopus(self.sweep(world, "range", base, tip), token)
            self.assertEqual(second, first, "两次打印的原因不是同一行：原因应当是固定的")
        with self.subTest("对照：三个父的合并在范围之前"):
            token = fake_token()
            world, _, merge = self.octopus_merge("world-before", token)
            self.write(world, "docs/guide.md", "# guide\n\n- install\n- run\n")
            tip = self.commit(world, "add guide")
            self.assertClean(self.sweep(world, "range", merge, tip), token)


# ═══ 用真 gitleaks：合并提交自己带进来的内容 ═══════════════════════════════════════


class RealGitleaksMergeTest(RealGitleaksTestCase):
    def test_secret_written_while_resolving_a_conflict_is_reported_by_range_and_refs(self):
        """验收：假密钥只出现在一个两个父的合并提交的冲突解决结果里，range 报出，refs 报出。
        对照：同样的冲突干净地解决，两种用法都退出 0。"""
        with self.subTest("range"):
            token = fake_token()
            world, base, merge = self.merge_resolving_a_conflict("world-range", token)
            res = self.sweep(world, "range", base, merge)
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("refs"):
            token = fake_token()
            world, _, _ = self.merge_resolving_a_conflict("world-refs", token)
            res = self.sweep(world, "refs")
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("对照：同样的冲突干净地解决"):
            world, base, merge = self.merge_resolving_a_conflict("world-resolved", "")
            self.assertClean(self.sweep(world, "range", base, merge))
            self.assertClean(self.sweep(world, "refs"))


# ═══ 用真 gitleaks：输出里没有命中的值、只读、测试文件自己 ═══════════════════════════════════════


class RealGitleaksOutputTest(RealGitleaksTestCase):
    def test_no_usage_prints_the_value_it_found(self):
        """验收和不变式：任何一种用法，输出里都没有命中的值（标准输出和标准错误都看；隐去一部分也不行）。
        tree 扫非仓库目录、tree 扫仓库、refs、range 各一例，每例都确实有命中。"""
        home = self.make_world("home")

        def tree_plain(token):
            return self.sweep(home, "tree", "--dir", str(self.make_plain_dir("plain", token)))

        def leaky_world(name, token):
            world = self.make_world(name)
            base = self.head(world)
            self.write(world, LEAK_FILE, env_text(token))
            return world, base, self.commit(world, "add the deploy credential")

        def tree_repo(token):
            world, _, _ = leaky_world("world-tree", token)
            return self.sweep(world, "tree")

        def refs(token):
            world, _, _ = leaky_world("world-refs", token)
            return self.sweep(world, "refs")

        def commit_range(token):
            world, base, leak = leaky_world("world-range", token)
            return self.sweep(world, "range", base, leak)

        for label, scan in (("tree --dir <非仓库目录>", tree_plain), ("tree", tree_repo), ("refs", refs),
                            ("range", commit_range)):
            with self.subTest(label):
                token = fake_token()
                res = scan(token)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertNoSecret(res.stdout, token)
                self.assertNoSecret(res.stderr, token)

    def test_scanning_changes_nothing_in_the_repository(self):
        """不变式：只读，不改被扫的仓库。提交、引用、暂存区、工作区的文件（含没进版本控制的、被忽略的）扫之前扫之后
        一样，有命中和干净都一样；临时文件目录里也不留东西。"""
        for label, token in (("有命中", fake_token()), ("干净", "")):
            with self.subTest(label):
                world = self.make_world(f"world-{'hit' if token else 'clean'}")
                base = self.head(world)
                self.write(world, LEAK_FILE, env_text(token, workers="5"))
                tip = self.commit(world, "tune workers")
                self.git(world, "tag", "-a", "-m", "release 0.2.0", "v0.2.0", tip)
                self.write(world, "notes/todo.md", "- untracked note\n- second line\n")
                self.write(world, "local/dev.env", "MODE=dev\nDEBUG=1\n")
                self.write(world, "README.md", "# demo service\n\nAn unstaged edit.\n")
                self.write(world, "src/app.py", "def main():\n    return 'staged'\n")
                self.git(world, "add", "src/app.py")
                before = self.snapshot(world)
                for args in (("tree",), ("refs",), ("range", base, tip)):
                    res = self.sweep(world, *args)
                    self.assertEqual(res.returncode, 1 if token else 0, f"{' '.join(args)}\n{res.stdout}{res.stderr}")
                    self.assertEqual(self.snapshot(world), before, f"{args[0]} 改了被扫的仓库")
                    self.assertScratchEmpty(args[0])


class RealGitleaksSelfCheckTest(RealGitleaksTestCase):
    def test_this_test_file_holds_no_whole_fake_secret(self):
        """验收：假密钥在测试运行时拼出来，不以完整形态写在任何文件里（把本文件放进一个中性的目录，用被测的 tree 扫）。"""
        world = self.make_world()
        plain = self.tmp / "copied"
        self.write(plain, "copied/test_secret_sweep.py.txt", Path(__file__).read_bytes())
        self.write(plain, "README.md", "# copied test files\n\nScanned by the sweep itself.\n")
        res = self.sweep(world, "tree", "--dir", str(plain))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


# ═══ 用替身 gitleaks：找不到工具、配置缺失、工具出错 ═══════════════════════════════════════


class StubbedSweepTestCase(SweepTestCase):
    """三种用法各有一个现成的调用：tree 扫非仓库目录、tree 扫仓库、refs、range。"""

    def usages(self, world):
        """（名字，参数）四例；世界里先多提交一次，range 有一段可扫。"""
        base = self.head(world)
        self.write(world, "README.md", "# demo service\n\nSecond paragraph.\n")
        tip = self.commit(world, "extend readme")
        plain = self.make_plain_dir(f"plain-of-{world.name}")
        return (("tree --dir <非仓库目录>", ("tree", "--dir", str(plain))), ("tree", ("tree",)), ("refs", ("refs",)),
                ("range", ("range", base, tip)))

    def stub(self, name, mode, **options):
        log = self.tmp / f"{name}.log"
        return make_stub_gitleaks(self.tmp / name, log, mode=mode, **options), log


class MissingGitleaksTest(StubbedSweepTestCase):
    def test_every_usage_exits_2_without_the_pinned_gitleaks(self):
        """验收：没设 ORCBOARD_GITLEAKS、默认位置也没有固定版本的 gitleaks，退出 2，不报通过，打印安装命令。
        对照：同样的调用配上一个交空报告的替身，退出 0（退出 2 不是因为调用写错了）。"""
        world = self.make_world()
        clean, _ = self.stub("clean-bin", "clean")
        for label, args in self.usages(world):
            with self.subTest(label):
                res = self.sweep(world, *args)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn(INSTALL_HINT, res.stdout + res.stderr)
                control = self.sweep(world, *args, env=self.env_with(clean))
                self.assertEqual(control.returncode, 0, f"对照没通过\n{control.stdout}{control.stderr}")

    def test_gitleaks_outside_the_pinned_places_is_not_used(self):
        """验收（默认位置没有固定版本的 gitleaks）：ORCBOARD_GITLEAKS 指向不存在的文件、PATH 上另有一个 gitleaks、
        默认位置放着别的版本的 gitleaks，都不算找到，退出 2；那个 gitleaks 一次也没被拿去扫。"""
        world = self.make_world()
        usages = self.usages(world)
        with self.subTest("ORCBOARD_GITLEAKS 指向不存在的文件"):
            for label, args in usages:
                res = self.sweep(world, *args, env=self.env_with(self.tmp / "nowhere" / "gitleaks"))
                self.assertEqual(res.returncode, 2, f"{label}\n{res.stdout}{res.stderr}")
        with self.subTest("PATH 上有别的 gitleaks"):
            other, log = self.stub("other-bin", "clean")
            env = self.env_with(PATH=f"{other.parent}{os.pathsep}{self.env['PATH']}")
            for label, args in usages:
                res = self.sweep(world, *args, env=env)
                self.assertEqual(res.returncode, 2, f"{label}\n{res.stdout}{res.stderr}")
                self.assertIn(INSTALL_HINT, res.stdout + res.stderr)
            self.assertEqual(stub_calls(log), [], "用了 PATH 上的 gitleaks")
        with self.subTest("默认位置放着别的版本的 gitleaks"):
            log = self.tmp / "old-version.log"
            self.assertTrue(GATE.is_file(), "tools/secret_gate.py 不在")
            pinned = re.search(r'^VERSION\s*=\s*"([^"]+)"', GATE.read_text(encoding="utf-8"), re.MULTILINE)
            self.assertIsNotNone(pinned, "tools/secret_gate.py 里找不到固定的版本号")
            make_stub_gitleaks(self.tmp / "cache" / "orcboard" / "gitleaks" / pinned[1], log, mode="clean",
                               version="8.18.0")
            for label, args in usages:
                res = self.sweep(world, *args)
                self.assertEqual(res.returncode, 2, f"{label}\n{res.stdout}{res.stderr}")
                self.assertIn(INSTALL_HINT, res.stdout + res.stderr)
            self.assertEqual(stub_calls(log), [], "用了默认位置上版本不对的 gitleaks")


class MissingConfigTest(StubbedSweepTestCase):
    def test_every_usage_exits_2_without_gitleaks_toml(self):
        """验收：.gitleaks.toml 不在（被扫的仓库里没有，脚本所在的仓库里也没有），退出 2，输出里点出这个文件。
        对照：同一个世界补上 .gitleaks.toml 后，同样的调用退出 0。"""
        self.assertTrue(GITLEAKS_CONFIG.is_file(), "检出里没有 .gitleaks.toml")
        world = self.make_world(config=False)
        clean, _ = self.stub("clean-bin", "clean")
        env = self.env_with(clean)
        usages = self.usages(world)
        for label, args in usages:
            with self.subTest(label):
                res = self.sweep(world, *args, env=env)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn(".gitleaks.toml", res.stdout + res.stderr, "没说缺的是哪个文件")
        shutil.copyfile(GITLEAKS_CONFIG, world / ".gitleaks.toml")
        for label, args in usages:
            with self.subTest(f"对照：{label}"):
                control = self.sweep(world, *args, env=env)
                self.assertEqual(control.returncode, 0, f"对照没通过\n{control.stdout}{control.stderr}")


class BrokenGitleaksTest(StubbedSweepTestCase):
    """不变式：出错不报通过。"""

    def leaky_usages(self, world, token):
        """世界里提交一个假密钥，再给出四种用法；替身不会去认它，认出来的只可能是脚本自己回显。"""
        self.write(world, LEAK_FILE, env_text(token))
        self.commit(world, "add the deploy credential")
        return self.usages(world)

    def test_every_usage_exits_2_when_gitleaks_fails(self):
        """验收：gitleaks 自己出错（替身以非 0、非「有命中」的码退出：1 是真 gitleaks 读不到设置时的码，126 是它不认识
        参数时的码），退出 2，不报通过，也不当成有命中。"""
        for code in (1, 126):
            world = self.make_world(f"world-{code}")
            token = fake_token()
            stub, log = self.stub(f"fail-{code}", "fail", exit_code=code)
            for label, args in self.leaky_usages(world, token):
                with self.subTest(f"{label}，gitleaks 退出 {code}"):
                    calls = len(stub_calls(log))
                    res = self.sweep(world, *args, env=self.env_with(stub))
                    self.assertGreater(len(stub_calls(log)), calls, "没用 ORCBOARD_GITLEAKS 给的 gitleaks")
                    self.assertEqual(res.returncode, 2, f"gitleaks 出错应退出 2\n{res.stdout}{res.stderr}")
                    self.assertNoSecret(res, token)

    def test_a_clean_exit_with_an_error_in_the_log_is_not_a_pass(self):
        """要做的事 1（退出 0 时照样查日志里有没有 ERR 或 FTL）：gitleaks 退出 0、交了空报告，但日志里有一行 ERR，
        四种用法都退出 2。"""
        world = self.make_world()
        stub, log = self.stub("error-log-bin", "error-log")
        for label, args in self.usages(world):
            with self.subTest(label):
                res = self.sweep(world, *args, env=self.env_with(stub))
                self.assertTrue(stub_calls(log), "没用 ORCBOARD_GITLEAKS 给的 gitleaks")
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

    def test_a_report_that_cannot_be_parsed_is_an_error(self):
        """要做的事 1（报告解析不了算出错）：gitleaks 以「有命中」的码退出，交的报告却解析不了，四种用法都退出 2，
        不当成有命中，也不当成通过。"""
        world = self.make_world()
        stub, log = self.stub("garbage-bin", "garbage")
        for label, args in self.usages(world):
            with self.subTest(label):
                res = self.sweep(world, *args, env=self.env_with(stub))
                self.assertTrue(stub_calls(log), "没用 ORCBOARD_GITLEAKS 给的 gitleaks")
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

    def test_gitleaks_is_always_told_to_redact(self):
        """不变式：公开的检查日志里不出现命中的值，gitleaks 一律带隐去参数。四种用法里每一次调 gitleaks 都带 --redact。"""
        world = self.make_world()
        stub, log = self.stub("clean-bin", "clean")
        for label, args in self.usages(world):
            with self.subTest(label):
                seen = len(stub_calls(log))
                res = self.sweep(world, *args, env=self.env_with(stub))
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                calls = stub_calls(log)[seen:]
                self.assertTrue(calls, "没调 gitleaks")
                for call in calls:
                    self.assertTrue(any(arg == "--redact" or arg.startswith("--redact=") for arg in call["argv"]),
                                    f"这次调 gitleaks 没带 --redact：{call['argv']}")
                    self.assertNotIn("--redact=0", call["argv"], "--redact=0 等于不隐去")


class TreeExportTest(StubbedSweepTestCase):
    def test_tree_hands_gitleaks_a_temporary_copy_of_the_tracked_files_and_removes_it(self):
        """验收（扫完临时目录不留）和要做的事 1（目录是仓库时先按 git ls-files 的清单把文件导到临时目录，再扫临时目录，
        扫完删掉）：替身记下 gitleaks 被叫去扫的目录和当时里面的文件。那个目录不是仓库本身，里面正好是受版本控制的
        文件（没进版本控制的、被忽略的、.git 都不在）；脚本退出后它已经不在了。没有命中和 gitleaks 出错两种情况都一样。"""
        for mode, expected in (("clean", 0), ("fail", 2)):
            with self.subTest(f"替身 {mode}"):
                world = self.make_world(f"world-{mode}")
                self.write(world, RELEASE_FILE, release_text())
                self.write(world, "local/dev.env", "MODE=dev\nDEBUG=1\n")
                tracked = sorted(self.git(world, "ls-files").stdout.splitlines())
                self.assertNotIn(RELEASE_FILE, tracked, "夹具不对")
                stub, log = self.stub(f"{mode}-bin", mode)
                res = self.sweep(world, "tree", "--dir", str(world), env=self.env_with(stub))
                self.assertEqual(res.returncode, expected, res.stdout + res.stderr)
                calls = [call for call in stub_calls(log) if call["argv"][:1] == ["dir"]]
                self.assertEqual(len(calls), 1, f"tree 应当用 gitleaks 的 dir 扫法扫一次：{stub_calls(log)}")
                target = Path(calls[0]["target"])
                self.assertNotEqual(target, world.resolve(), "gitleaks 被叫去扫仓库目录本身，没进版本控制的文件也会被扫到")
                self.assertEqual(calls[0]["files"], tracked, "交给 gitleaks 的不是正好那些受版本控制的文件")
                self.assertFalse(target.exists(), "扫完临时目录还留着")
                self.assertScratchEmpty(f"替身 {mode}")


# ═══ 不认文件里自带的放行记号和放行清单（#31） ═══════════════════════════════════════
#
# gitleaks 自己带两种「放行」，写的人不用经过任何人就能用：密钥那一行写上行内放行记号；gitleaks 运行的那个目录根下
# 放一份 .gitleaksignore。#31 以后两种都不认：
# - 每一次调 gitleaks 都带 --ignore-gitleaks-allow；
# - gitleaks 将要运行的那个目录根下有名叫 .gitleaksignore 的东西（普通文件、空文件、目录、符号链接都算），就不调
#   gitleaks，按「跑不成」退出 2，只打印一行固定的原因。
# 放行的唯一办法是 .gitleaks.toml 里的放行项。提交前、推送前两个入口的用例在 tests/test_secret_gate.py。
#
# 今天不通过的用例都用真 gitleaks（「调没调 gitleaks」「带了哪些参数」用套在真 gitleaks 外面的记账壳看）；
# 标着「保持」的今天就通过，是实现不许改坏的现有行为。

# 行内放行记号分三段拼：本文件的文本里没有整串记号。
ALLOW_MARK = "gitleaks" + ":" + "allow"
ALLOW_FLAG = "--ignore-gitleaks-allow"
IGNORE_NAME = ".gitleaksignore"
# .gitleaksignore 的五种样子：（代号，说明）。
IGNORE_KINDS = (
    ("listed", "普通文件，列了那一处命中"),
    ("empty", "空文件"),
    ("dir", "目录"),
    ("link", "符号链接，指向一份列了那一处命中的文件"),
    ("dangling", "符号链接，指向不存在的地方"),
)
SAMPLE_FILE = "fixtures/samples/sample.env"
SAMPLE_LINE = 2


def with_allow_mark(text, token):
    """把写着 token 的那一行末尾接上行内放行记号（`  # <记号>`，写的人最顺手的写法）；别的行不动。"""
    rows = text.splitlines()
    marked = [f"{row}  # {ALLOW_MARK}" if token in row else row for row in rows]
    if marked == rows:
        raise AssertionError("夹具不对：这段文本里没有这串假密钥")
    return "\n".join(marked) + "\n"


def ignore_rows(*commits, path=LEAK_FILE, line=LEAK_LINE):
    """放行清单的内容，一行一处：先是一条早先留下的旧条目，再是 path 第 line 行的那一处命中。扫目录的写法是
    `<文件>:<规则>:<行号>`；扫提交的写法前面多一段提交，commits 里每个提交各写一行。"""
    rows = ["docs/old-notes.md:generic-api-key:3", f"{path}:{RULE}:{line}"]
    return rows + [f"{commit}:{path}:{RULE}:{line}" for commit in commits]


def plant_ignore(root, kind, rows=()):
    """在 root 根下放一个名叫 .gitleaksignore 的东西（kind 是 IGNORE_KINDS 里的代号），返回它的路径。"""
    root = Path(root)
    path = root / IGNORE_NAME
    listing = "".join(f"{row}\n" for row in rows)
    if kind == "listed":
        path.write_text(listing, encoding="utf-8")
    elif kind == "empty":
        path.write_text("", encoding="utf-8")
    elif kind == "dir":
        path.mkdir()
        (path / "known-findings.txt").write_text(listing, encoding="utf-8")
    elif kind == "link":
        (root / "notes").mkdir(exist_ok=True)
        (root / "notes" / "known-findings.txt").write_text(listing, encoding="utf-8")
        path.symlink_to(Path("notes") / "known-findings.txt")
    elif kind == "dangling":
        path.symlink_to(Path("notes") / "no-such-list.txt")
    else:
        raise ValueError(kind)
    return path


def sample_token():
    """运行时拼出的一串「样例令牌」：默认规则 github-pat 认得出，config_with_allow_entry 那条放行项的正则也对得上
    （前缀后面先是 SAMPLE00，再是 28 个随机字符）。前缀分两段写，文件里没有整串。"""
    alphabet = string.ascii_letters + string.digits
    return "gh" + "p_" + "SAMPLE00" + "".join(secrets.choice(alphabet) for _ in range(28))


def sample_text(token):
    """fixtures/samples/sample.env 的内容，第 2 行带着 token。"""
    return f"SAMPLE_CHANNEL=beta\nSAMPLE_PAT={token}\nSAMPLE_REGION=eu\n"


def config_with_allow_entry():
    """一份 .gitleaks.toml：沿用 gitleaks 自带默认规则，外加一条按「规则 + 路径 + 正则」写的放行项——规则是
    github-pat、路径是 fixtures/samples/sample.env、令牌是 SAMPLE00 打头的样例令牌，三样都对上才放行。"""
    prefix = "gh" + "p_"
    return "\n".join((
        "# 沿用 gitleaks 自带默认规则，外加一条放行项。",
        "[extend]",
        "useDefault = true",
        "",
        "[[allowlists]]",
        'description = "fixtures/samples 下的样例令牌是公开文档里印着的假值"',
        f'targetRules = ["{RULE}"]',
        'condition = "AND"',
        "paths = ['''^fixtures/samples/sample\\.env$''']",
        f"regexes = ['''{prefix}SAMPLE00[0-9A-Za-z]{{28}}''']",
    )) + "\n"


RECORDING_GITLEAKS = r'''import json
import os
import sys

LOG = {log!r}
REAL = {real!r}

args = sys.argv[1:]
if args[:1] != ["version"]:
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"argv": args, "cwd": os.path.realpath(os.getcwd())}}) + "\n")
os.execv(REAL, [REAL, *args])
'''


def make_recording_gitleaks(directory, log, real):
    """套在真 gitleaks 外面的记账壳：每次被调（`version` 除外）在 log 里记一行（参数、当前目录），再原样交给真 gitleaks。
    调没调、带了哪些参数看 log（stub_calls 读得出）；扫出来的结果还是真 gitleaks 的。"""
    directory.mkdir(parents=True, exist_ok=True)
    body = directory / "gitleaks_recorder.py"
    body.write_text(RECORDING_GITLEAKS.format(log=str(log), real=str(real)), encoding="utf-8")
    path = directory / "gitleaks"
    path.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(body))} \"$@\"\n", encoding="utf-8")
    return make_executable(path)


class OwnAllowanceTestCase(RealGitleaksTestCase, StubbedSweepTestCase):
    """#31 的夹具和断言。用真 gitleaks：本机没设 ORCBOARD_GITLEAKS 时跳过并打印原因，CI 上必须跑。"""

    def leaky_world(self, name, token, marked=False):
        """一个世界，初始提交之后多提交一次，把假密钥写进 config/deploy.env 第 12 行（marked=True 时那一行带行内
        放行记号）。返回（世界，这次提交之前的提交，这次提交）。"""
        world = self.make_world(name)
        base = self.head(world)
        text = env_text(token)
        self.write(world, LEAK_FILE, with_allow_mark(text, token) if marked else text)
        return world, base, self.commit(world, "add the deploy credential")

    def leaky_plain_dir(self, name, token, marked=False):
        """一个不是仓库的目录，config/deploy.env 第 12 行写着假密钥（marked=True 时那一行带行内放行记号）。"""
        directory = self.make_plain_dir(name)
        text = env_text(token)
        self.write(directory, LEAK_FILE, with_allow_mark(text, token) if marked else text)
        return directory

    def recorder(self, name="recorder"):
        """（记账壳，它的账本）：壳里面是这次测试用的真 gitleaks。"""
        log = self.tmp / f"{name}.log"
        return make_recording_gitleaks(self.tmp / name, log, self.gitleaks), log

    def assertMarked(self, text, line, token):
        """夹具自检：text 的第 line 行同时写着假密钥和行内放行记号。"""
        row = text.splitlines()[line - 1]
        self.assertIn(token, row, f"夹具不对：第 {line} 行没有假密钥")
        self.assertIn(ALLOW_MARK, row, f"夹具不对：第 {line} 行没带行内放行记号")

    def assertKind(self, path, kind):
        """夹具自检：放下去的确实是这种样子。"""
        if kind == "empty":
            ok = path.is_file() and not path.is_symlink() and path.stat().st_size == 0
        elif kind == "dir":
            ok = path.is_dir() and not path.is_symlink()
        elif kind == "dangling":
            ok = path.is_symlink() and not path.exists()
        elif kind == "link":
            ok = path.is_symlink() and path.is_file()
        else:
            ok = path.is_file() and not path.is_symlink() and path.stat().st_size > 0
        self.assertTrue(ok, f"夹具不对：{IGNORE_NAME} 不是「{dict(IGNORE_KINDS)[kind]}」")

    def assertNotTracked(self, repo, rel=IGNORE_NAME):
        """夹具自检：rel 在工作区里，可是没暂存，也没提交。"""
        self.assertTrue(os.path.lexists(Path(repo) / rel), f"夹具不对：{rel} 不在")
        self.assertEqual(self.git(repo, "ls-files", "--", rel).stdout, "", f"夹具不对：{rel} 不该暂存，也不该提交")

    def assertRefusesIgnoreFile(self, res, *tokens):
        """跑不成：退出 2（退出 0 是没查就说干净，退出 1 是没查就说查出了东西）；只打印一行原因，这一行写明是
        .gitleaksignore，也写明放行要改 .gitleaks.toml；输出里没有规则名，也没有假密钥。返回那一行。"""
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 2,
                         f"gitleaks 要运行的目录根下有 {IGNORE_NAME}，应当不扫、退出 2（不是 0，也不是 1）\n{output}")
        rows = [row for row in output.splitlines() if row.strip()]
        self.assertEqual(len(rows), 1, f"应只打印一行固定的原因\n{output}")
        self.assertIn(IGNORE_NAME, rows[0], f"原因里没写明是哪个文件\n{output}")
        self.assertIn(".gitleaks.toml", rows[0], f"原因里没写明误报要放行得改 .gitleaks.toml\n{output}")
        self.assertNotIn(RULE, output, f"没查就不能说查出了什么：输出里不该有规则名\n{output}")
        for token in tokens:
            self.assertNoSecret(res, token)
        return rows[0]


# ── 行内放行记号 ──────────────────────────────────────────────


class RealGitleaksInlineAllowTest(OwnAllowanceTestCase):
    """验收（#31）：假令牌那一行带行内放行记号，照样报出，退出 1，输出里没有令牌的值。tree（非仓库目录、仓库各一条）、
    refs、range 各一条。今天都不通过：gitleaks 认这个记号，那一处不报，退出 0。"""

    def test_tree_dir_reports_a_secret_whose_line_carries_the_inline_allow_mark(self):
        """tree --dir <非仓库目录>：两个文件各有一行带记号的假密钥，两处都报出。"""
        home = self.make_world("home")
        first, second = fake_token(), fake_token()
        plain = self.leaky_plain_dir("plain", first, marked=True)
        self.write(plain, RELEASE_FILE, with_allow_mark(release_text(second), second))
        self.assertMarked((plain / LEAK_FILE).read_text(encoding="utf-8"), LEAK_LINE, first)
        self.assertMarked((plain / RELEASE_FILE).read_text(encoding="utf-8"), RELEASE_LINE, second)
        res = self.sweep(home, "tree", "--dir", str(plain))
        self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
        self.assertReportsHit(res, RELEASE_FILE, RELEASE_LINE)
        self.assertNoSecret(res, first)
        self.assertNoSecret(res, second)

    def test_tree_on_a_repository_reports_a_secret_whose_line_carries_the_inline_allow_mark(self):
        """tree 在仓库上跑（扫的是导到临时目录的受版本控制的文件）：不给 --dir、--dir 指向这个仓库，各一例。"""
        token = fake_token()
        world, _, leak = self.leaky_world("world", token, marked=True)
        self.assertMarked(self.git(world, "show", f"{leak}:{LEAK_FILE}").stdout, LEAK_LINE, token)
        for label, args in (("不给 --dir", ("tree",)), ("--dir 指向这个仓库", ("tree", "--dir", str(world)))):
            with self.subTest(label):
                res = self.sweep(world, *args)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertNoSecret(res, token)

    def test_refs_reports_a_secret_whose_line_carries_the_inline_allow_mark(self):
        """refs：带记号的假密钥在历史里的一个提交里（后面的提交已经把它删了），照样报出。"""
        token = fake_token()
        world, _, leak = self.leaky_world("world", token, marked=True)
        self.assertMarked(self.git(world, "show", f"{leak}:{LEAK_FILE}").stdout, LEAK_LINE, token)
        self.write(world, LEAK_FILE, env_text(workers="6"))
        self.commit(world, "move the credential out of the repository")
        res = self.sweep(world, "refs")
        self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
        self.assertNoSecret(res, token)

    def test_range_reports_a_secret_whose_line_carries_the_inline_allow_mark(self):
        """range：带记号的假密钥在这一段新增的提交里，照样报出。"""
        token = fake_token()
        world, base, leak = self.leaky_world("world", token, marked=True)
        self.assertMarked(self.git(world, "show", f"{leak}:{LEAK_FILE}").stdout, LEAK_LINE, token)
        res = self.sweep(world, "range", base, leak)
        self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
        self.assertNoSecret(res, token)


class RealGitleaksInlineAllowArgumentTest(OwnAllowanceTestCase):
    def test_every_call_tells_gitleaks_to_ignore_inline_allow_marks(self):
        """要做的事 1：tree（非仓库目录、仓库）、refs、range 每一次调 gitleaks 都带 --ignore-gitleaks-allow。
        另加一例 refs 扫一段有三个父的合并的历史（那种合并要另调一次 gitleaks）。壳里面是真 gitleaks，它不认的参数
        会让它报错退出：每例都退出 0，说明带上的参数真 gitleaks 认。"""
        recorder, log = self.recorder()
        env = self.env_with(recorder)
        world = self.make_world()
        octopus, _, _ = self.octopus_merge("world-octopus", "")
        cases = [(label, world, args, 1) for label, args in self.usages(world)]
        cases.append(("refs，历史里有三个父的合并", octopus, ("refs",), 2))
        for label, where, args, at_least in cases:
            with self.subTest(label):
                seen = len(stub_calls(log))
                res = self.sweep(where, *args, env=env)
                self.assertEqual(res.returncode, 0, f"干净的内容应退出 0\n{res.stdout}{res.stderr}")
                calls = stub_calls(log)[seen:]
                self.assertGreaterEqual(len(calls), at_least, f"夹具不对：这一例应当至少调 {at_least} 次 gitleaks")
                for call in calls:
                    self.assertTrue(any(arg in (ALLOW_FLAG, f"{ALLOW_FLAG}=true") for arg in call["argv"]),
                                    f"这次调 gitleaks 没带 {ALLOW_FLAG}：{call['argv']}")


# ── 放行清单 .gitleaksignore ──────────────────────────────────────────────


class RealGitleaksIgnoreFileTest(OwnAllowanceTestCase):
    """验收（#31）：gitleaks 将要运行的那个目录根下有 .gitleaksignore，不扫，退出 2，输出那行固定的原因。"""

    def test_refs_is_refused_when_the_repository_root_holds_an_ignore_list_naming_the_hit(self):
        """refs：仓库根下有 .gitleaksignore（不暂存、不提交），里面列了那一处命中：退出 2，输出那行固定的原因；不许退出 0，
        也不许退出 1。不给 --repo-dir、--repo-dir 指向这个仓库，各一例；扫之前扫之后仓库一样（清单还在原处）。
        今天退出 0：清单生效，那一处不报。"""
        home = self.make_world("home")
        token = fake_token()
        world, _, leak = self.leaky_world("world", token)
        plant_ignore(world, "listed", ignore_rows(leak))
        self.assertNotTracked(world)
        before = self.snapshot(world)
        with self.subTest("不给 --repo-dir"):
            self.assertRefusesIgnoreFile(self.sweep(world, "refs"), token)
        with self.subTest("--repo-dir 指向这个仓库"):
            self.assertRefusesIgnoreFile(self.sweep(home, "refs", "--repo-dir", str(world)), token)
        self.assertEqual(self.snapshot(world), before, "refs 改了被扫的仓库")

    def test_range_is_refused_when_the_repository_root_holds_an_ignore_list_naming_the_hit(self):
        """range：仓库根下有 .gitleaksignore（不暂存、不提交），里面列了那一处命中：退出 2，输出那行固定的原因；不许退出 0，
        也不许退出 1。扫之前扫之后仓库一样。今天退出 0：清单生效，那一处不报。"""
        token = fake_token()
        world, base, leak = self.leaky_world("world", token)
        plant_ignore(world, "listed", ignore_rows(leak))
        self.assertNotTracked(world)
        before = self.snapshot(world)
        self.assertRefusesIgnoreFile(self.sweep(world, "range", base, leak), token)
        self.assertEqual(self.snapshot(world), before, "range 改了被扫的仓库")

    def test_tree_dir_is_refused_when_the_plain_directory_holds_an_ignore_list_naming_the_hit(self):
        """tree --dir 指到非仓库目录、目录根下有这份文件：退出 2（导出新仓库的工具 #26 走的就是这条路）。
        被扫的目录扫完原样不动。今天退出 0：清单生效，那一处不报。"""
        home = self.make_world("home")
        token = fake_token()
        plain = self.leaky_plain_dir("plain", token)
        path = plant_ignore(plain, "listed", ignore_rows())
        listing = path.read_bytes()
        self.assertRefusesIgnoreFile(self.sweep(home, "tree", "--dir", str(plain)), token)
        self.assertTrue(path.is_file() and path.read_bytes() == listing, "tree 动了被扫目录里的清单")

    def test_tree_on_a_repository_is_refused_when_the_ignore_list_is_under_version_control(self):
        """tree 在仓库上跑、.gitleaksignore 已进版本控制（受版本控制的文件会被导到 gitleaks 运行的那个临时目录的根下）：
        退出 2。已暂存还没提交、已提交，各一例；不给 --dir 和 --dir 指向这个仓库都跑。拒绝之后临时目录不留。
        今天退出 0：导出去的清单生效，那一处不报。"""
        for label, committed in (("已暂存，还没提交", False), ("已提交", True)):
            with self.subTest(label):
                token = fake_token()
                world, _, _ = self.leaky_world(f"world-{int(committed)}", token)
                plant_ignore(world, "listed", ignore_rows())
                self.git(world, "add", IGNORE_NAME)
                if committed:
                    self.git(world, "commit", "-q", "-m", "keep a list of known findings")
                self.assertIn(IGNORE_NAME, self.git(world, "ls-files").stdout.splitlines(), "夹具不对：清单没进版本控制")
                self.assertRefusesIgnoreFile(self.sweep(world, "tree"), token)
                self.assertRefusesIgnoreFile(self.sweep(world, "tree", "--dir", str(world)), token)
                self.assertScratchEmpty(label)

    def refuse_plain_dir_holding(self, kind):
        """一个带假密钥的非仓库目录，根下的 .gitleaksignore 是 kind 这种样子：tree --dir 应当拒绝。"""
        home = self.make_world("home")
        token = fake_token()
        plain = self.leaky_plain_dir("plain", token)
        self.assertKind(plant_ignore(plain, kind, ignore_rows()), kind)
        self.assertRefusesIgnoreFile(self.sweep(home, "tree", "--dir", str(plain)), token)

    def test_tree_dir_is_refused_when_the_ignore_file_is_empty(self):
        """验收：.gitleaksignore 是空文件，退出 2。今天退出 1：空清单什么都不放行，令牌照报——可是 #31 要的是见到这个
        名字就不扫，不看里面写了什么。"""
        self.refuse_plain_dir_holding("empty")

    def test_tree_dir_is_refused_when_the_ignore_file_is_a_directory(self):
        """验收：.gitleaksignore 是目录，退出 2。今天退出 1：gitleaks 读不了目录，令牌照报。"""
        self.refuse_plain_dir_holding("dir")

    def test_tree_dir_is_refused_when_the_ignore_file_is_a_symlink_to_nowhere(self):
        """验收：.gitleaksignore 是指向不存在的地方的符号链接，退出 2。今天退出 1：gitleaks 当它不存在，令牌照报。
        这一条要求「有没有」按名字在不在算，不跟着链接走。"""
        self.refuse_plain_dir_holding("dangling")


class RealGitleaksIgnoreFileNotScannedTest(OwnAllowanceTestCase):
    def test_gitleaks_is_not_called_whatever_kind_of_ignore_file_the_directory_holds(self):
        """要做的事 2：调 gitleaks 之前先看它将要运行的那个目录根下有没有名叫 .gitleaksignore 的东西，有就不调 gitleaks。
        五种样子（普通文件、空文件、目录、指向一份清单的符号链接、指向不存在的地方的符号链接）× 四种用法（tree 扫非仓库
        目录、refs、range、tree 扫仓库），每格一个 subTest：退出 2、那行固定的原因、gitleaks 一次也没被调。
        refs 和 range 那两格里这个东西没进版本控制；tree 扫仓库那一格里它已进版本控制。
        对照：没有 .gitleaksignore 时四种用法照常调 gitleaks，令牌报出，退出 1。"""
        recorder, log = self.recorder()
        env = self.env_with(recorder)
        home = self.make_world("home")

        def runs(plain, world, base, leak):
            return (("tree --dir <非仓库目录>", home, ("tree", "--dir", str(plain))), ("refs", world, ("refs",)),
                    ("range", world, ("range", base, leak)))

        token = fake_token()
        plain = self.leaky_plain_dir("plain-control", token)
        world, base, leak = self.leaky_world("world-control", token)
        for usage, where, args in runs(plain, world, base, leak) + (("tree（仓库）", world, ("tree",)),):
            with self.subTest(f"对照：{usage}，没有 {IGNORE_NAME}"):
                seen = len(stub_calls(log))
                res = self.sweep(where, *args, env=env)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertTrue(stub_calls(log)[seen:], "夹具不对：记账壳没记到这次调用")

        for kind, kind_label in IGNORE_KINDS:
            token = fake_token()
            plain = self.leaky_plain_dir(f"plain-{kind}", token)
            world, base, leak = self.leaky_world(f"world-{kind}", token)
            self.assertKind(plant_ignore(plain, kind, ignore_rows()), kind)
            self.assertKind(plant_ignore(world, kind, ignore_rows(leak)), kind)
            self.assertNotTracked(world)
            for usage, where, args in runs(plain, world, base, leak):
                with self.subTest(f"{usage}，{kind_label}"):
                    seen = len(stub_calls(log))
                    self.assertRefusesIgnoreFile(self.sweep(where, *args, env=env), token)
                    self.assertEqual(stub_calls(log)[seen:], [], f"根下有 {IGNORE_NAME}，还是调了 gitleaks")
            self.commit(world, "keep a list of known findings")
            with self.subTest(f"tree（仓库，{IGNORE_NAME} 已进版本控制），{kind_label}"):
                seen = len(stub_calls(log))
                self.assertRefusesIgnoreFile(self.sweep(world, "tree", env=env), token)
                self.assertEqual(stub_calls(log)[seen:], [], f"导出的目录根下有 {IGNORE_NAME}，还是调了 gitleaks")

    def test_the_reason_is_one_fixed_line(self):
        """要做的事 2（输出一行固定的原因）：同一个现场跑两次是同一行；refs 和 range 在同一个仓库根下是同一行（检查只放在
        调 gitleaks 的那两个函数里，入口不各说各的）；清单里换一批内容还是同一行（原因不回显清单里写了什么）；在仓库上跑
        tree 时跑两次也是同一行，里面不带临时导出目录的路径（那个目录每次不同，扫完就删了）。"""
        home = self.make_world("home")
        token = fake_token()
        plain = self.leaky_plain_dir("plain", token)
        world, base, leak = self.leaky_world("world", token)
        plant_ignore(plain, "listed", ignore_rows())
        plant_ignore(world, "listed", ignore_rows(leak))

        def reason(where, *args):
            return self.assertRefusesIgnoreFile(self.sweep(where, *args), token)

        plain_line = reason(home, "tree", "--dir", str(plain))
        self.assertEqual(reason(home, "tree", "--dir", str(plain)), plain_line, "tree --dir 同一个目录跑两次，原因不是同一行")
        refs_line = reason(world, "refs")
        self.assertEqual(reason(world, "refs"), refs_line, "refs 同一个仓库跑两次，原因不是同一行")
        self.assertEqual(reason(world, "range", base, leak), refs_line, "refs 和 range 在同一个仓库根下打印的不是同一行")
        (world / IGNORE_NAME).write_text("src/app.py:generic-api-key:2\nREADME.md:private-key:1\n", encoding="utf-8")
        self.assertEqual(reason(world, "refs"), refs_line, "原因跟着清单的内容变了：它应当是固定的，不回显清单里写了什么")
        self.commit(world, "keep a list of known findings")
        tree_line = reason(world, "tree")
        self.assertEqual(reason(world, "tree"), tree_line, "在仓库上跑 tree 两次，原因不是同一行")
        self.assertNotIn(str(self.scratch), tree_line, "原因里带着临时导出目录的路径：那个目录扫完就删了，说了也找不到")


class RealGitleaksIgnoreFileKeptTest(OwnAllowanceTestCase):
    """验收（#31）里今天就成立、实现不许改坏的几条（保持）。"""

    def test_tree_on_a_repository_still_reports_when_the_root_ignore_list_is_not_under_version_control(self):
        """验收（保持）：在仓库上跑 tree、根下的 .gitleaksignore 没进版本控制：令牌照样报出，退出 1。没进版本控制的文件
        不导到 gitleaks 运行的那个临时目录里，gitleaks 读不到它，所以不用拒绝。没进版本控制、没进版本控制且被
        .git/info/exclude 忽略，各一例；不给 --dir 和 --dir 指向这个仓库都跑。"""
        for label, excluded in (("没进版本控制", False), ("没进版本控制，又被 .git/info/exclude 忽略", True)):
            with self.subTest(label):
                token = fake_token()
                world, _, _ = self.leaky_world(f"world-{int(excluded)}", token)
                plant_ignore(world, "listed", ignore_rows())
                if excluded:
                    (world / ".git" / "info").mkdir(exist_ok=True)
                    with open(world / ".git" / "info" / "exclude", "a", encoding="utf-8") as handle:
                        handle.write(f"/{IGNORE_NAME}\n")
                self.assertNotTracked(world)
                for args in (("tree",), ("tree", "--dir", str(world))):
                    res = self.sweep(world, *args)
                    self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                    self.assertNoSecret(res, token)

    def test_ignore_list_only_in_a_subdirectory_still_reports(self):
        """验收（保持）：.gitleaksignore 只在子目录里、根下没有：令牌照样报出，退出 1。gitleaks 只读它运行的那个目录
        根下的那一份，子目录里的不算数，所以不用拒绝。清单放在带假密钥的文件旁边（config/），里面按根、按子目录两种
        相对写法都列了那一处。tree 扫非仓库目录、refs、range（清单没进版本控制）、tree 扫仓库（清单已进版本控制）各一例。"""
        home = self.make_world("home")
        nested = f"config/{IGNORE_NAME}"

        def listing(*commits):
            rows = ignore_rows(*commits) + [f"deploy.env:{RULE}:{LEAK_LINE}"]
            return "".join(f"{row}\n" for row in rows)

        with self.subTest("tree --dir <非仓库目录>"):
            token = fake_token()
            plain = self.leaky_plain_dir("plain", token)
            self.write(plain, nested, listing())
            self.assertFalse(os.path.lexists(plain / IGNORE_NAME), "夹具不对：根下不该有清单")
            res = self.sweep(home, "tree", "--dir", str(plain))
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("refs 和 range，子目录里的清单没进版本控制"):
            token = fake_token()
            world, base, leak = self.leaky_world("world-untracked", token)
            self.write(world, nested, listing(leak))
            self.assertNotTracked(world, nested)
            for args in (("refs",), ("range", base, leak)):
                res = self.sweep(world, *args)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertNoSecret(res, token)
        with self.subTest("tree（仓库），子目录里的清单已进版本控制"):
            token = fake_token()
            world, _, leak = self.leaky_world("world-tracked", token)
            self.write(world, nested, listing(leak))
            self.commit(world, "keep a list of known findings next to the settings")
            self.assertFalse(os.path.lexists(world / IGNORE_NAME), "夹具不对：根下不该有清单")
            res = self.sweep(world, "tree")
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)

    def test_allow_entry_in_gitleaks_toml_still_passes_the_matching_secret(self):
        """验收（保持）：.gitleaks.toml 里按「规则 + 路径 + 正则」写的放行项照旧生效：对上的假令牌不报，退出 0。
        tree 扫非仓库目录、tree 扫仓库、refs、range 各一例。对照：同一份设置下，样例令牌换一个路径、放行的路径上换一串
        普通的假令牌，四种用法都照样报出——放行靠的是那一条放行项三样都对上，不是别的。"""
        def usages(world, base, tip, plain):
            return (("tree --dir <非仓库目录>", ("tree", "--dir", str(plain))), ("tree", ("tree",)), ("refs", ("refs",)),
                    ("range", ("range", base, tip)))

        world = self.make_world("world")
        self.write(world, ".gitleaks.toml", config_with_allow_entry())
        base = self.commit(world, "allow the documented sample tokens")
        allowed = sample_token()
        self.write(world, SAMPLE_FILE, sample_text(allowed))
        tip = self.commit(world, "add the documented sample")
        plain = self.make_plain_dir("plain")
        self.write(plain, SAMPLE_FILE, sample_text(allowed))
        for label, args in usages(world, base, tip, plain):
            with self.subTest(label):
                self.assertClean(self.sweep(world, *args), allowed)

        control = self.make_world("control")
        self.write(control, ".gitleaks.toml", config_with_allow_entry())
        base = self.commit(control, "allow the documented sample tokens")
        elsewhere, ordinary = sample_token(), fake_token()
        self.write(control, LEAK_FILE, env_text(elsewhere))
        self.write(control, SAMPLE_FILE, sample_text(ordinary))
        tip = self.commit(control, "add settings")
        plain = self.make_plain_dir("plain-control", elsewhere)
        self.write(plain, SAMPLE_FILE, sample_text(ordinary))
        for label, args in usages(control, base, tip, plain):
            with self.subTest(f"对照：{label}"):
                res = self.sweep(control, *args)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertReportsHit(res, SAMPLE_FILE, SAMPLE_LINE)
                self.assertNoSecret(res, elsewhere)
                self.assertNoSecret(res, ordinary)


class EarlyExitWithIgnoreFileTest(StubbedSweepTestCase):
    def test_range_with_nothing_to_scan_still_exits_0_when_the_root_holds_an_ignore_list(self):
        """要做的事 2（保持）：检查只放在调 gitleaks 的那两个函数里，入口里现有的提前返回不变。range 的两头是同一个提交，
        没有要扫的：不调 gitleaks，直接退出 0，根下有没有 .gitleaksignore 都一样。"""
        world = self.make_world()
        tip = self.head(world)
        plant_ignore(world, "listed", ignore_rows(tip))
        stub, log = self.stub("clean-bin", "clean")
        res = self.sweep(world, "range", tip, tip, env=self.env_with(stub))
        self.assertEqual(res.returncode, 0, f"没有要扫的提交，应照旧退出 0\n{res.stdout}{res.stderr}")
        self.assertEqual(stub_calls(log), [], "没有要扫的提交时不该调 gitleaks")


# ═══ 提交说明也查密钥（#49） ═══════════════════════════════════════
#
# range 加扫这一段新增提交的说明，refs 加扫全部引用能到的全部提交的说明；tree 不变。扫说明走 tools/secret_gate.py 里
# 那个「扫一组文字」的函数（它调 skills/lead/scripts/gh_guard.py 的 run_gitleaks_stdin，gitleaks 的 stdin 用法），规则还是
# 世界里的 .gitleaks.toml。命中只打印规则名和 `提交 <短号> 的说明:<行号>`（短号是提交名的开头，至少 7 位）。
# GitHub 上这一道不扫标签说明和引用名（工单的「不做」）。每个用例里改动的内容都是干净的。

MESSAGE_HIT = re.compile(r"提交 (?P<short>[0-9a-f]{7,64}) 的说明:(?P<line>\d+)(?!\d)")
# 一次 stdin 扫描最多读这么多字节（skills/lead/scripts/gh_guard.py 的 GITLEAKS_TEXT_LIMIT）。
TEXT_LIMIT = 100_000
# 只有 config_with_marker_rule 那份配置里才有的一条规则，和它认的记号（一串普通的字，不是密钥）。
MARKER_RULE = "demo-batch-marker"
MARKER = "quince-ledger-7731"
CLEAN_MESSAGE = "tune workers\n\nraise the worker count for the staging board\nkeep the log level at info\n"


def config_with_marker_rule():
    """一份 .gitleaks.toml：沿用 gitleaks 自带默认规则，外加一条只有这份配置里才有的规则 demo-batch-marker，
    认「quince-ledger-」加四位数字这种记号。"""
    return "\n".join((
        "# 沿用 gitleaks 自带默认规则，外加一条只有这份配置里才有的规则。",
        "[extend]",
        "useDefault = true",
        "",
        "[[rules]]",
        f'id = "{MARKER_RULE}"',
        'description = "对账批次的记号"',
        "regex = '''quince-ledger-[0-9]{4}'''",
    )) + "\n"


def long_message(size, subject="import the reconciled ledger"):
    """一份很长的说明：标题、空行，后面一行一条普通的记录，凑到至少 size 个字节（全是 ASCII）。末尾有换行。"""
    rows = [subject, ""]
    total = len(subject) + 2
    index = 0
    while total < size:
        index += 1
        row = f"- batch {index:05d}: moved {index % 97 + 3} rows from the first sheet to the second sheet"
        rows.append(row)
        total += len(row) + 1
    return "\n".join(rows) + "\n"


def stdin_calls(log):
    """账本里按 stdin 用法调 gitleaks 的那几次。"""
    return [call for call in stub_calls(log) if call["argv"][:1] == ["stdin"]]


class MessageSweepCase(SweepTestCase):
    """#49 的夹具和断言。"""

    def commit_with(self, world, files, *paragraphs):
        """提交一次：files 是（相对路径 → 内容）；说明由 paragraphs 各段拼成，段和段之间空一行（`git commit -m 甲 -m 乙`
        的拼法），所以第二段的第一行是说明的第 3 行。返回新提交。"""
        for rel, content in files.items():
            self.write(world, rel, content)
        self.git(world, "add", "-A")
        argv = ["commit", "-q"]
        for paragraph in paragraphs:
            argv += ["-m", paragraph]
        self.git(world, *argv)
        return self.head(world)

    def commit_with_text(self, world, files, text):
        """提交一次，说明是 text 整份（经 `git commit -F`）。返回新提交。"""
        for rel, content in files.items():
            self.write(world, rel, content)
        self.git(world, "add", "-A")
        source = self.tmp / "message-to-commit.txt"
        source.write_text(text, encoding="utf-8")
        self.git(world, "commit", "-q", "-F", str(source))
        return self.head(world)

    def leaky_history(self, world, line):
        """在世界里接着提交四次，内容都干净；第二次的说明第 3 行是 line，别的说明都干净。
        返回（这四次之前的提交, 说明带 line 的那个提交, 它后面的那个提交, 最新的提交）。"""
        base = self.head(world)
        self.commit_with(world, {"docs/guide.md": "# guide\n\n- install\n- run\n"}, "add guide", "covers install and run")
        leak = self.commit_with(world, {LEAK_FILE: env_text(workers="6")}, "tune workers", line)
        after = self.commit_with(world, {"README.md": "# demo service\n\nWorkers are tuned in config/deploy.env.\n"},
                                 "document workers", "the count lives in config/deploy.env")
        tip = self.commit_with(world, {"src/feature.py": "FLAG = True\nLIMIT = 3\n"}, "add feature flag")
        rows = self.git(world, "log", "-1", "--format=%B", leak).stdout.splitlines()
        self.assertEqual(rows[2], line, "夹具不对：说明的第 3 行不是要放的那一行")
        return base, leak, after, tip

    def assertMessageHit(self, res, rule, sha, line):
        """有命中：退出 1；输出里有一行同时写着规则名和 `提交 <短号> 的说明:<行号>`，短号是 sha 的开头。"""
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, f"有命中应退出 1\n{output}")
        found = [(match["short"], int(match["line"]))
                 for row in output.splitlines() if rule in row for match in MESSAGE_HIT.finditer(row)]
        self.assertTrue(any(sha.startswith(short) and n == line for short, n in found),
                        f"输出里没有一行同时写着规则名 {rule} 和「提交 {sha[:12]} 的说明:{line}」\n{output}")

    def assertNoMessageHit(self, res, *shas):
        """这些提交的说明没有被报出。"""
        output = res.stdout + res.stderr
        for sha in shas:
            wrong = [match[0] for match in MESSAGE_HIT.finditer(output) if sha.startswith(match["short"])]
            self.assertEqual(wrong, [], f"说明干净的提交 {sha[:12]} 被报出了\n{output}")

    def assertErrorExit(self, res, *forbidden):
        """出错不放行：退出 2；打印的只有脚本自己的提示（每一行都以 `secret_gate:` 或 `secret_sweep:` 开头），没有 Python
        的出错回溯，没有测试临时目录的路径，forbidden 里的字样（gitleaks 自己的原文）一个都没有。"""
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 2, f"出错应退出 2（不放行，也不当成有命中）\n{output}")
        rows = [row for row in output.splitlines() if row.strip()]
        self.assertTrue(rows, "出错时应打印一行提示")
        foreign = [row for row in rows if not row.startswith(("secret_gate:", "secret_sweep:"))]
        self.assertEqual(foreign, [], f"打印的应当只有脚本自己的固定提示\n{output}")
        self.assertNotIn("Traceback", output, "把 Python 的出错回溯转出来了")
        self.assertNotIn(str(self.tmp), output, "提示里带出了路径")
        for text in forbidden:
            self.assertNotIn(text, output, "把 gitleaks 的原文转出来了")


class RealGitleaksMessageSweepTest(RealGitleaksTestCase, MessageSweepCase):
    """验收（#49，GitHub 上）：用真 gitleaks。"""

    def recorder(self, name="recorder"):
        """（套在真 gitleaks 外面的记账壳，它的账本）。"""
        log = self.tmp / f"{name}.log"
        return make_recording_gitleaks(self.tmp / name, log, self.gitleaks), log

    def test_range_reports_a_token_in_a_commit_message_of_the_range(self):
        """验收：说明里带假令牌的提交在这一段里（前后各隔着干净的提交）：`range <旧> <新>` 退出 1，报出
        `提交 <短号> 的说明:3`；说明干净的提交不报。假令牌在这一段之前的提交说明里：不报，退出 0（range 只管这一段
        新增的提交）。"""
        world = self.make_world()
        token = fake_token()
        base, leak, after, tip = self.leaky_history(world, f"retried with {token} after the first timeout")
        with self.subTest("带假令牌的说明在这一段里"):
            res = self.sweep(world, "range", base, tip)
            self.assertMessageHit(res, RULE, leak, 3)
            self.assertNoMessageHit(res, after, tip)
            self.assertNoSecret(res, token)
        with self.subTest("带假令牌的说明在这一段之前（保持）"):
            self.assertClean(self.sweep(world, "range", leak, tip), token)

    def test_refs_reports_a_token_in_a_commit_message_anywhere_in_the_history(self):
        """验收：同一个仓库 `refs` 也退出 1，报出 `提交 <短号> 的说明:3`。不给 --repo-dir（扫本仓库）和 --repo-dir 指向
        另一个仓库，各一例。"""
        home = self.make_world("home")
        world = self.make_world()
        token = fake_token()
        _, leak, after, tip = self.leaky_history(world, f"retried with {token} after the first timeout")
        for label, res in (("不给 --repo-dir", self.sweep(world, "refs")),
                           ("--repo-dir 指向另一个仓库", self.sweep(home, "refs", "--repo-dir", str(world)))):
            with self.subTest(label):
                self.assertMessageHit(res, RULE, leak, 3)
                self.assertNoMessageHit(res, after, tip)
                self.assertNoSecret(res, token)

    def test_refs_reports_a_token_in_the_message_of_a_commit_only_a_remote_tracking_ref_points_at(self):
        """要做的事 4（refs 加扫 `git rev-list --all` 能到的全部提交的说明），用真实数据的样子：GitHub 的检出里别的分支
        只有 refs/remotes/origin/* 这一种引用。说明带假令牌的提交只被 origin/dev 指着，不在检出的分支上：照样报出。"""
        world = self.make_world()
        token = fake_token()
        base = self.head(world)
        self.git(world, "checkout", "-q", "-b", "dev", base)
        leak = self.commit_with(world, {LEAK_FILE: env_text(workers="6")}, "tune workers",
                                f"retried with {token} after the first timeout")
        self.git(world, "checkout", "-q", "main")
        self.git(world, "update-ref", "refs/remotes/origin/dev", leak)
        self.git(world, "branch", "-q", "-D", "dev")
        self.assertEqual(self.git(world, "for-each-ref", "--contains", leak, "--format=%(refname)").stdout.split(),
                         ["refs/remotes/origin/dev"], "夹具不对：说明带假令牌的提交应当只被 origin/dev 指着")
        res = self.sweep(world, "refs")
        self.assertMessageHit(res, RULE, leak, 3)
        self.assertNoSecret(res, token)

    def test_clean_messages_pass_after_being_scanned_and_tree_does_not_read_messages(self):
        """验收（对照）：同样的历史，说明都干净：range、refs 都退出 0——而且是扫过之后的干净：gitleaks 按 stdin 用法被调过，
        补丁照旧按 git 用法扫。tree 不变（保持）：历史里有一个说明带假令牌的提交，tree 照旧退出 0，也不按 stdin 用法调
        gitleaks。"""
        recorder, log = self.recorder()
        env = self.env_with(recorder)
        world = self.make_world()
        base, _, _, tip = self.leaky_history(world, "retried after the first timeout")
        for label, args in (("range", ("range", base, tip)), ("refs", ("refs",))):
            with self.subTest(label):
                seen = len(stub_calls(log))
                res = self.sweep(world, *args, env=env)
                self.assertEqual(res.returncode, 0, f"说明都干净，应退出 0\n{res.stdout}{res.stderr}")
                modes = [call["argv"][0] for call in stub_calls(log)[seen:]]
                self.assertIn("stdin", modes, f"提交说明没有按 stdin 用法扫过：{modes}")
                self.assertIn("git", modes, f"补丁照旧要按 git 用法扫：{modes}")
        with self.subTest("tree 不看提交说明（保持）"):
            leaky = self.make_world("world-leaky")
            token = fake_token()
            self.leaky_history(leaky, f"retried with {token} after the first timeout")
            seen = len(stub_calls(log))
            res = self.sweep(leaky, "tree", env=env)
            self.assertClean(res, token)
            self.assertEqual([call for call in stub_calls(log)[seen:] if call["argv"][:1] == ["stdin"]], [],
                             "tree 不该按 stdin 用法调 gitleaks")

    def test_range_and_refs_scan_messages_with_the_rules_of_the_repository(self):
        """要做的事 1（规则是 `require_gitleaks_and_config` 找到的那份配置文件，和扫改动内容时用的是同一份）：世界里的
        .gitleaks.toml 多了一条别处没有的规则，说明里对上这条规则的记号被它报出，range、refs 各一例。"""
        world = self.make_world()
        self.write(world, ".gitleaks.toml", config_with_marker_rule())
        self.commit(world, "add a rule for batch markers")
        base, leak, _, tip = self.leaky_history(world, f"batch {MARKER} stays in the first sheet")
        for label, args in (("range", ("range", base, tip)), ("refs", ("refs",))):
            with self.subTest(label):
                self.assertMessageHit(self.sweep(world, *args), MARKER_RULE, leak, 3)


class RealGitleaksOwnHistoryTest(RealGitleaksTestCase):
    def test_history_of_this_checkout_is_clean_including_its_commit_messages(self):
        """验收（本仓库自己干净）：在当前检出的根下跑 `python3 -I tools/secret_sweep.py refs`（只读，环境照当前进程的），
        退出 0——而且提交说明是扫过的：gitleaks 按 stdin 用法被调过。`range origin/main HEAD` 那一条在
        tests/test_secret_rules_parity.py（跑的也是检出里真的脚本，实现以后连说明一起扫）。
        检出的根下没有 .git（不是 git 检出）时本机跳过并写明原因，CI 上判失败。"""
        if not (ROOT / ".git").exists():
            note = f"{ROOT.name} 的根下没有 .git，不是 git 检出，扫不了本仓库自己的历史"
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail(f"CI 上这一条必须跑，不能跳过：{note}")
            self.skipTest(note)
        log = self.tmp / "recorder.log"
        env = dict(os.environ)
        for name in GIT_HOOK_VARS:
            env.pop(name, None)
        env["ORCBOARD_GITLEAKS"] = str(make_recording_gitleaks(self.tmp / "recorder", log, self.gitleaks))
        res = run([sys.executable, "-I", "tools/secret_sweep.py", "refs"], cwd=ROOT, env=env, check=False)
        self.assertEqual(res.returncode, 0, f"本仓库的历史用自己的规则扫不干净\n{res.stdout}{res.stderr}")
        modes = [call["argv"][0] for call in stub_calls(log)]
        self.assertIn("stdin", modes, f"本仓库的提交说明没有按 stdin 用法扫过：{modes}")


class MessageSweepErrorTest(StubbedSweepTestCase, MessageSweepCase):
    """验收（#49，出错不放行）：`range` 这种用法。gitleaks 换成替身，不用真 gitleaks；这一段里只有内容和说明都干净的
    提交。每条都带一个对照（同样的摆法、不出错时退出 0）：退出 2 不是因为调用写错了。今天这几种都退出 0。"""

    def pending_range(self, world, text=CLEAN_MESSAGE):
        """世界里再提交一次（内容干净，说明是 text）；返回 range 的两个参数。"""
        base = self.head(world)
        tip = self.commit_with_text(world, {"README.md": "# demo service\n\nSecond paragraph.\n"}, text)
        return base, tip

    def assertPasses(self, res, log, what):
        self.assertEqual(res.returncode, 0, f"{what}：应退出 0\n{res.stdout}{res.stderr}")
        self.assertTrue(stdin_calls(log), f"{what}：提交说明没有按 stdin 用法扫过")

    def test_range_exits_2_when_gitleaks_fails_in_the_stdin_usage(self):
        """验收：gitleaks 替身扫补丁时报干净，在 stdin 用法下出错（写一行 FTL、退出 1）：退出 2，不转出 gitleaks 的原文。
        refs 也一样（同一个函数）。"""
        world = self.make_world()
        base, tip = self.pending_range(world)
        clean, clean_log = self.stub("clean-bin", "clean")
        broken, broken_log = self.stub("stdin-fail-bin", "stdin-fail")
        for label, args in (("range", ("range", base, tip)), ("refs", ("refs",))):
            with self.subTest(f"对照：{label}，gitleaks 报干净"):
                clean_log.write_text("", encoding="utf-8")
                self.assertPasses(self.sweep(world, *args, env=self.env_with(clean)), clean_log, "干净的历史")
            with self.subTest(f"{label}，gitleaks 在 stdin 用法下出错"):
                broken_log.write_text("", encoding="utf-8")
                res = self.sweep(world, *args, env=self.env_with(broken))
                self.assertTrue(stdin_calls(broken_log), "没有按 stdin 用法调 ORCBOARD_GITLEAKS 给的 gitleaks")
                self.assertErrorExit(res, "unable to load gitleaks config", "permission denied", "FTL")

    def test_range_exits_2_when_gh_guard_cannot_be_loaded(self):
        """验收：把 tools/secret_sweep.py、tools/secret_gate.py、tools/privacy_gate.py 拷到一个没有 skills/ 的临时目录里
        跑，载入不了 gh_guard.py：退出 2，不转出异常的文字。对照：同样拷法再带上 skills/lead/scripts/gh_guard.py，
        退出 0。被扫的是同一个世界（脚本在别处，当前目录是这个世界）。"""
        world = self.make_world()
        base, tip = self.pending_range(world)
        clean, log = self.stub("clean-bin", "clean")
        env = self.env_with(clean)

        def copied(name, *extra):
            root = self.tmp / name
            for source in (SWEEP, GATE, TOOLS / "privacy_gate.py", *extra):
                self.assertTrue(source.is_file(), f"{source.relative_to(ROOT)} 不在")
                target = root / source.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            return root

        def sweep_with(root):
            return run([sys.executable, "-I", str(root / "tools" / "secret_sweep.py"), "range", base, tip], cwd=world,
                       env=env, check=False)

        with self.subTest("对照：旁边有 skills/lead/scripts/gh_guard.py"):
            self.assertPasses(sweep_with(copied("tools-and-guard", GH_GUARD)), log, "干净的一段")
        with self.subTest("没有 skills/"):
            alone = copied("tools-only")
            self.assertFalse((alone / "skills").exists(), "夹具不对：这个目录里不该有 skills/")
            self.assertErrorExit(sweep_with(alone))

    def test_range_exits_2_when_one_commit_message_does_not_fit_one_scan(self):
        """验收：单独一段说明超过 100,000 字节：退出 2（说明太长扫不了），不截断、不跳过——截掉或跳过的话替身报干净，
        会退出 0。对照：同样写法、不到上限的说明，退出 0。"""
        clean, log = self.stub("clean-bin", "clean")
        env = self.env_with(clean)
        with self.subTest("对照：不到上限"):
            world = self.make_world("world-short")
            base, tip = self.pending_range(world, long_message(60_000))
            self.assertPasses(self.sweep(world, "range", base, tip, env=env), log, "说明 60,000 字节的提交")
        with self.subTest("超过 100,000 字节"):
            text = long_message(120_000)
            self.assertGreater(len(text.encode("utf-8")), TEXT_LIMIT, "夹具不对：这份说明应当超过上限")
            world = self.make_world("world-long")
            base, tip = self.pending_range(world, text)
            self.assertErrorExit(self.sweep(world, "range", base, tip, env=env))


# ═══ 只用标准库 ═══════════════════════════════════════


class StandardLibraryOnlyTest(unittest.TestCase):
    def test_sweep_imports_only_the_standard_library_and_its_neighbours(self):
        """不变式：只用标准库。tools/secret_sweep.py 导入的模块，要么是标准库的，要么是 tools/ 下紧挨着它的 .py。"""
        self.assertTrue(SWEEP.is_file(), "tools/secret_sweep.py 还不存在")
        tree = ast.parse(SWEEP.read_text(encoding="utf-8"), filename=str(SWEEP))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
        foreign = sorted(name for name in names
                         if name not in sys.stdlib_module_names and not (TOOLS / f"{name}.py").is_file())
        self.assertEqual(foreign, [], "tools/secret_sweep.py 导入了标准库以外的模块")


# ═══ 读 ci.yml：一小套只认本文件用得到的写法的读法 ═══════════════════════════════════════


class WorkflowReadError(AssertionError):
    """ci.yml 里有这套读法不认的写法：按失败报（不是测试自己出错），消息里写明是哪一行、哪一个表达式。"""


_YAML_KEY = re.compile(r"(?P<key>[A-Za-z_][\w.\-]*|'[^']*'|\"[^\"]*\")\s*:(?:\s+(?P<rest>.*))?\s*$")


def _plain(text):
    """一个标量：去掉引号；没加引号的去掉行尾注释。"""
    text = text.strip()
    if text[:1] == "'":
        end, at = None, 1
        while at < len(text):
            if text[at] == "'":
                if text[at + 1:at + 2] == "'":
                    at += 2
                    continue
                end = at
                break
            at += 1
        if end is None or text[end + 1:].strip()[:1] not in ("", "#"):
            raise WorkflowReadError(f"读不懂这个带单引号的值：{text}")
        return text[1:end].replace("''", "'")
    if text[:1] == '"':
        match = re.match(r'("(?:[^"\\]|\\.)*")\s*(#.*)?$', text)
        if not match:
            raise WorkflowReadError(f"读不懂这个带双引号的值：{text}")
        return json.loads(match[1])
    quote = ""
    for at, char in enumerate(text):
        if char in "'\"" and quote in ("", char):
            quote = "" if quote else char
        elif char == "#" and not quote and at and text[at - 1] in " \t":
            return text[:at].rstrip()
    return text


class _YamlBlock:
    """按缩进读一段 YAML：映射、列表、块标量（| 和 >）、单行标量、写在一行里的 [a, b] 和 { a: b }。锚点、别名不认。"""

    def __init__(self, lines):
        self.lines = list(lines)
        self.at = 0

    @staticmethod
    def indent(line):
        return len(line) - len(line.lstrip(" "))

    def skip(self):
        while self.at < len(self.lines):
            text = self.lines[self.at].strip()
            if text and not text.startswith("#"):
                return True
            self.at += 1
        return False

    def node(self):
        if not self.skip():
            return None
        line = self.lines[self.at]
        indent = self.indent(line)
        if line[indent:].startswith("- ") or line[indent:] == "-":
            return self.sequence(indent)
        return self.mapping(indent)

    def mapping(self, indent):
        result = {}
        while self.skip():
            line = self.lines[self.at]
            if self.indent(line) < indent or line[indent:].startswith("- "):
                break
            match = _YAML_KEY.match(line[indent:]) if self.indent(line) == indent else None
            if not match:
                raise WorkflowReadError(f"读不懂 ci.yml 的这一行（缩进或写法不认）：{line!r}")
            self.at += 1
            result[_plain(match["key"])] = self.value(match["rest"] or "", indent)
        return result

    def value(self, rest, indent):
        rest = rest.strip()
        if not rest or rest.startswith("#"):
            if self.skip():
                line = self.lines[self.at]
                deeper = self.indent(line)
                if deeper > indent or (deeper == indent and line[deeper:].startswith("- ")):
                    return self.node()
            return None
        block = re.fullmatch(r"([|>])([+-]?)(?:\s+#.*)?", rest)
        if block:
            return self.block_scalar(indent, folded=block[1] == ">", strip=block[2] == "-")
        if rest[0] in "&*":
            raise WorkflowReadError(f"这套读法不认锚点和别名：{rest!r}")
        if rest[0] in "[{":
            inner = _plain(rest)
            if not inner.endswith("]" if rest[0] == "[" else "}") or any(char in inner[1:-1] for char in "[]{}"):
                raise WorkflowReadError(f"读不懂这个写在一行里的列表或映射：{rest!r}")
            parts = [part.strip() for part in inner[1:-1].split(",") if part.strip()]
            if rest[0] == "[":
                return [_plain(part) for part in parts]
            pairs = [_YAML_KEY.match(part) for part in parts]
            if not all(pairs):
                raise WorkflowReadError(f"读不懂这个写在一行里的映射：{rest!r}")
            return {_plain(pair["key"]): _plain(pair["rest"] or "") for pair in pairs}
        return _plain(rest)

    def block_scalar(self, indent, folded, strip):
        rows = []
        while self.at < len(self.lines):
            line = self.lines[self.at]
            if line.strip() and self.indent(line) <= indent:
                break
            rows.append(line)
            self.at += 1
        while rows and not rows[-1].strip():
            rows.pop()
        width = min((self.indent(row) for row in rows if row.strip()), default=0)
        body = [row[width:] if row.strip() else "" for row in rows]
        text = " ".join(row.strip() for row in body if row.strip()) if folded else "\n".join(body)
        return text if strip or not rows else text + "\n"

    def sequence(self, indent):
        items = []
        while self.skip():
            line = self.lines[self.at]
            if self.indent(line) != indent or not (line[indent:].startswith("- ") or line[indent:] == "-"):
                break
            body = line[indent + 1:]
            inner = body.lstrip(" ")
            inner_indent = indent + 1 + len(body) - len(inner)
            if _YAML_KEY.match(inner):
                self.lines[self.at] = " " * inner_indent + inner
                items.append(self.mapping(inner_indent))
            else:
                self.at += 1
                items.append(_plain(inner))
        return items


def workflow_lines():
    return CI_WORKFLOW.read_text(encoding="utf-8").splitlines()


def workflow_job(name):
    """ci.yml 的 jobs 下名叫 name 的任务，读成字典；没有这个任务返回 None。"""
    lines = workflow_lines()
    jobs_at = next((i for i, line in enumerate(lines) if re.fullmatch(r"jobs:\s*(#.*)?", line)), None)
    if jobs_at is None:
        return None
    start = next((i for i in range(jobs_at + 1, len(lines))
                  if re.fullmatch(rf"  {re.escape(name)}:\s*(#.*)?", lines[i])), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if re.match(r" {0,2}[^\s#]", lines[i])), len(lines))
    job = _YamlBlock(lines[start + 1:end]).node()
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
    return _YamlBlock(lines[start + 1:end]).node() or {}


def job_steps(job, name):
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
        raise WorkflowReadError(f"ci.yml 的 {name} 任务里读不出步骤")
    return steps


# ── GitHub 的表达式（${{ … }} 和 if:）──────────────────────────────────────────────

_EXPR_TOKEN = re.compile(r"""\s*(?:
    (?P<str>'(?:[^']|'')*')
  | (?P<num>\d+(?:\.\d+)?)
  | (?P<op>\|\||&&|==|!=|<=|>=|[!<>(),.\[\]])
  | (?P<name>[A-Za-z_][A-Za-z0-9_-]*)
)""", re.VERBOSE)
_STATUS_CALL = re.compile(r"\b(?:always|success|failure|cancelled)\s*\(", re.IGNORECASE)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _truthy(value):
    if isinstance(value, (list, dict)):
        return True
    if _is_number(value):
        return value == value and value != 0
    return bool(value)


def _text(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if _is_number(value):
        return str(int(value)) if float(value).is_integer() else str(value)
    if isinstance(value, list):
        return "Array"
    if isinstance(value, dict):
        return "Object"
    return str(value)


def _number(value):
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if _is_number(value):
        return float(value)
    if isinstance(value, str):
        if not value.strip():
            return 0.0
        try:
            return float(value.strip())
        except ValueError:
            return float("nan")
    return float("nan")


def _compare(left, right):
    """GitHub 的比较：两边都是字符串时不分大小写；类型不同就都换成数。返回 (左, 右)，可直接比。"""
    if isinstance(left, str) and isinstance(right, str):
        return left.casefold(), right.casefold()
    if _is_number(left) and _is_number(right):
        return float(left), float(right)
    if type(left) is type(right) and isinstance(left, bool):
        return left, right
    return _number(left), _number(right)


def _equal(left, right):
    if left is None and right is None:
        return True
    if isinstance(left, (list, dict)) or isinstance(right, (list, dict)):
        return left is right
    a, b = _compare(left, right)
    return a == b


def _property(value, name):
    if isinstance(value, dict):
        if name in value:
            return value[name]
        folded = {str(key).casefold(): item for key, item in value.items()}
        return folded.get(name.casefold())
    if isinstance(value, list) and name.isdigit() and int(name) < len(value):
        return value[int(name)]
    return None


class _Expression:
    """GitHub 表达式里本文件用得到的那一部分：字面量、上下文取值、! && || == != < <= > >=、括号，
    以及 always success failure cancelled contains startsWith endsWith format join toJSON fromJSON 这几个函数。"""

    def __init__(self, text, context, failed=False):
        self.source = text
        self.context = context
        self.failed = failed
        self.tokens = []
        at = 0
        while text[at:].strip():
            match = _EXPR_TOKEN.match(text, at)
            if not match:
                raise WorkflowReadError(f"读不懂这个表达式：{text.strip()!r}（卡在 {text[at:].strip()[:20]!r}）")
            self.tokens.append((match.lastgroup, match.group(match.lastgroup)))
            at = match.end()
        self.at = 0

    def peek(self):
        return self.tokens[self.at] if self.at < len(self.tokens) else (None, None)

    def expect(self, value):
        if self.peek() != ("op", value):
            raise WorkflowReadError(f"读不懂这个表达式：{self.source.strip()!r}（这里该是 {value}）")
        self.at += 1

    def evaluate(self):
        value = self.either()
        if self.at != len(self.tokens):
            raise WorkflowReadError(f"读不懂这个表达式：{self.source.strip()!r}")
        return value

    def either(self):
        left = self.both()
        while self.peek() == ("op", "||"):
            self.at += 1
            right = self.both()
            left = left if _truthy(left) else right
        return left

    def both(self):
        left = self.equality()
        while self.peek() == ("op", "&&"):
            self.at += 1
            right = self.equality()
            left = right if _truthy(left) else left
        return left

    def equality(self):
        left = self.relation()
        while self.peek() in (("op", "=="), ("op", "!=")):
            negate = self.peek()[1] == "!="
            self.at += 1
            left = _equal(left, self.relation()) != negate
        return left

    def relation(self):
        left = self.unary()
        while self.peek() in (("op", "<"), ("op", "<="), ("op", ">"), ("op", ">=")):
            sign = self.peek()[1]
            self.at += 1
            a, b = _compare(left, self.unary())
            left = {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[sign]
        return left

    def unary(self):
        if self.peek() == ("op", "!"):
            self.at += 1
            return not _truthy(self.unary())
        value = self.primary()
        while True:
            if self.peek() == ("op", "."):
                self.at += 1
                kind, name = self.peek()
                if kind not in ("name", "num"):
                    raise WorkflowReadError(f"读不懂这个表达式：{self.source.strip()!r}（点后面该是名字）")
                self.at += 1
                value = _property(value, name)
            elif self.peek() == ("op", "["):
                self.at += 1
                index = self.either()
                self.expect("]")
                value = _property(value, _text(index))
            else:
                return value

    def primary(self):
        kind, token = self.peek()
        self.at += 1
        if kind == "str":
            return token[1:-1].replace("''", "'")
        if kind == "num":
            return float(token)
        if (kind, token) == ("op", "("):
            value = self.either()
            self.expect(")")
            return value
        if kind == "name":
            if self.peek() == ("op", "("):
                return self.call(token)
            if token.lower() in ("true", "false", "null"):
                return {"true": True, "false": False, "null": None}[token.lower()]
            if token in self.context:
                return self.context[token]
            raise WorkflowReadError(f"表达式 {self.source.strip()!r} 用了这套读法不认的名字 {token}"
                                    f"（认得的：{', '.join(sorted(self.context))}）")
        raise WorkflowReadError(f"读不懂这个表达式：{self.source.strip()!r}")

    def call(self, name):
        self.at += 1
        args = []
        if self.peek() != ("op", ")"):
            while True:
                args.append(self.either())
                if self.peek() != ("op", ","):
                    break
                self.at += 1
        self.expect(")")
        low = name.lower()
        if low in ("always", "success", "failure", "cancelled") and not args:
            return {"always": True, "success": not self.failed, "failure": self.failed, "cancelled": False}[low]
        if low == "contains" and len(args) == 2:
            if isinstance(args[0], list):
                return any(_equal(item, args[1]) for item in args[0])
            return _text(args[1]).casefold() in _text(args[0]).casefold()
        if low == "startswith" and len(args) == 2:
            return _text(args[0]).casefold().startswith(_text(args[1]).casefold())
        if low == "endswith" and len(args) == 2:
            return _text(args[0]).casefold().endswith(_text(args[1]).casefold())
        if low == "format" and args:
            return re.sub(r"\{(\d+)\}", lambda match: _text(args[1 + int(match[1])]), _text(args[0]))
        if low == "join" and args:
            items = args[0] if isinstance(args[0], list) else [args[0]]
            return (_text(args[1]) if len(args) > 1 else ",").join(_text(item) for item in items)
        if low == "tojson" and len(args) == 1:
            return json.dumps(args[0], ensure_ascii=False)
        if low == "fromjson" and len(args) == 1:
            return json.loads(_text(args[0]))
        raise WorkflowReadError(f"表达式 {self.source.strip()!r} 用了这套读法不认的函数 {name}()")


def expand(text, context, failed=False):
    """把一段文字里的 ${{ … }} 逐个算出来换掉。"""
    if text is None:
        return ""
    return re.sub(r"\$\{\{(.*?)\}\}", lambda match: _text(_Expression(match[1], context, failed).evaluate()),
                  str(text), flags=re.DOTALL)


def condition_holds(text, context, failed):
    """一个 if: 成不成立。没写状态函数时，和 GitHub 一样在前面补上 success()。"""
    text = str(text).strip()
    whole = re.fullmatch(r"\$\{\{(.*)\}\}", text, re.DOTALL)
    if whole and "${{" not in whole[1]:
        text = whole[1]
    elif "${{" in text:
        raise WorkflowReadError(f"读不懂这个 if（${{{{ }}}} 只能包住整个条件）：{text!r}")
    value = _truthy(_Expression(text, context, failed).evaluate())
    return value if _STATUS_CALL.search(text) else (value and not failed)


def _key_values(path):
    """$GITHUB_ENV、$GITHUB_OUTPUT 那种文件：`名字=值`，或 `名字<<分隔符` 起头的多行值。"""
    result = {}
    if not path.is_file():
        return result
    rows = path.read_text(encoding="utf-8").splitlines()
    at = 0
    while at < len(rows):
        row = rows[at]
        at += 1
        heredoc = re.fullmatch(r"([^=<\s]+)<<(\S+)", row)
        if heredoc:
            body = []
            while at < len(rows) and rows[at] != heredoc[2]:
                body.append(rows[at])
                at += 1
            at += 1
            result[heredoc[1]] = "\n".join(body)
        elif "=" in row:
            name, _, value = row.partition("=")
            result[name.strip()] = value
    return result


# ── 记录调用的替身脚本（放进检出的 tools/ 下，ci.yml 的步骤会调到）──────────────────────────────────────────────

CI_SWEEP_STUB = '''#!/usr/bin/env python3
import json
import os
import sys

with open({log!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"tool": "secret_sweep", "argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
sys.exit(int(os.environ.get("SWEEP_STUB_EXIT", "0")))
'''

CI_GET_GITLEAKS_STUB = '''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

REAL = {real!r}
xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
cache = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".cache"
target = cache / "orcboard" / "gitleaks" / {version!r} / "gitleaks"
if REAL and not target.exists():
    target.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(REAL, target)
with open({log!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"tool": "get_gitleaks", "argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
print(target)
'''


class JobRun:
    def __init__(self, result, steps):
        self.result = result
        self.steps = steps

    @property
    def output(self):
        return "\n".join(f"── {name}：{outcome}\n{output}" for name, outcome, output in self.steps)


class CiJobTestCase(SweepTestCase):
    """照 actions/checkout（fetch-depth: 0）的样子建检出，再把 ci.yml 里一个任务的步骤按事件逐个执行。"""

    JOB = "secrets"

    def setUp(self):
        super().setUp()
        self.calls_log = self.tmp / "ci-calls.jsonl"
        self.origin = self.tmp / "origin.git"
        self.seed = None
        self.runs = 0

    # ── 远端和检出 ──────────────────────────────────────────────

    def make_origin(self, real_gitleaks_path=None):
        """origin.git（裸仓库）和往里推提交用的 seed 仓库。main 上有两个提交，已推上去；返回 main 的头。
        real_gitleaks_path 为空时 tools/secret_sweep.py 是记录调用的替身；给了就用检出里真的脚本。
        tools/get_gitleaks.py 始终是替身（不联网）：它把「装好的路径」打印出来，给了真 gitleaks 时还把它链到默认位置。"""
        run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], cwd=self.tmp, env=self.env)
        self.seed = self.make_world("seed", tools=bool(real_gitleaks_path))
        pinned = re.search(r'^VERSION\s*=\s*"([^"]+)"', GATE.read_text(encoding="utf-8"), re.MULTILINE) if GATE.is_file() else None
        if not real_gitleaks_path:
            make_executable(self.write(self.seed, "tools/secret_sweep.py", CI_SWEEP_STUB.format(log=str(self.calls_log))))
        make_executable(self.write(self.seed, "tools/get_gitleaks.py", CI_GET_GITLEAKS_STUB.format(
            real=str(real_gitleaks_path or ""), version=pinned[1] if pinned else "8.30.1", log=str(self.calls_log))))
        self.commit(self.seed, "add the scan tools")
        self.write(self.seed, "README.md", "# demo service\n\nA small service checked on every push.\n")
        main = self.commit(self.seed, "describe the checks")
        self.push("main")
        return main

    def push(self, *refspecs):
        self.git(self.seed, "push", "-q", "--force", str(self.origin), *refspecs)

    def advance(self, branch, base, files, message):
        """seed 里从 base 起（或接着已有的）branch 提交一次，返回新提交。"""
        self.git(self.seed, "checkout", "-q", "-B", branch, base)
        for rel, content in files.items():
            self.write(self.seed, rel, content)
        return self.commit(self.seed, message)

    def checkout(self, name, branch=None, pull=None):
        """actions/checkout（fetch-depth: 0）之后的样子：origin 的全部分支在 refs/remotes/origin/ 下，全部标签都在；
        push 事件检出触发的分支（本地只有这一个分支）；pull_request 事件检出合并提交，HEAD 不在任何分支上。"""
        work = self.tmp / name
        run(["git", "init", "-q", "-b", "placeholder", str(work)], cwd=self.tmp, env=self.env)
        self.git(work, "remote", "add", "origin", str(self.origin))
        self.git(work, "fetch", "-q", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*")
        if pull is not None:
            self.git(work, "fetch", "-q", "origin", f"+refs/pull/{pull}/merge:refs/remotes/pull/{pull}/merge")
            self.git(work, "checkout", "-q", "--detach", f"refs/remotes/pull/{pull}/merge")
        else:
            self.git(work, "checkout", "-q", "-B", branch, f"refs/remotes/origin/{branch}")
        return work

    def commits_between(self, work, old, new):
        """old..new 这一段的提交；old 或 new 认不出时测试失败。"""
        return set(self.git(work, "rev-list", f"{old}..{new}").stdout.split())

    # ── 事件 ──────────────────────────────────────────────

    def github(self, work, event_name, ref, sha, event=None, base_ref="", head_ref=""):
        return {
            "event_name": event_name, "ref": ref, "ref_name": ref.split("/", 2)[-1], "ref_type": "branch", "sha": sha,
            "base_ref": base_ref, "head_ref": head_ref, "event": event or {}, "workspace": str(work),
            "repository": "example-org/example-repo", "repository_owner": "example-org", "actor": "example-user",
            "server_url": "https://github.com", "api_url": "https://api.github.com", "workflow": "CI", "job": self.JOB,
            "run_id": "1001", "run_number": "17", "run_attempt": "1", "token": "",
        }

    def push_event(self, work, branch, before, sha):
        return self.github(work, "push", f"refs/heads/{branch}", sha,
                           {"before": before, "after": sha, "ref": f"refs/heads/{branch}", "forced": False})

    # ── 执行一个任务 ──────────────────────────────────────────────

    def load_job(self):
        job = workflow_job(self.JOB)
        if job is None:
            self.fail(f"ci.yml 里没有 {self.JOB} 这个任务")
        return job

    def step_environment(self, work, github, folder):
        """一个步骤起跑时的环境：测试自己的隔离环境，加上运行器给每个步骤的那些变量。"""
        env = {name: value for name, value in self.env.items()
               if not name.startswith(("GITHUB_", "RUNNER_", "INPUT_")) and name not in ("CI", "ORCBOARD_GITLEAKS")}
        shims = self.tmp / "shims"
        if not shims.is_dir():
            shims.mkdir()
            for name in ("python3", "python"):
                make_executable(self.write(shims, name, f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n"))
            for name in ("sudo", "apt-get"):
                make_executable(self.write(shims, name, f"#!/bin/sh\necho '测试里不跑 {name}' >&2\nexit 97\n"))
        event_path = folder / "event.json"
        event_path.write_text(json.dumps(github["event"]), encoding="utf-8")
        (self.tmp / "runner-temp").mkdir(exist_ok=True)
        env.update({
            "PATH": f"{shims}{os.pathsep}{env['PATH']}",
            "CI": "true", "GITHUB_ACTIONS": "true", "GITHUB_WORKSPACE": str(work), "GITHUB_JOB": self.JOB,
            "GITHUB_EVENT_NAME": github["event_name"], "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_REF": github["ref"], "GITHUB_REF_NAME": github["ref_name"], "GITHUB_REF_TYPE": "branch",
            "GITHUB_SHA": github["sha"], "GITHUB_BASE_REF": github["base_ref"], "GITHUB_HEAD_REF": github["head_ref"],
            "GITHUB_REPOSITORY": github["repository"], "GITHUB_REPOSITORY_OWNER": github["repository_owner"],
            "GITHUB_ACTOR": github["actor"], "GITHUB_SERVER_URL": github["server_url"],
            "GITHUB_API_URL": github["api_url"], "GITHUB_WORKFLOW": github["workflow"],
            "GITHUB_RUN_ID": github["run_id"], "GITHUB_RUN_NUMBER": github["run_number"],
            "GITHUB_RUN_ATTEMPT": github["run_attempt"],
            "GITHUB_ENV": str(folder / "env"), "GITHUB_OUTPUT": str(folder / "output"),
            "GITHUB_STEP_SUMMARY": str(folder / "summary"), "GITHUB_PATH": str(folder / "path"),
            "RUNNER_TEMP": str(self.tmp / "runner-temp"), "RUNNER_OS": "Linux", "RUNNER_ARCH": "X64",
            "RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_NAME": "test-runner",
        })
        return env

    def run_job(self, work, github, inputs=None, extra_env=None):
        """把任务的步骤逐个走一遍，返回 JobRun。`uses:` 的步骤不执行（检出由夹具建好，python 用跑测试的这一个）；
        `run:` 的步骤先把 ${{ … }} 换成这次事件的值，再用 bash 在检出的根下真跑。if:、env:、$GITHUB_ENV、
        $GITHUB_OUTPUT、continue-on-error、working-directory 都按 GitHub 的规矩算。"""
        job = self.load_job()
        steps = job_steps(job, self.JOB)
        self.runs += 1
        context = {
            "github": github, "inputs": inputs or {}, "vars": {}, "env": {}, "steps": {}, "needs": {}, "matrix": {},
            "strategy": {}, "job": {"status": "success"},
            "runner": {"os": "Linux", "arch": "X64", "environment": "self-hosted", "name": "test-runner",
                       "temp": str(self.tmp / "runner-temp")},
        }
        if "if" in job and not condition_holds(job["if"], context, False):
            return JobRun("skipped", [(self.JOB, f"任务的 if 不成立：{job['if']}", "")])
        shared = {}
        for source in (workflow_env(), job.get("env") or {}):
            for name, value in source.items():
                shared[name] = expand(value, {**context, "env": dict(shared)})
        defaults = (job.get("defaults") or {}).get("run") or {}
        carried, failed, done = {}, False, []
        for number, step in enumerate(steps, 1):
            label = str(step.get("name") or step.get("uses") or f"第 {number} 步")
            context["env"] = {**shared, **carried}
            context["job"] = {"status": "failure" if failed else "success"}
            if not condition_holds(step.get("if", "success()"), context, failed):
                done.append((label, "跳过", ""))
                continue
            if "uses" in step:
                done.append((label, "不执行（由夹具代替）", ""))
                continue
            if "run" not in step:
                raise WorkflowReadError(f"{self.JOB} 任务的第 {number} 步既没有 uses 也没有 run")
            shell = str(step.get("shell") or defaults.get("shell") or "").split()[:1]
            if shell and shell[0] not in ("bash", "sh"):
                raise WorkflowReadError(f"{self.JOB} 任务的第 {number} 步用了这套读法不认的 shell：{step.get('shell')}")
            folder = self.tmp / "runner" / f"run-{self.runs}" / f"step-{number}"
            folder.mkdir(parents=True)
            env = self.step_environment(work, github, folder)
            env.update(context["env"])
            for name, value in (step.get("env") or {}).items():
                env[name] = expand(value, {**context, "env": dict(env)}, failed)
            env.update(extra_env or {})
            context["env"] = dict(env)
            script = folder / "script.sh"
            script.write_text(expand(step["run"], context, failed), encoding="utf-8")
            argv = ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)] if shell == ["bash"] else ["bash", "-e", str(script)]
            where = Path(work) / expand(step.get("working-directory") or defaults.get("working-directory") or "", context)
            res = run(argv, cwd=where, env=env, check=False)
            carried.update(_key_values(folder / "env"))
            if step.get("id"):
                context["steps"][str(step["id"])] = {"outputs": _key_values(folder / "output"),
                                                     "outcome": "success" if res.returncode == 0 else "failure",
                                                     "conclusion": "success" if res.returncode == 0 else "failure"}
            output = f"{res.stdout}{res.stderr}"
            if res.returncode == 0:
                done.append((label, "通过", output))
            elif _truthy(_Expression(expand(step.get("continue-on-error", "false"), context, failed), context).evaluate()):
                done.append((label, f"退出 {res.returncode}，但 continue-on-error 放过了", output))
            else:
                failed = True
                done.append((label, f"失败（退出 {res.returncode}）", output))
        return JobRun("failure" if failed else "success", done)

    def reset_world(self):
        """同一个测试里换一套远端和检出：把上一套清掉。"""
        for path in [self.origin, self.tmp / "seed", *self.tmp.glob("checkout-*")]:
            shutil.rmtree(path, ignore_errors=True)
        self.calls_log.unlink(missing_ok=True)
        self.seed = None

    def calls(self):
        if not self.calls_log.is_file():
            return []
        return [json.loads(line) for line in self.calls_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def sweeps(self):
        return [call["argv"] for call in self.calls() if call["tool"] == "secret_sweep"]

    def assertInstalledBeforeSweeping(self, run_result):
        tools = [call["tool"] for call in self.calls()]
        self.assertIn("secret_sweep", tools, f"这次没跑 tools/secret_sweep.py\n{run_result.output}")
        self.assertIn("get_gitleaks", tools[:tools.index("secret_sweep")],
                      f"跑 tools/secret_sweep.py 之前没用 {INSTALL_HINT} 装 gitleaks\n{run_result.output}")

    def assertSweepsRange(self, run_result, work, expected, ignoring=()):
        """有一次 `range <旧> <新>`，它那一段的提交（去掉 ignoring）正好是 expected。"""
        ranges = [argv for argv in self.sweeps() if argv[:1] == ["range"]]
        self.assertTrue(ranges, f"这次没用 range 扫：{self.sweeps()}\n{run_result.output}")
        scanned = []
        for argv in ranges:
            self.assertEqual(len(argv), 3, f"range 应当正好带旧提交、新提交两个参数：{argv}")
            scanned.append(self.commits_between(work, argv[1], argv[2]) - set(ignoring))
        self.assertIn(set(expected), scanned, f"range 扫的不是该扫的那一段：{ranges}\n{run_result.output}")

    def assertSweepsEverything(self, run_result):
        self.assertIn("refs", [argv[0] for argv in self.sweeps() if argv],
                      f"这次没用 refs 扫全部历史：{self.sweeps()}\n{run_result.output}")

    # ── 各种事件的夹具 ──────────────────────────────────────────────

    def dev_push(self, branch="dev", first_files=None):
        """main 之后 branch 上有三个提交：前两个是早先推上去的（那一轮检查被后一次推送取消了），第三个是这次推送新增的。
        main 自己在分叉之后又往前走了一个提交。返回（检出，事件，branch 上的三个提交）。"""
        main = self.make_origin() if self.seed is None else self.head(self.seed, "main")
        first = self.advance(branch, main, first_files or {"src/feature.py": "FLAG = True\nLIMIT = 3\n"}, "add feature flag")
        second = self.advance(branch, first, {"docs/guide.md": "# guide\n\n- install\n- run\n"}, "add guide")
        third = self.advance(branch, second, {"README.md": "# demo service\n\nNow with a feature flag.\n"}, "mention the flag")
        self.advance("main", main, {"docs/hotfix.md": "# hotfix\n\n- patched on main\n- not yet on dev\n"}, "hotfix on main")
        self.push("main", branch)
        work = self.checkout(f"checkout-{branch}", branch=branch)
        return work, self.push_event(work, branch, second, third), [first, second, third]

    def main_push(self, before="previous"):
        """main 上这次推送新增两个提交。before：previous 是推送前 main 的头；zero 是全 0（分支第一次出现）；
        gone 是一个检出里没有的提交（强推之后）。返回（检出，事件，这次新增的两个提交）。"""
        main = self.make_origin()
        gone = self.advance("rewritten", main, {"docs/draft.md": "# draft\n\n- dropped by a force push\n- never kept\n"},
                            "draft that was force-pushed away")
        first = self.advance("main", main, {"src/feature.py": "FLAG = True\nLIMIT = 3\n"}, "add feature flag")
        second = self.advance("main", first, {"docs/guide.md": "# guide\n\n- install\n- run\n"}, "add guide")
        self.push("main")
        work = self.checkout("checkout-main", branch="main")
        old = {"previous": main, "zero": ZERO, "gone": gone}[before]
        if before == "gone":
            self.assertNotEqual(self.git(work, "cat-file", "-e", f"{gone}^{{commit}}", check=False).returncode, 0,
                                "夹具不对：强推掉的提交不该在检出里")
        return work, self.push_event(work, "main", old, second), [first, second]


# ═══ 读 ci.yml：secrets 任务长什么样 ═══════════════════════════════════════


class CiSecretsJobShapeTest(unittest.TestCase):
    def test_secrets_job_always_runs_takes_the_whole_history_and_uses_no_third_party_action(self):
        """验收：ci.yml 有 secrets 这个任务；它没有 needs:，if: 里不引用 plan 的结果；它取全部历史（fetch-depth: 0）；
        它里面没有 uses: 指向 actions/ 以外的第三方动作。
        不变式：不把任何名单或密钥放进 GitHub 的设置（任务里不读 secrets.*）；不带按改动范围跳过的条件。"""
        job = workflow_job("secrets")
        if job is None:
            self.fail("ci.yml 里没有 secrets 这个任务")
        steps = job_steps(job, "secrets")
        self.assertEqual(str(job.get("name", "secrets")), "secrets",
                         "任务显示出来的名字要是 secrets：合并请求上的检查结论按这个名字认（AGENTS.md 里列的也是它）")
        self.assertNotIn("needs", job, "secrets 任务不能有 needs：它每次都跑，不等别的任务")
        conditions = [str(job["if"])] if "if" in job else []
        conditions += [str(step["if"]) for step in steps if "if" in step]
        for condition in conditions:
            self.assertNotRegex(condition, r"\bneeds\s*\.", f"secrets 任务的 if 引用了别的任务的结果：{condition}")
            self.assertNotRegex(condition, r"\bplan\b", f"secrets 任务的 if 引用了 plan：{condition}")
        used = [str(step["uses"]) for step in steps if "uses" in step]
        foreign = [action for action in used if not action.startswith(("actions/", "./"))]
        self.assertEqual(foreign, [], "secrets 任务用了 actions/ 以外的第三方动作")
        checkouts = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
        self.assertEqual(len(checkouts), 1, "secrets 任务里应当正好有一步 actions/checkout")
        self.assertEqual(str((checkouts[0].get("with") or {}).get("fetch-depth")), "0",
                         "secrets 任务的检出要取全部历史（fetch-depth: 0）")
        whole = json.dumps(job, ensure_ascii=False)
        self.assertNotRegex(whole, r"\bsecrets\s*\.\s*[A-Za-z_]", "secrets 任务读了 GitHub 设置里的密钥（secrets.*）")
        for script in ("ci-plan.mjs", "ci-jobs.mjs"):
            self.assertNotIn(script, whole, f"secrets 任务不该用 tools/{script} 按改动范围决定跑不跑")
        self.assertNotIn("continue-on-error", job, "secrets 任务不能带 continue-on-error：失败了要算失败")


# ═══ 读 ci.yml：secrets 任务在各种事件下扫哪一段（脚本换成记录调用的替身）═══════════════════════════════════════


class CiSecretsJobRunTest(CiJobTestCase):
    def test_push_to_dev_scans_everything_after_origin_main(self):
        """验收：推 dev 时范围的起点是 origin/main。dev 上有三个提交在 main 之后，这次推送只新增了第三个（前两个那一轮
        检查被取消了，没人扫过）：扫的是 origin/main 之后的全部三个，不是「这次推送新增的」那一个。ui-a 同样处理。"""
        for branch in ("dev", "ui-a"):
            with self.subTest(branch):
                self.reset_world()
                work, github, commits = self.dev_push(branch)
                self.assertEqual(self.commits_between(work, "origin/main", github["sha"]), set(commits), "夹具不对")
                result = self.run_job(work, github)
                self.assertEqual(result.result, "success", result.output)
                self.assertInstalledBeforeSweeping(result)
                self.assertSweepsRange(result, work, commits)

    def test_push_to_main_scans_the_new_commits_and_falls_back_to_the_whole_history(self):
        """验收：推 main 时有「旧提交不可用就扫全部历史」的兜底。旧提交可用时扫这次推送新增的提交（range）；
        旧提交是全 0（分支第一次出现）、或检出里没有（强推之后）时，改扫全部历史（refs）。"""
        with self.subTest("旧提交可用：扫这次推送新增的提交"):
            work, github, commits = self.main_push("previous")
            result = self.run_job(work, github)
            self.assertEqual(result.result, "success", result.output)
            self.assertInstalledBeforeSweeping(result)
            self.assertSweepsRange(result, work, commits)
        for label, before in (("旧提交是全 0", "zero"), ("旧提交不在检出里（强推之后）", "gone")):
            with self.subTest(label):
                self.reset_world()
                work, github, _ = self.main_push(before)
                result = self.run_job(work, github)
                self.assertEqual(result.result, "success", result.output)
                self.assertInstalledBeforeSweeping(result)
                self.assertSweepsEverything(result)

    def test_pull_request_scans_the_commits_the_pull_request_brings(self):
        """要做的事 2（合并请求：扫这个合并请求带进来的提交）。这个合并请求只改了文档，同样要扫。
        github.sha 是合并提交：第一父是当时的基线，第二父是合并请求的头。"""
        main = self.make_origin()
        base = self.advance("dev", main, {"src/feature.py": "FLAG = True\nLIMIT = 3\n"}, "add feature flag")
        first = self.advance("issue-99", base, {"docs/guide.md": "# guide\n\n- install\n- run\n"}, "add guide")
        head = self.advance("issue-99", first, {"docs/guide.md": "# guide\n\n- install\n- run\n- check\n"}, "extend guide")
        self.git(self.seed, "checkout", "-q", "--detach", base)
        self.git(self.seed, "merge", "-q", "--no-ff", "-m", "Merge issue-99 into dev", head)
        merge = self.head(self.seed)
        self.assertEqual(self.parents(self.seed), [base, head], "夹具不对：合并提交的两个父应当是基线和合并请求的头")
        self.push("main", "dev", "issue-99", f"{merge}:refs/pull/7/merge")
        work = self.checkout("checkout-pull", pull=7)
        pull = {"number": 7, "base": {"ref": "dev", "sha": base}, "head": {"ref": "issue-99", "sha": head}}
        github = self.github(work, "pull_request", "refs/pull/7/merge", merge, base_ref="dev", head_ref="issue-99",
                             event={"action": "synchronize", "number": 7, "pull_request": pull})
        result = self.run_job(work, github)
        self.assertEqual(result.result, "success", result.output)
        self.assertInstalledBeforeSweeping(result)
        self.assertSweepsRange(result, work, [first, head], ignoring=[merge])

    def test_schedule_and_manual_runs_scan_the_whole_history(self):
        """要做的事 2（每天定时那一次、手动运行：扫全部历史）。"""
        main = self.make_origin()
        work = self.checkout("checkout-main", branch="main")
        events = (
            ("每天定时", self.github(work, "schedule", "refs/heads/main", main, {"schedule": "0 11 * * *"}), {}),
            ("手动运行", self.github(work, "workflow_dispatch", "refs/heads/main", main,
                                 {"inputs": {"full": "false", "report_run": "", "runner": ""}}),
             {"full": False, "report_run": "", "runner": ""}),
        )
        for label, github, inputs in events:
            with self.subTest(label):
                self.calls_log.unlink(missing_ok=True)
                result = self.run_job(work, github, inputs=inputs)
                self.assertEqual(result.result, "success", result.output)
                self.assertInstalledBeforeSweeping(result)
                self.assertSweepsEverything(result)

    def test_job_fails_when_the_sweep_does_not_pass(self):
        """不变式（出错不报通过）和要做的事 4（secrets 任务失败时合并请求不能合）：tools/secret_sweep.py 退出 1（有命中）
        或 2（出错）时，secrets 任务的结论是失败。对照：退出 0 时任务通过。"""
        work, github, _ = self.dev_push()
        for code, expected in ((0, "success"), (1, "failure"), (2, "failure")):
            with self.subTest(f"secret_sweep.py 退出 {code}"):
                self.calls_log.unlink(missing_ok=True)
                result = self.run_job(work, github, extra_env={"SWEEP_STUB_EXIT": str(code)})
                self.assertTrue(self.sweeps(), f"这次没跑 tools/secret_sweep.py\n{result.output}")
                self.assertEqual(result.result, expected, result.output)


# ═══ 读 ci.yml：secrets 任务从头跑到尾（真脚本、真 gitleaks）═══════════════════════════════════════


class RealGitleaksCiEndToEndTest(CiJobTestCase):
    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)

    def run_real(self, work, github):
        self.assertTrue(SWEEP.is_file(), "tools/secret_sweep.py 还不存在")
        return self.run_job(work, github)

    def test_push_to_dev_catches_a_secret_from_an_earlier_cancelled_round(self):
        """验收（推 dev 时范围的起点是 origin/main），从头跑到尾：假密钥在 dev 上早先推上去的那个提交里（那一轮检查被取消了），
        这次推送新增的提交是干净的。secrets 任务失败，日志里有规则名和文件，没有命中的值。
        对照：三个提交都干净时任务通过。"""
        with self.subTest("假密钥在早先推上去的提交里"):
            self.make_origin(self.gitleaks)
            token = fake_token()
            work, github, _ = self.dev_push(first_files={LEAK_FILE: env_text(token)})
            result = self.run_real(work, github)
            self.assertEqual(result.result, "failure", result.output)
            self.assertIn(RULE, result.output, "任务的日志里没有规则名")
            self.assertIn(LEAK_FILE, result.output, "任务的日志里没有命中的文件")
            self.assertNoSecret(result.output, token)
        with self.subTest("对照：都干净"):
            self.reset_world()
            self.make_origin(self.gitleaks)
            work, github, _ = self.dev_push()
            result = self.run_real(work, github)
            self.assertEqual(result.result, "success", result.output)

    def test_first_push_of_main_scans_history_that_no_range_covers(self):
        """验收（推 main 时旧提交不可用就扫全部历史），从头跑到尾：旧提交是全 0，假密钥只在 main 上一个早已被后续提交
        删掉的版本里。secrets 任务失败，日志里有规则名和文件，没有命中的值。"""
        main = self.make_origin(self.gitleaks)
        token = fake_token()
        self.advance("main", main, {LEAK_FILE: env_text(token)}, "add the deploy credential")
        self.advance("main", "main", {LEAK_FILE: env_text(workers="6")}, "move the credential out of the repository")
        tip = self.advance("main", "main", {"docs/guide.md": "# guide\n\n- install\n- run\n"}, "add guide")
        self.push("main")
        work = self.checkout("checkout-main", branch="main")
        result = self.run_real(work, self.push_event(work, "main", ZERO, tip))
        self.assertEqual(result.result, "failure", result.output)
        self.assertIn(RULE, result.output, "任务的日志里没有规则名")
        self.assertIn(LEAK_FILE, result.output, "任务的日志里没有命中的文件")
        self.assertNoSecret(result.output, token)


# ═══ 读 ci.yml：lead-slow 任务里装 gitleaks 的那一步 ═══════════════════════════════════════


class CiLeadSlowInstallStepTest(unittest.TestCase):
    def test_lead_slow_installs_gitleaks_and_exports_its_path_before_the_lead_tests(self):
        """验收：lead-slow 任务里有装 gitleaks 并写 ORCBOARD_GITLEAKS 的一步，排在跑测试那一步之前
        （写法和 test 任务里的一样：跑 tools/get_gitleaks.py，把 ORCBOARD_GITLEAKS=<路径> 写进 $GITHUB_ENV）。"""
        job = workflow_job("lead-slow")
        if job is None:
            self.fail("ci.yml 里没有 lead-slow 这个任务")
        scripts = [str(step.get("run") or "") for step in job_steps(job, "lead-slow")]
        tests = [
            i for i, script in enumerate(scripts)
            if "tools/run_py_shards.py" in script and "tests/lead" in script
        ]
        self.assertEqual(len(tests), 1, "lead-slow 任务里找不到唯一的跑 tests/lead 的步骤")
        installs = [i for i, script in enumerate(scripts) if "tools/get_gitleaks.py" in script]
        self.assertTrue(installs, "lead-slow 任务里没有跑 tools/get_gitleaks.py 的步骤")
        before = [i for i in installs if i < tests[0]]
        self.assertTrue(before, "跑 tools/get_gitleaks.py 的步骤不在跑 tests/lead 的步骤之前")
        script = scripts[before[0]]
        self.assertIn("ORCBOARD_GITLEAKS", script, "安装步骤没写 ORCBOARD_GITLEAKS")
        self.assertIn("GITHUB_ENV", script, "安装步骤没把路径写进 $GITHUB_ENV")


if __name__ == "__main__":
    unittest.main()
