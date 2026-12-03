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


def find_all_product_modules(root: Path) -> tuple[dict[str, ProductModule], list[str]]:
    """Find all product modules and check for unregistered root files."""
    modules: dict[str, ProductModule] = {}
    unregistered_root_files: list[str] = []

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

    return modules, unregistered_root_files


def parse_baseline(baseline_path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    if not baseline_path.is_file():
        return entries

    for line in baseline_path.read_text(encoding="utf-8").splitlines():
        line_str = line.strip()
        if not line_str or line_str.startswith("#"):
            continue
        parts = line_str.split("|", 2)
        key = parts[0].strip()
        entries[key] = line_str
    return entries


def check_layers(root_dir: Path, baseline_path: Path) -> tuple[int, list[str]]:
    modules, unregistered_roots = find_all_product_modules(root_dir)

    violations: list[str] = []
    output_lines: list[str] = []

    if unregistered_roots:
        for r in unregistered_roots:
            output_lines.append(f"check_layers: unregistered root file '{r}' — must be assigned to a layer")
        return 1, output_lines

    baseline_entries = parse_baseline(baseline_path)
    used_baseline: set[str] = set()

    for entry_key, entry_line in baseline_entries.items():
        if "清零：" not in entry_line:
            output_lines.append(f"check_layers: baseline entry missing '清零：': {entry_line}")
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
                if node.module:
                    imported_targets.add((node.module, node.lineno))
                    for alias in node.names:
                        imported_targets.add((f"{node.module}.{alias.name}", node.lineno))

        for target_str, lineno in imported_targets:
            target_pm = None
            target_key_name = target_str

            # Try exact match, then top-level / subpackage match
            if target_str in modules:
                target_pm = modules[target_str]
                target_key_name = target_str
            else:
                parts = target_str.split(".")
                # Check parts[0]
                if parts[0] in modules:
                    target_pm = modules[parts[0]]
                    target_key_name = parts[0]
                elif len(parts) >= 2 and f"{parts[0]}.{parts[1]}" in modules:
                    target_pm = modules[f"{parts[0]}.{parts[1]}"]
                    target_key_name = f"{parts[0]}.{parts[1]}"

            if not target_pm or target_pm.file_path == file_path:
                continue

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
                    # Same tier, different package: only ai -> store and collect -> store allowed
                    allowed = (pm.pkg == "ai" and target_pm.pkg == "store") or (
                        pm.pkg == "collect" and target_pm.pkg == "store"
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

    stale_baseline = sorted(set(baseline_entries.keys()) - used_baseline)

    if violations:
        output_lines.append(f"check_layers: found {len(violations)} layer violations:")
        for v in violations:
            output_lines.append(f"  {v}")

    if stale_baseline:
        output_lines.append(f"check_layers: found {len(stale_baseline)} stale baseline entries:")
        for s in stale_baseline:
            output_lines.append(f"  {s}：已修好，请删掉这一行")

    if violations or stale_baseline:
        output_lines.append("check_layers: FAILED")
        return 1, output_lines

    output_lines.append("check_layers: OK")
    return 0, output_lines


def main():
    parser = argparse.ArgumentParser(description="Check layered architecture constraints.")
    parser.add_argument("--root", type=Path, default=None, help="Repository root")
    parser.add_argument("--baseline", type=Path, default=None, help="Path to layers baseline")
    args = parser.parse_args()

    root = (args.root or Path.cwd()).resolve()
    baseline = (args.baseline or (root / "tools" / "layers_baseline.txt")).resolve()

    exit_code, lines = check_layers(root, baseline)
    for line in lines:
        if exit_code != 0:
            sys.stderr.write(line + "\n")
        else:
            print(line)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
