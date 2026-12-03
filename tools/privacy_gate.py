#!/usr/bin/env python3
"""提交和推送时的隐私闸（#2756、#2760）：调 `skills/lead/scripts/privacy_scan.py`，按下面两个模式决定拦不拦。

用法（在检出根下跑）：
  python3 -I tools/privacy_gate.py                         扫受版本控制的文件内容（提交前钩子）
  python3 -I tools/privacy_gate.py message <说明文件>      查提交说明、分支名、作者和提交人邮箱（提交说明钩子）
  python3 -I tools/privacy_gate.py commits <范围> [--dest <去处>]
                                                           查一段提交：说明、引用名、邮箱、新增的行
  python3 -I tools/privacy_gate.py push <推送地址>         查将要推送的提交（推送钩子），标准输入是 git 给的引用行

- `CONTENT_MODE`：文件内容和提交新增的行。`report` 只打印各类条数、退出 0；`block` 有命中退出 1。
- `TEXT_MODE`：提交说明、分支名、标签名。`block` 有命中退出 1。
- 邮箱：作者和提交人的邮箱只有 `users.noreply.github.com` 或本地部分是 `noreply` 才放行。查一段提交时，去处
  （推送地址或 `GITHUB_REPOSITORY` 那种「组织/仓库」）归一化后整段是旧仓库（sha256 等于 `LEGACY_REPO_SHA256`）才不查邮箱；不看 `origin`。
- 推送：目的地不是 GitHub 直接放行。旧检出（有 `LEGACY_ROOT` 这个提交，或任何一个远端是旧仓库）只能推
  旧仓库，先于一切扫描，`privacy.rulesOnly` 打开也一样。扫的是 `git ls-remote` 读到的目的地里没有的提交，
  读不到就拒推；删除引用不扫。
- 名单缺失或不对退出 2，放置步骤见 docs/testing.md。`git config privacy.rulesOnly true` 时只跑通用规则并打印注记。
- 任何输出都不带命中的值和邮箱。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True

CONTENT_MODE = "block"
TEXT_MODE = "block"
# 旧仓库「组织/仓库」归一化（repo_of）后的 sha256，不写明文
LEGACY_REPO_SHA256 = "5fd0caf78e4565f4579b990e62bf306b5e957df8ed26bc04498a511235d2bbe0"
LEGACY_ROOT = "681bbb5a5a64e244120162ae3dac112958a36c34"

CORE = Path("skills/lead/scripts/privacy_scan.py")
NOREPLY_DOMAIN = "users.noreply.github.com"
SCISSORS = re.compile(r"^\S{1,2} -+ >8 -+$", re.MULTILINE)
RULES_ONLY_NOTE = "privacy_gate: 注记：privacy.rulesOnly 已打开，只跑通用规则，名单里的词没查"
LS_REMOTE_TIMEOUT = 120
PUSH_ROW = re.compile(r"\S+ (?P<new>[0-9a-f]{40}|[0-9a-f]{64}) (?P<ref>\S+) (?:[0-9a-f]{40}|[0-9a-f]{64})")


class Gate:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.rules_only = self.git("config", "--bool", "privacy.rulesOnly").stdout.strip() == "true"
        self.code = 0
        self.refusal = "提交不了"

    def git(self, *args: str, stdin: str | None = None, timeout: float | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.root), *args], input=stdin, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)

    def fail(self, code: int) -> None:
        self.code = max(self.code, code)

    def refuse(self, message: str, code: int = 1) -> None:
        print(f"privacy_gate: {message}", file=sys.stderr)
        self.fail(code)

    def core(self, *args: str, stdin: str | None = None, mode: str, title: str) -> None:
        """跑一次核心；有命中时按 mode 决定拦不拦。核心的输出本来就不带命中的值，原样转出来。"""
        argv = [sys.executable, "-I", str(self.root / CORE), *args, "--repo-dir", str(self.root)]
        if args[0] == "tree":
            argv.append("--strict")
        if mode == "report":
            argv.append("--counts")
        if self.rules_only:
            argv.append("--rules-only")
        res = subprocess.run(argv, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode not in (0, 1):
            sys.stderr.write(res.stderr)
            self.refuse(f"名单没放好，{self.refusal}；放置和核对步骤见 docs/testing.md", 2)
            return
        hits = res.returncode == 1 or (mode == "report" and any(
            line.split()[-1] != "0" for line in res.stdout.splitlines() if line.strip()))
        if mode == "report":
            print(f"privacy_gate: {title}，各类条数（{'只报告不拦' if hits else '干净'}）：")
            sys.stdout.write(res.stdout)
        elif hits:
            print(f"privacy_gate: {title}有命中，{self.refusal}（类别 位置 规则序号）：", file=sys.stderr)
            sys.stderr.write(res.stdout)
            self.fail(1)

    def check_email(self, email: str, who: str) -> None:
        local, _, domain = email.strip().rpartition("@")
        if not (domain.lower() == NOREPLY_DOMAIN or local.lower() == "noreply"):
            print(f"privacy_gate: {who}邮箱不是 noreply（要 *@{NOREPLY_DOMAIN} 或 noreply@…），{self.refusal}；"
                  "改 git config user.email 或 --author", file=sys.stderr)
            self.fail(1)

    def note(self) -> None:
        if self.rules_only:
            print(RULES_ONLY_NOTE, file=sys.stderr)


def ident_email(gate: Gate, var: str) -> str | None:
    """`git var` 给的身份（照顾 --author 和 GIT_*_EMAIL）里的邮箱。"""
    res = gate.git("var", var)
    match = re.search(r"<([^<>]*)>", res.stdout) if res.returncode == 0 else None
    return match[1] if match else None


def branch_name(gate: Gate) -> str:
    return gate.git("symbolic-ref", "-q", "HEAD").stdout.strip()


def message_text(path: Path) -> str:
    """git 会去掉的注释行和剪刀线以下的部分不算说明。"""
    raw = path.read_text(encoding="utf-8", errors="replace")
    cut = SCISSORS.search(raw)
    raw = raw[:cut.start()] if cut else raw
    res = subprocess.run(["git", "stripspace", "--strip-comments"], input=raw, capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    return res.stdout if res.returncode == 0 else raw


def check_message(gate: Gate, path: Path) -> None:
    gate.core("text", stdin=message_text(path), mode=TEXT_MODE, title="提交说明")
    branch = branch_name(gate)
    if branch:
        gate.core("text", stdin=branch + "\n", mode=TEXT_MODE, title="分支名")
    for var, who in (("GIT_AUTHOR_IDENT", "作者"), ("GIT_COMMITTER_IDENT", "提交人")):
        email = ident_email(gate, var)
        if email is None:
            print(f"privacy_gate: 取不到{who}邮箱，提交不了", file=sys.stderr)
            gate.fail(1)
        else:
            gate.check_email(email, who)


def repo_of(dest: str) -> str:
    """推送地址或「组织/仓库」归一化成小写的「组织/仓库」；认不出的原样（小写）返回，不会等于旧仓库。"""
    value = dest.strip().lower().rstrip("/")
    value = value.removesuffix(".git").rstrip("/")
    if "://" in value:
        rest = value.split("://", 1)[1]
        value = rest.split("/", 1)[1] if "/" in rest else ""
    elif re.match(r"^(?:[^/@:]+@)?[^/:]+:", value):
        value = value.split(":", 1)[1]
    return value.strip("/")


def is_legacy(dest: str) -> bool:
    """去处是不是旧仓库。"""
    return hashlib.sha256(repo_of(dest).encode("utf-8", "surrogateescape")).hexdigest() == LEGACY_REPO_SHA256


def is_github(dest: str) -> bool:
    """推送地址的主机是不是 GitHub（含 443 端口的 ssh 入口 ssh.github.com）；本地路径没有主机。"""
    value = dest.strip().lower()
    if "://" in value:
        host = value.split("://", 1)[1].split("/", 1)[0].rpartition("@")[2].split(":", 1)[0]
    else:
        scp = re.match(r"^(?:[^/:]*@)?([^/:]+):", value)
        host = scp[1] if scp else ""
    host = host.rstrip(".")
    return host == "github.com" or host.endswith(".github.com")


def check_commits(gate: Gate, rev_range: str, dest: str | None) -> None:
    if rev_range.startswith("-") or "\n" in rev_range:
        print("privacy_gate: 修订范围写法不对", file=sys.stderr)
        gate.fail(2)
        return
    gate.core("commits", "--parts", "message,ref", rev_range, mode=TEXT_MODE, title="提交说明和引用名")
    gate.core("commits", "--parts", "lines", rev_range, mode=CONTENT_MODE, title="这段提交新增的行")
    if dest is not None and is_legacy(dest):
        return
    res = gate.git("log", "--format=%h%x09%ae%x09%ce", rev_range, "--")
    if res.returncode != 0:
        print("privacy_gate: 修订范围认不出", file=sys.stderr)
        gate.fail(2)
        return
    check_log_emails(gate, res.stdout)


def check_log_emails(gate: Gate, log: str) -> None:
    """log 每行是 `%h<制表符>%ae<制表符>%ce`。"""
    for line in log.splitlines():
        sha, author, committer = (line.split("\t") + ["", ""])[:3]
        gate.check_email(author, f"提交 {sha} 的作者")
        gate.check_email(committer, f"提交 {sha} 的提交人")


def is_legacy_checkout(gate: Gate) -> bool:
    """有旧仓库的根提交，或任何一个远端地址是旧仓库。地址看设置里写的，也看 insteadOf 改写后的。"""
    if gate.git("cat-file", "-e", LEGACY_ROOT).returncode == 0:
        return True
    written = gate.git("config", "-z", "--get-regexp", r"^remote\..*\.(url|pushurl)$").stdout.split("\0")
    urls = [item.partition("\n")[2] for item in written]
    urls += [line.partition("\t")[2].rsplit(" (", 1)[0] for line in gate.git("remote", "-v").stdout.splitlines()]
    return any(is_legacy(url) for url in urls)


def destination_commits(gate: Gate, dest: str) -> list[str] | None:
    """目的地现在的引用指着、本地也有的提交；目的地读不到给 None。附注标签在 ls-remote 里另有一行指着提交。"""
    try:
        listed = gate.git("ls-remote", "--", dest, timeout=LS_REMOTE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    if listed.returncode != 0:
        return None
    shas = dict.fromkeys(line.split("\t", 1)[0] for line in listed.stdout.splitlines())
    if not shas:
        return []
    known = gate.git("cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="".join(f"{sha}\n" for sha in shas))
    if known.returncode != 0:
        return None
    return [line.split(" ")[0] for line in known.stdout.splitlines() if line.endswith(" commit")]


def check_push(gate: Gate, dest: str, rows: list[str]) -> None:
    gate.refusal = "推不了"
    legacy_dest = is_legacy(dest)
    if not legacy_dest and is_legacy_checkout(gate):
        gate.refuse("旧检出只能推旧仓库；新仓库只从导出目录推")
        return
    pushed = []
    for row in rows:
        match = PUSH_ROW.fullmatch(row)
        if match is None:
            gate.refuse("标准输入不是 git 给推送钩子的引用行，推不了", 2)
            return
        if set(match["new"]) != {"0"}:
            pushed.append(match)
    if not pushed:
        return
    # git 的报错可能带着地址里的令牌，不转出来。
    present = destination_commits(gate, dest)
    if present is None:
        gate.refuse("读不到目的地现在的引用（git ls-remote 失败），不知道哪些提交要扫，推不了", 2)
        return
    exclude = [f"^{sha}" for sha in present]
    revs = [match["new"] for match in pushed] + exclude
    listed = gate.git("--no-replace-objects", "rev-list", "--stdin", stdin="".join(f"{rev}\n" for rev in revs))
    if listed.returncode != 0:
        gate.refuse("算不出将要推送的提交（git rev-list 失败），推不了", 2)
        return
    pending = listed.stdout.split()
    print(f"privacy_gate: 待扫提交 {len(pending)} 个（目的地还没有的）")
    # 远端那一侧的旧提交写成 0：排除项只认 ls-remote 读到的。
    feed = "".join(f"{match['ref']} {match['new']} {match['ref']} {'0' * len(match['new'])}\n" for match in pushed)
    gate.core("commits", "--parts", "message,ref", "--pre-push", *exclude, stdin=feed, mode=TEXT_MODE, title="提交说明和引用名")
    if not pending:
        return
    gate.core("commits", "--parts", "lines", "--pre-push", *exclude, stdin=feed, mode=CONTENT_MODE, title="将要推送的提交新增的行")
    if legacy_dest:
        return
    res = gate.git("--no-replace-objects", "-c", "log.showSignature=false", "log", "--no-walk=unsorted", "--stdin",
                   "--format=%h%x09%ae%x09%ce", stdin="".join(f"{sha}\n" for sha in pending))
    if res.returncode != 0:
        gate.refuse("读不出提交的邮箱（git log 失败），推不了", 2)
        return
    check_log_emails(gate, res.stdout)


def usage() -> int:
    print("用法：privacy_gate.py | message <说明文件> | commits <范围> [--dest <去处>] | push <推送地址>", file=sys.stderr)
    return 2


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode != 0:
        print("privacy_gate: 不在 git 检出里", file=sys.stderr)
        return 2
    if len(argv) == 2 and argv[0] == "push" and not is_github(argv[1]):
        return 0
    gate = Gate(Path(top.stdout.strip()))
    if not argv:
        gate.core("tree", mode=CONTENT_MODE, title="受版本控制的文件")
    elif argv[0] == "message" and len(argv) == 2:
        check_message(gate, Path(argv[1]))
    elif argv[0] == "commits" and len(argv) == 2:
        check_commits(gate, argv[1], None)
    elif argv[0] == "commits" and len(argv) == 4 and argv[2] == "--dest":
        check_commits(gate, argv[1], argv[3])
    elif argv[0] == "push" and len(argv) == 2:
        check_push(gate, argv[1], sys.stdin.buffer.read().decode("utf-8", "replace").splitlines())
    else:
        return usage()
    gate.note()
    sys.stdout.flush()
    return gate.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
