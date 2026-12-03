#!/usr/bin/env python3
"""使用固定版本 gitleaks 扫描目录树、全部引用历史或指定提交范围的密钥（#14）。

用法（通常在检出根下跑）：
  python3 -I tools/secret_sweep.py tree [--dir <目录>]       扫目录；仓库只扫受版本控制的文件，非仓库扫全部文件
  python3 -I tools/secret_sweep.py refs [--repo-dir <仓库>]  扫全部引用能到的全部提交
  python3 -I tools/secret_sweep.py range <旧提交> <新提交>   扫这一段新增的提交

退出码：
  0  干净
  1  有命中（仅输出规则名、文件、行号及提交短 sha，绝不输出命中值）
  2  找不到固定版本的 gitleaks、配置缺失、工具或 git 出错、参数错误、range 含三个及以上双亲的合并
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import secret_gate  # noqa: E402

GIT_HOOK_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


def clear_git_hook_vars() -> None:
    """去掉 git 钩子可能带入的环境覆盖变量，避免 --dir / --repo-dir 指偏。"""
    for name in GIT_HOOK_VARS:
        os.environ.pop(name, None)


def find_repo_root(start: Path, *, allow_bare: bool = False) -> Path | None:
    """从 start 找 git 仓库根目录；不在 git 仓库里或 git 出错返回 None。"""
    try:
        top = secret_gate.run_git(start, "rev-parse", "--show-toplevel")
    except OSError as exc:
        print(f"secret_sweep: 无法运行 git（{exc}），不放行", file=sys.stderr)
        return None
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip())
    if allow_bare:
        try:
            bare = secret_gate.run_git(start, "rev-parse", "--is-bare-repository")
        except OSError as exc:
            print(f"secret_sweep: 无法运行 git（{exc}），不放行", file=sys.stderr)
            return None
        if bare.returncode == 0 and bare.stdout.strip() == "true":
            return start.resolve()
    print("secret_sweep: 不在 git 检出里，不放行", file=sys.stderr)
    return None


def classify_dir(target: Path) -> tuple[str, Path, Path] | None:
    """判断 target 是仓库工作树还是普通目录；出错返回 None。"""
    try:
        inside = secret_gate.run_git(target, "rev-parse", "--is-inside-work-tree")
    except OSError as exc:
        print(f"secret_sweep: 无法运行 git（{exc}），不放行", file=sys.stderr)
        return None
    if inside.returncode == 0:
        if inside.stdout.strip() != "true":
            print(f"secret_sweep: {target} 不是仓库工作树，不放行", file=sys.stderr)
            return None
        repo_root = find_repo_root(target)
        if repo_root is None:
            return None
        return "repo", target, repo_root
    if "not a git repository" in inside.stderr.lower():
        return "plain", target, target
    print(f"secret_sweep: 检查目录 {target} 是否为仓库失败（git 退出码 {inside.returncode}），不放行", file=sys.stderr)
    return None


def run_gitleaks_dir(
    binary: Path,
    scan_dir: Path,
    config: Path,
) -> tuple[int, list[dict[str, object]]]:
    """在 scan_dir 根下以 `.` 调用 gitleaks dir，参数和报错规矩与 secret_gate.run_gitleaks 一致。"""
    argv = [
        str(binary),
        "dir",
        ".",
        "--no-banner",
        "--no-color",
        "--redact",
        "--exit-code",
        str(secret_gate.LEAKS_EXIT_CODE),
        "-c",
        str(config),
        "-f",
        "json",
        "-r",
        "-",
    ]
    try:
        res = subprocess.run(
            argv,
            cwd=scan_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=secret_gate.GITLEAKS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        print("secret_sweep: gitleaks 运行超时，不放行", file=sys.stderr)
        return 2, []
    except OSError as exc:
        print(f"secret_sweep: 无法启动 gitleaks（{exc}），不放行", file=sys.stderr)
        return 2, []

    if res.returncode == secret_gate.LEAKS_EXIT_CODE:
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            print("secret_sweep: gitleaks 输出无法解析，不放行", file=sys.stderr)
            return 2, []
        if not isinstance(data, list) or not data:
            print("secret_sweep: gitleaks 命中报告为空或格式异常，不放行", file=sys.stderr)
            return 2, []
        findings = [item for item in data if isinstance(item, dict)]
        if len(findings) != len(data):
            print("secret_sweep: gitleaks 命中条目格式异常，不放行", file=sys.stderr)
            return 2, []
        return 1, findings

    if res.returncode == 0:
        if secret_gate.stderr_has_error(res.stderr):
            print("secret_sweep: gitleaks 日志报 ERR/FTL，不放行", file=sys.stderr)
            return 2, []
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            print("secret_sweep: gitleaks 输出不是有效 JSON，不放行", file=sys.stderr)
            return 2, []
        if data not in ([], None):
            print("secret_sweep: gitleaks 返回 0 但报告非空，不放行", file=sys.stderr)
            return 2, []
        return 0, []

    print(f"secret_sweep: gitleaks 运行失败（退出码 {res.returncode}），不放行", file=sys.stderr)
    return 2, []


def export_tracked_files(target: Path, export_dir: Path) -> bool:
    """按 git ls-files 把 target 下受版本控制的文件导到 export_dir；失败返回 False。"""
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-s", "-z"],
            cwd=target,
            capture_output=True,
            timeout=secret_gate.GITLEAKS_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"secret_sweep: 列出受版本控制的文件失败（{exc}），不放行", file=sys.stderr)
        return False
    if listed.returncode != 0:
        print(f"secret_sweep: git ls-files 失败（退出码 {listed.returncode}），不放行", file=sys.stderr)
        return False

    seen: set[str] = set()
    for entry in listed.stdout.split(b"\0"):
        if not entry:
            continue
        meta, sep, raw_path = entry.partition(b"\t")
        if not sep:
            print("secret_sweep: git ls-files 输出格式异常，不放行", file=sys.stderr)
            return False
        mode = meta.split(b" ", 1)[0]
        if mode == b"160000":
            continue
        rel = os.fsdecode(raw_path)
        if rel in seen:
            continue
        seen.add(rel)
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            print(f"secret_sweep: 异常路径 {rel!r}，不放行", file=sys.stderr)
            return False
        src = target / rel_path
        if not os.path.lexists(src):
            continue
        dst = export_dir / rel_path
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if os.path.islink(src):
                os.symlink(os.readlink(src), dst)
            elif os.path.isfile(src):
                shutil.copyfile(src, dst)
            else:
                print(f"secret_sweep: 无法导出非常规文件 {rel}，不放行", file=sys.stderr)
                return False
        except OSError as exc:
            print(f"secret_sweep: 导出 {rel} 失败（{exc}），不放行", file=sys.stderr)
            return False
    return True


def sweep_tree(dir_arg: str | None) -> int:
    """扫目录里的文件；仓库只扫受版本控制的文件，非仓库扫全部文件。"""
    if dir_arg is None:
        repo_root = find_repo_root(Path.cwd())
        if repo_root is None:
            return 2
        kind, target, config_anchor = "repo", repo_root, repo_root
    else:
        if not dir_arg.strip():
            print("secret_sweep: --dir 不能为空", file=sys.stderr)
            return 2
        target = Path(dir_arg).resolve()
        if not target.is_dir():
            print(f"secret_sweep: 目录不存在或不是目录：{dir_arg}", file=sys.stderr)
            return 2
        classified = classify_dir(target)
        if classified is None:
            return 2
        kind, target, config_anchor = classified

    resolved = secret_gate.require_gitleaks_and_config(config_anchor)
    if resolved is None:
        return 2
    binary, config = resolved

    if kind == "plain":
        code, findings = run_gitleaks_dir(binary, target, config)
    else:
        with tempfile.TemporaryDirectory(prefix="secret-sweep-") as tmp_dir:
            export_dir = Path(tmp_dir)
            if not export_tracked_files(target, export_dir):
                return 2
            code, findings = run_gitleaks_dir(binary, export_dir, config)

    if code == 1:
        report_root = config_anchor if target == config_anchor else target
        secret_gate.report_findings(report_root, findings)
    return code


def sweep_refs(repo_dir_arg: str | None) -> int:
    """扫全部引用能到的全部提交（含合并提交与三个及以上双亲的合并）。"""
    if repo_dir_arg is None:
        repo_root = find_repo_root(Path.cwd(), allow_bare=True)
    else:
        if not repo_dir_arg.strip():
            print("secret_sweep: --repo-dir 不能为空", file=sys.stderr)
            return 2
        target = Path(repo_dir_arg)
        if not target.is_dir():
            print(f"secret_sweep: 仓库目录不存在或不是目录：{repo_dir_arg}", file=sys.stderr)
            return 2
        repo_root = find_repo_root(target.resolve(), allow_bare=True)
    if repo_root is None:
        return 2

    resolved = secret_gate.require_gitleaks_and_config(repo_root)
    if resolved is None:
        return 2
    binary, config = resolved

    try:
        octo_res = secret_gate.run_git(
            repo_root,
            "--no-replace-objects",
            "rev-list",
            "--all",
            "--min-parents=3",
        )
    except OSError as exc:
        print(f"secret_sweep: 无法运行 git（{exc}），不放行", file=sys.stderr)
        return 2
    if octo_res.returncode != 0:
        print("secret_sweep: 列出全部引用提交失败（git rev-list 失败），不放行", file=sys.stderr)
        return 2
    octopus = octo_res.stdout.split()

    all_findings: list[dict[str, object]] = []
    code, findings = secret_gate.run_gitleaks(binary, repo_root, config, ["--log-opts=--all --remerge-diff"])
    if code == 2:
        return 2
    if code == 1:
        all_findings.extend(findings)

    for start in range(0, len(octopus), secret_gate.PUSH_BATCH_SIZE):
        batch = octopus[start : start + secret_gate.PUSH_BATCH_SIZE]
        log_opts = "--no-walk=unsorted -m " + " ".join(batch)
        code, batch_findings = secret_gate.run_gitleaks(binary, repo_root, config, [f"--log-opts={log_opts}"])
        if code == 2:
            return 2
        if code == 1:
            all_findings.extend(batch_findings)

    if all_findings:
        secret_gate.report_findings(repo_root, all_findings)
        return 1
    return 0


def resolve_commit(repo_root: Path, rev: str) -> str | None:
    """解析提交标识，失败或含非法前缀返回 None。"""
    if not rev or rev.startswith("-") or any(ch.isspace() for ch in rev):
        return None
    try:
        res = secret_gate.run_git(
            repo_root,
            "--no-replace-objects",
            "rev-parse",
            "--verify",
            "--quiet",
            f"{rev}^{{commit}}",
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    return sha or None


def sweep_range(old_rev: str, new_rev: str) -> int:
    """扫 old_rev..new_rev 这一段新增的提交（拒绝三个及以上双亲的合并）。"""
    repo_root = find_repo_root(Path.cwd(), allow_bare=True)
    if repo_root is None:
        return 2

    resolved = secret_gate.require_gitleaks_and_config(repo_root)
    if resolved is None:
        return 2
    binary, config = resolved

    old_sha = resolve_commit(repo_root, old_rev)
    if old_sha is None:
        print(f"secret_sweep: 找不到旧提交 {old_rev}，不放行", file=sys.stderr)
        return 2
    new_sha = resolve_commit(repo_root, new_rev)
    if new_sha is None:
        print(f"secret_sweep: 找不到新提交 {new_rev}，不放行", file=sys.stderr)
        return 2

    try:
        listed = secret_gate.run_git(
            repo_root,
            "--no-replace-objects",
            "rev-list",
            "--stdin",
            stdin=f"{new_sha}\n^{old_sha}\n",
        )
    except OSError as exc:
        print(f"secret_sweep: 无法运行 git（{exc}），不放行", file=sys.stderr)
        return 2
    if listed.returncode != 0:
        print("secret_sweep: 算不出待扫提交（git rev-list 失败），不放行", file=sys.stderr)
        return 2
    pending = listed.stdout.split()
    if not pending:
        return 0

    try:
        octopus = secret_gate.has_octopus_merge(repo_root, pending)
    except OSError as exc:
        print(f"secret_sweep: 无法运行 git（{exc}），不放行", file=sys.stderr)
        return 2
    if octopus is None:
        print("secret_sweep: 检查待扫提交的双亲数量失败（git rev-list 失败），不放行", file=sys.stderr)
        return 2
    if octopus:
        print("secret_sweep: 待扫的提交包含三个及以上双亲的合并，无法扫描净改动，请改用两个双亲的合并", file=sys.stderr)
        return 2

    code, findings = secret_gate.run_gitleaks(
        binary,
        repo_root,
        config,
        [f"--log-opts=--remerge-diff {old_sha}..{new_sha}"],
    )
    if code == 1:
        secret_gate.report_findings(repo_root, findings)
    return code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="用固定版本 gitleaks 扫目录、全部历史或提交范围的密钥。")
    subparsers = parser.add_subparsers(dest="command", required=True)

    tree_parser = subparsers.add_parser("tree", help="扫目录里的文件（仓库只扫受版本控制的文件）")
    tree_parser.add_argument("--dir", default=None, help="目标目录，默认扫本仓库")

    refs_parser = subparsers.add_parser("refs", help="扫全部引用能到的全部提交")
    refs_parser.add_argument("--repo-dir", default=None, help="目标仓库，默认扫本仓库")

    range_parser = subparsers.add_parser("range", help="扫 <旧提交>..<新提交> 这一段新增的提交")
    range_parser.add_argument("old_commit", help="旧提交（不含）")
    range_parser.add_argument("new_commit", help="新提交（含）")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    clear_git_hook_vars()
    args = build_parser().parse_args(argv)
    if args.command == "tree":
        return sweep_tree(args.dir)
    if args.command == "refs":
        return sweep_refs(args.repo_dir)
    if args.command == "range":
        return sweep_range(args.old_commit, args.new_commit)
    return 2


if __name__ == "__main__":
    sys.exit(main())
