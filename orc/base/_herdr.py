"""终端口子的 herdr 后端实现：只有 orc/base/terminal.py 引入本模块。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import contextlib
import json
import math
import os
import re
import shlex
import threading
import time

from common.remote_ids import REMOTE_PANE_ID, is_remote
import readonly

from . import terminal

_PANE_ID = re.compile(r"^[A-Za-z0-9]+:[A-Za-z0-9]+\Z")
_AGENT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")

_VALID_STATUSES = frozenset({"idle", "working", "done", "blocked"})
_WAIT_STATUSES = frozenset({"idle", "working", "blocked", "done", "unknown"})
_VALID_SOURCES = frozenset({"visible", "recent", "recent-unwrapped", "detection"})

REMOTE_READ_TIMEOUT = 8
_PROMPT_TIMEOUT = 20
MACHINES_TTL = 60

WORDS = {
    "agent_blocked": "它在等按键（权限确认或选项），去 pane 里按",
    "agent_not_found": "这个 pane 里已经没有 agent 了",
}

_machines_cache: tuple[float, list[dict]] | None = None
_machines_lock = threading.Lock()


def _parse_herdr_error(stderr: str, returncode: int) -> tuple[str, str | None]:
    text = (stderr or "").strip()
    try:
        payload = json.loads(text)
        err = payload["error"]
        if not isinstance(err, dict):
            raise TypeError("error is not a dict")
        raw_code = err.get("code")
        code = raw_code if isinstance(raw_code, str) and raw_code else None
        raw_msg = err.get("message")
        msg = WORDS.get(code) or (raw_msg if isinstance(raw_msg, str) and raw_msg else None) or code or text
        return msg, code
    except (ValueError, KeyError, TypeError, AttributeError):
        return text or f"herdr exited {returncode}", None


def _classify_error_kind(code: str | None, machine: str | None) -> str:
    if machine:
        return "error"
    if code == "server_not_running":
        return "not_running"
    if code and code.endswith("_not_found"):
        return "gone"
    return "error"


def _run(*args: str, timeout: float = 10, machine: str | None = None) -> str:
    """运行 `herdr <args>` 或远程 `herdr --machine <machine> <args>`，全模块唯一起外部程序处。"""
    import subprocess

    if not args:
        raise terminal.TerminalError("herdr command missing", kind="invalid")
    argv = ["herdr", "--machine", machine, *args] if machine else ["herdr", *args]
    cmd_label = " ".join(args[:2])
    try:
        readonly.check_exec(argv)
        out = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except readonly.ReadOnlyRefused as exc:
        raise terminal.TerminalError(str(exc), kind="readonly") from exc
    except FileNotFoundError as exc:
        raise terminal.TerminalError(f"herdr {cmd_label}: {exc}", kind="missing") from exc
    except OSError as exc:
        raise terminal.TerminalError(f"herdr {cmd_label}: {exc}", kind="error") from exc
    except subprocess.TimeoutExpired:
        raise terminal.TerminalError(
            f"herdr {cmd_label}: timed out after {timeout}s", kind="timeout", remote=machine
        ) from None
    if out.returncode != 0:
        msg, code = _parse_herdr_error(out.stderr, out.returncode)
        kind = _classify_error_kind(code, machine)
        raise terminal.TerminalError(msg, kind=kind, remote=machine, code=code)
    return out.stdout


def forget_machines() -> None:
    """清掉远程机器名单缓存。"""
    global _machines_cache
    with _machines_lock:
        _machines_cache = None


def _known_machines() -> list[dict]:
    global _machines_cache
    now = time.monotonic()
    with _machines_lock:
        cached = _machines_cache
    if cached is not None and now - cached[0] < MACHINES_TTL:
        return cached[1]
    listed = machines()
    with _machines_lock:
        _machines_cache = (time.monotonic(), listed)
    return listed


def _resolve_target(target: str, *, allow_remote: bool) -> tuple[str, str | None, str]:
    """解析目标为 `(kind, machine, local_id)`，kind 为 pane / agent / remote。"""
    if not isinstance(target, str) or "\n" in target or "\r" in target:
        raise terminal.TerminalError(f"invalid target: {target!r}", kind="invalid")
    if allow_remote:
        match = REMOTE_PANE_ID.match(target)
        if match:
            machine, local = match.group(1), match.group(2)
            if any(m["label"] == machine and m["enabled"] for m in _known_machines()):
                return "remote", machine, local
            raise terminal.TerminalError(
                f"unknown or disabled remote machine: {machine!r}", kind="invalid"
            )
    if _PANE_ID.match(target):
        return "pane", None, target
    if _AGENT_NAME.match(target):
        return "agent", None, target
    raise terminal.TerminalError(f"invalid target: {target!r}", kind="invalid")


def current_ref() -> terminal.TermRef | None:
    return os.environ.get("HERDR_PANE_ID") or None


def current_place() -> str | None:
    return os.environ.get("HERDR_WORKSPACE_ID") or None


def current() -> terminal.TermInfo | None:
    ref = current_ref()
    if ref is None:
        return None
    return get(ref)


def normalize_agents(snap: dict) -> dict:
    """补全缺失 `agent` 字段的条目，丢弃无法确定种类的条目（#454）。"""
    kept = []
    for entry in snap.get("agents") or []:
        if not isinstance(entry, dict):
            continue
        session = entry.get("agent_session")
        kind = entry.get("agent") or (session.get("agent") if isinstance(session, dict) else None)
        if not (kind and entry.get("pane_id") and entry.get("workspace_id")):
            continue
        kept.append({
            **entry,
            "agent": kind,
            "agent_status": entry.get("agent_status") or "unknown",
            "name": entry.get("name") or "",
        })
    return {**snap, "agents": kept}


def snapshot(*, machine: str | None = None, timeout: float = 10) -> dict:
    raw = _run("api", "snapshot", timeout=timeout, machine=machine)
    try:
        payload = json.loads(raw)
        snap = payload["result"]["snapshot"]
        if not isinstance(snap, dict):
            raise TypeError("snapshot is not a dict")
    except (ValueError, KeyError, TypeError) as exc:
        raise terminal.TerminalError(
            f"herdr api snapshot: {exc}", kind="error", remote=machine
        ) from exc
    return normalize_agents(snap)


def machines() -> list[dict]:
    raw = _run("machine", "list", "--json")
    try:
        listed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise terminal.TerminalError(f"herdr machine list: {exc}", kind="error") from exc
    if listed is not None and not isinstance(listed, list):
        raise terminal.TerminalError("herdr machine list: expected JSON array", kind="error")
    return [
        {"label": m.get("label"), "target": m.get("target"), "enabled": bool(m.get("enabled"))}
        for m in listed or []
        if isinstance(m, dict) and m.get("label")
    ]


def _extract_session_id(entry: dict) -> str | None:
    session = entry.get("agent_session")
    if not isinstance(session, dict):
        return None
    if str(session.get("kind") or "").strip().lower() != "id":
        return None
    raw_value = session.get("value")
    if not isinstance(raw_value, str):
        return None
    value = raw_value.strip()
    return value or None


def _int_or_none(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def list_terms(*, project: str | None = None, here: bool = False) -> list[terminal.TermInfo]:
    place: str | None = None
    if here:
        place = current_place()
        if place is None:
            raise terminal.TerminalError(
                "HERDR_WORKSPACE_ID is not set", kind="invalid"
            )

    snap = snapshot()
    agents_by_pane = {
        a["pane_id"]: a
        for a in snap.get("agents") or []
        if isinstance(a, dict) and a.get("pane_id")
    }
    tabs_by_id = {
        t["tab_id"]: t
        for t in snap.get("tabs") or []
        if isinstance(t, dict) and t.get("tab_id")
    }
    ws_by_id = {
        w["workspace_id"]: w
        for w in snap.get("workspaces") or []
        if isinstance(w, dict) and w.get("workspace_id")
    }

    terms: list[terminal.TermInfo] = []
    for pane in snap.get("panes") or []:
        if not isinstance(pane, dict):
            continue
        ref = pane.get("pane_id")
        if not isinstance(ref, str) or not ref:
            continue
        ws_id = pane.get("workspace_id")
        if here and ws_id != place:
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
        session_id = _extract_session_id(src) if agent is not None else None
        completion_seq = _int_or_none(src.get("completion_seq")) if agent is not None else None
        pane_cwd = src.get("cwd") or pane.get("cwd") or None
        cwd = src.get("foreground_cwd") or pane_cwd
        focused = src.get("focused") is True
        title = src.get("terminal_title_stripped") or ""
        group_name = str(tab.get("label") or "")
        group_size = _int_or_none(tab.get("pane_count")) or 0

        terms.append(
            terminal.TermInfo(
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


def get(target: str) -> terminal.TermInfo | None:
    kind, _, local = _resolve_target(target, allow_remote=False)
    if kind == "pane":
        for term in list_terms():
            if term.ref == local:
                return term
        return None
    matches = [term for term in list_terms() if term.kind is not None and term.name == local]
    if len(matches) > 1:
        raise terminal.TerminalError(f"multiple agents named {local!r}", kind="invalid")
    return matches[0] if matches else None


def read(
    target: str,
    *,
    source: str,
    lines: int | None = None,
    fmt: str | None = None,
) -> str:
    if source not in _VALID_SOURCES:
        raise terminal.TerminalError(f"invalid source: {source!r}", kind="invalid")
    if fmt is not None and fmt != "ansi":
        raise terminal.TerminalError(f"invalid format: {fmt!r}", kind="invalid")
    if lines is not None and (_int_or_none(lines) is None or lines < 0):
        raise terminal.TerminalError(f"invalid lines: {lines!r}", kind="invalid")

    kind, machine, local = _resolve_target(target, allow_remote=True)
    sub = "agent" if kind == "agent" else "pane"
    args = [sub, "read", local, "--source", source]
    if lines is not None:
        args.extend(["--lines", str(lines)])
    if fmt == "ansi":
        args.extend(["--format", "ansi"])
    if machine:
        return _run(*args, timeout=REMOTE_READ_TIMEOUT, machine=machine)
    return _run(*args)


def processes(target: str) -> terminal.ProcInfo:
    kind, machine, local = _resolve_target(target, allow_remote=True)
    if kind == "agent":
        term = get(local)
        if term is None:
            raise terminal.TerminalError(
                WORDS["agent_not_found"],
                kind="gone",
                code="agent_not_found",
            )
        local = term.ref

    raw = _run("pane", "process-info", "--pane", local, machine=machine)
    try:
        payload = json.loads(raw)
        info = payload["result"]["process_info"]
        if not isinstance(info, dict):
            raise TypeError("process_info is not a dict")
    except (ValueError, KeyError, TypeError) as exc:
        raise terminal.TerminalError(
            f"herdr pane process-info: {exc}", kind="error", remote=machine
        ) from exc

    shell_pid = _int_or_none(info.get("shell_pid"))
    foreground: list[terminal.Proc] = []
    for item in info.get("foreground_processes") or ():
        if not isinstance(item, dict):
            continue
        pid = _int_or_none(item.get("pid"))
        if pid is None:
            continue
        raw_argv = item.get("argv")
        argv = tuple(str(a) for a in raw_argv) if isinstance(raw_argv, (list, tuple)) else ()
        raw_cwd = item.get("cwd")
        foreground.append(
            terminal.Proc(
                pid=pid,
                name=str(item.get("name") or ""),
                argv=argv,
                cwd=raw_cwd if isinstance(raw_cwd, str) else None,
            )
        )
    return terminal.ProcInfo(shell_pid=shell_pid, foreground=tuple(foreground))


def health() -> terminal.Health:
    version: str | None = None
    try:
        out = _run("--version")
    except terminal.TerminalError as exc:
        return terminal.Health(version=None, server_ok=False, detail=exc.kind)

    match = _VERSION_RE.search(out or "")
    if match:
        version = match.group(1)

    try:
        _run("status")
    except terminal.TerminalError as exc:
        return terminal.Health(version=version, server_ok=False, detail=exc.kind)

    return terminal.Health(version=version, server_ok=True, detail="")


def _validate_name(name: str, what: str = "name") -> str:
    """校验 AI 或终端名字是否符合 `^[a-z][a-z0-9_-]{0,31}\\Z`。"""
    if not isinstance(name, str) or not _AGENT_NAME.match(name):
        raise terminal.TerminalError(f"invalid {what}: {name!r}", kind="invalid")
    return name


def _validate_kind(kind: str) -> str:
    """校验 AI 种类名非空且不含空白。"""
    if not isinstance(kind, str) or not kind.strip() or any(c.isspace() for c in kind):
        raise terminal.TerminalError(f"invalid kind: {kind!r}", kind="invalid")
    return kind


def _validate_argv(argv: Sequence[str], *, allow_empty: bool) -> list[str]:
    """校验命令行参数列表为字符串序列（拒绝裸字符串）。"""
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise terminal.TerminalError("argv must be a sequence of strings", kind="invalid")
    argv_list = list(argv)
    if not all(isinstance(arg, str) for arg in argv_list):
        raise terminal.TerminalError("argv entries must be strings", kind="invalid")
    if not allow_empty and not argv_list:
        raise terminal.TerminalError("argv cannot be empty when kind is None", kind="invalid")
    return argv_list


def _validate_timeout(timeout: float) -> float:
    """校验超时秒数为有限的非负数。"""
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        raise terminal.TerminalError(f"invalid timeout: {timeout!r}", kind="invalid")
    return float(timeout)


def _validate_place(value: str, what: str = "place") -> str:
    """校验工作区标识或项目名（非空、单行、只认本机）。"""
    if (
        not isinstance(value, str)
        or not value.strip()
        or "\n" in value
        or "\r" in value
        or is_remote(value)
    ):
        raise terminal.TerminalError(f"invalid {what}: {value!r}", kind="invalid")
    return value


def _resolve_pane_id(target: str) -> str:
    """将本机窗格编号或 AI 名字解析为窗格编号。"""
    kind, _, local = _resolve_target(target, allow_remote=False)
    if kind == "pane":
        return local
    term = get(local)
    if term is None:
        raise terminal.TerminalError(
            WORDS["agent_not_found"], kind="gone", code="agent_not_found"
        )
    return term.ref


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
    exc: terminal.TerminalError,
    secrets: Sequence[str],
    placeholder: str,
) -> terminal.TerminalError:
    """将报错文本中的敏感内容替换为占位符，保留 kind、remote 与 code。"""
    msg = str(exc)
    # 跳过空串并按长度从长到短替换，避免短值把长值切碎导致残留。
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
    return terminal.TerminalError(msg, kind=exc.kind, remote=exc.remote, code=exc.code)


def _validate_launch_spec(spec: terminal.LaunchSpec) -> None:
    """在启动任何外部程序前校验 LaunchSpec 的全部字段。"""
    if not isinstance(spec, terminal.LaunchSpec):
        raise terminal.TerminalError("spec must be a LaunchSpec", kind="invalid")
    _validate_name(spec.name)
    if not isinstance(spec.place, terminal.Place):
        raise terminal.TerminalError("invalid place", kind="invalid")
    if spec.place.project is not None:
        _validate_place(spec.place.project, what="project")
    if not spec.cwd or not str(spec.cwd):
        raise terminal.TerminalError("cwd cannot be empty", kind="invalid")
    if spec.title is not None:
        if not isinstance(spec.title, str) or "\n" in spec.title or "\r" in spec.title:
            raise terminal.TerminalError(f"invalid title: {spec.title!r}", kind="invalid")
    if spec.prelude is not None:
        if not isinstance(spec.prelude, str) or not spec.prelude.strip():
            raise terminal.TerminalError("prelude cannot be empty", kind="invalid")
    if spec.kind is not None:
        _validate_kind(spec.kind)
    if spec.argv is not None:
        _validate_argv(spec.argv, allow_empty=spec.kind is not None)
    if not isinstance(spec.env, Mapping):
        raise terminal.TerminalError("env must be a mapping", kind="invalid")
    for key, value in spec.env.items():
        if not isinstance(key, str) or not _ENV_KEY.match(key):
            raise terminal.TerminalError(f"invalid env key: {key!r}", kind="invalid")
        if not isinstance(value, str):
            raise terminal.TerminalError(f"invalid env value for {key}", kind="invalid")
    _validate_timeout(spec.start_timeout)


def _list_workspaces() -> list[dict]:
    """查询本机 herdr 工作区列表。"""
    raw = _run("workspace", "list")
    try:
        payload = json.loads(raw)
        result = payload.get("result") if isinstance(payload, dict) else None
        spaces = result.get("workspaces") if isinstance(result, dict) else None
        if spaces is None and isinstance(payload, dict):
            spaces = payload.get("workspaces")
        if not isinstance(spaces, list):
            raise TypeError("workspaces is not a list")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise terminal.TerminalError(f"herdr workspace list: {exc}", kind="error") from exc
    return [w for w in spaces if isinstance(w, dict)]


def _find_place(place: terminal.Place) -> tuple[str | None, str | None]:
    """返回 `(workspace_id, label)`；找不到且 `place.create` 为真时返回 `(None, place.project)`。"""
    if place.project is None:
        place_id = current_place()
        if place_id is None:
            raise terminal.TerminalError("HERDR_WORKSPACE_ID is not set", kind="invalid")
        spaces = _list_workspaces()
        ws = next((w for w in spaces if w.get("workspace_id") == place_id), None)
        if ws is None:
            raise terminal.TerminalError(f"unknown place: {place_id!r}", kind="invalid")
        label = ws.get("label")
        return place_id, label if isinstance(label, str) else None

    spaces = _list_workspaces()
    ws = next((w for w in spaces if w.get("workspace_id") == place.project), None)
    if ws is None:
        ws = next((w for w in spaces if w.get("label") == place.project), None)
    if ws is None:
        if place.create:
            return None, place.project
        raise terminal.TerminalError(f"unknown place: {place.project!r}", kind="invalid")
    ws_id = ws.get("workspace_id")
    label = ws.get("label")
    return (ws_id if isinstance(ws_id, str) else None), (label if isinstance(label, str) else None)


def launch(spec: terminal.LaunchSpec) -> terminal.TermInfo:
    """按 LaunchSpec 开窗格或建工作区，并在失败时收走半截窗口且遮罩环境值。"""
    _validate_launch_spec(spec)
    env_secrets = list(spec.env.values())
    try:
        return _launch_validated(spec)
    except terminal.TerminalError as exc:
        raise _redact_error(exc, env_secrets, "<env>") from None


def _rollback_launched(pane_id: str, tab_id: str | None) -> None:
    """收走第 4 步开出的新窗口；若读取快照也失败，改用已知标签页或窗格编号直接关闭。"""
    try:
        close(pane_id, whole_group=True)
        return
    except terminal.TerminalError:
        pass
    if tab_id:
        with contextlib.suppress(terminal.TerminalError):
            _run("tab", "close", tab_id)
            return
    with contextlib.suppress(terminal.TerminalError):
        _run("pane", "close", pane_id)


def _launch_validated(spec: terminal.LaunchSpec) -> terminal.TermInfo:
    ws_id, ws_label = _find_place(spec.place)
    if ws_id is not None and ws_label is not None:
        if any(term.name == spec.name for term in list_terms(project=ws_label)):
            raise terminal.TerminalError(
                f"term {spec.name!r} already exists in {ws_label!r}",
                kind="invalid",
            )

    env_args: list[str] = []
    for key, value in spec.env.items():
        env_args.extend(["--env", f"{key}={value}"])

    if ws_id is None:
        assert spec.place.project is not None
        args = [
            "workspace",
            "create",
            "--cwd",
            str(spec.cwd),
            "--label",
            spec.place.project,
        ]
    else:
        tab_label = spec.title or spec.name
        args = [
            "tab",
            "create",
            "--workspace",
            ws_id,
            "--cwd",
            str(spec.cwd),
            "--label",
            tab_label,
        ]
    if not spec.focus:
        args.append("--no-focus")
    args.extend(env_args)

    raw = _run(*args)
    try:
        payload = json.loads(raw)
        result_obj = payload["result"]
        root_pane = result_obj["root_pane"]
        pane_id = root_pane["pane_id"]
        if not isinstance(pane_id, str) or not pane_id:
            raise TypeError("missing root_pane.pane_id")
        tab_obj = result_obj.get("tab")
        raw_tab = tab_obj.get("tab_id") if isinstance(tab_obj, dict) else None
        if not isinstance(raw_tab, str) or not raw_tab:
            raw_tab = root_pane.get("tab_id")
        tab_id = raw_tab if isinstance(raw_tab, str) and raw_tab else None
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise terminal.TerminalError(
            f"herdr {args[0]} {args[1]}: {exc}", kind="error"
        ) from exc

    try:
        if spec.prelude is not None:
            run_line(pane_id, spec.prelude)
        if spec.argv is None:
            pass
        elif spec.kind is not None:
            start_agent(
                pane_id,
                name=spec.name,
                kind=spec.kind,
                argv=spec.argv,
                timeout=spec.start_timeout,
            )
        else:
            run_line(pane_id, shlex.join(spec.argv))
        info = get(pane_id)
        if info is None:
            raise terminal.TerminalError(
                f"launched pane {pane_id} disappeared", kind="gone"
            )
        return info
    except Exception:
        _rollback_launched(pane_id, tab_id)
        raise


def start_agent(
    target: str,
    *,
    name: str,
    kind: str,
    argv: Sequence[str] = (),
    timeout: float = 30,
) -> terminal.TermInfo:
    """在已有本机窗格里起 AI；失败时保留窗格不关。"""
    _validate_name(name)
    _validate_kind(kind)
    argv_list = _validate_argv(argv, allow_empty=True)
    timeout_s = _validate_timeout(timeout)
    pane_id = _resolve_pane_id(target)

    args = [
        "agent",
        "start",
        name,
        "--pane",
        pane_id,
        "--kind",
        kind,
        "--timeout",
        str(round(timeout_s * 1000)),
    ]
    if argv_list:
        args.append("--")
        args.extend(argv_list)

    _run(*args, timeout=timeout_s + 10)
    info = get(name)
    if info is None:
        raise terminal.TerminalError(
            WORDS["agent_not_found"], kind="gone", code="agent_not_found"
        )
    return info


def run_line(target: str, line: str) -> None:
    """在已有本机窗格里跑一行命令；失败时保留窗格不关。"""
    if not isinstance(line, str) or not line.strip():
        raise terminal.TerminalError("line cannot be empty", kind="invalid")
    pane_id = _resolve_pane_id(target)
    _run("pane", "run", pane_id, line)


def send(
    target: str,
    text: str,
    *,
    confirm: bool = False,
    timeout: float = 60,
) -> None:
    """向终端 AI 发话（去掉首尾空白），并按需确认进入 working 状态。"""
    if not isinstance(text, str):
        raise terminal.TerminalError("text must be a string", kind="invalid")
    clean_text = text.strip()
    if not clean_text:
        raise terminal.TerminalError("text cannot be empty", kind="invalid")
    timeout_s = _validate_timeout(timeout)
    _, machine, local = _resolve_target(target, allow_remote=not confirm)

    try:
        _run("agent", "prompt", local, clean_text, timeout=_PROMPT_TIMEOUT, machine=machine)
        if confirm:
            status = wait_status(local, until=("working",), timeout=timeout_s)
            if status is None:
                raise terminal.TerminalError(
                    "timed out waiting for agent working",
                    kind="timeout",
                    code="timeout",
                )
    except terminal.TerminalError as exc:
        raise _redact_error(exc, (clean_text,), "<text>") from None


def press(target: str, *keys: str) -> None:
    """在单次调用里按次序向终端送出一组按键。"""
    if not keys:
        raise terminal.TerminalError("at least one key is required", kind="invalid")
    for key in keys:
        if not isinstance(key, str) or not key or any(ch.isspace() for ch in key):
            raise terminal.TerminalError(f"invalid key: {key!r}", kind="invalid")
    _, machine, local = _resolve_target(target, allow_remote=True)
    if machine:
        _run("agent", "send-keys", local, *keys, timeout=_PROMPT_TIMEOUT, machine=machine)
    else:
        _run("agent", "send-keys", local, *keys)


def wait_status(
    target: str,
    *,
    until: Sequence[str] = ("idle", "done", "blocked"),
    timeout: float,
) -> str | None:
    """等待本机终端 AI 达到目标状态之一，超时返回 None。"""
    if isinstance(until, (str, bytes)) or not isinstance(until, Sequence) or not until:
        raise terminal.TerminalError(f"invalid until: {until!r}", kind="invalid")
    statuses = list(until)
    for status in statuses:
        if not isinstance(status, str) or status not in _WAIT_STATUSES:
            raise terminal.TerminalError(
                f"invalid status in until: {status!r}", kind="invalid"
            )
    timeout_s = _validate_timeout(timeout)
    _, _, local = _resolve_target(target, allow_remote=False)

    args = ["agent", "wait", local]
    for status in statuses:
        args.extend(["--until", status])
    args.extend(["--timeout", str(round(timeout_s * 1000))])

    try:
        raw = _run(*args, timeout=timeout_s + 10)
    except terminal.TerminalError as exc:
        if exc.code == "timeout":
            return None
        raise

    try:
        payload = json.loads(raw)
        status = payload["result"]["agent"]["agent_status"]
    except (ValueError, KeyError, TypeError, AttributeError):
        status = None
    if isinstance(status, str) and status in _WAIT_STATUSES:
        return status

    term = get(local)
    if term is None:
        raise terminal.TerminalError(
            WORDS["agent_not_found"], kind="gone", code="agent_not_found"
        )
    return term.status


def close(target: str, *, whole_group: bool = False) -> bool:
    """关闭本机终端窗格或其所在整个标签页，找不到时返回 False。"""
    info = get(target)
    if info is None:
        return False
    if whole_group or (info.group_size == 1 and info.group):
        _run("tab", "close", info.group)
    else:
        _run("pane", "close", info.ref)
    return True


def set_alias(target: str, alias: str) -> None:
    """修改本机终端 AI 的别名。"""
    _validate_name(alias, what="alias")
    _, _, local = _resolve_target(target, allow_remote=False)
    _run("agent", "rename", local, alias)


def focus(target: str) -> None:
    """将本机终端切到前台。"""
    _, _, local = _resolve_target(target, allow_remote=False)
    _run("agent", "focus", local)


def place_name(place: str) -> str | None:
    """按工作区编号读取其名称（走只读也放行的 api snapshot），找不到返回 None。"""
    _validate_place(place)
    snap = snapshot()
    for ws in snap.get("workspaces") or ():
        if isinstance(ws, dict) and ws.get("workspace_id") == place:
            label = ws.get("label")
            return label if isinstance(label, str) else None
    return None


def rename_place(place: str, label: str) -> None:
    """修改本机工作区的名称。"""
    _validate_place(place)
    if not isinstance(label, str) or not label.strip():
        raise terminal.TerminalError("label cannot be empty", kind="invalid")
    _run("workspace", "rename", place, label)
