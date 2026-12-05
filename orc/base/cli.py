"""底座终端能力的命令外壳：orcboard term list|show|read|send|keys|wait|close|open。"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from orc import entry
from orc.base import terminal

_READ_SOURCES = ("visible", "recent", "recent-unwrapped", "detection")
_WAIT_DEFAULT_UNTIL = ("idle", "done", "blocked")


def _parse(parser: argparse.ArgumentParser, args: list[str]) -> argparse.Namespace | int:
    """解析参数，遇到 --help 或用法错误时返回退出码而非抛出 SystemExit。"""
    try:
        return parser.parse_args(args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else entry.USAGE


class _NoEchoParser(argparse.ArgumentParser):
    """用法错时不回显参数原文：避免把未发送的话或未执行的命令参数打到标准错误。"""

    def __init__(
        self,
        *args: Any,
        error_hint: str = "参数不对（以 - 开头的话先写 -- 再写话）",
        **kwargs: Any,
    ) -> None:
        self._error_hint = error_hint
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(entry.USAGE, f"{self.prog}: error: {self._error_hint}\n")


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


def _format_seconds(seconds: float) -> str:
    """将有限的非负秒数格式化为简洁文本（整数不带小数位）。"""
    if seconds.is_integer():
        return str(int(seconds))
    return str(seconds)


def cmd_send(args: list[str]) -> int:
    """向终端 AI 发送文本。"""
    parser = _NoEchoParser(
        prog="orcboard term send",
        description="向终端 AI 发送文本（以 - 开头的话需先写 -- 再写话）。",
    )
    parser.add_argument("target", help="终端编号、AI 名字或 <machine>/<pane>")
    parser.add_argument("text", help="要发送的话（以 - 开头需在前面加 --）")
    parser.add_argument("--confirm", action="store_true", help="发送后等待终端 AI 进入 working 状态")
    parser.add_argument(
        "--timeout",
        type=float,
        default=60,
        help="带 --confirm 时的等待超时秒数（默认 60）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    try:
        terminal.send(ns.target, ns.text, confirm=ns.confirm, timeout=ns.timeout)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if ns.json:
        _print_json({"ok": True, "target": ns.target})
    else:
        print(f"sent: {ns.target}")
    return entry.OK


def cmd_keys(args: list[str]) -> int:
    """向终端依次发送按键。"""
    parser = argparse.ArgumentParser(
        prog="orcboard term keys",
        description="向终端依次发送按键。",
    )
    parser.add_argument("target", help="终端编号、AI 名字或 <machine>/<pane>")
    parser.add_argument("keys", nargs="+", metavar="key", help="要按下的键")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    try:
        terminal.press(ns.target, *ns.keys)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if ns.json:
        _print_json({"ok": True, "target": ns.target})
    else:
        print(f"pressed: {ns.target} {' '.join(ns.keys)}")
    return entry.OK


def cmd_wait(args: list[str]) -> int:
    """等待本机终端 AI 达到目标状态之一。"""
    parser = argparse.ArgumentParser(
        prog="orcboard term wait",
        description="等待本机终端 AI 达到目标状态之一。",
    )
    parser.add_argument("target", help="本机终端编号或 AI 名字")
    parser.add_argument("--timeout", required=True, type=float, help="等待超时秒数（必填）")
    parser.add_argument(
        "--until",
        action="append",
        default=None,
        help="期望状态（idle/working/done/blocked/unknown），可写多次（默认 idle、done、blocked）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    until = tuple(ns.until) if ns.until else _WAIT_DEFAULT_UNTIL
    try:
        status = terminal.wait_status(ns.target, until=until, timeout=ns.timeout)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if status is None:
        return entry.fail(
            "timeout",
            f"等了 {_format_seconds(ns.timeout)} 秒还没到 {'、'.join(until)}",
            code=entry.NO,
            json_mode=ns.json,
        )

    if ns.json:
        _print_json({"ok": True, "status": status})
    else:
        print(f"status: {status}")
    return entry.OK


def cmd_close(args: list[str]) -> int:
    """关闭本机终端窗格或其所在整组标签页。"""
    parser = argparse.ArgumentParser(
        prog="orcboard term close",
        description="关闭本机终端窗格或其所在整组标签页。",
    )
    parser.add_argument("target", help="本机终端编号或 AI 名字")
    parser.add_argument("--whole-group", action="store_true", help="关闭整个标签页")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    try:
        closed = terminal.close(ns.target, whole_group=ns.whole_group)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if not closed:
        return entry.fail(
            "gone",
            f"没有这个终端：{ns.target}",
            code=entry.NO,
            json_mode=ns.json,
        )

    if ns.json:
        _print_json({"ok": True, "target": ns.target})
    else:
        print(f"closed: {ns.target}")
    return entry.OK


def _split_open_args(args: list[str]) -> tuple[list[str], list[str] | None]:
    """在首个独立 -- 处切分 term open 参数与被启动命令参数。"""
    if "--" not in args:
        return args, None
    idx = args.index("--")
    return args[:idx], args[idx + 1 :]


def cmd_open(args: list[str]) -> int:
    """在当前或指定工作区打开新标签页，并按需执行命令或启动 AI。"""
    head, cmd_args = _split_open_args(args)
    parser = _NoEchoParser(
        prog="orcboard term open",
        usage=(
            "%(prog)s <name> --cwd <目录> (--here | --project <名>) "
            "[--kind <类型>] [--prelude <行>] [--focus] [--timeout <秒>] "
            "[--title <标题>] [--json] [-- <命令> [<参数>…]]"
        ),
        description="打开终端标签页，可选运行命令或启动 AI（带 -- 时将后续参数作为命令参数）。",
        error_hint="参数不对（要执行的命令或传给 AI 的参数写在 -- 后面）",
    )
    parser.add_argument("name", help="终端或 AI 名字")
    parser.add_argument("--cwd", required=True, help="工作目录（必填）")
    place_group = parser.add_mutually_exclusive_group(required=True)
    place_group.add_argument("--here", action="store_true", help="在当前所在工作区打开")
    place_group.add_argument("--project", default=None, help="在指定项目工作区打开")
    parser.add_argument("--kind", default=None, help="AI 类型")
    parser.add_argument("--prelude", default=None, help="启动目标前先在窗格执行的命令")
    parser.add_argument("--focus", action="store_true", help="打开后切到前台聚焦")
    parser.add_argument("--timeout", type=float, default=30.0, help="启动超时秒数（默认 30）")
    parser.add_argument("--title", default=None, help="标签页标题")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, head)
    if isinstance(ns, int):
        return ns

    if cmd_args is not None:
        argv: list[str] | None = cmd_args
    elif ns.kind is not None:
        argv = []
    else:
        argv = None

    try:
        if not ns.cwd or not ns.cwd.strip():
            raise terminal.TerminalError("cwd cannot be empty", kind="invalid")
        if "\n" in ns.cwd or "\r" in ns.cwd:
            raise terminal.TerminalError(f"invalid cwd: {ns.cwd!r}", kind="invalid")
        place = terminal.Place() if ns.here else terminal.Place(project=ns.project)
        spec = terminal.LaunchSpec(
            name=ns.name,
            place=place,
            cwd=Path(ns.cwd),
            argv=argv,
            kind=ns.kind,
            prelude=ns.prelude,
            focus=ns.focus,
            start_timeout=ns.timeout,
            title=ns.title,
        )
        info = terminal.launch(spec)
    except terminal.TerminalError as exc:
        return entry.from_terminal_error(exc, json_mode=ns.json)

    if ns.json:
        _print_json({"ok": True, "term": _term_dict(info)})
    else:
        print(f"opened: {info.ref}")
    return entry.OK


WORDS: dict[str, Callable[[list[str]], int]] = {
    "list": cmd_list,
    "show": cmd_show,
    "read": cmd_read,
    "send": cmd_send,
    "keys": cmd_keys,
    "wait": cmd_wait,
    "close": cmd_close,
    "open": cmd_open,
}
