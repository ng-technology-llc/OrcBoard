#!/usr/bin/env python3
"""逐字显示钩子：Claude Code 的 MessageDisplay 同步钩子（#2591 / #2589）。

MessageDisplay 是同步钩子：终端等钩子返回才显示这一批字，async 对它不起作用。
父进程只读完标准输入（最多 4 MiB，超出的丢掉不发）后立即 os.fork() 并 os._exit(0)，
且不 import json、http.client 与 orc.base.terminal。

子进程 os.setsid()，把 0、1、2 号描述符换成 /dev/null，经底座 terminal.current_ref() 读当前
窗格（读不到就结束，不连网络），解析 JSON 后只转发规定的 9 个键，
携带 Content-Type: application/json 与 X-Herdr-Pane（不带 Origin）POST 到 /api/hook/event；
看板地址在运行时读取（ORCBOARD_URL，没有就 http://127.0.0.1:${ORCBOARD_PORT:-7788}）；
整个请求 1 秒超时，任何出错都静默退出 0，绝不往标准输出或标准错误写字。只依赖标准库和仓库里的底座。
"""

import os
import sys

DEFAULT_PORT = "7788"
HOOK_PATH = "/api/hook/event"
REQUEST_TIMEOUT = 1.0
MAX_STDIN_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_BYTES = 4096

FORWARD_KEYS = (
    "hook_event_name",
    "session_id",
    "transcript_path",
    "turn_id",
    "message_id",
    "index",
    "final",
    "delta",
    "agent_id",
)


def _detach_stdio():
    """脱离终端会话，并把 0、1、2 号描述符换成 /dev/null。"""
    try:
        os.setsid()
    except OSError:
        pass
    fd = os.open(os.devnull, os.O_RDWR)
    try:
        for target in (0, 1, 2):
            os.dup2(fd, target)
    finally:
        if fd > 2:
            os.close(fd)


def _current_pane():
    """经底座读当前窗格。只在 fork 出的子进程里调用：导入底座太慢，不能放进父进程。"""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    if root not in sys.path:
        sys.path.insert(0, root)
    from orc.base import terminal

    return (terminal.current_ref() or "").strip()


def _board_base_url():
    url = os.environ.get("ORCBOARD_URL", "").strip()
    if url:
        return url.rstrip("/")
    port = os.environ.get("ORCBOARD_PORT", "").strip() or DEFAULT_PORT
    return f"http://127.0.0.1:{port}"


def _build_payload(event):
    payload = {}
    for key in FORWARD_KEYS:
        if key in event and event[key] is not None:
            payload[key] = event[key]
    return payload


def _post_event(base, pane, payload):
    import http.client
    import json
    import time
    import urllib.parse

    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    deadline = time.monotonic() + REQUEST_TIMEOUT
    conn = cls(parts.hostname, parts.port, timeout=REQUEST_TIMEOUT)
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        path = (parts.path.rstrip("/") + HOOK_PATH) or HOOK_PATH
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(len(data)),
            "X-Herdr-Pane": pane,
        }
        conn.request("POST", path, body=data, headers=headers)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if conn.sock is not None:
            conn.sock.settimeout(remaining)
        resp = conn.getresponse()
        remaining = deadline - time.monotonic()
        if remaining > 0:
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            resp.read(MAX_RESPONSE_BYTES)
    finally:
        conn.close()


def _deliver_in_child(raw_bytes):
    _detach_stdio()
    pane = _current_pane()
    if not pane:
        return
    import json

    raw = raw_bytes.decode("utf-8")
    if not raw.strip():
        return
    event = json.loads(raw)
    if not isinstance(event, dict):
        return
    event_name = event.get("hook_event_name")
    if not isinstance(event_name, str) or not event_name:
        return
    _post_event(_board_base_url(), pane, _build_payload(event))


def main():
    try:
        raw_bytes = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
        if not raw_bytes or len(raw_bytes) > MAX_STDIN_BYTES or not raw_bytes.strip():
            os._exit(0)
        try:
            pid = os.fork()
        except OSError:
            os._exit(0)
        if pid > 0:
            os._exit(0)
    except BaseException:
        os._exit(0)

    try:
        _deliver_in_child(raw_bytes)
    except BaseException:
        pass
    finally:
        os._exit(0)


if __name__ == "__main__":
    main()
