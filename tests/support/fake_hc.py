"""测试用的假 `hc`：按资源建模、有状态，只用标准库（#243）。

两种用法：

- 直接跑（`python3 -I tests/support/fake_hc.py <参数…>`）或经 stdin 跑 `connect` NDJSON JSON-RPC 就是假 `hc`。
  状态是一个 JSON 文件，路径在环境变量 `ORCBOARD_FAKE_HC_STATE` 里。
- 被测试 `import` 时，用模块底部的测试辅助函数摆世界、问结果。产品代码不用这些函数。

输出照 `hc 0.1.23` 上只读探测到的字段形状：
- `--version` 不找服务（`tools/doctor.py` 先靠它分「没装」和「没起」），失败规则照常生效。
- 终端进程号严格大于 `4194304`（Linux 最大的 PID）或已在 `add_live_process` 里登记，避免误伤真进程。
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sys
from pathlib import Path

STATE_ENV = "ORCBOARD_FAKE_HC_STATE"
VERSION = "0.1.23"
PID_MAX = 4194304

TERMINAL_STATES = ("live", "finished")
AGENT_STATUSES = ("idle", "working", "done", "blocked", "error")
READ_HOW = ("screen", "history", "stitched")
MACHINE_STATES = ("connecting", "connected", "needs_login", "unreachable", "disabled")
ERROR_CODES = {
    "not_found": 3,
    "needs_target": 7,
    "blocked": 9,
    "status_mismatch": 10,
    "finished": 11,
    "server_not_running": 1,
    "unreachable": 1,
    "invalid": 2,
}


class _CliError(Exception):
    def __init__(self, kind: str, message: str, *, code: int | None = None, hint: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code if code is not None else ERROR_CODES.get(kind, 1)
        self.hint = hint


def _default_state() -> dict:
    return {
        "version": VERSION,
        "core": {"id": "fake-core-1", "name": "fake-hc"},
        "down": False,
        "next_tid": 1,
        "next_pid": PID_MAX + 100,
        "live_pids": [],
        "server_status": {},
        "failures": [],
        "machines": {
            "": {
                "terminals": {},
                "hidden_finished": 0,
            }
        },
        "records": [],
    }


@contextlib.contextmanager
def _locked(path: str | Path, *, write: bool = True):
    p = Path(path)
    if write:
        p.parent.mkdir(parents=True, exist_ok=True)
    mode = "r+" if p.exists() else ("w+" if write else "r")
    if not p.exists() and not write:
        yield _default_state()
        return
    with p.open(mode, encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        fh.seek(0)
        raw = fh.read().strip()
        state = json.loads(raw) if raw else _default_state()
        try:
            yield state
            if write:
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps(state, ensure_ascii=False, indent=2))
                fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _check_pid(state: dict, pid: int | None) -> int | None:
    if pid is None:
        return None
    pid_int = int(pid)
    if pid_int <= PID_MAX and pid_int not in state.get("live_pids", []):
        raise ValueError(f"进程号 {pid_int} 不能小于等于 {PID_MAX}（防止清理测试误杀本机进程）")
    return pid_int


def _alloc_pid(state: dict) -> int:
    pid = int(state.get("next_pid", PID_MAX + 100))
    state["next_pid"] = pid + 1
    return pid


def _split_target(target: str) -> tuple[str, str]:
    text = str(target or "").strip()
    if "/" in text:
        machine, rest = text.split("/", 1)
        return machine, rest
    return "", text


def _ensure_remote_machine(state: dict, machine: str) -> dict:
    if machine not in state["machines"]:
        raise _CliError("not_found", f"machine {machine!r} not found")
    world = state["machines"][machine]
    if machine != "" and world.get("state") != "connected":
        raise _CliError("unreachable", f"machine {machine!r} is {world.get('state', 'unreachable')}")
    return world


def _resolve_terminal(state: dict, target: str) -> tuple[str, str, dict]:
    if not target:
        raise _CliError("needs_target", "missing terminal target")
    machine, ident = _split_target(target)
    if machine:
        world = _ensure_remote_machine(state, machine)
        terms = world["terminals"]
        if ident in terms:
            return machine, ident, terms[ident]
        by_name = [(tid, t) for tid, t in terms.items() if t.get("name") == ident and t.get("state") == "live"]
        if not by_name:
            by_name = [(tid, t) for tid, t in terms.items() if t.get("name") == ident]
        if len(by_name) == 1:
            return machine, by_name[0][0], by_name[0][1]
        if len(by_name) > 1:
            raise _CliError("invalid", f"ambiguous terminal name {target!r}")
        raise _CliError("not_found", f"terminal {target!r} not found")

    local_terms = state["machines"][""]["terminals"]
    if ident in local_terms:
        return "", ident, local_terms[ident]

    matches: list[tuple[str, str, dict]] = []
    for m_name, world in state["machines"].items():
        if m_name != "" and world.get("state") != "connected":
            continue
        for tid, term in world["terminals"].items():
            if term.get("name") == ident:
                matches.append((m_name, tid, term))
    live_matches = [m for m in matches if m[2].get("state") == "live"]
    candidates = live_matches or matches
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise _CliError("invalid", f"ambiguous terminal name {target!r}")
    raise _CliError("not_found", f"terminal {target!r} not found")


def _address(machine: str, tid: str) -> str:
    return f"{machine}/{tid}" if machine else tid


def _terminal_view(machine: str, tid: str, term: dict) -> dict:
    view = {
        "address": _address(machine, tid),
        "argv": list(term.get("argv") or ["zsh"]),
        "cols": int(term.get("cols", 120)),
        "created_ms": int(term.get("created_ms", 1700000000000)),
        "cwd": str(term.get("cwd") or ""),
        "die_with_parent": bool(term.get("die_with_parent", False)),
        "exit_code": term.get("exit_code"),
        "finished_ms": term.get("finished_ms"),
        "foreground": dict(term["foreground"]) if isinstance(term.get("foreground"), dict) else None,
        "identity": str(term.get("identity") or ""),
        "keep": bool(term.get("keep", False)),
        "labels": dict(term.get("labels") or {}),
        "name": term.get("name"),
        "notify": bool(term.get("notify", False)),
        "parent": term.get("parent"),
        "pid": term.get("pid"),
        "reason": term.get("reason"),
        "records": dict(term.get("records") or {}),
        "reported": bool(term.get("reported", term.get("status") is not None)),
        "rm": bool(term.get("rm", False)),
        "rows": int(term.get("rows", 40)),
        "screen": str(term.get("screen_mode") or "exact"),
        "signal": term.get("signal"),
        "state": str(term.get("state") or "live"),
        "status": dict(term["status"]) if isinstance(term.get("status"), dict) else None,
        "status_ms": term.get("status_ms"),
        "template": term.get("template"),
        "title": str(term.get("title") or ""),
        "turn": int(term.get("turn", 0)),
    }
    if view["state"] == "finished":
        view["foreground"] = None
    return view


def _terminal_summary(machine: str, tid: str, term: dict) -> dict:
    status = term.get("status") if isinstance(term.get("status"), dict) else None
    fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else None
    agent = term.get("template") or (status.get("app") if status else None) or (fg.get("name") if fg else None)
    return {
        "address": _address(machine, tid),
        "agent": agent or "",
        "cwd": str(term.get("cwd") or ""),
        "name": term.get("name"),
        "state": str(term.get("state") or "live"),
        "turn": int(term.get("turn", 0)),
    }


def _machine_view(machine: str, world: dict) -> dict:
    return {
        "host": str(world.get("host") or machine),
        "id": str(world.get("id") or f"id-{machine}"),
        "keeps_running_after_logout": world.get("keeps_running_after_logout"),
        "logout_linger_user": world.get("logout_linger_user"),
        "name": machine,
        "session": world.get("session"),
        "since_ms": world.get("since_ms"),
        "state": str(world.get("state") or "connected"),
        "target": str(world.get("target") or machine),
        "temporary": bool(world.get("temporary", False)),
        "version": str(world.get("version") or VERSION),
        "via": bool(world.get("via", False)),
        "why": world.get("why"),
    }


def _match_failure(state: dict, cmd: str, who: str | None = None, machine: str = "") -> dict | None:
    for rule in state.get("failures", []):
        times = rule.get("times")
        if times is not None and int(rule.get("hits", 0)) >= int(times):
            continue
        if rule.get("command") != cmd:
            continue
        if rule.get("machine") is not None and rule.get("machine") != machine:
            continue
        if rule.get("who") is not None and rule.get("who") != who:
            continue
        rule["seen"] = int(rule.get("seen", 0)) + 1
        nth = rule.get("nth")
        if nth is not None and rule["seen"] != int(nth):
            continue
        rule["hits"] = int(rule.get("hits", 0)) + 1
        return rule
    return None


def _raise_for_failure(rule: dict) -> None:
    kind = rule.get("kind") or rule.get("code") or "error"
    msg = rule.get("stderr") or rule.get("message") or f"fake_hc failure: {rule.get('command')}"
    raise _CliError(kind, msg, code=int(rule.get("exit", ERROR_CODES.get(kind, 1))))


def _server_not_running_check(state: dict) -> None:
    if state.get("down"):
        raise _CliError("server_not_running", "hc server is not running", code=1)


def _list_terminals_views(
    state: dict, *, include_all: bool = False, label_filters: dict[str, str] | None = None, full: bool = True
) -> tuple[list[dict], int, list[dict]]:
    hidden_finished = 0
    terminals: list[dict] = []
    machines: list[dict] = []

    ordered_machines = [""] + [m for m in state["machines"] if m != ""]
    for m_name in ordered_machines:
        world = state["machines"][m_name]
        if m_name != "":
            machines.append(_machine_view(m_name, world))
            if world.get("state") != "connected":
                continue
        hidden_finished += int(world.get("hidden_finished", 0))
        for tid, term in world["terminals"].items():
            t_state = term.get("state", "live")
            if t_state == "finished" and not include_all:
                hidden_finished += 1
                continue
            labels = term.get("labels") or {}
            if label_filters and any(labels.get(k) != v for k, v in label_filters.items()):
                continue
            terminals.append(_terminal_view(m_name, tid, term) if full else _terminal_summary(m_name, tid, term))
    return terminals, hidden_finished, machines


def _read_terminal(term: dict, lines: int) -> dict:
    screen = str(term.get("screen_text") or "")
    history = str(term.get("history_text") or "")
    if lines > 0 and history:
        hist_lines = history.splitlines()
        prefix = "\n".join(hist_lines[-lines:])
        text = f"{prefix}\n{screen}" if screen else prefix
    else:
        text = screen
    return {
        "complete": bool(term.get("read_complete", True)),
        "how": str(term.get("read_how") or "screen"),
        "text": text,
        "why": term.get("read_why"),
    }


def _kill_terminal(state: dict, target: str) -> dict:
    machine, tid, term = _resolve_terminal(state, target)
    if term.get("state") == "finished":
        raise _CliError("finished", f"terminal {_address(machine, tid)} has already finished", code=11)
    view = _terminal_view(machine, tid, term)
    view["state"] = "finished"
    view["foreground"] = None
    view["status"] = None
    view["reason"] = "killed"
    state["records"].append({"action": "kill", "machine": machine, "tid": tid, "address": _address(machine, tid)})
    if term.get("rm"):
        del state["machines"][machine]["terminals"][tid]
    else:
        term["state"] = "finished"
        term["foreground"] = None
        term["status"] = None
        term["reason"] = "killed"
    return view


def _rm_terminal(state: dict, target: str) -> dict:
    machine, tid, term = _resolve_terminal(state, target)
    if term.get("state") == "live":
        raise _CliError("blocked", f"terminal {_address(machine, tid)} is still live", code=9)
    addr = _address(machine, tid)
    del state["machines"][machine]["terminals"][tid]
    state["records"].append({"action": "rm", "machine": machine, "tid": tid, "address": addr})
    return {"removed": addr}


def _server_status(state: dict) -> dict:
    live = 0
    finished = 0
    for world in state["machines"].values():
        for term in world["terminals"].values():
            if term.get("state") == "live":
                live += 1
            else:
                finished += 1
    extra = dict(state.get("server_status") or {})
    out = {
        "core": dict(state.get("core") or {"id": "fake-core-1", "name": "fake-hc"}),
        "finished": finished,
        "holder": None,
        "holders": [],
        "installed_by": extra.get("installed_by"),
        "keeps_running_after_logout": extra.get("keeps_running_after_logout"),
        "live": live,
        "logout_linger_user": extra.get("logout_linger_user"),
        "pid": extra.get("pid", PID_MAX + 50),
        "uptime_ms": extra.get("uptime_ms", 10000),
        "version": str(state.get("version") or VERSION),
    }
    return out


def _handle_rpc_request(state: dict, req: dict) -> dict:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}
    rule = _match_failure(state, f"rpc:{method}", who=params.get("terminal"))
    if rule is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32000,
                "data": {"kind": rule.get("kind") or "error"},
                "message": rule.get("stderr") or rule.get("message") or f"fake rpc error for {method}",
            },
        }
    try:
        if method == "terminal.list":
            terminals, hidden_finished, machines = _list_terminals_views(
                state,
                include_all=bool(params.get("all", False)),
                label_filters=params.get("labels") or None,
                full=True,
            )
            result = {
                "hidden_finished": hidden_finished,
                "machines": machines,
                "terminals": terminals,
            }
        elif method == "terminal.get":
            m_name, tid, term = _resolve_terminal(state, str(params.get("terminal") or ""))
            result = _terminal_view(m_name, tid, term)
        elif method == "terminal.read":
            _, _, term = _resolve_terminal(state, str(params.get("terminal") or ""))
            lines = int(params.get("lines") or 0)
            result = _read_terminal(term, lines)
        elif method == "terminal.kill":
            result = _kill_terminal(state, str(params.get("terminal") or ""))
        elif method == "terminal.rm":
            result = _rm_terminal(state, str(params.get("terminal") or ""))
        elif method == "machine.list":
            machines = [_machine_view(m, w) for m, w in state["machines"].items() if m != ""]
            result = {"machines": machines}
        elif method == "server.status":
            result = _server_status(state)
        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except _CliError as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32000,
                "data": {"kind": exc.kind},
                "message": exc.message,
            },
        }


def _parse_flag_pairs(args: list[str], flag: str) -> tuple[list[str], list[str]]:
    values: list[str] = []
    rest: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == flag and i + 1 < len(args):
            values.append(args[i + 1])
            i += 2
        elif arg.startswith(flag + "="):
            values.append(arg.split("=", 1)[1])
            i += 1
        else:
            rest.append(arg)
            i += 1
    return values, rest


def _run_cli(state: dict, argv: list[str]) -> tuple[int, str, str]:
    if not argv:
        return 2, "", "Usage: hc [COMMAND]\n"
    if argv[0] in ("--version", "-V"):
        rule = _match_failure(state, "--version")
        if rule is not None:
            if rule.get("stdout") is not None or rule.get("stderr") is not None:
                return int(rule.get("exit", 0)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
            _raise_for_failure(rule)
        return 0, f"hc {state.get('version', VERSION)}\n", ""

    args = list(argv)
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]
    if not args:
        return 2, "", "Usage: hc [COMMAND]\n"

    cmd = args[0]
    sub = args[1:]

    if cmd == "connect":
        rule = _match_failure(state, "connect")
        if rule is not None:
            if rule.get("stdout") is not None or rule.get("stderr") is not None:
                return int(rule.get("exit", 1)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
            _raise_for_failure(rule)
        _server_not_running_check(state)
        responses: list[str] = []
        raw_in = sys.stdin.read()
        for line in raw_in.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                req = json.loads(stripped)
            except json.JSONDecodeError as exc:
                responses.append(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}))
                continue
            responses.append(json.dumps(_handle_rpc_request(state, req), ensure_ascii=False))
        return 0, ("\n".join(responses) + ("\n" if responses else "")), ""

    _server_not_running_check(state)

    if cmd == "server" and sub[:1] == ["status"]:
        rule = _match_failure(state, "server status")
        if rule is not None:
            if rule.get("stdout") is not None or rule.get("stderr") is not None:
                return int(rule.get("exit", 1)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
            _raise_for_failure(rule)
        payload = _server_status(state)
        return 0, json.dumps(payload, ensure_ascii=False) + "\n", ""

    if cmd == "machine" and sub[:1] == ["ls"]:
        rule = _match_failure(state, "machine ls")
        if rule is not None:
            if rule.get("stdout") is not None or rule.get("stderr") is not None:
                return int(rule.get("exit", 1)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
            _raise_for_failure(rule)
        machines = [_machine_view(m, w) for m, w in state["machines"].items() if m != ""]
        return 0, json.dumps({"machines": machines}, ensure_ascii=False) + "\n", ""

    if cmd == "ls":
        rule = _match_failure(state, "ls")
        if rule is not None:
            if rule.get("stdout") is not None or rule.get("stderr") is not None:
                return int(rule.get("exit", 1)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
            _raise_for_failure(rule)
        include_all = "--all" in sub
        rest = [a for a in sub if a not in ("--all", "--table")]
        raw_labels, rest = _parse_flag_pairs(rest, "--label")
        label_filters: dict[str, str] = {}
        for item in raw_labels:
            if "=" in item:
                k, v = item.split("=", 1)
                label_filters[k] = v
        terminals, hidden_finished, _ = _list_terminals_views(
            state, include_all=include_all, label_filters=label_filters or None, full=False
        )
        return 0, json.dumps({"hidden_finished": hidden_finished, "terminals": terminals}, ensure_ascii=False) + "\n", ""

    if cmd == "get":
        target = sub[0] if sub else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "get", who=target, machine=machine)
        if rule is not None:
            if rule.get("stdout") is not None or rule.get("stderr") is not None:
                return int(rule.get("exit", 1)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
            _raise_for_failure(rule)
        m_name, tid, term = _resolve_terminal(state, target)
        return 0, json.dumps(_terminal_view(m_name, tid, term), ensure_ascii=False) + "\n", ""

    if cmd == "read":
        raw_lines, rest = _parse_flag_pairs(sub, "--lines")
        lines = int(raw_lines[-1]) if raw_lines else 0
        target = rest[0] if rest else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "read", who=target, machine=machine)
        if rule is not None:
            if rule.get("stdout") is not None or rule.get("stderr") is not None:
                return int(rule.get("exit", 1)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
            _raise_for_failure(rule)
        _, _, term = _resolve_terminal(state, target)
        payload = _read_terminal(term, lines)
        if as_json:
            return 0, json.dumps(payload, ensure_ascii=False) + "\n", ""
        return 0, payload["text"] + "\n", ""

    if cmd == "kill":
        target = sub[0] if sub else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "kill", who=target, machine=machine)
        if rule is not None:
            _raise_for_failure(rule)
        view = _kill_terminal(state, target)
        return 0, json.dumps(view, ensure_ascii=False) + "\n", ""

    if cmd == "rm":
        target = sub[0] if sub else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "rm", who=target, machine=machine)
        if rule is not None:
            _raise_for_failure(rule)
        view = _rm_terminal(state, target)
        return 0, json.dumps(view, ensure_ascii=False) + "\n", ""

    raise _CliError("invalid", f"fake_hc: unsupported command {' '.join(argv)}", code=2)


def main(argv: list[str] | None = None) -> int:
    state_path = os.environ.get(STATE_ENV)
    if not state_path:
        sys.stderr.write(json.dumps({"error": {"kind": "server_not_running", "message": f"missing {STATE_ENV}"}}) + "\n")
        return 1
    args = list(sys.argv[1:] if argv is None else argv)
    with _locked(state_path) as state:
        try:
            code, stdout, stderr = _run_cli(state, args)
        except _CliError as exc:
            err_obj = {"error": {"kind": exc.kind, "message": exc.message}}
            if exc.hint:
                err_obj["error"]["hint"] = exc.hint
            code, stdout, stderr = exc.code, "", json.dumps(err_obj, ensure_ascii=False) + "\n"
    if stdout:
        sys.stdout.write(stdout)
    if stderr:
        sys.stderr.write(stderr)
    return code


# ── 测试用的函数 ──────────────────────────────────────────────────────────


def init_state(path: str | Path, *, version: str = VERSION) -> None:
    """初始化一份干净的假 `hc` 状态文件。"""
    p = Path(path)
    if p.exists():
        p.unlink()
    with _locked(p) as state:
        state["version"] = version


def add_machine(
    path: str | Path,
    name: str,
    target: str | None = None,
    *,
    host: str | None = None,
    machine_id: str | None = None,
    version: str = VERSION,
    state: str = "connected",
    why: str | None = None,
) -> None:
    """登记一台远端机器（支持 `connected`/`connecting`/`needs_login`/`unreachable`/`disabled`）。"""
    if not name:
        raise ValueError("machine name cannot be empty")
    if state not in MACHINE_STATES:
        raise ValueError(f"unknown machine state: {state}")
    with _locked(path) as doc:
        existing = doc["machines"].get(name) or {}
        doc["machines"][name] = {
            "host": host or name,
            "id": machine_id or f"machine-{name}",
            "target": target or name,
            "version": version,
            "state": state,
            "why": why,
            "terminals": existing.get("terminals", {}),
            "hidden_finished": existing.get("hidden_finished", 0),
        }


def add_terminal(
    path: str | Path,
    cwd: str,
    *,
    tid: str | None = None,
    name: str | None = None,
    machine: str = "",
    argv: list[str] | None = None,
    template: str | None = None,
    status: str | dict | None = None,
    fg_name: str | None = None,
    fg_argv: list[str] | None = None,
    fg_cwd: str | None = None,
    fg_pid: int | None = None,
    pid: int | None = None,
    title: str = "",
    labels: dict[str, str] | None = None,
    turn: int = 0,
    created_ms: int = 1700000000000,
    screen: str = "",
    history: str = "",
    how: str = "screen",
    complete: bool = True,
    why: str | None = None,
    state: str = "live",
    exit_code: int | None = None,
    reason: str | None = None,
    rm: bool = False,
    keep: bool = False,
    foreground_none: bool = False,
) -> str:
    """添加一台终端（本机或远端），返回完整地址（如 `t1` 或 `box/t1`）。"""
    if state not in TERMINAL_STATES:
        raise ValueError(f"unknown terminal state: {state}")
    with _locked(path) as doc:
        if machine and machine not in doc["machines"]:
            doc["machines"][machine] = {
                "host": machine,
                "id": f"machine-{machine}",
                "target": machine,
                "version": doc.get("version", VERSION),
                "state": "connected",
                "why": None,
                "terminals": {},
                "hidden_finished": 0,
            }
        world = doc["machines"][machine]
        chosen_tid = tid or f"t{doc['next_tid']}"
        if tid is None:
            doc["next_tid"] = int(doc["next_tid"]) + 1
        term_pid = _check_pid(doc, pid) if pid is not None else _alloc_pid(doc)
        if state == "finished":
            foreground = None
            status_obj = None
        else:
            if foreground_none:
                foreground = None
            else:
                use_fg_pid = _check_pid(doc, fg_pid) if fg_pid is not None else (term_pid if fg_name is None else _alloc_pid(doc))
                foreground = {
                    "pid": use_fg_pid,
                    "name": fg_name or (Path(argv[0]).name if argv else "zsh"),
                    "argv": list(fg_argv or argv or ["zsh"]),
                    "cwd": fg_cwd if fg_cwd is not None else str(cwd),
                }
            if isinstance(status, str):
                if status not in AGENT_STATUSES:
                    raise ValueError(f"unknown status: {status}")
                status_obj = {"state": status}
                if template:
                    status_obj["app"] = template
            elif isinstance(status, dict):
                status_obj = dict(status)
            else:
                status_obj = None

        world["terminals"][chosen_tid] = {
            "argv": list(argv or ["zsh"]),
            "cols": 120,
            "created_ms": int(created_ms),
            "cwd": str(cwd),
            "exit_code": exit_code,
            "finished_ms": int(created_ms) + 1000 if state == "finished" else None,
            "foreground": foreground,
            "identity": "hc 0.1.23",
            "keep": keep,
            "labels": {str(k): str(v) for k, v in (labels or {}).items()},
            "name": name,
            "pid": term_pid if state == "live" else None,
            "reason": reason,
            "rm": rm,
            "rows": 40,
            "state": state,
            "status": status_obj,
            "status_ms": int(created_ms) if status_obj else None,
            "template": template,
            "title": title,
            "turn": int(turn),
            "screen_text": screen,
            "history_text": history,
            "read_how": how,
            "read_complete": complete,
            "read_why": why,
        }
        return _address(machine, chosen_tid)


def add_failure(
    path: str | Path,
    *,
    command: str,
    who: str | None = None,
    nth: int | None = None,
    kind: str | None = None,
    code: str | None = None,
    stdout: str | None = None,
    stderr: str | None = None,
    exit: int = 1,
    times: int | None = None,
    machine: str | None = None,
) -> None:
    """添加一次/多次命令失败规则（如 `command="connect"`、`command="rpc:terminal.list"` 等）。"""
    with _locked(path) as doc:
        doc["failures"].append(
            {
                "command": command,
                "who": who,
                "nth": nth,
                "kind": kind or code,
                "stdout": stdout,
                "stderr": stderr,
                "exit": int(exit),
                "times": times,
                "machine": machine,
                "seen": 0,
                "hits": 0,
            }
        )


def set_down(path: str | Path, down: bool = True) -> None:
    """设「服务没起」：`--version` 外的所有命令报 server_not_running。"""
    with _locked(path) as doc:
        doc["down"] = bool(down)


def set_server_status(path: str | Path, **kwargs) -> None:
    """覆盖 `hc server status` 返回的部分字段（如 `keeps_running_after_logout`、`pid`）。"""
    with _locked(path) as doc:
        doc["server_status"].update(kwargs)


def add_live_process(path: str | Path, pid: int) -> None:
    """登记一个测试自己起的子进程 PID，允许在终端状态中出现。"""
    with _locked(path) as doc:
        pids = set(doc.get("live_pids", []))
        pids.add(int(pid))
        doc["live_pids"] = sorted(pids)


def load(path: str | Path) -> dict:
    """读出整个状态。"""
    with _locked(path, write=False) as doc:
        return doc


def killed(path: str | Path) -> list[dict]:
    """记录下来的 `kill` 动作，依次。"""
    with _locked(path, write=False) as doc:
        return [r for r in doc["records"] if r.get("action") == "kill"]


def removed(path: str | Path) -> list[dict]:
    """记录下来的 `rm` 动作，依次。"""
    with _locked(path, write=False) as doc:
        return [r for r in doc["records"] if r.get("action") == "rm"]


def install_fake_hc(path: str | Path) -> Path:
    """把假 `hc` 装到以后每次 `run` 的 PATH 上，返回装它的目录。"""
    from . import run

    return run.install_fake("hc", Path(__file__), STATE_ENV, path)


if __name__ == "__main__":
    sys.exit(main())
