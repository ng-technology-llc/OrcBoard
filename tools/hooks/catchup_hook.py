#!/usr/bin/env python3
"""catch-up 提示钩子：Claude Code 的 UserPromptSubmit 钩子（#2193）。

从标准输入读 `prompt`、`transcript_path`、`cwd`。
Owner 隔 1 小时以上再说话、或这句在问进度时，往标准输出写一段附加上下文，
提示模型回答前先跑对应的 `catchup.py` 看全貌；
回复里不贴简报原文，直接答这句，有要 Owner 定或卡住要他出手的事一句带上。

不是 Owner 在说话（链接工作树里的会话、机器发来的话）、catch-up 技能还没投递、
或任何出错时退出 0、不输出。退出码恒为 0。只用标准库。
"""

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
try:
    from common import lead_paths
except ImportError:
    lead_paths = None

GAP_SECONDS = 3600
CHUNK_SIZE = 65536  # 64 KB：从会话记录尾部按块倒着读


def resolve_catchup_script() -> Path | None:
    """Resolve catchup.py from env, product checkout, or installed skill directories."""
    if lead_paths is not None:
        res = lead_paths.resolve_builtin_skill(
            lead_paths.SKILL_CATCHUP,
            Path("scripts") / "catchup.py",
            env_var=lead_paths.ENV_CATCHUP_PY,
            repo_dir=_REPO_ROOT,
        )
        return res.path
    env_override = os.environ.get("ORCBOARD_CATCHUP_PY", "").strip()
    if env_override:
        cand = Path(os.path.expanduser(env_override))
        return cand if cand.is_file() else None
    candidates = [
        _REPO_ROOT / "skills" / "catch-up" / "scripts" / "catchup.py",
        *(
            Path.home().joinpath(*parts) / "catch-up" / "scripts" / "catchup.py"
            for parts in ((".claude", "skills"), (".codex", "skills"), (".agents", "skills"))
        ),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None

# 机器发来的消息的开头，不算 Owner 说的话
SKIP_RE = re.compile(
    r"^(<|\[SYSTEM|Caveat|【|This session is being continued|TAKEOVER|你是 |Read and follow|Base directory|\[Request interrupted|\[Image|Skill /|领队：)"
)

# 出处：asks_ledger.py:11-17 的 NON_OWNER_PREFIXES
NON_OWNER_PREFIXES = (
    "TAKEOVER ",
    "RESUME：",
    "<task-notification>",
    "<bash-input>",
    "!",
)

# 问进度的说法
STATUS_RE = re.compile(
    r"在干啥|在干嘛|干啥呢|在干什么|现在在干|到哪了|到哪一步|进度|怎么样了|做完了吗|好了吗|完成了吗|现在呢|现在什么情况|什么情况|getting lost|catch up|what('?s| is) (the )?(status|progress)|what have you (been )?done",
    re.I,
)


def is_linked_worktree(cwd):
    """向上找最近的 .git：是文件而不是目录，说明 cwd 在链接工作树里（工人会话）。"""
    if not isinstance(cwd, str) or not cwd.strip():
        return False
    try:
        path = Path(cwd).resolve()
    except OSError:
        return False
    for directory in (path, *path.parents):
        dot_git = directory / ".git"
        try:
            if dot_git.is_file():
                return True
            if dot_git.is_dir():
                return False
        except OSError:
            return False
    return False


def is_machine_text(text):
    """判断是否机器发来的消息（跳过正则 + NON_OWNER_PREFIXES）。"""
    lstrip = text.lstrip()
    if not lstrip:
        return True
    return bool(SKIP_RE.search(lstrip)) or lstrip.startswith(NON_OWNER_PREFIXES)


def _text_of(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _has_tool_result(content):
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result"
        for block in content
    )


def _parse_timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _inspect_owner_line(raw_line):
    """若这一行是真正的 Owner 消息，返回 (True, timestamp_or_None)；否则返回 (False, None)。"""
    line = raw_line.strip()
    if not line:
        return False, None
    try:
        record = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return False, None
    if not isinstance(record, dict):
        return False, None
    if record.get("type") != "user":
        return False, None
    if record.get("isMeta") or record.get("isCompactSummary"):
        return False, None
    origin = record.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "task-notification":
        return False, None
    if record.get("promptSource") == "system":
        return False, None
    message = record.get("message")
    if not isinstance(message, dict):
        return False, None
    content = message.get("content")
    if _has_tool_result(content):
        return False, None
    text = _text_of(content)
    if is_machine_text(text):
        return False, None
    return True, _parse_timestamp(record.get("timestamp"))


def find_last_owner_timestamp(transcript_path):
    """从文件尾部按 64 KB 块倒着读，找到第一条不被排除的用户消息就停。"""
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            tail = b""
            while pos > 0:
                read_size = min(CHUNK_SIZE, pos)
                pos -= read_size
                fh.seek(pos)
                chunk = fh.read(read_size)
                data = chunk + tail
                lines = data.split(b"\n")
                tail = lines[0] if pos > 0 else b""
                start_idx = 1 if pos > 0 else 0
                for raw_line in reversed(lines[start_idx:]):
                    found, ts = _inspect_owner_line(raw_line)
                    if found:
                        return ts
            if tail:
                found, ts = _inspect_owner_line(tail)
                if found:
                    return ts
    except OSError:
        return None
    return None


def _format_hours(seconds):
    hours = seconds / 3600.0
    text = f"{hours:.1f}"
    if text.endswith(".0"):
        return text[:-2]
    return text


def run():
    raw = sys.stdin.buffer.read().decode("utf-8")
    if not raw.strip():
        return
    event = json.loads(raw)
    if not isinstance(event, dict):
        return
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return
    if is_linked_worktree(event.get("cwd")):
        return
    if is_machine_text(prompt):
        return
    script = resolve_catchup_script()
    if script is None:
        return

    asking_status = bool(STATUS_RE.search(prompt))
    gap_seconds = None
    last_ts = find_last_owner_timestamp(event.get("transcript_path"))
    if last_ts is not None:
        gap_seconds = (datetime.now(timezone.utc) - last_ts).total_seconds()

    long_away = gap_seconds is not None and gap_seconds >= GAP_SECONDS
    if not asking_status and not long_away:
        return

    if long_away:
        hours = _format_hours(gap_seconds)
        prefix = f"Owner 隔了 {hours} 小时回来且在问进度" if asking_status else f"Owner 隔了 {hours} 小时回来"
    else:
        prefix = "Owner 在问进度"
    sys.stdout.write(
        f"{prefix}：回答前先跑 `python3 {script}` 看全貌；回复里不贴简报原文，直接答这句，有要他定或卡住要他出手的事一句带上\n"
    )
    sys.stdout.flush()


def main():
    try:
        run()
    except BaseException:  # noqa: BLE001 - 任何意外都退出 0、不输出，绝不挡住 Owner 的话
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
