#!/usr/bin/env python3
"""从一个提交的树导出单提交的新仓库（#2762）：公开仓库的初始提交只带这棵树，不带旧历史、旧邮箱。

用法：
  python3 tools/export_fresh.py --tree <提交> --to <空目录> --name <名> --email <noreply 邮箱> [--rehearse]

做什么：`git archive` 解到空目录，建仓库，装好 `core.hooksPath`，做一次提交，`main` 和 `dev` 都指向它，再读回来自证。
源检出是本脚本所在的检出，只读。脚本不联网，也没有任何往外送或在网上建仓库的命令。

拒绝（退出 2，目标目录清回空的）：目标不是空目录，或在旧检出（含它的其他工作树）里面；邮箱不是
`users.noreply.github.com`；源检出有没提交的改动或没跟踪的文件；树里任何一层有 `.gitattributes`、`.gitmodules`
（会改变 `git archive` 的内容）；隐私扫描有命中或跑不成；密钥扫描有命中或读不全；自证有一条对不上。

`--rehearse`：隐私命中不拒绝，只打印 `publishable=no`（没有命中打印 `publishable=yes`），其余照拒。再把导出的仓库做成
本地裸仓库，从它克隆一份，在克隆里跑 `tools/check.sh` 全量和 `npm run check`，找出依赖旧历史的测试。
检查的输出走 stderr；stdout 只有结论行，`checks=` 后面是没过的检查个数。有没过的退出 1。
裸仓库和克隆用完即删；要复查就从导出目录再克隆一份。

提交用 `git commit-tree` 做，不触发提交前钩子：那个钩子按「和旧提交比改了什么」挑测试，初始提交没有可比的，
整套检查由 `--rehearse` 和公开前那一遍负责。提交时间按 UTC 写，不带本机时区。
"""

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET_SCAN = ROOT / "tools" / "secret_scan.py"
PRIVACY_SCAN = ROOT / "skills" / "lead" / "scripts" / "privacy_scan.py"
NOREPLY = re.compile(r"[A-Za-z0-9+\-\[\]]+@users\.noreply\.github\.com")
BAD_NAME = re.compile(r"[<>@\x00-\x1f\x7f]")
BLOCKED_FILES = (".gitattributes", ".gitmodules")
MESSAGE = "Initial commit\n"
# 会让 tools/check.sh 少跑的开关：演练要全量，调用者环境里的这些不带进去。
CHECK_SWITCHES = ("EVENT", "GITHUB_EVENT_NAME", "HEAD_REF", "BASE_REF", "SKIP_PYTHON_TESTS", "SKIP_PYTHON_UNITTEST",
                  "LEAD_GROUP_SKIP")


class Refuse(Exception):
    """不导出。信息里不许带命中的值。"""


# ── 子进程 ──

def plain_env():
    """调用者的环境，去掉会把 git 指到别的仓库的变量。"""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(cwd, *args, stdin=None, extra=None):
    """只认仓库自己的设置：调用者的身份、默认分支、忽略规则、属性、替换引用都不算数。返回 bytes。"""
    env = plain_env()
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file",
               GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
               XDG_CONFIG_HOME=os.devnull, LC_ALL="C", **(extra or {}))
    proc = subprocess.run(["git", "-c", "core.fsmonitor=false", *args], cwd=cwd, env=env, input=stdin, capture_output=True)
    if proc.returncode:
        raise Refuse(f"git {args[0]} 失败（退出码 {proc.returncode}）")
    return proc.stdout


def git_text(cwd, *args, **kwargs):
    return os.fsdecode(git(cwd, *args, **kwargs)).strip()


def scan(script, *args):
    """跑一个扫描脚本。它的输出只有类别、文件和行号，不带命中的值，转到 stderr。"""
    proc = subprocess.run([sys.executable, "-I", "-B", str(script), *args], cwd=ROOT, env=plain_env(),
                          stdin=subprocess.DEVNULL, capture_output=True)
    sys.stderr.write((proc.stdout + proc.stderr).decode("utf-8", "replace"))
    sys.stderr.flush()
    return proc.returncode


# ── 导出前的检查 ──

def check_args(args):
    if not NOREPLY.fullmatch(args.email):
        raise Refuse("--email 要是 users.noreply.github.com 的邮箱")
    if not args.name.strip() or BAD_NAME.search(args.name):
        raise Refuse("--name 不能是空的，也不能带尖括号、@ 或控制字符")


def check_target(target):
    if not target.is_dir():
        raise Refuse("--to 不是目录")
    if any(target.iterdir()):
        raise Refuse("--to 不是空目录")
    checkouts = [ROOT, Path(git_text(ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir"))]
    for row in git(ROOT, "worktree", "list", "--porcelain", "-z").split(b"\0"):
        if row.startswith(b"worktree "):
            checkouts.append(Path(os.fsdecode(row[len(b"worktree "):])))
    if any(target.is_relative_to(path.resolve()) for path in checkouts):
        raise Refuse("--to 在旧检出里面")


def check_source(rev):
    """返回要导出的提交。"""
    if Path(git_text(ROOT, "rev-parse", "--show-toplevel")).resolve() != ROOT:
        raise Refuse("本脚本不在 git 检出的 tools/ 下")
    if git(ROOT, "status", "--porcelain", "-z", "--untracked-files=all"):
        raise Refuse("源检出不干净：有没提交的改动或没跟踪的文件")
    commit = git_text(ROOT, "rev-parse", "--verify", "--end-of-options", rev + "^{commit}")
    for name in git(ROOT, "ls-tree", "-r", "-z", "--name-only", commit).split(b"\0"):
        base = os.fsdecode(name).rpartition("/")[2]
        if base.lower() in BLOCKED_FILES:
            raise Refuse(f"树里有 {base.lower()}，git archive 的内容会变")
    return commit


# ── 导出 ──

def build(commit, target, name, email, rehearse):
    """在空目录里造出单提交的仓库，返回隐私扫描有没有命中。引用最后才建：前面哪一步拒绝都不会留下提交。"""
    archive = git(ROOT, "archive", "--format=tar", commit)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(target, filter="data")
    git(target, "init", "-q", "-b", "main", "--template=")
    git(target, "config", "core.hooksPath", ".githooks")
    git(target, "add", "-A", "-f")
    tree = git_text(target, "write-tree")
    if tree != git_text(ROOT, "rev-parse", commit + "^{tree}"):
        raise Refuse("新树哈希和源提交的树哈希不同")

    if scan(SECRET_SCAN, "tree", "--dir", str(target)):
        raise Refuse("密钥扫描没通过")
    privacy = scan(PRIVACY_SCAN, "tree", "--strict", "--counts", "--repo-dir", str(target))
    if privacy not in (0, 1):
        raise Refuse("隐私扫描没跑成")
    if privacy and not rehearse:
        raise Refuse("隐私扫描有命中")

    who = {"TZ": "UTC"}
    for role in ("AUTHOR", "COMMITTER"):
        who.update({f"GIT_{role}_NAME": name, f"GIT_{role}_EMAIL": email})
    made = git_text(target, "commit-tree", tree, stdin=MESSAGE.encode(), extra=who)
    git(target, "update-ref", "refs/heads/main", made)
    git(target, "update-ref", "refs/heads/dev", made)
    return bool(privacy)


def prove(commit, target, email):
    """从导出的仓库里读回来自证，逐条打印；有一条对不上就拒绝。"""
    commits = git_text(target, "rev-list", "--all", "--count")
    tags = git_text(target, "tag", "--list").split()
    remotes = git_text(target, "remote").split()
    refs = git_text(target, "for-each-ref", "--format=%(refname)").split()
    same = git_text(target, "rev-parse", "main^{tree}") == git_text(ROOT, "rev-parse", commit + "^{tree}")
    author, committer = git_text(target, "log", "-1", "--format=%ae%n%ce", "main").splitlines()
    counts = dict(row.split(": ") for row in git_text(target, "count-objects", "-v").splitlines())
    objects = int(counts["count"]) + int(counts["in-pack"])
    reachable = len(git(target, "rev-list", "--all", "--objects").splitlines())

    print(f"commits={commits} tree={'same' if same else 'different'}")
    print(f"tags={len(tags)} remotes={len(remotes)} refs={','.join(refs)}")
    print(f"objects={objects} reachable={reachable}")
    print(f"author={author} committer={committer}")
    print("outside=yes")  # check_target 已核对，在里面的走不到这里
    if not (commits == "1" and same and not tags and not remotes and refs == ["refs/heads/dev", "refs/heads/main"]
            and objects == reachable and author == committer == email):
        raise Refuse("自证有一条对不上")


# ── 演练 ──

def run_check(label, argv, cwd, env):
    print(f"== {label}", file=sys.stderr, flush=True)
    try:
        code = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=sys.stderr.fileno()).returncode
    except OSError as e:
        print(f"跑不起来：{e.strerror}", file=sys.stderr)
        code = 127
    print(f"check {label} exit={code}", flush=True)
    return code


def rehearse_checks(target, work):
    """在 `work` 里：裸仓库 → 克隆 → 在克隆里跑检查。返回没过的个数。"""
    bare, clone = work / "origin.git", work / "clone"
    git(work, "clone", "-q", "--bare", "--no-hardlinks", "--template=", str(target), str(bare))
    git(bare, "remote", "remove", "origin")
    git(work, "clone", "-q", "--no-hardlinks", "--template=", str(bare), str(clone))

    env = {k: v for k, v in plain_env().items() if k not in CHECK_SWITCHES}
    # 克隆不能在测试的临时目录下面：测试的守卫把临时目录里的命令当成替身放行，守卫自己的用例就会红。
    tmp = work / "tmp"
    tmp.mkdir()
    env.update(FULL="1", TMPDIR=str(tmp))
    ui = clone / "ui"
    codes = [run_check("tools/check.sh", ["./tools/check.sh"], clone, env)]
    # check.sh 会先装依赖；它在那之前就停了的话，这里补装，免得 npm run check 因为没有依赖而红。
    if not (ui / "node_modules").is_dir():
        run_check("npm-ci", ["npm", "ci"], ui, env)
    codes.append(run_check("npm-run-check", ["npm", "run", "check"], ui, env))

    return sum(code != 0 for code in codes)


def clear(target):
    """目标目录进来时是空的，里面的东西都是本脚本刚放的。"""
    for child in target.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description="从一个提交的树导出单提交的新仓库", allow_abbrev=False)
    parser.add_argument("--tree", required=True, help="要导出的提交")
    parser.add_argument("--to", required=True, type=Path, help="空目录，在旧检出外面")
    parser.add_argument("--name", required=True, help="作者和提交人的名字")
    parser.add_argument("--email", required=True, help="作者和提交人的邮箱，只认 users.noreply.github.com")
    parser.add_argument("--rehearse", action="store_true", help="演练：隐私命中不拒绝，并在克隆里跑整套检查")
    args = parser.parse_args(argv)

    try:
        check_args(args)
        target = args.to.resolve()
        check_target(target)
        commit = check_source(args.tree)
        try:
            hits = build(commit, target, args.name, args.email, args.rehearse)
            prove(commit, target, args.email)
        except BaseException:
            clear(target)
            raise
    except Refuse as problem:
        print(f"export_fresh: 拒绝：{problem}", file=sys.stderr)
        return 2
    if not args.rehearse:
        return 0
    print(f"publishable={'no' if hits else 'yes'}", flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix="export-fresh-rehearse-", ignore_cleanup_errors=True) as work:
            failed = rehearse_checks(target, Path(work).resolve())
    except Refuse as problem:
        print(f"export_fresh: 演练没跑成：{problem}", file=sys.stderr)
        return 2
    print(f"checks={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
