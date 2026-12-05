"""底座的终端口子：上层操作终端的唯一公开入口。"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field

TermRef = str

_TYPED_NOTHING_KINDS = frozenset({"missing", "not_running", "invalid"})
_AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_WAIT_STATUSES_ALL = frozenset({"idle", "working", "blocked", "done", "unknown"})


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


def _has_herdr_env() -> bool:
    return bool(os.environ.get("HERDR_PANE_ID") or os.environ.get("HERDR_WORKSPACE_ID"))


def _prefer_hc() -> bool:
    """无显式目标时判断当前是否优先走 hc；无 hc 一律保 `_herdr`。"""
    if _has_hc_env():
        return shutil.which("hc") is not None
    if _has_herdr_env():
        return False
    if shutil.which("hc") is None or _hc_in_cooldown():
        return False
    if _herdr_health().server_ok:
        return False
    return _hc_health().server_ok


def _hc_call(fn, *args, **kwargs):
    if shutil.which("hc") is None:
        raise TerminalError("hc is not installed", kind="missing")
    try:
        res = fn(*args, **kwargs)
        _clear_hc_cooldown()
        return res
    except TerminalError as exc:
        _record_hc_failure(exc)
        raise


def backend(target_or_place: str | Place | None = None) -> str:
    """判断给定目标或工作区所属的活跃终端口子后端（`"hc"` 或 `"herdr"`）。"""
    if isinstance(target_or_place, Place):
        return _place_backend(target_or_place, strict=False)
    if isinstance(target_or_place, str) and target_or_place:
        if _is_hc_target(target_or_place) or _HC_PLACE_RE.match(target_or_place):
            return "hc"
        if _is_herdr_target(target_or_place):
            return "herdr"
        try:
            term = get(target_or_place)
        except TerminalError:
            term = None
        if term is not None:
            return "hc" if _is_hc_target(term.ref) else "herdr"
        return _place_backend(Place(project=target_or_place), strict=False)
    return "hc" if _prefer_hc() else "herdr"


def _validate_name(name: str, what: str = "name") -> str:
    """校验 AI 或终端名字是否符合 `^[a-z][a-z0-9_-]{0,31}\\Z`。"""
    if not isinstance(name, str) or not _AGENT_NAME_RE.match(name):
        raise TerminalError(f"invalid {what}: {name!r}", kind="invalid")
    return name


def _validate_kind(kind: str) -> str:
    """校验 AI 种类名非空且不含空白。"""
    if not isinstance(kind, str) or not kind.strip() or any(c.isspace() for c in kind):
        raise TerminalError(f"invalid kind: {kind!r}", kind="invalid")
    return kind


def _validate_argv(argv: Sequence[str], *, allow_empty: bool) -> list[str]:
    """校验命令行参数列表为字符串序列（拒绝裸字符串）。"""
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise TerminalError("argv must be a sequence of strings", kind="invalid")
    argv_list = list(argv)
    if not all(isinstance(arg, str) for arg in argv_list):
        raise TerminalError("argv entries must be strings", kind="invalid")
    if not allow_empty and not argv_list:
        raise TerminalError("argv cannot be empty when kind is None", kind="invalid")
    return argv_list


def _validate_timeout(timeout: float) -> float:
    """校验超时秒数为有限的非负数。"""
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        raise TerminalError(f"invalid timeout: {timeout!r}", kind="invalid")
    return float(timeout)


def _validate_place(value: str, what: str = "place") -> str:
    """校验工作区标识或项目名（非空、单行、只认本机）。"""
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\n" in value
        or "\r" in value
        or _is_remote_target(value)
    ):
        raise TerminalError(f"invalid {what}: {value!r}", kind="invalid")
    return value


def _is_remote_target(target: str) -> bool:
    return "/" in target


def _validate_labels(labels: object, *, allow_empty: bool = True) -> dict[str, str]:
    """校验终端标签映射：`str -> str`，键非空无空白与等号，键值均无换行或 NUL。"""
    if not isinstance(labels, Mapping):
        raise TerminalError("labels must be a mapping", kind="invalid")
    if not allow_empty and not labels:
        raise TerminalError("at least one label is required", kind="invalid")
    out: dict[str, str] = {}
    for key, value in labels.items():
        if not isinstance(key, str) or not key or any(c.isspace() for c in key) or "=" in key or "\0" in key:
            raise TerminalError(f"invalid label key: {key!r}", kind="invalid")
        if not isinstance(value, str) or "\n" in value or "\r" in value or "\0" in value:
            raise TerminalError(f"invalid label value for {key}", kind="invalid")
        out[key] = value
    return out


def _validate_launch_spec(spec: LaunchSpec) -> None:
    """在启动任何外部程序前校验 LaunchSpec 的全部字段。"""
    if not isinstance(spec, LaunchSpec):
        raise TerminalError("spec must be a LaunchSpec", kind="invalid")
    _validate_name(spec.name)
    if not isinstance(spec.place, Place):
        raise TerminalError("invalid place", kind="invalid")
    if spec.place.project is not None:
        _validate_place(spec.place.project, what="project")
    if not spec.cwd or not str(spec.cwd):
        raise TerminalError("cwd cannot be empty", kind="invalid")
    if spec.title is not None:
        if not isinstance(spec.title, str) or "\n" in spec.title or "\r" in spec.title:
            raise TerminalError(f"invalid title: {spec.title!r}", kind="invalid")
    if spec.prelude is not None:
        if not isinstance(spec.prelude, str) or not spec.prelude.strip():
            raise TerminalError("prelude cannot be empty", kind="invalid")
    if spec.kind is not None:
        _validate_kind(spec.kind)
    if spec.argv is not None:
        _validate_argv(spec.argv, allow_empty=spec.kind is not None)
    if not isinstance(spec.env, Mapping):
        raise TerminalError("env must be a mapping", kind="invalid")
    for key, value in spec.env.items():
        if not isinstance(key, str) or not _ENV_KEY_RE.match(key):
            raise TerminalError(f"invalid env key: {key!r}", kind="invalid")
        if not isinstance(value, str):
            raise TerminalError(f"invalid env value for {key}", kind="invalid")
    _validate_labels(spec.labels, allow_empty=True)
    if spec.session_id is not None:
        if (
            not isinstance(spec.session_id, str)
            or not spec.session_id.strip()
            or "\n" in spec.session_id
            or "\r" in spec.session_id
        ):
            raise TerminalError(f"invalid session_id: {spec.session_id!r}", kind="invalid")
    _validate_timeout(spec.start_timeout)


def _validate_send_text(text: str) -> str:
    if not isinstance(text, str):
        raise TerminalError("text must be a string", kind="invalid")
    clean = text.strip()
    if not clean:
        raise TerminalError("text cannot be empty", kind="invalid")
    return clean


def _validate_keys(keys: tuple[str, ...]) -> list[str]:
    if not keys:
        raise TerminalError("at least one key is required", kind="invalid")
    for key in keys:
        if not isinstance(key, str) or not key or any(ch.isspace() for ch in key):
            raise TerminalError(f"invalid key: {key!r}", kind="invalid")
    return list(keys)


def _validate_until(until: Sequence[str]) -> list[str]:
    if isinstance(until, (str, bytes)) or not isinstance(until, Sequence) or not until:
        raise TerminalError(f"invalid until: {until!r}", kind="invalid")
    statuses = list(until)
    for status in statuses:
        if not isinstance(status, str) or status not in _WAIT_STATUSES_ALL:
            raise TerminalError(f"invalid status in until: {status!r}", kind="invalid")
    return statuses


def _secret_variants(secret: str) -> tuple[str, ...]:
    """生成敏感值可能的转义表示，避免多行或带引号内容经转义后残留。"""
    variants = [secret]
    raw_repr = repr(secret)
    if len(raw_repr) >= 2:
        variants.append(raw_repr[1:-1])
    raw_json = json.dumps(secret, ensure_ascii=False)
    if len(raw_json) >= 2:
        variants.append(raw_json[1:-1])
    variants.append(shlex.quote(secret))
    return tuple(variants)


def _redact_error(
    exc: TerminalError,
    secrets: Sequence[str],
    placeholder: str,
) -> TerminalError:
    """将报错文本中的敏感内容替换为占位符，保留 kind、remote 与 code。"""
    msg = str(exc)
    tokens = sorted(
        {
            variant
            for s in secrets
            if isinstance(s, str) and s
            for variant in _secret_variants(s)
            if variant
        },
        key=len,
        reverse=True,
    )
    for token in tokens:
        msg = msg.replace(token, placeholder)
    return TerminalError(msg, kind=exc.kind, remote=exc.remote, code=exc.code)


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


def _route_target(
    target: str,
    *,
    allow_remote: bool,
    herdr_fn,
    hc_fn,
    require_hc: bool = True,
    args: tuple[object, ...] = (),
    kwargs: dict[str, object] | None = None,
):
    kw = kwargs or {}
    if not isinstance(target, str) or not target:
        raise TerminalError(f"invalid target: {target!r}", kind="invalid")
    if not allow_remote and "/" in target:
        raise TerminalError(f"remote target not supported here: {target!r}", kind="invalid")

    def _call_hc(resolved_target: str):
        if require_hc:
            return _hc_call(hc_fn, resolved_target, *args, **kw)
        return hc_fn(resolved_target, *args, **kw)

    if _is_hc_target(target):
        return _call_hc(target)
    if _is_herdr_target(target):
        return herdr_fn(target, *args, **kw)

    term = get(target)
    if term is not None:
        if _is_hc_target(term.ref):
            resolved = f"{term.machine}/{term.ref}" if term.machine else term.ref
            if not allow_remote and term.machine:
                raise TerminalError(f"remote target not supported here: {target!r}", kind="invalid")
            return _call_hc(resolved)
        return herdr_fn(target, *args, **kw)

    if _prefer_hc():
        return _call_hc(target)
    return herdr_fn(target, *args, **kw)


def _herdr_workspaces(*, strict: bool) -> list[dict]:
    if shutil.which("herdr") is None:
        return []
    try:
        if _hc._is_readonly():
            snap = _herdr.snapshot()
            return [w for w in (snap.get("workspaces") or ()) if isinstance(w, dict)]
        return _herdr._list_workspaces()
    except TerminalError as exc:
        if strict and exc.kind not in ("missing", "not_running"):
            raise
        return []


def _hc_workspaces(*, strict: bool) -> list[dict]:
    if shutil.which("hc") is None:
        return []
    if not _has_hc_env() and _hc_in_cooldown():
        return []
    try:
        snap = _hc.snapshot()
        _clear_hc_cooldown()
        return [w for w in (snap.get("workspaces") or ()) if isinstance(w, dict)]
    except TerminalError as exc:
        _record_hc_failure(exc)
        if strict and not _is_tolerable_hc_fallback(exc):
            raise
        return []


def _herdr_has_place(workspaces: Sequence[Mapping[str, object]], proj: str) -> bool:
    return any(
        ws.get("workspace_id") == proj or ws.get("label") == proj
        for ws in workspaces
        if isinstance(ws, Mapping)
    )


def _hc_has_place(workspaces: Sequence[Mapping[str, object]], proj: str) -> bool:
    return any(
        ws.get("label") == proj
        for ws in workspaces
        if isinstance(ws, Mapping)
    )


def _place_backend(place: Place, *, strict: bool = False) -> str:
    """判断工作区位置应走哪个终端口子：已有工作区按实际所在后端，新建按环境倾向。"""
    proj = place.project
    if not isinstance(proj, str) or not proj:
        return "hc" if _prefer_hc() else "herdr"
    if _HC_PLACE_RE.match(proj):
        return "hc"
    herdr_spaces = _herdr_workspaces(strict=strict)
    hc_spaces = _hc_workspaces(strict=strict)
    in_herdr = _herdr_has_place(herdr_spaces, proj)
    in_hc = _hc_has_place(hc_spaces, proj)
    if in_herdr and not in_hc:
        return "herdr"
    if in_hc and not in_herdr:
        return "hc"
    return "hc" if _prefer_hc() else "herdr"


def launch(spec: LaunchSpec) -> TermInfo:
    """按 LaunchSpec 创建工作区或标签页，并按需运行预设命令或启动 AI。"""
    _validate_launch_spec(spec)
    if _place_backend(spec.place, strict=True) == "hc":
        return _hc_call(_hc.launch, spec)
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
    _validate_name(name)
    _validate_kind(kind)
    _validate_argv(argv, allow_empty=True)
    _validate_timeout(timeout)
    return _route_target(
        target,
        allow_remote=False,
        herdr_fn=_herdr.start_agent,
        hc_fn=_hc.start_agent,
        require_hc=False,
        kwargs={"name": name, "kind": kind, "argv": argv, "timeout": timeout},
    )


def run_line(target: str, line: str) -> None:
    """在已有本地窗格中执行一行命令，失败时不关闭窗格。"""
    if not isinstance(line, str) or not line.strip():
        raise TerminalError("line cannot be empty", kind="invalid")
    _route_target(
        target,
        allow_remote=False,
        herdr_fn=_herdr.run_line,
        hc_fn=_hc.run_line,
        require_hc=False,
        args=(line,),
    )


def send(
    target: str,
    text: str,
    *,
    confirm: bool = False,
    timeout: float = 60,
) -> None:
    """向终端 AI 发送文本，支持可选地等待其进入 working 状态。"""
    _validate_send_text(text)
    _validate_timeout(timeout)
    _route_target(
        target,
        allow_remote=not confirm,
        herdr_fn=_herdr.send,
        hc_fn=_hc.send,
        args=(text,),
        kwargs={"confirm": confirm, "timeout": timeout},
    )


def press(target: str, *keys: str) -> None:
    """在单次调用中向终端依次发送按键。"""
    _validate_keys(keys)
    _route_target(
        target,
        allow_remote=True,
        herdr_fn=_herdr.press,
        hc_fn=_hc.press,
        args=keys,
    )


def wait_status(
    target: str,
    *,
    until: Sequence[str] = ("idle", "done", "blocked"),
    timeout: float,
) -> str | None:
    """等待本地终端 AI 达到目标状态之一，超时返回 None。"""
    _validate_until(until)
    _validate_timeout(timeout)
    return _route_target(
        target,
        allow_remote=False,
        herdr_fn=_herdr.wait_status,
        hc_fn=_hc.wait_status,
        kwargs={"until": until, "timeout": timeout},
    )


def close(target: str, *, whole_group: bool = False) -> bool:
    """关闭终端窗格或其所在整组标签页，目标不存在时返回 False。"""
    if _is_hc_target(target):
        return _hc_call(_hc.close, target, whole_group=whole_group)
    if _is_herdr_target(target):
        return _herdr.close(target, whole_group=whole_group)

    term = get(target)
    if term is not None and _is_hc_target(term.ref):
        return _hc_call(_hc.close, term.ref, whole_group=whole_group)
    if term is None and _prefer_hc():
        return _hc_call(_hc.close, target, whole_group=whole_group)
    return _herdr.close(target, whole_group=whole_group)


def set_labels(target: str, labels: Mapping[str, str]) -> None:
    """设置本机终端的标签（仅 hc 支持；herdr 报 unsupported）。"""
    clean_labels = _validate_labels(labels, allow_empty=False)
    _route_target(
        target,
        allow_remote=False,
        herdr_fn=_herdr.set_labels,
        hc_fn=_hc.set_labels,
        args=(clean_labels,),
    )


def set_alias(target: str, alias: str) -> None:
    """修改本地终端 AI 的别名。"""
    _validate_name(alias, what="alias")
    _route_target(
        target,
        allow_remote=False,
        herdr_fn=_herdr.set_alias,
        hc_fn=_hc.set_alias,
        require_hc=False,
        args=(alias,),
    )


def focus(target: str) -> None:
    """将本地终端切到前台（hc 不支持）。"""
    _route_target(
        target,
        allow_remote=False,
        herdr_fn=_herdr.focus,
        hc_fn=_hc.focus,
        require_hc=False,
    )


def place_name(place: str) -> str | None:
    """按工作区编号查询其名称，不存在时返回 None。"""
    if isinstance(place, str) and _HC_PLACE_RE.match(place):
        return _hc_call(_hc.place_name, place)
    try:
        return _herdr.place_name(place)
    except TerminalError as herdr_err:
        if herdr_err.kind in ("missing", "not_running") and shutil.which("hc") is not None:
            if _has_hc_env() or not _hc_in_cooldown():
                if _hc_health().server_ok:
                    return None
        raise herdr_err from None


def rename_place(place: str, label: str) -> None:
    """修改本地工作区的名称。"""
    _validate_place(place)
    if not isinstance(label, str) or not label.strip():
        raise TerminalError("label cannot be empty", kind="invalid")
    if _HC_PLACE_RE.match(place):
        _hc.rename_place(place, label)
        return
    _herdr.rename_place(place, label)
