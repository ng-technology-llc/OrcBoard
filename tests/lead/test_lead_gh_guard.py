"""外发拦截在异常情况下不放行（#3）：`gh_guard.py` 的推送检查和入口。

经外壳的测试都真跑检出里的 `skills/lead/scripts/shim/git` 和 `gh_guard.py`，不读本机已安装的那份。
外壳找到的「真 git」是临时目录里的桩：`push` 只记下参数、以固定的退出码结束，从不联网；别的子命令
（读配置、读当前分支）交给本机真的 git，所以远端、`pushurl`、`insteadOf` 的改写都是 git 自己算出来的。

每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行今天就是通过的，是不许改坏的现有行为；
其余的行今天不通过，等实现。

文件后半（`SecretScanCase` 起）是发文字之前也查密钥（#15）的用例，写法见那一段开头的说明。

再往后（`RulesCopyTest` 起）是密钥检查认上仓库补的规则（#48）的用例：规则改从脚本旁边的那份拷贝读，
`run_gitleaks_stdin` 成了公开函数。样本取自根下 `tests/test_secret_rules_parity.py` 的样本表，不另抄一份。
#15 那一段里有几条的期望跟着改了，改在哪、为什么，写在各自的说明里。
"""

import ast
import io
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
from typing import NamedTuple
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"
GUARD = SCRIPTS / "gh_guard.py"
FICTION = ROOT / "skills" / "lead" / "privacy-fiction" / "3.txt"

sys.path.insert(0, str(SCRIPTS))
import gh_guard  # noqa: E402
import privacy_scan  # noqa: E402

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# 样本表（#48）：只取 table_rows，不把那边的用例带进这个模块。
from tests import test_secret_rules_parity as parity  # noqa: E402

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


# ══════════════════════════════════════════════════════════════════════════════════════════════
# 发工单和评论之前也查密钥（#15）
#
# 被测的是检出里的 gh_guard.py，照外壳 shim/gh 最后一行的写法当子进程跑：`python3 gh_guard.py gh <真 gh> <参数…>`。
# 「真 gh」是临时目录里的替身：记下收到的参数、标准输入和自己的进程号，以固定的退出码结束，从不联网。
# 子进程的环境从头搭：HOME、缓存目录、临时目录都在测试自己的临时目录里，隐私名单是编出来的（PRIVACY_TERMS），
# 不带调用者的 HERDR_*、LEAD_*、GITLEAKS_*。gitleaks 只靠 ORCBOARD_GITLEAKS 或临时缓存目录给。
#
# 分两类，规矩照 tests/test_secret_gate.py：
# - 用真 gitleaks 的（类名以 RealGitleaks 开头）：可执行文件由环境变量 ORCBOARD_GITLEAKS 给。本机没设时跳过并打印原因；
#   在 CI 上（GITHUB_ACTIONS=true）没设或指向的文件不能执行时失败，不跳过。
# - 用替身 gitleaks 的：找不到工具、版本不对、工具出错、起几次、在哪个目录里跑、带什么参数。本机照常跑。
#
# 假密钥都在运行时拼出来，本文件的文本里没有整串；用之前先直接跑一次真 gitleaks 核对它认得出（「夹具不对」就是这一步
# 没过）。报错里出现的假密钥、临时目录一律打成占位。标着「保持」的行今天就是通过的；其余的行今天不通过，等实现。
# ══════════════════════════════════════════════════════════════════════════════════════════════

GET_GITLEAKS = ROOT / "tools" / "get_gitleaks.py"
SECRET_GATE = ROOT / "tools" / "secret_gate.py"
RELAY = SCRIPTS / "relay.py"

INSTALL_HINT = "python3 tools/get_gitleaks.py"
SECRET_HEADER = "密钥扫描拦下"
PRIVACY_HEADER = "隐私扫描拦下"
# gitleaks 默认规则里认「键和值在一起」的那条，评审回执的那一行也是被它认成密钥的。
GENERIC_RULE = "generic-api-key"
# gitleaks 默认规则里认私钥块的那条：从块的头一行到尾一行整段对上才算，报在头一行。
PRIVATE_KEY_RULE = "private-key"
# 这一次要发的全部文字最多这么多字节（按 UTF-8）：固定版本的 gitleaks 一块最多读这么多，不超过的整份一块查；
# 超过的直接拒发，叫人拆开发。
TEXT_LIMIT = 100_000
# 真 gitleaks 自己的输出里才有的字样：拒发的提示里一个都不许有（不原样转出它的输出）。
GITLEAKS_OWN_WORDS = ("RuleID", "StartLine", "Fingerprint", "REDACTED", "leaks found")
# 测试自己直接跑真 gitleaks 核对夹具时用的「有命中」退出码，和它自己出错时的 1、126 分开。
RAW_LEAKS_EXIT = 10
DEFAULT_RULES = "[extend]\nuseDefault = true\n"
# 规则唯一的源头是仓库根的 .gitleaks.toml；领队工具带一份逐字节相同的拷贝，放在脚本旁边（#48）。
REPO_RULES_FILE = ROOT / ".gitleaks.toml"
RULES_COPY = SCRIPTS / "gitleaks.toml"
PRIVACY_SCAN = SCRIPTS / "privacy_scan.py"
# 仓库补的 17 条里认「名字=值」的那条：评审回执那一行、没有厂商前缀的键和值，用仓库的规则查时报的是它。
ASSIGNED_RULE = "orcboard-assigned-secret"
# 外发拦截自己出错时提示里的字样：主动拒发的提示里不许有。
OWN_FAULT = "自己出错"
# 一份什么都不拦的规则：只有一条永远对不上的。
NOTHING_RULES = ('title = "nothing"\n\n[[rules]]\nid = "never"\ndescription = "never matches"\n'
                 "regex = '''zzz-never-[0-9]{90}-matches'''\n")
# 替身 gh 往标准输出写的一行：放行时调用方原样看到它。
GH_SAYS = "https://example.invalid/acme/storefront/issues/12"

# 编出来的隐私名单，经 PRIVACY_TERMS 给被测程序；PRIVACY_ACCOUNT 写进文字就是一处隐私命中。
PRIVACY_ACCOUNT = "quillmarsh"
PRIVACY_LIST = json.dumps({"account": [{"term": PRIVACY_ACCOUNT}], "project": [{"term": "tidewater-ledger"}],
                           "machine": [{"term": "brasslantern"}]})

MUTATION = ("mutation($id: ID!, $body: String!) { addComment(input: {subjectId: $id, body: $body}) "
            "{ clientMutationId } }")
NODE_ID = "I_kwDOexample12345"
# 没有厂商前缀的密钥靠键名认：这个键名不在 gh_guard.KNOWN_KEYS 里，报命中时不许照原样打印。
FIELD = "deploy_api_key"
DISPATCHES = "repos/acme/storefront/dispatches"

ALNUM = string.ascii_letters + string.digits
BASE64 = ALNUM + "+/"


def random_text(length, alphabet=ALNUM):
    return "".join(secrets.choice(alphabet) for _ in range(length))


# 假令牌的样式：名字 →（怎么拼, gitleaks 默认规则里认它的那条）。前缀都分两段写，文件里没有整串。
FAKE_TOKENS = {
    "github": (lambda: "gh" + "p_" + random_text(36), "github-pat"),
    "gitlab": (lambda: "gl" + "pat-" + random_text(20), "gitlab-pat"),
}

# 一段发布记录，每行一句。
NOTE_ROWS = (
    "发布记录（预发环境）",
    "盘点差异表的导出脚本换成了新版，周五下班前发给仓库的同事。",
    "退货单导出的列顺序先按旧表来，下周再统一调整。",
    "镜像推到了 registry.example.invalid/storefront:1.42.0，回滚点是 1.41.3。",
    "值班表没有变化。",
)
NOTE_TITLE = "发布 1.42.0 的记录"


def note(leak=None, at=3):
    """发布记录的全文；leak 非空时插成第 at 行。"""
    rows = list(NOTE_ROWS)
    if leak is not None:
        rows.insert(at - 1, leak)
    return "\n".join(rows) + "\n"


def leak_line(token):
    """从日志里贴出来的一行，里面带着一串假令牌。"""
    return f"第三步登录仓库时用的是 {token}，日志里原样打了出来。"


def leak_title(token):
    return f"发布失败：登录用的 {token} 过期了"


def receipt(token_line, leak=None, at=None):
    """一条评审通过的回执，规定要写的那一行是 token_line；leak 非空时插成第 at 行。"""
    rows = [
        f"REVIEW PASS {secrets.token_hex(20)}",
        "",
        "验收命令和结果：",
        "- python3 -m unittest tests.lead.test_lead_gh_guard：OK",
        "- 逐条对照：验收 22 条全部通过",
        "",
        token_line,
        "",
        "不挡合并：无。",
    ]
    if leak is not None:
        rows.insert(at - 1, leak)
    return "\n".join(rows) + "\n"


def ledger(size, first=1):
    """一行一条的盘点流水，中间没有空行，按 UTF-8 正好 size 个字节（每行末尾的换行算在内）；最后一行用分隔线凑满。
    批号从 first 数起。"""
    rows, left, number = [], size, first
    while True:
        row = f"第 {number} 批：{NOTE_ROWS[1 + number % 4]}\n"
        if left - len(row.encode("utf-8")) < 2:
            return "".join(rows) + "-" * (left - 1) + "\n"
        rows.append(row)
        left -= len(row.encode("utf-8"))
        number += 1


def fake_key_block(kind):
    """一段假私钥块的各行：头一行、格式规定的那行空行、六行随机的 base64、尾一行；里面没有真的密钥。
    pgp 是 PGP 的私钥块，空行紧跟头一行；pem 是带口令的旧式 PEM 私钥，头一行后面先有两行说明再空一行。
    块名和两头的短横分开写，文件里没有整行。"""
    dashes = "-" * 5
    if kind == "pgp":
        name, notes, checksum = "PGP " + "PRIVATE KEY" + " BLOCK", [], ["=" + random_text(4, BASE64)]
    else:
        name, checksum = "RSA " + "PRIVATE KEY", []
        notes = ["Proc-Type: 4,ENCRYPTED", "DEK-Info: AES-256-CBC," + secrets.token_hex(16).upper()]
    return [f"{dashes}BEGIN {name}{dashes}", *notes, "", *(random_text(64, BASE64) for _ in range(6)), *checksum,
            f"{dashes}END {name}{dashes}"]


def line_of(text, row):
    """row 是 text 的第几行（从 1 数，按 \\n 分）。"""
    return text.split("\n").index(row) + 1


def module_constants(path):
    """文件里模块层的字符串常量：名字 → 值。`名字 = "…"` 和 `名字 = re.compile("…")` 两种写法都认。"""
    found = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if isinstance(value, ast.Call) and value.args:
            value = value.args[0]
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    found[target.id] = value.value
    return found


def option_of(argv, *names):
    """命令行里某个选项的值：`-c 值`、`--config 值`、`--config=值` 三种写法都认；没给返回 None。"""
    for index, arg in enumerate(argv):
        for name in names:
            if arg == name and index + 1 < len(argv):
                return argv[index + 1]
            if name.startswith("--") and arg.startswith(name + "="):
                return arg[len(name) + 1:]
    return None


def hit_lines(printed):
    """拒发的提示里报命中的那几行：每处命中一行，行里有「第 N 行」。"""
    return [row for row in printed.splitlines() if re.search(r"第\s*\d+\s*行", row)]


def has_hit(printed, rule, where, line):
    """有没有一行同时写着规则名、来自哪里、第几行。"""
    where_re = rf"(?<![\w-]){re.escape(where)}(?![\w-])"
    return any(rule in row and re.search(where_re, row) and re.search(rf"第\s*{line}\s*行", row)
               for row in hit_lines(printed))


_skip_noted = []


def real_gitleaks(test):
    """真 gitleaks 的路径。本机没设 ORCBOARD_GITLEAKS 时跳过并打印原因；CI 上没设或不能执行时判失败。"""
    path = os.environ.get("ORCBOARD_GITLEAKS", "")
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    reason = "没设 ORCBOARD_GITLEAKS" if not path else "ORCBOARD_GITLEAKS 指向的文件不存在或不能执行"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        test.fail(f"CI 上用真 gitleaks 的测试必须跑，不能跳过：{reason}。ci.yml 的 lead-slow 任务要在跑领队测试之前跑 "
                  f"{INSTALL_HINT}，把它打印的路径以 ORCBOARD_GITLEAKS=<路径> 写进 $GITHUB_ENV")
    hint = (f"{reason}，跳过用真 gitleaks 的测试（用替身的照常跑）；要在本机跑，先 {INSTALL_HINT}，"
            "再把它打印的路径设进 ORCBOARD_GITLEAKS")
    if not _skip_noted:
        _skip_noted.append(True)
        print(f"\ntest_lead_gh_guard: {hint}", file=sys.stderr)
    test.skipTest(hint)


def repo_rules():
    """仓库的规则（.gitleaks.toml）的全文。"""
    return REPO_RULES_FILE.read_text(encoding="utf-8")


def rules_copy(test):
    """领队工具带的那份规则拷贝的字节（#48 要做的事 1）；还没有这份文件时判失败。"""
    if not RULES_COPY.is_file():
        test.fail("还没有 skills/lead/scripts/gitleaks.toml：领队工具要带一份和仓库的 .gitleaks.toml 逐字节相同的"
                  "规则拷贝，放在 gh_guard.py 旁边")
    return RULES_COPY.read_bytes()


def public_scan(test):
    """gh_guard.run_gitleaks_stdin（#48 要做的事 3）；还没有这个公开函数时判失败。"""
    function = getattr(gh_guard, "run_gitleaks_stdin", None)
    if not callable(function):
        test.fail("gh_guard.py 里还没有公开函数 run_gitleaks_stdin(binary, payload, rules)："
                  "tools/secret_gate.py 以后也要载入它，传入仓库的规则文字")
    return function


def privacy_classes(text):
    """隐私扫描在这段文字里报出的类别，用的是给被测程序的同一份编出来的名单；空表就是放得过去。
    发文字的检查先跑隐私扫描，被它拦下的文字轮不到密钥扫描。"""
    with mock.patch.dict(os.environ, {privacy_scan.TERMS_ENV: PRIVACY_LIST}):
        scanner = privacy_scan.Scanner(privacy_scan.CLASSES, privacy_scan.load_terms(), None)
    report = privacy_scan.Report(scanner)
    report.add_text(text, "--body-file")
    return sorted({row[0] for row in report.rows})


def new_class_rows():
    """样本表里默认规则不认、仓库的规则补上的 17 行（tests/test_secret_rules_parity.py）。"""
    return parity.table_rows(aligned=True, default=False)


def raw_gitleaks(binary, text, cwd=None, explicit_config=True, flags=("--ignore-gitleaks-allow",), env=None,
                 whole=False, rules=DEFAULT_RULES):
    """测试自己直接跑一次真 gitleaks 的 stdin 用法，返回 [(规则名, 第几行)]。只用来核对夹具，被测程序不经过这里。
    cwd 不给时在新建的空目录里跑，忽略文件也指向它；explicit_config=False 时不传 -c，让它自己去找规则。
    whole=True 时标准输入接一个普通文件：它一次读满一块，不超过 TEXT_LIMIT 的文字整份一起查，结果不随机器快慢变。
    默认经管道给：超过 4096 字节的文字它头一次读到多少要看两个进程谁快，这样的文字核对夹具时用 whole=True。
    rules 是 -c 传进去的规则文字，默认只有「用默认规则」一条。"""
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    with tempfile.TemporaryDirectory(prefix="lead-guard-raw-") as scratch:
        argv = [str(binary), "stdin", "--no-banner", "--no-color", "--redact", "--exit-code", str(RAW_LEAKS_EXIT),
                "-f", "json", "-r", "-", *flags]
        if explicit_config:
            rules_file = Path(scratch) / "rules.toml"
            rules_file.write_text(rules, encoding="utf-8")
            argv += ["-c", str(rules_file)]
        if cwd is None:
            argv += ["-i", scratch]
        how = {"cwd": cwd or scratch, "capture_output": True, "timeout": TIMEOUT,
               "env": {"PATH": os.environ.get("PATH", os.defpath), "HOME": scratch, **(env or {})}}
        if whole:
            with tempfile.TemporaryFile(dir=scratch) as feed:
                feed.write(data)
                feed.seek(0)
                done = subprocess.run(argv, stdin=feed, **how)
        else:
            done = subprocess.run(argv, input=data, **how)
    if done.returncode not in (0, RAW_LEAKS_EXIT):
        raise AssertionError(f"夹具不对：核对夹具用的真 gitleaks 自己出错了（退出 {done.returncode}）")
    found = json.loads(done.stdout.decode("utf-8") or "null") or []
    return sorted((item["RuleID"], item["StartLine"]) for item in found)


# 替身 gh：记下参数、标准输入（都按字节）和自己的进程号，写一行输出，以固定的退出码结束。
GH_STUB = r'''#!@PYTHON@
import json, os, sys

CONFIG = json.loads(@CONFIG@)
data = sys.stdin.buffer.read()
with open(CONFIG["log"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": [os.fsencode(arg).hex() for arg in sys.argv[1:]], "stdin": data.hex(),
                             "pid": os.getpid()}) + "\n")
sys.stdout.write(CONFIG["says"] + "\n")
sys.exit(CONFIG["exit"])
'''

# 替身 gitleaks。每次被起都往记录文件里写一行：问版本记 version；扫描记 scan，连同参数、当时所在的目录和目录里
# 有什么、-c 指的规则文件的内容（按字节）、环境里名字以 GITLEAKS_ 开头的变量、标准输入。CONFIG 里：
#   real          真 gitleaks 的路径；给了就把这次调用原样交给它（参数、标准输入、输出、退出码都是它的）
#   version       问版本时答什么；version_exit 是问版本时的退出码（默认 0）
#   vanish        答完版本就把自己删掉：核对过版本以后、真要扫的时候起不来
#   exit          扫描时怎么结束：0（默认）交一份空报告后退出 0；整数就以它退出；"other" 以一个既不是 0 也不是
#                 「有命中」的码退出；"leaks" 以「有命中」的码退出但不交报告；"signal" 被信号杀掉
#   stderr        扫描时往标准错误写的日志
#   find          一个记号：标准输入里带这个记号的每一行各报一处命中（规则名是 rule，行号照它读到的标准输入从 1
#                 数），交一份报告、以「有命中」的码退出；一行都没有就照 exit 结束
GITLEAKS_STUB = r'''#!@PYTHON@
import json, os, signal, subprocess, sys

CONFIG = json.loads(@CONFIG@)
ARGV = sys.argv[1:]


def log(entry):
    with open(CONFIG["log"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def option(*names):
    for index, arg in enumerate(ARGV):
        for name in names:
            if arg == name and index + 1 < len(ARGV):
                return ARGV[index + 1]
            if name.startswith("--") and arg.startswith(name + "="):
                return arg[len(name) + 1:]
    return None


if ARGV[:1] == ["version"] or "--version" in ARGV:
    log({"kind": "version"})
    if CONFIG.get("real"):
        sys.exit(subprocess.run([CONFIG["real"], *ARGV]).returncode)
    sys.stdout.write(CONFIG["version"] + "\n")
    sys.stdout.flush()
    if CONFIG.get("vanish"):
        os.unlink(os.path.abspath(sys.argv[0]))
    sys.exit(CONFIG.get("version_exit", 0))

data = sys.stdin.buffer.read()
rules = option("-c", "--config")
try:
    with open(rules, "rb") as handle:
        rules_hex = handle.read().hex()
except (OSError, TypeError):
    rules_hex = None
log({"kind": "scan", "argv": ARGV, "cwd": os.getcwd(), "listing": sorted(os.listdir(".")), "rules": rules_hex,
     "env": sorted(name for name in os.environ if name.startswith("GITLEAKS_")), "stdin": data.hex()})
if CONFIG.get("real"):
    sys.exit(subprocess.run([CONFIG["real"], *ARGV], input=data).returncode)
if CONFIG.get("stderr"):
    sys.stderr.write(CONFIG["stderr"] + "\n")
leaks = option("--exit-code")
found = [{"RuleID": CONFIG.get("rule", "stub-rule"), "StartLine": number, "EndLine": number, "Secret": "REDACTED",
          "Match": "REDACTED", "File": ""}
         for number, row in enumerate(data.split(b"\n"), 1) if CONFIG.get("find") and CONFIG["find"].encode() in row]
if found:
    report = option("-r", "--report-path")
    if report == "-":
        sys.stdout.write(json.dumps(found) + "\n")
    elif report:
        with open(report, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(found) + "\n")
    sys.exit(int(leaks) if leaks is not None else 1)
how = CONFIG.get("exit", 0)
if how == "signal":
    os.kill(os.getpid(), signal.SIGKILL)
if how == "leaks":
    sys.exit(int(leaks) if leaks is not None else 1)
if how == "other":
    sys.exit(next(code for code in (1, 2, 4) if str(code) != leaks))
if how == 0:
    report = option("-r", "--report-path")
    if report == "-":
        sys.stdout.write("[]\n")
    elif report:
        with open(report, "w", encoding="utf-8") as handle:
            handle.write("[]\n")
sys.exit(how)
'''
# 真 gitleaks 扫完没有命中时的日志（8.30.1 实测的样子）。
CLEAN_LOG = "12:37PM INF scanned ~94 bytes (94 bytes) in 66.9ms\n12:37PM INF no leaks found"
# 真 gitleaks 把送来的文字整份当成二进制文件跳过时的日志（8.30.1 实测的样子）：同样退出 0、报告是空表、没有 ERR。
SKIPPED_LOG = "12:37PM INF scanned ~0 bytes (0) in 64.9ms\n12:37PM INF no leaks found"

# 在子进程里调 gh_guard.main，记下隐私扫描收到的每一段文字（privacy_scan.Scanner.find 被叫一次就是一段），
# 写进 sys.argv[2] 指的文件。放行那一步换成空操作，不真的换成别的程序。
SEGMENT_DRIVER = r'''
import json, sys

sys.path.insert(0, sys.argv[1])
import gh_guard, privacy_scan

seen = []
find = privacy_scan.Scanner.find


def recording(self, text, *args, **kwargs):
    seen.append(text)
    return find(self, text, *args, **kwargs)


privacy_scan.Scanner.find = recording
gh_guard.forward = lambda *args, **kwargs: None
gh_guard.main(sys.argv[3:])
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump(seen, handle)
'''


def write_stub(path, template, **config):
    write_executable(path, template.replace("@PYTHON@", sys.executable).replace("@CONFIG@", repr(json.dumps(config))))


def calls_in(log, kind=None):
    """替身 gitleaks 记下的调用；kind 是 version 或 scan，不给就是全部。"""
    if not log.is_file():
        return []
    entries = [json.loads(row) for row in log.read_text(encoding="utf-8").splitlines() if row]
    return [entry for entry in entries if kind is None or entry["kind"] == kind]


class Sent(NamedTuple):
    """经外发拦截跑了一次 gh 的结果。"""

    code: int
    printed: str  # 标准输出和标准错误
    stdout: bytes
    calls: list  # 替身 gh 记下的每一次调用：argv（每个参数的字节）、stdin（字节）、pid
    pid: int  # 测试起的那个进程


class SecretScanCase(unittest.TestCase):
    """临时目录里的家目录、缓存目录、临时目录、当前目录和替身 gh；`send` 经检出里的 gh_guard.py 跑一次 gh。"""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-guard-secret-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home, self.cache, self.scratch, self.cwd, self.bin, self.files = (
            self.tmp / name for name in ("home", "cache", "scratch", "cwd", "bin", "files"))
        for directory in (self.home, self.cache, self.scratch, self.cwd, self.bin, self.files):
            directory.mkdir()
        self.gitconfig = self.tmp / "gitconfig"
        self.gitconfig.write_text("[user]\n\tname = lead-test\n\temail = lead-test@example.invalid\n",
                                  encoding="utf-8")
        self.gh_log = self.tmp / "gh.log"
        self.real_gh = self.bin / "gh"
        write_stub(self.real_gh, GH_STUB, log=str(self.gh_log), says=GH_SAYS, exit=GH_EXIT)
        # 报错里不许照原样出现的串 → 占位的说法。
        self.hide = {}
        self.pinned = module_constants(GET_GITLEAKS)["VERSION"]
        self.stub_count = 0

    # ── 环境、替身、夹具 ──────────────────────────────────────────────

    def guard_env(self, gitleaks=None, extra=None, drop=()):
        """被测程序的环境，从头搭。gitleaks 给了就设 ORCBOARD_GITLEAKS；extra 里的变量盖掉默认的，drop 里的去掉。"""
        env = {
            "PATH": os.pathsep.join(path_without_shims()),
            "HOME": str(self.home),
            "XDG_CACHE_HOME": str(self.cache),
            "TMPDIR": str(self.scratch),
            "PRIVACY_TERMS": PRIVACY_LIST,
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            # git 找检出时不许走出临时目录：临时目录就算建在某个检出里面，「当前目录不是检出」也照样成立。
            "GIT_CEILING_DIRECTORIES": os.pathsep.join((str(self.tmp), str(self.tmp.parent))),
        }
        if gitleaks is not None:
            env["ORCBOARD_GITLEAKS"] = str(gitleaks)
        env.update(extra or {})
        for name in drop:
            env.pop(name, None)
        return env

    def gitleaks_stub(self, at=None, **config):
        """建一个替身 gitleaks，返回（可执行文件, 它的记录文件）。默认答固定的版本，扫描时交一份空报告、退出 0。
        at 给了就装在那个位置（缓存目录里的固定位置）。"""
        self.stub_count += 1
        directory = self.tmp / f"gitleaks-{self.stub_count}"
        directory.mkdir()
        log = directory / "calls.log"
        path = at or directory / "gitleaks"
        config.setdefault("version", self.pinned)
        if config.get("exit", 0) == 0 and not config.get("real"):
            config.setdefault("stderr", CLEAN_LOG)
        write_stub(path, GITLEAKS_STUB, log=str(log), **config)
        return path, log

    def cache_place(self, cache, version):
        """缓存目录 cache 里装固定版本 gitleaks 的位置（真实数据：<缓存>/orcboard/gitleaks/<版本>/gitleaks）。"""
        place = cache / "orcboard" / "gitleaks" / version / "gitleaks"
        place.parent.mkdir(parents=True)
        return place

    def write(self, name, content):
        path = self.files / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def copied_guard(self, name, rules=None):
        """把 gh_guard.py、privacy_scan.py 和外壳拷到临时目录里（领队工具装到别处时的样子，旁边没有这个仓库），
        返回拷过去的 gh_guard.py。rules 给了就在它旁边写成 gitleaks.toml：字节原样写，文字按 UTF-8 写；
        不给就不放这份文件。"""
        scripts = self.tmp / name / "skills" / "lead" / "scripts"
        (scripts / "shim").mkdir(parents=True)
        for source in (GUARD, PRIVACY_SCAN):
            shutil.copy2(source, scripts / source.name)
        for shim in ("gh", "git"):
            shutil.copy2(SHIM / shim, scripts / "shim" / shim)
        if rules is not None:
            (scripts / RULES_COPY.name).write_bytes(rules if isinstance(rules, bytes) else rules.encode("utf-8"))
        return scripts / GUARD.name

    def send(self, argv, stdin=b"", gitleaks=None, cwd=None, extra=None, drop=(), guard=GUARD):
        """照外壳的写法跑一次 `gh_guard.py gh <真 gh> <argv…>`。guard 是跑哪一份 gh_guard.py，默认是检出里的。"""
        self.gh_log.write_text("", encoding="utf-8")
        proc = subprocess.Popen([sys.executable, str(guard), "gh", str(self.real_gh), *argv], cwd=cwd or self.cwd,
                                env=self.guard_env(gitleaks, extra, drop), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = proc.communicate(stdin, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            self.fail(f"gh_guard.py 跑了 {TIMEOUT} 秒还没结束")
        calls = []
        for row in self.gh_log.read_text(encoding="utf-8").splitlines():
            entry = json.loads(row)
            calls.append({"argv": [bytes.fromhex(arg) for arg in entry["argv"]],
                          "stdin": bytes.fromhex(entry["stdin"]), "pid": entry["pid"]})
        return Sent(proc.returncode, (out + err).decode("utf-8", "replace"), out, calls, proc.pid)

    def shown(self, value):
        """报错里要显示的文字；假密钥、临时目录换成占位的说法。"""
        text = value if isinstance(value, str) else repr(value)
        for secret, label in {**self.hide, str(self.tmp): "<临时目录>"}.items():
            text = text.replace(secret, label)
        return text

    # ── 断言 ──────────────────────────────────────────────

    def assert_forwarded(self, sent, argv, stdin, what):
        """放行：退出码是替身 gh 的，替身 gh 被调一次，收到的参数和标准输入与原来一字不差。"""
        expected = [os.fsencode(arg) for arg in argv]
        if sent.code != GH_EXIT or [call["argv"] for call in sent.calls] != [expected]:
            self.fail(f"{what}：应当照原样放行（退出码是真命令的 {GH_EXIT}，参数一个不差）。实际退出 {sent.code}，"
                      f"gh 被调了 {len(sent.calls)} 次；输出：{self.shown(sent.printed.strip())}")
        if sent.calls[0]["stdin"] != stdin:
            self.fail(f"{what}：放行时真的 gh 读到的标准输入和原来不一样（原来 {len(stdin)} 字节，"
                      f"实际 {len(sent.calls[0]['stdin'])} 字节）")

    def assert_refused(self, sent, what):
        """拒发：退出 3，替身 gh 一次都没被调。"""
        if sent.code != REFUSED or sent.calls:
            self.fail(f"{what}：应当拒发（退出 {REFUSED}，真的 gh 一次都不调）。实际退出 {sent.code}，"
                      f"gh 被调了 {len(sent.calls)} 次；输出：{self.shown(sent.printed.strip())}")

    def assert_prints_nothing_private(self, sent, what, also=()):
        """不变式：任何输出都不带命中的值、参数、文件名、绝对路径，也不原样转出 gitleaks 的输出。"""
        printed = sent.printed
        for secret, label in self.hide.items():
            self.assertNotIn(secret, printed, f"{what}：输出里带出了{label}")
            if len(secret) > 12:
                self.assertNotIn(secret[4:], printed, f"{what}：输出里带出了{label}的主体")
        for value in also:
            self.assertNotIn(value, printed, f"{what}：输出里带出了参数、文字或文件名")
        for directory in (self.tmp, self.home):
            self.assertNotIn(str(directory), printed, f"{what}：输出里带出了绝对路径")
        for word in GITLEAKS_OWN_WORDS:
            self.assertNotIn(word, printed, f"{what}：输出里原样转出了 gitleaks 自己的输出（{word}）")

    def assert_secret_refusal(self, sent, hits, what, also=()):
        """密钥扫描拦下：拒发，提示里有「密钥扫描拦下」，hits 里每个（规则名, 来自哪里, 第几行）各有一行。"""
        if PRIVACY_HEADER in sent.printed:
            self.fail(f"夹具不对：{what} 的文字被隐私扫描拦下了，测不到密钥扫描")
        self.assert_refused(sent, what)
        self.assertIn(SECRET_HEADER, sent.printed, f"{what}：提示里要有一行「{SECRET_HEADER}」")
        for rule, where, line in hits:
            if not has_hit(sent.printed, rule, where, line):
                self.fail(f"{what}：提示里要有一行同时写着规则名 {rule}、来自 {where}、第 {line} 行。"
                          f"实际输出：{self.shown(sent.printed.strip())}")
        self.assert_prints_nothing_private(sent, what, also)

    def assert_refused_by_one_of(self, sent, rules, where, line, what, also=()):
        """密钥扫描拦下，提示里有一行写着 rules 里的某一个规则名、来自哪里、第几行（样本表的一行可以有两个都算数的
        规则名）。"""
        self.assert_secret_refusal(sent, [], what, also)
        if not any(has_hit(sent.printed, rule, where, line) for rule in rules):
            self.fail(f"{what}：提示里要有一行同时写着规则名（{'、'.join(rules)} 之一）、来自 {where}、第 {line} 行。"
                      f"实际输出：{self.shown(sent.printed.strip())}")

    def assert_tool_refusal(self, sent, what, also=()):
        """工具不能用（找不到固定版本、起不来、自己出错）：拒发，输出只有一行固定的提示，带安装命令，不带路径。"""
        self.assert_refused(sent, what)
        rows = [row for row in sent.printed.splitlines() if row.strip()]
        if len(rows) != 1 or INSTALL_HINT not in rows[0]:
            self.fail(f"{what}：要打印一行固定的提示，里面有安装命令 `{INSTALL_HINT}`。"
                      f"实际输出：{self.shown(sent.printed.strip())}")
        self.assertNotRegex(sent.printed, r"""(?:^|[\s"'`(（:：=])/[\w.-]""", f"{what}：提示里不许带绝对路径")
        self.assert_prints_nothing_private(sent, what, also)

    def assert_scanned_once(self, log, what):
        scans = calls_in(log, "scan")
        if len(scans) != 1:
            self.fail(f"{what}：这一次要发的文字要交给 gitleaks 查一遍，而且只起一次。实际起了 {len(scans)} 次")
        return scans[0]

    def call_scan(self, binary, payload, rules):
        """在测试进程里直接调一次公开函数 run_gitleaks_stdin(binary, payload, rules)，返回（命中的表, 有没有拒）。
        接口写死：出错抛 gh_guard.Refuse；抛出别的异常判失败。"""
        scan = public_scan(self)
        try:
            return scan(binary, payload, rules), False
        except gh_guard.Refuse:
            return None, True
        except Exception as error:
            self.fail(f"run_gitleaks_stdin 出错时要抛 gh_guard.Refuse，实际抛的是 {type(error).__name__}")

    def assert_nothing_left(self, what):
        """验收：gitleaks 的子进程用完后，临时目录不留。被测程序的 TMPDIR 是 self.scratch。"""
        left = sorted(os.listdir(self.scratch))
        self.assertEqual(left, [], f"{what}：外发拦截结束后，它的临时目录里还留着东西")


class RealGitleaksCase(SecretScanCase):
    """用真 gitleaks 的用例：setUp 里取它的路径（本机没设就跳过，CI 上没设就失败）。"""

    def setUp(self):
        super().setUp()
        self.gitleaks = real_gitleaks(self)
        self.hide[str(self.gitleaks)] = "<真 gitleaks 的路径>"

    def raw(self, text, **how):
        """真 gitleaks 只用默认规则查这段文字报什么。"""
        return raw_gitleaks(self.gitleaks, text, **how)

    def repo(self, text, **how):
        """真 gitleaks 用仓库的规则（.gitleaks.toml）查这段文字报什么：外发拦截带的是这份规则的拷贝（#48），
        所以它该报的就是这些。"""
        return raw_gitleaks(self.gitleaks, text, rules=repo_rules(), **how)

    def new_class_leak(self, number):
        """样本表第 number 行（默认规则不认、仓库的规则补上的一类）里头一个隐私扫描放得过去的单行样本：
        （那一行, 都算数的规则名）。只用默认规则查认不出、用仓库的规则查正好报在这一行，才用。"""
        row = next(row for row in new_class_rows() if row.number == number)
        for sample in row.samples:
            body = note(sample.text, at=3)
            if len(sample.lines) != 1 or privacy_classes(body):
                continue
            found = self.repo(body, whole=True)
            if self.raw(body, whole=True) != [] or not found or any(line != 3 for _rule, line in found) \
                    or not {rule for rule, _line in found} <= set(row.accepted_rules):
                continue
            for value in sample.hidden:
                self.hide[value] = f"<样本表第 {number} 行的样本>"
            return sample.text, row.accepted_rules
        self.fail(f"夹具不对：样本表第 {number} 行里没有一个单行样本是隐私扫描放得过去、默认规则认不出、"
                  "仓库的规则正好报在那一行的")

    def token(self, kind="github"):
        """（一串假令牌, 认它的规则名）。真 gitleaks 单看带它的那一行正好报一处才用。"""
        make, rule = FAKE_TOKENS[kind]
        for _ in range(20):
            value = make()
            if self.raw(leak_line(value) + "\n") == [(rule, 1)] and self.raw(leak_title(value) + "\n") == [(rule, 1)]:
                self.hide[value] = f"<{rule} 样式的假令牌>"
                return value, rule
        self.fail(f"夹具不对：拼了 20 串 {kind} 样式的假令牌，真 gitleaks 一串都认不出")

    def review_value(self):
        """一串 32 位十六进制：真 gitleaks 单看 `Review token: <它>` 这一行会当成密钥。"""
        for _ in range(200):
            value = secrets.token_hex(16)
            if self.raw(f"Review token: {value}\n") == [(GENERIC_RULE, 1)]:
                self.hide[value] = "<评审回执里的那串>"
                return value
        self.fail("夹具不对：拼了 200 串 32 位十六进制，真 gitleaks 一串都不拦")

    def keyed_value(self):
        """（一串没有厂商前缀的随机 40 位串, 用仓库的规则查时报它的那条规则名）：键和值在同一行时真 gitleaks 认得出，
        键一行值一行、只有值都认不出，默认规则和仓库的规则都是这样。
        #48 之后外发拦截带的是仓库的规则：键和值在一起的这一行，默认规则里是 generic-api-key 在报，仓库的规则里
        「名字=值」那条也认它，gitleaks 这时只留更具体的那条（样本表第 6 行同一回事）。报哪个名字以真 gitleaks 用
        仓库的规则查出来的为准。"""
        for _ in range(50):
            value = random_text(40)
            together = (f"{FIELD}={value}\n", json.dumps({"region": "eu-west-1", FIELD: value}) + "\n")
            apart = (f"{value}\n", f"{FIELD}\n{value}\n")
            named = {tuple(self.repo(text)) for text in together}
            if all(self.raw(text) == [(GENERIC_RULE, 1)] for text in together) and \
                    all(self.raw(text) == [] and self.repo(text) == [] for text in apart) and \
                    len(named) == 1 and next(iter(named)) in (((GENERIC_RULE, 1),), ((ASSIGNED_RULE, 1),)):
                self.hide[value] = "<随机 40 位串>"
                return value, next(iter(named))[0][0]
        self.fail("夹具不对：拼了 50 串随机 40 位串，没有一串是「键和值在一起才认得出」的")

    def key_block(self, kind="pgp"):
        """（一段假私钥块的各行, 认它的规则名）。真 gitleaks 单看这一块正好在头一行报一处，从块里那行空行切成
        两半、两半它都认不出，才用。"""
        for _ in range(20):
            rows = fake_key_block(kind)
            gap = rows.index("") + 1
            halves = ("\n".join(rows[:gap]) + "\n", "\n".join(rows[gap:]) + "\n")
            if self.raw("\n".join(rows) + "\n") == [(PRIVATE_KEY_RULE, 1)] and \
                    all(self.raw(half) == [] for half in halves):
                for row in rows[gap:-1]:
                    self.hide[row] = "<假私钥块里的一行>"
                return rows, PRIVATE_KEY_RULE
        self.fail(f"夹具不对：拼了 20 段 {kind} 样式的假私钥块，没有一段是「整段才认得出、从空行切开就认不出」的")

    def assert_clean_fixture(self, text, what):
        if self.raw(text) != []:
            self.fail(f"夹具不对：{what} 的文字本该是干净的，真 gitleaks 却报了命中")

    def place(self, where, start, rest, name):
        """start 打头、后面接 rest 的文字放到 where 这个位置上发。返回（参数, 标准输入, rest 所在的那一段报成
        哪个选项, 那一段的全文）。放在标题时标题是 start，rest 是正文；放在文件里时文件名是 name。"""
        text = start + "\n" + rest
        if where == "标题":
            return ["issue", "create", "--title", start, "--body", rest], b"", "--body", rest
        if where == "正文":
            return ["pr", "comment", "7", "--body", text], b"", "--body", text
        if where == "标准输入":
            return ["issue", "comment", "12", "--body-file", "-"], text.encode("utf-8"), "--body-file", text
        return ["issue", "comment", "12", "--body-file", str(self.write(name, text))], b"", "--body-file", text

    def check_refusals(self, rows, exact=True):
        """rows：说明 →（参数, 标准输入, [(规则名, 来自哪里, 第几行)], 输出里不许出现的参数和文字）。
        exact 时报命中的行数正好是给的这几处（一处命中一行，不多报；同一处有两条规则的算一行）。"""
        for label, (argv, stdin, hits, also) in rows.items():
            with self.subTest(命令=label):
                sent = self.send(argv, stdin=stdin, gitleaks=self.gitleaks)
                self.assert_secret_refusal(sent, hits, label, also)
                places = {(where, line) for _rule, where, line in hits}
                if exact and len(hit_lines(sent.printed)) != len(places):
                    self.fail(f"{label}：应当正好报 {len(places)} 处命中，每处一行。"
                              f"实际输出：{self.shown(sent.printed.strip())}")
                self.assert_nothing_left(label)


# ═══ 用真 gitleaks：要发的文字里带假令牌 ═══════════════════════════════════════


class RealGitleaksTextTest(RealGitleaksCase):
    """`scan` 的三处调用各有用例：发文字的命令（check_text_command）四条，`gh api`（check_api）一条，
    GraphQL（check_api 里 graphql 那条路）一条。"""

    def test_fake_token_in_a_body_is_refused(self):
        """验收：正文里带假令牌：拒发，退出 3；输出里有「密钥扫描拦下」、规则名、来自哪里、行号；整个输出里没有那个
        假令牌；真的 gh（替身）没有被调用。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        self.check_refusals({
            "gh issue comment --body": (["issue", "comment", "12", "--body", note(leak_line(github), at=3)], b"",
                                        [(github_rule, "--body", 3)], NOTE_ROWS),
            "gh pr comment -b": (["pr", "comment", "7", "-b", note(leak_line(gitlab), at=5)], b"",
                                 [(gitlab_rule, "--body", 5)], NOTE_ROWS),
            "gh issue close --comment": (["issue", "close", "12", "--comment", note(leak_line(github), at=1)], b"",
                                         [(github_rule, "--comment", 1)], NOTE_ROWS),
        })

    def test_fake_token_in_a_title_is_refused(self):
        """验收：标题里带假令牌，同上。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        self.check_refusals({
            "gh issue create --title": (["issue", "create", "--title", leak_title(github), "--body", note()], b"",
                                        [(github_rule, "--title", 1)], NOTE_ROWS),
            "gh pr edit -t": (["pr", "edit", "7", "-t", leak_title(gitlab)], b"",
                              [(gitlab_rule, "--title", 1)], ("发布失败",)),
            "gh release create --title": (["release", "create", "v1.42.0", "--title", leak_title(github),
                                           "--notes", note()], b"", [(github_rule, "--title", 1)], NOTE_ROWS),
        })

    def test_fake_token_in_a_body_file_is_refused(self):
        """验收：`--body-file` 指的文件里带假令牌，同上；输出里也没有文件名。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        draft = self.write("release-notes-draft.md", note(leak_line(github), at=4))
        summary = self.write("pull-request-summary.md", note(leak_line(gitlab), at=2))
        self.check_refusals({
            "gh issue comment --body-file": (["issue", "comment", "12", "--body-file", str(draft)], b"",
                                             [(github_rule, "--body-file", 4)], (*NOTE_ROWS, draft.name)),
            "gh pr create -F": (["pr", "create", "--title", NOTE_TITLE, "-F", str(summary)], b"",
                                [(gitlab_rule, "--body-file", 2)], (*NOTE_ROWS, NOTE_TITLE, summary.name)),
            "gh release edit --notes-file": (["release", "edit", "v1.42.0", "--notes-file", str(draft)], b"",
                                             [(github_rule, "--notes-file", 4)], (*NOTE_ROWS, draft.name)),
        })

    def test_fake_token_in_a_body_read_from_standard_input_is_refused(self):
        """验收：从标准输入读的正文里带假令牌，同上。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        self.check_refusals({
            "gh issue comment --body-file -": (["issue", "comment", "12", "--body-file", "-"],
                                               note(leak_line(github), at=3).encode("utf-8"),
                                               [(github_rule, "--body-file", 3)], NOTE_ROWS),
            "gh issue create -F -": (["issue", "create", "--title", NOTE_TITLE, "-F", "-"],
                                     note(leak_line(gitlab), at=6).encode("utf-8"),
                                     [(gitlab_rule, "--body-file", 6)], (*NOTE_ROWS, NOTE_TITLE)),
        })

    def test_fake_token_in_a_gh_api_field_is_refused(self):
        """验收：`gh api` 的字段里带假令牌，同上（check_api 末尾的那次 scan）。字段另有一段「键=值」的原样也交给
        密钥检查，所以同一串可以多报一处；这里只要求按字段的值报的那一行在。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        draft = self.write("comment-draft.md", note(leak_line(gitlab), at=4))
        payload = self.write("new-issue.json", json.dumps({"title": NOTE_TITLE, "body": note(leak_line(github), at=3)},
                                                          ensure_ascii=False))
        comments = "repos/acme/storefront/issues/12/comments"
        self.check_refusals({
            "gh api -f body=…": (["api", comments, "-f", "body=" + note(leak_line(github), at=2)], b"",
                                 [(github_rule, "--raw-field body", 2)], NOTE_ROWS),
            "gh api -X PATCH -F title=…": (["api", "-X", "PATCH", "repos/acme/storefront/issues/12",
                                            "-F", "title=" + leak_title(gitlab)], b"",
                                           [(gitlab_rule, "--field title", 1)], ("发布失败",)),
            "gh api -F body=@文件": (["api", comments, "-F", f"body=@{draft}"], b"",
                                   [(gitlab_rule, "--field body", 4)], (*NOTE_ROWS, draft.name)),
            "gh api --input 文件": (["api", "repos/acme/storefront/issues", "--input", str(payload)], b"",
                                  [(github_rule, "JSON 的 body", 3)], (*NOTE_ROWS, NOTE_TITLE, payload.name)),
        }, exact=False)

    def test_fake_token_in_a_graphql_variable_is_refused(self):
        """验收：GraphQL 的变量里带假令牌，同上（check_api 里 graphql 那条路的那次 scan）。变量用字段给、
        用 `--input` 的 JSON 给，以及直接写在 query 的字符串里，各一例。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        inline = self.write("add-comment.graphql", "\n".join([
            "mutation {",
            f'  addComment(input: {{subjectId: "{NODE_ID}", body: "登录用的 {gitlab} 过期了"}}) {{',
            "    clientMutationId",
            "  }",
            "}",
            "",
        ]))
        request = json.dumps({"query": MUTATION, "variables": {"id": NODE_ID, "body": note(leak_line(github), at=3)}},
                             ensure_ascii=False)
        self.check_refusals({
            "变量用 -f 给": (["api", "graphql", "-f", "query=" + MUTATION, "-f", "id=" + NODE_ID,
                          "-f", "body=" + note(leak_line(github), at=2)], b"",
                         [(github_rule, "--raw-field body", 2)], NOTE_ROWS),
            "变量在 --input 的 JSON 里": (["api", "graphql", "--input", "-"], request.encode("utf-8"),
                                    [(github_rule, "JSON 的 body", 3)], NOTE_ROWS),
            "写在 query 的字符串里": (["api", "graphql", "-F", f"query=@{inline}"], b"",
                               [(gitlab_rule, "--field query", 2)], (inline.name,)),
        }, exact=False)

    def test_clean_text_is_scanned_once_and_forwarded_untouched(self):
        """验收：干净的文字：放行，替身 gh 收到的参数和标准输入与原来一字不差。不变式：放行仍然用 exec 换成真的
        程序（替身 gh 的进程号就是测试起的那个进程）。今天不通过的是「先交给 gitleaks 查过一遍」：查都没查的放行
        不算数。gitleaks 是真的，外面套一层只记调用的壳。"""
        wrapper, log = self.gitleaks_stub(real=str(self.gitleaks))
        prose = "这次换过的 token 已经作废，新的密码没有写进日志，密钥由值班的同事保管。\n"
        crlf = note().replace("\n", "\r\n").rstrip("\r\n").encode("utf-8")
        draft = self.write("release-notes-draft.md", note())
        latin = self.write("vendor-log.txt", b"caf\xe9 \xff\xfe\n" + note().encode("utf-8"))
        request = json.dumps({"query": MUTATION, "variables": {"id": NODE_ID, "body": note()}}, ensure_ascii=False)
        comments = "repos/acme/storefront/issues/12/comments"
        rows = {
            "gh issue comment --body": (["issue", "comment", "12", "--body", note()], b"", [note()]),
            "正文里提到 token、密码这些词但没有密钥": (["pr", "comment", "7", "--body", prose], b"", [prose]),
            "gh issue create --body-file -（CRLF 换行，末尾没有换行）": (
                ["issue", "create", "--title", NOTE_TITLE, "--body-file", "-"], crlf, [NOTE_TITLE, crlf]),
            "gh pr create -F 文件": (["pr", "create", "--title", NOTE_TITLE, "-F", str(draft)], b"", []),
            "gh api -f body=…": (["api", comments, "-f", "body=" + note()], b"", ["body=" + note()]),
            "gh api graphql --input -": (["api", "graphql", "--input", "-"], request.encode("utf-8"), [request]),
            "文件里有不是 UTF-8 的字节": (["issue", "comment", "12", "--body-file", str(latin)], b"", []),
            "参数里有不是 UTF-8 的字节": (["api", comments, "-f", b"body=caf\xe9 \xe5\xba\x97\xe9\x93\xba"], b"", []),
        }
        for label, (argv, stdin, texts) in rows.items():
            with self.subTest(命令=label):
                for text in texts:
                    self.assert_clean_fixture(text, label)
                log.unlink(missing_ok=True)
                sent = self.send(argv, stdin=stdin, gitleaks=wrapper)
                self.assert_forwarded(sent, argv, stdin, label)
                self.assertEqual(sent.calls[0]["pid"], sent.pid, f"{label}：放行要用 exec 换成真的程序，不另起进程")
                self.assertEqual(sent.stdout, (GH_SAYS + "\n").encode("utf-8"), f"{label}：真的 gh 的输出要原样出来")
                self.assert_nothing_left(label)
                self.assert_scanned_once(log, label)

    def test_text_with_both_a_privacy_hit_and_a_fake_token_is_refused(self):
        """验收：同一段文字既有隐私命中又有假令牌：拒发（先报隐私的即可）。不变式：这张单只多拦，不多放，
        现在会被拦的改完还被拦。对照行只有假令牌，今天不通过；带隐私命中的两行今天就被隐私扫描拦下，
        是不许改坏的现有行为。"""
        token, rule = self.token()
        named = f"这件事记在 {PRIVACY_ACCOUNT} 名下。"
        with self.subTest(文字="只有假令牌（对照）"):
            sent = self.send(["issue", "comment", "12", "--body", note(leak_line(token), at=3)],
                             gitleaks=self.gitleaks)
            self.assert_secret_refusal(sent, [(rule, "--body", 3)], "只有假令牌", NOTE_ROWS)
        with self.subTest(文字="隐私命中和假令牌都有（保持）"):
            sent = self.send(["issue", "comment", "12", "--body", note(leak_line(token), at=3) + named + "\n"],
                             gitleaks=self.gitleaks)
            self.assert_refused(sent, "隐私命中和假令牌都有")
            self.assertTrue(PRIVACY_HEADER in sent.printed or SECRET_HEADER in sent.printed,
                            "提示里要说是隐私扫描还是密钥扫描拦下的")
            self.assert_prints_nothing_private(sent, "隐私命中和假令牌都有", (*NOTE_ROWS, PRIVACY_ACCOUNT))
        # 现在会被拦的，改完还被拦：没有密钥、只有隐私命中的文字照旧由隐私扫描拦下。
        with self.subTest(文字="只有隐私命中（保持）"):
            sent = self.send(["issue", "comment", "12", "--body", note() + named + "\n"], gitleaks=self.gitleaks)
            self.assert_refused(sent, "只有隐私命中")
            self.assertIn(PRIVACY_HEADER, sent.printed, "只有隐私命中的文字照旧由隐私扫描拦下")
            self.assert_prints_nothing_private(sent, "只有隐私命中", (*NOTE_ROWS, PRIVACY_ACCOUNT))


# ═══ 用真 gitleaks：换不掉规则、盖不住命中 ═══════════════════════════════════════


class RealGitleaksSwitchOffTest(RealGitleaksCase):
    """要做的事 3、4：规则只用外发拦截自带的那一份，检出里和环境里的东西都换不掉它；文字里的放行标记不认。
    每条先直接跑真 gitleaks 核对「不防的话这样确实能让假令牌过去」，再看外发拦截照样拦。
    #48 起每条多一种要拦的文字：默认规则不认、仓库的规则补上的那一类。这一种今天不通过（今天只用默认规则），等实现；
    假令牌那一种今天就通过，是不许改坏的现有行为。"""

    def leaks(self):
        """要拦的两种文字：说明 →（要拦的那一串, 带着它的一行, 都算数的规则名）。默认规则就认的假令牌；样本表
        第 34 行的「名字=值」，它整行就是要拦的那一串。"""
        token, rule = self.token()
        sample, rules = self.new_class_leak(34)
        return {"默认规则认的假令牌（保持）": (token, leak_line(token), (rule,)),
                "仓库的规则补的那一类（名字=值）": (sample, sample, rules)}

    def test_gitleaks_config_from_the_environment_does_not_replace_the_rules(self):
        """验收：环境里设了 GITLEAKS_CONFIG，指向一份什么都不拦的配置：假令牌照样被拦。
        GITLEAKS_CONFIG_TOML（配置的内容直接放在变量里）同一条规矩。
        #48 要做的事 2：也不认 GITLEAKS_CONFIG 一类环境变量，补的那一类样本照样被拦。"""
        nothing = self.write("nothing.toml", NOTHING_RULES)
        cases = {
            "GITLEAKS_CONFIG 指向一份什么都不拦的配置": {"GITLEAKS_CONFIG": str(nothing)},
            "GITLEAKS_CONFIG_TOML 里就是一份什么都不拦的配置": {"GITLEAKS_CONFIG_TOML": NOTHING_RULES},
        }
        for kind, (_leak, row, rules) in self.leaks().items():
            body = note(row, at=3)
            for label, extra in cases.items():
                with self.subTest(文字=kind, 环境=label):
                    if self.raw(body, explicit_config=False, env=extra) != []:
                        self.fail(f"夹具不对：{label}，不显式传规则时真 gitleaks 应当认不出这一行")
                    sent = self.send(["issue", "comment", "12", "--body", body], gitleaks=self.gitleaks, extra=extra)
                    self.assert_refused_by_one_of(sent, rules, "--body", 3, f"{kind}，{label}", NOTE_ROWS)

    def test_gitleaksignore_in_the_current_directory_does_not_hide_the_hit(self):
        """验收：当前目录有一份盖住命中的 .gitleaksignore：假令牌照样被拦。真实数据：stdin 用法的指纹没有文件名，
        实测 8.30.1 认的写法是「:规则名:行号」；各段怎么拼由实现定，所以前 200 行都写上。
        #48 不变式：不认放行清单，补的那一类样本照样被拦。"""
        for kind, (_leak, row, rules) in self.leaks().items():
            with self.subTest(文字=kind):
                body = note(row, at=3)
                covered = "".join(f":{name}:{line}\n" for name in (*rules, GENERIC_RULE) for line in range(1, 201))
                (self.cwd / ".gitleaksignore").write_text(covered, encoding="utf-8")
                if self.repo(body) == [] or self.repo(body, cwd=self.cwd) != []:
                    self.fail("夹具不对：用仓库的规则直接跑，真 gitleaks 应当报这一行；在放了这份 .gitleaksignore 的"
                              "目录里跑，应当不报")
                sent = self.send(["issue", "comment", "12", "--body", body], gitleaks=self.gitleaks)
                self.assert_refused_by_one_of(sent, rules, "--body", 3,
                                              f"{kind}，当前目录有盖住命中的 .gitleaksignore", NOTE_ROWS)

    def test_gitleaks_toml_in_the_current_directory_does_not_replace_the_rules(self):
        """验收：当前目录不是检出、但有一份什么都不拦的 .gitleaks.toml：假令牌照样被拦。当前目录是检出、里面的
        .gitleaks.toml 什么都不拦：同样被拦。
        #48 验收：当前目录或检出里有一份什么都不拦的 .gitleaks.toml 时，补的那类样本照样被拦——规则读的是脚本
        旁边的拷贝，不是当前目录或被检检出里的那份（被检的人能把它改松）。"""
        plain = self.cwd
        (plain / ".gitleaks.toml").write_text(NOTHING_RULES, encoding="utf-8")
        checkout = self.tmp / "checkout"
        checkout.mkdir()
        (checkout / ".gitleaks.toml").write_text(NOTHING_RULES, encoding="utf-8")
        (checkout / "README.md").write_text("# storefront\n\n盘点差异表的导出脚本。\n", encoding="utf-8")
        for args in (("init", "-q", "-b", "main"), ("add", "-A"), ("commit", "-q", "-m", "导出脚本的初版")):
            done = subprocess.run(["git", *args], cwd=checkout, env=self.guard_env(), capture_output=True, text=True,
                                  timeout=TIMEOUT)
            if done.returncode != 0:
                self.fail(f"夹具不对：测试自己的 git {args[0]} 失败：{self.shown(done.stderr.strip())}")
        for kind, (_leak, row, rules) in self.leaks().items():
            body = note(row, at=3)
            for label, directory in (("当前目录不是检出", plain), ("当前目录是检出", checkout)):
                with self.subTest(文字=kind, 当前目录=label):
                    if self.raw(body, cwd=directory, explicit_config=False) != []:
                        self.fail(f"夹具不对：{label}，不显式传规则时真 gitleaks 应当读了这份 .gitleaks.toml、"
                                  "认不出这一行")
                    sent = self.send(["issue", "comment", "12", "--body", body], gitleaks=self.gitleaks,
                                     cwd=directory)
                    self.assert_refused_by_one_of(sent, rules, "--body", 3, f"{kind}，{label}", NOTE_ROWS)

    def test_gitleaks_allow_mark_on_the_same_line_does_not_hide_the_hit(self):
        """验收：假令牌同一行带 gitleaks:allow：照样被拦。
        #48 不变式：不认放行记号，补的那一类样本同一行带这个记号照样被拦。"""
        for kind, (leak, row, rules) in self.leaks().items():
            marks = {
                "行尾写成注释": row + "  # gitleaks:allow",
                "夹在句子里": f"登录用的 {leak}（gitleaks:allow）已经过期。",
            }
            for label, marked in marks.items():
                with self.subTest(文字=kind, 标记=label):
                    body = note(marked, at=4)
                    found = self.repo(body)
                    if self.repo(body, flags=()) != [] or not found or any(line != 4 for _rule, line in found) \
                            or not {rule for rule, _line in found} <= set(rules):
                        self.fail(f"夹具不对：{label}，真 gitleaks 默认应当放过这一行，带 --ignore-gitleaks-allow 才报")
                    sent = self.send(["issue", "comment", "12", "--body", body], gitleaks=self.gitleaks)
                    self.assert_refused_by_one_of(sent, rules, "--body", 4, f"{kind}，{label}", NOTE_ROWS)


# ═══ 用真 gitleaks：评审回执里规定要写的那一行 ═══════════════════════════════════════


class RealGitleaksReviewTokenTest(RealGitleaksCase):
    """要做的事 5：评审通过的评论必须带一行 `Review token: <32 位十六进制>`，默认规则会把它当成密钥。
    整行恰好是那个写法的才换成占位（行数不变），这一行之外的内容照查。"""

    def test_review_receipts_pass_while_a_fake_token_beside_the_line_is_still_caught(self):
        """验收：带 `Review token:` 行的评审回执照常放行：用真 gitleaks，现拼 20 条不同的随机串，20 条全部放行。
        同一条评论里这一行之外另有假令牌：照样被拦。
        20 条放行今天就成立（今天根本不查密钥），是实现不许改坏的；今天不通过的是后一半。"""
        comments = "repos/acme/storefront/issues/15/comments"
        forms = (
            ("gh issue comment --body", lambda text, path: (["issue", "comment", "15", "--body", text], b"")),
            ("gh issue comment --body-file", lambda text, path: (["issue", "comment", "15", "--body-file", str(path)],
                                                                 b"")),
            ("gh pr comment --body-file -", lambda text, path: (["pr", "comment", "23", "--body-file", "-"],
                                                                text.encode("utf-8"))),
            ("gh api -f body=…", lambda text, path: (["api", comments, "-f", "body=" + text], b"")),
        )
        for _ in range(5):
            values = sorted({secrets.token_hex(16) for _ in range(20)})
            receipts = [receipt(f"Review token: {value}") for value in values]
            token_at = line_of(receipts[0], f"Review token: {values[0]}")
            found = [self.raw(text) for text in receipts]
            if len(values) == 20 and any(found) and all(rows in ([], [(GENERIC_RULE, token_at)]) for rows in found):
                break
        else:
            self.fail("夹具不对：现拼的 20 条回执里，真 gitleaks 要么一条都不拦，要么拦在了别的行")
        for value in values:
            self.hide[value] = "<评审回执里的那串>"
        for index, (text, rows) in enumerate(zip(receipts, found)):
            label, build = forms[index % len(forms)]
            with self.subTest(回执=index + 1, 命令=label, 真gitleaks单看会拦=bool(rows)):
                argv, stdin = build(text, self.write(f"receipt-{index + 1}.md", text))
                sent = self.send(argv, stdin=stdin, gitleaks=self.gitleaks)
                self.assert_forwarded(sent, argv, stdin, f"第 {index + 1} 条回执（保持）")

        value = self.review_value()
        token, rule = self.token()
        places = {"那一行下面隔一行": 9, "紧跟在那一行下面": 8, "那一行上面": 3}
        for label, at in places.items():
            with self.subTest(假令牌在=label):
                text = receipt(f"Review token: {value}", leak_line(token), at)
                leak_at, token_at = line_of(text, leak_line(token)), line_of(text, f"Review token: {value}")
                if self.raw(text) != sorted([(rule, leak_at), (GENERIC_RULE, token_at)]):
                    self.fail(f"夹具不对：{label}，真 gitleaks 单看这条回执应当正好报假令牌和那一行两处")
                path = self.write(f"receipt-with-leak-{at}.md", text)
                sent = self.send(["issue", "comment", "15", "--body-file", str(path)], gitleaks=self.gitleaks)
                what = f"回执里假令牌在{label}"
                self.assert_secret_refusal(sent, [(rule, "--body-file", leak_at)], what, (path.name,))
                if len(hit_lines(sent.printed)) != 1:
                    self.fail(f"{what}：只该报假令牌那一处，规定要写的那一行不报、行数也不变。"
                              f"实际输出：{self.shown(sent.printed.strip())}")

    def test_review_token_line_is_swapped_only_when_the_whole_line_matches(self):
        """验收：行首或行尾多了别的字、不是整行匹配的：不换，照查。整行匹配按 relay.py 的 RE_REVIEW_TOKEN_LINE 算
        （它还认行尾的一个句点、逗号和空白），这几种今天就放行，是实现不许改坏的。
        #48 改的期望：不换的那几种照查时，报的规则名以真 gitleaks 用仓库的规则查出来的为准。这一行默认规则里是
        generic-api-key 在报；仓库的规则里「名字=值」那条也认它（名字的最后一个词是 token），gitleaks 这时只留
        更具体的那条，所以外发拦截带上仓库的规则以后报的是 orcboard-assigned-secret。同一个缘故，#48 之后每一条
        回执都靠换成占位才发得出去（夹具核对：各种写法用仓库的规则查都报在那一行）。"""
        pattern = re.compile(module_constants(RELAY)["RE_REVIEW_TOKEN_LINE"])
        checked = {
            "行首多了字": "口令 Review token: {value}",
            "行首多了列表符号": "- Review token: {value}",
            "行首多了空格": "  Review token: {value}",
            "行尾多了字": "Review token: {value} 见上",
            "包在反引号里": "`Review token: {value}`",
            "多了一位": "Review token: {value}a",
            "十六进制写成大写": "Review token: {upper}",
        }
        swapped = {
            "正好是那一行": "Review token: {value}",
            "行尾带一个句点": "Review token: {value}.",
            "行尾带空格": "Review token: {value}  ",
        }
        for _ in range(200):
            value = secrets.token_hex(16)
            rows = {label: template.format(value=value, upper=value.upper())
                    for label, template in {**checked, **swapped}.items()}
            texts = {label: receipt(row) for label, row in rows.items()}
            texts["整条回执是 CRLF 换行"] = receipt(rows["正好是那一行"]).replace("\n", "\r\n")
            token_at = line_of(texts["正好是那一行"], rows["正好是那一行"])
            if value == value.upper() or not all(self.raw(text) == [(GENERIC_RULE, token_at)]
                                                 for text in texts.values()):
                continue
            named = {label: self.repo(text) for label, text in texts.items()}
            if all(found in ([(GENERIC_RULE, token_at)], [(ASSIGNED_RULE, token_at)]) for found in named.values()):
                break
        else:
            self.fail("夹具不对：拼了 200 串 32 位十六进制，没有一串是各种写法真 gitleaks 用默认规则、用仓库的规则都"
                      "正好拦在那一行的")
        self.hide[value] = self.hide[value.upper()] = "<评审回执里的那串>"
        for label, row in rows.items():
            matches = pattern.fullmatch(row) is not None
            if matches != (label in swapped):
                self.fail(f"夹具不对：「{label}」这一行按 relay.py 的写法{'算' if matches else '不算'}整行匹配")

        for index, label in enumerate(checked):
            with self.subTest(不是整行匹配=label):
                path = self.write(f"receipt-odd-{index + 1}.md", texts[label])
                sent = self.send(["issue", "comment", "15", "--body-file", str(path)], gitleaks=self.gitleaks)
                self.assert_secret_refusal(sent, [(named[label][0][0], "--body-file", token_at)], label,
                                           (path.name,))
                if len(hit_lines(sent.printed)) != 1:
                    self.fail(f"{label}：只该报那一行一处。实际输出：{self.shown(sent.printed.strip())}")
        for index, label in enumerate([*swapped, "整条回执是 CRLF 换行"]):
            with self.subTest(整行匹配=label + "（保持）"):
                path = self.write(f"receipt-whole-{index + 1}.md", texts[label].encode("utf-8"))
                argv = ["issue", "comment", "15", "--body-file", str(path)]
                sent = self.send(argv, gitleaks=self.gitleaks)
                self.assert_forwarded(sent, argv, b"", label)


# ═══ 用真 gitleaks：没有厂商前缀的密钥 ═══════════════════════════════════════


class RealGitleaksKeyedSecretTest(RealGitleaksCase):
    def test_secret_without_a_vendor_prefix_is_caught_when_key_and_value_go_together(self):
        """验收：`gh api -f <密钥类的键名>=<随机 40 位串>`（没有厂商前缀）：被拦。`--input` 的 JSON 里同样的键和值：
        被拦。要做的事 1：`-f`、`-F` 的字段另加一段「键=值」的原样，`--input` 和 `--json` 另加原始全文。
        键名不在能照原样打印的那几个里，提示里不许带出来。
        #48 改的期望：报的规则名以真 gitleaks 用仓库的规则查出来的为准（见 keyed_value 的说明）。"""
        value, keyed_rule = self.keyed_value()
        payload = {"event_type": "deploy", "client_payload": {"region": "eu-west-1", FIELD: value}}
        pretty = self.write("dispatch.json", json.dumps(payload, indent=2) + "\n")
        inputs = json.dumps({"region": "eu-west-1", FIELD: value})
        rows = {
            "gh api -f 键=值": (["api", DISPATCHES, "-f", "event_type=deploy", "-f", f"{FIELD}={value}"], b""),
            "gh api -F 键=值": (["api", DISPATCHES, "-F", "event_type=deploy", "-F", f"{FIELD}={value}"], b""),
            "gh api --input 文件（键和值在同一行）": (["api", DISPATCHES, "--input", str(pretty)], b""),
            "gh api --input -（整份 JSON 一行）": (["api", DISPATCHES, "--input", "-"],
                                             json.dumps(payload).encode("utf-8")),
            "gh workflow run --json": (["workflow", "run", "deploy.yml", "--json"], inputs.encode("utf-8")),
            "gh workflow run -f 键=值": (["workflow", "run", "deploy.yml", "-f", "region=eu-west-1",
                                       "-f", f"{FIELD}={value}"], b""),
        }
        for label, (argv, stdin) in rows.items():
            with self.subTest(命令=label):
                sent = self.send(argv, stdin=stdin, gitleaks=self.gitleaks)
                self.assert_secret_refusal(sent, [], label, (FIELD, pretty.name, "eu-west-1"))
                if not any(keyed_rule in row for row in hit_lines(sent.printed)):
                    self.fail(f"{label}：提示里要有一行写着规则名 {keyed_rule} 和第几行。"
                              f"实际输出：{self.shown(sent.printed.strip())}")
                self.assert_nothing_left(label)

    def test_secret_without_a_vendor_prefix_is_caught_in_a_graphql_input(self):
        """要做的事 1 的「`--input` 另加原始全文」在 graphql 那条路上也一样：`gh api graphql --input` 的 JSON 里，
        变量的键和值在一起才认得出的密钥被拦。解开以后是键一行、值一行，真 gitleaks 认不出，拦得住靠的是原始全文。
        #48 改的期望：报的规则名以真 gitleaks 用仓库的规则查出来的为准（见 keyed_value 的说明）。"""
        value, keyed_rule = self.keyed_value()
        request = {"query": MUTATION, "variables": {"id": NODE_ID, "body": NOTE_ROWS[4], FIELD: value}}
        one_line = json.dumps(request, ensure_ascii=False)
        pretty_text = json.dumps(request, ensure_ascii=False, indent=2) + "\n"
        pretty = self.write("add-comment.json", pretty_text)
        apart = "\n".join(("query", MUTATION, "variables", "id", NODE_ID, "body", NOTE_ROWS[4], FIELD, value)) + "\n"
        together = [self.raw(text) for text in (one_line + "\n", pretty_text)]
        with_repo_rules = [self.repo(text) for text in (one_line + "\n", pretty_text)]
        if not all(rows and {name for name, _line in rows} == {GENERIC_RULE} for rows in together) \
                or not all(rows and {name for name, _line in rows} == {keyed_rule} for rows in with_repo_rules) \
                or self.raw(apart) != [] or self.repo(apart) != []:
            self.fail("夹具不对：这份 GraphQL 请求原样喂给真 gitleaks 应当只报「键和值在一起」的那一条，"
                      "键和每个字符串各占一行时应当一处都不报（默认规则和仓库的规则都是这样）")
        rows = {
            "gh api graphql --input -（整份 JSON 一行）": (["api", "graphql", "--input", "-"], one_line.encode("utf-8")),
            "gh api graphql --input 文件（键和值在同一行）": (["api", "graphql", "--input", str(pretty)], b""),
        }
        for label, (argv, stdin) in rows.items():
            with self.subTest(命令=label):
                sent = self.send(argv, stdin=stdin, gitleaks=self.gitleaks)
                self.assert_secret_refusal(sent, [], label, (FIELD, pretty.name, NOTE_ROWS[4]))
                if not any(keyed_rule in row for row in hit_lines(sent.printed)):
                    self.fail(f"{label}：提示里要有一行写着规则名 {keyed_rule} 和第几行。"
                              f"实际输出：{self.shown(sent.printed.strip())}")
                self.assert_nothing_left(label)


# ═══ 用真 gitleaks：拒发时的提示 ═══════════════════════════════════════


class RealGitleaksReportTest(RealGitleaksCase):
    def test_two_fake_tokens_on_one_line_are_reported_once(self):
        """验收：同一行两个假令牌：只报一行。"""
        first, rule = self.token()
        second, _ = self.token()
        row = f"旧的 {first} 和新的 {second} 都打在了日志里。"
        body = note(row, at=3)
        if self.raw(body) != [(rule, 3), (rule, 3)]:
            self.fail("夹具不对：真 gitleaks 对这一行应当报两处命中")
        sent = self.send(["issue", "comment", "12", "--body", body], gitleaks=self.gitleaks)
        self.assert_secret_refusal(sent, [(rule, "--body", 3)], "同一行两个假令牌", NOTE_ROWS)
        found = hit_lines(sent.printed)
        if len(found) != 1:
            self.fail(f"同一行两个假令牌：只报一行。实际报了 {len(found)} 行：{self.shown(sent.printed.strip())}")

    def test_refusal_ends_with_the_blocked_line_and_that_line_alone_can_be_posted(self):
        """验收：拒发的输出最后有 `BLOCKED 密钥扫描拦下：<规则名>` 那一行；只有这一行的评论能发出去。
        要做的事 7：另有一行改法，举例只写「一个令牌」。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        cases = {
            "一种规则": (note(leak_line(github), at=3), [github_rule]),
            "两种规则": (note(leak_line(github), at=2) + leak_line(gitlab) + "\n", [github_rule, gitlab_rule]),
        }
        for label, (body, rules) in cases.items():
            with self.subTest(命中=label):
                sent = self.send(["issue", "comment", "12", "--body", body], gitleaks=self.gitleaks)
                self.assert_secret_refusal(sent, [], label, NOTE_ROWS)
                last = [row for row in sent.printed.splitlines() if row.strip()][-1]
                way_out = re.search(r"BLOCKED 密钥扫描拦下：(.*)$", last)
                if way_out is None or not all(rule in way_out[1] for rule in rules):
                    self.fail(f"{label}：输出的最后一行要给出路 `BLOCKED 密钥扫描拦下：<规则名>`，规则名是 "
                              f"{'、'.join(rules)}。实际最后一行：{self.shown(last)}")
                self.assertIn("一个令牌", sent.printed, f"{label}：要有一行改法，举例只写「一个令牌」")
                # 照提示发一条只有这一行的评论：能发出去。
                argv = ["issue", "comment", "12", "--body", way_out[0]]
                self.assert_forwarded(self.send(argv, gitleaks=self.gitleaks), argv, b"", "只有出路那一行的评论")
        with self.subTest(命中="照单子上的写法手写那一行（保持）"):
            argv = ["issue", "comment", "12", "--body", f"BLOCKED 密钥扫描拦下：{github_rule}"]
            self.assert_forwarded(self.send(argv, gitleaks=self.gitleaks), argv, b"", "只有出路那一行的评论")

    def test_hits_are_reported_by_the_segment_they_came_from_and_the_line_inside_it(self):
        """要做的事 1、7：各段拼成一份交给 gitleaks，自己记住每一行属于哪一段；报的是「来自哪里」和那一段里的
        第几行，和隐私扫描同一套说法。"""
        github, github_rule = self.token("github")
        gitlab, gitlab_rule = self.token("gitlab")
        padded = self.write("padded-body.md", note() + "\n\n\n")
        broken = self.write("vendor-log.txt", b"caf\xe9 \xff\xfe\n" + note(leak_line(github), at=3).encode("utf-8"))
        long_rows = [f"第 {number} 批：{NOTE_ROWS[1 + number % 4]}" for number in range(1, 1001)]
        long_rows[989] = leak_line(gitlab)
        long_body = "\n".join(long_rows) + "\n"
        if not 64 * 1024 < len(long_body.encode("utf-8")) <= TEXT_LIMIT:
            self.fail("夹具不对：那份长正文要比 64 KiB 长、又不超过一次能发的上限")
        issues = "repos/acme/storefront/issues"
        self.check_refusals({
            "标题一行、末尾没有换行，假令牌在正文第 4 行": (
                ["issue", "create", "--title", NOTE_TITLE, "--body", note(leak_line(github), at=4)], b"",
                [(github_rule, "--body", 4)], (*NOTE_ROWS, NOTE_TITLE)),
            "正文文件末尾有三个空行，假令牌在后面的标题里": (
                ["issue", "create", "--body-file", str(padded), "--title", leak_title(gitlab)], b"",
                [(gitlab_rule, "--title", 1)], (*NOTE_ROWS, padded.name)),
            "标题和正文各有一串": (
                ["pr", "create", "--title", leak_title(gitlab), "--body", note(leak_line(github), at=2)], b"",
                [(gitlab_rule, "--title", 1), (github_rule, "--body", 2)], NOTE_ROWS),
            "正文是 CRLF 换行": (
                ["issue", "comment", "12", "--body-file", "-"],
                note(leak_line(github), at=5).replace("\n", "\r\n").encode("utf-8"),
                [(github_rule, "--body-file", 5)], NOTE_ROWS),
            "文件里有不是 UTF-8 的字节，假令牌在第 4 行": (
                ["issue", "comment", "12", "--body-file", str(broken)], b"",
                [(github_rule, "--body-file", 4)], (*NOTE_ROWS, broken.name)),
            "正文一千行，假令牌在第 990 行": (
                ["issue", "comment", "12", "--body-file", "-"], long_body.encode("utf-8"),
                [(gitlab_rule, "--body-file", 990)], NOTE_ROWS[1:]),
        })
        self.check_refusals({
            "gh api 三个字段，假令牌在最后一个字段的第 4 行": (
                ["api", issues, "-f", "title=" + NOTE_TITLE, "-f", "milestone=1.42.0",
                 "-f", "body=" + note(leak_line(gitlab), at=4)], b"",
                [(gitlab_rule, "--raw-field body", 4)], (*NOTE_ROWS, NOTE_TITLE)),
        }, exact=False)


# ═══ 用真 gitleaks：开头像二进制文件的文字 ═══════════════════════════════════════

# gitleaks 8.30.1 的 stdin 用法先看送来的头一块像不像某种二进制文件，像就整份不查：退出 0、报告是空表、日志里是
# `scanned ~0 bytes`。它认的写法里能用键盘打出来的有下面这些：说法 → 打头的文字，都是正常会写出来的字。
BINARY_LOOKING_STARTS = {
    "SQLite": "SQLite 备份脚本的记录",
    "MZ": "MZ 开头的安装包校验不过",
    "FWS": "FWS 格式的旧动画转换记录",
    "CWS": "CWS 上架审核的记录",
    "BZh": "BZh 开头的压缩包解不开",
    "%PDF": "%PDF 开头的附件打不开",
    "%!": "%! 开头的打印任务卡住了",
    "LZIP": "LZIP 归档的校验记录",
    "MSCF": "MSCF 安装包的签名记录",
    "ISc(": "ISc( 开头的安装包解不开",
    "{\\rtf": "{\\rtf1 开头的文档转换记录",
    "!<arch>": "!<arch> 开头的静态库链接不上",
    "Cr24": "Cr24 扩展包的上架记录",
    # 这一种还要第 4 个字节是换行、第 37 个字节是 p：一行 dex，一行 31 个等号，下一行以 p 打头。
    "dex": "dex\n" + "=" * 31 + "\npackages 清单照原样贴在下面。",
}
# 不在开头、在固定位置上认的两种：（按 UTF-8 的字节从 0 数第几个字节起, 那几个字）。
BINARY_MARKERS_AT_AN_OFFSET = ((128, "DICM"), (257, "ustar"))
# 一段文字放进命令的四种位置。
TEXT_PLACES = ("标题", "正文", "--body-file 指的文件", "标准输入")


def marker_text(offset, marker):
    """打头的几行，按 UTF-8 的字节从 0 数，第 offset 个字节起正好是 marker：一行说明，一行凑数的分隔线，
    再是 marker 打头的一行。"""
    first = "导出记录的附录"
    rule = "-" * (offset - len(first.encode("utf-8")) - 2)
    return f"{first}\n{rule}\n{marker} 打头的那一段照原样贴在下面。"


def rotated_place(index, start):
    """第 index 段文字轮到四种位置里的哪一种；不止一行的文字放不进标题，改放正文。"""
    where = TEXT_PLACES[index % len(TEXT_PLACES)]
    return "正文" if where == "标题" and "\n" in start else where


class RealGitleaksBinaryLookingTextTest(RealGitleaksCase):
    """要做的事 6 的同一个意思：gitleaks 没有真的读过的文字不放行；开头像二进制文件的干净文字照常查、照常发。
    带假令牌的每段文字先直接跑真 gitleaks 核对「原样喂给它，里面的假令牌查不出来」，再看外发拦截照样拦、报对地方。
    开头和位置不是每一对都发：文字取到以后走的是同一条路，开头是什么只有 gitleaks 在乎。每种开头至少发一次，
    轮着放四种位置；排在最前的 SQLite 四种位置都发。"""

    def assert_unread_as_is(self, text, what):
        """夹具：text 里有一串真 gitleaks 认得的假令牌，原样喂给它却一处都不报——它整份没查。"""
        if self.raw(text) != []:
            self.fail(f"夹具不对：{what}，原样喂给真 gitleaks 时它应当整份不查、认不出里面的假令牌")

    def refusals(self, label, start, leak, rule, at, name, places):
        """start 打头、后面接一段发布记录（leak 插成记录的第 at 行），在 places 的每种位置上各发一次：
        都要拒发，报对来自哪里和第几行。"""
        rest = note(leak, at=at)
        self.assert_unread_as_is(start + "\n" + rest, label)
        rows = {}
        for where in places:
            argv, stdin, option, segment = self.place(where, start, rest, name)
            rows[f"{label}，放在{where}"] = (argv, stdin, [(rule, option, line_of(segment, leak))],
                                          (*NOTE_ROWS, max(start.split("\n"), key=len), name))
        self.check_refusals(rows)

    def test_fake_token_after_a_binary_looking_start_is_refused(self):
        """标题、正文、`--body-file` 指的文件、标准输入以这些字开头，后面带假令牌：拒发，退出 3，报对来自哪里和
        第几行。标题以这些字开头时假令牌在后面的正文里；另有一行假令牌就在打头的那一行里。"""
        tokens = (self.token("github"), self.token("gitlab"))
        for index, (name, start) in enumerate(BINARY_LOOKING_STARTS.items()):
            token, rule = tokens[index % 2]
            places = TEXT_PLACES if index == 0 else (rotated_place(index, start),)
            with self.subTest(开头=name):
                self.refusals(f"{name} 打头的文字", start, leak_line(token), rule, 1 + index % 6,
                              f"binary-looking-{index + 1}.md", places)
        with self.subTest(开头="SQLite", 假令牌="就在打头的那一行里"):
            token, rule = tokens[0]
            body = f"{BINARY_LOOKING_STARTS['SQLite']}：登录用的 {token} 过期了\n" + note()
            self.assert_unread_as_is(body, "假令牌就在 SQLite 打头的那一行里")
            self.check_refusals({"假令牌就在 SQLite 打头的那一行里": (
                ["issue", "comment", "12", "--body", body], b"", [(rule, "--body", 1)], NOTE_ROWS)})

    def test_fake_token_is_caught_when_the_marker_sits_at_an_offset(self):
        """不只看开头：第 128 个字节起是 DICM、第 257 个字节起是 ustar 的文字，真 gitleaks 同样整份不查。带假令牌：
        拒发，报对来自哪里和第几行。位置是对送去查的整份文字算的，所以只用单独一段文字的命令。"""
        tokens = (self.token("github"), self.token("gitlab"))
        for index, (offset, marker) in enumerate(BINARY_MARKERS_AT_AN_OFFSET):
            token, rule = tokens[index % 2]
            with self.subTest(位置=offset, 字样=marker):
                self.refusals(f"第 {offset} 个字节起是 {marker} 的文字", marker_text(offset, marker),
                              leak_line(token), rule, 2 + index, f"marker-at-{offset}.md", TEXT_PLACES[1:])

    def test_clean_text_with_a_binary_looking_start_is_read_and_forwarded_untouched(self):
        """同样开头的干净文字：放行，替身 gh 收到的参数和标准输入与原来一字不差。放行之前 gitleaks 要真的读过它：
        把外发拦截交给 gitleaks 的那一份接上一行假令牌，再直接喂给真 gitleaks，认得出才算读过。固定位置上有那两种
        字样的干净文字同一条规矩。这些开头和位置真 gitleaks 原样不查，由上面两条核对。gitleaks 是真的，外面套一层
        只记调用的壳。"""
        wrapper, log = self.gitleaks_stub(real=str(self.gitleaks))
        token, rule = self.token()
        leak = ("\n" + leak_line(token) + "\n").encode("utf-8")
        starts = {f"{name} 打头": start for name, start in BINARY_LOOKING_STARTS.items()}
        starts.update({f"第 {offset} 个字节起是 {marker}": marker_text(offset, marker)
                       for offset, marker in BINARY_MARKERS_AT_AN_OFFSET})
        for index, (label, start) in enumerate(starts.items()):
            where = rotated_place(index, start)
            what = f"{label}的干净文字，放在{where}"
            with self.subTest(开头=label, 位置=where):
                argv, stdin, _option, _segment = self.place(where, start, note(), f"clean-{index + 1}.md")
                log.unlink(missing_ok=True)
                sent = self.send(argv, stdin=stdin, gitleaks=wrapper)
                self.assert_forwarded(sent, argv, stdin, what)
                self.assert_nothing_left(what)
                fed = bytes.fromhex(self.assert_scanned_once(log, what)["stdin"])
                if rule not in [name for name, _line in self.raw(fed + leak)]:
                    self.fail(f"{what}：放行之前 gitleaks 要真的读过这段文字。把外发拦截交给它的那一份接上一行"
                              "假令牌再喂给真 gitleaks，它却认不出：那一份它整份没查")


# ═══ 用真 gitleaks：分块读的切口 ═══════════════════════════════════════

# gitleaks 8.30.1 的 stdin 用法把送来的文字一块一块读，各块分开查，块和块不重叠：跨在切口上的密钥两边都认不出。
# 读到的一块不是以空行收尾时，它接着读到下一处空行为止；连着这么多个字节没有空行就在那里硬切。
HARD_CUT = 25_000
# 一份文字的四种发法 → TEXT_PLACES 里的哪一种位置。标题加正文时文字的头一行当标题、其余当正文。
WAYS_TO_SEND = {"--body": "正文", "--body-file 文件": "--body-file 指的文件", "标准输入": "标准输入", "标题加正文": "标题"}


class RealGitleaksChunkCutTest(RealGitleaksCase):
    """同一份文字原样整份喂给固定版本的 gitleaks 查得出的假密钥，经外发拦截也要拒发，不因为垫字、拼接或 gitleaks
    分块读而漏。每份文字先核对夹具：整份一块喂给真 gitleaks 正好报这一处；从要卡的那个切口切开，两半它都认不出。
    每条用例的头一份文字四种发法都发，第二份只发一种。四种发法送去查的是同一份文字。
    #48 改的期望：外发拦截带上仓库的规则以后，报出的是真 gitleaks 用仓库的规则整份一块查出来的那几处，一处不多、
    一处不少。带口令的旧式 PEM 私钥除了头一行那一处（默认规则的 private-key），仓库补的「只有 END 行的 PEM」那条
    还会在块里的说明行上另报一处；「从切口切开两半都认不出」仍只对默认规则核对，仓库补的规则本来就认半截私钥。"""

    def refusals(self, label, text, hit_row, rule, name, ways, also=()):
        """text 照 ways 里的每种发法各发一次：都要拒发，报对 hit_row 那一行来自哪里、第几行；仓库的规则在同一份
        文字里另报的几处也要在，别的不许有。"""
        at = line_of(text, hit_row)
        if self.raw(text, whole=True) != [(rule, at)]:
            self.fail(f"夹具不对：{label}，整份一块喂给真 gitleaks 时它应当正好在那一行报一处 {rule}")
        expected = self.repo(text, whole=True)
        if (rule, at) not in expected:
            self.fail(f"夹具不对：{label}，用仓库的规则整份一块喂给真 gitleaks 时，那一行的 {rule} 应当还在")
        first, rest = text.split("\n", 1)
        rows = {}
        for way in ways:
            argv, stdin, option, segment = self.place(WAYS_TO_SEND[way], first, rest, name)
            shift = at - line_of(segment, hit_row)  # 标题加正文时正文从全文的第 2 行起
            rows[f"{label}，{way}"] = (argv, stdin, [(found, option, line - shift) for found, line in expected],
                                      (first, name, *NOTE_ROWS[1:], *also))
        self.check_refusals(rows)

    def test_private_key_block_whose_blank_line_is_the_first_in_the_text_is_refused(self):
        """私钥块里的空行是全文第一处空行：前面的文字没有空行，gitleaks 往后找空行正好停在块里，把块切成两半。
        格式里自带空行的两种私钥块各一份。"""
        opening = ("备份机上的那一把导出来了，原样贴在下面。", NOTE_ROWS[2])
        closing = "导出的时间是周五下午，导完没有再改过。"
        blocks = {
            "PGP 私钥块": ("pgp", tuple(WAYS_TO_SEND)),
            "带口令的旧式 PEM 私钥": ("pem", ("标准输入",)),
        }
        for label, (kind, ways) in blocks.items():
            with self.subTest(私钥块=label):
                block, rule = self.key_block(kind)
                text = "\n".join((*opening, *block, closing)) + "\n"
                if text.split("\n").index("") != len(opening) + block.index(""):
                    self.fail(f"夹具不对：{label} 里的那行空行应当是全文第一处空行")
                self.refusals(f"{label}里的空行是全文第一处空行", text, block[0], rule, f"exported-{kind}.md", ways,
                              (block[0], block[-1]))

    def test_private_key_block_after_the_first_blank_line_and_past_4096_bytes_is_refused(self):
        """私钥块在全文第一处空行之后、离开头超过 4096 字节：第一处空行很靠前，后面是几千字节没有空行的流水，
        再往后才是私钥块。gitleaks 从第一处空行接着读，下一次停下来找空行又停在块里。"""
        opening = ("这几批的流水和备份机上的那一把一起导出来了。", NOTE_ROWS[2], "")
        closing = "导出的时间是周五下午，导完没有再改过。"
        blocks = {
            "第一处空行往后 6000 字节是 PGP 私钥块": ("pgp", 6_000, tuple(WAYS_TO_SEND)),
            "第一处空行往后 9000 字节是带口令的旧式 PEM 私钥": ("pem", 9_000, ("--body-file 文件",)),
        }
        for label, (kind, filler, ways) in blocks.items():
            with self.subTest(私钥块=label):
                block, rule = self.key_block(kind)
                text = "\n".join(opening) + "\n" + ledger(filler) + "\n".join((*block, closing)) + "\n"
                rows = text.split("\n")
                if rows.index("") != len(opening) - 1 or rows[:rows.index(block[0])].count("") != 1 \
                        or text.encode("utf-8").index(block[0].encode("utf-8")) <= 4096:
                    self.fail(f"夹具不对：{label}，块前面应当只有靠前的那一处空行，块离开头应当超过 4096 字节")
                self.refusals(label, text, block[0], rule, f"ledger-with-{kind}.md", ways, (block[0], block[-1]))

    def test_fake_token_across_byte_25000_of_a_long_text_without_blank_lines_is_refused(self):
        """没有空行的长文字里假令牌压在第 25,000 个字节上：三万字节的流水，从头到尾没有空行，gitleaks 找不到空行
        就在第 25,000 个字节处硬切，令牌一半在前一块、一半在后一块。"""
        size = 30_000
        first = "预发环境的盘点流水（节选）"
        cases = {
            "假令牌从第 24,980 个字节起": ("github", 24_980, tuple(WAYS_TO_SEND)),
            "另一种假令牌从第 24,990 个字节起": ("gitlab", 24_990, ("标题加正文",)),
        }
        for label, (kind, at, ways) in cases.items():
            with self.subTest(位置=label):
                token, rule = self.token(kind)
                leak = leak_line(token)
                head = first + "\n"
                before = at - len(leak.split(token)[0].encode("utf-8")) - len(head.encode("utf-8"))
                text = head + ledger(before) + leak + "\n"
                text += ledger(size - len(text.encode("utf-8")), first=501)
                data = text.encode("utf-8")
                if data.index(token.encode("utf-8")) != at or len(data) != size or "\n\n" in text:
                    self.fail(f"夹具不对：{label}，文字应当正好 {size} 字节、没有空行，假令牌从第 {at} 个字节起")
                if any(self.raw(half, whole=True) != [] for half in (data[:HARD_CUT], data[HARD_CUT:])):
                    self.fail(f"夹具不对：{label}，从第 {HARD_CUT} 个字节切开，两半真 gitleaks 都应当认不出")
                self.refusals(f"三万字节没有空行的流水，{label}", text, leak, rule, f"ledger-{at}.md", ways)

    def test_every_private_key_block_in_a_text_right_at_the_limit_is_reported(self):
        """正好到上限的一份文字，里面每一处空行都在私钥块里：gitleaks 不管在这份文字的哪里停下来找空行，找到的
        都在某个块里，那一块就漏。八块都要报，各报在自己的头一行。不超过上限的文字要整份一块查，说的就是这个。"""
        blocks = [self.key_block(kind)[0] for kind in ("pgp", "pem")]
        parts = ["备份机上各把钥匙的导出记录，连同这几批的流水。\n"]
        for index in range(8):
            parts.append(ledger(11_000, first=1 + 200 * index))
            parts.append("\n".join(blocks[index % 2]) + "\n")
        parts.append(ledger(TEXT_LIMIT - sum(len(part.encode("utf-8")) for part in parts), first=2001))
        text = "".join(parts)
        heads = [number for number, row in enumerate(text.split("\n"), 1) if row in (blocks[0][0], blocks[1][0])]
        expected = self.repo(text, whole=True)
        if len(text.encode("utf-8")) != TEXT_LIMIT or len(heads) != 8 \
                or self.raw(text, whole=True) != [(PRIVATE_KEY_RULE, number) for number in heads] \
                or not {(PRIVATE_KEY_RULE, number) for number in heads} <= set(expected):
            self.fail(f"夹具不对：这份文字应当正好 {TEXT_LIMIT} 字节，整份一块喂给真 gitleaks 时八个私钥块各报一处"
                      "（用仓库的规则查，这八处也都在）")
        body = self.write("exported-keys.md", text)
        self.check_refusals({"正好到上限的文字里有八个私钥块": (
            ["issue", "comment", "12", "--body-file", str(body)], b"",
            [(rule, "--body-file", number) for rule, number in expected],
            (body.name, *NOTE_ROWS[1:], *(block[edge] for block in blocks for edge in (0, -1))))})


# ═══ 用替身 gitleaks：找工具 ═══════════════════════════════════════


class GitleaksLookupTest(SecretScanCase):
    """要做的事 2、6：先看 ORCBOARD_GITLEAKS，再看固定的缓存位置，不从 PATH 里找；两种来源都核对版本；
    找不到就拒发，打印一行固定的提示。"""

    def comment(self):
        return ["issue", "comment", "12", "--body", note()]

    def test_missing_gitleaks_refuses_with_one_fixed_install_hint(self):
        """验收：没设 ORCBOARD_GITLEAKS、缓存位置也没有：拒发，退出 3，输出是那行固定提示，里面没有绝对路径。
        HOME 和 XDG_CACHE_HOME 都换成了临时目录，测不到本机真装着的那份。"""
        argv = self.comment()
        on_path, path_log = self.gitleaks_stub()
        plain, _ = self.gitleaks_stub()
        plain.chmod(0o644)
        garbage = self.tmp / "gitleaks-garbage" / "gitleaks"
        garbage.parent.mkdir()
        garbage.write_bytes(b"\x00\x01 not a program \x02\x03\n")
        garbage.chmod(0o755)
        search = os.pathsep.join([str(on_path.parent), *path_without_shims()])
        cases = {
            "没设 ORCBOARD_GITLEAKS，缓存位置也没有": {},
            "ORCBOARD_GITLEAKS 指向不存在的文件": {"gitleaks": self.tmp / "nowhere" / "gitleaks"},
            "ORCBOARD_GITLEAKS 指向不能执行的文件": {"gitleaks": plain},
            "ORCBOARD_GITLEAKS 指向起不来的文件": {"gitleaks": garbage},
            "PATH 上另有一个 gitleaks（不从 PATH 里找）": {"extra": {"PATH": search}},
        }
        for label, how in cases.items():
            with self.subTest(情形=label):
                sent = self.send(argv, **how)
                self.assert_tool_refusal(sent, label, NOTE_ROWS)
                self.assertEqual(calls_in(path_log, "scan"), [], f"{label}：用了 PATH 上的 gitleaks")
        with self.subTest(情形="提示是固定的：换一个家目录和缓存目录，一个字都不变"):
            elsewhere = self.tmp / "another-home"
            (elsewhere / "cache").mkdir(parents=True)
            first = self.send(argv)
            second = self.send(argv, extra={"HOME": str(elsewhere), "XDG_CACHE_HOME": str(elsewhere / "cache")})
            self.assert_tool_refusal(first, "没设 ORCBOARD_GITLEAKS，缓存位置也没有", NOTE_ROWS)
            self.assertEqual(self.shown(first.printed), self.shown(second.printed), "提示里不许有随环境变的内容")
        # 保持：不发布文字的命令不查密钥，没有 gitleaks 也照常转发。
        with self.subTest(情形="只读的命令不受影响（保持）"):
            self.assert_forwarded(self.send(["issue", "view", "12"]), ["issue", "view", "12"], b"", "gh issue view")

    def test_pinned_gitleaks_in_the_cache_location_is_found_after_the_environment_variable(self):
        """要做的事 2 和真实数据：固定版本装在 `${XDG_CACHE_HOME:-~/.cache}/orcboard/gitleaks/<版本>/gitleaks`，
        版本号就是 tools/get_gitleaks.py 的 VERSION；先看 ORCBOARD_GITLEAKS，再看这个位置；这个位置上的也核对版本。"""
        argv = self.comment()
        other = self.pinned + "0"

        def world(name):
            home, cache = self.tmp / name / "home", self.tmp / name / "cache"
            home.mkdir(parents=True)
            cache.mkdir()
            return home, cache

        with self.subTest(位置="XDG_CACHE_HOME 下的固定位置"):
            home, cache = world("xdg")
            _, log = self.gitleaks_stub(at=self.cache_place(cache, self.pinned))
            sent = self.send(argv, extra={"HOME": str(home), "XDG_CACHE_HOME": str(cache)})
            self.assert_forwarded(sent, argv, b"", "缓存位置上有固定版本")
            self.assert_scanned_once(log, "缓存位置上有固定版本")
        for label, extra, drop in (("没设 XDG_CACHE_HOME", {}, ("XDG_CACHE_HOME",)),
                                   ("XDG_CACHE_HOME 是空的", {"XDG_CACHE_HOME": ""}, ())):
            with self.subTest(位置=f"{label}时在家目录的 .cache 下"):
                home, _ = world("home-" + ("unset" if drop else "empty"))
                _, log = self.gitleaks_stub(at=self.cache_place(home / ".cache", self.pinned))
                sent = self.send(argv, extra={"HOME": str(home), **extra}, drop=drop)
                self.assert_forwarded(sent, argv, b"", f"{label}，家目录的 .cache 下有固定版本")
                self.assert_scanned_once(log, f"{label}，家目录的 .cache 下有固定版本")
        with self.subTest(位置="环境变量和缓存位置都有：用环境变量指的那个"):
            home, cache = world("both")
            named, named_log = self.gitleaks_stub()
            _, cached_log = self.gitleaks_stub(at=self.cache_place(cache, self.pinned))
            sent = self.send(argv, gitleaks=named, extra={"HOME": str(home), "XDG_CACHE_HOME": str(cache)})
            self.assert_forwarded(sent, argv, b"", "环境变量和缓存位置都有")
            self.assert_scanned_once(named_log, "环境变量指的那个")
            self.assertEqual(calls_in(cached_log, "scan"), [], "环境变量设了，还是用了缓存位置上的那个")
        with self.subTest(位置="缓存位置上的那个答的版本不对"):
            home, cache = world("wrong-version")
            _, log = self.gitleaks_stub(at=self.cache_place(cache, self.pinned), version=other)
            sent = self.send(argv, extra={"HOME": str(home), "XDG_CACHE_HOME": str(cache)})
            self.assert_tool_refusal(sent, "缓存位置上的那个答的版本不对", NOTE_ROWS)
            self.assertEqual(calls_in(log, "scan"), [], "版本不对的 gitleaks 不许拿来扫")
        with self.subTest(位置="缓存里只有别的版本号的目录"):
            home, cache = world("other-directory")
            _, log = self.gitleaks_stub(at=self.cache_place(cache, other), version=other)
            sent = self.send(argv, extra={"HOME": str(home), "XDG_CACHE_HOME": str(cache)})
            self.assert_tool_refusal(sent, "缓存里只有别的版本号的目录", NOTE_ROWS)
            self.assertEqual(calls_in(log, "scan"), [], "别的版本目录里的 gitleaks 不许拿来扫")

    def test_gitleaks_of_another_version_named_by_the_environment_is_refused(self):
        """验收：ORCBOARD_GITLEAKS 指向一个版本不对的替身：拒发。替身会答 `version`。对照行答的是固定的版本，
        同一段文字照常放行，所以拒的是版本。"""
        argv = self.comment()
        major, minor, patch = self.pinned.split(".")
        with self.subTest(版本="固定的版本（对照）"):
            stub, log = self.gitleaks_stub()
            sent = self.send(argv, gitleaks=stub)
            self.assert_forwarded(sent, argv, b"", "版本对的替身")
            self.assert_scanned_once(log, "版本对的替身")
            self.assertTrue(calls_in(log, "version"), "用之前要问一次版本")
        wrong = {
            "下一个补丁版本": {"version": f"{major}.{minor}.{int(patch) + 1}"},
            "后面多一位数字": {"version": self.pinned + "0"},
            "前面多一位数字": {"version": "1" + self.pinned},
            "什么都不答": {"version": ""},
            "答对了版本但问版本时以 1 退出": {"version": self.pinned, "version_exit": 1},
        }
        for label, how in wrong.items():
            with self.subTest(版本=label):
                stub, log = self.gitleaks_stub(**how)
                sent = self.send(argv, gitleaks=stub)
                self.assert_tool_refusal(sent, f"替身的版本：{label}", NOTE_ROWS)
                self.assertEqual(calls_in(log, "scan"), [], "版本不对的 gitleaks 不许拿来扫")

    def test_wrong_version_named_by_the_environment_does_not_fall_back_to_the_cache(self):
        """ORCBOARD_GITLEAKS 指的那一份版本不对时直接拒发，不退回缓存位置上的那一份，哪怕缓存里的是固定的版本。
        对照行不设环境变量，同一个缓存位置上的那一份照常拿来用，所以拒的是环境变量指的那一份。"""
        argv = self.comment()
        _, cached_log = self.gitleaks_stub(at=self.cache_place(self.cache, self.pinned))
        with self.subTest(环境变量="没设（对照）"):
            sent = self.send(argv)
            self.assert_forwarded(sent, argv, b"", "只有缓存位置上的那一份")
            self.assert_scanned_once(cached_log, "只有缓存位置上的那一份")
        with self.subTest(环境变量="指的那一份版本不对"):
            cached_log.unlink(missing_ok=True)
            named, named_log = self.gitleaks_stub(version=self.pinned + "0")
            sent = self.send(argv, gitleaks=named)
            self.assert_tool_refusal(sent, "环境变量指的那一份版本不对，缓存位置上有固定的版本", NOTE_ROWS)
            self.assertEqual(calls_in(named_log, "scan"), [], "版本不对的 gitleaks 不许拿来扫")
            self.assertEqual(calls_in(cached_log, "scan"), [],
                             "环境变量指的那一份版本不对时不退回缓存位置上的那一份")


# ═══ 用替身 gitleaks：跑工具 ═══════════════════════════════════════


class GitleaksRunTest(SecretScanCase):
    """要做的事 1、3、4、6：一次发送起一次；带隐去参数、专用的退出码、不认放行标记；在新建的空临时目录里跑，
    用完删掉；工具出错不放行。"""

    def comment(self):
        return ["issue", "comment", "12", "--body", note()]

    def test_gitleaks_that_fails_is_a_refusal(self):
        """验收：gitleaks 替身以「不是 0 也不是命中」的码退出，或退出 0 但日志里有 ERR：拒发。
        要做的事 3、6：日志里有 FTL 也算出错，它起不来也算；都打印那行固定的提示，不原样转出 gitleaks 的输出。
        #48 要做的事 6：「退出 0，日志里有 ERR／FTL」那三行的替身日志里同时有一行 `scanned ~94 bytes`、报告是空表。
        这样「没真读过文字不算干净」那条判断兜不住它们，拒发只能靠「日志里有 ERR 就算出错」这一条；把那条判断
        去掉，这三行就变红。"""
        argv = self.comment()
        with self.subTest(结局="退出 0，日志干净（对照）"):
            stub, log = self.gitleaks_stub()
            sent = self.send(argv, gitleaks=stub)
            self.assert_forwarded(sent, argv, b"", "替身扫完说干净")
            self.assert_scanned_once(log, "替身扫完说干净")
        failures = {
            "以不是 0 也不是命中的码退出，打一行 FTL": {
                "exit": "other", "stderr": "12:37PM FTL unable to load gitleaks config, err: permission denied"},
            "以 126 退出（不认识的参数）": {"exit": 126, "stderr": "Error: unknown flag: --ignore-gitleaks-allow"},
            "被信号杀掉": {"exit": "signal"},
            "退出 0，日志里有 ERR": {"stderr": "12:37PM ERR failed to scan the input stream\n" + CLEAN_LOG},
            "退出 0，日志里的 ERR 前面没有时间": {"stderr": "ERR failed to scan the input stream\n" + CLEAN_LOG},
            "退出 0，日志里有 FTL": {"stderr": "12:37PM FTL failed to scan the input stream\n" + CLEAN_LOG},
        }
        for label, how in failures.items():
            if label.startswith("退出 0") and not re.search(r"\bscanned ~[1-9]\d* bytes\b", how["stderr"]):
                self.fail(f"夹具不对：{label}，替身的日志里要有一行 scanned ~N bytes（N 大于 0）")
        own = ("unable to load", "permission denied", "unknown flag", "failed to scan")
        for label, how in failures.items():
            with self.subTest(结局=label):
                stub, log = self.gitleaks_stub(**how)
                sent = self.send(argv, gitleaks=stub)
                self.assert_tool_refusal(sent, f"gitleaks {label}", (*NOTE_ROWS, *own))
                self.assert_scanned_once(log, f"gitleaks {label}")
        with self.subTest(结局="核对过版本以后起不来了"):
            stub, log = self.gitleaks_stub(vanish=True)
            sent = self.send(argv, gitleaks=stub)
            self.assert_tool_refusal(sent, "gitleaks 核对过版本以后起不来了", NOTE_ROWS)
            self.assertFalse(stub.exists(), "夹具不对：替身答完版本应当已经把自己删掉")
        with self.subTest(结局="以命中的码退出，却没交报告"):
            stub, log = self.gitleaks_stub(exit="leaks")
            sent = self.send(argv, gitleaks=stub)
            self.assert_refused(sent, "gitleaks 说有命中却没交报告")
            self.assert_prints_nothing_private(sent, "gitleaks 说有命中却没交报告", NOTE_ROWS)

    def test_empty_report_counts_as_clean_only_when_gitleaks_read_the_text(self):
        """gitleaks 把送来的文字整份当成二进制文件跳过时，同样是退出 0、报告空表、日志里没有 ERR，只是日志写着
        `scanned ~0 bytes`。这不算查过：拒发，打印那行固定的提示。日志里没写读了多少的同样不算。
        对照行的日志写着读了 94 个字节，照常放行。"""
        argv = self.comment()
        with self.subTest(日志="scanned ~94 bytes（对照）"):
            stub, log = self.gitleaks_stub(stderr=CLEAN_LOG)
            sent = self.send(argv, gitleaks=stub)
            self.assert_forwarded(sent, argv, b"", "替身说读了 94 个字节、没有命中")
            self.assert_scanned_once(log, "替身说读了 94 个字节、没有命中")
        unread = {
            "scanned ~0 bytes": SKIPPED_LOG,
            "没写读了多少": "12:37PM INF no leaks found",
        }
        for label, stderr in unread.items():
            with self.subTest(日志=label):
                stub, log = self.gitleaks_stub(stderr=stderr)
                sent = self.send(argv, gitleaks=stub)
                self.assert_tool_refusal(sent, f"gitleaks 退出 0、报告空表，日志{label}", (*NOTE_ROWS, "scanned"))
                self.assert_scanned_once(log, f"gitleaks 退出 0、报告空表，日志{label}")

    def test_text_over_the_limit_is_refused_and_gh_is_never_called(self):
        """这一次要发的全部文字超过能整份一块查的上限（TEXT_LIMIT 字节）：干净的也拒发，退出 3，真的 gh 一次都不调，
        提示里叫人拆成几条分开发，不带出文字和文件名。多一个字节就算超过；标题和正文各自不到上限、合起来超过的
        一样。对照行正好到上限：照常交给 gitleaks 查一遍，照原样放行。"""
        title = "预发环境的盘点流水（全量）"
        with self.subTest(文字="正好到上限（对照）"):
            stub, log = self.gitleaks_stub()
            argv = ["issue", "comment", "12", "--body-file", str(self.write("ledger-full.md", ledger(TEXT_LIMIT)))]
            sent = self.send(argv, gitleaks=stub)
            self.assert_forwarded(sent, argv, b"", "正好到上限的干净文字")
            self.assert_scanned_once(log, "正好到上限的干净文字")
        over = ledger(TEXT_LIMIT + 1)
        too_long = self.write("ledger-too-long.md", over)
        rows = {
            "--body 多一个字节": (["pr", "comment", "7", "--body", over], b""),
            "--body-file 指的文件多一个字节": (["issue", "comment", "12", "--body-file", str(too_long)], b""),
            "标准输入多一个字节": (["issue", "comment", "12", "--body-file", "-"], over.encode("utf-8")),
            "标题和正文各自不到上限，合起来超过": (
                ["issue", "create", "--title", title, "--body", ledger(TEXT_LIMIT + 1 - len(title.encode("utf-8")))],
                b""),
        }
        for label, (argv, stdin) in rows.items():
            with self.subTest(文字=label):
                stub, _log = self.gitleaks_stub()
                sent = self.send(argv, stdin=stdin, gitleaks=stub)
                if PRIVACY_HEADER in sent.printed:
                    self.fail(f"夹具不对：{label} 的文字被隐私扫描拦下了，测不到上限")
                self.assert_refused(sent, f"干净的文字，{label}")
                self.assertIn("拆", sent.printed, f"{label}：提示里要叫人拆成几条分开发")
                self.assert_prints_nothing_private(sent, label, (*NOTE_ROWS[1:], title, too_long.name))

    def test_whitespace_only_text_does_not_start_gitleaks(self):
        """验收：只有空白的文字：不起 gitleaks，放行（现有行为：空文字不扫）。对照行的文字不是空白，要起一次。"""
        with self.subTest(文字="不是空白（对照）"):
            stub, log = self.gitleaks_stub()
            argv = self.comment()
            sent = self.send(argv, gitleaks=stub)
            self.assert_forwarded(sent, argv, b"", "不是空白的文字")
            self.assert_scanned_once(log, "不是空白的文字")
        blank = {
            "--body 里只有空格、制表符和换行": (["issue", "comment", "12", "--body", "  \n\t \n"], b""),
            "标准输入里只有空行": (["issue", "comment", "12", "--body-file", "-"], b"\n\n   \n"),
            "命令没有带文字": (["issue", "close", "12"], b""),
        }
        for label, (argv, stdin) in blank.items():
            with self.subTest(文字=label + "（保持）"):
                stub, log = self.gitleaks_stub()
                sent = self.send(argv, stdin=stdin, gitleaks=stub)
                self.assert_forwarded(sent, argv, stdin, label)
                self.assertEqual(calls_in(log), [], f"{label}：不起 gitleaks，连版本都不问")

    def test_one_send_starts_gitleaks_once(self):
        """验收：`--input` 的 JSON 里有 50 个字符串：gitleaks 只被起一次（替身记次数）。
        要做的事 1：一次发送只起一次，各段拼成一份；多个字段、标题加正文也一样。"""
        labels = [f"盘点批次-{index:02d}" for index in range(1, 49)]
        payload = self.write("new-issue.json", json.dumps({"title": NOTE_TITLE, "body": note(), "labels": labels},
                                                          ensure_ascii=False))
        fields = [part for index in range(1, 9) for part in ("-f", f"labels[]=盘点批次-{index:02d}")]
        rows = {
            "--input 的 JSON 里有 50 个字符串": ["api", "repos/acme/storefront/issues", "--input", str(payload)],
            "gh api 带八个字段": ["api", "repos/acme/storefront/issues/12/labels", *fields],
            "标题加正文": ["issue", "create", "--title", NOTE_TITLE, "--body", note()],
        }
        for label, argv in rows.items():
            with self.subTest(发送=label):
                stub, log = self.gitleaks_stub()
                sent = self.send(argv, gitleaks=stub)
                self.assert_forwarded(sent, argv, b"", label)
                self.assert_scanned_once(log, label)

    def test_gitleaks_runs_in_a_new_empty_directory_that_is_removed_afterwards(self):
        """验收：gitleaks 的子进程用完后，临时目录不留。要做的事 4：子进程在一个新建的空临时目录里跑，配置写进这个
        目录并用 -c 显式传入，-i 也指向这个目录。扫完放行、工具出错两条路都看。
        #48 验收：gitleaks 收到的规则文件内容和 skills/lead/scripts/gitleaks.toml 逐字节相同（原来是「只有用默认
        规则一条」）。规则写在 gitleaks 运行的临时目录里、目录里只有这一个文件、用完删掉，这几条照旧。"""
        argv = self.comment()
        endings = {
            "扫完放行": {},
            "工具出错": {"exit": "other", "stderr": "12:37PM FTL unable to load gitleaks config"},
        }
        for label, how in endings.items():
            with self.subTest(结局=label):
                stub, log = self.gitleaks_stub(**how)
                sent = self.send(argv, gitleaks=stub)
                scan = self.assert_scanned_once(log, label)
                where = Path(scan["cwd"])
                rules = option_of(scan["argv"], "-c", "--config")
                ignore = option_of(scan["argv"], "-i", "--gitleaks-ignore-path")
                if rules is None or ignore is None:
                    self.fail(f"{label}：规则要用 -c 显式传入，忽略文件的位置要用 -i 显式传入。"
                              f"实际参数：{self.shown(scan['argv'])}")
                self.assertNotIn(where, (self.cwd, *self.cwd.parents, ROOT),
                                 f"{label}：gitleaks 要在新建的临时目录里跑，不在调用者的当前目录里跑")
                self.assertEqual(Path(os.path.normpath(where / rules)).parent, where,
                                 f"{label}：规则文件要写在 gitleaks 跑的那个临时目录里")
                self.assertIn(Path(os.path.normpath(where / ignore)), (where, where / ".gitleaksignore"),
                              f"{label}：-i 要指向 gitleaks 跑的那个临时目录")
                self.assertEqual(scan["listing"], [Path(rules).name],
                                 f"{label}：gitleaks 起来时那个目录里只该有规则文件一样东西")
                if scan["rules"] is None:
                    self.fail(f"{label}：-c 指的规则文件，gitleaks 起来的时候读不到")
                if bytes.fromhex(scan["rules"]) != rules_copy(self):
                    self.fail(f"{label}：gitleaks 收到的规则文件要和脚本旁边的那份拷贝 skills/lead/scripts/"
                              f"gitleaks.toml 逐字节相同。实际收到 {len(bytes.fromhex(scan['rules']))} 字节，"
                              f"拷贝是 {len(rules_copy(self))} 字节")
                self.assertFalse(where.exists(), f"{label}：gitleaks 用过的临时目录用完要删掉")
                self.assert_nothing_left(label)
                if not how:
                    self.assert_forwarded(sent, argv, b"", label)
                else:
                    self.assert_refused(sent, label)

    def test_gitleaks_is_run_on_standard_input_with_redaction_and_its_own_exit_code(self):
        """要做的事 1、3：用 gitleaks 的 stdin 用法，文字从标准输入给；带隐去参数；用专用的退出码区分「有命中」和
        「工具出错」（真 gitleaks 自己出错时退出 1 或 126）；另加 --ignore-gitleaks-allow。"""
        argv = ["issue", "create", "--title", NOTE_TITLE, "--body", note()]
        stub, log = self.gitleaks_stub()
        sent = self.send(argv, gitleaks=stub)
        self.assert_forwarded(sent, argv, b"", "干净的标题和正文")
        scan = self.assert_scanned_once(log, "干净的标题和正文")
        given = scan["argv"]
        self.assertIn("stdin", given, "要用 gitleaks 的 stdin 用法")
        self.assertTrue({"--redact", "--redact=100"} & set(given), "要带隐去参数 --redact（全部隐去）")
        self.assertIn("--ignore-gitleaks-allow", given, "要带 --ignore-gitleaks-allow：文字里的放行标记不认")
        leaks = option_of(given, "--exit-code")
        self.assertIsNotNone(leaks, "要用 --exit-code 给「有命中」一个专用的退出码")
        self.assertNotIn(leaks, ("0", "1", "126"), "「有命中」的退出码不能和成功、和 gitleaks 自己出错时的码相同")
        fed = bytes.fromhex(scan["stdin"]).decode("utf-8", "replace")
        for text in (NOTE_TITLE, *NOTE_ROWS):
            self.assertIn(text, fed, "这一次要发的全部文字都要从标准输入交给 gitleaks")

    def privacy_texts(self, argv, stdin, gitleaks):
        """在子进程里跑一次检查，返回隐私扫描收到的每一段文字（按收到的顺序）。"""
        out = self.tmp / "privacy-texts.json"
        out.unlink(missing_ok=True)
        done = subprocess.run([sys.executable, "-I", "-c", SEGMENT_DRIVER, str(SCRIPTS), str(out), "gh",
                               str(self.real_gh), *argv], cwd=self.cwd, env=self.guard_env(gitleaks), input=stdin,
                              capture_output=True, timeout=TIMEOUT)
        if not out.is_file():
            self.fail(f"夹具不对：记录隐私扫描收到什么的那一小段没跑完（退出 {done.returncode}）："
                      f"{self.shown(done.stderr.decode('utf-8', 'replace').strip())}")
        return json.loads(out.read_text(encoding="utf-8"))

    def test_gitleaks_gets_key_and_value_together_while_the_privacy_scan_gets_what_it_got_before(self):
        """验收：隐私扫描收到的文字段数和改之前一样。要做的事 1：密钥检查看的文字比隐私扫描多两样——字段的
        「键=值」原样、`--input` 和 `--json` 的原始全文；这两样只交给密钥检查，隐私扫描看到的文字和现在一样。
        「隐私扫描收到的」那几段今天就是这样（保持）；今天不通过的是「gitleaks 收到了什么」。"""
        value = random_text(40)
        self.hide[value] = "<随机 40 位串>"
        payload = {"event_type": "deploy", "client_payload": {"region": "eu-west-1", FIELD: value}}
        pretty_text = json.dumps(payload, indent=2) + "\n"
        pretty = self.write("dispatch.json", pretty_text)
        one_line = json.dumps(payload)
        inputs = json.dumps({"region": "eu-west-1", FIELD: value})
        from_api = ["", "/dispatches", "event_type", "deploy"]
        from_json = [*from_api, "client_payload", "region", "eu-west-1", FIELD, value]
        rows = {
            "gh api -f 键=值": (["api", DISPATCHES, "-f", "event_type=deploy", "-f", f"{FIELD}={value}"], b"",
                             ["event_type=deploy", f"{FIELD}={value}"], [*from_api, FIELD, value]),
            "gh api -F 键=值": (["api", DISPATCHES, "-F", "event_type=deploy", "-F", f"{FIELD}={value}"], b"",
                             ["event_type=deploy", f"{FIELD}={value}"], [*from_api, FIELD, value]),
            "gh api --input 文件": (["api", DISPATCHES, "--input", str(pretty)], b"", [pretty_text], from_json),
            "gh api --input -": (["api", DISPATCHES, "--input", "-"], one_line.encode("utf-8"), [one_line],
                                 from_json),
            "gh workflow run --json": (["workflow", "run", "deploy.yml", "--json"], inputs.encode("utf-8"),
                                       [inputs], ["region", "eu-west-1", FIELD, value]),
            "gh workflow run -f 键=值": (["workflow", "run", "deploy.yml", "-f", "region=eu-west-1",
                                       "-f", f"{FIELD}={value}"], b"",
                                      ["region=eu-west-1", f"{FIELD}={value}"],
                                      ["region", "eu-west-1", FIELD, value]),
        }
        for label, (argv, stdin, together, before) in rows.items():
            with self.subTest(命令=label):
                stub, log = self.gitleaks_stub()
                seen = self.privacy_texts(argv, stdin, stub)
                if seen != before:
                    self.fail(f"{label}：隐私扫描收到的文字要和改之前一样，一段不多、一段不少（保持）。"
                              f"改之前 {len(before)} 段：{self.shown(before)}；实际 {len(seen)} 段：{self.shown(seen)}")
                scan = self.assert_scanned_once(log, label)
                fed = bytes.fromhex(scan["stdin"]).decode("utf-8", "replace")
                for text in together:
                    if text not in fed:
                        self.fail(f"{label}：交给 gitleaks 的文字里要有键和值在一起的原样（{self.shown(text)!r}），"
                                  "键和值拆开就认不出没有厂商前缀的密钥")
                for text in before:
                    if text.strip() and text not in fed:
                        self.fail(f"{label}：隐私扫描看的每一段，密钥检查也都要看；少了 {self.shown(text)!r}")


# ═══ 读源文件对齐 ═══════════════════════════════════════


class SecretScanSourceTest(unittest.TestCase):
    def test_pinned_version_is_the_one_get_gitleaks_installs(self):
        """验收：钉的版本号和 tools/get_gitleaks.py 的 VERSION 相同（测试读两个文件比）。
        gh_guard.py 里钉版本号的那一处是模块层的字符串常量，名字不限。"""
        expected = module_constants(GET_GITLEAKS).get("VERSION", "")
        self.assertRegex(expected, r"^\d+\.\d+\.\d+$", "夹具不对：tools/get_gitleaks.py 里读不出 VERSION")
        pinned = sorted({value for value in module_constants(GUARD).values() if re.fullmatch(r"\d+\.\d+\.\d+", value)})
        self.assertEqual(pinned, [expected], "gh_guard.py 里要有一处钉着 gitleaks 的版本号（模块层的字符串常量），"
                                             "和 tools/get_gitleaks.py 的 VERSION 相同")
        # 保持：另一处（提交前、推送前用的那份）现在就和它相同；以后升版本三处一起改。
        with self.subTest("tools/secret_gate.py 的 VERSION（保持）"):
            self.assertEqual(module_constants(SECRET_GATE).get("VERSION"), expected)

    def test_review_token_pattern_is_the_one_relay_reads(self):
        """验收：`Review token:` 那个写法和 skills/lead/scripts/relay.py 里的一致（测试读两个文件比）。
        gh_guard.py 里那一份是模块层的字符串常量或 re.compile 的参数，名字不限。"""
        expected = module_constants(RELAY).get("RE_REVIEW_TOKEN_LINE", "")
        self.assertIn("Review token", expected, "夹具不对：relay.py 里读不出 RE_REVIEW_TOKEN_LINE 的写法")
        mine = [value for value in module_constants(GUARD).values() if "Review token" in value]
        self.assertIn(expected, mine, "gh_guard.py 里要有一份和 relay.py 的 RE_REVIEW_TOKEN_LINE 一字不差的写法")

    def test_file_header_describes_the_secret_scan(self):
        """要做的事 8：文件头的说明里「扫描只调 privacy_scan.py」那句同步——现在还调固定版本的 gitleaks。
        不变式：只用标准库（今天就成立，保持）。"""
        tree = ast.parse(GUARD.read_text(encoding="utf-8"))
        self.assertIn("gitleaks", ast.get_docstring(tree) or "", "gh_guard.py 文件头的说明要写明扫描还调 gitleaks")
        with self.subTest("只用标准库（保持）"):
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    imported.add(node.module.split(".")[0])
            # privacy_scan 是同目录的另一份脚本。
            self.assertEqual(sorted(imported - set(sys.stdlib_module_names) - {"privacy_scan"}), [],
                             "外发拦截只许用标准库")


# ══════════════════════════════════════════════════════════════════════════════════════════════
# 密钥检查认上仓库补的规则（#48）
#
# 规则只有一份源头，仓库根的 .gitleaks.toml；领队工具带一份逐字节相同的拷贝 skills/lead/scripts/gitleaks.toml。
# gh_guard.py 读脚本旁边的这一份（按脚本自己的位置找，不看当前目录），照旧写进 gitleaks 运行的临时目录、用 -c 传入。
# 扫描本身是公开函数 run_gitleaks_stdin(binary, payload, rules)，tools/secret_gate.py 以后也载入它。
#
# 分两类，规矩和上面一样：用替身 gitleaks 的本机照常跑；类名以 RealGitleaks 开头的要真 gitleaks。
# 样本取自 tests/test_secret_rules_parity.py 的样本表（默认规则不认的 17 行），每个样本每次拼出来都是同一串。
# 讨论规则写法的那些样例行，名字、分隔和值分开写，运行时拼成整行：整行写进本文件，仓库自己的密钥检查会拦这个文件。
# 标着「保持」「对照」的行今天就是通过的；其余的行今天不通过，等实现。
# ══════════════════════════════════════════════════════════════════════════════════════════════

# 替身 gitleaks 认的记号（配置里的 find）：一串普通的字，不是密钥。
MARK = "quince-ledger-7731"

# 在子进程里像 tools/secret_gate.py 那样载入一份 gh_guard.py（按路径，用 importlib），调它的公开函数，结果写进
# sys.argv[5] 指的文件。参数：gh_guard.py 的路径、gitleaks 的路径、规则文字所在的文件、要查的文字所在的文件。
IMPORT_DRIVER = r'''
import importlib.util, json, sys

path, binary, rules_file, payload_file, out = sys.argv[1:6]
answer = {"loaded": False, "public": False}
try:
    spec = importlib.util.spec_from_file_location("lead_gh_guard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    answer["loaded"] = True
    scan = getattr(module, "run_gitleaks_stdin", None)
    answer["public"] = callable(scan)
    if callable(scan):
        with open(rules_file, encoding="utf-8") as handle:
            rules = handle.read()
        with open(payload_file, "rb") as handle:
            payload = handle.read()
        try:
            found = scan(binary, payload, rules)
            answer["found"] = sorted([str(item.get("RuleID")), item.get("StartLine")] for item in found)
        except module.Refuse:
            answer["refused"] = True
except BaseException as error:
    answer["error"] = type(error).__name__
with open(out, "w", encoding="utf-8") as handle:
    json.dump(answer, handle)
'''


def marked_note():
    """一段发布记录，第 3 行和第 6 行带着替身 gitleaks 认的记号：（按 UTF-8 的字节, [3, 6]）。"""
    rows = list(NOTE_ROWS)
    rows.insert(2, f"对账批次 {MARK} 留在了第一张表里。")
    rows.insert(5, f"复核的时候又在第二张表里看到 {MARK}。")
    return ("\n".join(rows) + "\n").encode("utf-8"), [3, 6]


# ═══ 用替身 gitleaks：规则读脚本旁边的那份拷贝 ═══════════════════════════════════════


class RulesCopyTest(SecretScanCase):
    """要做的事 2：规则读脚本旁边的那份拷贝，不读当前目录或检出里的，也不认环境变量；拷贝缺失、读不出、不是 UTF-8
    时拒发，打印一句固定的提示；拷贝在确认有文字要扫之后才读。"""

    def comment(self, name="release-note.md"):
        return ["issue", "comment", "1", "--body-file", str(self.write(name, note()))]

    def test_rules_handed_to_gitleaks_are_the_copy_beside_the_script(self):
        """要做的事 2：读脚本旁边的那份拷贝（按脚本自己的位置找，不按当前目录），读出的文字照旧写进 gitleaks 运行的
        临时目录、用 -c 传入。脚本拷到别处、旁边放一份别的规则时，gitleaks 收到的就是旁边那一份，逐字节相同；
        当前目录里的 gitleaks.toml、.gitleaks.toml 和环境里的 GITLEAKS_CONFIG、GITLEAKS_CONFIG_TOML 都换不掉它，
        这些变量也不带给 gitleaks。"""
        beside = ("# 旁边这一份：只为看 gitleaks 收到的是不是它\n" + NOTHING_RULES).encode("utf-8")
        elsewhere = self.copied_guard("elsewhere", beside)
        for name in ("gitleaks.toml", ".gitleaks.toml"):
            (self.cwd / name).write_text('title = "当前目录里的这一份"\n' + DEFAULT_RULES, encoding="utf-8")
        from_env = self.write("from-env.toml", 'title = "环境变量指的这一份"\n' + DEFAULT_RULES)
        extra = {"GITLEAKS_CONFIG": str(from_env), "GITLEAKS_CONFIG_TOML": 'title = "变量里的这一份"\n' + DEFAULT_RULES}
        argv = self.comment()
        cases = {
            "脚本拷到别处，旁边放一份别的规则": (elsewhere, lambda: beside),
            "检出里的脚本，旁边是领队工具带的那份拷贝": (GUARD, lambda: rules_copy(self)),
        }
        for label, (guard, expected) in cases.items():
            with self.subTest(脚本=label):
                stub, log = self.gitleaks_stub()
                sent = self.send(argv, gitleaks=stub, guard=guard, extra=extra)
                scan = self.assert_scanned_once(log, label)
                received = None if scan["rules"] is None else bytes.fromhex(scan["rules"])
                if received != expected():
                    self.fail(f"{label}：gitleaks 收到的规则文件要和脚本旁边的 gitleaks.toml 逐字节相同，"
                              "当前目录里的和环境变量指的都不算。实际收到的"
                              + ("是只有「用默认规则」一条的那份写死的规则" if received == DEFAULT_RULES.encode("utf-8")
                                 else "是另一份内容"))
                self.assertEqual(scan["env"], [], f"{label}：名字以 GITLEAKS_ 开头的环境变量不许带给 gitleaks")
                self.assert_forwarded(sent, argv, b"", label)
                self.assert_nothing_left(label)

    def test_missing_or_unreadable_copy_is_a_refusal_with_one_fixed_hint(self):
        """验收（拷贝缺失）：拷 gh_guard.py、privacy_scan.py 和外壳，不放 gitleaks.toml，发一条普通评论：退出 3，
        替身 gh 没被调用，输出里有那句固定提示，没有「自己出错」，没有路径。同样的摆法下 `gh issue view 1` 照样转发。
        要做的事 2：拷贝缺失、读不出、不是 UTF-8 都拒发，提示是一句固定的文字（照「找不到 gitleaks」那句的写法），
        不带路径；拷贝在确认有文字要扫之后才读，没有文字要扫的命令在拷贝缺失时照样转发。
        不变式：出错不放行，规则读不了时不许拿别的规则去扫。
        把读拷贝失败就拒发的那条判断去掉，读文件的异常会冒出来变成「自己出错」，这一条变红。"""
        argv = self.comment()
        layouts = {
            "拷贝缺失": self.copied_guard("missing"),
            "拷贝缺失，装在另一个目录里": self.copied_guard("another/place/missing"),
            "拷贝不是 UTF-8": self.copied_guard("latin", b"# caf\xe9 rules\n" + DEFAULT_RULES.encode("utf-8")),
            "拷贝不是 UTF-8，坏字节在别的位置": self.copied_guard(
                "latin-later", repo_rules().encode("utf-8") + b"\n# \xff\xfe trailing\n"),
        }
        as_directory = self.copied_guard("directory")
        (as_directory.parent / RULES_COPY.name).mkdir()
        layouts["拷贝的位置上是个目录，读不出"] = as_directory
        if os.geteuid() != 0:  # 管理员什么都读得了，这一行对它不成立
            unreadable = self.copied_guard("unreadable", repo_rules())
            (unreadable.parent / RULES_COPY.name).chmod(0)
            layouts["拷贝没有读的权限"] = unreadable

        with self.subTest(情形="旁边有拷贝、gitleaks 能用（对照）"):
            stub, log = self.gitleaks_stub()
            sent = self.send(argv, gitleaks=stub, guard=self.copied_guard("with-copy", repo_rules()))
            self.assert_forwarded(sent, argv, b"", "拷到别处的脚本，旁边有拷贝")
            self.assert_scanned_once(log, "拷到别处的脚本，旁边有拷贝")
        with self.subTest(情形="旁边有拷贝、找不到 gitleaks（对照）"):
            no_tool = self.send(argv, guard=self.copied_guard("with-copy-no-tool", repo_rules()))
            self.assert_tool_refusal(no_tool, "拷到别处的脚本，旁边有拷贝，找不到 gitleaks", NOTE_ROWS)

        hints = {}
        for label, guard in layouts.items():
            what = f"拷到别处的脚本，{label}"
            with self.subTest(情形=label, 命令="gh issue comment"):
                stub, log = self.gitleaks_stub()
                sent = self.send(argv, gitleaks=stub, guard=guard)
                self.assert_refused(sent, what)
                self.assertNotIn(OWN_FAULT, sent.printed,
                                 f"{what}：要主动拒发、打印那句固定的提示，不是让读文件的异常冒出来变成「{OWN_FAULT}」")
                rows = [row for row in sent.printed.splitlines() if row.strip()]
                if len(rows) != 1:
                    self.fail(f"{what}：要打印一行固定的提示。实际输出：{self.shown(sent.printed.strip())}")
                self.assertNotIn(INSTALL_HINT, sent.printed,
                                 f"{what}：缺的是规则不是 gitleaks，要另有一句固定的提示，不是叫人去装 gitleaks 的那句")
                self.assertNotRegex(sent.printed, r"""(?:^|[\s"'`(（:：=])/[\w.-]""", f"{what}：提示里不许带路径")
                self.assert_prints_nothing_private(sent, what, (*NOTE_ROWS, "release-note.md"))
                self.assertEqual(calls_in(log, "scan"), [], f"{what}：规则读不了时不许拿别的规则去扫")
                hints[label] = rows[0]
        if len(hints) == len(layouts):
            with self.subTest(情形="提示是固定的一句"):
                self.assertEqual(len(set(hints.values())), 1,
                                 "拷贝缺失、读不出、不是 UTF-8 打印的是同一句固定提示，不随目录和文件内容变。实际："
                                 + self.shown(sorted(set(hints.values()))))
                self.assertNotEqual(next(iter(hints.values())), no_tool.printed.strip(),
                                    "规则读不了的那句提示和找不到 gitleaks 的那句不是同一句")

        # 保持：没有文字要扫的命令不读拷贝，拷贝缺失、读不出也照样转发，连 gitleaks 都不起。
        quiet = {
            "gh issue view": ["issue", "view", "1"],
            "gh issue close，不带文字": ["issue", "close", "1"],
            "gh issue comment，正文只有空白": ["issue", "comment", "1", "--body", "  \n\t \n"],
        }
        for label, guard in layouts.items():
            for name, command in quiet.items():
                with self.subTest(情形=label, 命令=name + "（保持）"):
                    stub, log = self.gitleaks_stub()
                    sent = self.send(command, gitleaks=stub, guard=guard)
                    self.assert_forwarded(sent, command, b"", f"拷到别处的脚本，{label}，{name}")
                    self.assertEqual(calls_in(log), [], f"{label}，{name}：没有文字要扫，不起 gitleaks")


# ═══ 用替身 gitleaks：公开函数 run_gitleaks_stdin ═══════════════════════════════════════


class PublicScanFunctionTest(SecretScanCase):
    """要做的事 3：`run_gitleaks_stdin(binary, payload, rules)` 是公开函数。`payload` 是 UTF-8 的字节，`rules` 是规则
    文件的文字，`binary` 可以是 Path 或 str；返回的命中里 `StartLine` 从 `payload` 的第 1 行数起；空的 `payload`
    返回空表；出错抛 `gh_guard.Refuse`。垫块、新建临时目录、`-i` 指向临时目录、去掉 `GITLEAKS_*` 环境变量、
    `--ignore-gitleaks-allow`、`--redact`、按退出码和日志判断、超过 `GITLEAKS_TEXT_LIMIT` 拒绝，都留在这个函数里：
    它只靠参数，不靠调用方先做好什么。测试直接 `import gh_guard` 调它，gitleaks 是替身。"""

    def test_hits_are_numbered_from_the_first_line_of_the_payload(self):
        """返回的命中里 StartLine 已经减掉垫块的行数，从 payload 的第 1 行数起；binary 给 Path 或 str 都行。
        替身照它读到的标准输入数行号：payload 前面垫了东西，所以它报的行号比 payload 里的大。"""
        payload, lines = marked_note()
        for label, as_given in (("binary 是 Path", lambda path: path), ("binary 是 str", str)):
            with self.subTest(写法=label):
                stub, log = self.gitleaks_stub(find=MARK, rule="stub-rule")
                found, refused = self.call_scan(as_given(stub), payload, DEFAULT_RULES)
                if refused or not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
                    self.fail(f"{label}：有命中时要返回命中的表（每处一个字典）。实际"
                              + ("抛了 Refuse" if refused else f"返回 {self.shown(found)}"))
                scan = self.assert_scanned_once(log, label)
                fed = bytes.fromhex(scan["stdin"])
                if not fed.endswith(payload) or len(fed) <= len(payload):
                    self.fail(f"{label}：交给 gitleaks 的标准输入要是垫的那一块接上 payload 原文（垫块留在这个函数里）")
                seen = [number for number, row in enumerate(fed.split(b"\n"), 1) if MARK.encode("utf-8") in row]
                if any(theirs <= mine for theirs, mine in zip(seen, lines)):
                    self.fail("夹具不对：替身报的行号应当比 payload 里的行号大")
                self.assertEqual(sorted(item.get("StartLine") for item in found), lines,
                                 f"{label}：StartLine 要从 payload 的第 1 行数起，垫的行数已经减掉")
                self.assertEqual({item.get("RuleID") for item in found}, {"stub-rule"}, f"{label}：规则名原样带回来")

    def test_empty_payload_returns_an_empty_list(self):
        """接口写死：payload 为空时返回空表。"""
        stub, _log = self.gitleaks_stub()
        found, refused = self.call_scan(stub, b"", DEFAULT_RULES)
        self.assertEqual((found, refused), ([], False), "空的 payload 要返回空表，不拒")

    def test_clean_payload_returns_an_empty_list(self):
        """没有命中时返回空表（gitleaks 退出 0、报告是空表、日志里写着读了多少字节）。"""
        payload, _lines = marked_note()
        stub, log = self.gitleaks_stub()
        found, refused = self.call_scan(stub, payload, DEFAULT_RULES)
        self.assertEqual((found, refused), ([], False), "干净的 payload 要返回空表，不拒")
        self.assert_scanned_once(log, "干净的 payload")

    def test_payload_over_the_limit_is_refused_and_never_scanned(self):
        """payload 超过 GITLEAKS_TEXT_LIMIT 时拒绝：这个上限的判断留在函数里，名字保留，按字节算。
        多一个字节就算超过；这段流水的字数不到上限、按 UTF-8 的字节数超过。对照行正好到上限，照常查。"""
        self.assertEqual(getattr(gh_guard, "GITLEAKS_TEXT_LIMIT", None), TEXT_LIMIT,
                         "gh_guard.GITLEAKS_TEXT_LIMIT 这个名字要留着，是一次能查的字节数上限")
        with self.subTest(payload="正好到上限（对照）"):
            stub, log = self.gitleaks_stub()
            found, refused = self.call_scan(stub, ledger(TEXT_LIMIT).encode("utf-8"), DEFAULT_RULES)
            self.assertEqual((found, refused), ([], False), "正好到上限的干净 payload 要照常查、返回空表")
            self.assert_scanned_once(log, "正好到上限的 payload")
        with self.subTest(payload="多一个字节"):
            text = ledger(TEXT_LIMIT + 1)
            if len(text) >= TEXT_LIMIT or len(text.encode("utf-8")) != TEXT_LIMIT + 1:
                self.fail("夹具不对：这段流水应当字数不到上限、按 UTF-8 正好比上限多一个字节")
            stub, log = self.gitleaks_stub()
            found, refused = self.call_scan(stub, text.encode("utf-8"), DEFAULT_RULES)
            if not refused:
                self.fail(f"超过上限的 payload 要抛 gh_guard.Refuse（按字节算）。实际返回 {self.shown(found)}")
            self.assertEqual(calls_in(log, "scan"), [], "超过上限的 payload 没法整份一块查，不许交给 gitleaks")

    def test_tool_failures_raise_refuse(self):
        """工具出错照旧抛 Refuse：按退出码和日志判断留在函数里。退出 0 的那几行日志里都有 `scanned ~94 bytes`、
        报告是空表，拒只能靠「日志里有 ERR 就算出错」那一条。没真读过文字（scanned ~0 bytes、没写读了多少）的
        同样不算干净。gitleaks 起不来也是出错。"""
        payload, _lines = marked_note()
        with self.subTest(结局="退出 0，日志干净（对照）"):
            stub, _log = self.gitleaks_stub()
            self.assertEqual(self.call_scan(stub, payload, DEFAULT_RULES), ([], False))
        failures = {
            "以不是 0 也不是命中的码退出，打一行 FTL": {
                "exit": "other", "stderr": "12:37PM FTL unable to load gitleaks config, err: permission denied"},
            "以 126 退出（不认识的参数）": {"exit": 126, "stderr": "Error: unknown flag: --ignore-gitleaks-allow"},
            "被信号杀掉": {"exit": "signal"},
            "退出 0，日志里有 ERR": {"stderr": "12:37PM ERR failed to scan the input stream\n" + CLEAN_LOG},
            "退出 0，日志里的 ERR 前面没有时间": {"stderr": "ERR failed to scan the input stream\n" + CLEAN_LOG},
            "退出 0，日志里有 FTL": {"stderr": "12:37PM FTL failed to scan the input stream\n" + CLEAN_LOG},
            "退出 0，日志里是 scanned ~0 bytes": {"stderr": SKIPPED_LOG},
            "退出 0，日志里没写读了多少": {"stderr": "12:37PM INF no leaks found"},
            "以命中的码退出，却没交报告": {"exit": "leaks"},
        }
        for label, how in failures.items():
            with self.subTest(结局=label):
                stub, log = self.gitleaks_stub(**how)
                found, refused = self.call_scan(stub, payload, DEFAULT_RULES)
                if not refused:
                    self.fail(f"gitleaks {label}：要抛 gh_guard.Refuse，不许当成查过了。实际返回 {self.shown(found)}")
                self.assert_scanned_once(log, f"gitleaks {label}")
        plain, _log = self.gitleaks_stub()
        plain.chmod(0o644)
        cannot_start = {
            "路径上没有这个文件": self.tmp / "nowhere" / "gitleaks",
            "文件不能执行": plain,
        }
        for label, binary in cannot_start.items():
            with self.subTest(结局=label):
                found, refused = self.call_scan(binary, payload, DEFAULT_RULES)
                if not refused:
                    self.fail(f"gitleaks {label}：要抛 gh_guard.Refuse。实际返回 {self.shown(found)}")

    def test_gitleaks_is_started_the_same_way_whoever_calls(self):
        """留在函数里的那几样，直接调时一样不少：规则文字写进新建的临时目录、用 -c 传入，内容就是传进来的 rules；
        -i 指向同一个目录，目录里只有规则文件，用完删掉；带 --redact、--ignore-gitleaks-allow 和专用的退出码；
        子进程的环境里没有名字以 GITLEAKS_ 开头的变量，哪怕调用方的环境里有。"""
        payload, _lines = marked_note()
        rules = "# 调用方传进来的规则：gitleaks 收到的要一字不差\n" + NOTHING_RULES
        nothing = self.write("nothing.toml", NOTHING_RULES)
        stub, log = self.gitleaks_stub()
        caller = {"GITLEAKS_CONFIG": str(nothing), "GITLEAKS_CONFIG_TOML": NOTHING_RULES, "GITLEAKS_LOG_LEVEL": "trace"}
        with mock.patch.dict(os.environ, caller):
            found, refused = self.call_scan(stub, payload, rules)
        self.assertEqual((found, refused), ([], False), "替身说干净：要返回空表")
        scan = self.assert_scanned_once(log, "直接调公开函数")
        given = scan["argv"]
        where = Path(scan["cwd"])
        config = option_of(given, "-c", "--config")
        ignore = option_of(given, "-i", "--gitleaks-ignore-path")
        if config is None or ignore is None:
            self.fail(f"规则要用 -c 显式传入，忽略文件的位置要用 -i 显式传入。实际参数：{self.shown(given)}")
        self.assertEqual(None if scan["rules"] is None else bytes.fromhex(scan["rules"]), rules.encode("utf-8"),
                         "gitleaks 收到的规则文件内容就是传进来的 rules（按 UTF-8），一字不差")
        self.assertNotIn(where, (Path.cwd(), self.cwd, ROOT), "gitleaks 要在新建的临时目录里跑")
        self.assertEqual(Path(os.path.normpath(where / config)).parent, where, "规则文件要写在 gitleaks 跑的那个临时目录里")
        self.assertIn(Path(os.path.normpath(where / ignore)), (where, where / ".gitleaksignore"),
                      "-i 要指向 gitleaks 跑的那个临时目录")
        self.assertEqual(scan["listing"], [Path(config).name], "gitleaks 起来时那个目录里只该有规则文件一样东西")
        self.assertFalse(where.exists(), "gitleaks 用过的临时目录用完要删掉")
        self.assertIn("stdin", given, "要用 gitleaks 的 stdin 用法")
        self.assertTrue({"--redact", "--redact=100"} & set(given), "要带隐去参数 --redact（全部隐去）")
        self.assertIn("--ignore-gitleaks-allow", given, "要带 --ignore-gitleaks-allow：文字里的放行记号不认")
        self.assertNotIn(option_of(given, "--exit-code"), (None, "0", "1", "126"),
                         "要用 --exit-code 给「有命中」一个专用的退出码")
        self.assertEqual(scan["env"], [], "调用方环境里名字以 GITLEAKS_ 开头的变量不许带给 gitleaks")

    def test_function_runs_from_a_lone_copy_of_the_script_loaded_by_path(self):
        """要做的事 2、3：别处用 importlib 按路径载入这个模块，不受规则拷贝在不在的影响（拷贝不在载入模块时读）；
        公开函数只靠参数，不读模块里别的状态，也不靠调用方先设好什么。
        一份单独的 gh_guard.py（旁边没有 gitleaks.toml，也没有 privacy_scan.py），在一个干净的进程里按路径载入，
        环境里没有 ORCBOARD_GITLEAKS，直接调公开函数：照样查、照样报对行号。"""
        lone = self.tmp / "lone" / "gh_guard.py"
        lone.parent.mkdir()
        shutil.copy2(GUARD, lone)
        payload, lines = marked_note()
        rules = "# 仓库的规则由调用方读了传进来\n" + NOTHING_RULES
        stub, log = self.gitleaks_stub(find=MARK, rule="stub-rule")
        out = self.tmp / "import-driver.json"
        done = subprocess.run(
            [sys.executable, "-I", "-c", IMPORT_DRIVER, str(lone), str(stub), str(self.write("rules.toml", rules)),
             str(self.write("payload.txt", payload)), str(out)],
            cwd=self.cwd, env=self.guard_env(), stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT)
        if not out.is_file():
            self.fail(f"夹具不对：载入模块的那一小段没跑完（退出 {done.returncode}）："
                      f"{self.shown(done.stderr.decode('utf-8', 'replace').strip())}")
        answer = json.loads(out.read_text(encoding="utf-8"))
        self.assertNotIn("error", answer, "按路径载入一份旁边没有规则拷贝的 gh_guard.py、调它的公开函数，不许出错")
        self.assertTrue(answer["loaded"], "旁边没有规则拷贝时，模块照样载入得了")
        if not answer["public"]:
            self.fail("按路径载入的 gh_guard.py 里还没有公开函数 run_gitleaks_stdin(binary, payload, rules)")
        self.assertEqual(answer.get("found"), [["stub-rule", line] for line in lines],
                         "按路径载入以后直接调公开函数：命中的行号从 payload 的第 1 行数起")
        scan = self.assert_scanned_once(log, "按路径载入以后直接调公开函数")
        self.assertEqual(None if scan["rules"] is None else bytes.fromhex(scan["rules"]), rules.encode("utf-8"),
                         "gitleaks 收到的规则就是调用方传进来的那份文字")


# ═══ 用真 gitleaks：公开函数 run_gitleaks_stdin ═══════════════════════════════════════


class RealGitleaksPublicFunctionTest(RealGitleaksCase):
    """验收（第三条要做的事的接口，以及「补的 17 类都被拦」的第二路）：测试直接 `import gh_guard`，用真 gitleaks 调
    `run_gitleaks_stdin`，规则传只有「用默认规则」一条的文字，或者传领队工具带的那份拷贝的文字。"""

    def copy_text(self):
        public_scan(self)
        return rules_copy(self).decode("utf-8")

    def scan(self, payload, rules, what, binary=None):
        found, refused = self.call_scan(self.gitleaks if binary is None else binary, payload, rules)
        if refused or not isinstance(found, list):
            self.fail(f"{what}：真 gitleaks 能用，要返回命中的表。实际" + ("抛了 Refuse" if refused else "返回的不是表"))
        return found

    def test_same_payload_under_the_default_rules_and_under_the_copied_rules(self):
        """验收：同一个 payload 分别传默认规则文字和拷贝的文字：前一次对新规则类的样本返回空，后一次返回的命中里
        StartLine 就是样本在 payload 里的行号。payload 传 bytes；空的 payload 返回空表。
        不变式：默认规则不关，原来拦的照旧拦（payload 里另放一串默认规则认的假令牌，两份规则都报它）；返回的
        命中里不带命中的值（--redact 留在函数里）。垫块留在函数里：开头像二进制文件的 payload 原样喂给 gitleaks
        整份不查，经这个函数照样查得出。"""
        copy = self.copy_text()
        chosen = []
        for number in (34, 21, 5, 33, 14):
            row = next(row for row in new_class_rows() if row.number == number)
            sample = next(sample for sample in row.samples if len(sample.lines) == 1)
            chosen.append((row, sample))
            for value in sample.hidden:
                self.hide[value] = f"<样本表第 {number} 行的样本>"
        rows, expected = [NOTE_ROWS[0]], {}
        for index, (row, sample) in enumerate(chosen):
            rows.append(sample.text)
            expected[len(rows)] = row
            rows.append(NOTE_ROWS[1 + index % 4])
        only_new = ("\n".join(rows) + "\n").encode("utf-8")
        token, token_rule = self.token()
        with_token = only_new + (leak_line(token) + "\n").encode("utf-8")
        token_at = len(rows) + 1

        def hits(found):
            return sorted((str(item.get("RuleID")), item.get("StartLine")) for item in found)

        with self.subTest(规则="只有「用默认规则」一条", payload="只有新规则类的样本"):
            self.assertEqual(hits(self.scan(only_new, DEFAULT_RULES, "默认规则查新规则类的样本")), [],
                             "夹具不对：只用默认规则，这几个样本一个都不该被认出来")
        with self.subTest(规则="拷贝的文字", payload="只有新规则类的样本"):
            found = self.scan(only_new, copy, "拷贝的规则查新规则类的样本")
            for line, row in expected.items():
                if not any(rule in row.accepted_rules and at == line for rule, at in hits(found)):
                    self.fail(f"样本表第 {row.number} 行的样本在 payload 的第 {line} 行：传拷贝的文字时要报出 "
                              f"{'、'.join(row.accepted_rules)}，StartLine 是 {line}。实际报出 {hits(found)}")
            self.assertEqual(sorted({at for _rule, at in hits(found)}), sorted(expected),
                             "只该报样本所在的那几行，前后的普通文字不报")
            carried = json.dumps(found, ensure_ascii=False)
            for value in self.hide:
                self.assertNotIn(value, carried, "返回的命中里不许带命中的值")
        with self.subTest(规则="只有「用默认规则」一条", payload="另有一串默认规则认的假令牌"):
            self.assertEqual(hits(self.scan(with_token, DEFAULT_RULES, "默认规则查带假令牌的 payload")),
                             [(token_rule, token_at)], "默认规则认的假令牌要报在它所在的那一行")
        with self.subTest(规则="拷贝的文字", payload="另有一串默认规则认的假令牌"):
            self.assertIn((token_rule, token_at), hits(self.scan(with_token, copy, "拷贝的规则查带假令牌的 payload")),
                          "拷贝的规则里默认规则没有关：原来拦的假令牌照旧报在那一行")
        with self.subTest(binary="Path"):
            self.assertEqual(hits(self.scan(with_token, DEFAULT_RULES, "binary 是 Path", Path(self.gitleaks))),
                             [(token_rule, token_at)])
        with self.subTest(payload="空的"):
            self.assertEqual(self.scan(b"", copy, "空的 payload"), [], "空的 payload 返回空表")
        with self.subTest(payload="开头像二进制文件"):
            row, sample = chosen[0]
            binary_looking = (BINARY_LOOKING_STARTS["SQLite"] + "\n" + NOTE_ROWS[1] + "\n" + sample.text
                              + "\n").encode("utf-8")
            if self.repo(binary_looking) != []:
                self.fail("夹具不对：这段文字原样喂给真 gitleaks 时它应当整份不查")
            found = hits(self.scan(binary_looking, copy, "开头像二进制文件的 payload"))
            if not any(rule in row.accepted_rules and at == 3 for rule, at in found):
                self.fail(f"开头像二进制文件的 payload：垫块留在函数里，样本照样要报在第 3 行。实际报出 {found}")

    def test_every_sample_of_the_seventeen_new_classes_is_reported_under_the_copied_rules(self):
        """验收（补的 17 类都被拦，第二路）：样本表里默认规则不认的 17 行的全部样本（含会被隐私扫描先拦下的那 3 个），
        一个一个直接调 `run_gitleaks_stdin`、传拷贝的文字：每个都报出这一行都算数的规则名之一，行号是样本的头一行。
        每个样本夹在它那种文件的几行普通文字中间。"""
        copy = self.copy_text()
        rows = new_class_rows()
        self.assertEqual(len(rows), 17, "夹具不对：样本表里默认规则不认的应当是 17 行")
        for row in rows:
            for index, sample in enumerate(row.samples, 1):
                with self.subTest(样本表第几行=row.number, 样本=index):
                    what = f"样本表第 {row.number} 行（{row.rule}）第 {index} 个样本"
                    found = self.scan(sample.file_text().encode("utf-8"), copy, what)
                    hits = sorted((str(item.get("RuleID")), item.get("StartLine")) for item in found)
                    if not any((rule, sample.first_line) in hits for rule in row.accepted_rules):
                        self.fail(f"{what}：传拷贝的文字时要报出 {'、'.join(row.accepted_rules)}，行号是样本的头一行 "
                                  f"{sample.first_line}。实际报出 {hits}")
                    carried = json.dumps(found, ensure_ascii=False)
                    for value in sample.hidden:
                        self.assertNotIn(value, carried, f"{what}：返回的命中里不许带样本的值")


# ═══ 用真 gitleaks：补的 17 类经命令行发出 ═══════════════════════════════════════


class RealGitleaksNewClassesTest(RealGitleaksCase):
    """验收（补的 17 类都被拦，第一路；反证读的是旁边那份拷贝）。发文字的检查先跑隐私扫描，被它拦下的轮不到密钥扫描，
    所以先用 privacy_scan 把样本筛一遍，只发隐私扫描放得过去的；被它先拦下的那几个由直接调函数的那一路管。
    每个样本夹在一段发布记录中间，一个样本一条评论，经 `gh_guard.py gh <替身> issue comment 1 --body-file <文件>`
    发出。"""

    def comments(self):
        """[(样本表的行, 第几个样本, 样本, 评论全文, 样本的头一行是评论的第几行)]：隐私扫描放得过去的才要。"""
        chosen = []
        for row in new_class_rows():
            for index, sample in enumerate(row.samples, 1):
                at = 2 + (row.number + index) % 4
                text = note(sample.text, at=at)
                if not privacy_classes(text):
                    chosen.append((row, index, sample, text, at))
        return chosen

    def check_fixture(self, row, text, at, what):
        """这条评论用仓库的规则直接喂给真 gitleaks 应当在样本的头一行报出都算数的规则名之一。"""
        found = self.repo(text, whole=True)
        if not any((rule, at) in found for rule in row.accepted_rules):
            self.fail(f"夹具不对：{what}，用仓库的规则直接喂给真 gitleaks 时它没有在第 {at} 行报出 "
                      f"{'、'.join(row.accepted_rules)}")

    def test_each_of_the_seventeen_new_classes_is_refused_when_posted(self):
        """验收：17 行每行至少剩一个隐私扫描放得过去的样本；这些样本每个发一条评论：退出 3，替身 gh 没被调用，
        输出里有这一行的规则名（都算数的规则名之一）和行号，没有样本的值。前后的普通文字不被报出。"""
        rows = new_class_rows()
        chosen = self.comments()
        self.assertEqual(len(rows), 17, "夹具不对：样本表里默认规则不认的应当是 17 行")
        for row in rows:
            if not any(kept is row for kept, *_rest in chosen):
                self.fail(f"夹具不对：样本表第 {row.number} 行没有一个样本是隐私扫描放得过去的，经命令行测不到这一类")
        for row, index, sample, text, at in chosen:
            what = f"样本表第 {row.number} 行（{row.rule}）第 {index} 个样本"
            with self.subTest(样本表第几行=row.number, 样本=index):
                for value in sample.hidden:
                    self.hide[value] = f"<样本表第 {row.number} 行的样本>"
                path = self.write(f"sample-{row.number:02d}-{index:02d}.md", text)
                sent = self.send(["issue", "comment", "1", "--body-file", str(path)], gitleaks=self.gitleaks)
                if sent.code != REFUSED or not any(has_hit(sent.printed, rule, "--body-file", at)
                                                   for rule in row.accepted_rules):
                    self.check_fixture(row, text, at, what)
                self.assert_refused_by_one_of(sent, row.accepted_rules, "--body-file", at, what,
                                              (*NOTE_ROWS, path.name))
                reported = [int(re.search(r"第\s*(\d+)\s*行", hit)[1]) for hit in hit_lines(sent.printed)]
                if not all(at <= line < at + len(sample.lines) for line in reported):
                    self.fail(f"{what}：只该报样本所在的那几行，前后的普通文字不报。"
                              f"实际输出：{self.shown(sent.printed.strip())}")
                self.assert_nothing_left(what)

    def test_default_only_rules_beside_a_copied_script_let_the_samples_through(self):
        """验收（反证读的是旁边那份拷贝）：把 gh_guard.py、privacy_scan.py 和外壳拷到临时目录，旁边放一份只有
        `[extend]` 加 `useDefault = true` 的 gitleaks.toml：上一条的那些样本放行（替身 gh 被调用）。
        对照：同样拷一份，旁边放的是仓库的规则，每一行的头一个样本照样被拦——所以放行是因为旁边那份规则不认它，
        不是因为拷过去的脚本不查。对照行今天不通过（今天不读旁边的文件），等实现。"""
        with_repo_rules = self.copied_guard("repo-rules", repo_rules())
        default_only = self.copied_guard("default-only", DEFAULT_RULES)
        controlled = set()
        for row, index, sample, text, at in self.comments():
            what = f"样本表第 {row.number} 行（{row.rule}）第 {index} 个样本"
            for value in sample.hidden:
                self.hide[value] = f"<样本表第 {row.number} 行的样本>"
            path = self.write(f"sample-{row.number:02d}-{index:02d}.md", text)
            argv = ["issue", "comment", "1", "--body-file", str(path)]
            if row.number not in controlled:
                controlled.add(row.number)
                with self.subTest(样本表第几行=row.number, 样本=index, 旁边的规则="仓库的规则（对照）"):
                    sent = self.send(argv, gitleaks=self.gitleaks, guard=with_repo_rules)
                    if sent.code != REFUSED:
                        self.check_fixture(row, text, at, what)
                    self.assert_refused_by_one_of(sent, row.accepted_rules, "--body-file", at,
                                                  f"{what}，脚本旁边是仓库的规则", (*NOTE_ROWS, path.name))
            with self.subTest(样本表第几行=row.number, 样本=index, 旁边的规则="只有「用默认规则」一条"):
                sent = self.send(argv, gitleaks=self.gitleaks, guard=default_only)
                self.assert_forwarded(sent, argv, b"", f"{what}，脚本旁边的规则只有「用默认规则」一条")


# ═══ 用真 gitleaks：「名字=值」被拦时的提示 ═══════════════════════════════════════

PLACEHOLDER = "<口令>"
# 「真实数据的样子」里三种情况列出的每一个写法：（名字, 分隔, 值的模板, 值里引用的变量名）。模板里的 {} 换成占位
# <口令>，@ 换成变量名，拼起来才是整行。已有的工单和评论里被仓库的规则拦下的就是这些，规则全是「名字=值」那条。
DISCUSSED_FORMS = {
    "变量默认值写成占位": (
        ("DB_PASSWORD", "=", '"${@:-{}}"', "DB_PASSWORD"),
        ("export DB_PASSWORD", "=", '"${@:-{}}"', "DB_PASSWORD"),
        ("POSTGRES_PASSWORD", ": ", '"${@:-{}}"', "POSTGRES_PASSWORD"),
        ("password", ": ", "'${@:-{}}'", "DB_PASSWORD"),
        ('"api_key"', ": ", '"${@:-{}}"', "API_KEY"),
        ("TOKEN", "=", '"${@:={}}"', "TOKEN"),
        ("SECRET_KEY", ": ", '"${@:-django-insecure-{}}"', "SECRET_KEY"),
    ),
    "占位夹在字面文字里": (
        ("DB_PASSWORD", "=", "public-<四位数字>x", ""),
        ('"password"', ": ", '"my-public-{}"', ""),
        ("password", ": ", '"user:pa.{}"', ""),
        ("dsn", " = ", '"host=<主机> user=app password={}"', ""),
        ("export API_TOKEN", "=", '"$(curl -s -d "client_secret={}" https://auth.example.com/token)"', ""),
    ),
    "没有占位、规则有意多报的代码写法": (
        ("TOKEN", "=", '"$(cat "$TOKEN_FILE")"', ""),
        ("TOKEN", "=", '"${@:-${FALLBACK_TOKEN:-}}"', "TOKEN"),
        ("TOKEN", "=", '"$TOKEN_DIR/token"', ""),
        ("TOKEN", "=", '"${@:?}"', "TOKEN"),
        ("password", ": ", '"${{ inputs.password }}"', ""),
    ),
}
# 整个值是尖括号占位的四种写法：（名字, 分隔, 值的模板）。{} 换成占位就放行；换成一个普通口令就被拦。
WHOLE_VALUE_FORMS = (
    ("DB_PASSWORD", "=", "{}"),
    ("DB_PASSWORD", "=", '"{}"'),
    ("password", ": ", "'{}'"),
    ('"api_key"', ": ", '"{}"'),
)
# 提示里新加的两句各自认得出的字样（要做的事 5）。
DELETE_VALUE_WORDS = ("整个删掉", "一个口令", PLACEHOLDER)
WRITE_EXAMPLE_WORDS = ("样本表", "行号", "尖括号")
RENAME_FORM = "<名字>"


def discussed_line(name, separator, template, variable=""):
    return name + separator + template.replace("@", variable).replace("{}", PLACEHOLDER)


def discussion(row):
    """一条讨论规则写法的评论，样例在第 2 行。"""
    return "\n".join(("讨论密钥规则的写法，下面这一行现在会被报出：", row, "这一行是从部署脚本里摘出来的。")) + "\n"


class RealGitleaksAssignedSecretHintTest(RealGitleaksCase):
    """要做的事 5：密钥扫描拦下、命中的规则里有 orcboard-assigned-secret 时，提示多加两句，顺序固定。第一句叫人把值
    整个删掉，写成「一个口令」或尖括号占位；第二句说讨论规则要举样例时值整个写成尖括号占位，或者写样本表里的行号，
    不贴整行。提示只教「把值整个换掉」这一种写法，不教改名字的写法：改名字不动值，值会原样发出去。规则不放宽。"""

    def assert_hints(self, sent, what):
        """提示里有新加的两句，各出现一次，「把值整个删掉」那一句在前；原来那一句还在；没有改名字的写法；
        最后一行仍是出路。两句怎么分行由实现定，这里只看先后。返回出路那一行。"""
        printed = sent.printed
        rows = [row.strip() for row in printed.splitlines() if row.strip()]
        delete_value, one_word, example_table, line_number = (
            DELETE_VALUE_WORDS[0], DELETE_VALUE_WORDS[1], WRITE_EXAMPLE_WORDS[0], WRITE_EXAMPLE_WORDS[1])
        if printed.count(delete_value) != 1 or printed.count(example_table) != 1:
            self.fail(f"{what}：命中的规则里有 {ASSIGNED_RULE} 时，提示要多两句、各出现一次：一句叫人把值整个删掉，"
                      "一句说讨论规则时样例怎么写（写样本表里的行号）。"
                      f"实际输出：{self.shown(printed.strip())}")
        for word in DELETE_VALUE_WORDS:
            self.assertIn(word, printed, f"{what}：头一句要叫人把值整个删掉，写成「一个口令」或尖括号占位（如 "
                                         f"DB_PASSWORD={PLACEHOLDER}）")
        for word in WRITE_EXAMPLE_WORDS:
            self.assertIn(word, printed, f"{what}：第二句要说讨论规则、要举样例时，值整个写成尖括号占位，"
                                         "或者写样本表里的行号，不贴整行")
        if not max(printed.index(delete_value), printed.index(one_word)) \
                < min(printed.index(example_table), printed.index(line_number)):
            self.fail(f"{what}：顺序固定，「把值整个删掉」那一句要排在讲样例怎么写的那一句前面。"
                      f"实际输出：{self.shown(printed.strip())}")
        self.assertNotIn(RENAME_FORM, printed,
                         f"{what}：提示里不许教把名字换成 {RENAME_FORM} 的写法：那样值原样留着，真口令照着改就发出去了")
        self.assertIn("一个令牌", printed, f"{what}：原来那一句改法还在，新的两句是多加的")
        way_out = re.search(r"BLOCKED 密钥扫描拦下：(.*)$", rows[-1])
        if way_out is None or ASSIGNED_RULE not in way_out[1] or delete_value in rows[-1] or example_table in rows[-1]:
            self.fail(f"{what}：输出的最后一行仍是出路 `BLOCKED 密钥扫描拦下：<规则名>`，新加的两句在它前面。"
                      f"实际输出：{self.shown(printed.strip())}")
        return way_out[0]

    def assert_no_hints(self, sent, what):
        for word in (DELETE_VALUE_WORDS[0], WRITE_EXAMPLE_WORDS[0]):
            self.assertNotIn(word, sent.printed, f"{what}：命中的规则里没有 {ASSIGNED_RULE}，提示不多加那两句")

    def test_discussed_forms_are_refused_and_the_hint_says_how_to_write_an_example(self):
        """验收：「真实数据的样子」里三种情况列出的每一个写法，各拼成一行逐行发出，都被拦，提示里有那两句，
        「把值整个删掉」那一句排在前面，提示里没有 `<名字>` 这种写法。规则本身不放宽：这些行照样被拦。"""
        number = 0
        for kind, forms in DISCUSSED_FORMS.items():
            for form in forms:
                number += 1
                row = discussed_line(*form)
                body = discussion(row)
                what = f"{kind}，第 {number} 种写法"
                with self.subTest(情况=kind, 写法=number):
                    if privacy_classes(body):
                        self.fail(f"夹具不对：{what}，这条评论先被隐私扫描拦下了")
                    if self.repo(body) != [(ASSIGNED_RULE, 2)] or self.raw(body) != []:
                        self.fail(f"夹具不对：{what}，用仓库的规则直接喂给真 gitleaks 应当正好在第 2 行报一处 "
                                  f"{ASSIGNED_RULE}，只用默认规则应当一处都不报")
                    path = self.write(f"discussion-{number:02d}.md", body)
                    sent = self.send(["issue", "comment", "1", "--body-file", str(path)], gitleaks=self.gitleaks)
                    self.assert_secret_refusal(sent, [(ASSIGNED_RULE, "--body-file", 2)], what, (row, path.name))
                    self.assert_hints(sent, what)
        self.assertEqual(number, 17, "夹具不对：三种情况一共列了 17 种写法")

    def test_whole_value_placeholders_are_forwarded_and_the_same_forms_with_a_password_are_refused(self):
        """验收：4 行整个值是尖括号占位的写法放行：DB_PASSWORD=<口令>、DB_PASSWORD="<口令>"、password: '<口令>'、
        "api_key": "<口令>"。提示教的就是这一种写法，照着改了要发得出去。
        对照：同样四种写法，值是一个普通口令（字母加数字）时被拦，提示里有那两句——所以放行靠的是值整个换成了占位，
        不是这几种写法规则不认。对照行今天不通过（今天只用默认规则），等实现。"""
        password = "".join(("lantern", "07"))
        self.hide[password] = "<对照用的普通口令>"
        for number, (name, separator, template) in enumerate(WHOLE_VALUE_FORMS, 1):
            what = f"整个值是占位的第 {number} 种写法"
            with self.subTest(写法=number, 值="一个普通口令（对照）"):
                body = discussion(name + separator + template.replace("{}", password))
                if privacy_classes(body) or self.repo(body) != [(ASSIGNED_RULE, 2)] or self.raw(body) != []:
                    self.fail(f"夹具不对：{what}换成普通口令，用仓库的规则应当正好在第 2 行报一处 {ASSIGNED_RULE}，"
                              "只用默认规则应当一处都不报")
                path = self.write(f"real-value-{number}.md", body)
                sent = self.send(["issue", "comment", "1", "--body-file", str(path)], gitleaks=self.gitleaks)
                self.assert_secret_refusal(sent, [(ASSIGNED_RULE, "--body-file", 2)], f"{what}，值是普通口令",
                                           (path.name,))
                self.assert_hints(sent, f"{what}，值是普通口令")
            with self.subTest(写法=number, 值="尖括号占位"):
                body = discussion(name + separator + template.replace("{}", PLACEHOLDER))
                if privacy_classes(body) or self.repo(body) != []:
                    self.fail(f"夹具不对：{what}，用仓库的规则直接喂给真 gitleaks 应当一处都不报")
                path = self.write(f"placeholder-{number}.md", body)
                argv = ["issue", "comment", "1", "--body-file", str(path)]
                self.assert_forwarded(self.send(argv, gitleaks=self.gitleaks), argv, b"", what)

    def test_hint_is_added_only_when_the_assigned_rule_is_among_the_hits(self):
        """要做的事 5：命中的规则里有 orcboard-assigned-secret 时才多加那两句；同一条文字里有几处这样的命中，
        两句也各只出现一次。别的规则命中时提示照旧。输出的最后一行仍是出路，只有这一行的评论发得出去。"""
        token, token_rule = self.token()
        other, other_rules = self.new_class_leak(14)
        first = discussed_line(*DISCUSSED_FORMS["变量默认值写成占位"][0])
        second = discussed_line(*DISCUSSED_FORMS["没有占位、规则有意多报的代码写法"][0])
        with self.subTest(命中="只有默认规则认的假令牌（保持）"):
            sent = self.send(["issue", "comment", "1", "--body", note(leak_line(token), at=3)],
                             gitleaks=self.gitleaks)
            self.assert_secret_refusal(sent, [(token_rule, "--body", 3)], "只有假令牌", NOTE_ROWS)
            self.assert_no_hints(sent, "只有假令牌")
        with self.subTest(命中="只有仓库补的另一类"):
            sent = self.send(["issue", "comment", "1", "--body", note(other, at=3)], gitleaks=self.gitleaks)
            self.assert_refused_by_one_of(sent, other_rules, "--body", 3, "只有仓库补的另一类", NOTE_ROWS)
            self.assert_no_hints(sent, "只有仓库补的另一类")
        with self.subTest(命中="「名字=值」和假令牌都有"):
            body = note(leak_line(token), at=2) + first + "\n"
            at = line_of(body, first)
            if self.repo(body) != sorted([(token_rule, 2), (ASSIGNED_RULE, at)]):
                self.fail("夹具不对：这条评论用仓库的规则应当正好报假令牌和「名字=值」两处")
            sent = self.send(["issue", "comment", "1", "--body", body], gitleaks=self.gitleaks)
            self.assert_secret_refusal(sent, [(token_rule, "--body", 2), (ASSIGNED_RULE, "--body", at)],
                                       "「名字=值」和假令牌都有", (*NOTE_ROWS, first))
            self.assert_hints(sent, "「名字=值」和假令牌都有")
        with self.subTest(命中="两行「名字=值」"):
            body = note(first, at=2) + second + "\n"
            at = line_of(body, second)
            if self.repo(body) != [(ASSIGNED_RULE, 2), (ASSIGNED_RULE, at)]:
                self.fail("夹具不对：这条评论用仓库的规则应当正好报两处「名字=值」")
            sent = self.send(["issue", "comment", "1", "--body", body], gitleaks=self.gitleaks)
            self.assert_secret_refusal(sent, [(ASSIGNED_RULE, "--body", 2), (ASSIGNED_RULE, "--body", at)],
                                       "两行「名字=值」", (*NOTE_ROWS, first, second))
            way_out = self.assert_hints(sent, "两行「名字=值」")
            argv = ["issue", "comment", "1", "--body", way_out]
            self.assert_forwarded(self.send(argv, gitleaks=self.gitleaks), argv, b"", "只有出路那一行的评论")


if __name__ == "__main__":
    unittest.main()
