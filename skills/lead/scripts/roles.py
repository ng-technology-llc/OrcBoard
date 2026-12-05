#!/usr/bin/env python3
"""Read lead's model-role table and emit Herdr launch fragments."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

# capacity.py sits beside this file. Put this directory first so the import works
# even when this file is loaded by path from another directory (wake.py does that).
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import _product  # noqa: E402
from orc.base import terminal  # noqa: E402
from orc.base.screen import find_trust_folder_dialog  # noqa: E402
import capacity  # noqa: E402
import coordfile  # noqa: E402


REQUIRED_ROLES = (
    "lead",
    "plan",
    "plan-review",
    "implement",
    "test-writer",
    "fixer",
    "review",
    "research",
    "prod-evidence",
    "merge-main",
    "relay",
)
SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_TABLE = SKILL_DIR / "roles.json"


def get_default_table_path() -> Path:
    env_override = os.environ.get("LEAD_ROLES_DEFAULT_TABLE")
    if env_override:
        return Path(env_override).expanduser().resolve()
    return DEFAULT_TABLE.resolve()


RISK_LEVELS = ("low", "normal", "high")
# Top-level settings a machine-local table may override on its own; a bad value
# is ignored with a warning and the default stays, so the rest of the file works.
LOCAL_TOP_LEVEL_KEYS = (
    "claude_usage_threshold",
    "max_working_workers",
    "check_budget",
    "github_quota_per_worker_hour",
)
# checkq.py's machine-wide budget (#884). An object here overrides only the keys it names.
CHECK_BUDGET_KEYS = (
    "reserve_system_gb",
    "reserve_sessions_gb",
    "reserve_cache_pct",
    "reserve_cores",
    "unseen_mem_gb",
    "unseen_cores",
)
CHECK_BUDGET_MESSAGE = (
    "'check_budget' must be null or an object of non-negative numbers "
    "(keys: " + ", ".join(CHECK_BUDGET_KEYS) + ")"
)
LOCAL_SECTION_KEYS = ("agents", "roles", "mode", "modes")
HISTORY_DIRECTORY = "roles-history"
HISTORY_FILE = "history.jsonl"
HISTORY_LIMIT = 100
NO_BACKUP = "无"
BACKUP_NAME = re.compile(r"^(\d{8}T\d{12}Z)(?:-(\d+))?\.json$")
SAVE_CLAUDE_REPLACEMENT = "deepseek-flash-max"
CLAUDE_FALLBACK_AGENTS = frozenset(("sonnet", "opus", "haiku"))
SAFE_ARGUMENT = re.compile(r"[A-Za-z0-9_@%+=:,./~-]+")
# Thinking effort levels per agent kind. Kinds not listed take no effort.
EFFORT_LEVELS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("minimal", "low", "medium", "high", "xhigh", "max"),
}
ALL_EFFORT_LEVELS = frozenset(("minimal", "low", "medium", "high", "xhigh", "max"))
CODEX_EFFORT_PREFIX = "model_reasoning_effort="
AGY_SWAP_LAUNCHER = "agy-swap-run"
# agent name, its definition, launch arguments, model ID, and the explicit effort or None
StaticChoice = tuple[str, dict[str, Any], list[str], str, Optional[str]]


class TableError(Exception):
    """The role table cannot serve the requested command."""

    def __init__(self, problems: list[str], sha256: str | None = None) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems
        self.sha256 = sha256


class LockBusyError(Exception):
    """Acquiring the local table write lock timed out."""


class HashConflictError(Exception):
    """The local table SHA256 does not match the expected SHA256."""

    def __init__(self, expected: str, actual: str) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"conflict: expected {expected} found {actual}")


def read_table(path: Path) -> dict[str, Any]:
    try:
        table = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise TableError([f"cannot read role table {path}: {error}"]) from error
    except json.JSONDecodeError as error:
        raise TableError([f"invalid JSON in role table {path}: {error}"]) from error
    if not isinstance(table, dict):
        raise TableError(["role table must be a JSON object"])
    return table


def risk_definition(
    definition: dict[str, Any], risk: str
) -> dict[str, Any]:
    """Return the role selection for one risk tier.

    A by_risk entry replaces the row's selection fields. Unless the entry sets
    its own tier, the tier follows the risk: high is strong, low and normal are
    flash. Risks without an entry keep the row exactly as written.
    """
    by_risk = definition.get("by_risk")
    if not isinstance(by_risk, dict):
        return definition
    entry = by_risk.get(risk)
    if not isinstance(entry, dict):
        return definition
    effective = json.loads(json.dumps(definition))
    effective.pop("by_risk", None)
    if "alternate" not in entry:
        effective.pop("alternate", None)
    # A tier that names another agent does not inherit the row's effort for it.
    if "use" in entry and "effort" not in entry:
        effective.pop("effort", None)
    effective.update(json.loads(json.dumps(entry)))
    if "tier" not in entry and effective.get("pool") == "account-pool":
        effective["tier"] = "strong" if risk == "high" else "flash"
    return effective


def effort_problem(
    prefix: str,
    agent_name: str,
    effort: Any,
    agents: dict[str, Any],
) -> str | None:
    """Return why an effort cannot be applied to an agent, or None when it can."""
    agent = agents.get(agent_name)
    if not isinstance(agent, dict):
        return None
    kind = agent.get("kind")
    levels = EFFORT_LEVELS.get(kind)
    if levels is None:
        return (
            f"{prefix} effort is not supported by agent {agent_name!r} "
            f"(kind {kind!r})"
        )
    if not isinstance(effort, str) or effort not in levels:
        return (
            f"{prefix} effort {effort!r} is not a valid level for agent "
            f"{agent_name!r} (kind {kind!r}); use one of {', '.join(levels)}"
        )
    return None


def choice_problems(prefix: str, choices: Any, agents: dict[str, Any]) -> list[str]:
    """Problems with a row's or tier's choices: AGENT or AGENT:LEVEL strings the table can run."""
    if not isinstance(choices, list) or not all(
        isinstance(item, str) and item for item in choices
    ):
        return [f"{prefix} choices must be a list of AGENT or AGENT:LEVEL strings"]
    problems: list[str] = []
    for item in choices:
        agent, level = split_agent_effort(item)
        if agent not in agents:
            problems.append(f"{prefix} choices references unknown agent {agent!r}")
        elif level is not None:
            problem = effort_problem(f"{prefix} choices {item!r}", agent, level, agents)
            if problem is not None:
                problems.append(problem)
    return problems


def validate_selection(
    prefix: str,
    definition: dict[str, Any],
    agents: dict[str, Any],
) -> list[str]:
    problems: list[str] = []
    use = definition.get("use")
    if not isinstance(use, str) or not use:
        problems.append(f"{prefix} use must be a non-empty string")
    elif use not in agents:
        problems.append(f"{prefix} use references unknown agent {use!r}")
    if definition.get("effort") is not None and isinstance(use, str) and use:
        problem = effort_problem(prefix, use, definition["effort"], agents)
        if problem is not None:
            problems.append(problem)

    fallback = definition.get("fallback")
    if not isinstance(fallback, list):
        problems.append(f"{prefix} fallback must be a list")
        return problems

    for item in fallback:
        if isinstance(item, str):
            if item not in agents:
                problems.append(
                    f"{prefix} fallback references unknown agent {item!r}"
                )
        elif isinstance(item, dict):
            if item.get("pool") == "account-pool":
                if item.get("effort") is not None:
                    problems.append(f"{prefix} fallback pool cannot set effort")
                continue
            agent = item.get("agent")
            if not isinstance(agent, str) or not agent:
                problems.append(f"{prefix} fallback object must name an agent")
            elif agent not in agents:
                problems.append(
                    f"{prefix} fallback references unknown agent {agent!r}"
                )
            elif item.get("effort") is not None:
                problem = effort_problem(
                    f"{prefix} fallback {agent!r}", agent, item["effort"], agents
                )
                if problem is not None:
                    problems.append(problem)
            item_model = item.get("model")
            if item_model is not None and (
                not isinstance(item_model, str) or not item_model
            ):
                problems.append(
                    f"{prefix} fallback model must be a non-empty string"
                )
            if item.get("pool") is not None:
                problems.append(f"{prefix} fallback pool must be 'account-pool'")
        else:
            problems.append(f"{prefix} fallback item must be a string or object")

    pool = definition.get("pool")
    if pool is not None and pool != "account-pool":
        problems.append(f"{prefix} pool must be 'account-pool'")
    role_model = definition.get("model")
    if role_model is not None and (
        not isinstance(role_model, str) or not role_model
    ):
        problems.append(f"{prefix} model must be a non-empty string")
    if "alternate" in definition:
        alternate = definition.get("alternate")
        if not isinstance(alternate, str) or not alternate:
            problems.append(f"{prefix} alternate must be a non-empty string")
        elif alternate not in agents:
            problems.append(
                f"{prefix} alternate references unknown agent {alternate!r}"
            )
    if "choices" in definition:
        problems.extend(choice_problems(prefix, definition["choices"], agents))
    return problems


USAGE_THRESHOLD_OFF = "off"
# Threshold used when the usage gate is off: no reading reaches it.
USAGE_GATE_OFF_THRESHOLD = float("inf")


def usage_threshold(table: dict[str, Any]) -> float:
    """The 5h usage threshold from the table; "off" switches the usage gate off."""
    raw_threshold = table.get("claude_usage_threshold", 70)
    if isinstance(raw_threshold, str) and raw_threshold == USAGE_THRESHOLD_OFF:
        return USAGE_GATE_OFF_THRESHOLD
    try:
        return float(raw_threshold)
    except (ValueError, TypeError):
        return 70.0


def usage_gate_is_off(threshold: float) -> bool:
    return threshold == USAGE_GATE_OFF_THRESHOLD


def top_level_problem(key: str, value: Any) -> str | None:
    """Return why a top-level setting is invalid, or None when it is valid."""
    if key == "claude_usage_threshold":
        if value == USAGE_THRESHOLD_OFF and isinstance(value, str):
            return None
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not (0 <= value <= 100)
        ):
            return (
                "'claude_usage_threshold' must be a number between 0 and 100 "
                f"or \"{USAGE_THRESHOLD_OFF}\""
            )
    elif key == "max_working_workers":
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 1
        ):
            return "'max_working_workers' must be a positive integer or null"
    elif key == "check_budget":
        return check_budget_problem(value)
    elif key == "github_quota_per_worker_hour":
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or value <= 0
        ):
            return "'github_quota_per_worker_hour' must be a positive number"
    return None


def check_budget_problem(value: Any) -> str | None:
    """Return why a check_budget value is invalid; a partial object is checked key by key."""
    if value is None:
        return None
    if not isinstance(value, dict):
        return CHECK_BUDGET_MESSAGE
    for key, item in value.items():
        if key not in CHECK_BUDGET_KEYS:
            return CHECK_BUDGET_MESSAGE
        if (
            not isinstance(item, (int, float))
            or isinstance(item, bool)
            or item < 0
        ):
            return CHECK_BUDGET_MESSAGE
        if key == "reserve_cache_pct" and item > 50:
            return CHECK_BUDGET_MESSAGE
        if key in ("unseen_mem_gb", "unseen_cores") and item <= 0:
            return CHECK_BUDGET_MESSAGE
    return None


def local_top_level_settings(
    base_table: dict[str, Any], local_data: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Split the machine-local top-level keys into accepted values and warnings."""
    accepted: dict[str, Any] = {}
    warnings: list[str] = []
    for key, value in local_data.items():
        if key in LOCAL_SECTION_KEYS:
            continue
        if key not in LOCAL_TOP_LEVEL_KEYS:
            warnings.append(
                f"warning: roles.local.json key {key} is not supported, ignored"
            )
            continue
        problem = top_level_problem(key, value)
        if problem is None:
            accepted[key] = value
            continue
        default = json.dumps(base_table.get(key), ensure_ascii=False)
        warnings.append(
            f"warning: roles.local.json {key}={json.dumps(value, ensure_ascii=False)} "
            f"ignored: {problem}; using {default}"
        )
    return accepted, warnings


def validate_table(
    table: dict[str, Any], table_path: Path | None = None
) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    warnings: list[str] = []
    agents = table.get("agents")
    roles = table.get("roles")

    if not isinstance(agents, dict):
        problems.append("'agents' must be an object")
        agents = {}
    if not isinstance(roles, dict):
        problems.append("'roles' must be an object")
        roles = {}

    for key in LOCAL_TOP_LEVEL_KEYS:
        value = table.get(key)
        problem = None if value is None else top_level_problem(key, value)
        if problem is not None:
            problems.append(problem)
    budget = table.get("check_budget")
    if isinstance(budget, dict) and any(key not in budget for key in CHECK_BUDGET_KEYS):
        problems.append(CHECK_BUDGET_MESSAGE)

    for name, agent in agents.items():
        if not isinstance(agent, dict):
            problems.append(f"agent {name!r} must be an object")
            continue
        kind = agent.get("kind")
        args = agent.get("args")
        family = agent.get("family")
        if not isinstance(kind, str) or not kind:
            problems.append(f"agent {name!r} kind must be a non-empty string")
        if not isinstance(args, list) or not all(
            isinstance(argument, str) for argument in args
        ):
            problems.append(f"agent {name!r} args must be a list of strings")
        elif kind == "codex" and "-m" in args:
            model_index = args.index("-m")
            if model_index + 1 >= len(args) or not args[model_index + 1]:
                problems.append(f"agent {name!r} codex -m must name a model")
        if not isinstance(family, str) or not family:
            problems.append(f"agent {name!r} family must be a non-empty string")
        if "launcher" in agent and (
            agent.get("launcher") != AGY_SWAP_LAUNCHER or kind != "agy"
        ):
            problems.append(
                f'agent {name!r} launcher must be "{AGY_SWAP_LAUNCHER}" on an agy agent'
            )

    for role in REQUIRED_ROLES:
        if role not in roles:
            problems.append(f"missing role {role!r}")
    for role in roles:
        if role not in REQUIRED_ROLES:
            problems.append(f"unknown role {role!r} in roles")

    briefs_dir = (table_path or DEFAULT_TABLE).parent / "briefs"
    seen_letters: dict[str, str] = {}

    for role, definition in roles.items():
        if not isinstance(definition, dict):
            problems.append(f"role {role!r} must be an object")
            continue

        if role != "lead":
            letter = definition.get("letter")
            if not letter:
                problems.append(f"role {role!r} missing letter")
            elif not isinstance(letter, str) or len(letter) != 1 or not letter.isalpha():
                problems.append(
                    f"role {role!r} letter must be a single letter, got {letter!r}"
                )
            elif letter in seen_letters:
                problems.append(
                    f"duplicate letter {letter!r} in {role!r} and {seen_letters[letter]!r}"
                )
            else:
                seen_letters[letter] = role

        if role not in ("lead", "relay"):
            brief_file = briefs_dir / f"{role}.md"
            if not brief_file.is_file():
                problems.append(f"role {role!r} missing brief 'briefs/{role}.md'")

        # The lead's effort comes from its agent definition, and process roles take none.
        effort_in_tiers = isinstance(definition.get("by_risk"), dict) and any(
            isinstance(entry, dict) and "effort" in entry
            for entry in definition["by_risk"].values()
        )
        if role == "lead" and ("effort" in definition or effort_in_tiers):
            problems.append(
                "role 'lead' cannot set effort; the lead's effort comes from its agent definition"
            )
        choices_in_tiers = isinstance(definition.get("by_risk"), dict) and any(
            isinstance(entry, dict) and "choices" in entry
            for entry in definition["by_risk"].values()
        )
        if role == "lead" and ("choices" in definition or choices_in_tiers):
            problems.append("role 'lead' cannot set choices; the lead is never picked per ticket")
        if definition.get("kind") == "process":
            if "effort" in definition:
                problems.append(f"role {role!r} process roles cannot set effort")
            if "by_risk" in definition:
                problems.append(f"role {role!r} process roles cannot use by_risk")
            if "alternate" in definition:
                problems.append(f"role {role!r} process roles cannot use alternate")
            if "choices" in definition:
                problems.append(f"role {role!r} process roles cannot set choices")
            continue

        use = definition.get("use")
        if not isinstance(use, str) or not use:
            problems.append(f"role {role!r} use must be a non-empty string")
        elif use not in agents:
            problems.append(f"role {role!r} use references unknown agent {use!r}")
        elif role == "lead":
            lead_agent = agents[use]
            if isinstance(lead_agent, dict):
                lead_kind = lead_agent.get("kind")
                if lead_kind not in {"claude", "codex"}:
                    problems.append(
                        "lead must use a Claude Code or Codex agent "
                        "(kind 'claude' or 'codex')"
                    )
                lead_args = lead_agent.get("args")
                if isinstance(lead_args, list):
                    if (
                        lead_kind == "claude"
                        and "--model" not in lead_args
                    ):
                        problems.append("lead agent must pass --model")
                    if (
                        lead_kind == "claude"
                        and "--effort" not in lead_args
                    ):
                        problems.append("lead agent must pass --effort")
                    if (
                        lead_kind == "codex"
                        and not definition.get("model")
                        and "-m" not in lead_args
                        and "--model" not in lead_args
                    ):
                        problems.append("Codex lead agent must name a model")

        problems.extend(validate_selection(f"role {role!r}", definition, agents))

        by_risk = definition.get("by_risk")
        if by_risk is not None:
            if not isinstance(by_risk, dict):
                problems.append(f"role {role!r} by_risk must be an object")
            else:
                for risk, entry in by_risk.items():
                    if risk not in RISK_LEVELS:
                        problems.append(
                            f"role {role!r} has unknown risk {risk!r} in by_risk"
                        )
                        continue
                    if not isinstance(entry, dict):
                        problems.append(
                            f"role {role!r} risk {risk!r} must be an object"
                        )
                        continue
                    effective = risk_definition(definition, risk)
                    problems.extend(
                        validate_selection(
                            f"role {role!r} risk {risk!r}", effective, agents
                        )
                    )

    if "implement" in roles and "test-writer" in roles:
        implement = roles["implement"]
        test_writer = roles["test-writer"]
        if isinstance(implement, dict) and isinstance(test_writer, dict):
            implement_agent = implement.get("use")
            test_writer_agent = test_writer.get("use")
            if (
                isinstance(implement_agent, str)
                and isinstance(test_writer_agent, str)
                and implement_agent in agents
                and test_writer_agent in agents
            ):
                implement_kind = agents[implement_agent]
                test_writer_kind = agents[test_writer_agent]
                if (
                    isinstance(implement_kind, dict)
                    and isinstance(test_writer_kind, dict)
                    and implement_kind.get("kind") == "codex"
                    and test_writer_kind.get("kind") == "codex"
                ):
                    warnings.append(
                        "test-writer and implement are both Codex; "
                        "必须是全新会话，绝不是候选之一"
                    )

    return problems, warnings


def get_local_table_path() -> Path:
    env_override = os.environ.get("LEAD_ROLES_LOCAL")
    if env_override:
        return Path(env_override).expanduser()
    return Path.home() / ".config" / "lead" / "roles.local.json"


def get_local_lock_path() -> Path:
    local_path = get_local_table_path()
    return local_path.parent / f"{local_path.name}.lock"


def current_local_table_sha() -> str:
    local_path = get_local_table_path()
    if local_path.is_file():
        try:
            return hashlib.sha256(local_path.read_bytes()).hexdigest()
        except OSError as error:
            raise TableError([f"cannot read role table {local_path}: {error}"]) from error
    return "none"


@contextmanager
def local_table_write_lock(expect_sha256: str | None = None) -> Any:
    local_path = get_local_table_path()
    local_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = get_local_lock_path()
    timeout = float(os.environ.get("LEAD_ROLES_LOCK_TIMEOUT_SECONDS", "10.0"))
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    timeout_str = f"{int(timeout)}s" if timeout.is_integer() else f"{timeout:g}s"
                    raise LockBusyError(
                        f"busy: lock on {lock_path.name} timed out after {timeout_str}"
                    )
                time.sleep(0.05)
        if expect_sha256 is not None:
            current_sha = current_local_table_sha()
            if expect_sha256.lower() != current_sha.lower():
                raise HashConflictError(expect_sha256, current_sha)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def load_local_table_raw(
    local_path: Path,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        if not local_path.is_file():
            return None, None
    except OSError as error:
        raise TableError([f"cannot read role table {local_path}: {error}"]) from error

    try:
        raw_bytes = local_path.read_bytes()
    except OSError as error:
        raise TableError([f"cannot read role table {local_path}: {error}"]) from error

    sha = hashlib.sha256(raw_bytes).hexdigest()

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise TableError(
            [f"cannot decode role table {local_path}: {error}"], sha256=sha
        ) from error

    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise TableError([f"invalid JSON: {error}"], sha256=sha) from error

    if not isinstance(data, dict):
        raise TableError(["role table must be a JSON object"], sha256=sha)
    if "roles" in data and not isinstance(data["roles"], dict):
        raise TableError(["'roles' must be an object"], sha256=sha)
    if "agents" in data and not isinstance(data["agents"], dict):
        raise TableError(["'agents' must be an object"], sha256=sha)
    if "modes" in data and not isinstance(data["modes"], dict):
        raise TableError(["'modes' must be an object"], sha256=sha)
    if "modes" in data:
        for name, mode in data["modes"].items():
            if not isinstance(name, str) or not name:
                raise TableError(["'modes' keys must be non-empty strings"], sha256=sha)
            if not isinstance(mode, dict):
                raise TableError([f"mode {name!r} must be an object"], sha256=sha)
            for section in ("agents", "roles"):
                if section in mode and not isinstance(mode[section], dict):
                    raise TableError(
                        [f"mode {name!r} {section!r} must be an object"], sha256=sha
                    )
    if "mode" in data and (
        not isinstance(data["mode"], str) or not data["mode"].strip()
    ):
        raise TableError(["'mode' must be a non-empty string"], sha256=sha)

    return data, sha


def load_local_table(local_path: Path) -> dict[str, Any] | None:
    data, _ = load_local_table_raw(local_path)
    return data


def merge_by_risk(existing: Any, override: Any) -> dict[str, Any] | None:
    """Merge risk entries one level deep so a low override keeps high intact."""
    if not isinstance(existing, dict) or not isinstance(override, dict):
        return None
    merged = json.loads(json.dumps(existing))
    for risk, entry in override.items():
        if isinstance(merged.get(risk), dict) and isinstance(entry, dict):
            merged[risk].update(json.loads(json.dumps(entry)))
        else:
            merged[risk] = json.loads(json.dumps(entry))
    return merged


def apply_override_document(
    table: dict[str, Any], override: dict[str, Any]
) -> None:
    if "agents" in override and isinstance(override["agents"], dict):
        merged_agents = table.setdefault("agents", {})
        if isinstance(merged_agents, dict):
            for name, agent_override in override["agents"].items():
                if isinstance(agent_override, dict) and isinstance(
                    merged_agents.get(name), dict
                ):
                    merged_agents[name].update(
                        json.loads(json.dumps(agent_override))
                    )
                else:
                    merged_agents[name] = json.loads(json.dumps(agent_override))

    if "roles" in override and isinstance(override["roles"], dict):
        merged_roles = table.setdefault("roles", {})
        if isinstance(merged_roles, dict):
            for name, role_override in override["roles"].items():
                if isinstance(role_override, dict) and isinstance(
                    merged_roles.get(name), dict
                ):
                    selected_agent = table.get("agents", {}).get(
                        role_override.get("use")
                    )
                    if (
                        isinstance(selected_agent, dict)
                        and selected_agent.get("kind") != "agy"
                    ):
                        if "pool" not in role_override:
                            merged_roles[name].pop("pool", None)
                        if "model" not in role_override:
                            merged_roles[name].pop("model", None)
                    # A local change of agent drops the default effort unless it sets one.
                    if (
                        "use" in role_override
                        and role_override["use"] != merged_roles[name].get("use")
                        and "effort" not in role_override
                    ):
                        merged_roles[name].pop("effort", None)
                    if role_override.get("pool") is None and "pool" in role_override:
                        merged_roles[name].pop("pool", None)
                    merged_by_risk = merge_by_risk(
                        merged_roles[name].get("by_risk"),
                        role_override.get("by_risk"),
                    )
                    merged_roles[name].update(json.loads(json.dumps(role_override)))
                    if "alternate" not in role_override or role_override.get("alternate") is None:
                        merged_roles[name].pop("alternate", None)
                    if merged_by_risk is not None:
                        merged_roles[name]["by_risk"] = merged_by_risk
                else:
                    merged_roles[name] = json.loads(json.dumps(role_override))


def save_claude_mode_override(table: dict[str, Any]) -> dict[str, Any]:
    roles = table.get("roles")
    agents = table.get("agents")
    if not isinstance(roles, dict) or not isinstance(agents, dict):
        return {}

    def replace_claude_fallbacks(selection: dict[str, Any]) -> list[Any] | None:
        fallback = selection.get("fallback")
        if not isinstance(fallback, list) or not fallback:
            return None
        replaced: list[Any] = []
        changed = False
        for item in fallback:
            is_claude = (
                isinstance(item, str)
                and (
                    item in CLAUDE_FALLBACK_AGENTS
                    or agents.get(item, {}).get("kind") == "claude"
                )
            )
            replacement = SAVE_CLAUDE_REPLACEMENT if is_claude else item
            if replacement != item:
                changed = True
            if replacement not in replaced:
                replaced.append(replacement)
        return replaced if changed else None

    overrides: dict[str, Any] = {}
    for role_name, definition in roles.items():
        if not isinstance(definition, dict):
            continue
        role_override: dict[str, Any] = {}
        replaced = replace_claude_fallbacks(definition)
        if replaced is not None:
            role_override["fallback"] = replaced
        by_risk = definition.get("by_risk")
        if isinstance(by_risk, dict):
            risk_overrides: dict[str, Any] = {}
            for risk, entry in by_risk.items():
                if not isinstance(entry, dict):
                    continue
                replaced = replace_claude_fallbacks(entry)
                if replaced is not None:
                    risk_overrides[risk] = {"fallback": replaced}
            if risk_overrides:
                role_override["by_risk"] = risk_overrides
        if role_override:
            overrides[role_name] = role_override

    return {"roles": overrides} if overrides else {}


def drop_unknown_roles(
    base_table: dict[str, Any], local_data: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Copy the local table without the roles the default table lacks, and name them.

    A role deleted from the default table may still sit in a machine's local
    table; it must not cost that machine its other settings (#2815).
    """
    known = base_table["roles"]
    dropped: list[str] = []

    def without_unknown(document: Any) -> Any:
        if not isinstance(document, dict) or not isinstance(document.get("roles"), dict):
            return document
        kept = {}
        for name, row in document["roles"].items():
            if name in known:
                kept[name] = row
            elif name not in dropped:
                dropped.append(name)
        return {**document, "roles": kept}

    cleaned = without_unknown(local_data)
    if isinstance(cleaned.get("modes"), dict):
        cleaned = {
            **cleaned,
            "modes": {name: without_unknown(mode) for name, mode in cleaned["modes"].items()},
        }
    return cleaned, dropped


def merge_table_override(
    base_table: dict[str, Any], local_data: dict[str, Any]
) -> tuple[dict[str, Any], set[str]]:
    local_data, _ = drop_unknown_roles(base_table, local_data)
    merged = json.loads(json.dumps(base_table))
    overridden_roles: set[str] = set()
    overridden_agent_args: set[str] = set()
    direct_agents = local_data.get("agents", {})
    if isinstance(direct_agents, dict):
        for name, agent_override in direct_agents.items():
            if isinstance(agent_override, dict) and "args" in agent_override:
                overridden_agent_args.add(name)
    direct_agents = {
        "agents": direct_agents,
    }
    apply_override_document(merged, direct_agents)
    direct_roles = {"roles": local_data.get("roles", {})}
    direct_role_names = local_data.get("roles", {})
    if isinstance(direct_role_names, dict):
        overridden_roles.update(direct_role_names)
    apply_override_document(merged, direct_roles)

    active_mode = local_data.get("mode", "default")
    modes = local_data.get("modes", {})
    if active_mode != "default":
        if active_mode == "save-claude" and active_mode not in modes:
            mode_override = save_claude_mode_override(merged)
        elif active_mode in modes:
            mode_override = modes[active_mode]
        else:
            raise TableError([f"unknown mode {active_mode!r}"])
        mode_roles = mode_override.get("roles", {})
        if isinstance(mode_roles, dict):
            overridden_roles.update(mode_roles)
        mode_agents = mode_override.get("agents", {})
        if isinstance(mode_agents, dict):
            for name, agent_override in mode_agents.items():
                if isinstance(agent_override, dict) and "args" in agent_override:
                    overridden_agent_args.add(name)
        apply_override_document(merged, mode_override)

    accepted, _ = local_top_level_settings(base_table, local_data)
    top_level_sources: dict[str, str] = {}
    for key, value in accepted.items():
        base_value = base_table.get(key)
        if key == "check_budget" and isinstance(value, dict) and isinstance(base_value, dict):
            # An object overrides only the keys it names; the rest keep the table's values.
            value = {**base_value, **value}
        merged[key] = value
        top_level_sources[key] = "local"
    if "max_working_workers" in accepted:
        merged["_max_working_source"] = "local"
    merged["_top_level_source"] = top_level_sources

    merged["_local_agent_args"] = overridden_agent_args
    return merged, overridden_roles


def valid_table(path: Path) -> tuple[dict[str, Any], list[str]]:
    table = read_table(path)
    problems, warnings = validate_table(table, table_path=path)
    if problems:
        raise TableError(problems)

    local_path = get_local_table_path()
    try:
        local_data, local_sha = load_local_table_raw(local_path)
    except TableError as error:
        reason = "; ".join(error.problems)
        print(f"warning: roles.local.json ignored: {reason}", file=sys.stderr)
        table["_local_error"] = reason
        table["_local_sha256"] = error.sha256
        return table, warnings

    if local_data is None:
        table["_local_sha256"] = None
        return table, warnings

    table["_local_sha256"] = local_sha
    _, top_level_warnings = local_top_level_settings(table, local_data)
    for line in top_level_warnings:
        print(line, file=sys.stderr)
    _, unknown_roles = drop_unknown_roles(table, local_data)
    for role in unknown_roles:
        print(
            f"warning: roles.local.json role {role!r} is not in the default table, ignored",
            file=sys.stderr,
        )
    merged_table, overridden_roles = merge_table_override(table, local_data)
    merged_problems, merged_warnings = validate_table(merged_table, table_path=path)
    if merged_problems:
        reason = "; ".join(merged_problems)
        print(f"warning: roles.local.json ignored: {reason}", file=sys.stderr)
        table["_local_error"] = reason
        table["_local_sha256"] = local_sha
        return table, warnings

    merged_table["_local_active"] = True
    merged_table["_overridden_roles"] = overridden_roles
    merged_table["_local_mode"] = local_data.get("mode", "default")
    merged_table["_local_mode_source"] = "local" if "mode" in local_data else "default"
    merged_table["_local_sha256"] = local_sha
    return merged_table, merged_warnings


def write_local_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(content)
        temporary.chmod(0o600)
        os.replace(temporary, path)
    except OSError as error:
        raise TableError([f"cannot write role table {path}: {error}"]) from error
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def write_local_table(path: Path, data: dict[str, Any]) -> None:
    write_local_bytes(
        path,
        (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )


def history_dir() -> Path:
    return get_local_table_path().parent / HISTORY_DIRECTORY


def read_history() -> list[dict[str, Any]]:
    path = history_dir() / HISTORY_FILE
    try:
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise TableError([f"cannot read role history {path}: {error}"]) from error
    records: list[dict[str, Any]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and isinstance(record.get("at"), str):
            records.append(record)
    return records


def new_backup_stamp(directory: Path, taken: set[str]) -> str:
    base = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    stamp, number = base, 1
    while stamp in taken or (directory / f"{stamp}.json").exists():
        number += 1
        stamp = f"{base}-{number}"
    return stamp


def prune_backups(directory: Path) -> None:
    """Keep the newest HISTORY_LIMIT backups; only files named by this module are touched."""
    found: list[tuple[str, int, Path]] = []
    for entry in directory.iterdir():
        match = BACKUP_NAME.match(entry.name)
        if match and entry.is_file():
            found.append((match.group(1), int(match.group(2) or 1), entry))
    found.sort(key=lambda item: (item[0], item[1]))
    for _, _, path in found[: max(0, len(found) - HISTORY_LIMIT)]:
        try:
            path.unlink()
        except OSError:
            pass


def snapshot_local_table(command: str, sha256: str | None = None) -> None:
    """Save the current machine-local table before a write, then log the command."""
    local_path = get_local_table_path()
    directory = history_dir()
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        taken = {str(record["at"]) for record in read_history()}
        stamp = new_backup_stamp(directory, taken)
        if local_path.is_file():
            write_local_bytes(directory / f"{stamp}.json", local_path.read_bytes())
            backup = f"{stamp}.json"
        else:
            backup = NO_BACKUP
        line = json.dumps(
            {
                "at": stamp,
                "command": command,
                "backup": backup,
                "sha256": sha256,
            },
            ensure_ascii=False,
        )
        descriptor = os.open(
            directory / HISTORY_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600
        )
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as error:
        raise TableError([f"cannot write role history {directory}: {error}"]) from error
    prune_backups(directory)


def save_and_snapshot_local(
    local_path: Path, local_data: dict[str, Any] | None, command_text: str
) -> None:
    if local_data is None:
        snapshot_local_table(command_text, sha256=None)
        try:
            local_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise TableError([f"cannot remove role table {local_path}: {error}"]) from error
    else:
        content = (json.dumps(local_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        sha256 = hashlib.sha256(content).hexdigest()
        snapshot_local_table(command_text, sha256=sha256)
        write_local_bytes(local_path, content)


def command_history(options: argparse.Namespace) -> int:
    if options.limit < 1:
        print("history: --limit must be at least 1", file=sys.stderr)
        return 2
    records = read_history()
    if getattr(options, "json", False):
        if not records:
            print("[]")
            return 0
        items = []
        for record in reversed(records[-options.limit :]):
            item: dict[str, Any] = {
                "at": record["at"],
                "command": record.get("command", ""),
            }
            if "sha256" in record:
                item["sha256"] = record["sha256"]
            if "backup" in record:
                item["backup"] = record["backup"]
            items.append(item)
        print(json.dumps(items, ensure_ascii=False, sort_keys=True))
        return 0
    if not records:
        print("history: none")
        return 0
    for record in reversed(records[-options.limit :]):
        print(f"{record['at']} {record.get('command', '')}")
    return 0


def command_restore(options: argparse.Namespace) -> int:
    matches = [record for record in read_history() if record["at"] == options.stamp]
    if not matches:
        print(f"unknown backup {options.stamp}", file=sys.stderr)
        return 2
    backup = matches[-1].get("backup")
    content: bytes | None = None
    if backup != NO_BACKUP:
        backup_path = history_dir() / str(backup)
        try:
            content = backup_path.read_bytes()
        except OSError:
            print(f"backup {options.stamp} no longer exists", file=sys.stderr)
            return 2
        try:
            data = json.loads(content)
        except json.JSONDecodeError as error:
            raise TableError([f"backup {options.stamp} is not valid JSON: {error}"]) from error
        if not isinstance(data, dict):
            raise TableError([f"backup {options.stamp} must be a JSON object"])
        base_table, _ = read_valid_base_table(options.table)
        validate_merged_candidate(base_table, data, options.table)

    local_path = get_local_table_path()
    with local_table_write_lock(getattr(options, "expect_sha256", None)):
        if content is None:
            snapshot_local_table(options.command_text, sha256=None)
            try:
                local_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                raise TableError([f"cannot remove role table {local_path}: {error}"]) from error
        else:
            sha256 = hashlib.sha256(content).hexdigest()
            snapshot_local_table(options.command_text, sha256=sha256)
            write_local_bytes(local_path, content)
        print(f"restored: {options.stamp}")
        return 0


def quote_argument(argument: str) -> str:
    if SAFE_ARGUMENT.fullmatch(argument):
        return argument
    return shlex.quote(argument)


def expand_home_argument(argument: str) -> str:
    return _product.expand_skill_arg(argument, skill_dir=SKILL_DIR)


def argument_value(arguments: list[str], *flags: str) -> str | None:
    for flag in flags:
        prefix = f"{flag}="
        for index, argument in enumerate(arguments):
            if argument == flag:
                if index + 1 < len(arguments):
                    return arguments[index + 1]
                break
            if argument.startswith(prefix):
                return argument[len(prefix):]
    return None


def candidate_agent(item: Any) -> str | None:
    if isinstance(item, str):
        return item
    if isinstance(item, dict) and isinstance(item.get("agent"), str):
        return item["agent"]
    return None


def candidate_model(item: Any) -> str | None:
    if isinstance(item, dict):
        model = item.get("model")
        return model if isinstance(model, str) and model else None
    return None


def candidate_effort(
    definition: dict[str, Any], candidate: Any, index: int
) -> str | None:
    """The effort a candidate asks for: the row's for the first, its own for an object."""
    if index == 0:
        effort = definition.get("effort")
    elif isinstance(candidate, dict):
        effort = candidate.get("effort")
    else:
        return None
    return effort if isinstance(effort, str) and effort else None


def split_agent_effort(text: str) -> tuple[str, str | None]:
    """Split AGENT[:LEVEL] at its last colon. Agent names never contain a colon."""
    if ":" not in text:
        return text, None
    agent, _, level = text.rpartition(":")
    return agent, level


def apply_effort(agent: dict[str, Any], args: list[str], effort: str) -> list[str]:
    """Write one effort level into an agent's arguments, replacing any existing one.

    claude takes `--effort <level>`; codex takes `-c model_reasoning_effort="<level>"`.
    Other kinds take no effort, so their arguments come back unchanged.
    """
    kind = agent.get("kind")
    result = list(args)
    if kind == "claude":
        for index, argument in enumerate(result):
            if argument == "--effort":
                if index + 1 < len(result):
                    result[index + 1] = effort
                else:
                    result.append(effort)
                return result
            if argument.startswith("--effort="):
                result[index] = f"--effort={effort}"
                return result
        result.extend(["--effort", effort])
        return result
    if kind == "codex":
        value = f'{CODEX_EFFORT_PREFIX}"{effort}"'
        for index, argument in enumerate(result):
            if index > 0 and result[index - 1] == "-c" and argument.startswith(
                CODEX_EFFORT_PREFIX
            ):
                result[index] = value
                return result
        result[0:0] = ["-c", value]
    return result


def codex_home() -> Path:
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


# A scalar assignment this script never reads: `timeout_ms = 5000`,
# `sandbox_mode = 'workspace-write'`, `trust_level = true`, `args = [...]`.
SCALAR_CONFIG_VALUE = re.compile(
    r"""
    [A-Za-z0-9_-]+\s*=\s*
    (?:
        -?\d+(?:\.\d+)?        # integer or float
        | true|false             # boolean
        | '([^'\\]|\\.)*'       # TOML literal string
        | \[[^\]]*\]             # inline array
    )
    \s*(?:\#.*)?
    """,
    re.VERBOSE,
)


def parse_codex_config_text(text: str) -> dict[str, Any]:
    """The subset of a Codex config this script reads, without tomllib.

    Raises ValueError on a line that is neither a section header nor a value
    assignment, so a malformed profile is reported rather than silently read as
    an empty override. Callers that must not fail call
    ``read_codex_config(..., strict=False)`` instead.
    """
    config: dict[str, Any] = {}
    current: dict[str, Any] = config
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = re.fullmatch(r"\[([^\]]+)\]", line)
        if header:
            current = config
            for part in header.group(1).split("."):
                key = part.strip().strip('"')
                child = current.get(key)
                if not isinstance(child, dict):
                    child = {}
                    current[key] = child
                current = child
            continue
        pair = re.fullmatch(
            r'([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"\s*(?:#.*)?', line
        )
        if pair:
            current[pair.group(1)] = pair.group(2)
            continue
        if SCALAR_CONFIG_VALUE.fullmatch(line):
            continue
        raise ValueError(f"unsupported config line: {line[:40]}")
    return config


def parse_codex_config_text_lenient(text: str) -> dict[str, Any]:
    """Read what is understood and skip every line that is not."""
    config: dict[str, Any] = {}
    current: dict[str, Any] = config
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        header = re.fullmatch(r"\[([^\]]+)\]", line)
        if header:
            current = config
            for part in header.group(1).split("."):
                key = part.strip().strip('"')
                child = current.get(key)
                if not isinstance(child, dict):
                    child = {}
                    current[key] = child
                current = child
            continue
        pair = re.fullmatch(
            r'([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"\s*(?:#.*)?', line
        )
        if pair:
            current[pair.group(1)] = pair.group(2)
    return config


def read_codex_config(
    path: Path, strict: bool = True
) -> dict[str, Any] | None:
    """One Codex config file, or None when it cannot be read or parsed.

    ``strict=False`` skips lines the fallback parser cannot read instead of
    failing the whole file, which is what the model path always did.
    """
    try:
        import tomllib
    except ImportError:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        try:
            return parse_codex_config_text(text)
        except ValueError:
            if strict:
                return None
            return parse_codex_config_text_lenient(text)
    try:
        with path.open("rb") as config_file:
            config = tomllib.load(config_file)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return None
    return config if isinstance(config, dict) else None


def codex_config_model() -> str | None:
    model = (read_codex_config(codex_home() / "config.toml", strict=False) or {}).get(
        "model"
    )
    return model if isinstance(model, str) and model else None


def agent_model(agent: dict[str, Any], arguments: list[str] | None = None) -> str:
    args = list(arguments if arguments is not None else agent.get("args", []))
    model = argument_value(args, "-m", "--model")
    if model:
        return model
    if agent.get("kind") == "codex":
        return codex_config_model() or "none"
    return "none"


def model_display(model_id: str) -> str:
    name = model_id.removeprefix("claude-")
    parts = [part for part in name.split("-") if part]
    if len(parts) >= 2 and parts[0].isalpha():
        family = parts[0].capitalize()
        version = ".".join(parts[1:])
        return f"{family} {version}"
    return model_id


def lead_session_candidates(
    table: dict[str, Any],
) -> list[tuple[str, str, str, str, str]]:
    """Every usable lead candidate as (agent, kind, model, effort, display)."""
    definition = table["roles"]["lead"]
    agents = table["agents"]
    candidates: list[Any] = [definition["use"], *definition.get("fallback", [])]
    values: list[tuple[str, str, str, str, str]] = []
    for index, candidate in enumerate(candidates):
        candidate_model: str | None = None
        if isinstance(candidate, str):
            agent_name = candidate
        elif (
            isinstance(candidate, dict)
            and isinstance(candidate.get("agent"), str)
        ):
            agent_name = candidate["agent"]
            raw_model = candidate.get("model")
            if isinstance(raw_model, str) and raw_model:
                candidate_model = raw_model
        else:
            continue
        agent = agents.get(agent_name)
        if not isinstance(agent, dict):
            continue
        kind = agent.get("kind")
        if kind not in {"claude", "codex"}:
            continue
        arguments = [str(value) for value in agent.get("args", [])]
        if candidate_model is None and index == 0:
            role_model = definition.get("model")
            if isinstance(role_model, str) and role_model:
                candidate_model = role_model
        model = candidate_model or argument_value(arguments, "-m", "--model")
        if not model:
            continue
        effort = argument_value(arguments, "--effort") or "high"
        display = model if kind == "codex" else model_display(model)
        values.append((agent_name, kind, model, effort, display))
    if not values:
        raise TableError(["lead must name a Claude Code or Codex model"])
    return values


def lead_session_values(table: dict[str, Any]) -> tuple[str, str, str]:
    _, _, model, effort, display = lead_session_candidates(table)[0]
    return model, effort, display


def lead_claude_session_values(table: dict[str, Any]) -> tuple[str, str, str]:
    """The current lead's Claude Code value, used for automatic successors."""
    agents = table["agents"]
    definition = table["roles"]["lead"]
    if agents.get(definition["use"], {}).get("kind") == "claude":
        return lead_session_values(table)
    for agent_name, kind, model, effort, display in lead_session_candidates(table):
        if kind == "claude":
            return model, effort, display
    for agent_name in ("opus", "sonnet", "haiku"):
        agent = agents.get(agent_name)
        if not isinstance(agent, dict) or agent.get("kind") != "claude":
            continue
        arguments = [str(value) for value in agent.get("args", [])]
        model = argument_value(arguments, "--model")
        if model:
            effort = argument_value(arguments, "--effort") or "high"
            return model, effort, model_display(model)
    raise TableError(["lead has no Claude Code candidate for its successor"])


def launch_fragment(
    agent: dict[str, Any],
    model_override: str | None = None,
    effort: str | None = None,
) -> str:
    fragment = f"--kind {agent['kind']} --"
    raw_arguments = list(agent["args"])
    if model_override:
        flag = "-m" if agent.get("kind") == "codex" else "--model"
        if flag in raw_arguments:
            model_index = raw_arguments.index(flag)
            if model_index + 1 < len(raw_arguments):
                raw_arguments[model_index + 1] = model_override
            else:
                raw_arguments.append(model_override)
        elif agent.get("kind") == "codex":
            raw_arguments[0:0] = [flag, model_override]
        else:
            raw_arguments.extend([flag, model_override])
    if effort:
        raw_arguments = apply_effort(agent, raw_arguments, effort)
    arguments = " ".join(
        quote_argument(expand_home_argument(argument))
        for argument in raw_arguments
    )
    return f"{fragment} {arguments}" if arguments else fragment


def merge_pool_arguments(
    agent_name: str,
    pool_args: list[str],
    pool_model: str,
    agents: dict[str, Any],
    local_agent_args: set[str],
) -> list[str]:
    merged = list(pool_args)
    if agent_name not in local_agent_args:
        return merged

    agent = agents.get(agent_name)
    if not isinstance(agent, dict) or not isinstance(agent.get("args"), list):
        return merged
    local_args = agent["args"]

    def option_name(argument: str) -> str:
        return argument.split("=", 1)[0] if argument.startswith("-") else ""

    existing_options = {
        name for argument in merged if (name := option_name(argument))
    }
    if pool_model or existing_options.intersection(("-m", "--model")):
        existing_options.update(("-m", "--model"))

    index = 0
    while index < len(local_args):
        argument = local_args[index]
        name = option_name(argument)
        group = [argument]
        index += 1
        if (
            name
            and index < len(local_args)
            and not local_args[index].startswith("-")
        ):
            group.append(local_args[index])
            index += 1
        if name:
            if name in existing_options:
                continue
            existing_options.add(name)
        elif argument in merged:
            continue
        merged.extend(group)
    return merged


def skipped_agents(values: list[str] | None) -> set[str]:
    skipped: set[str] = set()
    for value in values or []:
        skipped.update(part.strip() for part in value.split(",") if part.strip())
    return skipped


def find_pool_script_resolution(skill_dir: Path) -> _product.SkillResolution:
    return _product.find_pool_script_resolution(skill_dir=skill_dir)


def find_pool_script(skill_dir: Path) -> Path:
    res = find_pool_script_resolution(skill_dir)
    if res.path is not None:
        return res.path
    if res.candidates:
        return res.candidates[0]
    return (skill_dir.parent / "account-pool" / "scripts" / "pool.py").resolve()


class PoolPickResult:
    """Parsed result from pool.py pick."""

    def __init__(
        self,
        status: str,
        agent: str = "",
        account: str = "",
        model: str = "",
        env: str = "",
        args: list[str] | None = None,
        lock: str = "",
        raw_output: str = "",
        error_detail: str = "",
        missing: bool = False,
        returncode: int | None = None,
        stderr: str = "",
        detail: str = "",
    ) -> None:
        self.status = status
        self.agent = agent
        self.account = account
        self.model = model
        self.env = env
        self.args = args or []
        self.lock = lock
        self.raw_output = raw_output
        self.error_detail = error_detail
        self.missing = missing
        self.returncode = returncode
        self.stderr = stderr
        self.detail = detail


def extract_pick_detail(
    returncode: int | None,
    stdout: str,
    stderr: str,
    error_detail: str,
) -> str:
    """Extract single-line detail up to 200 chars for pool errors."""
    if returncode is not None and returncode != 0:
        if stdout.strip():
            lines = [line.strip() for line in stdout.splitlines() if line.strip()]
            line = lines[0] if lines else stdout.strip()
        elif stderr.strip():
            lines = [line.strip() for line in stderr.splitlines() if line.strip()]
            line = lines[-1] if lines else stderr.strip()
        else:
            lines = [line.strip() for line in error_detail.splitlines() if line.strip()]
            line = lines[0] if lines else error_detail.strip()
    else:
        lines = [line.strip() for line in error_detail.splitlines() if line.strip()]
        line = lines[0] if lines else error_detail.strip()
    return line[:200]


def query_pool_pick(
    tier: str | None,
    table_path: Path,
    hold: bool = False,
    owner_pid: int | None = None,
    model: str | None = None,
    account: str | None = None,
) -> PoolPickResult:
    pool_script = find_pool_script(table_path.parent)
    if not pool_script.is_file():
        pool_res = find_pool_script_resolution(table_path.parent)
        err = f"pool script not found: {pool_script}（{pool_res.format_missing()}）"
        return PoolPickResult(
            status="unavailable",
            error_detail=err,
            missing=True,
            returncode=None,
            stderr="",
            detail=extract_pick_detail(None, "", "", err),
        )

    cmd = [sys.executable, str(pool_script), "pick"]
    if tier:
        cmd.extend(["--tier", tier])
    if model:
        cmd.extend(["--model", model])
    if account:
        cmd.extend(["--account", account])
    if hold:
        cmd.append("--hold")
    if owner_pid is not None:
        cmd.extend(["--owner-pid", str(owner_pid)])

    try:
        proc = subprocess.run(cmd, text=True, capture_output=True)
    except OSError as error:
        err = f"failed to run pool script: {error}"
        return PoolPickResult(
            status="unavailable",
            error_detail=err,
            missing=False,
            returncode=None,
            stderr="",
            detail=extract_pick_detail(None, "", "", err),
        )

    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()

    if stdout.startswith("busy:"):
        return PoolPickResult(
            status="busy",
            raw_output=stdout,
            error_detail=stdout or stderr,
            missing=False,
            returncode=proc.returncode,
            stderr=stderr,
        )

    if stdout.startswith("exhausted:"):
        return PoolPickResult(
            status="exhausted",
            raw_output=stdout,
            error_detail=stdout or stderr,
            missing=False,
            returncode=proc.returncode,
            stderr=stderr,
        )

    if proc.returncode != 0:
        detail = stderr or stdout or f"exit code {proc.returncode}"
        err = f"pool.py pick failed with code {proc.returncode}: {detail}"
        return PoolPickResult(
            status="unavailable",
            raw_output=stdout,
            error_detail=err,
            missing=False,
            returncode=proc.returncode,
            stderr=stderr,
            detail=extract_pick_detail(proc.returncode, proc.stdout, proc.stderr, err),
        )

    try:
        tokens = shlex.split(stdout)
    except ValueError as error:
        err = f"failed to parse pick output: {error}"
        return PoolPickResult(
            status="unavailable",
            raw_output=stdout,
            error_detail=err,
            missing=False,
            returncode=proc.returncode,
            stderr=stderr,
            detail=extract_pick_detail(proc.returncode, proc.stdout, proc.stderr, err),
        )

    pick_data: dict[str, str] = {}
    for token in tokens:
        if "=" in token:
            k, v = token.split("=", 1)
            pick_data[k] = v

    agent_name = pick_data.get("agent", "")
    if not agent_name:
        err = f"unparseable pick output: {stdout}"
        return PoolPickResult(
            status="unavailable",
            raw_output=stdout,
            error_detail=err,
            missing=False,
            returncode=proc.returncode,
            stderr=stderr,
            detail=extract_pick_detail(proc.returncode, proc.stdout, proc.stderr, err),
        )

    raw_args = pick_data.get("args", "")
    try:
        args_list = shlex.split(raw_args)
    except ValueError as error:
        err = f"failed to parse pick args: {error}"
        return PoolPickResult(
            status="unavailable",
            raw_output=stdout,
            error_detail=err,
            missing=False,
            returncode=proc.returncode,
            stderr=stderr,
            detail=extract_pick_detail(proc.returncode, proc.stdout, proc.stderr, err),
        )

    return PoolPickResult(
        status="ok",
        agent=agent_name,
        account=pick_data.get("account", ""),
        model=pick_data.get("model", ""),
        env=pick_data.get("env", ""),
        args=args_list,
        lock=pick_data.get("lock", ""),
        raw_output=stdout,
        missing=False,
        returncode=proc.returncode,
        stderr=stderr,
    )


def pool_pick_tier_model(
    definition: dict[str, Any],
    risk: str = "normal",
    override_model: str | None = None,
) -> tuple[str | None, str | None]:
    """Pool pick passes only model when a model is named; otherwise tier."""
    model = override_model if override_model is not None else definition.get("model")
    if model:
        return None, model
    tier = definition.get("tier") or ("strong" if risk == "high" else "flash")
    return tier, None


def launch_fragment_for_pool_pick(
    res: PoolPickResult,
    agents: dict[str, Any],
    local_agent_args: set[str],
) -> str:
    if res.agent == "agy" and "agy" in agents:
        return launch_fragment(agents["agy"], model_override=res.model)
    kind = agents[res.agent]["kind"] if res.agent in agents else res.agent
    args = merge_pool_arguments(
        res.agent, res.args, res.model, agents, local_agent_args
    )
    return launch_fragment({"kind": kind, "args": args})


def try_pool_pick(
    role: str,
    definition: dict[str, Any],
    risk: str,
    table_path: Path,
    agents: dict[str, Any],
    local_agent_args: set[str],
) -> tuple[str | None, PoolPickResult]:
    pick_tier, pick_model = pool_pick_tier_model(definition, risk)
    res = query_pool_pick(
        tier=pick_tier,
        table_path=table_path,
        hold=False,
        model=pick_model,
    )
    if res.status == "ok":
        return launch_fragment_for_pool_pick(res, agents, local_agent_args), res
    elif res.status in ("busy", "exhausted"):
        print(f"account-pool fallback: {res.raw_output}", file=sys.stderr)
        return None, res
    else:
        print(f"account-pool fallback: {res.error_detail}", file=sys.stderr)
        return None, res


def release_pool_lock(pool_script: Path, token: str) -> None:
    if not token or not pool_script.is_file():
        return
    try:
        subprocess.run(
            [sys.executable, str(pool_script), "release", token],
            text=True,
            capture_output=True,
        )
    except OSError:
        pass


def record_model_rejection(
    pool_script: Path, kind: str, account: str, model: str, raw_line: str
) -> None:
    """Tell the pool that this agy account refused this model, so it is not picked again for a week.

    Only a pool-dispatched agy worker has an account; a static worker is skipped.
    A failure to record never hides the failed: line the caller prints.
    """
    if kind != "agy" or account in ("", "none") or model in ("", "none"):
        return
    if not pool_script.is_file():
        return
    until = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    try:
        subprocess.run(
            [
                sys.executable, str(pool_script), "exhausted",
                "--agent", "agy", "--account", account, "--model", model,
                "--kind", "model", "--until", until, "--raw", raw_line,
            ],
            text=True,
            capture_output=True,
        )
    except OSError:
        pass


# #2387: an agy start that times out on one of these screens hit its quota, not a fault.
# The first is the Antigravity quota dialog (relay.py RE_AGY_QUOTA); the second is
# agy-swap's message when no account is left, after which agy never starts.
AGY_STARTUP_QUOTA_RE = re.compile(
    r"Individual quota reached|every account is limited", re.IGNORECASE
)
AGY_RESETS_IN_RE = re.compile(r"Resets\s+in\s+([^\r\n.]+)", re.IGNORECASE)
STUCK_AGENT_STOP_ATTEMPTS = 3
STUCK_AGENT_STOP_INTERVAL = 0.5


def find_agy_startup_quota_line(text: str | None) -> str | None:
    """The quota line on a stuck agy start screen, with its Resets-in line if there is one."""
    if not text:
        return None
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not AGY_STARTUP_QUOTA_RE.search(line):
            continue
        matched = line.strip()
        if index + 1 < len(lines) and AGY_RESETS_IN_RE.search(lines[index + 1]):
            matched = f"{matched} {lines[index + 1].strip()}"
        return matched
    return None


def agy_resets_in_until(text: str | None, now: datetime | None = None) -> str | None:
    """ISO time from a "Resets in 63h54m28s." line, or None when the screen shows none."""
    if not text:
        return None
    match = AGY_RESETS_IN_RE.search(text)
    if not match:
        return None
    units = {"d": 0, "h": 0, "m": 0, "s": 0}
    parts = re.findall(r"(\d+)\s*([dhms])", match.group(1), re.IGNORECASE)
    if not parts:
        return None
    for value, unit in parts:
        units[unit.lower()] += int(value)
    delta = timedelta(
        days=units["d"], hours=units["h"], minutes=units["m"], seconds=units["s"]
    )
    return ((now or datetime.now(timezone.utc)) + delta).isoformat()


def record_agent_quota(
    pool_script: Path, agent_name: str, model: str, raw_line: str, until: str | None
) -> None:
    """Record a static agent as out of quota, so the next pick skips it until it resets.

    Without an until the pool applies its own default. A failure to record never
    stops the switch to the next candidate.
    """
    if not pool_script.is_file():
        return
    command = [
        sys.executable, str(pool_script), "exhausted",
        "--agent", agent_name, "--account", "none", "--model", model or "none",
        "--kind", "quota", "--raw", raw_line,
    ]
    if until:
        command.extend(["--until", until])
    try:
        subprocess.run(command, text=True, capture_output=True)
    except OSError:
        pass


def herdr_agent_present(name: str) -> bool:
    try:
        return terminal.get(name) is not None
    except terminal.TerminalError:
        return False


def stop_stuck_agent(name: str) -> None:
    """Interrupt an agent left on its quota dialog: Herdr holds its name until it exits (#1004)."""
    for _ in range(STUCK_AGENT_STOP_ATTEMPTS):
        if not herdr_agent_present(name):
            return
        try:
            terminal.press(name, "ctrl+c")
        except terminal.TerminalError:
            return
        if not herdr_agent_present(name):
            return
        time.sleep(STUCK_AGENT_STOP_INTERVAL)


def _parse_until(until_str: str) -> datetime | None:
    try:
        until_dt = datetime.fromisoformat(until_str.replace("Z", "+00:00"))
    except Exception:
        return None
    if until_dt.tzinfo is None:
        until_dt = until_dt.replace(tzinfo=timezone.utc)
    return until_dt


def _exhaustion_events() -> list[Any]:
    raw_state_dir = os.environ.get("ACCOUNT_POOL_STATE_DIR")
    state_dir = (
        Path(raw_state_dir).expanduser()
        if raw_state_dir
        else Path.home() / ".local" / "state" / "account-pool"
    )
    ledger_path = state_dir / "ledger.json"
    if not ledger_path.is_file():
        return []
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    events = data.get("exhausted", [])
    return events if isinstance(events, list) else []


def ledger_exhaustion_until(
    agent_name: str, now: datetime | None = None
) -> str | None:
    """Earliest future until in the account-pool ledger for agent_name, or None."""
    current = now or datetime.now(timezone.utc)
    best: tuple[datetime, str] | None = None
    for ev in _exhaustion_events():
        if not isinstance(ev, dict) or ev.get("agent") != agent_name:
            continue
        until_str = ev.get("until")
        if not isinstance(until_str, str) or not until_str:
            continue
        until_dt = _parse_until(until_str)
        if until_dt is None or until_dt <= current:
            continue
        if best is None or until_dt < best[0]:
            best = (until_dt, until_str)
    return None if best is None else best[1]


# #2426: an agy-kind agent is judged by agy-swap's own accounts, by the rule
# agy-swap picks with (agy_swap store.py `rotatable`, manager.py `pick`).
AGY_SWAP_TIMEOUT_SECONDS = 10
AGY_SWAP_EXHAUSTED_PCT = 99.5
AGY_SWAP_3P_PREFIXES = ("claude", "gpt", "o1", "o3", "o4")
AGY_SWAP_RECHECK = timedelta(hours=1)
_AGY_SWAP_READING: dict[str, Any] = {}


def agy_swap_pool(model: str | None) -> str:
    """The agy-swap quota pool a model draws on, by agy-swap failover.py `pool_for`."""
    name = (model or "").lower()
    return "3p" if name.startswith(AGY_SWAP_3P_PREFIXES) else "gemini"


def read_agy_swap_accounts() -> list[dict[str, Any]] | None:
    """Accounts from `agy-swap list --cached --json`, or None when it cannot be read.

    Read once per process. `--cached` only reads what is on disk, with no network.
    The timeout is short because agy-swap holds an exclusive lock that a usage
    refresh can keep for over 100 seconds.
    """
    if "accounts" in _AGY_SWAP_READING:
        return _AGY_SWAP_READING["accounts"]
    accounts: list[dict[str, Any]] | None = None
    binary = os.environ.get("LEAD_AGY_SWAP_BIN") or shutil.which("agy-swap")
    if binary:
        try:
            proc = subprocess.run(
                [binary, "list", "--cached", "--json"],
                text=True,
                capture_output=True,
                timeout=AGY_SWAP_TIMEOUT_SECONDS,
            )
            if proc.returncode == 0:
                data = json.loads(proc.stdout)
                rows = data.get("accounts") if isinstance(data, dict) else None
                if isinstance(rows, list):
                    accounts = [row for row in rows if isinstance(row, dict)]
        except (OSError, subprocess.SubprocessError, ValueError):
            accounts = None
    _AGY_SWAP_READING["accounts"] = accounts
    return accounts


def agy_swap_account_frees_at(
    account: dict[str, Any], pool: str, now: datetime
) -> datetime | None:
    """When agy-swap could pick this account for pool; now when it can already.

    None means it never frees on its own (disabled) or nothing says when (quarantined).
    Readings count however old they are: agy-swap picks on the readings on disk too
    (failover.py `_next`), and a stale one fails over again inside agy.
    """
    if account.get("disabled") or account.get("quarantined"):
        return None
    blockers: list[datetime] = []
    limits = account.get("limitedPools")
    limit = limits.get(pool) if isinstance(limits, dict) else None
    if isinstance(limit, dict) and isinstance(limit.get("until"), str):
        until_dt = _parse_until(limit["until"])
        if until_dt is not None and until_dt > now:
            blockers.append(until_dt)
    usage = account.get("usage")
    for bucket, reading in (usage.items() if isinstance(usage, dict) else []):
        if not str(bucket).startswith(f"{pool}-") or not isinstance(reading, dict):
            continue
        used = reading.get("usedPct")
        if not isinstance(used, (int, float)) or used < AGY_SWAP_EXHAUSTED_PCT:
            continue
        resets = reading.get("resetsAt")
        resets_dt = _parse_until(resets) if isinstance(resets, str) else None
        blockers.append(
            resets_dt if resets_dt is not None and resets_dt > now
            else now + AGY_SWAP_RECHECK
        )
    # Every blocker has to clear, as agy-swap usage.py `earliest_recovery` takes the latest reset.
    return max(blockers) if blockers else now


def agy_swap_exhaustion(
    accounts: list[dict[str, Any]], model: str | None, now: datetime
) -> tuple[str, str] | None:
    """(until, basis) when no account agy-swap would use for model is left, else None."""
    pool = agy_swap_pool(model)
    frees = [agy_swap_account_frees_at(account, pool, now) for account in accounts]
    if any(at is not None and at <= now for at in frees):
        return None
    times = [at for at in frees if at is not None]
    soonest = min(times) if times else now + AGY_SWAP_RECHECK
    until = soonest.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return until, f"agy-swap: 0/{len(accounts)} usable on {pool}"


def agent_exhaustion(
    agent_name: str,
    now: datetime | None = None,
    agents: dict[str, Any] | None = None,
    model: str | None = None,
) -> tuple[str, str] | None:
    """(until, basis) when agent_name is out of quota, or None.

    An agy-kind agent (given agents) is judged by agy-swap's accounts for the pool
    of the model it would start; its ledger records (all `account: none`) then do
    not count. When agy-swap cannot be read, the ledger decides as before.
    """
    current = now or datetime.now(timezone.utc)
    agent = (agents or {}).get(agent_name)
    if isinstance(agent, dict) and agent.get("kind") == "agy":
        accounts = read_agy_swap_accounts()
        if accounts is not None:
            if model is None:
                model = agent_model(agent)
            return agy_swap_exhaustion(accounts, model, current)
    until = ledger_exhaustion_until(agent_name, current)
    return None if until is None else (until, "ledger")


def active_exhaustion_until(
    agent_name: str,
    now: datetime | None = None,
    agents: dict[str, Any] | None = None,
    model: str | None = None,
) -> str | None:
    """Earliest future until for agent_name, or None (see agent_exhaustion)."""
    found = agent_exhaustion(agent_name, now, agents=agents, model=model)
    return None if found is None else found[0]


def is_agent_exhausted(
    agent_name: str,
    agents: dict[str, Any] | None = None,
    model: str | None = None,
) -> bool:
    return active_exhaustion_until(agent_name, agents=agents, model=model) is not None


def is_claude_code_exhausted() -> bool:
    return is_agent_exhausted("claude-code")


def read_claude_5h_usage(
    now: float | None = None,
    config_path: Path | None = None,
    limits_dir: Path | None = None,
) -> float | None:
    """Read the current Claude account's 5-hour usage percentage.

    Returns:
        float: percentage used (0.0 - 100.0) if known.
        None: if unknown (missing file, parse error, or expired without reset).
    """
    if now is None:
        now_env = os.environ.get("CLAUDE_USAGE_NOW")
        if now_env is not None:
            try:
                now = float(now_env)
            except ValueError:
                now = time.time()
        else:
            now = time.time()

    direct_file = os.environ.get("CLAUDE_LIMITS_FILE") or os.environ.get(
        "CLAUDE_USAGE_FILE"
    )
    target: Path | None = None

    if direct_file:
        target = Path(direct_file)
    else:
        cfg_path = config_path or Path(
            os.environ.get("CLAUDE_CONFIG_PATH")
            or os.environ.get("CLAUDE_JSON_PATH")
            or (Path.home() / ".claude.json")
        )
        if not cfg_path.is_file():
            return None

        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg_data = json.load(f)
            if not isinstance(cfg_data, dict):
                return None
            acct = cfg_data.get("oauthAccount")
            if not isinstance(acct, dict):
                return None
            account_uuid = str(acct.get("accountUuid") or "")[:8]
            org_uuid = str(acct.get("organizationUuid") or "")[:8]
            if not account_uuid or not org_uuid:
                return None
        except Exception:
            return None

        lim_dir = limits_dir or Path(
            os.environ.get("CLAUDE_LIMITS_DIR")
            or os.environ.get("CLAUDE_DIR")
            or (Path.home() / ".claude")
        )
        target = lim_dir / f"statusline-limits-{account_uuid}-{org_uuid}.json"

    if not target or not target.is_file():
        return None

    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        five = data.get("five_hour")
        if not isinstance(five, dict):
            return None

        resets_at_raw = five.get("resets_at")
        seen_at_raw = five.get("seen_at")
        used_percentage_raw = five.get("used_percentage")

        resets_at = float(resets_at_raw) if resets_at_raw is not None else 0.0
        seen_at = float(seen_at_raw) if seen_at_raw is not None else 0.0

        # now >= resets_at 视为 0%
        if resets_at > 0 and now >= resets_at:
            return 0.0

        # now - seen_at >= 15 分钟且未过 resets_at 时返回「未知」
        if seen_at <= 0 or (now - seen_at) >= 15 * 60:
            return None

        if used_percentage_raw is None:
            return None

        return float(used_percentage_raw)
    except Exception:
        return None


def claude_worker_usage_skip(
    role: str,
    threshold: float = 70.0,
) -> tuple[float | None, str | None]:
    """Return (usage_pct, stderr_reason) when role skips claude due to 5h usage.

    Lead role is never skipped.
    """
    if role == "lead":
        return None, None

    usage = read_claude_5h_usage()
    if usage is not None and usage >= threshold:
        usage_int = int(round(usage))
        return usage, f"skipped claude: 5h usage {usage_int}%"
    return None, None


def should_skip_claude_worker(
    role: str,
    threshold: float = 70.0,
) -> tuple[bool, str | None]:
    """Check whether a worker role should skip kind: claude agents due to usage.

    Lead role is never skipped.
    """
    usage, reason = claude_worker_usage_skip(role, threshold)
    return (usage is not None), reason


def _json_number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else float(value)


def uses_account_pool(definition: dict[str, Any], agents: dict[str, Any]) -> bool:
    """Whether dispatching this role definition goes through the account pool."""
    return (
        definition.get("pool") == "account-pool"
        and agents.get(definition.get("use", ""), {}).get("kind") == "agy"
    )


def resolve_candidate_model(
    index: int,
    candidate: Any,
    definition: dict[str, Any],
    agents: dict[str, Any],
    override_model: str | None = None,
) -> str | None:
    if index == 0 and override_model is not None:
        return override_model
    role_model = candidate_model(candidate)
    if index == 0 and not role_model and definition.get("pool") != "account-pool":
        role_model = definition.get("model")
    elif index == 0 and not role_model and definition.get("pool") == "account-pool":
        role_model = definition.get("model")
    if role_model:
        return role_model
    agent_name = candidate_agent(candidate)
    if not agent_name or agent_name not in agents:
        return None
    agent_info = agents[agent_name]
    raw_args = agent_info.get("args", [])
    args = [expand_home_argument(a) for a in raw_args]
    return agent_model(agent_info, args)


def _build_static_choice(
    definition: dict[str, Any],
    candidate: Any,
    index: int,
    agent_name: str,
    agent_info: dict[str, Any],
) -> StaticChoice:
    raw_args = agent_info.get("args", [])
    args = [expand_home_argument(a) for a in raw_args]
    role_model = candidate_model(candidate)
    if index == 0 and not role_model and definition.get("pool") != "account-pool":
        role_model = definition.get("model")
    if isinstance(role_model, str) and role_model:
        flag = "-m" if agent_info.get("kind") == "codex" else "--model"
        if flag in args:
            model_index = args.index(flag)
            if model_index + 1 < len(args):
                args[model_index + 1] = role_model
            else:
                args.append(role_model)
        elif agent_info.get("kind") == "codex":
            args[0:0] = [flag, role_model]
        else:
            args.extend([flag, role_model])
    effort = candidate_effort(definition, candidate, index)
    if effort is not None and agent_info.get("kind") in EFFORT_LEVELS:
        args = apply_effort(agent_info, args, effort)
    else:
        effort = None
    model = agent_model(agent_info, args)
    return agent_name, agent_info, args, model, effort


def _select_static_candidates(
    role: str,
    definition: dict[str, Any],
    agents: dict[str, Any],
    skipped: set[str],
    *,
    threshold: float = 70.0,
    avoid_model: str | None = None,
    allow_same_model: bool = False,
    check_primary_exhaustion: bool = False,
    skip_primary: bool = False,
    check_fallback_exhaustion: bool = False,
) -> tuple[StaticChoice | None, list[dict[str, Any]], list[str]]:
    """Select the first usable static candidate and collect skip reasons and stderr lines."""
    candidates: list[Any] = [definition["use"], *definition.get("fallback", [])]
    effective_skipped = set(skipped)
    if skip_primary:
        effective_skipped.add(definition["use"])
    fallback_mode = check_fallback_exhaustion
    logged_reasons: set[str] = set()
    stderr_lines: list[str] = []
    skipped_details: list[dict[str, Any]] = []
    same_model_choice: StaticChoice | None = None

    for index, candidate in enumerate(candidates):
        agent_name = candidate_agent(candidate)
        if not agent_name or agent_name in effective_skipped:
            continue

        if (
            index == 0
            and check_primary_exhaustion
            and agents.get(agent_name, {}).get("kind") != "claude"
        ):
            primary_model = resolve_candidate_model(0, candidate, definition, agents)
            primary_exhaustion = agent_exhaustion(
                agent_name,
                agents=agents,
                model=primary_model,
            )
            if primary_exhaustion is not None:
                # #2387: a static primary out of quota moves down the role table like a
                # fallback does. Claude primaries keep looking only at the 5-hour reading.
                # #2426: the line names what decided it, agy-swap's accounts or the ledger.
                until, basis = primary_exhaustion
                stderr_lines.append(
                    f"skipped {agent_name}: exhausted until {until} ({basis})"
                )
                skipped_details.append(
                    {
                        "agent": agent_name,
                        "reason": "exhausted",
                        "until": until,
                        "basis": basis,
                    }
                )
                effective_skipped.add(agent_name)
                fallback_mode = True
                continue

        if index > 0 and fallback_mode:
            cand_model = resolve_candidate_model(index, candidate, definition, agents)
            exhaustion = agent_exhaustion(
                agent_name,
                agents=agents,
                model=cand_model,
            )
            if exhaustion is None and (
                agents.get(agent_name, {}).get("kind") == "claude"
                and not usage_gate_is_off(threshold)
            ):
                exhaustion = agent_exhaustion("claude-code")
            if exhaustion is not None:
                until, basis = exhaustion
                skipped_details.append(
                    {
                        "agent": agent_name,
                        "reason": "exhausted",
                        "until": until,
                        "basis": basis,
                    }
                )
                effective_skipped.add(agent_name)
                continue

        if agent_name not in agents:
            continue
        agent_info = agents[agent_name]
        if agent_info.get("kind") == "claude":
            usage_pct, reason = claude_worker_usage_skip(role, threshold)
            if usage_pct is not None:
                if reason and reason not in logged_reasons:
                    stderr_lines.append(reason)
                    logged_reasons.add(reason)
                skipped_details.append(
                    {
                        "agent": agent_name,
                        "reason": "claude-usage",
                        "used_pct": _json_number(usage_pct),
                        "threshold": _json_number(threshold),
                    }
                )
                continue

        choice = _build_static_choice(
            definition, candidate, index, agent_name, agent_info
        )
        if avoid_model and choice[3] == avoid_model:
            if allow_same_model and same_model_choice is None:
                same_model_choice = choice
            continue
        return choice, skipped_details, stderr_lines

    # Second pass: only when the caller allows it, and only candidates the first
    # pass skipped for matching the avoided model. Differing candidates always win.
    return same_model_choice, skipped_details, stderr_lines


def select_non_pool_agent(
    role: str,
    definition: dict[str, Any],
    agents: dict[str, Any],
    skipped: set[str],
    *,
    threshold: float = 70.0,
    avoid_model: str | None = None,
    allow_same_model: bool = False,
    check_primary_exhaustion: bool = True,
    emit_stderr: bool = False,
) -> tuple[StaticChoice | None, list[dict[str, Any]]]:
    """Select the effective non-pool candidate and record skipped candidates."""
    choice, skipped_details, stderr_lines = _select_static_candidates(
        role,
        definition,
        agents,
        skipped,
        threshold=threshold,
        avoid_model=avoid_model,
        allow_same_model=allow_same_model,
        check_primary_exhaustion=check_primary_exhaustion,
    )
    if emit_stderr:
        for line in stderr_lines:
            print(line, file=sys.stderr)
    return choice, skipped_details


def resolve_static_agent(
    role: str,
    definition: dict[str, Any],
    agents: dict[str, Any],
    skipped: set[str],
    threshold: float = 70.0,
    avoid_model: str | None = None,
    allow_same_model: bool = False,
) -> StaticChoice | None:
    """Pick the first usable candidate. The effort is the one written explicitly, if any."""
    choice, _, stderr_lines = _select_static_candidates(
        role,
        definition,
        agents,
        skipped,
        threshold=threshold,
        avoid_model=avoid_model,
        allow_same_model=allow_same_model,
    )
    for line in stderr_lines:
        print(line, file=sys.stderr)
    return choice


def resolve_fallback_agent(
    role: str,
    definition: dict[str, Any],
    agents: dict[str, Any],
    skipped: set[str],
    threshold: float = 70.0,
    avoid_model: str | None = None,
    allow_same_model: bool = False,
) -> StaticChoice | None:
    choice, _, stderr_lines = _select_static_candidates(
        role,
        definition,
        agents,
        skipped,
        threshold=threshold,
        avoid_model=avoid_model,
        allow_same_model=allow_same_model,
        skip_primary=True,
        check_fallback_exhaustion=True,
    )
    for line in stderr_lines:
        print(line, file=sys.stderr)
    return choice


def parse_issue_number(name: str) -> int | None:
    if not name:
        return None
    match = re.search(r"(\d+)[a-z]?$", name)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _format_terminal_error(error: terminal.TerminalError) -> str:
    return f"{error.code}: {error}" if error.code else str(error)


def _close_terminal(pane: str, *, whole_group: bool = False) -> None:
    try:
        terminal.close(pane, whole_group=whole_group)
    except terminal.TerminalError:
        pass


def close_worker_pane(pane: str) -> None:
    _close_terminal(pane)


HERDR_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def is_valid_herdr_name(name: str) -> bool:
    return bool(HERDR_NAME_RE.match(name))


def check_tab_availability(name: str) -> tuple[int, str, str]:
    if not is_valid_herdr_name(name):
        return 4, "", f"bad name {name}"
    try:
        place = terminal.current_place()
        if place is None:
            return 4, "", "missing HERDR_WORKSPACE_ID"
        for term in terminal.list_terms(here=True):
            if term.group_name == name or term.name == name:
                return 4, "", f"tab exists {term.group}"
    except terminal.TerminalError as error:
        return 4, "", str(error)
    return 0, place, ""


PRIVACY_VALUES = ("off", "required")
SHIM_DIR = Path(__file__).resolve().parent / "shim"


class PrivacyGuardError(ValueError):
    """The project's privacy setting cannot be honoured, so nothing may be dispatched."""


def privacy_guard_env(coord_dir: Path | str | None = None) -> dict[str, str]:
    """The guard environment `<coord_dir>/dispatch.json` asks for (#2753); empty when `privacy` is off.

    `required` puts the gh/git shim first on PATH and turns it on with LEAD_PRIVACY.
    An unreadable file, an unknown value, or a missing or non-executable shim
    raises PrivacyGuardError: guessing `off` would publish unscanned text.
    """
    directory = Path(coord_dir) if coord_dir else coordfile.default_coord_dir(Path.cwd())
    path = directory / "dispatch.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise PrivacyGuardError(f"dispatch.json invalid ({error})") from error
    if not isinstance(data, dict):
        raise PrivacyGuardError("dispatch.json invalid (root must be a json object)")
    privacy = data.get("privacy", "off")
    if privacy not in PRIVACY_VALUES:
        raise PrivacyGuardError("dispatch.json privacy（须为 off 或 required）")
    if privacy == "off":
        return {}
    shim_dir = SHIM_DIR
    if not shim_dir.is_dir():
        raise PrivacyGuardError(f"dispatch.json privacy=required，但外壳目录不存在 {shim_dir}")
    for name in ("gh", "git"):
        shim_file = shim_dir / name
        if not shim_file.is_file():
            raise PrivacyGuardError(f"dispatch.json privacy=required，但外壳文件不存在 {name}：{shim_file}")
        if not os.access(shim_file, os.X_OK):
            raise PrivacyGuardError(f"dispatch.json privacy=required，但外壳文件不可执行 {name}：{shim_file}")
    # A process already inside a guarded tab has the shim on its PATH; keep it once.
    rest = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry != str(shim_dir)]
    return {"LEAD_PRIVACY": "required", "PATH": os.pathsep.join([str(shim_dir), *rest])}


def open_tab(
    name: str,
    cwd: str | Path,
    coord_dir: Path | str | None,
    argv: list[str] | None = None,
) -> terminal.TermInfo:
    """Open a tab in the current workspace, carrying the project's guard environment."""
    guard_env = privacy_guard_env(coord_dir)
    return terminal.launch(terminal.LaunchSpec(
        name=name, place=terminal.Place(), cwd=Path(cwd), argv=argv, env=guard_env))


def command_tab(options: argparse.Namespace) -> int:
    name = f"{options.prefix}-q{options.issue}"
    code, _, err = check_tab_availability(name)
    if code != 0:
        print(f"failed: {err}")
        return code
    try:
        info = open_tab(name, options.cwd, None)
    except (PrivacyGuardError, terminal.TerminalError) as error:
        print(f"failed: {error}")
        return 4
    print(f"tab: {info.group} pane: {info.ref}")
    return 0


def relay_tab_name(prefix: str, issue: str | int) -> str:
    return f"{prefix}-q{issue}"


def relay_launch_arguments(
    *,
    issue: str | int,
    prefix: str,
    repo: Path,
    target: str,
    worktree_root: Path,
    risk: str,
    impl_agent: str,
    impl_account: str,
    impl_model: str,
    fast_check_cmd: str | None,
    pins: list[str] | None = None,
    picks: list[str] | None = None,
    start: str | None = None,
    deploy_check_cmd: str | None = None,
    impl_effort: str | None = None,
    tests_first: bool = False,
) -> list[str]:
    arguments = [
        "--issue",
        str(issue),
        "--prefix",
        prefix,
        "--repo",
        str(repo),
        "--target",
        target,
        "--worktree-root",
        str(worktree_root),
        "--risk",
        risk,
        "--impl-agent",
        impl_agent,
        "--impl-account",
        impl_account,
        "--impl-model",
        impl_model,
    ]
    if tests_first:
        arguments.extend(["--start", "test-writer"])
    elif start is not None:
        arguments.extend(["--start", start])
    if fast_check_cmd is not None:
        arguments.extend(["--fast-check-cmd", fast_check_cmd])
    if deploy_check_cmd:
        arguments.extend(["--deploy-check-cmd", deploy_check_cmd])
    if impl_effort:
        arguments.extend(["--impl-effort", impl_effort])
    for pin in pins or []:
        arguments.extend(["--pin", pin])
    for pick in picks or []:
        arguments.extend(["--pick", pick])
    return arguments


def run_relay_in_new_tab(
    *,
    prefix: str,
    issue: str | int,
    cwd: Path,
    launch_args: list[str],
) -> tuple[int, dict[str, str], str]:
    if terminal.current_place() is None:
        return 4, {}, "missing HERDR_WORKSPACE_ID"
    command = [
        sys.executable,
        str(Path(__file__).resolve().with_name("relay.py")),
        *launch_args,
    ]
    tab_name = relay_tab_name(prefix, issue)
    coord_dir = coordfile.default_coord_dir(Path(cwd))
    try:
        # The relay finds its settings from its checkout, so its tab does too.
        if terminal.backend(terminal.Place()) == "hc":
            guard_env = privacy_guard_env(coord_dir)
            info = terminal.launch(
                terminal.LaunchSpec(
                    name=tab_name,
                    place=terminal.Place(),
                    cwd=Path(cwd),
                    argv=command,
                    env=guard_env,
                    labels={"orc.managed": "1"},
                )
            )
        else:
            info = open_tab(
                tab_name,
                cwd,
                coord_dir,
                argv=command,
            )
    except (PrivacyGuardError, terminal.TerminalError) as error:
        return 4, {}, str(error)
    return 0, {"tab_id": info.group, "pane_id": info.ref}, ""


TRUST_FOLDER_DECLINE = re.compile(
    r"^\s*(?P<cursor>\u276f|>)?\s*(?:\d+\.\s*)?No,\s*exit\s*$",
    re.IGNORECASE,
)
TRUST_FOLDER_ACCEPT = re.compile(
    r"^\s*(?P<cursor>\u276f|>)?\s*(?:\d+\.\s*)?Yes,\s*I\s+trust\s+this\s+folder\s*$",
    re.IGNORECASE,
)


# Claude Code 2.1.326 asks separately about every --add-dir directory it has not
# seen before: the title, then the directory, then the question, with `No, exit`
# preselected. Only the directory this dispatch passed may be answered.
ADD_DIR_TITLE = re.compile(r"^\s*Adding a new directory:\s*$")
ADD_DIR_QUESTION = re.compile(
    r"This session hasn[\u2019']t worked here before\."
    r"\s*Is this a directory you created or one you trust\?",
    re.IGNORECASE,
)
ADD_DIR_DECLINE = re.compile(r"^\s*(?:\u276f|>)?\s*No,\s*exit\s*$")
ADD_DIR_ACCEPT = re.compile(r"^\s*(?:\u276f|>)?\s*Yes,\s*add it\s*$")
ADD_DIR_PATH = re.compile(r"^(?:/|~|\$HOME|[A-Za-z]:[\\/])")
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
BOX_DRAWING = re.compile(r"[│╭╮╰╯─┌┐└┘├┤┬┴┼║═╔╗╚╝]")


def add_dir_arguments(args: list[str]) -> list[str]:
    """Every directory this dispatch passed with --add-dir, home expanded."""
    targets: list[str] = []
    for index, argument in enumerate(args):
        value: str | None = None
        if argument == "--add-dir" and index + 1 < len(args):
            value = args[index + 1]
        elif argument.startswith("--add-dir="):
            value = argument[len("--add-dir=") :]
        if value:
            targets.append(expand_home_argument(value))
    return targets


def find_add_dir_dialog(pane_text: str | None) -> str | None:
    """Return the directory Claude Code's add-dir dialog names, or None.

    The dialog is the title, the directory, the trust question, then the two
    choices with `No, exit` selected. Only a whole dialog counts: a pane that
    shows one of those lines for another reason is not answered.
    """
    if not pane_text:
        return None
    lines = [ANSI_ESCAPE.sub("", line) for line in pane_text.splitlines()]
    title_index = next(
        (i for i, line in enumerate(lines) if ADD_DIR_TITLE.match(line)), None
    )
    if title_index is None:
        return None
    question_index = next(
        (
            i
            for i, line in enumerate(lines[title_index + 1 :], start=title_index + 1)
            if ADD_DIR_QUESTION.search(
                " ".join(" ".join(lines[title_index + 1 : i + 1]).split())
            )
        ),
        None,
    )
    if question_index is None:
        return None
    choices = lines[question_index + 1 :]
    if not (
        any(ADD_DIR_DECLINE.match(line) for line in choices)
        and any(ADD_DIR_ACCEPT.match(line) for line in choices)
    ):
        return None
    for line in lines[title_index + 1 : question_index]:
        cleaned = " ".join(BOX_DRAWING.sub(" ", line).split())
        if ADD_DIR_PATH.match(cleaned):
            return cleaned
    return None


def same_directory(shown: str, target: str) -> bool:
    """Whether the dialog's directory is the one this dispatch passed."""
    def normalize(value: str) -> str:
        return os.path.normpath(os.path.expanduser(value.strip().strip("'\"")))

    here, there = normalize(shown), normalize(target)
    if here == there:
        return True
    try:
        return Path(here).resolve() == Path(there).resolve()
    except OSError:
        return False
def plain_dialog_lines(pane_text: str) -> list[str]:
    """The pane's lines without escape sequences."""
    return [ANSI_ESCAPE.sub("", line) for line in pane_text.splitlines()]




SETTINGS_WARNING_TITLE = re.compile(r"\bSettings (?:Warning|Error)\b")
SETTINGS_WARNING_CHOICE = re.compile(
    r"Exit and fix manually|Continue without these settings"
)
SETTINGS_WARNING_END = re.compile(r"Files with errors are skipped")


def find_settings_warning(pane_text: str) -> str | None:
    """Return the detail of Claude Code's settings dialog, or None.

    The detail is the text between the title line and the explanation (or
    option) line, with box-drawing characters removed.
    """
    lines = plain_dialog_lines(pane_text)
    title_index = next(
        (i for i, line in enumerate(lines) if SETTINGS_WARNING_TITLE.search(line)),
        None,
    )
    if title_index is None or not SETTINGS_WARNING_CHOICE.search("\n".join(lines)):
        return None
    detail_lines: list[str] = []
    for line in lines[title_index + 1:]:
        if SETTINGS_WARNING_END.search(line) or SETTINGS_WARNING_CHOICE.search(line):
            break
        cleaned = " ".join(BOX_DRAWING.sub(" ", line).split())
        if cleaned:
            detail_lines.append(cleaned)
    detail = " ".join(detail_lines)[:200]
    return detail or "unknown"


def cwd_is_git_main_or_worktree(cwd: str) -> bool:
    try:
        top_level = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            text=True,
            capture_output=True,
        )
    except OSError:
        return False
    root = top_level.stdout.strip()
    if top_level.returncode != 0 or not root:
        return False

    try:
        worktrees = subprocess.run(
            ["git", "-C", cwd, "worktree", "list", "--porcelain"],
            text=True,
            capture_output=True,
        )
    except OSError:
        return False
    if worktrees.returncode != 0:
        return False

    candidates = {Path(root).resolve()}
    try:
        candidates.add(Path(cwd).resolve())
    except OSError:
        pass
    registered: set[Path] = set()
    for line in worktrees.stdout.splitlines():
        if line.startswith("worktree "):
            try:
                registered.add(Path(line[len("worktree "):]).resolve())
            except OSError:
                continue
    return bool(candidates & registered)


def read_pane_text(pane: str, source: str = "visible") -> str | None:
    try:
        return terminal.read(pane, source=source)
    except terminal.TerminalError:
        return None


def read_pane_cwd(pane: str) -> str | None:
    """Read a pane's working directory."""
    try:
        info = terminal.get(pane)
    except terminal.TerminalError:
        return None
    if info is None:
        return None
    for value in (info.pane_cwd, info.cwd):
        if isinstance(value, str) and value.strip():
            return value
    return None


def agy_swap_shell_line(agy_swap_path: str) -> str:
    """Define a pane-local `agy` function that wins over any existing `alias agy`."""
    # `function agy` avoids alias expansion during parse in both bash and zsh;
    # `unalias` clears any existing alias before later `agy` calls run.
    return f'unalias agy 2>/dev/null; function agy {{ {shlex.quote(agy_swap_path)} run -- "$@"; }}'


def prepare_agy_swap_pane(pane: str, worker_name: str) -> str | None:
    """Define the pane-local `agy` wrapper function for `agy-swap run`, or return an error detail."""
    agy_swap = shutil.which("agy-swap")
    if not agy_swap:
        print(
            f"warn: 没找到 agy-swap，{worker_name} 按普通 agy 启动（中途用完不会换号）",
            file=sys.stderr,
        )
        return None
    line = agy_swap_shell_line(os.path.abspath(agy_swap))
    try:
        terminal.run_line(pane, line)
    except terminal.TerminalError as error:
        return str(error)
    return None


def _wait_for_idle(
    name: str,
    *,
    until: tuple[str, ...] = ("idle", "blocked"),
    timeout: float = 60.0,
) -> tuple[str | None, terminal.TerminalError | None]:
    try:
        return terminal.wait_status(name, until=until, timeout=timeout), None
    except terminal.TerminalError as error:
        return None, error


def _wait_for_idle_or_restart(
    name: str,
    pane: str,
    kind: str,
    launch_args: list[str],
    *,
    until: tuple[str, ...] | None = None,
    timeout: float = 60.0,
) -> tuple[str | None, terminal.TerminalError | None, bool]:
    wait_kwargs = {"until": until} if until is not None else {}
    status, wait_error = _wait_for_idle(name, timeout=timeout, **wait_kwargs)
    if wait_error is not None and wait_error.code == "agent_not_found":
        # A Herdr that drops the name: start once more, then wait.
        try:
            terminal.start_agent(pane, name=name, kind=kind, argv=launch_args)
        except terminal.TerminalError as error:
            return None, error, True
        status, wait_error = _wait_for_idle(name, timeout=timeout, **wait_kwargs)
    return status, wait_error, False


def _wait_status_is(name: str, expected: str, *, timeout: float) -> bool:
    try:
        return terminal.wait_status(name, until=(expected,), timeout=timeout) == expected
    except terminal.TerminalError as error:
        if expected == "done" and error.kind == "gone":
            return True
        return False


# A startup may chain several dialogs (a new worktree's folder trust, then the
# add-directory dialog). Answering more than this means something is looping.
MAX_STARTUP_DIALOGS = 3
# Test seam: the harness sets this to 0 so dispatch does not wait out the polls.
STARTUP_DIALOG_GRACE_ENV = "LEAD_STARTUP_DIALOG_POLL_SECONDS"
STARTUP_DIALOG_GRACE_SECONDS = 2.0
STARTUP_DIALOG_POLL_INTERVAL = 0.05


def startup_dialog_grace_seconds() -> float:
    try:
        return max(
            0.0,
            float(
                os.environ.get(
                    STARTUP_DIALOG_GRACE_ENV, STARTUP_DIALOG_GRACE_SECONDS
                )
            ),
        )
    except ValueError:
        return STARTUP_DIALOG_GRACE_SECONDS


def dialog_key(pane_text: str | None) -> str:
    """Name the startup dialog on screen, or "" when none is recognised.

    An add-directory dialog is keyed by the directory it names, so two dialogs
    for two --add-dir directories are both answered. The add-directory dialog is
    checked first: after the folder-trust dialog is answered its text can still
    be rendered above the next dialog.
    """
    shown = find_add_dir_dialog(pane_text)
    if shown is not None:
        return f"add-dir:{shown}"
    if pane_text and find_trust_folder_dialog(pane_text):
        return "trust"
    return ""


def wait_for_dialog_cleared(pane: str, key: str) -> str | None:
    """Read the pane until the dialog just answered leaves it, or the grace ends."""
    text = read_pane_text(pane)
    deadline = time.monotonic() + startup_dialog_grace_seconds()
    while dialog_key(text) == key:
        if time.monotonic() >= deadline:
            break
        time.sleep(STARTUP_DIALOG_POLL_INTERVAL)
        text = read_pane_text(pane)
    return text


def answer_startup_dialogs(
    name: str,
    pane: str,
    pane_text: str | None,
    cwd: str | None,
    args: list[str],
    kind: str,
    launch_args: list[str],
) -> tuple[bool, str, str]:
    """Answer the startup dialogs dispatch recognises, then wait for the agent.

    Returns (ready, pane text, wait detail). A dialog it does not recognise, a
    directory this launch did not add, or a further dialog after
    MAX_STARTUP_DIALOGS answers leaves the agent unready and the pane text for
    the failure line. A dialog that is still up after its answer is not answered
    twice: the agent is waited on as it is, as dispatch always has.
    """
    answered: list[str] = []
    text = pane_text
    detail = ""
    while True:
        key = dialog_key(text)
        if key and key not in answered:
            if len(answered) >= MAX_STARTUP_DIALOGS:
                # More dialogs than a startup can chain: keep the text, press nothing.
                return False, text or "", detail
            if key == "trust":
                trust_cwd = cwd if (cwd and cwd.strip()) else read_pane_cwd(pane)
                ok, text = answer_folder_trust(name, trust_cwd, text)
            else:
                ok, text = answer_add_dir_dialog(name, args, text)
            if not ok:
                return False, text or "", detail
            answered.append(key)
            text = wait_for_dialog_cleared(pane, key)
            continue
        if not answered:
            return False, text or "", detail

        deadline = time.monotonic() + 60.0
        status, wait_error, restart_failed = _wait_for_idle_or_restart(
            name, pane, kind, launch_args
        )
        if restart_failed:
            assert wait_error is not None
            return False, text or "", _format_terminal_error(wait_error)
        switched_to_new_dialog = False
        while wait_error is None and status == "blocked":
            blocked_text = read_pane_text(pane)
            next_key = dialog_key(blocked_text)
            if next_key and next_key not in answered:
                text = blocked_text
                switched_to_new_dialog = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status = None
                break
            status, wait_error, restart_failed = _wait_for_idle_or_restart(
                name, pane, kind, launch_args, until=("idle",), timeout=remaining
            )
            if restart_failed:
                assert wait_error is not None
                return False, text or "", _format_terminal_error(wait_error)
        if switched_to_new_dialog:
            continue
        if wait_error is None and status == "idle":
            return True, text or "", ""
        detail = _format_terminal_error(wait_error) if wait_error is not None else "timeout"
        retry_text = read_pane_text(pane)
        next_key = dialog_key(retry_text)
        if not next_key or next_key in answered:
            # Nothing dispatch can answer is left; report the pane as it is.
            return False, retry_text or text or "", detail
        text = retry_text


def folder_trust_keys(dialog_text: str) -> list[str] | None:
    """Return keys to confirm a folder-trust dialog, or None if cursor is unclear.

    Claude Code places `No, exit` immediately above `Yes, I trust this folder`
    with the cursor on `No, exit`. Only for that layout does dispatch inspect
    the cursor marker; any other layout keeps pressing `enter`.
    """
    lines = [BOX_DRAWING.sub(" ", line) for line in plain_dialog_lines(dialog_text)]
    for i in range(len(lines) - 2, -1, -1):
        decline = TRUST_FOLDER_DECLINE.match(lines[i])
        accept = TRUST_FOLDER_ACCEPT.match(lines[i + 1])
        if decline is None or accept is None:
            continue
        decline_selected = bool(decline.group("cursor"))
        accept_selected = bool(accept.group("cursor"))
        if decline_selected and not accept_selected:
            return ["down", "enter"]
        if accept_selected and not decline_selected:
            return ["enter"]
        return None
    return ["enter"]


def answer_folder_trust(
    name: str, cwd: str | None, dialog_text: str | None
) -> tuple[bool, str]:
    # A failed dispatch quotes the dialog even when it has no --cwd to trust (#1004).
    if dialog_text is None or not find_trust_folder_dialog(dialog_text):
        return False, dialog_text or ""
    if not cwd or not cwd_is_git_main_or_worktree(cwd):
        return False, dialog_text
    keys = folder_trust_keys(dialog_text)
    if keys is None:
        return False, dialog_text
    try:
        terminal.press(name, *keys)
    except terminal.TerminalError:
        return False, dialog_text
    return True, dialog_text


def answer_add_dir_dialog(
    name: str, args: list[str], dialog_text: str | None
) -> tuple[bool, str]:
    """Answer Claude Code's add-dir trust dialog for the directory we passed.

    `No, exit` is selected, so `Yes, add it` is one key down. Any other
    directory leaves the dialog alone: the caller reports it and fails.
    """
    if dialog_text is None:
        return False, ""
    shown = find_add_dir_dialog(dialog_text)
    if shown is None:
        return False, dialog_text
    if not any(same_directory(shown, target) for target in add_dir_arguments(args)):
        return False, dialog_text
    try:
        terminal.press(name, "down", "enter")
    except terminal.TerminalError:
        return False, dialog_text
    return True, dialog_text


def find_model_error_line(pane_text: str) -> str | None:
    for line in pane_text.splitlines():
        clean = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line).strip()
        lower = clean.lower()
        if (
            "issue with the selected model" in lower
            or "may not exist or you may not have access" in lower
        ):
            return clean
    return None


CODEX_HOOKS_NOTICE = (
    "notice: codex-hooks-need-review Codex 有钩子待 Owner 信任；本次已按 esc 跳过，钩子未运行"
)
CODEX_HOOKS_OPENING_SECONDS = 10.0
CODEX_HOOKS_CLOSE_SECONDS = 5.0
# Test seam: the harness sets both to 0 so codex dispatch tests do not wait out the polls.
CODEX_HOOKS_OPENING_ENV = "LEAD_CODEX_HOOKS_OPENING_SECONDS"
CODEX_HOOKS_CLOSE_ENV = "LEAD_CODEX_HOOKS_CLOSE_SECONDS"
CODEX_HOOKS_POLL_INTERVAL = 0.25
CODEX_HOOKS_VISIBLE_LINES = 20
CODEX_HOOKS_A_TITLE = re.compile(r"^\s*Hooks need review\s*$")
CODEX_HOOKS_A_SKIP = "Continue without trusting (hooks won't run)"
CODEX_HOOKS_A_KEYS = "esc skip"
CODEX_HOOKS_B_COUNT = re.compile(
    r"\b\d+ hooks? needs? review before (?:it|they) can run\b"
)
CODEX_HOOKS_B_KEYS = "t trust all · enter review · esc close"


def find_codex_hooks_review(pane_text: str | None) -> str | None:
    """Return "startup" (界面 A) or "list" (界面 B) when Codex's hooks dialog is visible."""
    if not pane_text:
        return None
    lines = [
        re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line)
        for line in pane_text.splitlines()[-CODEX_HOOKS_VISIBLE_LINES:]
    ]
    if (
        any(CODEX_HOOKS_A_TITLE.match(line) for line in lines)
        and any(CODEX_HOOKS_A_SKIP in line for line in lines)
        and any(CODEX_HOOKS_A_KEYS in line for line in lines)
    ):
        return "startup"
    if (
        any(CODEX_HOOKS_B_COUNT.search(line) for line in lines)
        and any(CODEX_HOOKS_B_KEYS in line for line in lines)
    ):
        return "list"
    return None


def codex_hooks_seconds(env_name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(env_name, default)))
    except ValueError:
        return default


PANE_BUSY_TIMEOUT_SECONDS = 30.0
PANE_BUSY_POLL_INTERVAL = 1.0
PANE_BUSY_TIMEOUT_ENV = "LEAD_PANE_BUSY_TIMEOUT_SECONDS"
PANE_BUSY_INTERVAL_ENV = "LEAD_PANE_BUSY_INTERVAL_SECONDS"


def pane_busy_seconds(env_name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(env_name, default)))
    except ValueError:
        return default


def _start_agent_with_busy_retry(
    pane: str, *, name: str, kind: str, argv: list[str]
) -> terminal.TerminalError | None:
    try:
        terminal.start_agent(pane, name=name, kind=kind, argv=argv)
        return None
    except terminal.TerminalError as error:
        start_error = error
    if start_error.code != "agent_pane_busy":
        return start_error
    busy_timeout = pane_busy_seconds(
        PANE_BUSY_TIMEOUT_ENV, PANE_BUSY_TIMEOUT_SECONDS
    )
    busy_interval = pane_busy_seconds(
        PANE_BUSY_INTERVAL_ENV, PANE_BUSY_POLL_INTERVAL
    )
    start_time = time.monotonic()
    elapsed_sleep = 0.0
    while (
        start_error.code == "agent_pane_busy"
        and (time.monotonic() - start_time) < busy_timeout
        and elapsed_sleep < busy_timeout
    ):
        remaining = busy_timeout - (time.monotonic() - start_time)
        sleep_time = min(busy_interval, remaining) if busy_interval > 0 else 0.0
        time.sleep(sleep_time)
        step = busy_interval if busy_interval > 0 else 1.0
        elapsed_sleep += step
        try:
            terminal.start_agent(pane, name=name, kind=kind, argv=argv)
            return None
        except terminal.TerminalError as error:
            start_error = error
    return start_error


CODEX_INPUT_BOX_LINE = re.compile(r"^›\s+\S")


def find_codex_input_box(pane_text: str | None) -> bool:
    """True when Codex's input box is visible and neither hooks dialog is shown."""
    if not pane_text or find_codex_hooks_review(pane_text) is not None:
        return False
    lines = [
        re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line)
        for line in pane_text.splitlines()[-CODEX_HOOKS_VISIBLE_LINES:]
    ]
    return any(CODEX_INPUT_BOX_LINE.match(line) for line in lines)


def poll_codex_opening_screen(pane: str) -> str | None:
    """Read the pane before the prompt, up to 10s; stop at a hooks dialog or Codex's input box."""
    deadline = time.monotonic() + codex_hooks_seconds(
        CODEX_HOOKS_OPENING_ENV, CODEX_HOOKS_OPENING_SECONDS
    )
    while True:
        text = read_pane_text(pane)
        if (
            find_codex_hooks_review(text) is not None
            or find_codex_input_box(text)
            or time.monotonic() >= deadline
        ):
            return text
        time.sleep(CODEX_HOOKS_POLL_INTERVAL)


def close_codex_hooks_review(name: str, pane: str, pane_text: str | None) -> str | None:
    """Close the hooks dialog with esc only (at most two escs). Return a failure reason or None."""
    text = pane_text
    for _ in range(2):
        if find_codex_hooks_review(text) is None:
            return None
        try:
            terminal.press(name, "esc")
        except terminal.TerminalError:
            return "esc did not close the dialog"
        deadline = time.monotonic() + codex_hooks_seconds(
            CODEX_HOOKS_CLOSE_ENV, CODEX_HOOKS_CLOSE_SECONDS
        )
        while True:
            text = read_pane_text(pane)
            if find_codex_hooks_review(text) is None or time.monotonic() >= deadline:
                break
            time.sleep(CODEX_HOOKS_POLL_INTERVAL)
    if find_codex_hooks_review(text) is None:
        return None
    return "esc did not close the dialog"


def resend_codex_prompt(name: str, pane: str, prompt: str) -> str | None:
    """Send the prompt again after the dialog closed; confirm it reached the screen."""
    rejected = "prompt not accepted after closing the dialog"
    try:
        terminal.send(name, prompt, confirm=True, timeout=60)
    except terminal.TerminalError:
        return rejected
    recent = read_pane_text(pane, source="recent")
    if recent is None or find_codex_hooks_review(recent) is not None:
        return rejected
    first_line = "".join(prompt.split("\n", 1)[0].split())[:40]
    if first_line not in "".join(recent.split()):
        return rejected
    return None


def fail_codex_hooks(pane: str, created_tab_info: dict[str, str] | None, reason: str) -> int:
    _close_terminal(pane, whole_group=bool(created_tab_info))
    print(f"failed: codex hooks need review; {reason}")
    return 4


_MODEL_FAMILY_PREFIXES = (
    "gemini",
    "claude",
    "opus",
    "sonnet",
    "haiku",
    "gpt",
    "deepseek",
    "o1",
    "o3",
)

_MODEL_ALLOWED_KEYWORDS = {
    "gemini",
    "claude",
    "opus",
    "sonnet",
    "haiku",
    "gpt",
    "deepseek",
    "o1",
    "o3",
    "flash",
    "pro",
    "ultra",
    "thinking",
    "preview",
    "mini",
    "max",
    "high",
    "low",
    "medium",
    "default",
}


def _is_recognized_model_name(text: str) -> bool:
    clean = re.sub(r"[()\[\],]", " ", text).strip()
    if not clean:
        return False
    parts = re.split(r"[\s/]+", clean)
    if len(parts) > 6:
        return False
    first = parts[0].lower()
    first_stem = first.split("-")[0]
    if first_stem not in _MODEL_FAMILY_PREFIXES:
        return False
    sub_tokens = [t for t in re.split(r"[\s\-]+", clean) if t]
    if len(sub_tokens) > 8:
        return False
    for token in sub_tokens:
        t_low = token.lower()
        if t_low in _MODEL_ALLOWED_KEYWORDS:
            continue
        if re.match(r"^[vr]?\d+([._][\w]+)*[a-z]?$", t_low):
            continue
        return False
    return True


def extract_agy_status_model(pane_text: str) -> str | None:
    lines = [
        re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", line).strip()
        for line in pane_text.splitlines()
    ]
    non_empty = [line for line in lines if line]
    # Status bar appears in the bottom region of the pane
    candidate_lines = non_empty[-5:]
    for line in reversed(candidate_lines):
        for sep in ("·", "\u00b7", "•"):
            if sep in line:
                part = line.split(sep)[0].strip()
                if _is_recognized_model_name(part):
                    return part
        if _is_recognized_model_name(line):
            return line
    return None


def model_family(model_text: str) -> str | None:
    lower = model_text.lower()
    for family in ("opus", "sonnet", "haiku", "argon", "flash", "pro", "deepseek"):
        if family in lower:
            return family
    if "claude" in lower:
        return "claude"
    if "gemini" in lower:
        return "gemini"
    return None


_PIN_ROLE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_PIN_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(:[a-z]+)?")


def parse_pin_list(values: list[str] | None) -> tuple[dict[str, str], str | None]:
    """Parse repeated ROLE=AGENT pins. An error is a failed: line."""
    pins: dict[str, str] = {}
    for raw in values or []:
        role, sep, agent = raw.partition("=")
        if (
            not sep
            or _PIN_ROLE.fullmatch(role) is None
            or _PIN_AGENT.fullmatch(agent) is None
        ):
            return {}, f"failed: --pin must be ROLE=AGENT, got {raw!r}"
        if role in pins:
            return {}, f"failed: --pin role {role} given more than once"
        pins[role] = agent
    return pins, None


def validate_pins(
    pins: dict[str, str],
    roles: dict[str, Any],
    agents: dict[str, Any],
) -> str | None:
    """Return a failed: line when a pin names a role or agent that cannot be pinned."""
    for role, agent in pins.items():
        definition = roles.get(role)
        if role == "review" and isinstance(definition, dict):
            return "failed: pin review not allowed"
        if (
            not isinstance(definition, dict)
            or definition.get("kind") == "process"
            or not definition.get("letter")
        ):
            return f"failed: pin unknown role {role}"
        pinned_agent, pinned_effort = split_agent_effort(agent)
        if pinned_agent not in agents:
            return f"failed: pin unknown agent {pinned_agent}"
        if pinned_effort is not None:
            kind = agents[pinned_agent].get("kind")
            if pinned_effort not in EFFORT_LEVELS.get(kind, ()):
                return (
                    f"failed: pin {role}={agent} effort {pinned_effort} "
                    f"not supported by kind {kind}"
                )
    return None


def effective_pin(role: str, pins: dict[str, str]) -> tuple[str, str] | None:
    """The pin for this dispatch, if any.

    fixer with no pin of its own keeps implement's pin, because it edits
    the same pull request.
    """
    if role in pins:
        return role, pins[role]
    if role == "fixer" and "implement" in pins:
        return "implement", pins["implement"]
    return None


def pin_definition(
    definition: dict[str, Any],
    agent: str,
    effort: str | None = None,
    agents: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Selection that uses only the pinned agent. The model's source is that agent.

    A pin to an agy agent goes through the account pool at strong tier and
    passes no model: the pool picks the account and its strongest model. The
    pin still never changes to another agent.
    """
    pinned: dict[str, Any] = {"use": agent, "fallback": []}
    letter = definition.get("letter")
    if letter:
        pinned["letter"] = letter
    if effort is not None:
        pinned["effort"] = effort
    if agents is not None and isinstance(agents.get(agent), dict) and agents[agent].get("kind") == "agy":
        pinned["pool"] = "account-pool"
        pinned["tier"] = "strong"
    return pinned


def parse_pick_list(values: list[str] | None) -> tuple[dict[str, str], str | None]:
    """Parse repeated ROLE=AGENT[:LEVEL] picks, reusing the pin parser. An error is a failed: line."""
    picks, error = parse_pin_list(values)
    if error:
        return {}, error.replace("--pin", "--pick")
    return picks, None


def choices_for(definition: dict[str, Any], risk: str) -> list[str]:
    """The choices one risk tier of a role row allows, in the order the table lists them."""
    choices = risk_definition(definition, risk).get("choices")
    if not isinstance(choices, list):
        return []
    return [item for item in choices if isinstance(item, str)]


def validate_picks(
    picks: dict[str, str],
    roles: dict[str, Any],
    risk: str,
) -> str | None:
    """Return a failed: line when a pick names a role that cannot take one, or a value outside its choices.

    test-writer is always judged at high risk, as relay runs it; every other
    role at the dispatch's own risk.
    """
    for role, value in picks.items():
        definition = roles.get(role)
        if (
            not isinstance(definition, dict)
            or definition.get("kind") == "process"
            or not definition.get("letter")
        ):
            return f"failed: pick unknown role {role}"
        tier = "high" if role == "test-writer" else risk
        choices = choices_for(definition, tier)
        if value not in choices:
            return (
                f"failed: pick {role}={value} not in choices: "
                f"{', '.join(choices) or 'none'}"
            )
    return None


def effective_pick(role: str, picks: dict[str, str]) -> tuple[str, str] | None:
    """The pick for this dispatch. fixer with no pick of its own uses implement's, which was checked against implement's choices."""
    if role in picks:
        return role, picks[role]
    if role == "fixer" and "implement" in picks:
        return "implement", picks["implement"]
    return None


def candidate_identity(item: Any) -> tuple[Any, ...]:
    """What makes two fallback items the same choice: agent, model and effort."""
    if isinstance(item, dict) and not isinstance(item.get("agent"), str):
        return ("raw", json.dumps(item, sort_keys=True))
    effort = item.get("effort") if isinstance(item, dict) else None
    return (candidate_agent(item), candidate_model(item), effort)


def pick_definition(definition: dict[str, Any], choice: str) -> dict[str, Any]:
    """Selection with the picked AGENT[:LEVEL] first.

    The row's own agent (with its model and effort) and its fallbacks follow,
    and any later copy of an agent already listed is dropped. The pick
    therefore changes only what runs first; a failed pick still falls through.
    """
    agent, effort = split_agent_effort(choice)
    original: dict[str, Any] = {"agent": definition["use"]}
    if isinstance(definition.get("model"), str) and definition["model"]:
        original["model"] = definition["model"]
    if isinstance(definition.get("effort"), str) and definition["effort"]:
        original["effort"] = definition["effort"]
    picked: dict[str, Any] = {"use": agent, "fallback": []}
    if effort is not None:
        picked["effort"] = effort
    letter = definition.get("letter")
    if letter:
        picked["letter"] = letter
    seen = {(agent, None, effort)}
    for item in [original, *definition.get("fallback", [])]:
        identity = candidate_identity(item)
        if identity in seen:
            continue
        seen.add(identity)
        picked["fallback"].append(item)
    return picked


def pinned_exhaustion_until(
    agent_name: str,
    agents: dict[str, Any],
    claude_gate_off: bool = False,
    claude_usage_threshold: float = 70.0,
) -> str | None:
    """Earliest until when the pinned agent, or Claude Code for a claude agent, is exhausted.

    With the usage gate off, the Claude Code exhaustion record does not count.
    When the current account's 5-hour usage reading is available, it overrides
    the ``claude-code`` record (below ``claude_usage_threshold`` is not
    exhausted), while the pinned agent's own exhaustion record still counts.
    """
    now = datetime.now(timezone.utc)
    # #2426: an agy-kind pin is judged by agy-swap's accounts, like a dispatched agy.
    untils: list[str] = []
    own_until = active_exhaustion_until(agent_name, now, agents=agents)
    if own_until is not None:
        untils.append(own_until)
    agent = agents.get(agent_name)
    gate_off = claude_gate_off or usage_gate_is_off(claude_usage_threshold)
    if (
        isinstance(agent, dict)
        and agent.get("kind") == "claude"
        and not gate_off
        and not (agent_name == "claude-code" and own_until is not None)
        and is_claude_code_exhausted()
    ):
        usage = read_claude_5h_usage()
        if usage is None or usage >= claude_usage_threshold:
            claude_until = active_exhaustion_until("claude-code", now)
            if claude_until is not None:
                untils.append(claude_until)
    best: tuple[datetime, str] | None = None
    for until_str in untils:
        until_dt = _parse_until(until_str)
        if until_dt is None:
            continue
        if best is None or until_dt < best[0]:
            best = (until_dt, until_str)
    return None if best is None else best[1]


def reject_pinned_agent(
    role: str,
    pin_role: str,
    agent_name: str,
    agents: dict[str, Any],
    table: dict[str, Any],
    avoid_model: str | None,
    skipped: set[str],
    pooled: bool = False,
) -> tuple[str, int] | None:
    """A pin that cannot run. None means dispatch this agent with no fallback.

    A pooled pin has no model of its own yet and its accounts are judged by the
    pool at pick time, so the static model and agent-level exhaustion checks are skipped.
    """
    threshold = usage_threshold(table)
    if not pooled:
        model = agent_model(agents[agent_name])
        if avoid_model and model == avoid_model:
            return f"failed: pin {agent_name} model equals avoid-model", 4
        until = pinned_exhaustion_until(
            agent_name,
            agents,
            claude_gate_off=usage_gate_is_off(threshold),
            claude_usage_threshold=threshold,
        )
        if until is not None:
            return f"exhausted: earliest={until} pin={pin_role}={agent_name}", 1
    agent = agents[agent_name]
    if agent.get("kind") == "claude":
        skip, _reason = should_skip_claude_worker(role, threshold)
        if skip:
            return (
                f"failed: no available agent for role {role!r} "
                f"pin={pin_role}={agent_name}",
                4,
            )
    if agent_name in skipped:
        return (
            f"failed: no available agent for role {role!r} "
            f"pin={pin_role}={agent_name}",
            4,
        )
    return None


def is_model_mismatch(requested_id: str, shown_model: str) -> bool:
    req_fam = model_family(requested_id)
    shown_fam = model_family(shown_model)
    if req_fam and shown_fam and req_fam != shown_fam:
        return True
    req_lower = requested_id.lower()
    shown_lower = shown_model.lower()
    if (
        ("claude" in req_lower or "opus" in req_lower or "sonnet" in req_lower or "haiku" in req_lower)
        and "gemini" in shown_lower
    ):
        return True
    if (
        "gemini" in req_lower
        and ("claude" in shown_lower or "opus" in shown_lower or "sonnet" in shown_lower or "haiku" in shown_lower)
    ):
        return True
    return False


AGY_MODELS_TIMEOUT_SECONDS = 20


def parse_agy_models(output: str) -> list[str]:
    """Parse model IDs from `agy models` output (`<id>\\t<display name>` rows)."""
    models: list[str] = []
    seen: set[str] = set()
    for raw_line in output.splitlines():
        if "\t" not in raw_line:
            continue
        model_id = raw_line.split("\t", 1)[0].strip()
        if model_id and model_id not in seen:
            seen.add(model_id)
            models.append(model_id)
    return models


def check_agy_model_available(requested_model: str) -> tuple[bool, list[str], str | None]:
    """Verify `requested_model` via `agy models`.

    Returns `(allowed, listed_models, warn_reason)`. When `agy models` fails,
    times out, or yields no models, returns `(True, [], reason)` so dispatch warns
    and proceeds rather than blocking on the probe itself.
    """
    try:
        proc = subprocess.run(
            ["agy", "models"],
            text=True,
            capture_output=True,
            timeout=AGY_MODELS_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return True, [], f"超时 {AGY_MODELS_TIMEOUT_SECONDS} 秒"
    except OSError as error:
        detail = " ".join(str(error).split())[:160] or "执行失败"
        return True, [], detail
    if proc.returncode != 0:
        err_lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
        out_lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        detail = err_lines[-1] if err_lines else (out_lines[-1] if out_lines else "")
        detail = " ".join(detail.split())[:160]
        reason = f"退出码 {proc.returncode}：{detail}" if detail else f"退出码 {proc.returncode}"
        return True, [], reason
    listed = parse_agy_models(proc.stdout)
    if not listed:
        return True, [], "未解析出模型列表"
    if requested_model in listed:
        return True, listed, None
    return False, listed, None


def tests_first(options: argparse.Namespace) -> bool:
    """A relay starts at test-writer only for high risk (#46)."""
    return (
        bool(getattr(options, "relay", False))
        and getattr(options, "risk", None) == "high"
        and getattr(options, "no_tests_first", None) is None
    )


def capacity_gate(
    options: argparse.Namespace,
    table: dict[str, Any],
    role: str,
    name: str,
) -> tuple[int | None, str]:
    """Decide whether a dispatch may go on now (#808, #810).

    Returns (None, "") to go on, (3, "") when the worker must wait and the
    caller returns that code, or (None, queued_line) when a relay's first
    implementer is queued: the caller starts the relay without a tab.
    """
    relay = bool(getattr(options, "relay", False))
    if tests_first(options):
        # The relay starts its implementer later, after test-writer; nothing starts or queues here.
        return None, ""
    new_tab = bool(getattr(options, "new_tab", False))
    # A --name/--pane relay cannot queue (the relay only opens new tabs), so it is
    # counted but never made to wait: the lead's exit code stays 0 (#810).
    counting_only = relay and not new_tab
    started, note = capacity.admit(
        name,
        role,
        table.get("max_working_workers"),
        queue=not counting_only,
        per_worker=quota_per_worker(table),
    )
    if started:
        if note:
            print(note, file=sys.stderr)
        return None, ""
    if counting_only:
        print(
            "capacity: over limit, --relay with --name/--pane counted, not queued",
            file=sys.stderr,
        )
        return None, ""
    if relay:
        # The relay opens the tab once a slot frees up, so this one stops before any tab (#810).
        return None, "queued: " + note.removeprefix("busy: ")
    print(note)
    return 3, ""


def quota_per_worker(table: dict[str, Any]) -> float:
    """GitHub quota one worker-hour is priced at (#891); the default lives in capacity.py."""
    value = table.get("github_quota_per_worker_hour")
    if value is None:
        return capacity.DEFAULT_GITHUB_QUOTA_PER_WORKER_HOUR
    return float(value)


def command_capacity(table: dict[str, Any]) -> int:
    cap = table.get("max_working_workers")
    source = table.get("_max_working_source", "default")
    try:
        snap = capacity.snapshot()
    except OSError as error:
        print(f"failed: dispatch queue cannot be read: {error}")
        return 1
    working = "unknown" if snap["working"] is None else str(snap["working"])
    print(f"max_working_workers={'null' if cap is None else cap} source={source}")
    print(f"working={working} admitted={snap['admitted']} waiting={len(snap['waiting'])}")
    print(capacity.github_status(quota_per_worker(table), admitted=snap["admitted"]))
    for rank, item in enumerate(snap["waiting"], start=1):
        print(
            f"{rank} {item['name']} role={item['role']} "
            f"project={item['project']} waited={item['waited']}m"
        )
    return 0


DECISIONS_FILE = "decisions.md"


def find_ticket_gate_script() -> Path:
    env_override = os.environ.get("LEAD_TICKET_GATE_SCRIPT")
    if env_override:
        return Path(env_override)
    return Path(__file__).resolve().with_name("ticket-gate.py")


def first_output_line(*streams: str, default: str = "") -> str:
    for text in streams:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
    return default


def append_decision(coord_dir: Path, line: str) -> None:
    decisions = coord_dir / DECISIONS_FILE
    prefix = ""
    if decisions.is_file():
        content = decisions.read_text(encoding="utf-8")
        if content and not content.endswith("\n"):
            prefix = "\n"
    coord_dir.mkdir(parents=True, exist_ok=True)
    with open(decisions, "a", encoding="utf-8") as handle:
        handle.write(f"{prefix}{line}\n")


DISPATCH_PAUSED_FILE = "dispatch-paused.json"


def resolve_dispatch_coord_dir(options: argparse.Namespace) -> Path:
    """Resolve coordination directory for dispatch brake checks."""
    raw_coord = getattr(options, "coord_dir", None)
    if raw_coord is not None:
        return Path(raw_coord)

    raw_cwd = getattr(options, "cwd", None)
    if raw_cwd and Path(raw_cwd).exists():
        return coordfile.default_coord_dir(Path(raw_cwd).resolve())
    return coordfile.default_coord_dir(Path.cwd())


def read_dispatch_paused(coord_dir: Path) -> dict[str, Any]:
    """Read <coord-dir>/dispatch-paused.json; malformed or unreadable files fail closed."""
    path = Path(coord_dir) / DISPATCH_PAUSED_FILE
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            return {
                "paused": True,
                "pause_merge": True,
                "reason": "dispatch-paused.json broken symlink",
                "error": "broken symlink",
            }
        return {
            "paused": False,
            "pause_merge": False,
            "reason": "",
            "error": None,
        }
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "paused": True,
            "pause_merge": True,
            "reason": f"dispatch-paused.json unreadable: {exc}",
            "error": str(exc),
        }

    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        return {
            "paused": True,
            "pause_merge": True,
            "reason": f"dispatch-paused.json malformed: {exc}",
            "error": str(exc),
        }
    if not isinstance(data, dict):
        return {
            "paused": True,
            "pause_merge": True,
            "reason": "dispatch-paused.json must be a JSON object",
            "error": "not an object",
        }

    paused = data.get("paused", False)
    pause_merge = data.get("pause_merge", False)
    if not isinstance(paused, bool) or not isinstance(pause_merge, bool):
        return {
            "paused": True,
            "pause_merge": True,
            "reason": "dispatch-paused.json paused flags must be booleans",
            "error": "invalid boolean",
        }
    return {
        "paused": paused,
        "pause_merge": pause_merge,
        "reason": str(data.get("reason") or "").strip(),
        "error": None,
    }


def dispatch_worker(
    options: argparse.Namespace,
    table: dict[str, Any],
) -> int:
    gate_state: dict[str, Any] = {
        "gate_checked": False,
        "skip_gate": None,
        "gate_first": "",
    }
    code = _dispatch_worker_impl(options, table, gate_state)
    if (
        code == 0
        and gate_state["gate_checked"]
        and gate_state["skip_gate"] is not None
        and not getattr(options, "gate_passed", False)
    ):
        stamped = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()
        coord_dir = getattr(options, "coord_dir", None)
        if coord_dir is None:
            coord_dir = coordinator_directory(current_checkout())
        append_decision(
            Path(coord_dir),
            f"- {stamped} #{options.issue} 跳过闸派出：{gate_state['skip_gate'].strip()}；闸：{gate_state['gate_first']}",
        )
        print(f"gate-skipped: #{options.issue}")
    return code


def _dispatch_worker_impl(
    options: argparse.Namespace,
    table: dict[str, Any],
    gate_state: dict[str, Any],
) -> int:
    roles = table["roles"]
    agents = table["agents"]
    role = options.role

    if role not in roles:
        print(f"failed: unknown role {role!r}")
        return 4

    definition = roles[role]
    if definition.get("kind") == "process":
        print(f"failed: role {role!r} is a process")
        return 4
    definition = risk_definition(definition, options.risk)

    pause_state = read_dispatch_paused(resolve_dispatch_coord_dir(options))
    if pause_state["paused"]:
        detail = f": {pause_state['reason']}" if pause_state["reason"] else ""
        print(f"refused: dispatch paused (dispatch_paused){detail}")
        return 4

    pinned_role = ""
    pinned_agent = ""
    pinned_pool = False
    raw_pins = list(getattr(options, "pin", None) or [])
    pins, pin_error = parse_pin_list(raw_pins)
    if pin_error:
        print(pin_error)
        return 4
    pin_error = validate_pins(pins, roles, agents)
    if pin_error:
        print(pin_error)
        return 4
    if pins and (options.model is not None or options.account is not None):
        print("failed: --pin cannot combine with --model/--account")
        return 4
    # Every pick is checked at dispatch start, against its own role's choices,
    # so a relay that forwards them fails here and never opens a tab.
    picks, pick_error = parse_pick_list(list(getattr(options, "pick", None) or []))
    if pick_error:
        print(pick_error)
        return 4
    pick_error = validate_picks(picks, roles, options.risk)
    if pick_error:
        print(pick_error)
        return 4
    if picks and (options.model is not None or options.account is not None):
        print("failed: --pick cannot combine with --model/--account")
        return 4
    if role == "review" and "review" in picks and not getattr(options, "avoid_model", None):
        print("failed: pick review requires --avoid-model")
        return 4
    chosen = effective_pin(role, pins)
    if chosen is not None:
        pinned_role, pinned_value = chosen
        pinned_agent, pinned_effort = split_agent_effort(pinned_value)
        definition = pin_definition(definition, pinned_agent, pinned_effort, agents)
        pinned_pool = definition.get("pool") == "account-pool"
        rejection = reject_pinned_agent(
            role,
            pinned_role,
            pinned_agent,
            agents,
            table,
            getattr(options, "avoid_model", None),
            skipped_agents(options.skip),
            pooled=pinned_pool,
        )
        if rejection is not None:
            print(rejection[0])
            return rejection[1]
    chosen_pick = effective_pick(role, picks)
    if chosen_pick is not None and chosen is not None:
        print(f"pick ignored: {role} is pinned", file=sys.stderr)
        chosen_pick = None

    skip_gate = getattr(options, "skip_gate", None)
    if skip_gate is not None and not skip_gate.strip():
        print("invalid: --skip-gate 理由不能为空")
        return 2

    no_tests_first = getattr(options, "no_tests_first", None)
    if no_tests_first is not None:
        if not no_tests_first.strip():
            print("invalid: --no-tests-first 理由不能为空")
            return 2
        if not getattr(options, "relay", False):
            print("invalid: --no-tests-first 只用于 --relay")
            return 2
        if options.risk == "high":
            print("refused: 高风险单不许 --no-tests-first，一律先写测试")
            return 3
    if tests_first(options) and not getattr(options, "new_tab", False):
        print("refused: 高风险先写测试的 --relay 要用 --new-tab（不带 --name/--pane）")
        return 3

    if getattr(options, "relay", False):
        if role not in ("implement", "test-writer"):
            print("failed: --relay is only supported for implement and test-writer")
            return 4
        if not options.prefix:
            print("failed: --relay requires --prefix")
            return 4
        if options.issue is None or options.tag is not None:
            print("failed: --relay requires --issue and does not accept --tag")
            return 4
        if not getattr(options, "target", None):
            print("failed: --relay requires --target")
            return 4
        if getattr(options, "worktree_root", None) is None:
            print("failed: --relay requires --worktree-root")
            return 4

        if not getattr(options, "gate_passed", False):
            ticket_gate_script = find_ticket_gate_script()
            gate_command = [
                sys.executable,
                str(ticket_gate_script),
                "--check",
                str(options.issue),
            ]
            coord_dir = getattr(options, "coord_dir", None)
            if coord_dir is None:
                coord_dir = coordinator_directory(current_checkout())
            if coord_dir:
                gate_command.extend(["--coord-dir", str(coord_dir)])
            if options.prefix:
                gate_command.extend(["--prefix", str(options.prefix)])
            try:
                gate_res = subprocess.run(gate_command, capture_output=True, text=True)
            except OSError as exc:
                gate_state["gate_first"] = first_output_line(str(exc), default="")
                if skip_gate is None:
                    sys.stderr.write(f"{exc}\n")
                    print(f'refused: #{options.issue} 未过闸（要强派加 --skip-gate "<理由>"）')
                    return 3
            else:
                gate_state["gate_first"] = first_output_line(
                    gate_res.stdout, gate_res.stderr, default=""
                )
                if gate_res.returncode != 0 and skip_gate is None:
                    if gate_res.stdout:
                        sys.stdout.write(gate_res.stdout)
                        if not gate_res.stdout.endswith("\n"):
                            sys.stdout.write("\n")
                    if gate_res.stderr:
                        sys.stderr.write(gate_res.stderr)
                    print(f'refused: #{options.issue} 未过闸（要强派加 --skip-gate "<理由>"）')
                    return 3
            gate_state["gate_checked"] = True
            gate_state["skip_gate"] = skip_gate

    # Before any slot, lock, or tab is taken; a worker started in an existing pane is refused too.
    try:
        privacy_guard_env(getattr(options, "coord_dir", None))
    except PrivacyGuardError as error:
        print(f"failed: {error}")
        return 4

    name = ""
    pane = ""
    queued_note = ""
    if getattr(options, "new_tab", False):
        if not options.prefix or not options.cwd:
            print("failed: --new-tab requires --prefix and --cwd")
            return 4
        if (options.issue is None and options.tag is None) or (
            options.issue is not None and options.tag is not None
        ):
            print("failed: --new-tab requires either --issue or --tag")
            return 4
        letter = roles[role].get("letter")
        if not letter:
            print(f"failed: role {role!r} has no letter")
            return 4
        suffix = options.issue if options.issue is not None else options.tag
        name = f"{options.prefix}-{letter}{suffix}"
        waited, queued_note = capacity_gate(options, table, role, name)
        if waited is not None:
            return waited
        code, _, err = check_tab_availability(name)
        if code != 0:
            print(f"failed: {err}")
            return code
    else:
        if not options.name or not options.pane:
            print("failed: missing --name or --pane")
            return 4
        name = options.name
        pane = options.pane
        waited, _ = capacity_gate(options, table, role, name)
        if waited is not None:
            return waited

    if "alternate" in definition:
        issue_number = parse_issue_number(name)
        if issue_number is not None and issue_number % 2 != 0:
            definition = json.loads(json.dumps(definition))
            definition["use"] = definition["alternate"]
            # The row's effort belongs to the first agent, not to the alternate.
            definition.pop("effort", None)

    picked = chosen_pick[1] if chosen_pick is not None else None
    if picked is not None:
        definition = pick_definition(definition, picked)

    skipped = skipped_agents(options.skip)
    table_path = options.table
    pool_script = find_pool_script(table_path.parent)

    threshold = usage_threshold(table)

    use_pool = False
    pool_tier = "flash"
    pool_model: str | None = None
    has_temporary_selection = options.model is not None or options.account is not None

    if uses_account_pool(definition, agents):
        use_pool = True
        pool_tier, pool_model = pool_pick_tier_model(
            definition, options.risk, options.model
        )
    else:
        use_pool = False
        if options.model is not None:
            pool_model = options.model

    if not use_pool and options.account is not None:
        print("failed: --account only applies to pool roles")
        return 4

    agent_id: str = ""
    kind: str = ""
    args: list[str] = []
    account: str = "none"
    model: str = "none"
    lock: str | None = None
    pool_tag: str = ""
    effort_used: str | None = None

    avoid_model = getattr(options, "avoid_model", None)
    # A review may fall back to the author's model at low/normal risk, but only
    # after every differing candidate has been tried. High risk never does.
    allow_same_model = role == "review" and options.risk != "high"
    if avoid_model and not allow_same_model:
        all_models: list[str | None] = []
        if use_pool:
            all_models.append(pool_model)
        else:
            all_models.append(
                resolve_candidate_model(
                    0, definition["use"], definition, agents, override_model=options.model
                )
            )
        for idx, cand in enumerate(definition.get("fallback", []), start=1):
            all_models.append(resolve_candidate_model(idx, cand, definition, agents))

        if all_models and all(m is not None and m == avoid_model for m in all_models):
            print(f"failed: no candidate differs from {avoid_model}")
            return 4

    if use_pool and pool_model and avoid_model and pool_model == avoid_model:
        static = resolve_fallback_agent(
            role, definition, agents, skipped, threshold=threshold, avoid_model=avoid_model,
            allow_same_model=allow_same_model
        )
        if static is None:
            print(f"failed: no available agent for role {role!r}")
            return 4
        agent_id, agent_info, args, model, effort_used = static
        kind = agent_info["kind"]
        account = "none"
        lock = None
    elif use_pool:
        # A row or pin that names a model picks by that model only; a tier would
        # let the pool hand the ticket to another agent that shares the tier.
        res = query_pool_pick(
            tier=pool_tier,
            table_path=table_path,
            hold=True,
            owner_pid=os.getpid(),
            model=pool_model,
            account=options.account,
        )

        if res.status == "busy":
            print(res.raw_output)
            return 3

        if res.status == "exhausted":
            if has_temporary_selection:
                print(res.raw_output)
                return 1
            static = resolve_fallback_agent(
                role, definition, agents, skipped, threshold=threshold, avoid_model=avoid_model,
                allow_same_model=allow_same_model
            )
            if static is None:
                print(res.raw_output)
                return 1

            agent_id, agent_info, args, model, effort_used = static
            kind = agent_info["kind"]
            account = "none"
            lock = None
            pool_tag = " pool=exhausted"
            first_line = res.raw_output.splitlines()[0]
            print(
                f"account-pool exhausted ({first_line}) "
                f"\u2192 fallback {agent_id}",
                file=sys.stderr,
            )

        elif res.status == "unavailable":
            if has_temporary_selection:
                if res.missing:
                    print("failed: pool missing")
                else:
                    print(f"failed: pool {res.detail}")
                return 4
            if res.missing:
                print(f"account-pool fallback: {res.error_detail}", file=sys.stderr)
                if definition.get("model"):
                    static = resolve_fallback_agent(
                        role, definition, agents, skipped, threshold=threshold, avoid_model=avoid_model,
                        allow_same_model=allow_same_model
                    )
                else:
                    static = resolve_static_agent(
                        role, definition, agents, skipped, threshold=threshold, avoid_model=avoid_model,
                        allow_same_model=allow_same_model
                    )
                if static is None:
                    print(f"failed: no available agent for role {role!r}")
                    return 4
                agent_id, agent_info, args, model, effort_used = static
                kind = agent_info["kind"]
                account = "none"
                lock = None
                pool_tag = " pool=missing"
            else:
                static = resolve_fallback_agent(
                    role, definition, agents, skipped, threshold=threshold, avoid_model=avoid_model,
                    allow_same_model=allow_same_model
                )
                if static is None:
                    print(f"failed: pool {res.detail}")
                    return 4
                agent_id, agent_info, args, model, effort_used = static
                kind = agent_info["kind"]
                account = "none"
                lock = None
                pool_tag = " pool=error"
                print(
                    f"account-pool error ({res.detail}) "
                    f"\u2192 fallback {agent_id}",
                    file=sys.stderr,
                )
        else:
            lock = res.lock or None

            if pinned_pool and res.agent != pinned_agent:
                # The strong tier should hold only agy; a pool that hands out another
                # agent is treated as exhausted, and the pin never moves.
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                print(f"exhausted: pool gave agent={res.agent} pin={pinned_role}={pinned_agent}")
                return 1

            if res.env and res.env != "none":
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                print("failed: unexpected env")
                return 4

            if res.agent in skipped:
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                if has_temporary_selection:
                    print(f"failed: picked agent {res.agent} is skipped")
                    return 4
                static = resolve_static_agent(
                    role, definition, agents, skipped, threshold=threshold, avoid_model=avoid_model,
                    allow_same_model=allow_same_model
                )
                if static is None:
                    print(f"failed: no available agent for role {role!r}")
                    return 4
                agent_id, agent_info, args, model, effort_used = static
                kind = agent_info["kind"]
                account = "none"
            elif avoid_model and res.model == avoid_model:
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                static = resolve_fallback_agent(
                    role, definition, agents, skipped, threshold=threshold, avoid_model=avoid_model,
                    allow_same_model=allow_same_model
                )
                if static is None:
                    print(f"failed: no available agent for role {role!r}")
                    return 4
                agent_id, agent_info, args, model, effort_used = static
                kind = agent_info["kind"]
                account = "none"
            else:
                agent_id = res.agent
                account = res.account or "none"
                model = res.model
                if res.agent == "agy":
                    static_args = list(agents["agy"]["args"])
                    if "--model" in static_args:
                        idx = static_args.index("--model")
                        if idx + 1 < len(static_args):
                            static_args[idx + 1] = model
                        else:
                            static_args.append(model)
                    else:
                        static_args.extend(["--model", model])
                    args = [expand_home_argument(a) for a in static_args]
                    kind = agents["agy"]["kind"]
                    model = model or agent_model(
                        {"kind": kind, "args": args}, args
                    )
                else:
                    if res.agent in agents:
                        kind = agents[res.agent]["kind"]
                    else:
                        kind = res.agent
                    pool_args = merge_pool_arguments(
                        res.agent,
                        res.args,
                        res.model,
                        agents,
                        table.get("_local_agent_args", set()),
                    )
                    args = [expand_home_argument(a) for a in pool_args]
                    model = model or agent_model(
                        {"kind": kind, "args": args}, args
                    )
                    if kind == "claude":
                        skip_claude, reason = should_skip_claude_worker(
                            role, threshold
                        )
                        if skip_claude:
                            if lock:
                                release_pool_lock(pool_script, lock)
                                lock = None
                            if reason:
                                print(reason, file=sys.stderr)
                            static = resolve_fallback_agent(
                                role,
                                definition,
                                agents,
                                skipped,
                                threshold=threshold,
                                avoid_model=avoid_model,
                                allow_same_model=allow_same_model,
                            )
                            if static is None:
                                print(
                                    f"failed: no available agent for role {role!r}"
                                )
                                return 4
                            agent_id, agent_info, args, model, effort_used = static
                            kind = agent_info["kind"]
                            account = "none"
    else:
        static, _ = select_non_pool_agent(
            role,
            definition,
            agents,
            skipped,
            threshold=threshold,
            avoid_model=avoid_model,
            allow_same_model=allow_same_model,
            check_primary_exhaustion=not pinned_agent and options.model is None,
            emit_stderr=True,
        )
        if static is None:
            suffix = (
                f" pin={pinned_role}={pinned_agent}" if pinned_agent else ""
            )
            print(f"failed: no available agent for role {role!r}{suffix}")
            return 4
        agent_id, agent_info, args, model, effort_used = static
        kind = agent_info["kind"]
        account = "none"
        lock = None
        if options.model is not None:
            flag = "-m" if "-m" in args else "--model" if "--model" in args else None
            if flag is None and kind == "codex":
                flag = "-m"
                args.extend([flag, options.model])
            elif flag is None:
                print(
                    f"failed: --model not supported by static agent {agent_id}"
                )
                return 4
            else:
                model_index = args.index(flag)
                if model_index + 1 < len(args):
                    args[model_index + 1] = options.model
                else:
                    args.append(options.model)
            model = options.model

    if pinned_agent and agent_id != pinned_agent:
        if lock:
            release_pool_lock(pool_script, lock)
            lock = None
        print(
            f"failed: no available agent for role {role!r} "
            f"pin={pinned_role}={pinned_agent}"
        )
        return 4

    if tests_first(options):
        # Tests first: relay starts the implementer after test-writer has run,
        # so this call only resolves the worker's agent, account, and model.
        if lock:
            release_pool_lock(pool_script, lock)
            lock = None
        print("高风险：实现者由 relay 在测试就位后派出")
        return launch_relay_for_worker(options, agent_id, account, model, impl_effort=effort_used)

    if queued_note:
        # Machine full: the relay opens the implementer's tab and starts it once a slot frees up (#810).
        if lock:
            release_pool_lock(pool_script, lock)
            lock = None
        print(queued_note)
        return launch_relay_for_worker(
            options, agent_id, account, model, start="queued-implement", impl_effort=effort_used
        )

    checked_model = argument_value(args, "--model") if kind == "agy" else None
    if checked_model:
        allowed, listed_models, warn_reason = check_agy_model_available(checked_model)
        if warn_reason:
            print(f"warn: 没法核对 agy 模型名（{warn_reason}）", file=sys.stderr)
        elif not allowed:
            if lock:
                release_pool_lock(pool_script, lock)
                lock = None
            detail = f"agy 没有模型 {checked_model}；agy models 列出：{', '.join(listed_models)}"
            record_model_rejection(pool_script, kind, account, checked_model, detail)
            print(f"failed: model error {detail} agent={agent_id} account={account} model={model}")
            return 4

    prompt = options.prompt
    use_hc_one_step = (
        getattr(options, "new_tab", False)
        and terminal.backend(terminal.Place()) == "hc"
    )
    created_tab_info: dict[str, str] | None = None
    if getattr(options, "new_tab", False) and not use_hc_one_step:
        try:
            info = open_tab(name, options.cwd, getattr(options, "coord_dir", None))
        except (PrivacyGuardError, terminal.TerminalError) as error:
            if lock:
                release_pool_lock(pool_script, lock)
                lock = None
            print(f"failed: {error}")
            return 4
        pane = info.ref
        created_tab_info = {"tab_id": info.group, "pane_id": info.ref}

    # #2387: a static agy that times out on its quota screen is recorded, stopped,
    # and replaced by the next candidate in the same pane under the same name.
    switched_from: set[str] = set()
    resume_id = str(getattr(options, "resume", None) or "").strip()

    def _next_after_quota(
        quota_screen: str | None, quota_line: str
    ) -> tuple[str, dict[str, Any], list[str], str, Optional[str]] | None:
        record_agent_quota(
            pool_script, agent_id, model, quota_line,
            agy_resets_in_until(quota_screen),
        )
        if use_hc_one_step:
            if pane:
                _close_terminal(pane, whole_group=True)
        else:
            stop_stuck_agent(name)
        switched_from.add(agent_id)
        choice = resolve_fallback_agent(
            role, definition, agents, skipped | switched_from,
            threshold=threshold, avoid_model=avoid_model,
            allow_same_model=allow_same_model,
        )
        if choice is not None:
            print(
                f"startup quota: {agent_id} ({quota_line}) "
                f"→ fallback {choice[0]}",
                file=sys.stderr,
            )
        return choice

    def _reject_unavailable_agy_fallback(
        next_args: list[str], next_agent: str, next_kind: str, next_model_val: str
    ) -> bool:
        next_model = argument_value(next_args, "--model") if next_kind == "agy" else None
        if not next_model:
            return False
        allowed, listed_models, warn_reason = check_agy_model_available(next_model)
        if warn_reason:
            print(f"warn: 没法核对 agy 模型名（{warn_reason}）", file=sys.stderr)
            return False
        if not allowed:
            if created_tab_info and pane:
                _close_terminal(pane, whole_group=True)
            detail = (
                f"agy 没有模型 {next_model}；agy models 列出："
                f"{', '.join(listed_models)}"
            )
            print(
                f"failed: model error {detail} "
                f"agent={next_agent} account={account} model={next_model_val}"
            )
            return True
        return False

    while True:
        selected_agent = agents.get(agent_id)
        use_agy_swap = (
            kind == "agy"
            and isinstance(selected_agent, dict)
            and selected_agent.get("launcher") == AGY_SWAP_LAUNCHER
        )
        # #2390: a closed Claude worker comes back in its recorded session.
        launch_args = list(args)
        if resume_id and kind == "claude":
            launch_args.extend(["--resume", resume_id])

        if use_hc_one_step:
            hc_argv = list(launch_args)
            if use_agy_swap:
                agy_swap = shutil.which("agy-swap")
                if not agy_swap:
                    print(
                        f"warn: 没找到 agy-swap，{name} 按普通 agy 启动（中途用完不会换号）",
                        file=sys.stderr,
                    )
                else:
                    inner = launch_args[1:] if launch_args[:1] == ["agy"] else launch_args
                    hc_argv = [os.path.abspath(agy_swap), "run", "--", *inner]
            try:
                guard_env = privacy_guard_env(getattr(options, "coord_dir", None))
                info = terminal.launch(
                    terminal.LaunchSpec(
                        name=name,
                        place=terminal.Place(),
                        cwd=Path(options.cwd),
                        argv=hc_argv,
                        kind=kind,
                        env=guard_env,
                        labels={"orc.managed": "1"},
                        session_id=resume_id if (resume_id and kind == "claude") else None,
                    )
                )
            except (PrivacyGuardError, terminal.TerminalError) as error:
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                detail = (
                    _format_terminal_error(error)
                    if isinstance(error, terminal.TerminalError)
                    else str(error)
                )
                print(f"failed: {detail}")
                return 4
            pane = info.ref
            created_tab_info = {"tab_id": info.group, "pane_id": info.ref}

            try:
                status = terminal.wait_status(
                    pane,
                    until=("idle", "blocked", "done"),
                    timeout=codex_hooks_seconds("LEAD_HC_START_WAIT_SECONDS", 30.0),
                )
                wait_error = None
            except terminal.TerminalError as error:
                status = None
                wait_error = error
            pane_text = read_pane_text(pane)

            if status == "idle":
                break
            if (
                kind == "agy"
                and not pinned_agent
                and account == "none"
                and lock is None
                and pane_text is not None
            ):
                quota_line = find_agy_startup_quota_line(pane_text)
                if quota_line is not None:
                    next_choice = _next_after_quota(pane_text, quota_line)
                    created_tab_info = None
                    pane = ""
                    if next_choice is not None:
                        agent_id, agent_info, args, model, effort_used = next_choice
                        kind = agent_info["kind"]
                        if _reject_unavailable_agy_fallback(args, agent_id, kind, model):
                            return 4
                        continue
            model_error_line = (
                find_model_error_line(pane_text)
                if pane_text and (status in ("done", None) or (wait_error is not None and wait_error.kind == "gone"))
                else None
            )
            if model_error_line:
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                if created_tab_info and pane:
                    _close_terminal(pane, whole_group=True)
                record_model_rejection(pool_script, kind, account, model, model_error_line)
                print(
                    f"failed: model error {model_error_line} "
                    f"agent={agent_id} account={account} model={model}"
                )
                return 4
            if status == "blocked":
                settings_detail = (
                    find_settings_warning(pane_text) if pane_text is not None else None
                )
                if settings_detail is not None:
                    if lock:
                        release_pool_lock(pool_script, lock)
                        lock = None
                    _close_terminal(pane, whole_group=True)
                    print(f"failed: settings-warning {settings_detail}")
                    return 4
                if kind == "codex" and pane_text and find_codex_hooks_review(pane_text) is not None:
                    break
                ready, dialog_text, wait_detail = answer_startup_dialogs(
                    name,
                    pane,
                    pane_text,
                    getattr(options, "cwd", None),
                    args,
                    kind,
                    launch_args,
                )
                if ready:
                    break
                start_detail = "agent_not_ready"
                if wait_detail:
                    start_detail = f"{start_detail} {wait_detail}"
                if dialog_text:
                    dialog_line = re.sub(r"\s+", " ", dialog_text).strip()
                    start_detail = f"{start_detail} {dialog_line}".rstrip()
            else:
                if kind == "codex" and pane_text and find_codex_hooks_review(pane_text) is not None:
                    break
                if wait_error is not None:
                    start_detail = _format_terminal_error(wait_error)
                elif status == "done":
                    start_detail = "done"
                else:
                    start_detail = "timeout"
                if pane_text:
                    pane_line = re.sub(r"\s+", " ", pane_text).strip()
                    if pane_line:
                        start_detail = f"{start_detail} {pane_line}".rstrip()

            if lock:
                release_pool_lock(pool_script, lock)
                lock = None
            if created_tab_info and pane:
                _close_terminal(pane, whole_group=True)
            print(f"failed: {start_detail}")
            return 4

        if use_agy_swap:
            launcher_error = prepare_agy_swap_pane(pane, name)
            if launcher_error is not None:
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                if created_tab_info:
                    _close_terminal(pane, whole_group=True)
                print(f"failed: {launcher_error}")
                return 4

        start_error = _start_agent_with_busy_retry(
            pane, name=name, kind=kind, argv=launch_args
        )

        if start_error is not None:
            start_detail = _format_terminal_error(start_error)
            dialog_text = ""
            if (
                (start_error.code == "timeout" or start_error.kind == "timeout")
                and kind == "agy"
                and not pinned_agent
                and account == "none"
                and lock is None
            ):
                quota_screen = read_pane_text(pane)
                quota_line = find_agy_startup_quota_line(quota_screen)
                if quota_line is not None:
                    next_choice = _next_after_quota(quota_screen, quota_line)
                    if next_choice is not None:
                        agent_id, agent_info, args, model, effort_used = next_choice
                        kind = agent_info["kind"]
                        if _reject_unavailable_agy_fallback(args, agent_id, kind, model):
                            return 4
                        continue
            if start_error.code == "agent_not_ready":
                pane_text = read_pane_text(pane)
                settings_detail = (
                    find_settings_warning(pane_text) if pane_text is not None else None
                )
                if settings_detail is not None:
                    if lock:
                        release_pool_lock(pool_script, lock)
                        lock = None
                    if created_tab_info:
                        _close_terminal(pane, whole_group=True)
                    print(f"failed: settings-warning {settings_detail}")
                    return 4
                ready, dialog_text, wait_detail = answer_startup_dialogs(
                    name,
                    pane,
                    pane_text,
                    getattr(options, "cwd", None),
                    args,
                    kind,
                    launch_args,
                )
                if ready:
                    # Herdr keeps the name after agent_not_ready, so waiting on the
                    # agent that is up replaces starting it again.
                    start_error = None
                else:
                    # #1004: the dialog, not the wait, explains the failure; keep the
                    # agent_not_ready code so the relay still recognises the failure.
                    start_detail = "agent_not_ready"
                    if wait_detail:
                        start_detail = f"{start_detail} {wait_detail}"
            if start_error is not None:
                if lock:
                    release_pool_lock(pool_script, lock)
                    lock = None
                if created_tab_info:
                    _close_terminal(pane, whole_group=True)
                if dialog_text:
                    dialog_line = re.sub(r"\s+", " ", dialog_text).strip()
                    start_detail = f"{start_detail} {dialog_line}".rstrip()
                print(f"failed: {start_detail}")
                return 4
        break

    if lock:
        release_pool_lock(pool_script, lock)
        lock = None

    if kind == "codex":
        opening_text = poll_codex_opening_screen(pane)
        if find_codex_hooks_review(opening_text) is not None:
            options.codex_hooks_seen = True
            reason = close_codex_hooks_review(name, pane, opening_text)
            if reason is not None:
                return fail_codex_hooks(pane, created_tab_info, reason)

    try:
        terminal.send(name, prompt)
    except terminal.TerminalError as error:
        print(f"failed: {error}")
        return 4

    working_wait = codex_hooks_seconds("LEAD_WORKING_WAIT_SECONDS", 60.0)
    working = _wait_status_is(name, "working", timeout=working_wait)

    codex_resent = False
    if not working and kind == "codex":
        # The retry below would type the prompt onto the dialog; close it first.
        retry_text = read_pane_text(pane)
        if find_codex_hooks_review(retry_text) is not None:
            options.codex_hooks_seen = True
            codex_resent = True
            reason = close_codex_hooks_review(name, pane, retry_text)
            if reason is None:
                reason = resend_codex_prompt(name, pane, prompt)
            if reason is not None:
                return fail_codex_hooks(pane, created_tab_info, reason)
            working = True

    rejected_tag = f" agent={agent_id} account={account} model={model}"
    if not working:
        early_text = read_pane_text(pane)
        early_model_error = find_model_error_line(early_text) if early_text else None
        if early_model_error:
            _close_terminal(pane, whole_group=bool(created_tab_info))
            record_model_rejection(pool_script, kind, account, model, early_model_error)
            print(f"failed: model error {early_model_error}{rejected_tag}")
            return 4
        try:
            terminal.send(name, prompt)
        except terminal.TerminalError as error:
            print(f"failed: {error}")
            return 4

        if not _wait_status_is(name, "working", timeout=working_wait):
            print("failed: not working")
            return 4

    while True:
        worker_ended_early = _wait_status_is(name, "done", timeout=15)

        pane_text = None
        if worker_ended_early or kind in ("agy", "codex"):
            pane_text = read_pane_text(pane)
        if kind != "codex" or find_codex_hooks_review(pane_text) is None:
            break
        # The dialog appeared after the prompt; close it and resend once per dispatch.
        if codex_resent:
            return fail_codex_hooks(pane, created_tab_info, "esc did not close the dialog")
        codex_resent = True
        options.codex_hooks_seen = True
        reason = close_codex_hooks_review(name, pane, pane_text)
        if reason is None:
            reason = resend_codex_prompt(name, pane, prompt)
        if reason is not None:
            return fail_codex_hooks(pane, created_tab_info, reason)

    # The tail tells #914's relay which agent and account refused the model.
    if worker_ended_early and pane_text:
        model_error_line = find_model_error_line(pane_text)
        if model_error_line:
            _close_terminal(pane, whole_group=bool(created_tab_info))
            record_model_rejection(pool_script, kind, account, model, model_error_line)
            print(f"failed: model error {model_error_line}{rejected_tag}")
            return 4

    if kind == "agy" and pane_text:
        shown_model = extract_agy_status_model(pane_text)
        if shown_model and model and model != "none":
            if is_model_mismatch(model, shown_model):
                _close_terminal(pane, whole_group=bool(created_tab_info))
                mismatch_line = f"model mismatch requested={model} shown={shown_model}"
                record_model_rejection(pool_script, kind, account, model, mismatch_line)
                print(f"failed: {mismatch_line}{rejected_tag}")
                return 4

    if created_tab_info:
        print(f"tab: {created_tab_info['tab_id']} pane: {created_tab_info['pane_id']}")
    same_model_tag = " same-model=yes" if avoid_model and model == avoid_model else ""
    pin_tag = " pin=yes" if pinned_agent else ""
    pick_tag = ""
    if picked is not None:
        picked_agent, picked_effort = split_agent_effort(picked)
        if agent_id == picked_agent and effort_used == picked_effort:
            pick_tag = " pick=yes"
    effort_tag = f" effort={effort_used}" if effort_used else ""
    print(
        f"started: name={name} agent={agent_id} account={account} model={model}"
        f"{effort_tag}{pool_tag}{same_model_tag}{pin_tag}{pick_tag}"
    )
    if getattr(options, "relay", False):
        return launch_relay_for_worker(options, agent_id, account, model, impl_effort=effort_used)
    record_issue = dispatch_record_issue(options)
    if record_issue is not None:
        coord_dir = getattr(options, "coord_dir", None)
        if coord_dir is None:
            coord_dir = coordinator_directory(current_checkout())
        try:
            record_dispatch_worker(Path(coord_dir), record_issue, role, name, pane)
        except OSError as error:
            print(f"warning: dispatch-{record_issue}.json not written: {error}", file=sys.stderr)
    return 0


DISPATCH_ISSUE_IN_TAG = re.compile(r"#([0-9]+)")
DISPATCH_ISSUE_IN_PROMPT = re.compile(r"ISSUE=#([0-9]+)(?![0-9])")


def dispatch_record_issue(options: argparse.Namespace) -> int | None:
    """The issue a dispatch is recorded under: --issue, else `#<n>` in --tag, else `ISSUE=#<n>` on the
    prompt's first line. None when none of them names one; the number is never guessed (#1692)."""
    issue = getattr(options, "issue", None)
    if issue is not None:
        return int(issue) if re.fullmatch(r"[0-9]+", str(issue)) else None
    tag_match = DISPATCH_ISSUE_IN_TAG.search(getattr(options, "tag", None) or "")
    if tag_match:
        return int(tag_match[1])
    first_line = str(getattr(options, "prompt", None) or "").split("\n", 1)[0].strip()
    prompt_match = DISPATCH_ISSUE_IN_PROMPT.match(first_line)
    return int(prompt_match[1]) if prompt_match else None


def record_dispatch_worker(coord_dir: Path, issue: int, role: str, name: str, pane: str) -> Path:
    """Keep a worker that a non-relay dispatch started, on its issue, in coord_dir/dispatch-<N>.json (#1692).

    workers maps each role to its name and pane; dispatched_at maps the same role to the dispatch
    time. There is no step key, and the file is never named relay-<N>.json: the watchdog restarts
    every relay-<N>.json whose relay has stopped. A new dispatch replaces only its own role's entry.
    """
    path = coord_dir / f"dispatch-{issue}.json"
    data: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            data = loaded
    workers = data.get("workers") if isinstance(data.get("workers"), dict) else {}
    dispatched = data.get("dispatched_at") if isinstance(data.get("dispatched_at"), dict) else {}
    workers[role] = {"name": name, "pane": pane}
    dispatched[role] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data["issue"] = issue
    data["workers"] = workers
    data["dispatched_at"] = dispatched
    write_relay_state_file(path, data)
    return path


def launch_relay_for_worker(
    options: argparse.Namespace,
    impl_agent: str,
    impl_account: str,
    impl_model: str,
    start: str | None = None,
    impl_effort: str | None = None,
) -> int:
    checkout = current_checkout()
    relay_args = relay_launch_arguments(
        issue=options.issue,
        prefix=options.prefix,
        repo=checkout,
        target=options.target,
        worktree_root=Path(options.worktree_root).expanduser().resolve(),
        risk=options.risk,
        impl_agent=impl_agent,
        impl_account=impl_account,
        impl_model=impl_model,
        fast_check_cmd=options.fast_check_cmd,
        pins=list(getattr(options, "pin", None) or []),
        picks=list(getattr(options, "pick", None) or []),
        start=start,
        deploy_check_cmd=getattr(options, "deploy_check_cmd", None),
        impl_effort=impl_effort,
        tests_first=tests_first(options),
    )
    code, relay_info, err = run_relay_in_new_tab(
        prefix=options.prefix,
        issue=options.issue,
        cwd=checkout,
        launch_args=relay_args,
    )
    if code != 0:
        print(f"failed: {err}")
        return code
    if getattr(options, "no_tests_first", None) is not None and options.risk != "high":
        print("note: 低、普通风险本来不先写测试")
    print(f"relay: {relay_info['pane_id']}")
    return 0


def read_valid_base_table(path: Path) -> tuple[dict[str, Any], list[str]]:
    table = read_table(path)
    problems, warnings = validate_table(table, table_path=path)
    if problems:
        raise TableError(problems)
    return table, warnings


def read_editable_local(path: Path) -> dict[str, Any]:
    local_data = load_local_table(path)
    return local_data if local_data is not None else {}


def validate_merged_candidate(
    base_table: dict[str, Any], local_data: dict[str, Any], table_path: Path
) -> dict[str, Any]:
    merged, overridden_roles = merge_table_override(base_table, local_data)
    problems, _ = validate_table(merged, table_path=table_path)
    if problems:
        raise TableError(problems)
    merged["_overridden_roles"] = overridden_roles
    merged["_local_mode"] = local_data.get("mode", "default")
    return merged


def format_fallback(fallback: list[Any]) -> str:
    names: list[str] = []
    for item in fallback:
        if isinstance(item, dict):
            if item.get("agent"):
                label = str(item["agent"])
                parts = [str(part) for part in (item.get("model"), item.get("effort")) if part]
                if parts:
                    label += f" ({', '.join(parts)})"
                names.append(label)
            else:
                names.append(
                    str(item.get("model") or item.get("pool") or "pool")
                )
        else:
            names.append(str(item))
    return ", ".join(names) or "none"


def effective_role_model(
    definition: dict[str, Any], agents: dict[str, Any]
) -> str:
    if definition.get("kind") == "process":
        return "none"
    if definition.get("pool") == "account-pool" and definition.get("model"):
        return str(definition["model"])
    if definition.get("model"):
        return str(definition["model"])
    agent = agents.get(definition.get("use", ""))
    if not isinstance(agent, dict):
        return "none"
    return agent_model(agent)


def split_names(value: str | None) -> list[str] | None:
    """A comma list from the command line; None stays None, an empty string is []."""
    if value is None:
        return None
    return [part.strip() for part in value.split(",") if part.strip()]


def edit_role_override(
    local_data: dict[str, Any],
    agents: dict[str, Any],
    role: str,
    *,
    risk: str | None = None,
    agent: str | None = None,
    fallback: list[str] | None = None,
    alternate: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    pool: str | None = None,
    tier: str | None = None,
    choices: list[str] | None = None,
) -> None:
    """Change one role, or one of its risk tiers, in the local override in memory.

    `set` and `apply` share it; None leaves a field alone. The caller validates
    the merged table and writes the file.
    """
    local_agents = local_data.get("agents", {})
    selected_agent = (
        local_agents.get(agent)
        if isinstance(local_agents, dict) and agent in local_agents
        else agents.get(agent)
    )
    role_overrides = local_data.setdefault("roles", {})
    if not isinstance(role_overrides, dict):
        raise TableError(["'roles' must be an object"])
    role_override = role_overrides.setdefault(role, {})
    if not isinstance(role_override, dict):
        role_override = {}
        role_overrides[role] = role_override
    # A risk writes into by_risk.<risk>, the same keys as the main row, and
    # leaves the main row alone.
    target = role_override
    if risk is not None:
        by_risk = role_override.get("by_risk")
        if not isinstance(by_risk, dict):
            by_risk = {}
            role_override["by_risk"] = by_risk
        target = by_risk.get(risk)
        if not isinstance(target, dict):
            target = {}
            by_risk[risk] = target
    if agent is not None:
        target["use"] = agent
        target.pop("alternate", None)
    if alternate is not None:
        target["alternate"] = alternate
    if fallback is not None:
        target["fallback"] = list(fallback)
    if model is not None:
        target["model"] = None if model == "none" else model
    elif isinstance(selected_agent, dict) and selected_agent.get("kind") != "agy":
        target["model"] = None
    if pool is not None:
        target["pool"] = None if pool == "none" else pool
    if tier is not None:
        if tier == "none":
            target.pop("tier", None)
        else:
            target["tier"] = tier
    if effort is not None:
        if effort == "none":
            target.pop("effort", None)
        else:
            target["effort"] = effort
    if choices is not None:
        # An empty list clears it; the key stays so a risk tier can say "none".
        target["choices"] = list(choices)
    if isinstance(selected_agent, dict) and selected_agent.get("kind") != "agy":
        target["pool"] = None


def reset_role_override(local_data: dict[str, Any], role: str) -> None:
    """Drop one role's whole local override, risk tiers included (`reset`, `apply`)."""
    role_overrides = local_data.get("roles", {})
    if isinstance(role_overrides, dict):
        role_overrides.pop(role, None)


def command_set(options: argparse.Namespace) -> int:
    base_table, _ = read_valid_base_table(options.table)
    roles = base_table.get("roles", {})
    agents = base_table.get("agents", {})
    if options.role not in roles:
        print(f"unknown role {options.role!r}", file=sys.stderr)
        return 2

    if (
        options.agent is None
        and options.fallback is None
        and options.alternate is None
        and options.model is None
        and options.effort is None
        and options.choices is None
        and options.pool is None
        and options.tier is None
    ):
        print(
            "set: give an agent, --fallback, --alternate, --model, --effort, --choices, --pool, or --tier to change",
            file=sys.stderr,
        )
        return 2

    with local_table_write_lock(getattr(options, "expect_sha256", None)):
        local_data = read_editable_local(get_local_table_path())
        local_agents = local_data.get("agents", {})
        if options.pool == "account-pool":
            # The pool only ever picks agy accounts, so the row's agent must be agy.
            use_name = options.agent if options.agent is not None else roles[options.role].get("use")
            use_agent = (
                local_agents.get(use_name)
                if isinstance(local_agents, dict) and use_name in local_agents
                else agents.get(use_name)
            )
            if not isinstance(use_agent, dict) or use_agent.get("kind") != "agy":
                print(f"set: --pool account-pool needs an agy agent, not {use_name!r}", file=sys.stderr)
                return 2

        edit_role_override(
            local_data,
            agents,
            options.role,
            risk=options.risk,
            agent=options.agent,
            fallback=split_names(options.fallback),
            alternate=options.alternate,
            model=options.model,
            effort=options.effort,
            pool=options.pool,
            tier=options.tier,
            choices=split_names(options.choices),
        )

        merged = validate_merged_candidate(base_table, local_data, options.table)
        save_and_snapshot_local(get_local_table_path(), local_data, options.command_text)
        definition = merged["roles"][options.role]
        if options.risk is not None:
            definition = risk_definition(definition, options.risk)
        alternate_str = (
            f" alternate={definition['alternate']}"
            if "alternate" in definition
            else ""
        )
        risk_str = f" risk={options.risk}" if options.risk is not None else ""
        print(
            f"set: {options.role} use={definition['use']}{alternate_str} "
            f"fallback={format_fallback(definition['fallback'])}{risk_str} source=local"
        )
        return 0


def can_reset_role(
    role: str, base_roles: dict[str, Any], local_roles: Any
) -> bool:
    """Whether `role` can be targeted by a reset (present in default or local roles)."""
    return role in base_roles or (
        isinstance(local_roles, dict) and role in local_roles
    )


def command_reset(options: argparse.Namespace) -> int:
    local_path = get_local_table_path()
    with local_table_write_lock(getattr(options, "expect_sha256", None)):
        if options.all:
            save_and_snapshot_local(local_path, None, options.command_text)
            print("reset: all")
            return 0

        base_table, _ = read_valid_base_table(options.table)
        local_data = read_editable_local(local_path)
        if not can_reset_role(
            options.role, base_table.get("roles", {}), local_data.get("roles")
        ):
            print(f"unknown role {options.role!r}", file=sys.stderr)
            return 2
        reset_role_override(local_data, options.role)
        validate_merged_candidate(base_table, local_data, options.table)
        save_and_snapshot_local(local_path, local_data, options.command_text)
        print(f"reset: {options.role}")
        return 0


APPLY_MAX_CHANGES = 40
APPLY_FIELD_KEYS = ("agent", "model", "effort", "fallback")


def parse_apply_changes(
    text: str,
    roles: dict[str, Any],
    local_roles: Any = None,
) -> list[dict[str, Any]] | str:
    """The --changes JSON array checked item by item; a string is the reason to refuse the batch."""
    try:
        changes = json.loads(text)
    except json.JSONDecodeError as error:
        return f"--changes is not valid JSON: {error}"
    if not isinstance(changes, list):
        return "--changes must be a JSON array"
    if not 1 <= len(changes) <= APPLY_MAX_CHANGES:
        return f"--changes must hold 1 to {APPLY_MAX_CHANGES} items, got {len(changes)}"
    for index, item in enumerate(changes, start=1):
        where = f"item {index}"
        if not isinstance(item, dict):
            return f"{where}: must be an object"
        role = item.get("role")
        if not isinstance(role, str) or not role:
            return f"{where}: needs a role"
        is_reset = item.get("reset") is True and set(item) == {"role", "reset"}
        allowed = (
            can_reset_role(role, roles, local_roles) if is_reset else role in roles
        )
        if not allowed:
            return f"{where}: unknown role {role!r}"
        if role == "relay":
            return f"{where}: role 'relay' is a process and takes no agent"
        if "reset" in item:
            if not is_reset:
                return f'{where}: a reset item is exactly {{"role": ..., "reset": true}}'
            continue
        extra = sorted(set(item) - {"role", "risk", *APPLY_FIELD_KEYS})
        if extra:
            return f"{where}: apply does not take {', '.join(extra)} (use roles.py set)"
        if not any(key in item for key in APPLY_FIELD_KEYS):
            return f"{where}: give agent, model, effort, or fallback to change"
        if "risk" in item and item["risk"] not in RISK_LEVELS:
            return f"{where}: risk must be one of {', '.join(RISK_LEVELS)}"
        for key in ("agent", "model", "effort"):
            if key in item and (not isinstance(item[key], str) or not item[key]):
                return f"{where}: {key} must be a non-empty string"
        fallback = item.get("fallback")
        if "fallback" in item and (
            not isinstance(fallback, list)
            or not all(isinstance(name, str) and name for name in fallback)
        ):
            return f"{where}: fallback must be an array of agent names"
    return changes


def apply_change_text(item: dict[str, Any]) -> str:
    """One item as the equivalent set/reset command, for the history log."""
    if item.get("reset"):
        return f"reset {item['role']}"
    words = ["set", item["role"]]
    if "agent" in item:
        words.append(item["agent"])
    for key in ("model", "effort", "risk"):
        if key in item:
            words += [f"--{key}", item[key]]
    if "fallback" in item:
        words += ["--fallback", ",".join(item["fallback"])]
    return " ".join(words)


def command_apply(options: argparse.Namespace) -> int:
    """Several role changes as one write: one lock, one hash check, one validation, one history record."""
    base_table, _ = read_valid_base_table(options.table)
    agents = base_table.get("agents", {})
    local_path = get_local_table_path()
    with local_table_write_lock(options.expect_sha256):
        local_data = read_editable_local(local_path)
        changes = parse_apply_changes(
            options.changes,
            base_table.get("roles", {}),
            local_data.get("roles"),
        )
        if isinstance(changes, str):
            print(f"apply: {changes}", file=sys.stderr)
            return 2
        for item in changes:
            if item.get("reset"):
                reset_role_override(local_data, item["role"])
                continue
            edit_role_override(
                local_data,
                agents,
                item["role"],
                risk=item.get("risk"),
                agent=item.get("agent"),
                fallback=item.get("fallback"),
                model=item.get("model"),
                effort=item.get("effort"),
            )
        validate_merged_candidate(base_table, local_data, options.table)
        command_text = "apply: " + " ; ".join(apply_change_text(item) for item in changes)
        save_and_snapshot_local(local_path, local_data, command_text)
        print(f"apply: {len(changes)} changes")
        return 0


def command_mode(options: argparse.Namespace) -> int:
    base_table, _ = read_valid_base_table(options.table)
    local_path = get_local_table_path()
    with local_table_write_lock(getattr(options, "expect_sha256", None)):
        local_data = read_editable_local(local_path)
        if options.name == "default":
            local_data.pop("mode", None)
        else:
            modes = local_data.get("modes", {})
            if (
                options.name != "save-claude"
                and (not isinstance(modes, dict) or options.name not in modes)
            ):
                print(f"unknown mode {options.name!r}", file=sys.stderr)
                return 2
            local_data["mode"] = options.name

        validate_merged_candidate(base_table, local_data, options.table)
        save_and_snapshot_local(local_path, local_data, options.command_text)
        print(f"mode: {options.name}")
        return 0


def command_agent_add(options: argparse.Namespace, extra_args: list[str]) -> int:
    base_table, _ = read_valid_base_table(options.table)
    local_path = get_local_table_path()
    with local_table_write_lock(getattr(options, "expect_sha256", None)):
        local_data = read_editable_local(local_path)
        agents = local_data.setdefault("agents", {})
        if not isinstance(agents, dict):
            raise TableError(["'agents' must be an object"])

        agent_entry = agents.get(options.name)
        if not isinstance(agent_entry, dict):
            agent_entry = {}
            agents[options.name] = agent_entry

        if options.kind is not None:
            agent_entry["kind"] = options.kind
        if options.family is not None:
            agent_entry["family"] = options.family
        if options.launcher is not None:
            if options.launcher == "none":
                agent_entry.pop("launcher", None)
            else:
                agent_entry["launcher"] = options.launcher

        cleaned_extra = list(extra_args)
        if cleaned_extra and cleaned_extra[0] == "--":
            cleaned_extra = cleaned_extra[1:]

        launcher_only = (
            options.launcher is not None
            and options.kind is None
            and options.family is None
            and options.args is None
            and not extra_args
        )

        raw_args: list[str] | None = None
        if options.args is not None:
            raw_args = list(options.args) + cleaned_extra
            if raw_args and raw_args[0] == "--":
                raw_args = raw_args[1:]
        elif not launcher_only and (extra_args or "args" not in agent_entry):
            raw_args = cleaned_extra

        if raw_args is not None:
            agent_entry["args"] = raw_args

        if not agent_entry:
            agents.pop(options.name, None)

        validate_merged_candidate(base_table, local_data, options.table)
        save_and_snapshot_local(local_path, local_data, options.command_text)
        print(f"agent add: {options.name}")
        return 0


def command_agent_remove(options: argparse.Namespace) -> int:
    base_table, _ = read_valid_base_table(options.table)
    local_path = get_local_table_path()
    with local_table_write_lock(getattr(options, "expect_sha256", None)):
        local_data = read_editable_local(local_path)
        agents = local_data.get("agents")
        if not isinstance(agents, dict) or options.name not in agents:
            print(f"unknown local agent {options.name!r}", file=sys.stderr)
            return 2

        agents.pop(options.name)
        validate_merged_candidate(base_table, local_data, options.table)
        save_and_snapshot_local(local_path, local_data, options.command_text)
        print(f"agent remove: {options.name}")
        return 0


def command_top_set(options: argparse.Namespace) -> int:
    if options.key not in LOCAL_TOP_LEVEL_KEYS:
        print(
            f"unknown top-level key {options.key!r}; allowed keys: {', '.join(LOCAL_TOP_LEVEL_KEYS)}",
            file=sys.stderr,
        )
        return 2

    try:
        parsed_value = json.loads(options.value)
    except json.JSONDecodeError as error:
        print(f"invalid JSON value for {options.key}: {error}", file=sys.stderr)
        return 2

    if parsed_value is not None:
        problem = top_level_problem(options.key, parsed_value)
        if problem is not None:
            print(problem, file=sys.stderr)
            return 2

    base_table, _ = read_valid_base_table(options.table)
    local_path = get_local_table_path()
    with local_table_write_lock(getattr(options, "expect_sha256", None)):
        local_data = read_editable_local(local_path)
        if parsed_value is None:
            local_data.pop(options.key, None)
        else:
            local_data[options.key] = parsed_value

        validate_merged_candidate(base_table, local_data, options.table)
        save_and_snapshot_local(local_path, local_data, options.command_text)
        print(f"top set: {options.key}={options.value}")
        return 0


def check_history_integrity() -> str | None:
    local_path = get_local_table_path()
    records = read_history()
    if not records:
        return None
    latest = records[-1]
    if "sha256" not in latest:
        return None
    latest_sha = latest["sha256"]
    if local_path.is_file():
        try:
            current_sha: str | None = hashlib.sha256(local_path.read_bytes()).hexdigest()
        except OSError:
            current_sha = None
    else:
        current_sha = None
    if current_sha != latest_sha:
        return "warning: roles.local.json changed outside roles.py"
    return None


def codex_reasoning_effort(args: list[str]) -> str | None:
    for index, arg in enumerate(args):
        if arg.startswith(CODEX_EFFORT_PREFIX):
            val = arg[len(CODEX_EFFORT_PREFIX) :].strip("\"'")
            if val:
                return val
        if arg == "-c" and index + 1 < len(args):
            next_arg = args[index + 1]
            if next_arg.startswith(CODEX_EFFORT_PREFIX):
                val = next_arg[len(CODEX_EFFORT_PREFIX) :].strip("\"'")
                if val:
                    return val
        if arg.startswith("-c ") or arg.startswith("-c="):
            part = arg[3:].strip()
            if part.startswith(CODEX_EFFORT_PREFIX):
                val = part[len(CODEX_EFFORT_PREFIX) :].strip("\"'")
                if val:
                    return val
    return None


def agy_model_effort(model: str | None) -> str | None:
    if not model or not isinstance(model, str):
        return None
    if "-" in model:
        _, candidate = model.rsplit("-", 1)
        if candidate in ALL_EFFORT_LEVELS:
            return candidate
    return None


def unified_agent_effort(agent: dict[str, Any]) -> str | None:
    kind = agent.get("kind")
    args = agent.get("args", [])
    if kind == "claude":
        return argument_value(args, "--effort")
    if kind == "codex":
        return codex_reasoning_effort(args)
    if kind == "agy":
        model = agent_model(agent)
        return agy_model_effort(model)
    return None


def effective_role_effort(
    definition: dict[str, Any], agents: dict[str, Any] | None = None
) -> str | None:
    if definition.get("kind") == "process":
        return None
    explicit = definition.get("effort")
    if isinstance(explicit, str) and explicit:
        return explicit
    if not agents:
        return None
    agent_name = definition.get("use")
    agent = agents.get(agent_name)
    if not isinstance(agent, dict):
        return None
    kind = agent.get("kind")
    args = agent.get("args", [])
    if kind == "claude":
        return argument_value(args, "--effort")
    if kind == "codex":
        return codex_reasoning_effort(args)
    if kind == "agy":
        model = effective_role_model(definition, agents)
        return agy_model_effort(model)
    return None


def effort_column(
    definition: dict[str, Any], agents: dict[str, Any] | None = None
) -> str:
    """The ` | effort: <level>` part of a show line, present only when a level is set."""
    effort = effective_role_effort(definition, agents)
    return f" | effort: {effort}" if isinstance(effort, str) and effort else ""


def choices_column(definition: dict[str, Any]) -> str:
    """The ` | choices: <a, b>` part of a show line, present only when the role can be picked."""
    choices = [item for item in definition.get("choices") or [] if isinstance(item, str)]
    return f" | choices: {', '.join(choices)}" if choices else ""


def pool_column(definition: dict[str, Any]) -> str:
    """The ` | pool: account-pool tier: strong` part of a show line, present only when set."""
    parts = []
    if definition.get("pool"):
        parts.append(f"pool: {definition['pool']}")
    if definition.get("tier"):
        parts.append(f"tier: {definition['tier']}")
    return f" | {' '.join(parts)}" if parts else ""


def format_use(definition: dict[str, Any]) -> str:
    use = str(definition.get("use", ""))
    alternate = definition.get("alternate")
    if alternate:
        return f"{use} | {alternate} (by issue parity)"
    return use


def build_show_json(table: dict[str, Any]) -> dict[str, Any]:
    roles = table.get("roles", {})
    agents = table.get("agents", {})
    overridden_roles = table.get("_overridden_roles", set())
    top_level_sources = table.get("_top_level_source", {})
    mode_source = (
        "local"
        if table.get("_local_active") and table.get("_local_mode_source") == "local"
        else "default"
    )
    sources = {
        "check_budget": top_level_sources.get("check_budget", "default"),
        "claude_usage_threshold": top_level_sources.get(
            "claude_usage_threshold", "default"
        ),
        "max_working_workers": top_level_sources.get(
            "max_working_workers", "default"
        ),
        "mode": mode_source,
    }

    payload: dict[str, Any] = {
        "mode": table.get("_local_mode", "default"),
        "max_working_workers": table.get("max_working_workers"),
        "claude_usage_threshold": table.get("claude_usage_threshold", 70),
        "check_budget": table.get("check_budget"),
        "sources": sources,
        "sha256": table.get("_local_sha256"),
    }
    if table.get("_local_error"):
        payload["local_error"] = table["_local_error"]

    agents_out: dict[str, Any] = {}
    for name, ag in sorted(agents.items()):
        kind = ag.get("kind")
        agents_out[name] = {
            "effort": unified_agent_effort(ag),
            "effort_levels": list(EFFORT_LEVELS.get(kind, ()))
            if kind in ("claude", "codex")
            else [],
            "family": ag.get("family"),
            "kind": kind,
            "model": agent_model(ag),
        }
    payload["agents"] = agents_out

    roles_out: dict[str, Any] = {}
    role_names = list(REQUIRED_ROLES)
    for r in roles:
        if r not in role_names:
            role_names.append(r)

    for role in role_names:
        if role not in roles:
            continue
        definition = roles[role]
        source = "local" if role in overridden_roles else "default"
        if definition.get("kind") == "process":
            roles_out[role] = {
                "choices": [],
                "effort": None,
                "fallback": [],
                "kind": "process",
                "model": "none",
                "pool": None,
                "source": source,
                "tier": None,
                "use": "process",
            }
            continue

        role_entry: dict[str, Any] = {
            "choices": [
                item
                for item in (definition.get("choices") or [])
                if isinstance(item, str)
            ],
            "effort": effective_role_effort(definition, agents),
            "fallback": list(definition.get("fallback") or []),
            "model": effective_role_model(definition, agents),
            "pool": definition.get("pool"),
            "source": source,
            "tier": definition.get("tier"),
            "use": str(definition.get("use", "")),
        }
        if isinstance(definition.get("by_risk"), dict):
            by_risk_out: dict[str, Any] = {}
            for risk in RISK_LEVELS:
                effective = risk_definition(definition, risk)
                by_risk_out[risk] = {
                    "choices": [
                        item
                        for item in (effective.get("choices") or [])
                        if isinstance(item, str)
                    ],
                    "effort": effective_role_effort(effective, agents),
                    "fallback": list(effective.get("fallback") or []),
                    "model": effective_role_model(effective, agents),
                    "pool": effective.get("pool"),
                    "source": source,
                    "tier": effective.get("tier"),
                    "use": str(effective.get("use", "")),
                }
            role_entry["by_risk"] = by_risk_out
        roles_out[role] = role_entry
    payload["roles"] = roles_out
    return payload


def command_show(options: argparse.Namespace) -> int:
    table, _ = valid_table(options.table)
    if getattr(options, "json", False):
        payload = build_show_json(table)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    roles = table["roles"]
    agents = table["agents"]
    overridden_roles = table.get("_overridden_roles", set())
    top_level_sources = table.get("_top_level_source", {})
    print(f"mode: {table.get('_local_mode', 'default')}")
    threshold = table.get("claude_usage_threshold", 70)
    print(
        f"claude_usage_threshold: {threshold} | source: "
        f"{top_level_sources.get('claude_usage_threshold', 'default')}"
    )
    cap = table.get("max_working_workers")
    print(
        f"max_working_workers: {'null' if cap is None else cap} | source: "
        f"{top_level_sources.get('max_working_workers', 'default')}"
    )
    budget = table.get("check_budget")
    print(
        f"check_budget: {json.dumps(budget, ensure_ascii=False, sort_keys=True)} | source: "
        f"{top_level_sources.get('check_budget', 'default')}"
    )
    for role in REQUIRED_ROLES:
        definition = roles[role]
        source = "local" if role in overridden_roles else "default"
        if definition.get("kind") == "process":
            print(f"{role}: process | model: none | source: {source}")
            continue
        print(
            f"{role}: {format_use(definition)} -> "
            f"{format_fallback(definition.get('fallback', []))} | "
            f"model: {effective_role_model(definition, agents)}"
            f"{effort_column(definition, agents)}{choices_column(definition)}"
            f"{pool_column(definition)} | source: {source}"
        )
        if isinstance(definition.get("by_risk"), dict):
            for risk in RISK_LEVELS:
                effective = risk_definition(definition, risk)
                print(
                    f"{role}[{risk}]: {format_use(effective)} -> "
                    f"{format_fallback(effective.get('fallback', []))} | "
                    f"model: {effective_role_model(effective, agents)}"
                    f"{effort_column(effective, agents)}{choices_column(effective)}"
                    f"{pool_column(effective)} | source: {source}"
                )
    return 0


def build_now_entry(
    role: str,
    definition: dict[str, Any],
    agents: dict[str, Any],
    threshold: float,
) -> dict[str, Any]:
    """Compute one role (or risk tier) status for `roles.py now` without mutating state.

    `dormant` is always false: no role can be dormant, but the board's contract reads the field.
    """
    if uses_account_pool(definition, agents):
        primary = candidate_agent(definition["use"])
        model = resolve_candidate_model(0, definition["use"], definition, agents)
        return {
            "agent": primary,
            "model": model,
            "effort": None,
            "pool": "account-pool",
            "skipped": [],
            "dormant": False,
        }
    choice, skipped_details = select_non_pool_agent(
        role,
        definition,
        agents,
        set(),
        threshold=threshold,
        check_primary_exhaustion=True,
        emit_stderr=False,
    )
    if choice is None:
        return {
            "agent": None,
            "model": None,
            "effort": None,
            "pool": None,
            "skipped": skipped_details,
            "dormant": False,
        }
    agent_name, _, _, model, effort = choice
    return {
        "agent": agent_name,
        "model": model,
        "effort": effort,
        "pool": None,
        "skipped": skipped_details,
        "dormant": False,
    }


def build_now_json(table: dict[str, Any]) -> dict[str, Any]:
    """Build the JSON payload for `roles.py now --json`."""
    roles = table.get("roles", {})
    agents = table.get("agents", {})
    threshold = usage_threshold(table)
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    roles_out: dict[str, Any] = {}
    role_names = list(REQUIRED_ROLES)
    for r in roles:
        if r not in role_names:
            role_names.append(r)

    for role in role_names:
        if role not in roles:
            continue
        definition = roles[role]
        if definition.get("kind") == "process":
            continue
        entry = build_now_entry(role, definition, agents, threshold)
        if isinstance(definition.get("by_risk"), dict):
            entry["by_risk"] = {
                risk: build_now_entry(
                    role,
                    risk_definition(definition, risk),
                    agents,
                    threshold,
                )
                for risk in RISK_LEVELS
            }
        roles_out[role] = entry

    return {
        "checked_at": checked_at,
        "sha256": table.get("_local_sha256"),
        "roles": roles_out,
    }


def format_now_skip(item: dict[str, Any]) -> str:
    agent = item.get("agent", "")
    if item.get("reason") == "exhausted":
        return (
            f"{agent} (exhausted until {item.get('until', '')}: {item.get('basis', '')})"
        )
    if item.get("reason") == "claude-usage":
        return f"{agent} (claude-usage {item.get('used_pct')}% >= {item.get('threshold')}%)"
    return f"{agent} ({item.get('reason', '')})"


def format_now_line(label: str, entry: dict[str, Any]) -> str:
    agent = entry.get("agent") or "none"
    model = entry.get("model") or "none"
    parts = [f"{label}: {agent}", f"model: {model}"]
    if entry.get("effort"):
        parts.append(f"effort: {entry['effort']}")
    if entry.get("pool"):
        parts.append(f"pool: {entry['pool']}")
    if entry.get("skipped"):
        skipped_text = ", ".join(format_now_skip(item) for item in entry["skipped"])
        parts.append(f"skipped: {skipped_text}")
    return " | ".join(parts)


def command_now(options: argparse.Namespace) -> int:
    table, _ = valid_table(options.table)
    payload = build_now_json(table)
    if getattr(options, "json", False):
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    print(f"checked_at: {payload['checked_at']}")
    print(f"sha256: {payload['sha256'] or 'null'}")
    for role, entry in payload["roles"].items():
        print(format_now_line(role, entry))
        by_risk = entry.get("by_risk")
        if isinstance(by_risk, dict):
            for risk in RISK_LEVELS:
                if risk in by_risk:
                    print(format_now_line(f"{role}[{risk}]", by_risk[risk]))
    return 0


def coordinator_directory(repo: Path) -> Path:
    claude_coord = repo / ".claude" / "coord"
    if claude_coord.is_dir():
        return claude_coord
    return repo / ".scratch" / "coord"


def current_checkout() -> Path:
    cwd = Path.cwd().resolve()
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(cwd),
            text=True,
            capture_output=True,
        )
    except OSError:
        return cwd
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return cwd


def relay_process_is_running(pid: Any, issue: str | int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            text=True,
            capture_output=True,
        )
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    try:
        argv = shlex.split(proc.stdout)
    except ValueError:
        return False
    has_relay = any(Path(argument).name == "relay.py" for argument in argv)
    has_issue = any(
        argument == f"--issue={issue}"
        or (
            argument == "--issue"
            and index + 1 < len(argv)
            and argv[index + 1] == str(issue)
        )
        for index, argument in enumerate(argv)
    )
    return has_relay and has_issue


def launch_argument_value(arguments: list[str], flag: str) -> str | None:
    for index, argument in enumerate(arguments):
        if argument == flag and index + 1 < len(arguments):
            return arguments[index + 1]
        if argument.startswith(f"{flag}="):
            return argument.split("=", 1)[1]
    return None


def write_relay_state_file(path: Path, state: dict[str, Any]) -> None:
    """Write a relay state file the way relay.save_state writes it.

    One temporary file in the same directory, mode 0600, then a rename.
    """
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(json.dumps(state, indent=2))
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            temporary.unlink()
        except OSError:
            pass


def forget_seen_checks(
    state: dict[str, Any], names: list[str]
) -> tuple[int, str]:
    """Remove *names* from the state's seen_checks: (exit code, message)."""
    seen = state.get("seen_checks")
    if not isinstance(seen, list):
        seen = []
    absent = [name for name in names if name not in seen]
    if absent:
        return 4, f"failed: not in seen_checks {', '.join(absent)}"
    state["seen_checks"] = [name for name in seen if name not in names]
    return 0, f"forgot: {', '.join(names)}"


HOLDS_FILE_NAME = "holds.json"


def read_holds(coord_dir: Path) -> dict[str, Any]:
    """The holds in holds.json (issue number -> hold). A missing file holds nothing; a broken one raises."""
    path = coord_dir / HOLDS_FILE_NAME
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def hold_issue_text(value: str) -> str | None:
    return value if re.fullmatch(r"[0-9]+", value or "") else None


def command_relay_hold(options: argparse.Namespace) -> int:
    """Hold a stopped relay: the watchdog stays quiet about it and does not restart it (issue #1021)."""
    issue = hold_issue_text(str(options.issue))
    if issue is None:
        print(f"failed: bad issue {options.issue}")
        return 2
    reason = (options.reason or "").strip()
    if not reason:
        print("failed: --reason is empty")
        return 2
    until_merged: list[int] = []
    for part in (options.until_merged or "").split(","):
        part = part.strip()
        if not part:
            continue
        if hold_issue_text(part) is None:
            print(f"failed: bad --until-merged {options.until_merged}")
            return 2
        until_merged.append(int(part))
    until: str | None = None
    if options.until is not None:
        try:
            moment = datetime.fromisoformat(options.until.strip().replace("Z", "+00:00"))
        except ValueError:
            print(f"failed: bad --until {options.until}")
            return 2
        if moment.tzinfo is None:
            print("failed: --until needs a timezone, for example 2026-11-20T09:00:00+08:00")
            return 2
        until = moment.isoformat()

    coord_dir = coordinator_directory(current_checkout())
    state_file = coord_dir / f"relay-{issue}.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
        holds = read_holds(coord_dir)
    except (OSError, ValueError) as error:
        print(f"failed: {error}")
        return 4
    if isinstance(state, dict) and relay_process_is_running(state.get("pid"), issue):
        print(f"failed: relay-{issue} is running; hold it after it stops")
        return 4
    holds[issue] = {
        "reason": reason,
        "since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "until_merged": until_merged,
        "until": until,
    }
    write_relay_state_file(coord_dir / HOLDS_FILE_NAME, holds)
    print(f"held: relay-{issue}")
    return 0


def command_relay_release(options: argparse.Namespace) -> int:
    issue = hold_issue_text(str(options.issue))
    if issue is None:
        print(f"failed: bad issue {options.issue}")
        return 2
    coord_dir = coordinator_directory(current_checkout())
    try:
        holds = read_holds(coord_dir)
    except (OSError, ValueError) as error:
        print(f"failed: {error}")
        return 4
    if issue not in holds:
        print(f"failed: relay-{issue} is not held")
        return 4
    del holds[issue]
    write_relay_state_file(coord_dir / HOLDS_FILE_NAME, holds)
    print(f"released: relay-{issue}")
    return 0


BLOCKED_RULING_PROMPT = (
    "请重读单子正文和领队在它那条评论之后的最新评论，按裁定继续，按任务书报结果。"
)
WORKER_WAITING_ROLES: dict[str, tuple[str, ...]] = {
    "waiting_test_writer": ("test-writer",),
    "waiting_implementer": ("implement",),
    "waiting_fixer": ("fixer", "implement"),
    "waiting_merge_main": ("merge-main",),
}


def _wake_stamp_key(stamp: str) -> tuple[datetime, str]:
    parsed = _parse_until(stamp)
    if parsed is None:
        return (datetime.min.replace(tzinfo=timezone.utc), stamp)
    return (parsed, stamp)


def blocked_worker_to_prompt(state: dict[str, Any]) -> str | None:
    """Return the stopped worker name when *state* is a BLOCKED wake waiting on a worker."""
    if state.get("step") != "woken":
        return None
    stage_times = state.get("stage_times")
    events = stage_times.get("events") if isinstance(stage_times, dict) else None
    if not isinstance(events, list):
        return None
    last_wake = next(
        (
            event
            for event in reversed(events)
            if isinstance(event, dict) and event.get("event") == "wake"
        ),
        None,
    )
    if not isinstance(last_wake, dict) or last_wake.get("reason") != "blocked":
        return None

    woken_from = state.get("woken_from")
    candidate_roles = (
        WORKER_WAITING_ROLES.get(woken_from) if isinstance(woken_from, str) else None
    )
    if not candidate_roles:
        return None

    wake_comment_at = state.get("wake_comment_at")
    if not isinstance(wake_comment_at, dict):
        return None
    recorded = {
        role: stamp.strip()
        for role in candidate_roles
        if isinstance((stamp := wake_comment_at.get(role)), str) and stamp.strip()
    }
    if not recorded:
        return None

    role = max(recorded, key=lambda item: _wake_stamp_key(recorded[item]))
    workers = state.get("workers")
    worker_info = workers.get(role) if isinstance(workers, dict) else None
    if not isinstance(worker_info, dict):
        return None
    worker_name = worker_info.get("name")
    if not isinstance(worker_name, str) or not worker_name.strip():
        return None
    return worker_name.strip()


def prompt_blocked_worker_after_restart(
    state: dict[str, Any], *, prefix: str
) -> None:
    """Prompt the waiting worker once when relay-restart resumes a BLOCKED wake."""
    worker_name = blocked_worker_to_prompt(state)
    if not worker_name:
        return
    if prefix and not worker_name.startswith(f"{prefix}-"):
        print(f"worker-not-prompted: {worker_name} 不是本接力派的工人")
        return
    try:
        terminal.send(worker_name, BLOCKED_RULING_PROMPT)
    except terminal.TerminalError as err:
        reason = " ".join(str(err).split()) or err.__class__.__name__
        print(f"worker-not-prompted: {worker_name} {reason}")


def command_relay_restart(options: argparse.Namespace) -> int:
    repo = current_checkout()
    state_file = coordinator_directory(repo) / f"relay-{options.issue}.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"failed: no state {state_file}")
        return 4
    except (OSError, json.JSONDecodeError) as error:
        print(f"failed: {error}")
        return 4
    if not isinstance(state, dict):
        print("failed: invalid state")
        return 4

    if relay_process_is_running(state.get("pid"), options.issue):
        print("relay-running")
        return 0

    try:
        holds = read_holds(coordinator_directory(repo))
    except (OSError, ValueError) as error:
        print(f"failed: {error}")
        return 4
    hold = holds.get(str(options.issue))
    if hold is not None:
        reason = hold.get("reason") if isinstance(hold, dict) else ""
        print(
            f"failed: relay-{options.issue} is held ({reason or 'no reason'}); "
            f"run roles.py relay-release --issue {options.issue} first"
        )
        return 4

    forget_names: list[str] = []
    for name in getattr(options, "forget_check", None) or []:
        if name not in forget_names:
            forget_names.append(name)
    forget_message = ""
    if forget_names:
        code, forget_message = forget_seen_checks(state, forget_names)
        if code != 0:
            print(forget_message)
            return code

    launch_args = state.get("launch_args")
    if (
        not isinstance(launch_args, list)
        or not launch_args
        or not all(isinstance(argument, str) for argument in launch_args)
    ):
        print("failed: no launch args")
        return 4

    if terminal.current_place() is None:
        print("failed: missing HERDR_WORKSPACE_ID")
        return 4
    repo_argument = launch_argument_value(launch_args, "--repo")
    cwd = (Path(repo_argument).expanduser() if repo_argument else repo).resolve()
    try:
        privacy_guard_env(coordfile.default_coord_dir(cwd))
    except (OSError, PrivacyGuardError) as error:
        print(f"failed: {error}")
        return 4
    name = relay_tab_name(options.prefix, options.issue)
    try:
        existing = next(
            (term for term in terminal.list_terms(here=True) if term.group_name == name or term.name == name),
            None,
        )
        if existing is not None:
            terminal.close(existing.ref, whole_group=True)
    except terminal.TerminalError as error:
        print(f"failed: {error}")
        return 4

    if forget_names:
        try:
            write_relay_state_file(state_file, state)
            log_file = state_file.with_name(f"relay-{options.issue}.log")
            stamp = datetime.now(timezone.utc).isoformat()
            entry = f"[{stamp}] {forget_message} (relay-restart)\n"
            fd = os.open(log_file, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as handle:
                    fd = -1
                    handle.write(entry)
            finally:
                if fd >= 0:
                    os.close(fd)
        except OSError as error:
            print(f"failed: {error}")
            return 4
        print(forget_message)
    code, info, err = run_relay_in_new_tab(
        prefix=options.prefix,
        issue=options.issue,
        cwd=cwd,
        launch_args=launch_args,
    )
    if code != 0:
        print(f"failed: {err}")
        return code
    print(f"relay: {info['pane_id']}")
    if not getattr(options, "no_prompt_worker", False):
        relay_prefix = launch_argument_value(launch_args, "--prefix") or options.prefix
        prompt_blocked_worker_after_restart(state, prefix=relay_prefix)
    return 0


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description="Read lead's model-role table and emit Herdr launch fragments."
    )
    command.add_argument("--table", type=Path, default=None)
    commands = command.add_subparsers(dest="command", required=True)

    get = commands.add_parser("get", help="print one role's launch fragment")
    get.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    get.add_argument("role")
    get.add_argument("--skip", action="append", metavar="AGENT[,AGENT]")
    get.add_argument("--pool", action="store_true", help="use account-pool to pick agent")
    get.add_argument(
        "--risk",
        choices=list(RISK_LEVELS),
        default="normal",
        help=(
            "risk level for role and pool selection "
            "(low/normal -> flash, high -> strong)"
        ),
    )
    get.add_argument(
        "--pin",
        action="append",
        default=None,
        metavar="ROLE=AGENT[:LEVEL]",
        help="preview the launch fragment with this role pinned, as dispatch --pin does",
    )
    get.add_argument(
        "--pick",
        action="append",
        default=None,
        metavar="ROLE=AGENT[:LEVEL]",
        help="preview the launch fragment with this role's pick, as dispatch --pick does",
    )

    letter = commands.add_parser("letter", help="print one role's letter")
    letter.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    letter.add_argument("role")

    listing = commands.add_parser("list", help="list roles and fallback order")
    listing.add_argument("--table", type=Path, default=argparse.SUPPRESS)

    check = commands.add_parser("check", help="validate the role table")
    check.add_argument("--table", type=Path, default=argparse.SUPPRESS)

    set_role = commands.add_parser(
        "set", help="change one role in the machine-local override"
    )
    set_role.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    set_role.add_argument("role")
    set_role.add_argument("agent", nargs="?", help="omit to keep the current agent")
    set_role.add_argument("--fallback", metavar="AGENT[,AGENT]")
    set_role.add_argument("--alternate", metavar="AGENT")
    set_role.add_argument(
        "--model",
        metavar="ID",
        help="model for the row; none clears it (agy rows too)",
    )
    set_role.add_argument(
        "--pool",
        choices=["account-pool", "none"],
        help="pick the agy account from the pool (account-pool); none turns it off",
    )
    set_role.add_argument(
        "--tier",
        choices=["strong", "flash", "none"],
        help="pool tier for this row; none removes the local tier",
    )
    set_role.add_argument(
        "--effort",
        metavar="LEVEL",
        help="thinking effort for the agent (claude: low..max; codex: minimal..max); none removes it",
    )
    set_role.add_argument(
        "--risk",
        choices=list(RISK_LEVELS),
        help="change only this risk tier (by_risk) and leave the main row as is",
    )
    set_role.add_argument(
        "--choices",
        metavar="AGENT[:LEVEL][,...]",
        help="agents the lead may pick for this role per ticket; an empty string clears the list",
    )
    set_role.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        help="expected SHA256 of roles.local.json before write",
    )

    reset = commands.add_parser(
        "reset", help="remove one role override or the whole local file"
    )
    reset.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    reset.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        help="expected SHA256 of roles.local.json before write",
    )
    reset_target = reset.add_mutually_exclusive_group(required=True)
    reset_target.add_argument("role", nargs="?")
    reset_target.add_argument("--all", action="store_true")

    apply = commands.add_parser(
        "apply", help="change several roles in one write (one lock, one record)"
    )
    apply.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    apply.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        required=True,
        help="expected SHA256 of roles.local.json before write",
    )
    apply.add_argument(
        "--changes",
        metavar="JSON",
        required=True,
        help='JSON array, 1-40 items: {"role": R, "reset": true} or '
        '{"role": R, "risk"?, "agent"?, "model"?, "effort"?, "fallback"?: [...]}',
    )

    show = commands.add_parser(
        "show", help="show effective role choices, models, and sources"
    )
    show.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    show.add_argument(
        "--json", action="store_true", help="output effective table as JSON"
    )

    now = commands.add_parser(
        "now", help="show which agent each role would dispatch right now"
    )
    now.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    now.add_argument(
        "--json", action="store_true", help="output effective current choices as JSON"
    )

    mode = commands.add_parser("mode", help="apply or clear a named local mode")
    mode.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    mode.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        help="expected SHA256 of roles.local.json before write",
    )
    mode.add_argument("name")

    history = commands.add_parser(
        "history", help="list recent changes to the machine-local role table"
    )
    history.add_argument("--limit", type=int, default=20, help="entries to show")
    history.add_argument(
        "--json", action="store_true", help="output history entries as JSON"
    )

    restore = commands.add_parser(
        "restore", help="put the machine-local role table back to a saved backup"
    )
    restore.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    restore.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        help="expected SHA256 of roles.local.json before write",
    )
    restore.add_argument("stamp", help="a timestamp printed by roles.py history")

    agent_cmd = commands.add_parser(
        "agent", help="manage agents in the machine-local table"
    )
    agent_subs = agent_cmd.add_subparsers(dest="agent_command", required=True)

    agent_add = agent_subs.add_parser(
        "add", help="add or override an agent in the machine-local table"
    )
    agent_add.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    agent_add.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        help="expected SHA256 of roles.local.json before write",
    )
    agent_add.add_argument("name", help="agent name")
    agent_add.add_argument(
        "--kind", default=None, help="agent kind (claude, codex, agy, grok, etc.)"
    )
    agent_add.add_argument("--family", default=None, help="agent family")
    agent_add.add_argument(
        "--args", nargs="*", default=None, help="launch arguments for the agent"
    )
    agent_add.add_argument(
        "--launcher",
        choices=[AGY_SWAP_LAUNCHER, "none"],
        default=None,
        help=f"launch wrapper for an agy agent ({AGY_SWAP_LAUNCHER}); none removes it",
    )

    agent_remove = agent_subs.add_parser(
        "remove", help="remove an agent from the machine-local table"
    )
    agent_remove.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    agent_remove.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        help="expected SHA256 of roles.local.json before write",
    )
    agent_remove.add_argument("name", help="agent name")

    top_cmd = commands.add_parser(
        "top", help="manage top-level settings in the machine-local table"
    )
    top_subs = top_cmd.add_subparsers(dest="top_command", required=True)

    top_set = top_subs.add_parser(
        "set", help="set a top-level setting in the machine-local table"
    )
    top_set.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    top_set.add_argument(
        "--expect-sha256",
        metavar="HEX|none",
        help="expected SHA256 of roles.local.json before write",
    )
    top_set.add_argument("key", help=f"setting key ({', '.join(LOCAL_TOP_LEVEL_KEYS)})")
    top_set.add_argument("value", help="setting value (JSON or 'null' to restore default)")

    tab = commands.add_parser("tab", help="create a relay tab")
    tab.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    tab.add_argument("--prefix", required=True, help="tab name prefix")
    tab.add_argument("--issue", required=True, help="issue number")
    tab.add_argument("--cwd", required=True, help="working directory")

    commands.add_parser(
        "capacity",
        help="show the machine-wide worker cap and the workers waiting for it",
    )

    relay_restart = commands.add_parser(
        "relay-restart", help="restart a stopped relay from its saved state"
    )
    relay_restart.add_argument("--prefix", required=True, help="tab name prefix")
    relay_restart.add_argument("--issue", required=True, help="issue number")
    relay_restart.add_argument(
        "--forget-check",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            "drop this check name from the saved seen_checks before restarting; "
            "repeat for each name"
        ),
    )
    relay_restart.add_argument(
        "--no-prompt-worker",
        action="store_true",
        help=(
            "restart the relay without prompting the stopped worker when resuming "
            "a blocked wake"
        ),
    )

    relay_hold = commands.add_parser(
        "relay-hold",
        help="hold a stopped relay: the watchdog neither reports nor restarts it",
    )
    relay_hold.add_argument("--issue", required=True, help="issue number")
    relay_hold.add_argument("--reason", required=True, help="why the relay is held")
    relay_hold.add_argument(
        "--until-merged",
        default=None,
        metavar="N[,N...]",
        help="release once these issues have merged (relay merged_sha or GitHub closed)",
    )
    relay_hold.add_argument(
        "--until",
        default=None,
        metavar="TIME",
        help="release once this time has passed (ISO 8601 with a timezone)",
    )

    relay_release = commands.add_parser(
        "relay-release", help="release a held relay so the watchdog handles it again"
    )
    relay_release.add_argument("--issue", required=True, help="issue number")

    dispatch = commands.add_parser(
        "dispatch",
        help="dispatch worker with lock",
        epilog=(
            "临时 --model/--account 只管这一次调用；--pin 管这一次，"
            "配合 --relay 时也管 relay 之后派的同角色工人。"
        ),
    )
    dispatch.add_argument("--table", type=Path, default=argparse.SUPPRESS)
    dispatch.add_argument("role")
    dispatch.add_argument(
        "--risk",
        choices=list(RISK_LEVELS),
        default="normal",
        help=(
            "risk level for role and pool selection "
            "(low/normal -> flash, high -> strong)"
        ),
    )
    dispatch.add_argument("--name", default=None, help="worker name")
    dispatch.add_argument("--pane", default=None, help="pane identifier")
    dispatch.add_argument("--prompt", required=True, help="prompt text for worker")
    dispatch.add_argument("--resume", default=None, metavar="SESSION_ID", help="Claude session ID to resume")
    dispatch.add_argument("--skip", action="append", metavar="AGENT[,AGENT]")
    dispatch.add_argument(
        "--pin",
        action="append",
        default=None,
        metavar="ROLE=AGENT[:LEVEL]",
        help=(
            "pin one role to an agent from the machine-wide table for this "
            "dispatch, optionally with an effort level (ROLE=AGENT:LEVEL); "
            "with --relay, relay keeps the pin for later workers "
            "of that role. Repeat to pin more than one role"
        ),
    )
    dispatch.add_argument(
        "--pick",
        action="append",
        default=None,
        metavar="ROLE=AGENT[:LEVEL]",
        help=(
            "pick one role's agent from its choices (roles.py show) for this dispatch; "
            "pin wins over pick. Relay forwards each pick to the worker it names; "
            "review needs --avoid-model. Repeat to pick more than one role"
        ),
    )
    dispatch.add_argument(
        "--model",
        metavar="ID",
        help=(
            "temporary model ID for this dispatch only; pool roles use "
            "tiers.json IDs, static roles use roles.json IDs, and long-term "
            "changes go through a roles.json or tiers.json issue"
        ),
    )
    dispatch.add_argument(
        "--account",
        metavar="NUMBER",
        help=(
            "temporary account index for this dispatch only; pool roles only; "
            "long-term changes go through a tiers.json issue"
        ),
    )
    dispatch.add_argument(
        "--avoid-model",
        metavar="ID",
        default=None,
        help=(
            "skip candidates whose model ID matches this ID; a review at low/normal "
            "risk falls back to a same-model candidate only when no other model is available"
        ),
    )
    dispatch.add_argument("--new-tab", action="store_true", help="create new tab for worker")
    dispatch.add_argument("--prefix", default=None, help="tab name prefix")
    dispatch.add_argument("--cwd", default=None, help="working directory for new tab")
    dispatch.add_argument("--issue", default=None, help="issue number for new tab")
    dispatch.add_argument("--tag", default=None, help="tag/short phrase for new tab")
    dispatch.add_argument(
        "--relay",
        action="store_true",
        help="start relay in its own tab after the implementer starts",
    )
    dispatch.add_argument("--target", default=None, help="relay target branch")
    dispatch.add_argument(
        "--worktree-root", type=Path, default=None, help="relay worktree root"
    )
    dispatch.add_argument(
        "--fast-check-cmd",
        default=None,
        help="relay post-merge check command",
    )
    dispatch.add_argument(
        "--deploy-check-cmd",
        default=None,
        help="relay deploy confirmation command, run after a green post-merge check (with --relay)",
    )
    dispatch.add_argument(
        "--gate-passed",
        action="store_true",
        help="skip ticket-gate check (used by go.py when gate was already checked)",
    )
    dispatch.add_argument(
        "--skip-gate",
        default=None,
        metavar="REASON",
        help="dispatch even if ticket-gate fails; record reason in decisions.md",
    )
    dispatch.add_argument(
        "--no-tests-first",
        default=None,
        metavar="REASON",
        help=(
            "with --relay, redundant for low/normal risk (prints a note, no longer recorded); "
            "refused for high risk"
        ),
    )
    dispatch.add_argument(
        "--coord-dir",
        type=Path,
        default=None,
        help="coordination directory",
    )
    return command


def invocation_text(words: list[str]) -> str:
    """The command as typed, without --table: it is what the history log shows."""
    kept: list[str] = []
    skip_next = False
    for word in words:
        if skip_next:
            skip_next = False
        elif word == "--table":
            skip_next = True
        elif not word.startswith("--table="):
            kept.append(word)
    return " ".join(kept)


def main(arguments: list[str] | None = None) -> int:
    p = parser()
    options, extra_args = p.parse_known_args(arguments)
    if extra_args:
        if options.command == "agent" and getattr(options, "agent_command", None) == "add":
            pass
        else:
            p.error(f"unrecognized arguments: {' '.join(extra_args)}")
    options.command_text = invocation_text(sys.argv[1:] if arguments is None else arguments)
    if options.table is not None:
        if options.command in ("dispatch", "get", "show", "now"):
            if options.table.resolve() != DEFAULT_TABLE.resolve():
                print(
                    f"roles.py {options.command}: --table cannot point to an external table; "
                    f"lead models only follow the machine-wide table (模型只认全机表)",
                    file=sys.stderr,
                )
                return 2
    else:
        options.table = get_default_table_path()

    try:
        if options.command == "set":
            return command_set(options)
        if options.command == "reset":
            return command_reset(options)
        if options.command == "apply":
            return command_apply(options)
        if options.command == "mode":
            return command_mode(options)
        if options.command == "history":
            return command_history(options)
        if options.command == "restore":
            return command_restore(options)
        if options.command == "show":
            return command_show(options)
        if options.command == "now":
            return command_now(options)
        if options.command == "tab":
            return command_tab(options)
        if options.command == "relay-restart":
            return command_relay_restart(options)
        if options.command == "relay-hold":
            return command_relay_hold(options)
        if options.command == "relay-release":
            return command_relay_release(options)
        if options.command == "agent":
            if options.agent_command == "add":
                return command_agent_add(options, extra_args)
            if options.agent_command == "remove":
                return command_agent_remove(options)
        if options.command == "top":
            if options.top_command == "set":
                return command_top_set(options)
        table, warnings = valid_table(options.table)
    except LockBusyError as error:
        print(str(error), file=sys.stderr)
        return 3
    except HashConflictError as error:
        print(f"conflict: expected {error.expected} found {error.actual}", file=sys.stderr)
        return 3
    except TableError as error:
        for problem in error.problems:
            print(problem, file=sys.stderr)
        return 4

    roles = table["roles"]
    if options.command == "capacity":
        return command_capacity(table)
    if options.command == "dispatch":
        code = dispatch_worker(options, table)
        if getattr(options, "codex_hooks_seen", False):
            print(CODEX_HOOKS_NOTICE)
        return code

    if options.command == "get":
        if options.role not in roles:
            print(f"unknown role {options.role!r}", file=sys.stderr)
            return 2

        definition = roles[options.role]

        if definition.get("kind") == "process":
            print("process")
            return 0

        definition = risk_definition(definition, options.risk)
        get_pins, pin_error = parse_pin_list(getattr(options, "pin", None))
        if pin_error:
            print(pin_error)
            return 4
        pin_error = validate_pins(get_pins, roles, table["agents"])
        if pin_error:
            print(pin_error)
            return 4
        get_picks, pick_error = parse_pick_list(getattr(options, "pick", None))
        if pick_error:
            print(pick_error)
            return 4
        pick_error = validate_picks(get_picks, roles, options.risk)
        if pick_error:
            print(pick_error)
            return 4
        chosen_pin = effective_pin(options.role, get_pins)
        chosen_pick = effective_pick(options.role, get_picks)
        pinned_pool = False
        if chosen_pin is not None:
            pinned_agent, pinned_effort = split_agent_effort(chosen_pin[1])
            definition = pin_definition(definition, pinned_agent, pinned_effort, table["agents"])
            pinned_pool = definition.get("pool") == "account-pool"
        elif chosen_pick is not None:
            definition = pick_definition(definition, chosen_pick[1])

        prefix = "# 用光就停到重置\n" if options.role == "lead" else ""

        if pinned_pool and options.pool:
            # The pin is an agy agent run through the pool; an exhausted pool stops
            # here rather than starting the same agent statically.
            pick_tier, pick_model = pool_pick_tier_model(definition, options.risk)
            res = query_pool_pick(
                tier=pick_tier,
                table_path=options.table,
                model=pick_model,
            )
            if res.status == "ok" and res.agent == definition["use"]:
                fragment = launch_fragment_for_pool_pick(
                    res, table["agents"], table.get("_local_agent_args", set())
                )
                print(f"{prefix}{fragment}")
                return 0
            if res.status == "ok":
                print(f"exhausted: pool gave agent={res.agent} pin={chosen_pin[0]}={pinned_agent}")
                return 1
            if res.status in ("exhausted", "busy"):
                print(res.raw_output)
                return 1 if res.status == "exhausted" else 3
            print(f"failed: pool {res.detail}")
            return 4

        skipped = skipped_agents(options.skip)

        if (
            options.pool
            and definition.get("pool") == "account-pool"
            and table["agents"].get(definition.get("use", ""), {}).get("kind") == "agy"
        ):
            pool_result, pool_res = try_pool_pick(
                role=options.role,
                definition=definition,
                risk=options.risk,
                table_path=options.table,
                agents=table["agents"],
                local_agent_args=table.get("_local_agent_args", set()),
            )
            if pool_result is not None:
                print(f"{prefix}{pool_result}")
                return 0
            if pool_res.status in ("busy", "exhausted") or definition.get("model"):
                skipped.add(definition["use"])

        candidates: list[Any] = [definition["use"], *definition.get("fallback", [])]
        for index, candidate in enumerate(candidates):
            agent_name = candidate_agent(candidate)
            if agent_name:
                if agent_name in skipped:
                    continue
                if agent_name in table["agents"]:
                    model = candidate_model(candidate)
                    if (
                        index == 0
                        and model is None
                        and definition.get("pool") != "account-pool"
                    ):
                        raw_model = definition.get("model")
                        if isinstance(raw_model, str):
                            model = raw_model
                    effort = candidate_effort(definition, candidate, index)
                    print(
                        f"{prefix}"
                        f"{launch_fragment(table['agents'][agent_name], model, effort)}"
                    )
                    return 0
            elif (
                isinstance(candidate, dict)
                and options.pool
                and candidate.get("pool") == "account-pool"
            ):
                model = candidate.get("model")
                pool_name = candidate.get("pool")
                if (model and model in skipped) or (pool_name and pool_name in skipped):
                    continue
                pool_result, _ = try_pool_pick(
                    role=options.role,
                    definition=candidate,
                    risk=options.risk,
                    table_path=options.table,
                    agents=table["agents"],
                    local_agent_args=table.get("_local_agent_args", set()),
                )
                if pool_result is not None:
                    print(f"{prefix}{pool_result}")
                    return 0

        print(
            f"no available agent for role {options.role!r}",
            file=sys.stderr,
        )
        return 3

    if options.command == "letter":
        if options.role not in roles:
            print(f"unknown role {options.role!r}", file=sys.stderr)
            return 2
        role_letter = roles[options.role].get("letter")
        if not role_letter:
            print(f"role {options.role!r} has no letter", file=sys.stderr)
            return 3
        print(role_letter)
        return 0

    if options.command == "list":
        overridden_roles = table.get("_overridden_roles", set())
        for role in REQUIRED_ROLES:
            definition = roles[role]
            role_label = f"{role} (local)" if role in overridden_roles else role
            if definition.get("kind") == "process":
                print(f"{role_label}\tprocess\tfallback: none")
            else:
                fallback_names = []
                for item in definition.get("fallback", []):
                    if isinstance(item, dict):
                        fallback_names.append(
                            item.get("model") or item.get("pool") or "pool"
                        )
                    else:
                        fallback_names.append(str(item))
                fallback_str = ", ".join(fallback_names) or "none"
                print(f"{role_label}\t{definition.get('use')}\tfallback: {fallback_str}")
        return 0

    if table.get("_local_active"):
        print("roles.local.json: active")
    integrity_warning = check_history_integrity()
    if integrity_warning:
        print(integrity_warning)
    for warning in warnings:
        print(f"warning: {warning}")
    print("role table is valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
