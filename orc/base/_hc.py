"""基于 `hc` 的只读终端观测与生命周期底座（#243）。

全模块只在 `_run` 里使用子进程模块；其余逻辑只调 `_run`、处理 JSON 与数据结构。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import contextlib
import hashlib
import json
import os
import queue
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

_TERMINAL_NAME_EVENT_TYPES = frozenset({"created", "name", "rename", "renamed"})
_NUMERIC_TID_TARGET_RE = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*/)?t\d+[0-9a-z]*\Z")
_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?:TOKEN|SECRET|KEY|PASS|AUTH|CREDENTIAL|COOKIE|SESSION)",
    re.IGNORECASE,
)
_SWITCH_ENV_VALUES = frozenset({"0", "1", "true", "false", "yes", "no", "on", "off"})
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
_EPHEMERAL_POLL_INTERVAL = 0.25
_EPHEMERAL_ALL_LINES = 10_000_000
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


class _StreamProcess:
    """Wrap a long-lived `hc` streaming process without exposing process internals outside `_run`."""

    def __init__(self, proc: Any, *, cmd_label: str, remote: str | None = None) -> None:
        self._proc = proc
        self.cmd_label = cmd_label
        self.remote = remote
        self.stdout = proc.stdout
        self.stderr = proc.stderr
        self._reader_thread: threading.Thread | None = None

    def attach_reader(self, thread: threading.Thread) -> None:
        self._reader_thread = thread

    def poll(self) -> int | None:
        return self._proc.poll()

    def close(self) -> tuple[int | None, str]:
        err_text = ""
        try:
            rc = self._proc.poll()
            if rc is None:
                self._proc.terminate()
                for _ in range(20):
                    rc = self._proc.poll()
                    if rc is not None:
                        break
                    time.sleep(0.01)
                if rc is None:
                    self._proc.kill()
                    self._proc.wait()
            if self._reader_thread is not None and self._reader_thread.is_alive():
                self._reader_thread.join(timeout=1.0)
            if self.stderr is not None:
                with contextlib.suppress(OSError, ValueError):
                    err_text = self.stderr.read() or ""
            rc = self._proc.poll()
            if rc is None:
                with contextlib.suppress(OSError, ValueError):
                    rc = self._proc.wait()
            return rc, err_text
        finally:
            if self.stderr is not None:
                with contextlib.suppress(OSError, ValueError):
                    self.stderr.close()
            if self.stdout is not None and (self._reader_thread is None or not self._reader_thread.is_alive()):
                with contextlib.suppress(OSError, ValueError):
                    self.stdout.close()


def _run(
    *args: str,
    timeout: float = 10,
    input_text: str | None = None,
    remote: str | None = None,
    stream: bool = False,
    env: Mapping[str, str] | None = None,
) -> Any:
    """运行 `hc <args>`；全模块唯一导入与调用进程执行库的地方。"""
    import subprocess

    if not args:
        raise terminal.TerminalError("hc command missing", kind="invalid")
    argv = ["hc", *args]
    cmd_label = args[0]
    run_env = dict(env) if env is not None else None
    try:
        readonly.check_exec(argv)
        if stream:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=run_env,
            )
            return _StreamProcess(proc, cmd_label=cmd_label, remote=remote)
        out = subprocess.run(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=run_env,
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


def _rpc_call(
    method: str,
    params: dict | None = None,
    *,
    timeout: float = 10,
    machine: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    if _is_readonly():
        raise terminal.TerminalError("readonly: refused hc connect", kind="readonly", remote=machine)
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    raw = _run("connect", timeout=timeout, input_text=json.dumps(payload) + "\n", remote=machine, env=env)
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
        parts = [part.strip() for part in where.strip().split("/") if part.strip()]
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
    if term.get("state") == "finished":
        return None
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


def _collect_env_secrets(env: Mapping[str, str]) -> list[str]:
    """收集需要遮罩的环境变量值：跳过非敏感变量的短开关与布尔字面量。"""
    secrets: list[str] = []
    for key, value in env.items():
        if not isinstance(value, str) or not value:
            continue
        is_sensitive = bool(isinstance(key, str) and _SENSITIVE_ENV_KEY_RE.search(key))
        if not is_sensitive and (len(value) < 4 or value.lower() in _SWITCH_ENV_VALUES):
            continue
        secrets.append(value)
    return secrets


def launch(spec: terminal.LaunchSpec) -> terminal.TermInfo:
    """用一步 `terminal.run` 创建 hc 终端并查 `get(addr)` 存活即返，失败时回滚并遮罩环境变量。"""
    terminal._validate_launch_spec(spec)
    env_secrets = _collect_env_secrets(spec.env)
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
    try:
        _, _, term = _get_raw_term(resolved, allow_remote=False)
    except terminal.TerminalError as exc:
        if exc.kind == "gone":
            return False
        raise
    ref = str(term.get("address") or "").strip() or resolved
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


def server_ok_readonly() -> bool:
    """在只读模式下绕过被禁的 `--version`，直接查 `hc server status --json` 判断服务是否在线。"""
    try:
        _run("server", "status", "--json")
    except terminal.TerminalError:
        return False
    return True


def focus(target: str) -> None:
    _resolve_target(target, allow_remote=True)
    raise terminal.TerminalError("hc does not support focus", kind="unsupported")


_SAFE_HC_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "USER",
    "LOGNAME",
    "XDG_RUNTIME_DIR",
    "XDG_STATE_HOME",
    "XDG_CONFIG_HOME",
    "HC_SESSION",
    "HC_SOCKET",
    "ORCBOARD_FAKE_HC_STATE",
    "ORCBOARD_FAKE_ROOT",
    "ORCBOARD_READONLY",
    "ORC_FAKE_BIN",
    "PYTHONNOUSERSITE",
)
_SAFE_CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
)
_EVENT_CLIENT_STATUSES = frozenset({"idle", "working", "done", "blocked", "error", "unknown"})


def _minimal_hc_env() -> dict[str, str]:
    """为 `hc` CLI 构造最小环境：保留寻址/运行时/测试状态键，隔离会话父终端和外部密钥。"""
    return {k: os.environ[k] for k in _SAFE_HC_ENV_KEYS if k in os.environ and os.environ[k]}


def _minimal_child_env(
    extra_env: Mapping[str, str] | None = None,
    *,
    remote: bool = False,
) -> dict[str, str]:
    """为一次性子命令构造最小环境并合并调用方显式传入的键值。"""
    if remote:
        keys = ("LANG", "LC_ALL", "LC_CTYPE", "TERM")
    else:
        keys = _SAFE_CHILD_ENV_KEYS
    env = {k: os.environ[k] for k in keys if k in os.environ and os.environ[k]}
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    if extra_env:
        env.update(extra_env)
    return env


def _build_ephemeral_argv(argv: Sequence[str], keep_keys: Iterable[str]) -> list[str]:
    """用 POSIX shell（及 awk + env -u 兜底非标识符变量）在子进程侧清理白名单外的核心继承变量，不把变量值放进 argv。"""
    allowed = "|".join(sorted(set(keep_keys)))
    keep_case = f"{allowed}) ;; " if allowed else ""
    awk_prog = (
        'BEGIN{m=split(k,a,"|");for(i=1;i<=m;i++)if(a[i]!="")keep[a[i]]=1;'
        'for(n in ENVIRON)if(n!=""&&index(n,"=")==0&&!(n in keep))print n}'
    )
    script = (
        "set -f; "
        "_orc_s=$(export -p); "
        "_orc_i=$IFS; "
        "IFS='\n'; "
        "for _orc_l in $_orc_s; do "
        'case "$_orc_l" in '
        '"export "*) _orc_l=${_orc_l#export } ;; '
        '"declare -x "*) _orc_l=${_orc_l#declare -x } ;; '
        '"typeset -x "*) _orc_l=${_orc_l#typeset -x } ;; '
        "*) continue ;; "
        "esac; "
        'case "$_orc_l" in '
        "*=*) _orc_v=${_orc_l%%=*} ;; "
        "*) _orc_v=$_orc_l ;; "
        "esac; "
        'case "$_orc_v" in '
        f"{keep_case}"
        '[A-Za-z_]*) unset "$_orc_v" 2>/dev/null || true ;; '
        "esac; "
        "done; "
        'if [ -n "${BASH_VERSION:-}" ]; then '
        'for _orc_l in $(export -fp 2>/dev/null); do '
        'case "$_orc_l" in '
        '"declare -fx "*) _orc_v=${_orc_l#declare -fx }; _orc_v=${_orc_v%%=*}; unset -f "$_orc_v" 2>/dev/null || true ;; '
        '"export -f "*) _orc_v=${_orc_l#export -f }; _orc_v=${_orc_v%%=*}; unset -f "$_orc_v" 2>/dev/null || true ;; '
        "esac; "
        "done; "
        "fi; "
        f"_orc_e=$(command awk -v k={shlex.quote(allowed)} {shlex.quote(awk_prog)}) || exit $?; "
        '_orc_args=""; '
        "for _orc_v in $_orc_e; do "
        '_orc_args="$_orc_args\n-u\n$_orc_v"; '
        "done; "
        'if [ -n "$_orc_args" ]; then '
        "_orc_args=${_orc_args#?}; "
        'set -- $_orc_args -- "$@"; '
        "IFS=$_orc_i; "
        "unset _orc_s _orc_i _orc_l _orc_v _orc_e _orc_args; "
        "set +f; "
        'exec env "$@"; '
        "fi; "
        "IFS=$_orc_i; "
        "unset _orc_s _orc_i _orc_l _orc_v _orc_e _orc_args; "
        "set +f; "
        'exec "$@"'
    )
    return ["sh", "-c", script, "sh", *argv]


def run_ephemeral(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    labels: Mapping[str, str],
    timeout: float,
    lines: int | None,
    machine: str | None = None,
) -> terminal.EphemeralResult:
    """在 `--bg --no-parent`（不带 `--rm`）隔离终端里跑一次性命令，等待结束并读全量输出，finally 显式 kill+rm。"""
    if _is_readonly():
        raise terminal.TerminalError("readonly: refused run_ephemeral", kind="readonly", remote=machine)
    hc_env = _minimal_hc_env()
    child_env = _minimal_child_env(env, remote=machine is not None)
    keep_keys = set(_SAFE_CHILD_ENV_KEYS) | set(child_env.keys())
    wrapped_argv = _build_ephemeral_argv(argv, keep_keys)
    env_secrets = _collect_env_secrets(env)

    params: dict[str, Any] = {
        "argv": wrapped_argv,
        "cwd": cwd,
        "env": child_env,
        "labels": dict(labels),
        "no_parent": True,
        "no_notify": True,
        "wait": False,
        "rm": False,
    }
    if machine is not None:
        params["on"] = machine

    try:
        started = _rpc_call("terminal.run", params, timeout=max(10.0, timeout + 5.0), env=hc_env)
    except terminal.TerminalError as exc:
        raise terminal._redact_error(exc, env_secrets, "<env>") from None

    ref = started.get("address") or started.get("terminal")
    if not isinstance(ref, str) or not ref:
        raise terminal.TerminalError("hc terminal.run: missing address", kind="error", remote=machine)

    timed_out = False
    blocked = False
    exit_code: int | None = None
    reason = "exit"
    output = ""
    cleaned = True
    read_complete = True
    read_why: str | None = None
    primary_exc: BaseException | None = None
    cleanup_err: terminal.TerminalError | None = None

    try:
        deadline = time.monotonic() + timeout
        waited_once = False
        while True:
            remaining = deadline - time.monotonic()
            if waited_once and remaining <= 0:
                timed_out = True
                reason = "timeout"
                break
            budget = max(0.0, remaining)
            wait_res = _rpc_call(
                "terminal.wait",
                {"terminal": ref, "timeout": budget},
                timeout=budget + 10.0,
                env=hc_env,
            )
            waited_once = True
            w_reason = str(wait_res.get("reason") or "")
            if wait_res.get("ended") is False:
                timed_out = True
                reason = w_reason or "timeout"
                break
            if w_reason == "exit" or wait_res.get("exit_code") is not None or wait_res.get("signal") is not None:
                exit_code = _int_or_none(wait_res.get("exit_code"))
                reason = "signal" if wait_res.get("signal") is not None and exit_code is None else "exit"
                break
            if w_reason == "blocked" or wait_res.get("status") == "blocked":
                blocked = True
                reason = "blocked"
                break
            raw_get = _run("get", ref, "--json", timeout=max(10.0, remaining + 5.0), env=hc_env)
            try:
                raw_term = json.loads(raw_get)
            except (ValueError, TypeError) as exc:
                raise terminal.TerminalError(f"hc get {ref}: {exc}", kind="error", remote=machine) from exc
            if not isinstance(raw_term, dict):
                raise terminal.TerminalError(f"hc get {ref}: expected dict", kind="error", remote=machine)
            if raw_term.get("state") == "finished":
                exit_code = _int_or_none(raw_term.get("exit_code"))
                reason = str(raw_term.get("reason") or "exit")
                break
            if _agent_status_of(raw_term) == "blocked":
                blocked = True
                reason = "blocked"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                reason = "timeout"
                break
            time.sleep(min(_EPHEMERAL_POLL_INTERVAL, remaining))

        read_lines = _EPHEMERAL_ALL_LINES if lines is None else lines
        read_timeout = REMOTE_READ_TIMEOUT if machine else 10.0
        raw_read = _run("read", ref, "--lines", str(read_lines), "--json", timeout=read_timeout, env=hc_env)
        try:
            payload = json.loads(raw_read)
            raw_text = payload.get("text") if isinstance(payload, dict) else None
            if not isinstance(raw_text, str):
                raise TypeError("missing text string")
            raw_complete = payload.get("complete")
            read_complete = raw_complete if isinstance(raw_complete, bool) else True
            raw_why = payload.get("why")
            read_why = raw_why if isinstance(raw_why, str) and raw_why else None
        except (ValueError, TypeError) as exc:
            raise terminal.TerminalError(f"hc read {ref}: {exc}", kind="error", remote=machine) from exc
        output = _strip_ansi(raw_text)
    except terminal.TerminalError as exc:
        redacted = terminal._redact_error(exc, env_secrets, "<env>")
        primary_exc = redacted
        raise redacted from None
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        try:
            try:
                _run("kill", ref, "--json", timeout=10, env=hc_env)
            except terminal.TerminalError as exc:
                if exc.kind != "gone":
                    cleaned = False
                    if cleanup_err is None:
                        cleanup_err = exc
        finally:
            try:
                _run("rm", ref, "--json", timeout=10, env=hc_env)
            except terminal.TerminalError as exc:
                if exc.kind != "gone":
                    cleaned = False
                    if cleanup_err is None:
                        cleanup_err = exc

    if primary_exc is None and cleanup_err is not None:
        raise terminal._redact_error(cleanup_err, env_secrets, "<env>") from None

    return terminal.EphemeralResult(
        output=output,
        exit_code=exit_code,
        reason=reason,
        timed_out=timed_out,
        blocked=blocked,
        ref=ref,
        cleaned=cleaned,
        complete=read_complete,
        read_why=read_why,
    )


def _now_ms() -> int:
    return int(time.time() * 1000)


def _extract_ts_ms(mapping: Mapping[str, Any]) -> int | None:
    for key in ("changed_at_ms", "status_ms", "finished_ms", "updated_ms", "created_ms", "at_ms", "ts_ms"):
        val = mapping.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        if isinstance(val, float):
            return int(val)
    return None


def _norm_status_value(raw: object) -> str | None:
    if isinstance(raw, dict):
        raw = raw.get("state")
    if isinstance(raw, str) and raw in _EVENT_CLIENT_STATUSES:
        return raw
    if isinstance(raw, str) and raw:
        return "unknown"
    return None


def _resolve_event_term_meta(
    ref: str,
    data: Mapping[str, Any],
    term_cache: dict[str, dict[str, Any]],
    *,
    raw_type: str | None = None,
) -> tuple[dict[str, str], str | None, str | None]:
    cached = term_cache.get(ref) or {}
    raw_labels = data.get("labels")
    if raw_type in ("created", "labels") and isinstance(raw_labels, Mapping):
        labels: dict[str, str] = {}
    else:
        labels = dict(cached.get("labels") or {})
    if isinstance(raw_labels, Mapping):
        for k, v in raw_labels.items():
            if not isinstance(k, str):
                continue
            if v is None or v == "":
                labels.pop(k, None)
            else:
                labels[k] = str(v)

    raw_project = labels.get("orc.project")
    if isinstance(raw_project, str) and raw_project.strip():
        project: object = raw_project.strip()
    else:
        raw_data_project = data.get("project")
        project = raw_data_project.strip() if isinstance(raw_data_project, str) and raw_data_project.strip() else None
    if (not isinstance(project, str) or not project.strip()) and raw_type != "labels":
        raw_cached_project = cached.get("project")
        project = raw_cached_project.strip() if isinstance(raw_cached_project, str) and raw_cached_project.strip() else None
    if not isinstance(project, str) or not project.strip():
        cwd = (data.get("cwd") if raw_type != "foreground" else None) or cached.get("cwd")
        if labels or (isinstance(cwd, str) and cwd):
            project = _project_for_term({"labels": labels, "cwd": cwd if isinstance(cwd, str) else ""})
        else:
            project = None

    can_set_term_name = raw_type is None or raw_type in _TERMINAL_NAME_EVENT_TYPES
    raw_term_name = data.get("name") if can_set_term_name else None
    if isinstance(raw_term_name, str) and raw_term_name:
        term_name: str | None = raw_term_name
    elif raw_type in _TERMINAL_NAME_EVENT_TYPES:
        term_name = None
    elif "term_name" in cached:
        term_name = cached.get("term_name")
    else:
        term_name = cached.get("name")

    name = (
        labels.get("orc.name")
        or term_name
        or labels.get("orc.agent")
        or labels.get("orc.tab_label")
    )
    if not isinstance(name, str) or not name:
        title = data.get("title") or cached.get("title")
        name = _strip_ansi(title) if isinstance(title, str) and title else None
    return (
        labels,
        project.strip() if isinstance(project, str) and project.strip() else None,
        name if isinstance(name, str) and name else None,
    )


def _make_event(
    *,
    ev_type: str,
    ref: str,
    seq: int | None,
    status: str | None = None,
    turn: int | None = None,
    state: str | None = None,
    exit_code: int | None = None,
    reason: str | None = None,
    changed_at_ms: int | None = None,
    project: str | None = None,
    name: str | None = None,
    labels: Mapping[str, str] = (),
    data: Mapping[str, object] = (),
) -> terminal.TerminalEvent:
    changed_at = round(changed_at_ms / 1000.0, 3) if changed_at_ms is not None else None
    return terminal.TerminalEvent(
        type=ev_type,
        ref=ref,
        seq=seq,
        status=status,
        turn=turn,
        state=state,
        exit_code=exit_code,
        reason=reason,
        changed_at_ms=changed_at_ms,
        changed_at=changed_at,
        project=project,
        name=name,
        labels=dict(labels),
        data=dict(data),
    )


def _snapshot_entry_from_raw(raw: Mapping[str, Any], term_cache: dict[str, dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    ref = str(raw.get("address") or raw.get("terminal") or "")
    labels, project, name = _resolve_event_term_meta(ref, raw, {})
    status = _norm_status_value(raw.get("status"))
    state = raw.get("state") if isinstance(raw.get("state"), str) else ("live" if raw else None)
    turn = _int_or_none(raw.get("turn"))
    changed_ms = _extract_ts_ms(raw)
    raw_tn = raw.get("name")
    entry = {
        "ref": ref,
        "labels": labels,
        "project": project,
        "term_name": raw_tn if isinstance(raw_tn, str) and raw_tn else None,
        "name": name,
        "cwd": raw.get("cwd") if isinstance(raw.get("cwd"), str) else None,
        "title": raw.get("title") if isinstance(raw.get("title"), str) else None,
        "status": status,
        "state": state,
        "turn": turn,
        "exit_code": _int_or_none(raw.get("exit_code")),
        "reason": raw.get("reason") if isinstance(raw.get("reason"), str) else None,
        "status_ms": changed_ms,
    }
    if ref:
        term_cache[ref] = entry
    return ref, entry


def _reconcile_snapshot(
    old_cache: dict[str, dict[str, Any]],
    new_raw_terminals: Sequence[Mapping[str, Any]],
    *,
    seq: int | None,
) -> tuple[dict[str, dict[str, Any]], list[terminal.TerminalEvent]]:
    new_cache: dict[str, dict[str, Any]] = {}
    emitted: list[terminal.TerminalEvent] = []
    for raw in new_raw_terminals:
        if not isinstance(raw, Mapping):
            continue
        ref, cur = _snapshot_entry_from_raw(raw, new_cache)
        if not ref:
            continue
        prev = old_cache.get(ref)
        if prev is None:
            emitted.append(
                _make_event(
                    ev_type="created",
                    ref=ref,
                    seq=seq,
                    status=cur["status"],
                    turn=cur["turn"],
                    state=cur["state"],
                    changed_at_ms=cur["status_ms"],
                    project=cur["project"],
                    name=cur["name"],
                    labels=cur["labels"],
                    data=dict(raw),
                )
            )
            if cur["state"] == "finished":
                emitted.append(
                    _make_event(
                        ev_type="exit",
                        ref=ref,
                        seq=seq,
                        state="finished",
                        exit_code=cur["exit_code"],
                        reason=cur["reason"] or "exited",
                        changed_at_ms=cur["status_ms"],
                        project=cur["project"],
                        name=cur["name"],
                        labels=cur["labels"],
                        data=dict(raw),
                    )
                )
            elif cur["status"] == "blocked":
                emitted.append(
                    _make_event(
                        ev_type="blocked",
                        ref=ref,
                        seq=seq,
                        status="blocked",
                        turn=cur["turn"],
                        state="blocked",
                        reason=cur["reason"],
                        changed_at_ms=cur["status_ms"],
                        project=cur["project"],
                        name=cur["name"],
                        labels=cur["labels"],
                        data=dict(raw),
                    )
                )
            continue

        if "labels" in raw and cur["labels"] != prev.get("labels"):
            emitted.append(
                _make_event(
                    ev_type="labels",
                    ref=ref,
                    seq=seq,
                    status=cur["status"],
                    turn=cur["turn"],
                    state=cur["state"],
                    changed_at_ms=cur["status_ms"],
                    project=cur["project"],
                    name=cur["name"],
                    labels=cur["labels"],
                    data={"labels": cur["labels"]},
                )
            )
        elif "labels" not in raw and prev.get("labels"):
            cur["labels"] = dict(prev["labels"])
        if prev.get("state") != "finished" and cur["state"] == "finished":
            emitted.append(
                _make_event(
                    ev_type="exit",
                    ref=ref,
                    seq=seq,
                    state="finished",
                    exit_code=cur["exit_code"],
                    reason=cur["reason"] or "exited",
                    changed_at_ms=cur["status_ms"],
                    project=cur["project"],
                    name=cur["name"],
                    labels=cur["labels"],
                    data=dict(raw),
                )
            )
        elif cur["status"] != prev.get("status") and cur["status"] is not None:
            is_blocked = cur["status"] == "blocked"
            emitted.append(
                _make_event(
                    ev_type="blocked" if is_blocked else "status",
                    ref=ref,
                    seq=seq,
                    status=cur["status"],
                    turn=cur["turn"],
                    state="blocked" if is_blocked else cur["status"],
                    reason=cur["reason"] if is_blocked else None,
                    changed_at_ms=cur["status_ms"],
                    project=cur["project"],
                    name=cur["name"],
                    labels=cur["labels"],
                    data=dict(raw),
                )
            )
        if cur["turn"] is not None and prev.get("turn") is not None and cur["turn"] > prev["turn"]:
            emitted.append(
                _make_event(
                    ev_type="turn",
                    ref=ref,
                    seq=seq,
                    status=cur["status"],
                    turn=cur["turn"],
                    state=cur["status"] or cur["state"],
                    changed_at_ms=cur["status_ms"],
                    project=cur["project"],
                    name=cur["name"],
                    labels=cur["labels"],
                    data={"turn": cur["turn"], "state": cur["status"]},
                )
            )

    for ref, prev in old_cache.items():
        if ref not in new_cache and prev.get("state") != "removed":
            emitted.append(
                _make_event(
                    ev_type="removed",
                    ref=ref,
                    seq=seq,
                    state="removed",
                    reason="removed",
                    changed_at_ms=_now_ms(),
                    project=prev.get("project"),
                    name=prev.get("name"),
                    labels=prev.get("labels") or {},
                    data={},
                )
            )
    return new_cache, emitted


def _normalize_event_params(
    params: Mapping[str, Any],
    term_cache: dict[str, dict[str, Any]],
) -> terminal.TerminalEvent | None:
    raw_type = str(params.get("type") or "")
    seq = _int_or_none(params.get("seq"))
    raw_data = params.get("data")
    data: dict[str, Any] = dict(raw_data) if isinstance(raw_data, Mapping) else {}
    if raw_type == "doc":
        doc_name = data.get("name") if isinstance(data.get("name"), str) else None
        ts_ms = _extract_ts_ms(data) or _now_ms()
        return _make_event(
            ev_type="doc",
            ref=doc_name or "",
            seq=seq,
            changed_at_ms=ts_ms,
            name=doc_name,
            data=data,
        )
    ref = str(params.get("terminal") or "")
    if not ref or not raw_type:
        return None
    cached = term_cache.setdefault(ref, {"ref": ref, "labels": {}, "term_name": None})

    labels, project, name = _resolve_event_term_meta(ref, data, term_cache, raw_type=raw_type)
    cached["labels"] = labels
    cached["project"] = project
    if raw_type in _TERMINAL_NAME_EVENT_TYPES:
        raw_tn = data.get("name")
        cached["term_name"] = raw_tn if isinstance(raw_tn, str) and raw_tn else None
    cached["name"] = name
    if raw_type != "foreground" and isinstance(data.get("cwd"), str):
        cached["cwd"] = data["cwd"]
    if isinstance(data.get("title"), str):
        cached["title"] = data["title"]

    ts_ms = _extract_ts_ms(data)
    fallback_ms = ts_ms if ts_ms is not None else cached.get("status_ms")
    if fallback_ms is None:
        fallback_ms = _now_ms()

    if raw_type in ("finished", "exit"):
        exit_code = _int_or_none(data.get("exit_code"))
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason:
            reason = "signal" if data.get("signal") is not None and exit_code is None else "exited"
        cached["state"] = "finished"
        cached["status"] = None
        cached["exit_code"] = exit_code
        cached["reason"] = reason
        cached["status_ms"] = fallback_ms
        return _make_event(
            ev_type="exit",
            ref=ref,
            seq=seq,
            state="finished",
            exit_code=exit_code,
            reason=reason,
            changed_at_ms=fallback_ms,
            project=project,
            name=name,
            labels=labels,
            data=data,
        )

    if raw_type == "removed":
        term_cache.pop(ref, None)
        return _make_event(
            ev_type="removed",
            ref=ref,
            seq=seq,
            state="removed",
            reason=str(data.get("reason") or "removed"),
            changed_at_ms=fallback_ms,
            project=project,
            name=name,
            labels=labels,
            data=data,
        )

    if raw_type == "blocked":
        reason = data.get("reason") if isinstance(data.get("reason"), str) else None
        cached["status"] = "blocked"
        cached["state"] = "blocked"
        cached["reason"] = reason
        cached["status_ms"] = fallback_ms
        return _make_event(
            ev_type="blocked",
            ref=ref,
            seq=seq,
            status="blocked",
            turn=cached.get("turn"),
            state="blocked",
            reason=reason,
            changed_at_ms=fallback_ms,
            project=project,
            name=name,
            labels=labels,
            data=data,
        )

    if raw_type == "status":
        status = _norm_status_value(data.get("status"))
        status_obj = data.get("status") if isinstance(data.get("status"), Mapping) else {}
        reason = status_obj.get("reason") if isinstance(status_obj.get("reason"), str) else (
            data.get("reason") if isinstance(data.get("reason"), str) else None
        )
        norm_type = "blocked" if status == "blocked" else "status"
        cached["status"] = status
        cached["state"] = status or cached.get("state")
        cached["reason"] = reason
        cached["status_ms"] = fallback_ms
        return _make_event(
            ev_type=norm_type,
            ref=ref,
            seq=seq,
            status=status,
            turn=cached.get("turn"),
            state=status,
            reason=reason,
            changed_at_ms=fallback_ms,
            project=project,
            name=name,
            labels=labels,
            data=data,
        )

    if raw_type == "turn":
        turn_val = _int_or_none(data.get("turn"))
        turn_status = _norm_status_value(data.get("state"))
        if turn_status is None:
            turn_status = cached.get("status")
        cached["turn"] = turn_val
        if turn_status is not None:
            cached["status"] = turn_status
        cached["state"] = turn_status or cached.get("state")
        cached["status_ms"] = fallback_ms
        return _make_event(
            ev_type="turn",
            ref=ref,
            seq=seq,
            status=turn_status,
            turn=turn_val,
            state=turn_status or cached.get("state"),
            changed_at_ms=fallback_ms,
            project=project,
            name=name,
            labels=labels,
            data=data,
        )

    if raw_type == "created":
        status = _norm_status_value(data.get("status"))
        turn_val = _int_or_none(data.get("turn"))
        t_state = data.get("state") if isinstance(data.get("state"), str) else "live"
        cached["status"] = status
        cached["turn"] = turn_val
        cached["state"] = t_state
        cached["status_ms"] = fallback_ms
        return _make_event(
            ev_type="created",
            ref=ref,
            seq=seq,
            status=status,
            turn=turn_val,
            state=t_state,
            changed_at_ms=fallback_ms,
            project=project,
            name=name,
            labels=labels,
            data=data,
        )

    t_state = data.get("state") if isinstance(data.get("state"), str) else (
        raw_type if raw_type in ("lost", "restarted") else cached.get("state")
    )
    if t_state is not None:
        cached["state"] = t_state
    return _make_event(
        ev_type=raw_type,
        ref=ref,
        seq=seq,
        status=cached.get("status"),
        turn=cached.get("turn"),
        state=t_state,
        changed_at_ms=fallback_ms,
        project=project,
        name=name,
        labels=labels,
        data=data,
    )


def _event_matches(
    ev: terminal.TerminalEvent,
    *,
    statuses: tuple[str, ...] | None,
    states: tuple[str, ...] | None,
    types: tuple[str, ...] | None,
    projects_filter: tuple[str, ...] | None,
    names: tuple[str, ...] | None,
) -> bool:
    if types is not None and ev.type not in types:
        return False
    if statuses is not None and ev.status not in statuses:
        return False
    if states is not None and ev.state not in states:
        return False
    if projects_filter is not None and ev.project not in projects_filter:
        return False
    if names is not None and ev.name not in names:
        return False
    return True


def _build_events_cli_args(
    *,
    label_pairs: Sequence[str],
    terminal_target: str | None,
    children_of: str | None,
    docs: Sequence[str],
) -> list[str]:
    """仅拼接 `hc events` 真正支持的 CLI 参数（--json / --terminal / --children-of / --label / --doc）。"""
    args = ["events", "--json"]
    if terminal_target is not None:
        args.extend(["--terminal", terminal_target])
    if children_of is not None:
        args.extend(["--children-of", children_of])
    for pair in label_pairs:
        args.extend(["--label", pair])
    for doc_name in docs:
        args.extend(["--doc", doc_name])
    return args


def _read_lines_queued(
    proc: _StreamProcess,
    *,
    deadline: float | None,
    timed_out_flag: list[bool] | None = None,
):
    q: queue.Queue[str | None] = queue.Queue()

    def _pump() -> None:
        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    q.put(raw_line)
        except (OSError, ValueError):
            pass
        finally:
            q.put(None)

    worker = threading.Thread(target=_pump, name="hc-events-reader", daemon=True)
    if hasattr(proc, "attach_reader"):
        proc.attach_reader(worker)
    worker.start()
    while True:
        wait_for: float | None = None
        if deadline is not None:
            wait_for = deadline - time.monotonic()
            if wait_for <= 0:
                if timed_out_flag is not None:
                    timed_out_flag[0] = True
                return
        try:
            line = q.get(timeout=wait_for)
        except queue.Empty:
            if timed_out_flag is not None:
                timed_out_flag[0] = True
            return
        if line is None:
            return
        yield line


def _resolve_children_parent_ids(
    children_of: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    has_label_filter: bool,
) -> set[str]:
    parent_ids: set[str] = {children_of}
    target_machine = children_of.split("/", 1)[0] if "/" in children_of else None
    found_addr = False

    def _add_addr(addr: str) -> None:
        nonlocal found_addr
        parent_ids.add(addr)
        if target_machine is not None and addr.startswith(f"{target_machine}/"):
            parent_ids.add(addr[len(target_machine) + 1 :])
        found_addr = True

    for row in rows:
        if isinstance(row, Mapping) and row.get("name") == children_of and isinstance(row.get("address"), str):
            _add_addr(row["address"])
    if not found_addr and not _NUMERIC_TID_TARGET_RE.match(children_of):
        try:
            parent_raw = _run("get", children_of, "--json", timeout=10)
            parent_obj = json.loads(parent_raw)
            if isinstance(parent_obj, dict) and isinstance(parent_obj.get("address"), str) and parent_obj["address"]:
                _add_addr(parent_obj["address"])
        except (terminal.TerminalError, ValueError, TypeError):
            pass
        if not found_addr and has_label_filter:
            try:
                all_raw = _run("ls", "--all", "--json", timeout=10)
                all_parsed = json.loads(all_raw)
                all_rows = all_parsed.get("terminals")
                if isinstance(all_rows, list):
                    for row in all_rows:
                        if isinstance(row, dict) and row.get("name") == children_of and isinstance(row.get("address"), str):
                            _add_addr(row["address"])
            except (terminal.TerminalError, ValueError, TypeError):
                pass
    return parent_ids


def _fetch_ls_snapshot(
    label_pairs: Sequence[str],
    terminal_target: str | None,
    *,
    children_of: str | None = None,
) -> list[dict[str, Any]]:
    args = ["ls", "--all", "--json"]
    for pair in label_pairs:
        args.extend(["--label", pair])
    raw = _run(*args, timeout=10)
    try:
        parsed = json.loads(raw)
        rows = parsed.get("terminals")
        if not isinstance(rows, list):
            return []
    except (ValueError, TypeError):
        return []
    parent_ids: set[str] = set()
    target_machine: str | None = None
    if children_of is not None:
        if "/" in children_of:
            target_machine = children_of.split("/", 1)[0]
        parent_ids = _resolve_children_parent_ids(
            children_of, rows, has_label_filter=bool(label_pairs)
        )
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        addr = row.get("address")
        if target_machine is not None and (not isinstance(addr, str) or not addr.startswith(f"{target_machine}/")):
            continue
        if terminal_target is not None and addr != terminal_target and row.get("name") != terminal_target:
            continue
        if children_of is not None and "parent" in row and row.get("parent") not in parent_ids:
            continue
        if isinstance(addr, str) and addr and ("labels" not in row or "status" not in row or (children_of is not None and "parent" not in row)):
            try:
                detail_raw = _run("get", addr, "--json", timeout=10)
                detail = json.loads(detail_raw)
            except terminal.TerminalError as exc:
                if exc.kind == "gone":
                    continue
                detail = None
            except (ValueError, TypeError):
                detail = None
            if isinstance(detail, dict):
                if children_of is not None and detail.get("parent") not in parent_ids:
                    continue
                out.append(detail)
                continue
        if children_of is not None and row.get("parent") not in parent_ids:
            continue
        out.append(row)
    return out


def events(
    *,
    label_pairs: Sequence[str] = (),
    terminal_target: str | None = None,
    children_of: str | None = None,
    docs: Sequence[str] = (),
    statuses: tuple[str, ...] | None = None,
    states: tuple[str, ...] | None = None,
    types: tuple[str, ...] | None = None,
    projects_filter: tuple[str, ...] | None = None,
    names: tuple[str, ...] | None = None,
    reconnect: bool = True,
    max_reconnects: int = 10,
    reconnect_delay: float = 0.5,
    timeout: float | None = None,
):
    """包装 `hc events --json`：客户端过滤状态/类型/项目，支持断流重连与快照对齐。

    首次订阅快照仅初始化 `term_cache`，不产出 `created`；此后任何流结束（本端 `timeout` 到点除外）均按
    断流重连并在重连耗尽后抛出 `TerminalError`。
    """
    resolved_terminal: str | None = None
    if terminal_target is not None:
        _, _, resolved_terminal = _resolve_target(terminal_target, allow_remote=True)
    resolved_children: str | None = None
    if children_of is not None:
        _, _, resolved_children = _resolve_target(children_of, allow_remote=True)

    cli_args = _build_events_cli_args(
        label_pairs=label_pairs,
        terminal_target=resolved_terminal,
        children_of=resolved_children,
        docs=docs,
    )
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    term_cache: dict[str, dict[str, Any]] = {}
    has_initialized = False
    reconnects_used = 0
    last_seq: int | None = None

    while True:
        if deadline is not None and time.monotonic() >= deadline:
            return
        proc = _run(*cli_args, stream=True)
        timed_out_flag = [False]
        timed_out_exit = False
        saw_subscribe = False
        got_stream_activity = False
        stream_started_at = time.monotonic()
        rc: int | None = None
        err_text = ""
        try:
            for raw_line in _read_lines_queued(proc, deadline=deadline, timed_out_flag=timed_out_flag):
                text = raw_line.strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except (ValueError, TypeError) as exc:
                    raise terminal.TerminalError(f"hc events: {exc}", kind="error") from exc
                if not isinstance(msg, dict):
                    continue

                if "error" in msg and isinstance(msg["error"], dict):
                    err = msg["error"]
                    data = err.get("data") if isinstance(err.get("data"), dict) else {}
                    hc_kind = data.get("kind") if isinstance(data.get("kind"), str) else None
                    kind, fmt_msg, code = _format_hc_error(
                        hc_kind, str(err.get("message") or hc_kind or "hc events failed"), 1, None
                    )
                    raise terminal.TerminalError(fmt_msg, kind=kind, code=code)

                if not saw_subscribe and "terminals" in msg and "method" not in msg:
                    saw_subscribe = True
                    snap_seq = _int_or_none(msg.get("seq"))
                    if snap_seq is not None:
                        last_seq = snap_seq
                    raw_terms = msg.get("terminals")
                    term_list = raw_terms if isinstance(raw_terms, list) else []
                    if not has_initialized:
                        has_initialized = True
                        for raw_term in term_list:
                            if isinstance(raw_term, Mapping):
                                _snapshot_entry_from_raw(raw_term, term_cache)
                    else:
                        new_cache, reconciled = _reconcile_snapshot(term_cache, term_list, seq=snap_seq)
                        term_cache = new_cache
                        if reconciled:
                            got_stream_activity = True
                            reconnects_used = 0
                        for ev in reconciled:
                            if _event_matches(
                                ev,
                                statuses=statuses,
                                states=states,
                                types=types,
                                projects_filter=projects_filter,
                                names=names,
                            ):
                                yield ev
                    continue

                method = msg.get("method")
                params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
                p_seq = _int_or_none(params.get("seq"))
                if p_seq is not None:
                    last_seq = p_seq
                if method == "heartbeat":
                    got_stream_activity = True
                    reconnects_used = 0
                    continue
                if method == "missed":
                    got_stream_activity = True
                    reconnects_used = 0
                    raw_missed_terms = params.get("terminals")
                    if isinstance(raw_missed_terms, list):
                        latest_rows = [row for row in raw_missed_terms if isinstance(row, Mapping)]
                    else:
                        latest_rows = _fetch_ls_snapshot(
                            label_pairs, resolved_terminal, children_of=resolved_children
                        )
                    new_cache, reconciled = _reconcile_snapshot(term_cache, latest_rows, seq=p_seq or last_seq)
                    term_cache = new_cache
                    for ev in reconciled:
                        if _event_matches(
                            ev,
                            statuses=statuses,
                            states=states,
                            types=types,
                            projects_filter=projects_filter,
                            names=names,
                        ):
                            yield ev
                    continue
                if method == "event":
                    got_stream_activity = True
                    reconnects_used = 0
                    ev = _normalize_event_params(params, term_cache)
                    if ev is not None and _event_matches(
                        ev,
                        statuses=statuses,
                        states=states,
                        types=types,
                        projects_filter=projects_filter,
                        names=names,
                    ):
                        yield ev

            if timed_out_flag[0] or (deadline is not None and time.monotonic() >= deadline):
                timed_out_exit = True
        finally:
            rc, err_text = proc.close()

        if timed_out_exit:
            return

        if saw_subscribe and (got_stream_activity or (time.monotonic() - stream_started_at) >= 0.5):
            reconnects_used = 0

        if rc in (0, None) and not err_text.strip():
            kind, msg_txt, code = "not_running", "hc events stream disconnected", "disconnected"
        else:
            kind, msg_txt, code = _parse_hc_error(err_text, "", rc if rc is not None else 1, None)
        if kind in ("missing", "invalid", "readonly"):
            raise terminal.TerminalError(msg_txt, kind=kind, code=code)
        if not saw_subscribe and not has_initialized:
            raise terminal.TerminalError(msg_txt, kind=kind, code=code)
        if not reconnect or reconnects_used >= max_reconnects:
            raise terminal.TerminalError(msg_txt, kind=kind, code=code)
        reconnects_used += 1
        if reconnect_delay > 0:
            sleep_for = reconnect_delay
            if deadline is not None:
                sleep_for = min(sleep_for, max(0.0, deadline - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)
