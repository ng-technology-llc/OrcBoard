"""Worker and lead role and naming conventions."""

import json
import re

from common import lead_paths

# Agent names are not branch names. watcher.BRANCH_NUM reads the suffix of
# r149-2 as 2, so this deliberately uses its own pattern instead of reusing it.
_WORKER_NAME = re.compile(r"^(?:[a-z]+-)?([a-z]+)(\d+)(?:-\d+|[b-z])?$")
_OLD_LEAD_SUFFIX = re.compile(r"-old\d*$")

DEFAULT_ROLES_PATH = str(lead_paths.roles_json_path())
_ROLE_TAGS = {
    "implement": {"kind": "worker", "word": "实现"},
    "test-writer": {"kind": "worker", "word": "测试"},
    "fixer": {"kind": "worker", "word": "修复"},
    "merge-main": {"kind": "worker", "word": "合并"},
    "review": {"kind": "reviewer", "word": "评审"},
    "plan-review": {"kind": "reviewer", "word": "计划评审"},
    "judge": {"kind": "reviewer", "word": "评判"},
    "research": {"kind": "worker", "word": "调研"},
    "plan": {"kind": "worker", "word": "计划"},
    "prod-evidence": {"kind": "worker", "word": "取证"},
    "relay": {"kind": "process", "word": None},
}
_LEGACY_PREFIX_ROLES = {
    "tw": "test-writer", "t": "test-writer",
    "c": "implement", "x": "implement",
    "fx": "fixer", "f": "fixer",
    "rv": "review", "r": "review", "s": "research",
    "m": "merge-main",
    "n": "plan", "p": "plan-review", "j": "judge", "e": "prod-evidence", "q": "relay",
}


def is_lead_name(name):
    """Whether an agent is the current lead, excluding superseded -old panes."""
    name = str(name or "").strip()
    return name.startswith("lead-") and not _OLD_LEAD_SUFFIX.search(name)


def _role_letters(path=None):
    """Map configured worker letters to role keys, falling back in callers."""
    target = lead_paths.expand_user_path(path) if path is not None else lead_paths.roles_json_path()
    try:
        with open(target, encoding="utf-8") as f:
            roles = json.load(f).get("roles") or {}
        return {
            role["letter"]: key
            for key, role in roles.items()
            if isinstance(role, dict) and isinstance(role.get("letter"), str)
        }
    except (OSError, TypeError, ValueError, AttributeError):
        return {}


def _letter_role(prefix, letters):
    """The role a worker letter stands for: roles.json first, then the old table (#605)."""
    role = letters.get(prefix)
    if role not in _ROLE_TAGS:
        role = _LEGACY_PREFIX_ROLES.get(prefix)
    return role


def relay_letters(letters=None):
    """The letters whose window is a relay (接力) window, by the same lookup as _parse_worker_name, so the home page
    and 闲置资源 agree on them (#605)."""
    letters = _role_letters() if letters is None else letters
    return {letter for letter in set(letters) | set(_LEGACY_PREFIX_ROLES) if _letter_role(letter, letters) == "relay"}


def _parse_worker_name(name, letters=None):
    match = _WORKER_NAME.fullmatch(str(name or ""))
    if not match:
        return None
    prefix = match[1]
    letters = _role_letters() if letters is None else letters
    role = _letter_role(prefix, letters)
    if not role:
        return None
    return int(match[2]), role, prefix


def parse_worker_name(name):
    """Return (issue number, role) for an issue worker name, or None."""
    parsed = _parse_worker_name(name)
    if not parsed:
        return None
    tag = _ROLE_TAGS[parsed[1]]
    if tag["kind"] == "process":
        return None
    role = "review" if tag["kind"] == "reviewer" else "implement"
    return parsed[0], role


def _is_worker_window(name, named):
    """A named local agent that works on issues: not the lead, not a process window such as relay."""
    if not named or not name or is_lead_name(name):
        return False
    parsed = _parse_worker_name(name)
    return not (parsed and _ROLE_TAGS[parsed[1]]["kind"] == "process")


def worker_issue(agent, name, windows=None):
    """The issue a worker window is on, from what is recorded (#385): a dispatch record that names its pane or
    name; else its name; else the issue its branch is named for. windows is the watcher's per-pane finding.
    Window titles are never read: an agent writes them, and they often mention other issues."""
    found = (windows or {}).get(agent.get("pane_id")) or {}
    if found.get("record") is not None:
        return found["record"]
    parsed = parse_worker_name(name)
    if parsed:
        return parsed[0]
    return found.get("branch")
