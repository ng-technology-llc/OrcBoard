"""Reply summarizer for orcboard (issue #92).

Generates concise 2-4 sentence Chinese summaries for any agent's latest reply or screen.
"""

import hashlib
import json
import queue
import re
import sys
import threading
import time
from datetime import datetime

import common.beats as beats
from orc.base import terminal
from orc.base.terminal import TerminalError
import infer
import perf
from common.models import model_display_name
from infer import (
    RE_AKIA,
    RE_BEARER,
    RE_EMAIL,
    RE_GHO,
    RE_GHP,
    RE_HEX32,
    RE_SK,
    RE_XOX,
    redact,
)

# ── Denoising regexes ──
_ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CHROME_LINE = re.compile(r"^[\s─━│┃▄▀█░▔▁•·…⠀-⣿═─_-]*$")
_BLOCK_CHAR_LINE = re.compile(r"[▄▀█▐▛▜▝▘▙▟░▒▓\u2800-\u28ff]")
_TIMING_LINE = re.compile(
    r"^[\s]*[✻✢✳✶·•▸⏺*○◐◑◒◓◔◕-]?\s*[^\W\d_]+(?:…)?\s+for\s+(?:\d+(?:\.\d+)?[smhd]\s*)+(?:·\s*done\b.*|,\s*\d+\s*tokens|\(.*?\))?\s*$",
    re.IGNORECASE,
)
_SPINNER_LINE = re.compile(
    r"^[\s]*[✻✢✳✶·•▸⏺*○◐◑◒◓◔◕-]\s*[^\W\d_]+(?:…)?\s*\(\s*(?:(?:(?:\d+(?:\.\d+)?[smhd]\s*)+[·,]\s*[↓↑]?\s*[\d.]+[km]?\s*tokens)|(?:[↓↑]?\s*[\d.]+[km]?\s*tokens\s*[·,]\s*(?:\d+(?:\.\d+)?[smhd]\s*)+))(?:\s*[·,]\s*[^·,()]+)*\s*\)\s*$",
    re.IGNORECASE,
)
_MODE_SHORTCUT_LINE = re.compile(
    r"(auto mode|shift\+tab|esc to cancel|ctrl\+[a-z]|for shortcuts|for agents|f\d to view|\? for help|to interrupt|add a follow-up|ask codex to do anything|run everything|accept-edits|└ Tip:)",
    re.IGNORECASE,
)
_STATUS_BAR = re.compile(
    r"(Gemini|Opus|Sonnet|Haiku|DeepSeek|Grok|GPT|Claude).*?[│|].*?(modified|clean|wt|branch|high|medium|low|worktree)",
    re.IGNORECASE,
)
_WORKSPACE_BANNER_PATH = re.compile(r"^~[/\w.-]+(?:\.claude/worktrees/[/\w.-]+)?$")


def denoise(screen: str) -> str:
    """Remove ascii/block logos, quota bars, shortcuts, mode prompts, status bars, spinners, and timings."""
    if not screen:
        return ""
    screen = _ANSI_ESCAPE.sub("", screen)
    lines = [line.rstrip() for line in screen.splitlines()]
    kept = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if _CHROME_LINE.match(s):
            continue
        # 1. 含有方块字符、半块字符或 Braille 字符的行（logo 横幅、额度条、spinner 等）
        if _BLOCK_CHAR_LINE.search(s):
            continue
        # 2. 计时行与 spinner 行（整行结构匹配，不误删正文）
        if _TIMING_LINE.match(s) or _SPINNER_LINE.match(s):
            continue
        # 3. 模式提示、快捷键、Tip 行
        if _MODE_SHORTCUT_LINE.search(s) and ("Ran " not in s and "Explored " not in s and "Edited " not in s and "Scheduled " not in s and "Checked " not in s):
            continue
        # 4. 状态栏
        if _STATUS_BAR.search(s):
            continue
        # 5. 单独的提示符或横幅剩余的路径行
        if s in (">", "❯", "›", "→"):
            continue
        if _WORKSPACE_BANNER_PATH.match(s):
            continue

        cleaned_line = re.sub(r"\s*\(ctrl\+[a-z] to expand\)", "", line, flags=re.IGNORECASE)
        kept.append(cleaned_line)
    return "\n".join(kept)


def format_brief_summary(report: dict) -> str:
    """Format a lead report's headline and key points into a summary."""
    if not isinstance(report, dict):
        return ""
    headline = (report.get("headline") or "").strip()
    points = []
    if headline:
        points.append(headline.rstrip("。；;"))

    for item in report.get("done") or []:
        if isinstance(item, str) and item.strip():
            points.append(item.strip().rstrip("。；;"))

    next_step = report.get("next")
    next_steps = next_step if isinstance(next_step, list) else [next_step]
    for item in next_steps:
        if isinstance(item, str) and item.strip():
            points.append(item.strip().rstrip("。；;"))

    for ask in report.get("asks") or []:
        q = ask.get("question") if isinstance(ask, dict) else str(ask)
        if isinstance(q, str) and q.strip():
            points.append(q.strip().rstrip("。；;"))

    if not points:
        return headline
    summary = "。".join(points) + "。"
    return infer.format_cjk_spacing(summary)


REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "2 到 4 句书面中文概括，总字数严格控制在 80 到 100 字，绝对不得超过 120 字",
        }
    },
    "required": ["summary"],
}

REPLY_SYSTEM = f"""你是一个研发看板助手。请根据给定 agent 的最新回复或屏幕内容，生成一段书面中文概括。

规则：
1. 2 到 3 句，总字数严格控制在 80 到 100 字，绝对不得超过 120 字（包含标点总字数必须 ≤120 字，超长会被系统作为错误拒绝）。
2. 只写原文里有的事：正在做什么、已完成什么、遇到的错误或阻碍（比如额度用完、测试失败）、在等谁或等什么。
3. 忽略 Ran / Explored / Edited / Scheduled 这类工具调用行；没有实质进展时，只写当前状态。
4. 不复述命令、路径和日志行。
5. 专有名词保持原样：agent、lead、PR、CI、issue 编号、GitHub、agy 等保持原样，不用比喻。
6. 书面陈述句，严禁使用口语词。

{infer.STYLE_GUIDELINES}"""


class ReplySummarizer(threading.Thread):
    """Independent background generator for agent reply summaries."""

    def __init__(self, poller, count_call_fn=None, save_tracker_fn=None):
        super().__init__(name="reply-summary", daemon=True)
        self.poller = poller
        self.count_call_fn = count_call_fn
        self.save_tracker_fn = save_tracker_fn
        self.queue = queue.Queue()
        self.pending_panes = set()
        self.generating_pane = None
        self.lock = threading.Lock()
        self._stop_event = threading.Event()

    def request(self, pane):
        with self.lock:
            if pane in self.pending_panes:
                return
            self.pending_panes.add(pane)
            self.queue.put(pane)

    def is_pending(self, pane):
        with self.lock:
            return pane in self.pending_panes

    def stop(self):
        self._stop_event.set()
        self.queue.put(None)

    def run(self):
        while not self._stop_event.is_set():
            try:
                pane = self.queue.get(timeout=1.0)
            except queue.Empty:
                beats.begin("reply-summary")
                beats.end("reply-summary")
                continue
            if pane is None:
                break

            with perf.round("reply-summary"):
                with self.lock:
                    self.generating_pane = pane
                try:
                    self._generate_for_pane(pane)
                except Exception:
                    pass
                finally:
                    with self.lock:
                        self.pending_panes.discard(pane)
                        self.generating_pane = None
                    self.queue.task_done()

    def _generate_for_pane(self, pane):
        source = None
        raw_text = None
        now = time.time()
        try:
            # 1. Inspect source & text
            reply = self.poller.last_reply(pane)
            if reply and reply.strip():
                source = "reply"
                raw_text = reply.strip()
            else:
                screen = ""
                try:
                    # 只读 visible、不带 --lines，理由见 web/handler.py 的 /api/peek（#1397）
                    screen = terminal.read(pane, source="visible")
                except TerminalError:
                    screen = ""
                cleaned = denoise(screen)
                if cleaned.strip():
                    source = "screen"
                    raw_text = cleaned.strip()

            if not source or not raw_text:
                return

            # 2. Prepare model choice and input
            with self.poller.lock:
                choice = dict(getattr(self.poller.tracker, "model_choice", {}))
                brief_choice = choice.get("brief", "claude:haiku")
                model_id = choice.get("replies", brief_choice)
                fallback_model = choice.get("fallback")

            sanitized_input = redact(raw_text)
            # 保留末尾 4000 字
            prompt = json.dumps({"text": sanitized_input[-4000:]}, ensure_ascii=False)

            # 3. Call model without holding poller.lock
            start_t = time.time()
            call_kwargs = {"system": REPLY_SYSTEM, "schema": REPLY_SCHEMA}
            if fallback_model:
                call_kwargs["fallback_model"] = fallback_model
            out, meta = infer.call_with_fallback(model_id, prompt, **call_kwargs)
            duration = time.time() - start_t
            if isinstance(meta, dict) and "seconds" not in meta:
                meta["seconds"] = duration

            if isinstance(out, dict):
                raw_summary = out.get("summary") or ""
            else:
                raw_summary = str(out or "")

            summary = infer.format_cjk_spacing(raw_summary.strip())
            summary = redact(summary)

            if len(summary) > 120:
                raise ValueError("概括超长")

            content_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
            now = time.time()

            cached_models = getattr(self.poller, "cached_models", None)
            if not isinstance(cached_models, list):
                cached_models = None
            fallback = meta.get("fallback") if isinstance(meta, dict) else None
            actual_model = (fallback or {}).get("to") or model_id
            display_name = model_display_name(actual_model, available=cached_models)

            # 4. Write back cache with poller.lock (LRU update by popping first)
            with self.poller.lock:
                tracker = self.poller.tracker
                if not hasattr(tracker, "reply_summaries") or tracker.reply_summaries is None:
                    tracker.reply_summaries = {}

                entry = {
                    "hash": content_hash,
                    "summary": summary,
                    "made_at": now,
                    "model": actual_model,
                    "model_name": display_name,
                    "source": source,
                    "error": None,
                    "attempt_at": now,
                }
                tracker.reply_summaries.pop(pane, None)
                tracker.reply_summaries[pane] = entry
                if len(tracker.reply_summaries) > 200:
                    oldest = next(iter(tracker.reply_summaries))
                    tracker.reply_summaries.pop(oldest, None)

                if self.count_call_fn:
                    self.count_call_fn(
                        tracker, meta, model_id, time.strftime("%Y-%m-%d"),
                        seconds=duration, job="replies",
                    )
                if self.save_tracker_fn:
                    self.save_tracker_fn(tracker)

        except Exception as e:
            now = time.time()
            err_msg = redact(str(e))
            print(f"[ReplySummarizer] pane={pane} generation failed: {err_msg}", file=sys.stderr, flush=True)
            with self.poller.lock:
                tracker = self.poller.tracker
                if not hasattr(tracker, "reply_summaries") or tracker.reply_summaries is None:
                    tracker.reply_summaries = {}
                existing = tracker.reply_summaries.get(pane)
                if existing:
                    existing["error"] = err_msg
                    existing["attempt_at"] = now
                else:
                    tracker.reply_summaries.pop(pane, None)
                    tracker.reply_summaries[pane] = {
                        "hash": None,
                        "summary": None,
                        "made_at": None,
                        "model": None,
                        "model_name": None,
                        "source": source,
                        "error": err_msg,
                        "attempt_at": now,
                    }
                if self.save_tracker_fn:
                    self.save_tracker_fn(tracker)


def get_reply_summary(poller, pane: str) -> dict:
    """Main query entry point for GET /api/reply-summary."""
    now = time.time()

    # 1. Lead with existing brief
    with poller.lock:
        lead_reports = dict(getattr(poller.tracker, "lead_reports", {}))
        cached_models = poller.cached_models

    for ws, entry in lead_reports.items():
        if isinstance(entry, dict) and entry.get("pane") == pane and entry.get("report"):
            report = entry["report"]
            model_id = entry.get("model_id")
            display_name = model_display_name(model_id, available=cached_models)
            made_at = entry.get("made_at")
            if isinstance(made_at, str):
                try:
                    made_at = datetime.fromisoformat(made_at).timestamp()
                except Exception:
                    made_at = now
            elif not isinstance(made_at, (int, float)):
                made_at = now

            return {
                "pane": pane,
                "state": "ready",
                "summary": format_brief_summary(report),
                "made_at": float(made_at),
                "model": model_id,
                "model_name": display_name,
                "source": "brief",
                "stale": False,
                "error": None,
            }

    # 2. Determine source & content
    source = None
    raw_text = None
    try:
        reply = poller.last_reply(pane)
    except Exception as e:
        return {
            "pane": pane,
            "state": "error",
            "summary": None,
            "made_at": None,
            "model": None,
            "model_name": None,
            "source": None,
            "stale": False,
            "error": redact(str(e)),
        }

    if reply and reply.strip():
        source = "reply"
        raw_text = reply.strip()
    else:
        screen = ""
        try:
            # 只读 visible、不带 --lines，理由见 web/handler.py 的 /api/peek（#1397）
            screen = terminal.read(pane, source="visible")
        except TerminalError:
            screen = ""
        cleaned = denoise(screen)
        if cleaned.strip():
            source = "screen"
            raw_text = cleaned.strip()

    if not source or not raw_text:
        return {
            "pane": pane,
            "state": "none",
            "summary": None,
            "made_at": None,
            "model": None,
            "model_name": None,
            "source": None,
            "stale": False,
            "error": None,
        }

    content_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()

    # 3. Check cache
    with poller.lock:
        reply_summaries = getattr(poller.tracker, "reply_summaries", {}) or {}
        cached = reply_summaries.get(pane)

    summarizer = getattr(poller, "reply_summarizer", None)
    is_generating = summarizer.is_pending(pane) if summarizer else False

    if cached:
        last_error = cached.get("error")
        attempt_at = cached.get("attempt_at") or 0.0
        # If in failure cooldown period (60s)
        if last_error and (now - attempt_at < 60):
            return {
                "pane": pane,
                "state": "error",
                "summary": cached.get("summary"),
                "made_at": cached.get("made_at"),
                "model": cached.get("model"),
                "model_name": cached.get("model_name"),
                "source": cached.get("source") or source,
                "stale": False,
                "error": last_error,
            }

        cached_hash = cached.get("hash")
        made_at = cached.get("made_at") or 0.0
        summary_val = cached.get("summary")

        if cached_hash != content_hash:
            # Source content changed
            if is_generating:
                return {
                    "pane": pane,
                    "state": "ready" if summary_val else "pending",
                    "summary": summary_val,
                    "made_at": cached.get("made_at"),
                    "model": cached.get("model"),
                    "model_name": cached.get("model_name"),
                    "source": cached.get("source") or source,
                    "stale": True if summary_val else False,
                    "error": None,
                }
            elif now - made_at >= 60:
                if summarizer:
                    summarizer.request(pane)
                return {
                    "pane": pane,
                    "state": "ready" if summary_val else "pending",
                    "summary": summary_val,
                    "made_at": cached.get("made_at"),
                    "model": cached.get("model"),
                    "model_name": cached.get("model_name"),
                    "source": cached.get("source") or source,
                    "stale": True if summary_val else False,
                    "error": None,
                }
            else:
                return {
                    "pane": pane,
                    "state": "ready" if summary_val else "pending",
                    "summary": summary_val,
                    "made_at": cached.get("made_at"),
                    "model": cached.get("model"),
                    "model_name": cached.get("model_name"),
                    "source": cached.get("source") or source,
                    "stale": False,
                    "error": None,
                }
        else:
            # Source content unchanged
            if summary_val:
                return {
                    "pane": pane,
                    "state": "ready",
                    "summary": summary_val,
                    "made_at": cached.get("made_at"),
                    "model": cached.get("model"),
                    "model_name": cached.get("model_name"),
                    "source": cached.get("source") or source,
                    "stale": False,
                    "error": None,
                }
            elif is_generating:
                return {
                    "pane": pane,
                    "state": "pending",
                    "summary": None,
                    "made_at": None,
                    "model": None,
                    "model_name": None,
                    "source": source,
                    "stale": False,
                    "error": None,
                }

    # 4. First time requested
    if is_generating:
        return {
            "pane": pane,
            "state": "pending",
            "summary": None,
            "made_at": None,
            "model": None,
            "model_name": None,
            "source": source,
            "stale": False,
            "error": None,
        }
    else:
        if summarizer:
            summarizer.request(pane)
        return {
            "pane": pane,
            "state": "pending",
            "summary": None,
            "made_at": None,
            "model": None,
            "model_name": None,
            "source": source,
            "stale": False,
            "error": None,
        }
