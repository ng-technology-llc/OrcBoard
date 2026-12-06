"""Web Push background thread (#2554): push items waiting on the Owner to every subscribed device."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import logging
import threading

import act.web_push
import common.beats
import common.presence
from domain import push_rules
import store.push_subs

LOG = logging.getLogger("server")

THREAD_NAME = "web-push"
CHECK_INTERVAL_SECONDS = 30.0

_NOT_LIVE = {
    "readonly": "web-push: 只读实例，不发送网页推送",
    "copy": "web-push: 副本实例，不发送网页推送",
}


def _empty_state() -> dict:
    return {"pushed": {}, "last_sent_at": None}


def _as_subscription(record: dict) -> dict:
    """store.push_subs keeps flat records; act.web_push.send wants {endpoint, keys: {p256dh, auth}}."""
    return {
        "endpoint": record.get("endpoint"),
        "keys": {"p256dh": record.get("p256dh"), "auth": record.get("auth")},
    }


def _ok(result) -> bool:
    status = result.get("status") if isinstance(result, dict) else None
    return isinstance(status, int) and 200 <= status < 300


def broadcast_push(
    message: dict,
    *,
    send=None,
    public_key=None,
    subs=None,
    detect_kind=None,
    note=None,
    on_step=None,
) -> dict:
    """Broadcast a {title, body, url} Web Push payload to every subscribed device on a live instance."""
    kind = (detect_kind or act.web_push._detect_instance_kind)()
    if kind != "live":
        if callable(note):
            note(f"not-live:{kind}", _NOT_LIVE.get(kind, "web-push: 不是线上实例，不发送网页推送"), logging.INFO)
        return {"sent": 0, "total": 0, "removed": 0, "failures": [], "skipped": f"not-live:{kind}"}
    key_fn = public_key or act.web_push.public_key
    if key_fn() is None:
        if callable(note):
            note("no-key", "web-push: 推送密钥未放好，有待推送的事但不发送", logging.INFO)
        return {"sent": 0, "total": 0, "removed": 0, "failures": [], "skipped": "no-key"}
    subs_store = subs if subs is not None else store.push_subs
    records = [r for r in (subs_store.all() or []) if isinstance(r, dict)]
    if not records:
        if callable(note):
            note("no-subs", "web-push: 没有已开启通知的设备，有待推送的事但不发送", logging.INFO)
        return {"sent": 0, "total": 0, "removed": 0, "failures": [], "skipped": "no-subs"}

    if callable(on_step):
        on_step()
    sender = send or act.web_push.send
    payload = {
        "title": str(message.get("title") or ""),
        "body": str(message.get("body") or ""),
        "url": str(message.get("url") or "/#inbox"),
    }
    succeeded = 0
    removed = 0
    failures = []
    for record in records:
        device = str(record.get("device") or "?")
        result = sender(_as_subscription(record), payload)
        status = result.get("status") if isinstance(result, dict) else None
        if _ok(result):
            succeeded += 1
        else:
            failures.append((device, status))
        if isinstance(result, dict) and result.get("gone"):
            try:
                subs_store.remove(record.get("endpoint"))
                removed += 1
                LOG.info("web-push: %s 的订阅已失效，已删除", device)
            except Exception as exc:
                LOG.warning("web-push: %s 的订阅已失效，删除出错（%s）", device, type(exc).__name__)
    return {
        "sent": succeeded,
        "total": len(records),
        "removed": removed,
        "failures": failures,
        "skipped": None,
    }


def send_urgent_push(
    title: str,
    body: str,
    *,
    url: str = "/#inbox",
    send=None,
    public_key=None,
    subs=None,
    detect_kind=None,
) -> dict:
    """Immediately broadcast an urgent outage alert to all Web Push subscribers on live instances."""
    result = broadcast_push(
        {"title": title, "body": body, "url": url},
        send=send,
        public_key=public_key,
        subs=subs,
        detect_kind=detect_kind,
    )
    for device, status in result.get("failures") or ():
        LOG.info("web-push: %s 发送未成功（状态码 %s）", device, status)
    if result.get("total") and result.get("sent", 0) == 0:
        LOG.warning("web-push: %d 台设备全部发送失败", result["total"])
    elif result.get("sent", 0) > 0:
        LOG.info("web-push: 已发紧急推送，%d/%d 台成功", result["sent"], result["total"])
    return result


class WebPushRunner(threading.Thread):
    """Daemon thread: fetch under the caller's lock, decide with domain.push_rules, send outside the lock."""

    def __init__(
        self,
        get_inputs,
        initial_data=None,
        save_state=None,
        interval: float = CHECK_INTERVAL_SECONDS,
        clock=None,
        send=None,
        public_key=None,
        subs=None,
        board_open=None,
    ):
        super().__init__(daemon=True, name=THREAD_NAME)
        self._get_inputs = get_inputs
        self._save_state = save_state
        self._interval = float(interval)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._send = send or act.web_push.send
        self._public_key = public_key or act.web_push.public_key
        self._subs = subs if subs is not None else store.push_subs
        self._board_open = board_open or common.presence.board_open
        self._state = copy.deepcopy(initial_data) if isinstance(initial_data, dict) else _empty_state()
        self._reason = None
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _note(self, reason, message, level=logging.INFO) -> None:
        """Log one line when the reason nothing goes out changes; the same reason round after round stays quiet."""
        if reason == self._reason:
            return
        self._reason = reason
        if message:
            LOG.log(level, message)

    def _store(self, state) -> None:
        if state == self._state:
            return
        self._state = state
        if self._save_state is not None and (state.get("pushed") or state.get("last_sent_at")):
            common.beats.step(THREAD_NAME, "save")
            self._save_state(copy.deepcopy(state))

    def run_once(self) -> None:
        common.beats.begin(THREAD_NAME, step="inputs")
        try:
            self._round()
        except Exception as exc:
            LOG.warning("web-push 轮次出错（%s）", type(exc).__name__)
        finally:
            common.beats.end(THREAD_NAME)

    def _round(self) -> None:
        kind = act.web_push._detect_instance_kind()
        if kind != "live":
            self._note(f"not-live:{kind}", _NOT_LIVE.get(kind, "web-push: 不是线上实例，不发送网页推送"))
            return
        try:
            inputs = self._get_inputs()
        except Exception as exc:
            self._note("fetch-error", f"web-push: 取待你决定的事出错（{type(exc).__name__}），本轮不推送",
                       logging.WARNING)
            return
        if self._reason == "fetch-error":
            self._note(None, "web-push: 取件恢复")
        inputs = inputs if isinstance(inputs, dict) else {}
        items = inputs.get("items") or []
        project_ids = inputs.get("project_ids") or {}

        now = self._clock()
        self._store(push_rules.prune(self._state, items))
        common.beats.step(THREAD_NAME, "plan")
        board_open = self._board_open(now.timestamp())
        message = push_rules.plan(items, project_ids, self._state, now, board_open)
        if message is None:
            return

        result = broadcast_push(
            message,
            send=self._send,
            public_key=self._public_key,
            subs=self._subs,
            detect_kind=lambda: "live",
            note=lambda r, m, lvl=logging.INFO: self._note(r, m, lvl),
            on_step=lambda: common.beats.step(THREAD_NAME, "send"),
        )
        if result.get("skipped"):
            return
        succeeded = int(result["sent"])
        total = int(result["total"])
        failures = result["failures"]
        if succeeded or self._reason != "all-failed":
            # Every device failing round after round logs once, in the summary below; not one line per device per round.
            for device, status in failures:
                LOG.info("web-push: %s 发送未成功（状态码 %s）", device, status)
        if not succeeded:
            self._note("all-failed", f"web-push: {total} 台设备全部发送失败，下一轮重试", logging.WARNING)
            return
        self._reason = None
        LOG.info("web-push: 已推送，%d/%d 台成功", succeeded, total)
        self._store(push_rules.mark_sent(self._state, message, now))

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.run_once()
            self._stop_event.wait(timeout=self._interval)
