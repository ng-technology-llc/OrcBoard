#!/usr/bin/env python3
"""答题钩子：Claude Code 的 PermissionRequest 钩子（matcher `AskUserQuestion`）的客户端。

原生提问卡照常出现在终端；这个脚本同时向看板登记这次提问，每秒心跳一次并取答案。
看板给了答案就按 allow + updatedInput 交回，给了 decline 就按 deny 交回；
其余一切情况（出错、看板不在、不是领队窗格、终端先答……）都是「退出 0、不输出」，
把提问还给终端。接口约定见 docs/contract/hook-ask.md。

只依赖标准库和仓库里的底座。底线：除了看板明确给的答案或 decline，任何路径都不往 stdout 写一个字。
"""

import http.client
import json
import os
import signal
import sys
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

ASK_TOOL = "AskUserQuestion"
DEFAULT_PORT = "7788"
MAX_WAIT_SECONDS = 86000  # 设置里 timeout 是 86400，脚本先自己收尾
HEARTBEAT_SECONDS = 1.0
RETRY_SECONDS = 2.0
REQUEST_TIMEOUT = 3.0
CLOSE_ATTEMPTS = 5
CANCEL_CLOSE_ATTEMPTS = 2  # Claude Code may not wait long after it cancelled the hook
CANCEL_SIGNALS = ("SIGTERM", "SIGINT", "SIGHUP")
MAX_RESPONSE_BYTES = 1 << 20


def current_pane():
    """经底座读当前窗格。脚本按路径启动（可带 -I），仓库根目录要自己放进 sys.path。"""
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from orc.base import terminal

    return (terminal.current_ref() or "").strip()


class Stop(Exception):
    """正常收尾：退出 0、不输出。"""


class Cancelled(BaseException):
    """Claude Code cancelled the hook (the lead pressed Esc): a signal arrived while the hook was waiting (#1465)."""


class Retry(Exception):
    """这一次没连上看板（连不上、超时、非 200、回应读不懂）：登记之后要重试。"""


def board_base_url():
    url = os.environ.get("ORCBOARD_URL", "").strip()
    if url:
        return url.rstrip("/")
    port = os.environ.get("ORCBOARD_PORT", "").strip() or DEFAULT_PORT
    return f"http://127.0.0.1:{port}"


def post_json(base, path, body):
    """POST 一份 JSON，回 (状态码, 解析后的对象)。传输层的问题一律抛 Retry。"""
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Stop()
    cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = cls(parts.hostname, parts.port, timeout=REQUEST_TIMEOUT)
    try:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        conn.request(
            "POST",
            (parts.path.rstrip("/") + path) or path,
            body=data,
            headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
        )
        resp = conn.getresponse()
        raw = resp.read(MAX_RESPONSE_BYTES)
        status = resp.status
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise Retry(str(exc)) from exc
    finally:
        conn.close()
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except ValueError:
        parsed = None
    return status, parsed


def clean_answers(answers, questions):
    """答案的键只认 stdin 里 questions[].question 的原文；值一律字符串。"""
    if not isinstance(answers, dict):
        return {}
    known = [q.get("question") for q in questions if isinstance(q, dict) and isinstance(q.get("question"), str)]
    cleaned = {}
    for key in known:
        if key not in answers:
            continue
        value = answers[key]
        if isinstance(value, str):
            text = value
        elif isinstance(value, (list, tuple)):
            text = ", ".join(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for v in value)
        elif isinstance(value, (dict, bool)) or value is None:
            text = json.dumps(value, ensure_ascii=False)
        else:
            text = str(value)
        cleaned[key] = text
    return cleaned


_answer_out = False  # set once the board's answer is being written: a signal after that must not report a cancel


_cancel_requested = False  # 信号处理函数只置它，主循环在安全的地方检查（#1742）


def _on_cancel_signal(signum, frame):
    # 只置标志、不抛异常：异常可能落在 http.client 的析构（close）里，会被 Python 吞掉，取消就丢了。
    global _cancel_requested
    _cancel_requested = True


def _raise_if_cancelled():
    if _cancel_requested and not _answer_out:
        raise Cancelled()


def _ignore_signals():
    for name in CANCEL_SIGNALS:
        signal.signal(getattr(signal, name), signal.SIG_IGN)


def emit(decision):
    global _answer_out
    _raise_if_cancelled()  # 取消已到就不写答案
    _answer_out = True
    out = {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}
    sys.stdout.write(json.dumps(out, ensure_ascii=True))
    sys.stdout.flush()


class TranscriptWatcher:
    """盯会话记录：看到这次提问的 tool_use 和对应的 tool_result，就说明提问结束了。

    起点是钩子启动时文件的大小，之前的内容（包括同样题目的旧提问）一律不看。
    """

    def __init__(self, path, questions):
        self.path = path
        self.questions = questions
        self.offset = self._size() or 0
        self.pending = b""
        self.tool_ids = set()

    def _size(self):
        if not self.path:
            return None
        try:
            return os.stat(self.path).st_size
        except OSError:
            return None

    def poll(self):
        """有结果时回 {"answers": ...}（可能为空 dict），没有就回 None。"""
        size = self._size()
        if size is None or size == self.offset:
            return None
        if size < self.offset:  # 文件被改写过：从现在起重新看
            self.offset = size
            self.pending = b""
            return None
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                chunk = f.read(size - self.offset)
        except OSError:
            return None
        self.offset += len(chunk)
        data = self.pending + chunk
        lines = data.split(b"\n")
        self.pending = lines.pop()  # 最后一段可能还没写完
        for line in lines:
            found = self._scan(line)
            if found is not None:
                return found
        return None

    def _scan(self, line):
        line = line.strip()
        if not line:
            return None
        try:
            record = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return None
        if not isinstance(record, dict):
            return None
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return None
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == ASK_TOOL:
                tool_input = block.get("input")
                if isinstance(tool_input, dict) and tool_input.get("questions") == self.questions:
                    if isinstance(block.get("id"), str):
                        self.tool_ids.add(block["id"])
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in self.tool_ids:
                result = record.get("toolUseResult")
                answers = result.get("answers") if isinstance(result, dict) else None
                return {"answers": answers if isinstance(answers, dict) and answers else None}
        return None


def report_close(base, ask_id, by, answers=None, attempts=1):
    body = {"id": ask_id, "by": by}
    if answers:
        body["answers"] = answers
    for attempt in range(attempts):
        try:
            post_json(base, "/api/hook/ask-close", body)
            return
        except Retry:
            if attempt + 1 < attempts:
                time.sleep(RETRY_SECONDS)


def run():
    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except ValueError:
        return
    if not isinstance(event, dict) or event.get("tool_name") != ASK_TOOL:
        return
    pane = current_pane()
    if not pane:
        return
    tool_input = event.get("tool_input")
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list):
        return

    base = board_base_url()
    ask_id = uuid.uuid4().hex
    transcript_path = event.get("transcript_path")
    registration = {
        "id": ask_id,
        "pane": pane,
        "session_id": event.get("session_id"),
        "cwd": event.get("cwd"),
        "transcript_path": transcript_path,
        "questions": questions,
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    watcher = TranscriptWatcher(transcript_path if isinstance(transcript_path, str) else "", questions)
    parent = os.getppid()
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    for name in CANCEL_SIGNALS:
        signal.signal(getattr(signal, name), _on_cancel_signal)
    try:
        wait_loop(base, ask_id, registration, questions, parent, deadline, watcher)
    except Cancelled:
        # The lead pressed Esc: tell the board at once, so the card goes and a later answer is refused (#1465).
        _ignore_signals()
        report_close(base, ask_id, "cancelled", attempts=CANCEL_CLOSE_ATTEMPTS)


def wait_loop(base, ask_id, registration, questions, parent, deadline, watcher):
    registered = False
    while True:
        _raise_if_cancelled()
        if os.getppid() != parent:
            report_close(base, ask_id, "gone")
            return
        if time.monotonic() >= deadline:
            report_close(base, ask_id, "gone")
            return

        delay = HEARTBEAT_SECONDS
        try:
            status, reply = post_json(base, "/api/hook/ask", registration)
            if status == 403:
                return  # 只读实例：这个看板不收提问
            if status != 200 or not isinstance(reply, dict):
                raise Retry(f"status {status}")
            if reply.get("track") is not True:
                return
            registered = True
            answers = clean_answers(reply.get("answers"), questions)
            if answers:
                emit({"behavior": "allow", "updatedInput": {"questions": questions, "answers": answers}})
                return
            decline = reply.get("decline")
            if isinstance(decline, str) and decline:
                emit({"behavior": "deny", "message": decline})
                return
        except Retry:
            if not registered:
                return  # 首次登记就连不上：不拖，立刻还给终端
            delay = RETRY_SECONDS

        closed = watcher.poll()
        if closed is not None:
            report_close(base, ask_id, "terminal", closed["answers"], attempts=CLOSE_ATTEMPTS)
            return
        time.sleep(delay)


def main():
    try:
        run()
    except Stop:
        pass
    except BaseException:  # noqa: BLE001 - 任何意外都退回终端：退出 0、不输出
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
