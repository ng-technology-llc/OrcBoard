#!/usr/bin/env python3
"""把本仓库 docs/contract 里领队用到的文件拷到 skills/lead/contract/（issue #1363）。

名单是 skills/lead/contract/UPSTREAM.json 的 `files` 键（27 个：领队相关的示例、schema、
lead-board.md 和 tools/contract_check.py；不含给新页面用的 board-*、endpoints*）。
拷贝里的 docs/contract/schemas/manifest.json 只留 schema 也在名单里的项（本仓库的 manifest 还
列着 board-*、endpoints* 等新页面的项，拷贝里没有它们的 schema，留着自测会失败）。

用法：
  python3 tools/lead_contract_copy.py --write
      从本仓库复制名单里的文件到 skills/lead/contract/（manifest 按上面的规则过滤），删掉拷贝里
      名单以外的文件，并重写 UPSTREAM.json：source 为本仓库，commit 为写入时的 HEAD，files 为各文件的
      sha256。
  python3 tools/lead_contract_copy.py --check
      只比对，不写：名单里每个文件和拷贝一致（manifest 与过滤后的结果一致），UPSTREAM.json 记的
      sha256 正确，拷贝里没有名单以外的文件。不一致退出码 1，逐条列出。

只用标准库。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COPY_DIR = ROOT / "skills" / "lead" / "contract"
UPSTREAM_NAME = "UPSTREAM.json"
MANIFEST_REL = "docs/contract/schemas/manifest.json"
SCHEMA_PREFIX = "docs/contract/schemas/"
SOURCE = "ng-technology-llc/OrcBoard"
IGNORED_DIR_NAMES = frozenset({"__pycache__"})
IGNORED_SUFFIXES = frozenset({".pyc"})


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def head_commit(root: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"lead_contract_copy: 读不出 HEAD：{result.stderr.strip()}")
    return result.stdout.strip()


def load_upstream(copy_dir: Path) -> dict:
    return json.loads((copy_dir / UPSTREAM_NAME).read_text(encoding="utf-8"))


def copy_files(copy_dir: Path) -> set[str]:
    """拷贝里的普通文件（相对路径），跳过 UPSTREAM.json 和 __pycache__。"""
    found: set[str] = set()
    if not copy_dir.is_dir():
        return found
    for path in copy_dir.rglob("*"):
        if not path.is_file() or path.name == UPSTREAM_NAME:
            continue
        if IGNORED_DIR_NAMES & set(path.relative_to(copy_dir).parts) or path.suffix in IGNORED_SUFFIXES:
            continue
        found.add(path.relative_to(copy_dir).as_posix())
    return found


def copied_manifest_bytes(root: Path, names: list[str]) -> bytes:
    """本仓库的 manifest，只留 schema 也在名单里的项；格式与仓库文件一样（缩进 2、末尾换行）。"""
    manifest = json.loads((root / MANIFEST_REL).read_text(encoding="utf-8"))
    copied = {Path(name).name for name in names if name.startswith(SCHEMA_PREFIX)}
    manifest["items"] = [item for item in manifest["items"] if item.get("schema") in copied]
    return (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def expected_bytes(root: Path, name: str, names: list[str]) -> bytes:
    if name == MANIFEST_REL:
        return copied_manifest_bytes(root, names)
    return (root / name).read_bytes()


def write(root: Path = ROOT, copy_dir: Path | None = None, commit: str | None = None) -> int:
    copy_dir = copy_dir or root / "skills" / "lead" / "contract"
    upstream = load_upstream(copy_dir)
    names = sorted(upstream["files"])
    for name in names:
        source = root / name
        if not source.is_file():
            raise SystemExit(f"lead_contract_copy: 本仓库缺少 {name}")
    for stale in sorted(copy_files(copy_dir) - set(names)):
        (copy_dir / stale).unlink()
    for name in names:
        target = copy_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(expected_bytes(root, name, names))
    upstream = {
        "source": SOURCE,
        "commit": commit or head_commit(root),
        "contract_version": upstream["contract_version"],
        "files": {name: sha256_of(copy_dir / name) for name in names},
    }
    (copy_dir / UPSTREAM_NAME).write_text(
        json.dumps(upstream, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return len(names)


def check(root: Path = ROOT, copy_dir: Path | None = None) -> list[str]:
    """返回问题列表；空列表表示一致。"""
    copy_dir = copy_dir or root / "skills" / "lead" / "contract"
    upstream = load_upstream(copy_dir)
    problems: list[str] = []
    if not re.fullmatch(r"[0-9a-f]{40}", str(upstream.get("commit", ""))):
        problems.append(f"UPSTREAM.json 的 commit 不是 40 位提交号：{upstream.get('commit')!r}")
    names = sorted(upstream["files"])
    for name in names:
        source = root / name
        target = copy_dir / name
        if not source.is_file():
            problems.append(f"本仓库缺少  {name}")
            continue
        if not target.is_file():
            problems.append(f"拷贝缺少  {name}")
            continue
        if sha256_of(target) != upstream["files"][name]:
            problems.append(f"UPSTREAM 记的 sha256 不对  {name}")
        if expected_bytes(root, name, names) != target.read_bytes():
            problems.append(f"内容不同  {name}")
    for extra in sorted(copy_files(copy_dir) - set(names)):
        problems.append(f"多出  {extra}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把本仓库的领队契约文件拷到 skills/lead/contract/")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="拷贝并重写 UPSTREAM.json")
    mode.add_argument("--check", action="store_true", help="只比对，不一致退出码 1")
    args = parser.parse_args(argv)
    if args.write:
        count = write()
        print(f"已拷贝 {count} 个文件到 {COPY_DIR.relative_to(ROOT)}/")
        return 0
    problems = check()
    if problems:
        print("skills/lead/contract/ 与本仓库 docs/contract 不一致：")
        for line in problems:
            print(f"  {line}")
        print("运行 `python3 tools/lead_contract_copy.py --write` 同步")
        return 1
    print("skills/lead/contract/ 与本仓库一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
