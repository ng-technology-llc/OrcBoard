#!/usr/bin/env python3
"""Read the OrcBoard catch-up brief (/api/catchup) without touching project files."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import urllib.parse

sys.dont_write_bytecode = True

DEFAULT_BOARD_URL = "http://127.0.0.1:7788"
DEFAULT_TIMEOUT = 10.0
SECTION_LABELS = {"wait": "等你", "doing": "进行中", "done": "最近完成"}
PROBLEM_BLOCKERS = frozenset({"卡住了，等领队处理", "主干检查未通过，等修好再合入"})


class BoardError(Exception):
    """Raised when the board cannot be reached or returns an unusable response."""


def board_base_url() -> str:
    url = os.environ.get("ORCBOARD_URL", "").strip()
    return (url or DEFAULT_BOARD_URL).rstrip("/")


def _clean_single_line(text: object) -> str:
    return " ".join(str(text or "").split())


def _sanitize_reason(text: object) -> str:
    return _clean_single_line(text).replace("）", ")")


def _request_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[int, dict | None]:
    parts = urllib.parse.urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BoardError(f"看板地址无效：{base_url}")

    req_path = (parts.path.rstrip("/") + path) or path
    headers = {"Accept": "application/json"}
    body_bytes: bytes | None = None
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body_bytes))

    try:
        port = parts.port
        cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        conn = cls(parts.hostname, port, timeout=timeout)
    except ValueError as exc:
        raise BoardError(_sanitize_reason(exc) or type(exc).__name__) from exc

    try:
        conn.request(method, req_path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise BoardError(_sanitize_reason(exc) or type(exc).__name__) from exc
    finally:
        conn.close()

    if status == 403 and method == "POST":
        return 403, None
    if status != 200:
        raise BoardError(f"HTTP {status}")

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BoardError(f"回包不是有效 JSON：{exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise BoardError("回包缺少 text 字段")
    return status, data


def _item_progress(item: dict) -> str:
    blocker = str(item.get("blocker") or "")
    eta = item.get("eta")
    if bool(item.get("problem")) or blocker in PROBLEM_BLOCKERS:
        return f"{blocker}；{eta}" if eta else blocker
    return str(eta or blocker)


def _format_all_items(items: list) -> list[str]:
    valid = [item for item in items if isinstance(item, dict)]
    if not valid:
        return []
    lines = [f"全部事项（共 {len(valid)} 项，含已看）："]
    for item in valid:
        project = str(item.get("project") or "")
        section = SECTION_LABELS.get(str(item.get("section") or ""), str(item.get("section") or ""))
        title = str(item.get("title") or "")
        step = max(0, min(4, int(item.get("step") or 0)))
        dots = "●" * step + "○" * (4 - step)
        progress = _item_progress(item)
        seen_tag = "已看" if (item.get("all") or item.get("changed") is False) else "未看"
        prefix = f"[{project}] " if project else ""
        lines.append(f"{prefix}• {section}　{title}  {dots} {step}/4 {progress} [{seen_tag}]")
        why = str(item.get("why") or "").strip()
        if why:
            lines.append(f"  └ {why}")
    return lines


def fetch_catchup(*, to_owner: bool, include_all: bool, base_url: str | None = None) -> tuple[dict, bool]:
    target = (base_url or board_base_url()).rstrip("/")
    not_marked = False

    if to_owner:
        status, data = _request_json(target, "/api/catchup", method="POST", payload={"via": "chat"})
        if status == 403:
            not_marked = True
            _, data = _request_json(target, "/api/catchup", method="GET")
    elif include_all:
        _, data = _request_json(target, "/api/catchup?all=1", method="GET")
    else:
        _, data = _request_json(target, "/api/catchup", method="GET")

    if data is None:
        raise BoardError("看板未返回简报数据")
    return data, not_marked


def render_output(data: dict, *, include_all: bool, not_marked: bool) -> str:
    lines: list[str] = []
    text = data.get("text", "").rstrip("\n")
    if text:
        lines.append(text)

    if include_all:
        items = data.get("items")
        if isinstance(items, list):
            extra = _format_all_items(items)
            if extra:
                if lines:
                    lines.append("")
                lines.extend(extra)

    problems = data.get("problems")
    if isinstance(problems, list):
        cleaned = [_clean_single_line(p) for p in problems]
        joined = "；".join(p for p in cleaned if p)
        if joined:
            lines.append(f"简报里有没换掉的说法：{joined}；回复时换成大白话")

    if not_marked:
        lines.append("这次没有记为看过")

    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="读取看板简报接口（/api/catchup）并打印一屏以内跨项目简报。",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--to-owner",
        action="store_true",
        help="发给 Owner 时使用：走 POST /api/catchup 将本次简报记为看过（只读实例 403 时退回 GET）。",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="只读查看含「已看」在内的全部事项（GET /api/catchup?all=1），不记为看过。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        data, not_marked = fetch_catchup(to_owner=args.to_owner, include_all=args.all)
    except BoardError as exc:
        reason = _sanitize_reason(exc) or type(exc).__name__
        sys.stderr.write(f"看板连不上（{reason}），先用 orcboard tunnel status 看转发\n")
        return 1

    output = render_output(data, include_all=args.all, not_marked=not_marked)
    if output:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
