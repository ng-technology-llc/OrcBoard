"""Wake leads and dispatched Claude workers stopped on usage limits once recovered.

Claude Code leaves a usage-limit error as the last message of the session's transcript.
When a managed session is idle, done, or blocked on such an error, the board checks
/api/usage readings (falling back to the reset clock named in the error or dialog) and
queues one wake-up message per error UUID through the outbox, reading its delivery status
back each round.
"""

import json
import logging
from pathlib import Path

from orc.base import terminal
from orc.base.terminal import TerminalError
from act import outbox
from collect import transcript_reader
import common.timefmt
from common.names import _ROLE_TAGS, _parse_worker_name, is_lead_name
from domain.quota_recovery import decide
from domain.screen import parse_limit_dialog, parse_usage_limit, usage_limit_reset, usage_limit_window
import store.db as store_db

LOG = logging.getLogger(__name__)
CHECK_SECONDS = 30  # how often the transcripts are looked at
GRACE_SECONDS = 120  # wait this long after the reset before waking the session
OLD_STOP_SECONDS = 24 * 3600  # ignore first-seen stops older than this when no future reset remains
RESTOP_WINDOW_SECONDS = 600  # a new stop within this window after a wake increments restops backoff
KEEP_OUTCOMES = 200  # how many handled errors to remember, so none is woken twice
MESSAGE = (
    "【看板自动消息】额度已经恢复（原定 {clock} 重置）。这不是 Owner 的回答，也不批准任何待决事项。"
    "请接着做被额度打断的工作。"
)
READING_MESSAGE = (
    "【看板自动消息】额度已经恢复（用量已恢复）。这不是 Owner 的回答，也不批准任何待决事项。"
    "请接着做被额度打断的工作。"
)
_OUTBOX_LIVE_STATUSES = set(outbox.LIVE)
_UNSET = object()


def _parse_suffixed_worker(name):
    if not name:
        return None
    parsed = _parse_worker_name(name)
    if parsed is not None:
        return parsed
    if len(name) >= 2 and "a" <= name[-1] <= "z" and name[-2].isdigit():
        return _parse_worker_name(name[:-1])
    return None


def _is_relay_name(name):
    parsed = _parse_suffixed_worker(name)
    return bool(parsed and _ROLE_TAGS[parsed[1]]["kind"] == "process")


def _is_ticket_worker_name(name):
    parsed = _parse_suffixed_worker(name)
    return bool(parsed and _ROLE_TAGS[parsed[1]]["kind"] != "process")


def _dispatched_workers(coord_dirs):
    """Return {(name, pane)} recorded in workers.* of any coord directory's dispatch-*.json."""
    found = set()
    if not isinstance(coord_dirs, dict):
        return found
    seen_dirs = set()
    for dirs in coord_dirs.values():
        if not isinstance(dirs, (list, tuple, set)):
            continue
        for raw_dir in dirs:
            if not isinstance(raw_dir, str) or not raw_dir or raw_dir in seen_dirs:
                continue
            seen_dirs.add(raw_dir)
            coord_path = Path(raw_dir)
            if not coord_path.is_dir():
                continue
            for path in sorted(coord_path.glob("dispatch-*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                workers = data.get("workers")
                if not isinstance(workers, dict):
                    continue
                for worker in workers.values():
                    if not isinstance(worker, dict):
                        continue
                    name = worker.get("name")
                    pane = worker.get("pane")
                    if isinstance(name, str) and name and isinstance(pane, str) and pane:
                        found.add((name, pane))
    return found


def _is_managed(agent, lead_workspaces, dispatched):
    if not isinstance(agent, dict) or agent.get("agent") != "claude":
        return False
    raw_name = agent.get("name")
    if not isinstance(raw_name, str):
        return False
    name = raw_name.strip()
    if not name:
        return False
    if is_lead_name(name):
        return True
    if _is_relay_name(name):
        return False
    pane = agent.get("pane_id")
    if isinstance(pane, str) and pane and (name, pane) in dispatched:
        return True
    ws = agent.get("workspace_id")
    return bool(ws and ws in lead_workspaces and _is_ticket_worker_name(name))


def _outbox_ts(item):
    for key in ("status_ts", "created_ts"):
        ts = item.get(key)
        if not isinstance(ts, bool) and isinstance(ts, (int, float)):
            return float(ts)
    return None


def _outbox_state(item):
    status = item.get("status")
    if status == "delivered":
        return "sent", _outbox_ts(item)
    if status in _OUTBOX_LIVE_STATUSES:
        return "waiting", None
    return "failed", _outbox_ts(item)


class Autoresume:
    def __init__(self, send=None, usage=None):
        self._uses_outbox = send is None
        self.send = send or self._through_outbox
        self.usage = usage
        self._wake_id = None
        self._wake_project = ""
        self._wake_payload = None
        self._wake_now = None
        self.checked_at = None
        self.panes = {}  # pane -> entry to show on the board
        self.outcomes = {}  # error uuid -> entry that was woken or failed; never handled again
        self._followed = {}  # error uuid -> {"reset_at": float | None, "restops": int}
        self._ignored = {}  # first-seen old stop uuids excluded from tracking (ordered set)
        self._last_woke = {}  # pane -> epoch seconds when last woken
        self._restops = {}  # pane -> consecutive rapid restop count

    def _read_usage(self):
        if not callable(self.usage):
            return None
        try:
            return self.usage()
        except Exception:
            LOG.warning("reading usage snapshot failed", exc_info=True)
            return None

    def _get_outbox_item(self, uuid):
        if not self._uses_outbox:
            return None
        if not store_db.is_open() and not store_db.get_db_path().exists():
            return None
        return outbox.get_item(f"resume-{uuid}")

    def _read_limit_dialog(self, pane, at):
        try:
            screen_text = terminal.read(pane, source="detection")
        except TerminalError:
            return None
        return parse_limit_dialog(screen_text, at)

    def _known_reset_at(self, uuid, prior, record):
        if uuid in self._followed and self._followed[uuid].get("reset_at") is not None:
            return self._followed[uuid]["reset_at"]
        if prior and prior.get("uuid") == uuid and prior.get("reset_at") is not None:
            return prior["reset_at"]
        if uuid in self.outcomes and self.outcomes[uuid].get("reset_at") is not None:
            return self.outcomes[uuid]["reset_at"]
        return usage_limit_reset(record["text"], record["at"])

    def check(self, agents, locator, now, coord_dirs=None):
        """Look at every managed Claude session. Returns {pane: entry} to show, or None when not due yet.

        agents: the agents of a Herdr snapshot; locator: a transcript_locate.Locator, or None;
        coord_dirs: {workspace_id: [coord_dir, ...]} for reading dispatch-*.json worker records.
        """
        if self.checked_at is not None and now - self.checked_at < CHECK_SECONDS:
            return None
        self.checked_at = now
        agent_list = agents or []
        lead_workspaces = {
            a.get("workspace_id")
            for a in agent_list
            if isinstance(a, dict) and is_lead_name(a.get("name")) and a.get("workspace_id")
        }
        dispatched = _dispatched_workers(coord_dirs)
        usage_snapshot = self._read_usage()
        shown = {}
        for agent in agent_list:
            if not _is_managed(agent, lead_workspaces, dispatched):
                continue
            pane = agent.get("pane_id")
            if not pane:
                continue
            status = agent.get("agent_status")
            workspace = agent.get("workspace_id") or ""
            record = None
            if status in ("idle", "done", "blocked") and locator is not None:
                raw_record = transcript_reader.latest_rate_limit(locator.find(agent))
                if (
                    isinstance(raw_record, dict)
                    and raw_record.get("uuid")
                    and isinstance(raw_record.get("at"), (int, float))
                    and not isinstance(raw_record.get("at"), bool)
                    and parse_usage_limit("claude", raw_record.get("text"), raw_record["at"]) is not None
                ):
                    record = raw_record
            entry = self._advance(
                pane,
                status,
                record,
                self.panes.get(pane),
                now,
                workspace=workspace,
                usage_snapshot=usage_snapshot,
            )
            if entry:
                shown[pane] = entry
        self.panes = shown
        return dict(shown)

    def _advance(self, pane, status, record, prior, now, workspace="", usage_snapshot=_UNSET):
        if status not in ("idle", "done", "blocked"):
            return None
        if record is None:
            # After the wake-up, keep saying so until the session starts working again.
            if prior and status in ("idle", "done"):
                if self._uses_outbox:
                    item = self._get_outbox_item(prior["uuid"])
                    if item is not None:
                        state, at = _outbox_state(item)
                        if state != "waiting":
                            return {**prior, "state": state, "at": at}
                        return None
                if prior["state"] != "waiting":
                    return prior
            return None

        uuid = record["uuid"]
        stop_at = record["at"]
        outbox_item = self._get_outbox_item(uuid)
        if outbox_item is not None:
            reset_at = self._known_reset_at(uuid, prior, record)
            state, at = _outbox_state(outbox_item)
            entry = {"uuid": uuid, "reset_at": reset_at, "state": state, "at": at}
            self.outcomes[uuid] = entry
            while len(self.outcomes) > KEEP_OUTCOMES:
                del self.outcomes[next(iter(self.outcomes))]
            return entry

        if not self._uses_outbox:
            outcome = self.outcomes.get(uuid)
            if outcome is not None:
                return outcome

        if uuid in self._ignored:
            return None

        is_blocked = status == "blocked"
        dialog = self._read_limit_dialog(pane, stop_at) if is_blocked else None

        reset_at = self._known_reset_at(uuid, prior, record)
        if reset_at is None and dialog is not None:
            reset_at = dialog.get("reset_at")

        already_followed = uuid in self._followed or (prior is not None and prior.get("uuid") == uuid)
        if not already_followed:
            if now - stop_at >= OLD_STOP_SECONDS and (reset_at is None or now - reset_at >= OLD_STOP_SECONDS):
                self._ignored[uuid] = True
                while len(self._ignored) > KEEP_OUTCOMES:
                    del self._ignored[next(iter(self._ignored))]
                return None

        if uuid not in self._followed:
            last_woke = self._last_woke.get(pane)
            if last_woke is not None and 0 <= stop_at - last_woke < RESTOP_WINDOW_SECONDS:
                restops = self._restops.get(pane, 0) + 1
            else:
                restops = 0
            self._restops[pane] = restops
            self._followed[uuid] = {"reset_at": reset_at, "restops": restops}
            while len(self._followed) > KEEP_OUTCOMES:
                del self._followed[next(iter(self._followed))]
        else:
            if self._followed[uuid]["reset_at"] is None and reset_at is not None:
                self._followed[uuid]["reset_at"] = reset_at
            restops = self._followed[uuid]["restops"]

        entry = {"uuid": uuid, "reset_at": reset_at, "state": "waiting", "at": None}
        if is_blocked and dialog is None:
            return entry

        if usage_snapshot is _UNSET:
            usage_snapshot = self._read_usage()
        stop = {
            "at": stop_at,
            "reset_at": reset_at,
            "window": usage_limit_window(record["text"]),
        }
        decision = decide(stop, usage_snapshot, now, restops=restops)
        if decision.get("verdict") == "recovered":
            self._wake(
                pane,
                entry,
                now,
                by=decision.get("by"),
                project=workspace,
                esc_first=is_blocked and dialog is not None,
            )
        return entry

    def _through_outbox(self, pane, text):
        """Queue the wake-up in the outbox (#872). The item is named after the error it answers, so the same limit
        error cannot queue it twice; the outbox types it on its next round and never retypes one it is unsure of."""
        raw = {
            "id": self._wake_id,
            "project": self._wake_project,
            "pane": pane,
            "kind": "resume",
            "text": text,
            "source": "autoresume",
        }
        if self._wake_payload is not None:
            raw["payload"] = dict(self._wake_payload)
        outbox.put_item(raw, now=self._wake_now)

    def _wake(self, pane, entry, now, by="reset_time", project="", esc_first=False):
        if by == "reading" or entry.get("reset_at") is None:
            text = READING_MESSAGE
        else:
            clock = common.timefmt.clock_text(entry["reset_at"], now)
            text = MESSAGE.format(clock=clock)
        self._wake_id = f"resume-{entry['uuid']}"
        self._wake_project = project or ""
        self._wake_payload = {"esc_first": True} if esc_first else None
        self._wake_now = now
        try:
            self.send(pane, text)
            self._last_woke[pane] = now
            if self._uses_outbox:
                item = self._get_outbox_item(entry["uuid"])
                if item is not None:
                    state, at = _outbox_state(item)
                    entry.update(state=state, at=at)
                else:
                    entry.update(state="waiting", at=None)
            else:
                entry.update(state="sent", at=now)
        except (TerminalError, ValueError) as e:
            LOG.warning("auto-wake of %s failed: %s", pane, e)
            entry.update(state="failed", at=now)
        finally:
            self._wake_payload = None
            self._wake_project = ""
            self._wake_now = None
        self.outcomes[entry["uuid"]] = entry
        while len(self.outcomes) > KEEP_OUTCOMES:
            del self.outcomes[next(iter(self.outcomes))]
