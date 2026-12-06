"""HTTP request handler for OrcBoard web interface."""

from datetime import datetime, timezone
import gzip
import json
import logging
import os
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, urlparse

from act.errors import AnswerConflict, AnswerNotFound, AnswerStale, HeldGone, SendRefused
import act.roles_edit
import act.sendlog
from act import web_push
import act.window
import board
import ci_queue
import collect.roles_now
import domain.remote
from domain.workers import NO_FACTS
import infer
from orc.base import terminal
from orc.base.terminal import TerminalError
import pastes
import perf
import readonly
import resources
import roles_view
import common.presence
from common.remote_ids import REMOTE_PANE_ID
from common.timefmt import _parse_ts
import store.push_subs
import store.state
import web.access
import web.errors
import web.events
import web.health
import web.models
import web.show
import web.static
import web.ui_dist

# One tidy call (#566). Read this at request time: a test lowers it for that request alone.
# 30 since #680: reading, rewriting and checking a 500-character message takes Haiku 15 to 18 seconds on its own side,
# plus the command line's start (measured in the #680 trial).
TIDY_TIMEOUT_SECONDS = 30
REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
ASCII_NUMBER = re.compile(r"[0-9]{1,18}")  # issue numbers; str.isdigit() also takes "²" and friends
EPOCH_SECONDS = re.compile(r"[0-9]{1,11}(\.[0-9]+)?")  # 13 digits would be Date.now() milliseconds: refused
PANE_ID = re.compile(r"^(?:[A-Za-z0-9]+:[A-Za-z0-9]+|t[a-z]*[0-9][0-9a-z]*)$")


# #2080: /api/issues 在看板启动后首轮慢采集完成前回 503 和这句说明（同 `/` 在页面未构建好时回 503），
# 页面照「读取中」处理、过一会儿再问。
ISSUES_NOT_READ = "看板启动后首轮采集未完成，工单暂未读取"
# /api/peek on a remote pane whose machine was last seen in one of these states: why its screen is not read (#2614).
REMOTE_NOT_READ = {"offline": "连不上", "checking": "还没查完", "disabled": "已停用"}


def board_since(raw):
    """The `since` of /api/board (#613): epoch seconds or an ISO 8601 moment. None when absent or unreadable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if EPOCH_SECONDS.fullmatch(raw):
        return float(raw)
    if "-" not in raw:
        return None  # a bare number that is not seconds, e.g. milliseconds
    return _parse_ts(raw)


def _is_int(value):
    """True for JSON integers (excluding bool, which subclasses int in Python)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _check_optional_types(obj, str_keys=(), int_keys=(), bool_keys=()):
    """Validate optional string, integer, and boolean fields on a JSON object."""
    for key in str_keys:
        if key in obj and not isinstance(obj[key], str):
            raise ValueError(f"{key} 必须是字符串")
    for key in int_keys:
        if key in obj and not _is_int(obj[key]):
            raise ValueError(f"{key} 必须是整数")
    for key in bool_keys:
        if key in obj and not isinstance(obj[key], bool):
            raise ValueError(f"{key} 必须是布尔值")


def _parse_asks_query(query):
    """Validate /api/asks query against endpoints/asks.schema.json $defs.query."""
    params = parse_qs(query, keep_blank_values=True)
    panes_vals = params.get("panes")
    query_vals = params.get("q")
    if not panes_vals or len(panes_vals) != 1 or query_vals is None or len(query_vals) != 1:
        return None
    panes = panes_vals[0].split(",")
    if any(not PANE_ID.fullmatch(p) for p in panes):
        return None
    return panes, query_vals[0]


def _parse_peek_query(query):
    """Validate /api/peek query against endpoints/peek.schema.json $defs.query."""
    params = parse_qs(query, keep_blank_values=True)
    pane_vals = params.get("pane")
    if (not pane_vals or len(pane_vals) != 1
            or not (PANE_ID.fullmatch(pane_vals[0]) or REMOTE_PANE_ID.fullmatch(pane_vals[0]))):
        return None, "not a pane id"
    screen_vals = params.get("screen")
    if screen_vals is not None:
        if len(screen_vals) != 1 or screen_vals[0] not in ("0", "1"):
            return None, "screen 只能是 0 或 1"
        return pane_vals[0], screen_vals[0] != "0"
    return pane_vals[0], True


def _validate_seen_body(body):
    """Validate POST /api/seen body against actions/seen.schema.json $defs.body."""
    if not isinstance(body.get("pane"), str):
        raise ValueError("缺少窗格或格式不正确")


def _validate_answer_body(body):
    """Validate POST /api/answer body against actions/answer.schema.json $defs.body."""
    if not isinstance(body.get("pane"), str):
        raise ValueError("缺少窗格或格式不正确")
    _check_optional_types(
        body,
        str_keys=("ask_id", "text", "item_id"),
        int_keys=("option",),
        bool_keys=("replace",),
    )
    if "answers" in body:
        items = body["answers"]
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            raise ValueError("answers 必须是 1 到 50 项的列表")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("ask_id"), str):
                raise ValueError("answers 每项必须是包含 ask_id 的对象")
            _check_optional_types(
                item,
                str_keys=("text",),
                int_keys=("option",),
                bool_keys=("replace",),
            )


def _validate_answer_dialog_body(body):
    """Validate POST /api/answer-dialog body against actions/answer-dialog.schema.json $defs.body."""
    if not isinstance(body.get("pane"), str) or not isinstance(body.get("tool_id"), str):
        raise ValueError("缺少窗格或工具编号")
    _check_optional_types(body, str_keys=("item_id",))
    if sum(key in body for key in ("option", "answers", "decline")) != 1:
        raise ValueError("必须且只能提供 option、answers 或 decline 其中之一")
    if "option" in body:
        option = body["option"]
        if not _is_int(option) or option < 0:
            raise ValueError("option 超出范围")
    if "answers" in body:
        answers = body["answers"]
        if not isinstance(answers, dict) or any(not isinstance(v, str) for v in answers.values()):
            raise ValueError("answers 必须是字符串映射对象")
    if "decline" in body:
        decline = body["decline"]
        if not isinstance(decline, str) or decline not in ("chat", "skip"):
            raise ValueError("decline 只能是 chat 或 skip")


def _validate_push_subscribe_body(body):
    """Validate POST /api/push/subscribe body against actions/push-subscribe.schema.json $defs.body."""
    if "subscription" not in body or set(body.keys()) != {"subscription"}:
        raise ValueError("订阅请求格式不正确")
    sub = body["subscription"]
    if (
        not isinstance(sub, dict)
        or "endpoint" not in sub
        or "keys" not in sub
        or set(sub.keys()) != {"endpoint", "keys"}
    ):
        raise ValueError("订阅对象格式不正确")
    if not isinstance(sub["endpoint"], str):
        raise ValueError("订阅地址必须是字符串")
    keys = sub["keys"]
    if (
        not isinstance(keys, dict)
        or "p256dh" not in keys
        or "auth" not in keys
        or set(keys.keys()) != {"p256dh", "auth"}
    ):
        raise ValueError("订阅密钥对象格式不正确")
    if not isinstance(keys["p256dh"], str) or not isinstance(keys["auth"], str):
        raise ValueError("订阅密钥必须是字符串")


def _validate_push_unsubscribe_body(body):
    """Validate POST /api/push/unsubscribe body against actions/push-unsubscribe.schema.json $defs.body."""
    if "endpoint" not in body or set(body.keys()) != {"endpoint"}:
        raise ValueError("退订请求格式不正确")
    if not isinstance(body["endpoint"], str):
        raise ValueError("订阅地址必须是字符串")


def _validate_presence_body(body):
    """Validate POST /api/presence body against actions/presence.schema.json $defs.body."""
    if "visible" not in body or set(body.keys()) != {"visible"}:
        raise ValueError("前台状态请求格式不正确")
    if not isinstance(body["visible"], bool):
        raise ValueError("visible 必须是布尔值")


SEND_PATHS = (
    "/api/reply", "/api/answer", "/api/answer-dialog", "/api/answer-dismiss", "/api/auto-notify",
    "/api/outbox-retry", "/api/outbox-confirm", "/api/outbox-abandon",
)
# 单聊 paths that do not type at once but share the same cross-site door (#566, #596).
COMPOSE_PATHS = ("/api/compose/tidy", "/api/compose/hold", "/api/compose/undo")
# POST paths only this Mac may call (#665): cleaning idle resources closes windows and stops processes.
# A remote device gets 403 with LOCAL_ONLY_ERROR. The auto-notify switch left this list (#2604): it is only on or off,
# runs no command, and stays behind the SEND_PATHS cross-site door.
# The hook routes (#1380) are local too: only the Claude Code hook on this Mac calls them.
# The model settings and the role table (#2440) are judged by body instead (#2601): a remote device may pick among the
# options this machine already defines, but never write a command itself (the direct address, an agent's args, a top key).
LOCAL_ONLY_PATHS = ("/api/resources/clean", "/api/resources/clean/stop",
                    "/api/hook/ask", "/api/hook/ask-close", "/api/hook/event")
# #2601/#2673: the only /api/roles ops a remote device may send — set, reset, and apply (act/roles_edit.py OPS).
REMOTE_ROLE_OPS = ("set", "reset", "apply")
LOCAL_ONLY_ERROR = "请在电脑上操作"
MAX_HOOK_EVENT_BYTES = 4 * 1024 * 1024


GZIP_MIN_BYTES = 1024
COMPRESSIBLE_MIMES = {
    "application/json",
    "text/javascript",
    "application/javascript",
    "text/css",
    "text/html",
    "image/svg+xml",
    "application/manifest+json",
}


SHOW_CHUNK_BYTES = 1 << 16


def _file_etag(path: Path) -> str:
    st = path.stat()
    return f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'


def _matches_inm(inm: str | None, etag: str) -> bool:
    if not inm:
        return False
    inm = inm.strip()
    if inm == "*":
        return True
    return etag in [p.strip() for p in inm.split(",")]


LOG = logging.getLogger("server")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30
    poller = None
    usage = None

    def log_message(self, *args):
        pass

    def _host_ok(self):
        """Admit the request. A local one needs a loopback Host as before; a proxied one needs a listed device (#665).

        Sets self.remote to the device name (None for a local request) and self.hosts to the Host/Origin names allowed."""
        self.remote = None
        if readonly.ENABLED and web.access._forwarded(self.headers):
            self._send(403, {"error": "这台设备未获准远程访问"})
            return False
        if web.access._forwarded(self.headers):
            remote = web.access.remote_device(self.headers)
            if remote is None:
                self._send(403, {"error": "这台设备未获准远程访问"})
                return False
            name, hosts = remote
            self.remote = name
            self.hosts = hosts
            return True
        self.hosts = web.access._allowed_hosts()
        if (self.headers.get("Host") or "").lower() in self.hosts:
            return True
        self._send(403, {"error": "bad host"})
        return False

    def _resources_decide(self):
        """The resources snapshot's decide_count as it is in memory (reading it runs no check), or None."""
        board = getattr(self, "resources", None)
        if board is None:
            return None
        try:
            value = board.snapshot().get("decide_count")
        except Exception:  # noqa: BLE001 — the board answer does not depend on the storage panel
            return None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def _peek_remote(self, pane, machine, read_screen):
        """/api/peek for a pane on a remote machine (#2614): only its screen. Its session record is on that machine,
        so reply, turns, chat and steps stay empty, and the pane id is never looked up among the local panes.
        A machine whose last check was not online is not read: the side panel asks every 2 s, and each request
        would otherwise wait out the 8 s read timeout."""
        screen = ""
        if read_screen:
            rows = domain.remote.machine_rows(self.poller.machines_snapshot())
            state = next((row.get("state") for row in rows if row.get("label") == machine), None)
            if state == "online":
                try:
                    screen = terminal.read(pane, source="visible")
                except TerminalError as e:
                    screen = infer.redact(f"读不到屏幕：{e}")
            else:
                screen = f"读不到屏幕：{machine} {REMOTE_NOT_READ.get(state, '不在机器名单里')}"
        return {
            "text": board.tail_text(screen),
            "reply": None,
            "turns": [],
            "chat": [],
            "source": "screen",
            "steps": [],
            "revision": 0,
        }

    def _cross_site(self):
        site = self.headers.get("Sec-Fetch-Site")
        return site is not None and site not in ("same-origin", "none")

    def _send(
        self,
        code,
        body,
        ctype="application/json; charset=utf-8",
        cache_control="no-store",
        etag=None,
        extra_headers=None,
    ):
        t0 = time.monotonic()
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        dumps_time = time.monotonic() - t0
        if getattr(self, "path", "").split("?")[0] == "/api/board":
            perf.record_stage("serialize", dumps_time)

        if getattr(self, "command", "") == "POST" and not getattr(self, "_post_body_read", False):
            headers = getattr(self, "headers", None)
            cl = (headers.get("Content-Length") or "").strip() if headers else ""
            if cl and cl != "0":
                self.close_connection = True

        headers = getattr(self, "headers", None)
        accept_encoding = (headers.get("Accept-Encoding") or "").lower() if headers else ""
        mime = ctype.split(";")[0].strip().lower()
        compressed = False
        if "gzip" in accept_encoding and len(data) >= GZIP_MIN_BYTES and mime in COMPRESSIBLE_MIMES:
            data = gzip.compress(data, compresslevel=6, mtime=0)
            compressed = True

        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache_control)
        if etag:
            self.send_header("ETag", etag)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        if compressed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if getattr(self, "close_connection", False):
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if urlparse(self.path).path == "/api/events":
            self._handle_GET()
            return
        with perf.round_request("GET", self.path):
            self._handle_GET()

    def _handle_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/perf":
            if web.access._forwarded(self.headers):
                self._send(403, {"error": LOCAL_ONLY_ERROR})
                return
            if not self._host_ok():
                return
            if self._cross_site():
                self._send(403, {"error": "cross-site request"})
                return
            self._send(200, perf.snapshot())
            return
        if not self._host_ok():
            return
        if url.path.startswith("/api/") and self._cross_site():
            self._send(403, {"error": "cross-site request"})
            return
        if url.path == "/":
            if not web.ui_dist.has_current():
                self._send(
                    503,
                    web.ui_dist.BUILD_PENDING_MESSAGE.encode("utf-8"),
                    "text/plain; charset=utf-8",
                    cache_control="no-cache",
                )
                return
            target = web.ui_dist.resolve("/")
            if target is None:
                self._send(404, {"error": "not found"})
                return
            try:
                etag = _file_etag(target)
                if _matches_inm(self.headers.get("If-None-Match"), etag):
                    self._send(304, b"", "text/html; charset=utf-8", cache_control="no-cache", etag=etag)
                    return
                self._send(200, target.read_bytes(), "text/html; charset=utf-8", cache_control="no-cache", etag=etag)
            except OSError:
                self._send(404, {"error": "not found"})
        elif url.path.startswith("/assets/"):
            try:
                target = web.ui_dist.resolve(url.path)
                if (
                    target is not None
                    and target.is_file()
                    and target.suffix in web.static.ALLOWED_EXTENSIONS
                ):
                    ctype = web.static.MIME_TYPES[target.suffix]
                    etag = _file_etag(target)
                    cc = "public, max-age=31536000, immutable"
                    if _matches_inm(self.headers.get("If-None-Match"), etag):
                        self._send(304, b"", ctype, cache_control=cc, etag=etag)
                        return
                    self._send(200, target.read_bytes(), ctype, cache_control=cc, etag=etag)
                else:
                    self._send(404, {"error": "not found"})
            except Exception:
                self._send(404, {"error": "not found"})
        elif web.ui_dist.is_whitelisted_root(url.path):
            try:
                target = web.ui_dist.resolve(url.path)
                if (
                    target is not None
                    and target.is_file()
                    and target.suffix in web.static.ALLOWED_EXTENSIONS
                ):
                    ctype = web.static.MIME_TYPES.get(target.suffix, "application/octet-stream")
                    etag = _file_etag(target)
                    if _matches_inm(self.headers.get("If-None-Match"), etag):
                        self._send(304, b"", ctype, cache_control="no-cache", etag=etag)
                        return
                    self._send(200, target.read_bytes(), ctype, cache_control="no-cache", etag=etag)
                else:
                    self._send(404, {"error": "not found"})
            except Exception:
                self._send(404, {"error": "not found"})
        elif url.path == "/show" or url.path.startswith("/show/"):
            self._handle_show(url.path)
        elif url.path == "/api/health":
            self._send(200, web.health.health_payload(self.poller))
        elif url.path == "/api/board":
            raw_since = parse_qs(url.query).get("since", [""])[0]
            since = board_since(raw_since)
            if raw_since.strip() and since is None:
                self._send(400, {"error": "bad since: epoch seconds or ISO 8601"})
                return
            payload = self.poller.payload(since=since)
            if isinstance(payload, dict):
                # 存储清理里待你决定的项数（#2025）：resources 最近一次检查的 decide_count，从没检查过时为 null。
                # board.idle 不动：它是没有 agent 的工作区名单。
                payload = {**payload, "resources_decide": self._resources_decide()}
            if self.remote is not None and isinstance(payload, dict):
                # Only a remote page gets this field; the local payload stays exactly as it was (#665).
                payload = {**payload, "access": {"remote": True, "device": self.remote}}
            self._send(200, payload)
        elif url.path == "/api/conclusion":
            q = parse_qs(url.query)
            repo, n = q.get("repo", [""])[0], q.get("n", [""])[0]
            if not REPO.match(repo) or not ASCII_NUMBER.fullmatch(n):
                self._send(400, {"error": "bad repo or number"})
                return
            self._send(200, self.poller.conclusion(repo, int(n)))
        elif url.path == "/api/issues":
            issues = self.poller.issues()
            if issues is None:
                # #2080：首轮采集未完成，回 503 加说明，页面分得出「还没读到」和「真的没有」
                self._send(503, {"error": ISSUES_NOT_READ})
                return
            self._send(200, {"issues": issues})
        elif url.path == "/api/issue":
            q = parse_qs(url.query)
            repo, n = q.get("repo", [""])[0], q.get("n", [""])[0]
            if not REPO.match(repo) or not ASCII_NUMBER.fullmatch(n):
                self._send(400, {"error": "bad repo or number"})
                return
            try:
                self._send(200, self.poller.issue_summary(repo, int(n)))
            except infer.InferError as e:
                self._send(200, {"error": infer.redact(f"AI 摘要失败：{e}")})
        elif url.path == "/api/asks":
            parsed = _parse_asks_query(url.query)
            if parsed is None:
                self._send(400, {"error": "窗格列表或查询词格式错误"})
                return
            panes, snippet = parsed
            self._send(200, {"asks": self.poller.asks(panes, snippet)})
        elif url.path == "/api/peek":
            pane, read_screen = _parse_peek_query(url.query)
            if pane is None:
                self._send(400, {"error": read_screen})
                return
            remote = REMOTE_PANE_ID.fullmatch(pane)
            if remote:
                self._send(200, self._peek_remote(pane, remote.group(1), read_screen))
                return
            # 定时读屏幕一律只读 visible、不带 --lines：带 --lines 读空闲 agent 时 Herdr 会先收应用历史、
            # 再把视口放回原处，窗格会每隔几秒闪一下（#1397）。最后一句领队回复仍从 transcript 来。
            screen = ""
            if read_screen:
                try:
                    screen = terminal.read(pane, source="visible")
                except TerminalError as e:
                    screen = infer.redact(f"读不到屏幕：{e}")
            self._send(200, {
                "text": board.tail_text(screen),
                "reply": self.poller.last_reply(pane),
                "turns": self.poller.exchanges(pane),
                "chat": self.poller.chat(pane),
                **self.poller.peek_steps(pane),
            })
        elif url.path == "/api/reply-summary":
            q = parse_qs(url.query)
            pane = q.get("pane", [""])[0]
            if not PANE_ID.fullmatch(pane):
                self._send(400, {"error": "not a pane id"})
                return
            self._send(200, self.poller.reply_summary(pane))
        elif url.path == "/api/models":
            # #2602: the proxy's list is read outside poller.lock, so a slow proxy never holds up the polling.
            direct = infer.direct_listing()
            with self.poller.lock:
                choice = dict(self.poller.tracker.model_choice)
            self._send(200, web.models._models_response(self.poller.tracker, choice, direct=direct))
        elif url.path == "/api/roles":
            # #2674: 「此刻会用谁」只在 GET 上合进来，后台算、单独缓存，不拖慢读表
            self._send(200, collect.roles_now.with_now(roles_view.snapshot()))
        elif url.path == "/api/resources":
            self._send(200, self.resources.snapshot())
        elif url.path == "/api/ci":
            self._send(200, self._ci_links(self.ci.snapshot(viewed=True)))
        elif url.path == "/api/usage":
            self._send(200, self._usage_snapshot())
        elif url.path == "/api/push/key":
            self._send(200, {"public_key": web_push.public_key()})
        elif url.path == "/api/catchup":
            q = parse_qs(url.query)
            include_all = q.get("all", [""])[0] == "1"
            self._send(200, self.poller.catchup(include_all=include_all))
        elif url.path == "/api/events":
            self._handle_events()
        else:
            self._send(404, {"error": "not found"})

    def _handle_show(self, path):
        """Serve read-only GET /show/<token>/<file> responses (#2272)."""
        if "\x00" in self.path:
            self._send(404, {"error": "not found"}, extra_headers=web.show.BASE_HEADERS)
            return
        kind, target, ctype, headers = web.show.resolve(path)
        if kind == "redirect":
            self._send(301, b"", "text/plain; charset=utf-8", cache_control="no-store", extra_headers=headers)
            return
        if kind == "ok":
            try:
                etag = _file_etag(target)
                if _matches_inm(self.headers.get("If-None-Match"), etag):
                    self._send(304, b"", ctype, cache_control="no-cache", etag=etag, extra_headers=headers)
                    return
                if target.suffix.lower() in web.show.RANGE_EXTENSIONS:
                    self._send_ranged(target, ctype, etag, headers)
                    return
                self._send(200, target.read_bytes(), ctype, cache_control="no-cache", etag=etag, extra_headers=headers)
                return
            except OSError:
                pass
        self._send(404, {"error": "not found"}, extra_headers=web.show.BASE_HEADERS)

    def _send_ranged(self, target, ctype, etag, headers):
        """Stream a /show/ video whole (200) or one byte range of it (206), without reading it into memory (#2409).
        An OSError before the status line falls back to the caller's 404; once the headers are out, a client that
        hangs up (or a read that fails) just ends the response, so no 404 is written after a 200 or 206."""
        with open(target, "rb") as f:
            total = os.fstat(f.fileno()).st_size
            span = web.show.parse_range(self.headers.get("Range"), total)
            extra = {**headers, "Accept-Ranges": "bytes"}
            if span == web.show.UNSATISFIABLE:
                self._send(416, b"", "text/plain; charset=utf-8", extra_headers={
                    **web.show.BASE_HEADERS, "Accept-Ranges": "bytes", "Content-Range": f"bytes */{total}",
                })
                return
            if span is None:
                code, start, end = 200, 0, total - 1
            else:
                code, (start, end) = 206, span
                extra["Content-Range"] = f"bytes {start}-{end}/{total}"
            f.seek(start)
            self.send_response(code)
            try:
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("ETag", etag)
                for key, value in extra.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(SHOW_CHUNK_BYTES, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
                if left > 0:
                    self.close_connection = True  # the file shrank: the promised length was not sent
            except OSError:  # BrokenPipeError / ConnectionResetError from a client that left, or a failed read
                self.close_connection = True

    def _handle_events(self):
        """Serve GET /api/events as an uncompressed SSE stream (#2226)."""
        self.close_connection = True
        if not web.events.serve_stream(self, self.poller):
            self._send(503, {"error": "推送连接已满"})

    def _usage_snapshot(self):
        usage = getattr(self, "usage", None)
        if usage is not None:
            return usage.snapshot()
        return {
            "tools": [],
            "checked_at": None,
            "refreshing": False,
            "refresh_ready_at": None,
        }

    def _ci_links(self, snapshot):
        """The CI snapshot with each job linked to its issue, PR and worker windows (#522). The poller lock is held
        only for that read; with no poller there is nothing to link to, so the jobs keep no title or workers."""
        if self.poller is None:
            return ci_queue.link_runs(snapshot, None)
        with self.poller.lock:
            return ci_queue.link_runs(
                snapshot, self.poller.facts or NO_FACTS, self.poller.board or {},
                self.poller.tracker.plain_title,
            )

    def _brief_choice_changed(self):
        """The lead brief's model changed: every brief is made again at the next round. Caller holds the lock."""
        for ws, rec in self.poller.tracker.lead_reports.items():
            if isinstance(rec, dict):
                rec["made_at"] = None
        if hasattr(self.poller, "inferrer") and self.poller.inferrer:
            self.poller.inferrer.idle_until = 0

    def _save_direct(self, spec):
        """Write or delete the direct endpoint's config file (#1420). A blank address deletes it, and every job that had
        chosen direct goes back to the model it uses when nothing is set. Returns those jobs ([] when none)."""
        if not isinstance(spec, dict):
            raise ValueError("direct 必须是对象：{url, model, timeout, key_command}")
        url = spec.get("url")
        if url is not None and not isinstance(url, str):
            raise ValueError("地址要写成文字")
        if not (url or "").strip():
            infer.clear_direct_config()
            with self.poller.lock:
                tracker = self.poller.tracker
                reverted = web.models.revert_direct_choices(tracker)
                if any(item["job"] == "brief" for item in reverted):
                    self._brief_choice_changed()
                if reverted:
                    store.state.save_tracker(tracker)
            return reverted
        timeout = spec.get("timeout")
        if isinstance(timeout, str) and not timeout.strip():
            timeout = None
        infer.save_direct_config(url, spec.get("model"), timeout, spec.get("key_command"))
        return []

    def _compose_tidy(self, body):
        """Turn waiting lines into one draft. Returns text only; never types into a pane (#566)."""
        pane = body.get("pane")
        items = body.get("items")
        if not isinstance(pane, str) or not pane.strip():
            raise ValueError("缺少窗格")
        if (
            not isinstance(items, list) or not items
            or any(not isinstance(item, str) or not item.strip() for item in items)
        ):
            raise ValueError("没有可整理的原话")
        with self.poller.lock:
            snap = self.poller.snap or {}
            agent = next((a for a in snap.get("agents", []) if a.get("pane_id") == pane), None)
            pane_listed = any(p.get("pane_id") == pane for p in snap.get("panes", []))
            tracker = getattr(self.poller, "tracker", None)
            choice = getattr(tracker, "model_choice", None) if tracker is not None else None
            choice = dict(choice) if isinstance(choice, dict) else None
            names = web.models._tidy_board_names(snap, self.poller.board)
        if agent is None:
            raise SendRefused(
                "这个窗格不是 agent，不能发话" if pane_listed else "这个窗格不在当前快照里，等一轮刷新后再试"
            )
        # Image marks are not the model's to keep or drop (#648): they come out here and go back after the draft.
        split = [infer.split_image_marks(item) for item in items]
        marks = [mark for _, found in split for mark in found]
        words = [text for text, _ in split if text.strip()]
        if not words:
            # Only images: there is nothing to tidy, so the model is not asked and the words go as they are.
            return 200, {"text": "\n".join(item.strip() for item in items)}
        prompt = infer.tidy_prompt(words)
        model_id, _ = web.models._tidy_model_in_effect(choice, web.models.direct_without_list())
        fallback_model = (choice or {}).get("fallback")
        # Look up the ceiling here, not as a default argument, so a patched value applies to this request.
        timeout = TIDY_TIMEOUT_SECONDS
        box = {}

        def work():
            try:
                box["result"] = infer.call_tidy(model_id, prompt, timeout, fallback_model)
            except Exception as exc:
                box["error"] = exc

        # The worker does not take poller.lock. The request thread already released it.
        worker = threading.Thread(target=work, name="compose-tidy", daemon=True)
        worker.start()
        worker.join(infer.tidy_wait_seconds(model_id, timeout))
        if worker.is_alive():
            return 504, {"error": "整理超时"}
        if "error" in box:
            err = box["error"]
            if isinstance(err, infer.InferError):
                detail = infer.redact(str(err))
                if "超时" in detail:
                    detail = ""
                return 502, {"error": "整理失败" + ("：" + detail if detail else "")}
            return 502, {"error": "整理失败"}
        result = box.get("result")
        payload = result[0] if isinstance(result, tuple) else result
        text = payload.get("text") if isinstance(payload, dict) else None
        if isinstance(text, str):
            # Whatever marks the model wrote are dropped; the Owner's own go back, unchanged and in order.
            text = infer.split_image_marks(text)[0]
        if not isinstance(text, str) or not text.strip():
            return 400, {"error": "整理结果为空"}
        # A draft that may not say what the Owner said is not offered (#680): the model's own check or a protected word
        # it lost sends back the Owner's words as they were, marked, and the page says so in one quiet line.
        problems = infer.tidy_problems("\n".join(words), {**payload, "text": text}, names)
        if problems:
            LOG.info("compose tidy: draft not used: %s", "; ".join(problems)[:300])
            return 200, {"text": "\n".join(item.strip() for item in items), "kept_original": True}
        text = infer.join_image_marks(text, marks)
        if len(text) > act.sendlog.MAX_PROMPT:
            return 400, {"error": "整理稿过长，未截断"}
        return 200, {"text": text}

    def _handle_hook_event(self, origin):
        """POST /api/hook/event (#2224): accept local non-Origin hook events without Poller.lock; answer 200 {}."""
        if origin is not None:
            self._send(403, {"error": "cross-origin request"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.close_connection = True
            self._send(200, b"{}")
            return
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None:
            content_length = 0
        else:
            cl_str = raw_cl.strip()
            try:
                if not cl_str.isascii() or not cl_str.isdigit():
                    raise ValueError(cl_str)
                content_length = int(cl_str)  # past 4300 digits int() raises too
            except ValueError:
                self.close_connection = True
                self._send(200, b"{}")
                return
        if content_length > MAX_HOOK_EVENT_BYTES:
            self.close_connection = True
            self._send(200, b"{}")
            return
        try:
            body_bytes = self.rfile.read(content_length) if content_length else b""
            if len(body_bytes) != content_length:
                self.close_connection = True
                self._send(200, b"{}")
                return
            self._post_body_read = True
            body = json.loads(body_bytes)
        except Exception:
            self.close_connection = True
            self._send(200, b"{}")
            return
        if not isinstance(body, dict):
            self.close_connection = True
            self._send(200, b"{}")
            return
        try:
            if body.get("hook_event_name") == "MessageDisplay":  # text being written: display only (#2590)
                stream = getattr(self.poller, "stream", None) if self.poller is not None else None
                if stream is not None:
                    stream.ingest(self.headers.get("X-Herdr-Pane"), body)
            else:
                live = getattr(self.poller, "live", None) if self.poller is not None else None
                if live is not None:
                    live.ingest(
                        self.headers.get("X-Herdr-Pane"),
                        body,
                        sent_at=self.headers.get("X-Hook-Sent-At"),
                    )
        except Exception as e:
            LOG.warning("hook event ingest failed: %s", type(e).__name__)
        self._send(200, b"{}")

    def _handle_lead_inspect(self, body):
        extra = set(body) - {"project"}
        if extra:
            raise ValueError(f"unexpected fields: {', '.join(sorted(extra))}")
        project = body.get("project")
        if not isinstance(project, str) or not project.strip():
            raise ValueError("project must be a non-empty string")
        return self.poller.lead_monitor.request_inspect(project)

    def _handle_lead_monitor(self, body):
        extra = set(body) - {"project", "action", "pause_merge", "reason_key"}
        if extra:
            raise ValueError(f"unexpected fields: {', '.join(sorted(extra))}")
        project = body.get("project")
        if not isinstance(project, str) or not project.strip():
            raise ValueError("project must be a non-empty string")
        action = body.get("action")
        if not isinstance(action, str) or action not in ("pause", "resume", "ignore", "handover"):
            raise ValueError(f"unknown action: {action!r}")
        if "pause_merge" in body and not isinstance(body["pause_merge"], bool):
            raise ValueError("pause_merge must be a boolean")
        pause_merge = body.get("pause_merge", False)
        reason_key = body.get("reason_key")
        if "reason_key" in body and reason_key is not None and not isinstance(reason_key, str):
            raise ValueError("reason_key must be a string")
        return self.poller.lead_monitor.act(
            project,
            action,
            pause_merge=pause_merge,
            reason_key=reason_key,
        )

    def do_POST(self):
        with perf.round_request("POST", self.path):
            self._handle_POST()

    def _handle_POST(self):
        self._post_body_read = False
        if not self._host_ok():
            return
        if readonly.ENABLED:
            self.close_connection = True
            self._send(403, {"error": "只读实例，不做任何动作"})
            return
        # Only the page itself may move the user's focus or speak to an agent.
        origin = self.headers.get("Origin")
        # A browser always sends Origin on a POST; a remote one without it is not the board's page (#665).
        if (origin or self.remote is not None) and urlparse(origin or "").netloc.lower() not in self.hosts:
            self._send(403, {"error": "cross-origin request"})
            return
        path = urlparse(self.path).path
        # Tidy and hold do not type into a pane at once, but they are the same cross-site door as a send (#459, #566, #596).
        if (
            path in SEND_PATHS
            or path in COMPOSE_PATHS
            or path in ("/api/catchup", "/api/catchup/shown", "/api/lead-inspect", "/api/lead-monitor")
        ) and self._cross_site():
            self._send(403, {"error": "跨站请求，已拒绝"})
            return
        if self.remote is not None and path in LOCAL_ONLY_PATHS:
            self._send(403, {"error": LOCAL_ONLY_ERROR})
            return
        if path == "/api/hook/event":
            self._handle_hook_event(origin)
            return
        allowed = (
            "/api/focus", "/api/reply", "/api/task", "/api/models", "/api/refresh",
            "/api/answer", "/api/answer-dismiss", "/api/answer-dialog", "/api/brief",
            "/api/paste-image", "/api/seen",
            "/api/catchup", "/api/catchup/shown",
            "/api/resources/check", "/api/resources/clean", "/api/resources/clean/stop", "/api/auto-notify",
            "/api/resources/viewing", "/api/compose/tidy", "/api/compose/hold", "/api/compose/undo",
            "/api/outbox-retry", "/api/outbox-confirm", "/api/outbox-abandon",
            "/api/hook/ask", "/api/hook/ask-close", "/api/hook/event", "/api/rail-pin",
            "/api/usage/refresh", "/api/roles",
            "/api/lead-inspect", "/api/lead-monitor",
            "/api/push/subscribe", "/api/push/unsubscribe", "/api/presence",
        )
        if path not in allowed or self.headers.get("Content-Type") != "application/json":
            self._send(404, {"error": "not found"})
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length < 0:
                raise ValueError("invalid content length")
            if path == "/api/paste-image" and content_length > pastes.MAX_REQUEST_BYTES:
                self._send(413, {"error": "request too large"})
                return
            body_bytes = self.rfile.read(content_length)
            self._post_body_read = True
            body = json.loads(body_bytes)
            if not isinstance(body, dict):
                self._send(400, {"error": "body must be a JSON object"})
                return
            if self.remote is not None and (
                (path == "/api/models" and "direct" in body)
                or (path == "/api/roles" and body.get("op") not in REMOTE_ROLE_OPS)
                or (path == "/api/roles" and not act.roles_edit.remote_options_defined(body))
            ):
                # #2601/#2673: remote may pick defined options, never write direct or edit the role table's commands.
                self._send(403, {"error": LOCAL_ONLY_ERROR})
                return
            if path == "/api/focus":
                pane = body.get("pane")
                if isinstance(pane, str) and REMOTE_PANE_ID.match(pane):
                    # Herdr's focus switches the remote machine's own terminal, where the Owner is not (#2617).
                    self._send(400, {"error": "远程机器上的窗格不能从看板切过去", "code": "BadRequest"})
                    return
                if not PANE_ID.fullmatch(pane or ""):
                    raise TerminalError(f"not a pane id: {pane!r}", kind="invalid")
                act.window.focus(pane)
                try:
                    act.window.raise_terminal()
                except Exception as e:
                    LOG.warning("could not raise terminal: %s", e)
            elif path == "/api/reply":
                self.poller.reply(body)
            elif path == "/api/compose/tidy":
                code, payload = self._compose_tidy(body)
                self._send(code, payload)
                return
            elif path == "/api/compose/hold":
                self._send(200, self.poller.compose_hold(body))
                return
            elif path == "/api/compose/undo":
                self._send(200, self.poller.compose_undo(body))
                return
            elif path in ("/api/outbox-retry", "/api/outbox-confirm", "/api/outbox-abandon"):
                self._send(200, self.poller.outbox_action(path.rsplit("-", 1)[1], body))
                return
            elif path == "/api/answer":
                _validate_answer_body(body)
                self.poller.answer(body)
            elif path == "/api/answer-dismiss":
                self._send(200, self.poller.answer_dismiss(body))
                return
            elif path == "/api/hook/ask":
                self._send(200, self.poller.hook_ask(body))
                return
            elif path == "/api/hook/ask-close":
                self._send(200, self.poller.hook_ask_close(body))
                return
            elif path == "/api/answer-dialog":
                _validate_answer_dialog_body(body)
                self.poller.answer_dialog(body)
            elif path == "/api/brief":
                self._send(200, self.poller.retry_brief(body.get("pane")))
                return
            elif path == "/api/seen":
                _validate_seen_body(body)
                self._send(200, self.poller.mark_seen(body["pane"]))
                return
            elif path == "/api/catchup":
                q = parse_qs(urlparse(self.path).query)
                include_all = q.get("all", [""])[0] == "1"
                self._send(200, self.poller.catchup_mark(body, include_all=include_all))
                return
            elif path == "/api/catchup/shown":
                self._send(200, self.poller.catchup_shown(body))
                return
            elif path == "/api/paste-image":
                saved = pastes.save_image(body.get("data"))
                self._send(200, {"path": saved})
                return
            elif path == "/api/refresh":
                project = body.get("project")
                repos = body.get("repos")
                slugs = []
                if project is not None:
                    if not isinstance(project, str) or not project:
                        raise ValueError("invalid project")
                    slug = self.poller.project_slug(project)
                    if not slug:
                        raise ValueError(f"unknown project {project!r}")
                    slugs.append(slug)
                elif repos is not None:
                    if not isinstance(repos, list) or not repos:
                        raise ValueError("repos must be a non-empty list")
                    known = self.poller.known_slugs()
                    for r in repos:
                        if not isinstance(r, str) or not REPO.match(r):
                            raise ValueError(f"invalid repo {r!r}")
                        if r not in known:
                            raise ValueError(f"unknown repo {r!r}")
                        slugs.append(r)
                else:
                    raise ValueError("project or repos required")

                slugs = sorted(set(slugs))
                checked = self.poller.refresh(slugs)
                self._send(200, {"checked": checked})
                return
            elif path == "/api/models":
                if "direct" in body:
                    # 自定义地址（#1420）: the panel fills in the direct endpoint's address, model name and timeout. The
                    # key is not part of it: it is set in the terminal, and no field of this request or reply carries it.
                    reverted = self._save_direct(body["direct"])
                    direct = infer.direct_listing()  # outside poller.lock: it asks the proxy (#2602)
                    with self.poller.lock:
                        choice = dict(self.poller.tracker.model_choice)
                        response = web.models._models_response(self.poller.tracker, choice, direct=direct)
                    if reverted:
                        response["direct_reverted"] = reverted
                    self._send(200, response)
                    return
                job = body.get("job")
                mid = body.get("model")
                if job not in web.models.MODEL_JOBS:
                    raise ValueError(f"unknown job {str(job)[:30]!r}")
                # #2602: a direct model is taken while a usable config exists, without checking the proxy's list.
                is_direct = isinstance(mid, str) and mid.startswith("direct:")
                if is_direct:
                    known = infer.direct_config() is not None and infer.direct_name_ok(mid[len("direct:"):])
                else:
                    known = mid in {m["id"] for m in infer.available_models()}
                if not known:
                    raise ValueError(f"unknown model {str(mid)[:30]!r}")
                direct = None
                if self.remote is not None and is_direct:
                    # #2601: a remote device picks only a direct item the dropdowns offer now; this machine keeps
                    # #2602's rule above. The list is read outside poller.lock: it asks the proxy.
                    direct = infer.direct_listing()
                    with self.poller.lock:
                        offered = web.models._direct_offered(direct, self.poller.tracker.model_choice)
                    if mid not in {m["id"] for m in offered}:
                        self._send(403, {"error": LOCAL_ONLY_ERROR})
                        return
                with self.poller.lock:
                    self.poller.tracker.model_choice[job] = mid
                    self.poller.tracker.model_choice_at[job] = datetime.fromtimestamp(time.time(), tz=timezone.utc).isoformat()
                    if job == "brief":
                        self._brief_choice_changed()
                    store.state.save_tracker(self.poller.tracker)
                    choice = dict(self.poller.tracker.model_choice)
                if direct is None:
                    direct = infer.direct_listing()
                self._send(200, web.models._models_response(self.poller.tracker, choice, direct=direct))
                return
            elif path == "/api/roles":
                # #2440: written only through the lead skill's roles.py, with the hash the page read.
                code, payload = act.roles_edit.apply(body)
                self._send(code, payload)
                return
            elif path == "/api/rail-pin":
                # #1503: pinned leads go to the top of the 左栏 on every device; only the page's own origin may ask (below).
                self._send(200, self.poller.set_rail_pin(body.get("ws"), body.get("pinned")))
                return
            elif path == "/api/auto-notify":
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    raise ValueError("enabled 必须是 true 或 false")
                self._send(200, self.poller.set_auto_notify(enabled))
                return
            elif path == "/api/lead-inspect":
                self._send(200, self._handle_lead_inspect(body))
                return
            elif path == "/api/lead-monitor":
                self._send(200, self._handle_lead_monitor(body))
                return
            elif path == "/api/resources/check":
                self._send(200, self.resources.check())
                return
            elif path == "/api/usage/refresh":
                usage = getattr(self, "usage", None)
                started = usage.refresh() if usage is not None else False
                self._send(200, {"started": started, "usage": self._usage_snapshot()})
                return
            elif path == "/api/resources/viewing":
                # Owner has the list open: a background check waits (#702). Nothing else changes.
                self.resources.note_viewing()
                self._send(200, {"ok": True})
                return
            elif path == "/api/resources/clean/stop":
                self._send(200, self.resources.stop_clean())
                return
            elif path == "/api/resources/clean":
                ids = body.get("ids") if isinstance(body, dict) else None
                if not isinstance(ids, list) or not ids or len(ids) > 200 or not all(isinstance(i, str) for i in ids):
                    raise ValueError("ids must be a non-empty list of strings")
                # A page that names its check is refused when this process has a different one.
                # Callers that send only ids keep the one-argument clean, which older tests lock.
                if isinstance(body, dict) and ("check_id" in body or "checked_at" in body):
                    token = {"check_id": body.get("check_id"), "checked_at": body.get("checked_at")}
                    self._send(200, self.resources.clean(ids, token))
                else:
                    # Ids alone are not a confirmation. The one-argument clean stays, so the
                    # call shape older tests lock does not change; the flag is this thread only.
                    resources.note_http_ids_only(True)
                    try:
                        self._send(200, self.resources.clean(ids))
                    finally:
                        resources.note_http_ids_only(False)
                return
            elif path == "/api/push/subscribe":
                _validate_push_subscribe_body(body)
                device = self.remote if self.remote is not None else "本机"
                store.push_subs.add(body["subscription"], device, time.time())
            elif path == "/api/push/unsubscribe":
                _validate_push_unsubscribe_body(body)
                store.push_subs.remove(body["endpoint"])
            elif path == "/api/presence":
                _validate_presence_body(body)
                device = self.remote if self.remote is not None else "本机"
                common.presence.note(device, body["visible"], time.time())
            elif body.get("action") not in ("done", "delete", "undo"):
                raise ValueError(f"unknown action {body.get('action')!r}")
            elif not self.poller.correct(body.get("ws"), body.get("id"), body["action"]):
                raise ValueError("没有这个任务")
        except (
            pastes.PasteError,
            AnswerConflict,
            AnswerStale,
            AnswerNotFound,
            SendRefused,
            HeldGone,
            KeyError,
            ValueError,
            TerminalError,
            readonly.ReadOnlyRefused,
        ) as e:
            code, payload = web.errors.map_action_exception(e)
            self._send(code, payload)
            return
        except Exception as e:
            # #1924: an exception nobody listed above used to escape do_POST and drop the connection.
            # Log the type only (str(e) and the traceback can carry secrets), answer 500 via the shared map.
            LOG.warning("action %s failed: %s", path, type(e).__name__)
            code, payload = web.errors.map_action_exception(e)
            self._send(code, payload)
            return
        self._send(200, {"ok": True})

_exported = (TIDY_TIMEOUT_SECONDS, REPO, ASCII_NUMBER, EPOCH_SECONDS, board_since, SEND_PATHS, COMPOSE_PATHS, LOCAL_ONLY_PATHS, LOCAL_ONLY_ERROR, GZIP_MIN_BYTES, COMPRESSIBLE_MIMES, _file_etag, _matches_inm, LOG, Handler)
