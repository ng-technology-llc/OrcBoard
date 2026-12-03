#!/usr/bin/env python3
"""检查 ui/ 下有没有 test.fixme(：跳过的用例一律不许留在代码里（#1175）。

`test.fixme(...)` 让用例在 CI 上不运行，验收对账把它记成跳过（按 G.1 算失败），
页面坏了也看不出来。要跳过只能用 `@quarantine #单号 到期日` 标记（约定见
ui/e2e/support/README.md，检查在 ui/scripts/quarantine.mjs），它计入上限、到期就失败。

只认调用写法 `test.fixme(`，和 issue #1175 的原文一致。不带括号的写法（`? test.fixme : test`
这类把 test.fixme 当值赋给变量的）暂不拦：B-workbench-605 的 390 宽分支就是这样写的，
它归 #1148，留在原处（见 timeline-status.e2e.ts）；#1148 合入后可把这种写法也拦上。只用标准库。
"""

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIR = "ui"
# 只认调用写法 test.fixme(（见文件头的说明）
MARKER_RE = re.compile(r"test\.fixme\s*\(")
# 这两个目录不是源码：依赖装在这里，测试产物也写在这里。
SKIP_DIRS = {"node_modules", ".reports", "dist", ".git", "build"}
SUFFIXES = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}


def iter_source_files(root: Path) -> list[Path]:
    """ui/ 下所有要扫的源码文件，按路径排序。"""
    base = root / SCAN_DIR
    if not base.is_dir():
        return []
    out: list[Path] = []
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() not in SUFFIXES:
            continue
        out.append(path)
    return out


def find_hits(root: Path) -> list[tuple[str, int, str]]:
    """返回 (相对路径, 行号, 那一行) 的列表。"""
    hits: list[tuple[str, int, str]] = []
    for path in iter_source_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = path.relative_to(root).as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            if MARKER_RE.search(line):
                hits.append((rel, lineno, line.strip()))
    return hits


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="检查 ui/ 下有没有 test.fixme(")
    parser.add_argument("--root", type=Path, default=ROOT, help="仓库根目录，默认是本文件所在仓库")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    files = iter_source_files(root)
    hits = find_hits(root)
    if hits:
        print(f"check_fixme: {SCAN_DIR}/ 下有 {len(hits)} 处 test.fixme(：", file=sys.stderr)
        for rel, lineno, line in hits:
            print(f"  {rel}:{lineno}: {line}", file=sys.stderr)
        print(
            "跳过的用例在 CI 上不运行，验收对账会记成失败。"
            "去掉 test.fixme 让它真跑；确实要隔离，改用 `@quarantine #单号 到期日`"
            "（约定见 ui/e2e/support/README.md）。",
            file=sys.stderr,
        )
        return 1

    print(f"check_fixme: 扫描 {len(files)} 个文件，没有 test.fixme(，通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
