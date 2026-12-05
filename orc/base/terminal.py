"""底座的终端口子：上层操作终端的唯一公开入口。"""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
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


_HC_TID_RE = re.compile(r"^t[a-z]*[0-9][0-9a-z]*\Z")
_HC_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/(t[a-z]*[0-9][0-9a-z]*)\Z")
_HC_PLACE_RE = re.compile(r"^ws[0-9a-f]{8}\Z")
_HERDR_PANE_RE = re.compile(r"^[A-Za-z0-9]+:[A-Za-z0-9]+\Z")
_HERDR_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9]+:[A-Za-z0-9]+\Z")
_VALID_STATUSES = frozenset({"idle", "working", "done", "blocked"})
_VALID_SOURCES = frozenset({"visible", "recent", "recent-unwrapped", "detection"})

_HC_COOLDOWN_SECONDS = 60.0
_hc_cooldown_lock = threading.Lock()
_hc_cooldown_state: tuple[str, float] | None = None


def _hc_env_fingerprint() -> str:
    return f"{shutil.which('hc') or ''}|{os.environ.get('ORCBOARD_FAKE_HC_STATE', '')}"


def _reset_hc_cooldown() -> None:
    """清除 hc 退避冷却状态（供测试隔离调用）。"""
    global _hc_cooldown_state
    with _hc_cooldown_lock:
        _hc_cooldown_state = None
    _hc.forget_caches()


def _clear_hc_cooldown() -> None:
    global _hc_cooldown_state
    with _hc_cooldown_lock:
        _hc_cooldown_state = None


def _record_hc_failure(exc: TerminalError) -> None:
    global _hc_cooldown_state
    if exc.remote is None and exc.kind in ("not_running", "missing", "error"):
        fp = _hc_env_fingerprint()
        with _hc_cooldown_lock:
            _hc_cooldown_state = (fp, time.monotonic() + _HC_COOLDOWN_SECONDS)


def _hc_in_cooldown() -> bool:
    fp = _hc_env_fingerprint()
    with _hc_cooldown_lock:
        state = _hc_cooldown_state
    if state is None or state[0] != fp:
        return False
    return time.monotonic() < state[1]


def _has_hc_env() -> bool:
    return bool(os.environ.get("HC_TERMINAL_ID"))


def _is_hc_target(target: str) -> bool:
    if not isinstance(target, str) or not target:
        return False
    return bool(_HC_TID_RE.match(target) or _HC_REMOTE_RE.match(target))


def _is_herdr_target(target: str) -> bool:
    if not isinstance(target, str) or not target:
        return False
    return bool(_HERDR_PANE_RE.match(target) or _HERDR_REMOTE_RE.match(target))


def _place_shape(place: str) -> str:
    return "hc" if _HC_PLACE_RE.match(place) else "herdr"


def _workspace_label_for(place: str, ws_list: Sequence[Mapping[str, object]]) -> str | None:
    for ws in ws_list:
        if isinstance(ws, Mapping) and ws.get("workspace_id") == place:
            label = ws.get("label")
            if isinstance(label, str) and label.strip():
                return label.strip()
    if _HC_PLACE_RE.match(place):
        orc_project = os.environ.get("ORC_PROJECT", "").strip()
        if orc_project:
            return orc_project
    return None


def matching_places(
    place: str,
    *,
    snap: dict | None = None,
    workspaces: Sequence[Mapping[str, object]] | None = None,
) -> set[str]:
    """返回与 `place` 归属同一工作边界的 `workspace_id` 集合。

    同形态（同为 `w...` 或同为 `ws<8hex>`）只认精确相同的 `workspace_id`；
    跨世界（`w...` 与 `ws<8hex>` 之间）按非空项目名做对齐。
    """
    if not place:
        return set()
    if workspaces is not None:
        ws_list = list(workspaces)
    elif snap is not None:
        ws_list = list(snap.get("workspaces") or ())
    else:
        ws_list = list((snapshot() or {}).get("workspaces") or ())

    matched = {place}
    target_shape = _place_shape(place)
    target_label = _workspace_label_for(place, ws_list)
    if not target_label:
        return matched

    for ws in ws_list:
        if not isinstance(ws, Mapping):
            continue
        ws_id = ws.get("workspace_id")
        label = ws.get("label")
        if not isinstance(ws_id, str) or not ws_id or not isinstance(label, str):
            continue
        if _place_shape(ws_id) != target_shape and label.strip() == target_label:
            matched.add(ws_id)
    return matched


from . import _hc, _herdr  # noqa: E402


def current_ref() -> TermRef | None:
    """读取当前终端编号（仅读环境变量，不启动外部程序）。"""
    return _hc.current_ref() or _herdr.current_ref()


def current_place() -> str | None:
    """读取当前所在工作区标识；`HC_TERMINAL_ID` 优先于 `HERDR_*`。"""
    if _hc.current_ref() is not None:
        return _hc.current_place()
    return _herdr.current_place()


def current() -> TermInfo | None:
    """返回调用者所在的终端信息，不在终端内时返回 None。"""
    ref = current_ref()
    if ref is None:
        return None
    return get(ref)


def _terms_from_snapshot(
    snap: dict,
    *,
    project: str | None = None,
    matched_places: set[str] | None = None,
) -> list[TermInfo]:
    agents_by_pane = {
        a["pane_id"]: a
        for a in snap.get("agents") or ()
        if isinstance(a, dict) and a.get("pane_id")
    }
    tabs_by_id = {
        t["tab_id"]: t
        for t in snap.get("tabs") or ()
        if isinstance(t, dict) and t.get("tab_id")
    }
    ws_by_id = {
        w["workspace_id"]: w
        for w in snap.get("workspaces") or ()
        if isinstance(w, dict) and w.get("workspace_id")
    }

    terms: list[TermInfo] = []
    for pane in snap.get("panes") or ():
        if not isinstance(pane, dict):
            continue
        ref = pane.get("pane_id")
        if not isinstance(ref, str) or not ref:
            continue
        ws_id = pane.get("workspace_id")
        if matched_places is not None and ws_id not in matched_places:
            continue

        tab_id = str(pane.get("tab_id") or "")
        tab = tabs_by_id.get(tab_id) or {}
        ws = ws_by_id.get(ws_id) or {}
        raw_project = ws.get("label")
        project_label = raw_project if isinstance(raw_project, str) else None
        if project is not None and project_label != project:
            continue

        agent = agents_by_pane.get(ref)
        src = agent if agent is not None else pane
        name = (agent.get("name") or "") if agent is not None else (tab.get("label") or "")
        kind = agent["agent"] if agent is not None else None
        raw_status = src.get("agent_status")
        status = raw_status if raw_status in _VALID_STATUSES else "unknown"
        session_id = _herdr._extract_session_id(src) if agent is not None else None
        raw_seq = src.get("completion_seq")
        completion_seq = (
            raw_seq
            if (agent is not None and isinstance(raw_seq, int) and not isinstance(raw_seq, bool))
            else None
        )
        pane_cwd = src.get("cwd") or pane.get("cwd") or None
        cwd = src.get("foreground_cwd") or pane_cwd
        focused = src.get("focused") is True
        title = src.get("terminal_title_stripped") or ""
        group_name = str(tab.get("label") or "")
        raw_gsize = tab.get("pane_count")
        group_size = (
            raw_gsize
            if (isinstance(raw_gsize, int) and not isinstance(raw_gsize, bool))
            else 0
        )

        terms.append(
            TermInfo(
                ref=ref,
                name=str(name),
                project=project_label,
                cwd=cwd,
                pane_cwd=pane_cwd,
                status=status,
                kind=kind,
                session_id=session_id,
                completion_seq=completion_seq,
                focused=focused,
                title=str(title),
                machine=None,
                group=tab_id,
                group_name=group_name,
                group_size=group_size,
            )
        )
    return terms


def list_terms(*, project: str | None = None, here: bool = False) -> list[TermInfo]:
    """列出终端信息，可按项目名称或当前工作区过滤。"""
    place: str | None = None
    if here:
        place = current_place()
        if place is None:
            raise TerminalError("HC_TERMINAL_ID or HERDR_WORKSPACE_ID is not set", kind="invalid")
    snap = snapshot()
    matched = matching_places(place, snap=snap) if here and place is not None else None
    return _terms_from_snapshot(snap, project=project, matched_places=matched)


def _try_hc_get(target: str) -> tuple[TermInfo | None, TerminalError | None]:
    if shutil.which("hc") is None:
        return None, TerminalError("hc is not installed", kind="missing")
    if not _has_hc_env() and _hc_in_cooldown():
        return None, TerminalError("hc server is not running", kind="not_running")
    try:
        term = _hc.get(target)
        _clear_hc_cooldown()
        return term, None
    except TerminalError as exc:
        _record_hc_failure(exc)
        return None, exc


def get(target: str) -> TermInfo | None:
    """按终端编号或 AI 名字查找单个终端。"""
    if _is_hc_target(target):
        if shutil.which("hc") is None:
            raise TerminalError("hc is not installed", kind="missing")
        try:
            term = _hc.get(target)
            _clear_hc_cooldown()
            return term
        except TerminalError as exc:
            _record_hc_failure(exc)
            raise
    if _is_herdr_target(target):
        return _herdr.get(target)

    if _has_hc_env():
        hc_term, hc_err = _try_hc_get(target)
        if hc_term is not None:
            return hc_term
        try:
            return _herdr.get(target)
        except TerminalError as herdr_err:
            if hc_err is not None:
                raise hc_err from None
            raise herdr_err from None

    herdr_err: TerminalError | None = None
    try:
        term = _herdr.get(target)
        if term is not None:
            return term
    except TerminalError as exc:
        if exc.kind == "invalid":
            raise
        herdr_err = exc

    hc_term, hc_err = _try_hc_get(target)
    if hc_term is not None:
        return hc_term
    if herdr_err is not None:
        raise herdr_err
    if hc_err is not None and hc_err.kind not in ("not_running", "missing", "error"):
        raise hc_err
    return None


def _merge_snapshots(herdr_snap: dict, hc_snap: dict) -> dict:
    workspaces = [dict(w) for w in (herdr_snap.get("workspaces") or ()) if isinstance(w, dict)] + [
        dict(w) for w in (hc_snap.get("workspaces") or ()) if isinstance(w, dict)
    ]
    for idx, ws in enumerate(workspaces, start=1):
        ws["number"] = idx
    return {
        "focused_workspace_id": herdr_snap.get("focused_workspace_id"),
        "workspaces": workspaces,
        "tabs": list(herdr_snap.get("tabs") or ()) + list(hc_snap.get("tabs") or ()),
        "panes": list(herdr_snap.get("panes") or ()) + list(hc_snap.get("panes") or ()),
        "agents": list(herdr_snap.get("agents") or ()) + list(hc_snap.get("agents") or ()),
    }


def _snapshot_remote(machine: str, timeout: float) -> dict:
    herdr_known = False
    hc_known = False
    try:
        herdr_known = any(m.get("label") == machine for m in _herdr._known_machines())
    except TerminalError:
        pass
    if shutil.which("hc") is not None and (_has_hc_env() or not _hc_in_cooldown()):
        try:
            hc_known = any(m.get("label") == machine for m in _hc._known_machines())
            _clear_hc_cooldown()
        except TerminalError as exc:
            _record_hc_failure(exc)

    if hc_known and not herdr_known:
        return _hc.snapshot(machine=machine, timeout=timeout)
    if herdr_known and not hc_known:
        return _herdr.snapshot(machine=machine, timeout=timeout)

    if _has_hc_env():
        try:
            return _hc.snapshot(machine=machine, timeout=timeout)
        except TerminalError as hc_err:
            try:
                return _herdr.snapshot(machine=machine, timeout=timeout)
            except TerminalError:
                raise hc_err from None

    try:
        return _herdr.snapshot(machine=machine, timeout=timeout)
    except TerminalError as herdr_err:
        if shutil.which("hc") is not None and not _hc_in_cooldown():
            try:
                snap = _hc.snapshot(machine=machine, timeout=timeout)
                _clear_hc_cooldown()
                return snap
            except TerminalError as hc_err:
                _record_hc_failure(hc_err)
        raise herdr_err from None


def _is_tolerable_hc_fallback(exc: TerminalError) -> bool:
    return exc.kind in ("missing", "not_running") or (
        not _has_hc_env() and exc.kind == "error" and exc.code is None
    )


def snapshot(*, machine: str | None = None, timeout: float = 10) -> dict:
    """返回标准化后的终端快照字典（供看板过渡期使用）。"""
    if machine is not None:
        return _snapshot_remote(machine, timeout)

    herdr_snap: dict | None = None
    herdr_err: TerminalError | None = None
    try:
        herdr_snap = _herdr.snapshot(timeout=timeout)
    except TerminalError as exc:
        if exc.kind not in ("missing", "not_running"):
            raise
        herdr_err = exc

    hc_snap: dict | None = None
    hc_err: TerminalError | None = None
    if shutil.which("hc") is None:
        hc_err = TerminalError("hc is not installed", kind="missing")
    elif not _has_hc_env() and _hc_in_cooldown():
        hc_err = TerminalError("hc server is not running", kind="not_running")
    else:
        try:
            hc_snap = _hc.snapshot(timeout=timeout)
            _clear_hc_cooldown()
        except TerminalError as exc:
            _record_hc_failure(exc)
            hc_err = exc

    if herdr_snap is not None and hc_snap is not None:
        return _merge_snapshots(herdr_snap, hc_snap)
    if herdr_snap is not None:
        if hc_err is not None and not _is_tolerable_hc_fallback(hc_err):
            raise hc_err
        return herdr_snap
    if hc_snap is not None:
        return hc_snap
    if _has_hc_env() and hc_err is not None:
        raise hc_err
    assert herdr_err is not None
    raise herdr_err


def machines() -> list[dict]:
    """返回登记的远程机器列表。"""
    herdr_rows: list[dict] | None = None
    herdr_err: TerminalError | None = None
    try:
        herdr_rows = _herdr.machines()
    except TerminalError as exc:
        if exc.kind not in ("missing", "not_running"):
            raise
        herdr_err = exc

    hc_rows: list[dict] | None = None
    hc_err: TerminalError | None = None
    if shutil.which("hc") is None:
        hc_err = TerminalError("hc is not installed", kind="missing")
    elif not _has_hc_env() and _hc_in_cooldown():
        hc_err = TerminalError("hc server is not running", kind="not_running")
    else:
        try:
            hc_rows = _hc.machines()
            _clear_hc_cooldown()
        except TerminalError as exc:
            _record_hc_failure(exc)
            hc_err = exc

    if herdr_rows is not None and hc_rows is None and hc_err is not None and not _is_tolerable_hc_fallback(hc_err):
        raise hc_err

    if herdr_rows is None and hc_rows is None:
        if _has_hc_env() and hc_err is not None:
            raise hc_err
        assert herdr_err is not None
        raise herdr_err

    merged: list[dict] = []
    seen: set[str] = set()
    for row in (herdr_rows or []) + (hc_rows or []):
        label = row.get("label")
        if isinstance(label, str) and label and label not in seen:
            seen.add(label)
            merged.append(row)
    return merged


def _validate_read_args(source: str, lines: int | None, fmt: str | None) -> None:
    if source not in _VALID_SOURCES:
        raise TerminalError(f"invalid source: {source!r}", kind="invalid")
    if fmt is not None and fmt != "ansi":
        raise TerminalError(f"invalid format: {fmt!r}", kind="invalid")
    if lines is not None and (isinstance(lines, bool) or not isinstance(lines, int) or lines < 0):
        raise TerminalError(f"invalid lines: {lines!r}", kind="invalid")


def read(
    target: str,
    *,
    source: str,
    lines: int | None = None,
    fmt: str | None = None,
) -> str:
    """读取终端屏幕内容。"""
    _validate_read_args(source, lines, fmt)
    if _is_hc_target(target):
        if shutil.which("hc") is None:
            raise TerminalError("hc is not installed", kind="missing")
        try:
            out = _hc.read(target, source=source, lines=lines, fmt=fmt)
            _clear_hc_cooldown()
            return out
        except TerminalError as exc:
            _record_hc_failure(exc)
            raise
    if _is_herdr_target(target):
        return _herdr.read(target, source=source, lines=lines, fmt=fmt)

    term = get(target)
    if term is not None and _is_hc_target(term.ref):
        return _hc.read(term.ref, source=source, lines=lines, fmt=fmt)
    if term is None and _has_hc_env():
        try:
            return _herdr.read(target, source=source, lines=lines, fmt=fmt)
        except TerminalError as herdr_err:
            if shutil.which("hc") is not None:
                return _hc.read(target, source=source, lines=lines, fmt=fmt)
            raise herdr_err from None
    return _herdr.read(target, source=source, lines=lines, fmt=fmt)


def processes(target: str) -> ProcInfo:
    """读取终端的 shell 与前台进程信息。"""
    if _is_hc_target(target):
        if shutil.which("hc") is None:
            raise TerminalError("hc is not installed", kind="missing")
        try:
            info = _hc.processes(target)
            _clear_hc_cooldown()
            return info
        except TerminalError as exc:
            _record_hc_failure(exc)
            raise
    if _is_herdr_target(target):
        return _herdr.processes(target)

    term = get(target)
    if term is not None and _is_hc_target(term.ref):
        return _hc.processes(term.ref)
    if term is None and _has_hc_env() and shutil.which("hc") is not None:
        return _hc.processes(target)
    return _herdr.processes(target)


def _hc_health() -> Health:
    if shutil.which("hc") is None:
        return Health(version=None, server_ok=False, detail="missing")
    result = _hc.health()
    if result.server_ok:
        _clear_hc_cooldown()
    elif result.detail in ("not_running", "missing", "error"):
        _record_hc_failure(TerminalError(result.detail, kind=result.detail))
    return result


def _herdr_health() -> Health:
    if shutil.which("herdr") is None:
        return Health(version=None, server_ok=False, detail="missing")
    return _herdr.health()


def health() -> Health:
    """检查终端命令行与服务状态，一律不抛错。"""
    if _has_hc_env():
        hc_res = _hc_health()
        if hc_res.server_ok:
            return hc_res
        herdr_res = _herdr_health()
        if herdr_res.server_ok:
            return herdr_res
        return hc_res

    herdr_res = _herdr_health()
    if herdr_res.server_ok:
        return herdr_res
    if shutil.which("hc") is not None:
        hc_res = _hc_health()
        if hc_res.server_ok:
            return hc_res
        if herdr_res.detail == "missing" and (hc_res.version is not None or hc_res.detail != "missing"):
            return hc_res
    return herdr_res


def events(**filters: object) -> Iterator[Ended]:
    """订阅终端结束事件（本批次暂不支持）。"""
    raise TerminalError("events is not supported in this batch", kind="unsupported")


def launch(spec: LaunchSpec) -> TermInfo:
    """按 LaunchSpec 创建工作区或标签页，并按需运行预设命令或启动 AI。"""
    if isinstance(getattr(spec.place, "project", None), str) and _HC_PLACE_RE.match(spec.place.project or ""):
        raise TerminalError("hc launch is not supported in this batch", kind="unsupported")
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
    if _is_hc_target(target):
        raise TerminalError("hc start_agent is not supported in this batch", kind="unsupported")
    return _herdr.start_agent(target, name=name, kind=kind, argv=argv, timeout=timeout)


def run_line(target: str, line: str) -> None:
    """在已有本地窗格中执行一行命令，失败时不关闭窗格。"""
    if _is_hc_target(target):
        raise TerminalError("hc run_line is not supported in this batch", kind="unsupported")
    _herdr.run_line(target, line)


def send(
    target: str,
    text: str,
    *,
    confirm: bool = False,
    timeout: float = 60,
) -> None:
    """向终端 AI 发送文本，支持可选地等待其进入 working 状态。"""
    if _is_hc_target(target):
        raise TerminalError("hc send is not supported in this batch", kind="unsupported")
    _herdr.send(target, text, confirm=confirm, timeout=timeout)


def press(target: str, *keys: str) -> None:
    """在单次调用中向终端依次发送按键。"""
    if _is_hc_target(target):
        raise TerminalError("hc press is not supported in this batch", kind="unsupported")
    _herdr.press(target, *keys)


def wait_status(
    target: str,
    *,
    until: Sequence[str] = ("idle", "done", "blocked"),
    timeout: float,
) -> str | None:
    """等待本地终端 AI 达到目标状态之一，超时返回 None。"""
    if _is_hc_target(target):
        raise TerminalError("hc wait_status is not supported in this batch", kind="unsupported")
    return _herdr.wait_status(target, until=until, timeout=timeout)


def close(target: str, *, whole_group: bool = False) -> bool:
    """关闭终端窗格或其所在整组标签页，目标不存在时返回 False。"""
    if _is_hc_target(target):
        if shutil.which("hc") is None:
            raise TerminalError("hc is not installed", kind="missing")
        try:
            closed = _hc.close(target, whole_group=whole_group)
            _clear_hc_cooldown()
            return closed
        except TerminalError as exc:
            _record_hc_failure(exc)
            raise
    if _is_herdr_target(target):
        return _herdr.close(target, whole_group=whole_group)

    term = get(target)
    if term is not None and _is_hc_target(term.ref):
        return _hc.close(term.ref, whole_group=whole_group)
    return _herdr.close(target, whole_group=whole_group)


def set_alias(target: str, alias: str) -> None:
    """修改本地终端 AI 的别名。"""
    if _is_hc_target(target):
        raise TerminalError("hc set_alias is not supported in this batch", kind="unsupported")
    _herdr.set_alias(target, alias)


def focus(target: str) -> None:
    """将本地终端切到前台（hc 不支持）。"""
    if _is_hc_target(target):
        _hc.focus(target)
    if _is_herdr_target(target):
        _herdr.focus(target)
        return
    term = get(target)
    if term is not None and _is_hc_target(term.ref):
        _hc.focus(term.ref)
    _herdr.focus(target)


def place_name(place: str) -> str | None:
    """按工作区编号查询其名称，不存在时返回 None。"""
    if isinstance(place, str) and _HC_PLACE_RE.match(place):
        if shutil.which("hc") is None:
            raise TerminalError("hc is not installed", kind="missing")
        try:
            name = _hc.place_name(place)
            _clear_hc_cooldown()
            return name
        except TerminalError as exc:
            _record_hc_failure(exc)
            raise
    return _herdr.place_name(place)


def rename_place(place: str, label: str) -> None:
    """修改本地工作区的名称。"""
    if isinstance(place, str) and _HC_PLACE_RE.match(place):
        raise TerminalError("hc rename_place is not supported in this batch", kind="unsupported")
    _herdr.rename_place(place, label)
