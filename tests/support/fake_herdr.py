"""测试用的假 `herdr`：按资源建模、有状态，只用标准库（#55）。

两种用法：

- 直接跑（`python3 -I tests/support/fake_herdr.py <参数…>`）就是假 `herdr`。状态是一个 JSON 文件，路径在环境变量
  `ORCBOARD_FAKE_HERDR_STATE` 里。
- 被测试 `import` 时，用下面「测试用的函数」那一节摆世界、问结果。产品代码不用这些函数。

动作（送到的话、按过的键、跑过的命令行、关掉的、改过的名字、切到前面的窗格）按「解析后的对象」记：按名字发和按窗格编号
发，记下来是同一条。收口时改了写法、行为没变，测试不红。

输出照在真 herdr 0.9.5 上只读取到的样子；标「推测」的是没法只读地取样的，测试不对它们写断言。

进程号：窗格里报出去的每个进程号要么大于 4194304（Linux 最大的进程号），要么是测试经 `add_live_process` 登记过的、
测试自己起的子进程。清理脚本会对这些号直接发结束信号，假号撞上本机的真进程就会杀掉它。

两处和「照常理」不一样的地方：

- `--version` 不找服务：设了「服务没起」它照样答（`tools/doctor.py` 先靠它分「没装」和「没起」）。失败规则对它照常生效，
  要造旧版本就 `add_failure(path, command="--version", stdout="herdr 0.9.4\n", exit=0)`。
- 发话、命令行这类文字以 `--` 开头时，按不认识的选项报（退出 2）。真 herdr 怎么收这种文字没取过样，这里先报出来，
  不悄悄当成文字收下。

反应里 `exec` 的标准输出和标准错误不接到这次应答上（被测代码要从应答里读一行 JSON），追加进状态旁边的 `exec.log`，
给测试排查用。
"""

import contextlib
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

STATE_ENV = "ORCBOARD_FAKE_HERDR_STATE"
VERSION = "0.9.5"
# Linux 最大的进程号。窗格里的号大于它就不会是本机的真进程。
PID_MAX = 4194304

SOURCES = ("visible", "recent", "recent-unwrapped", "detection")
DEFAULT_SOURCE = "recent"
STATUSES = ("idle", "working", "done", "blocked", "unknown")
# `agent wait` 不带 `--until` 时等的状态（真 herdr 的说明）。
WAIT_DEFAULT = ("idle", "done", "blocked")
TRIGGERS = ("start", "prompt", "send-keys", "run", "poll")

# 状态文件的整体结构。每台机器（本机是 ""）各有一套资源。
_EMPTY_MACHINE = {"workspaces": {}, "tabs": {}, "panes": {}, "agents": {}, "focused": ""}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class Usage(Exception):
    """命令行写错了：退出 2。"""


class Failure(Exception):
    """照真 herdr 的样子报错：标准错误一个 JSON，退出 1。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# 状态文件：锁、读、写


def _lock_path(path):
    path = Path(path)
    return path.with_name(path.name + ".lock")


@contextlib.contextmanager
def _locked(path, write=True):
    """拿锁、读出状态交给调用方；`write` 时把改过的状态先写临时文件再整份换上。出了异常不写。"""
    path = Path(path)
    with open(_lock_path(path), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            yield state
            if write:
                _write(path, state)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _write(path, state):
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _empty_state():
    return {
        "down": False,
        "machines": {"": json.loads(json.dumps(_EMPTY_MACHINE))},
        "machine_info": {},
        "live_pids": [],
        "reactions": [],
        "failures": [],
        "records": [],
        "counters": {"session": 0, "pane": 0, "tab": 0, "workspace": 0, "terminal": 0, "pid": 0, "revision": 0},
    }


def _next(state, name):
    state["counters"][name] = state["counters"].get(name, 0) + 1
    return state["counters"][name]


# ---------------------------------------------------------------------------
# 找对象


def _agent_on(world, pane):
    return world["agents"].get(pane)


def _agent_by_name(world, name):
    for pane, agent in world["agents"].items():
        if agent.get("name") == name:
            return pane, agent
    return None, None


def _resolve_agent(world, target):
    """名字或窗格编号 → (窗格编号, AI)。找不到是 (None, None)。"""
    pane, agent = _agent_by_name(world, target)
    if agent is not None:
        return pane, agent
    agent = _agent_on(world, target)
    if agent is not None:
        return target, agent
    return None, None


def _matches(who, pane, agent):
    """`who`（名字或窗格编号）是不是指这个窗格／它上面的 AI。"""
    if who is None:
        return True
    if who == pane:
        return True
    return agent is not None and agent.get("name") is not None and who == agent.get("name")


def _agent_name(agent):
    if agent is None:
        return ""
    return agent.get("name") or ""


def _tab_panes(world, tab):
    return [pid for pid, pane in world["panes"].items() if pane["tab"] == tab]


def _ws_tabs(world, ws):
    return [tid for tid, tab in world["tabs"].items() if tab["ws"] == ws]


# ---------------------------------------------------------------------------
# 输出的样子


def _dump(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _id(group, verb):
    return f"cli:{group}:{verb}" if verb else f"cli:{group}"


def _ok(group, verb, rtype, **fields):
    return _dump({"id": _id(group, verb), "result": {"type": rtype, **fields}})


def _error_text(group, verb, code, message):
    return _dump({"error": {"code": code, "message": message}, "id": _id(group, verb)})


_STATUS_RANK = {"blocked": 4, "working": 3, "done": 2, "idle": 1, "unknown": 0}


def _roll_up(statuses):
    statuses = list(statuses)
    if not statuses:
        return "unknown"
    return max(statuses, key=lambda s: _STATUS_RANK.get(s, 0))


def _strip(text):
    return _ANSI.sub("", text or "")


def _session_of(agent):
    if not agent.get("session_kind", True):
        return {"kind": "session_id", "source": "hook", "value": agent["session"]}
    return {"agent": agent["kind"], "kind": "session_id", "source": "hook", "value": agent["session"]}


def _pane_common(world, pane_id):
    """窗格和 AI 共有的那些字段。窗格上没有 AI 时不带 `agent`、`agent_session` 两个键（真 herdr 0.9.5 如此）。"""
    pane = world["panes"][pane_id]
    tab = world["tabs"][pane["tab"]]
    agent = _agent_on(world, pane_id)
    entry = {
        "agent_status": agent["status"] if agent else "unknown",
        "cwd": pane["cwd"],
        "focused": world["focused"] == pane_id,
        "foreground_cwd": (agent.get("foreground_cwd") if agent else None) or pane["cwd"],
        "pane_id": pane_id,
        "revision": agent["revision"] if agent else pane.get("revision", 0),
        "tab_id": pane["tab"],
        "terminal_id": pane["terminal_id"],
        "terminal_title": agent["title"] if agent else "",
        "terminal_title_stripped": _strip(agent["title"]) if agent else "",
        "workspace_id": tab["ws"],
    }
    if agent:
        entry["agent"] = agent["kind"]
        entry["agent_session"] = _session_of(agent)
    return entry


def _agent_entry(world, pane_id, *, info=False):
    """`agent list`、快照 `agents[]` 那一条；`info` 时是 `agent get`、`agent wait` 的 `result.agent`。"""
    agent = world["agents"][pane_id]
    entry = _pane_common(world, pane_id)
    if not agent.get("has_agent_key", True):
        del entry["agent"]
    if agent.get("name") is not None:
        entry["name"] = agent["name"]
    entry["state_change_seq"] = agent["state_change_seq"]
    if info:
        entry["interactive_ready"] = agent["status"] != "unknown"
    else:
        entry["completion_seq"] = agent["completion_seq"]
    return dict(sorted(entry.items()))


def _pane_entry(world, pane_id):
    entry = _pane_common(world, pane_id)
    entry["scroll"] = {"max_offset_from_bottom": 0, "offset_from_bottom": 0, "viewport_rows": 50}
    return dict(sorted(entry.items()))


def _pane_statuses(world, panes):
    return [world["agents"][p]["status"] if p in world["agents"] else "unknown" for p in panes]


def _tab_entry(world, tab_id):
    tab = world["tabs"][tab_id]
    panes = _tab_panes(world, tab_id)
    return {
        "agent_status": _roll_up(_pane_statuses(world, panes)),
        "focused": world["focused"] in panes,
        "label": tab["label"],
        "number": tab["number"],
        "pane_count": len(panes),
        "tab_id": tab_id,
        "workspace_id": tab["ws"],
    }


def _ws_entry(world, ws_id):
    ws = world["workspaces"][ws_id]
    tabs = _ws_tabs(world, ws_id)
    panes = [p for t in tabs for p in _tab_panes(world, t)]
    active = ws.get("focused_tab") if ws.get("focused_tab") in tabs else (tabs[0] if tabs else None)
    return {
        "active_tab_id": active,
        "agent_status": _roll_up(_pane_statuses(world, panes)),
        "focused": world["focused"] in panes,
        "label": ws["label"],
        "number": ws["number"],
        "pane_count": len(panes),
        "tab_count": len(tabs),
        "workspace_id": ws_id,
    }


def _layout(world, tab_id):
    panes = _tab_panes(world, tab_id)
    focused = world["focused"] if world["focused"] in panes else (panes[0] if panes else None)
    width = 200 // max(1, len(panes))
    return {
        "area": {"x": 0, "y": 0, "width": 200, "height": 50},
        "focused_pane_id": focused,
        "panes": [
            {"focused": p == focused, "pane_id": p, "rect": {"x": i * width, "y": 0, "width": width, "height": 50}}
            for i, p in enumerate(panes)
        ],
        "splits": [],
        "tab_id": tab_id,
        "workspace_id": world["tabs"][tab_id]["ws"],
        "zoomed": False,
    }


def _snapshot(world):
    focused = world["focused"] or None
    focused_tab = world["panes"][focused]["tab"] if focused in world["panes"] else None
    return {
        "agents": [_agent_entry(world, p) for p in world["agents"]],
        "focused_pane_id": focused,
        "focused_tab_id": focused_tab,
        "focused_workspace_id": world["tabs"][focused_tab]["ws"] if focused_tab else None,
        "layouts": [_layout(world, t) for t in world["tabs"]],
        "panes": [_pane_entry(world, p) for p in world["panes"]],
        "protocol": 1,
        "tabs": [_tab_entry(world, t) for t in world["tabs"]],
        "version": VERSION,
        "workspaces": [_ws_entry(world, w) for w in world["workspaces"]],
    }


def _screen(pane, source, lines, ansi):
    text = None
    if ansi and pane.get("ansi") is not None:
        text = pane["ansi"]
    if text is None:
        screens = pane.get("screens") or {}
        text = screens.get(source) if source in screens else pane.get("screen", "")
    if lines is not None:
        text = "\n".join(text.splitlines()[-lines:]) if lines else ""  # [-0:] 是全部，不是零行
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def _pid_ok(state, pid):
    return isinstance(pid, int) and (pid > PID_MAX or pid in state["live_pids"])


def _check_pids(state, pane):
    """不合规矩的字段名，或 None。"""
    if not _pid_ok(state, pane.get("shell_pid")):
        return "shell_pid"
    if not _pid_ok(state, pane.get("foreground_process_group_id")):
        return "foreground_process_group_id"
    for i, proc in enumerate(pane.get("foreground") or []):
        if not _pid_ok(state, proc.get("pid")):
            return f"foreground_processes[{i}].pid"
    return None


# ---------------------------------------------------------------------------
# 命令行


class Spec:
    """一种子命令认的东西：几个位置参数、带值的选项、开关、可重复的选项、必填的选项、`--` 之后的参数。"""

    def __init__(self, pos=0, opts=(), flags=(), multi=(), required=(), rest=False, pos_max=None):
        self.pos = pos
        self.pos_max = pos if pos_max is None else pos_max
        self.opts = set(opts)
        self.flags = set(flags)
        self.multi = set(multi)
        self.required = set(required)
        self.rest = rest


INF = 10 ** 6
COMMANDS = {
    ("agent", "list"): Spec(),
    ("agent", "get"): Spec(1),
    ("agent", "prompt"): Spec(2),
    ("agent", "send-keys"): Spec(2, pos_max=INF),
    ("agent", "read"): Spec(1, opts=("--source", "--lines"), flags=("--ansi",)),
    ("agent", "start"): Spec(1, opts=("--pane", "--kind", "--timeout"), required=("--pane", "--kind"), rest=True),
    ("agent", "wait"): Spec(1, opts=("--timeout",), multi=("--until",)),
    ("agent", "rename"): Spec(2),
    ("agent", "focus"): Spec(1),
    ("pane", "list"): Spec(opts=("--workspace",)),
    ("pane", "get"): Spec(1),
    ("pane", "read"): Spec(1, opts=("--source", "--lines", "--format")),
    ("pane", "process-info"): Spec(opts=("--pane",), required=("--pane",)),
    ("pane", "run"): Spec(2),
    ("pane", "close"): Spec(1),
    ("tab", "list"): Spec(),
    ("tab", "get"): Spec(1),
    ("tab", "create"): Spec(opts=("--workspace", "--cwd", "--label"), flags=("--no-focus", "--focus"),
                            multi=("--env",), required=("--workspace", "--cwd", "--label")),
    ("tab", "close"): Spec(1),
    ("workspace", "list"): Spec(),
    ("workspace", "get"): Spec(1),
    ("workspace", "create"): Spec(opts=("--cwd", "--label"), flags=("--no-focus", "--focus"), multi=("--env",),
                                  required=("--cwd", "--label")),
    ("workspace", "rename"): Spec(2),
    ("api", "snapshot"): Spec(),
    ("machine", "list"): Spec(flags=("--json",), required=("--json",)),
}


class Call:
    def __init__(self, group, verb, pos, opts, flags, multi, rest):
        self.group = group
        self.verb = verb
        self.pos = pos
        self.opts = opts
        self.flags = flags
        self.multi = multi
        self.rest = rest

    @property
    def name(self):
        return f"{self.group} {self.verb}".strip()


def _unknown(words):
    return Usage(f"fake herdr: unknown command: {' '.join(words)}")


def parse(words):
    """参数 → (机器名, Call)。写错了抛 Usage。"""
    words = list(words)
    machine = ""
    if words[:1] == ["--machine"]:
        if len(words) < 2:
            raise _unknown(words)
        machine, words = words[1], words[2:]
    if words == ["--version"]:
        return machine, Call("--version", "", [], {}, set(), {}, [])
    if words == ["status"]:
        return machine, Call("status", "", [], {}, set(), {}, [])
    if len(words) < 2 or (words[0], words[1]) not in COMMANDS:
        raise _unknown(words)
    spec = COMMANDS[(words[0], words[1])]
    pos, opts, flags, multi, rest = [], {}, set(), {}, []
    args = words[2:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            if not spec.rest:
                raise _unknown(words)
            rest = args[i + 1:]
            break
        if arg.startswith("--") and len(arg) > 2:
            key, eq, value = arg.partition("=")
            if key in spec.flags and not eq:
                flags.add(key)
                i += 1
                continue
            if key in spec.opts or key in spec.multi:
                if not eq:
                    if i + 1 >= len(args):
                        raise _unknown(words)
                    value = args[i + 1]
                    i += 1
                if key in spec.multi:
                    multi.setdefault(key, []).append(value)
                elif key in opts:
                    raise _unknown(words)
                else:
                    opts[key] = value
                i += 1
                continue
            raise _unknown(words)
        pos.append(arg)
        i += 1
    if not spec.pos <= len(pos) <= spec.pos_max:
        raise _unknown(words)
    for key in spec.required:
        if key not in opts and key not in flags and key not in multi:
            raise Usage(f"fake herdr: {words[0]} {words[1]}: {key} is required")
    call = Call(words[0], words[1], pos, opts, flags, multi, rest)
    _check_values(call, words)
    return machine, call


def _check_values(call, words):
    def bad(what):
        raise Usage(f"fake herdr: invalid value for {what}: {' '.join(words)}")

    for key in ("--lines", "--timeout"):
        if key in call.opts:
            try:
                if int(call.opts[key]) < 0:
                    bad(key)
            except ValueError:
                bad(key)
    if call.opts.get("--source", DEFAULT_SOURCE) not in SOURCES:
        bad("--source")
    if call.opts.get("--format", "text") not in ("text", "ansi"):
        bad("--format")
    for status in call.multi.get("--until", []):
        if status not in STATUSES:
            bad("--until")
    for pair in call.multi.get("--env", []):
        if "=" not in pair or pair.startswith("="):
            bad("--env")


# ---------------------------------------------------------------------------
# 一次调用


class Effect:
    """一次调用算出来的东西：应答，以及放锁以后要跑的 exec。"""

    def __init__(self):
        self.out = ""
        self.err = ""
        self.code = 0
        self.execs = []  # [(argv, stdin)]


def _targets(world, call):
    """这次调用指的对象（原样的写法和解析出来的名字、窗格编号），给失败规则匹配用。"""
    raw = []
    if call.group == "agent" and call.verb != "list":
        raw.append(call.pos[0])
        if "--pane" in call.opts:
            raw.append(call.opts["--pane"])
    elif call.group in ("pane", "tab", "workspace") and call.pos:
        raw.append(call.pos[0])
    elif call.name == "pane process-info":
        raw.append(call.opts["--pane"])
    elif call.name == "tab create":
        raw += [call.opts["--workspace"], call.opts["--label"]]
    elif call.name == "workspace create":
        raw.append(call.opts["--label"])
    names = set(raw)
    for item in raw:
        pane, agent = _resolve_agent(world, item)
        if pane is not None:
            names.add(pane)
            if agent.get("name") is not None:
                names.add(agent["name"])
    return names


def _match_failure(state, world, call, machine):
    """命中的失败规则，或 None。匹配的规则都记一次「第几次」。限定了机器的规则只认那台机器（本机是 `""`）的调用。"""
    targets = None
    hit = None
    for rule in state["failures"]:
        if rule["command"] != call.name:
            continue
        if rule.get("machine") is not None and rule["machine"] != machine:
            continue
        if rule.get("times") is not None and rule.get("hits", 0) >= rule["times"]:
            continue
        if rule.get("who") is not None:
            if targets is None:
                targets = _targets(world, call) if world is not None else set()
            if rule["who"] not in targets:
                continue
        rule["seen"] = rule.get("seen", 0) + 1
        if hit is None and (rule.get("nth") is None or rule["seen"] == rule["nth"]):
            rule["hits"] = rule.get("hits", 0) + 1
            hit = rule
    return hit


def _failure_output(rule, call, effect):
    if rule.get("code") is None:
        effect.out = rule.get("stdout") or ""
        effect.err = rule.get("stderr") or ""
        effect.code = rule.get("exit", 1)
        return
    effect.out = ""
    effect.err = _error_text(call.group, call.verb, rule["code"], rule["code"].replace("_", " ")) + "\n"
    effect.code = rule.get("exit", 1)


def _react(state, machine, world, trigger, pane_id, effect, stdin="", key=None):
    """触发 `pane_id`（和它上面的 AI）的反应：改状态、换屏幕，exec 排到放锁以后。`who` 在这时才解析。"""
    agent = _agent_on(world, pane_id)
    for reaction in state["reactions"]:
        if reaction["on"] != trigger or not _matches(reaction["who"], pane_id, agent):
            continue
        if reaction.get("key") != key:  # 限定了键的反应只在按到那个键时触发，没限定的每条命令触发一次
            continue
        step_no = reaction.get("done", 0)
        if step_no >= len(reaction["then"]):
            continue
        reaction["done"] = step_no + 1
        step = reaction["then"][step_no]
        if step.get("status") is not None and agent is not None:
            _set_agent_status(state, agent, step["status"])
        if step.get("screen") is not None:
            _put_screen(world["panes"][pane_id], step["screen"], step.get("source"))
        if step.get("exec"):
            effect.execs.append((list(step["exec"]), stdin))


def _set_agent_status(state, agent, status):
    if agent["status"] != status:
        agent["state_change_seq"] += 1
        if status == "done":
            agent["completion_seq"] += 1
    agent["status"] = status
    agent["revision"] = _next(state, "revision")


def _put_screen(pane, text, source):
    if source is None:
        pane["screen"] = text
    else:
        pane.setdefault("screens", {})[source] = text


def _record(state, machine, world, action, pane_id, **fields):
    entry = {"action": action, "pane": pane_id or "", "agent": _agent_name(_agent_on(world, pane_id)) if pane_id else "",
             "machine": machine}
    entry.update(fields)
    state["records"].append(entry)


def _need_agent(world, target):
    pane, agent = _resolve_agent(world, target)
    if agent is None:
        raise Failure("agent_not_found", f"agent target {target} not found")
    return pane, agent


def _need_pane(world, target):
    if target not in world["panes"]:
        raise Failure("pane_not_found", f"pane {target} not found")
    return world["panes"][target]


def _remove_pane(state, machine, world, pane_id):
    tab_id = world["panes"][pane_id]["tab"]
    _record(state, machine, world, "close", pane_id, what="pane", tab=tab_id)
    world["agents"].pop(pane_id, None)
    del world["panes"][pane_id]
    if world["focused"] == pane_id:
        rest = _tab_panes(world, tab_id)
        world["focused"] = rest[0] if rest else ""


def _remove_tab(state, machine, world, tab_id):
    for pane_id in _tab_panes(world, tab_id):
        _remove_pane(state, machine, world, pane_id)
    ws = world["tabs"][tab_id]["ws"]
    state["records"].append({"action": "close", "what": "tab", "tab": tab_id, "pane": "", "agent": "",
                             "machine": machine})
    del world["tabs"][tab_id]
    workspace = world["workspaces"].get(ws)
    if workspace is not None and workspace.get("focused_tab") == tab_id:
        rest = _ws_tabs(world, ws)
        workspace["focused_tab"] = rest[0] if rest else None


def _new_pane(state, world, pane_id, tab_id, cwd, env):
    world["panes"][pane_id] = {
        "tab": tab_id,
        "cwd": cwd,
        "env": dict(env),
        "shell_pid": PID_MAX + 1000 + _next(state, "pid"),
        "foreground": [],
        "screen": "",
        "screens": {},
        "ansi": None,
        "terminal_id": f"term_{_next(state, 'terminal'):08x}",
        "revision": 0,
    }
    pane = world["panes"][pane_id]
    pane["foreground_process_group_id"] = pane["shell_pid"]
    return pane


def _env_pairs(call):
    env = {}
    for pair in call.multi.get("--env", []):
        key, _, value = pair.partition("=")
        env[key] = value
    return env


def _do(state, machine, world, call, effect):
    """算出这次调用的效果和应答，改 `state`。出错抛 Failure。"""
    g, v, pos = call.group, call.verb, call.pos
    name = call.name

    if g == "--version":
        effect.out = f"herdr {VERSION}\n"
        return

    if g == "status":
        effect.out = _ok("status", "", "status", running=True) + "\n"  # 推测：doctor 只看退出码
        return

    if name == "agent list":
        for pane_id in list(world["agents"]):
            _react(state, machine, world, "poll", pane_id, effect)
        effect.out = _ok(g, v, "agent_list", agents=[_agent_entry(world, p) for p in world["agents"]]) + "\n"
        return

    if name == "agent get":
        pane_id, _ = _need_agent(world, pos[0])
        _react(state, machine, world, "poll", pane_id, effect)
        effect.out = _ok(g, v, "agent_info", agent=_agent_entry(world, pane_id, info=True)) + "\n"
        return

    if name == "agent wait":
        pane_id, agent = _need_agent(world, pos[0])
        _react(state, machine, world, "poll", pane_id, effect)
        until = call.multi.get("--until") or list(WAIT_DEFAULT)
        if agent["status"] in until:
            effect.out = _ok(g, v, "agent_info", agent=_agent_entry(world, pane_id, info=True)) + "\n"
            return
        raise Failure("timeout", "timed out waiting for agent status")

    if name == "agent prompt":
        pane_id, agent = _need_agent(world, pos[0])
        if agent["status"] == "blocked":
            raise Failure("agent_blocked", f"agent {pos[0]} is blocked")
        _record(state, machine, world, "prompt", pane_id, text=pos[1])
        _react(state, machine, world, "prompt", pane_id, effect, stdin=pos[1])
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "agent send-keys":
        pane_id, _ = _need_agent(world, pos[0])
        keys = [k for arg in pos[1:] for k in arg.split()]
        for key in keys:
            _record(state, machine, world, "key", pane_id, key=key)
        stdin = " ".join(keys)
        for key in dict.fromkeys(keys):
            _react(state, machine, world, "send-keys", pane_id, effect, stdin=stdin, key=key)
        _react(state, machine, world, "send-keys", pane_id, effect, stdin=stdin)
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "agent read":
        pane_id, _ = _need_agent(world, pos[0])
        lines = int(call.opts["--lines"]) if "--lines" in call.opts else None
        source = call.opts.get("--source", DEFAULT_SOURCE)
        effect.out = _screen(world["panes"][pane_id], source, lines, "--ansi" in call.flags)
        return

    if name == "agent start":
        target = call.opts["--pane"]
        _need_pane(world, target)
        if _agent_by_name(world, pos[0])[1] is not None:
            raise Failure("agent_name_taken", f"agent name {pos[0]} is already taken")
        if target in world["agents"]:
            raise Failure("agent_pane_busy", f"pane {target} already has an agent")
        session = f"sess-{_next(state, 'session')}"
        world["agents"][target] = _new_agent(state, pos[0], call.opts["--kind"], "idle", session, args=call.rest)
        _react(state, machine, world, "start", target, effect)
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "agent rename":
        pane_id, agent = _need_agent(world, pos[0])
        other_pane, other = _agent_by_name(world, pos[1])
        if other is not None and other_pane != pane_id:
            raise Failure("agent_name_taken", f"agent name {pos[1]} is already taken")
        old = _agent_name(agent)
        agent["name"] = pos[1]
        _record(state, machine, world, "rename", pane_id, old=old)
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "agent focus":
        pane_id, _ = _need_agent(world, pos[0])
        _focus(world, pane_id)
        _record(state, machine, world, "focus", pane_id)
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "pane list":
        ws = call.opts.get("--workspace")
        panes = [p for p, pane in world["panes"].items() if ws is None or world["tabs"][pane["tab"]]["ws"] == ws]
        effect.out = _ok(g, v, "pane_list", panes=[_pane_entry(world, p) for p in panes]) + "\n"
        return

    if name == "pane get":
        _need_pane(world, pos[0])
        effect.out = _ok(g, v, "pane_info", pane=_pane_entry(world, pos[0])) + "\n"
        return

    if name == "pane read":
        pane = _need_pane(world, pos[0])
        lines = int(call.opts["--lines"]) if "--lines" in call.opts else None
        source = call.opts.get("--source", DEFAULT_SOURCE)
        effect.out = _screen(pane, source, lines, call.opts.get("--format") == "ansi")
        return

    if name == "pane process-info":
        pane_id = call.opts["--pane"]
        pane = _need_pane(world, pane_id)
        bad = _check_pids(state, pane)
        if bad is not None:
            raise Usage(f"fake pid out of range: {bad}")
        info = {
            "foreground_process_group_id": pane["foreground_process_group_id"],
            "foreground_processes": [
                {"argv": list(p["argv"]), "cmdline": " ".join(p["argv"]), "cwd": pane["cwd"], "name": p["name"],
                 "pid": p["pid"]}
                for p in pane["foreground"]
            ],
            "pane_id": pane_id,
            "shell_pid": pane["shell_pid"],
        }
        effect.out = _ok(g, v, "pane_process_info", process_info=info) + "\n"
        return

    if name == "pane run":
        _need_pane(world, pos[0])
        _record(state, machine, world, "run", pos[0], command=pos[1])
        _react(state, machine, world, "run", pos[0], effect, stdin=pos[1])
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "pane close":
        pane = _need_pane(world, pos[0])
        tab_id = pane["tab"]
        _remove_pane(state, machine, world, pos[0])
        if not _tab_panes(world, tab_id):  # 推测：关掉最后一个窗格，标签页也没了
            _remove_tab(state, machine, world, tab_id)
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "tab list":
        effect.out = _ok(g, v, "tab_list", tabs=[_tab_entry(world, t) for t in world["tabs"]]) + "\n"
        return

    if name == "tab get":
        _need_tab(world, pos[0])
        effect.out = _ok(g, v, "tab_info", tab=_tab_entry(world, pos[0])) + "\n"
        return

    if name == "tab create":
        ws_id = call.opts["--workspace"]
        _need_ws(world, ws_id)
        tab_id, pane_id = _create_tab(state, world, ws_id, call.opts["--label"], call.opts["--cwd"], _env_pairs(call))
        if "--no-focus" not in call.flags:
            _focus(world, pane_id)
        effect.out = _ok(g, v, "tab_create", tab=_tab_entry(world, tab_id), root_pane=_pane_entry(world, pane_id)) + "\n"
        return

    if name == "tab close":
        _need_tab(world, pos[0])
        _remove_tab(state, machine, world, pos[0])
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "workspace list":
        effect.out = _ok(g, v, "workspace_list",
                         workspaces=[_ws_entry(world, w) for w in world["workspaces"]]) + "\n"
        return

    if name == "workspace get":
        _need_ws(world, pos[0])
        effect.out = _ok(g, v, "workspace_info", workspace=_ws_entry(world, pos[0])) + "\n"
        return

    if name == "workspace create":
        n = _next(state, "workspace")
        ws_id = f"wn{n}"
        while ws_id in world["workspaces"]:
            n = _next(state, "workspace")
            ws_id = f"wn{n}"
        env = _env_pairs(call)
        world["workspaces"][ws_id] = {"label": call.opts["--label"], "cwd": call.opts["--cwd"], "env": env,
                                      "number": _next_number(world["workspaces"].values()), "focused_tab": None}
        _, pane_id = _create_tab(state, world, ws_id, call.opts["--label"], call.opts["--cwd"], env)
        if "--no-focus" not in call.flags:
            _focus(world, pane_id)
        effect.out = _ok(g, v, "workspace_create", workspace=_ws_entry(world, ws_id),
                         root_pane=_pane_entry(world, pane_id)) + "\n"
        return

    if name == "workspace rename":
        workspace = _need_ws(world, pos[0])
        workspace["label"] = pos[1]
        state["records"].append({"action": "rename", "workspace": pos[0], "label": pos[1], "pane": "", "agent": "",
                                 "machine": machine})
        effect.out = _ok(g, v, "ok") + "\n"  # 推测
        return

    if name == "api snapshot":
        effect.out = _ok(g, v, "api_snapshot", snapshot=_snapshot(world)) + "\n"
        return

    if name == "machine list":
        listed = [
            {"id": f"machine-{i + 1}", "label": label, "target": label, "session": "default",
             "enabled": info["enabled"], "selected": False}
            for i, (label, info) in enumerate(state["machine_info"].items())
        ]
        effect.out = _dump(listed) + "\n"
        return

    raise Usage(f"fake herdr: unknown command: {name}")  # COMMANDS 里有、这里没接上


def _need_tab(world, tab_id):
    if tab_id not in world["tabs"]:
        raise Failure("tab_not_found", f"tab {tab_id} not found")
    return world["tabs"][tab_id]


def _need_ws(world, ws_id):
    if ws_id not in world["workspaces"]:
        raise Failure("workspace_not_found", f"workspace {ws_id} not found")
    return world["workspaces"][ws_id]


def _next_number(items):
    return max((item["number"] for item in items), default=0) + 1


def _create_tab(state, world, ws_id, label, cwd, env):
    n = _next(state, "tab")
    while f"{ws_id}:tn{n}" in world["tabs"]:
        n = _next(state, "tab")
    tab_id = f"{ws_id}:tn{n}"
    number = _next_number([t for t in world["tabs"].values() if t["ws"] == ws_id])
    world["tabs"][tab_id] = {"ws": ws_id, "label": label, "number": number}
    n = _next(state, "pane")
    while f"{ws_id}:pn{n}" in world["panes"]:
        n = _next(state, "pane")
    pane_id = f"{ws_id}:pn{n}"
    _new_pane(state, world, pane_id, tab_id, cwd, env)
    return tab_id, pane_id


def _focus(world, pane_id):
    world["focused"] = pane_id
    tab_id = world["panes"][pane_id]["tab"]
    world["workspaces"][world["tabs"][tab_id]["ws"]]["focused_tab"] = tab_id


def _new_agent(state, name, kind, status, session, *, args=(), title="", foreground_cwd=None, completion_seq=0,
               has_agent_key=True, session_kind=True):
    return {
        "name": name,
        "kind": kind,
        "status": status,
        "session": session,
        "args": list(args),
        "title": title,
        "foreground_cwd": foreground_cwd,
        "completion_seq": completion_seq,
        "state_change_seq": 0,
        "revision": _next(state, "revision"),
        "has_agent_key": has_agent_key,
        "session_kind": session_kind,
    }


def _log_call(path, argv, code):
    line = _dump({"argv": argv, "exit": code}) + "\n"
    fd = os.open(Path(path).parent / "calls.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def _answer(path, argv):
    """一次调用：拿锁、读、算、写回、放锁，跑 exec，返回 (标准输出, 标准错误, 退出码)。"""
    effect = Effect()
    try:
        machine, call = parse(argv)
    except Usage as e:
        return "", str(e) + "\n", 2
    try:
        with _locked(path) as state:
            if machine and machine not in state["machines"]:
                raise Usage(f"error: unknown machine '{machine}'; use `herdr machine list`")
            world = state["machines"][machine]
            if state.get("down") and call.group != "--version":  # `--version` 不找服务
                raise Failure("server_not_running", "herdr server is not running")
            rule = _match_failure(state, world, call, machine)
            if rule is not None and not rule.get("apply"):
                _failure_output(rule, call, effect)
            else:
                try:
                    _do(state, machine, world, call, effect)
                except Failure as failure:
                    # 出错前已经走了的反应（如 agent wait 的 poll）照样写回、照样跑 exec。
                    effect.out, effect.err, effect.code = "", _error_text(
                        call.group, call.verb, failure.code, failure.message) + "\n", 1
                if rule is not None:
                    _failure_output(rule, call, effect)
    except Usage as e:
        return "", str(e) + "\n", 2
    except Failure as failure:
        effect.out, effect.err, effect.code = "", _error_text(
            call.group, call.verb, failure.code, failure.message) + "\n", 1
    # 锁已经放了：exec 里再调假 herdr 或测试函数不会卡住。它的输出进 exec.log，不混进这次应答。
    if effect.execs:
        with open(Path(path).parent / "exec.log", "ab") as log:
            for exec_argv, stdin in effect.execs:
                subprocess.run(exec_argv, input=stdin, text=True, stdout=log, stderr=log,
                               env={**os.environ, STATE_ENV: str(path)}, check=False)
    return effect.out, effect.err, effect.code


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    path = os.environ.get(STATE_ENV)
    if not path:
        sys.stderr.write(f"fake herdr: {STATE_ENV} is not set\n")
        return 2
    out, err, code = _answer(path, argv)
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.stdout.flush()
    sys.stderr.flush()
    _log_call(path, argv, code)
    return code


# ---------------------------------------------------------------------------
# 测试用的函数（被测试 import，产品代码不用）


def new_world(path):
    """建一个空世界（本机一套空资源），返回状态文件路径。`path` 是目录时，状态文件放在它里面。"""
    path = Path(path)
    if path.is_dir():
        path = path / "herdr-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(_lock_path(path), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            _write(path, _empty_state())
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return path


def _find(state, kind, ident, machine=None):
    """在各台机器里找编号为 `ident` 的 `kind`（workspaces、tabs、panes），返回机器名。"""
    found = [m for m, world in state["machines"].items()
             if (machine is None or m == machine) and ident in world[kind]]
    if not found:
        raise ValueError(f"没有这个{kind[:-1]}：{ident}")
    if len(found) > 1:
        raise ValueError(f"{ident} 在几台机器上都有，给 machine=")
    return found[0]


def _where(state, who, machine=None):
    """名字或窗格编号现在指的地方：[(机器名, 窗格编号)]，指不到是空的。"""
    found = []
    for m, world in state["machines"].items():
        if machine is not None and m != machine:
            continue
        pane, _ = _agent_by_name(world, who)
        if pane is not None:
            found.append((m, pane))
        elif who in world["panes"]:
            found.append((m, who))
    return found


def _find_who(state, who, machine=None):
    """名字或窗格编号 → (机器名, 窗格编号)。"""
    found = _where(state, who, machine)
    if not found:
        raise ValueError(f"没有这个 AI 或窗格：{who}")
    if len(found) > 1:
        raise ValueError(f"{who} 在几台机器上都有，给 machine=")
    return found[0]


def add_machine(path, name, *, enabled=True):
    """加一台远程机器（它有自己的一套空资源）。"""
    with _locked(path) as state:
        if name in state["machines"] or not name:
            raise ValueError(f"机器已经有了：{name!r}")
        state["machines"][name] = json.loads(json.dumps(_EMPTY_MACHINE))
        state["machine_info"][name] = {"enabled": bool(enabled)}


def add_workspace(path, ws, *, label, cwd, machine=""):
    """加工作区；编号由测试给，如 `w1`。"""
    with _locked(path) as state:
        if machine not in state["machines"]:
            raise ValueError(f"没登记的机器：{machine}")
        world = state["machines"][machine]
        if ws in world["workspaces"]:
            raise ValueError(f"工作区已经有了：{ws}")
        world["workspaces"][ws] = {"label": label, "cwd": str(cwd), "env": {},
                                   "number": _next_number(world["workspaces"].values()), "focused_tab": None}


def add_tab(path, tab, *, ws, label, machine=None):
    """加标签页，编号如 `w1:t1`。"""
    with _locked(path) as state:
        world = state["machines"][_find(state, "workspaces", ws, machine)]
        if tab in world["tabs"]:
            raise ValueError(f"标签页已经有了：{tab}")
        number = _next_number([t for t in world["tabs"].values() if t["ws"] == ws])
        world["tabs"][tab] = {"ws": ws, "label": label, "number": number}
        if world["workspaces"][ws]["focused_tab"] is None:
            world["workspaces"][ws]["focused_tab"] = tab


def _check_live(state, pid, what):
    if not (isinstance(pid, int) and (pid > PID_MAX or pid in state["live_pids"])):
        raise ValueError(f"{what} 要大于 {PID_MAX}，或先经 add_live_process 登记：{pid!r}")


def add_pane(path, pane, *, tab, cwd, env=None, screen="", screens=None, ansi=None, shell_pid=None, foreground=(),
             machine=None):
    """加窗格，编号如 `w1:p1`。`foreground` 是 `(pid, name, argv)` 的列表；`shell_pid` 不给时自动给一个大于 4194304 的号。"""
    with _locked(path) as state:
        world = state["machines"][_find(state, "tabs", tab, machine)]
        if pane in world["panes"]:
            raise ValueError(f"窗格已经有了：{pane}")
        entry = _new_pane(state, world, pane, tab, str(cwd), env or {})
        entry["screen"] = screen
        entry["screens"] = dict(screens or {})
        entry["ansi"] = ansi
        if shell_pid is not None:
            _check_live(state, shell_pid, "shell_pid")
            entry["shell_pid"] = shell_pid
        entry["foreground"] = []
        for pid, name, argv in foreground:
            _check_live(state, pid, "foreground pid")
            entry["foreground"].append({"pid": pid, "name": name, "argv": list(argv)})
        entry["foreground_process_group_id"] = entry["foreground"][0]["pid"] if entry["foreground"] else entry[
            "shell_pid"]


def add_agent(path, pane, *, name=None, kind="claude", status="idle", session=None, title="", foreground_cwd=None,
              focused=False, completion_seq=0, has_agent_key=True, session_kind=True, machine=None):
    """在窗格上放一个 AI。`name=None` 时这个 AI 没有 `name` 键；`has_agent_key=False` 时列表和快照里没有 `agent` 键，
    再给 `session_kind=False` 时 `agent_session` 里也没有。"""
    with _locked(path) as state:
        world = state["machines"][_find(state, "panes", pane, machine)]
        if pane in world["agents"]:
            raise ValueError(f"窗格上已经有 AI 了：{pane}")
        if name is not None and _agent_by_name(world, name)[1] is not None:
            raise ValueError(f"名字已经有了：{name}")
        if session is None:
            session = f"sess-{_next(state, 'session')}"
        world["agents"][pane] = _new_agent(state, name, kind, status, session, title=title,
                                           foreground_cwd=None if foreground_cwd is None else str(foreground_cwd),
                                           completion_seq=completion_seq, has_agent_key=has_agent_key,
                                           session_kind=session_kind)
        if focused:
            _focus(world, pane)


def _parent_of(pid):
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            text = stat.read_text()
        except OSError:
            return None
        # 第二个字段（程序名）带括号，可能含空格：从最后一个右括号往后数。
        return int(text[text.rindex(")") + 2:].split()[1])
    # 没有 /proc（苹果机）：只有自己的子进程 waitpid 不报 ChildProcessError；已经结束的不算活进程。
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return None
    return os.getpid() if done == 0 else None


def add_live_process(path, pid):
    """登记一个测试自己起的活进程，之后才许把它的号写进窗格。不是测试进程的子进程就抛 ValueError。"""
    if not isinstance(pid, int) or pid <= 0 or _parent_of(pid) != os.getpid():
        raise ValueError(f"{pid!r} 不是这个测试进程的子进程")
    with _locked(path) as state:
        if pid not in state["live_pids"]:
            state["live_pids"].append(pid)


def set_screen(path, pane, text, *, source=None, machine=None):
    """换窗格的屏幕；`source` 给了时只换那个来源的。"""
    with _locked(path) as state:
        world = state["machines"][_find(state, "panes", pane, machine)]
        _put_screen(world["panes"][pane], text, source)


def set_status(path, who, status, *, machine=None):
    """改 AI 的状态。"""
    if status not in STATUSES:
        raise ValueError(f"不认识的状态：{status}")
    with _locked(path) as state:
        m, pane = _find_who(state, who, machine)
        agent = state["machines"][m]["agents"].get(pane)
        if agent is None:
            raise ValueError(f"窗格上没有 AI：{who}")
        _set_agent_status(state, agent, status)


def set_session(path, who, session, *, machine=None):
    """换 AI 的会话编号。"""
    with _locked(path) as state:
        m, pane = _find_who(state, who, machine)
        agent = state["machines"][m]["agents"].get(pane)
        if agent is None:
            raise ValueError(f"窗格上没有 AI：{who}")
        agent["session"] = session


def add_reaction(path, *, on, who, then, key=None):
    """加反应。`on` 是 start、prompt、send-keys、run、poll；`then` 是几步，每步可带 `status`、`screen`（和 `source`）、
    `exec`（参数列表），第 N 次触发做第 N 步，走完就停。`who` 在触发时才解析。`key` 限定 send-keys 的键。"""
    if on not in TRIGGERS:
        raise ValueError(f"不认识的触发：{on}")
    steps = []
    for step in then:
        unknown = set(step) - {"status", "screen", "source", "exec"}
        if unknown:
            raise ValueError(f"反应的一步只认 status、screen、source、exec：{sorted(unknown)}")
        if step.get("status") is not None and step["status"] not in STATUSES:
            raise ValueError(f"不认识的状态：{step['status']}")
        steps.append({k: (list(map(str, v)) if k == "exec" else v) for k, v in step.items()})
    with _locked(path) as state:
        state["reactions"].append({"on": on, "who": who, "key": key, "then": steps, "done": 0})


def add_failure(path, *, command, who=None, nth=None, code=None, stdout=None, stderr=None, exit=1, apply=False,
                times=None, machine=None):
    """加失败规则：按子命令（如 `agent start`）、对象、第几次调用匹配。给了 `code` 就照真 herdr 的样子报这个码；
    不给就原样打出 `stdout`、`stderr`，以 `exit` 退出。`apply` 时先做完这条命令的效果；`times` 命中几次后失效。
    `machine` 给了就只对那台机器（本机是 `""`）的调用生效，别的机器的调用不算「第几次」；不给对所有机器生效。"""
    with _locked(path) as state:
        state["failures"].append({"command": command, "who": who, "nth": nth, "code": code, "stdout": stdout,
                                  "stderr": stderr, "exit": exit, "apply": bool(apply), "times": times,
                                  "machine": machine, "seen": 0, "hits": 0})


def set_down(path, down=True):
    """设「服务没起」：之后每条命令都报 server_not_running；只有 `--version` 照样答（它不找服务）。"""
    with _locked(path) as state:
        state["down"] = bool(down)


def load(path):
    """读出整个状态。"""
    with _locked(path, write=False) as state:
        return state


def _records(path, action, who, machine=None):
    """`who` 这个对象的记录，依次。`who` 先解析成窗格：窗格编号是它自己，名字是现在叫这个名字的窗格。所以起名、改名
    之前按编号发的也在内；名字换给了别的窗格，原来那个窗格的记录就不算它的。现在指不到（关掉了、名字改走了）才回头
    按记录里当时记下的名字和编号找。两台机器上都对得上时不猜，要给 `machine=`。"""
    with _locked(path, write=False) as state:
        records = [r for r in state["records"] if machine is None or r["machine"] == machine]
        panes = set(_where(state, who, machine))
        if not panes:
            panes.update((r["machine"], r["pane"]) for r in records if r["pane"] and who in (r["pane"], r["agent"]))
        if len({m for m, _ in panes}) > 1:
            raise ValueError(f"{who} 在几台机器上都有，给 machine=")
        return [r for r in records if r["action"] == action and (r["machine"], r["pane"]) in panes]


def received(path, who, *, machine=None):
    """某个 AI 或窗格收到的话，依次。"""
    return [r["text"] for r in _records(path, "prompt", who, machine)]


def keys(path, who, *, machine=None):
    """某个 AI 或窗格被按过的键，一键一项。"""
    return [r["key"] for r in _records(path, "key", who, machine)]


def commands_run(path, who, *, machine=None):
    """某个窗格里跑过的命令行。"""
    return [r["command"] for r in _records(path, "run", who, machine)]


def env_of(path, who, *, machine=None):
    """某个窗格（或 AI 所在窗格）的环境。"""
    with _locked(path, write=False) as state:
        m, pane = _find_who(state, who, machine)
        return dict(state["machines"][m]["panes"][pane]["env"])


def tabs(path, *, ws=None, machine=""):
    """现有的标签页：`tab_id`、`label`、`cwd`（第一个窗格的目录）。"""
    with _locked(path, write=False) as state:
        world = state["machines"][machine]
        out = []
        for tab_id, tab in world["tabs"].items():
            if ws is not None and tab["ws"] != ws:
                continue
            panes = _tab_panes(world, tab_id)
            out.append({"tab_id": tab_id, "label": tab["label"],
                        "cwd": world["panes"][panes[0]]["cwd"] if panes else None})
        return out


def closed(path):
    """关掉的标签页和窗格，依次。"""
    with _locked(path, write=False) as state:
        return [r for r in state["records"] if r["action"] == "close"]


def focused(path, *, machine=""):
    """聚焦的窗格（没有时是空串）。"""
    with _locked(path, write=False) as state:
        return state["machines"][machine]["focused"]


def install_fake_herdr(path):
    """把假 herdr 装到以后每次 `run` 的 PATH 上，返回装它的目录。"""
    from . import run

    fake_dir = run.install_fake("herdr", Path(__file__), STATE_ENV, path)
    # Companion hc stub prevents falling through to tools/fake-bin/hc or host hc
    # when only fake_herdr is installed; delegates when fake_hc is also active.
    hc_stub = fake_dir / "hc"
    fake_hc_py = Path(__file__).resolve().with_name("fake_hc.py")
    hc_stub.write_text(
        "\n".join(
            [
                "#!/bin/sh",
                'if [ -n "${ORCBOARD_FAKE_HC_STATE:-}" ]; then',
                f"  exec {shlex.quote(sys.executable)} -I {shlex.quote(str(fake_hc_py))} \"$@\"",
                "fi",
                'echo \'{"error":{"kind":"server_not_running","message":"hc is unavailable"}}\' >&2',
                "exit 127",
                "",
            ]
        ),
        encoding="utf-8",
    )
    hc_stub.chmod(0o755)
    return fake_dir


if __name__ == "__main__":
    sys.exit(main())
