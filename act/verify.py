"""Evidence that a message reached its pane (appendix E.9, #872).

Only two things prove a delivery: this process saw Herdr accept the text (proof "a", decided in act.outbox), or the
target pane's transcript holds a user message that was typed after the send began, reads exactly like the whole
message that was sent, was not claimed by another send and is at least MIN_PROOF_CHARS long (proof "b", here).
The text on the screen is no evidence: it is only shown to the Owner when a message ends up uncertain.

The transcript is read from the place it had reached when the send began, never from the start: a lead's transcript
runs to hundreds of megabytes. After a restart that place is gone, so the file is read backwards from its end, at
most MAX_TAIL_BYTES, and a file the reading cannot get back to the send's moment in is left uncertain.
"""

import hashlib
import json
import logging
import os
import re

from collect.transcript_formats import PARSERS, _strip_hc_tags
from common.remote_ids import is_remote
from common.timefmt import _parse_ts

LOG = logging.getLogger(__name__)

MIN_PROOF_CHARS = 10
VERIFY_SECONDS = 120
TAIL_LINES = 12
TAIL_LINE_CHARS = 400
MAX_TAIL_BYTES = 20 * 1024 * 1024
KEYS_ONLY = ("dialog_key",)  # a key press is one digit: nothing in a transcript can tell it from another

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def _clean_verify_text(text):
    """Normalize line endings and strip any injected <hc ...> tags before comparison."""
    cleaned, _ = _strip_hc_tags(str(text or "").replace("\r\n", "\n").replace("\r", ""))
    return cleaned.strip()


def _record_ts(record, message):
    attachment = record.get("attachment") if isinstance(record.get("attachment"), dict) else {}
    raw = record.get("timestamp") or record.get("at") or attachment.get("timestamp") or message.at
    at = _parse_ts(raw)
    if at is not None and at > 1e12:
        at = at / 1000.0
    return at


def _line_key(raw, record):
    msg = record.get("message") if isinstance(record.get("message"), dict) else {}
    return str(record.get("uuid") or record.get("id") or msg.get("id") or hashlib.sha1(raw).hexdigest()[:16])


def checkable(item):
    """Whether a transcript can prove this message: not a key press, not shorter than MIN_PROOF_CHARS, and not on a
    remote machine, whose transcripts this board cannot read (#2617)."""
    text = _clean_verify_text(item.get("sent_text") or item.get("text") or "")
    return item.get("kind") not in KEYS_ONLY and len(text) >= MIN_PROOF_CHARS and not is_remote(item.get("pane"))


def _agent_of(item, poller):
    snap = getattr(poller, "snap", None) or {}
    return next((a for a in snap.get("agents", []) if a.get("pane_id") == item.get("pane")), None)


def _transcript_path(item, poller):
    inferrer = getattr(poller, "inferrer", None)
    agent = _agent_of(item, poller)
    if inferrer is None or agent is None:
        return None
    try:
        return inferrer.locator.find(agent), agent.get("agent") or "claude"
    except Exception:
        return None


def start_marker(item, poller):
    """Where the pane's transcript stands before the text is typed: {"path", "kind", "offset"}, or None when the
    pane has no transcript that can be found (the message is then left uncertain if Herdr does not answer)."""
    found = _transcript_path(item, poller)
    if not found or not found[0]:
        return None
    path, kind = found
    try:
        return {"path": str(path), "kind": kind, "offset": os.path.getsize(path)}
    except OSError:
        return None


def _user_messages(chunk, kind):
    """(text, at, line_key) of each user message in these bytes, which hold whole JSON lines."""
    parser = PARSERS.get(kind) or PARSERS["claude"]
    for raw in chunk.splitlines():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        try:
            messages = [m for m in parser(record) if getattr(m, "role", None) == "user"]
        except Exception:
            continue
        for message in messages:
            cleaned = _clean_verify_text(message.text)
            if not cleaned:
                continue
            yield cleaned, _record_ts(record, message), _line_key(raw, record)


def _whole_lines(data):
    """The bytes up to and including the last newline, and how many bytes that is."""
    cut = data.rfind(b"\n") + 1
    return data[:cut], cut


def check_transcript(item, poller=None, claimed=()):
    """Look for the proof (b) of one item that is being verified.

    Returns None while nothing shows yet; {"proof": "b", "matched_at", "uuid"} when the message is in the transcript;
    {"proof": None, "reason"} when the transcript cannot answer (it shrank, was replaced, is too big to read back to
    the send's moment, or cannot be found): the caller then leaves the message uncertain at once.
    "next_offset" in the answer is where the next look should start."""
    if not checkable(item):
        return {"proof": None, "reason": "短句或按键，核对不了"}
    wanted = _clean_verify_text(item.get("sent_text") or item.get("text") or "")
    since = float(item.get("sending_ts") or item.get("status_ts") or 0)
    mark = item.get("verify") if isinstance(item.get("verify"), dict) else None
    found = _transcript_path(item, poller)
    if not found or not found[0]:
        return None if poller is None else {"proof": None, "reason": "找不到对话记录"}
    path, kind = found
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if mark and mark.get("path") == str(path) and isinstance(mark.get("offset"), int):
                if size < mark["offset"]:
                    return {"proof": None, "reason": "对话记录变短了"}
                f.seek(mark["offset"])
                chunk, used = _whole_lines(f.read(min(size - mark["offset"], MAX_TAIL_BYTES)))
                base = mark["offset"]
                complete = True
            elif mark and mark.get("path") and mark.get("path") != str(path):
                return {"proof": None, "reason": "对话记录换了文件"}
            else:
                begin = max(0, size - MAX_TAIL_BYTES)
                f.seek(begin)
                chunk = f.read(size - begin)
                if begin:
                    chunk = chunk[chunk.find(b"\n") + 1:]  # the line the window cut
                chunk, used = _whole_lines(chunk)
                base = begin
                # A window that starts after the send's moment may have missed the message.
                complete = not begin or _earliest(chunk, kind) is not None and _earliest(chunk, kind) <= since
    except OSError:
        return {"proof": None, "reason": "对话记录读不了"}
    taken = set(claimed)
    for text, at, key in _user_messages(chunk, kind):
        if text == wanted and at is not None and at >= since and key not in taken:
            return {"proof": "b", "matched_at": at, "uuid": key}
    if not complete:
        return {"proof": None, "reason": "对话记录太大，读不回发送的时刻"}
    return {"proof": None, "next_offset": base + used, "path": str(path), "kind": kind, "pending": True}


def _tool_answers(chunk, asked):
    """(answers, at, line_key) of each tool result in these bytes that answers this very question: the questions it
    records are the asked ones (or, when it records none, its answers are about them)."""
    for raw in chunk.splitlines():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        result = record.get("toolUseResult") if isinstance(record, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("answers"), dict):
            continue
        recorded = result.get("questions")
        if isinstance(recorded, list):
            texts = {str(q.get("question") or "").strip() for q in recorded if isinstance(q, dict)}
            if texts != asked:
                continue
        elif not set(result["answers"]) <= asked:
            continue
        key = str(record.get("uuid") or hashlib.sha1(raw).hexdigest()[:16])
        yield {str(q): str(a) for q, a in result["answers"].items()}, _parse_ts(record.get("timestamp")), key


def check_hook_answer(item, poller=None):
    """Whose answer a handed-out hook answer turned out to be (#1381), from the lead's transcript.

    Returns {"verdict": "same", "uuid", "matched_at"} when the tool result carries exactly the answers that were sent,
    {"verdict": "different", "answers"} when it carries other ones (the terminal answered first), and
    {"next_offset", "path", "kind", "pending": True} while no result for this question shows. Only what was written
    after the answer was given counts: the marker (where the transcript stood then) says where to start, so an old
    question with the same text and other answers is not mistaken for this one."""
    payload = item.get("payload") or {}
    sent = payload.get("answers")
    asked = {str(q).strip() for q in payload.get("questions") or []}
    if not isinstance(sent, dict) or not asked:
        return None
    found = _transcript_path(item, poller)
    if not found or not found[0]:
        return None
    path, kind = found
    mark = item.get("verify") if isinstance(item.get("verify"), dict) else None
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if mark and mark.get("path") == str(path) and isinstance(mark.get("offset"), int):
                if size < mark["offset"]:
                    return None
                f.seek(mark["offset"])
                chunk, used = _whole_lines(f.read(min(size - mark["offset"], MAX_TAIL_BYTES)))
                base, since = mark["offset"], None
            elif mark and mark.get("path"):
                return None
            else:  # no marker: only the end of the file, and only lines written after the item was made
                begin = max(0, size - MAX_TAIL_BYTES)
                f.seek(begin)
                chunk = f.read(size - begin)
                if begin:
                    chunk = chunk[chunk.find(b"\n") + 1:]
                chunk, used = _whole_lines(chunk)
                base, since = begin, float(item.get("created_ts") or 0)
    except OSError:
        return None
    wanted = {str(q): str(a) for q, a in sent.items()}
    for answers, at, key in _tool_answers(chunk, asked):
        if since is not None and (at is None or at < since):
            continue
        if answers == wanted:
            return {"verdict": "same", "uuid": key, "matched_at": at}
        return {"verdict": "different", "answers": answers}
    return {"next_offset": base + used, "path": str(path), "kind": kind, "pending": True}


def _earliest(chunk, kind):
    for _, at, _key in _user_messages(chunk, kind):
        if at is not None:
            return at
    return None


def capture_screen_tail(item, reader=None):
    """The last TAIL_LINES lines the pane shows, for the Owner to read; None when there is no way to read it.

    reader(pane, source) returns the screen text (act.sendlog.read_screen); it is passed in so a caller without a Herdr gets None
    and never runs one."""
    if reader is None:
        return None
    try:
        text = reader(item.get("pane"), "visible")
    except Exception as e:
        LOG.warning("could not read the screen of %s: %s", item.get("pane"), e)
        return None
    lines = [_ANSI.sub("", line).replace("\r", "").rstrip() for line in str(text or "").splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return [line[:TAIL_LINE_CHARS] for line in lines[-TAIL_LINES:]]
