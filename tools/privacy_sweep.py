#!/usr/bin/env python3
"""在 GitHub CI 上跑不带词表的隐私规则扫描（#29）。

用法（在检出根下跑）：
  python3 -I tools/privacy_sweep.py ci

从环境变量读取 EVENT、REF、SHA、BEFORE，定出提交范围后依次调用：
  skills/lead/scripts/privacy_scan.py commits --rules-only <范围...>
  skills/lead/scripts/privacy_scan.py tree --rules-only --strict

退出码：
  0  两次扫描都干净
  1  两次里任何一次有命中（原样输出命中的位置行，不含命中的值）
  2  环境或 git 异常、找不到扫描程序、或两次里任何一次没跑成（输出一行固定原因）
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

SCANNER_REL = Path("skills") / "lead" / "scripts" / "privacy_scan.py"
GIT_HOOK_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
GIT_TIMEOUT_SECONDS = 300
SCAN_TIMEOUT_SECONDS = 600


class SweepError(Exception):
    """无法完成扫描时抛出的固定单行原因（不带路径、提交和外部程序报错原文）。"""


class SweepParser(argparse.ArgumentParser):
    """参数错误时只抛统一原因，不泄露命令行原文。"""

    def error(self, message: str) -> None:
        raise SweepError("privacy_sweep: 参数不对")


def clear_git_hook_vars() -> None:
    """去掉 git 钩子可能带入的环境覆盖变量，避免工作目录或仓库指偏。"""
    for name in GIT_HOOK_VARS:
        os.environ.pop(name, None)


def git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in GIT_HOOK_VARS}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def scanner_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in GIT_HOOK_VARS and key != "PRIVACY_TERMS"
    }


def run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", *args],
            cwd=cwd,
            env=git_env(),
            input="",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SweepError("privacy_sweep: git 运行失败") from None


def find_repo_root(start: Path) -> Path:
    res = run_git(start, "rev-parse", "--show-toplevel")
    if res.returncode != 0:
        if "not a git repository" in res.stderr.lower():
            raise SweepError("privacy_sweep: 当前目录不是 git 检出")
        raise SweepError("privacy_sweep: git 运行失败")
    top = res.stdout.strip()
    if not top:
        raise SweepError("privacy_sweep: 当前目录不是 git 检出")
    root = Path(top)
    if not root.is_dir():
        raise SweepError("privacy_sweep: 当前目录不是 git 检出")
    return root


def valid_rev_token(value: str) -> bool:
    return bool(value) and not value.startswith("-") and not any(ch.isspace() for ch in value)


def has_commit(repo_root: Path, rev: str) -> str | None:
    """rev 解析成存在的提交时返回完整 sha，不存在或不是提交返回 None，git 异常抛 SweepError。"""
    if not valid_rev_token(rev) or not rev.strip("0"):
        return None
    res = run_git(repo_root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if res.returncode == 0:
        sha = res.stdout.strip()
        return sha or None
    if res.returncode == 1:
        return None
    raise SweepError("privacy_sweep: git 运行失败")


def fetch_main(repo_root: Path) -> None:
    res = run_git(
        repo_root,
        "fetch",
        "--no-tags",
        "origin",
        "+refs/heads/main:refs/remotes/origin/main",
    )
    if res.returncode != 0:
        raise SweepError("privacy_sweep: 取远端引用失败")


def fetch_all_refs(repo_root: Path) -> None:
    res = run_git(
        repo_root,
        "fetch",
        "--prune",
        "origin",
        "+refs/heads/*:refs/remotes/origin/*",
        "+refs/tags/*:refs/tags/*",
    )
    if res.returncode != 0:
        raise SweepError("privacy_sweep: 取远端引用失败")


def all_commit_revs(repo_root: Path) -> list[str]:
    """列出全部分支、远端分支和标签的引用名（以及 HEAD），用于全量 commits 扫描。"""
    res = run_git(
        repo_root,
        "for-each-ref",
        "--format=%(refname)\t%(symref)\t%(objecttype)\t%(*objecttype)",
        "refs/heads",
        "refs/remotes/origin",
        "refs/tags",
    )
    if res.returncode != 0:
        raise SweepError("privacy_sweep: 列出引用失败")

    revs: list[str] = []
    for line in res.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 4:
            continue
        refname, symref, obj_type, peeled_type = parts
        if symref or not valid_rev_token(refname):
            continue
        if obj_type == "commit" or peeled_type == "commit":
            revs.append(refname)
        elif obj_type == "tag" and peeled_type == "tag":
            if has_commit(repo_root, refname) is not None:
                revs.append(refname)

    if has_commit(repo_root, "HEAD") is not None:
        revs.append("HEAD")
    if not revs:
        raise SweepError("privacy_sweep: 没有可扫的引用")
    return revs


def resolve_commit_revs(repo_root: Path) -> list[str]:
    event = os.environ.get("EVENT", "")
    ref = os.environ.get("REF", "")
    sha = os.environ.get("SHA", "")
    before = os.environ.get("BEFORE", "")

    if event == "pull_request":
        res = run_git(repo_root, "rev-list", "--parents", "-n", "1", "HEAD")
        if res.returncode != 0:
            raise SweepError("privacy_sweep: git 运行失败")
        parents = res.stdout.split()[1:]
        if len(parents) == 2:
            p1 = has_commit(repo_root, parents[0])
            p2 = has_commit(repo_root, parents[1])
            if p1 is not None and p2 is not None:
                return [f"{p1}..{p2}"]
        fetch_all_refs(repo_root)
        return all_commit_revs(repo_root)

    if event == "push" and ref in ("refs/heads/dev", "refs/heads/ui-a"):
        fetch_main(repo_root)
        if not valid_rev_token(sha):
            raise SweepError("privacy_sweep: 缺少有效的 SHA")
        if has_commit(repo_root, "refs/remotes/origin/main") is None:
            raise SweepError("privacy_sweep: 找不到远端 main 分支")
        return [f"refs/remotes/origin/main..{sha}"]

    if event == "push" and ref == "refs/heads/main":
        if not valid_rev_token(sha):
            raise SweepError("privacy_sweep: 缺少有效的 SHA")
        before_sha = has_commit(repo_root, before)
        if before_sha is not None:
            return [f"{before_sha}..{sha}"]
        fetch_all_refs(repo_root)
        return all_commit_revs(repo_root)

    fetch_all_refs(repo_root)
    return all_commit_revs(repo_root)


def run_scanner(repo_root: Path, subcommand: str, args: list[str], fail_reason: str) -> tuple[int, str]:
    argv = [sys.executable, "-I", str(SCANNER_REL), subcommand, *args]
    try:
        res = subprocess.run(
            argv,
            cwd=repo_root,
            env=scanner_env(),
            input="",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SCAN_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SweepError(fail_reason) from None
    if res.returncode not in (0, 1):
        raise SweepError(fail_reason)
    return res.returncode, res.stdout


def run_ci() -> int:
    repo_root = find_repo_root(Path.cwd())
    if not (repo_root / SCANNER_REL).is_file():
        raise SweepError("privacy_sweep: 找不到隐私扫描程序")

    revs = resolve_commit_revs(repo_root)
    event = os.environ.get("EVENT", "")
    ref = os.environ.get("REF", "").strip()
    commits_args = ["--rules-only"]
    if event in ("pull_request", "push") and ref:
        if ref.startswith("-") or any(ch.isspace() for ch in ref):
            raise SweepError("privacy_sweep: 参数不对")
        commits_args.extend(["--ref", ref])
    commits_args.extend(revs)
    commits_code, commits_out = run_scanner(
        repo_root,
        "commits",
        commits_args,
        "privacy_sweep: 扫提交没有跑成",
    )
    tree_code, tree_out = run_scanner(
        repo_root,
        "tree",
        ["--rules-only", "--strict"],
        "privacy_sweep: 扫文件没有跑成",
    )

    for text in (commits_out, tree_out):
        if text:
            sys.stdout.write(text)
            if not text.endswith("\n"):
                sys.stdout.write("\n")

    return 1 if (commits_code == 1 or tree_code == 1) else 0


def build_parser() -> SweepParser:
    parser = SweepParser(description="在 GitHub CI 上跑不带词表的隐私规则扫描。", allow_abbrev=False)
    subparsers = parser.add_subparsers(dest="command", required=True, parser_class=SweepParser)
    subparsers.add_parser("ci", help="按 CI 事件定出范围并跑提交扫描与文件扫描", allow_abbrev=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    clear_git_hook_vars()
    try:
        args = build_parser().parse_args(argv)
        if args.command == "ci":
            return run_ci()
        raise SweepError("privacy_sweep: 参数不对")
    except SweepError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"privacy_sweep: 内部错误 {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
