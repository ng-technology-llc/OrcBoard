#!/usr/bin/env python3
"""基于 AST 的测试传递依赖解析（#266）。

扫描 `tests/*.py`、`tests/support/*.py`、`tests/lead/*.py`，提取模块级与局部
`import` / `from ... import` 对 `tests.*` 模块和包（含 `__init__.py`）的依赖，
以及 `tests/support/*.py` 中对同目录文件名的字符串字面量引用，建成反查依赖图。

用法：
  python3 -I tools/test_deps.py --group root|lead --root <dir> <changed...>
"""

import argparse
import ast
import os
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Iterable, NamedTuple

ROOT = Path(__file__).resolve().parent.parent
FALLBACK_MARKER = "__FALLBACK__"


class DependentSelection(NamedTuple):
    """传递受影响的根测试、领队测试及是否回退整组。"""

    root_tests: list[str]
    lead_tests: list[str]
    fallback: bool


def _normalize_rel(raw: str | os.PathLike[str]) -> str:
    rel = Path(os.fspath(raw)).as_posix()
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def _is_root_test(rel: str) -> bool:
    return (
        rel.startswith("tests/test_")
        and rel.endswith(".py")
        and "/" not in rel[len("tests/"):]
    )


def _is_lead_test(rel: str) -> bool:
    return (
        rel.startswith("tests/lead/")
        and Path(rel).name.startswith("test_")
        and rel.endswith(".py")
    )


def _is_root_harness(rel: str) -> bool:
    return rel == "tests/__init__.py" or (
        rel.startswith("tests/_")
        and rel.endswith(".py")
        and "/" not in rel[len("tests/"):]
    )


def _iter_scanned_files(root: Path) -> list[Path]:
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    found: list[Path] = [p for p in sorted(tests_dir.glob("*.py")) if p.is_file()]
    for sub in ("support", "lead"):
        sub_dir = tests_dir / sub
        if not sub_dir.is_dir():
            continue
        for p in sorted(sub_dir.rglob("*.py")):
            rel_parts = p.relative_to(tests_dir).parts
            if "__pycache__" in rel_parts or any(part.startswith(".") for part in rel_parts):
                continue
            if p.is_file():
                found.append(p)
    return found


def _module_name_for_path(path: Path, root: Path) -> str:
    if path.name == "__init__.py":
        return ".".join(path.parent.relative_to(root).parts)
    return ".".join(path.relative_to(root).with_suffix("").parts)


def _resolve_import_from(rel_path: str, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    pkg_parts = Path(rel_path).parent.parts
    up = node.level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up]
    parts = base_parts + tuple(node.module.split(".")) if node.module else base_parts
    return ".".join(parts) if parts else None


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                doc_ids.add(id(node.body[0].value))
    return doc_ids


def _support_sibling_map(root: Path) -> dict[str, str]:
    support_dir = root / "tests" / "support"
    if not support_dir.is_dir():
        return {}
    return {
        p.name: p.relative_to(root).as_posix()
        for p in sorted(support_dir.glob("*.py"))
        if p.is_file() and p.name != "__init__.py"
    }


def _build_reverse_graph(root: Path) -> tuple[dict[str, set[str]], bool]:
    files = _iter_scanned_files(root)
    mod_to_rel = {_module_name_for_path(p, root): p.relative_to(root).as_posix() for p in files}
    support_siblings = _support_sibling_map(root)
    rev_deps: dict[str, set[str]] = defaultdict(set)

    def add_module_edges(src_rel: str, mod_name: str) -> None:
        if mod_name != "tests" and not mod_name.startswith("tests."):
            return
        parts = mod_name.split(".")
        for end in range(len(parts), 0, -1):
            prefix = ".".join(parts[:end])
            target = mod_to_rel.get(prefix)
            if target and target != src_rel:
                rev_deps[target].add(src_rel)

    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except (OSError, UnicodeDecodeError, SyntaxError):
            return {}, True

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add_module_edges(rel, alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = _resolve_import_from(rel, node)
                if not base:
                    continue
                add_module_edges(rel, base)
                for alias in node.names:
                    if alias.name != "*":
                        add_module_edges(rel, f"{base}.{alias.name}")

        if rel.startswith("tests/support/") and support_siblings:
            doc_ids = _docstring_constant_ids(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in doc_ids
                ):
                    norm = node.value.replace("\\", "/")
                    for fname, target_rel in support_siblings.items():
                        if target_rel != rel and (norm == fname or norm.endswith("/" + fname)):
                            rev_deps[target_rel].add(rel)

    return rev_deps, False


def select_dependents(
    changed: str | os.PathLike[str] | Iterable[str | os.PathLike[str]],
    root: Path = ROOT,
) -> DependentSelection:
    """给定改动路径列表，返回受影响的根测试、领队测试及是否需回退整组。"""
    if isinstance(changed, (str, os.PathLike)):
        raw_items = [os.fspath(changed)]
    else:
        raw_items = [os.fspath(item) for item in changed]

    root_dir = Path(root).resolve()
    seeds: list[str] = []
    for raw in raw_items:
        rel = _normalize_rel(raw)
        if not rel:
            continue
        if _is_root_harness(rel) or not rel.endswith(".py"):
            return DependentSelection([], [], True)
        if not (root_dir / rel).is_file():
            return DependentSelection([], [], True)
        if not (
            rel.startswith("tests/support/")
            or _is_root_test(rel)
            or _is_lead_test(rel)
            or rel.startswith("tests/lead/")
        ):
            return DependentSelection([], [], True)
        seeds.append(rel)

    if not seeds:
        return DependentSelection([], [], False)

    rev_deps, parse_failed = _build_reverse_graph(root_dir)
    if parse_failed:
        return DependentSelection([], [], True)

    visited = set(seeds)
    queue = deque(seeds)
    while queue:
        cur = queue.popleft()
        for nxt in rev_deps.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)

    root_tests = sorted(
        p for p in visited if _is_root_test(p) and (root_dir / p).is_file()
    )
    lead_tests = sorted(
        p for p in visited if _is_lead_test(p) and (root_dir / p).is_file()
    )
    return DependentSelection(root_tests, lead_tests, False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="解析 tests/ 下的 AST 传递依赖并按组选出受影响测试。")
    parser.add_argument("--group", choices=("root", "lead"), required=True, help="输出根测试组或领队测试组。")
    parser.add_argument("--root", type=Path, default=ROOT, help="仓库根目录。")
    parser.add_argument("changed", nargs="*", help="改动的测试或支撑文件路径（相对仓库根）。")
    args = parser.parse_args(argv)

    selection = select_dependents(args.changed, root=args.root)
    if selection.fallback:
        print(FALLBACK_MARKER)
        return 0

    selected = selection.root_tests if args.group == "root" else selection.lead_tests
    for path in selected:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
