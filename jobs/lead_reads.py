"""Reads and caches lead questions, requests, and coordination states."""

import logging
from datetime import datetime, timezone
from pathlib import Path

from common.names import is_lead_name
from orc.base import terminal
from orc.base.terminal import TerminalError
import infer
import lead_health
import lead_questions
import lead_requests
import screen_dialog

LOG = logging.getLogger("server")

ASK_BODY_RETRY = 60  # seconds before retrying a body GitHub did not return; each further failure doubles it

ASK_BODY_RETRY_MAX = 600  # the longest wait before retrying one issue body


_NO_QUESTIONS_FILE = {"present": False, "error": None, "path": None, "lead_pane": None, "updated_at": None, "cards": []}

_NO_REQUESTS_FILE = {"present": False, "error": None, "path": None, "lead_pane": None, "updated_at": None, "rows": []}


class LeadReads:
    def _lead_questions(self, snap, coord_dirs):
        """{workspace id: what its lead's questions.json says} for each workspace with a lead (#414).

        A problem with one workspace's file lands in that workspace's `error` and never stops the others.
        """
        found = {}
        for agent in snap.get("agents", []):
            wid = agent.get("workspace_id")
            if not wid or not is_lead_name(agent.get("name")):
                continue
            try:
                found[wid] = self._questions_file_of(coord_dirs.get(wid) or [])
            except Exception as e:
                found[wid] = {**_NO_QUESTIONS_FILE, "present": True, "error": infer.redact(f"读取失败：{e}")}
        return found


    def _questions_file_of(self, coord_dirs):
        """The newer questions.json among a project's coord directories, read only when it changed."""
        path, parsed, error = self._newest_coord_file(coord_dirs, "questions.json", self._questions_cache,
                                                      lead_questions.load)
        if path is None:
            return dict(_NO_QUESTIONS_FILE)
        lead = parsed.lead or {}
        pane = lead.get("pane")
        return {
            "present": True,
            "error": error,
            "path": str(path),
            "lead_pane": pane if isinstance(pane, str) else None,
            "updated_at": parsed.updated_at,
            "cards": lead_questions.cards(parsed),
        }


    def _lead_requests(self, snap, coord_dirs):
        """{workspace id: what its lead's requests.json says} for each workspace with a lead (#429).

        Same rules as _lead_questions: one workspace's trouble stays in its own entry.
        """
        found = {}
        for agent in snap.get("agents", []):
            wid = agent.get("workspace_id")
            if not wid or not is_lead_name(agent.get("name")):
                continue
            try:
                entry = self._requests_file_of(coord_dirs.get(wid) or [])
            except Exception as e:
                entry = {**_NO_REQUESTS_FILE, "present": True, "error": infer.redact(f"读取失败：{e}")}
            found[wid] = self._keep_requests_memory(wid, entry)
        return found


    def _keep_requests_memory(self, wid, entry):
        """Remember the project's last readable requests.json, and show it while the new one cannot be read (#472).

        The memory lives in the state file, so it survives a restart. A file that cannot be read shows the last readable
        rows (stale), with the time it first became unreadable; a project that never had a readable file shows none.
        A missing file is not kept here: docs/lead-requests-file.md says no file means the project does not use it.
        """
        if not entry.get("present"):
            return entry
        tracker = self.tracker
        if entry.get("error") is None:
            tracker.lead_requests_good[wid] = {"rows": entry["rows"], "updated_at": entry["updated_at"],
                                               "lead_pane": entry["lead_pane"]}
            tracker.lead_requests_broken.pop(wid, None)
            return {**entry, "stale": False, "error_since": None}
        broken = tracker.lead_requests_broken.get(wid) or {}
        since = broken.get("since") or datetime.now(timezone.utc).isoformat()
        tracker.lead_requests_broken[wid] = {"error": entry["error"], "since": since}
        good = tracker.lead_requests_good.get(wid)
        if good is None:
            return {**entry, "stale": False, "error_since": since}
        return {**entry, "rows": good["rows"], "updated_at": good["updated_at"], "lead_pane": good["lead_pane"],
                "stale": True, "error_since": since}


    def _requests_file_of(self, coord_dirs):
        """The newer requests.json among a project's coord directories, read only when it changed."""
        path, parsed, error = self._newest_coord_file(coord_dirs, "requests.json", self._requests_cache,
                                                      lead_requests.load)
        if path is None:
            return dict(_NO_REQUESTS_FILE)
        lead = parsed.lead or {}
        pane = lead.get("pane")
        return {
            "present": True,
            "error": error,
            "path": str(path),
            "lead_pane": pane if isinstance(pane, str) else None,
            "updated_at": parsed.updated_at,
            "rows": lead_requests.rows(parsed),
        }


    def _lead_coord(self, snap, coord_dirs):
        """{workspace id: its lead's seat.json and HANDOFF.md} for each workspace with a lead (#457, #716).

        Read in the same round as the lead's other files. A bad file lands in its own entry's `error`.
        """
        found = {}
        seen = set()
        for agent in snap.get("agents", []):
            wid = agent.get("workspace_id")
            if not wid or wid in seen:
                continue
            name = agent.get("name")
            if not is_lead_name(name) and name:
                continue
            seen.add(wid)
            try:
                found[wid] = self._seat_and_handoff_of(coord_dirs.get(wid) or [])
            except Exception as e:
                found[wid] = {"seat": {"present": True, "error": "读取失败", "pane": None, "session": None, "claimed_at": None},
                              "handoff": {"present": True, "error": "读取失败", "mtime": None}}
                LOG.warning("lead seat/handoff read failed for %s: %s", wid, e)
        return found


    def _seat_and_handoff_of(self, coord_dirs):
        """The newer seat.json and HANDOFF.md among a project's coord directories (#457)."""
        # Both files are a few KB at most, so they are read every round and not cached (#457).
        seat_path, seat, seat_error = self._newest_coord_file(coord_dirs, "seat.json", None, lead_health.read_seat)
        handoff_path, handoff, handoff_error = self._newest_coord_file(
            coord_dirs, "HANDOFF.md", None, lead_health.read_handoff)
        return {
            "seat": {"present": seat_path is not None, "error": seat_error, **(seat or {"pane": None, "session": None, "claimed_at": None})},
            "handoff": {"present": handoff_path is not None, "error": handoff_error,
                        "mtime": (handoff or {}).get("mtime"), "issues": (handoff or {}).get("issues")},
        }


    def _newest_coord_file(self, coord_dirs, name, cache, load):
        """(path, parsed, error) for the newer `name` among a project's coord directories (#414, #429).

        The file is parsed only when its (mtime, size) changed since the last read. Returns (None, None, None) when
        no coord directory has the file.
        """
        newest = None
        for coord in coord_dirs:
            path = Path(coord) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            if newest is None or stat.st_mtime_ns > newest[1].st_mtime_ns:
                newest = (path, stat)
        if newest is None:
            return None, None, None
        path, stat = newest
        key = (stat.st_mtime_ns, stat.st_size)
        if cache is None:  # not cached: the caller reads a small file every round
            parsed, error = load(path)
            if parsed is None and error is None:  # gone between the stat and the read
                return None, None, None
            return path, parsed, error
        cached = cache.get(str(path))
        if cached and cached[0] == key:
            _, parsed, error = cached
        else:
            parsed, error = load(path)
            if parsed is None and error is None:  # gone between the stat and the read
                return None, None, None
            cache[str(path)] = (key, parsed, error)
        return path, parsed, error


    def _screen_dialogs(self, snap, lead_facts):
        """Parse blocked leads' screens outside the board lock.

        Transcripts remain authoritative. These reads only cover the case where
        Claude Code has drawn the choice before recording its tool_use.
        """
        if not self.inferrer:
            return {}
        found = {}
        # A lead whose question the hook registered is read from the hook, not from its screen (#1380).
        # The live questions are the ones last published into the facts (every round, and on every beat or close),
        # so this takes no lock of its own: a question that lapsed since then costs one round of screen reading.
        hooked = set((getattr(self, "facts", None) or {}).get("hook_asks") or {})
        for agent in snap.get("agents", []):
            if (
                not is_lead_name(agent.get("name"))
                or agent.get("agent_status") != "blocked"
                or agent.get("pane_id") in hooked
            ):
                continue
            wid = agent.get("workspace_id")
            path = self.inferrer.locator.find(agent)
            if path and self.inferrer.reader.pending_tool(path, agent.get("agent")):
                continue
            try:
                text = terminal.read(agent["pane_id"], source="visible")
            except TerminalError:
                continue
            dialog = screen_dialog.parse(text)
            if dialog:
                found[wid] = dialog
        return found

