"""推送前的隐私检查（#2）：`tools/privacy_gate.py push` 对所有带主机的地址都生效，并覆盖附注标签。

被测的是 tools/privacy_gate.py 的命令行入口，一律当子进程跑（`python3 -I`）；扫描核心
skills/lead/scripts/privacy_scan.py 不打桩。仓库在临时目录里现建；名单是编出来的，用环境变量 PRIVACY_TERMS 注入
（单行 JSON）；HOME 指到临时目录，不读本机的名单文件。写进仓库的句子取自 config/privacy-fiction/2.txt。

不联网，也不把「读目的地」这一步打桩掉：在测试仓库自己的设置里写 `url.<本地裸仓库>.insteadOf=<假地址>`，闸里的
`git ls-remote -- <假地址>` 就改读本地裸仓库；另设 GIT_ALLOW_PROTOCOL=file，没改写到的地址 git 自己拒连。

每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行、以及 ExistingBehaviourTest 里的用例今天就是通过的，
是不许改坏的现有行为；其余的今天不通过，等实现。

「旧检出」「旧仓库」那几条认的是 tools/privacy_gate.py 里的常量 LEGACY_ROOT、LEGACY_REPO_SHA256（旧仓库的名字不在
仓库里，只有它的 sha256）。测试在子进程里把这两个常量换成编出来的值，再照命令行原样调 main()，别的都不动。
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
GATE = ROOT / "tools" / "privacy_gate.py"
SECRET_GATE = ROOT / "tools" / "secret_gate.py"
SCAN = ROOT / "skills" / "lead" / "scripts" / "privacy_scan.py"
SCAN_REL = Path("skills") / "lead" / "scripts" / "privacy_scan.py"
FICTION = ROOT / "config" / "privacy-fiction" / "2.txt"
HOOK = ROOT / ".githooks" / "pre-push"
TESTING_DOC = ROOT / "docs" / "testing.md"
FAST_RUNNER = ROOT / "tools" / "check_fast_runner.py"

# 只防卡死：结论不看跑得快慢。
TIMEOUT = 300
ZERO = "0" * 40

# 编出来的名单：每类一条，所以命中行里的规则序号都是 L1。
ACCOUNT, PROJECT, MACHINE = "fernhollow", "copperkettle-almanac", "driftlamp"
TERMS_JSON = json.dumps({
    "account": [{"term": ACCOUNT}],
    "project": [{"term": PROJECT}],
    "machine": [{"term": MACHINE}],
})

# 闸放行的邮箱只有两种：域名是 users.noreply.github.com 的，和 noreply@github.com（GitHub 在网页上合并时的提交人）。
NOREPLY = "4821+gate-tester@users.noreply.github.com"
GITHUB_NOREPLY = "noreply@github.com"
# 不放行的邮箱。COMPANY_NOREPLY 是「noreply@<虚构的公司域名>」：本地部分是 noreply，域名不是 github.com。
PLAIN_EMAIL = "harbor-clerk@example.invalid"
COMPANY_NOREPLY = "noreply@harborworks.invalid"

# 验收里列的地址，和 #3 是同一张表（tests/lead/test_lead_gh_guard.py 的 NETWORK_ADDRESSES，另加 https 的 GitHub 地址）。
GITHUB_HTTPS = "https://github.com/o/r.git"
GITHUB_SCP = "git@github.com:o/r.git"
NETWORK_ADDRESSES = (
    GITHUB_HTTPS,
    GITHUB_SCP,
    "git@[github.com]:o/r.git",
    "git@[github.com:22]:o/r.git",
    "ssh://git@[github.com]:22/o/r.git",
    "git@some-alias:o/r.git",
    "some-alias:o/r.git",
    "[github.com]:o/r.git",
    "https://example.invalid/o/r.git",
)
# 今天就按 GitHub 的规矩扫的两种写法；表里其余的今天被当成别处放行。
SCANNED_TODAY = (GITHUB_HTTPS, GITHUB_SCP)
# 验收地址表里「密码里带 @ 的 https 地址」那一行在报错和 subTest 里显示成这个，不显示拼出来的串。
AT_IN_PASSWORD_LABEL = "<https 地址，密码里带一个 @，主机是 github.com>"
# 带传输前缀的写法：拒推。第一条是验收里写的原样。
TRANSPORT_PREFIXED = (
    "ext::ssh git@github.com %S o/r.git",
    "ext::ssh -p 22 git@some-alias %S o/r.git",
    "relay::https://github.com/o/r.git",
)
# 最后一条今天就退出 2：前缀后面是 GitHub 的 https 地址，今天被当成 GitHub，去读目的地时读不到。
REFUSED_TODAY = ("relay::https://github.com/o/r.git",)
# 认不出的写法：不是本地去处，也不是「协议://主机/…」「用户@主机:路径」「主机:路径」。
UNRECOGNISED = (
    ("空串", ""),
    ("没有斜杠也没有冒号的一个词", "depot"),
    ("冒号前面没有主机", ":o/r.git"),
)

# 旧仓库：名字是编的，测试把闸里的 LEGACY_REPO_SHA256 换成它的 sha256。
LEGACY_REPO = "harbor-co-op/old-ledger"
LEGACY_ADDRESS = f"https://github.com/{LEGACY_REPO}.git"
LEGACY_SHA256 = hashlib.sha256(LEGACY_REPO.encode("utf-8")).hexdigest()
# 本地没有这个对象：闸里的 LEGACY_ROOT 换成它时，检出不算旧检出。
ABSENT_OBJECT = "1" * 40
LEGACY_ONLY = "旧检出只能推旧仓库"
# 驱动自己出错的退出码，和闸的 0、1、2 都不一样。
DRIVER_BROKEN = 70
LEGACY_DRIVER = f"""\
import importlib.util
import sys

sys.dont_write_bytecode = True
gate_path, legacy_repo_sha256, legacy_root, *argv = sys.argv[1:]
spec = importlib.util.spec_from_file_location("privacy_gate", gate_path)
gate = importlib.util.module_from_spec(spec)
sys.modules["privacy_gate"] = gate
spec.loader.exec_module(gate)
for name in ("LEGACY_REPO_SHA256", "LEGACY_ROOT", "main"):
    if not hasattr(gate, name):
        print("tools/privacy_gate.py 里没有 " + name + "：旧检出的测试靠这个名字", file=sys.stderr)
        sys.exit({DRIVER_BROKEN})
gate.LEGACY_REPO_SHA256 = legacy_repo_sha256
gate.LEGACY_ROOT = legacy_root
sys.exit(gate.main(argv))
"""

ROSTER = "notes/roster.txt"
SCHEDULE = "notes/schedule.txt"
# 初版里 roster 有 4 行、schedule 有 3 行：往后加的一行分别是第 5 行、第 4 行。
ROSTER_NEW_LINE = 5
SCHEDULE_NEW_LINE = 4


def at_in_password_address():
    """（地址, 密码）：`协议://用户:密码@主机/路径`，密码含一个 @，主机是 github.com。
    分段拼出来，文件里没有完整的串：整串长得像邮箱，会被隐私扫描拦下。"""
    password = "@".join(("kiosk7", "dock9"))
    return "".join(("https://", "deploy-bot", ":", password, "@", "github.com", "/o/r.git")), password


def token_address(host_and_path):
    """（地址, 令牌）：`https://用户:令牌@主机/路径`。令牌是编的，分段拼出来。"""
    token = "".join(("tok", "-", "4f9c2e7a1b", "63d8"))
    return f"https://deploy-bot:{token}@{host_and_path}", token


def lookalike_emails():
    """长得像放行邮箱、其实不是的几个：本地部分是 noreply，域名只是以 github.com 开头或结尾；
    域名只是以 users.noreply.github.com 开头。运行时拼出来，文件里没有完整的串。"""
    return (
        ("域名以 github.com 结尾", "noreply@" + "not" + "github.com"),
        ("域名以 github.com 开头", "noreply@" + "github.com" + ".harborworks.invalid"),
        ("域名以 users.noreply.github.com 开头", "noreply@" + "users.noreply.github.com" + ".harborworks.invalid"),
    )


def home_path(name):
    """一条用户目录下的路径，通用规则 path 认得出。分段拼出来，文件里没有完整的串。"""
    return "/".join(("", "home", name, "ledger", "roster.csv"))


def tagged(sentence, term):
    """把名单里的一个词写进一句话。"""
    return f"{sentence}，这件事记在 {term} 名下"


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


def run(argv, cwd, env, stdin="", check=True):
    res = subprocess.run([str(part) for part in argv], cwd=str(cwd), env=env, input=stdin, capture_output=True,
                         text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if check and res.returncode != 0:
        raise AssertionError(f"夹具里的命令没跑成（{res.returncode}）：{shlex.join(map(str, argv))}\n{res.stdout}{res.stderr}")
    return res


def push_rows(*rows):
    """推送钩子的标准输入：每行 `<本地引用> <本地对象> <远端引用> <远端对象>`。"""
    return "".join(" ".join(row) + "\n" for row in rows)


def new_ref(ref, sha):
    """目的地还没有这个引用时的一行。"""
    return (ref, sha, ref, ZERO)


def shown(res):
    return f"\n退出码 {res.returncode}\n标准输出：\n{res.stdout}标准错误：\n{res.stderr}"


def hit_row(cls, place):
    """扫描核心打印的命中行：`类别 位置 规则序号`。place 是位置那一段的正则。"""
    return re.compile(rf"^{cls} {place} L1$", re.MULTILINE)


def line_hit(path, line, cls="account"):
    """某个提交在 path 第 line 行新增的内容命中名单：`类别 <提交号前 12 位>/<文件>:<行> L1`。"""
    return hit_row(cls, rf"[0-9a-f]{{12}}/{re.escape(path)}:{line}")


class GateCase(unittest.TestCase):
    """每个测试一个临时目录：自己的 HOME、不读全局和系统的 git 设置、git 只许走本地。"""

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

    def env_with(self, terms=TERMS_JSON, **extra):
        env = child_env(self.tmp, terms)
        env.update(extra)
        return env

    # ── 仓库 ──────────────────────────────────────────────

    def git(self, repo, *args, stdin="", check=True, env=None):
        return run(["git", *args], cwd=repo, env=env or self.env, stdin=stdin, check=check)

    def write(self, repo, rel, lines):
        path = Path(repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

    def append(self, repo, rel, line):
        with open(Path(repo) / rel, "a", encoding="utf-8") as handle:
            handle.write(f"{line}\n")

    def head(self, repo):
        return self.rev(repo, "HEAD")

    def rev(self, repo, name):
        return self.git(repo, "rev-parse", "--verify", name).stdout.strip()

    def commit(self, repo, message, email=NOREPLY, committer=None):
        """email 是作者邮箱；提交人邮箱不另给就和作者一样。"""
        env = {**self.env, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_EMAIL": committer or email}
        self.git(repo, "add", "-A", env=env)
        self.git(repo, "commit", "-q", "-m", message, env=env)
        return self.head(repo)

    def make_repo(self, name="work"):
        """一个有一次初始提交的仓库：README、借用登记（4 行）、排期（3 行），都是干净的句子。
        闸跑的是检出里的那一份扫描程序：拷进去不提交、不让 git 看见，所以不在被扫的内容里。"""
        repo = self.tmp / name
        run(["git", "init", "-q", "-b", "main", repo], cwd=self.tmp, env=self.env)
        for key, value in (("user.name", "Gate Tester"), ("user.email", NOREPLY), ("commit.gpgsign", "false"),
                           ("tag.gpgsign", "false"), ("advice.nestedTag", "false")):
            self.git(repo, "config", key, value)
        (repo / SCAN_REL).parent.mkdir(parents=True)
        shutil.copyfile(SCAN, repo / SCAN_REL)
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a", encoding="utf-8") as handle:
            handle.write("/skills/\n/depot/\n/tools/\n/.githooks/\n")
        self.write(repo, "README.md", ["# 社区活动室", "", *self.rows[0:2]])
        self.write(repo, ROSTER, self.rows[2:6])
        self.write(repo, SCHEDULE, self.rows[6:9])
        self.commit(repo, "活动室台账的初版")
        return repo

    def make_world(self, tag=""):
        """本地仓库 work<tag> 和目的地裸仓库 dest<tag>.git（已有 main，指着初始提交）。"""
        bare = self.tmp / f"dest{tag}.git"
        run(["git", "init", "-q", "--bare", bare], cwd=self.tmp, env=self.env)
        work = self.make_repo(f"work{tag}")
        self.git(work, "push", "-q", str(bare), "main")
        return work, bare

    def route(self, work, target, *addresses):
        """让 git 把这些假地址改读到 target（本地路径）。target 不存在时，这些地址就读不到。"""
        for address in addresses:
            self.git(work, "config", "--add", f"url.{target}.insteadOf", address)

    def roster_commit(self, work, line, message="补一条借用登记", email=NOREPLY):
        """在当前分支上给借用登记加一行（第 5 行）并提交。"""
        self.append(work, ROSTER, line)
        return self.commit(work, message, email)

    def dirty_commit(self, work):
        """借用登记第 5 行带名单里的账号词。"""
        return self.roster_commit(work, tagged(self.rows[9], ACCOUNT))

    def branch_commit(self, work, branch, base, line, message, email=NOREPLY, committer=None):
        """从 base 开一个分支，给排期加一行（第 4 行）并提交，回到 main。"""
        self.git(work, "checkout", "-q", "-B", branch, base)
        self.append(work, SCHEDULE, line)
        sha = self.commit(work, message, email, committer)
        self.git(work, "checkout", "-q", "main")
        return sha

    def annotated(self, work, name, target, message, email=NOREPLY, tagger=None):
        """打一个附注标签，返回标签对象号。target 可以是提交、树、文件对象，也可以是另一个标签对象。
        tagger 给了就是打标签人的姓名（tagger 行里邮箱前面那一段），不给就是仓库设置里的 user.name。"""
        env = {**self.env, "GIT_COMMITTER_EMAIL": email}
        if tagger is not None:
            env["GIT_COMMITTER_NAME"] = tagger
        self.git(work, "tag", "-a", "-m", message, name, target, env=env)
        sha = self.rev(work, f"refs/tags/{name}")
        kind = self.git(work, "cat-file", "-t", sha).stdout.strip()
        self.assertEqual(kind, "tag", "夹具不对：这不是附注标签")
        return sha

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

    def snapshot(self, repo):
        """HEAD、全部引用、暂存区、工作区状态和每个文件的内容：闸跑前跑后要一样。"""
        files = {}
        for path in sorted(Path(repo).rglob("*")):
            parts = path.relative_to(repo).parts
            if ".git" in parts or "depot" in parts or not path.is_file():
                continue
            files[str(path.relative_to(repo))] = path.read_bytes()
        return {
            "head": self.git(repo, "rev-parse", "HEAD").stdout,
            "branch": self.git(repo, "symbolic-ref", "-q", "HEAD").stdout,
            "refs": self.git(repo, "for-each-ref", "--format=%(refname) %(objectname)").stdout,
            "index": self.git(repo, "ls-files", "-s").stdout,
            "status": self.git(repo, "status", "--porcelain=v1", "-uall").stdout,
            "files": files,
        }

    # ── 闸 ──────────────────────────────────────────────

    def run_gate(self, repo, *args, stdin="", env=None):
        return run([sys.executable, "-I", GATE, *args], cwd=repo, env=env or self.env, stdin=stdin, check=False)

    def run_patched_gate(self, repo, *args, stdin="", env=None, legacy_root=ABSENT_OBJECT):
        """同一个闸，只把 LEGACY_REPO_SHA256 换成 LEGACY_REPO 的 sha256、LEGACY_ROOT 换成 legacy_root。"""
        argv = [sys.executable, "-I", "-B", "-c", LEGACY_DRIVER, GATE, LEGACY_SHA256, legacy_root, *args]
        res = run(argv, cwd=repo, env=env or self.env, stdin=stdin, check=False)
        self.assertNotEqual(res.returncode, DRIVER_BROKEN, "驱动没跑成" + shown(res))
        return res

    def assertSilent(self, res, *values):
        """不变式：任何输出都不带命中的值、邮箱、地址里的令牌。名单里的三个词每次都查。"""
        output = (res.stdout + res.stderr).lower()
        for value in (ACCOUNT, PROJECT, MACHINE, *values):
            self.assertNotIn(value.lower(), output, "闸的输出里带出了不该带的值")

    def assertExit(self, res, code, what):
        self.assertEqual(res.returncode, code, f"{what}：要退出 {code}" + shown(res))

    def assertHit(self, res, row, what):
        """有命中被拦：退出 1，输出里有这一行命中（类别 位置 规则序号）。"""
        self.assertExit(res, 1, what)
        self.assertRegex(res.stdout + res.stderr, row, f"{what}：输出里没有对应的命中行" + shown(res))

    def assertEmailBlocked(self, res, what, email=PLAIN_EMAIL):
        """邮箱不放行被拦：退出 1，提示里说的是邮箱，不带那个邮箱本身。"""
        self.assertExit(res, 1, what)
        self.assertIn("邮箱", res.stdout + res.stderr, f"{what}：提示里没说是邮箱的事" + shown(res))
        self.assertSilent(res, email)


# ═══ 带主机的地址：一律按 GitHub 的规矩扫 ═══════════════════════════════════════


class NetworkDestinationTest(GateCase):
    def test_every_network_address_is_scanned_and_the_hit_blocks_the_push(self):
        """验收：验收里列的每种地址，推送一个新增行里带虚构名单词的提交，都被拦，退出 1。"""
        work, bare = self.make_world()
        base = self.head(work)
        dirty = self.dirty_commit(work)
        at_address, password = at_in_password_address()
        cases = [(address, address) for address in NETWORK_ADDRESSES] + [(AT_IN_PASSWORD_LABEL, at_address)]
        self.route(work, bare, *(address for _label, address in cases))
        stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))
        for label, address in cases:
            kept = "（保持）" if address in SCANNED_TODAY or address == at_address else ""
            with self.subTest(地址=label + kept):
                res = self.run_gate(work, "push", address, stdin=stdin)
                self.assertHit(res, line_hit(ROSTER, ROSTER_NEW_LINE), f"带名单词的提交推往 {label}")
                self.assertSilent(res, password)

    def test_other_hosts_get_every_rule_github_gets(self):
        """要做的事 1：其余一律当网络地址，照现在对 GitHub 的规矩扫——提交说明、引用名、作者和提交人邮箱、
        `privacy.rulesOnly`，一条不少；干净的提交照常通过，并且确实扫过（打印待扫提交数）。"""
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, *NETWORK_ADDRESSES)

        with self.subTest(规矩="提交说明里的名单词", 地址="git@[github.com]:o/r.git"):
            sha = self.branch_commit(work, "shelf-notes", base, self.rows[10], tagged(self.rows[11], MACHINE))
            res = self.run_gate(work, "push", "git@[github.com]:o/r.git",
                                stdin=push_rows(new_ref("refs/heads/shelf-notes", sha)))
            self.assertHit(res, hit_row("machine", r"[0-9a-f]{12}/message:1"), "提交说明带名单词")
            self.assertSilent(res)

        with self.subTest(规矩="引用名里的名单词", 地址="some-alias:o/r.git"):
            branch = f"{PROJECT}-shelf"
            sha = self.branch_commit(work, branch, base, self.rows[12], "排期补一行")
            res = self.run_gate(work, "push", "some-alias:o/r.git",
                                stdin=push_rows(new_ref(f"refs/heads/{branch}", sha)))
            self.assertHit(res, hit_row("project", "ref:0"), "分支名带名单词")
            self.assertSilent(res)

        with self.subTest(规矩="作者和提交人邮箱要是 noreply", 地址="https://example.invalid/o/r.git"):
            sha = self.branch_commit(work, "mail", base, self.rows[13], "排期再补一行", email=PLAIN_EMAIL)
            res = self.run_gate(work, "push", "https://example.invalid/o/r.git",
                                stdin=push_rows(new_ref("refs/heads/mail", sha)))
            self.assertEmailBlocked(res, "提交的作者、提交人邮箱不是 noreply")

        with self.subTest(规矩="干净的提交通过，并且扫过", 地址="ssh://git@[github.com]:22/o/r.git"):
            sha = self.branch_commit(work, "tidy", base, self.rows[14], "排期补第三行")
            res = self.run_gate(work, "push", "ssh://git@[github.com]:22/o/r.git",
                                stdin=push_rows(new_ref("refs/heads/tidy", sha)))
            self.assertExit(res, 0, "干净的提交")
            self.assertRegex(res.stdout, r"待扫提交 1 个", "干净的提交也要扫过：没有打印待扫提交数" + shown(res))

        rules_only, rules_bare = self.make_world("-rules")
        self.git(rules_only, "config", "privacy.rulesOnly", "true")
        self.route(rules_only, rules_bare, *NETWORK_ADDRESSES)
        base = self.head(rules_only)
        no_terms = self.env_with(terms=None)
        with self.subTest(规矩="privacy.rulesOnly：通用规则照跑，打印注记", 地址="[github.com]:o/r.git"):
            sha = self.roster_commit(rules_only, f"{self.rows[15]}，表格放在 {home_path('mossgate')}")
            res = self.run_gate(rules_only, "push", "[github.com]:o/r.git", env=no_terms,
                                stdin=push_rows(("refs/heads/main", sha, "refs/heads/main", base)))
            self.assertExit(res, 1, "privacy.rulesOnly 打开，新增行里有用户目录路径")
            self.assertRegex(res.stdout + res.stderr,
                             re.compile(rf"^path [0-9a-f]{{12}}/{re.escape(ROSTER)}:{ROSTER_NEW_LINE} 1$", re.MULTILINE),
                             "没有通用规则 path 的命中行" + shown(res))
            self.assertIn("privacy.rulesOnly", res.stderr, "没打印只跑通用规则的注记" + shown(res))
            self.assertSilent(res, "mossgate")

    def test_unreadable_destination_refuses_the_push_whatever_the_host(self):
        """验收：带主机的地址读不到目的地现有的引用时，拒推，退出 2。对照：同一个推送推往读得到的同一种写法，通过。"""
        work, bare = self.make_world()
        missing = self.tmp / "missing.git"
        sha = self.branch_commit(work, "tidy", self.head(work), self.rows[10], "排期补一行")
        stdin = push_rows(new_ref("refs/heads/tidy", sha))
        with_token, token = token_address("example.invalid/o/unreachable.git")
        cases = (
            ("https://github.com/o/unreachable.git（保持）", "https://github.com/o/unreachable.git", GITHUB_HTTPS),
            ("git@[github.com]:o/unreachable.git", "git@[github.com]:o/unreachable.git", "git@[github.com]:o/r.git"),
            ("some-alias:o/unreachable.git", "some-alias:o/unreachable.git", "some-alias:o/r.git"),
            ("https://example.invalid/o/unreachable.git", "https://example.invalid/o/unreachable.git",
             "https://example.invalid/o/r.git"),
            ("<https 地址，带令牌，主机是 example.invalid>", with_token, "https://example.invalid/o/r.git"),
        )
        self.route(work, missing, *(address for _label, address, _control in cases))
        self.route(work, bare, *NETWORK_ADDRESSES)
        for label, address, control in cases:
            with self.subTest(地址=label):
                res = self.run_gate(work, "push", address, stdin=stdin)
                self.assertExit(res, 2, f"读不到目的地（{label}）")
                self.assertSilent(res, token)
                res = self.run_gate(work, "push", control, stdin=stdin)
                self.assertExit(res, 0, f"对照：同一个推送推往读得到的 {control}")

    def test_errors_never_let_a_push_through_whatever_the_host(self):
        """不变式：出错不放行——名单没放好、标准输入不是引用行、git 命令失败，对 GitHub 以外的主机也一律拦，退出 2。"""
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, *NETWORK_ADDRESSES)
        sha = self.branch_commit(work, "tidy", base, self.rows[10], "排期补一行")
        good = push_rows(new_ref("refs/heads/tidy", sha))
        no_terms = self.env_with(terms=None)
        cases = (
            ("名单没放好", good, no_terms),
            ("标准输入不是 git 给推送钩子的引用行", "refs/heads/tidy 不是对象号 refs/heads/tidy 也不是\n", self.env),
            ("引用行里的对象本地没有（git 命令失败）", push_rows(new_ref("refs/heads/tidy", "c0ffee" + "0" * 34)), self.env),
        )
        for label, stdin, env in cases:
            for address in (GITHUB_HTTPS, "git@some-alias:o/r.git", "[github.com]:o/r.git"):
                kept = "（保持）" if address in SCANNED_TODAY else ""
                with self.subTest(出错=label, 地址=address + kept):
                    res = self.run_gate(work, "push", address, stdin=stdin, env=env)
                    self.assertExit(res, 2, f"{label}，推往 {address}")
                    self.assertSilent(res)


# ═══ 本地去处：不扫 ═══════════════════════════════════════


class LocalDestinationTest(GateCase):
    def test_local_destinations_are_not_scanned(self):
        """验收（保持）：同一个带名单词的提交推往每种本地去处，不扫，退出 0。名单没放好时也一样：根本没去扫。"""
        work, bare = self.make_world()
        base = self.head(work)
        dirty = self.dirty_commit(work)
        stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))
        for label, address in self.local_destinations(work, bare):
            for terms, env in (("名单在", self.env), ("名单没放好", self.env_with(terms=None))):
                with self.subTest(去处=label + "（保持）", 名单=terms):
                    res = self.run_gate(work, "push", address, stdin=stdin, env=env)
                    self.assertExit(res, 0, f"推往本地去处（{label}）")
                    self.assertNotIn("待扫提交", res.stdout + res.stderr, "本地去处不该扫" + shown(res))
                    self.assertSilent(res)


# ═══ 带传输前缀的写法、认不出的写法：拒推 ═══════════════════════════════════════


class RefusedAddressTest(GateCase):
    def setUp(self):
        super().setUp()
        self.work, self.bare = self.make_world()
        base = self.head(self.work)
        dirty = self.dirty_commit(self.work)
        self.stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))

    def test_transport_prefix_is_refused(self):
        """验收：`ext::ssh git@github.com %S o/r.git` 这种带传输前缀的写法，拒推，退出 2。"""
        for address in TRANSPORT_PREFIXED:
            kept = "（保持）" if address in REFUSED_TODAY else ""
            with self.subTest(地址=address + kept):
                res = self.run_gate(self.work, "push", address, stdin=self.stdin)
                self.assertExit(res, 2, f"带传输前缀的地址 {address}")
                self.assertSilent(res)

    def test_transport_prefix_refusal_does_not_echo_the_address(self):
        """不变式：任何输出都不带地址里的令牌——拒推带传输前缀的地址时，不把地址原样打出来。"""
        inner, token = token_address("github.com/o/r.git")
        cases = (
            ("令牌在 ext:: 后面的命令里", f"ext::ssh -o SetEnv=DEPLOY_TOKEN={token} git@github.com %S o/r.git"),
            ("令牌在前缀后面的 https 地址里（保持）", f"relay::{inner}"),
        )
        for label, address in cases:
            with self.subTest(地址=label):
                res = self.run_gate(self.work, "push", address, stdin=self.stdin)
                self.assertExit(res, 2, f"带传输前缀的地址，{label}")
                self.assertSilent(res, token)

    def test_unrecognised_address_is_refused(self):
        """要做的事 1：认不出的写法不放行，拒推，退出 2。"""
        for label, address in UNRECOGNISED:
            with self.subTest(写法=label):
                res = self.run_gate(self.work, "push", address, stdin=self.stdin)
                self.assertExit(res, 2, f"认不出的地址写法（{label}）")
                self.assertSilent(res)


# ═══ 附注标签 ═══════════════════════════════════════

# 标签说明命中名单：位置那一段由实现定（扫描核心读标准输入时是 stdin:<行>），这里只认类别和规则序号。
TAG_MESSAGE_HIT = hit_row("project", r"\S+:\d+")


class AnnotatedTagTest(GateCase):
    def setUp(self):
        super().setUp()
        self.work, self.bare = self.make_world()
        self.base = self.head(self.work)
        self.route(self.work, self.bare, GITHUB_HTTPS)
        # 一个干净的新提交，目的地还没有。
        self.fresh = self.branch_commit(self.work, "tidy", self.base, self.rows[10], "排期补一行")

    def push_tag(self, name, sha):
        return self.run_gate(self.work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref(f"refs/tags/{name}", sha)))

    def test_annotated_tag_message_is_scanned(self):
        """验收：附注标签的说明里带虚构名单词，被拦（标签的说明按提交说明的规矩查）。"""
        dirty = tagged(self.rows[16], PROJECT)
        cases = (
            ("指着目的地已有的提交", "release-1", self.base, dirty),
            ("指着一个干净的新提交", "release-2", self.fresh, dirty),
            ("名单词在说明的第三行", "release-3", self.base, f"{self.rows[17]}\n\n{dirty}"),
        )
        for label, name, target, message in cases:
            with self.subTest(标签=label):
                res = self.push_tag(name, self.annotated(self.work, name, target, message))
                self.assertHit(res, TAG_MESSAGE_HIT, f"附注标签的说明带名单词（{label}）")
                self.assertSilent(res)
        with self.subTest(标签="对照（保持）：说明干净，指着目的地已有的提交"):
            res = self.push_tag("release-4", self.annotated(self.work, "release-4", self.base, self.rows[18]))
            self.assertExit(res, 0, "附注标签的说明干净、打标签人邮箱是 noreply")

    def test_annotated_tag_tagger_email_must_be_noreply(self):
        """验收：附注标签的打标签人邮箱不是免打扰邮箱，被拦（按提交人邮箱的规矩查）。"""
        cases = (
            ("指着目的地已有的提交", "release-1", self.base),
            ("指着一个干净的新提交", "release-2", self.fresh),
        )
        for label, name, target in cases:
            with self.subTest(标签=label):
                sha = self.annotated(self.work, name, target, self.rows[16], email=PLAIN_EMAIL)
                self.assertEmailBlocked(self.push_tag(name, sha), f"打标签人邮箱不是 noreply（{label}）")
        for label, name, email in (("*@users.noreply.github.com", "release-3", NOREPLY),
                                   ("noreply@github.com", "release-4", GITHUB_NOREPLY)):
            with self.subTest(标签=f"对照（保持）：打标签人邮箱是 {label}"):
                sha = self.annotated(self.work, name, self.base, self.rows[17], email=email)
                self.assertExit(self.push_tag(name, sha), 0, f"打标签人邮箱是 {label}")

    def test_nested_tags_are_checked_at_every_level(self):
        """验收：标签套标签时，里外两层都查——说明和打标签人邮箱各两层。"""
        clean_outer, clean_inner = self.rows[16], self.rows[17]
        dirty = tagged(self.rows[18], PROJECT)
        cases = (
            ("外层说明带名单词", (clean_inner, NOREPLY), (dirty, NOREPLY), "说明"),
            ("里层说明带名单词", (dirty, NOREPLY), (clean_outer, NOREPLY), "说明"),
            ("外层打标签人邮箱不是 noreply", (clean_inner, NOREPLY), (clean_outer, PLAIN_EMAIL), "邮箱"),
            ("里层打标签人邮箱不是 noreply", (clean_inner, PLAIN_EMAIL), (clean_outer, NOREPLY), "邮箱"),
        )
        for index, (label, inner, outer, kind) in enumerate(cases, 1):
            with self.subTest(标签=label):
                inner_sha = self.annotated(self.work, f"inner-{index}", self.base, *inner)
                outer_sha = self.annotated(self.work, f"outer-{index}", inner_sha, *outer)
                res = self.push_tag(f"outer-{index}", outer_sha)
                if kind == "说明":
                    self.assertHit(res, TAG_MESSAGE_HIT, f"标签套标签，{label}")
                    self.assertSilent(res)
                else:
                    self.assertEmailBlocked(res, f"标签套标签，{label}")
        with self.subTest(标签="对照（保持）：里外两层都干净"):
            inner_sha = self.annotated(self.work, "inner-0", self.base, clean_inner)
            outer_sha = self.annotated(self.work, "outer-0", inner_sha, clean_outer)
            self.assertExit(self.push_tag("outer-0", outer_sha), 0, "标签套标签，里外两层都干净")

    def test_tag_on_a_commit_is_judged_by_the_commit_as_before(self):
        """验收（保持）：轻量标签指向干净的提交，通过。标签后面的提交照旧要扫：指着带名单词的新提交，拦。"""
        with self.subTest(标签="轻量标签指向干净的新提交（保持）"):
            self.git(self.work, "tag", "light-1", self.fresh)
            self.assertExit(self.push_tag("light-1", self.fresh), 0, "轻量标签指向干净的提交")
        dirty = self.dirty_commit(self.work)
        with self.subTest(标签="轻量标签指向带名单词的新提交（保持）"):
            self.git(self.work, "tag", "light-2", dirty)
            res = self.push_tag("light-2", dirty)
            self.assertHit(res, line_hit(ROSTER, ROSTER_NEW_LINE), "轻量标签指向带名单词的提交")
        with self.subTest(标签="附注标签自己干净，指向带名单词的新提交（保持）"):
            res = self.push_tag("release-9", self.annotated(self.work, "release-9", dirty, self.rows[19]))
            self.assertHit(res, line_hit(ROSTER, ROSTER_NEW_LINE), "附注标签指向带名单词的提交")
            self.assertSilent(res)


# ═══ 剥到底不是提交的引用：拒推 ═══════════════════════════════════════


class NonCommitRefTest(GateCase):
    def test_ref_that_peels_to_a_tree_or_blob_is_refused(self):
        """验收：轻量标签指向树对象，拒推，退出 2；附注标签指向文件对象，拒推，退出 2（要做的事 4：
        把标签剥到底之后不是提交的，一律拒推）。树和文件里就带着名单词，今天一行都不扫就退出 0。"""
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, GITHUB_HTTPS)
        # 这个提交不推，只借它的树和文件对象。
        self.git(work, "checkout", "-q", "-B", "vault", base)
        self.write(work, "notes/vault.txt", [self.rows[19], tagged(self.rows[20], ACCOUNT), self.rows[21]])
        self.commit(work, "保管柜清单")
        self.git(work, "checkout", "-q", "main")
        tree = self.rev(work, "vault^{tree}")
        blob = self.rev(work, "vault:notes/vault.txt")
        clean = self.branch_commit(work, "tidy", base, self.rows[10], "排期补一行")
        nested = self.annotated(work, "inner-tree", tree, self.rows[16])
        cases = (
            ("轻量标签指向树对象", "snapshot-1", tree),
            ("附注标签指向文件对象", "snapshot-2", self.annotated(work, "snapshot-2", blob, self.rows[17])),
            ("轻量标签指向文件对象", "snapshot-3", blob),
            ("附注标签指向树对象", "snapshot-4", self.annotated(work, "snapshot-4", tree, self.rows[18])),
            ("标签套标签，最里面是树对象", "snapshot-5", self.annotated(work, "snapshot-5", nested, self.rows[22])),
        )
        for label, name, sha in cases:
            with self.subTest(引用=label):
                res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref(f"refs/tags/{name}", sha)))
                self.assertExit(res, 2, label)
                self.assertSilent(res)
        with self.subTest(引用="一次推两个引用：一个干净的分支，一个指向树对象的轻量标签"):
            stdin = push_rows(new_ref("refs/heads/tidy", clean), new_ref("refs/tags/snapshot-1", tree))
            res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=stdin)
            self.assertExit(res, 2, "同一次推送里有一个引用指向树对象")
            self.assertSilent(res)
        with self.subTest(引用="对照（保持）：只推那个干净的分支"):
            res = self.run_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref("refs/heads/tidy", clean)))
            self.assertExit(res, 0, "只推干净的分支")


# ═══ 邮箱的规矩收窄（要做的事 7）：`push` 和 `commits` 两种用法；`message` 在 test_privacy_gate_message.py ═══════


class EmailRuleTest(GateCase):
    def setUp(self):
        super().setUp()
        self.work, self.bare = self.make_world()
        self.base = self.head(self.work)
        self.route(self.work, self.bare, GITHUB_HTTPS)
        self.count = 0

    def branch(self, email, committer=None):
        """一个干净的新提交，单独一个分支。返回（引用名, 提交号）。"""
        self.count += 1
        name = f"mail-{self.count}"
        sha = self.branch_commit(self.work, name, self.base, self.rows[10], "排期补一行", email, committer)
        return f"refs/heads/{name}", sha

    def push(self, ref, sha):
        return self.run_gate(self.work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref(ref, sha)))

    def tag(self, email):
        """目的地已有的提交上的一个附注标签，说明干净。返回（引用名, 标签对象号）。"""
        self.count += 1
        name = f"release-{self.count}"
        return f"refs/tags/{name}", self.annotated(self.work, name, self.base, self.rows[16], email=email)

    def test_push_blocks_noreply_at_a_company_domain(self):
        """验收：作者邮箱是 `noreply@<虚构的公司域名>`，`push` 拦下，退出 1，输出里不带那个邮箱；
        提交人邮箱同样；附注标签的打标签人邮箱同样。"""
        with self.subTest(谁="作者"):
            res = self.push(*self.branch(COMPANY_NOREPLY, committer=NOREPLY))
            self.assertEmailBlocked(res, "作者邮箱是 noreply@<公司域名>", COMPANY_NOREPLY)
        with self.subTest(谁="提交人"):
            res = self.push(*self.branch(NOREPLY, committer=COMPANY_NOREPLY))
            self.assertEmailBlocked(res, "提交人邮箱是 noreply@<公司域名>", COMPANY_NOREPLY)
        with self.subTest(谁="附注标签的打标签人"):
            res = self.push(*self.tag(COMPANY_NOREPLY))
            self.assertEmailBlocked(res, "打标签人邮箱是 noreply@<公司域名>", COMPANY_NOREPLY)

    def test_push_blocks_addresses_that_only_look_like_the_allowed_ones(self):
        """要做的事 7：本地部分是 `noreply` 的只放行域名 `github.com`，其余一律拦——域名只是以
        `github.com` 开头或结尾的、只是以 `users.noreply.github.com` 开头的，都不算。"""
        for label, email in lookalike_emails():
            with self.subTest(邮箱=label, 谁="作者"):
                res = self.push(*self.branch(email, committer=NOREPLY))
                self.assertEmailBlocked(res, f"作者邮箱的{label}", email)
            with self.subTest(邮箱=label, 谁="附注标签的打标签人"):
                res = self.push(*self.tag(email))
                self.assertEmailBlocked(res, f"打标签人邮箱的{label}", email)

    def test_commits_blocks_noreply_at_a_company_domain(self):
        """验收：作者邮箱是 `noreply@<虚构的公司域名>`，`commits` 拦下，退出 1，输出里不带那个邮箱；提交人邮箱同样。
        带不带 `--dest <去处>` 一样（去处不是旧仓库）。"""
        for who, emails in (("作者", (COMPANY_NOREPLY, NOREPLY)), ("提交人", (NOREPLY, COMPANY_NOREPLY))):
            _ref, sha = self.branch(*emails)
            for label, extra in (("不带 --dest", ()), ("带 --dest", ("--dest", "o/r"))):
                with self.subTest(谁=who, 用法=label):
                    res = self.run_gate(self.work, "commits", f"{self.base}..{sha}", *extra)
                    self.assertEmailBlocked(res, f"commits：{who}邮箱是 noreply@<公司域名>", COMPANY_NOREPLY)

    def test_github_noreply_addresses_still_pass(self):
        """验收（保持）：`noreply@github.com`、`<数字>+<名>@users.noreply.github.com`，`push` 和 `commits` 照旧放行。
        「在网页上合并」那一行是这个仓库现有历史里的样子：作者是 users.noreply.github.com 域名，提交人是 noreply@github.com。"""
        cases = (
            ("作者和提交人都是 noreply@github.com", (GITHUB_NOREPLY, GITHUB_NOREPLY)),
            ("作者和提交人都是 <数字>+<名>@users.noreply.github.com", (NOREPLY, NOREPLY)),
            ("在网页上合并：作者 users.noreply.github.com，提交人 noreply@github.com", (NOREPLY, GITHUB_NOREPLY)),
        )
        for label, emails in cases:
            ref, sha = self.branch(*emails)
            with self.subTest(邮箱=label, 用法="push"):
                self.assertExit(self.push(ref, sha), 0, f"push：{label}")
            with self.subTest(邮箱=label, 用法="commits"):
                res = self.run_gate(self.work, "commits", f"{self.base}..{sha}")
                self.assertExit(res, 0, f"commits：{label}")
        for label, email in (("noreply@github.com", GITHUB_NOREPLY), ("<数字>+<名>@users.noreply.github.com", NOREPLY)):
            with self.subTest(邮箱=f"附注标签的打标签人是 {label}", 用法="push"):
                self.assertExit(self.push(*self.tag(email)), 0, f"push：打标签人邮箱是 {label}")

    def test_refusal_hint_states_the_narrowed_rule(self):
        """要做的事 7：报错那句话同步成新规矩——放行的是 `*@users.noreply.github.com` 和 `noreply@github.com`，
        不再写「noreply@…」。"""
        res = self.push(*self.branch(PLAIN_EMAIL))
        self.assertEmailBlocked(res, "作者、提交人邮箱不放行")
        hint = res.stdout + res.stderr
        self.assertIn(GITHUB_NOREPLY, hint, "提示里没写放行的是 noreply@github.com" + shown(res))
        self.assertNotIn("noreply@…", hint, "提示里还写着 noreply@…（本地部分是 noreply 就放行）" + shown(res))


# ═══ 两道闸对同一个地址结论相同 ═══════════════════════════════════════


def make_clean_gitleaks(directory, log):
    """假 gitleaks：每次被调在 log 里记一行，照真 gitleaks「没有命中」的样子往标准输出写一个空的 JSON 列表，退出 0。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "gitleaks"
    path.write_text("#!/bin/sh\n"
                    f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
                    "printf '[]\\n'\n"
                    "exit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class BothGatesTest(GateCase):
    def test_secret_gate_and_privacy_gate_reach_the_same_verdict_for_every_destination(self):
        """验收：`tools/secret_gate.py push` 对每种地址的「扫或不扫」和 `tools/privacy_gate.py push` 一致
        （要做的事 2：「这个去处要不要扫」只留一个函数，两道闸对同一个地址结论相同）。
        隐私闸的结论看退出码（同一个带名单词的提交：扫了退出 1，不扫退出 0，拒推退出 2）；
        密钥闸的结论看它调没调 gitleaks（桩，只记账、报「没有命中」）：调了是扫，没调且退出 0 是不扫，没调且退出 2 是拒推。"""
        self.assertTrue(SECRET_GATE.is_file(), "tools/secret_gate.py 不在")
        work, bare = self.make_world()
        base = self.head(work)
        dirty = self.dirty_commit(work)
        stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))
        at_address, password = at_in_password_address()
        network = [(address, address) for address in NETWORK_ADDRESSES] + [(AT_IN_PASSWORD_LABEL, at_address)]
        self.route(work, bare, *(address for _label, address in network))
        log = self.tmp / "gitleaks-calls.log"
        secret_env = self.env_with(ORCBOARD_GITLEAKS=str(make_clean_gitleaks(self.tmp / "stub-bin", log)))
        kept_today = (*SCANNED_TODAY, at_address)
        table = ([("扫", label + ("（保持）" if address in kept_today else ""), address) for label, address in network]
                 + [("不扫", label + "（保持）", address) for label, address in self.local_destinations(work, bare)]
                 + [("拒推", address + ("（保持）" if address in REFUSED_TODAY else ""), address)
                    for address in TRANSPORT_PREFIXED]
                 + [("拒推", label, address) for label, address in UNRECOGNISED])
        for expected, label, address in table:
            with self.subTest(地址=label, 该=expected):
                privacy = self.run_gate(work, "push", address, stdin=stdin)
                privacy_verdict = {1: "扫", 0: "不扫", 2: "拒推"}.get(privacy.returncode, f"退出 {privacy.returncode}")
                log.write_text("", encoding="utf-8")
                secret = run([sys.executable, "-I", SECRET_GATE, "push", address], cwd=work, env=secret_env,
                             stdin=stdin, check=False)
                if log.read_text(encoding="utf-8").strip():
                    secret_verdict = "扫"
                else:
                    secret_verdict = {0: "不扫", 2: "拒推"}.get(secret.returncode, f"退出 {secret.returncode}")
                self.assertEqual((privacy_verdict, secret_verdict), (expected, expected),
                                 f"（隐私闸, 密钥闸）对 {label} 的结论要都是「{expected}」\n隐私闸：" + shown(privacy)
                                 + "\n密钥闸：" + shown(secret))
                for res in (privacy, secret):
                    self.assertSilent(res, password)


# ═══ 真的推送钩子 ═══════════════════════════════════════


class RealHookTest(GateCase):
    def test_real_pre_push_hook_blocks_network_pushes_and_lets_local_ones_through(self):
        """真跑一次检出里的 .githooks/pre-push（照 git 的方式：`$1` 远端名、`$2` 推送地址、标准输入是引用行），
        钩子调的是真的两道闸。带名单词的提交推往带方括号的主机、主机别名被拦；带传输前缀的写法拒推；
        推往本地裸仓库照旧放行。"""
        self.assertTrue(HOOK.is_file(), ".githooks/pre-push 不在")
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, *NETWORK_ADDRESSES)
        for source in (HOOK, GATE, SECRET_GATE):
            target = work / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        hook = work / HOOK.relative_to(ROOT)
        hook.chmod(0o755)
        dirty = self.dirty_commit(work)
        stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))
        for address in ("git@[github.com]:o/r.git", "some-alias:o/r.git"):
            with self.subTest(地址=address):
                res = run([hook, "origin", address], cwd=work, env=self.env, stdin=stdin, check=False)
                self.assertNotEqual(res.returncode, 0, f"钩子没拦下推往 {address} 的推送" + shown(res))
                self.assertRegex(res.stdout + res.stderr, line_hit(ROSTER, ROSTER_NEW_LINE),
                                 "钩子的输出里没有那一行命中" + shown(res))
                self.assertSilent(res)
        with self.subTest(地址=TRANSPORT_PREFIXED[0]):
            res = run([hook, "origin", TRANSPORT_PREFIXED[0]], cwd=work, env=self.env, stdin=stdin, check=False)
            self.assertNotEqual(res.returncode, 0, "钩子没拒掉带传输前缀的地址" + shown(res))
            self.assertSilent(res)
        with self.subTest(地址="本地裸仓库（保持）"):
            res = run([hook, "depot", str(bare)], cwd=work, env=self.env, stdin=stdin, check=False)
            self.assertExit(res, 0, "钩子：推往本地裸仓库")


# ═══ 「旧检出只能推旧仓库」先于一切扫描 ═══════════════════════════════════════


class LegacyFirstTest(GateCase):
    def test_legacy_checkout_is_refused_before_any_scan_whatever_the_host(self):
        """不变式：「旧检出只能推旧仓库」仍先于一切扫描——旧检出推往带方括号的主机、主机别名、别的主机，
        一样先被这一条拦下（退出 1），名单没放好、目的地读不到都轮不到。"""
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, "git@[github.com]:o/r.git", "some-alias:o/r.git")
        dirty = self.dirty_commit(work)
        stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))
        no_terms = self.env_with(terms=None)
        cases = (
            ("git@[github.com]:o/r.git", "git@[github.com]:o/r.git", self.env),
            ("some-alias:o/r.git，名单没放好", "some-alias:o/r.git", no_terms),
            ("https://example.invalid/o/unreachable.git，目的地读不到", "https://example.invalid/o/unreachable.git", self.env),
        )
        for label, address, env in cases:
            with self.subTest(地址=label):
                res = self.run_patched_gate(work, "push", address, stdin=stdin, env=env, legacy_root=base)
                self.assertExit(res, 1, f"旧检出推往 {label}")
                self.assertIn(LEGACY_ONLY, res.stderr, "拦下的原因不是「旧检出只能推旧仓库」" + shown(res))
                self.assertNotIn("待扫提交", res.stdout + res.stderr, "这一条要先于一切扫描" + shown(res))
                self.assertSilent(res)


# ═══ 现有行为不变（今天就是通过的） ═══════════════════════════════════════


class ExistingBehaviourTest(GateCase):
    """验收：现有行为不变的几条各有一条测试。这一组今天就通过，实现以后还得通过。"""

    def legacy_world(self):
        """一个旧检出（有一个远端是旧仓库）和它能推的旧仓库（LEGACY_ADDRESS 改读到 legacy.git）。"""
        work, bare = self.make_world()
        legacy = self.tmp / "legacy.git"
        shutil.copytree(bare, legacy)
        self.route(work, legacy, LEGACY_ADDRESS)
        self.route(work, bare, GITHUB_HTTPS)
        return work, bare

    def test_legacy_checkout_may_only_push_to_the_legacy_repository(self):
        """保持：旧检出只能推旧仓库，先于一切扫描（名单没放好、`privacy.rulesOnly` 打开也一样）。
        旧检出两种认法各一例：有旧仓库的根提交；有一个远端是旧仓库。"""
        no_terms = self.env_with(terms=None)
        for index, how in enumerate(("有旧仓库的根提交", "有一个远端是旧仓库")):
            work, bare = self.make_world(f"-{index}")
            base = self.head(work)
            self.route(work, bare, GITHUB_HTTPS)
            root = ABSENT_OBJECT
            if how == "有旧仓库的根提交":
                root = base
            else:
                self.git(work, "remote", "add", "old", LEGACY_ADDRESS)
            dirty = self.dirty_commit(work)
            stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))
            for label, env in (("名单在", self.env), ("名单没放好", no_terms)):
                with self.subTest(旧检出=how, 名单=label):
                    res = self.run_patched_gate(work, "push", GITHUB_HTTPS, stdin=stdin, env=env, legacy_root=root)
                    self.assertExit(res, 1, "旧检出推往别的仓库")
                    self.assertIn(LEGACY_ONLY, res.stderr, "拦下的原因不是「旧检出只能推旧仓库」" + shown(res))
                    self.assertNotIn("待扫提交", res.stdout + res.stderr, "这一条要先于一切扫描" + shown(res))
                    self.assertSilent(res)
            with self.subTest(旧检出=how, 名单="privacy.rulesOnly 打开"):
                self.git(work, "config", "privacy.rulesOnly", "true")
                res = self.run_patched_gate(work, "push", GITHUB_HTTPS, stdin=stdin, env=no_terms, legacy_root=root)
                self.assertExit(res, 1, "旧检出推往别的仓库，privacy.rulesOnly 打开")
                self.assertIn(LEGACY_ONLY, res.stderr, shown(res))
        with self.subTest(旧检出="对照：不是旧检出，同样的常量，干净的提交通过"):
            work, bare = self.make_world("-plain")
            self.route(work, bare, GITHUB_HTTPS)
            sha = self.branch_commit(work, "tidy", self.head(work), self.rows[10], "排期补一行")
            res = self.run_patched_gate(work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref("refs/heads/tidy", sha)))
            self.assertExit(res, 0, "不是旧检出，推干净的提交")

    def test_legacy_checkout_pushing_to_a_local_destination_passes(self):
        """保持：旧检出推往本地去处照旧放行（本地去处不出这台机器，在「旧检出只能推旧仓库」之前放行）。"""
        work, bare = self.make_world()
        base = self.head(work)
        dirty = self.dirty_commit(work)
        stdin = push_rows(("refs/heads/main", dirty, "refs/heads/main", base))
        for label, address in self.local_destinations(work, bare):
            with self.subTest(去处=label):
                res = self.run_patched_gate(work, "push", address, stdin=stdin, legacy_root=base)
                self.assertExit(res, 0, f"旧检出推往本地去处（{label}）")
                self.assertSilent(res)

    def test_push_to_the_legacy_repository_skips_the_email_check_only(self):
        """保持：推往旧仓库不查邮箱（提交的作者、提交人，打标签人也一样）；内容照扫。
        对照：同样邮箱的提交推往别的仓库，被邮箱那一条拦下。"""
        work, bare = self.legacy_world()
        self.git(work, "remote", "add", "old", LEGACY_ADDRESS)
        base = self.head(work)
        plain = self.branch_commit(work, "mail", base, self.rows[10], "排期补一行", email=PLAIN_EMAIL)
        with self.subTest(推往="旧仓库，提交的邮箱不是 noreply"):
            res = self.run_patched_gate(work, "push", LEGACY_ADDRESS, stdin=push_rows(new_ref("refs/heads/mail", plain)))
            self.assertExit(res, 0, "推往旧仓库不查邮箱")
        with self.subTest(推往="旧仓库，提交的邮箱是 noreply@<公司域名>"):
            company = self.branch_commit(work, "mail-2", base, self.rows[11], "排期再补一行", email=COMPANY_NOREPLY)
            res = self.run_patched_gate(work, "push", LEGACY_ADDRESS, stdin=push_rows(new_ref("refs/heads/mail-2", company)))
            self.assertExit(res, 0, "推往旧仓库不查邮箱")
        with self.subTest(推往="旧仓库，附注标签的打标签人邮箱不是 noreply"):
            tag = self.annotated(work, "release-1", base, self.rows[16], email=PLAIN_EMAIL)
            res = self.run_patched_gate(work, "push", LEGACY_ADDRESS, stdin=push_rows(new_ref("refs/tags/release-1", tag)))
            self.assertExit(res, 0, "推往旧仓库不查打标签人邮箱")
        with self.subTest(推往="旧仓库，新增行里带名单词"):
            dirty = self.dirty_commit(work)
            res = self.run_patched_gate(work, "push", LEGACY_ADDRESS,
                                        stdin=push_rows(("refs/heads/main", dirty, "refs/heads/main", base)))
            self.assertHit(res, line_hit(ROSTER, ROSTER_NEW_LINE), "推往旧仓库，内容照扫")
            self.assertSilent(res)
        with self.subTest(推往="对照：不是旧检出，推往别的仓库，提交的邮箱不是 noreply"):
            other, other_bare = self.make_world("-other")
            self.route(other, other_bare, GITHUB_HTTPS)
            sha = self.branch_commit(other, "mail", self.head(other), self.rows[10], "排期补一行", email=PLAIN_EMAIL)
            res = self.run_patched_gate(other, "push", GITHUB_HTTPS, stdin=push_rows(new_ref("refs/heads/mail", sha)))
            self.assertEmailBlocked(res, "推往别的仓库，提交的邮箱不是 noreply")

    def test_deleting_a_ref_is_not_scanned(self):
        """保持：删除引用不扫——只删引用的推送放行，不读目的地、不读名单。"""
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, GITHUB_HTTPS)
        self.route(work, self.tmp / "missing.git", "https://github.com/o/unreachable.git")
        stdin = push_rows(("(delete)", ZERO, "refs/heads/old", base))
        no_terms = self.env_with(terms=None)
        cases = (
            ("目的地读得到", GITHUB_HTTPS, self.env),
            ("目的地读不到", "https://github.com/o/unreachable.git", self.env),
            ("名单没放好", GITHUB_HTTPS, no_terms),
        )
        for label, address, env in cases:
            with self.subTest(情形=label):
                res = self.run_gate(work, "push", address, stdin=stdin, env=env)
                self.assertExit(res, 0, f"只删引用（{label}）")
                self.assertNotIn("待扫提交", res.stdout + res.stderr, "删除引用不该扫" + shown(res))

    def test_rules_only_runs_generic_rules_and_prints_the_note(self):
        """保持：`privacy.rulesOnly` 打开时只跑通用规则并打印注记——名单里的词不查，用户目录路径照拦。"""
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, GITHUB_HTTPS)
        self.git(work, "config", "privacy.rulesOnly", "true")
        no_terms = self.env_with(terms=None)
        listed = self.dirty_commit(work)
        with self.subTest(新增行="只带名单词"):
            res = self.run_gate(work, "push", GITHUB_HTTPS, env=no_terms,
                                stdin=push_rows(("refs/heads/main", listed, "refs/heads/main", base)))
            self.assertExit(res, 0, "privacy.rulesOnly 打开，名单里的词不查")
            self.assertIn("privacy.rulesOnly", res.stderr, "没打印只跑通用规则的注记" + shown(res))
        with self.subTest(新增行="带用户目录路径"):
            self.append(work, SCHEDULE, f"{self.rows[15]}，表格放在 {home_path('mossgate')}")
            generic = self.commit(work, "排期补一行")
            res = self.run_gate(work, "push", GITHUB_HTTPS, env=no_terms,
                                stdin=push_rows(("refs/heads/main", generic, "refs/heads/main", listed)))
            self.assertExit(res, 1, "privacy.rulesOnly 打开，通用规则照跑")
            self.assertRegex(res.stdout + res.stderr,
                             re.compile(rf"^path [0-9a-f]{{12}}/{re.escape(SCHEDULE)}:{SCHEDULE_NEW_LINE} 1$", re.MULTILINE),
                             "没有通用规则 path 的命中行" + shown(res))
            self.assertIn("privacy.rulesOnly", res.stderr, "没打印只跑通用规则的注记" + shown(res))
            self.assertSilent(res, "mossgate")

    def test_gate_changes_nothing(self):
        """不变式（保持）：只读，不改工作区、暂存区、引用和提交——拦下、放行、拒推都一样；目的地也不动。"""
        work, bare = self.make_world()
        base = self.head(work)
        self.route(work, bare, GITHUB_HTTPS, "git@[github.com]:o/r.git")
        clean = self.branch_commit(work, "tidy", base, self.rows[10], "排期补一行")
        tag = self.annotated(work, "release-1", clean, tagged(self.rows[16], PROJECT), email=PLAIN_EMAIL)
        tree = self.rev(work, "tidy^{tree}")
        self.git(work, "tag", "snapshot-1", tree)
        dirty = self.dirty_commit(work)
        # 工作区里留一处没暂存的改动和一个没跟踪的文件，暂存区里留一处已暂存的改动。
        self.append(work, SCHEDULE, self.rows[20])
        self.git(work, "add", SCHEDULE)
        self.append(work, "README.md", self.rows[21])
        self.write(work, "notes/todo.txt", self.rows[22:24])
        cases = (
            ("带名单词的提交", GITHUB_HTTPS, push_rows(("refs/heads/main", dirty, "refs/heads/main", base))),
            ("干净的提交", GITHUB_HTTPS, push_rows(new_ref("refs/heads/tidy", clean))),
            ("附注标签", "git@[github.com]:o/r.git", push_rows(new_ref("refs/tags/release-1", tag))),
            ("指向树对象的轻量标签", GITHUB_HTTPS, push_rows(new_ref("refs/tags/snapshot-1", tree))),
            ("带传输前缀的地址", TRANSPORT_PREFIXED[0], push_rows(new_ref("refs/heads/tidy", clean))),
            ("本地去处", str(bare), push_rows(new_ref("refs/heads/tidy", clean))),
        )
        before = self.snapshot(work)
        before_bare = self.git(bare, "for-each-ref", "--format=%(refname) %(objectname)").stdout
        for label, address, stdin in cases:
            with self.subTest(推送=label):
                self.run_gate(work, "push", address, stdin=stdin)
                self.assertEqual(self.snapshot(work), before, "闸改了工作区、暂存区、引用或提交")
                self.assertEqual(self.git(bare, "for-each-ref", "--format=%(refname) %(objectname)").stdout,
                                 before_bare, "闸动了目的地")


# ═══ #286：打标签人的姓名、引用名去掉层级前缀 ═══════════════════════════════════════

# 打标签人的姓名带名单里的账号词（邮箱照旧是放行的 noreply）。扫描核心读标准输入，命中行是 `account <位置> L1`。
DIRTY_NAME = f"{ACCOUNT.capitalize()} Quay"
CLEAN_NAME = "Gate Tester"
NAME_HIT = hit_row("account", r"\S+:\d+")
# 别的仓库的名字和组织：编的，运行时才和井号、数字拼成整串（本文件自己被扫时不命中）。
OTHER_REPO = "".join(("brindle", "wick"))
OTHER_ORG = "".join(("oskerry", "-labs"))
REF_HIT = re.compile(r"^project \S+ 1$", re.MULTILINE)


def other_ref(number, org=False):
    """别的仓库的单号写法：「名字#数字」，org=True 时是「组织/名字#数字」。"""
    name = f"{OTHER_ORG}/{OTHER_REPO}" if org else OTHER_REPO
    return "#".join((name, str(number)))


class TaggerNameTest(GateCase):
    """要做的事「修死角 1」、验收第 1 条：附注标签（含标签套标签）打标签人的姓名按说明的规矩扫，有命中拦，退出 1；
    推往旧仓库只跳过邮箱，姓名照扫。提交的作者名、提交人名按决定允许公开，不扫（保持）。"""

    def setUp(self):
        super().setUp()
        self.work, self.bare = self.make_world()
        self.base = self.head(self.work)
        self.route(self.work, self.bare, GITHUB_HTTPS)
        self.fresh = self.branch_commit(self.work, "tidy", self.base, self.rows[10], "排期补一行")

    def push_tag(self, name, sha):
        return self.run_gate(self.work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref(f"refs/tags/{name}", sha)))

    def named_commit(self, branch, line, name):
        """从 base 开一个分支提交一次：作者名和提交人名都是 name，邮箱是 noreply。返回提交号。"""
        env = {**self.env, "GIT_AUTHOR_NAME": name, "GIT_COMMITTER_NAME": name,
               "GIT_AUTHOR_EMAIL": NOREPLY, "GIT_COMMITTER_EMAIL": NOREPLY}
        self.git(self.work, "checkout", "-q", "-B", branch, self.base)
        self.append(self.work, SCHEDULE, line)
        self.git(self.work, "add", "-A", env=env)
        self.git(self.work, "commit", "-q", "-m", "排期再补一行", env=env)
        sha = self.head(self.work)
        self.git(self.work, "checkout", "-q", "main")
        return sha

    def test_tagger_name_is_scanned(self):
        cases = (
            ("指着目的地已有的提交", "release-1", self.base),
            ("指着一个干净的新提交", "release-2", self.fresh),
        )
        for label, name, target in cases:
            with self.subTest(标签=label):
                sha = self.annotated(self.work, name, target, self.rows[16], tagger=DIRTY_NAME)
                res = self.push_tag(name, sha)
                self.assertHit(res, NAME_HIT, f"打标签人姓名带名单词（{label}）")
                self.assertSilent(res, DIRTY_NAME)
        with self.subTest(标签="对照（保持）：姓名干净"):
            sha = self.annotated(self.work, "release-3", self.base, self.rows[17], tagger=CLEAN_NAME)
            self.assertExit(self.push_tag("release-3", sha), 0, "打标签人姓名干净、邮箱是 noreply")
        sha = self.named_commit("named", self.rows[11], DIRTY_NAME)
        with self.subTest(提交="保持：作者名、提交人名带名单词，推送不拦"):
            res = self.run_gate(self.work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref("refs/heads/named", sha)))
            self.assertExit(res, 0, "作者名、提交人名不扫")
        with self.subTest(提交="保持：作者名、提交人名带名单词，查一段提交也不拦"):
            res = self.run_gate(self.work, "commits", f"{self.base}..{sha}")
            self.assertExit(res, 0, "作者名、提交人名不扫")

    def test_nested_tags_are_checked_at_every_level(self):
        cases = (
            ("里层姓名带名单词", DIRTY_NAME, CLEAN_NAME),
            ("外层姓名带名单词", CLEAN_NAME, DIRTY_NAME),
        )
        for index, (label, inner_name, outer_name) in enumerate(cases, 1):
            with self.subTest(标签=label):
                inner = self.annotated(self.work, f"inner-{index}", self.base, self.rows[16], tagger=inner_name)
                outer = self.annotated(self.work, f"outer-{index}", inner, self.rows[17], tagger=outer_name)
                res = self.push_tag(f"outer-{index}", outer)
                self.assertHit(res, NAME_HIT, f"标签套标签，{label}")
                self.assertSilent(res, DIRTY_NAME)

    def test_push_to_the_legacy_repository_still_scans_the_tagger_name(self):
        """推往旧仓库只跳过邮箱那一条（test_push_to_the_legacy_repository_skips_the_email_check_only），姓名照扫。"""
        legacy = self.tmp / "legacy.git"
        shutil.copytree(self.bare, legacy)
        self.route(self.work, legacy, LEGACY_ADDRESS)
        self.git(self.work, "remote", "add", "old", LEGACY_ADDRESS)
        with self.subTest(推往="旧仓库，打标签人姓名带名单词"):
            sha = self.annotated(self.work, "release-1", self.base, self.rows[16], tagger=DIRTY_NAME)
            res = self.run_patched_gate(self.work, "push", LEGACY_ADDRESS,
                                        stdin=push_rows(new_ref("refs/tags/release-1", sha)))
            self.assertHit(res, NAME_HIT, "推往旧仓库，打标签人姓名照扫")
            self.assertSilent(res, DIRTY_NAME)
        with self.subTest(推往="对照（保持）：旧仓库，姓名干净、邮箱不是 noreply"):
            sha = self.annotated(self.work, "release-2", self.base, self.rows[17], email=PLAIN_EMAIL, tagger=CLEAN_NAME)
            res = self.run_patched_gate(self.work, "push", LEGACY_ADDRESS,
                                        stdin=push_rows(new_ref("refs/tags/release-2", sha)))
            self.assertExit(res, 0, "推往旧仓库不查打标签人邮箱")


class RefNameTest(GateCase):
    """要做的事「修死角 2」、验收第 2 条：推送的引用名去掉 refs/heads/、refs/tags/ 以后照通用规则扫，
    「名字#数字」「组织/名字#数字」拦；`privacy_gate.py commits` 查当前分支名也一样。"""

    def setUp(self):
        super().setUp()
        self.work, self.bare = self.make_world()
        self.base = self.head(self.work)
        self.route(self.work, self.bare, GITHUB_HTTPS)
        self.fresh = self.branch_commit(self.work, "tidy", self.base, self.rows[10], "排期补一行")

    def test_pushed_ref_names_are_scanned_without_the_ref_prefix(self):
        cases = (
            ("分支「名字#数字」", f"refs/heads/{other_ref(1)}", True),
            ("分支「组织/名字#数字」", f"refs/heads/{other_ref(1, org=True)}", True),
            ("标签「名字#数字」", f"refs/tags/{other_ref(2)}", True),
            ("对照（保持）：普通分支", "refs/heads/issue-286-tidy", False),
            ("对照（保持）：内置通用词的分支", "refs/heads/fix#3", False),
        )
        for label, remote, hit in cases:
            with self.subTest(引用=label):
                res = self.run_gate(self.work, "push", GITHUB_HTTPS, stdin=push_rows(new_ref(remote, self.fresh)))
                if hit:
                    self.assertHit(res, REF_HIT, f"推送的引用名是{label}")
                else:
                    self.assertExit(res, 0, f"推送的引用名是{label}")
                self.assertSilent(res, OTHER_REPO, OTHER_ORG)

    def test_commit_range_checks_the_current_branch_without_the_ref_prefix(self):
        for label, branch in (("名字#数字", other_ref(1)), ("组织/名字#数字", other_ref(1, org=True))):
            with self.subTest(当前分支=label):
                self.git(self.work, "checkout", "-q", "-B", branch, self.fresh)
                res = self.run_gate(self.work, "commits", f"{self.base}..HEAD")
                self.git(self.work, "checkout", "-q", "main")
                self.assertHit(res, REF_HIT, f"当前分支是「{label}」")
                self.assertSilent(res, OTHER_REPO, OTHER_ORG)


# ═══ 说明文字（要做的事 5） ═══════════════════════════════════════


class WordingTest(unittest.TestCase):
    def test_stale_statements_about_other_destinations_are_gone(self):
        """要做的事 5：`tools/privacy_gate.py` 顶部说明和 `.githooks/pre-push` 第 2 行注释里
        「目的地不是 GitHub 直接放行」的说法改成新规矩。"""
        with self.subTest(文件="tools/privacy_gate.py 顶部说明"):
            doc = ast.get_docstring(ast.parse(GATE.read_text(encoding="utf-8"))) or ""
            self.assertNotIn("不是 GitHub 直接放行", doc, "顶部说明还写着目的地不是 GitHub 直接放行")
            self.assertTrue("本地" in doc or "file://" in doc, "顶部说明没写推送时哪些去处不扫（认得出是本地的去处）")
        with self.subTest(文件=".githooks/pre-push 的注释"):
            comments = "\n".join(line for line in HOOK.read_text(encoding="utf-8").splitlines() if line.startswith("#"))
            self.assertNotIn("other destinations pass straight through", comments,
                             "注释还写着别的去处直接放行")
            self.assertTrue("local" in comments.lower() or "file://" in comments,
                            "注释没写推送时哪些去处不扫（local destinations）")

    def section_seven(self):
        text = TESTING_DOC.read_text(encoding="utf-8")
        match = re.search(r"^## 7\. .*?(?=^## 8\. )", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match, "docs/testing.md 里找不到第 7 节")
        return match[0].splitlines()

    def test_testing_doc_states_the_push_rule(self):
        """要做的事 5：`docs/testing.md` 第 7 节补一句推送时的规矩。"""
        rule = [line for line in self.section_seven() if "推送" in line and ("本地" in line or "file://" in line)]
        self.assertTrue(rule, "docs/testing.md 第 7 节没有一句讲推送时的规矩（只有认得出是本地的去处不扫）")

    def test_email_rule_is_stated_as_narrowed(self):
        """要做的事 7：文件头和 `docs/testing.md` 讲邮箱的那一句同步成新规矩——本地部分是 `noreply` 的只放行
        `noreply@github.com`，不再写成「本地部分是 noreply 才放行」。"""
        stale = re.compile(r"本地部分是 `?noreply`? 才放行")
        with self.subTest(文件="tools/privacy_gate.py 顶部说明"):
            doc = ast.get_docstring(ast.parse(GATE.read_text(encoding="utf-8"))) or ""
            self.assertIn(GITHUB_NOREPLY, doc, "顶部说明没写放行的是 noreply@github.com")
            self.assertNotRegex(doc, stale, "顶部说明还写着本地部分是 noreply 才放行")
        with self.subTest(文件="docs/testing.md 第 7 节讲邮箱的那一条"):
            rule = [line for line in self.section_seven() if line.startswith("- **邮箱**")]
            self.assertEqual(len(rule), 1, "docs/testing.md 第 7 节里找不到唯一的「邮箱」那一条")
            self.assertIn(GITHUB_NOREPLY, rule[0], "讲邮箱的那一条没写放行的是 noreply@github.com")
            self.assertNotRegex(rule[0], stale, "讲邮箱的那一条还写着本地部分是 noreply 才放行")


# ═══ 快检的对照表（同一规则的其他地方） ═══════════════════════════════════════

# 今天已经登记的项：只追加，不替换。
REGISTERED_ALIASES = {
    "tools/check_fast_runner.py": ["tests/test_check_fast.py"],
    "tools/get_gitleaks.py": ["tests/test_get_gitleaks.py"],
    "tools/secret_gate.py": ["tests/test_secret_gate.py"],
    ".githooks/pre-commit": ["tests/test_check_fast.py", "tests/test_secret_gate.py"],
    ".githooks/pre-push": ["tests/test_secret_gate.py"],
    "tools/perf_budget.json": ["tests/test_perf_budget.py"],
    "tools/ci-tested-tree.mjs": ["tests/test_ci_plan.py"],
    "common/beats.py": ["tests/test_liveness.py", "tests/test_health_api.py"],
    "jobs/liveness.py": ["tests/test_liveness.py"],
    "web/health.py": ["tests/test_health_api.py"],
}


def file_test_aliases():
    """tools/check_fast_runner.py 里 FILE_TEST_ALIASES 的字面值。只读源码，不导入（不在检出里留字节码）。"""
    tree = ast.parse(FAST_RUNNER.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "FILE_TEST_ALIASES" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("tools/check_fast_runner.py 里找不到 FILE_TEST_ALIASES")


class FastCheckTableTest(unittest.TestCase):
    def test_orcboard_is_mapped_to_its_guard_test(self):
        """同一规则的其他地方：对照表里加一行 `"orcboard": ["tests/test_orcboard_lead_guard.py"]`
        （`orcboard` 没有 `.py` 后缀，快检按文件名找不到它的测试）。"""
        self.assertEqual(file_test_aliases().get("orcboard"), ["tests/test_orcboard_lead_guard.py"])

    def test_registered_entries_are_kept(self):
        """同一规则的其他地方（保持）：对照表只追加，已登记的项不替换。"""
        table = file_test_aliases()
        for source, tests in REGISTERED_ALIASES.items():
            with self.subTest(文件=source):
                self.assertIn(source, table, "已登记的项被删了")
                self.assertEqual(table[source][:len(tests)], tests, "已登记的项被替换了（只许在后面追加）")


if __name__ == "__main__":
    unittest.main()
