"""The outbox: every message the board types into a pane goes through here (appendix E.9, #872).

One sentence is typed at most once, the board never says "delivered" without proof, and a message it cannot be sure
of is left to the Owner. An item is one row in board.db (store.db) and moves like this:

    withdraw_window  answers and key presses wait WINDOW_SECONDS; the Owner can take them back (withdrawn)
    held_for_idle    waits for its turn: a chat message until the lead has been free SETTLE_SECONDS
    sending          written to the database BEFORE anything is typed; a restart turns it into uncertain
    delivered        Herdr accepted the text (proof "a"), or the transcript shows it (proof "b"), or the Owner
                     said so (proof "owner")
    pending_retry    Herdr refused before typing anything (not installed, server down, bad input): tried again
                     after RETRY_SECONDS, at most MAX_ATTEMPTS times, then undelivered
    verifying        Herdr failed in a way that may have typed (a timeout): look for proof b for VERIFY_SECONDS
    uncertain        no proof either way; only the Owner moves it (retry, confirm, abandon). Never sent again alone.
    undelivered      certainly not typed and out of attempts; the Owner can retry or abandon
    withdrawn, abandoned  finished without being typed

Every change of status is a compare-and-set in the database (store.db.outbox_cas), so two callers cannot both win.
Typing itself is done by act.send (the only module allowed to call Herdr's prompt and send_keys).
"""

import hashlib
import logging
import secrets
import threading
import time
from datetime import datetime, timezone

from common.remote_ids import is_remote, split_remote
from domain.remote import machine_rows
import domain.screen
from orc.base.terminal import TerminalError
import readonly
import screen_dialog
from act import sendlog, verify
from act.errors import HeldGone
import store.db as store_db

LOG = logging.getLogger(__name__)

WINDOW_SECONDS = 5  # an answer can be taken back this long
SETTLE_SECONDS = 3  # the lead must have been free this long before held chat messages go
RETRY_SECONDS = 30  # after Herdr refused before typing, try again no sooner than this
MAX_ATTEMPTS = 3
HELD_MAX = 50  # chat messages waiting for one project at most
SHOW_FINISHED_SECONDS = 120  # /api/board still names a finished item this long, so the page can show it as sent
KEEP_FINISHED_SECONDS = 2 * 86400  # finished rows are dropped after this
PRUNE_EVERY_SECONDS = 3600
HOOK_PICKUP_SECONDS = 15  # a hook answer waits this long for the hook's heartbeat (a beat is about one second apart)
ESC_CLOSE_SECONDS = 15  # how long after pressing Esc we wait for a bottom usage-limit dialog to close
REMOTE_STALE_SECONDS = 60  # a remote item with no marker this old was left by a request thread that stopped (#2622)

KINDS = ("answer", "chat", "dialog_key", "dialog_answer", "auto_notify", "resume", "lead_wake")  # dialog_answer: a hook question's answer (#1380, #1381)
WINDOW_KINDS = ("answer", "dialog_key", "dialog_answer")  # these start in the withdraw window
HANDED = "钩子已交出"  # the evidence of a hook answer nothing in the transcript contradicted
TERMINAL_FIRST = "终端已先回答"
LEAD_CANCELLED = "领队已取消这道题"
NOT_LIMIT_DIALOG = "不是额度对话框"
OTHER_BOX_LEFT = "额度框关了，但还有别的框"
BOX_STILL_OPEN = "额度对话框没关掉"
REMOTE_NOT_SENT = "没有发出去"  # a remote item its request thread left behind untyped (#2622)
QUESTION_CHANGED = "问题已更新"  # a remote key whose dialog is no longer on the screen (#2618)
SCREEN_UNREADABLE = "读不到屏幕，没有按"  # a remote key whose screen could not be read before pressing (#2618)
IDLE_KINDS = ("chat",)  # only these wait for a free lead
AUTO_KINDS = ("auto_notify", "resume", "lead_wake")  # the board's own messages: not shown to the Owner, never retried by hand
LIVE = ("withdraw_window", "held_for_idle", "sending", "pending_retry", "verifying")
OPEN = LIVE + ("uncertain", "undelivered")
FINISHED = ("delivered", "withdrawn", "abandoned")
TYPING = ("sending", "pending_retry")  # the statuses a typing attempt's outcome can be filed on
PUBLIC_FIELDS = (
    "id", "send_id", "project", "pane", "kind", "question_id", "status", "status_at", "attempts",
    "retry_of", "proof", "screen_tail", "text", "created_at",
)

_retry_lock = threading.Lock()
_last_prune = 0.0
_recovered_generation = None
_recover_lock = threading.RLock()


def _clock(now):
    return time.time() if now is None else now


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _ready():
    """Open the database and, once per opening of it, recover what a restart left behind."""
    global _recovered_generation
    store_db.ensure_open()
    generation = store_db.generation()
    with _recover_lock:
        if _recovered_generation != generation:
            _recovered_generation = generation
            recover_on_startup()


# -- reading

def get_item(item_id):
    _ready()
    return store_db.outbox_get(item_id)


def list_items(project=None, statuses=None):
    _ready()
    return store_db.outbox_list(project, statuses)


def public(item):
    """The item as /api/board and the action answers show it (docs/contract/schemas/outbox-item.schema.json)."""
    out = {key: item.get(key) for key in PUBLIC_FIELDS}
    out["attempts"] = min(int(item.get("attempts") or 0), MAX_ATTEMPTS)
    out["send_id"] = item.get("send_id") or None
    out["question_id"] = item.get("question_id") or None
    out["retry_of"] = item.get("retry_of") or None
    out["proof"] = item.get("proof") or None
    if item.get("status") == "withdraw_window" and item.get("window_until"):
        out["window_until"] = _iso(item["window_until"])
    # 为什么放弃（#1449）：只有 abandoned 才有；终端先答时是「终端已先回答：<答案>」
    out["abandon_reason"] = (item.get("reason") or None) if item.get("status") == "abandoned" else None
    return out


def held_view(project, now=None):
    """What /api/board says about one project's outbox; None when there is nothing to say."""
    now = _clock(now)
    if not store_db.is_open():
        return None  # nothing was ever put in the outbox, and looking must not create the database
    items = [
        i for i in list_items(project)
        if i.get("kind") not in AUTO_KINDS
        and (i["status"] in OPEN or now - float(i.get("status_ts") or 0) <= SHOW_FINISHED_SECONDS)
    ]
    if not items:
        return None
    return {"items": [public(i) for i in items]}


# -- writing

def put_item(raw, now=None, status=None):
    """Add an item. The same id again changes nothing and returns the item that is there (a page that retries after
    losing its connection cannot send twice). Returns the item."""
    now = _clock(now)
    kind = raw.get("kind")
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    if kind == "lead_wake" and getattr(readonly, "ENABLED", False):
        raise TerminalError("只读实例不发送领队唤醒", kind="readonly")
    text = str(raw.get("text") or "").strip()
    if not text:
        raise ValueError("没有内容")
    status = status or ("withdraw_window" if kind in WINDOW_KINDS else "held_for_idle")
    item = {
        "id": str(raw.get("id") or secrets.token_hex(8)),
        "send_id": None,
        "project": str(raw.get("project") or ""),
        "pane": str(raw.get("pane") or ""),
        "kind": kind,
        "question_id": raw.get("question_id"),
        "status": status,
        "status_at": _iso(now),
        "status_ts": now,
        "attempts": 0,
        "retry_of": raw.get("retry_of"),
        "proof": None,
        "screen_tail": None,
        "text": text,
        "created_at": _iso(now),
        "created_ts": now,
        "source": str(raw.get("source") or ""),
    }
    if raw.get("payload") is not None:
        item["payload"] = raw["payload"]
    if status == "withdraw_window":
        item["window_until"] = now + WINDOW_SECONDS
    _ready()
    if not store_db.outbox_insert(item):
        return store_db.outbox_get(item["id"]) or item
    return item


def _move(item_id, expect, status, now=None, **fields):
    """Change an item's status when it is in one of the expected ones. Returns the item, or None."""
    now = _clock(now)
    _ready()
    return store_db.outbox_cas(
        item_id, expect, {**fields, "status": status, "status_at": _iso(now), "status_ts": now}
    )


def set_status(item_id, status, status_at=None, attempts=None, **fields):
    """Put an item in a status whatever it was in. For recovery and tests; the flows use _move."""
    if attempts is not None:
        fields["attempts"] = attempts
    return _move(item_id, None, status, status_at, **fields)


def withdraw(item_id, now=None, poller=None):
    """Take a message back before it is typed: an answer inside its window, a held chat message, one waiting to retry."""
    now = _clock(now)
    item = get_item(item_id)
    if item is None:
        raise HeldGone("这条已送达或已撤回")
    if item["status"] == "withdraw_window" and now > float(item.get("window_until") or 0):
        raise HeldGone("已过撤回时间，这条正在发出")
    if item["status"] == "held_for_idle" and item["kind"] not in IDLE_KINDS:
        raise HeldGone("已过撤回时间，这条正在发出")
    moved = _move(item_id, ("withdraw_window", "held_for_idle", "pending_retry"), "withdrawn", now)
    if moved is None:
        raise HeldGone("这条已送达或已撤回" if item["status"] in FINISHED else "这条正在送达，不能再撤回")
    _ended(moved, poller)
    return moved


def edit(item_id, text, now=None):
    """Change the text of a chat message that is still waiting for the lead."""
    text = str(text or "").strip()
    if not text:
        raise ValueError("没有内容")
    _ready()
    item = store_db.outbox_get(item_id)
    if item is None or item["kind"] not in IDLE_KINDS:
        raise HeldGone("这条已送达或已撤回")
    moved = store_db.outbox_cas(item_id, ("held_for_idle",), {"text": text})
    if moved is None:
        raise HeldGone("这条正在送达，不能再改")
    return moved


def retry(item_id, now=None, poller=None):
    """The Owner asks to send an uncertain or undelivered message again: a new item with its own number that
    remembers the old one (retry_of). Asking twice gives the same new item, so it goes out once."""
    now = _clock(now)
    with _retry_lock:
        item = get_item(item_id)
        if item is None:
            raise HeldGone("这条已经处理过了")
        if item.get("superseded_by"):
            existing = get_item(item["superseded_by"])
            if existing:
                return existing
        if item["status"] not in ("uncertain", "undelivered"):
            raise HeldGone("这条已经处理过了")
        new_id = "r-" + hashlib.sha1(item_id.encode()).hexdigest()[:14]
        again = put_item(
            {
                "id": new_id, "project": item["project"], "pane": item["pane"], "kind": item["kind"],
                "question_id": item.get("question_id"), "text": item["text"], "retry_of": item_id,
                "payload": item.get("payload"), "source": item.get("source"),
            },
            now,
            status="held_for_idle",
        )
        _move(item_id, ("uncertain", "undelivered"), "abandoned", now, superseded_by=again["id"])
        return again


def confirm(item_id, now=None, poller=None):
    """The Owner says the lead received an uncertain message."""
    moved = _move(item_id, ("uncertain",), "delivered", now, proof="owner")
    if moved is None:
        raise HeldGone("这条已经处理过了")
    _delivered(moved, poller)
    return moved


def abandon(item_id, now=None, poller=None):
    """The Owner drops an uncertain or undelivered message."""
    moved = _move(item_id, ("uncertain", "undelivered"), "abandoned", now)
    if moved is None:
        raise HeldGone("这条已经处理过了")
    _ended(moved, poller)
    return moved


# -- restart

def recover_on_startup(now=None):
    """What a restart finds: a message that was being typed is uncertain (the process may have died before or after
    Herdr took it), never sent again by itself; an answer in its window gets its WINDOW_SECONDS again."""
    now = _clock(now)
    store_db.ensure_open()
    count = 0
    for item in store_db.outbox_list(statuses=("sending",)):
        if _move(item["id"], ("sending",), "uncertain", now, note="restart"):
            count += 1
    for item in store_db.outbox_list(statuses=("withdraw_window",)):
        store_db.outbox_cas(item["id"], ("withdraw_window",), {"window_until": now + WINDOW_SECONDS})
    store_db.outbox_prune(KEEP_FINISHED_SECONDS, now)
    return count


# -- sending

def _delivered(item, poller):
    """A message is delivered. Nothing to do for the board: an answer was remembered when it was clicked, and stays."""


def _ended(item, poller):
    """A message ended without being typed (withdrawn, abandoned, undelivered): tell the poller, so an answer is
    forgotten and its question is open again. A message the Owner replaced by a retry is not ended, only replaced."""
    if item.get("superseded_by"):
        return
    hook = getattr(poller, "_outbox_ended", None)
    if hook is not None:
        try:
            hook(item)
        except Exception as e:  # the item's status is already filed; the question can be answered again by hand
            LOG.warning("after-end step of %s failed: %s", item.get("id"), e)


def handle_send_result(item_id, error=None, now=None, reader=None, poller=None):
    """File the outcome of one typing attempt on an item that is in "sending"."""
    now = _clock(now)
    item = get_item(item_id)
    if item is None or item["status"] not in TYPING:
        return item
    if error is None:
        moved = _move(item_id, TYPING, "delivered", now, proof="a")
        if moved:
            _delivered(moved, poller)
        return moved
    if isinstance(error, TerminalError) and error.typed_nothing:
        attempts = int(item.get("attempts") or 0) + 1
        if attempts > MAX_ATTEMPTS:
            moved = _move(item_id, TYPING, "undelivered", now, error=str(error)[:120])
            if moved:
                _ended(moved, poller)
            return moved
        return _move(
            item_id, TYPING, "pending_retry", now,
            attempts=attempts, retry_at=now + RETRY_SECONDS, error=str(error)[:120],
        )
    # Herdr failed in a way that may have typed. Nothing is sent again by itself from here on.
    if not verify.checkable(item):
        return _move(
            item_id, TYPING, "uncertain", now,
            screen_tail=verify.capture_screen_tail(item, reader), error=str(error)[:120],
        )
    return _move(item_id, TYPING, "verifying", now, error=str(error)[:120])


def _type(item, text):
    from act import send as act_send  # act.send imports this module; the call is what needs the other one
    if item["kind"] == "dialog_key":
        act_send.press_key(item["pane"], text)
    else:
        act_send.type_text(item["pane"], text)


def _chunks(items, limit=sendlog.MAX_PROMPT):
    """Chat messages packed in order into as few sends as fit the limit, blank lines between them (#596)."""
    chunks, cur, size = [], [], 0
    for it in items:
        extra = len(it["text"]) if not cur else len(it["text"]) + 2
        if cur and size + extra > limit:
            chunks.append(cur)
            cur, size, extra = [], 0, len(it["text"])
        cur.append(it)
        size += extra
    if cur:
        chunks.append(cur)
    return chunks


def _send_unit(unit, now, poller=None, reader=None):
    """Type one send: the items in unit (one, or several chat messages merged). The "sending" status is committed
    before anything is typed. Returns the items as they stand after; raises nothing."""
    send_id = "s-" + secrets.token_hex(6)
    marker = verify.start_marker(unit[0], poller) if poller is not None else None
    text = "\n\n".join(i["text"] for i in unit).strip()
    sending = []
    for item in unit:
        moved = _move(
            item["id"], ("held_for_idle",), "sending", now,
            send_id=send_id, sent_text=text, sending_ts=now, verify=marker,
        )
        if moved:
            sending.append(moved)
    if not sending:
        return []
    if len(sending) != len(unit):  # one was withdrawn while this was being put together
        text = "\n\n".join(i["text"] for i in sending).strip()
        for item in sending:
            store_db.outbox_cas(item["id"], ("sending",), {"sent_text": text})
    error = None
    try:
        with sendlog.sending_from(sending[0].get("source") or "outbox", sending[0]["project"], send_id, [i["id"] for i in sending]):
            _type(sending[0], text)
    except Exception as e:
        error = e if isinstance(e, TerminalError) else TerminalError(str(e) or type(e).__name__)
        LOG.warning("send %s to %s failed: %s", send_id, sending[0]["pane"], e)
    return [handle_send_result(i["id"], error, now, reader, poller) for i in sending]


def send_now(raw, now=None, poller=None, reader=None):
    """Put an item in "sending" and type it at once, for a message the Owner or the board sends without waiting
    (a reply to any agent, the board's own notices). Returns the item as it stands after. A failure that certainly
    typed nothing is raised after the item is marked undelivered, so the caller can say so; every other outcome
    is left in the item (delivered, verifying, uncertain)."""
    now = _clock(now)
    item = put_item(raw, now, status="held_for_idle")
    done = _send_unit([item], now, poller, reader)
    result = done[0] if done else get_item(item["id"])
    if result and result["status"] == "pending_retry":
        _move(item["id"], ("pending_retry",), "undelivered", now)
        raise TerminalError(str(result.get("error") or "发送失败"), kind="error")
    return result


# -- remote items (#2622): sent by act.remote_send's thread, never by the fast poll

def _remote_marked(item):
    """Whether only the remote sender may send this remote item: a key press or an answer past its window, the Owner's
    "send again" (retry_of), or a retry that is due after Herdr certainly typed nothing (attempts > 0)."""
    return item["kind"] in WINDOW_KINDS or bool(item.get("retry_of")) or int(item.get("attempts") or 0) > 0


def _remote_stale(item, now):
    """A remote item with no marker that has waited longer than REMOTE_STALE_SECONDS since it was made and since it
    came into held_for_idle: the request thread that put it there stopped before typing anything."""
    made = float(item.get("created_ts") or 0)
    held = float(item.get("status_ts") or 0)
    return now - max(made, held) > REMOTE_STALE_SECONDS


def remote_ready(now=None):
    """The remote items in held_for_idle that the remote sender takes: the marked ones (_remote_marked) and those
    left behind too long (_remote_stale). One that /api/reply has just put there is its request thread's to send."""
    now = _clock(now)
    if not store_db.is_open():
        return []  # looking must not create the database
    return [
        i for i in list_items(statuses=("held_for_idle",))
        if is_remote(i["pane"]) and (_remote_marked(i) or _remote_stale(i, now))
    ]


def send_remote(item_id, now=None, machines=None, poller=None, reader=None):
    """Send one remote item from held_for_idle, without waiting for an idle lead (a remote pane is never in the local
    snapshot). machines is Machines.snapshot(): a machine that is not online, or that the board does not know, is not
    tried at all; the item is undelivered and the Owner can send it again later. Returns the item as it stands after."""
    now = _clock(now)
    item = get_item(item_id)
    if item is None or item["status"] != "held_for_idle" or not is_remote(item["pane"]):
        return item
    if not _remote_marked(item):
        if not _remote_stale(item, now):
            return item  # its request thread is sending it
        moved = _move(item_id, ("held_for_idle",), "undelivered", now, reason=REMOTE_NOT_SENT)
        if moved:
            _ended(moved, poller)
        return moved or get_item(item_id)
    machine = split_remote(item["pane"])[0]
    row = next((r for r in machine_rows(machines) if r["label"] == machine), None)
    if row is None or row.get("state") != "online":
        moved = _move(item_id, ("held_for_idle",), "undelivered", now, reason=f"{machine} 连不上，没有发")
        if moved:
            _ended(moved, poller)
        return moved or get_item(item_id)
    if item["kind"] == "dialog_key":
        refused = _remote_dialog_refusal(item, reader)
        if refused:
            status, reason = refused
            moved = _move(item_id, ("held_for_idle",), status, now, reason=reason)
            if moved:
                _ended(moved, poller)
            return moved or get_item(item_id)
    done = _send_unit([item], now, poller, reader)
    return done[0] if done else get_item(item_id)


def _remote_dialog_refusal(item, reader):
    """Why a remote key press must not be pressed now (#2618), as (status, reason), or None: its screen is read
    once more right before pressing, and the dialog on it must be the one the Owner answered (question_id)."""
    try:
        if reader is None:
            raise TerminalError("no screen reader")
        dialog = screen_dialog.parse(reader(item["pane"], "visible"))
    except Exception:
        return "undelivered", SCREEN_UNREADABLE
    if not dialog or dialog.get("tool_id") != item.get("question_id"):
        return "abandoned", QUESTION_CHANGED
    return None


def _is_esc_first(item):
    return item.get("kind") == "resume" and bool((item.get("payload") or {}).get("esc_first"))


def _agent_status(pane, poller):
    if poller is None:
        return None
    lock = getattr(poller, "lock", None)
    if lock is not None:
        with lock:
            snap = poller.snap or {}
            agents = list(snap.get("agents") or ())
    else:
        snap = getattr(poller, "snap", None) or {}
        agents = list(snap.get("agents") or ())
    for agent in agents:
        if agent.get("pane_id") == pane:
            return agent.get("agent_status")
    return None


def _fail_esc_first(item, now, poller, reason):
    moved = _move(item["id"], ("held_for_idle",), "undelivered", now, reason=reason)
    if moved:
        _ended(moved, poller)
    return False


def _handle_esc_first(item, now, poller, reader, round_screens, round_acted):
    """Gate an `esc_first` resume item: press Esc once only for a bottom usage-limit dialog,
    wait up to ESC_CLOSE_SECONDS for it to clear, and allow typing once no dialog remains."""
    pane = item["pane"]
    if pane in round_acted or reader is None:
        return False
    if pane in round_screens:
        screen = round_screens[pane]
    else:
        try:
            screen = reader(pane, "detection")
        except Exception as e:
            LOG.warning("reading screen of %s for %s failed: %s", pane, item["id"], e)
            return False
        round_screens[pane] = screen

    dialog = domain.screen.parse_limit_dialog(screen, now)
    payload = dict(item.get("payload") or {})
    esc_sent_at = payload.get("esc_sent_at")
    has_sent_esc = esc_sent_at is not None and esc_sent_at != ""

    if not has_sent_esc:
        if dialog is not None:
            new_payload = {**payload, "esc_sent_at": now}
            moved = store_db.outbox_cas(item["id"], ("held_for_idle",), {"payload": new_payload})
            if moved is None:
                return False
            round_acted.add(pane)
            from act import send as act_send  # act.send imports this module; the call is what needs the other one
            try:
                with sendlog.sending_from(item.get("source") or "outbox", item["project"], "", [item["id"]]):
                    act_send.press_escape(pane)
            except Exception as e:
                err = e if isinstance(e, TerminalError) else TerminalError(str(e) or type(e).__name__)
                LOG.warning("pressing Esc on %s for %s failed: %s", pane, item["id"], err)
                if isinstance(err, TerminalError) and err.typed_nothing:
                    store_db.outbox_cas(item["id"], ("held_for_idle",), {"payload": payload})
            return False
        if _agent_status(pane, poller) == "blocked":
            return _fail_esc_first(item, now, poller, NOT_LIMIT_DIALOG)
        round_acted.add(pane)
        return True

    if dialog is None:
        if _agent_status(pane, poller) == "blocked":
            return _fail_esc_first(item, now, poller, OTHER_BOX_LEFT)
        round_acted.add(pane)
        return True

    try:
        sent_at = float(esc_sent_at)
    except (TypeError, ValueError):
        sent_at = now
    if now - sent_at < ESC_CLOSE_SECONDS:
        return False
    return _fail_esc_first(item, now, poller, BOX_STILL_OPEN)


def deliver_project(project, now=None, lead_idle=False, poller=None, reader=None):
    """Send what is ready for one project. Chat messages go only when lead_idle; answers, key presses and the board's
    own notices go as soon as their turn comes."""
    now = _clock(now)
    reader = reader or (sendlog.read_screen if poller is not None else None)  # the screen is read only where a Herdr is meant
    # A remote item is never sent from here: this runs in the fast poll, which never types on a remote pane (#2617).
    items = [
        i for i in list_items(project, ("held_for_idle",))
        if not is_remote(i["pane"])
        and not (i.get("kind") == "lead_wake" and getattr(readonly, "ENABLED", False))
    ]
    chat = [i for i in items if i["kind"] in IDLE_KINDS]
    others = [i for i in items if i["kind"] not in IDLE_KINDS]
    units = [[i] for i in others]
    if lead_idle:
        by_pane = {}
        for i in chat:
            by_pane.setdefault(i["pane"], []).append(i)
        units += [chunk for group in by_pane.values() for chunk in _chunks(group)]
    round_screens = {}
    round_acted = set()
    for unit in units:
        if len(unit) == 1 and _is_esc_first(unit[0]):
            if not _handle_esc_first(unit[0], now, poller, reader, round_screens, round_acted):
                continue
        _send_unit(unit, now, poller, reader)


def deliver(poller, now=None):
    """One round of releasing: find each project's waiting items and send them. Runs outside poller.lock: typing calls
    Herdr."""
    now = _clock(now)
    # Remote items wait for a sender of their own (#2617): they must not hold back a local lead's free moment either.
    waiting = [i for i in list_items(statuses=("held_for_idle",)) if not is_remote(i["pane"])]
    if not waiting:
        return
    with poller.lock:
        snap = poller.snap or {}
        agents = {a.get("pane_id"): a for a in snap.get("agents", [])}
    runtime = poller._held_state()
    reader = sendlog.read_screen
    for project in dict.fromkeys(i["project"] for i in waiting):
        panes = {i["pane"] for i in waiting if i["project"] == project and i["kind"] in IDLE_KINDS}
        free = bool(panes) and all((agents.get(p) or {}).get("agent_status") in ("idle", "done") for p in panes)
        if not free:
            runtime["idle_since"].pop(project, None)
            lead_idle = False
        else:
            since = runtime["idle_since"].setdefault(project, now)
            lead_idle = now - since >= SETTLE_SECONDS
        deliver_project(project, now, lead_idle, poller, reader)


def tick(poller, now=None):
    """One round of the outbox: windows that ran out, retries that are due, messages being verified, then releasing."""
    now = _clock(now)
    if not store_db.is_open():
        return  # no database is open: a process that never opened one has nothing in its outbox
    _ready()
    reader = sendlog.read_screen if poller is not None else None
    global _last_prune
    if now - _last_prune >= PRUNE_EVERY_SECONDS:
        _last_prune = now
        store_db.outbox_prune(KEEP_FINISHED_SECONDS, now)
    for item in store_db.outbox_list(statuses=("withdraw_window",)):
        if now >= float(item.get("window_until") or 0):
            if item["kind"] == "dialog_answer":
                _release_hook_answer(item, poller, now)  # never typed: it goes to the question's registry
            else:
                _move(item["id"], ("withdraw_window",), "held_for_idle", now)
    for item in store_db.outbox_list(statuses=("pending_retry",)):
        if now >= float(item.get("retry_at") or 0):
            _move(item["id"], ("pending_retry",), "held_for_idle", now)
    for item in store_db.outbox_list(statuses=("verifying",)):
        _verify(item, poller, now, reader)
    if poller is not None:
        deliver(poller, now)


def _verify(item, poller, now, reader):
    if item["kind"] == "dialog_answer":
        return _verify_hook_answer(item, poller, now)
    if is_remote(item.get("pane")):
        # Not checkable, so it never gets here; if it does, the fast poll still does not read a remote screen (#2617).
        _move(item["id"], ("verifying",), "uncertain", now)
        return
    # A transcript line is taken by one send only: the items that rode this same send share it (E.9).
    claimed = [
        i.get("matched_uuid") for i in store_db.outbox_list(project=item["project"])
        if i.get("matched_uuid") and i.get("send_id") != item.get("send_id")
    ]
    found = None
    try:
        found = verify.check_transcript(item, poller, claimed)
    except Exception as e:
        LOG.warning("checking the transcript for %s failed: %s", item["id"], e)
    if found and found.get("proof"):
        moved = _move(
            item["id"], ("verifying",), "delivered", now,
            proof=found["proof"], matched_uuid=found.get("uuid"), matched_at=found.get("matched_at"),
        )
        if moved:
            _delivered(moved, poller)
        return
    if found and found.get("next_offset") is not None:
        mark = {"path": found["path"], "kind": found.get("kind"), "offset": found["next_offset"]}
        store_db.outbox_cas(item["id"], ("verifying",), {"verify": mark})
    gave_up = bool(found) and not found.get("pending") and found.get("proof") is None and found.get("reason")
    if gave_up or now - float(item.get("status_ts") or now) > verify.VERIFY_SECONDS:
        _move(
            item["id"], ("verifying",), "uncertain", now,
            screen_tail=verify.capture_screen_tail(item, reader),
        )


# -- answers to hook questions (#1381): not typed; the hook takes them from the registry and hands them to Claude Code

def _hook_ask_id(item):
    return str(item.get("question_id") or "").removeprefix("hook:")


def _terminal_reason(answers):
    """「终端已先回答：<终端的答案>」: what the Owner is told when the terminal answered first."""
    if isinstance(answers, dict) and answers:
        return TERMINAL_FIRST + "：" + "；".join(f"{q}：{a}" for q, a in answers.items())
    return TERMINAL_FIRST + "：没有给出答案"


def terminal_first_reason(ask_id):
    """The 「终端已先回答」 reason of the Owner's answer to this hook question, when the terminal answered first (#1449):
    the card keeps it for a while. None when no such answer was given up."""
    if not store_db.is_open():
        return None  # no database is open: no answer was put in the outbox, and looking must not create board.db
    found = [
        item for item in list_items(statuses=("abandoned",))
        if item.get("kind") == "dialog_answer" and item.get("question_id") == f"hook:{ask_id}"
        and str(item.get("reason") or "").startswith(TERMINAL_FIRST)
    ]
    if not found:
        return None
    return max(found, key=lambda item: float(item.get("status_ts") or 0))["reason"]


def _release_hook_answer(item, poller, now):
    """The withdraw window of a hook answer is over: the item waits for the hook (verifying) and the answer goes into
    the registry, where the hook's next heartbeat takes it. The item is moved first, so a withdrawal that comes
    meanwhile is refused and an answer that was taken back is never handed out."""
    if poller is None or getattr(poller, "hook_asks", None) is None:
        return None
    payload = item.get("payload") or {}
    moved = _move(item["id"], ("withdraw_window",), "verifying", now, verify=payload.get("marker"))
    if moved is None:
        return None
    with poller.lock:
        given = poller.hook_asks.give_answer(
            _hook_ask_id(moved), time.time(), answers=payload.get("answers"), decline=payload.get("decline"),
            item_id=moved["id"],
        )
    if not given:
        _move(moved["id"], ("verifying",), "abandoned", now, reason="问题已结束，答案没交出")
    return moved


def mark_handed(item_id, now):
    """The hook took the answer of this item with its heartbeat. The caller holds the poller lock, so the terminal's
    close and the hand-out cannot cross."""
    _ready()
    return store_db.outbox_cas(item_id, ("verifying",), {"handed_at": now})


def terminal_closed(ask_id, answers, poller=None, now=None):
    """The hook saw the terminal answer (or cancel) this question. An answer still in its window or still waiting for
    the hook is abandoned at once and is never handed out; one already handed is judged by the transcript instead
    (a decline that was handed and not yet delivered is abandoned too). The caller holds the poller lock."""
    return _abandon_unfinished(ask_id, _terminal_reason(answers), now)


def cancelled_close(ask_id, poller=None, now=None):
    """The lead cancelled this question with Esc (#1465): its items end the way a terminal-first close ends them, with
    the reason「领队已取消这道题」. The caller holds the poller lock."""
    return _abandon_unfinished(ask_id, LEAD_CANCELLED, now)


def _abandon_unfinished(ask_id, reason, now):
    now = _clock(now)
    if not store_db.is_open():
        return 0  # no database is open: nothing was put in the outbox, and looking must not create board.db
    count = 0
    for status in ("withdraw_window", "verifying"):
        for item in list_items(statuses=(status,)):
            if item["kind"] != "dialog_answer" or _hook_ask_id(item) != ask_id:
                continue
            # A handed answer is judged by the transcript; a handed decline has nothing there to judge by, so the
            # terminal answering first is the whole evidence that it did not count.
            if item.get("handed_at") is not None and not (item.get("payload") or {}).get("decline"):
                continue
            if _move(item["id"], (status,), "abandoned", now, reason=reason):
                count += 1
    return count


def _verify_hook_answer(item, poller, now):
    """Whether a hook answer was taken and whether it was the one that counted. Nothing is delivered without a look at
    the transcript, except that the hook took it and nothing contradicted it for VERIFY_SECONDS."""
    payload = item.get("payload") or {}
    handed_at = item.get("handed_at")
    if handed_at is None:
        if now - float(item.get("status_ts") or now) <= HOOK_PICKUP_SECONDS:
            return
        entry = None
        if poller is not None:
            with poller.lock:
                entry = poller.hook_asks.peek(_hook_ask_id(item), time.time())
        if entry is not None and entry.get("item_id") == item["id"] and not entry.get("handed"):
            return  # waiting for the next heartbeat
        if _move(item["id"], ("verifying",), "abandoned", now, reason="钩子没有取走答案") and poller is not None:
            with poller.lock:  # the hook may come back before the registry forgets: it must not take a dropped answer
                poller.hook_asks.take_back_answer(_hook_ask_id(item), item["id"])
        return
    found = None
    if not payload.get("decline"):  # a decline has no answer in the transcript to compare: only the hand-out counts
        try:
            found = verify.check_hook_answer(item, poller)
        except Exception as e:
            LOG.warning("checking the transcript for %s failed: %s", item["id"], e)
    if found and found.get("verdict") == "same":
        moved = _move(
            item["id"], ("verifying",), "delivered", now,
            proof="b", matched_uuid=found.get("uuid"), matched_at=found.get("matched_at"),
        )
        if moved:
            _delivered(moved, poller)
        return
    if found and found.get("verdict") == "different":
        _move(item["id"], ("verifying",), "abandoned", now, reason=_terminal_reason(found.get("answers")))
        return
    if found and found.get("next_offset") is not None:
        mark = {"path": found["path"], "kind": found.get("kind"), "offset": found["next_offset"]}
        store_db.outbox_cas(item["id"], ("verifying",), {"verify": mark})
    if now - float(handed_at) > verify.VERIFY_SECONDS and not _still_beating(item, poller, float(handed_at)):
        moved = _move(item["id"], ("verifying",), "delivered", now, evidence=HANDED)
        if moved:
            _delivered(moved, poller)



def _still_beating(item, poller, handed_at):
    """Whether the hook has sent a heartbeat since its answer went out. A hook that took the answer leaves for good, so a
    beat after the hand-out means the answer did not reach it: "handed over" is no evidence then."""
    if poller is None:
        return False
    with poller.lock:
        entry = poller.hook_asks.peek(_hook_ask_id(item), time.time())
    return entry is not None and entry.get("item_id") == item["id"] and float(entry.get("last_beat") or 0) > handed_at
