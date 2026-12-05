"""Locate the transcript on disk of a live agent pane."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

HOME = Path.home()


def _newest(paths):
    paths = [p for p in paths if p.is_file()]
    return max(paths, key=lambda p: p.stat().st_mtime, default=None)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class Locator:
    def __init__(self, home=HOME):
        self.home = home
        self._codex_cwd = {}  # rollout path -> cwd from its first line

    def _claude_fallback(self, agent, cwd, *, occupied_sessions=None):
        created_ms = agent.get("created_ms")
        if (
            not cwd
            or isinstance(created_ms, bool)
            or not isinstance(created_ms, (int, float))
            or created_ms <= 0
        ):
            return None

        excluded = {str(s) for s in (occupied_sessions or ()) if s}
        own_pids = set()
        for key in ("pid", "foreground_pid"):
            raw = agent.get(key)
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                own_pids.add(raw)

        config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path(self.home) / ".claude"))
        sessions_dir = config_dir / "sessions"
        if sessions_dir.is_dir():
            for sess_file in sessions_dir.glob("*.json"):
                if not sess_file.stem.isdigit():
                    continue
                file_pid = int(sess_file.stem)
                if file_pid in own_pids or not _pid_alive(file_pid):
                    continue
                try:
                    data = json.loads(sess_file.read_text(encoding="utf-8"))
                except (OSError, ValueError, TypeError):
                    continue
                if isinstance(data, dict):
                    other_sid = data.get("sessionId") or data.get("session_id")
                    if isinstance(other_sid, str) and other_sid.strip():
                        excluded.add(other_sid.strip())

        projects_root = Path(self.home) / ".claude" / "projects"
        slugs = dict.fromkeys((re.sub(r"[^A-Za-z0-9]", "-", cwd), cwd.replace("/", "-")))
        candidates = []
        min_mtime = float(created_ms) / 1000.0
        for slug in slugs:
            proj_dir = projects_root / slug
            if not proj_dir.is_dir():
                continue
            for path in proj_dir.glob("*.jsonl"):
                if path.stem in excluded:
                    continue
                try:
                    if not path.is_file() or path.stat().st_mtime < min_mtime:
                        continue
                except OSError:
                    continue
                candidates.append(path)
        return _newest(candidates)

    def find(self, agent, *, occupied_sessions=None):
        kind = agent["agent"]
        cwd = (agent.get("foreground_cwd") or agent.get("cwd") or "").rstrip("/")
        if kind == "claude":
            sid = (agent.get("agent_session") or {}).get("value")
            if sid:
                return _newest(self.home.glob(f".claude/projects/*/{sid}.jsonl"))
            return self._claude_fallback(agent, cwd, occupied_sessions=occupied_sessions)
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
