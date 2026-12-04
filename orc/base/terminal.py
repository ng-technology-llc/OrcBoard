"""底座的终端口子：上层操作终端的唯一公开入口。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

TermRef = str

_TYPED_NOTHING_KINDS = frozenset({"missing", "not_running", "invalid"})


@dataclass(frozen=True)
class Place:
    """终端打开的位置（工作区）。"""

    project: str | None = None
    create: bool = False


@dataclass(frozen=True)
class LaunchSpec:
    """启动终端的参数说明。"""

    name: str
    place: Place
    cwd: Path
    argv: Sequence[str] | None
    kind: str | None = None
    prelude: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)
    session_id: str | None = None
    focus: bool = False
    start_timeout: float = 30.0
    title: str | None = None


@dataclass(frozen=True)
class TermInfo:
    """一个终端当前的状态快照。"""

    ref: TermRef
    name: str
    project: str | None
    cwd: str | None
    pane_cwd: str | None
    status: str
    kind: str | None
    session_id: str | None
    completion_seq: int | None
    focused: bool
    title: str
    machine: str | None
    group: str
    group_name: str
    group_size: int


@dataclass(frozen=True)
class Proc:
    """前台正在运行的一个进程。"""

    pid: int
    name: str
    argv: tuple[str, ...]
    cwd: str | None


@dataclass(frozen=True)
class ProcInfo:
    """终端的 shell 与前台进程信息。"""

    shell_pid: int | None
    foreground: tuple[Proc, ...]


@dataclass(frozen=True)
class Health:
    """终端服务可用性检查结果。"""

    version: str | None
    server_ok: bool
    detail: str


@dataclass(frozen=True)
class Ended:
    """终端结束事件。"""

    ref: TermRef
    exit_code: int | None
    reason: str


class TerminalError(Exception):
    """终端操作失败的统一异常。"""

    def __init__(
        self,
        message: str,
        kind: str = "error",
        remote: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.remote = remote
        self.code = code

    @property
    def typed_nothing(self) -> bool:
        """为真表示可以确定没有向终端输入任何内容。"""
        return self.kind in _TYPED_NOTHING_KINDS


from . import _herdr  # noqa: E402


def current_ref() -> TermRef | None:
    """读取当前终端编号（仅读环境变量，不启动外部程序）。"""
    return _herdr.current_ref()


def current_place() -> str | None:
    """读取当前所在工作区标识（仅读环境变量，不启动外部程序）。"""
    return _herdr.current_place()


def current() -> TermInfo | None:
    """返回调用者所在的终端信息，不在终端内时返回 None。"""
    return _herdr.current()


def list_terms(*, project: str | None = None, here: bool = False) -> list[TermInfo]:
    """列出终端信息，可按项目名称或当前工作区过滤。"""
    return _herdr.list_terms(project=project, here=here)


def get(target: str) -> TermInfo | None:
    """按终端编号或 AI 名字查找单个终端。"""
    return _herdr.get(target)


def snapshot(*, machine: str | None = None, timeout: float = 10) -> dict:
    """返回标准化后的终端快照字典（供看板过渡期使用）。"""
    return _herdr.snapshot(machine=machine, timeout=timeout)


def machines() -> list[dict]:
    """返回登记的远程机器列表。"""
    return _herdr.machines()


def read(
    target: str,
    *,
    source: str,
    lines: int | None = None,
    fmt: str | None = None,
) -> str:
    """读取终端屏幕内容。"""
    return _herdr.read(target, source=source, lines=lines, fmt=fmt)


def processes(target: str) -> ProcInfo:
    """读取终端的 shell 与前台进程信息。"""
    return _herdr.processes(target)


def health() -> Health:
    """检查终端命令行与服务状态，一律不抛错。"""
    return _herdr.health()


def events(**filters: object) -> Iterator[Ended]:
    """订阅终端结束事件（本批次暂不支持）。"""
    raise TerminalError("events is not supported in this batch", kind="unsupported")


def launch(spec: LaunchSpec) -> TermInfo:
    """按 LaunchSpec 创建工作区或标签页，并按需运行预设命令或启动 AI。"""
    return _herdr.launch(spec)


def start_agent(
    target: str,
    *,
    name: str,
    kind: str,
    argv: Sequence[str] = (),
    timeout: float = 30,
) -> TermInfo:
    """在已有本地窗格中启动 AI，失败时不关闭窗格。"""
    return _herdr.start_agent(target, name=name, kind=kind, argv=argv, timeout=timeout)


def run_line(target: str, line: str) -> None:
    """在已有本地窗格中执行一行命令，失败时不关闭窗格。"""
    _herdr.run_line(target, line)


def send(
    target: str,
    text: str,
    *,
    confirm: bool = False,
    timeout: float = 60,
) -> None:
    """向终端 AI 发送文本，支持可选地等待其进入 working 状态。"""
    _herdr.send(target, text, confirm=confirm, timeout=timeout)


def press(target: str, *keys: str) -> None:
    """在单次调用中向终端依次发送按键。"""
    _herdr.press(target, *keys)


def wait_status(
    target: str,
    *,
    until: Sequence[str] = ("idle", "done", "blocked"),
    timeout: float,
) -> str | None:
    """等待本地终端 AI 达到目标状态之一，超时返回 None。"""
    return _herdr.wait_status(target, until=until, timeout=timeout)


def close(target: str, *, whole_group: bool = False) -> bool:
    """关闭终端窗格或其所在整组标签页，目标不存在时返回 False。"""
    return _herdr.close(target, whole_group=whole_group)


def set_alias(target: str, alias: str) -> None:
    """修改本地终端 AI 的别名。"""
    _herdr.set_alias(target, alias)


def focus(target: str) -> None:
    """将本地终端切到前台。"""
    _herdr.focus(target)


def place_name(place: str) -> str | None:
    """按工作区编号查询其名称，不存在时返回 None。"""
    return _herdr.place_name(place)


def rename_place(place: str, label: str) -> None:
    """修改本地工作区的名称。"""
    _herdr.rename_place(place, label)
