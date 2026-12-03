#!/usr/bin/env python3
"""按目录自动收集接口与动作 schema，生成或核对 docs/contract/schemas/manifest.json。

用法：
  python3 docs/contract/schemas/endpoints/_collect.py --write    重新扫描并写入 manifest.json
  python3 docs/contract/schemas/endpoints/_collect.py --check    检查已提交的 manifest.json 是否一致
"""

import argparse
import difflib
import json
import sys
from pathlib import Path

SCHEMA_DIR = Path(__file__).resolve().parent.parent
MANIFEST_PATH = SCHEMA_DIR / "manifest.json"

# 看板与领队技能的基础契约清单（保留不变）
BASE_ITEMS = [
    {
        "id": "questions",
        "where": "coord",
        "file": "questions.json",
        "kind": "json",
        "schema": "questions.schema.json",
        "written_by": "lead",
        "read_by": "lead_questions.py",
    },
    {
        "id": "requests",
        "where": "coord",
        "file": "requests.json",
        "kind": "json",
        "schema": "requests.schema.json",
        "written_by": "lead",
        "read_by": "lead_requests.py",
    },
    {
        "id": "relay",
        "where": "coord",
        "glob": "relay-*.json",
        "file_pattern": "relay-[0-9]+\\.json",
        "kind": "json",
        "schema": "relay.schema.json",
        "written_by": "lead/scripts/relay",
        "read_by": "watcher.py",
    },
    {
        "id": "seat",
        "where": "coord",
        "file": "seat.json",
        "kind": "json",
        "schema": "seat.schema.json",
        "written_by": "lead",
        "read_by": "lead_health.py",
    },
    {
        "id": "watch",
        "where": "coord",
        "file": "watch.json",
        "kind": "json",
        "schema": "watch.schema.json",
        "written_by": "lead/scripts/watch.py",
        "read_by": "watcher.py",
    },
    {
        "id": "handoff",
        "where": "coord",
        "file": "HANDOFF.md",
        "kind": "text",
        "schema": "handoff.schema.json",
        "written_by": "lead",
        "read_by": "lead_health.py",
    },
    {
        "id": "decisions",
        "where": "coord",
        "file": "decisions.md",
        "kind": "text",
        "schema": "decisions.schema.json",
        "written_by": "lead",
        "read_by": "lead",
    },
    {
        "id": "roles",
        "where": "skill",
        "file": "roles.json",
        "kind": "json",
        "schema": "roles.schema.json",
        "written_by": "lead",
        "read_by": "board.py",
    },
    {
        "id": "audit-line",
        "where": "stdout",
        "kind": "line",
        "schema": "audit-line.schema.json",
        "written_by": "lead/scripts/audit.py",
        "read_by": "resources.py",
    },
    {
        "id": "roles-show",
        "where": "stdout",
        "kind": "json",
        "schema": "roles-show.schema.json",
        "written_by": "lead/scripts/roles.py show --json",
        "read_by": "roles_view.py",
    },
    {
        "id": "roles-now",
        "where": "stdout",
        "kind": "json",
        "schema": "roles-now.schema.json",
        "written_by": "lead/scripts/roles.py now --json",
        "read_by": "collect/roles_now.py",
    },
    {
        "id": "names",
        "where": "herdr",
        "kind": "string",
        "schema": "names.schema.json",
        "written_by": "lead",
        "read_by": "board.py",
    },
    {
        "id": "comment-first-line",
        "where": "github",
        "kind": "string",
        "schema": "comment-first-line.schema.json",
        "written_by": "workers",
        "read_by": "none",
    },
    {
        "id": "board-message",
        "where": "herdr",
        "kind": "string",
        "schema": "board-message.schema.json",
        "written_by": "board",
        "read_by": "lead",
    },
    {
        "id": "board",
        "where": "api",
        "kind": "json",
        "schema": "board.schema.json",
        "written_by": "server.py",
        "read_by": "static/js",
    },
    {
        "id": "board-blocks",
        "where": "api",
        "kind": "json",
        "schema": "board-blocks.schema.json",
        "written_by": "server.py",
        "read_by": "static/js",
    },
    {
        "id": "outbox-item",
        "where": "api",
        "kind": "json",
        "schema": "outbox-item.schema.json",
        "written_by": "server.py",
        "read_by": "static/js",
    },
    {
        "id": "health",
        "where": "api",
        "kind": "json",
        "schema": "endpoints/health.schema.json",
        "written_by": "server.py",
        "read_by": "external",
    },
]


# 包含多级斜杠路径的动作与接口文件名前缀
SLASH_PREFIXES = ("compose-", "resources-")

# 路径里只有第一个连字符是斜杠的接口（/api/hook/ask-close 的后半段 ask-close 保留连字符）
FIRST_SLASH_ONLY = ("hook-", "usage-", "push-")


def _collect_directory(subdir: str) -> dict[str, str]:
    """扫描子目录下的 *.schema.json，按文件名生成 /api/<name> 到 schema 相对路径的映射。"""
    target_dir = SCHEMA_DIR / subdir
    if not target_dir.is_dir():
        return {}
    mapping = {}
    for p in sorted(target_dir.glob("*.schema.json")):
        if p.name.startswith("_"):
            continue
        base_name = p.name[:-len(".schema.json")]
        # compose-hold 等文件名映射到 /api/compose/hold，其余保留连字符（如 answer-dismiss）
        if any(base_name.startswith(pre) for pre in SLASH_PREFIXES):
            endpoint_name = base_name.replace("-", "/")
        elif any(base_name.startswith(pre) for pre in FIRST_SLASH_ONLY):
            endpoint_name = base_name.replace("-", "/", 1)
        else:
            endpoint_name = base_name
        endpoint_path = f"/api/{endpoint_name}"
        mapping[endpoint_path] = f"{subdir}/{p.name}"
    return mapping


def generate_manifest() -> dict:
    """按目录收集 endpoints/ 与 actions/ 下的所有 schema 并生成 manifest。"""
    endpoints = _collect_directory("endpoints")
    actions = _collect_directory("actions")
    return {
        "contract_version": 1,
        "doc": "docs/contract/lead-board.md",
        "items": BASE_ITEMS,
        "endpoints": endpoints,
        "actions": actions,
    }


def render_json(manifest: dict) -> str:
    """格式化生成带有两个空格缩进并以换行符结尾的标准 JSON。"""
    return json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按目录收集接口与动作 schema")
    parser.add_argument("--write", action="store_true", help="写入 manifest.json")
    parser.add_argument("--check", action="store_true", help="检查 manifest.json 与收集结果一致")
    args = parser.parse_args(argv)

    if not args.write and not args.check:
        parser.print_help()
        return 1

    generated = generate_manifest()
    rendered = render_json(generated)

    if args.write:
        MANIFEST_PATH.write_text(rendered, encoding="utf-8")
        print(f"已更新 {MANIFEST_PATH}（收集到 {len(generated['endpoints'])} 个 endpoints，{len(generated['actions'])} 个 actions）")
        return 0

    if args.check:
        if not MANIFEST_PATH.exists():
            print(f"错误：{MANIFEST_PATH} 不存在", file=sys.stderr)
            return 1
        current = MANIFEST_PATH.read_text(encoding="utf-8")
        if current != rendered:
            diff = list(
                difflib.unified_diff(
                    current.splitlines(keepends=True),
                    rendered.splitlines(keepends=True),
                    fromfile="manifest.json (committed)",
                    tofile="manifest.json (generated)",
                )
            )
            sys.stderr.write("".join(diff))
            print("manifest.json 与目录收集结果不一致，请运行 `python3 docs/contract/schemas/endpoints/_collect.py --write` 重新生成", file=sys.stderr)
            return 1
        print(f"manifest.json 检查通过（{len(generated['endpoints'])} 个 endpoints，{len(generated['actions'])} 个 actions）")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
