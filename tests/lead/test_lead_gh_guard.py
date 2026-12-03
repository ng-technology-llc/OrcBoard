"""外发拦截在异常情况下不放行（#3）：`gh_guard.py` 的推送检查和入口。

经外壳的测试都真跑检出里的 `skills/lead/scripts/shim/git` 和 `gh_guard.py`，不读本机已安装的那份。
外壳找到的「真 git」是临时目录里的桩：`push` 只记下参数、以固定的退出码结束，从不联网；别的子命令
（读配置、读当前分支）交给本机真的 git，所以远端、`pushurl`、`insteadOf` 的改写都是 git 自己算出来的。

每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行今天就是通过的，是不许改坏的现有行为；
其余的行今天不通过，等实现。
"""

import ast
import io
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"
GUARD = SCRIPTS / "gh_guard.py"
FICTION = ROOT / "skills" / "lead" / "privacy-fiction" / "3.txt"

sys.path.insert(0, str(SCRIPTS))
import gh_guard  # noqa: E402

# 主动拒发的退出码（gh_guard.py 文件头：主动拒发一律退出 3）。写死在这里，实现改了常量也照这个数对。
REFUSED = 3
# 桩在 push 时的退出码：命令真被转发出去时，外壳的退出码就是它。
PUSH_EXIT = 23
# 桩 gh 的退出码。
GH_EXIT = 7
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

# 验收里列的地址，和 #2 是同一张表。
NETWORK_ADDRESSES = (
    "git@github.com:o/r.git",
    "git@[github.com]:o/r.git",
    "git@[github.com:22]:o/r.git",
    "ssh://git@[github.com]:22/o/r.git",
    "git@some-alias:o/r.git",
    "some-alias:o/r.git",
    "[github.com]:o/r.git",
    "https://example.invalid/o/r.git",
)
# 去掉传输前缀后取不出主机的写法：不算本地，拒发。
NO_HOST_ADDRESS = "ext::ssh git@github.com %S o/r.git"
# 验收地址表里「密码里带 @ 的 https 地址」那一行在报错和 subTest 里显示成这个，不显示拼出来的串。
AT_IN_PASSWORD_LABEL = "<https 地址，密码里带一个 @，主机是 github.com>"


def at_in_password_address():
    """（地址, 密码）：`协议://用户:密码@主机/路径`，密码含一个 @，主机是 github.com。
    分段拼出来，文件里没有完整的串：整串长得像邮箱，会被隐私扫描拦下。"""
    password = "@".join(("kiosk7", "dock9"))
    return "".join(("https://", "deploy-bot", ":", password, "@", "github.com", "/o/r.git")), password


def outside_any_shim(name):
    """PATH 上第一个不在技能外壳目录里的 <name>。外壳目录的上一层有 gh_guard.py（和 shim/git 认的是同一条）。"""
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory or os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py")):
            continue
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def path_without_shims():
    """当前 PATH 去掉各份技能副本的外壳目录：测试不经过本机已安装的那份。"""
    return [directory for directory in os.environ.get("PATH", "").split(os.pathsep)
            if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))]


def write_executable(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class ShimCase(unittest.TestCase):
    """临时目录里的桩和仓库；`push` 经检出里的外壳跑一次 `git … push …`。"""

    maxDiff = None

    def setUp(self):
        self.true_git = outside_any_shim("git")
        if self.true_git is None:
            self.fail("PATH 里没有 git，测试建不了仓库")
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-guard-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.push_log = self.tmp / "push.log"
        self.push_log.write_text("", encoding="utf-8")
        self.global_config = self.tmp / "gitconfig"
        self.global_config.write_text("[user]\n\tname = lead-test\n\temail = lead-test@example.invalid\n",
                                      encoding="utf-8")
        # 「真 git」的桩：push 只记账，别的子命令交给本机真的 git。
        write_executable(self.bin / "git", "\n".join([
            "#!/bin/sh",
            "skip=",
            "for arg do",
            '  if [ -n "$skip" ]; then skip=; continue; fi',
            "  case $arg in",
            "    -C | -c | --git-dir | --work-tree | --namespace | --config-env | --attr-source | --super-prefix"
            " | --shallow-file) skip=1 ;;",
            "    -*) ;;",
            "    push)",
            f'      {{ printf \'%s\\n\' "$#"; printf \'%s\\n\' "$@"; }} >> {shlex.quote(str(self.push_log))}',
            f"      exit {PUSH_EXIT} ;;",
            "    *) break ;;",
            "  esac",
            "done",
            f'exec {shlex.quote(self.true_git)} "$@"',
            "",
        ]))

    def child_env(self, privacy, shim=SHIM):
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith("LEAD_")}
        env["PATH"] = os.pathsep.join([str(shim), str(self.bin), *path_without_shims()])
        env["GIT_CONFIG_GLOBAL"] = str(self.global_config)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_TERMINAL_PROMPT"] = "0"
        if privacy is not None:
            env["LEAD_PRIVACY"] = privacy
        return env

    def git(self, repo, *args):
        """建仓库、写配置用：直接调本机真的 git，不经外壳。"""
        done = subprocess.run([self.true_git, *args], cwd=repo, env=self.child_env(None), capture_output=True,
                              text=True, timeout=TIMEOUT)
        if done.returncode != 0:
            self.fail(f"测试自己的 git {' '.join(args)} 失败：{done.stderr.strip()}")
        return done.stdout

    def make_repo(self, name, hooks="ok", config=()):
        """一个有一次提交的仓库。hooks：ok 设了 core.hooksPath 且 pre-push 可执行；none 没设；
        missing 设了但没有 pre-push；not-executable 有 pre-push 但不可执行。"""
        repo = self.tmp / name
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text("# storefront\n\n盘点差异表的导出脚本。\n", encoding="utf-8")
        (repo / "export.sh").write_text("#!/bin/sh\necho 导出完成\n", encoding="utf-8")
        self.git(repo, "add", "README.md", "export.sh")
        self.git(repo, "commit", "-q", "-m", "导出脚本的初版")
        if hooks != "none":
            (repo / ".githooks").mkdir()
            self.git(repo, "config", "core.hooksPath", ".githooks")
        if hooks in ("ok", "not-executable"):
            hook = repo / ".githooks" / "pre-push"
            write_executable(hook, "#!/bin/sh\n# 推送前的隐私检查\nexit 0\n")
            if hooks == "not-executable":
                hook.chmod(0o644)
        for key, value in config:
            self.git(repo, "config", "--add", key, value)
        return repo

    def other_hooks(self):
        """另一个钩子目录，里面的 pre-push 可执行但什么都不查：临时把 core.hooksPath 指到它，
        「要有可执行的 pre-push」那条是过得去的，拦得住的只有「不许临时改 core.hooksPath」。"""
        directory = self.tmp / "other-hooks"
        if not directory.is_dir():
            directory.mkdir()
            write_executable(directory / "pre-push", "#!/bin/sh\nexit 0\n")
        return str(directory)

    def forwarded(self):
        """桩记下的每一次 push 的完整参数。"""
        lines = self.push_log.read_text(encoding="utf-8").split("\n")
        calls = []
        index = 0
        while index < len(lines) and lines[index]:
            count = int(lines[index])
            calls.append(lines[index + 1:index + 1 + count])
            index += 1 + count
        return calls

    def push(self, repo, argv, privacy="required", before=(), extra_env=None):
        """经外壳跑 `git <before> push <argv>`，返回（进程结果, 桩记下的转发）。"""
        self.push_log.write_text("", encoding="utf-8")
        env = {**self.child_env(privacy), **(extra_env or {})}
        done = subprocess.run(["git", *before, "push", *argv], cwd=repo, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=TIMEOUT)
        return done, self.forwarded()

    def shown(self, value, hide):
        """报错里要显示的文字；临时目录和 hide 里的串（令牌、拼出来的地址）换成占位的说法。"""
        text = repr(value)
        for secret, label in {**(hide or {}), str(self.tmp): "<临时目录>"}.items():
            text = text.replace(secret, label)
        return text

    def assert_refused(self, done, forwarded, what, hide=None):
        if (done.returncode, forwarded) != (REFUSED, []):
            self.fail(
                f"{what}：应当拒发（退出 {REFUSED}，真的 git push 一次都不调）。实际退出 {done.returncode}，"
                f"转发了 {self.shown(forwarded, hide)}；stderr：{self.shown(done.stderr.strip(), hide)}")

    def assert_forwarded(self, done, forwarded, command, what, hide=None):
        if (done.returncode, forwarded) != (PUSH_EXIT, [list(command)]):
            self.fail(
                f"{what}：应当照原样转发（退出码是真命令的 {PUSH_EXIT}，参数一个不差）。实际退出 {done.returncode}，"
                f"转发了 {self.shown(forwarded, hide)}；stderr：{self.shown(done.stderr.strip(), hide)}")


class NoVerifyPushTest(ShimCase):
    def test_no_verify_push_is_judged_by_where_it_goes(self):
        """验收：`git push --no-verify <地址> HEAD` 经外壳，网络地址一律拒发，本地去处照原样转发，
        LEAD_PRIVACY 不是 required 时外壳照旧原样转发。"""
        guarded = self.make_repo("guarded", hooks="ok")
        bare = self.make_repo("bare", hooks="none")

        at_address, password = at_in_password_address()
        network = [(address, address) for address in NETWORK_ADDRESSES] + [(AT_IN_PASSWORD_LABEL, at_address)]
        hide = {at_address: AT_IN_PASSWORD_LABEL, password: "<密码>"}
        for label, address in network:
            with self.subTest(去处="网络地址", 地址=label):
                done, forwarded = self.push(guarded, ["--no-verify", address, "HEAD"])
                self.assert_refused(done, forwarded, f"带 --no-verify 推往 {label}", hide)
                if address == at_address:
                    self.assertNotIn(password, done.stdout + done.stderr, "拒发的提示里不许带地址里的密码")
                # 对照：同一个地址不带 --no-verify、钩子齐全时照常转发，所以上面拒的是 --no-verify，不是地址本身。
                done, forwarded = self.push(guarded, [address, "HEAD"])
                self.assert_forwarded(done, forwarded, ["push", address, "HEAD"],
                                      f"不带 --no-verify、钩子齐全时推往 {label}", hide)

        with self.subTest(去处="取不出主机的写法", 地址=NO_HOST_ADDRESS):
            done, forwarded = self.push(guarded, ["--no-verify", NO_HOST_ADDRESS, "HEAD"])
            self.assert_refused(done, forwarded, f"带 --no-verify 推往 {NO_HOST_ADDRESS}")

        local = {
            "绝对路径": str(self.tmp / "depot" / "o" / "r.git"),
            "./ 开头的相对路径": "./depot/r.git",
            "../ 开头的相对路径": "../depot/r.git",
            "~ 开头的路径": "~/depot/r.git",
            "斜杠之后带冒号的本地路径": "depot/2026:12/r.git",
            "file:// 地址": (self.tmp / "depot" / "o" / "r.git").as_uri(),
        }
        for label, address in local.items():
            # 保持：本地去处不按网络地址的规矩查，仓库里连推送钩子都没设也照样转发。
            with self.subTest(去处="本地（保持）", 写法=label):
                done, forwarded = self.push(bare, ["--no-verify", address, "HEAD"])
                self.assert_forwarded(done, forwarded, ["push", "--no-verify", address, "HEAD"],
                                      f"带 --no-verify 推往本地去处（{label}）")

        for privacy in (None, "off"):
            # 保持：没开拦截时外壳不判断，原样转给真的 git。
            with self.subTest(去处="没开拦截（保持）", LEAD_PRIVACY=privacy):
                address = "git@[github.com]:o/r.git"
                done, forwarded = self.push(bare, ["--no-verify", address, "HEAD"], privacy=privacy)
                self.assert_forwarded(done, forwarded, ["push", "--no-verify", address, "HEAD"],
                                      f"LEAD_PRIVACY={privacy!r} 时带 --no-verify 推往 {address}")

    def test_network_push_keeps_the_hook_rules_whatever_the_host(self):
        """要做的事 1 的后果：往 GitHub 以外的主机推也守同一套规矩——不许临时改 core.hooksPath，
        必须设了 core.hooksPath 且里面有可执行的 pre-push。"""
        ok = self.make_repo("ok", hooks="ok")
        none = self.make_repo("none", hooks="none")
        missing = self.make_repo("missing", hooks="missing")
        not_executable = self.make_repo("not-executable", hooks="not-executable")

        # 临时指过去的目录里有可执行的 pre-push：拒的原因只能是临时改了 core.hooksPath。
        with self.subTest(规矩="不许临时改 core.hooksPath", 写法="-c", 地址="git@some-alias:o/r.git"):
            done, forwarded = self.push(ok, ["git@some-alias:o/r.git", "HEAD"],
                                        before=["-c", f"core.hooksPath={self.other_hooks()}"])
            self.assert_refused(done, forwarded, "带 -c core.hooksPath=… 推往主机别名")

        with self.subTest(规矩="不许临时改 core.hooksPath", 写法="--config-env", 地址="https://example.invalid/o/r.git"):
            # 变量是设了的，git 读得到配置。
            done, forwarded = self.push(ok, ["https://example.invalid/o/r.git", "HEAD"],
                                        before=["--config-env=core.hooksPath=OTHER_HOOKS"],
                                        extra_env={"OTHER_HOOKS": self.other_hooks()})
            self.assert_refused(done, forwarded, "带 --config-env=core.hooksPath=… 推往别的主机")

        for address in ("https://example.invalid/o/r.git", "git@[github.com]:o/r.git", "some-alias:o/r.git"):
            with self.subTest(规矩="必须设了 core.hooksPath", 地址=address):
                done, forwarded = self.push(none, [address, "HEAD"])
                self.assert_refused(done, forwarded, f"仓库没设 core.hooksPath 时推往 {address}")

        with self.subTest(规矩="钩子目录里要有 pre-push", 地址="some-alias:o/r.git"):
            done, forwarded = self.push(missing, ["some-alias:o/r.git", "HEAD"])
            self.assert_refused(done, forwarded, "钩子目录里没有 pre-push 时推往主机别名")

        with self.subTest(规矩="pre-push 要可执行", 地址="git@some-alias:o/r.git"):
            done, forwarded = self.push(not_executable, ["git@some-alias:o/r.git", "HEAD"])
            self.assert_refused(done, forwarded, "pre-push 不可执行时推往主机别名")

        # 保持：规矩都守了就转发。
        with self.subTest(规矩="都守了就转发（保持）", 地址="git@some-alias:o/r.git"):
            done, forwarded = self.push(ok, ["git@some-alias:o/r.git", "HEAD"])
            self.assert_forwarded(done, forwarded, ["push", "git@some-alias:o/r.git", "HEAD"],
                                  "钩子齐全、不带 --no-verify 推往主机别名")

        # 保持：本地去处不按这套规矩查。
        with self.subTest(规矩="本地去处不查（保持）"):
            address = str(self.tmp / "depot" / "r.git")
            before = ["-c", "core.hooksPath=/dev/null"]
            done, forwarded = self.push(none, [address, "HEAD"], before=before)
            self.assert_forwarded(done, forwarded, [*before, "push", address, "HEAD"],
                                  "没设钩子、带 -c core.hooksPath=… 推往本地路径")

    def test_destination_is_resolved_the_way_git_does_before_it_is_judged(self):
        """真实数据：目的地可以是远端名，远端可以有 pushurl，地址还会被 insteadOf、pushInsteadOf 改写；
        不写目的地时推默认远端。判的是改写之后真正要推的地址。"""
        depot = str(self.tmp / "depot")
        repo = self.make_repo("remotes", hooks="ok", config=[
            ("remote.mirror.url", "git@some-alias:o/r.git"),
            ("remote.backup.url", f"{depot}/backup.git"),
            ("remote.backup.pushurl", "git@[github.com]:o/r.git"),
            ("remote.both.url", f"{depot}/both.git"),
            ("remote.both.url", "some-alias:o/both.git"),
            ("remote.shelf.url", f"{depot}/shelf.git"),
            ("url.git@some-alias:.pushInsteadOf", "/srv/depot/"),
            (f"url.{depot}/.insteadOf", "https://example.invalid/"),
        ])
        # 只有一个远端，是主机别名。
        single = self.make_repo("single", hooks="ok", config=[("remote.origin.url", "some-alias:o/r.git")])
        # 只有一个远端，在本机。
        plain = self.make_repo("plain", hooks="ok", config=[("remote.origin.url", f"{depot}/origin.git")])
        # origin 在本机，但 remote.pushDefault 指向主机别名。
        defaulted = self.make_repo("defaulted", hooks="ok", config=[
            ("remote.origin.url", f"{depot}/origin.git"),
            ("remote.mirror.url", "some-alias:o/r.git"),
            ("remote.pushDefault", "mirror"),
        ])

        refused = {
            "远端名，url 是主机别名": (repo, ["--no-verify", "mirror", "HEAD"]),
            "远端名，pushurl 是带方括号的主机": (repo, ["--no-verify", "backup", "HEAD"]),
            "远端有两个 url，一个本地一个网络": (repo, ["--no-verify", "both", "HEAD"]),
            "本地写法被 pushInsteadOf 改写成网络地址": (repo, ["--no-verify", "/srv/depot/o/r.git", "HEAD"]),
            "--repo= 给的是主机别名，默认远端在本机": (plain, ["--no-verify", "--repo=git@some-alias:o/r.git"]),
            "不写目的地，唯一的远端是主机别名": (single, ["--no-verify"]),
            "不写目的地，remote.pushDefault 指向主机别名": (defaulted, ["--no-verify"]),
        }
        for label, (where, argv) in refused.items():
            with self.subTest(目的地=label):
                done, forwarded = self.push(where, argv)
                self.assert_refused(done, forwarded, f"带 --no-verify 推往「{label}」")

        kept = {
            "远端名，url 是本地路径": (repo, ["--no-verify", "shelf", "HEAD"]),
            "网络写法被 insteadOf 改写成本地路径": (repo, ["--no-verify", "https://example.invalid/o/r.git", "HEAD"]),
            "不写目的地，唯一的远端在本机": (plain, ["--no-verify"]),
        }
        for label, (where, argv) in kept.items():
            # 保持：真正要推的地方在本机，照原样转发。
            with self.subTest(目的地=label + "（保持）"):
                done, forwarded = self.push(where, argv)
                self.assert_forwarded(done, forwarded, ["push", *argv], f"带 --no-verify 推往「{label}」")

    def test_refusals_say_network_address(self):
        """要做的事 1：三句提示和文件头的说明原来只说 github.com，改成说「网络地址」。"""
        address = "git@github.com:o/r.git"
        ok = self.make_repo("ok", hooks="ok")
        none = self.make_repo("none", hooks="none")
        cases = {
            "带 --no-verify": (ok, ["--no-verify", address, "HEAD"], []),
            "临时改 core.hooksPath": (ok, [address, "HEAD"], ["-c", f"core.hooksPath={self.other_hooks()}"]),
            "没有可执行的 pre-push": (none, [address, "HEAD"], []),
        }
        for label, (repo, argv, before) in cases.items():
            with self.subTest(提示=label):
                done, forwarded = self.push(repo, argv, before=before)
                self.assert_refused(done, forwarded, label)
                self.assertIn("网络地址", done.stderr, f"「{label}」的提示里要说「网络地址」")
        with self.subTest(提示="文件头的说明"):
            described = ast.get_docstring(ast.parse(GUARD.read_text(encoding="utf-8"))) or ""
            self.assertIn("网络地址", described, "gh_guard.py 文件头讲 git-push 的那句要说「网络地址」")

    def test_refusal_never_prints_the_address_or_its_token(self):
        """不变式：任何输出都不带地址里的令牌，也不带参数。"""
        token = "tok" + secrets.token_hex(12)  # 运行时拼出来，文件里没有整串
        repo = self.make_repo("guarded", hooks="ok")
        addresses = (
            f"https://deploy-bot:{token}@git.example.invalid/acme/storefront.git",
            f"deploy-bot.{token}@[git.example.invalid]:acme/storefront.git",
        )
        for address in addresses:
            with self.subTest(地址=address.replace(token, "<令牌>")):
                done, forwarded = self.push(repo, ["--no-verify", address, "HEAD"])
                self.assert_refused(done, forwarded, "带 --no-verify 推往带令牌的地址", {token: "<令牌>"})
                printed = done.stdout + done.stderr
                for secret in (token, "deploy-bot", "git.example.invalid", "acme/storefront"):
                    self.assertNotIn(secret, printed, "拒发的提示里不许带地址的任何一段")


class CheckPhaseExitTest(ShimCase):
    def run_main(self, argv):
        """在进程里调 gh_guard.main，返回（返回值, 打印的文字, os.execv 的桩）。main 没有返回时判失败。"""
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        code = stopped = None
        try:
            with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), \
                    mock.patch.object(gh_guard.os, "execv") as execv:
                code = gh_guard.main(argv)
                out.flush()
                err.flush()
        except BaseException as error:  # 现在 SystemExit、KeyboardInterrupt 直接穿出 main
            stopped = error
        if stopped is not None:
            self.fail(f"main 没有返回：{type(stopped).__name__}（code={getattr(stopped, 'code', None)!r}）穿出去了，"
                      f"进程会照它的退出码结束。应当接住，返回拒发的退出码 {REFUSED}")
        printed = (out.buffer.getvalue() + err.buffer.getvalue()).decode("utf-8", "replace")
        return code, printed, execv

    def test_check_phase_that_ends_abnormally_is_a_refusal(self):
        """验收：检查阶段抛 SystemExit(0)（打桩），main 返回拒发的退出码，真实命令没有被调用。
        要做的事 3：检查阶段任何非正常结束都按没有放行处理。"""
        sentences = FICTION.read_text(encoding="utf-8").split("\n")
        real_git = str(self.bin / "git")
        real_gh = str(self.bin / "gh")
        push = ["git-push", real_git, "0", "push", "--no-verify", "git@some-alias:o/r.git", "HEAD"]
        comment = ["gh", real_gh, "issue", "comment", "12", "--body", sentences[0]]
        cases = {
            "推送检查里 sys.exit(0)": ("check_push", push, SystemExit(0)),
            "gh 检查里 sys.exit(0)": ("check_gh", comment, SystemExit(0)),
            "推送检查里 sys.exit()": ("check_push", push, SystemExit()),
            "gh 检查里 sys.exit(一段文字)": ("check_gh", comment, SystemExit(sentences[1])),
            "gh 检查被打断": ("check_gh", comment, KeyboardInterrupt()),
        }
        for label, (check, argv, ending) in cases.items():
            with self.subTest(检查阶段=label):
                with mock.patch.object(gh_guard, check, side_effect=ending):
                    code, printed, execv = self.run_main(argv)
                self.assertEqual(code, REFUSED, f"{label}：main 要返回拒发的退出码")
                execv.assert_not_called()
                for sentence in sentences[:2]:
                    self.assertNotIn(sentence, printed, f"{label}：输出里不许带要发的文字")

    def test_exit_zero_inside_the_check_never_reaches_the_caller_as_success(self):
        """要解决的问题 3，整条真路径：检查阶段有代码调了 sys.exit(0) 时，外壳不能以 0 退出。
        拷一份 gh_guard.py 和外壳到临时目录，旁边放一个一碰就 sys.exit(0) 的 privacy_scan.py。"""
        sentences = FICTION.read_text(encoding="utf-8").split("\n")
        scripts = self.tmp / "copy" / "scripts"
        (scripts / "shim").mkdir(parents=True)
        shutil.copy2(GUARD, scripts / "gh_guard.py")
        for name in ("gh", "git"):
            shutil.copy2(SHIM / name, scripts / "shim" / name)
        (scripts / "privacy_scan.py").write_text(
            "import sys\n\n\ndef __getattr__(name):\n    sys.exit(0)\n", encoding="utf-8")
        gh_log = self.tmp / "gh.log"
        gh_log.write_text("", encoding="utf-8")
        write_executable(self.bin / "gh", "\n".join([
            "#!/bin/sh",
            f'{{ printf \'%s\\n\' "$#"; printf \'%s\\n\' "$@"; }} >> {shlex.quote(str(gh_log))}',
            "echo https://example.invalid/acme/storefront/issues/12",
            f"exit {GH_EXIT}",
            "",
        ]))

        def gh(*argv):
            gh_log.write_text("", encoding="utf-8")
            done = subprocess.run(["gh", *argv], cwd=self.tmp, env=self.child_env("required", scripts / "shim"),
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=TIMEOUT)
            return done, [line for line in gh_log.read_text(encoding="utf-8").split("\n") if line]

        with self.subTest(命令="gh issue comment，扫描时 sys.exit(0)"):
            done, called = gh("issue", "comment", "12", "--body", sentences[0])
            self.assertEqual(
                (done.returncode, called), (REFUSED, []),
                f"检查阶段调了 sys.exit(0)：文字没有发出，外壳却以 {done.returncode} 退出，调用方会当成发成功了。"
                f"应当退出 {REFUSED}，真的 gh 不调（实际调用 {called}）")
            self.assertNotIn(sentences[0], done.stdout + done.stderr, "输出里不许带要发的文字")

        # 保持：检查通过并且真的转发出去，退出码才是被转发命令的。
        with self.subTest(命令="gh issue view，检查通过（保持）"):
            done, called = gh("issue", "view", "12")
            self.assertEqual((done.returncode, called), (GH_EXIT, ["3", "issue", "view", "12"]),
                             f"只读命令照原样转发，退出码是真命令的 {GH_EXIT}；stderr：{done.stderr.strip()!r}")


if __name__ == "__main__":
    unittest.main()
