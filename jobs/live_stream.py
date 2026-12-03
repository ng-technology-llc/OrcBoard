"""In-memory text a lead is writing right now, fed by Claude Code `MessageDisplay` hook events (#2590).

Only display: never acquires Poller.lock, spawns processes, speaks to a pane or answers a question. The only disk access in
the hook entry is one os.stat of the lead's transcript when a text's first batch arrives (#2633); the transcript is read
later, outside the entry, to give the text the turn and via of its formal message.
"""

from collections import OrderedDict, deque
from datetime import datetime, timezone
import os
import threading
import time

from collect.transcript_formats import _clip
from domain.chat import TURN_AGENT_LIMIT

FINISHED_TTL_SECONDS = 30
UNFINISHED_TTL_SECONDS = 60
MAX_MESSAGES_PER_PANE = 4
MAX_TURNS_PER_PANE = 8
MAX_GONE_IDS_PER_PANE = 32
MAX_RAW_BYTES = 64 * 1024
MAX_ID_LENGTH = 128
MAX_INDEX = 100000
WORKER_IDLE_SECONDS = 30  # the thread that reads transcripts for chat_turn/via ends after this long without work


def _iso_ms(moment):
    """UTC ISO 8601 with milliseconds and a Z."""
    dt = datetime.fromtimestamp(moment, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _short_id(value):
    return isinstance(value, str) and 1 <= len(value) <= MAX_ID_LENGTH


def _valid(body):
    """The batch fields: message_id/turn_id 1–128 chars, index 0–100000 (not bool), final bool, delta str."""
    index = body.get("index")
    return (
        _short_id(body.get("message_id"))
        and _short_id(body.get("turn_id"))
        and isinstance(index, int)
        and not isinstance(index, bool)
        and 0 <= index <= MAX_INDEX
        and isinstance(body.get("final"), bool)
        and isinstance(body.get("delta"), str)
    )


def _is_current_lead_session(leads, pane, body):
    """The pane is a lead whose transcript is known and equals the event's; subagents are not taken."""
    expected = leads.get(pane)
    if expected is None:  # unknown path: a `claude -p` in the lead's pane would show a stranger's words
        return False
    if body.get("agent_id"):
        return False
    raw = body.get("transcript_path")
    if not isinstance(raw, (str, os.PathLike)):
        return False
    raw = os.fspath(raw)
    return bool(raw) and os.path.normpath(raw) == expected


class _Message:
    """One message being written: its batches, what is shown, and when it started, grew and finished."""

    __slots__ = ("id", "turn", "batches", "final_index", "raw_bytes", "full", "joined", "contig", "text", "done",
                 "started_at", "batch_at", "shown_at", "done_at", "turn_started_at", "chat_turn", "via")

    def __init__(self, message_id, turn_id, now, turn_started_at):
        self.id = message_id
        self.turn = turn_id
        self.batches = {}
        self.final_index = None
        self.raw_bytes = 0
        self.full = False  # past 64 KiB: no new batch is kept, only `final` counts
        self.joined = ""  # the batches from 0 that came in order, joined
        self.contig = 0  # the next index `joined` waits for
        self.text = ""
        self.done = False
        self.started_at = now
        self.batch_at = now
        self.shown_at = now
        self.done_at = None
        self.turn_started_at = turn_started_at
        self.chat_turn = None  # #2633: the transcript's turn and via for this text, once the board has read them
        self.via = None

    def take(self, index, final, delta, now):
        """Record one batch; returns whether what is shown (text or done) changed."""
        if index in self.batches or (index < self.contig):
            return False
        if self.full and not final:
            return False
        self.batch_at = now
        if final and self.final_index is None:
            self.final_index = index
        if not self.full:
            self.batches[index] = delta
            self.raw_bytes += len(delta.encode("utf-8"))
            if self.raw_bytes > MAX_RAW_BYTES:
                self.full = True
        else:
            self.batches[index] = ""  # remembered as seen; the text is past what is shown anyway
        parts = []
        while self.contig in self.batches:
            parts.append(self.batches[self.contig])
            self.contig += 1
        if parts:
            self.joined += "".join(parts)
        text = _clip(self.joined, TURN_AGENT_LIMIT) if parts else self.text
        done = self.final_index is not None and (self.full or self.contig > self.final_index)
        if text == self.text and done == self.done:
            return False
        if done and not self.done:
            self.done_at = now
        self.text = text
        self.done = done
        self.shown_at = now
        return True

    def shown(self):
        """Pushed or in a snapshot only once there is something to show."""
        return bool(self.text) or self.done

    def expired(self, now):
        if self.done:
            return now - self.done_at > FINISHED_TTL_SECONDS
        return now - self.batch_at > UNFINISHED_TTL_SECONDS

    def view(self):
        return {
            "id": self.id,
            "turn": self.turn,
            "text": self.text,
            "final": self.done,
            "started_at": _iso_ms(self.started_at),
            "updated_at": _iso_ms(self.shown_at),
            "turn_started_at": _iso_ms(self.turn_started_at),
            "chat_turn": self.chat_turn,
            "via": self.via,
        }


class _Pane:
    def __init__(self):
        self.messages = OrderedDict()  # message_id -> _Message, in arrival order
        self.turns = OrderedDict()  # turn_id -> first batch time; the latest 8
        self.gone = deque(maxlen=MAX_GONE_IDS_PER_PANE)  # dropped message ids: their late batches are not taken


class LiveStream:
    """Thread-safe text per lead pane fed by `MessageDisplay` through POST /api/hook/event.

    The lead set is read from `live.lead_paths()` on every batch; there is no second copy.

    #2633: when a text's first batch arrives, `stat` gives the lead's transcript length; `defer(job)` runs the job outside
    the entry (by default on a thread of this object), which asks `turn_at(path, length)` (set_turn_at) for the turn and
    via of the last input written by then, sets them on the text and pushes it again. Until then both are None.
    """

    def __init__(self, live, clock=time.time, stat=os.stat, defer=None):
        self._live = live
        self._clock = clock
        self._stat = stat
        self._defer = defer or self._run_later
        self._turn_at = None
        self._lock = threading.Lock()
        self._ingest_lock = threading.Lock()
        self._on_change = None
        self._panes = {}
        self._jobs = deque()
        self._jobs_cond = threading.Condition()
        self._worker = None

    def set_on_change(self, callback):
        """Register callback(pane, view), called inside the ingest lock but outside the state lock."""
        self._on_change = callback

    def set_turn_at(self, turn_at):
        """Register turn_at(path, length) -> (chat_turn, via) or None: reads the lead's transcript (#2633)."""
        self._turn_at = turn_at

    def _run_later(self, job):
        with self._jobs_cond:
            self._jobs.append(job)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, name="live-stream-turns", daemon=True)
                self._worker.start()
            self._jobs_cond.notify()

    def _work(self):
        while True:
            with self._jobs_cond:
                if not self._jobs_cond.wait_for(lambda: self._jobs, timeout=WORKER_IDLE_SECONDS):
                    self._worker = None
                    return
                job = self._jobs.popleft()
            try:
                job()
            except Exception:  # noqa: BLE001 — a text without chat_turn/via is still shown; it only stays untitled
                pass

    def _length(self, path):
        try:
            return self._stat(path).st_size
        except (OSError, TypeError, ValueError):
            return None

    def _place(self, pane, message_id, path, length):
        """Set one text's chat_turn and via from the transcript as it was `length` bytes long, and push it again."""
        turn_at = self._turn_at
        try:
            found = turn_at(path, length) if turn_at is not None else None
        except Exception:  # noqa: BLE001 — the reader failed: the text stays without chat_turn/via (shown, untitled)
            return
        if not isinstance(found, tuple) or len(found) != 2:
            return
        chat_turn, via = found
        if not isinstance(chat_turn, int) or isinstance(chat_turn, bool) or via not in ("you", "event"):
            return
        with self._ingest_lock:
            view = None
            with self._lock:
                state = self._panes.get(pane)
                message = state.messages.get(message_id) if state is not None else None
                if message is None or message.chat_turn is not None:
                    return
                message.chat_turn, message.via = chat_turn, via
                if message.shown():
                    view = message.view()
            cb = self._on_change
            if view is not None and cb is not None:
                cb(pane, view)  # in _ingest_lock, as ingest pushes: one order per text

    def _prune_locked(self, now):
        for pane_id in list(self._panes):
            pane = self._panes[pane_id]
            for message_id in [m.id for m in pane.messages.values() if m.expired(now)]:
                del pane.messages[message_id]
                pane.gone.append(message_id)
            if not pane.messages and not pane.turns:
                del self._panes[pane_id]

    def snapshot(self):
        """Return {pane: [view, …]} of the messages not yet dropped, ordered by started_at."""
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            out = {}
            for pane_id, pane in self._panes.items():
                views = [m.view() for m in sorted(pane.messages.values(), key=lambda m: m.started_at) if m.shown()]
                if views:
                    out[pane_id] = views
            return out

    def ingest(self, pane, body):
        """Take one batch of a current lead's main session; returns whether what is shown changed."""
        if not isinstance(pane, str) or not isinstance(body, dict):
            return False
        pane = pane.strip()
        if not pane or not _valid(body):
            return False
        message_id, turn_id = body["message_id"], body["turn_id"]
        index, final, delta = body["index"], body["final"], body["delta"]

        with self._ingest_lock:
            leads = self._live.lead_paths()
            if not _is_current_lead_session(leads, pane, body):
                return False
            now = self._clock()
            view = None
            first = None
            with self._lock:
                for stale in [p for p in self._panes if p not in leads]:
                    del self._panes[stale]
                self._prune_locked(now)
                state = self._panes.get(pane)
                if state is None:
                    state = self._panes[pane] = _Pane()
                message = state.messages.get(message_id)
                if message is None:
                    if message_id in state.gone:
                        return False
                    turn_at = state.turns.get(turn_id)
                    if turn_at is None:
                        turn_at = state.turns[turn_id] = now
                        while len(state.turns) > MAX_TURNS_PER_PANE:
                            state.turns.popitem(last=False)
                    message = _Message(message_id, turn_id, now, turn_at)
                    state.messages[message_id] = message
                    first = leads[pane]
                    while len(state.messages) > MAX_MESSAGES_PER_PANE:
                        oldest = min(state.messages.values(), key=lambda m: m.started_at)
                        del state.messages[oldest.id]
                        state.gone.append(oldest.id)
                if message.take(index, final, delta, now):
                    view = message.view()

            cb = self._on_change
            if view is not None and cb is not None:
                cb(pane, view)  # still in _ingest_lock: change and push stay in one order
            if first is not None and self._turn_at is not None:
                length = self._length(first)  # only stat here; the transcript is read by the deferred job
                if length is not None:
                    self._defer(lambda: self._place(pane, message_id, first, length))
        return view is not None
