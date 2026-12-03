"""In-memory live lead state updated immediately by Claude Code hook events (#2224)."""

import math
import os
import threading
import time

import collect.transcript_progress
import domain.lead
import domain.workers

LIVE_TTL_SECONDS = 60
MAX_ENDED_TOOL_IDS = 64
MAX_FUTURE_SKEW_SECONDS = 5
STATUS_OVERRIDE_FROM = frozenset({"working", "idle", "done"})
RECOGNIZED_EVENTS = frozenset({
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
    "StopFailure",
})


def _parse_event_time(sent_at, recv_at):
    """Use X-Hook-Sent-At unless missing, unreadable, or more than 5s ahead of receipt."""
    if sent_at is None or isinstance(sent_at, bool):
        return recv_at
    try:
        val = float(sent_at)
    except (TypeError, ValueError):
        return recv_at
    if not math.isfinite(val) or val < 0 or val > recv_at + MAX_FUTURE_SKEW_SECONDS:
        return recv_at
    return val


def _same_transcript(expected_path, event_path):
    """Match transcript paths when the board knows the lead's transcript."""
    if expected_path is None:
        return True
    if not isinstance(event_path, (str, os.PathLike)):
        return False
    raw = os.fspath(event_path)
    if not raw:
        return False
    return os.path.normpath(raw) == expected_path


def _remember_ended_id(ended, tool_use_id):
    """Keep the most recent 64 ended tool_use_ids in insertion order."""
    if tool_use_id in ended:
        del ended[tool_use_id]
    ended[tool_use_id] = None
    while len(ended) > MAX_ENDED_TOOL_IDS:
        ended.pop(next(iter(ended)))


def _merged_live_view(board_lead, fields):
    """Merge live_lead_fields overrides onto board_lead for SSE `live` and `hello.live`."""
    merged = {**board_lead, **(fields or {})}
    raw_for = merged.get("for_seconds")
    for_seconds = max(0, round(raw_for)) if isinstance(raw_for, (int, float)) and not isinstance(raw_for, bool) else 0
    activity = merged.get("activity")
    activity = dict(activity) if isinstance(activity, dict) else None
    return {
        "status": merged.get("status"),
        "label": merged.get("label"),
        "for_seconds": for_seconds,
        "activity": activity,
    }


class LiveState:
    """Thread-safe in-memory state per lead pane fed by POST /api/hook/event.

    Never acquires Poller.lock, touches disk, or spawns processes.
    """

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.RLock()
        self._ingest_lock = threading.Lock()
        self._leads = None  # None before first board round; {pane: normpath_or_none} thereafter
        self._board_contexts = {}  # pane -> {board_lead, herdr_since, transcript_tool_at}
        self._on_change = None
        self._panes = {}

    def set_on_change(self, callback):
        """Register callback(pane, merged_view) invoked outside locks when live_lead_fields changes."""
        self._on_change = callback

    def set_leads(self, leads_by_pane, board_contexts=None):
        """Atomically replace the current lead pane -> transcript path mapping."""
        normalized = {}
        for pane, path in (leads_by_pane or {}).items():
            if pane:
                normalized[pane] = os.path.normpath(os.fspath(path)) if path else None
        contexts = {}
        if board_contexts:
            for pane, ctx in board_contexts.items():
                if pane in normalized and isinstance(ctx, dict):
                    contexts[pane] = ctx
        with self._lock:
            self._leads = normalized
            if board_contexts is not None:
                self._board_contexts = contexts
            else:
                self._board_contexts = {p: c for p, c in self._board_contexts.items() if p in normalized}

    def lead_paths(self):
        """Return a snapshot of {lead_pane: transcript_path_or_none}."""
        with self._lock:
            return dict(self._leads or {})

    def snapshot_live(self, now=None):
        """Return {pane: {status, label, for_seconds, activity}} for leads with active live overrides."""
        eval_now = self._clock() if now is None else float(now)
        with self._lock:
            leads = self._leads
            if not leads:
                return {}
            out = {}
            for pane in leads:
                ctx = self._board_contexts.get(pane)
                if not ctx:
                    continue
                board_lead = ctx["board_lead"]
                fields = self.live_lead_fields(
                    pane,
                    eval_now,
                    board_lead,
                    ctx.get("herdr_since"),
                    ctx.get("transcript_tool_at"),
                )
                if fields is not None:
                    out[pane] = _merged_live_view(board_lead, fields)
            return out

    def ingest(self, pane, body, sent_at=None, now=None):
        """Record one hook event for a current lead pane; returns whether state changed."""
        leads = self._leads
        if not leads or not isinstance(pane, str):
            return False
        pane = pane.strip()
        if not pane or pane not in leads or not isinstance(body, dict):
            return False

        event_name = body.get("hook_event_name")
        if event_name not in RECOGNIZED_EVENTS:
            return False
        if body.get("agent_id"):
            return False
        if not _same_transcript(leads[pane], body.get("transcript_path")):
            return False

        recv_at = self._clock() if now is None else float(now)
        event_at = _parse_event_time(sent_at, recv_at)

        tool_name = None
        what = None
        tool_use_id = None
        if event_name == "PreToolUse":
            raw_tool = body.get("tool_name")
            if isinstance(raw_tool, str) and raw_tool.strip():
                tool_name = domain.workers._activity_text(raw_tool, domain.workers.ACTIVITY_TOOL_LIMIT)
            raw_input = body.get("tool_input")
            tool_input = raw_input if isinstance(raw_input, dict) else {}
            what = collect.transcript_progress._claude_what(tool_name, tool_input) if tool_name else None
            raw_tid = body.get("tool_use_id")
            if isinstance(raw_tid, str) and raw_tid:
                tool_use_id = raw_tid
        elif event_name in ("PostToolUse", "PostToolUseFailure"):
            raw_tid = body.get("tool_use_id")
            if isinstance(raw_tid, str) and raw_tid:
                tool_use_id = raw_tid

        notify_payload = None
        with self._ingest_lock:
            with self._lock:
                current_leads = self._leads
                if not current_leads or pane not in current_leads:
                    return False
                if not _same_transcript(current_leads[pane], body.get("transcript_path")):
                    return False
                for stale_pane in list(self._panes):
                    if stale_pane not in current_leads:
                        del self._panes[stale_pane]

                ctx = self._board_contexts.get(pane)
                before_fields = None
                if ctx is not None:
                    before_fields = self.live_lead_fields(
                        pane,
                        recv_at,
                        ctx["board_lead"],
                        ctx.get("herdr_since"),
                        ctx.get("transcript_tool_at"),
                    )

                state = self._panes.get(pane)
                if state is None:
                    state = {
                        "at": None,
                        "status": None,
                        "turn_at": None,
                        "working_at": None,
                        "tool": None,
                        "what": None,
                        "tool_use_id": None,
                        "tool_at": None,
                        "tool_running": False,
                        "ended_ids": {},
                    }
                    self._panes[pane] = state

                if event_name in ("PostToolUse", "PostToolUseFailure") and tool_use_id:
                    _remember_ended_id(state["ended_ids"], tool_use_id)
                if state["at"] is not None and event_at < state["at"]:
                    return False
                if state["at"] is not None and event_at - state["at"] > LIVE_TTL_SECONDS:
                    state["status"] = None
                    state["turn_at"] = None
                    state["working_at"] = None
                    state["tool"] = None
                    state["what"] = None
                    state["tool_use_id"] = None
                    state["tool_at"] = None
                    state["tool_running"] = False

                state["at"] = event_at
                if event_name in ("PostToolUse", "PostToolUseFailure"):
                    if tool_use_id and state["tool_use_id"] == tool_use_id:
                        state["tool_running"] = False
                else:
                    if event_name in ("UserPromptSubmit", "PreToolUse") and state["status"] != "working":
                        state["working_at"] = event_at  # when these events first showed it working
                    if event_name == "UserPromptSubmit":
                        state["status"] = "working"
                        state["turn_at"] = event_at
                    elif event_name == "PreToolUse":
                        # Only UserPromptSubmit starts a turn: a tool call after a quiet minute is not a new turn.
                        state["status"] = "working"
                        state["tool"] = tool_name
                        state["what"] = what
                        state["tool_use_id"] = tool_use_id
                        state["tool_at"] = event_at
                        state["tool_running"] = bool(tool_name) and (tool_use_id not in state["ended_ids"])
                    elif event_name in ("Stop", "StopFailure"):
                        state["status"] = "done"
                        state["turn_at"] = None  # the turn is over; the next one starts with its own events
                        state["tool_running"] = False

                if ctx is not None:
                    after_fields = self.live_lead_fields(
                        pane,
                        recv_at,
                        ctx["board_lead"],
                        ctx.get("herdr_since"),
                        ctx.get("transcript_tool_at"),
                    )
                    if after_fields != before_fields:
                        notify_payload = _merged_live_view(ctx["board_lead"], after_fields)

            cb = self._on_change
            if notify_payload is not None and cb is not None:
                cb(pane, notify_payload)
        return True

    def live_lead_fields(self, pane, now, board_lead, herdr_since, transcript_tool_at):
        """Return display overrides (status, label, for_seconds, activity) for a lead, or None."""
        if not isinstance(board_lead, dict):
            return None
        leads = self._leads
        if not leads or pane not in leads:
            return None
        with self._lock:
            raw = self._panes.get(pane)
            if raw is None or raw["at"] is None:
                return None
            state = dict(raw)

        if now - state["at"] > LIVE_TTL_SECONDS:
            return None

        fields = {}
        board_status = board_lead.get("status")
        live_status = state["status"]
        if (
            board_status in STATUS_OVERRIDE_FROM
            and not board_lead.get("quota")
            and not board_lead.get("inferred_wait")
            and not domain.workers._waits_on_background(board_lead)
            and live_status in ("working", "done")
            and live_status != board_status
            and (herdr_since is None or state["at"] > herdr_since)
        ):
            # Only a changed status is overlaid: when the board already shows it, its for_seconds stays.
            fields["status"] = live_status
            fields["label"] = domain.lead.LEAD_LABEL.get(live_status, board_lead.get("label"))
            if live_status == "working":
                ref_at = state["turn_at"] if state["turn_at"] is not None else state["working_at"]
            else:
                ref_at = state["at"]
            fields["for_seconds"] = max(0, round(now - (ref_at if ref_at is not None else state["at"])))

        tool_at = state["tool_at"]
        if tool_at is not None and (transcript_tool_at is None or tool_at > transcript_tool_at):
            base_act = board_lead.get("activity")
            if not isinstance(base_act, dict):
                base_act = {}
            fields["activity"] = {
                "tool": state["tool"],
                "what": domain.workers._activity_text(state["what"], domain.workers.ACTIVITY_TOOL_LIMIT) or None,
                "tool_seconds": max(0, round(now - tool_at)),
                "tool_running": bool(state["tool_running"]) and state["tool"] is not None,
                "said": base_act.get("said"),
                "said_seconds": base_act.get("said_seconds"),
                "read_seconds": base_act.get("read_seconds"),
            }

        return fields or None
