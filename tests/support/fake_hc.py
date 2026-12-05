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
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STATE_ENV = "ORCBOARD_FAKE_HC_STATE"
VERSION = "0.1.23"
PID_MAX = 4194304

TERMINAL_STATES = ("live", "finished")
AGENT_STATUSES = ("idle", "working", "done", "blocked", "error")
AGENT_EXES = frozenset({"claude", "codex", "gemini", "opencode", "agy", "agy-swap"})
HC_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}\Z")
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
    "invalid_params": 2,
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
        "core_env": {},
        "exec_argv": False,
        "next_tid": 1,
        "next_pid": PID_MAX + 100,
        "event_seq": 0,
        "events": [],
        "event_follow": False,
        "event_scripts": [],
        "live_pids": [],
        "server_status": {},
        "failures": [],
        "reactions": [],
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
    if not p.exists() and not write:
        yield _default_state()
        return
    if write:
        p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(f"{p.name}.lock")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            raw = p.read_text(encoding="utf-8").strip() if p.exists() else ""
            state = json.loads(raw) if raw else _default_state()
            yield state
            if write:
                payload = json.dumps(state, ensure_ascii=False, indent=2)
                fd, tmp_name = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tmp_fh:
                        tmp_fh.write(payload)
                        tmp_fh.flush()
                    os.replace(tmp_name, p)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp_name)
                    raise
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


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
    summary = {
        "address": _address(machine, tid),
        "agent": agent or "",
        "cwd": str(term.get("cwd") or ""),
        "name": term.get("name"),
        "state": str(term.get("state") or "live"),
        "turn": int(term.get("turn", 0)),
    }
    if term.get("parent") is not None:
        summary["parent"] = term.get("parent")
    return summary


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
    complete = bool(term.get("read_complete", True))
    how = str(term.get("read_how") or "screen")
    if lines > 0 and history:
        hist_lines = history.splitlines()
        history_limit = term.get("history_limit")
        if history_limit is not None:
            limit = max(0, int(history_limit))
            if lines > limit and len(hist_lines) > limit:
                complete = False
            hist_lines = hist_lines[-limit:] if limit > 0 else []
        prefix = "\n".join(hist_lines[-lines:])
        text = f"{prefix}\n{screen}" if screen else prefix
        if how == "screen":
            how = "history"
    else:
        text = screen
    return {
        "complete": complete,
        "how": how,
        "text": text,
        "why": term.get("read_why"),
    }


def _append_event(state: dict, *, ev_type: str, addr: str | None, data: dict | None = None) -> int:
    seq = int(state.get("event_seq", 0)) + 1
    state["event_seq"] = seq
    entry: dict[str, object] = {
        "seq": seq,
        "type": ev_type,
        "data": dict(data or {}),
    }
    if addr is not None:
        entry["terminal"] = addr
    state.setdefault("events", []).append(entry)
    return seq


def _kill_terminal(state: dict, target: str) -> dict:
    machine, tid, term = _resolve_terminal(state, target)
    if term.get("state") == "finished":
        raise _CliError("finished", f"terminal {_address(machine, tid)} has already finished", code=11)
    addr = _address(machine, tid)
    view = _terminal_view(machine, tid, term)
    view["state"] = "finished"
    view["foreground"] = None
    view["status"] = None
    view["reason"] = "killed"
    state["records"].append({"action": "kill", "machine": machine, "tid": tid, "address": addr})
    finished_ms = int(term.get("created_ms", 1700000000000)) + 600
    if term.get("rm"):
        del state["machines"][machine]["terminals"][tid]
        _append_event(
            state,
            ev_type="finished",
            addr=addr,
            data={"exit_code": None, "finished_ms": finished_ms, "reason": "killed", "signal": "SIGTERM"},
        )
        _append_event(state, ev_type="removed", addr=addr, data={})
    else:
        term["state"] = "finished"
        term["foreground"] = None
        term["status"] = None
        term["reason"] = "killed"
        term["finished_ms"] = finished_ms
        _append_event(
            state,
            ev_type="finished",
            addr=addr,
            data={"exit_code": None, "finished_ms": finished_ms, "reason": "killed", "signal": "SIGTERM"},
        )
    return view


def _rm_terminal(state: dict, target: str) -> dict:
    machine, tid, term = _resolve_terminal(state, target)
    if term.get("state") == "live":
        raise _CliError("blocked", f"terminal {_address(machine, tid)} is still live", code=9)
    addr = _address(machine, tid)
    del state["machines"][machine]["terminals"][tid]
    state["records"].append({"action": "rm", "machine": machine, "tid": tid, "address": addr})
    _append_event(state, ev_type="removed", addr=addr, data={})
    return {"removed": addr}


def _set_term_status(
    term: dict,
    status: str | None,
    *,
    state: dict | None = None,
    addr: str | None = None,
) -> None:
    prev = term.get("status")
    prev_state = prev.get("state") if isinstance(prev, dict) else None
    turned = prev_state == "working" and status != "working"
    if turned:
        term["turn"] = int(term.get("turn", 0)) + 1
    if status is None:
        term["status"] = None
        term["reported"] = False
        if state is not None and addr:
            _append_event(
                state,
                ev_type="status",
                addr=addr,
                data={"reported": False, "status": None, "status_ms": term.get("status_ms")},
            )
            if turned:
                _append_event(state, ev_type="turn", addr=addr, data={"state": None, "turn": term["turn"]})
        return
    if status not in AGENT_STATUSES:
        raise ValueError(f"unknown status: {status}")
    existing = dict(prev) if isinstance(prev, dict) else {}
    existing["state"] = status
    term["status"] = existing
    term["reported"] = True
    prev_ms = int(term.get("status_ms") or term.get("created_ms") or 1700000000000)
    term["status_ms"] = prev_ms + 10
    if state is not None and addr:
        _append_event(
            state,
            ev_type="status",
            addr=addr,
            data={"records": dict(term.get("records") or {}), "reported": True, "status": dict(existing), "status_ms": term["status_ms"]},
        )
        if turned:
            _append_event(state, ev_type="turn", addr=addr, data={"state": status, "turn": term["turn"]})


def _reaction_matches(who: str | None, machine: str, tid: str, term: dict) -> bool:
    if who is None:
        return True
    addr = _address(machine, tid)
    return who in (tid, addr, term.get("name"))


def _react(
    state: dict,
    trigger: str,
    machine: str,
    tid: str,
    execs: list[tuple[list[str], str]],
    *,
    key: str | None = None,
    stdin_text: str = "",
) -> dict:
    world = state["machines"][machine]
    term = world["terminals"].get(tid)
    if term is None:
        return {}
    meta: dict = {}
    for reaction in state.setdefault("reactions", []):
        if reaction.get("on") != trigger:
            continue
        if reaction.get("machine", "") not in ("", machine):
            continue
        if not _reaction_matches(reaction.get("who"), machine, tid, term):
            continue
        if reaction.get("key") != key:
            continue
        step_no = int(reaction.get("done", 0))
        steps = reaction.get("then") or ()
        if step_no >= len(steps):
            continue
        reaction["done"] = step_no + 1
        step = steps[step_no]
        addr = _address(machine, tid)
        if "status" in step:
            _set_term_status(term, step["status"], state=state, addr=addr)
        if "turn" in step and step["turn"] is not None:
            term["turn"] = int(step["turn"])
            _append_event(state, ev_type="turn", addr=addr, data={"state": (term.get("status") or {}).get("state"), "turn": term["turn"]})
        if "turn_delta" in step and step["turn_delta"] is not None:
            term["turn"] = int(term.get("turn", 0)) + int(step["turn_delta"])
            _append_event(state, ev_type="turn", addr=addr, data={"state": (term.get("status") or {}).get("state"), "turn": term["turn"]})
        if "screen" in step and step["screen"] is not None:
            term["screen_text"] = str(step["screen"])
        if "history" in step and step["history"] is not None:
            term["history_text"] = str(step["history"])
        if "complete" in step and step["complete"] is not None:
            term["read_complete"] = bool(step["complete"])
        if "why" in step:
            term["read_why"] = step["why"]
        if "history_limit" in step:
            term["history_limit"] = step["history_limit"]
        if "labels" in step and isinstance(step["labels"], dict):
            lbl = term.setdefault("labels", {})
            for k, v in step["labels"].items():
                if v == "":
                    lbl.pop(k, None)
                else:
                    lbl[str(k)] = str(v)
            _append_event(state, ev_type="labels", addr=addr, data={"labels": dict(lbl)})
        if "started" in step:
            meta["started"] = step["started"]
        if step.get("state") == "finished":
            term["state"] = "finished"
            term["foreground"] = None
            term["status"] = None
            term["reason"] = step.get("reason", "exited")
            term["exit_code"] = step.get("exit_code", 0)
            term["signal"] = step.get("signal")
            term["finished_ms"] = int(term.get("created_ms", 1700000000000)) + 500
            _append_event(
                state,
                ev_type="finished",
                addr=addr,
                data={
                    "exit_code": term["exit_code"],
                    "finished_ms": term["finished_ms"],
                    "reason": term["reason"],
                    "signal": term["signal"],
                },
            )
            if term.get("rm"):
                world["terminals"].pop(tid, None)
                _append_event(state, ev_type="removed", addr=addr, data={})
        if step.get("exec"):
            execs.append(([str(part) for part in step["exec"]], stdin_text))
    return meta


def _live_name_taken(world: dict, name: str) -> bool:
    return any(t.get("state", "live") == "live" and t.get("name") == name for t in world["terminals"].values())


def _is_agent_run(argv: list[str], labels: dict[str, str]) -> tuple[bool, str | None]:
    kind = labels.get("orc.kind")
    if isinstance(kind, str) and kind.strip():
        return True, kind.strip()
    if argv:
        base = Path(argv[0]).name
        if base.endswith(".exe"):
            base = base[:-4]
        if base in AGENT_EXES:
            return True, ("agy" if base == "agy-swap" else base)
    return False, None


def _run_terminal(state: dict, params: dict, execs: list[tuple[list[str], str]]) -> dict:
    machine = str(params.get("on") or "")
    world = _ensure_remote_machine(state, machine)
    raw_argv = params.get("argv")
    if raw_argv is None:
        argv = []
    elif isinstance(raw_argv, list) and all(isinstance(x, str) for x in raw_argv):
        argv = list(raw_argv)
    else:
        raise _CliError("invalid_params", "argv must be a list of strings", code=2)

    line = params.get("line")
    if line is not None and not isinstance(line, str):
        raise _CliError("invalid_params", "line must be a string", code=2)

    raw_labels = params.get("labels") or {}
    if not isinstance(raw_labels, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw_labels.items()):
        raise _CliError("invalid_params", "labels must be string->string", code=2)
    labels = {k: v for k, v in raw_labels.items() if v != ""}

    raw_env = params.get("env") or {}
    if not isinstance(raw_env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()):
        raise _CliError("invalid_params", "env must be string->string", code=2)
    env = dict(state.get("core_env") or {})
    env.update(raw_env)

    name = params.get("name")
    if name is not None:
        if not isinstance(name, str) or not HC_NAME_RE.match(name):
            raise _CliError("invalid_params", f"invalid terminal name: {name!r}", code=2)
        if _live_name_taken(world, name):
            raise _CliError("name_taken", f"terminal name {name!r} is already taken", code=1)

    cwd = str(params.get("cwd") or os.getcwd())
    no_parent = bool(params.get("no_parent", False))
    parent = None if no_parent else (params.get("parent") or params.get("caller") or os.environ.get("HC_TERMINAL_ID") or None)
    no_notify = bool(params.get("no_notify", False))
    outlive_parent = bool(params.get("outlive_parent", False))
    keep = bool(params.get("keep", False))
    rm = bool(params.get("rm", False))
    wait = bool(params.get("wait", False))

    while f"t{state['next_tid']}" in world["terminals"]:
        state["next_tid"] = int(state["next_tid"]) + 1
    tid = f"t{state['next_tid']}"
    state["next_tid"] = int(state["next_tid"]) + 1
    term_pid = _alloc_pid(state)
    eff_argv = argv if argv else (["sh", "-c", line] if line else ["zsh"])
    is_agent, detected_kind = _is_agent_run(eff_argv, labels)
    status_obj = {"state": "idle"} if is_agent else None
    fg_name = Path(eff_argv[0]).name if eff_argv else "zsh"
    created_ms = 1700000000000 + int(state["next_tid"]) * 10

    term = {
        "argv": eff_argv,
        "cols": 200,
        "created_ms": created_ms,
        "cwd": cwd,
        "die_with_parent": False,
        "env": env,
        "exit_code": None,
        "finished_ms": None,
        "foreground": {
            "pid": term_pid,
            "name": fg_name,
            "argv": list(eff_argv),
            "cwd": cwd,
        },
        "identity": f"hc {state.get('version', VERSION)}",
        "keep": keep,
        "labels": labels,
        "name": name,
        "no_parent": no_parent,
        "notify": not no_notify,
        "outlive_parent": outlive_parent,
        "parent": parent,
        "pid": term_pid,
        "reason": None,
        "records": {},
        "reported": is_agent,
        "rm": rm,
        "rows": 120,
        "screen_mode": "exact",
        "signal": None,
        "state": "live",
        "status": status_obj,
        "status_ms": created_ms if status_obj else None,
        "template": detected_kind,
        "title": "",
        "turn": 0,
        "screen_text": "",
        "history_text": "",
        "history_limit": None,
        "read_how": "screen",
        "read_complete": True,
        "read_why": None,
    }
    world["terminals"][tid] = term
    addr = _address(machine, tid)
    _append_event(state, ev_type="created", addr=addr, data=_terminal_view(machine, tid, term))
    if isinstance(term.get("foreground"), dict):
        _append_event(state, ev_type="foreground", addr=addr, data=dict(term["foreground"]))
    state["records"].append(
        {
            "action": "run",
            "machine": machine,
            "tid": tid,
            "address": addr,
            "name": name,
            "argv": list(argv),
            "line": line,
            "cwd": cwd,
            "env": dict(raw_env),
            "labels": dict(labels),
            "no_parent": no_parent,
            "parent": parent,
            "no_notify": no_notify,
            "outlive_parent": outlive_parent,
            "keep": keep,
            "rm": rm,
            "wait": wait,
            "timeout": params.get("timeout"),
        }
    )
    _react(state, "run", machine, tid, execs)
    if state.get("exec_argv") and term.get("state") != "finished":
        try:
            proc = subprocess.run(
                eff_argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            out_text = (proc.stdout or "") + (proc.stderr or "")
            exit_code_run = proc.returncode
        except OSError as exc:
            out_text = str(exc) + "\n"
            exit_code_run = 127
        rows = int(term.get("rows", 120))
        all_lines = out_text.splitlines()
        if len(all_lines) > rows:
            term["history_text"] = "\n".join(all_lines[:-rows]) + "\n"
            term["screen_text"] = "\n".join(all_lines[-rows:]) + ("\n" if out_text.endswith("\n") else "")
        else:
            term["history_text"] = ""
            term["screen_text"] = out_text
        term["state"] = "finished"
        term["foreground"] = None
        term["status"] = None
        term["exit_code"] = exit_code_run
        term["reason"] = "exited"
        term["finished_ms"] = created_ms + 50
        _append_event(
            state,
            ev_type="finished",
            addr=addr,
            data={"exit_code": exit_code_run, "finished_ms": term["finished_ms"], "reason": "exited", "signal": None},
        )
        if term.get("rm"):
            world["terminals"].pop(tid, None)
            _append_event(state, ev_type="removed", addr=addr, data={})
    view = _terminal_view(machine, tid, term)
    if wait:
        view["output"] = _read_terminal(term, 0)["text"]
    return view


def _send_terminal(
    state: dict,
    target: str,
    text: str,
    *,
    force: bool = False,
    if_status: str | None = None,
    wait: bool = False,
    execs: list[tuple[list[str], str]],
) -> dict:
    if not isinstance(text, str):
        raise _CliError("invalid_params", "text must be a string", code=2)
    machine, tid, term = _resolve_terminal(state, target)
    addr = _address(machine, tid)
    if term.get("state") == "finished":
        raise _CliError("finished", f"terminal {addr} has already finished", code=11)
    status_obj = term.get("status") if isinstance(term.get("status"), dict) else None
    cur_status = status_obj.get("state") if status_obj else None
    if cur_status == "blocked" and not force:
        raise _CliError("blocked", f"terminal {addr} is blocked", code=9)
    if if_status is not None and cur_status != if_status:
        raise _CliError("status_mismatch", f"terminal {addr} status is {cur_status!r}, not {if_status!r}", code=10)

    turn_at_delivery = int(term.get("turn", 0))
    state["records"].append(
        {
            "action": "send",
            "machine": machine,
            "tid": tid,
            "address": addr,
            "name": term.get("name"),
            "text": text,
            "force": bool(force),
            "if": if_status,
            "wait": bool(wait),
        }
    )
    meta = _react(state, "send", machine, tid, execs, stdin_text=text)
    after_obj = term.get("status") if isinstance(term.get("status"), dict) else None
    after_status = after_obj.get("state") if after_obj else None
    if "started" in meta:
        started = meta["started"]
    elif term.get("reported", after_obj is not None):
        started = after_status == "working"
    else:
        started = None
    return {
        "started": started,
        "status": cur_status,
        "turn": turn_at_delivery,
        "wait": None,
    }


def _keys_terminal(state: dict, target: str, keys: list[str], *, execs: list[tuple[list[str], str]]) -> dict:
    if (
        not isinstance(keys, list)
        or not keys
        or not all(isinstance(k, str) and k and not any(ch.isspace() for ch in k) for k in keys)
    ):
        raise _CliError("invalid_params", "invalid keys", code=2)
    machine, tid, term = _resolve_terminal(state, target)
    addr = _address(machine, tid)
    if term.get("state") == "finished":
        raise _CliError("finished", f"terminal {addr} has already finished", code=11)
    state["records"].append(
        {
            "action": "keys",
            "machine": machine,
            "tid": tid,
            "address": addr,
            "name": term.get("name"),
            "keys": list(keys),
        }
    )
    for k in dict.fromkeys(keys):
        _react(state, "keys", machine, tid, execs, key=k)
    _react(state, "keys", machine, tid, execs, key=None)
    status_obj = term.get("status") if isinstance(term.get("status"), dict) else None
    return {
        "status": status_obj.get("state") if status_obj else None,
        "turn": int(term.get("turn", 0)),
    }


def _wait_terminal(
    state: dict,
    target: str,
    *,
    timeout: object = None,
    execs: list[tuple[list[str], str]],
) -> dict:
    machine, tid, term = _resolve_terminal(state, target)
    addr = _address(machine, tid)
    state["records"].append(
        {
            "action": "wait",
            "machine": machine,
            "tid": tid,
            "address": addr,
            "name": term.get("name"),
            "timeout": timeout,
        }
    )
    _react(state, "wait", machine, tid, execs)
    _react(state, "poll", machine, tid, execs)
    if term.get("state") == "finished":
        return {
            "terminal": addr,
            "ended": True,
            "reason": "exit",
            "status": None,
            "exit_code": term.get("exit_code"),
            "signal": term.get("signal"),
            "turn": int(term.get("turn", 0)),
            "children": [],
        }
    status_obj = term.get("status") if isinstance(term.get("status"), dict) else None
    cur_status = status_obj.get("state") if status_obj else None
    if cur_status in ("working", None):
        return {
            "terminal": addr,
            "ended": False,
            "reason": "timeout",
            "status": cur_status,
            "turn": int(term.get("turn", 0)),
            "children": [],
        }
    return {
        "terminal": addr,
        "ended": True,
        "reason": "status",
        "status": cur_status,
        "turn": int(term.get("turn", 0)),
        "children": [],
    }


def _label_terminal(state: dict, target: str, labels: dict) -> dict:
    if not isinstance(labels, dict) or not labels:
        raise _CliError("invalid_params", "labels must be a non-empty object", code=2)
    for k, v in labels.items():
        if not isinstance(k, str) or not k or any(ch.isspace() for ch in k) or "=" in k or "\n" in k or "\r" in k:
            raise _CliError("invalid_params", f"invalid label key: {k!r}", code=2)
        if not isinstance(v, str) or "\n" in v or "\r" in v:
            raise _CliError("invalid_params", f"invalid label value for {k!r}", code=2)
    machine, tid, term = _resolve_terminal(state, target)
    addr = _address(machine, tid)
    lbl = term.setdefault("labels", {})
    for k, v in labels.items():
        if v == "":
            lbl.pop(k, None)
        else:
            lbl[k] = v
    _append_event(state, ev_type="labels", addr=addr, data={"labels": dict(lbl)})
    state["records"].append(
        {
            "action": "label",
            "machine": machine,
            "tid": tid,
            "address": addr,
            "name": term.get("name"),
            "labels": dict(labels),
        }
    )
    return _terminal_view(machine, tid, term)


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


def _record_rule_sleep(rule: dict, delays: list[float] | None) -> None:
    if delays is None:
        return
    raw = rule.get("sleep")
    if raw is not None:
        delay = float(raw)
        if delay > 0:
            delays.append(delay)


def _apply_cli_failure(
    rule: dict, delays: list[float] | None, *, default_exit: int = 1
) -> tuple[int, str, str]:
    _record_rule_sleep(rule, delays)
    if rule.get("stdout") is not None or rule.get("stderr") is not None:
        return int(rule.get("exit", default_exit)), str(rule.get("stdout") or ""), str(rule.get("stderr") or "")
    _raise_for_failure(rule)
    raise AssertionError("unreachable")


def _handle_rpc_request(
    state: dict,
    req: dict,
    execs: list[tuple[list[str], str]],
    delays: list[float] | None = None,
) -> dict:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}
    raw_target = params.get("terminal")
    target_str = str(raw_target or "")
    target_machine, _ = _split_target(target_str) if raw_target is not None else (str(params.get("on") or ""), "")
    who = target_str if raw_target is not None else (params.get("name") if isinstance(params.get("name"), str) else None)
    rule = _match_failure(state, f"rpc:{method}", who=who, machine=target_machine)
    if rule is not None:
        _record_rule_sleep(rule, delays)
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
            m_name, tid, term = _resolve_terminal(state, target_str)
            _react(state, "poll", m_name, tid, execs)
            result = _terminal_view(m_name, tid, term)
        elif method == "terminal.read":
            _, _, term = _resolve_terminal(state, target_str)
            lines = int(params.get("lines") or 0)
            result = _read_terminal(term, lines)
        elif method == "terminal.run":
            result = _run_terminal(state, params, execs)
        elif method == "terminal.send":
            result = _send_terminal(
                state,
                target_str,
                params.get("text"),
                force=bool(params.get("force", False)),
                if_status=params.get("if"),
                wait=bool(params.get("wait", False)),
                execs=execs,
            )
        elif method == "terminal.keys":
            result = _keys_terminal(state, target_str, params.get("keys"), execs=execs)
        elif method == "terminal.wait":
            result = _wait_terminal(state, target_str, timeout=params.get("timeout"), execs=execs)
        elif method == "terminal.label":
            result = _label_terminal(state, target_str, params.get("labels"))
        elif method == "terminal.kill":
            result = _kill_terminal(state, target_str)
        elif method == "terminal.rm":
            result = _rm_terminal(state, target_str)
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


def _parse_kv_pairs(items: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise _CliError("invalid_params", f"expected KEY=VALUE, got {item!r}", code=2)
        k, v = item.split("=", 1)
        out[k] = v
    return out


def _parse_run_cli(sub: list[str]) -> dict:
    labels: list[str] = []
    pos: list[str] = []
    opts: dict[str, object] = {}
    i = 0
    while i < len(sub):
        arg = sub[i]
        if arg == "--":
            pos.extend(sub[i + 1 :])
            break
        if arg in ("--no-parent", "--no-notify", "--outlive-parent", "--rm", "--keep", "--bg"):
            opts[arg[2:].replace("-", "_")] = True
            i += 1
        elif arg == "--label" and i + 1 < len(sub):
            labels.append(sub[i + 1])
            i += 2
        elif arg.startswith("--label="):
            labels.append(arg.split("=", 1)[1])
            i += 1
        elif arg in ("--name", "--cwd", "--on", "--parent", "--timeout") and i + 1 < len(sub):
            opts[arg[2:]] = sub[i + 1]
            i += 2
        elif any(arg.startswith(p) for p in ("--name=", "--cwd=", "--on=", "--parent=", "--timeout=")):
            k, v = arg.split("=", 1)
            opts[k[2:]] = v
            i += 1
        else:
            pos.extend(sub[i:])
            break
    timeout_raw = opts.get("timeout")
    timeout_val = float(timeout_raw) if timeout_raw is not None else None
    return {
        "argv": pos,
        "cwd": opts.get("cwd"),
        "labels": _parse_kv_pairs(labels),
        "name": opts.get("name"),
        "no_notify": bool(opts.get("no_notify", False)),
        "no_parent": bool(opts.get("no_parent", False)),
        "on": opts.get("on"),
        "outlive_parent": bool(opts.get("outlive_parent", False)),
        "parent": opts.get("parent"),
        "keep": bool(opts.get("keep", False)),
        "rm": bool(opts.get("rm", False)),
        "wait": not bool(opts.get("bg", False)),
        "timeout": timeout_val,
    }


def _parse_events_cli(sub: list[str]) -> dict:
    terminal_target: str | None = None
    children_of: str | None = None
    label_pairs: list[str] = []
    docs: list[str] = []
    i = 0
    while i < len(sub):
        arg = sub[i]
        if arg == "--terminal":
            if i + 1 >= len(sub):
                raise _CliError("invalid_params", "missing value for --terminal", code=2)
            terminal_target = sub[i + 1]
            i += 2
        elif arg.startswith("--terminal="):
            terminal_target = arg.split("=", 1)[1]
            i += 1
        elif arg == "--children-of":
            if i + 1 >= len(sub):
                raise _CliError("invalid_params", "missing value for --children-of", code=2)
            children_of = sub[i + 1]
            i += 2
        elif arg.startswith("--children-of="):
            children_of = arg.split("=", 1)[1]
            i += 1
        elif arg == "--label":
            if i + 1 >= len(sub):
                raise _CliError("invalid_params", "missing value for --label", code=2)
            label_pairs.append(sub[i + 1])
            i += 2
        elif arg.startswith("--label="):
            label_pairs.append(arg.split("=", 1)[1])
            i += 1
        elif arg == "--doc":
            if i + 1 >= len(sub):
                raise _CliError("invalid_params", "missing value for --doc", code=2)
            docs.append(sub[i + 1])
            i += 2
        elif arg.startswith("--doc="):
            docs.append(arg.split("=", 1)[1])
            i += 1
        else:
            raise _CliError("invalid_params", f"unexpected argument {arg!r} found", code=2)
    return {
        "terminal": terminal_target,
        "children_of": children_of,
        "labels": _parse_kv_pairs(label_pairs),
        "docs": docs,
    }


def _children_of_matches(state: dict, m_name: str, term: dict | None, children_of: str | None) -> bool:
    if not children_of:
        return True
    if not isinstance(term, dict):
        return False
    parent = term.get("parent")
    if parent == children_of:
        return True
    with contextlib.suppress(_CliError):
        p_machine, p_tid, _ = _resolve_terminal(state, children_of)
        if p_machine == m_name and parent in (p_tid, _address(p_machine, p_tid)):
            return True
    return False


def _filter_terminals_for_events(state: dict, opts: dict) -> list[dict]:
    term_filter = opts.get("terminal")
    children_of = opts.get("children_of")
    label_filters = opts.get("labels") or {}
    docs = opts.get("docs") or ()
    if docs and not term_filter and not children_of and not label_filters:
        return []
    out: list[dict] = []
    for m_name, world in state["machines"].items():
        if m_name != "" and world.get("state") != "connected":
            continue
        for tid, term in world["terminals"].items():
            addr = _address(m_name, tid)
            if term_filter and term_filter not in (tid, addr, term.get("name")):
                continue
            if not _children_of_matches(state, m_name, term, children_of):
                continue
            labels = term.get("labels") or {}
            if label_filters and any(labels.get(k) != v for k, v in label_filters.items()):
                continue
            out.append(_terminal_view(m_name, tid, term))
    return out


def _apply_event_mutations(state: dict, mutations: list[dict]) -> None:
    for mut in mutations:
        op = mut.get("op")
        if op == "set_status":
            m_res, tid_res, term = _resolve_terminal(state, mut["who"])
            addr = _address(m_res, tid_res)
            _set_term_status(term, mut.get("status"), state=state, addr=addr)
        elif op == "finish":
            finish_in_state(
                state,
                mut["who"],
                exit_code=mut.get("exit_code", 0),
                reason=mut.get("reason", "exited"),
                signal=mut.get("signal"),
            )
        elif op == "add_terminal":
            m = str(mut.get("machine") or "")
            world = state["machines"].setdefault(m, {"terminals": {}, "hidden_finished": 0})
            tid = str(mut["tid"])
            term = {
                "argv": list(mut.get("argv") or ["claude"]),
                "cols": 120,
                "created_ms": 1700000001000,
                "cwd": str(mut.get("cwd") or os.getcwd()),
                "die_with_parent": False,
                "env": {},
                "exit_code": None,
                "finished_ms": None,
                "foreground": None,
                "identity": f"hc {state.get('version', VERSION)}",
                "keep": False,
                "labels": dict(mut.get("labels") or {}),
                "name": mut.get("name"),
                "notify": False,
                "parent": mut.get("parent"),
                "pid": _alloc_pid(state),
                "reason": None,
                "records": {},
                "reported": mut.get("status") is not None,
                "rm": bool(mut.get("rm", False)),
                "rows": 40,
                "screen_mode": "exact",
                "signal": None,
                "state": "live",
                "status": {"state": mut["status"]} if mut.get("status") else None,
                "status_ms": mut.get("status_ms") or (1700000001000 if mut.get("status") else None),
                "template": mut.get("template") or "claude",
                "title": str(mut.get("title") or ""),
                "turn": int(mut.get("turn", 0)),
                "screen_text": "",
                "history_text": "",
                "read_how": "screen",
                "read_complete": True,
                "read_why": None,
            }
            world["terminals"][tid] = term
        elif op == "rm":
            m_name, tid, _ = _resolve_terminal(state, mut["who"])
            state["machines"][m_name]["terminals"].pop(tid, None)
        elif op == "set_labels":
            m_name, tid, term = _resolve_terminal(state, mut["who"])
            lbl = term.setdefault("labels", {})
            for k, v in (mut.get("labels") or {}).items():
                if v == "":
                    lbl.pop(k, None)
                else:
                    lbl[k] = v


def _event_matches_cli_opts(ev: dict, state: dict, opts: dict) -> bool:
    docs = opts.get("docs") or ()
    term_filter = opts.get("terminal")
    children_of = opts.get("children_of")
    label_filters = opts.get("labels") or {}
    if ev.get("type") == "doc":
        if not docs:
            return not term_filter and not children_of and not label_filters
        doc_name = str((ev.get("data") or {}).get("name") or "")
        return any(doc_name.startswith(pat[:-1]) if pat.endswith("*") else doc_name == pat for pat in docs)
    if docs and not term_filter and not children_of and not label_filters:
        return False

    addr = ev.get("terminal")
    if term_filter:
        _, tid = _split_target(str(addr or ""))
        if term_filter not in (addr, tid):
            # Look up by name in case term_filter was agent name
            matched = False
            for m_name, world in state["machines"].items():
                t = world["terminals"].get(tid)
                if t is not None and _address(m_name, tid) == addr and t.get("name") == term_filter:
                    matched = True
                    break
            if not matched:
                return False
    if children_of:
        m_name, tid = _split_target(str(addr or ""))
        t = (state["machines"].get(m_name) or {}).get("terminals", {}).get(tid)
        if not _children_of_matches(state, m_name, t, children_of):
            return False
    if label_filters:
        ev_labels = (ev.get("data") or {}).get("labels")
        term_labels = ev_labels if isinstance(ev_labels, dict) else None
        if term_labels is None:
            m_name, tid = _split_target(str(addr or ""))
            t = (state["machines"].get(m_name) or {}).get("terminals", {}).get(tid)
            term_labels = (t or {}).get("labels") or {}
        if any(term_labels.get(k) != v for k, v in label_filters.items()):
            return False
    return True


def _prepare_events_plan(state: dict, raw_argv: list[str], sub: list[str], delays: list[float]) -> dict:
    opts = _parse_events_cli(sub)
    state["records"].append(
        {
            "action": "events",
            "argv": list(raw_argv),
            "terminal": opts["terminal"],
            "children_of": opts["children_of"],
            "labels": dict(opts["labels"]),
            "docs": list(opts["docs"]),
        }
    )
    rule = _match_failure(state, "events", who=opts.get("terminal"))
    if rule is not None:
        code, stdout, stderr = _apply_cli_failure(rule, delays)
        return {"kind": "static", "code": code, "stdout": stdout, "stderr": stderr}

    scripts = state.setdefault("event_scripts", [])
    if scripts:
        script = dict(scripts.pop(0))
        if script.get("fail_kind"):
            raise _CliError(str(script["fail_kind"]), str(script.get("fail_message") or script["fail_kind"]), code=int(script.get("exit_code", 1)))
        if script.get("mutate_before"):
            _apply_event_mutations(state, list(script["mutate_before"]))
        snap_terms = script["snapshot"] if "snapshot" in script else _filter_terminals_for_events(state, opts)
        snap_seq = script.get("snapshot_seq", int(state.get("event_seq", 0)))
        return {
            "kind": "stream",
            "subscribe": {"channel": None, "seq": snap_seq, "terminals": snap_terms},
            "items": list(script.get("events") or []),
            "disconnect": bool(script.get("disconnect", False)),
            "stderr": script.get("stderr"),
            "exit_code": int(script.get("exit_code", 0)),
            "apply_on_exit": list(script.get("apply_on_exit") or []),
            "follow": bool(script.get("follow", False)),
            "cursor": int(snap_seq),
            "opts": opts,
        }

    snap_terms = _filter_terminals_for_events(state, opts)
    all_events = state.get("events") or []
    follow = bool(state.get("event_follow", False))
    snap_seq = int(state.get("event_seq", 0)) if follow else 0
    matched_events = (
        []
        if follow
        else [
            {"jsonrpc": "2.0", "method": "event", "params": dict(ev)}
            for ev in all_events
            if _event_matches_cli_opts(ev, state, opts)
        ]
    )
    return {
        "kind": "stream",
        "subscribe": {"channel": None, "seq": snap_seq, "terminals": snap_terms},
        "items": matched_events,
        "disconnect": False,
        "exit_code": 0,
        "apply_on_exit": [],
        "follow": follow,
        "cursor": int(state.get("event_seq", 0)),
        "opts": opts,
    }


def finish_in_state(
    state: dict,
    target: str,
    *,
    exit_code: int | None = 0,
    reason: str = "exited",
    signal: str | None = None,
) -> None:
    machine, tid, term = _resolve_terminal(state, target)
    addr = _address(machine, tid)
    term["state"] = "finished"
    term["foreground"] = None
    term["status"] = None
    term["reason"] = reason
    term["exit_code"] = exit_code
    term["signal"] = signal
    term["finished_ms"] = int(term.get("created_ms", 1700000000000)) + 500
    _append_event(
        state,
        ev_type="finished",
        addr=addr,
        data={
            "exit_code": exit_code,
            "finished_ms": term["finished_ms"],
            "reason": reason,
            "signal": signal,
        },
    )
    if term.get("rm"):
        state["machines"][machine]["terminals"].pop(tid, None)
        _append_event(state, ev_type="removed", addr=addr, data={})


def _run_cli(
    state: dict,
    argv: list[str],
    execs: list[tuple[list[str], str]],
    delays: list[float] | None = None,
) -> tuple[int, str, str]:
    if not argv:
        return 2, "", "Usage: hc [COMMAND]\n"
    if argv[0] in ("--version", "-V"):
        rule = _match_failure(state, "--version")
        if rule is not None:
            return _apply_cli_failure(rule, delays, default_exit=0)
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
            return _apply_cli_failure(rule, delays)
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
            responses.append(json.dumps(_handle_rpc_request(state, req, execs, delays), ensure_ascii=False))
        return 0, ("\n".join(responses) + ("\n" if responses else "")), ""

    _server_not_running_check(state)

    if cmd == "server" and sub[:1] == ["status"]:
        rule = _match_failure(state, "server status")
        if rule is not None:
            return _apply_cli_failure(rule, delays)
        payload = _server_status(state)
        return 0, json.dumps(payload, ensure_ascii=False) + "\n", ""

    if cmd == "machine" and sub[:1] == ["ls"]:
        rule = _match_failure(state, "machine ls")
        if rule is not None:
            return _apply_cli_failure(rule, delays)
        machines = [_machine_view(m, w) for m, w in state["machines"].items() if m != ""]
        return 0, json.dumps({"machines": machines}, ensure_ascii=False) + "\n", ""

    if cmd == "ls":
        rule = _match_failure(state, "ls")
        if rule is not None:
            return _apply_cli_failure(rule, delays)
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
            return _apply_cli_failure(rule, delays)
        m_name, tid, term = _resolve_terminal(state, target)
        _react(state, "poll", m_name, tid, execs)
        return 0, json.dumps(_terminal_view(m_name, tid, term), ensure_ascii=False) + "\n", ""

    if cmd == "read":
        raw_lines, rest = _parse_flag_pairs(sub, "--lines")
        lines = int(raw_lines[-1]) if raw_lines else 0
        target = rest[0] if rest else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "read", who=target, machine=machine)
        if rule is not None:
            return _apply_cli_failure(rule, delays)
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
            _record_rule_sleep(rule, delays)
            _raise_for_failure(rule)
        view = _kill_terminal(state, target)
        return 0, json.dumps(view, ensure_ascii=False) + "\n", ""

    if cmd == "rm":
        target = sub[0] if sub else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "rm", who=target, machine=machine)
        if rule is not None:
            _record_rule_sleep(rule, delays)
            _raise_for_failure(rule)
        view = _rm_terminal(state, target)
        return 0, json.dumps(view, ensure_ascii=False) + "\n", ""

    if cmd == "run":
        params = _parse_run_cli(sub)
        machine = str(params.get("on") or "")
        rule = _match_failure(state, "run", who=params.get("name"), machine=machine)
        if rule is not None:
            return _apply_cli_failure(rule, delays)
        view = _run_terminal(state, params, execs)
        if as_json:
            return 0, json.dumps(view, ensure_ascii=False) + "\n", ""
        return 0, f"{view['address']}\n", ""

    if cmd == "send":
        force = "--force" in sub
        wait = "--wait" in sub
        rest = [a for a in sub if a not in ("--force", "--wait")]
        if_vals, rest = _parse_flag_pairs(rest, "--if")
        timeout_vals, rest = _parse_flag_pairs(rest, "--timeout")
        del timeout_vals
        if_status = if_vals[-1] if if_vals else None
        if if_status is not None and if_status not in ("idle", "working"):
            raise _CliError("invalid_params", f"invalid --if value: {if_status!r}", code=2)
        target = rest[0] if len(rest) >= 1 else ""
        text = rest[1] if len(rest) >= 2 else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "send", who=target, machine=machine)
        if rule is not None:
            return _apply_cli_failure(rule, delays)
        res = _send_terminal(state, target, text, force=force, if_status=if_status, wait=wait, execs=execs)
        return 0, json.dumps(res, ensure_ascii=False) + "\n", ""

    if cmd == "keys":
        target = sub[0] if len(sub) >= 1 else ""
        keys = sub[1:]
        machine, _ = _split_target(target)
        rule = _match_failure(state, "keys", who=target, machine=machine)
        if rule is not None:
            return _apply_cli_failure(rule, delays)
        res = _keys_terminal(state, target, keys, execs=execs)
        return 0, json.dumps(res, ensure_ascii=False) + "\n", ""

    if cmd == "wait":
        timeout_vals, rest = _parse_flag_pairs(sub, "--timeout")
        _children_vals, rest = _parse_flag_pairs(rest, "--children")
        _output_vals, rest = _parse_flag_pairs(rest, "--output")
        target = rest[0] if rest else ""
        machine, _ = _split_target(target)
        rule = _match_failure(state, "wait", who=target, machine=machine)
        if rule is not None:
            return _apply_cli_failure(rule, delays)
        timeout_val = float(timeout_vals[-1]) if timeout_vals else None
        res = _wait_terminal(state, target, timeout=timeout_val, execs=execs)
        return 0, json.dumps(res, ensure_ascii=False) + "\n", ""

    if cmd == "label":
        target = sub[0] if len(sub) >= 1 else ""
        pairs = _parse_kv_pairs(sub[1:])
        machine, _ = _split_target(target)
        rule = _match_failure(state, "label", who=target, machine=machine)
        if rule is not None:
            return _apply_cli_failure(rule, delays)
        res = _label_terminal(state, target, pairs)
        return 0, json.dumps(res, ensure_ascii=False) + "\n", ""

    raise _CliError("invalid", f"fake_hc: unsupported command {' '.join(argv)}", code=2)


def _write_json_line(payload: dict) -> bool:
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return True
    except BrokenPipeError:
        return False


def _execute_stream_plan(state_path: str, plan: dict) -> int:
    if not _write_json_line(plan["subscribe"]):
        return 0
    for item in plan.get("items") or ():
        if isinstance(item, dict) and "delay" in item:
            delay = float(item.get("delay") or 0)
            if delay > 0:
                time.sleep(delay)
            payload = item.get("payload")
        else:
            payload = item
        if isinstance(payload, dict) and not _write_json_line(payload):
            return 0

    if plan.get("follow"):
        cursor = int(plan.get("cursor") or 0)
        opts = plan.get("opts") or {}
        follow_pause = float(plan.get("follow_interval") or 0.015)
        while True:
            with _locked(state_path, write=False) as doc:
                if doc.get("down"):
                    return 0
                pending = [ev for ev in (doc.get("events") or ()) if int(ev.get("seq", 0)) > cursor]
                for ev in pending:
                    cursor = max(cursor, int(ev.get("seq", 0)))
                    if _event_matches_cli_opts(ev, doc, opts):
                        if not _write_json_line({"jsonrpc": "2.0", "method": "event", "params": ev}):
                            return 0
            time.sleep(follow_pause)

    if plan.get("apply_on_exit"):
        with _locked(state_path) as doc:
            _apply_event_mutations(doc, list(plan["apply_on_exit"]))

    if plan.get("disconnect"):
        if plan.get("stderr"):
            sys.stderr.write(str(plan["stderr"]))
            sys.stderr.flush()
        return int(plan.get("exit_code") or 0)
    return int(plan.get("exit_code") or 0)


def main(argv: list[str] | None = None) -> int:
    state_path = os.environ.get(STATE_ENV)
    if not state_path:
        sys.stderr.write(json.dumps({"error": {"kind": "server_not_running", "message": f"missing {STATE_ENV}"}}) + "\n")
        return 1
    args = list(sys.argv[1:] if argv is None else argv)
    execs: list[tuple[list[str], str]] = []
    delays: list[float] = []
    stream_plan: dict | None = None
    with _locked(state_path) as state:
        try:
            stripped = [a for a in args if a != "--json"]
            if stripped[:1] == ["events"] and args[:1] not in (["--version"], ["-V"]):
                _server_not_running_check(state)
                plan = _prepare_events_plan(state, args, stripped[1:], delays)
                if plan["kind"] == "static":
                    code, stdout, stderr = plan["code"], plan["stdout"], plan["stderr"]
                else:
                    stream_plan = plan
                    code, stdout, stderr = 0, "", ""
            else:
                code, stdout, stderr = _run_cli(state, args, execs, delays)
        except _CliError as exc:
            err_obj = {"error": {"kind": exc.kind, "message": exc.message}}
            if exc.hint:
                err_obj["error"]["hint"] = exc.hint
            code, stdout, stderr = exc.code, "", json.dumps(err_obj, ensure_ascii=False) + "\n"
    for delay in delays:
        time.sleep(delay)
    if stream_plan is not None:
        return _execute_stream_plan(state_path, stream_plan)
    if execs:
        with open(Path(state_path).parent / "exec.log", "ab") as log:
            for cmd_argv, exec_stdin in execs:
                subprocess.run(
                    cmd_argv,
                    input=exec_stdin,
                    text=True,
                    stdout=log,
                    stderr=log,
                    env={**os.environ, STATE_ENV: str(state_path)},
                    check=True,
                )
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
    parent: str | None = None,
    history_limit: int | None = None,
    env: dict[str, str] | None = None,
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
        elif chosen_tid.startswith("t") and chosen_tid[1:].isdigit():
            doc["next_tid"] = max(int(doc["next_tid"]), int(chosen_tid[1:]) + 1)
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
            "die_with_parent": False,
            "env": {str(k): str(v) for k, v in (env or {}).items()},
            "exit_code": exit_code,
            "finished_ms": int(created_ms) + 1000 if state == "finished" else None,
            "foreground": foreground,
            "identity": "hc 0.1.23",
            "keep": keep,
            "labels": {str(k): str(v) for k, v in (labels or {}).items()},
            "name": name,
            "pid": term_pid if state == "live" else None,
            "parent": parent,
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
            "history_limit": history_limit,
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
    sleep: float = 0.0,
) -> None:
    """添加一次/多次命令失败规则（如 `command="connect"`、`command="rpc:terminal.list"` 等）。"""
    delay = float(sleep)
    if delay < 0:
        raise ValueError(f"sleep must be >= 0, got {sleep!r}")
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
                "sleep": delay,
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


def add_reaction(
    path: str | Path,
    *,
    on: str,
    who: str | None = None,
    then: list[dict],
    key: str | None = None,
    machine: str = "",
) -> None:
    """添加规则：当某台终端发生 `on` 动作时依次执行 `then` 中的状态变更。"""
    with _locked(path) as doc:
        doc.setdefault("reactions", []).append(
            {
                "on": on,
                "who": who,
                "then": [dict(step) for step in then],
                "key": key,
                "machine": machine,
                "done": 0,
            }
        )


def set_status(path: str | Path, who: str, status: str | None, *, machine: str = "") -> None:
    """直接修改终端当前报告的 AI 状态。"""
    with _locked(path) as doc:
        target = f"{machine}/{who}" if machine and "/" not in who else who
        m_res, tid_res, term = _resolve_terminal(doc, target)
        _set_term_status(term, status, state=doc, addr=_address(m_res, tid_res))


def set_screen(
    path: str | Path,
    who: str,
    text: str,
    *,
    history: str | None = None,
    complete: bool | None = None,
    why: str | None = None,
    history_limit: int | None = None,
    machine: str = "",
) -> None:
    """直接修改终端屏幕（与可选历史缓冲）文本。"""
    with _locked(path) as doc:
        target = f"{machine}/{who}" if machine and "/" not in who else who
        _, _, term = _resolve_terminal(doc, target)
        term["screen_text"] = text
        if history is not None:
            term["history_text"] = history
        if complete is not None:
            term["read_complete"] = bool(complete)
        if why is not None:
            term["read_why"] = why
        if history_limit is not None:
            term["history_limit"] = history_limit


def set_core_env(path: str | Path, env: dict[str, str]) -> None:
    """设置假 `hc` 核心启动时继承给子终端的环境变量。"""
    with _locked(path) as doc:
        doc["core_env"] = {str(k): str(v) for k, v in env.items()}


def set_exec_argv(path: str | Path, enabled: bool = True) -> None:
    """开启/关闭假 `hc` 对 `run` 命令实际执行 argv 并回填输出。"""
    with _locked(path) as doc:
        doc["exec_argv"] = bool(enabled)


def set_labels(path: str | Path, who: str, labels: dict[str, str], *, machine: str = "") -> None:
    """直接修改终端标签（空串删去对应键）。"""
    with _locked(path) as doc:
        target = f"{machine}/{who}" if machine and "/" not in who else who
        m_res, tid_res, term = _resolve_terminal(doc, target)
        lbl = term.setdefault("labels", {})
        for k, v in labels.items():
            if v == "":
                lbl.pop(k, None)
            else:
                lbl[k] = v
        _append_event(doc, ev_type="labels", addr=_address(m_res, tid_res), data={"labels": dict(lbl)})


def set_foreground(
    path: str | Path,
    who: str,
    name: str,
    *,
    argv: list[str] | None = None,
    cwd: str | None = None,
    pid: int | None = None,
    machine: str = "",
) -> None:
    """更新终端前台进程并写入真实形态的 `foreground` 事件。"""
    with _locked(path) as doc:
        target = f"{machine}/{who}" if machine and "/" not in who else who
        m_res, tid_res, term = _resolve_terminal(doc, target)
        cur_fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
        fg = {
            "pid": int(pid) if pid is not None else int(cur_fg.get("pid") or _alloc_pid(doc)),
            "name": name,
            "argv": list(argv) if argv is not None else [name],
            "cwd": cwd if cwd is not None else str(cur_fg.get("cwd") or term.get("cwd") or ""),
        }
        term["foreground"] = fg
        _append_event(doc, ev_type="foreground", addr=_address(m_res, tid_res), data=dict(fg))


def _matching_records(path: str | Path, action: str | None, who: str | None, machine: str = "") -> list[dict]:
    with _locked(path, write=False) as doc:
        target_tid: str | None = None
        target_name: str | None = who
        if who is not None:
            try:
                m_resolved, tid_resolved, term = _resolve_terminal(doc, f"{machine}/{who}" if machine and "/" not in who else who)
                if m_resolved == machine:
                    target_tid = tid_resolved
                    target_name = term.get("name")
            except _CliError:
                pass
        out: list[dict] = []
        for rec in doc.get("records") or ():
            if action is not None and rec.get("action") != action:
                continue
            if rec.get("machine", "") != machine:
                continue
            if who is not None:
                if target_tid is not None:
                    if rec.get("tid") != target_tid:
                        continue
                elif rec.get("name") != target_name and rec.get("address") != who and rec.get("tid") != who:
                    continue
            out.append(rec)
        return out


def received(path: str | Path, who: str, *, machine: str = "") -> list[str]:
    """返回指定终端经 `send` 收到的文本列表，依次。"""
    return [str(r["text"]) for r in _matching_records(path, "send", who, machine=machine)]


def keys(path: str | Path, who: str, *, machine: str = "") -> list[str]:
    """返回指定终端经 `keys` 按过的键列表，依次展平。"""
    out: list[str] = []
    for r in _matching_records(path, "keys", who, machine=machine):
        out.extend(str(k) for k in r.get("keys") or ())
    return out


def env_of(path: str | Path, who: str, *, machine: str = "") -> dict[str, str]:
    """返回指定终端记录到的环境变量映射。"""
    with _locked(path, write=False) as doc:
        target = f"{machine}/{who}" if machine and "/" not in who else who
        _, _, term = _resolve_terminal(doc, target)
        return dict(term.get("env") or {})


def labels_of(path: str | Path, who: str, *, machine: str = "") -> dict[str, str]:
    """返回指定终端当前的标签映射。"""
    with _locked(path, write=False) as doc:
        target = f"{machine}/{who}" if machine and "/" not in who else who
        _, _, term = _resolve_terminal(doc, target)
        return dict(term.get("labels") or {})


def launched(path: str | Path, *, machine: str = "") -> list[dict]:
    """返回经 `run` 记录的启动列表，依次。"""
    return _matching_records(path, "run", None, machine=machine)


def events_calls(path: str | Path) -> list[dict]:
    """返回经 `events` CLI 记录的调用列表，依次。"""
    with _locked(path, write=False) as doc:
        return [dict(r) for r in doc.get("records") or () if r.get("action") == "events"]


def add_event(
    path: str | Path,
    ev_type: str,
    who: str | None,
    data: dict | None = None,
    *,
    machine: str = "",
) -> int:
    """向假 `hc` 的事件队列写入一条事件（按真实 `hc events` 形状）。"""
    with _locked(path) as doc:
        if who is None:
            return _append_event(doc, ev_type=ev_type, addr=None, data=data)
        target = f"{machine}/{who}" if machine and "/" not in who else who
        try:
            m_res, tid_res, _ = _resolve_terminal(doc, target)
            addr = _address(m_res, tid_res)
        except _CliError:
            addr = target
        return _append_event(doc, ev_type=ev_type, addr=addr, data=data)


def configure_events(
    path: str | Path,
    scripts: list[dict] | None = None,
    *,
    follow: bool | None = None,
) -> None:
    """设置 `hc events --json` 的剧本队列或长连接 follow 模式。"""
    with _locked(path) as doc:
        if scripts is not None:
            doc["event_scripts"] = [dict(s) for s in scripts]
        if follow is not None:
            doc["event_follow"] = bool(follow)


def finish_terminal(
    path: str | Path,
    who: str,
    *,
    exit_code: int | None = 0,
    reason: str = "exited",
    signal: str | None = None,
    machine: str = "",
) -> None:
    """使指定终端结束；若带 `rm=True`（`--rm`）会立刻从终端表里删除。"""
    with _locked(path) as doc:
        target = f"{machine}/{who}" if machine and "/" not in who else who
        finish_in_state(doc, target, exit_code=exit_code, reason=reason, signal=signal)


def install_fake_hc(path: str | Path) -> Path:
    """把假 `hc` 装到以后每次 `run` 的 PATH 上，并放伴生 `herdr` 替身防落入 real/fake-bin。"""
    from . import run

    fake_dir = run.install_fake("hc", Path(__file__), STATE_ENV, path)
    herdr_stub = fake_dir / "herdr"
    fake_herdr_py = Path(__file__).resolve().with_name("fake_herdr.py")
    herdr_stub.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                'if [ -n "${ORCBOARD_FAKE_HERDR_STATE:-}" ]; then',
                f"  exec {shlex.quote(sys.executable)} -I {shlex.quote(str(fake_herdr_py))} \"$@\"",
                "fi",
                'echo \'{"error":{"code":"server_not_running","message":"herdr is unavailable"}}\' >&2',
                "exit 127",
                "",
            ]
        ),
        encoding="utf-8",
    )
    herdr_stub.chmod(0o755)
    return fake_dir


if __name__ == "__main__":
    sys.exit(main())
