#!/usr/bin/env python3
"""Check that code moved from base commit is preserved identically."""

import argparse
import ast
import difflib
import os
import subprocess
import sys
from pathlib import Path


PRODUCT_DIRS = ["web", "jobs", "act", "ai", "collect", "store", "domain", "common"]
VALID_CATEGORIES = {"import", "限定名", "接线", "映射", "类映射", "删除"}


def dump_ast(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def get_git_file_content(base: str, file_path: str, cwd: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    res = subprocess.run(
        ["git", "show", f"{base}:{file_path}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Failed to read git show {base}:{file_path}:\n{res.stderr}")
    return res.stdout


def find_product_files(root: Path) -> list[Path]:
    files = []
    # Root *.py (excluding hidden files)
    for p in sorted(root.glob("*.py")):
        if p.name.startswith((".", "_")):
            continue
        files.append(p)

    # Subpackages
    for d in PRODUCT_DIRS:
        dp = root / d
        if dp.is_dir():
            for p in sorted(dp.rglob("*.py")):
                if p.name.startswith((".", "_")):
                    continue
                files.append(p)
    return files


def parse_allow_file(path: Path) -> tuple[str, list[str], dict[str, tuple[str, str]]]:
    """Returns (base_sha, files, rules)."""
    if not path.is_file():
        return "", [], {}

    lines = path.read_text(encoding="utf-8").splitlines()
    base_sha = ""
    files = []
    rules = {}

    first_header_seen = False
    for line in lines:
        line_str = line.strip()
        if not line_str:
            continue
        if line_str.startswith("#"):
            if not first_header_seen and line_str.startswith("# base "):
                parts = line_str[len("# base ") :].strip().split()
                if parts:
                    base_sha = parts[0]
                    if len(parts) > 2 and parts[1] == "files":
                        files = parts[2:]
                first_header_seen = True
            continue

        parts = line_str.split(None, 2)
        if len(parts) >= 2:
            key = parts[0]
            category = parts[1]
            reason = parts[2] if len(parts) > 2 else ""
            if category not in VALID_CATEGORIES:
                sys.stderr.write(f"check_move: invalid category '{category}' in {path}\n")
                sys.exit(1)
            rules[key] = (category, reason)

    return base_sha, files, rules


def collect_base_definitions(tree: ast.Module) -> tuple[
    dict[str, ast.AST],
    dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    dict[str, ast.ClassDef],
    dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    dict[str, list[str]],
]:
    assignments: dict[str, ast.AST] = {}
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    classes: dict[str, ast.ClassDef] = {}
    methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    class_methods: dict[str, list[str]] = {}

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[node.name] = node
        elif isinstance(node, ast.ClassDef):
            classes[node.name] = node
            class_methods[node.name] = []
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods[f"{node.name}.{item.name}"] = item
                    class_methods[node.name].append(item.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    assignments[f"={t.id}"] = node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                assignments[f"={node.target.id}"] = node.value

    return assignments, functions, classes, methods, class_methods


class MethodDef:
    def __init__(self, file_path: Path, class_name: str, method_name: str, node: ast.AST):
        self.file_path = file_path
        self.class_name = class_name
        self.method_name = method_name
        self.node = node


def collect_new_tree_definitions(root: Path, product_files: list[Path]):
    new_assignments: dict[str, list[tuple[Path, ast.AST]]] = {}
    new_functions: dict[str, list[tuple[Path, ast.AST]]] = {}
    new_classes: dict[str, list[tuple[Path, ast.ClassDef]]] = {}
    new_methods_by_qualified: dict[tuple[str, str], list[MethodDef]] = {}
    new_methods_by_name: dict[str, list[MethodDef]] = {}

    for p in product_files:
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        except (OSError, SyntaxError):
            continue

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                new_functions.setdefault(node.name, []).append((p, node))
            elif isinstance(node, ast.ClassDef):
                new_classes.setdefault(node.name, []).append((p, node))
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        m_def = MethodDef(p, node.name, item.name, item)
                        new_methods_by_qualified.setdefault((node.name, item.name), []).append(m_def)
                        new_methods_by_name.setdefault(item.name, []).append(m_def)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        new_assignments.setdefault(f"={t.id}", []).append((p, node.value))
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.value is not None:
                    new_assignments.setdefault(f"={node.target.id}", []).append((p, node.value))

    return new_assignments, new_functions, new_classes, new_methods_by_qualified, new_methods_by_name


def format_diff(old_node: ast.AST, new_node: ast.AST, label: str) -> str:
    old_str = ast.unparse(old_node).splitlines(keepends=True)
    new_str = ast.unparse(new_node).splitlines(keepends=True)
    diff = list(difflib.unified_diff(old_str, new_str, fromfile=f"base/{label}", tofile=f"new/{label}"))
    return "".join(diff)


def main():
    parser = argparse.ArgumentParser(description="Check move fidelity against base commit.")
    parser.add_argument("--base", required=True, help="Base commit hash")
    parser.add_argument("--files", nargs="+", required=True, help="Base files to check")
    parser.add_argument("--allow", required=True, help="Path to move allowlist")
    parser.add_argument("--root", type=Path, default=None, help="Repository root")
    args = parser.parse_args()

    root = (args.root or Path.cwd()).resolve()
    allow_path = Path(args.allow).resolve()
    allow_base, allow_files, rules = parse_allow_file(allow_path)

    used_rules: set[str] = set()
    errors: list[str] = []

    product_files = find_product_files(root)
    (
        new_assignments,
        new_functions,
        new_classes,
        new_methods_by_qualified,
        new_methods_by_name,
    ) = collect_new_tree_definitions(root, product_files)

    for file_path in args.files:
        try:
            base_content = get_git_file_content(args.base, file_path, cwd=root)
        except Exception as e:
            sys.stderr.write(f"check_move: {e}\n")
            sys.exit(1)

        tree = ast.parse(base_content, filename=file_path)
        (
            base_assignments,
            base_functions,
            base_classes,
            base_methods,
            base_class_methods,
        ) = collect_base_definitions(tree)

        source_file_path = (root / file_path).resolve()

        # 1. Check assignments
        for key, base_val in base_assignments.items():
            cands = new_assignments.get(key, [])
            source_cands = [c for c in cands if c[0] == source_file_path]
            if source_cands and dump_ast(base_val) == dump_ast(source_cands[0][1]):
                # Remained in source file unchanged
                continue

            moved_cands = [c for c in cands if c[0] != source_file_path]
            if moved_cands:
                new_val = moved_cands[0][1]
                if dump_ast(base_val) == dump_ast(new_val):
                    pass
                else:
                    if key in rules and rules[key][0] in ("import", "限定名", "接线"):
                        used_rules.add(key)
                    else:
                        errors.append(f"{key}: 改了\n{format_diff(base_val, new_val, key)}")
            elif source_cands:
                # Remained in source file, but changed
                new_val = source_cands[0][1]
                if key in rules and rules[key][0] in ("import", "限定名", "接线"):
                    used_rules.add(key)
                else:
                    errors.append(f"{key}: 改了\n{format_diff(base_val, new_val, key)}")
            else:
                if key in rules and rules[key][0] == "删除":
                    used_rules.add(key)
                else:
                    errors.append(f"{key}: 找不到")

        # 2. Check functions
        for key, base_func in base_functions.items():
            cands = new_functions.get(key, [])
            source_cands = [c for c in cands if c[0] == source_file_path]
            if any(dump_ast(base_func) == dump_ast(c[1]) for c in source_cands):
                # Remained in source file unchanged
                continue

            moved_cands = [c for c in cands if c[0] != source_file_path]
            if moved_cands:
                matched = next((c[1] for c in moved_cands if dump_ast(base_func) == dump_ast(c[1])), None)
                if matched is not None:
                    pass
                else:
                    new_func = moved_cands[0][1]
                    if key in rules and rules[key][0] in ("import", "限定名", "接线"):
                        used_rules.add(key)
                    else:
                        errors.append(f"{key}: 改了\n{format_diff(base_func, new_func, key)}")
            elif source_cands:
                # Remained in source file only (not moved)
                pass
            else:
                errors.append(f"{key}: 找不到")

        # 3. Check methods
        for key, base_method in base_methods.items():
            class_name, method_name = key.split(".", 1)
            target_method_node = None
            is_ambiguous = False
            is_unmoved = False

            # Check under same class name
            qualified_cands = new_methods_by_qualified.get((class_name, method_name), [])
            source_qualified = [m for m in qualified_cands if m.file_path == source_file_path]
            if any(dump_ast(base_method) == dump_ast(m.node) for m in source_qualified):
                # Remained in source file unchanged
                continue

            moved_qualified = [m for m in qualified_cands if m.file_path != source_file_path]
            if moved_qualified:
                target_method_node = moved_qualified[0].node
            elif source_qualified:
                is_unmoved = True
            else:
                # Check class mapping
                if class_name in rules and rules[class_name][0] == "类映射":
                    target_classes = [c.strip() for c in rules[class_name][1].split(",") if c.strip()]
                    candidates = [
                        m
                        for m in new_methods_by_name.get(method_name, [])
                        if m.class_name in target_classes
                    ]
                    if len(candidates) == 1:
                        target_method_node = candidates[0].node
                        used_rules.add(class_name)
                    elif len(candidates) == 0:
                        target_method_node = None
                    else:
                        is_ambiguous = True
                else:
                    # Check method mapping
                    if key in rules and rules[key][0] == "映射":
                        mapping_target = rules[key][1].strip()
                        candidates = [
                            m
                            for m in new_methods_by_name.get(method_name, [])
                            if mapping_target.endswith(f"{m.class_name}.{m.method_name}")
                        ]
                        if len(candidates) == 1:
                            target_method_node = candidates[0].node
                            used_rules.add(key)
                        else:
                            is_ambiguous = True
                    else:
                        candidates = [
                            m
                            for m in new_methods_by_name.get(method_name, [])
                            if m.file_path != source_file_path
                        ]
                        if len(candidates) == 1:
                            target_method_node = candidates[0].node
                        elif len(candidates) == 0:
                            if any(m.file_path == source_file_path for m in new_methods_by_name.get(method_name, [])):
                                is_unmoved = True
                            else:
                                target_method_node = None
                        else:
                            is_ambiguous = True

            if is_unmoved:
                pass
            elif is_ambiguous:
                errors.append(f"{key}: 不唯一")
            elif target_method_node is None:
                errors.append(f"{key}: 找不到")
            else:
                if dump_ast(base_method) == dump_ast(target_method_node):
                    pass
                else:
                    if key in rules and rules[key][0] in ("import", "限定名", "接线"):
                        used_rules.add(key)
                    else:
                        errors.append(f"{key}: 改了\n{format_diff(base_method, target_method_node, key)}")

        # 4. Check classes
        for key, base_class in base_classes.items():
            if key in rules and rules[key][0] == "类映射":
                used_rules.add(key)
            elif key in new_classes:
                new_class = new_classes[key][0][1]
                if dump_ast(base_class) == dump_ast(new_class):
                    pass
                else:
                    if key in rules and rules[key][0] in ("import", "限定名", "接线"):
                        used_rules.add(key)
                    # Note: if methods were checked individually and matched, class container change is allowed
            else:
                # Class not in new tree: if all its methods were found, it was split/renamed
                methods = base_class_methods.get(key, [])
                if methods:
                    # Methods were checked above
                    pass
                else:
                    errors.append(f"{key}: 找不到")

    # Check for unused rules
    for key, (category, _) in rules.items():
        if key not in used_rules:
            errors.append(f"放行单多余规则: {key} {category}")

    if errors:
        for err in errors:
            sys.stderr.write(f"check_move: {err}\n")
        sys.exit(1)

    print(f"check_move: OK ({len(args.files)} files checked against {args.base})")
    sys.exit(0)


if __name__ == "__main__":
    main()
