"""提交说明的隐私检查（#2）：`tools/privacy_gate.py message <说明文件>` 不再去掉井号开头的行；作者、提交人邮箱的规矩收窄。

被测的是 tools/privacy_gate.py 的命令行入口，一律当子进程跑（`python3 -I`）；扫描核心
skills/lead/scripts/privacy_scan.py 不打桩。仓库在临时目录里现建；名单是编出来的，用环境变量 PRIVACY_TERMS 注入
（单行 JSON）；HOME 指到临时目录，不读本机的名单文件。写进说明的句子取自 config/privacy-fiction/2.txt。

每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行和用例今天就是通过的，是不许改坏的现有行为；
其余的今天不通过，等实现。推送那一半在 tests/test_privacy_gate_push.py。

#49 以后 .githooks/commit-msg 先跑隐私闸、再跑密钥闸（`tools/secret_gate.py message <说明文件>`）。真钩子的用例因此
要把密钥闸和它要用的文件一并拷进临时仓库，gitleaks 换成报「扫了 N 字节、没有命中」的替身（install_real_hook）；
那两条原有的真钩子用例照旧只验隐私那一道。密钥那一道自己的用例在 tests/test_secret_gate.py，这里只有一条：真钩子
真的把说明交给了密钥闸（RealHookSecretGateTest）。
"""

import ast
import importlib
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
GATE = ROOT / "tools" / "privacy_gate.py"
SCAN = ROOT / "skills" / "lead" / "scripts" / "privacy_scan.py"
SCAN_REL = Path("skills") / "lead" / "scripts" / "privacy_scan.py"
FICTION = ROOT / "config" / "privacy-fiction" / "2.txt"
HOOK = ROOT / ".githooks" / "commit-msg"
SECRET_GATE = ROOT / "tools" / "secret_gate.py"
GH_GUARD = ROOT / "skills" / "lead" / "scripts" / "gh_guard.py"
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"

# 只防卡死：结论不看跑得快慢。
TIMEOUT = 300

# 编出来的名单：每类一条，所以命中行里的规则序号都是 L1。
ACCOUNT, PROJECT, MACHINE = "fernhollow", "copperkettle-almanac", "driftlamp"
TERMS_JSON = json.dumps({
    "account": [{"term": ACCOUNT}],
    "project": [{"term": PROJECT}],
    "machine": [{"term": MACHINE}],
})
# 说明里命中名单的账号词：扫描核心读标准输入，命中行是 `account stdin:<行> L1`。
MESSAGE_HIT = re.compile(r"^account stdin:\d+ L1$", re.MULTILINE)

# 闸放行的邮箱只有两种：域名是 users.noreply.github.com 的，和 noreply@github.com（GitHub 在网页上合并时的提交人）。
NOREPLY = "4821+gate-tester@users.noreply.github.com"
GITHUB_NOREPLY = "noreply@github.com"
# 不放行的邮箱。COMPANY_NOREPLY 是「noreply@<虚构的公司域名>」：本地部分是 noreply，域名不是 github.com。
PLAIN_EMAIL = "harbor-clerk@example.invalid"
COMPANY_NOREPLY = "noreply@harborworks.invalid"

# git 在编辑器里给的模板注释和剪刀线（`git commit -v`）。
TEMPLATE = (
    "# Please enter the commit message for your changes. Lines starting",
    "# with '#' will be ignored, and an empty message aborts the commit.",
    "#",
    "# On branch main",
    "# Changes to be committed:",
)
SCISSORS = (
    "# ------------------------ >8 ------------------------",
    "# Do not modify or remove the line above.",
    "# Everything below it will be ignored.",
)


def lookalike_emails():
    """长得像放行邮箱、其实不是的几个：本地部分是 noreply，域名只是以 github.com 开头或结尾；
    域名只是以 users.noreply.github.com 开头。运行时拼出来，文件里没有完整的串。"""
    return (
        ("域名以 github.com 结尾", "noreply@" + "not" + "github.com"),
        ("域名以 github.com 开头", "noreply@" + "github.com" + ".harborworks.invalid"),
        ("域名以 users.noreply.github.com 开头", "noreply@" + "users.noreply.github.com" + ".harborworks.invalid"),
    )


def tagged(sentence, term):
    """把名单里的一个词写进一句话。"""
    return f"{sentence}，这件事记在 {term} 名下"


def text_of(*lines):
    return "".join(f"{line}\n" for line in lines)


def path_without_shims():
    """当前 PATH 去掉领队技能的外壳目录（上一层有 gh_guard.py）：测试自己的 git 不经过本机装的那份外壳。"""
    return [directory for directory in os.environ.get("PATH", os.defpath).split(os.pathsep)
            if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))]


def child_env(tmp, terms=TERMS_JSON):
    """子进程的环境：不带调用者的 GIT_*、LEAD_*、HERDR_*，HOME 和各缓存目录都在临时目录里，git 只许走本地。"""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "LEAD_", "HERDR_")) and key not in ("PRIVACY_TERMS", "ORCBOARD_GITLEAKS")}
    env.update({
        "PATH": os.pathsep.join(path_without_shims()),
        "HOME": str(tmp / "home"),
        "XDG_CACHE_HOME": str(tmp / "cache"),
        "XDG_CONFIG_HOME": str(tmp / "xdg-config"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_TERMINAL_PROMPT": "0",
    })
    if terms is not None:
        env["PRIVACY_TERMS"] = terms
    return env


def load_time_neighbours(path):
    """path 这份 Python 源码载入时（模块最外层的 import）要用到的同目录 .py，连同它们自己要用到的。函数里面才 import
    的不算：那要到调用时才用得到。"""
    found, queue = [], [path]
    while queue:
        tree = ast.parse(queue.pop().read_text(encoding="utf-8"))
        names = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                names += [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.append(node.module.split(".")[0])
        for name in names:
            neighbour = path.parent / f"{name}.py"
            if neighbour.is_file() and neighbour != path and neighbour not in found:
                found.append(neighbour)
                queue.append(neighbour)
    return found


def make_gitleaks_stub(directory, log, fail_on_stdin=False):
    """假 gitleaks（写法照 tests/test_secret_gate.py 的干净桩）：每次被调在 log 里记一行参数，照真 gitleaks「没有命中」
    的样子往标准输出写一个空的 JSON 列表、往日志里写「扫了 N 字节」和「没有命中」两行，退出 0。
    fail_on_stdin=True 时，按 stdin 用法被调就照真 gitleaks 自己出错的样子写一行 FTL、退出 1。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gitleaks"
    broken = ("if [ \"$1\" = stdin ]; then\n"
              "  echo '9:41AM FTL unable to load gitleaks config, err: permission denied' >&2\n"
              "  exit 1\n"
              "fi\n") if fail_on_stdin else ""
    path.write_text("#!/bin/sh\n"
                    f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
                    "if [ \"$1\" = version ]; then\n"
                    "  echo 8.30.1\n"
                    "  exit 0\n"
                    "fi\n"
                    f"{broken}"
                    "printf '[]\\n'\n"
                    "echo '9:41AM INF scanned ~4096 bytes (4.10 KB) in 1.2ms' >&2\n"
                    "echo '9:41AM INF no leaks found' >&2\n"
                    "exit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def run(argv, cwd, env, stdin="", check=True):
    res = subprocess.run([str(part) for part in argv], cwd=str(cwd), env=env, input=stdin, capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if check and res.returncode != 0:
        raise AssertionError(f"夹具里的命令没跑成（{res.returncode}）：{shlex.join(map(str, argv))}\n{res.stdout}{res.stderr}")
    return res


def shown(res):
    return f"\n退出码 {res.returncode}\n标准输出：\n{res.stdout}标准错误：\n{res.stderr}"


class MessageCase(unittest.TestCase):
    """每个测试一个临时目录和一个仓库：分支 main，作者和提交人邮箱默认是放行的那种，所以结论只看说明。"""

    maxDiff = None

    def setUp(self):
        for needed in (GATE, SCAN, FICTION):
            self.assertTrue(needed.is_file(), f"{needed.relative_to(ROOT)} 不在")
        self.tmp = Path(tempfile.mkdtemp(prefix="privacy-gate-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "home").mkdir()
        self.env = child_env(self.tmp)
        self.rows = [line for line in FICTION.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreaterEqual(len(self.rows), 24, "config/privacy-fiction/2.txt 的句子不够用")
        self.repo = self.make_repo()
        self.dirty = tagged(self.rows[9], ACCOUNT)

    def git(self, *args, check=True, env=None):
        return run(["git", *args], cwd=self.repo, env=env or self.env, check=check)

    def head(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def make_repo(self, name="work"):
        """一个有一次初始提交的仓库。闸跑的是检出里的那一份扫描程序：拷进去不提交、不让 git 看见。"""
        repo = self.tmp / name
        run(["git", "init", "-q", "-b", "main", repo], cwd=self.tmp, env=self.env)
        self.repo = repo
        for key, value in (("user.name", "Gate Tester"), ("user.email", NOREPLY), ("commit.gpgsign", "false")):
            self.git("config", key, value)
        (repo / SCAN_REL).parent.mkdir(parents=True)
        shutil.copyfile(SCAN, repo / SCAN_REL)
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a", encoding="utf-8") as handle:
            handle.write("/skills/\n/tools/\n/.githooks/\n")
        (repo / "notes").mkdir()
        (repo / "notes" / "roster.txt").write_text(text_of(*self.rows[2:6]), encoding="utf-8")
        (repo / "notes" / "schedule.txt").write_text(text_of(*self.rows[6:9]), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "活动室台账的初版")
        return repo

    def check(self, text, env=None):
        """把 text 写成 git 给提交说明钩子的那个文件，跑一次 `privacy_gate.py message <文件>`。"""
        path = self.repo / ".git" / "COMMIT_EDITMSG"
        path.write_text(text, encoding="utf-8")
        return run([sys.executable, "-I", GATE, "message", path], cwd=self.repo, env=env or self.env, check=False)

    def identity(self, author=NOREPLY, committer=NOREPLY):
        """git 给钩子的作者、提交人身份（`--author`、GIT_*_EMAIL 都落到这两个变量上）。"""
        return {**self.env, "GIT_AUTHOR_EMAIL": author, "GIT_COMMITTER_EMAIL": committer}

    def assertSilent(self, res, *values):
        """不变式：任何输出都不带命中的值和邮箱。名单里的三个词每次都查。"""
        output = (res.stdout + res.stderr).lower()
        for value in (ACCOUNT, PROJECT, MACHINE, *values):
            self.assertNotIn(value.lower(), output, "闸的输出里带出了不该带的值")

    def assertExit(self, res, code, what):
        self.assertEqual(res.returncode, code, f"{what}：要退出 {code}" + shown(res))

    def assertMessageBlocked(self, res, what):
        """说明有命中被拦：退出 1，输出里有那一行命中（类别 位置 规则序号），不带命中的词。"""
        self.assertExit(res, 1, what)
        self.assertRegex(res.stdout + res.stderr, MESSAGE_HIT, f"{what}：输出里没有说明的命中行" + shown(res))
        self.assertSilent(res)

    def assertEmailBlocked(self, res, what, email):
        """邮箱不放行被拦：退出 1，提示里说的是邮箱，不带那个邮箱本身。"""
        self.assertExit(res, 1, what)
        self.assertIn("邮箱", res.stdout + res.stderr, f"{what}：提示里没说是邮箱的事" + shown(res))
        self.assertSilent(res, email)

    def install_real_hook(self, fail_on_stdin=False):
        """把检出里真的 .githooks/commit-msg 和它调的两道闸拷进仓库并启用：`git commit` 走的就是它们。
        隐私闸：tools/privacy_gate.py（扫描核心 make_repo 已经拷了）。密钥闸（#49）：tools/secret_gate.py、它载入的
        skills/lead/scripts/gh_guard.py（连同 gh_guard.py 载入时要用到的同目录文件）、.gitleaks.toml；gitleaks 经
        ORCBOARD_GITLEAKS 换成报「扫了 N 字节、没有命中」的替身（fail_on_stdin=True 时替身在 stdin 用法下出错），
        账本在 self.gitleaks_log。拷进去的都不提交、不让 git 看见。"""
        self.assertTrue(HOOK.is_file(), ".githooks/commit-msg 不在")
        for needed in (SECRET_GATE, GH_GUARD, GITLEAKS_CONFIG):
            self.assertTrue(needed.is_file(), f"{needed.relative_to(ROOT)} 不在")
        for source in (HOOK, GATE, SECRET_GATE, GH_GUARD, *load_time_neighbours(GH_GUARD), GITLEAKS_CONFIG):
            target = self.repo / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        with open(self.repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as handle:
            handle.write("/.gitleaks.toml\n")
        (self.repo / HOOK.relative_to(ROOT)).chmod(0o755)
        self.git("config", "core.hooksPath", ".githooks")
        self.gitleaks_log = self.tmp / "gitleaks-calls.log"
        stub = make_gitleaks_stub(self.tmp / "gitleaks-bin", self.gitleaks_log, fail_on_stdin=fail_on_stdin)
        self.env = {**self.env, "ORCBOARD_GITLEAKS": str(stub)}

    def gitleaks_usages(self):
        """真钩子跑下来，gitleaks 替身每次被调用的是哪种用法（第一个参数），按先后；`version` 不算。"""
        if not self.gitleaks_log.is_file():
            return []
        rows = [row.split() for row in self.gitleaks_log.read_text(encoding="utf-8").splitlines() if row.strip()]
        return [row[0] for row in rows if row[0] != "version"]

    def staged_change(self, line):
        with open(self.repo / "notes" / "schedule.txt", "a", encoding="utf-8") as handle:
            handle.write(f"{line}\n")
        self.git("add", "notes/schedule.txt")


# ═══ 井号开头的行（要做的事 6） ═══════════════════════════════════════


class CommentLineTest(MessageCase):
    def test_first_line_starting_with_an_issue_number_is_scanned(self):
        """验收：提交说明第一行是「#12」加一句带虚构名单词的话，`message` 检查拦下，退出 1。"""
        cases = (
            ("只有标题一行", text_of(f"#12 {self.dirty}")),
            ("标题后面还有正文", text_of(f"#12 {self.dirty}", "", self.rows[10], self.rows[11])),
            ("标题后面跟着编辑器的模板注释", text_of(f"#12 {self.dirty}", "", *TEMPLATE)),
        )
        for label, text in cases:
            with self.subTest(说明=label):
                self.assertMessageBlocked(self.check(text), f"第一行以 #12 开头、带名单词（{label}）")

    def test_same_sentence_without_the_hash_is_blocked(self):
        """验收（保持）：同一句不带井号，同样拦。"""
        cases = (
            ("只有标题一行", text_of(self.dirty)),
            ("标题后面还有正文", text_of(self.dirty, "", self.rows[10], self.rows[11])),
            ("名单词在正文里", text_of(self.rows[10], "", self.dirty)),
        )
        for label, text in cases:
            with self.subTest(说明=label):
                self.assertMessageBlocked(self.check(text), f"不带井号、带名单词（{label}）")

    def test_text_below_the_scissors_line_is_not_scanned(self):
        """验收（保持）：剪刀线以下的内容里有虚构名单词，不拦。"""
        diff = ("diff --git a/notes/roster.txt b/notes/roster.txt", "--- a/notes/roster.txt", "+++ b/notes/roster.txt",
                "@@ -4,0 +5 @@", f"+{self.dirty}")
        cases = (
            ("标题、剪刀线、差异", text_of(self.rows[10], "", *SCISSORS, *diff)),
            ("标题、模板注释、剪刀线、差异", text_of(f"#12 {self.rows[10]}", "", *TEMPLATE, *SCISSORS, *diff)),
        )
        for label, text in cases:
            with self.subTest(说明=label):
                res = self.check(text)
                self.assertExit(res, 0, f"名单词只在剪刀线以下（{label}）")
                self.assertSilent(res)

    def test_clean_template_comments_pass(self):
        """验收（保持）：说明里只有井号开头的模板注释、内容干净，通过。"""
        listing = ("#\tmodified:   notes/roster.txt", "#\tnew file:   notes/todo.txt", "#")
        cases = (
            ("标题加模板注释", text_of(self.rows[10], "", *TEMPLATE, *listing)),
            ("标题以 #12 开头，加模板注释", text_of(f"#12 {self.rows[10]}", "", *TEMPLATE, *listing)),
            ("标题、正文、模板注释", text_of(self.rows[10], "", self.rows[11], self.rows[12], "", *TEMPLATE, *listing)),
        )
        for label, text in cases:
            with self.subTest(说明=label):
                self.assertExit(self.check(text), 0, f"模板注释干净（{label}）")

    def test_every_line_above_the_scissors_is_scanned(self):
        """要做的事 6：剪刀线以下照旧不算，其余每一行都扫，包括井号开头的；编辑器模板里的注释行因此也会被扫。"""
        diff = ("diff --git a/notes/roster.txt b/notes/roster.txt", "@@ -4,0 +5 @@", f"+{self.rows[13]}")
        cases = (
            ("正文里井号开头的一行", text_of(self.rows[10], "", f"# {self.dirty}")),
            ("正文里井号紧贴着字的一行", text_of(self.rows[10], "", f"#{self.dirty}")),
            ("模板注释里列出的文件名带名单词",
             text_of(self.rows[10], "", *TEMPLATE, f"#\tmodified:   notes/{ACCOUNT}-roster.txt", "#")),
            ("剪刀线上面井号开头的一行，剪刀线下面是干净的差异",
             text_of(self.rows[10], "", f"# {self.dirty}", *SCISSORS, *diff)),
        )
        for label, text in cases:
            with self.subTest(说明=label):
                self.assertMessageBlocked(self.check(text), f"井号开头的行也要扫（{label}）")
        with self.subTest(说明="core.commentChar 改成分号，分号开头的一行"):
            self.git("config", "core.commentChar", ";")
            res = self.check(text_of(self.rows[10], "", f"; {self.dirty}"))
            self.assertMessageBlocked(res, "注释符换成分号时，分号开头的行也要扫")

    def test_real_commit_with_an_issue_number_title_is_blocked_by_the_hook(self):
        """真走一次 `git commit -m`（检出里真的 .githooks/commit-msg 调真的闸）：标题是「#12」加一句带名单词的话，
        提交不了，历史不动。对照：同样写法、内容干净的标题，提交成功。"""
        self.install_real_hook()
        start = self.head()
        self.staged_change(self.rows[14])
        with self.subTest(标题="对照（保持）：#12 加一句干净的话"):
            res = self.git("commit", "-q", "-m", f"#12 {self.rows[15]}", check=False)
            self.assertEqual(res.returncode, 0, "干净的标题没提交成" + shown(res))
            self.assertNotEqual(self.head(), start)
        start = self.head()
        self.staged_change(self.rows[16])
        with self.subTest(标题="#12 加一句带名单词的话"):
            res = self.git("commit", "-q", "-m", f"#12 {self.dirty}", check=False)
            self.assertNotEqual(res.returncode, 0, "带名单词的标题没被拦" + shown(res))
            self.assertEqual(self.head(), start, "带名单词的提交进了历史")
            self.assertRegex(res.stdout + res.stderr, MESSAGE_HIT, "钩子的输出里没有说明的命中行" + shown(res))
            self.assertSilent(res)

    def test_message_check_changes_nothing(self):
        """不变式（保持）：只读，不改工作区、暂存区、引用和提交，也不改说明文件本身。"""
        self.staged_change(self.rows[14])
        with open(self.repo / "notes" / "roster.txt", "a", encoding="utf-8") as handle:
            handle.write(f"{self.rows[16]}\n")

        def state():
            return (self.git("rev-parse", "HEAD").stdout, self.git("for-each-ref").stdout,
                    self.git("ls-files", "-s").stdout, self.git("status", "--porcelain=v1", "-uall").stdout,
                    (self.repo / "notes" / "roster.txt").read_bytes(), (self.repo / "notes" / "schedule.txt").read_bytes())

        before = state()
        for label, text in (("带名单词", text_of(f"#12 {self.dirty}", "", *TEMPLATE)), ("干净", text_of(self.rows[10]))):
            with self.subTest(说明=label):
                self.check(text)
                self.assertEqual((self.repo / ".git" / "COMMIT_EDITMSG").read_text(encoding="utf-8"), text,
                                 "闸改了说明文件")
                self.assertEqual(state(), before, "闸改了工作区、暂存区、引用或提交")


# ═══ 邮箱的规矩收窄（要做的事 7）：`message` 这种用法；`commits`、`push` 在 test_privacy_gate_push.py ═══════


class EmailRuleTest(MessageCase):
    def test_message_check_blocks_noreply_at_a_company_domain(self):
        """验收：作者邮箱是 `noreply@<虚构的公司域名>`，`message` 拦下，退出 1，输出里不带那个邮箱；提交人邮箱同样。"""
        text = text_of(self.rows[10])
        cases = (
            ("作者", self.identity(author=COMPANY_NOREPLY)),
            ("提交人", self.identity(committer=COMPANY_NOREPLY)),
        )
        for who, env in cases:
            with self.subTest(谁=who):
                res = self.check(text, env=env)
                self.assertEmailBlocked(res, f"{who}邮箱是 noreply@<公司域名>", COMPANY_NOREPLY)

    def test_message_check_blocks_addresses_that_only_look_like_the_allowed_ones(self):
        """要做的事 7：本地部分是 `noreply` 的只放行域名 `github.com`，其余一律拦——域名只是以
        `github.com` 开头或结尾的、只是以 `users.noreply.github.com` 开头的，都不算。"""
        text = text_of(self.rows[10])
        for label, email in lookalike_emails():
            for who, env in (("作者", self.identity(author=email)), ("提交人", self.identity(committer=email))):
                with self.subTest(邮箱=label, 谁=who):
                    self.assertEmailBlocked(self.check(text, env=env), f"{who}邮箱的{label}", email)

    def test_message_check_still_passes_github_noreply_addresses(self):
        """验收（保持）：`noreply@github.com`、`<数字>+<名>@users.noreply.github.com`，`message` 照旧放行。
        对照（保持）：别的邮箱照旧拦。"""
        text = text_of(self.rows[10])
        cases = (
            ("作者和提交人都是 noreply@github.com", self.identity(GITHUB_NOREPLY, GITHUB_NOREPLY)),
            ("作者和提交人都是 <数字>+<名>@users.noreply.github.com", self.identity(NOREPLY, NOREPLY)),
            ("在网页上合并：作者 users.noreply.github.com，提交人 noreply@github.com", self.identity(NOREPLY, GITHUB_NOREPLY)),
        )
        for label, env in cases:
            with self.subTest(邮箱=label):
                self.assertExit(self.check(text, env=env), 0, label)
        for who, env in (("作者", self.identity(author=PLAIN_EMAIL)), ("提交人", self.identity(committer=PLAIN_EMAIL))):
            with self.subTest(邮箱=f"对照：{who}是别的邮箱"):
                self.assertEmailBlocked(self.check(text, env=env), f"{who}邮箱不放行", PLAIN_EMAIL)

    def test_real_commit_with_a_company_noreply_author_is_blocked_by_the_hook(self):
        """真走一次 `git commit --author=…`（检出里真的 .githooks/commit-msg 调真的闸）：作者邮箱是
        `noreply@<虚构的公司域名>`，提交不了，历史不动，输出里不带那个邮箱。对照：作者是 noreply@github.com，提交成功。"""
        self.install_real_hook()
        start = self.head()
        self.staged_change(self.rows[14])
        with self.subTest(作者="对照（保持）：noreply@github.com"):
            res = self.git("commit", "-q", f"--author=Web Merge <{GITHUB_NOREPLY}>", "-m", self.rows[15], check=False)
            self.assertEqual(res.returncode, 0, "作者是 noreply@github.com 的提交没提交成" + shown(res))
            self.assertNotEqual(self.head(), start)
        start = self.head()
        self.staged_change(self.rows[16])
        with self.subTest(作者="noreply@<公司域名>"):
            res = self.git("commit", "-q", f"--author=Dock Clerk <{COMPANY_NOREPLY}>", "-m", self.rows[17], check=False)
            self.assertNotEqual(res.returncode, 0, "作者邮箱是 noreply@<公司域名> 的提交没被拦" + shown(res))
            self.assertEqual(self.head(), start, "被拦的提交进了历史")
            self.assertIn("邮箱", res.stdout + res.stderr, "提示里没说是邮箱的事" + shown(res))
            self.assertSilent(res, COMPANY_NOREPLY)


# ═══ 真钩子也把说明交给密钥闸（#49） ═══════════════════════════════════════


class MonitorLessonGateTest(MessageCase):
    """#250：跨项目规律存进经验库、注入巡检提示词之前过 `act/lead_monitor.redact`。同一段话交给提交说明的隐私闸：
    脱敏前被拦（名单里的账号词、用户目录、交办人原话），脱敏后放行，留下的话还在。扫描核心不打桩。"""

    def test_redacted_lesson_passes_where_the_raw_one_is_blocked(self):
        try:
            lead_monitor = importlib.import_module("act.lead_monitor")
        except ModuleNotFoundError as exc:
            if exc.name != "act.lead_monitor":
                raise
            self.fail("act/lead_monitor.py 还没有：跨项目规律的脱敏过滤器没做")
        redact = getattr(lead_monitor, "redact", None)
        self.assertTrue(callable(redact), "act/lead_monitor.py 还没有 redact")

        home = "/".join(["", "home", ACCOUNT, "src", PROJECT])
        speech = "Owner" + " 说" + "「先把三张单合并成一张再派」"
        raw = text_of(
            f"{PROJECT} 的领队连续三轮评审未通过，{speech}",
            f"交接文件 {home}/.scratch/coord/HANDOFF.md 两天没更新",
            f"见 https://github.com/{ACCOUNT}/{PROJECT}/pull/12 ，首轮评审被跳过",
        )
        self.assertMessageBlocked(self.check(raw), "没脱敏的规律")

        clean = redact(raw, names=[ACCOUNT, PROJECT, f"{ACCOUNT}/{PROJECT}"])
        res = self.check(clean)
        self.assertExit(res, 0, f"脱敏以后的规律：{clean!r}")
        self.assertSilent(res)
        for kept in ("连续三轮评审未通过", "两天没更新", "首轮评审被跳过"):
            self.assertIn(kept, clean, f"脱敏把不该去的也去了：{clean!r}")


class RealHookSecretGateTest(MessageCase):
    def test_real_commit_message_also_goes_through_the_secret_gate(self):
        """#49（要做的事 2）：`.githooks/commit-msg` 先跑隐私闸，再跑密钥闸，两道都过才算过。真走一次 `git commit -m`
        （检出里真的钩子调真的两道闸，只有 gitleaks 是替身）：
        - 说明干净、替身报干净：提交成功，而且密钥闸真的按 stdin 用法调过 gitleaks（说明被扫过）。
        - 说明干净、隐私闸放行，替身在 stdin 用法下出错：提交不了，历史不动（密钥那一道出错不放行）。
        - 标题带名单词（隐私闸拦下）：提交不了，密钥闸不再跑（gitleaks 没被调）。"""
        with self.subTest(情形="两道都过"):
            self.install_real_hook()
            start = self.head()
            self.staged_change(self.rows[14])
            res = self.git("commit", "-q", "-m", self.rows[15], "-m", self.rows[18], check=False)
            self.assertEqual(res.returncode, 0, "干净的提交没提交成" + shown(res))
            self.assertNotEqual(self.head(), start)
            self.assertTrue("stdin" in self.gitleaks_usages(),
                            f"真钩子没有把说明交给密钥闸去扫：gitleaks 被调的用法是 {self.gitleaks_usages()}")
        with self.subTest(情形="隐私闸拦下，密钥闸不再跑"):
            self.gitleaks_log.write_text("", encoding="utf-8")
            start = self.head()
            self.staged_change(self.rows[16])
            res = self.git("commit", "-q", "-m", f"#12 {self.dirty}", check=False)
            self.assertNotEqual(res.returncode, 0, "带名单词的标题没被拦" + shown(res))
            self.assertEqual(self.head(), start, "带名单词的提交进了历史")
            self.assertEqual(self.gitleaks_usages(), [], "隐私闸拦下以后还跑了密钥闸")
            self.assertSilent(res)
        with self.subTest(情形="密钥闸出错"):
            self.git("reset", "-q", "--hard", "HEAD")
            self.install_real_hook(fail_on_stdin=True)
            start = self.head()
            self.staged_change(self.rows[17])
            res = self.git("commit", "-q", "-m", self.rows[19], "-m", self.rows[20], check=False)
            self.assertTrue("stdin" in self.gitleaks_usages(),
                            f"真钩子没有把说明交给密钥闸去扫：gitleaks 被调的用法是 {self.gitleaks_usages()}")
            self.assertNotEqual(res.returncode, 0, "密钥闸出错时提交没被拦" + shown(res))
            self.assertEqual(self.head(), start, "密钥闸出错时提交进了历史")
            self.assertNotIn("permission denied", res.stdout + res.stderr, "把 gitleaks 的原文转出来了")
            self.assertSilent(res)



# ═══ #286：分支名去掉 refs/heads/ 再扫；提交前的闸读暂存区 ═══════════════════════════════════════

# 别的仓库的名字和组织：编的，运行时才和井号、数字拼成整串（本文件自己被扫时不命中）。
OTHER_REPO = "".join(("brindle", "wick"))
OTHER_ORG = "".join(("oskerry", "-labs"))
REF_HIT = re.compile(r"^project \S+ 1$", re.MULTILINE)
SCHEDULE_HIT = re.compile(r"^account notes/schedule\.txt:4 L1$", re.MULTILINE)


def other_ref(number, org=False):
    """别的仓库的单号写法：「名字#数字」，org=True 时是「组织/名字#数字」。"""
    name = f"{OTHER_ORG}/{OTHER_REPO}" if org else OTHER_REPO
    return "#".join((name, str(number)))


def utf16(lines, codec, bom):
    return bom + "".join(f"{line}\n" for line in lines).encode(codec)


class BranchNameTest(MessageCase):
    """要做的事「修死角 2」、验收第 2 条：`message` 检查里送扫的分支名去掉 refs/heads/ 以后照通用规则扫。"""

    def test_branch_name_is_scanned_without_the_ref_prefix(self):
        cases = (
            ("名字#数字", other_ref(1), True),
            ("组织/名字#数字", other_ref(1, org=True), True),
            ("对照（保持）：普通分支", "issue-286-tidy", False),
            ("对照（保持）：内置通用词的分支", "fix#3", False),
        )
        for label, branch, hit in cases:
            with self.subTest(分支=label):
                self.git("checkout", "-q", "-B", branch, "main")
                res = self.check(text_of(self.rows[12]))
                self.git("checkout", "-q", "main")
                if hit:
                    self.assertExit(res, 1, f"分支名是「{label}」")
                    self.assertRegex(res.stdout + res.stderr, REF_HIT, "输出里没有 project 的命中行" + shown(res))
                else:
                    self.assertExit(res, 0, f"分支名是「{label}」")
                self.assertSilent(res, OTHER_REPO, OTHER_ORG)


class PreCommitIndexTest(MessageCase):
    """要做的事「修死角 3」、验收第 2 条：提交前的闸（`privacy_gate.py` 不带参数，.githooks/pre-commit 跑的就是它）
    扫的是这次要提交的内容（暂存区），工作区里没暂存的不算。`git commit -a`、`git commit <路径>` 时 git 给钩子的是
    另一份暂存区（GIT_INDEX_FILE），照样要扫到（保持）。"""

    serial = 0

    def setUp(self):
        super().setUp()
        self.schedule = self.repo / "notes" / "schedule.txt"
        self.clean_schedule = self.schedule.read_text(encoding="utf-8")

    def fresh(self):
        PreCommitIndexTest.serial += 1
        self.repo = self.make_repo(f"work-{PreCommitIndexTest.serial}")
        self.schedule = self.repo / "notes" / "schedule.txt"
        return self.repo

    def gate(self):
        return run([sys.executable, "-I", GATE], cwd=self.repo, env=self.env, check=False)

    def dirty_schedule(self):
        self.schedule.write_text(self.clean_schedule + f"{self.dirty}\n", encoding="utf-8")

    def install_pre_commit(self):
        """照 .githooks/pre-commit 的头两步写一个提交前钩子：回到检出根，跑检出里的隐私闸（密钥闸和快检不在这组）。"""
        target = self.repo / "tools" / "privacy_gate.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(GATE, target)
        hook = self.repo / ".githooks" / "pre-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\nset -e\ncd \"$(git rev-parse --show-toplevel)\"\n"
                        f"exec {shlex.quote(sys.executable)} -I tools/privacy_gate.py\n", encoding="utf-8")
        hook.chmod(0o755)
        self.git("config", "core.hooksPath", ".githooks")

    def test_gate_reads_the_index_not_the_work_tree(self):
        with self.subTest("暂存区里有、工作区已经改回去"):
            self.fresh()
            self.dirty_schedule()
            self.git("add", "notes/schedule.txt")
            self.schedule.write_text(self.clean_schedule, encoding="utf-8")
            res = self.gate()
            self.assertExit(res, 1, "要提交的内容带名单词")
            self.assertRegex(res.stdout + res.stderr, SCHEDULE_HIT, "输出里没有那一行的命中" + shown(res))
            self.assertSilent(res)
        with self.subTest("工作区有、没有暂存，暂存区另有一处干净的改动"):
            self.fresh()
            self.dirty_schedule()
            with open(self.repo / "notes" / "roster.txt", "a", encoding="utf-8") as handle:
                handle.write(f"{self.rows[12]}\n")
            self.git("add", "notes/roster.txt")
            self.assertExit(self.gate(), 0, "没暂存的改动不会被提交，不该拦")
        with self.subTest("新文件暂存以后在工作区删掉了"):
            self.fresh()
            (self.repo / "notes" / "rollout.md").write_text(text_of(self.rows[13], self.dirty), encoding="utf-8")
            self.git("add", "notes/rollout.md")
            (self.repo / "notes" / "rollout.md").unlink()
            res = self.gate()
            self.assertExit(res, 1, "要提交的新文件带名单词")
            self.assertSilent(res)
        for label, codec, bom in (("UTF-16LE", "utf-16-le", b"\xff\xfe"), ("UTF-16BE", "utf-16-be", b"\xfe\xff")):
            with self.subTest(f"暂存的 {label} 文件带名单词，工作区里已经删掉"):
                self.fresh()
                (self.repo / "notes" / "export.txt").write_bytes(
                    utf16(["Weekly export of the hall bookings", f"Checked by {ACCOUNT}", "End of export"], codec, bom))
                self.git("add", "notes/export.txt")
                (self.repo / "notes" / "export.txt").unlink()
                res = self.gate()
                self.assertExit(res, 1, f"要提交的 {label} 文件带名单词")
                self.assertRegex(res.stdout + res.stderr, re.compile(r"^account notes/export\.txt:2 L1$", re.MULTILINE),
                                 "输出里没有那一行的命中" + shown(res))
                self.assertSilent(res)

    def test_real_pre_commit_hook_judges_what_is_being_committed(self):
        def attempt(*args):
            start = self.head()
            res = self.git("commit", "-q", *args, check=False)
            return res, self.head() != start

        with self.subTest("git commit：暂存区带词、工作区已经改回去，拦"):
            self.fresh()
            self.install_pre_commit()
            self.dirty_schedule()
            self.git("add", "notes/schedule.txt")
            self.schedule.write_text(self.clean_schedule, encoding="utf-8")
            res, moved = attempt("-m", self.rows[14])
            self.assertFalse(moved, "带名单词的内容进了历史" + shown(res))
            self.assertSilent(res)
        with self.subTest("git commit：只有工作区带词、没暂存，放行"):
            self.fresh()
            self.install_pre_commit()
            self.dirty_schedule()
            with open(self.repo / "notes" / "roster.txt", "a", encoding="utf-8") as handle:
                handle.write(f"{self.rows[12]}\n")
            self.git("add", "notes/roster.txt")
            res, moved = attempt("-m", self.rows[14])
            self.assertTrue(moved, "干净的提交没提交成" + shown(res))
            self.assertNotIn(ACCOUNT, self.git("show", "HEAD").stdout, "没暂存的那一行进了提交")
        with self.subTest("保持：git commit -a 把带词的改动一起提交，拦"):
            self.fresh()
            self.install_pre_commit()
            self.dirty_schedule()
            res, moved = attempt("-a", "-m", self.rows[14])
            self.assertFalse(moved, "git commit -a 带着名单词进了历史" + shown(res))
        with self.subTest("保持：git commit <路径> 提交工作区里带词的那份，拦"):
            self.fresh()
            self.install_pre_commit()
            self.dirty_schedule()
            res, moved = attempt("-m", self.rows[14], "--", "notes/schedule.txt")
            self.assertFalse(moved, "git commit <路径> 带着名单词进了历史" + shown(res))
        with self.subTest("保持：暂存区带词，但 git commit -a 提交的是改回去的工作区，放行"):
            self.fresh()
            self.install_pre_commit()
            self.dirty_schedule()
            self.git("add", "notes/schedule.txt")
            self.schedule.write_text(self.clean_schedule + f"{self.rows[15]}\n", encoding="utf-8")
            res, moved = attempt("-a", "-m", self.rows[14])
            self.assertTrue(moved, "这次提交的内容是干净的，不该拦" + shown(res))
            self.assertNotIn(ACCOUNT, self.git("show", "HEAD").stdout, "暂存区里那一行进了提交")

if __name__ == "__main__":
    unittest.main()
