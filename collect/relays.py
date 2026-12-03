"""Relay process tracking."""

import os



def alive(pid):
    """Whether process pid still runs (os.kill with signal 0)."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True
    return True


def running_relays(found):
    """{issue: step} for the relays that still run: not merged, and their pid is alive (#393).
    found is the watcher's {issue: {"step", "pid"}} for one workspace."""
    running = {}
    for number, relay in (found or {}).items():
        pid = relay.get("pid")
        if relay.get("step") != "merged" and isinstance(pid, int) and alive(pid):
            running[number] = _step_text(relay.get("step"))
    return running

from domain.relays import _step_text
