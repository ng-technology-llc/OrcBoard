"""提交前和推送前用 gitleaks 拦密钥（#1）：tools/secret_gate.py、两个钩子和 CI 的安装步骤。只写验收和不变式。

测试分两类：
- 用真 gitleaks 的（类名以 RealGitleaks 开头）：可执行文件由环境变量 ORCBOARD_GITLEAKS 给。本机没设时跳过并打印原因；
  在 CI 上（GITHUB_ACTIONS=true）没设或指向的文件不能执行时失败，不跳过。CI 的 test 任务先跑
  `python3 tools/get_gitleaks.py`，把它打印的路径写进 $GITHUB_ENV。
- 不用真 gitleaks 的：找不到 gitleaks、gitleaks 自己出错（桩）、推往本地去处、推送去处扫不扫（#2，gitleaks 换成只记账的桩）、
  两个钩子的顺序（三个工具换成桩）、CI 的安装步骤。本机照常跑。

假密钥都在运行时拼出来：本文件的文本里没有能被 gitleaks 或 GitHub 推送拦截认出的整串（RealGitleaksSelfCheckTest 用闸本身核对）。
推往「GitHub 地址」的测试用 `url.<本地裸仓库>.insteadOf` 把地址改写到本地裸仓库，并设 GIT_ALLOW_PROTOCOL=file，不联网。

#2 以后，推送去处扫不扫和隐私闸（tools/privacy_gate.py）是同一个判断：只有认得出是本地的去处不扫，带主机的地址不管主机叫什么
都扫，带传输前缀和认不出的写法拒推。PushDestinationTest、RealGitleaksPushDestinationTest 里标着「保持」的行今天就通过，
其余的今天不通过，等实现。

#31 以后密钥检查不认文件里自带的放行记号和放行清单（.gitleaksignore），放行只认 .gitleaks.toml：提交前、推送前两个入口的
用例在「不认文件里自带的放行记号和放行清单（#31）」一节，tree、refs、range 三个入口的在 tests/test_secret_sweep.py。
那一节里今天不通过的用例都用真 gitleaks；标着「保持」的今天就通过，是实现不许改坏的现有行为。
"""

import ast
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import string
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "tools" / "secret_gate.py"
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"
HOOKS = ROOT / ".githooks"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"

INSTALL_HINT = "python3 tools/get_gitleaks.py"
ZERO = "0" * 40
GITHUB_HTTPS = "https://github.com/example-org/example-repo.git"
GITHUB_SCP = "git@github.com:example-org/example-repo.git"
GITHUB_UNREADABLE = "https://github.com/example-org/unreachable-repo.git"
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


def real_gitleaks(test):
    """真 gitleaks 的路径。本机没设 ORCBOARD_GITLEAKS 时跳过并打印原因；CI 上没设或不能执行时判失败。"""
    path = os.environ.get("ORCBOARD_GITLEAKS", "")
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    reason = "没设 ORCBOARD_GITLEAKS" if not path else "ORCBOARD_GITLEAKS 指向的文件不存在或不能执行"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        test.fail(f"CI 上用真 gitleaks 的测试必须跑，不能跳过：{reason}。ci.yml 的 test 任务要在「Run checks」之前跑 "
                  f"{INSTALL_HINT}，把它打印的路径以 ORCBOARD_GITLEAKS=<路径> 写进 $GITHUB_ENV")
    note = (f"{reason}，跳过用真 gitleaks 的测试（打桩的照常跑）；要在本机跑，先 {INSTALL_HINT}，"
            "再把它打印的路径设进 ORCBOARD_GITLEAKS")
    if not _skip_noted:
        _skip_noted.append(True)
        print(f"\ntest_secret_gate: {note}", file=sys.stderr)
    test.skipTest(note)


def run(argv, cwd, env, stdin=None, check=True):
    res = subprocess.run(argv, cwd=cwd, env=env, input=stdin if stdin is not None else "", capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if check and res.returncode != 0:
        raise AssertionError(f"命令失败（{res.returncode}）：{shlex.join(map(str, argv))}\n{res.stdout}{res.stderr}")
    return res


class GateTestCase(unittest.TestCase):
    """每个测试一个临时目录：自己的 HOME、空的缓存目录、不读全局和系统的 git 设置、git 只许走本地。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="secret-gate-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = dict(os.environ)
        for name in GIT_HOOK_VARS:
            env.pop(name, None)
        for name in [n for n in env if n.startswith("GIT_CONFIG")]:
            env.pop(name)
        env.pop("ORCBOARD_GITLEAKS", None)
        (self.tmp / "home").mkdir()
        env.update({
            "HOME": str(self.tmp / "home"),
            "XDG_CACHE_HOME": str(self.tmp / "cache"),
            "XDG_CONFIG_HOME": str(self.tmp / "xdg-config"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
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

    def commit(self, repo, message):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)
        return self.head(repo)

    def head(self, repo):
        return self.git(repo, "rev-parse", "HEAD").stdout.strip()

    def make_repo(self, name="work"):
        """一个有一次初始提交的仓库：README、部署设置（第 12 行 GITHUB_PAT 为空）、一份源码、一份文档。
        检出里有 .gitleaks.toml 时一并放进去，闸不论读检出的还是仓库的设置，用的都是同一份。"""
        repo = self.tmp / name
        run(["git", "init", "-q", "-b", "main", str(repo)], cwd=self.tmp, env=self.env)
        for key, value in (("user.name", "Gate Tester"), ("user.email", "gate-tester@example.invalid"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            self.git(repo, "config", key, value)
        self.write(repo, "README.md", "# demo service\n\nA small service used by the secret gate tests.\n")
        self.write(repo, LEAK_FILE, env_text())
        self.write(repo, "src/app.py", "def main():\n    return 'ok'\n\n\nif __name__ == '__main__':\n    main()\n")
        self.write(repo, "docs/old-notes.md", "# old notes\n\n- first draft\n- second draft\n")
        if GITLEAKS_CONFIG.is_file():
            shutil.copyfile(GITLEAKS_CONFIG, repo / ".gitleaks.toml")
        self.commit(repo, "initial commit")
        return repo

    def snapshot(self, repo):
        """HEAD、暂存区、工作区状态和每个文件的内容：闸跑前跑后要一样。"""
        files = {}
        for path in sorted(Path(repo).rglob("*")):
            if ".git" in path.relative_to(repo).parts or not path.is_file():
                continue
            files[str(path.relative_to(repo))] = path.read_bytes()
        return {
            "head": self.head(repo),
            "index": self.git(repo, "ls-files", "-s").stdout,
            "status": self.git(repo, "status", "--porcelain=v1", "-uall").stdout,
            "files": files,
        }

    # ── 闸 ──────────────────────────────────────────────

    def run_gate(self, repo, *args, stdin="", env=None):
        self.assertTrue(GATE.is_file(), "tools/secret_gate.py 还不存在")
        return run([sys.executable, "-I", str(GATE), *args], cwd=repo, env=env or self.env, stdin=stdin,
                   check=False)

    def assertNoSecret(self, res, token):
        output = res.stdout + res.stderr
        self.assertNotIn(token, output, "输出里带出了假密钥")
        self.assertNotIn(token[4:], output, "输出里带出了假密钥的主体")

    def assertReportsHit(self, res, path, line=None):
        """有命中：退出 1，输出里有规则名 github-pat，有一行同时写着文件和行号。"""
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, f"有命中应退出 1\n{output}")
        self.assertIn("github-pat", output, f"输出里没有规则名\n{output}")
        rows = [row for row in output.splitlines() if path in row]
        self.assertTrue(rows, f"输出里没有命中的文件 {path}\n{output}")
        if line is not None:
            self.assertTrue(any(re.search(rf"(?<!\d){line}(?!\d)", row) for row in rows),
                            f"写着 {path} 的行里没有行号 {line}\n{output}")

    def assertPlainFileName(self, res, path):
        """打印的文件名就是仓库里的路径 path 本身：前面不接别的路径字符，也没有多出 a/、b/ 这类前缀。"""
        output = res.stdout + res.stderr
        self.assertRegex(output, rf"(?<![\w./-]){re.escape(path)}",
                         f"打印的文件名不是 {path} 本身（前面多了 a/、b/ 这类前缀？）\n{output}")
        self.assertNotRegex(output, rf"(?<![\w./-])\w/{re.escape(path)}",
                            f"打印的文件名 {path} 前面带了 a/、b/ 这类前缀\n{output}")

    # ── 推送 ──────────────────────────────────────────────

    def make_push_world(self, tag=""):
        """本地仓库 work<tag> 和目的地裸仓库 dest<tag>.git（已有 main 和 old 两个分支，都指着初始提交）。
        两个 GitHub 地址都改写到 dest<tag>.git；GITHUB_UNREADABLE 改写到一个不存在的目录。"""
        bare = self.tmp / f"dest{tag}.git"
        run(["git", "init", "-q", "--bare", str(bare)], cwd=self.tmp, env=self.env)
        work = self.make_repo(f"work{tag}")
        self.git(work, "push", "-q", str(bare), "main", "main:old")
        self.git(work, "config", f"url.{bare}.insteadOf", GITHUB_HTTPS)
        self.git(work, "config", "--add", f"url.{bare}.insteadOf", GITHUB_SCP)
        self.git(work, "config", f"url.{self.tmp / f'missing{tag}.git'}.insteadOf", GITHUB_UNREADABLE)
        return work, bare

    def push_direct(self, work, bare, *refspecs):
        """不经过闸直接推进目的地，当作闸出现以前就在那里的提交。"""
        self.git(work, "push", "-q", "--force", str(bare), *refspecs)

    def branch_commit(self, work, branch, base, files, message):
        self.git(work, "checkout", "-q", "-B", branch, base)
        for rel, content in files.items():
            self.write(work, rel, content)
        sha = self.commit(work, message)
        self.git(work, "checkout", "-q", "main")
        return sha


def push_rows(*rows):
    """推送钩子的标准输入：每行 `<本地引用> <本地提交> <远端引用> <远端提交>`。"""
    return "".join(" ".join(row) + "\n" for row in rows)


def make_stub_gitleaks(directory, log, exit_code=1, message="FTL unable to load gitleaks config, err: permission denied"):
    """假 gitleaks：每次被调都在 log 里记一行参数，往 stderr 写一行报错，按 exit_code 退出。
    真 gitleaks 自己出错时退出 1（和默认的「有命中」同一个码），所以默认退出 1。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gitleaks"
    path.write_text("#!/bin/sh\n"
                    f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
                    f"echo {shlex.quote(message)} >&2\n"
                    f"exit {exit_code}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def called(log):
    return log.is_file() and log.read_text(encoding="utf-8").strip() != ""


# ═══ 用真 gitleaks：提交前 ═══════════════════════════════════════


class RealGitleaksCommitTest(GateTestCase):
    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)
        self.env = self.env_with(self.gitleaks)

    def test_staged_fake_secret_is_blocked_with_rule_file_and_line_but_not_the_value(self):
        """验收：暂存一个含假密钥的文件后提交，被拦，退出非 0，输出里没有那串假密钥。"""
        repo = self.make_repo()
        token = fake_token()
        self.write(repo, LEAK_FILE, env_text(token))
        self.git(repo, "add", LEAK_FILE)
        res = self.run_gate(repo)
        self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
        self.assertNoSecret(res, token)

    def test_new_staged_file_with_fake_secret_is_blocked(self):
        """验收：暂存的是新文件时一样拦。"""
        repo = self.make_repo()
        token = fake_token()
        self.write(repo, "ops/release.env", f"RELEASE_CHANNEL=beta\nRELEASE_BOT_PAT={token}\nRELEASE_REGION=eu\n")
        self.git(repo, "add", "ops/release.env")
        res = self.run_gate(repo)
        self.assertReportsHit(res, "ops/release.env", 2)
        self.assertNoSecret(res, token)

    def test_only_the_staged_content_counts(self):
        """验收（暂存后提交被拦）和不变式（只读将要提交的内容）：假密钥暂存后工作区改回干净但没暂存，照样拦；
        只在工作区、没暂存的假密钥不拦。"""
        with self.subTest("暂存了假密钥，工作区已改干净"):
            repo = self.make_repo("staged")
            token = fake_token()
            self.write(repo, LEAK_FILE, env_text(token))
            self.git(repo, "add", LEAK_FILE)
            self.write(repo, LEAK_FILE, env_text(workers="6"))
            res = self.run_gate(repo)
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("假密钥只在工作区，暂存的是干净的改动"):
            repo = self.make_repo("unstaged")
            token = fake_token()
            self.write(repo, LEAK_FILE, env_text(workers="6"))
            self.git(repo, "add", LEAK_FILE)
            self.write(repo, LEAK_FILE, env_text(token, workers="6"))
            res = self.run_gate(repo)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertNoSecret(res, token)

    def test_same_commit_passes_after_the_secret_is_removed(self):
        """验收：去掉假密钥后，同一次提交通过。"""
        repo = self.make_repo()
        token = fake_token()
        self.write(repo, LEAK_FILE, env_text(token, workers="8"))
        self.git(repo, "add", LEAK_FILE)
        self.assertEqual(self.run_gate(repo).returncode, 1)
        self.write(repo, LEAK_FILE, env_text(workers="8"))
        self.git(repo, "add", LEAK_FILE)
        res = self.run_gate(repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_gate_changes_nothing(self):
        """不变式：只读将要提交的内容，不改工作区、暂存区和提交（拦下和放行都一样）。"""
        for label, token in (("有命中", fake_token()), ("干净", "")):
            with self.subTest(label):
                repo = self.make_repo(f"repo-{'hit' if token else 'clean'}")
                self.write(repo, LEAK_FILE, env_text(token, workers="5"))
                self.write(repo, "notes/todo.md", "- untracked note\n- second line\n")
                self.git(repo, "add", LEAK_FILE)
                before = self.snapshot(repo)
                res = self.run_gate(repo)
                self.assertEqual(res.returncode, 1 if token else 0, res.stdout + res.stderr)
                self.assertEqual(self.snapshot(repo), before, "闸改了工作区、暂存区或提交")

    def test_binary_deleted_and_renamed_entries_pass_when_clean(self):
        """验收（干净的提交通过），用真实数据：暂存区里有二进制文件、被删除的文件、改名的文件，都干净时放行。"""
        repo = self.make_repo()
        self.write(repo, "assets/icon.png", b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4)
        self.git(repo, "rm", "-q", "docs/old-notes.md")
        self.git(repo, "mv", "src/app.py", "src/main.py")
        self.write(repo, "README.md", "# demo service\n\nRenamed the entry point to src/main.py.\n")
        self.git(repo, "add", "-A")
        res = self.run_gate(repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_git_commit_through_a_hook_is_blocked_and_then_passes(self):
        """真走一次 git commit（钩子里调闸）：`git commit`、`git commit -a`（git 给钩子的是临时暂存区 index.lock），
        以及 `git worktree` 建的工作树里（git 给钩子设了 GIT_DIR 和 GIT_INDEX_FILE）都拦；去掉假密钥后同一次提交通过。"""
        self.assertTrue(GATE.is_file(), "tools/secret_gate.py 还不存在")
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        hook = hooks / "pre-commit"
        hook.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(GATE))}\n", encoding="utf-8")
        hook.chmod(0o755)
        cases = (("git add 之后 git commit", False, False), ("git commit -a", True, False),
                 ("git worktree 建的工作树里 git commit -a", True, True))
        for index, (label, all_flag, linked) in enumerate(cases):
            with self.subTest(label):
                repo = self.make_repo(f"repo-{index}")
                self.git(repo, "config", "core.hooksPath", str(hooks))
                if linked:
                    worktree = self.tmp / f"linked-{index}"
                    self.git(repo, "worktree", "add", "-q", "-b", "side", str(worktree))
                    repo = worktree
                start = self.head(repo)
                token = fake_token()
                self.write(repo, LEAK_FILE, env_text(token, workers="7"))
                if not all_flag:
                    self.git(repo, "add", LEAK_FILE)
                argv = ["commit", "-q", *(["-a"] if all_flag else []), "-m", "tune workers"]
                res = self.git(repo, *argv, check=False)
                self.assertNotEqual(res.returncode, 0, "带假密钥的提交没被拦")
                self.assertEqual(self.head(repo), start, "带假密钥的提交进了历史")
                self.assertNoSecret(res, token)
                self.write(repo, LEAK_FILE, env_text(workers="7"))
                if not all_flag:
                    self.git(repo, "add", LEAK_FILE)
                res = self.git(repo, *argv, check=False)
                self.assertEqual(res.returncode, 0, f"去掉假密钥后提交没通过\n{res.stdout}{res.stderr}")
                self.assertNotEqual(self.head(repo), start)


# ═══ 用真 gitleaks：推送前 ═══════════════════════════════════════


class RealGitleaksPushTest(GateTestCase):
    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)
        self.env = self.env_with(self.gitleaks)

    def leaky_main(self, work):
        """main 上加一个带假密钥的提交，返回（初始提交，新提交，假密钥）。"""
        base = self.head(work)
        token = fake_token()
        self.write(work, LEAK_FILE, env_text(token, workers="9"))
        return base, self.commit(work, "tune workers"), token

    def test_push_to_github_with_secret_is_blocked(self):
        """验收：带假密钥的提交推往 GitHub 地址，被拦（https 和 scp 两种写法）。"""
        for index, url in enumerate((GITHUB_HTTPS, GITHUB_SCP)):
            with self.subTest(url):
                work, _ = self.make_push_world(str(index))
                base, leak, token = self.leaky_main(work)
                res = self.run_gate(work, "push", url, stdin=push_rows(("refs/heads/main", leak, "refs/heads/main", base)))
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertNoSecret(res, token)

    def test_push_to_local_bare_repository_is_not_scanned(self):
        """验收：同样的提交推往本地裸仓库，不扫，放行。"""
        work, bare = self.make_push_world()
        base, leak, token = self.leaky_main(work)
        res = self.run_gate(work, "push", str(bare), stdin=push_rows(("refs/heads/main", leak, "refs/heads/main", base)))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNoSecret(res, token)

    def test_one_leaky_ref_among_several_blocks_the_push(self):
        """验收：一次推送带多个引用（删除一个旧分支、推一个干净的新分支、推一个带假密钥的新分支），其中一个含假密钥，被拦。"""
        work, _ = self.make_push_world()
        base = self.head(work)
        clean = self.branch_commit(work, "docs", base, {"docs/guide.md": "# guide\n\n- install\n- run\n"}, "add guide")
        token = fake_token()
        leak = self.branch_commit(work, "release", base, {"ops/release.env": f"CHANNEL=beta\nBOT_PAT={token}\n"},
                                  "add release settings")
        stdin = push_rows(("(delete)", ZERO, "refs/heads/old", base),
                          ("refs/heads/docs", clean, "refs/heads/docs", ZERO),
                          ("refs/heads/release", leak, "refs/heads/release", ZERO))
        res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin)
        self.assertReportsHit(res, "ops/release.env", 2)
        self.assertNoSecret(res, token)

    def parents(self, repo, rev="HEAD"):
        return self.git(repo, "rev-list", "--parents", "-n", "1", rev).stdout.split()[1:]

    def diverge(self, work, side_files, main_files):
        """从 main 现在的提交分出 side 分支，两边各提交一次，停在 main 上；返回分叉点。"""
        base = self.head(work)
        self.branch_commit(work, "side", base, side_files, "side work")
        for rel, content in main_files.items():
            self.write(work, rel, content)
        self.commit(work, "main work")
        return base

    def merge_side_adding_a_file(self, tag, token):
        """把 side 合进 main，合并提交里另外新加 ops/merged.env（第 2 行是 BOT_PAT）；返回（仓库，分叉点，合并提交）。"""
        work, _ = self.make_push_world(tag)
        base = self.diverge(work, {"docs/guide.md": "# guide\n\n- install\n- run\n"},
                            {"README.md": "# demo service\n\nMain keeps moving.\n"})
        self.git(work, "merge", "-q", "--no-ff", "--no-commit", "side")
        self.write(work, "ops/merged.env", f"CHANNEL=beta\nBOT_PAT={token}\nREGION=eu\n")
        merge = self.commit(work, "merge side")
        self.assertEqual(len(self.parents(work)), 2, "夹具不对：这不是合并提交")
        return work, base, merge

    def merge_side_resolving_a_conflict(self, tag, token):
        """两边都改了 config/deploy.env 的同一行，合并冲突；解决冲突时写下整份文件（第 12 行是 GITHUB_PAT）；
        返回（仓库，分叉点，合并提交）。"""
        work, _ = self.make_push_world(tag)
        base = self.diverge(work, {LEAK_FILE: env_text(workers="6")}, {LEAK_FILE: env_text(workers="8")})
        merged = self.git(work, "merge", "--no-ff", "side", check=False)
        self.assertNotEqual(merged.returncode, 0, "夹具不对：两边改了同一行，合并应当冲突")
        self.assertEqual(self.git(work, "diff", "--name-only", "--diff-filter=U").stdout.split(), [LEAK_FILE],
                         "夹具不对：冲突的文件不是 config/deploy.env")
        self.write(work, LEAK_FILE, env_text(token, workers="7"))
        merge = self.commit(work, "merge side")
        self.assertEqual(len(self.parents(work)), 2, "夹具不对：这不是合并提交")
        return work, base, merge

    def test_secret_brought_in_by_a_merge_commit_blocks_the_push(self):
        """验收（带假密钥的提交推往 GitHub 地址被拦）：假密钥由合并提交本身带进来时一样拦（PR #4 首轮评审）。
        合并时新加一个文件、解决冲突时写进冲突的文件，各一例；同样的冲突干净地解决则放行，作对照。"""
        with self.subTest("合并时新加一个带假密钥的文件"):
            token = fake_token()
            work, base, merge = self.merge_side_adding_a_file("-add", token)
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", merge, "refs/heads/main", base)))
            self.assertReportsHit(res, "ops/merged.env", 2)
            self.assertNoSecret(res, token)
        with self.subTest("解决冲突时把假密钥写进冲突的文件"):
            token = fake_token()
            work, base, merge = self.merge_side_resolving_a_conflict("-conflict", token)
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", merge, "refs/heads/main", base)))
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("对照：同样的冲突干净地解决，放行"):
            work, base, merge = self.merge_side_resolving_a_conflict("-resolved", "")
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", merge, "refs/heads/main", base)))
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_clean_merge_does_not_rescan_what_the_destination_already_has(self):
        """不变式（只读将要推送的内容）：旁支上有一个目的地早已有的带假密钥的提交（闸出现以前推上去的），把旁支干净地
        合进 main 后推送，放行。合并提交只扫它自己带进来的内容，不把旁支的旧内容再报一遍。"""
        work, bare = self.make_push_world()
        base = self.head(work)
        token = fake_token()
        self.branch_commit(work, "side", base, {"ops/legacy.env": f"MODE=legacy\nLEGACY_PAT={token}\n"},
                           "legacy settings")
        self.push_direct(work, bare, "side")
        self.write(work, "README.md", "# demo service\n\nMain keeps moving.\n")
        self.commit(work, "extend readme")
        self.git(work, "merge", "-q", "--no-ff", "-m", "merge side", "side")
        merge = self.head(work)
        self.assertEqual(len(self.parents(work)), 2, "夹具不对：这不是合并提交")
        res = self.run_gate(work, "push", GITHUB_HTTPS,
                            stdin=push_rows(("refs/heads/main", merge, "refs/heads/main", base)))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNoSecret(res, token)

    def octopus_merge(self, tag, token):
        """从初始提交分出 x、y 两个分支各提交一次，main 自己再提交一次，然后把 x、y 一起合进 main（三个双亲的章鱼合并），
        合并提交里另外新加 ops/octopus.env（第 2 行是 BOT_PAT）；返回（仓库，目的地裸仓库，分叉点，合并提交）。"""
        work, bare = self.make_push_world(tag)
        base = self.head(work)
        self.branch_commit(work, "x", base, {"docs/x.md": "# x\n\n- first\n- second\n"}, "x work")
        self.branch_commit(work, "y", base, {"docs/y.md": "# y\n\n- first\n- second\n"}, "y work")
        self.write(work, "README.md", "# demo service\n\nMain keeps moving.\n")
        self.commit(work, "main work")
        self.git(work, "merge", "-q", "--no-ff", "--no-commit", "x", "y")
        self.write(work, "ops/octopus.env", f"CHANNEL=beta\nBOT_PAT={token}\nREGION=eu\n")
        merge = self.commit(work, "merge x and y")
        self.assertEqual(len(self.parents(work)), 3, "夹具不对：这不是三个双亲的合并")
        return work, bare, base, merge

    def assertRefusesOctopus(self, res, token):
        """拒推：退出 2，只打印一行原因（说的是合并），输出不带假密钥，也不带文件内容。"""
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 2, f"待推送的提交里有三个及以上双亲的合并，应拒推、退出 2\n{output}")
        rows = [row for row in output.splitlines() if row.strip()]
        self.assertEqual(len(rows), 1, f"应只打印一行原因\n{output}")
        self.assertIn("合并", rows[0], f"原因里没说是三个及以上双亲的合并（请改用两个双亲的合并）\n{output}")
        self.assertNoSecret(res, token)
        self.assertNotIn("BOT_PAT", output, "输出里带出了文件内容")

    def test_octopus_merge_among_the_pending_commits_is_refused(self):
        """验收：待推送的提交里有三个及以上双亲的合并（章鱼合并），拒推，退出 2，打印一行原因，输出不带任何内容
        （PR #4 第二轮评审，领队裁定）。这种合并的净改动扫不出来，按「出错不放行」拦下。
        章鱼合并在最上面、章鱼合并上面又有普通提交，各一例；对照：章鱼合并早已在目的地，在它上面推干净的提交，放行。"""
        with self.subTest("章鱼合并本身新加一个带假密钥的文件"):
            token = fake_token()
            work, _, base, merge = self.octopus_merge("-tip", token)
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", merge, "refs/heads/main", base)))
            self.assertRefusesOctopus(res, token)
        with self.subTest("章鱼合并上面又有一个干净的普通提交"):
            token = fake_token()
            work, _, base, _ = self.octopus_merge("-under", token)
            self.write(work, "docs/guide.md", "# guide\n\n- install\n- run\n")
            tip = self.commit(work, "add guide")
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", tip, "refs/heads/main", base)))
            self.assertRefusesOctopus(res, token)
        with self.subTest("对照：章鱼合并早已在目的地，在它上面推干净的提交，放行"):
            token = fake_token()
            work, bare, _, merge = self.octopus_merge("-known", token)
            self.push_direct(work, bare, "main")
            self.write(work, "docs/guide.md", "# guide\n\n- install\n- run\n")
            tip = self.commit(work, "add guide")
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", tip, "refs/heads/main", merge)))
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertNoSecret(res, token)

    def test_reported_file_name_has_no_diff_prefix(self):
        """验收：有命中时打印的文件名不带 a/、b/ 这类前缀（PR #4 第二轮评审，领队裁定）。
        解决冲突的合并那一例：gitleaks 解析这种合并的 diff 时会在文件名前留下 b/，闸要打印 config/deploy.env 本身。
        对照：文件真放在 b/ 目录下时，b/ 是文件名的一部分，照原样打印，不能当成前缀削掉。"""
        with self.subTest("解决冲突时把假密钥写进冲突的文件"):
            token = fake_token()
            work, base, merge = self.merge_side_resolving_a_conflict("-conflict", token)
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", merge, "refs/heads/main", base)))
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertPlainFileName(res, LEAK_FILE)
            self.assertNoSecret(res, token)
        with self.subTest("对照：文件真在 b/ 目录下"):
            work, _ = self.make_push_world("-bdir")
            base = self.head(work)
            token = fake_token()
            self.write(work, "b/notes.env", f"OWNER=ops\nNOTES_PAT={token}\n")
            leak = self.commit(work, "add notes settings")
            res = self.run_gate(work, "push", GITHUB_HTTPS,
                                stdin=push_rows(("refs/heads/main", leak, "refs/heads/main", base)))
            self.assertReportsHit(res, "b/notes.env", 2)
            self.assertPlainFileName(res, "b/notes.env")
            self.assertNoSecret(res, token)

    def test_commits_the_destination_already_has_are_not_scanned_again(self):
        """不变式（只读将要推送的内容）：目的地早已有一个带假密钥的提交（闸出现以前推上去的），在它上面推干净的提交放行，
        更新已有分支和新开分支都一样。"""
        work, bare = self.make_push_world()
        _, old_leak, token = self.leaky_main(work)
        self.push_direct(work, bare, "main")
        self.write(work, "README.md", "# demo service\n\nWorkers are tuned in config/deploy.env.\n")
        clean_main = self.commit(work, "document workers")
        feature = self.branch_commit(work, "feature", old_leak, {"src/feature.py": "FLAG = True\nLIMIT = 3\n"},
                                     "add feature flag")
        stdin = push_rows(("refs/heads/main", clean_main, "refs/heads/main", old_leak),
                          ("refs/heads/feature", feature, "refs/heads/feature", ZERO))
        res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNoSecret(res, token)

    def test_deleting_a_ref_is_not_scanned(self):
        """不变式（只读将要推送的内容）：删除引用不推送内容，不扫；删掉目的地上一个带假密钥的旧分支，放行。"""
        work, bare = self.make_push_world()
        base = self.head(work)
        token = fake_token()
        leak = self.branch_commit(work, "old-leak", base, {"ops/old.env": f"MODE=legacy\nLEGACY_PAT={token}\n"},
                                  "legacy settings")
        self.push_direct(work, bare, "old-leak")
        self.git(work, "branch", "-q", "-D", "old-leak")
        res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(("(delete)", ZERO, "refs/heads/old-leak", leak)))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNoSecret(res, token)

    def test_unreadable_destination_blocks_the_push(self):
        """不变式（出错不放行）：读不到目的地有哪些提交，拦下（退出 2）；同一推送推往读得到的目的地放行，作对照。"""
        work, _ = self.make_push_world()
        feature = self.branch_commit(work, "feature", self.head(work), {"src/feature.py": "FLAG = True\nLIMIT = 3\n"},
                                     "add feature flag")
        stdin = push_rows(("refs/heads/feature", feature, "refs/heads/feature", ZERO))
        control = self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin)
        self.assertEqual(control.returncode, 0, control.stdout + control.stderr)
        res = self.run_gate(work, "push", GITHUB_UNREADABLE, stdin=stdin)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)


# ═══ 用真 gitleaks：测试文件自己 ═══════════════════════════════════════


class RealGitleaksSelfCheckTest(GateTestCase):
    def test_test_files_hold_no_whole_fake_secret(self):
        """验收：测试文件和夹具的文本里没有能被 gitleaks 认出的整串（放在中性路径下暂存，用闸本身扫）。"""
        self.env = self.env_with(real_gitleaks(self))
        repo = self.make_repo()
        for name in ("test_secret_gate.py", "test_get_gitleaks.py"):
            source = ROOT / "tests" / name
            self.assertTrue(source.is_file(), f"tests/{name} 不在")
            self.write(repo, f"copied/{name}.txt", source.read_bytes())
        self.git(repo, "add", "-A")
        res = self.run_gate(repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


# ═══ 不用真 gitleaks ═══════════════════════════════════════


class MissingGitleaksTest(GateTestCase):
    def staged_change(self, name="work"):
        repo = self.make_repo(name)
        self.write(repo, LEAK_FILE, env_text(workers="3"))
        self.git(repo, "add", LEAK_FILE)
        return repo

    def test_commit_without_gitleaks_is_blocked_with_install_command(self):
        """验收：没装 gitleaks 时提交，被拦，退出 2，打印安装命令。"""
        repo = self.staged_change()
        res = self.run_gate(repo)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn(INSTALL_HINT, res.stdout + res.stderr)

    def test_gitleaks_outside_the_pinned_places_is_not_used(self):
        """不变式（找不到工具一律拦）：ORCBOARD_GITLEAKS 指向不存在的文件时拦下（退出 2）；PATH 上另有一个 gitleaks
        也不算找到了固定版本，不用它。"""
        with self.subTest("ORCBOARD_GITLEAKS 指向不存在的文件"):
            repo = self.staged_change("env-missing")
            res = self.run_gate(repo, env=self.env_with(self.tmp / "nowhere" / "gitleaks"))
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        with self.subTest("PATH 上有别的 gitleaks"):
            repo = self.staged_change("path-other")
            log = self.tmp / "path-gitleaks.log"
            other = make_stub_gitleaks(self.tmp / "other-bin", log, exit_code=0, message="no leaks found")
            env = self.env_with(PATH=f"{other.parent}{os.pathsep}{self.env['PATH']}")
            res = self.run_gate(repo, env=env)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn(INSTALL_HINT, res.stdout + res.stderr)
            self.assertFalse(called(log), "用了 PATH 上的 gitleaks")

    def test_push_to_github_without_gitleaks_is_blocked(self):
        """不变式（找不到工具一律拦）：往 GitHub 的推送也拦，退出 2，打印安装命令。"""
        work, _ = self.make_push_world()
        base = self.head(work)
        self.write(work, "README.md", "# demo service\n\nSecond paragraph.\n")
        new = self.commit(work, "extend readme")
        res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(("refs/heads/main", new, "refs/heads/main", base)))
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn(INSTALL_HINT, res.stdout + res.stderr)


class BrokenGitleaksTest(GateTestCase):
    """不变式（工具报错一律拦）：gitleaks 自己出错（桩：写一行报错、退出 1，和真 gitleaks 出错时一样），闸退出 2。"""

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "gitleaks-calls.log"
        self.stub = make_stub_gitleaks(self.tmp / "stub-bin", self.log)
        self.env = self.env_with(self.stub)

    def test_commit_is_blocked_when_gitleaks_fails(self):
        repo = self.make_repo()
        token = fake_token()
        self.write(repo, LEAK_FILE, env_text(token))
        self.git(repo, "add", LEAK_FILE)
        res = self.run_gate(repo)
        self.assertTrue(called(self.log), "闸没用 ORCBOARD_GITLEAKS 给的 gitleaks")
        self.assertEqual(res.returncode, 2, f"gitleaks 出错应退出 2（和「有命中」的退出码分开）\n{res.stdout}{res.stderr}")
        self.assertNoSecret(res, token)

    def test_push_to_github_is_blocked_when_gitleaks_fails(self):
        work, _ = self.make_push_world()
        base = self.head(work)
        self.write(work, "README.md", "# demo service\n\nSecond paragraph.\n")
        new = self.commit(work, "extend readme")
        res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(("refs/heads/main", new, "refs/heads/main", base)))
        self.assertTrue(called(self.log), "闸没用 ORCBOARD_GITLEAKS 给的 gitleaks")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)


class NonGithubPushTest(GateTestCase):
    """验收（推往本地裸仓库：不扫，放行）：不找 gitleaks、不调它（没装 gitleaks 的检出只拦往网络地址的推送，#2）。"""

    def test_push_to_local_destination_passes_without_touching_gitleaks(self):
        work, bare = self.make_push_world()
        base = self.head(work)
        token = fake_token()
        self.write(work, LEAK_FILE, env_text(token, workers="2"))
        leak = self.commit(work, "tune workers")
        stdin = push_rows(("refs/heads/main", leak, "refs/heads/main", base))
        log = self.tmp / "gitleaks-calls.log"
        stub = make_stub_gitleaks(self.tmp / "stub-bin", log)
        cases = (
            ("本地路径，没装 gitleaks", str(bare), None),
            ("file:// 地址，没装 gitleaks", bare.as_uri(), None),
            ("本地路径，gitleaks 一调就出错", str(bare), stub),
        )
        for label, dest, gitleaks in cases:
            with self.subTest(label):
                res = self.run_gate(work, "push", dest, stdin=stdin, env=self.env_with(gitleaks))
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertNoSecret(res, token)
                self.assertFalse(called(log), "推往本地去处时调了 gitleaks")


# ═══ 推送去处扫不扫（#2）：和隐私闸是同一个判断 ═══════════════════════════════════════

# 验收里列的地址，和 tests/test_privacy_gate_push.py、#3 是同一张表。
DEST_HTTPS = "https://github.com/o/r.git"
DEST_SCP = "git@github.com:o/r.git"
NETWORK_ADDRESSES = (
    DEST_HTTPS,
    DEST_SCP,
    "git@[github.com]:o/r.git",
    "git@[github.com:22]:o/r.git",
    "ssh://git@[github.com]:22/o/r.git",
    "git@some-alias:o/r.git",
    "some-alias:o/r.git",
    "[github.com]:o/r.git",
    "https://example.invalid/o/r.git",
)
# 今天就扫的两种写法；表里其余的今天被当成别处放行。
SCANNED_TODAY = (DEST_HTTPS, DEST_SCP)
# 验收地址表里「密码里带 @ 的 https 地址」那一行在报错和 subTest 里显示成这个，不显示拼出来的串。
AT_IN_PASSWORD_LABEL = "<https 地址，密码里带一个 @，主机是 github.com>"
# 带传输前缀的写法：拒推。第一条是验收里写的原样。最后一条今天就退出 2：前缀后面是 GitHub 的 https 地址，
# 今天被当成 GitHub，去读目的地时读不到。
TRANSPORT_PREFIXED = (
    "ext::ssh git@github.com %S o/r.git",
    "ext::ssh -p 22 git@some-alias %S o/r.git",
    "relay::https://github.com/o/r.git",
)
REFUSED_TODAY = ("relay::https://github.com/o/r.git",)
# 认不出的写法：不是本地去处，也不是「协议://主机/…」「用户@主机:路径」「主机:路径」。
UNRECOGNISED = (
    ("空串", ""),
    ("没有斜杠也没有冒号的一个词", "depot"),
    ("冒号前面没有主机", ":o/r.git"),
)


def at_in_password_address():
    """（地址, 密码）：`协议://用户:密码@主机/路径`，密码含一个 @，主机是 github.com。
    分段拼出来，文件里没有完整的串：整串长得像邮箱，会被隐私扫描拦下。"""
    password = "@".join(("kiosk7", "dock9"))
    return "".join(("https://", "deploy-bot", ":", password, "@", "github.com", "/o/r.git")), password


def network_cases():
    """（显示用的名字, 地址, 今天是不是就扫）：验收里列的每种带主机的地址。"""
    at_address, _password = at_in_password_address()
    cases = [(address, address, address in SCANNED_TODAY) for address in NETWORK_ADDRESSES]
    return cases + [(AT_IN_PASSWORD_LABEL, at_address, True)]


def make_clean_gitleaks(directory, log):
    """假 gitleaks：每次被调在 log 里记一行，照真 gitleaks「没有命中」的样子往标准输出写一个空的 JSON 列表，退出 0。
    闸调没调它，就是这次推送扫没扫。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gitleaks"
    path.write_text("#!/bin/sh\n"
                    f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
                    "printf '[]\\n'\n"
                    "exit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class DestinationWorld:
    """PushDestinationTest、RealGitleaksPushDestinationTest 共用的夹具。"""

    def destination_world(self, tag=""):
        """本地仓库、目的地裸仓库、main 上一个带假密钥的新提交。返回（仓库, 裸仓库, 引用行, 假密钥）。"""
        work, bare = self.make_push_world(tag)
        with open(work / ".git" / "info" / "exclude", "a", encoding="utf-8") as handle:
            handle.write("/depot/\n")
        base = self.head(work)
        token = fake_token()
        self.write(work, LEAK_FILE, env_text(token, workers="2"))
        leak = self.commit(work, "tune workers")
        return work, bare, push_rows(("refs/heads/main", leak, "refs/heads/main", base)), token

    def route(self, work, target, *addresses):
        """让 git 把这些假地址改读到 target（本地路径）。target 不存在时，这些地址就读不到。"""
        for address in addresses:
            self.git(work, "config", "--add", f"url.{target}.insteadOf", address)

    def local_destinations(self, work, bare):
        """验收和「要做的事」第 1 条列的每种本地去处，都是真的裸仓库（内容和 bare 一样）。相对路径从 work 算起。"""
        inside = work / "depot" / "r.git"
        colon = work / "depot" / "2026:12" / "r.git"
        home = Path(self.env["HOME"]) / "depot" / "r.git"
        for copy in (inside, colon, home):
            if not copy.exists():
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(bare, copy)
        return (
            ("绝对路径上的裸仓库", str(bare)),
            ("./ 开头的相对路径", "./depot/r.git"),
            ("../ 开头的相对路径", f"../{bare.name}"),
            ("~ 开头的路径", "~/depot/r.git"),
            ("斜杠之后带冒号的本地路径", "depot/2026:12/r.git"),
            ("file:// 地址", bare.as_uri()),
        )


class PushDestinationTest(DestinationWorld, GateTestCase):
    """验收：`tools/secret_gate.py push` 对每种地址的「扫或不扫」和 `tools/privacy_gate.py push` 一致。
    gitleaks 换成只记账、报「没有命中」的桩：闸调了它就是扫了，没调就是没扫。两道闸在同一次推送上的结论
    另由 tests/test_privacy_gate_push.py 的 BothGatesTest 直接对比。"""

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "gitleaks-calls.log"
        self.env = self.env_with(make_clean_gitleaks(self.tmp / "stub-bin", self.log))

    def push(self, work, address, stdin, env=None):
        """跑一次闸，返回（结果, 这次有没有调 gitleaks）。"""
        self.log.write_text("", encoding="utf-8")
        res = self.run_gate(work, "push", address, stdin=stdin, env=env)
        return res, called(self.log)

    def test_every_network_address_is_scanned(self):
        """验收：验收里列的每种带主机的地址都扫（不管主机叫什么、带不带方括号）。"""
        work, bare, stdin, token = self.destination_world()
        self.route(work, bare, *(address for _label, address, _kept in network_cases()))
        _at_address, password = at_in_password_address()
        for label, address, kept in network_cases():
            with self.subTest(地址=label + ("（保持）" if kept else "")):
                res, scanned = self.push(work, address, stdin)
                self.assertTrue(scanned, f"推往 {label} 没有扫（没调 gitleaks）\n{res.stdout}{res.stderr}")
                self.assertEqual(res.returncode, 0, f"桩报的是没有命中，应退出 0\n{res.stdout}{res.stderr}")
                self.assertNoSecret(res, token)
                self.assertNotIn(password, res.stdout + res.stderr, "输出里带出了地址里的密码")

    def test_local_destinations_are_not_scanned(self):
        """验收（保持）：同一个提交推往每种本地去处，不扫，退出 0。"""
        work, bare, stdin, token = self.destination_world()
        for label, address in self.local_destinations(work, bare):
            with self.subTest(去处=label + "（保持）"):
                res, scanned = self.push(work, address, stdin)
                self.assertFalse(scanned, f"推往本地去处（{label}）时调了 gitleaks")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertNoSecret(res, token)

    def test_transport_prefix_and_unrecognised_addresses_are_refused(self):
        """要做的事 1、2：带传输前缀的写法和认不出的写法不放行，拒推，退出 2——密钥闸和隐私闸结论相同。"""
        work, _bare, stdin, token = self.destination_world()
        cases = ([(address + ("（保持）" if address in REFUSED_TODAY else ""), address) for address in TRANSPORT_PREFIXED]
                 + [(f"认不出的写法：{label}", address) for label, address in UNRECOGNISED])
        for label, address in cases:
            with self.subTest(地址=label):
                res, scanned = self.push(work, address, stdin)
                self.assertEqual(res.returncode, 2, f"推往 {label} 应拒推、退出 2\n{res.stdout}{res.stderr}")
                self.assertFalse(scanned, "拒推的地址不该去扫")
                self.assertNoSecret(res, token)

    def test_unreadable_destination_refuses_the_push_whatever_the_host(self):
        """不变式（出错不放行）：带主机的地址读不到目的地有哪些提交，拦下（退出 2），不管主机叫什么。
        对照：同一个推送推往读得到的同一种写法，扫了、放行。"""
        work, bare, stdin, token = self.destination_world()
        cases = (
            ("https://github.com/o/unreachable.git（保持）", "https://github.com/o/unreachable.git", DEST_HTTPS),
            ("git@[github.com]:o/unreachable.git", "git@[github.com]:o/unreachable.git", "git@[github.com]:o/r.git"),
            ("some-alias:o/unreachable.git", "some-alias:o/unreachable.git", "some-alias:o/r.git"),
            ("https://example.invalid/o/unreachable.git", "https://example.invalid/o/unreachable.git",
             "https://example.invalid/o/r.git"),
        )
        self.route(work, self.tmp / "missing.git", *(address for _label, address, _control in cases))
        self.route(work, bare, *NETWORK_ADDRESSES)
        for label, address, control in cases:
            with self.subTest(地址=label):
                res, scanned = self.push(work, address, stdin)
                self.assertEqual(res.returncode, 2, f"读不到目的地（{label}）应退出 2\n{res.stdout}{res.stderr}")
                self.assertFalse(scanned, "读不到目的地时不该去扫")
                self.assertNoSecret(res, token)
                res, scanned = self.push(work, control, stdin)
                self.assertTrue(scanned, f"对照：推往读得到的 {control} 没有扫\n{res.stdout}{res.stderr}")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_push_to_any_network_address_without_gitleaks_is_blocked(self):
        """不变式（找不到工具一律拦）：没装 gitleaks 时，往任何带主机的地址推都拦，退出 2，打印安装命令。"""
        work, bare, stdin, _token = self.destination_world()
        self.route(work, bare, *NETWORK_ADDRESSES)
        no_gitleaks = {key: value for key, value in self.env.items() if key != "ORCBOARD_GITLEAKS"}
        for address in (DEST_HTTPS, "git@[github.com]:o/r.git", "git@some-alias:o/r.git", "https://example.invalid/o/r.git"):
            with self.subTest(地址=address + ("（保持）" if address in SCANNED_TODAY else "")):
                res = self.run_gate(work, "push", address, stdin=stdin, env=no_gitleaks)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn(INSTALL_HINT, res.stdout + res.stderr)

    def test_ref_that_peels_to_a_tree_or_blob_is_refused(self):
        """验收：轻量标签指向树对象、附注标签指向文件对象，`tools/secret_gate.py push` 同样拒推，退出 2
        （要做的事 4：把标签剥到底之后不是提交的，一律拒推）。树和文件里就带着假密钥，今天一行都不扫就退出 0。"""
        work, bare = self.make_push_world()
        self.route(work, bare, DEST_HTTPS)
        base = self.head(work)
        token = fake_token()
        # 这个提交不推，只借它的树和文件对象。
        self.branch_commit(work, "vault", base, {"ops/vault.env": f"MODE=vault\nVAULT_PAT={token}\n"}, "vault settings")
        tree = self.git(work, "rev-parse", "vault^{tree}").stdout.strip()
        blob = self.git(work, "rev-parse", "vault:ops/vault.env").stdout.strip()
        clean = self.branch_commit(work, "docs", base, {"docs/guide.md": "# guide\n\n- install\n- run\n"}, "add guide")

        def annotated(name, target):
            self.git(work, "tag", "-a", "-m", f"snapshot {name}", name, target)
            return self.git(work, "rev-parse", f"refs/tags/{name}").stdout.strip()

        cases = (
            ("轻量标签指向树对象", "snapshot-1", tree),
            ("附注标签指向文件对象", "snapshot-2", annotated("snapshot-2", blob)),
            ("轻量标签指向文件对象", "snapshot-3", blob),
            ("附注标签指向树对象", "snapshot-4", annotated("snapshot-4", tree)),
        )
        for label, name, sha in cases:
            with self.subTest(引用=label):
                res, scanned = self.push(work, DEST_HTTPS, push_rows((f"refs/tags/{name}", sha, f"refs/tags/{name}", ZERO)))
                self.assertEqual(res.returncode, 2, f"{label} 应拒推、退出 2\n{res.stdout}{res.stderr}")
                self.assertNoSecret(res, token)
        with self.subTest(引用="一次推两个引用：一个干净的分支，一个指向树对象的轻量标签"):
            stdin = push_rows(("refs/heads/docs", clean, "refs/heads/docs", ZERO),
                              ("refs/tags/snapshot-1", tree, "refs/tags/snapshot-1", ZERO))
            res, _scanned = self.push(work, DEST_HTTPS, stdin)
            self.assertEqual(res.returncode, 2, f"同一次推送里有一个引用指向树对象，应拒推\n{res.stdout}{res.stderr}")
            self.assertNoSecret(res, token)
        with self.subTest(引用="对照（保持）：只推那个干净的分支"):
            res, scanned = self.push(work, DEST_HTTPS, push_rows(("refs/heads/docs", clean, "refs/heads/docs", ZERO)))
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue(scanned, "干净的分支也要扫过")

    def test_destination_judgement_is_not_a_second_copy(self):
        """要做的事 2：「这个去处要不要扫」只留一个函数——`tools/secret_gate.py` 自己那一份 `is_github` 删掉，
        改成调用 `tools/privacy_gate.py` 里留下的那个。"""
        source = GATE.read_text(encoding="utf-8")
        own = [node.name for node in ast.walk(ast.parse(source))
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "is_github"]
        self.assertEqual(own, [], "tools/secret_gate.py 里还有自己的一份 is_github")
        self.assertIn("privacy_gate", source, "tools/secret_gate.py 没有用 tools/privacy_gate.py 里的判断")


class RealGitleaksPushDestinationTest(DestinationWorld, GateTestCase):
    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)
        self.env = self.env_with(self.gitleaks)

    def test_secret_pushed_to_any_network_address_is_blocked(self):
        """验收：带假密钥的提交推往验收里列的每种带主机的地址，都被拦（真 gitleaks）。"""
        work, bare, stdin, token = self.destination_world()
        self.route(work, bare, *(address for _label, address, _kept in network_cases()))
        _at_address, password = at_in_password_address()
        for label, address, kept in network_cases():
            with self.subTest(地址=label + ("（保持）" if kept else "")):
                res = self.run_gate(work, "push", address, stdin=stdin)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertNoSecret(res, token)
                self.assertNotIn(password, res.stdout + res.stderr, "输出里带出了地址里的密码")


# ═══ 不认文件里自带的放行记号和放行清单（#31） ═══════════════════════════════════════
#
# gitleaks 自己带两种「放行」，写的人不用经过任何人就能用：密钥那一行写上行内放行记号；gitleaks 运行的那个目录
# （提交前、推送前都是仓库的根）下放一份 .gitleaksignore，不用暂存、不用提交就生效。#31 以后两种都不认：
# - 每一次调 gitleaks 都带 --ignore-gitleaks-allow；
# - 仓库根下有名叫 .gitleaksignore 的东西（普通文件、空文件、目录、符号链接都算），就不调 gitleaks，按「跑不成」
#   退出 2，只打印一行固定的原因。
# 放行的唯一办法是 .gitleaks.toml 里的放行项。tree、refs、range 三个入口的用例在 tests/test_secret_sweep.py。
#
# 今天不通过的用例都用真 gitleaks（「调没调 gitleaks」「带了哪些参数」用套在真 gitleaks 外面的记账壳看）；
# 标着「保持」的今天就通过，是实现不许改坏的现有行为。

RULE = "github-pat"
RELEASE_FILE = "ops/release.env"
RELEASE_LINE = 2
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


def release_text(token=""):
    """ops/release.env 的内容；token 非空时第 2 行带上它。"""
    return f"RELEASE_CHANNEL=beta\nRELEASE_BOT_PAT={token}\nRELEASE_REGION=eu\n"


def with_allow_mark(text, token):
    """把写着 token 的那一行末尾接上行内放行记号（`  # <记号>`，写的人最顺手的写法）；别的行不动。"""
    rows = text.splitlines()
    marked = [f"{row}  # {ALLOW_MARK}" if token in row else row for row in rows]
    if marked == rows:
        raise AssertionError("夹具不对：这段文本里没有这串假密钥")
    return "\n".join(marked) + "\n"


def ignore_rows(*commits, path=LEAK_FILE, line=LEAK_LINE):
    """放行清单的内容，一行一处：先是一条早先留下的旧条目，再是 path 第 line 行的那一处命中。提交前那条路的写法是
    `<文件>:<规则>:<行号>`；推送前扫的是提交，写法前面多一段提交，commits 里每个提交各写一行。"""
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


def remove_ignore(root):
    """把 plant_ignore 放下的东西拿掉。"""
    root = Path(root)
    path = root / IGNORE_NAME
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    (root / "notes" / "known-findings.txt").unlink(missing_ok=True)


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


def make_recording_gitleaks(directory, log, real):
    """套在真 gitleaks 外面的记账壳：每次被调（`version` 除外）在 log 里记一行参数，再原样交给真 gitleaks。
    闸调没调 gitleaks、带了哪些参数看 log；扫出来的结果还是真 gitleaks 的。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gitleaks"
    path.write_text("#!/bin/sh\n"
                    f"[ \"$1\" = version ] || printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
                    f"exec {shlex.quote(str(real))} \"$@\"\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class OwnAllowanceTestCase(GateTestCase):
    """#31 的夹具和断言。用真 gitleaks：本机没设 ORCBOARD_GITLEAKS 时跳过并打印原因，CI 上必须跑。"""

    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)
        self.env = self.env_with(self.gitleaks)

    def staged_leak(self, name, token, marked=False):
        """一个仓库，暂存区里 config/deploy.env 第 12 行写着假密钥（marked=True 时那一行带行内放行记号）。"""
        repo = self.make_repo(name)
        text = env_text(token)
        self.write(repo, LEAK_FILE, with_allow_mark(text, token) if marked else text)
        self.git(repo, "add", LEAK_FILE)
        return repo

    def pushed_leak(self, tag, token, marked=False):
        """本地仓库和目的地裸仓库；main 上多一个提交，config/deploy.env 第 12 行写着假密钥（marked=True 时那一行带
        行内放行记号）。返回（仓库，裸仓库，那个提交，把它推往目的地的引用行）。"""
        work, bare = self.make_push_world(tag)
        base = self.head(work)
        text = env_text(token, workers="9")
        self.write(work, LEAK_FILE, with_allow_mark(text, token) if marked else text)
        leak = self.commit(work, "tune workers")
        return work, bare, leak, push_rows(("refs/heads/main", leak, "refs/heads/main", base))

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
                         f"仓库根下有 {IGNORE_NAME}，应当不扫、退出 2（不是 0，也不是 1）\n{output}")
        rows = [row for row in output.splitlines() if row.strip()]
        self.assertEqual(len(rows), 1, f"应只打印一行固定的原因\n{output}")
        self.assertIn(IGNORE_NAME, rows[0], f"原因里没写明是哪个文件\n{output}")
        self.assertIn(".gitleaks.toml", rows[0], f"原因里没写明误报要放行得改 .gitleaks.toml\n{output}")
        self.assertNotIn(RULE, output, f"没查就不能说查出了什么：输出里不该有规则名\n{output}")
        for token in tokens:
            self.assertNoSecret(res, token)
        return rows[0]

    def assertEveryCallIgnoresInlineAllow(self, log):
        """账本里每一次调 gitleaks 都带 --ignore-gitleaks-allow。"""
        calls = [row.split() for row in log.read_text(encoding="utf-8").splitlines() if row.strip()] if log.is_file() else []
        self.assertTrue(calls, "夹具不对：闸没调 gitleaks")
        for call in calls:
            self.assertTrue(any(arg in (ALLOW_FLAG, f"{ALLOW_FLAG}=true") for arg in call),
                            f"这次调 gitleaks 没带 {ALLOW_FLAG}：{call}")


# ── 行内放行记号 ──────────────────────────────────────────────


class RealGitleaksInlineAllowTest(OwnAllowanceTestCase):
    """验收（#31）：假令牌那一行带行内放行记号，照样报出，退出 1，输出里没有令牌的值。提交前、推送前各一条。
    今天都不通过：gitleaks 认这个记号，那一处不报，闸退出 0。"""

    def test_commit_reports_a_staged_secret_whose_line_carries_the_inline_allow_mark(self):
        """提交前：暂存两个文件，各有一行带记号的假密钥，两处都报出。"""
        first, second = fake_token(), fake_token()
        repo = self.staged_leak("work", first, marked=True)
        self.write(repo, RELEASE_FILE, with_allow_mark(release_text(second), second))
        self.git(repo, "add", RELEASE_FILE)
        self.assertMarked(self.git(repo, "show", f":{LEAK_FILE}").stdout, LEAK_LINE, first)
        self.assertMarked(self.git(repo, "show", f":{RELEASE_FILE}").stdout, RELEASE_LINE, second)
        res = self.run_gate(repo)
        self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
        self.assertReportsHit(res, RELEASE_FILE, RELEASE_LINE)
        self.assertNoSecret(res, first)
        self.assertNoSecret(res, second)

    def test_push_reports_a_pushed_secret_whose_line_carries_the_inline_allow_mark(self):
        """推送前：将要推往 GitHub 地址的提交里有一行带记号的假密钥，照样报出。"""
        token = fake_token()
        work, _, leak, stdin = self.pushed_leak("", token, marked=True)
        self.assertMarked(self.git(work, "show", f"{leak}:{LEAK_FILE}").stdout, LEAK_LINE, token)
        res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin)
        self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
        self.assertNoSecret(res, token)


class RealGitleaksInlineAllowArgumentTest(OwnAllowanceTestCase):
    """要做的事 1：调 gitleaks 时带 --ignore-gitleaks-allow。壳里面是真 gitleaks，它不认的参数会让它报错退出：
    两例都退出 0，说明带上的参数真 gitleaks 认。"""

    def test_commit_scan_tells_gitleaks_to_ignore_inline_allow_marks(self):
        """提交前：暂存一处干净的改动，闸退出 0，这次调 gitleaks 带了 --ignore-gitleaks-allow。"""
        recorder, log = self.recorder()
        repo = self.make_repo()
        self.write(repo, LEAK_FILE, env_text(workers="3"))
        self.git(repo, "add", LEAK_FILE)
        res = self.run_gate(repo, env=self.env_with(recorder))
        self.assertEqual(res.returncode, 0, f"干净的改动应退出 0\n{res.stdout}{res.stderr}")
        self.assertEveryCallIgnoresInlineAllow(log)

    def test_push_scan_tells_gitleaks_to_ignore_inline_allow_marks(self):
        """推送前：把一个干净的提交推往 GitHub 地址，闸退出 0，每一次调 gitleaks 都带了 --ignore-gitleaks-allow。"""
        recorder, log = self.recorder()
        work, _ = self.make_push_world()
        base = self.head(work)
        self.write(work, "README.md", "# demo service\n\nSecond paragraph.\n")
        new = self.commit(work, "extend readme")
        res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(("refs/heads/main", new, "refs/heads/main", base)),
                            env=self.env_with(recorder))
        self.assertEqual(res.returncode, 0, f"干净的提交应退出 0\n{res.stdout}{res.stderr}")
        self.assertEveryCallIgnoresInlineAllow(log)


# ── 放行清单 .gitleaksignore ──────────────────────────────────────────────


class RealGitleaksIgnoreFileTest(OwnAllowanceTestCase):
    """验收（#31）：仓库根下有 .gitleaksignore，不扫，退出 2，输出那行固定的原因。"""

    def test_commit_is_refused_when_the_repository_root_holds_an_ignore_list_naming_the_hit(self):
        """提交前：仓库根下有 .gitleaksignore（不暂存、不提交），里面列了那一处命中：退出 2，输出那行固定的原因；不许退出 0，
        也不许退出 1。仓库的主检出、`git worktree` 建的工作树里各一例（在这个仓库干活的都在这种工作树里）。闸跑前跑后
        工作区、暂存区、提交一样（清单还在原处）。今天退出 0：清单生效，那一处不报。"""
        for label, linked in (("仓库的主检出", False), ("git worktree 建的工作树", True)):
            with self.subTest(label):
                token = fake_token()
                repo = self.make_repo(f"repo-{int(linked)}")
                if linked:
                    worktree = self.tmp / "linked"
                    self.git(repo, "worktree", "add", "-q", "-b", "side", str(worktree))
                    repo = worktree
                self.write(repo, LEAK_FILE, env_text(token))
                self.git(repo, "add", LEAK_FILE)
                plant_ignore(repo, "listed", ignore_rows())
                self.assertNotTracked(repo)
                before = self.snapshot(repo)
                self.assertRefusesIgnoreFile(self.run_gate(repo), token)
                self.assertEqual(self.snapshot(repo), before, "闸改了工作区、暂存区或提交")

    def test_push_is_refused_when_the_repository_root_holds_an_ignore_list_naming_the_hit(self):
        """推送前：仓库根下有 .gitleaksignore（不暂存、不提交），里面列了那一处命中：退出 2，输出那行固定的原因；不许退出 0，
        也不许退出 1。闸跑前跑后工作区、暂存区、提交一样。今天退出 0：清单生效，那一处不报。"""
        token = fake_token()
        work, _, leak, stdin = self.pushed_leak("", token)
        plant_ignore(work, "listed", ignore_rows(leak))
        self.assertNotTracked(work)
        before = self.snapshot(work)
        self.assertRefusesIgnoreFile(self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin), token)
        self.assertEqual(self.snapshot(work), before, "闸改了工作区、暂存区或提交")

    def refuse_both_entries_when_the_root_holds(self, kind):
        """仓库根下的 .gitleaksignore 是 kind 这种样子（没暂存、没提交）：提交前、推送前都应当拒绝。"""
        with self.subTest("提交前"):
            token = fake_token()
            repo = self.staged_leak(f"commit-{kind}", token)
            self.assertKind(plant_ignore(repo, kind, ignore_rows()), kind)
            self.assertNotTracked(repo)
            self.assertRefusesIgnoreFile(self.run_gate(repo), token)
        with self.subTest("推送前"):
            token = fake_token()
            work, _, leak, stdin = self.pushed_leak(f"-{kind}", token)
            self.assertKind(plant_ignore(work, kind, ignore_rows(leak)), kind)
            self.assertNotTracked(work)
            self.assertRefusesIgnoreFile(self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin), token)

    def test_an_empty_ignore_file_is_refused(self):
        """验收：.gitleaksignore 是空文件，退出 2。今天退出 1：空清单什么都不放行，令牌照报——可是 #31 要的是见到这个
        名字就不扫，不看里面写了什么。"""
        self.refuse_both_entries_when_the_root_holds("empty")

    def test_a_directory_named_like_the_ignore_file_is_refused(self):
        """验收：.gitleaksignore 是目录，退出 2。今天退出 1：gitleaks 读不了目录，令牌照报。"""
        self.refuse_both_entries_when_the_root_holds("dir")

    def test_an_ignore_file_that_is_a_symlink_to_nowhere_is_refused(self):
        """验收：.gitleaksignore 是指向不存在的地方的符号链接，退出 2。今天退出 1：gitleaks 当它不存在，令牌照报。
        这一条要求「有没有」按名字在不在算，不跟着链接走。"""
        self.refuse_both_entries_when_the_root_holds("dangling")


class RealGitleaksIgnoreFileNotScannedTest(OwnAllowanceTestCase):
    def test_gitleaks_is_not_called_whatever_kind_of_ignore_file_the_root_holds(self):
        """要做的事 2：调 gitleaks 之前先看仓库根下有没有名叫 .gitleaksignore 的东西，有就不调 gitleaks。
        五种样子（普通文件、空文件、目录、指向一份清单的符号链接、指向不存在的地方的符号链接）× 两个入口（提交前、推送前），
        每格一个 subTest：退出 2、那行固定的原因、gitleaks 一次也没被调。
        对照：同一个仓库根下没有 .gitleaksignore 时两个入口照常调 gitleaks，令牌报出，退出 1。"""
        recorder, log = self.recorder()
        env = self.env_with(recorder)
        token = fake_token()
        repo = self.staged_leak("commit", token)
        work, _, leak, stdin = self.pushed_leak("", token)
        entries = (("提交前", repo, (), "", ignore_rows()),
                   ("推送前", work, ("push", GITHUB_HTTPS), stdin, ignore_rows(leak)))
        for entry, where, args, rows_in, _listing in entries:
            with self.subTest(f"对照：{entry}，没有 {IGNORE_NAME}"):
                log.write_text("", encoding="utf-8")
                res = self.run_gate(where, *args, stdin=rows_in, env=env)
                self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
                self.assertTrue(called(log), "夹具不对：记账壳没记到这次调用")
        for kind, kind_label in IGNORE_KINDS:
            for entry, where, args, rows_in, listing in entries:
                with self.subTest(f"{entry}，{kind_label}"):
                    try:
                        self.assertKind(plant_ignore(where, kind, listing), kind)
                        self.assertNotTracked(where)
                        log.write_text("", encoding="utf-8")
                        self.assertRefusesIgnoreFile(self.run_gate(where, *args, stdin=rows_in, env=env), token)
                        self.assertFalse(called(log), f"根下有 {IGNORE_NAME}，还是调了 gitleaks")
                    finally:
                        remove_ignore(where)

    def test_the_reason_is_one_fixed_line(self):
        """要做的事 2（输出一行固定的原因）：同一个现场跑两次是同一行；提交前和推送前在同一个仓库根下是同一行（检查只放在
        调 gitleaks 的那个函数里，入口不各说各的）；清单里换一批内容还是同一行（原因不回显清单里写了什么）。"""
        token = fake_token()
        work, _, leak, stdin = self.pushed_leak("", token)
        # 同一个仓库里再暂存一处带假密钥的改动：提交前、推送前两个入口都有东西可扫。
        staged = fake_token()
        self.write(work, RELEASE_FILE, release_text(staged))
        self.git(work, "add", RELEASE_FILE)
        plant_ignore(work, "listed", ignore_rows(leak) + [f"{RELEASE_FILE}:{RULE}:{RELEASE_LINE}"])

        def commit_reason():
            return self.assertRefusesIgnoreFile(self.run_gate(work), token, staged)

        def push_reason():
            return self.assertRefusesIgnoreFile(self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin), token, staged)

        commit_line = commit_reason()
        self.assertEqual(commit_reason(), commit_line, "提交前同一个仓库跑两次，原因不是同一行")
        self.assertEqual(push_reason(), commit_line, "提交前和推送前在同一个仓库根下打印的不是同一行")
        (work / IGNORE_NAME).write_text("src/app.py:generic-api-key:2\nREADME.md:private-key:1\n", encoding="utf-8")
        self.assertEqual(commit_reason(), commit_line, "原因跟着清单的内容变了：它应当是固定的，不回显清单里写了什么")
        self.assertEqual(push_reason(), commit_line, "原因跟着清单的内容变了：它应当是固定的，不回显清单里写了什么")


class RealGitleaksIgnoreFileKeptTest(OwnAllowanceTestCase):
    """验收（#31）里今天就成立、实现不许改坏的几条（保持）。"""

    def test_ignore_list_only_in_a_subdirectory_still_reports(self):
        """验收（保持）：.gitleaksignore 只在子目录里、根下没有：令牌照样报出，退出 1。gitleaks 只读它运行的那个目录
        （仓库的根）下的那一份，子目录里的不算数，所以不用拒绝。清单放在带假密钥的文件旁边（config/），没暂存、没提交，
        里面按根、按子目录两种相对写法都列了那一处。提交前、推送前各一例。"""
        nested = f"config/{IGNORE_NAME}"

        def listing(*commits):
            rows = ignore_rows(*commits) + [f"deploy.env:{RULE}:{LEAK_LINE}"]
            return "".join(f"{row}\n" for row in rows)

        with self.subTest("提交前"):
            token = fake_token()
            repo = self.staged_leak("commit", token)
            self.write(repo, nested, listing())
            self.assertNotTracked(repo, nested)
            self.assertFalse(os.path.lexists(repo / IGNORE_NAME), "夹具不对：根下不该有清单")
            res = self.run_gate(repo)
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)
        with self.subTest("推送前"):
            token = fake_token()
            work, _, leak, stdin = self.pushed_leak("", token)
            self.write(work, nested, listing(leak))
            self.assertNotTracked(work, nested)
            self.assertFalse(os.path.lexists(work / IGNORE_NAME), "夹具不对：根下不该有清单")
            res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin)
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertNoSecret(res, token)

    def test_allow_entry_in_gitleaks_toml_still_passes_the_matching_secret(self):
        """验收（保持）：.gitleaks.toml 里按「规则 + 路径 + 正则」写的放行项照旧生效：对上的假令牌不报，退出 0。
        提交前、推送前各一例。对照：同一份设置下，样例令牌换一个路径、放行的路径上换一串普通的假令牌，两个入口都照样
        报出——放行靠的是那一条放行项三样都对上，不是别的。"""
        def configured(name):
            """本地仓库和目的地裸仓库，.gitleaks.toml 换成带那条放行项的一份并提交。返回（仓库，换之前的提交）。"""
            work, _ = self.make_push_world(name)
            base = self.head(work)
            self.write(work, ".gitleaks.toml", config_with_allow_entry())
            self.commit(work, "allow the documented sample tokens")
            return work, base

        def pushing(work, base):
            return push_rows(("refs/heads/main", self.head(work), "refs/heads/main", base))

        allowed = sample_token()
        with self.subTest("提交前"):
            work, _ = configured("-commit")
            self.write(work, SAMPLE_FILE, sample_text(allowed))
            self.git(work, "add", SAMPLE_FILE)
            res = self.run_gate(work)
            self.assertEqual(res.returncode, 0, f"放行项对上的假令牌不该报\n{res.stdout}{res.stderr}")
            self.assertNoSecret(res, allowed)
        with self.subTest("推送前"):
            work, base = configured("-push")
            self.write(work, SAMPLE_FILE, sample_text(allowed))
            self.commit(work, "add the documented sample")
            res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=pushing(work, base))
            self.assertEqual(res.returncode, 0, f"放行项对上的假令牌不该报\n{res.stdout}{res.stderr}")
            self.assertNoSecret(res, allowed)

        elsewhere, ordinary = sample_token(), fake_token()
        with self.subTest("对照：提交前"):
            work, _ = configured("-commit-control")
            self.write(work, LEAK_FILE, env_text(elsewhere))
            self.write(work, SAMPLE_FILE, sample_text(ordinary))
            self.git(work, "add", LEAK_FILE, SAMPLE_FILE)
            res = self.run_gate(work)
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertReportsHit(res, SAMPLE_FILE, SAMPLE_LINE)
            self.assertNoSecret(res, elsewhere)
            self.assertNoSecret(res, ordinary)
        with self.subTest("对照：推送前"):
            work, base = configured("-push-control")
            self.write(work, LEAK_FILE, env_text(elsewhere))
            self.write(work, SAMPLE_FILE, sample_text(ordinary))
            self.commit(work, "add settings")
            res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=pushing(work, base))
            self.assertReportsHit(res, LEAK_FILE, LEAK_LINE)
            self.assertReportsHit(res, SAMPLE_FILE, SAMPLE_LINE)
            self.assertNoSecret(res, elsewhere)
            self.assertNoSecret(res, ordinary)


class EarlyExitWithIgnoreFileTest(GateTestCase):
    def test_pushes_that_need_no_scan_still_exit_0_when_the_root_holds_an_ignore_list(self):
        """要做的事 2（保持）：检查只放在调 gitleaks 的那个函数里，入口里现有的提前返回不变。推送的去处不用扫（本地
        裸仓库）、只删除引用、目的地已经有这些提交：都不调 gitleaks，直接退出 0，根下有没有 .gitleaksignore 都一样。
        gitleaks 换成只记账、报「没有命中」的桩。"""
        log = self.tmp / "gitleaks-calls.log"
        env = self.env_with(make_clean_gitleaks(self.tmp / "stub-bin", log))
        work, bare = self.make_push_world()
        base = self.head(work)
        token = fake_token()
        self.write(work, LEAK_FILE, env_text(token, workers="2"))
        leak = self.commit(work, "tune workers")
        plant_ignore(work, "listed", ignore_rows(leak))
        update = push_rows(("refs/heads/main", leak, "refs/heads/main", base))
        with self.subTest("推往本地裸仓库"):
            res = self.run_gate(work, "push", str(bare), stdin=update, env=env)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(called(log), "推往本地去处时调了 gitleaks")
        with self.subTest("只删除引用"):
            res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(("(delete)", ZERO, "refs/heads/old", base)),
                                env=env)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(called(log), "只删除引用时调了 gitleaks")
        with self.subTest("目的地已经有这些提交"):
            self.push_direct(work, bare, "main")
            res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=update, env=env)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(called(log), "没有新提交要推时调了 gitleaks")


# ═══ 两个钩子（三个工具换成记录调用的桩） ═══════════════════════════════════════

STUB_TOOL = """#!/usr/bin/env python3
import json, os, sys
data = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
with open(os.environ["HOOK_STUB_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": {name!r}, "args": sys.argv[1:], "stdin": data}}) + "\\n")
sys.exit({code})
"""

STUB_CHECK_FAST = """#!/bin/sh
printf '%s\\n' '{{"tool": "check-fast", "args": [], "stdin": ""}}' >> "$HOOK_STUB_LOG"
exit {code}
"""


class HookOrderTest(GateTestCase):
    """不变式（隐私闸行为不变：先跑它，它拦下时不再往后跑），以及提交、推送时闸真的被钩子调到。
    拷一份检出里的 .githooks/pre-commit、pre-push 到临时仓库，tools/ 下的 privacy_gate.py、secret_gate.py、
    check-fast.sh 换成记录调用的桩，按 git 的方式直接执行钩子。"""

    def hook_repo(self, name, privacy=0, secret=0, fast=0):
        repo = self.tmp / name
        run(["git", "init", "-q", "-b", "main", str(repo)], cwd=self.tmp, env=self.env)
        (repo / ".githooks").mkdir()
        for hook in ("pre-commit", "pre-push"):
            target = repo / ".githooks" / hook
            shutil.copyfile(HOOKS / hook, target)
            target.chmod(0o755)
        tools = repo / "tools"
        tools.mkdir()
        for file_name, text in (("privacy_gate.py", STUB_TOOL.format(name="privacy_gate", code=privacy)),
                                ("secret_gate.py", STUB_TOOL.format(name="secret_gate", code=secret)),
                                ("check-fast.sh", STUB_CHECK_FAST.format(code=fast))):
            (tools / file_name).write_text(text, encoding="utf-8")
            (tools / file_name).chmod(0o755)
        return repo

    def run_hook(self, repo, hook, args=(), stdin=""):
        log = repo / "calls.log"
        env = self.env_with(HOOK_STUB_LOG=str(log))
        res = run([str(repo / ".githooks" / hook), *args], cwd=repo, env=env, stdin=stdin, check=False)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []
        return res, calls

    def test_pre_commit_runs_privacy_gate_then_secret_gate_then_fast_check(self):
        cases = (
            ("都放行", dict(), 0, ["privacy_gate", "secret_gate", "check-fast"]),
            ("隐私闸拦下：后面都不跑", dict(privacy=1), 1, ["privacy_gate"]),
            ("密钥闸有命中：不跑快检", dict(secret=1), 1, ["privacy_gate", "secret_gate"]),
            ("密钥闸找不到 gitleaks：不跑快检", dict(secret=2), 1, ["privacy_gate", "secret_gate"]),
        )
        for index, (label, codes, blocked, expected) in enumerate(cases):
            with self.subTest(label):
                repo = self.hook_repo(f"pre-commit-{index}", **codes)
                res, calls = self.run_hook(repo, "pre-commit")
                self.assertEqual([call["tool"] for call in calls], expected, res.stdout + res.stderr)
                if blocked:
                    self.assertNotEqual(res.returncode, 0, "钩子没拦下")
                else:
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                for call in calls:
                    if call["tool"] != "check-fast":
                        self.assertEqual(call["args"], [], f"{call['tool']} 在提交前应不带参数")

    def test_pre_push_feeds_the_same_refs_to_privacy_gate_then_secret_gate(self):
        base, new, other = "1" * 40, "2" * 40, "3" * 40
        rows = [f"refs/heads/main {new} refs/heads/main {base}",
                f"refs/heads/feature {other} refs/heads/feature {ZERO}"]
        stdin = "".join(row + "\n" for row in rows)
        cases = (
            ("都放行", dict(), 0, ["privacy_gate", "secret_gate"]),
            ("隐私闸拦下：不跑密钥闸", dict(privacy=1), 1, ["privacy_gate"]),
            ("密钥闸有命中", dict(secret=1), 1, ["privacy_gate", "secret_gate"]),
        )
        for index, (label, codes, blocked, expected) in enumerate(cases):
            with self.subTest(label):
                repo = self.hook_repo(f"pre-push-{index}", **codes)
                res, calls = self.run_hook(repo, "pre-push", ("origin", GITHUB_HTTPS), stdin=stdin)
                self.assertEqual([call["tool"] for call in calls], expected, res.stdout + res.stderr)
                if blocked:
                    self.assertNotEqual(res.returncode, 0, "钩子没拦下")
                else:
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                for call in calls:
                    self.assertEqual(call["args"], ["push", GITHUB_HTTPS], f"{call['tool']} 的参数不对")
                    self.assertEqual([line for line in call["stdin"].splitlines() if line.strip()], rows,
                                     f"{call['tool']} 读到的标准输入不是 git 给的引用行")


# ═══ CI 的安装步骤 ═══════════════════════════════════════


def ci_test_job_steps():
    """ci.yml 里 test 任务的各个步骤（去掉注释行），按出现顺序。"""
    lines = CI_WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if re.fullmatch(r"  test:\s*", line))
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"  [^\s#]", lines[i])), len(lines))
    job = [line for line in lines[start:end] if not line.strip().startswith("#")]
    steps_at = next(i for i, line in enumerate(job) if line.strip() == "steps:")
    steps, indent = [], None
    for line in job[steps_at + 1:]:
        match = re.match(r"(\s*)- ", line)
        if match and (indent is None or len(match.group(1)) == indent):
            indent = len(match.group(1))
            steps.append([line])
        elif steps:
            steps[-1].append(line)
    return ["\n".join(step) for step in steps]


class CiInstallStepTest(unittest.TestCase):
    def test_test_job_installs_gitleaks_and_exports_its_path_before_run_checks(self):
        """验收（CI 的 test 任务里用真 gitleaks 的测试实际跑了）：test 任务在「Run checks」之前跑 tools/get_gitleaks.py，
        把 ORCBOARD_GITLEAKS=<路径> 写进 $GITHUB_ENV。CI 上没设时用真 gitleaks 的测试失败、不跳过，见 real_gitleaks。"""
        steps = ci_test_job_steps()
        run_checks = [i for i, step in enumerate(steps) if re.search(r"name:\s*Run checks\s*$", step, re.MULTILINE)]
        self.assertEqual(len(run_checks), 1, "test 任务里找不到唯一的「Run checks」步骤")
        installs = [i for i, step in enumerate(steps) if "tools/get_gitleaks.py" in step]
        self.assertTrue(installs, "test 任务里没有跑 tools/get_gitleaks.py 的步骤")
        before = [i for i in installs if i < run_checks[0]]
        self.assertTrue(before, "跑 tools/get_gitleaks.py 的步骤不在「Run checks」之前")
        step = steps[before[0]]
        self.assertIn("ORCBOARD_GITLEAKS", step, "安装步骤没写 ORCBOARD_GITLEAKS")
        self.assertIn("GITHUB_ENV", step, "安装步骤没把路径写进 $GITHUB_ENV")


if __name__ == "__main__":
    unittest.main()
