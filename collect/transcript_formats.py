"""Transcript format parsers and message dataclasses for various agent harnesses."""

from __future__ import annotations

import re
from dataclasses import dataclass

USER_LIMIT = 1500
AGENT_LIMIT = 600
REPLY_LIMIT = 8000  # the last reply is kept longer, for reading on the page
CHAT_BUFFER = 40
SPAWN = re.compile(
    r"(?:herdr agent start |started:\s+name=|hc run\b[^\n]*?[ \t]--name(?:=|[ \t]+))([a-z][a-z0-9_-]{0,31})\b(?![a-z0-9_-])"
)
USER_QUERY = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)
HC_BLOCK = re.compile(r"<(hc(?:[-_][a-z0-9_-]+)?)(?:\s[^>]*)?>.*?</\1\s*>", re.S | re.I)
HC_TAG = re.compile(r"</?hc(?:[-_][a-z0-9_-]+)?(?:\s[^>]*)?>", re.I)
PASTED = re.compile(r"</?pasted_content[^>]*>")
PANE_PROMPT = re.compile(r"^\s*[❯>][ \t]*")
AGY_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
AGY_EXIT = re.compile(r"Command exited with code (\d+)")
CLAUDE_WRITE_TOOLS = {"Edit", "Write", "NotebookEdit"}
AGY_WRITE_TOOLS = {"edit_file", "multi_replace_file_content", "replace_file_content", "write_file", "write_to_file"}
# Which of a Claude tool's inputs names its object on the page (#444, see _claude_what).
ACTIVITY_FILE_TOOLS = {"Read", "Edit", "Write", "NotebookEdit"}
ACTIVITY_DESCRIBED_TOOLS = {"Agent", "Monitor"}


@dataclass
class Message:
    role: str
    text: str
    at: str | None = None
    images: int = 0


@dataclass
class Command:
    """One shell command an agent ran. Claude reports the call and its result on
    separate lines, so either half may arrive alone and is joined by id."""
    id: str
    cmd: str = None
    failed: bool = None
    error: str = ""
    wrote: bool = False


def _first_line(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line and not line.lower().startswith(("exit code", "chunk id", "wall time")):
            return line[:120]
    return ""


def _result_text(content):
    return content if isinstance(content, str) else "\n".join(_texts(content))


def _texts(content):
    """Text parts of a message content that may be a string or a list of blocks."""
    if isinstance(content, str):
        return [content]
    out = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text") and block.get("text"):
            out.append(block["text"])
    return out


def _clip(text, limit):
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _strip_hc_tags(text):
    """Strip injected <hc ...> blocks/tags and report whether any matched."""
    raw = text or ""
    cleaned = HC_BLOCK.sub("", raw)
    cleaned = HC_TAG.sub("", cleaned)
    if cleaned != raw:
        return cleaned.strip(), True
    return raw, False


def _query_only(text):
    """Grok and Cursor wrap the real request in <user_query>; everything else is injected context."""
    cleaned, had_hc = _strip_hc_tags(text)
    m = USER_QUERY.search(cleaned)
    if m:
        inner, _ = _strip_hc_tags(m[1])
        return inner if inner.strip() else ("" if had_hc else None)
    if had_hc and not cleaned.strip():
        return ""
    return None if cleaned.lstrip().startswith("<") else cleaned


def _codex_owner(d):
    """Codex marks the origin of each user text; injected context is not Owner input."""
    content = (d.get("internal_chat_message_metadata_passthrough") or {}).get(
        "content_item_metadata"
    )
    if not isinstance(content, list) or not content:
        return None
    provenance = {
        str((item.get("provenance") or {}).get("type") or "").lower()
        for item in content
        if isinstance(item, dict)
    }
    return bool(provenance) and provenance <= {"user"}


# --- per-harness line parsers: one JSON line in, zero or more Messages out ---

def _claude_text_and_images(content):
    """Extract cleaned text and image count from a Claude string or content-block list."""
    images = 0
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(_texts(content))
        images = sum(
            1 for block in content
            if isinstance(block, dict) and block.get("type") == "image"
        )
    else:
        text = ""
    return PASTED.sub("", text), images


def _claude(d):
    content = (d.get("message") or {}).get("content")
    if d.get("type") == "attachment":
        # 领队工作中途收到的话：Claude 不记成 user 记录，而记成 queued_command 附件（#1426）。
        # 同一句话的 queue-operation（enqueue、remove）不读，免得一句话记两次。
        attachment = d.get("attachment") or {}
        if (
            attachment.get("type") == "queued_command"
            and attachment.get("commandMode") == "prompt"
        ):
            origin_kind = (attachment.get("origin") or {}).get("kind")
            text, images = _claude_text_and_images(attachment.get("prompt"))
            text, had_hc = _strip_hc_tags(text)
            if not text.startswith(("<command-", "<local-command")):
                if origin_kind == "human":
                    if text.strip() or images:
                        yield Message("user", text, images=images)
                    elif had_hc:
                        yield Message("event", "")
                elif (had_hc or text.strip()) and ((origin_kind and origin_kind != "human") or had_hc or text.lstrip().startswith("<")):
                    yield Message("event", "")
    if d.get("type") == "user" and isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                failed = bool(block.get("is_error"))
                yield Command(block.get("tool_use_id"), failed=failed,
                              error=_first_line(_result_text(block.get("content"))) if failed else "")
    if d.get("type") == "user" and not d.get("isMeta"):
        text, images = _claude_text_and_images(content)
        text, had_hc = _strip_hc_tags(text)
        origin_kind = (d.get("origin") or {}).get("kind")
        if not text.startswith(("<command-", "<local-command")):
            if origin_kind == "human":
                if text or images:
                    yield Message("user", text, images=images)
                elif had_hc:
                    yield Message("event", "")
            elif (had_hc or text.strip()) and ((origin_kind and origin_kind != "human") or had_hc or text.lstrip().startswith("<")):
                # Task notifications, <hc> injections, and non-human events start
                # a new reply round without becoming something the user said.
                yield Message("event", "")
    elif d.get("type") == "assistant":
        for t in _texts(d.get("message", {}).get("content")):
            yield Message("agent", t)
        for block in d.get("message", {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                if block.get("name") == "Bash":
                    yield Command(block.get("id"), cmd=(block.get("input") or {}).get("command"))
                elif block.get("name") in CLAUDE_WRITE_TOOLS:
                    yield Command(block.get("id"), wrote=True)


def _codex(d):
    p = d.get("payload") or {}
    item = p.get("item") if d.get("type") == "event_msg" and p.get("type") == "item_completed" else None
    if isinstance(item, dict) and item.get("type") == "CommandExecution":
        argv = item.get("command") or []
        cmd = argv[-1] if isinstance(argv, list) and argv else str(argv)
        failed = item.get("status") == "failed" or (item.get("exit_code") not in (0, None))
        yield Command(item.get("id"), cmd=cmd, failed=failed,
                      error=_first_line(item.get("aggregated_output")) if failed else "")
    if isinstance(item, dict) and item.get("type") in ("FileChange", "fileChange") \
            and item.get("status") in (None, "completed"):
        yield Command(None, wrote=True)
    if d.get("type") == "event_msg" and p.get("type") == "patch_apply_end" and p.get("success") is not False:
        yield Command(None, wrote=True)
    if isinstance(item, dict):
        role = {"UserMessage": "user", "AgentMessage": "agent"}.get(item.get("type"))
        if role:
            origin_kind = (d.get("origin") or {}).get("kind")
            for t in _texts(item.get("content")):
                if role == "user":
                    owner = _codex_owner(d)
                    if origin_kind and origin_kind != "human":
                        yield Message("event", "")
                        continue
                    t, had_hc = _strip_hc_tags(t)
                    if owner is False:
                        if had_hc:
                            yield Message("event", "")
                        continue
                    if not t.strip():
                        if had_hc:
                            yield Message("event", "")
                        continue
                yield Message(role, t)


def _grok(d):
    origin_kind = (d.get("origin") or {}).get("kind")
    if d.get("type") == "user":
        if origin_kind and origin_kind != "human":
            yield Message("event", "")
            return
        for t in _texts(d.get("content")):
            q = _query_only(t)
            if q == "":
                yield Message("event", "")
            elif q:
                yield Message("user", q)
    elif d.get("type") == "assistant":
        for t in _texts(d.get("content")):
            yield Message("agent", t)


def _cursor(d):
    role = d.get("role")
    origin_kind = (d.get("origin") or {}).get("kind")
    for t in _texts((d.get("message") or {}).get("content")):
        if role == "user":
            if origin_kind and origin_kind != "human":
                yield Message("event", "")
                continue
            q = _query_only(t)
            if q == "":
                yield Message("event", "")
            elif q:
                yield Message("user", q)
        elif role == "assistant":
            yield Message("agent", t)


def _agy(d):
    kind = d.get("type")
    if kind == "USER_INPUT" and d.get("source") == "USER_EXPLICIT":
        m = AGY_REQUEST.search(d.get("content") or "")
        if m:
            cleaned, had_hc = _strip_hc_tags(m[1])
            if had_hc and not cleaned.strip():
                yield Message("event", "")
            else:
                yield Message("user", cleaned)
    elif kind == "PLANNER_RESPONSE":
        if d.get("content"):
            yield Message("agent", d["content"])
        for call in d.get("tool_calls") or []:
            if isinstance(call, dict):
                if call.get("name") == "run_command":
                    # Antigravity's command results don't name their call; steps run in order, so pair with the last one.
                    yield Command("agy", cmd=(call.get("args") or {}).get("CommandLine"))
                elif call.get("name") in AGY_WRITE_TOOLS:
                    yield Command(None, wrote=True)
    elif kind == "GENERIC":
        m = AGY_EXIT.search(d.get("content") or "")
        if m:
            failed = m[1] != "0"
            output = (d["content"].split("Command output:", 1) + [""])[1]
            yield Command("agy", failed=failed, error=_first_line(output) if failed else "")


PARSERS = {"claude": _claude, "codex": _codex, "grok": _grok, "cursor": _cursor, "agy": _agy}
