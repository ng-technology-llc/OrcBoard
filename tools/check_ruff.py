#!/usr/bin/env python3
"""后台 Python 的 ruff 检查：只查会出错的规则，只拦新增（#1415）。

规则在 pyproject.toml 的 [tool.ruff.lint]，版本钉在 RUFF_VERSION。
基线 tools/ruff_baseline.txt 记每个文件、每条规则的命中数，不记行号（一改行号就失效不合适）。

- 某文件某规则的命中数比基线多，或基线里没有这一项而有命中：失败。
- 命中数比基线少：通过，并提示用 --update-baseline 把基线压下来。
- 基线只能减不能加：本分支的基线不许比合并基点（origin/main 或 main 与 HEAD 的合并基点）上的基线多。
- --update-baseline 只把基线压到当前命中数，从不把新命中写进基线。

用法：
  check_ruff.py                       全仓库（tools/check.sh 和 CI 用）
  check_ruff.py --files a.py b.py     只查这些文件（tools/check_fast_runner.py 提交前用）
  check_ruff.py --update-baseline     按当前命中数压低基线（只减不增）

ruff 的找法：环境变量 RUFF（可执行文件路径）、PATH 上的 ruff、`python3 -m ruff`，三者都没有就失败并给出安装命令。
只用标准库。
"""

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = "tools/ruff_baseline.txt"
RUFF_VERSION = "0.17.6"
ENV_RUFF = "RUFF"
BASE_REFS = ("origin/main", "main")
BASELINE_HEADER = """\
# tools/ruff_baseline.txt
# 后台 Python 的 ruff 基线（tools/check_ruff.py，#1415）
# 格式：<文件> | <规则> | <命中数>，不记行号。只能减不能加。
# 修掉一条后运行：python3 -I tools/check_ruff.py --update-baseline
"""
INSTALL_HINT = (
    f"check_ruff: 找不到 ruff {RUFF_VERSION}。安装：python3 -m pip install ruff=={RUFF_VERSION}"
    f"（或 uv tool install ruff=={RUFF_VERSION}），也可用环境变量 {ENV_RUFF} 指向它。"
)
VERSION_RE = re.compile(r"ruff\s+(\S+)")


class CheckError(Exception):
    """基线或 ruff 有问题，检查无法进行。"""


def resolve_ruff(env, which, module_available):
    """返回运行 ruff 的命令前缀；找不到返回 None。"""
    override = env.get(ENV_RUFF)
    if override:
        return [override]
    found = which("ruff")
    if found:
        return [found]
    if module_available("ruff"):
        return [sys.executable, "-m", "ruff"]
    return None


def module_available(name):
    return importlib.util.find_spec(name) is not None


def check_version(cmd, run):
    """ruff 版本必须等于 RUFF_VERSION，否则规则和基线对不上。"""
    result = run(cmd + ["--version"], capture_output=True, text=True)
    match = VERSION_RE.search(result.stdout or "")
    if result.returncode != 0 or not match:
        raise CheckError(f"check_ruff: 无法读取 ruff 版本：{(result.stderr or result.stdout).strip()}")
    if match.group(1) != RUFF_VERSION:
        raise CheckError(f"check_ruff: ruff 版本是 {match.group(1)}，需要 {RUFF_VERSION}。{INSTALL_HINT}")


def run_ruff(cmd, targets, root, run):
    """运行 ruff，返回 JSON 诊断列表。退出码 0 或 1 都是正常（1 表示有命中）。"""
    args = cmd + ["check", "--no-cache", "--output-format", "json", *targets]
    result = run(args, cwd=root, capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise CheckError(f"check_ruff: ruff 出错（退出码 {result.returncode}）：{result.stderr.strip()}")
    try:
        return json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise CheckError(f"check_ruff: 解析 ruff 输出失败：{exc}") from exc


def count_hits(diagnostics, root):
    """按 (文件, 规则) 数命中。文件用相对仓库根的 POSIX 路径。"""
    counts = Counter()
    for item in diagnostics:
        rel = Path(item["filename"]).resolve().relative_to(root.resolve()).as_posix()
        counts[(rel, item["code"])] += 1
    return counts


def parse_baseline(text):
    """解析基线文本为 {(文件, 规则): 命中数}。格式错误抛 CheckError。"""
    baseline = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3 or not parts[2].isdigit():
            raise CheckError(f"check_ruff: {BASELINE_PATH}:{lineno} 格式不对：{raw!r}")
        key = (parts[0], parts[1])
        if key in baseline:
            raise CheckError(f"check_ruff: {BASELINE_PATH}:{lineno} 重复条目：{parts[0]} {parts[1]}")
        baseline[key] = int(parts[2])
    return baseline


def format_baseline(counts):
    lines = [BASELINE_HEADER]
    for (path, rule), count in sorted(counts.items()):
        lines.append(f"{path} | {rule} | {count}\n")
    return "".join(lines)


def in_scope(key, scope):
    return scope is None or key[0] in scope


def judge(current, baseline, scope=None):
    """返回 (问题列表, 可压低的提示列表)。scope 为 None 表示全仓库。"""
    problems = []
    hints = []
    for key in sorted(set(current) | set(baseline)):
        if not in_scope(key, scope):
            continue
        now = current.get(key, 0)
        base = baseline.get(key, 0)
        label = f"{key[0]} {key[1]}"
        if now > base:
            problems.append(f"{label}：命中 {now}，基线 {base}（新增 {now - base}）")
        elif now < base:
            hints.append(f"{label}：命中 {now}，基线 {base}")
    return problems, hints


def ratchet_problems(base_baseline, baseline):
    """本分支的基线不许比合并基点上的基线多（只减不增）。"""
    problems = []
    for key, count in sorted(baseline.items()):
        base = base_baseline.get(key, 0)
        if count > base:
            problems.append(f"{key[0]} {key[1]}：基线 {count}，合并基点上是 {base}，基线只能减不能加")
    return problems


def read_base_baseline(root, run):
    """读合并基点上的基线文本；取不到返回 None（例如第一次加基线的那个提交）。"""
    for ref in BASE_REFS:
        merged = run(["git", "merge-base", "HEAD", ref], cwd=root, capture_output=True, text=True)
        if merged.returncode != 0 or not merged.stdout.strip():
            continue
        shown = run(
            ["git", "show", f"{merged.stdout.strip()}:{BASELINE_PATH}"],
            cwd=root, capture_output=True, text=True,
        )
        if shown.returncode == 0:
            return shown.stdout
        return None
    return None


def main(argv=None, *, root=ROOT, env=None, run=subprocess.run, which=shutil.which,
         has_module=module_available, out=print):
    parser = argparse.ArgumentParser(description="后台 Python 的 ruff 检查，只拦新增。")
    parser.add_argument("--files", nargs="*", default=None, help="只查这些文件（相对仓库根）")
    parser.add_argument("--update-baseline", action="store_true", help="按当前命中数压低基线，从不增加")
    args = parser.parse_args(argv)
    if args.files is not None and args.update_baseline:
        out("check_ruff: --update-baseline 只能全仓库跑，不能和 --files 一起用")
        return 2
    env = os.environ if env is None else env

    cmd = resolve_ruff(env, which, has_module)
    if cmd is None:
        out(INSTALL_HINT)
        return 1
    try:
        check_version(cmd, run)
        targets = ["."] if args.files is None else [f for f in args.files if (root / f).is_file()]
        scope = None if args.files is None else set(targets)
        if args.files is not None and not targets:
            out("check_ruff: 没有要查的 Python 文件，跳过。")
            return 0
        current = count_hits(run_ruff(cmd, targets, root, run), root)

        baseline_file = root / BASELINE_PATH
        baseline_text = baseline_file.read_text(encoding="utf-8") if baseline_file.is_file() else ""
        baseline = parse_baseline(baseline_text)

        if args.update_baseline:
            if not baseline_file.is_file():
                # 首次生成：整个基线就是当前命中数，之后只减不增。
                lowered = dict(current)
            else:
                lowered = {}
                for key, base in baseline.items():
                    count = min(base, current.get(key, 0))
                    if count > 0:
                        lowered[key] = count
            baseline_file.write_text(format_baseline(lowered), encoding="utf-8")
            out(f"check_ruff: 基线已更新，{sum(baseline.values())} → {sum(lowered.values())} 条命中。")
            return 0

        problems, hints = judge(current, baseline, scope)
        base_text = read_base_baseline(root, run)
        if base_text is None:
            out("check_ruff: 合并基点上没有基线文件，跳过只减不增的检查。")
        else:
            problems += ratchet_problems(parse_baseline(base_text), baseline)
    except CheckError as exc:
        out(str(exc))
        return 1

    for hint in hints:
        out(f"check_ruff: 提示：{hint}。修掉了，请运行 python3 -I tools/check_ruff.py --update-baseline 更新基线。")
    if problems:
        for problem in problems:
            out(f"check_ruff: 新增命中：{problem}")
        out("check_ruff: 失败。修掉新增的命中；确实要留的，不能往基线里加。")
        return 1
    out(f"check_ruff: 通过（基线 {sum(baseline.values())} 条命中，本次查 {'全仓库' if scope is None else f'{len(scope)} 个文件'}）。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
