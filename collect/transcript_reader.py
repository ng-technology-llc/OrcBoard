"""Incremental reader and tail inspector for transcript files."""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from common import timefmt
from collect.transcript_formats import (
    AGENT_LIMIT,
    Command,
    Message,
    PANE_PROMPT,
    PARSERS,
    REPLY_LIMIT,
    SPAWN,
    USER_LIMIT,
    _clip,
    _texts,
)
from collect.transcript_progress import (
    BACKGROUND_KINDS,
    PROGRESS_PARSERS,
    Progress,
)
from domain.chat import TURN_AGENT_LIMIT, TURN_USER_LIMIT
from domain.owner_answers import CHAT_RETENTION_SECONDS

CHAT_BUFFER = 40
# #2633: inputs kept per transcript with where they end in the file, for `Reader.turn_at`
KEPT_INPUTS = 64

PENDING_TAIL_BYTES = 1024 * 1024


def _record_epoch(value):
    """Parse an ISO-8601 timestamp string or numeric epoch into float seconds, or None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _int_or_zero(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _is_assistant(record):
    return isinstance(record, dict) and record.get("type") == "assistant"


def read_token_usage(path, kind="claude"):
    """One-shot read of latest transcript context token usage dict, or None."""
    return Reader().token_usage(path, kind)


def read_idle_duration(path, kind="claude", now=None):
    """One-shot read of continuous idle seconds since last output ended, or None."""
    return Reader().idle_duration(path, kind, now=now)


def pending_tool(path, kind="claude"):
    """Find the last tool_use in the transcript that has not received a tool_result.

    Reads from the end of the file (#631): the last PENDING_TAIL_BYTES, then twice as much again while no whole
    assistant record is in view, back to the start at most. Everything after the last assistant record is then in
    view, so the answer is the one reading the whole file gives; a lead's transcript runs to tens of megabytes and
    the poll asks every round. A line that is not JSON makes the answer None, as a whole reading did, but only
    lines in view are parsed.
    """
    if path is None:
        return None
    records = []  # the whole lines read so far, oldest first
    head = b""  # the bytes before them: the line the window cut, or nothing at the start of the file
    try:
        with open(path, "rb") as f:
            start = f.seek(0, os.SEEK_END)
            span = PENDING_TAIL_BYTES
            while True:
                begin = max(0, start - span)
                f.seek(begin)
                head = f.read(start - begin) + head
                start = begin
                lines = head.split(b"\n")
                head = lines.pop(0) if start > 0 else b""
                fresh = []
                for raw in lines:
                    line = raw.decode("utf-8", "replace")
                    if line.strip():
                        fresh.append(json.loads(line))
                records = fresh + records
                if start == 0 or any(_is_assistant(d) for d in fresh):
                    break
                span *= 2
    except (OSError, ValueError):
        return None
    return _pending_after_last_assistant(records)


def _pending_after_last_assistant(lines):
    last_asst_idx = None
    for idx, d in enumerate(lines):
        if _is_assistant(d):
            last_asst_idx = idx
    if last_asst_idx is None:
        return None
    asst_msg = lines[last_asst_idx]
    content = (asst_msg.get("message") or {}).get("content") or []
    if isinstance(content, str):
        return None
    tool_uses = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]
    if not tool_uses:
        return None
    resolved = set()
    for d in lines[last_asst_idx + 1:]:
        if not isinstance(d, dict):
            continue
        c = (d.get("message") or {}).get("content") or []
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    tid = b.get("tool_use_id")
                    if tid:
                        resolved.add(tid)
    unresolved = [u for u in tool_uses if u.get("id") not in resolved]
    if unresolved:
        last_u = unresolved[-1]
        return {"name": last_u.get("name"), "input": last_u.get("input") or {}, "id": last_u.get("id")}
    return None


USAGE_TAIL_BYTES = 1024 * 1024


def latest_rate_limit(path):
    """The usage-limit error that stopped a Claude transcript, or None.

    Only user and assistant records count: Claude Code writes bookkeeping records
    (system, queue, snapshot) after the error. If a user record came after it, someone already answered.
    Returns {"uuid", "at" (epoch seconds), "text"}.
    """
    if path is None:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - USAGE_TAIL_BYTES)
            f.seek(start)
            chunk = f.read()
    except OSError:
        return None
    lines = chunk.decode("utf-8", "replace").splitlines()
    if start > 0:
        lines = lines[1:]  # the first line may be cut in the middle
    for raw in reversed(lines):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") not in ("user", "assistant"):
            continue
        if d.get("type") != "assistant" or d.get("error") != "rate_limit" or not d.get("isApiErrorMessage"):
            return None
        try:
            at = datetime.fromisoformat(str(d.get("timestamp")).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            return None
        text = "\n".join(_texts((d.get("message") or {}).get("content")))
        return {"uuid": d.get("uuid"), "at": at, "text": text} if d.get("uuid") else None
    return None


class Reader:
    """Parses a transcript once, then only the bytes appended since. Safe to share between threads."""

    def __init__(self):
        self._files = {}  # path -> parsed messages, commands, turns and chat
        self._lock = threading.Lock()

    def last_reply(self, path):
        with self._lock:
            return self._files.get(str(path), {}).get("last_reply")

    def commands(self, path):
        with self._lock:
            return list(self._files.get(str(path), {}).get("commands", []))

    def pending_tool(self, path, kind="claude"):
        # Reads the file's end itself and keeps nothing here, so the other readers need not wait for it (#631).
        return pending_tool(path, kind)

    def progress(self, path, kind, now):
        """Progress.state of the transcript, read up to its last whole line."""
        with self._lock:
            self._read(path, kind)
            entry = self._files.get(str(path))
            return entry["progress"].state(now) if entry and entry["progress"] else None

    def steps(self, path, kind, now):
        """The tool calls of the transcript for the dock's step list (#1418): (steps, revision), read up to its last
        whole line. None when there is no transcript or its agent's transcript has no tool calls to join by id."""
        if path is None or kind != "claude":
            return None
        with self._lock:
            self._read(path, kind)
            entry = self._files.get(str(path))
            if entry is None or entry["progress"] is None:
                return None
            return entry["progress"].step_list(now), entry["progress"].revision

    def known(self, path):
        """Whether the transcript has been read before, so reading its new lines again is quick (#444)."""
        with self._lock:
            return str(path) in self._files

    def activity(self, path, kind):
        """What the agent last called and last wrote, read up to the transcript's last whole line (#444).
        None when there is no transcript or nothing in it is known."""
        if path is None:
            return None
        with self._lock:
            self._read(path, kind)
            entry = self._files.get(str(path))
            return entry["progress"].activity() if entry and entry["progress"] else None

    def background(self, path, kind):
        """Background tasks still out, by kind, read up to the transcript's last whole line.
        None when there is no transcript; zeros for a harness whose transcript has no such records."""
        if path is None:
            return None
        with self._lock:
            self._read(path, kind)
            entry = self._files.get(str(path))
            if entry and entry["progress"]:
                return entry["progress"].counts()
            return {kind: 0 for kind in BACKGROUND_KINDS}

    def exchanges(self, path, kind, n=3):
        with self._lock:
            self._read(path, kind)
            turns = self._files.get(str(path), {}).get("turns", [])
            return [dict(turn) for turn in turns[-n:]]

    def chat(self, path, kind, n=10):
        with self._lock:
            self._read(path, kind)
            chat = self._files.get(str(path), {}).get("chat", [])
            return [dict(item) for item in (chat if n is None else chat[-n:])]

    def read(self, path, kind):
        with self._lock:
            return self._read(path, kind)

    def token_usage(self, path, kind="claude"):
        """Latest token usage parsed from the transcript, or None if unavailable."""
        if path is None:
            return None
        with self._lock:
            self._read(path, kind)
            entry = self._files.get(str(path))
            usage = (entry or {}).get("usage")
            return dict(usage) if isinstance(usage, dict) else None

    def idle_info(self, path, kind="claude", now=None):
        """Detailed idle status since last assistant output ended: {'idle_seconds', 'last_ended_at', 'working'}."""
        if path is None:
            return None
        with self._lock:
            self._read(path, kind)
            entry = self._files.get(str(path))
            if entry is None:
                return None
            now_ts = time.time() if now is None else float(now)
            prog = entry.get("progress")
            if prog is not None and (prog.pending or prog.open_tasks):
                return {"idle_seconds": 0.0, "last_ended_at": entry.get("last_output_ended_at"), "working": True}
            if entry.get("turn_open"):
                return {"idle_seconds": 0.0, "last_ended_at": entry.get("last_output_ended_at"), "working": True}
            candidates = [t for t in (prog.ended_at if prog is not None else None, entry.get("last_output_ended_at")) if t is not None]
            ended_at = max(candidates) if candidates else None
            if prog is not None and prog.turn_at is not None and ended_at is not None and prog.turn_at > ended_at:
                return {"idle_seconds": 0.0, "last_ended_at": ended_at, "working": True}
            if ended_at is None:
                return {"idle_seconds": None, "last_ended_at": None, "working": False}
            return {
                "idle_seconds": max(0.0, now_ts - ended_at),
                "last_ended_at": ended_at,
                "working": False,
            }

    def idle_duration(self, path, kind="claude", now=None):
        """Continuous idle seconds since last output ended, 0.0 if currently working, or None if unknown."""
        info = self.idle_info(path, kind, now=now)
        return None if info is None else info.get("idle_seconds")

    def turn_at(self, path, kind, length):
        """(chat_turn, chat_via) opened by the last input (an Owner message or an event) that ends within the first
        `length` bytes of the transcript, read up to its last whole line: the turn and via the lead's messages written
        after that point carry in chat(). (0, "event") when no input ends that early, as a lead message before any
        input gets. None when it cannot be told: no transcript, it is shorter than `length` now (another file), or the
        inputs kept no longer reach back that far.

        #2633: the board takes `length` from one os.stat when a text's first display batch reaches it, so reading later
        cannot hand the text the next turn, whose input may be written a tenth of a second after the text.
        """
        if path is None or not isinstance(length, int) or length < 0:
            return None
        with self._lock:
            self._read(path, kind)
            entry = self._files.get(str(path))
            if entry is None or entry["size"] < length:
                return None
            found = None
            for end, turn, via in entry["inputs"]:
                if end > length:
                    break
                found = (turn, via)
            if found is not None:
                return found
            first = entry["inputs"][0][0] if entry["inputs"] else None
            if entry["inputs_cut"] and (first is None or first > length):
                return None
            return 0, "event"

    def _read(self, path, kind):
        parse = PARSERS.get(kind)
        if path is None or parse is None:
            return [], []
        entry = self._files.setdefault(
            str(path),
            {
                "offset": 0,
                "messages": [],
                "children": [],
                "commands": [],
                "pending": {},
                "turns": [],
                "chat": [],
                "chat_via": None,
                "chat_turn": 0,
                "inputs": [],  # (end offset, chat_turn, chat_via) of the latest inputs, oldest first (#2633)
                "inputs_cut": False,
                "size": 0,
                "progress": Progress() if kind in PROGRESS_PARSERS else None,
                "usage": None,
                "last_output_ended_at": None,
                "turn_open": False,
            },
        )
        try:
            size = os.path.getsize(path)
            if size < entry["offset"]:
                entry.update(
                    offset=0,
                    messages=[],
                    children=[],
                    commands=[],
                    pending={},
                    turns=[],
                    chat=[],
                    chat_via=None,
                    chat_turn=0,
                    inputs=[],
                    inputs_cut=False,
                    progress=Progress() if kind in PROGRESS_PARSERS else None,
                    usage=None,
                    last_output_ended_at=None,
                    turn_open=False,
                )
            entry["size"] = size
            with open(path, "rb") as f:
                f.seek(entry["offset"])
                chunk = f.read()
        except OSError:
            return entry["messages"], entry["children"]
        if entry["progress"] is not None:
            entry["progress"].read_at = time.time()
        # Only consume whole lines; a half-written last line waits for the next read.
        end = chunk.rfind(b"\n") + 1
        line_end = entry["offset"]
        entry["offset"] += end
        for piece in chunk[:end].split(b"\n")[:-1]:
            line_end += len(piece) + 1  # where this line ends in the file (#2633)
            for raw in piece.decode("utf-8", "replace").splitlines():
                self._apply_line(entry, parse, kind, raw, line_end)
        return list(entry["messages"]), list(entry["children"])

    def _apply_line(self, entry, parse, kind, raw, line_end):
        for name in SPAWN.findall(raw):
            if isinstance(name, tuple):
                name = next((part for part in name if part), "")
            if name and name not in entry["children"]:
                entry["children"].append(name)
        try:
            d = json.loads(raw)
        except ValueError:
            return
        if entry["progress"] is not None and isinstance(d, dict):
            try:
                entry["progress"].feed(d, kind)
            except Exception:
                pass
        if isinstance(d, dict):
            try:
                self._apply_usage_and_idle(entry, d, kind)
            except Exception:
                pass
        try:
            self._apply_record(entry, parse, d, line_end)
        except Exception:
            return

    @staticmethod
    def _apply_usage_and_idle(entry, d, kind):
        """Extract latest context token usage and assistant output-ended timestamps from a transcript record."""
        if d.get("isSidechain") is True:
            return
        at = _record_epoch(d.get("timestamp"))
        rtype = d.get("type")

        if rtype == "system" and d.get("subtype") == "compact_boundary":
            entry["usage"] = {
                "context_tokens": 0,
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 0,
                "at": at,
            }
            return

        if kind == "claude" and rtype == "assistant":
            msg = d.get("message")
            if isinstance(msg, dict):
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    inp = _int_or_zero(usage.get("input_tokens"))
                    cc = _int_or_zero(usage.get("cache_creation_input_tokens"))
                    cr = _int_or_zero(usage.get("cache_read_input_tokens"))
                    out = _int_or_zero(usage.get("output_tokens"))
                    total = inp + cc + cr + out
                    if total == 0 and isinstance(usage.get("total_tokens"), (int, float)):
                        total = _int_or_zero(usage.get("total_tokens"))
                    if total > 0:
                        entry["usage"] = {
                            "context_tokens": total,
                            "input_tokens": inp,
                            "cache_creation_input_tokens": cc,
                            "cache_read_input_tokens": cr,
                            "output_tokens": out,
                            "at": at,
                        }
                content = msg.get("content")
                has_tool_use = isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_use" for b in content
                )
                stop_reason = msg.get("stop_reason")
                if has_tool_use or stop_reason == "tool_use":
                    entry["turn_open"] = True
                elif stop_reason == "end_turn" or (isinstance(content, list) and _texts(content)):
                    entry["turn_open"] = False
                    if at is not None:
                        entry["last_output_ended_at"] = at
            return

        if kind == "claude" and rtype == "system" and d.get("subtype") == "turn_duration":
            entry["turn_open"] = False
            if at is not None:
                entry["last_output_ended_at"] = at
            return

        if kind == "claude" and rtype == "user" and not d.get("isMeta"):
            content = (d.get("message") or {}).get("content") if isinstance(d.get("message"), dict) else None
            has_tool_result = isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            )
            if not has_tool_result:
                entry["turn_open"] = True
            return

        if kind == "codex" and rtype == "event_msg":
            payload = d.get("payload")
            if isinstance(payload, dict) and payload.get("type") == "token_count":
                info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
                last = info.get("last_token_usage") or info.get("total_token_usage")
                if isinstance(last, dict):
                    inp = _int_or_zero(last.get("input_tokens"))
                    cr = _int_or_zero(last.get("cached_input_tokens") or last.get("cache_read_input_tokens"))
                    out = _int_or_zero(last.get("output_tokens"))
                    total = _int_or_zero(last.get("total_tokens")) or (inp + cr + out)
                    if total > 0:
                        entry["usage"] = {
                            "context_tokens": total,
                            "input_tokens": inp,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": cr,
                            "output_tokens": out,
                            "at": at,
                        }

    def _apply_record(self, entry, parse, d, line_end=None):
        """Apply parsed messages and commands from one decoded transcript record ending at `line_end` in the file."""
        for m in parse(d):
            if isinstance(m, Command):
                self._command(entry, m)
                continue
            m.at = d.get("timestamp")
            if m.role == "event":
                entry["chat_via"] = "event"
                # #2222: each chat item carries its turn so two event turns in a row stay apart.
                entry["chat_turn"] = entry.get("chat_turn", 0) + 1
                self._input(entry, line_end)
                continue
            if m.role == "user":
                m.text = PANE_PROMPT.sub("", m.text, count=1)
            limit = USER_LIMIT if m.role == "user" else AGENT_LIMIT
            entry["messages"].append(
                Message(m.role, _clip(m.text, limit), m.at, images=m.images)
            )
            if m.role == "user":
                entry["turns"].append(
                    {"you": _clip(m.text, TURN_USER_LIMIT), "agent": "", "at": m.at}
                )
                entry["chat_via"] = "you"
                entry["chat_turn"] = entry.get("chat_turn", 0) + 1
                self._input(entry, line_end)
                entry["chat"].append({
                    "who": "you",
                    "text": m.text,
                    "at": m.at,
                    "via": "you",
                    "images": m.images,
                    "turn": entry["chat_turn"],
                })
                self._trim_chat(entry)
            if m.role == "agent" and m.text.strip():
                if entry["turns"]:
                    entry["turns"][-1]["agent"] = _clip(m.text, TURN_AGENT_LIMIT)
                entry["last_reply"] = _clip(m.text, REPLY_LIMIT)
                self._chat_reply(entry, m)

    @staticmethod
    def _input(entry, line_end):
        """Remember that the input just counted opened entry's current turn and ends at line_end (#2633)."""
        if line_end is None:
            return
        inputs = entry.setdefault("inputs", [])
        inputs.append((line_end, entry["chat_turn"], entry["chat_via"]))
        if len(inputs) > KEPT_INPUTS:
            del inputs[:-KEPT_INPUTS]
            entry["inputs_cut"] = True

    @staticmethod
    def _trim_chat(entry, now=None):
        """Drop chat items older than the retention window; `now` (aware datetime) defaults to the clock (#1860)."""
        if now is None:
            now = timefmt.utc_now()
        cutoff = now - timedelta(seconds=CHAT_RETENTION_SECONDS)
        kept = []
        for item in entry["chat"]:
            at = item.get("at")
            try:
                parsed = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                kept.append(item)
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed >= cutoff:
                kept.append(item)
        entry["chat"] = kept

    @classmethod
    def _chat_reply(cls, entry, message):
        if entry["chat_via"] is None:
            # #650: what the lead says before any Owner message is its own report. A successor lead started by a
            # slash command (`/lead succeed …`, which is not something the Owner said) used to show no conversation.
            entry["chat_via"] = "event"
        entry["chat"].append({
            "who": "lead",
            "text": _clip(message.text, TURN_AGENT_LIMIT),
            "at": message.at,
            "via": entry["chat_via"],
            "images": 0,
            "turn": entry.get("chat_turn", 0),
        })
        cls._trim_chat(entry)

    @staticmethod
    def _command(entry, c):
        if c.cmd is not None and c.failed is not None:
            entry["commands"].append(c)
        elif c.wrote and c.id is None:
            entry["commands"].append(c)
        elif c.cmd is not None or c.wrote:
            entry["pending"][c.id] = c  # the call; its result comes on a later line
        else:
            call = entry["pending"].pop(c.id, None)  # results of non-shell tools find no call and are dropped
            if call is not None:
                if call.wrote:
                    if not c.failed:
                        entry["commands"].append(call)
                else:
                    entry["commands"].append(Command(c.id, call.cmd, c.failed, c.error))
        del entry["commands"][:-200]
