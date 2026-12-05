"""Cached transcript locator (#785).

Caches Claude transcript paths by session id to avoid repeated directory scans.
Delegates other harnesses directly to collect.transcript_locate.Locator.
"""

from __future__ import annotations

import time
from pathlib import Path

from collect.transcript_locate import HOME, Locator, _newest


class CachedLocator(Locator):
    """Locator that caches Claude transcript paths by session ID."""

    def __init__(self, home: Path = HOME, clock=time.monotonic):
        super().__init__(home=home)
        self.clock = clock
        self._cache: dict[str, tuple[Path, float]] = {}

    def find(self, agent: dict, *, occupied_sessions=None) -> Path | None:
        kind = agent.get("agent")
        if kind != "claude":
            return super().find(agent, occupied_sessions=occupied_sessions)

        sid = (agent.get("agent_session") or {}).get("value")
        if not sid:
            return super().find(agent, occupied_sessions=occupied_sessions)

        now = self.clock()
        if sid in self._cache:
            path, cached_at = self._cache[sid]
            if now - cached_at <= 600.0 and path.is_file():
                return path

        matches = Path.glob(self.home, f".claude/projects/*/{sid}.jsonl")
        path = _newest(matches)
        if path is not None:
            self._cache[sid] = (path, now)
        else:
            self._cache.pop(sid, None)
        return path
