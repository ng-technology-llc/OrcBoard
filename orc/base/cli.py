"""底座终端能力的命令外壳：orcboard term list|show|read。"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from orc import entry
from orc.base import terminal

_READ_SOURCES = ("visible", "recent", "recent-unwrapped", "detection")


def _parse(parser: argparse.ArgumentParser, args: list[str]) -> argparse.Namespace | int:
    """解析参数，遇到 --help 或用法错误时返回退出码而非抛出 SystemExit。"""
    try:
        return parser.parse_args(args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else entry.USAGE


def _text_cell(value: object) -> str:
    """文字输出中把 None 和空字符串写成 -。"""
    if value is None or value == "":
        return "-"
    return str(value)


def _term_dict(info: terminal.TermInfo) -> dict[str, object]:
    """将 TermInfo 转为适合 JSON 输出的字典。"""
    data = dataclasses.asdict(info)
    for key in ("cwd", "pane_cwd"):
        if isinstance(data[key], Path):
            data[key] = os.fspath(data[key])
    return data


def _print_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def cmd_list(args: list[str]) -> int:
    """列出终端状态快照。"""
    parser = argparse.ArgumentParser(
        prog="orcboard term list",
        description="列出终端状态快照。",
    )
    parser.add_argument("--project", default=None, help="按项目名称过滤")
    parser.add_argument("--here", action="store_true", help="只列出当前所在工作区的终端")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    try:
        terms = terminal.list_terms(project=ns.project, here=ns.here)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if ns.json:
        _print_json({"ok": True, "terms": [_term_dict(item) for item in terms]})
        return entry.OK

    for item in terms:
        cols = (
            _text_cell(item.ref),
            _text_cell(item.name),
            _text_cell(item.kind),
            _text_cell(item.status),
            _text_cell(item.project),
        )
        print("term: " + "\t".join(cols))
    return entry.OK


def cmd_show(args: list[str]) -> int:
    """查看单个终端的状态与进程信息。"""
    parser = argparse.ArgumentParser(
        prog="orcboard term show",
        description="查看单个终端的状态与进程信息。",
    )
    parser.add_argument("target", help="终端编号或 AI 名字")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    try:
        info = terminal.get(ns.target)
        if info is None:
            return entry.fail(
                "gone",
                f"没有这个终端：{ns.target}",
                code=entry.NO,
                json_mode=ns.json,
            )
        procs = terminal.processes(info.ref)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if ns.json:
        _print_json({
            "ok": True,
            "term": _term_dict(info),
            "processes": {
                "shell_pid": procs.shell_pid,
                "foreground": [
                    {"pid": proc.pid, "name": proc.name}
                    for proc in procs.foreground
                ],
            },
        })
        return entry.OK

    fields = (
        ("ref", info.ref),
        ("name", info.name),
        ("kind", info.kind),
        ("status", info.status),
        ("project", info.project),
        ("cwd", info.cwd),
        ("group", info.group),
        ("group_size", info.group_size),
        ("shell_pid", procs.shell_pid),
    )
    for label, value in fields:
        print(f"{label}: {_text_cell(value)}")
    for proc in procs.foreground:
        print(f"foreground: {proc.pid} {_text_cell(proc.name)}")
    return entry.OK


def cmd_read(args: list[str]) -> int:
    """读取单个终端屏幕文字。"""
    parser = argparse.ArgumentParser(
        prog="orcboard term read",
        description="读取单个终端屏幕文字。",
    )
    parser.add_argument("target", help="终端编号或 AI 名字")
    parser.add_argument(
        "--source",
        required=True,
        choices=_READ_SOURCES,
        help="读取来源（必填）",
    )
    parser.add_argument("--lines", type=int, default=None, help="只读取最后 N 行")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    try:
        text = terminal.read(ns.target, source=ns.source, lines=ns.lines)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if ns.json:
        _print_json({"ok": True, "text": text})
    else:
        sys.stdout.write(text)
    return entry.OK


WORDS: dict[str, Callable[[list[str]], int]] = {
    "list": cmd_list,
    "show": cmd_show,
    "read": cmd_read,
}
