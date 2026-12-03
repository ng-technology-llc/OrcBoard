"""Server-Sent Events (SSE) push hub for `/api/events` (#2226)."""

from collections import deque
import functools
import hashlib
import json
import logging
import os
from pathlib import Path
import select
import socket
import threading
import time

PING_SECONDS = 15
MAX_CONNECTIONS = 8
MAX_QUEUE_SIZE = 256
MAX_WAIT_SECONDS = 0.5
WRITE_TIMEOUT_SECONDS = 5.0
STAT_INTERVAL_SECONDS = 0.25
CHAT_THROTTLE_SECONDS = 0.5

LOG = logging.getLogger("server")

_cond = threading.Condition()
_clients = []
_rev = 0
_seq = 0
_pane_seqs = {}
_active_poller = None
_active_live = None
_active_stream = None
_stat_thread = None
_session_epoch = 0
_board_emit_lock = threading.Lock()
_AGE_FIELDS_PATH = Path(__file__).resolve().parent.parent / "docs" / "contract" / "board-age-fields.json"


@functools.lru_cache(maxsize=1)
def _age_fields():
    """Load the shared list of monotonically growing board age fields from contract JSON."""
    data = json.loads(_AGE_FIELDS_PATH.read_text(encoding="utf-8"))
    return frozenset(data.get("fields") or ())


def fingerprint(value, drop=()):
    """Compute 16-hex SHA-256 fingerprint after stripping age fields at all depths and top-level `drop` keys."""
    skip = _age_fields()

    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if k not in skip}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    top = {k: v for k, v in value.items() if k not in drop} if isinstance(value, dict) and drop else value
    text = json.dumps(strip(top), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _format_event(name, data):
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {name}\ndata: {body}\n\n".encode("utf-8")


def _format_ping():
    return b": ping\n\n"


def _merged_hello_live(live, pane_seqs, fallback_seq):
    if live is None or not callable(getattr(live, "snapshot_live", None)):
        return {}
    snap = live.snapshot_live()
    out = {}
    for pane, view in snap.items():
        out[pane] = {"seq": pane_seqs.get(pane, fallback_seq), **view}
    return out


class _Client:
    """One connected SSE subscriber and its bounded outbound queue."""

    def __init__(self, sock):
        self.sock = sock
        self.queue = deque()
        self.closed = False
        self.done = threading.Event()

    def shutdown(self):
        sock = self.sock
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _drop_client_locked(client):
    """Mark client closed and unlink it from `_clients`. Caller holds `_cond`."""
    global _session_epoch
    was_present = client in _clients
    if was_present:
        _clients.remove(client)
    client.closed = True
    client.queue.clear()
    if was_present and not _clients:
        _session_epoch += 1
    _cond.notify_all()


def _enqueue_locked(payload):
    """Append `payload` bytes to every open client; overflow closes that client. Caller holds `_cond`."""
    if not _clients:
        return []
    overflowed = []
    for client in list(_clients):
        if client.closed:
            continue
        if len(client.queue) >= MAX_QUEUE_SIZE:
            _drop_client_locked(client)
            overflowed.append(client)
        else:
            client.queue.append(payload)
    if _clients:
        _cond.notify_all()
    return overflowed


def _publish(payload):
    with _cond:
        overflowed = _enqueue_locked(payload)
    for client in overflowed:
        client.shutdown()


def _publish_live_locked(pane, view):
    global _seq
    _seq += 1
    seq = _seq
    _pane_seqs[pane] = seq
    if not _clients:
        return []
    return _enqueue_locked(_format_event("live", {"pane": pane, "seq": seq, **view}))


def _publish_stream_locked(pane, view):
    """Push one `stream` event; its seq shares `_seq` with `live` but leaves `_pane_seqs` alone. Caller holds `_cond`."""
    global _seq
    _seq += 1
    if not _clients:
        return []
    return _enqueue_locked(_format_event("stream", {"pane": pane, "seq": _seq, **view}))


def _hello_stream(stream):
    if stream is None or not callable(getattr(stream, "snapshot", None)):
        return {}
    return stream.snapshot()


def _publish_board_locked(sig=None, catchup_sig=None):
    global _rev
    _rev += 1
    if not _clients:
        return []
    data = {"rev": _rev}
    if sig is not None:
        data["sig"] = sig
    if catchup_sig is not None:
        data["catchup_sig"] = catchup_sig
    return _enqueue_locked(_format_event("board", data))


def _board_fingerprints(poller):
    """Snapshot `poller.board` under `poller.lock` and compute `(board_sig, catchup_sig)` outside `_cond`."""
    lock = getattr(poller, "lock", None)
    if lock is not None:
        with lock:
            board_data = getattr(poller, "board", None)
    else:
        board_data = getattr(poller, "board", None)
    board_sig = fingerprint(board_data)
    catchup_fn = getattr(poller, "catchup_sig", None)
    catchup_sig = catchup_fn() if callable(catchup_fn) else fingerprint({})
    return board_sig, catchup_sig


def attach(poller):
    """Attach a Poller instance's LiveState, LiveStream and board-built hook to the SSE hub."""
    if poller is None:
        return
    live = getattr(poller, "live", None)
    stream = getattr(poller, "stream", None)
    with _cond:
        global _active_poller, _active_live, _active_stream
        _active_poller = poller
        _active_live = live
        _active_stream = stream
        _pane_seqs.clear()
    if live is not None and callable(getattr(live, "set_on_change", None)):
        def on_live_change(pane, view):
            with _cond:
                if _active_live is not live:
                    return
                overflowed = _publish_live_locked(pane, view)
            for client in overflowed:
                client.shutdown()

        live.set_on_change(on_live_change)
    if stream is not None and callable(getattr(stream, "set_on_change", None)):
        def on_stream_change(pane, view):
            with _cond:
                if _active_stream is not stream:
                    return
                overflowed = _publish_stream_locked(pane, view)
            for client in overflowed:
                client.shutdown()

        stream.set_on_change(on_stream_change)
    if stream is not None and callable(getattr(stream, "set_turn_at", None)) and callable(getattr(poller, "stream_turn_at", None)):
        stream.set_turn_at(poller.stream_turn_at)  # #2633: the text's chat_turn/via, read from the lead's transcript

    def on_board():
        with _board_emit_lock:
            with _cond:
                if _active_poller is not poller:
                    return
                if not _clients:
                    _publish_board_locked()
                    return
            board_sig, catchup_sig = _board_fingerprints(poller)
            with _cond:
                if _active_poller is not poller:
                    return
                overflowed = _publish_board_locked(sig=board_sig, catchup_sig=catchup_sig)
        for client in overflowed:
            client.shutdown()

    poller._on_board_built = on_board


def _emit_chat(pane):
    _publish(_format_event("chat", {"pane": pane}))


def _stat_leads(live, now, prev_stats, throttle):
    """One look at every lead transcript: a changed size or mtime sends `chat`, throttled per pane."""
    paths = live.lead_paths() if live is not None and callable(getattr(live, "lead_paths", None)) else {}
    for old_pane in list(prev_stats):
        if not paths.get(old_pane):
            prev_stats.pop(old_pane, None)
            throttle.pop(old_pane, None)
    for pane, path_str in paths.items():
        if not path_str:
            continue
        try:
            st = os.stat(path_str)
            sig = (st.st_size, st.st_mtime_ns)
        except OSError:
            sig = None
        prev = prev_stats.get(pane)
        if prev is None or prev[0] != path_str:
            prev_stats[pane] = (path_str, sig)
            continue
        if sig != prev[1]:
            prev_stats[pane] = (path_str, sig)
            entry = throttle.setdefault(pane, {"last_sent": None, "pending": False})
            last_sent = entry["last_sent"]
            if last_sent is None or now - last_sent >= CHAT_THROTTLE_SECONDS:
                entry["last_sent"] = now
                entry["pending"] = False
                _emit_chat(pane)
            else:
                entry["pending"] = True


def _chat_watch_loop():
    """Stat lead transcripts every 250 ms while at least one SSE client is connected."""
    prev_stats = {}
    throttle = {}
    last_epoch = -1
    next_stat_at = 0.0

    while True:
        with _cond:
            while not _clients:
                prev_stats.clear()
                throttle.clear()
                next_stat_at = 0.0
                _cond.wait()
            live = _active_live
            epoch = _session_epoch

        if epoch != last_epoch:
            prev_stats.clear()
            throttle.clear()
            next_stat_at = 0.0
            last_epoch = epoch

        now = time.monotonic()
        if now >= next_stat_at:
            next_stat_at = now + STAT_INTERVAL_SECONDS
            try:
                _stat_leads(live, now, prev_stats, throttle)
            except Exception as e:  # noqa: BLE001 — one bad look must not end the thread; the next one comes in 250 ms
                LOG.warning("events chat watch failed: %s: %s", type(e).__name__, e)

        now = time.monotonic()
        earliest_due = None
        for pane, entry in list(throttle.items()):
            if entry["pending"]:
                due = entry["last_sent"] + CHAT_THROTTLE_SECONDS
                if now >= due:
                    entry["last_sent"] = now
                    entry["pending"] = False
                    _emit_chat(pane)
                elif earliest_due is None or due < earliest_due:
                    earliest_due = due

        wait_until = next_stat_at if earliest_due is None else min(next_stat_at, earliest_due)
        delay = max(0.0, wait_until - time.monotonic())
        if delay > 0:
            with _cond:
                if _clients and _session_epoch == last_epoch:
                    _cond.wait(delay)


def _ensure_stat_thread_locked():
    """Start the daemon chat-stat thread once, if not yet alive. Caller holds `_cond`."""
    global _stat_thread
    if _stat_thread is None or not _stat_thread.is_alive():
        _stat_thread = threading.Thread(target=_chat_watch_loop, name="events-chat-watch", daemon=True)
        _stat_thread.start()


def _peer_closed(sock):
    """Non-blocking check via select() whether the remote peer closed the socket."""
    if sock is None:
        return False
    try:
        readable, _, exceptional = select.select([sock], [], [sock], 0)
    except (OSError, ValueError):
        return True
    if exceptional:
        return True
    if not readable:
        return False
    try:
        data = sock.recv(1024)
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True
    return data == b""


def close_all():
    """Close every active SSE stream and release all connection slots."""
    global _session_epoch
    with _cond:
        active = list(_clients)
        for client in active:
            client.closed = True
            client.queue.clear()
        if _clients:
            _clients.clear()
            _session_epoch += 1
        _cond.notify_all()
    if not active:
        return
    deadline = time.monotonic() + 0.2
    for client in active:
        left = deadline - time.monotonic()
        if left > 0:
            client.done.wait(left)
        if not client.done.is_set():
            client.shutdown()


def serve_stream(handler, poller=None):
    """Serve one GET /api/events SSE connection. Returns False if at connection limit (503)."""
    if poller is not None:
        with _cond:
            need_attach = _active_poller is not poller
        if need_attach:
            attach(poller)

    sock = getattr(handler, "connection", None)
    client = _Client(sock)

    with _cond:
        if len(_clients) >= MAX_CONNECTIONS:
            return False
        hello_data = {
            "rev": _rev,
            "live": _merged_hello_live(_active_live, _pane_seqs, _seq),
            "stream": _hello_stream(_active_stream),
        }
        _clients.append(client)
        _ensure_stat_thread_locked()
        _cond.notify_all()

    try:
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, True)
                sock.settimeout(WRITE_TIMEOUT_SECONDS)
            except OSError:
                pass

        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Connection", "close")
        handler.end_headers()

        initial = b"retry: 2000\n\n" + _format_event("hello", hello_data)
        handler.wfile.write(initial)
        handler.wfile.flush()
        last_write_at = time.monotonic()

        while True:
            with _cond:
                while not client.closed and not client.queue:
                    ping_interval = max(0.01, float(PING_SECONDS))
                    ping_left = last_write_at + ping_interval - time.monotonic()
                    if ping_left <= 0:
                        break
                    _cond.wait(min(MAX_WAIT_SECONDS, ping_left))
                    if client.closed or client.queue:
                        break
                    if _peer_closed(sock):
                        _drop_client_locked(client)
                        break

                if client.closed:
                    break
                if client.queue:
                    batch = list(client.queue)
                    client.queue.clear()
                    send_ping = False
                else:
                    batch = []
                    send_ping = (time.monotonic() - last_write_at) >= max(0.01, float(PING_SECONDS))

            if _peer_closed(sock):
                break

            if batch:
                handler.wfile.write(b"".join(batch))
                handler.wfile.flush()
                last_write_at = time.monotonic()
            elif send_ping:
                handler.wfile.write(_format_ping())
                handler.wfile.flush()
                last_write_at = time.monotonic()
    except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
        pass
    finally:
        with _cond:
            _drop_client_locked(client)
        client.done.set()
    return True
