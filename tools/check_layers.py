#!/usr/bin/env python3
"""Check layered architecture constraints and import rules."""

import argparse
import ast
import os
import sys
from pathlib import Path


PACKAGE_TIERS = {
    "web": 5,
    "jobs": 4,
    "act": 4,
    "ai": 3,
    "collect": 3,
    "store": 3,
    "domain": 2,
    "common": 1,
}

ROOT_MODULE_MAPPING = {
    "server.py": ("web", 5),
    "board.py": ("jobs", 4),
    "asks_ledger.py": ("jobs", 4),
    "ci_queue.py": ("jobs", 4),
    "replies.py": ("jobs", 4),
    "autoresume.py": ("jobs", 4),
    "auto_notify.py": ("act", 4),
    "resources.py": ("act", 4),
    "infer.py": ("ai", 3),
    "roles_view.py": ("collect", 3),
    "watcher.py": ("collect", 3),
    "herdr.py": ("collect", 3),
    "lead_health.py": ("collect", 3),
    "lead_questions.py": ("collect", 3),
    "lead_requests.py": ("collect", 3),
    "pastes.py": ("store", 3),
    "screen_dialog.py": ("domain", 2),
    "resources_text.py": ("domain", 2),
    "redaction.py": ("common", 1),
    "readonly.py": ("common", 1),
    "perf.py": ("common", 1),
}

DOMAIN_FORBIDDEN_IMPORTS = {"subprocess", "socket", "urllib", "sqlite3"}


class ProductModule:
    def __init__(self, rel_path: str, pkg: str, tier: int, file_path: Path):
        self.rel_path = rel_path
        self.pkg = pkg
        self.tier = tier
        self.file_path = file_path


def find_all_product_modules(root: Path) -> tuple[dict[str, ProductModule], list[str], list[str]]:
    """Find all product modules and check for unregistered root/package files."""
    modules: dict[str, ProductModule] = {}
    unregistered_root_files: list[str] = []
    unregistered_package_files: list[str] = []

    ignored_root_files = {".DS_Store"}
    # Check root .py files
    for p in sorted(root.glob("*.py")):
        if p.name.startswith((".", "_")) or p.name in ignored_root_files:
            continue
        rel = p.name
        if rel in ROOT_MODULE_MAPPING:
            pkg, tier = ROOT_MODULE_MAPPING[rel]
            mod = ProductModule(rel, pkg, tier, p)
            modules[p.stem] = mod
            modules[rel] = mod
        else:
            unregistered_root_files.append(rel)

    # Check packages
    for pkg_name, tier in PACKAGE_TIERS.items():
        dp = root / pkg_name
        if dp.is_dir():
            for p in sorted(dp.rglob("*.py")):
                if p.name.startswith((".", "_")):
                    continue
                rel = p.relative_to(root).as_posix()
                mod = ProductModule(rel, pkg_name, tier, p)
                # dotted name
                rel_parts = p.relative_to(root).with_suffix("").parts
                dotted = ".".join(rel_parts)
                modules[dotted] = mod
                modules[rel] = mod

    # Check orc/ package (register orc/__init__.py and all orc/base/**/*.py including _-prefixed files)
    orc_dir = root / "orc"
    if orc_dir.is_dir():
        for p in sorted(orc_dir.rglob("*.py")):
            rel_parts = p.relative_to(root).parts
            if "__pycache__" in rel_parts or any(part.startswith(".") for part in rel_parts):
                continue
            rel = p.relative_to(root).as_posix()
            if rel == "orc/__init__.py" or rel.startswith("orc/base/"):
                mod = ProductModule(rel, "orc.base", 1, p)
                modules[rel] = mod
                if p.name == "__init__.py":
                    pkg_dotted = ".".join(p.parent.relative_to(root).parts)
                    modules[pkg_dotted] = mod
                dotted = ".".join(p.relative_to(root).with_suffix("").parts)
                modules[dotted] = mod
            else:
                unregistered_package_files.append(rel)

    return modules, unregistered_root_files, unregistered_package_files


def find_extra_private_scan_files(root: Path) -> list[tuple[str, Path]]:
    """Find lead scripts and root orcboard for private orc.base._* import checks."""
    extra: list[tuple[str, Path]] = []
    scripts_dir = root / "skills" / "lead" / "scripts"
    if scripts_dir.is_dir():
        for p in sorted(scripts_dir.rglob("*.py")):
            rel_parts = p.relative_to(root).parts
            if "__pycache__" in rel_parts or any(part.startswith(".") for part in rel_parts):
                continue
            extra.append((p.relative_to(root).as_posix(), p))
    orcboard = root / "orcboard"
    if orcboard.is_file():
        extra.append(("orcboard", orcboard))
    return extra


def _display_baseline_path(bf: Path, root_dir: Path, baseline_dir: Path) -> str:
    try:
        return bf.relative_to(root_dir).as_posix()
    except ValueError:
        try:
            return bf.resolve().relative_to(root_dir.resolve()).as_posix()
        except ValueError:
            return bf.relative_to(baseline_dir).as_posix()


def parse_baseline(root_dir: Path, baseline_dir: Path) -> tuple[dict[str, str], int, int, list[str]]:
    entries: dict[str, str] = {}
    entry_count = 0
    file_count = 0
    errors: list[str] = []

    if (root_dir / "tools" / "layers_baseline.txt").exists():
        errors.append(
            "check_layers: old baseline tools/layers_baseline.txt still exists — move its entries into tools/layers_baseline/"
        )

    if baseline_dir.exists() and not baseline_dir.is_dir():
        errors.append(f"check_layers: baseline path is not a directory: {baseline_dir}")
        return entries, entry_count, file_count, errors

    if not baseline_dir.is_dir():
        return entries, entry_count, file_count, errors

    for bf in sorted(baseline_dir.rglob("*.txt")):
        if not bf.is_file():
            continue
        bf_rel_parts = bf.relative_to(baseline_dir).parts
        if any(part.startswith(".") for part in bf_rel_parts):
            continue
        file_count += 1
        bf_rel = bf.relative_to(baseline_dir).as_posix()
        expected_source = bf_rel[:-4]
        bf_display = _display_baseline_path(bf, root_dir, baseline_dir)

        file_entry_count = 0
        for line in bf.read_text(encoding="utf-8").splitlines():
            line_str = line.strip()
            if not line_str or line_str.startswith("#"):
                continue
            file_entry_count += 1
            entry_count += 1
            parts = line_str.split("|", 2)
            key = parts[0].strip()
            src_part, sep, _ = key.partition(" -> ")
            if not sep or src_part.strip() != expected_source:
                errors.append(
                    f"check_layers: baseline file {bf_display}: entry names another source: {line_str}"
                )
            entries[key] = line_str

        if not (root_dir / expected_source).is_file():
            errors.append(
                f"check_layers: baseline file {bf_display}: source {expected_source} no longer exists — delete it"
            )
        if file_entry_count == 0:
            errors.append(
                f"check_layers: baseline file {bf_display} has no entries — delete it"
            )

    return entries, entry_count, file_count, errors


def _resolve_import_from_module(rel_path: str, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module
    pkg_parts = Path(rel_path).parent.parts
    up = node.level - 1
    if up > len(pkg_parts):
        return node.module
    base_parts = pkg_parts[: len(pkg_parts) - up]
    if node.module:
        parts = base_parts + tuple(node.module.split("."))
    else:
        parts = base_parts
    return ".".join(parts) if parts else None


def _private_base_module(mod_name: str) -> str | None:
    if not mod_name.startswith("orc.base."):
        return None
    first_seg = mod_name[len("orc.base."):].split(".", 1)[0]
    if first_seg.startswith("_"):
        return f"orc.base.{first_seg}"
    return None


def find_private_base_imports(tree: ast.AST, rel_path: str) -> list[tuple[int, str]]:
    """Return sorted (lineno, module_name) for imports of orc.base._*."""
    hits: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                priv = _private_base_module(alias.name)
                if priv:
                    hits.add((node.lineno, priv))
        elif isinstance(node, ast.ImportFrom):
            mod = _resolve_import_from_module(rel_path, node)
            if not mod:
                continue
            priv = _private_base_module(mod)
            if priv:
                hits.add((node.lineno, priv))
            elif mod == "orc.base":
                for alias in node.names:
                    if alias.name.startswith("_"):
                        hits.add((node.lineno, f"orc.base.{alias.name}"))
    return sorted(hits)


def _record_private_base_violations(
    tree: ast.AST,
    rel_path: str,
    baseline_entries: dict[str, str],
    used_baseline: set[str],
    violations: list[str],
) -> None:
    """Record private orc.base._* import violations outside orc/base/."""
    for lineno, priv_mod in find_private_base_imports(tree, rel_path):
        key = f"{rel_path} -> {priv_mod}"
        if key in baseline_entries:
            used_baseline.add(key)
        else:
            violations.append(
                f"{rel_path}:{lineno}: private module '{priv_mod}' imported outside orc/base"
            )


def check_layers(root_dir: Path, baseline_path: Path) -> tuple[int, list[str]]:
    modules, unregistered_roots, unregistered_pkgs = find_all_product_modules(root_dir)

    violations: list[str] = []
    output_lines: list[str] = []

    if unregistered_roots or unregistered_pkgs:
        for r in unregistered_roots:
            output_lines.append(f"check_layers: unregistered root file '{r}' — must be assigned to a layer")
        for pkg_file in unregistered_pkgs:
            output_lines.append(f"check_layers: unregistered package file '{pkg_file}' — must be assigned to a layer")
        return 1, output_lines

    baseline_entries, entry_count, file_count, baseline_errors = parse_baseline(root_dir, baseline_path)
    if baseline_errors:
        output_lines.extend(baseline_errors)
        output_lines.append(f"check_layers: baseline {entry_count} entries in {file_count} files")
        output_lines.append("check_layers: FAILED")
        return 1, output_lines

    used_baseline: set[str] = set()

    for _entry_key, entry_line in baseline_entries.items():
        if "清零：" not in entry_line:
            output_lines.append(f"check_layers: baseline entry missing '清零：': {entry_line}")
            output_lines.append(f"check_layers: baseline {entry_count} entries in {file_count} files")
            output_lines.append("check_layers: FAILED")
            return 1, output_lines

    # Inspect each module
    all_files = {m.file_path: m for m in modules.values()}

    for file_path, pm in sorted(all_files.items(), key=lambda x: x[1].rel_path):
        try:
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        except (OSError, SyntaxError) as e:
            output_lines.append(f"check_layers: syntax error in {pm.rel_path}: {e}")
            return 1, output_lines

        # 1. Check domain layer forbidden calls & imports
        if pm.pkg == "domain":
            for node in ast.walk(tree):
                # Forbidden imports
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in DOMAIN_FORBIDDEN_IMPORTS:
                            key = f"{pm.rel_path} -> {top}"
                            if key in baseline_entries:
                                used_baseline.add(key)
                            else:
                                violations.append(f"{pm.rel_path}:{node.lineno}: domain layer forbidden import '{alias.name}'")
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        top = node.module.split(".")[0]
                        if top in DOMAIN_FORBIDDEN_IMPORTS:
                            key = f"{pm.rel_path} -> {top}"
                            if key in baseline_entries:
                                used_baseline.add(key)
                            else:
                                violations.append(f"{pm.rel_path}:{node.lineno}: domain layer forbidden import '{node.module}'")

                # Forbidden calls: open, datetime.now, time.time, utc_now
                elif isinstance(node, ast.Call):
                    func = node.func
                    call_name = None
                    if isinstance(func, ast.Name) and func.id in ("open", "utc_now"):
                        call_name = f"{func.id}()"
                    elif isinstance(func, ast.Attribute):
                        if func.attr == "now":
                            if isinstance(func.value, ast.Name) and func.value.id == "datetime":
                                call_name = "datetime.now()"
                            elif isinstance(func.value, ast.Attribute) and func.value.attr == "datetime" and isinstance(func.value.value, ast.Name) and func.value.value.id == "datetime":
                                call_name = "datetime.now()"
                        elif func.attr == "time" and isinstance(func.value, ast.Name) and func.value.id == "time":
                            call_name = "time.time()"
                        elif func.attr == "utc_now":
                            call_name = "utc_now()"

                    if call_name:
                        key = f"{pm.rel_path} -> {call_name}"
                        if key in baseline_entries:
                            used_baseline.add(key)
                        else:
                            violations.append(f"{pm.rel_path}:{node.lineno}: domain layer forbidden call '{call_name}'")

        # 2. Check herdr.prompt and herdr.send_keys
        if pm.rel_path != "herdr.py" and pm.rel_path != "act/send.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "herdr":
                    for alias in node.names:
                        if alias.name in ("prompt", "send_keys"):
                            target = f"herdr.{alias.name}"
                            key = f"{pm.rel_path} -> {target}"
                            if key in baseline_entries:
                                used_baseline.add(key)
                            else:
                                violations.append(f"{pm.rel_path}:{node.lineno}: forbidden reference to '{target}' outside act")
                elif isinstance(node, ast.Attribute) and node.attr in ("prompt", "send_keys"):
                    if isinstance(node.value, ast.Name) and node.value.id == "herdr":
                        target = f"herdr.{node.attr}"
                        key = f"{pm.rel_path} -> {target}"
                        if key in baseline_entries:
                            used_baseline.add(key)
                        else:
                            violations.append(f"{pm.rel_path}:{node.lineno}: forbidden reference to '{target}' outside act")

        # 3. Check inter-layer references
        imported_targets: set[tuple[str, int]] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_targets.add((alias.name, node.lineno))
            elif isinstance(node, ast.ImportFrom):
                resolved_mod = _resolve_import_from_module(pm.rel_path, node)
                if resolved_mod:
                    imported_targets.add((resolved_mod, node.lineno))
                    for alias in node.names:
                        imported_targets.add((f"{resolved_mod}.{alias.name}", node.lineno))

        seen_line_targets: set[tuple[int, str]] = set()
        for target_str, lineno in sorted(imported_targets, key=lambda x: (x[1], x[0])):
            target_pm = None
            target_key_name = target_str

            # Try exact match, then longest subpackage / top-level prefix match
            if target_str in modules:
                target_pm = modules[target_str]
                target_key_name = target_str
            else:
                parts = target_str.split(".")
                for length in range(len(parts) - 1, 0, -1):
                    prefix = ".".join(parts[:length])
                    if prefix in modules:
                        target_pm = modules[prefix]
                        target_key_name = prefix
                        break

            if not target_pm or target_pm.file_path == file_path:
                continue
            if (lineno, target_key_name) in seen_line_targets:
                continue
            seen_line_targets.add((lineno, target_key_name))

            # Check tier constraint
            is_violation = False
            reason = ""

            if target_pm.tier > pm.tier:
                is_violation = True
                reason = f"upward reference: {pm.pkg} (tier {pm.tier}) -> {target_pm.pkg} (tier {target_pm.tier})"
            elif target_pm.tier == pm.tier:
                if pm.pkg == target_pm.pkg:
                    pass  # Same package in same tier is allowed
                else:
                    # Same tier, different package: ai -> store, collect -> store, and orc.base -> common allowed
                    allowed = (
                        (pm.pkg == "ai" and target_pm.pkg == "store")
                        or (pm.pkg == "collect" and target_pm.pkg == "store")
                        or (pm.pkg == "orc.base" and target_pm.pkg == "common")
                    )
                    if not allowed:
                        is_violation = True
                        reason = f"disallowed same-tier reference: {pm.pkg} -> {target_pm.pkg}"

            if is_violation:
                key = f"{pm.rel_path} -> {target_key_name}"
                if key in baseline_entries:
                    used_baseline.add(key)
                else:
                    violations.append(f"{pm.rel_path}:{lineno}: {reason} ({target_key_name})")

        # 4. Check private orc.base._* imports outside orc/base/
        if not pm.rel_path.startswith("orc/base/"):
            _record_private_base_violations(
                tree, pm.rel_path, baseline_entries, used_baseline, violations
            )

    # Check lead scripts and orcboard for private orc.base._* imports only
    for rel_path, file_path in find_extra_private_scan_files(root_dir):
        try:
            tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        except (OSError, SyntaxError) as e:
            output_lines.append(f"check_layers: syntax error in {rel_path}: {e}")
            output_lines.append(f"check_layers: baseline {entry_count} entries in {file_count} files")
            output_lines.append("check_layers: FAILED")
            return 1, output_lines

        _record_private_base_violations(
            tree, rel_path, baseline_entries, used_baseline, violations
        )

    stale_baseline = sorted(set(baseline_entries.keys()) - used_baseline)

    if violations:
        output_lines.append(f"check_layers: found {len(violations)} layer violations:")
        for v in violations:
            output_lines.append(f"  {v}")

    if stale_baseline:
        output_lines.append(f"check_layers: found {len(stale_baseline)} stale baseline entries:")
        for s in stale_baseline:
            output_lines.append(f"  {s}：已修好，请删掉这一行")

    output_lines.append(f"check_layers: baseline {entry_count} entries in {file_count} files")

    if violations or stale_baseline:
        output_lines.append("check_layers: FAILED")
        return 1, output_lines

    output_lines.append("check_layers: OK")
    return 0, output_lines


def main():
    parser = argparse.ArgumentParser(description="Check layered architecture constraints.")
    parser.add_argument("--root", type=Path, default=None, help="Repository root")
    parser.add_argument("--baseline", type=Path, default=None, help="Path to layers baseline directory")
    args = parser.parse_args()

    root = (args.root or Path.cwd()).resolve()
    baseline = (args.baseline or (root / "tools" / "layers_baseline")).resolve()

    exit_code, lines = check_layers(root, baseline)
    for line in lines:
        if exit_code != 0:
            sys.stderr.write(line + "\n")
        else:
            print(line)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
