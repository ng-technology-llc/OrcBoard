"""Thin wrapper over the herdr CLI. The only module that runs subprocesses."""

import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from common.remote_ids import REMOTE_PANE_ID  # a remote pane id; the spelling lives in common (#2612)
import infer
import readonly

PANE_ID = re.compile(r"^[A-Za-z0-9]+:[A-Za-z0-9]+$")
LOG = logging.getLogger(__name__)

# Every text sent into a pane is appended here (#459), next to state.json. It rolls over to
# sends.jsonl.1 once it grows past SEND_LOG_MAX_BYTES, so only the last two generations are kept.
SEND_LOG = Path(os.environ.get("ORCBOARD_STATE", "~/.local/state/orcboard/state.json")).expanduser().parent / "sends.jsonl"
SEND_LOG_MAX_BYTES = 512 * 1024
SEND_TEXT_CHARS = 200
_send_log_lock = threading.Lock()
_sending = threading.local()  # the API path a send in this thread is for, see sending_from


class HerdrError(RuntimeError):
    """kind: "missing" (no herdr command), "not_running" (no server), "invalid" (refused before anything was typed:
    a bad pane id, no text, too long), or "error" (Herdr may or may not have typed: a timeout, any other failure).
    remote: the machine label when a `herdr --machine` command ran and failed (#2617), else None. Such a failure is
    never "not_running": a connection failure does not prove that the remote Herdr typed nothing."""

    def __init__(self, message, kind="error", remote=None):
        super().__init__(message)
        self.kind = kind
        self.remote = remote


# What the page says for the herdr error codes a person can act on.
WORDS = {
    "agent_blocked": "它在等按键（权限确认或选项），去 pane 里按",
    "agent_not_found": "这个 pane 里已经没有 agent 了",
}


def error_message(stderr, code):
    """herdr reports failures as one JSON object on stderr: {"error": {"code", "message"}}."""
    text = (stderr or "").strip()
    try:
        err = json.loads(text)["error"]
        return WORDS.get(err.get("code")) or err.get("message") or err.get("code") or text
    except (ValueError, KeyError, TypeError, AttributeError):
        return text or f"herdr exited {code}"


def error_kind(stderr):
    """The herdr code for "the CLI is installed but its server is down"."""
    try:
        code = json.loads((stderr or "").strip())["error"]["code"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return "error"
    return "not_running" if code == "server_not_running" else "error"


def _run(*args, timeout=10, machine=None):
    """Run `herdr <args>`; with machine, `herdr --machine <machine> <args>` on that remote Herdr (#2612)."""
    argv = ["herdr", "--machine", machine, *args] if machine else ["herdr", *args]
    try:
        readonly.check_exec(argv)
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise HerdrError(f"herdr {args[0]}: {e}", kind="missing") from e
    except OSError as e:
        sub = args[1] if len(args) > 1 else ""
        raise HerdrError(f"herdr {args[0]} {sub}: {e}".rstrip()) from e
    except subprocess.TimeoutExpired as e:
        sub = args[1] if len(args) > 1 else ""
        LOG.warning("herdr %s %s timed out after %ss", args[0], sub, timeout)
        raise HerdrError(f"herdr {args[0]} {sub}: {e}".rstrip(), remote=machine) from e
    if out.returncode != 0:
        # A remote server_not_running may come after the text reached that machine: it is "error", may have typed (#2617).
        kind = "error" if machine else error_kind(out.stderr)
        raise HerdrError(error_message(out.stderr, out.returncode), kind=kind, remote=machine)
    return out.stdout


# The failures that certainly typed nothing (E.9): the outbox may try these again. Every other failure may have typed.
# A remote send that ran is never one of these (_run files it as "error"), so only missing and invalid reach here for it.
NOT_TYPED_KINDS = ("missing", "not_running", "invalid")


def not_typed(error):
    """Whether a HerdrError proves that nothing reached the pane."""
    return isinstance(error, HerdrError) and error.kind in NOT_TYPED_KINDS


def _check_pane(pane):
    if not PANE_ID.match(pane or ""):
        raise HerdrError(f"not a pane id: {pane!r}", kind="invalid")


# The saved machine list, kept for MACHINES_TTL seconds so a remote read does not run `machine list` each time (#2614).
MACHINES_TTL = 60
_machines_cache = None  # (taken at, monotonic seconds; [{"label", "target", "enabled"}])
_machines_lock = threading.Lock()


def forget_machines():
    """Drop the cached machine list: the next remote read lists the machines again."""
    global _machines_cache
    with _machines_lock:
        _machines_cache = None


def _known_machines():
    """machines(), at most MACHINES_TTL seconds old."""
    global _machines_cache
    now = time.monotonic()
    with _machines_lock:
        cached = _machines_cache
    if cached is not None and now - cached[0] < MACHINES_TTL:
        return cached[1]
    try:
        listed = machines()
    except ValueError as e:  # `machine list` printed something that is not JSON: say so, as a Herdr failure
        raise HerdrError(f"herdr machine list: {e}") from e
    with _machines_lock:
        _machines_cache = (now, listed)
    return listed


def _route(pane, allow_remote):
    """(machine or None, the pane id on that machine). A local id stays as it is. A remote `<machine>/<pane>` is
    taken only when allow_remote and the machine is in the saved list and enabled; anything else is invalid."""
    match = REMOTE_PANE_ID.match(pane or "") if allow_remote else None
    if match:
        machine, local = match.group(1), match.group(2)
        if any(m["label"] == machine and m["enabled"] for m in _known_machines()):
            return machine, local
    _check_pane(pane)  # a refused remote id is not a local id either, so this refuses it too
    return None, pane


def normalize_agents(snapshot):
    """Fill in what a pane is missing and drop the panes that cannot be placed (#454).

    Herdr lists a pane whose restore failed without its `agent` key, though `agent_session.agent` still
    names the harness. Every reader indexes `agent` directly, so one such pane used to fail the whole
    round and blank the board. Here it gets its harness back, or is dropped when it has none."""
    kept = []
    for entry in snapshot.get("agents") or []:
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
    return {**snapshot, "agents": kept}


def snapshot():
    return normalize_agents(json.loads(_run("api", "snapshot"))["result"]["snapshot"])


def machines():
    """The remote machines saved in the local Herdr, in its order: [{"label", "target", "enabled"}] (#2612)."""
    listed = json.loads(_run("machine", "list", "--json"))
    return [
        {"label": m.get("label"), "target": m.get("target"), "enabled": bool(m.get("enabled"))}
        for m in listed or [] if isinstance(m, dict) and m.get("label")
    ]


def remote_snapshot(machine, timeout):
    """`herdr --machine <machine> api snapshot`, normalized like the local snapshot (#2612). Read-only."""
    return normalize_agents(json.loads(_run("api", "snapshot", machine=machine, timeout=timeout))["result"]["snapshot"])


# A remote read goes over SSH; measured 0.1-0.65 s (2026-11-30), so 8 s is only for a machine that hangs.
REMOTE_READ_TIMEOUT = 8


def read(pane, source="detection", lines=None):
    """The pane's screen. A remote `<machine>/<pane>` is read through `herdr --machine` (#2614)."""
    machine, local = _route(pane, allow_remote=True)
    args = ["agent", "read", local, "--source", source]
    if lines:
        args += ["--lines", str(lines)]
    if machine:
        return _run(*args, machine=machine, timeout=REMOTE_READ_TIMEOUT)
    return _run(*args)


def focus(pane):
    _route(pane, allow_remote=False)
    _run("agent", "focus", pane)


def _process_table():
    readonly.check_exec(["ps", "-axo", "pid=,ppid=,args="])
    out = subprocess.run(
        ["ps", "-axo", "pid=,ppid=,args="],
        capture_output=True,
        text=True,
        timeout=3,
    )
    if out.returncode != 0:
        raise OSError(out.stderr.strip() or f"ps exited {out.returncode}")

    processes = {}
    for line in out.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) != 3:
            continue
        try:
            pid, ppid = int(fields[0]), int(fields[1])
        except ValueError:
            continue
        processes[pid] = (ppid, fields[2])
    return processes


def _is_tui_client(args):
    try:
        argv = shlex.split(args)
    except ValueError:
        return False
    if not argv or os.path.basename(argv[0]) != "herdr":
        return False
    return all(arg.startswith("-") for arg in argv[1:])


def _app_ancestor(pid, processes):
    seen = set()
    while pid and pid not in seen:
        seen.add(pid)
        proc = processes.get(pid)
        if not proc:
            return None
        ppid, args = proc
        marker = ".app/Contents/MacOS/"
        index = args.find(marker)
        if index >= 0:
            return args[:index + len(".app")]
        pid = ppid
    return None


def raise_terminal():
    """Bring the terminal hosting the local Herdr TUI to the front on macOS."""
    if sys.platform != "darwin" or os.environ.get("ORCBOARD_NO_RAISE") == "1":
        return
    try:
        processes = _process_table()
        for pid, (_, args) in processes.items():
            if not _is_tui_client(args):
                continue
            app = _app_ancestor(pid, processes)
            if not app:
                continue
            readonly.check_exec(["open", "-a", app])
            out = subprocess.run(
                ["open", "-a", app],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if out.returncode != 0:
                LOG.warning("could not raise terminal: %s", out.stderr.strip() or f"open exited {out.returncode}")
            return
        LOG.warning("could not raise terminal: local Herdr TUI app not found")
    except Exception as e:
        LOG.warning("could not raise terminal: %s", e)


def send_keys(pane, key):
    """Send one digit key or "esc" to an interactive choice in the pane; a remote `<machine>/<pane>` through
    `herdr --machine` (#2617)."""
    machine, local = _route(pane, allow_remote=True)
    if not isinstance(key, str) or (key != "esc" and (len(key) != 1 or key not in "0123456789")):
        raise HerdrError("只接受单个数字键或 esc", kind="invalid")
    if machine:
        _run("agent", "send-keys", local, key, machine=machine, timeout=20)
    else:
        _run("agent", "send-keys", local, key)
    source, project, send_id, item_ids = current_origin()
    _record_send(local, key, source, project, send_id, item_ids, machine=machine)


MAX_PROMPT = 4000


@contextmanager
def sending_from(source, project="", send_id="", item_ids=()):
    """Name the API path (source) and workspace (project) that the sends inside this block come from,
    so the send log can say who asked for each message (#459). The outbox adds the send's number and the numbers
    of the items it carries (#872)."""
    previous = getattr(_sending, "origin", None)
    _sending.origin = (source, project, send_id, tuple(item_ids))
    try:
        yield
    finally:
        _sending.origin = previous


def current_origin():
    """(source, project, send_id, item_ids) of the sending_from block this thread is in; empty values outside one."""
    return getattr(_sending, "origin", None) or ("", "", "", ())


def prompt(pane, text):
    """Type one message into the agent's prompt and submit it, as if you had typed it in the pane.
    Herdr refuses while the agent shows a permission prompt or a choice: those take key presses, not text.
    A message Herdr accepts is written to the send log with the origin set by sending_from, if any.
    A remote `<machine>/<pane>` is typed through `herdr --machine` (#2617)."""
    machine, local = _route(pane, allow_remote=True)
    text = (text or "").strip()
    if not text:
        raise HerdrError("没有内容", kind="invalid")
    if len(text) > MAX_PROMPT:
        raise HerdrError(f"太长了，超过 {MAX_PROMPT} 字", kind="invalid")
    _run("agent", "prompt", local, text, timeout=20, machine=machine)
    source, project, send_id, item_ids = current_origin()
    _record_send(local, text, source, project, send_id, item_ids, machine=machine)


def _record_send(pane, text, source, project, send_id="", item_ids=(), machine=None):
    """Append one JSON line describing a message that Herdr accepted. The text is redacted, then cut to 200 characters.
    send_id and item_id tie the line to the outbox (#872); both are empty for a send that did not come from it.
    A remote send adds "machine" and gives the pane id on that machine (#2617)."""
    item_ids = list(item_ids or ())
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **({"machine": machine} if machine else {}),
        "pane": pane,
        "project": project or "",
        "source": source or "",
        "send_id": send_id or "",
        "item_id": item_ids[0] if item_ids else "",
    }
    if len(item_ids) > 1:
        entry["item_ids"] = item_ids
    entry["text"] = infer.redact(text)[:SEND_TEXT_CHARS]
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    try:
        with _send_log_lock:
            SEND_LOG.parent.mkdir(parents=True, exist_ok=True)
            try:
                if SEND_LOG.stat().st_size > SEND_LOG_MAX_BYTES:
                    os.replace(SEND_LOG, SEND_LOG.with_name(SEND_LOG.name + ".1"))
            except FileNotFoundError:
                pass
            # The log holds what the Owner and the lead typed, so it is readable by its owner only.
            fd = os.open(SEND_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError as e:
        LOG.warning("could not write the send log: %s", e)
