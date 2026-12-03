"""relay 写记录前按看板约定（contract/docs/contract/lead-board.md）检查一份将写出的值。

拷贝在 ../contract/，来源和 sha256 见 contract/UPSTREAM.json。只读、只用标准库。

check(name, value) 按文件名（如 relay-12.json）在拷贝的 manifest.json 里找 schema，
用拷贝里的校验器检查 value，返回 Report：
  errors       看板读不懂的问题（约定里的「必须」）
  warns        不合约定但看板会照常显示的问题
  unavailable  拷贝读不了时写原因；此时不抛异常，errors 和 warns 为空
每条问题的格式是 "<文件名> <路径>: <说明>"。文件名不在 manifest 里时三项都为空。
"""

from __future__ import annotations

import importlib.util
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

CONTRACT_ROOT = Path(__file__).resolve().parent.parent / "contract"
TOOL = CONTRACT_ROOT / "tools" / "contract_check.py"
SCHEMA_DIR = CONTRACT_ROOT / "docs" / "contract" / "schemas"

_TOOLS: dict[Path, tuple[ModuleType | None, str | None]] = {}


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warns: list[str] = field(default_factory=list)
    unavailable: str | None = None


def _load_tool(path: Path) -> tuple[ModuleType | None, str | None]:
    """The copied validator, loaded once per process and path. Bytecode is not written into the copy."""
    if path not in _TOOLS:
        try:
            spec = importlib.util.spec_from_file_location("contract_check", path)
            if spec is None:
                raise ImportError(f"无法为 {path} 建立导入规格")
            module = importlib.util.module_from_spec(spec)
            exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
            _TOOLS[path] = (module, None)
        except Exception as exc:
            _TOOLS[path] = (None, f"{exc.__class__.__name__}: {exc}")
    return _TOOLS[path]


def _item_for(manifest: dict[str, Any], name: str) -> dict[str, Any] | None:
    for item in manifest.get("items", []):
        if item.get("file") == name:
            return item
        pattern = item.get("file_pattern")
        if pattern and re.fullmatch(pattern, name):
            return item
    return None


def check(name: str, value: Any) -> Report:
    report = Report()
    module, reason = _load_tool(TOOL)
    if module is None:
        report.unavailable = f"契约拷贝读不了：{reason}"
        return report
    try:
        item = _item_for(module.load_manifest(SCHEMA_DIR), name)
        if item is None:
            return report
        problems = module.load_validator(item["schema"], SCHEMA_DIR).validate(value)
    except Exception as exc:
        report.unavailable = f"契约检查不可用：{exc.__class__.__name__}: {exc}"
        return report
    for severity, path, message in problems:
        entry = f"{name} {path}: {message}"
        if severity == "error":
            report.errors.append(entry)
        else:
            report.warns.append(entry)
    return report


def field_of(entry: str) -> str:
    """The path part of one "<文件名> <路径>: <说明>" entry, as the wake line prints it."""
    head = entry.split(": ", 1)[0]
    return head.split(" ", 1)[1] if " " in head else head
