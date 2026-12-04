"""终端口子的 herdr 后端实现：只有 orc/base/terminal.py 引入本模块。"""

from __future__ import annotations

import json
import os
import re
import threading
import time

from common.remote_ids import REMOTE_PANE_ID
import readonly

from . import terminal

_PANE_ID = re.compile(r"^[A-Za-z0-9]+:[A-Za-z0-9]+\Z")
_AGENT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")

_VALID_STATUSES = frozenset({"idle", "working", "done", "blocked"})
_VALID_SOURCES = frozenset({"visible", "recent", "recent-unwrapped", "detection"})

REMOTE_READ_TIMEOUT = 8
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
    except subprocess.TimeoutExpired as exc:
        raise terminal.TerminalError(
            f"herdr {cmd_label}: {exc}", kind="timeout", remote=machine
        ) from exc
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
