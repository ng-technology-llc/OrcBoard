"""Locate the transcript on disk of a live agent pane."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

HOME = Path.home()


def _newest(paths):
    paths = [p for p in paths if p.is_file()]
    return max(paths, key=lambda p: p.stat().st_mtime, default=None)


class Locator:
    def __init__(self, home=HOME):
        self.home = home
        self._codex_cwd = {}  # rollout path -> cwd from its first line

    def find(self, agent):
        kind = agent["agent"]
        cwd = (agent.get("foreground_cwd") or agent.get("cwd") or "").rstrip("/")
        if kind == "claude":
            sid = (agent.get("agent_session") or {}).get("value")
            return _newest(self.home.glob(f".claude/projects/*/{sid}.jsonl")) if sid else None
        if kind == "codex":
            return self._codex(cwd)
        if kind == "grok":
            return _newest(self.home.glob(f".grok/sessions/{quote(cwd, safe='')}/*/chat_history.jsonl"))
        if kind == "cursor":
            slug = re.sub(r"[^A-Za-z0-9]+", "-", cwd).strip("-")
            return _newest(self.home.glob(f".cursor/projects/{slug}/agent-transcripts/*/*.jsonl"))
        if kind == "agy":
            return self._agy(cwd)
        return None

    def _agy(self, cwd):
        root = self.home / ".gemini" / "antigravity-cli"
        try:
            db = sqlite3.connect(f"file:{root / 'conversation_summaries.db'}?mode=ro", uri=True, timeout=2)
            with db:
                rows = db.execute("select conversation_id from conversation_summaries where workspace_uris like ? "
                                  "order by last_modified_time desc limit 1", (f'%"file://{cwd}"%',)).fetchall()
            db.close()
        except sqlite3.Error:
            return None
        if not rows:
            return None
        path = root / "brain" / rows[0][0] / ".system_generated" / "logs" / "transcript_full.jsonl"
        return path if path.is_file() else None

    def _codex(self, cwd):
        root = self.home / ".codex" / "sessions"
        recent = sorted(root.glob("*/*/*/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:200]
        for path in recent:
            if path not in self._codex_cwd:
                try:
                    with path.open(encoding="utf-8") as f:
                        meta = json.loads(f.readline())
                    self._codex_cwd[path] = (meta.get("payload") or {}).get("cwd", "").rstrip("/")
                except (OSError, ValueError):
                    self._codex_cwd[path] = ""
            if self._codex_cwd[path] == cwd:
                return path
        return None
