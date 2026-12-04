"""Board send policies and send log (sends.jsonl) over orc.base.terminal."""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import threading

from common.remote_ids import REMOTE_PANE_ID  # a remote pane id; the spelling lives in common (#2612)
import infer
from orc.base import terminal
from orc.base.terminal import TerminalError

LOG = logging.getLogger(__name__)

# Every text sent into a pane is appended here (#459), next to state.json. It rolls over to
# sends.jsonl.1 once it grows past SEND_LOG_MAX_BYTES, so only the last two generations are kept.
SEND_LOG = Path(os.environ.get("ORCBOARD_STATE", "~/.local/state/orcboard/state.json")).expanduser().parent / "sends.jsonl"
SEND_LOG_MAX_BYTES = 512 * 1024
SEND_TEXT_CHARS = 200
MAX_PROMPT = 4000

_send_log_lock = threading.Lock()
_sending = threading.local()  # the API path a send in this thread is for, see sending_from


@contextmanager
def sending_from(source, project="", send_id="", item_ids=()):
    """Name the API path (source) and workspace (project) that the sends inside this block come from,
    so the send log can say who asked for each message (#459). The outbox adds the send's number and the numbers
    of the items it carries (#872)."""
    previous = getattr(_sending, "origin", None)
    _sending.origin = (source, project, send_id, tuple(item_ids))
    try:
        yield
    finally:
        _sending.origin = previous


def current_origin():
    """(source, project, send_id, item_ids) of the sending_from block this thread is in; empty values outside one."""
    return getattr(_sending, "origin", None) or ("", "", "", ())


def _split_pane(pane):
    match = REMOTE_PANE_ID.match(pane) if isinstance(pane, str) else None
    if match:
        return match.group(1), match.group(2)
    return None, pane


def _record_send(pane, text, source, project, send_id="", item_ids=(), machine=None):
    """Append one JSON line describing a message that Herdr accepted. The text is redacted, then cut to 200 characters.
    send_id and item_id tie the line to the outbox (#872); both are empty for a send that did not come from it.
    A remote send adds "machine" and gives the pane id on that machine (#2617)."""
    item_ids = list(item_ids or ())
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **({"machine": machine} if machine else {}),
        "pane": pane,
        "project": project or "",
        "source": source or "",
        "send_id": send_id or "",
        "item_id": item_ids[0] if item_ids else "",
    }
    if len(item_ids) > 1:
        entry["item_ids"] = item_ids
    entry["text"] = infer.redact(text)[:SEND_TEXT_CHARS]
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    try:
        with _send_log_lock:
            SEND_LOG.parent.mkdir(parents=True, exist_ok=True)
            try:
                if SEND_LOG.stat().st_size > SEND_LOG_MAX_BYTES:
                    os.replace(SEND_LOG, SEND_LOG.with_name(SEND_LOG.name + ".1"))
            except FileNotFoundError:
                pass
            # The log holds what the Owner and the lead typed, so it is readable by its owner only.
            fd = os.open(SEND_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError as e:
        LOG.warning("could not write the send log: %s", e)


def prompt(pane, text):
    """Type one message into the agent's prompt and submit it, and append a line to the send log on success."""
    if text is None:
        text = ""
    elif not isinstance(text, str):
        raise TerminalError("text must be a string", kind="invalid")
    text = text.strip()
    if not text:
        raise TerminalError("没有内容", kind="invalid")
    if len(text) > MAX_PROMPT:
        raise TerminalError(f"太长了，超过 {MAX_PROMPT} 字", kind="invalid")
    terminal.send(pane, text)
    machine, local = _split_pane(pane)
    source, project, send_id, item_ids = current_origin()
    _record_send(local, text, source, project, send_id, item_ids, machine=machine)


def send_keys(pane, key):
    """Send one digit key or "esc" to an interactive choice in the pane, and append a line to the send log."""
    if not isinstance(key, str) or (key != "esc" and (len(key) != 1 or key not in "0123456789")):
        raise TerminalError("只接受单个数字键或 esc", kind="invalid")
    terminal.press(pane, key)
    machine, local = _split_pane(pane)
    source, project, send_id, item_ids = current_origin()
    _record_send(local, key, source, project, send_id, item_ids, machine=machine)


def read_screen(pane, source):
    """Read the pane's screen for callers that pass source positionally (e.g. act.verify.capture_screen_tail)."""
    return terminal.read(pane, source=source)
