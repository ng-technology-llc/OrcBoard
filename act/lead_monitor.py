"""Layer-2 async cross-model lead monitor, inspector triggers, wake escalation, and lesson memory (#250)."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import act.lead_wake
from collect import lead_metrics
from common import beats, dispatch_pause
from domain import lead_monitor as domain_lm
import infer
from orc.base import projects as base_projects, terminal
import readonly
import redaction
from store import db as store_db, lead_monitor as store_lm

LOG = logging.getLogger("act.lead_monitor")

LEVEL_RANK = {
    domain_lm.LEVEL_NORMAL: 0,
    domain_lm.LEVEL_AMBER: 1,
    domain_lm.LEVEL_RED: 2,
}

BATCH_INSPECT_THRESHOLD = 3
MERGED_INSPECT_THRESHOLD = 10

_REDACT_MARK = "[已脱敏]"
_URL_RE = re.compile(r"(?:https?|ssh)://[^\s<>\"'()（）「」『』“”，。、；：！？]+")
_GIT_SSH_RE = re.compile(r"\bgit@[A-Za-z0-9._-]+:[^\s<>\"'()（）「」『』“”，。、；：！？]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PATH_PREFIX = r"(?:~|/Users|/home|/var/folders|/private/tmp|/tmp|/opt|/srv|/Volumes|/mnt)"
_LOCAL_PATH_RE = re.compile(rf"(?<![A-Za-z0-9_]){_PATH_PREFIX}/[^\s<>\"'()（）「」『』“”，。、；：！？]*")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\Users\\[^\s<>\"'()（）「」『』“”，。、；：！？]*")
_HANDLE_RE = re.compile(r"(?<![A-Za-z0-9._%+-])@[A-Za-z0-9][A-Za-z0-9._-]{0,38}")
_SLUG_REF_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+\b")
_IPV4_RE = re.compile(
    r"(?<![\d.])(?:"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])"
    r"|192\.168"
    r"|10\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])"
    r")\.\d{1,3}\.\d{1,3}(?![\d.])"
)
_INTERNAL_HOST_RE = re.compile(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:local|ts\.net|internal)\b", re.IGNORECASE)
_CN_QUOTE_RE = re.compile(r"「[^」\n]*」|『[^』\n]*』|“[^”\n]*”")
_SPEECH_ASCII_QUOTE_RE = re.compile(
    r"((?:Owner|用户|客户|对方|老板|同事|领导|朋友|[A-Z][a-z]+)"
    r"(?:说|问|答|发来|写道|表示|抱怨|回复)[：:\s]*)\"[^\"\n]+\""
)
_LESSON_PREFIX_RE = re.compile(r"^(?:[-*•]\s*)?(?:规律|经验|教训|Lesson)\s*[：:]\s*(.+)$", re.IGNORECASE)
_WORD_BOUNDARY_ASCII_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]$|^[A-Za-z0-9]$")


def _safe_project_key(project: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(project)).strip("_") or "project"


def _expand_name_variants(names: Iterable[str]) -> list[str]:
    candidates: set[str] = set()
    for raw in names:
        if not raw:
            continue
        text = str(raw).strip()
        if not text:
            continue
        candidates.add(text)
        if "/" in text and not text.startswith("/"):
            for part in text.split("/"):
                part = part.strip()
                if len(part) >= 2:
                    candidates.add(part)
        elif "/" in text or "\\" in text:
            base = Path(text).name.strip()
            if len(base) >= 2:
                candidates.add(base)
    return sorted((c for c in candidates if c not in (_REDACT_MARK, redaction.MARK)), key=len, reverse=True)


def redact(text: str, *, names: Iterable[str] = ()) -> str:
    """Strip project identifiers, URLs, paths, emails, handles, internal hosts, and verbatim speech."""
    if not text:
        return ""
    out = str(text)
    out = _URL_RE.sub(_REDACT_MARK, out)
    out = _GIT_SSH_RE.sub(_REDACT_MARK, out)
    out = _LOCAL_PATH_RE.sub(_REDACT_MARK, out)
    out = _WIN_PATH_RE.sub(_REDACT_MARK, out)
    out = _EMAIL_RE.sub(_REDACT_MARK, out)
    out = _HANDLE_RE.sub(_REDACT_MARK, out)
    out = _SLUG_REF_RE.sub(_REDACT_MARK, out)
    out = _IPV4_RE.sub(_REDACT_MARK, out)
    out = _INTERNAL_HOST_RE.sub(_REDACT_MARK, out)
    out = _CN_QUOTE_RE.sub(_REDACT_MARK, out)
    out = _SPEECH_ASCII_QUOTE_RE.sub(rf"\1{_REDACT_MARK}", out)

    for variant in _expand_name_variants(names):
        escaped = re.escape(variant)
        if _WORD_BOUNDARY_ASCII_RE.match(variant):
            pattern = re.compile(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", re.IGNORECASE)
        else:
            pattern = re.compile(escaped, re.IGNORECASE)
        out = pattern.sub(_REDACT_MARK, out)

    return redaction.redact(out)


def _lessons_path(state_dir: Path | str | None = None) -> Path:
    return store_lm.default_state_dir(state_dir) / "lessons.json"


_LESSONS_LOCK = threading.Lock()


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def remember_lesson(
    text: str,
    *,
    names: Iterable[str] = (),
    state_dir: Path | str | None = None,
    now: Any = None,
) -> str:
    """Redact and append a cross-project lesson to state_dir without recording project metadata."""
    cleaned = redact(str(text or "").strip(), names=names).strip()
    if not cleaned:
        return ""
    path = _lessons_path(state_dir)
    with _LESSONS_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = _read_lessons_unlocked(path)
        if cleaned not in existing:
            existing.append(cleaned)
            payload = {
                "version": 1,
                "updated_at": domain_lm.format_utc_z(time.time() if now is None else now),
                "lessons": existing,
            }
            _write_json_atomic(path, payload)
    return cleaned


def _read_lessons_unlocked(path: Path) -> list[str]:
    data = _read_json_dict(path)
    items = data.get("lessons")
    if not isinstance(items, list):
        return []
    return [str(x).strip() for x in items if isinstance(x, str) and x.strip()]


def lessons(*, state_dir: Path | str | None = None) -> list[str]:
    """Return stored cross-project lessons in chronological (oldest-first) order."""
    path = _lessons_path(state_dir)
    with _LESSONS_LOCK:
        return list(_read_lessons_unlocked(path))


def _family_from_model_name(raw_model: str | None) -> str | None:
    text = str(raw_model or "").strip().lower()
    if not text:
        return None
    if any(tok in text for tok in ("claude", "opus", "sonnet", "haiku", "fable")):
        return "claude"
    if any(tok in text for tok in ("gpt", "codex")) or re.search(r"(?:^|[^a-z0-9])o(?:1|3|4)(?:[^a-z0-9]|$)", text):
        return "openai"
    if "gemini" in text:
        return "gemini"
    if "grok" in text:
        return "grok"
    if "deepseek" in text:
        return "deepseek"
    return None


def _family_from_kind(kind: str | None) -> str | None:
    k = str(kind or "").strip().lower()
    if k == "claude":
        return "claude"
    if k in ("codex", "openai"):
        return "openai"
    if k == "gemini":
        return "gemini"
    if k == "grok":
        return "grok"
    if k == "deepseek":
        return "deepseek"
    return None


def _lead_family(lead: Mapping[str, Any] | None) -> str | None:
    if not isinstance(lead, Mapping):
        return None
    fam = _family_from_model_name(lead.get("model"))
    if fam is not None:
        return fam
    return _family_from_kind(lead.get("kind"))


def _candidate_family(candidate: Mapping[str, Any]) -> str | None:
    for field in ("id", "name", "model"):
        fam = _family_from_model_name(candidate.get(field))
        if fam is not None:
            return fam
    return _family_from_kind(candidate.get("provider"))


def pick_inspector_model(
    lead: Mapping[str, Any] | None,
    available: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any] | None:
    """Select the first available model from a genuinely different model family than the lead."""
    lead_fam = _lead_family(lead)
    if lead_fam is None:
        return None
    for candidate in available or ():
        if not isinstance(candidate, Mapping) or candidate.get("available") is False:
            continue
        cand_fam = _candidate_family(candidate)
        if cand_fam is not None and cand_fam != lead_fam:
            return dict(candidate)
    return None


def _resolve_provider_and_model(picked: Mapping[str, Any]) -> tuple[str, str]:
    provider = str(picked.get("provider") or "").strip().lower()
    raw_id = str(picked.get("id") or "").strip()
    raw_name = str(picked.get("name") or "").strip()
    source = raw_id or raw_name
    if ":" in source:
        prefix, _, rest = source.partition(":")
        if not provider:
            provider = prefix.strip().lower()
        model_id = rest.strip()
    else:
        model_id = source
    if not provider:
        fam = _candidate_family(picked)
        provider = "codex" if fam == "openai" else ("claude" if fam == "claude" else "agy")
    return provider, model_id


def _build_inspect_argv(picked: Mapping[str, Any], prompt: str) -> list[str]:
    provider, model_id = _resolve_provider_and_model(picked)
    if provider == "codex":
        return ["codex", "exec", "-m", model_id, "-s", "read-only", "--skip-git-repo-check", prompt]
    if provider == "agy":
        return [
            "agy",
            "--model",
            model_id,
            "--output-format",
            "text",
            "--disable-slash-commands",
            "--mode",
            "plan",
            "--sandbox",
            "-p",
            prompt,
        ]
    return [
        "claude",
        "-p",
        "--model",
        model_id,
        "--output-format",
        "text",
        "--no-session-persistence",
        "--permission-mode",
        "plan",
        "--strict-mcp-config",
        "--tools",
        "Read,Glob,Grep",
        prompt,
    ]


def _extract_lessons_from_output(output: str) -> list[str]:
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    marked: list[str] = []
    for line in lines:
        match = _LESSON_PREFIX_RE.match(line)
        if match:
            body = match.group(1).strip()
            if body:
                marked.append(body)
    if marked:
        return marked
    compact = "\n".join(lines).strip()
    if compact and len(compact) <= 400:
        return [compact]
    return []


def _normalize_batch_keys(batch_issues: Any) -> list[str]:
    if not isinstance(batch_issues, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in batch_issues:
        if isinstance(item, Mapping):
            key = item.get("number") or item.get("id") or item.get("issue")
        else:
            key = item
        if key is not None and str(key).strip():
            out.append(str(key).strip())
    return out


def _normalize_merged_keys(merged: Any) -> tuple[list[str], int | None]:
    if isinstance(merged, int) and not isinstance(merged, bool):
        return [], merged
    if not isinstance(merged, (list, tuple, set)):
        return [], None
    out: list[str] = []
    for item in merged:
        if isinstance(item, Mapping):
            key = item.get("number") or item.get("id") or item.get("pr") or item.get("url")
        else:
            key = item
        if key is not None and str(key).strip():
            out.append(str(key).strip())
    return out, None


def _project_names(entry: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for field in ("project", "name", "label", "repo", "checkout"):
        val = entry.get(field)
        if val:
            names.append(str(val))
    lead = entry.get("lead")
    if isinstance(lead, Mapping) and lead.get("name"):
        names.append(str(lead["name"]))
    return names


def _build_inspect_prompt(
    entry: Mapping[str, Any],
    evaluated: Mapping[str, Any],
    redacted_lessons: Sequence[str],
) -> str:
    project = str(entry.get("project") or "")
    reasons = evaluated.get("reasons") or []
    reason_lines = "\n".join(f"- [{r.get('level')}] {r.get('key')}: {r.get('message')}" for r in reasons) or "- 无"
    parts = [
        "你是只读异构巡检员。只读取本地仓库与协调目录信息，不要改动任何文件，也不要向任何会话发消息。",
        f"巡检项目：{project}",
        f"当前等级：{evaluated.get('level')}",
        f"异常原因：\n{reason_lines}",
    ]
    if redacted_lessons:
        lesson_block = "\n".join(f"- {item}" for item in redacted_lessons)
        parts.append(f"过往跨项目经验（已脱敏，供对照）：\n{lesson_block}")
    parts.append(
        "请给出简短巡检结论与处置建议；若有可跨项目复用的通用规律，请在独立行以 `规律：` 开头输出（不得包含项目名、仓库名、网址、本地路径、账号或原话）。"
    )
    return "\n\n".join(parts)


def _find_coord_dir(raw_coord: Any, checkout: Path | None) -> Path | None:
    if isinstance(raw_coord, (list, tuple)):
        candidates = [Path(str(p)) for p in raw_coord if p]
        for cand in candidates:
            if cand.is_dir():
                return cand
        if candidates:
            return candidates[0]
    elif raw_coord:
        return Path(str(raw_coord))
    if checkout is not None:
        return lead_metrics.resolve_coord_dir(repo_dir=checkout) or base_projects.coord_dir_for(checkout)
    return None


def _pr_items_for_slug(gh: Mapping[str, Any], slug: str) -> list[Mapping[str, Any]]:
    raw = (gh.get("prs") or {}).get(slug) if slug else None
    if isinstance(raw, Mapping):
        return [v for v in raw.values() if isinstance(v, Mapping)]
    if isinstance(raw, (list, tuple)):
        return [v for v in raw if isinstance(v, Mapping)]
    return []


def _build_entries_from_data(
    board_data: Any,
    snap: Any,
    facts: Any,
    coord_tracker: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    snap_dict = snap if isinstance(snap, Mapping) else {}
    facts_dict = facts if isinstance(facts, Mapping) else {}
    coord_map = dict(coord_tracker or {})
    gh = facts_dict.get("github") or {}
    ws_by_id: dict[str, Mapping[str, Any]] = {}
    for w in snap_dict.get("workspaces") or ():
        if isinstance(w, Mapping):
            wid = str(w.get("workspace_id") or w.get("id") or "")
            if wid:
                ws_by_id[wid] = w

    agents_by_pane: dict[str, Mapping[str, Any]] = {}
    agents_by_ws: dict[str, list[Mapping[str, Any]]] = {}
    for agent in snap_dict.get("agents") or ():
        if isinstance(agent, Mapping):
            pane_id = str(agent.get("pane_id") or agent.get("pane") or "")
            if pane_id:
                agents_by_pane[pane_id] = agent
            wid = str(agent.get("workspace_id") or agent.get("workspace") or "")
            if wid:
                agents_by_ws.setdefault(wid, []).append(agent)

    panes_by_pane: dict[str, Mapping[str, Any]] = {}
    panes_by_ws: dict[str, list[Mapping[str, Any]]] = {}
    for pane in snap_dict.get("panes") or ():
        if isinstance(pane, Mapping):
            pane_id = str(pane.get("pane_id") or pane.get("pane") or "")
            if pane_id:
                panes_by_pane[pane_id] = pane
            wid = str(pane.get("workspace_id") or pane.get("workspace") or "")
            if wid:
                panes_by_ws.setdefault(wid, []).append(pane)

    raw_projects = (board_data or {}).get("projects") if isinstance(board_data, Mapping) else None
    if not isinstance(raw_projects, list) or not raw_projects:
        raw_projects = [
            {
                "id": wid,
                "name": ws.get("label"),
                "label": ws.get("label"),
                "repo": (gh.get("repos") or {}).get(wid),
                "workspace": ws,
            }
            for wid, ws in ws_by_id.items()
        ]

    out: list[dict[str, Any]] = []
    for proj in raw_projects:
        if not isinstance(proj, Mapping):
            continue
        pid = str(proj.get("id") or "").strip()
        if not pid:
            continue
        ws_meta = ws_by_id.get(pid) or {}
        ws = proj.get("workspace") if isinstance(proj.get("workspace"), Mapping) else ws_meta
        display_name = str(proj.get("name") or "")
        display_label = str(proj.get("label") or ws.get("label") or ws_meta.get("label") or "")
        proj_lead = proj.get("lead") if isinstance(proj.get("lead"), Mapping) else {}
        if not proj_lead:
            for candidate in agents_by_ws.get(pid, ()):
                if "lead" in str(candidate.get("name") or "").lower():
                    proj_lead = candidate
                    break
        raw_pane = str(proj_lead.get("pane") or proj_lead.get("pane_id") or "")
        raw_agent = agents_by_pane.get(raw_pane) or {}
        raw_pane_info = panes_by_pane.get(raw_pane) or {}

        raw_cwd = (
            ws.get("cwd")
            or proj_lead.get("cwd")
            or raw_agent.get("cwd")
            or raw_pane_info.get("cwd")
            or next((a.get("cwd") for a in agents_by_ws.get(pid, ()) if a.get("cwd")), None)
            or next((p.get("cwd") for p in panes_by_ws.get(pid, ()) if p.get("cwd")), None)
        )
        checkout = Path(str(raw_cwd)) if raw_cwd else None
        raw_coord = (facts_dict.get("coord_dirs") or {}).get(pid) or coord_map.get(pid)
        coord_dir = _find_coord_dir(raw_coord, checkout)
        slug = str(proj.get("repo") or (gh.get("repos") or {}).get(pid) or "")

        pr_items = _pr_items_for_slug(gh, slug)
        open_prs = [p for p in pr_items if str(p.get("state") or "").upper() == "OPEN"]
        merged = [
            p.get("number")
            for p in pr_items
            if str(p.get("state") or "").upper() == "MERGED" or p.get("merged_at")
        ]
        rows = proj.get("rows") if isinstance(proj.get("rows"), list) else []
        batch_issues = [r.get("number") for r in rows if isinstance(r, Mapping) and r.get("number")]

        lead_turns = (facts_dict.get("lead_turns") or {}).get(pid) or {}
        lead_facts = (facts_dict.get("leads") or {}).get(pid) or {}
        last_lead = lead_facts.get("last_lead") or {}
        last_resp = proj_lead.get("chat_at") or lead_turns.get("at") or last_lead.get("at")
        lead_status = str(proj_lead.get("status") or raw_agent.get("status") or "").lower()
        waiting_since = proj_lead.get("waiting_since") or raw_agent.get("waiting_since")
        waiting_blocked = True if (lead_status == "blocked" and waiting_since is not None) else None

        relays_raw = (gh.get("relays") or {}).get(pid)
        relays_map = relays_raw if isinstance(relays_raw, Mapping) else None

        out.append({
            "project": pid,
            "name": display_name,
            "label": display_label,
            "checkout": checkout,
            "coord_dir": coord_dir,
            "repo": slug,
            "lead": {
                "kind": str(proj_lead.get("kind") or raw_agent.get("kind") or raw_agent.get("agent") or ""),
                "model": str(proj_lead.get("model") or raw_agent.get("model") or ""),
                "name": str(proj_lead.get("name") or raw_agent.get("name") or ""),
                "pane": raw_pane,
            },
            "open_prs": open_prs,
            "relays": relays_map,
            "waiting_blocked": waiting_blocked,
            "waiting_since": waiting_since,
            "last_response_at": last_resp,
            "batch_issues": batch_issues,
            "merged": [x for x in merged if x is not None],
        })
    return out


def _extract_projects_from_poller(poller: Any) -> list[dict[str, Any]]:
    if poller is None:
        return []
    lock = getattr(poller, "lock", None)
    if lock is not None:
        with lock:
            board_data = getattr(poller, "board", None)
            snap = getattr(poller, "snap", None)
            facts = getattr(poller, "facts", None)
            tracker = getattr(poller, "tracker", None)
            coord_tracker = dict(getattr(tracker, "coord_dirs", None) or {})
    else:
        board_data = getattr(poller, "board", None)
        snap = getattr(poller, "snap", None)
        facts = getattr(poller, "facts", None)
        coord_tracker = {}
    return _build_entries_from_data(board_data, snap, facts, coord_tracker)


class LeadMonitor(threading.Thread):
    """Background Layer-2 monitor handling inspection triggers, wake escalation, and owner actions."""

    def __init__(
        self,
        poller: Any = None,
        *,
        projects_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        available_models_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        run_ephemeral_fn: Callable[..., Any] | None = None,
        handover: Any = None,
        state_dir: Path | str | None = None,
        inspect_timeout: float = 300.0,
        interval: float = 30.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(name="lead-monitor", daemon=True)
        self._poller = poller
        self._projects_fn = projects_fn
        self._available_models_fn = available_models_fn or infer.available_models
        self._run_ephemeral_fn = run_ephemeral_fn or terminal.run_ephemeral
        self._handover = handover if handover is not None else getattr(poller, "handover", None)
        self._state_dir = Path(state_dir) if state_dir is not None else None
        self._inspect_timeout = float(inspect_timeout)
        self._interval = float(interval)
        self._clock = clock

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._runtime: dict[str, dict[str, Any]] = {}
        self._views: dict[str, dict[str, Any]] = {}
        self._local_wakes: dict[tuple[str, str], float] = {}

    def stop(self, timeout: float | None = 5.0) -> None:
        """Signal the monitor loop thread to stop and wait briefly for exit."""
        self._stop_event.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout=timeout)

    def run(self) -> None:
        """Execute periodic monitor rounds until stopped, updating heartbeat status each round."""
        while not self._stop_event.is_set():
            beats.begin("lead-monitor", step="scan")
            try:
                self.run_once()
            except Exception:
                LOG.exception("lead-monitor round failed")
            finally:
                beats.end("lead-monitor")
            if self._stop_event.wait(self._interval):
                break

    def _effective_state_dir(self) -> Path:
        return store_lm.default_state_dir(self._state_dir)

    def _inspection_file(self, project: str) -> Path:
        return self._effective_state_dir() / "inspections" / f"{_safe_project_key(project)}.json"

    def _get_projects(self) -> list[dict[str, Any]]:
        if self._projects_fn is not None:
            return [dict(p) for p in (self._projects_fn() or ()) if isinstance(p, Mapping)]
        return _extract_projects_from_poller(self._poller)

    def _ensure_runtime_locked(self, project: str) -> dict[str, Any]:
        rt = self._runtime.get(project)
        if rt is not None:
            return rt
        saved: dict[str, Any] = {}
        path = self._inspection_file(project)
        if path.is_file():
            saved = _read_json_dict(path)
        status = str(saved.get("inspect_status") or "idle")
        if status == "running":
            status = "idle"
        rt = {
            "inspect_status": status if status in ("idle", "running", "done", "failed") else "idle",
            "prev_level": str(saved.get("prev_level") or domain_lm.LEVEL_NORMAL),
            "seen_batch_issues": set(saved.get("seen_batch_issues") or ()),
            "seen_merged_keys": set(saved.get("seen_merged_keys") or ()),
            "seen_merged_count": saved.get("seen_merged_count"),
            "last_entry": None,
            "last_evaluated": None,
        }
        self._runtime[project] = rt
        return rt

    def _resolve_dispatch_paused(self, entry: Mapping[str, Any], metrics: Mapping[str, Any]) -> Mapping[str, Any]:
        coord_raw = entry.get("coord_dir") or metrics.get("coord_dir")
        if coord_raw:
            coord_path = Path(str(coord_raw))
            if (coord_path / dispatch_pause.DISPATCH_PAUSED_FILE).is_file():
                return dispatch_pause.read_dispatch_paused(coord_path)
        existing = metrics.get("dispatch_paused")
        if isinstance(existing, Mapping):
            return existing
        return {"paused": False, "pause_merge": False}

    def _build_metrics(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        raw = entry.get("metrics")
        if isinstance(raw, Mapping):
            metrics = dict(raw)
        else:
            project = str(entry["project"])
            checkout = entry.get("checkout")
            coord_dir = entry.get("coord_dir")
            metrics = lead_metrics.collect_project_metrics(
                project=project,
                coord_dir=coord_dir,
                repo_dir=checkout,
                open_prs=entry.get("open_prs"),
                relays=entry.get("relays"),
                waiting_blocked=entry.get("waiting_blocked"),
                waiting_since=entry.get("waiting_since"),
                last_response_at=entry.get("last_response_at"),
            )
        return metrics

    def _lookup_wake_sent_at(self, project: str, metrics: Mapping[str, Any]) -> Any:
        explicit = metrics.get("wake_sent_at")
        if explicit is not None:
            return explicit
        waiting_since = metrics.get("waiting_since")
        if waiting_since is None:
            return None
        dedup_key = f"monitor_wait:{project}:{waiting_since}"
        with self._lock:
            local_ts = self._local_wakes.get((project, dedup_key))
        if local_ts is not None:
            return local_ts
        try:
            rec = store_db.lead_wake_get(dedup_key)
        except Exception:
            rec = None
        if isinstance(rec, Mapping):
            woken_val = rec.get("woken_at") if rec.get("woken_at") is not None else rec.get("sent_at")
            if woken_val is not None:
                return woken_val
        return None

    def _evaluate_entry(self, entry: Mapping[str, Any], ts: float) -> tuple[dict[str, Any], dict[str, Any]]:
        project = str(entry["project"])
        metrics = self._build_metrics(entry)
        dispatch_paused = self._resolve_dispatch_paused(entry, metrics)
        ignored = store_lm.get_ignored(project, state_dir=self._state_dir)
        wake_sent_at = self._lookup_wake_sent_at(project, metrics)
        evaluated = domain_lm.evaluate(
            metrics,
            now=ts,
            project=project,
            dispatch_paused=dispatch_paused,
            ignored=ignored,
            wake_sent_at=wake_sent_at,
        )
        return metrics, evaluated

    def _format_view(self, evaluated: Mapping[str, Any], inspect_status: str) -> dict[str, Any]:
        return {
            "level": evaluated["level"],
            "reasons": list(evaluated.get("reasons") or ()),
            "dispatch_paused": bool(evaluated.get("dispatch_paused")),
            "merge_paused": bool(evaluated.get("merge_paused")),
            "inspect_status": inspect_status,
            "checked_at": str(evaluated.get("checked_at") or domain_lm.format_utc_z(self._clock())),
        }

    def ensure_view_from_board_project(
        self,
        board_project: Mapping[str, Any],
        *,
        snap: Any = None,
        facts: Any = None,
        coord_tracker: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Return cached view for board_project, or compute it from caller-provided snapshots without acquiring locks."""
        project = str(board_project.get("id") or "").strip()
        if not project:
            return None
        cached = self.view(project)
        if cached is not None:
            return cached
        entries = _build_entries_from_data({"projects": [board_project]}, snap, facts, coord_tracker)
        if not entries:
            return None
        ts = self._clock() if now is None else float(now)
        _, evaluated = self._evaluate_entry(entries[0], ts)
        with self._lock:
            existing = self._views.get(project)
            if existing is not None:
                return dict(existing)
            rt = self._ensure_runtime_locked(project)
            rt["last_entry"] = dict(entries[0])
            rt["last_evaluated"] = evaluated
            view_obj = self._format_view(evaluated, rt["inspect_status"])
            self._views[project] = view_obj
            return dict(view_obj)

    def sync_views(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Evaluate Layer-1 monitor state for every active project without sending wakes or starting inspections."""
        ts = self._clock() if now is None else float(now)
        entries = self._get_projects()
        views: dict[str, dict[str, Any]] = {}
        for entry in entries:
            project = str(entry.get("project") or "").strip()
            if not project:
                continue
            _, evaluated = self._evaluate_entry(entry, ts)
            with self._lock:
                rt = self._ensure_runtime_locked(project)
                rt["last_entry"] = dict(entry)
                rt["last_evaluated"] = evaluated
                view_obj = self._format_view(evaluated, rt["inspect_status"])
                self._views[project] = view_obj
            views[project] = dict(view_obj)
        return views

    def view(self, project: str) -> dict[str, Any] | None:
        """Return the latest formatted monitor view for project, or None if unseen."""
        with self._lock:
            v = self._views.get(project)
            return dict(v) if v is not None else None

    def _maybe_send_wait_wake(
        self,
        entry: Mapping[str, Any],
        metrics: Mapping[str, Any],
        evaluated: Mapping[str, Any],
        ts: float,
    ) -> dict[str, Any]:
        if readonly.ENABLED or not evaluated.get("auto_wake_due"):
            return dict(evaluated)
        project = str(entry["project"])
        waiting_since = metrics.get("waiting_since")
        if waiting_since is None:
            return dict(evaluated)
        lead = entry.get("lead") if isinstance(entry.get("lead"), Mapping) else {}
        pane = str(lead.get("pane") or "").strip()
        if not pane:
            return dict(evaluated)

        dedup_key = f"monitor_wait:{project}:{waiting_since}"
        if act.lead_wake.was_woken(dedup_key):
            return dict(evaluated)

        with self._lock:
            already_local = (project, dedup_key) in self._local_wakes
        if already_local:
            return dict(evaluated)

        text = "等待已超过 20 分钟且尚未回复或推进，请确认当前阻塞点；若十分钟内仍无回应将标红并提醒人工介入。"
        sent = act.lead_wake.send_lead_wake(
            project,
            pane,
            text,
            dedup_key=dedup_key,
            kind="monitor_wait_wake",
            source="lead_monitor",
            poller=self._poller,
            now=ts,
        )
        if sent is not None:
            with self._lock:
                self._local_wakes[(project, dedup_key)] = ts
        return dict(evaluated)

    def _check_and_advance_triggers_locked(
        self,
        rt: dict[str, Any],
        entry: Mapping[str, Any],
        evaluated: Mapping[str, Any],
    ) -> bool:
        curr_level = str(evaluated.get("level") or domain_lm.LEVEL_NORMAL)
        prev_level = str(rt.get("prev_level") or domain_lm.LEVEL_NORMAL)
        severity_rose = LEVEL_RANK.get(curr_level, 0) > LEVEL_RANK.get(prev_level, 0)
        rt["prev_level"] = curr_level

        batch_keys = _normalize_batch_keys(entry.get("batch_issues"))
        unseen_batch = [k for k in batch_keys if k not in rt["seen_batch_issues"]]
        batch_triggered = len(unseen_batch) >= BATCH_INSPECT_THRESHOLD

        merged_keys, merged_int = _normalize_merged_keys(entry.get("merged"))
        if merged_int is not None:
            base = 0 if rt["seen_merged_count"] is None else int(rt["seen_merged_count"])
            merged_triggered = (merged_int - base) >= MERGED_INSPECT_THRESHOLD
        else:
            unseen_merged = [k for k in merged_keys if k not in rt["seen_merged_keys"]]
            merged_triggered = len(unseen_merged) >= MERGED_INSPECT_THRESHOLD

        should_trigger = severity_rose or batch_triggered or merged_triggered
        if not should_trigger:
            return False

        rt["seen_batch_issues"].update(batch_keys)
        if merged_int is not None:
            rt["seen_merged_count"] = merged_int
        else:
            rt["seen_merged_keys"].update(merged_keys)
        return True

    def _consume_inspect_cursors_locked(self, rt: dict[str, Any], entry: Mapping[str, Any]) -> None:
        batch_keys = _normalize_batch_keys(entry.get("batch_issues"))
        if batch_keys:
            rt["seen_batch_issues"].update(batch_keys)
        merged_keys, merged_int = _normalize_merged_keys(entry.get("merged"))
        if merged_int is not None:
            rt["seen_merged_count"] = merged_int
        elif merged_keys:
            rt["seen_merged_keys"].update(merged_keys)

    def _spawn_inspection(
        self,
        entry: Mapping[str, Any],
        evaluated: Mapping[str, Any],
        all_names: Sequence[str],
        ts: float,
    ) -> tuple[bool, str]:
        project = str(entry["project"])
        with self._lock:
            rt = self._ensure_runtime_locked(project)
            rt["last_entry"] = dict(entry)
            rt["last_evaluated"] = evaluated
            if rt["inspect_status"] == "running":
                self._views[project] = self._format_view(evaluated, "running")
                return False, "running"
            lead = entry.get("lead") if isinstance(entry.get("lead"), Mapping) else {}

        available = self._available_models_fn() or ()
        picked = pick_inspector_model(lead, available)

        with self._lock:
            rt = self._ensure_runtime_locked(project)
            rt["last_entry"] = dict(entry)
            rt["last_evaluated"] = evaluated
            if rt["inspect_status"] == "running":
                self._views[project] = self._format_view(evaluated, "running")
                return False, "running"
            if picked is None:
                self._views[project] = self._format_view(evaluated, rt["inspect_status"])
                return False, rt["inspect_status"]
            self._consume_inspect_cursors_locked(rt, entry)
            rt["inspect_status"] = "running"
            self._views[project] = self._format_view(evaluated, "running")

        thread = threading.Thread(
            target=self._run_inspect_worker,
            args=(dict(entry), dict(evaluated), dict(picked), list(all_names), ts),
            name=f"lead-inspect-{_safe_project_key(project)}",
            daemon=True,
        )
        thread.start()
        return True, "running"

    def _run_inspect_worker(
        self,
        entry: Mapping[str, Any],
        evaluated: Mapping[str, Any],
        picked: Mapping[str, Any],
        all_names: Sequence[str],
        started_ts: float,
    ) -> None:
        project = str(entry["project"])
        raw_checkout = entry.get("checkout")
        cwd = str(raw_checkout) if raw_checkout else None
        existing_lessons = [redact(item, names=all_names) for item in lessons(state_dir=self._state_dir)]
        prompt = _build_inspect_prompt(entry, evaluated, existing_lessons)
        argv = _build_inspect_argv(picked, prompt)

        status = "failed"
        output = ""
        error_reason = ""
        try:
            res = self._run_ephemeral_fn(
                argv,
                cwd=cwd,
                timeout=self._inspect_timeout,
                labels={"orc.ephemeral": "1", "orc.purpose": "inspect", "orc.project": project},
            )
            output = str(getattr(res, "output", "") or "")
            exit_code = getattr(res, "exit_code", None)
            timed_out = bool(getattr(res, "timed_out", False))
            blocked = bool(getattr(res, "blocked", False))
            error_reason = str(getattr(res, "reason", "") or "")
            if exit_code == 0 and not timed_out and not blocked:
                status = "done"
        except Exception as exc:
            error_reason = str(exc)
            LOG.warning("lead inspection failed for %s: %s", project, exc)

        finished_ts = self._clock()
        proj_names = list(dict.fromkeys([*_project_names(entry), *all_names]))
        if status == "done" and output.strip():
            for rule in _extract_lessons_from_output(output):
                remember_lesson(rule, names=proj_names, state_dir=self._state_dir, now=finished_ts)

        with self._lock:
            rt = self._ensure_runtime_locked(project)
            rt["inspect_status"] = status
            latest_eval = rt.get("last_evaluated") or evaluated
            view_obj = self._format_view(latest_eval, status)
            self._views[project] = view_obj
            meta_payload = {
                "project": project,
                "inspect_status": status,
                "prev_level": rt["prev_level"],
                "seen_batch_issues": sorted(rt["seen_batch_issues"]),
                "seen_merged_keys": sorted(rt["seen_merged_keys"]),
                "seen_merged_count": rt["seen_merged_count"],
                "started_at": domain_lm.format_utc_z(started_ts),
                "finished_at": domain_lm.format_utc_z(finished_ts),
                "inspector": str(picked.get("name") or picked.get("id") or ""),
                "reason": error_reason,
                "conclusion": output,
            }

        try:
            insp_path = self._inspection_file(project)
            _write_json_atomic(insp_path, meta_payload)
        except OSError as exc:
            LOG.warning("failed saving inspection record for %s: %s", project, exc)

    def run_once(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Run one full monitor evaluation pass: snapshot, wait-wake check, and inspection triggers."""
        ts = self._clock() if now is None else float(now)
        entries = self._get_projects()
        all_names: list[str] = []
        for entry in entries:
            all_names.extend(_project_names(entry))

        results: dict[str, dict[str, Any]] = {}
        for entry in entries:
            project = str(entry.get("project") or "").strip()
            if not project:
                continue
            metrics, evaluated = self._evaluate_entry(entry, ts)
            evaluated = self._maybe_send_wait_wake(entry, metrics, evaluated, ts)

            if not readonly.ENABLED:
                store_lm.save_snapshot(project, evaluated, state_dir=self._state_dir, now=ts)

            should_start = False
            with self._lock:
                rt = self._ensure_runtime_locked(project)
                rt["last_entry"] = dict(entry)
                rt["last_evaluated"] = evaluated
                if not readonly.ENABLED and self._check_and_advance_triggers_locked(rt, entry, evaluated):
                    should_start = rt["inspect_status"] != "running"
                self._views[project] = self._format_view(evaluated, rt["inspect_status"])

            if should_start:
                self._spawn_inspection(entry, evaluated, all_names, ts)

            with self._lock:
                results[project] = dict(self._views[project])
        return results

    def _find_project_entry(self, project: str) -> dict[str, Any]:
        if not isinstance(project, str) or not project.strip():
            raise ValueError("project must be a non-empty string")
        entries = self._get_projects()
        for entry in entries:
            if str(entry.get("project") or "") == project:
                return entry
        raise KeyError(f"unknown project: {project}")

    def request_inspect(self, project: str, *, now: float | None = None) -> dict[str, Any]:
        """Manually request a one-shot read-only cross-model inspection for project."""
        if readonly.ENABLED:
            raise readonly.ReadOnlyRefused("只读实例，不做任何动作")
        ts = self._clock() if now is None else float(now)
        entry = self._find_project_entry(project)
        all_names: list[str] = []
        for item in self._get_projects():
            all_names.extend(_project_names(item))
        _, evaluated = self._evaluate_entry(entry, ts)
        started, inspect_status = self._spawn_inspection(entry, evaluated, all_names, ts)
        return {"started": started, "inspect_status": inspect_status}

    def _write_dispatch_paused(self, coord_dir: Path, paused: bool, pause_merge: bool, reason: str, ts: float) -> None:
        coord_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "paused": bool(paused),
            "pause_merge": bool(pause_merge) if paused else False,
            "reason": reason,
            "paused_at": domain_lm.format_utc_z(ts) if paused else None,
            "by": "owner",
        }
        _write_json_atomic(coord_dir / dispatch_pause.DISPATCH_PAUSED_FILE, payload)

    def _refresh_project_view(self, entry: Mapping[str, Any], ts: float) -> dict[str, Any]:
        project = str(entry["project"])
        _, evaluated = self._evaluate_entry(entry, ts)
        if not readonly.ENABLED:
            store_lm.save_snapshot(project, evaluated, state_dir=self._state_dir, now=ts)
        with self._lock:
            rt = self._ensure_runtime_locked(project)
            rt["last_entry"] = dict(entry)
            rt["last_evaluated"] = evaluated
            view_obj = self._format_view(evaluated, rt["inspect_status"])
            self._views[project] = view_obj
            return dict(view_obj)

    def act(
        self,
        project: str,
        action: str,
        *,
        pause_merge: bool = False,
        reason_key: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Apply an owner monitor action (pause, resume, ignore, handover) to project."""
        if readonly.ENABLED:
            raise readonly.ReadOnlyRefused("只读实例，不做任何动作")
        entry = self._find_project_entry(project)
        if action not in ("pause", "resume", "ignore", "handover"):
            raise ValueError(f"unknown action: {action!r}")
        if not isinstance(pause_merge, bool):
            raise ValueError("pause_merge must be a boolean")
        if reason_key is not None and not isinstance(reason_key, str):
            raise ValueError("reason_key must be a string")

        ts = self._clock() if now is None else float(now)

        if action in ("pause", "resume"):
            checkout = Path(str(entry["checkout"])) if entry.get("checkout") else None
            coord_dir = _find_coord_dir(entry.get("coord_dir"), checkout)
            if coord_dir is None:
                raise ValueError(f"project {project} has no coord_dir")
            paused = action == "pause"
            eff_merge = bool(pause_merge) if paused else False
            self._write_dispatch_paused(coord_dir, paused, eff_merge, "owner_monitor", ts)
            self._refresh_project_view(entry, ts)
            return {
                "ok": True,
                "action": action,
                "project": project,
                "dispatch_paused": paused,
                "merge_paused": eff_merge,
            }

        if action == "ignore":
            store_lm.ignore_alert(project, reason_key, by="owner", now=ts, state_dir=self._state_dir)
            self._refresh_project_view(entry, ts)
            res: dict[str, Any] = {"ok": True, "action": "ignore", "project": project}
            if reason_key is not None:
                res["reason_key"] = reason_key
            return res

        # action == "handover"
        if self._handover is None:
            raise ValueError("handover runner unavailable")
        ho_res = self._handover.request_handover(project, reason="manual", now=ts)
        if not isinstance(ho_res, Mapping):
            ho_res = {"ok": bool(ho_res)}
        out: dict[str, Any] = {
            "ok": bool(ho_res.get("ok")),
            "action": "handover",
            "project": project,
        }
        if "status" in ho_res and ho_res["status"] is not None:
            out["status"] = str(ho_res["status"])
        if "error" in ho_res and ho_res["error"] is not None:
            out["error"] = str(ho_res["error"])
        return out
