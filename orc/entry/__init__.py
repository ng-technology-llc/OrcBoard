"""统一命令入口分发、退出码常量与错误格式化。"""

from __future__ import annotations

import importlib
import json
import sys

from orc.base.terminal import TerminalError

from . import table

OK = 0
NO = 1
USAGE = 2
BLOCKED = 3
BAD_DATA = 4
TOOL = 5

_TERMINAL_ERROR_CODES: dict[str, int] = {
    "invalid": USAGE,
    "unsupported": USAGE,
    "gone": NO,
    "readonly": BLOCKED,
    "missing": TOOL,
    "not_running": TOOL,
    "timeout": TOOL,
    "error": TOOL,
}


def fail(word: str, message: str, *, code: int, json_mode: bool = False) -> int:
    """按调用规范打印错误并返回退出码。"""
    text = message.strip() or word
    print(f"{word}: {text}", file=sys.stderr)
    if json_mode:
        print(json.dumps({"ok": False, "error": {"code": word, "message": text}}, ensure_ascii=False))
    return code


def from_terminal_error(err: TerminalError, *, json_mode: bool = False) -> int:
    """将 TerminalError 转换为产品退出码并打印规范错误。"""
    kind = getattr(err, "kind", None) or "error"
    code = _TERMINAL_ERROR_CODES.get(kind, TOOL)
    return fail(kind, str(err) or kind, code=code, json_mode=json_mode)


def main(argv: list[str]) -> int:
    """按组名和词名分发到对应组模块的命令函数。"""
    if not argv or argv[0] not in table.GROUPS:
        print("usage: orcboard <组> <词>", file=sys.stderr)
        groups = ", ".join(sorted(table.GROUPS))
        if groups:
            print(f"groups: {groups}", file=sys.stderr)
        return USAGE

    group = argv[0]
    module = importlib.import_module(table.GROUPS[group])
    words = getattr(module, "WORDS", {})
    rest = list(argv[1:])
    if not rest or rest[0] not in words:
        print(f"usage: orcboard {group} <词>", file=sys.stderr)
        print(f"{group}: {', '.join(words)}", file=sys.stderr)
        return USAGE

    return words[rest[0]](rest[1:])
