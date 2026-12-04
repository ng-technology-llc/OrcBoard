"""The remote Herdr machines, checked in the background (#2612).

Every ROUND_SECONDS this thread lists the machines saved in the local Herdr and asks each enabled one for its
snapshot, all in parallel, each limited to TIMEOUT_SECONDS. What it keeps per machine is read by build_board through
snapshot() (via PollLoop.machines_snapshot()). It never takes Poller.lock and the fast poll never runs a remote
command, so a slow or unreachable machine cannot slow the board down.

#2615: in each machine's own task it also keeps when each remote agent's status began and reads their status lines
(model, context, limit), one after another, stopping for the round once BUDGET_SECONDS have gone on that machine.
Each round it reads the worker prefix of every local project's lead.md, so build_board can put a remote agent in the
project its name belongs to without reading a file itself.

#2618: each round it also reads the visible screen of every remote agent that is blocked, once, before the status
lines, and keeps the single-choice dialog screen_dialog.parse finds there (the same parse a local lead's screen gets),
so build_board can put it on the row. Any other status keeps no dialog."""

import copy
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import common.beats as beats
from orc.base import terminal
import infer
from common.remote_ids import remote_id
import screen_dialog
from domain.screen import parse_context, parse_context_used, parse_model, parse_usage_limit

LOG = logging.getLogger("server")

TIMEOUT_SECONDS = 8  # per machine; an unreachable one fails after about 11 s otherwise
ROUND_SECONDS = 30  # pause between two rounds
ERROR_CHARS = 120
MAX_PARALLEL = 32
BUDGET_SECONDS = 20  # per machine and round: its snapshot and status line reads; what is left waits for the next round
READ_WORKING_SECONDS = 30  # a working agent's status line is read again this often
READ_OTHER_SECONDS = 120  # any other agent's this often; a status change reads it on the round that sees it
CHARTER_PREFIX = re.compile(r"^Worker prefix:\s*([a-z][a-z0-9]*)\b", re.MULTILINE)  # as skills/lead/scripts/reclaim.py


def _fresh(label, target):
    """A machine that has not been checked yet."""
    return {
        "label": label,
        "target": target,
        "state": "checking",
        "last_ok_at": None,
        "last_try_at": None,
        "seconds": None,
        "error": None,
        "agent_count": None,
        "raw": None,
        "panes": {},  # remote pane id on that machine: what is known of its agent (_track, _remember)
    }


def _one_line(error):
    """The first line of a failure, redacted and cut to ERROR_CHARS; never empty."""
    text = infer.redact(str(error) or "")
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    line = " ".join(line.split()) or type(error).__name__
    return line[:ERROR_CHARS]


class Machines(threading.Thread):
    def __init__(self, poller):
        super().__init__(name="machines", daemon=True)
        self.poller = poller  # its tracker's coord_dirs give the projects' worker prefixes (#2615)
        self._lock = threading.Lock()
        self._rows = []  # one record per machine, in the order `herdr machine list` gives
        self._prefixes = {}  # worker prefix: local workspace id (#2615)
        self._charters = {}  # lead.md path: (mtime_ns, its worker prefix or None)

    def run(self):
        while True:
            try:
                self.round()
            except Exception:
                LOG.exception("remote machines round failed")
            time.sleep(ROUND_SECONDS)

    def snapshot(self):
        """A deep copy of what is known: {"machines": one record per machine in Herdr's order,
        "prefixes": {worker prefix: local workspace id}}."""
        with self._lock:
            return copy.deepcopy({"machines": self._rows, "prefixes": self._prefixes})

    def _read_prefixes(self):
        """{worker prefix: local workspace id} from each project's lead.md, read again only when its mtime changes.
        A prefix two workspaces both claim is left out: neither takes those agents. Only the workspaces open in the
        local snapshot count: coord_dirs keeps the ids of closed ones too (jobs/poll.py merges, never drops)."""
        coord_dirs = getattr(getattr(self.poller, "tracker", None), "coord_dirs", None) or {}
        snap = getattr(self.poller, "snap", None)  # replaced whole by the poll, so the reference is read without a lock
        open_ids = ({ws.get("workspace_id") for ws in snap.get("workspaces") or () if isinstance(ws, dict)}
                    if isinstance(snap, dict) else None)  # None before the first poll: every workspace counts
        claims, seen = {}, {}
        for wid, dirs in list(coord_dirs.items()):
            if open_ids is not None and wid not in open_ids:
                continue
            for folder in dirs if isinstance(dirs, (list, tuple)) else [dirs]:
                prefix = self._charter_prefix(os.path.join(str(folder), "lead.md"), seen)
                if prefix:
                    claims.setdefault(prefix, set()).add(wid)
        self._charters = seen
        return {prefix: next(iter(wids)) for prefix, wids in claims.items() if len(wids) == 1}

    def _charter_prefix(self, path, seen):
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            return None
        cached = self._charters.get(path)
        if cached and cached[0] == mtime:
            seen[path] = cached
            return cached[1]
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                match = CHARTER_PREFIX.search(f.read())
        except OSError:
            return None
        seen[path] = (mtime, match.group(1) if match else None)
        return seen[path][1]

    def round(self):
        beats.begin("machines")
        try:
            try:
                prefixes = self._read_prefixes()
            except Exception:  # a broken coord folder must not stop the machines being checked
                LOG.exception("worker prefixes failed")
            else:
                with self._lock:
                    self._prefixes = prefixes
            try:
                listed = terminal.machines()
            except Exception as error:  # the local list failed: keep what is known
                LOG.warning("herdr machine list failed: %s", _one_line(error))
                return
            with self._lock:
                known = {row["label"]: row for row in self._rows}
                rows = []
                for entry in listed:
                    row = known.get(entry["label"]) or _fresh(entry["label"], entry.get("target"))
                    row["target"] = entry.get("target")
                    if not entry.get("enabled"):
                        row["state"] = "disabled"
                    elif row["state"] == "disabled":
                        row["state"] = "checking"
                    rows.append(row)
                self._rows = rows
            enabled = [entry["label"] for entry in listed if entry.get("enabled")]
            if enabled:
                with ThreadPoolExecutor(max_workers=min(len(enabled), MAX_PARALLEL),
                                        thread_name_prefix="machines") as pool:
                    list(pool.map(self._check, enabled))
        finally:
            beats.end("machines")

    def _check(self, label):
        beats.step("machines", label)
        began = time.monotonic()
        try:
            snap = terminal.snapshot(machine=label, timeout=TIMEOUT_SECONDS)
            error = None
        except Exception as caught:
            snap, error = None, caught
        took = time.monotonic() - began
        now = time.time()
        with self._lock:
            row = next((r for r in self._rows if r["label"] == label), None)
            if row is None:  # gone from the list while it was checked
                return
            row["last_try_at"] = now
            if error is None:
                row.update({
                    "state": "online",
                    "last_ok_at": now,
                    "seconds": round(took, 2),
                    "error": None,
                    "agent_count": len(snap.get("agents") or []),
                    "raw": snap,
                })
                due = _track(row, snap, now, time.monotonic())
                blocked = [(pane, rec["agent"]) for pane, rec in row["panes"].items() if rec.get("status") == "blocked"]
            else:  # the last success stays: last_ok_at, seconds, agent_count, raw, panes
                row["state"] = "offline"
                row["error"] = _one_line(error)
                due, blocked = [], []
        self._read_dialogs(label, blocked, began)
        self._read_status_lines(label, due, began)

    def _read_dialogs(self, label, blocked, began):
        """Read the visible screen of each blocked agent once, in this machine's task and within its BUDGET_SECONDS,
        and keep the dialog it shows (None when it shows none or cannot be read). No lock is held while reading."""
        for pane, kind in blocked:
            if time.monotonic() - began >= BUDGET_SECONDS:
                break  # not read this round: the last dialog stays while the agent stays blocked
            try:
                dialog = screen_dialog.parse(terminal.read(remote_id(label, pane), source="visible"))
            except Exception:  # an unreadable screen shows no dialog
                dialog = None
            with self._lock:
                row = next((r for r in self._rows if r["label"] == label), None)
                rec = (row or {}).get("panes", {}).get(pane)
                if rec is not None and rec.get("agent") == kind and rec.get("status") == "blocked":
                    rec["dialog"] = dialog

    def _read_status_lines(self, label, due, began):
        """Read the status lines due, one after another in this machine's task, until BUDGET_SECONDS have gone since
        it began this round. Each read is kept as soon as it is in; no lock is held while reading."""
        for pane, kind, status in due:
            if time.monotonic() - began >= BUDGET_SECONDS:
                break
            try:
                screen = terminal.read(remote_id(label, pane), source="detection")
            except Exception:  # an unreadable screen shows nothing, as a local one does (jobs/poll.py refresh_model)
                screen = ""
            at = time.time()
            reading = {
                "model": None, "effort": None,
                "context": parse_context(kind, screen),
                "context_used": parse_context_used(kind, screen),
                "quota": parse_usage_limit(kind, screen, at),
            }
            reading["model"], reading["effort"] = parse_model(kind, screen)
            with self._lock:
                row = next((r for r in self._rows if r["label"] == label), None)
                rec = (row or {}).get("panes", {}).get(pane)
                if rec is not None and rec.get("agent") == kind:
                    _remember(rec, reading, status, time.monotonic())


def _track(row, snap, now, mono):
    """Keep when each remote agent's status began, and say whose status line is due: [(pane, kind, status)].

    First seen: since = now, not exact. A changed status: since = now, exact. A pane gone from the snapshot is
    forgotten. Due: never read, its status changed since the last read, or the last read is older than
    READ_WORKING_SECONDS (working) or READ_OTHER_SECONDS (any other status); never read first, then oldest read."""
    known = row.get("panes") or {}
    panes, due = {}, []
    for agent in snap.get("agents") or ():
        pane, kind = agent.get("pane_id"), agent.get("agent")
        if not pane or not kind:
            continue
        status = agent.get("agent_status") or "unknown"
        rec = known.get(pane)
        if rec is None or rec.get("agent") != kind:
            rec = {"agent": kind, "status": status, "since": now, "exact": False}
        elif rec.get("status") != status:
            rec.update(status=status, since=now, exact=True)
        if status != "blocked":
            rec.pop("dialog", None)  # a dialog is kept only while the agent is blocked (#2618)
        panes[pane] = rec
        every = READ_WORKING_SECONDS if status == "working" else READ_OTHER_SECONDS
        if rec.get("read_at") is None or rec.get("read_status") != status or mono - rec["read_at"] >= every:
            due.append((pane, kind, status))
    row["panes"] = panes
    # Never read first, then the oldest read: when a round cannot read them all, the ones left go first next time.
    due.sort(key=lambda d: (panes[d[0]].get("read_at") is not None, panes[d[0]].get("read_at") or 0))
    return due


def _remember(rec, reading, status, mono):
    """What one status line read shows, kept like Tracker.remember_model: a read without a model keeps the last one."""
    rec.update(read_at=mono, read_status=status, context=reading["context"], context_used=reading["context_used"],
               quota=reading["quota"])
    if reading["model"]:
        rec.update(model=reading["model"], effort=reading["effort"])
