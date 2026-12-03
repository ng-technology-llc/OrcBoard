"""Track tool calls, turn boundaries and progress of active agent sessions."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from collect.transcript_formats import (
    ACTIVITY_DESCRIBED_TOOLS,
    ACTIVITY_FILE_TOOLS,
    _result_text,
    _texts,
)

def _norm(cmd):
    return " ".join((cmd or "").split())[:160]


def failure_streak(commands, window=20, threshold=3):
    """The command that most recently failed `threshold`+ times in a row, as (cmd, count, error), or None."""
    events = [c for c in commands if (c.cmd and c.failed is not None) or c.wrote]
    command_indexes = [i for i, c in enumerate(events) if c.cmd and c.failed is not None]
    if len(command_indexes) > window:
        events = events[command_indexes[-window]:]
    write_indexes = [i for i, c in enumerate(events) if c.wrote]
    if write_indexes:
        events = events[write_indexes[-1] + 1:]
    recent = [c for c in events if c.cmd and c.failed is not None]
    best = None
    for key in {_norm(c.cmd) for c in recent}:
        runs = [c for c in recent if _norm(c.cmd) == key]
        n = 0
        for c in reversed(runs):
            if not c.failed:
                break
            n += 1
        if n >= threshold and (best is None or n > best[1]):
            best = (key, n, runs[-1].error)
    return best


BACKGROUND_RUNNING = re.compile(r"Process running with session ID (\d+)|running in background with ID: ?(\S+)")
BACKGROUND_EXITED = re.compile(r"Process exited with code")
CLAUDE_POLL_TOOLS = {"BashOutput", "TaskOutput"}
# A pending call to these runs another agent, whose own work is not in this transcript.
CLAUDE_DELEGATE_TOOLS = {"Agent", "Task", "Workflow"}
TASK_NOTIFICATION_ID = re.compile(r"<task-id>([^<]+)</task-id>")
BACKGROUND_KINDS = ("agents", "monitors", "shells")


def _event_at(d):
    raw = d.get("timestamp") or d.get("created_at")
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp() if raw else None
    except ValueError:
        return None


def _json_args(raw):
    if isinstance(raw, dict):
        return raw
    try:
        args = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return args if isinstance(args, dict) else {}


def _str(value):
    return None if value is None else str(value)


def _head(text):
    """The first non-blank line of a text, stripped; "" when there is none."""
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _claude_what(name, args):
    """The object of a Claude tool call (#444): a shell command's description or first line, a file's last two
    path parts, a subagent's or Monitor's description, a web page's host or a search's query. None for any other
    tool, whose name alone says what it does."""
    if name == "Bash":
        return _head(args.get("description")) or _head(args.get("command")) or None
    if name in ACTIVITY_FILE_TOOLS:
        path = _str(args.get("file_path") or args.get("notebook_path")) or ""
        return "/".join(path.split("/")[-2:]) or None
    if name in ACTIVITY_DESCRIBED_TOOLS:
        return _head(args.get("description")) or None
    if name == "WebFetch":
        try:
            return urlsplit(_str(args.get("url")) or "").hostname
        except ValueError:
            return None
    if name == "WebSearch":
        return _head(args.get("query")) or None
    return None


STEP_LIMIT = 200   # steps kept per transcript
STEP_SUMMARY_LIMIT = 200
STEP_PATH_TOOLS = ACTIVITY_FILE_TOOLS


def step_summary(name, args):
    """One line for a tool call in the dock's step list (#1418): a shell command's first line, a file's path,
    a search's term, a page's address, a subagent's description. "" for a tool with nothing to show."""
    if name == "Bash":
        text = _head(args.get("command")) or _head(args.get("description"))
    elif name in STEP_PATH_TOOLS:
        text = _str(args.get("file_path") or args.get("notebook_path")) or ""
    elif name in ("Grep", "Glob"):
        text = _head(args.get("pattern"))
    elif name == "WebSearch":
        text = _head(args.get("query"))
    elif name == "WebFetch":
        text = _head(args.get("url"))
    elif name in ACTIVITY_DESCRIBED_TOOLS:
        text = _head(args.get("description"))
    else:
        text = ""
    return text[:STEP_SUMMARY_LIMIT]


def _iso(at):
    """Epoch seconds as an ISO 8601 UTC time with seconds."""
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _codex_what(args):
    """The command of a Codex shell call (#444); None when the call has none."""
    command = args.get("cmd") or args.get("command")
    if isinstance(command, list):  # argv: the script is the last element
        command = command[-1] if command else ""
    return _head(command) or None


def _codex_progress(d):
    p = d.get("payload") or {}
    kind = p.get("type")
    if d.get("type") == "event_msg":
        if kind == "task_started":
            yield ("turn_start", None, None)
        elif kind in ("task_complete", "turn_aborted"):
            yield ("turn_end", None, None)
    elif d.get("type") == "response_item":
        if kind in ("function_call", "custom_tool_call", "local_shell_call"):
            args = _json_args(p.get("arguments"))
            # write_stdin with nothing to type only waits for a background terminal's output.
            poll = str(args.get("session_id")) if p.get("name") == "write_stdin" and not args.get("chars") else None
            yield ("call", p.get("call_id") or p.get("id"),
                   {"poll": poll, "name": p.get("name"), "what": _codex_what(args)})
        elif kind in ("function_call_output", "custom_tool_call_output"):
            yield ("result", p.get("call_id"), {"output": str(p.get("output") or "")[:400]})
        elif kind == "message" and p.get("role") == "assistant":
            text = _head("\n".join(_texts(p.get("content"))))
            if text:
                yield ("said", None, {"text": text})


def _claude_background(d):
    """Background tasks that start or come back. A turn ending does not end them: they wake the session later."""
    if d.get("type") == "queue-operation" and d.get("operation") == "enqueue":
        content = d.get("content")
        if isinstance(content, str) and "<status>" in content:
            match = TASK_NOTIFICATION_ID.search(content)
            if match:
                yield ("background_end", match.group(1), None)
        return
    result = d.get("toolUseResult")
    if d.get("type") != "user" or not isinstance(result, dict):
        return
    if result.get("backgroundTaskId"):
        yield ("background_start", str(result["backgroundTaskId"]), "shells")
    elif result.get("isAsync") is True and result.get("status") == "async_launched" and result.get("agentId"):
        yield ("background_start", str(result["agentId"]), "agents")
    elif result.get("taskId") and "timeoutMs" in result:
        yield ("background_start", str(result["taskId"]), "monitors")
    elif result.get("task_id"):
        # TaskStop: the task was stopped by hand, so no task-notification follows.
        yield ("background_end", str(result["task_id"]), None)


def _claude_woken(d):
    """A queued message taken off the queue: a background task came back and woke the session (#440).
    Only the taking counts. The enqueue that announces a return is not a wake: the session has not read it yet."""
    if d.get("type") == "queue-operation":
        return d.get("operation") == "remove"
    attachment = d.get("attachment")
    return d.get("type") == "attachment" and isinstance(attachment, dict) \
        and attachment.get("type") == "queued_command"


def _claude_progress(d):
    yield from _claude_background(d)
    if _claude_woken(d):
        yield ("wake", None, None)
    content = (d.get("message") or {}).get("content")
    if d.get("type") == "system" and d.get("subtype") == "turn_duration":
        yield ("turn_end", None, None)
    elif d.get("type") == "assistant" and isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                args = block.get("input") if isinstance(block.get("input"), dict) else {}
                name = block.get("name")
                poll = args.get("bash_id") or args.get("task_id") if name in CLAUDE_POLL_TOOLS else None
                yield ("call", block.get("id"), {"poll": poll and str(poll), "name": name,
                                                 "what": _claude_what(name, args),
                                                 "summary": step_summary(name, args)})
        text = _head("\n".join(_texts(content)))
        if text:
            yield ("said", None, {"text": text})
        if (d.get("message") or {}).get("stop_reason") == "end_turn":
            yield ("turn_end", None, None)
    elif d.get("type") == "user" and not d.get("isMeta"):
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] \
            if isinstance(content, list) else []
        for block in results:
            yield ("result", block.get("tool_use_id"), {"output": _result_text(block.get("content"))[:400],
                                                        "error": block.get("is_error") is True})
        if not results:
            yield ("turn_start", None, None)


def _agy_progress(d):
    kind = d.get("type")
    if kind == "USER_INPUT":
        yield ("turn_start", None, None)
    elif kind == "PLANNER_RESPONSE" and d.get("tool_calls"):
        # Antigravity's results don't name their call; steps run in order.
        yield ("call", "agy", {"poll": None, "name": "tool", "what": None})
    elif kind == "GENERIC":
        yield ("result", "agy", {"output": ""})


PROGRESS_PARSERS = {"codex": _codex_progress, "claude": _claude_progress, "agy": _agy_progress}


class Progress:
    """When an agent last called a tool or got a tool's result, and what it is waiting on.
    Text alone is not progress: a model repeating itself writes text but calls nothing."""

    def __init__(self):
        self.tool_at = None      # last call or result, waiting on a background command included
        self.turn_at = None      # last turn start
        self.ended_at = None     # last turn end
        self.pending = {}        # call id -> (called at, polled session, tool name)
        self.sessions = {}       # background session -> started at
        self.last_poll = None    # session the latest call only waited on
        self.polls = 0           # waits on that session in a row
        self.open_tasks = {}     # background task id -> kind, until it comes back or is stopped
        self.closed_tasks = set()  # ids that came back or were stopped; a late start for one is ignored
        self.last_call = None    # the latest tool call: id, name, what, at, running until its result comes (#444)
        self.said = None         # the first line of the latest text the agent wrote: text, at (#444)
        self.read_at = None      # when the transcript was last read, up to its last whole line (#444)
        self.steps = {}          # call id -> the dock's step: tool, summary, start, end, failed (#1418); oldest first
        self.revision = 0        # grows when a step comes or finishes

    def _open_step(self, call_id, extra, at):
        # Only a call that names its tool and has an id can be listed; the Antigravity parser has neither.
        if not call_id or not extra.get("name") or "summary" not in extra or call_id in self.steps:
            return
        self.steps[call_id] = {"id": str(call_id), "tool": extra["name"], "summary": extra["summary"],
                               "started": at, "ended": None, "failed": False}
        for old in list(self.steps)[:-STEP_LIMIT]:
            del self.steps[old]
        self.revision += 1

    def _finish_step(self, call_id, at, failed):
        step = self.steps.get(call_id)
        if step is not None and step["ended"] is None:
            step.update(ended=at, failed=bool(failed))
            self.revision += 1

    def _close_steps(self, at):
        """A turn that starts or ends leaves no call open: one with no result was cut off (Esc, a crash)."""
        for step in self.steps.values():
            if step["ended"] is None:
                step.update(ended=at, failed=True)
                self.revision += 1

    def step_list(self, now, limit=30):
        """The newest `limit` steps, oldest first, as the /api/peek reply gives them (#1418)."""
        out = []
        for step in list(self.steps.values())[-limit:]:
            ended = step["ended"]
            status = "running" if ended is None else "failed" if step["failed"] else "done"
            out.append({
                "id": step["id"], "tool": step["tool"], "summary": step["summary"], "status": status,
                "started_at": _iso(step["started"]), "ended_at": None if ended is None else _iso(ended),
                "duration_s": max(0, round((now if ended is None else ended) - step["started"])),
            })
        return out

    def counts(self):
        """Background tasks still out, by kind. Ending a turn does not clear them."""
        out = {kind: 0 for kind in BACKGROUND_KINDS}
        for kind in self.open_tasks.values():
            out[kind] += 1
        return out

    def feed(self, d, kind):
        parse = PROGRESS_PARSERS.get(kind)
        at = _event_at(d) if parse else None
        if at is None:
            return
        for event, call_id, extra in parse(d):
            if event == "turn_start":
                self.turn_at = at
                self.pending.clear()
                self._close_steps(at)
            elif event == "turn_end":
                self.ended_at = at
                self.pending.clear()
                self._close_steps(at)
            elif event == "said":
                self.said = {"text": extra["text"], "at": at}
            elif event == "wake":
                # The session woke to run a queued message: a new turn as far as the end of the last one goes (#440).
                # Pending calls stay: a message absorbed mid-turn does not end a command that is still running.
                self.turn_at = at
            elif event == "background_start":
                if call_id not in self.closed_tasks:
                    self.open_tasks.setdefault(call_id, extra)
            elif event == "background_end":
                self.closed_tasks.add(call_id)
                self.open_tasks.pop(call_id, None)
            elif event == "call":
                self.tool_at = at
                self._open_step(call_id, extra, at)
                poll = extra["poll"]
                self.pending[call_id] = (at, poll, extra["name"])
                self.last_call = {"id": call_id, "name": extra["name"], "what": extra.get("what"),
                                  "at": at, "running": True}
                if poll is None:
                    self.last_poll, self.polls = None, 0
                elif poll == self.last_poll:
                    self.polls += 1
                else:
                    self.last_poll, self.polls = poll, 1
            elif event == "result":
                self.tool_at = at
                self._finish_step(call_id, at, extra.get("error"))
                if self.last_call and call_id is not None and self.last_call["id"] == call_id:
                    self.last_call["running"] = False
                called = self.pending.pop(call_id, None)
                output = extra["output"]
                running = BACKGROUND_RUNNING.search(output)
                if running and not (called and called[1]):
                    self.sessions.setdefault(running[1] or running[2], called[0] if called else at)
                elif called and called[1] and BACKGROUND_EXITED.search(output):
                    self.sessions.pop(called[1], None)

    def activity(self):
        """What the agent last called and last wrote, as read so far (#444). None when the transcript held neither."""
        if self.last_call is None and self.said is None:
            return None
        call, said = self.last_call or {}, self.said or {}
        return {
            "tool": call.get("name"),
            "what": call.get("what"),
            "tool_at": call.get("at"),
            "tool_running": bool(call.get("running")),
            "said": said.get("text"),
            "said_at": said.get("at"),
            "read_at": self.read_at,
        }

    def state(self, now):
        """Seconds since each signal, or None: idle (no tool event since the last one or the turn start),
        waiting (only waiting on one background command), pending (a command still running), ended (turn over),
        background (tasks still out, by kind; not seconds)."""
        anchor = max([t for t in (self.tool_at, self.turn_at) if t is not None], default=None)
        ended = None
        if self.ended_at is not None and (anchor is None or self.ended_at >= anchor):
            ended = max(0.0, now - self.ended_at)
        waiting = None
        if self.last_poll is not None and self.polls >= 2 and self.last_poll in self.sessions:
            waiting = max(0.0, now - self.sessions[self.last_poll])
        open_calls = [v for v in self.pending.values() if v[1] is None]
        delegated = any(name in CLAUDE_DELEGATE_TOOLS for _, _, name in open_calls)
        pending = max(0.0, now - min(at for at, _, _ in open_calls)) if open_calls else None
        return {
            "idle": None if anchor is None or delegated else max(0.0, now - anchor),
            "waiting": waiting,
            "pending": None if delegated else pending,
            "ended": ended,
            "delegated": delegated,
            "background": self.counts(),
        }
