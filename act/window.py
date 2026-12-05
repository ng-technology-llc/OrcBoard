"""Terminal window focus and raise helpers for the board."""

import logging
import os
import shlex
import subprocess
import sys

from orc.base import terminal
import readonly

LOG = logging.getLogger(__name__)


def focus(pane):
    """Switch focus to a local terminal pane."""
    terminal.focus(pane)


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
    if not argv:
        return False
    prog = os.path.basename(argv[0])
    if prog == "herdr":
        return all(arg.startswith("-") for arg in argv[1:])
    if prog == "hc":
        rest = [arg for arg in argv[1:] if not arg.startswith("-")]
        return not rest or rest[0] == "attach"
    return False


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
    """Bring the terminal hosting the local Herdr or hc TUI to the front on macOS."""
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
        LOG.warning("could not raise terminal: local terminal TUI app not found")
    except Exception as e:
        LOG.warning("could not raise terminal: %s", e)
