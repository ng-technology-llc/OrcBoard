"""基于 `hc` 的只读终端观测与生命周期底座（#243）。

全模块只在 `_run` 里使用子进程模块；其余逻辑只调 `_run`、处理 JSON 与数据结构。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import contextlib
import hashlib
import json
import os
import re
import shlex
import threading
import time
from pathlib import Path
from typing import Any

import readonly

from . import procs, projects, terminal

_HC_TID_RE = re.compile(r"^t[a-z]*[0-9][0-9a-z]*\Z")
_HC_REMOTE_ADDR_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)/(t[a-z]*[0-9][0-9a-z]*)\Z")
_HC_WS_RE = re.compile(r"^ws[0-9a-f]{8}\Z")
_AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")
_AGENT_REMOTE_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)/([a-z][a-z0-9_-]{0,31})\Z")
_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+)")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_VALID_STATUSES = frozenset({"idle", "working", "done", "blocked"})
_VALID_SOURCES = frozenset({"visible", "recent", "recent-unwrapped", "detection"})
_READ_DEFAULT_LINES = {
    "visible": 0,
    "recent": 200,
    "recent-unwrapped": 200,
    "detection": 200,
}
_KIND_ALIASES = {
    "claude": "claude",
    "claude-code": "claude",
    "codex": "codex",
    "gemini": "gemini",
    "gemini-cli": "gemini",
    "opencode": "opencode",
    "agy": "agy",
    "antigravity": "agy",
    "agy-swap": "agy",
}
_SHELL_NAMES = procs.SHELL_NAMES | {"dash", "-dash"}
_SEND_TIMEOUT = 20.0
_POLL_INTERVAL = 0.02
_ERROR_MESSAGES = {
    "blocked": "终端处于阻塞状态，等待确认或条件满足后重试",
    "status_mismatch": "终端状态与当前请求不匹配",
}

REMOTE_READ_TIMEOUT = 8
MACHINES_TTL = 60

_machines_lock = threading.Lock()
_machines_cache: tuple[str, float, list[dict]] | None = None
_place_lock = threading.Lock()
_place_cache: tuple[tuple[str, str, str], str] | None = None


def forget_caches() -> None:
    """清掉远端机器列表与当前工作区缓存（供测试隔离调用）。"""
    global _machines_cache, _place_cache
    with _machines_lock:
        _machines_cache = None
    with _place_lock:
        _place_cache = None


def _env_key() -> str:
    return "|".join(
        (
            os.environ.get("PATH", ""),
            os.environ.get("HC_SESSION", ""),
            os.environ.get("ORCBOARD_FAKE_HC_STATE", ""),
        )
    )


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _workspace_id_for_name(project_name: str) -> str:
    digest = hashlib.sha1(project_name.encode("utf-8")).hexdigest()[:8]
    return f"ws{digest}"


def _classify_hc_error(hc_kind: str | None, msg: str, returncode: int, remote: str | None) -> str:
    lowered = msg.lower()
    if hc_kind == "readonly":
        return "readonly"
    if hc_kind == "timeout":
        return "timeout"
    if hc_kind in ("unavailable", "server_not_running", "not_running") or returncode == 127:
        return "not_running"
    if "not running" in lowered or "connection refused" in lowered or "no server" in lowered:
        return "not_running"
    if hc_kind in ("not_found", "finished") or returncode in (3, 11):
        return "gone"
    if hc_kind in ("invalid_params", "needs_target", "invalid") or returncode in (2, 7):
        return "invalid"
    if hc_kind in ("blocked", "status_mismatch", "unreachable", "not_connected", "needs_login") or remote:
        return "error"
    return "error"


def _format_hc_error(
    hc_kind: str | None, raw_msg: str, returncode: int, remote: str | None
) -> tuple[str, str, str | None]:
    kind = _classify_hc_error(hc_kind, raw_msg, returncode, remote)
    msg = raw_msg
    zh_prefix = _ERROR_MESSAGES.get(hc_kind or "")
    if zh_prefix:
        if not msg or msg == hc_kind:
            msg = zh_prefix
        elif zh_prefix not in msg:
            msg = f"{zh_prefix}：{msg}"
    return kind, msg, hc_kind


def _parse_hc_error(stderr: str, stdout: str, returncode: int, remote: str | None) -> tuple[str, str, str | None]:
    raw = (stderr or "").strip() or (stdout or "").strip()
    hc_kind: str | None = None
    msg = raw or f"hc exited {returncode}"
    for candidate in (stderr, stdout):
        text = (candidate or "").strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                raw_kind = err.get("kind")
                raw_msg = err.get("message")
                if isinstance(raw_kind, str) and raw_kind:
                    hc_kind = raw_kind
                if isinstance(raw_msg, str) and raw_msg:
                    msg = raw_msg
                break
        except (ValueError, TypeError):
            continue
    return _format_hc_error(hc_kind, msg, returncode, remote)


def _run(
    *args: str,
    timeout: float = 10,
    input_text: str | None = None,
    remote: str | None = None,
) -> str:
    """运行 `hc <args>`；全模块唯一导入与调用进程执行库的地方。"""
    import subprocess

    if not args:
        raise terminal.TerminalError("hc command missing", kind="invalid")
    argv = ["hc", *args]
    cmd_label = args[0]
    try:
        readonly.check_exec(argv)
        out = subprocess.run(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except readonly.ReadOnlyRefused as exc:
        raise terminal.TerminalError(str(exc), kind="readonly", remote=remote) from exc
    except FileNotFoundError as exc:
        raise terminal.TerminalError(f"hc {cmd_label}: {exc}", kind="missing", remote=remote) from exc
    except OSError as exc:
        raise terminal.TerminalError(f"hc {cmd_label}: {exc}", kind="error", remote=remote) from exc
    except subprocess.TimeoutExpired:
        raise terminal.TerminalError(
            f"hc {cmd_label}: timed out after {timeout}s",
            kind="timeout",
            remote=remote,
            code="timeout",
        ) from None

    if out.returncode != 0:
        kind, msg, code = _parse_hc_error(out.stderr, out.stdout, out.returncode, remote)
        raise terminal.TerminalError(msg, kind=kind, remote=remote, code=code)
    return out.stdout


def _is_readonly() -> bool:
    return bool(getattr(readonly, "ENABLED", False)) or os.environ.get("ORCBOARD_READONLY") == "1"


def _rpc_call(method: str, params: dict | None = None, *, timeout: float = 10, machine: str | None = None) -> dict:
    if _is_readonly():
        raise terminal.TerminalError("readonly: refused hc connect", kind="readonly", remote=machine)
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    raw = _run("connect", timeout=timeout, input_text=json.dumps(payload) + "\n", remote=machine)
    lines = [line.strip() for line in (raw or "").splitlines() if line.strip()]
    if not lines:
        raise terminal.TerminalError(f"hc {method}: empty response", kind="error", remote=machine)
    try:
        resp = json.loads(lines[0])
    except (ValueError, TypeError) as exc:
        raise terminal.TerminalError(f"hc {method}: {exc}", kind="error", remote=machine) from exc
    if not isinstance(resp, dict):
        raise terminal.TerminalError(f"hc {method}: expected JSON object", kind="error", remote=machine)
    err = resp.get("error")
    if isinstance(err, dict):
        data = err.get("data") if isinstance(err.get("data"), dict) else {}
        hc_kind = data.get("kind") if isinstance(data.get("kind"), str) else None
        if hc_kind is None and err.get("code") == -32602:
            hc_kind = "invalid_params"
        raw_msg = str(err.get("message") or hc_kind or f"hc {method} failed")
        kind, msg, code = _format_hc_error(hc_kind, raw_msg, 1, machine)
        raise terminal.TerminalError(msg, kind=kind, remote=machine, code=code)
    result = resp.get("result")
    if not isinstance(result, dict):
        raise terminal.TerminalError(f"hc {method}: missing result object", kind="error", remote=machine)
    return result


def _known_machines() -> list[dict]:
    global _machines_cache
    key = _env_key()
    now = time.monotonic()
    with _machines_lock:
        cached = _machines_cache
    if cached is not None and cached[0] == key and now - cached[1] < MACHINES_TTL:
        return cached[2]
    listed = machines()
    with _machines_lock:
        _machines_cache = (key, time.monotonic(), listed)
    return listed


def _resolve_target(target: str, *, allow_remote: bool) -> tuple[str, str | None, str]:
    """解析 hc 目标：`(kind, machine, resolved)`，`kind` 为 `tid` / `remote` / `agent`。"""
    if not isinstance(target, str) or not target:
        raise terminal.TerminalError(f"invalid target: {target!r}", kind="invalid")

    if "/" in target:
        if not allow_remote:
            raise terminal.TerminalError(f"remote target not supported here: {target!r}", kind="invalid")
        m_addr = _HC_REMOTE_ADDR_RE.match(target)
        m_agent = None if m_addr else _AGENT_REMOTE_NAME_RE.match(target)
        match = m_addr or m_agent
        if not match:
            raise terminal.TerminalError(f"invalid target: {target!r}", kind="invalid")
        machine, local = match.group(1), match.group(2)
        known = _known_machines()
        if not any(m["label"] == machine and m["enabled"] for m in known):
            raise terminal.TerminalError(f"unknown or disabled remote machine: {machine!r}", kind="invalid")
        return ("remote", machine, f"{machine}/{local}")

    # 严格先认 hc 窗格地址（t1 / t1b），再认 AI 名字（orc-x1 / test）。
    if _HC_TID_RE.match(target):
        return ("tid", None, target)
    if _AGENT_NAME_RE.match(target):
        return ("agent", None, target)
    raise terminal.TerminalError(f"invalid target: {target!r}", kind="invalid")


def _normalize_kind_token(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    if not text:
        return None
    first = text.split()[0]
    base = Path(first).name
    if base.endswith(".exe"):
        base = base[:-4]
    return _KIND_ALIASES.get(text) or _KIND_ALIASES.get(base)


def _detect_kind(term: dict) -> str | None:
    labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
    fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
    status = term.get("status") if isinstance(term.get("status"), dict) else {}
    fg_argv = fg.get("argv") if isinstance(fg.get("argv"), list) else []
    argv = term.get("argv") if isinstance(term.get("argv"), list) else []

    candidates: list[object] = [
        status.get("app"),
        labels.get("orc.kind"),
        term.get("template"),
        fg.get("name"),
        fg_argv[0] if fg_argv else None,
        argv[0] if argv else None,
        term.get("agent"),
    ]
    for cand in candidates:
        kind = _normalize_kind_token(cand)
        if kind is not None:
            return kind
    return None


def _project_for_term(term: dict) -> str:
    labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
    orc_project = labels.get("orc.project")
    if isinstance(orc_project, str) and orc_project.strip():
        return orc_project.strip()
    where = labels.get("where")
    if isinstance(where, str) and where.strip():
        parts = [part for part in where.strip().split("/") if part]
        if parts:
            return parts[0]

    fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
    fg_cwd = str(fg.get("cwd") or "").strip()
    cwd = str(term.get("cwd") or "").strip()
    for raw_dir in (fg_cwd, cwd):
        if not raw_dir:
            continue
        try:
            repo = projects.find_repo(Path(raw_dir))
        except OSError:
            repo = None
        if repo is not None:
            main = projects.find_main_checkout(repo)
            return (main or repo).name

    for raw_dir in (fg_cwd, cwd):
        if raw_dir:
            return Path(raw_dir).name or raw_dir
    return "default"


def _session_of(term: dict, kind: str) -> dict | None:
    if kind == "claude":
        config_root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
        sessions_dir = config_root / "sessions"
        fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
        seen: list[int] = []
        for raw_pid in (fg.get("pid"), term.get("pid")):
            pid = _int_or_none(raw_pid)
            if pid is not None and pid > 0 and pid not in seen:
                seen.append(pid)
        for pid in seen:
            session_file = sessions_dir / f"{pid}.json"
            try:
                data = json.loads(session_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            sid = data.get("sessionId") or data.get("session_id")
            if isinstance(sid, str) and sid.strip():
                return {"agent": kind, "kind": "id", "source": "session_file", "value": sid.strip()}

    labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
    label_sid = labels.get("orc.session_id")
    if isinstance(label_sid, str) and label_sid.strip():
        return {"agent": kind, "kind": "id", "source": "label", "value": label_sid.strip()}
    return None


def _tab_label_from(labels: Mapping[str, object]) -> str:
    return str(
        labels.get("orc.tab_label") or labels.get("herdr.tab") or labels.get("orc.tab") or ""
    ).strip()
def _agent_status_of(term: dict) -> str:
    if term.get("state") == "finished":
        return "unknown"
    status = term.get("status")
    if isinstance(status, dict):
        raw = status.get("state")
        if raw in _VALID_STATUSES:
            return raw
    return "unknown"


def _snapshot_from_list(terminals: list[dict], *, machine: str | None = None) -> dict:
    prefix = f"{machine}/" if machine else ""
    workspaces_map: dict[str, dict[str, Any]] = {}
    tabs_map: dict[str, dict[str, Any]] = {}
    panes: list[dict[str, Any]] = []
    agents: list[dict[str, Any]] = []

    for term in terminals:
        if not isinstance(term, dict):
            continue
        if term.get("state") not in (None, "live"):
            continue
        addr = str(term.get("address") or "").strip()
        if not addr:
            continue
        if machine:
            if not addr.startswith(prefix):
                continue
            local_addr = addr[len(prefix) :]
        else:
            # 本机快照只收录本机终端，远端机器走 snapshot(machine=...) 单拉。
            if "/" in addr:
                continue
            local_addr = addr

        labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
        fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
        project = _project_for_term(term)
        ws_id = _workspace_id_for_name(project)
        tab_label_raw = _tab_label_from(labels)
        tab_id = f"{ws_id}:{tab_label_raw}" if tab_label_raw else local_addr
        cwd = str(term.get("cwd") or "")
        fg_cwd = str(fg.get("cwd") or cwd or "")
        raw_title = str(term.get("title") or "")
        stripped_title = _strip_ansi(raw_title)
        turn = _int_or_none(term.get("turn")) or 0
        created_ms = _int_or_none(term.get("created_ms"))
        managed = labels.get("orc.managed") == "1"

        kind = _detect_kind(term)
        status = _agent_status_of(term) if kind is not None else None
        raw_name = labels.get("orc.name") or term.get("name") or ""
        name = raw_name.strip() if isinstance(raw_name, str) else ""

        ws = workspaces_map.setdefault(
            ws_id,
            {
                "workspace_id": ws_id,
                "label": project,
                "number": len(workspaces_map) + 1,
                "tab_count": 0,
                "pane_count": 0,
                "active_tab_id": tab_id,
                "focused": False,
                "agent_status": None,
                "_tabs": set(),
            },
        )
        ws["pane_count"] += 1
        ws["_tabs"].add(tab_id)

        tab = tabs_map.setdefault(
            tab_id,
            {
                "tab_id": tab_id,
                "workspace_id": ws_id,
                "label": tab_label_raw or name or local_addr,
                "number": len(tabs_map) + 1,
                "pane_count": 0,
                "focused": False,
                "agent_status": None,
            },
        )
        tab["pane_count"] += 1

        pane_entry: dict[str, Any] = {
            "pane_id": local_addr,
            "workspace_id": ws_id,
            "tab_id": tab_id,
            "cwd": cwd,
            "foreground_cwd": fg_cwd,
            "focused": False,
            "agent_status": status,
            "revision": turn,
            "terminal_id": local_addr,
            "terminal_title": raw_title,
            "terminal_title_stripped": stripped_title,
            "created_ms": created_ms,
            "managed": managed,
            "backend": "hc",
        }

        if kind is not None:
            session_obj = _session_of(term, kind)
            pane_entry["agent"] = kind
            pane_entry["agent_session"] = session_obj
            agents.append(
                {
                    "agent": kind,
                    "agent_status": status or "unknown",
                    "pane_id": local_addr,
                    "workspace_id": ws_id,
                    "tab_id": tab_id,
                    "name": name,
                    "cwd": cwd,
                    "foreground_cwd": fg_cwd,
                    "focused": False,
                    "terminal_title": raw_title,
                    "terminal_title_stripped": stripped_title,
                    "completion_seq": turn,
                    "revision": turn,
                    "state_change_seq": turn,
                    "created_ms": created_ms,
                    "managed": managed,
                    "pid": _int_or_none(term.get("pid")),
                    "foreground_pid": _int_or_none(fg.get("pid")),
                    "agent_session": session_obj,
                    "backend": "hc",
                }
            )
            if tab["agent_status"] is None:
                tab["agent_status"] = status
            if ws["agent_status"] is None:
                ws["agent_status"] = status

        panes.append(pane_entry)

    workspaces: list[dict[str, Any]] = []
    for ws in workspaces_map.values():
        tab_ids = ws.pop("_tabs")
        ws["tab_count"] = len(tab_ids)
        workspaces.append(ws)

    return {
        "focused_workspace_id": None,
        "workspaces": workspaces,
        "tabs": list(tabs_map.values()),
        "panes": panes,
        "agents": agents,
    }


def _check_remote_machine(machine: str, machine_rows: list[dict]) -> None:
    matched = [m for m in machine_rows if isinstance(m, dict) and (m.get("name") or m.get("label")) == machine]
    if not matched:
        raise terminal.TerminalError(f"unknown remote machine: {machine!r}", kind="invalid", remote=machine)
    row = matched[0]
    if row.get("state") in ("needs_login", "disabled") or row.get("enabled") is False:
        raise terminal.TerminalError(f"disabled remote machine: {machine!r}", kind="invalid", remote=machine)
    if row.get("state") != "connected":
        raise terminal.TerminalError(
            f"remote machine {machine!r} is {row.get('state') or 'unreachable'}",
            kind="error",
            remote=machine,
            code=row.get("state") if isinstance(row.get("state"), str) else None,
        )


def _snapshot_via_cli(*, machine: str | None = None, timeout: float = 10) -> dict:
    if machine:
        _check_remote_machine(machine, machines())
    raw = _run("ls", "--json", timeout=timeout, remote=machine)
    try:
        listed = json.loads(raw)
        summaries = listed.get("terminals")
        if not isinstance(summaries, list):
            raise TypeError("terminals is not a list")
    except (ValueError, TypeError, AttributeError) as exc:
        raise terminal.TerminalError(f"hc ls --json: {exc}", kind="error", remote=machine) from exc

    prefix = f"{machine}/" if machine else ""
    full_terms: list[dict] = []
    for item in summaries:
        if not isinstance(item, dict):
            continue
        if item.get("state") not in (None, "live"):
            continue
        addr = str(item.get("address") or "").strip()
        if not addr:
            continue
        if machine and not addr.startswith(prefix):
            continue
        if not machine and "/" in addr:
            continue
        try:
            detail_raw = _run("get", addr, "--json", timeout=timeout, remote=machine)
            detail = json.loads(detail_raw)
        except terminal.TerminalError as exc:
            if exc.kind == "gone" and not machine:
                continue
            raise
        except (ValueError, TypeError) as exc:
            raise terminal.TerminalError(f"hc get {addr}: {exc}", kind="error", remote=machine) from exc
        if isinstance(detail, dict):
            full_terms.append(detail)
    return _snapshot_from_list(full_terms, machine=machine)


def snapshot(*, machine: str | None = None, timeout: float = 10) -> dict:
    """返回与 `herdr api snapshot` 同形的 hc 世界快照。"""
    if _is_readonly():
        return _snapshot_via_cli(machine=machine, timeout=timeout)
    try:
        result = _rpc_call("terminal.list", {"all": False}, timeout=timeout, machine=machine)
    except terminal.TerminalError as exc:
        if exc.kind == "readonly":
            return _snapshot_via_cli(machine=machine, timeout=timeout)
        raise

    if machine:
        raw_machines = result.get("machines") if isinstance(result.get("machines"), list) else []
        _check_remote_machine(machine, raw_machines)
    terminals = result.get("terminals")
    if not isinstance(terminals, list):
        raise terminal.TerminalError("hc terminal.list: terminals is not a list", kind="error", remote=machine)
    return _snapshot_from_list(terminals, machine=machine)


def machines() -> list[dict]:
    """列出 hc 已配置的远端机器。"""
    raw = _run("machine", "ls", "--json")
    try:
        payload = json.loads(raw)
        listed = payload.get("machines") if isinstance(payload, dict) else None
        if listed is not None and not isinstance(listed, list):
            raise TypeError("machines is not a list")
    except (ValueError, TypeError) as exc:
        raise terminal.TerminalError(f"hc machine ls: {exc}", kind="error") from exc
    return [
        {
            "label": m["name"],
            "target": m.get("target") or "",
            "enabled": m.get("state") not in ("needs_login", "disabled"),
            "state": m.get("state"),
        }
        for m in listed or []
        if isinstance(m, dict) and isinstance(m.get("name"), str) and m.get("name")
    ]


def current_ref() -> terminal.TermRef | None:
    return os.environ.get("HC_TERMINAL_ID") or None


def current_place() -> str | None:
    global _place_cache
    tid = current_ref()
    if tid is None:
        return None
    orc_project = os.environ.get("ORC_PROJECT", "").strip()
    if orc_project:
        return _workspace_id_for_name(orc_project)

    cache_key = (tid, os.environ.get("HC_SESSION", ""), os.environ.get("ORCBOARD_FAKE_HC_STATE", ""))
    with _place_lock:
        if _place_cache is not None and _place_cache[0] == cache_key:
            return _place_cache[1]
    try:
        term = get(tid)
    except terminal.TerminalError:
        return None
    if term is None or not term.project:
        return None
    ws_id = _workspace_id_for_name(term.project)
    with _place_lock:
        _place_cache = (cache_key, ws_id)
    return ws_id


def current() -> terminal.TermInfo | None:
    ref = current_ref()
    if ref is None:
        return None
    return get(ref)


def _term_info_from_raw(term: dict, *, machine: str | None = None) -> terminal.TermInfo:
    addr = str(term.get("address") or "").strip()
    if machine and addr.startswith(f"{machine}/"):
        ref = addr[len(machine) + 1 :]
    else:
        ref = addr
    labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
    fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
    kind = _detect_kind(term)
    project = _project_for_term(term)
    raw_name = labels.get("orc.name") or term.get("name") or ""
    tab_label = _tab_label_from(labels)
    ws_id = _workspace_id_for_name(project)
    tab_id = f"{ws_id}:{tab_label}" if tab_label else ref
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else (tab_label or "")
    session = _session_of(term, kind) if kind is not None else None
    session_id = session["value"] if isinstance(session, dict) else None
    pane_cwd = str(term.get("cwd") or "") or None
    cwd = str(fg.get("cwd") or "") or pane_cwd
    raw_title = str(term.get("title") or "")
    turn = _int_or_none(term.get("turn")) if kind is not None else None
    return terminal.TermInfo(
        ref=ref,
        name=name,
        project=project,
        cwd=cwd,
        pane_cwd=pane_cwd,
        status=_agent_status_of(term) if kind is not None else "unknown",
        kind=kind,
        session_id=session_id,
        completion_seq=turn,
        focused=False,
        title=_strip_ansi(raw_title),
        machine=machine,
        group=tab_id,
        group_name=tab_label or name or ref,
        group_size=1,
    )


def list_terms(*, project: str | None = None, here: bool = False) -> list[terminal.TermInfo]:
    place: str | None = None
    if here:
        place = current_place()
        if place is None:
            raise terminal.TerminalError("HC_TERMINAL_ID is not set", kind="invalid")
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
        ws = ws_by_id.get(ws_id) or {}
        proj = ws.get("label") if isinstance(ws.get("label"), str) else None
        if project is not None and proj != project:
            continue
        tab_id = str(pane.get("tab_id") or "")
        tab = tabs_by_id.get(tab_id) or {}
        agent = agents_by_pane.get(ref)
        src = agent if agent is not None else pane
        kind = agent.get("agent") if agent is not None else None
        session = src.get("agent_session") if agent is not None else None
        session_id = session.get("value") if isinstance(session, dict) else None
        pane_cwd = src.get("cwd") or pane.get("cwd") or None
        cwd = src.get("foreground_cwd") or pane_cwd
        name = (agent.get("name") or "") if agent is not None else (tab.get("label") or "")
        terms.append(
            terminal.TermInfo(
                ref=ref,
                name=str(name),
                project=proj,
                cwd=cwd,
                pane_cwd=pane_cwd,
                status=src.get("agent_status") or "unknown",
                kind=kind,
                session_id=session_id,
                completion_seq=_int_or_none(src.get("completion_seq")) if agent is not None else None,
                focused=False,
                title=str(src.get("terminal_title_stripped") or ""),
                machine=None,
                group=tab_id,
                group_name=str(tab.get("label") or ""),
                group_size=_int_or_none(tab.get("pane_count")) or 1,
            )
        )
    return terms


def _get_raw_term(target: str, *, allow_remote: bool) -> tuple[str | None, str, dict]:
    _, machine, resolved = _resolve_target(target, allow_remote=allow_remote)
    raw = _run("get", resolved, "--json", remote=machine)
    try:
        term = json.loads(raw)
        if not isinstance(term, dict):
            raise TypeError("terminal payload is not a dict")
    except (ValueError, TypeError) as exc:
        raise terminal.TerminalError(f"hc get {resolved}: {exc}", kind="error", remote=machine) from exc
    return machine, resolved, term


def get(target: str) -> terminal.TermInfo | None:
    try:
        machine, _, term = _get_raw_term(target, allow_remote=True)
    except terminal.TerminalError as exc:
        if exc.kind == "gone":
            return None
        raise
    return _term_info_from_raw(term, machine=machine)


def read(
    target: str,
    *,
    source: str,
    lines: int | None = None,
    fmt: str | None = None,
) -> str:
    if source not in _VALID_SOURCES:
        raise terminal.TerminalError(f"invalid source: {source!r}", kind="invalid")
    if fmt == "ansi":
        raise terminal.TerminalError("hc does not support ansi format", kind="unsupported")
    if fmt is not None:
        raise terminal.TerminalError(f"invalid format: {fmt!r}", kind="invalid")
    if lines is not None and (_int_or_none(lines) is None or lines < 0):
        raise terminal.TerminalError(f"invalid lines: {lines!r}", kind="invalid")

    _, machine, resolved = _resolve_target(target, allow_remote=True)
    eff_lines = 0 if source == "visible" else (lines if lines is not None else _READ_DEFAULT_LINES[source])
    timeout = REMOTE_READ_TIMEOUT if machine else 10
    raw = _run("read", resolved, "--json", "--lines", str(eff_lines), timeout=timeout, remote=machine)
    try:
        payload = json.loads(raw)
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            raise TypeError("missing text string")
    except (ValueError, TypeError) as exc:
        raise terminal.TerminalError(f"hc read {resolved}: {exc}", kind="error", remote=machine) from exc
    if source == "visible" and lines is not None:
        if lines == 0:
            return ""
        return "".join(text.splitlines(keepends=True)[-lines:])
    return text


def processes(target: str) -> terminal.ProcInfo:
    _, machine, resolved = _resolve_target(target, allow_remote=True)
    raw = _run("get", resolved, "--json", remote=machine)
    try:
        term = json.loads(raw)
        if not isinstance(term, dict):
            raise TypeError("terminal payload is not a dict")
    except (ValueError, TypeError) as exc:
        raise terminal.TerminalError(f"hc get {resolved}: {exc}", kind="error", remote=machine) from exc

    is_live = term.get("state") == "live"
    root_pid = _int_or_none(term.get("pid"))
    foreground: list[terminal.Proc] = []
    fg = term.get("foreground")
    fg_pid = _int_or_none(fg.get("pid")) if isinstance(fg, dict) else None

    if fg_pid is not None:
        fg_argv = tuple(a for a in (fg.get("argv") or ()) if isinstance(a, str))
        fg_name = str(fg.get("name") or "")
        fg_cwd = fg.get("cwd") if isinstance(fg.get("cwd"), str) else None
        foreground.append(
            terminal.Proc(
                pid=fg_pid,
                name=fg_name,
                argv=fg_argv,
                cwd=fg_cwd,
            )
        )
        fg_name_base = os.path.basename(fg_name.strip())
        fg_argv0_base = os.path.basename(fg_argv[0].strip()) if fg_argv else ""
        fg_is_shell = (fg_name_base in _SHELL_NAMES) or (fg_argv0_base in _SHELL_NAMES)
        has_shell = is_live and root_pid is not None and (root_pid != fg_pid or fg_is_shell)
    else:
        has_shell = is_live and root_pid is not None

    shell_pid = root_pid if has_shell else None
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
        _run("server", "status", "--json")
    except terminal.TerminalError as exc:
        return terminal.Health(version=version, server_ok=False, detail=exc.kind)

    return terminal.Health(version=version, server_ok=True, detail="")


def place_name(place: str) -> str | None:
    if not isinstance(place, str) or not _HC_WS_RE.match(place):
        raise terminal.TerminalError(f"invalid hc place: {place!r}", kind="invalid")
    snap = snapshot()
    for ws in snap.get("workspaces") or ():
        if isinstance(ws, dict) and ws.get("workspace_id") == place:
            label = ws.get("label")
            return label if isinstance(label, str) else None
    orc_project = os.environ.get("ORC_PROJECT", "").strip()
    if orc_project and _workspace_id_for_name(orc_project) == place:
        return orc_project
    return None


def _resolve_place_for_launch(
    place: terminal.Place, snap: dict
) -> tuple[str, bool]:
    workspaces = [w for w in snap.get("workspaces") or () if isinstance(w, dict)]
    if place.project is None:
        place_id = current_place()
        if place_id is None:
            raise terminal.TerminalError("HC_TERMINAL_ID or HERDR_WORKSPACE_ID is not set", kind="invalid")
        ws = next((w for w in workspaces if w.get("workspace_id") == place_id), None)
        label = ws.get("label") if ws else None
        if not isinstance(label, str) or not label.strip():
            orc_project = os.environ.get("ORC_PROJECT", "").strip()
            if orc_project and _workspace_id_for_name(orc_project) == place_id:
                return orc_project, False
            raise terminal.TerminalError(f"unknown place: {place_id!r}", kind="invalid")
        return label, True

    if _HC_WS_RE.match(place.project):
        ws = next((w for w in workspaces if w.get("workspace_id") == place.project), None)
        label = ws.get("label") if ws else None
        if isinstance(label, str) and label.strip():
            return label, True
        orc_project = os.environ.get("ORC_PROJECT", "").strip()
        if orc_project and _workspace_id_for_name(orc_project) == place.project:
            return orc_project, False
        raise terminal.TerminalError(f"unknown place: {place.project!r}", kind="invalid")

    ws = next((w for w in workspaces if w.get("label") == place.project), None)
    if ws is not None:
        return str(ws["label"]), True
    if place.create:
        return place.project, False
    raise terminal.TerminalError(f"unknown place: {place.project!r}", kind="invalid")


def _build_launch_argv(spec: terminal.LaunchSpec) -> list[str]:
    if spec.argv is None:
        base_argv: list[str] | None = None
    elif spec.kind is not None:
        exe = _KIND_ALIASES.get(spec.kind, spec.kind)
        if not spec.argv:
            base_argv = [exe]
        elif spec.argv[0].startswith("-"):
            base_argv = [exe, *spec.argv]
        else:
            base_argv = list(spec.argv)
    else:
        base_argv = list(spec.argv)

    if spec.prelude is not None:
        if base_argv is None:
            return ["sh", "-lc", f'{spec.prelude}\nexec "${{SHELL:-sh}}"']
        return ["sh", "-lc", f"{spec.prelude}\nexec {shlex.join(base_argv)}"]
    return base_argv if base_argv is not None else []


def _rollback_launched(addr: str) -> None:
    """启动后读回失败或已退出时，用 kill + rm 收走刚开的 hc 终端。"""
    with contextlib.suppress(terminal.TerminalError):
        _run("kill", addr, "--json")
    with contextlib.suppress(terminal.TerminalError):
        _run("rm", addr, "--json")


def _launch_validated(spec: terminal.LaunchSpec) -> terminal.TermInfo:
    if _is_readonly():
        raise terminal.TerminalError("readonly: refused launch", kind="readonly")
    snap = snapshot()
    ws_label, ws_exists = _resolve_place_for_launch(spec.place, snap)
    if ws_exists:
        if any(term.name == spec.name for term in terminal._terms_from_snapshot(snap, project=ws_label)):
            raise terminal.TerminalError(
                f"term {spec.name!r} already exists in {ws_label!r}",
                kind="invalid",
            )

    labels = dict(spec.labels)
    labels.setdefault("orc.project", ws_label)
    if spec.kind is not None:
        labels.setdefault("orc.kind", spec.kind)
    if spec.session_id is not None:
        labels.setdefault("orc.session_id", spec.session_id)
    labels.setdefault("orc.tab_label", spec.title or spec.name)

    cmd_argv = _build_launch_argv(spec)
    rpc_timeout = float(spec.start_timeout) if spec.start_timeout > 0 else 10.0
    params: dict[str, Any] = {
        "argv": cmd_argv,
        "cwd": str(spec.cwd),
        "env": dict(spec.env),
        "labels": labels,
        "name": spec.name,
        "no_parent": True,
        "wait": False,
    }
    res = _rpc_call("terminal.run", params, timeout=rpc_timeout)
    addr = res.get("address")
    if not isinstance(addr, str) or not addr:
        raise terminal.TerminalError("hc terminal.run: missing address", kind="error")

    try:
        _, _, raw_term = _get_raw_term(addr, allow_remote=False)
        if raw_term.get("state") == "finished":
            raise terminal.TerminalError(f"launched terminal {addr} exited immediately", kind="gone")
        return _term_info_from_raw(raw_term, machine=None)
    except Exception:
        _rollback_launched(addr)
        raise


def launch(spec: terminal.LaunchSpec) -> terminal.TermInfo:
    """用一步 `terminal.run` 创建 hc 终端并查 `get(addr)` 存活即返，失败时回滚并遮罩环境变量。"""
    terminal._validate_launch_spec(spec)
    env_secrets = list(spec.env.values())
    try:
        return _launch_validated(spec)
    except terminal.TerminalError as exc:
        raise terminal._redact_error(exc, env_secrets, "<env>") from None


def start_agent(
    target: str,
    *,
    name: str,
    kind: str,
    argv: Sequence[str] = (),
    timeout: float = 30,
) -> terminal.TermInfo:
    terminal._validate_name(name)
    terminal._validate_kind(kind)
    terminal._validate_argv(argv, allow_empty=True)
    terminal._validate_timeout(timeout)
    _resolve_target(target, allow_remote=False)
    raise terminal.TerminalError("hc does not support start_agent", kind="unsupported")


def run_line(target: str, line: str) -> None:
    if not isinstance(line, str) or not line.strip():
        raise terminal.TerminalError("line cannot be empty", kind="invalid")
    _resolve_target(target, allow_remote=False)
    raise terminal.TerminalError("hc does not support run_line", kind="unsupported")


def send(
    target: str,
    text: str,
    *,
    confirm: bool = False,
    timeout: float = 60,
) -> None:
    """向 hc 终端发话（不带 `--if idle` / `--wait`），可选轮询确认开始执行并遮罩正文。"""
    clean_text = terminal._validate_send_text(text)
    timeout_s = terminal._validate_timeout(timeout)
    _, machine, resolved = _resolve_target(target, allow_remote=not confirm)

    rpc_timeout = timeout_s if timeout_s > 0 else _SEND_TIMEOUT
    try:
        res = _rpc_call(
            "terminal.send",
            {"terminal": resolved, "text": clean_text},
            timeout=rpc_timeout,
            machine=machine,
        )
        if not confirm:
            return
        if res.get("started") is True:
            return
        raw_turn = res.get("turn")
        base_turn = raw_turn if isinstance(raw_turn, int) and not isinstance(raw_turn, bool) else 0
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                _, _, raw_term = _get_raw_term(resolved, allow_remote=False)
            except terminal.TerminalError as exc:
                if exc.kind == "gone":
                    raise terminal.TerminalError(f"terminal {resolved} disappeared", kind="gone") from None
                raise
            if raw_term.get("state") == "finished":
                raise terminal.TerminalError(f"terminal {resolved} finished", kind="gone", code="finished")
            curr_turn = _int_or_none(raw_term.get("turn")) or 0
            if _agent_status_of(raw_term) == "working" or curr_turn > base_turn:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise terminal.TerminalError(
                    "timed out waiting for agent working",
                    kind="timeout",
                    code="timeout",
                )
            time.sleep(min(_POLL_INTERVAL, remaining))
    except terminal.TerminalError as exc:
        raise terminal._redact_error(exc, (clean_text,), "<text>") from None


def press(target: str, *keys: str) -> None:
    """通过 `terminal.keys` 按次序发送按键（拒绝含空白的键名）。"""
    clean_keys = terminal._validate_keys(keys)
    _, machine, resolved = _resolve_target(target, allow_remote=True)
    _rpc_call("terminal.keys", {"terminal": resolved, "keys": clean_keys}, timeout=_SEND_TIMEOUT, machine=machine)


def wait_status(
    target: str,
    *,
    until: Sequence[str] = ("idle", "done", "blocked"),
    timeout: float,
) -> str | None:
    """等待 hc 终端进入目标状态之一；含 `working` 时轮询 `get`，其余走 `terminal.wait`。"""
    statuses = terminal._validate_until(until)
    timeout_s = terminal._validate_timeout(timeout)
    _, _, resolved = _resolve_target(target, allow_remote=False)
    target_set = set(statuses)
    deadline = time.monotonic() + timeout_s

    def _read_live_status() -> str:
        _, _, raw_term = _get_raw_term(resolved, allow_remote=False)
        if raw_term.get("state") == "finished":
            raise terminal.TerminalError(f"terminal {resolved} finished", kind="gone", code="finished")
        return _agent_status_of(raw_term)

    if "working" in target_set:
        while True:
            status = _read_live_status()
            if status in target_set:
                return status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(_POLL_INTERVAL, remaining))

    waited_once = False
    while True:
        remaining = deadline - time.monotonic()
        if waited_once and remaining <= 0:
            return None
        wait_budget = max(remaining, 0.0)
        res = _rpc_call(
            "terminal.wait",
            {"terminal": resolved, "timeout": wait_budget},
            timeout=wait_budget + 10.0,
        )
        waited_once = True
        if res.get("ended") is False:
            return None
        if res.get("reason") == "exit" or res.get("exit_code") is not None or res.get("signal") is not None:
            raise terminal.TerminalError(f"terminal {resolved} finished", kind="gone", code="finished")
        raw_status = res.get("status")
        if isinstance(raw_status, str) and raw_status in terminal._WAIT_STATUSES_ALL:
            status = raw_status
        else:
            status = _read_live_status()
        if status in target_set:
            return status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(_POLL_INTERVAL, remaining))


def set_labels(target: str, labels: Mapping[str, str]) -> None:
    """通过 `terminal.label` 修改本机 hc 终端标签。"""
    clean_labels = terminal._validate_labels(labels, allow_empty=False)
    _, _, resolved = _resolve_target(target, allow_remote=False)
    _rpc_call("terminal.label", {"terminal": resolved, "labels": clean_labels})


def set_alias(target: str, alias: str) -> None:
    terminal._validate_name(alias, what="alias")
    _resolve_target(target, allow_remote=False)
    raise terminal.TerminalError("hc does not support set_alias", kind="unsupported")


def rename_place(place: str, label: str) -> None:
    terminal._validate_place(place)
    if not isinstance(label, str) or not label.strip():
        raise terminal.TerminalError("label cannot be empty", kind="invalid")
    raise terminal.TerminalError("hc does not support rename_place", kind="unsupported")


def close(target: str, *, whole_group: bool = False) -> bool:
    """关掉一台 hc 终端（先 kill 再 rm），找不到时返回 False。"""
    del whole_group
    _, _, resolved = _resolve_target(target, allow_remote=False)
    info = get(resolved)
    if info is None:
        return False
    ref = info.ref
    try:
        _run("kill", ref, "--json")
    except terminal.TerminalError as exc:
        if exc.kind != "gone":
            raise
    try:
        _run("rm", ref, "--json")
    except terminal.TerminalError as exc:
        if exc.kind != "gone":
            raise
    return True


def focus(target: str) -> None:
    _resolve_target(target, allow_remote=True)
    raise terminal.TerminalError("hc does not support focus", kind="unsupported")
