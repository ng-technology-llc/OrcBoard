#!/usr/bin/env python3
"""Check that unittest mock patch targets point to valid attributes."""

import argparse
import ast
import os
import sys
import time
from pathlib import Path


def find_product_modules(root: Path) -> dict[str, Path]:
    """Find all product module names mapped to their file paths."""
    modules: dict[str, Path] = {}
    # 1. Root-level .py files (excluding hidden or tool files)
    for p in sorted(root.glob("*.py")):
        if p.name.startswith((".", "_")):
            continue
        modules[p.stem] = p.resolve()

    # 2. Subpackages in root containing __init__.py
    ignored_dirs = {"tests", "tools", "node_modules", "static", "dist", "build", ".git", ".github"}
    for p in sorted(root.iterdir()):
        if p.is_dir() and not p.name.startswith((".", "_")) and p.name not in ignored_dirs:
            if (p / "__init__.py").is_file():
                for py in sorted(p.rglob("*.py")):
                    if py.name.startswith((".", "_")) and py.name != "__init__.py":
                        continue
                    rel = py.relative_to(root)
                    if py.name == "__init__.py":
                        mod_name = ".".join(rel.parent.parts)
                    else:
                        mod_name = ".".join(rel.with_suffix("").parts)
                    modules[mod_name] = py.resolve()
    return modules


def analyze_product_modules(product_modules: dict[str, Path]):
    """Collect loaded names per module and cross-module attribute reads."""
    module_loads: dict[str, set[str]] = {}
    cross_module_reads: set[tuple[str, str]] = set()

    trees: dict[str, ast.AST] = {}
    for mod_name, path in product_modules.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            trees[mod_name] = tree
        except (OSError, SyntaxError):
            continue

        loads = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                loads.add(node.id)
        module_loads[mod_name] = loads

    for mod_name, tree in trees.items():
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in product_modules:
                        aliases[alias.asname or alias.name] = alias.name
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    for alias in node.names:
                        full_name = f"{node.module}.{alias.name}"
                        if full_name in product_modules:
                            aliases[alias.asname or alias.name] = full_name
                        elif alias.name in product_modules:
                            aliases[alias.asname or alias.name] = alias.name

        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                if isinstance(node.value, ast.Name):
                    target_mod = aliases.get(node.value.id)
                    if target_mod and target_mod != mod_name:
                        cross_module_reads.add((target_mod, node.attr))
                elif isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name):
                    base_mod = aliases.get(node.value.value.id)
                    if base_mod and node.value.attr in product_modules:
                        cross_module_reads.add((node.value.attr, node.attr))

        cross_module_reads |= _dotted_import_reads(tree, mod_name, product_modules)

    return module_loads, cross_module_reads


def _dotted_import_reads(tree: ast.AST, mod_name: str, product_modules: dict[str, Path]) -> set[tuple[str, str]]:
    """`import a.b` (a.b a product module, no `as`) and then `a.b.name` read: a read of ("a.b", "name") (#2622).

    Each whole attribute chain counts once, under the longest imported module name it starts with; a name that is
    only assigned (`a.b.name = ...`) is not read."""
    imported = {
        alias.name
        for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names
        if alias.asname is None and "." in alias.name and alias.name in product_modules
    }
    if not imported:
        return set()
    inner = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    reads = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or id(node) in inner:
            continue
        dotted = _get_dotted_name(node)
        if dotted is None:
            continue
        parts = dotted.split(".")
        for k in range(len(parts) - 1, 1, -1):
            prefix = ".".join(parts[:k])
            if prefix not in imported:
                continue
            if k == len(parts) - 1 and not isinstance(node.ctx, ast.Load):
                break  # a.b.name = ...: written, not read
            if prefix != mod_name:
                reads.add((prefix, parts[k]))
            break
    return reads


def _get_dotted_name(node: ast.AST) -> str | None:
    parts = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def iter_test_patches(test_file: Path, product_modules: dict[str, Path]):
    """Yield (module_name, attribute_name, lineno) for patches on repo modules."""
    try:
        tree = ast.parse(test_file.read_text(encoding="utf-8"), filename=str(test_file))
    except (OSError, SyntaxError):
        return

    test_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in product_modules:
                    test_aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                for alias in node.names:
                    full_name = f"{node.module}.{alias.name}"
                    if full_name in product_modules:
                        test_aliases[alias.asname or alias.name] = full_name
                    elif alias.name in product_modules:
                        test_aliases[alias.asname or alias.name] = alias.name

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        call_name = _get_dotted_name(func) or ""

        if call_name in ("patch", "mock.patch", "unittest.mock.patch"):
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                target_str = node.args[0].value.strip()
                sp = target_str.split(".")
                if len(sp) >= 2:
                    m = ".".join(sp[:-1])
                    n = sp[-1]
                    if m in product_modules:
                        yield m, n, node.lineno
                    elif len(sp) >= 3 and ".".join(sp[-2:-1]) in product_modules:
                        yield sp[-2], sp[-1], node.lineno

        elif call_name in ("patch.object", "mock.patch.object", "unittest.mock.patch.object"):
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                arg0 = node.args[0]
                attr_name = node.args[1].value.strip()
                dotted_arg = _get_dotted_name(arg0)
                if dotted_arg:
                    resolved_mod = test_aliases.get(dotted_arg, dotted_arg)
                    if resolved_mod in product_modules:
                        yield resolved_mod, attr_name, node.lineno
                    elif isinstance(arg0, ast.Attribute):
                        base_name = _get_dotted_name(arg0.value)
                        resolved_base = test_aliases.get(base_name, base_name)
                        if resolved_base and f"{resolved_base}.{arg0.attr}" in product_modules:
                            yield f"{resolved_base}.{arg0.attr}", attr_name, node.lineno
                        elif arg0.attr in product_modules:
                            yield arg0.attr, attr_name, node.lineno

        elif call_name in ("patch.multiple", "mock.patch.multiple", "unittest.mock.patch.multiple"):
            if node.args:
                arg0 = node.args[0]
                target_mod = None
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    s = arg0.value.strip()
                    if s in product_modules:
                        target_mod = s
                elif isinstance(arg0, ast.Name):
                    m = test_aliases.get(arg0.id)
                    if m and m in product_modules:
                        target_mod = m
                if target_mod:
                    for kw in node.keywords:
                        if kw.arg:
                            yield target_mod, kw.arg, node.lineno


def check_patch_targets(root_dir: Path = None, tests_dir: Path = None, baseline_path: Path = None) -> tuple[int, list[str]]:
    """Check all patch targets and from-import shadowing. Returns (exit_code, output_lines)."""
    t0 = time.time()
    if root_dir is None:
        root_dir = Path.cwd()
    if tests_dir is None:
        tests_dir = root_dir / "tests"
    if baseline_path is None:
        baseline_path = root_dir / "tools" / "patch_targets_baseline.txt"

    resolved_root = root_dir.resolve()
    product_modules = find_product_modules(root_dir)
    module_loads, cross_module_reads = analyze_product_modules(product_modules)

    baseline_entries: set[str] = set()
    if baseline_path.is_file():
        for line in baseline_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                baseline_entries.add(line)

    violations: list[str] = []
    used_baseline: set[str] = set()
    total_checked = 0
    patched_targets: dict[tuple[str, str], list[tuple[str, int]]] = {}

    test_files = sorted(tests_dir.rglob("*.py"))
    for tf in test_files:
        if "__pycache__" in tf.parts:
            continue
        rel_tf = tf.resolve().relative_to(resolved_root).as_posix()
        for m, n, lineno in iter_test_patches(tf, product_modules):
            total_checked += 1
            patched_targets.setdefault((m, n), []).append((rel_tf, lineno))
            cond_a = n in module_loads.get(m, set())
            cond_b = (m, n) in cross_module_reads
            if not (cond_a or cond_b):
                key = f"{rel_tf}:{lineno}: patch({m}.{n})"
                if key in baseline_entries:
                    used_baseline.add(key)
                else:
                    violations.append(f"  {rel_tf}:{lineno}: patch({m}.{n})：{m} 里没有地方按这个名字找它，打桩不起作用")

    # Check "打桩打不中": from-imports in product modules of targets that are patched in tests
    for mod_name, mod_path in product_modules.items():
        try:
            tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
        except (OSError, SyntaxError):
            continue

        rel_path = mod_path.resolve().relative_to(resolved_root).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                src_mod = node.module
                for alias in node.names:
                    attr = alias.name
                    if (src_mod, attr) in patched_targets and mod_name != src_mod:
                        baseline_key = f"{rel_path}: from {src_mod} import {attr} (patch {src_mod}.{attr})"
                        if baseline_key in baseline_entries:
                            used_baseline.add(baseline_key)
                        else:
                            test_locs = ", ".join(f"{t}:{l}" for t, l in patched_targets[(src_mod, attr)])
                            violations.append(
                                f"  {rel_path}:{node.lineno}: from {src_mod} import {attr} (patch {src_mod}.{attr})："
                                f"测试在 {test_locs} 打桩了 {src_mod}.{attr}，此处使用 from 导入导致桩打不中"
                            )

    stale_baseline = sorted(baseline_entries - used_baseline)
    elapsed = time.time() - t0

    output_lines = []
    if violations:
        output_lines.append(f"check_patch_targets: found {len(violations)} invalid patch targets or from-import violations:")
        output_lines.extend(violations)

    if stale_baseline:
        output_lines.append(f"check_patch_targets: found {len(stale_baseline)} stale baseline entries:")
        for entry in stale_baseline:
            output_lines.append(f"  {entry}：已不再是无效打桩，请从基线删掉这一行")

    if violations or stale_baseline:
        output_lines.append(f"check_patch_targets: FAILED ({total_checked} checked in {elapsed:.2f}s)")
        return 1, output_lines

    output_lines.append(f"check_patch_targets: {total_checked} patch targets checked in {elapsed:.2f}s — OK")
    return 0, output_lines


def main():
    parser = argparse.ArgumentParser(description="Check mock patch targets against product modules.")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Repository root directory")
    parser.add_argument("--tests", type=Path, default=None, help="Tests directory")
    parser.add_argument("--baseline", type=Path, default=None, help="Path to baseline file")
    args = parser.parse_args()

    exit_code, lines = check_patch_targets(
        root_dir=args.root,
        tests_dir=args.tests,
        baseline_path=args.baseline,
    )
    for line in lines:
        if exit_code != 0:
            sys.stderr.write(line + "\n")
        else:
            print(line)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
