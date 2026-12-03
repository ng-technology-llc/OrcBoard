"""The remote Herdr machines and their agents as the page shows them (#2612, #2615). Pure: no processes, no files.

A remote agent whose name starts with a local project's worker prefix (`Worker prefix:` in that project's lead.md)
is shown in that project, among its own agents; the others stay under their machine. Remote agents never enter the
local snapshot (Poller.snap): checking, auto-resume and cleanup read that, so they never see a remote pane. A reply to a
remote agent is checked against Machines.snapshot() instead (send_refusal) and filed under outbox_project (#2617).
A blocked remote agent whose screen shows a single-choice dialog carries it as the row's `dialog` (#2618)."""

from common.remote_ids import remote_id, split_remote
from common.timefmt import _utc_z
from domain.workers import agent_row

STATES = ("checking", "online", "offline", "disabled")


def _moment(ts):
    return _utc_z(ts) if isinstance(ts, (int, float)) else None


def machine_rows(snapshot):
    """The per-machine records of Machines.snapshot(): its "machines" list (a bare list is taken as that list)."""
    if isinstance(snapshot, dict):
        snapshot = snapshot.get("machines")
    return [row for row in snapshot or [] if isinstance(row, dict) and row.get("label")]


def prefixes_of(snapshot):
    """The worker prefix table of Machines.snapshot(): {prefix: local workspace id}; {} when there is none."""
    found = snapshot.get("prefixes") if isinstance(snapshot, dict) else None
    return dict(found) if isinstance(found, dict) else {}


def machines_view(snapshot, now, unassigned=None, assigned=None):
    """board.machines from Machines.snapshot(): one entry per machine in Herdr's order, moments in UTC with Z.

    The raw remote snapshot stays out. A machine never reached has last_ok_at and agent_count None.
    unassigned: {label: [agent rows]} of the remote agents no project takes; assigned: {label: [{"pane", "project"}]}
    of those a project takes (only a pointer: the row itself is in that project)."""
    rows = []
    for row in machine_rows(snapshot):
        state = row.get("state")
        label = row["label"]
        rows.append({
            "label": label,
            "target": row.get("target"),
            "state": state if state in STATES else "checking",
            "last_ok_at": _moment(row.get("last_ok_at")),
            "last_try_at": _moment(row.get("last_try_at")),
            "seconds": row.get("seconds"),
            "error": row.get("error") or None,
            "agent_count": row.get("agent_count"),
            "agents": list((unassigned or {}).get(label) or ()),
            "assigned": list((assigned or {}).get(label) or ()),
        })
    return rows


def project_of(name, prefixes):
    """The local workspace a remote agent belongs to, by its name `<prefix>-<rest>`; None when no project takes it.

    A lead's name (lead-*) is never taken: a remote lead is not a local project's lead."""
    if not isinstance(name, str) or "-" not in name:
        return None
    prefix, rest = name.split("-", 1)
    if not prefix or not rest or prefix == "lead":
        return None
    return (prefixes or {}).get(prefix)


class RemoteTracker:
    """The read-only stand-in for the tracker that domain.workers.agent_row reads, for one machine's agents.

    Status starts, models, context and limits come from what jobs.machines recorded for the remote panes (keyed by
    the remote pane id); projects is the real tracker's, so the ticket title and role of an agent a project takes are
    looked up the same way as a local agent's."""

    def __init__(self, tracker, remote_state):
        self._tracker = tracker
        self._state = remote_state or {}
        self.panes = {pane: {"status": rec.get("status"), "since": rec["since"], "exact": bool(rec.get("exact"))}
                      for pane, rec in self._state.items() if isinstance(rec.get("since"), (int, float))}
        self.pane_seen = {}

    @property
    def projects(self):
        return getattr(self._tracker, "projects", None) or {}

    def _read(self, pane, kind):
        rec = self._state.get(pane) or {}
        return rec if rec.get("agent") == kind else {}

    def model_for(self, pane, kind):
        rec = self._read(pane, kind)
        return rec.get("model"), rec.get("effort")

    def quota_for(self, pane, kind):
        return self._read(pane, kind).get("quota")

    def context_for(self, pane, kind):
        return self._read(pane, kind).get("context")

    def context_used_for(self, pane, kind):
        return self._read(pane, kind).get("context_used")

    def resume_for(self, pane):
        return None


def remote_rows(machines_snapshot, prefixes, now, tracker, gh):
    """(by_ws, unassigned): the agent rows of every remote agent, made with the local agent_row.

    by_ws: {local workspace id: [rows]} of the agents a project's prefix takes; unassigned: {machine label: [rows]} of
    the others. A machine that cannot be reached keeps its last rows, marked machine_offline."""
    by_ws, unassigned = {}, {}
    for machine in machine_rows(machines_snapshot):
        raw = machine.get("raw")
        if not isinstance(raw, dict):
            continue
        label = machine["label"]
        offline = machine.get("state") != "online"
        last_ok = _moment(machine.get("last_ok_at"))
        state = {remote_id(label, pane): rec for pane, rec in (machine.get("panes") or {}).items()}
        remote = RemoteTracker(tracker, state)
        for agent in raw.get("agents") or ():
            if not isinstance(agent, dict) or not (agent.get("pane_id") and agent.get("workspace_id") and agent.get("agent")):
                continue
            wid = project_of(agent.get("name"), prefixes)
            remote_ws = remote_id(label, agent["workspace_id"])
            copied = dict(agent, pane_id=remote_id(label, agent["pane_id"]), workspace_id=wid or remote_ws,
                          tab_id=remote_id(label, agent["tab_id"]) if agent.get("tab_id") else None,
                          name=agent.get("name") or "", agent_status=agent.get("agent_status") or "unknown")
            slug = (gh.get("repos") or {}).get(wid) if wid else None
            row = agent_row(copied, remote, now, slug=slug, gh=gh, titles=tracker, activity=None, background=None)
            if wid is None:
                row["brief"] = ""  # no project, so no ticket to name
            row.update(machine=label, remote=True, machine_offline=offline, machine_last_ok_at=last_ok, project=wid,
                       remote_workspace=remote_ws)
            dialog = (state.get(copied["pane_id"]) or {}).get("dialog")
            if not offline and copied["agent_status"] == "blocked" and isinstance(dialog, dict):
                row["dialog"] = {k: dialog[k] for k in ("tool_id", "header", "question", "options") if k in dialog}
            if wid is None:
                unassigned.setdefault(label, []).append(row)
            else:
                by_ws.setdefault(wid, []).append(row)
    return by_ws, unassigned


def outbox_project(pane, board):
    """The outbox project of a message to the remote pane (#2617), from build_board's result: the project whose
    all_agents holds the pane's row when that project has a lead (the item then sits in lead.held, like a local
    worker's); else `<machine label>/` (it shows under that machine). The one place this is decided."""
    for project in (board or {}).get("projects") or ():
        if not isinstance(project, dict) or not project.get("lead"):
            continue
        if any(isinstance(row, dict) and row.get("pane") == pane for row in project.get("all_agents") or ()):
            return project["id"]
    return f"{split_remote(pane)[0]}/"


def send_refusal(pane, machines_snapshot):
    """Why a message to the remote pane must not be sent (#2617), or None: it is sent only while its machine is online
    and that machine's last snapshot lists the pane as an agent. Machines.snapshot() is the one source."""
    machine, local = split_remote(pane)
    row = next((r for r in machine_rows(machines_snapshot) if r["label"] == machine), None)
    if row is None or row.get("state") != "online":
        return "这台机器现在连不上，没有发"
    agents = (row.get("raw") or {}).get("agents") if isinstance(row.get("raw"), dict) else None
    if not any(isinstance(a, dict) and a.get("pane_id") == local and a.get("agent") for a in agents or ()):
        return "这个窗格不在当前快照里，等一轮刷新后再试"
    return None


def agent_status(pane, machines_snapshot):
    """The remote pane's agent_status in its machine's last snapshot, or None when the machine is not online or does
    not list the pane as an agent (#2618: a dialog is answered only while this is "blocked")."""
    if send_refusal(pane, machines_snapshot):
        return None
    machine, local = split_remote(pane)
    row = next(r for r in machine_rows(machines_snapshot) if r["label"] == machine)
    agent = next(a for a in row["raw"]["agents"] if isinstance(a, dict) and a.get("pane_id") == local and a.get("agent"))
    return agent.get("agent_status") or "unknown"
