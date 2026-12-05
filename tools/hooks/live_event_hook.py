#!/usr/bin/env python3
"""实时推送钩子：把 Claude Code 领队钩子事件异步推给看板（#2225）。

作为 Claude Code 的 async command 钩子运行（UserPromptSubmit、PreToolUse、PostToolUse、
PostToolUseFailure、Stop、StopFailure）。从标准输入读事件，只转发规定字段，带上
X-Herdr-Pane 与 X-Hook-Sent-At 发往 POST /api/hook/event。

底线：请求 0.5 秒超时；绝不往标准输出或标准错误写任何内容（async 钩子输出会被塞回会话）；
底座读不到当前窗格时不发请求；任何出错都静默退出 0。只依赖标准库和仓库里的底座。
"""

import http.client
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

START_TIME = time.time()

DEFAULT_PORT = "7788"
HOOK_PATH = "/api/hook/event"
REQUEST_TIMEOUT = 0.5
TOOL_INPUT_STR_LIMIT = 2000
MAX_RESPONSE_BYTES = 4096

TOP_KEYS = (
    "hook_event_name",
    "session_id",
    "transcript_path",
    "cwd",
    "tool_name",
    "tool_use_id",
    "agent_id",
)
TOOL_INPUT_KEYS = (
    "command",
    "description",
    "file_path",
    "notebook_path",
    "url",
    "query",
)


def current_pane():
    """经底座读当前窗格。脚本按路径启动（可带 -I），仓库根目录要自己放进 sys.path。"""
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from orc.base import terminal

    return (terminal.current_ref() or "").strip()


def board_base_url():
    url = os.environ.get("ORCBOARD_URL", "").strip()
    if url:
        return url.rstrip("/")
    port = os.environ.get("ORCBOARD_PORT", "").strip() or DEFAULT_PORT
    return f"http://127.0.0.1:{port}"


def build_payload(event):
    payload = {}
    for key in TOP_KEYS:
        if key in event and event[key] is not None:
            payload[key] = event[key]
    raw_input = event.get("tool_input")
    if isinstance(raw_input, dict):
        kept = {}
        for key in TOOL_INPUT_KEYS:
            if key not in raw_input:
                continue
            val = raw_input[key]
            if isinstance(val, str):
                val = val[:TOOL_INPUT_STR_LIMIT]
            kept[key] = val
        if kept:
            payload["tool_input"] = kept
    return payload


def post_event(base, pane, sent_at, payload):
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
            "X-Hook-Sent-At": repr(sent_at),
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


def run(sent_at=None):
    if sent_at is None:
        sent_at = time.time()
    pane = current_pane()
    if not pane:
        return
    raw = sys.stdin.buffer.read().decode("utf-8")
    if not raw.strip():
        return
    event = json.loads(raw)
    if not isinstance(event, dict):
        return
    event_name = event.get("hook_event_name")
    if not isinstance(event_name, str) or not event_name:
        return
    payload = build_payload(event)
    post_event(board_base_url(), pane, sent_at, payload)


def main():
    try:
        run(sent_at=START_TIME)
    except BaseException:  # noqa: BLE001 - async 钩子任何意外都退出 0、不出声
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
