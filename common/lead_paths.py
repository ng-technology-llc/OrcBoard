"""Unified resolution for built-in and external skill paths (tier 1 common)."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Mapping, Sequence

_UNSET = object()

INSTALLED_SKILL_ROOT_RELS: tuple[tuple[str, str], ...] = (
    (".claude", "skills"),
    (".codex", "skills"),
    (".agents", "skills"),
)

LOCAL_SKILLS_CONFIG_ENV = "ORCBOARD_SKILLS_CONFIG"
LOCAL_SKILLS_CONFIG_REL = Path(".config") / "orcboard" / "skills.json"

ENV_ROLES_JSON = "ORCBOARD_ROLES"
ENV_ROLES_PY = "ORCBOARD_ROLES_PY"
ENV_AUDIT_PY = "ORCBOARD_AUDIT_PY"
ENV_SEAT_PY = "ORCBOARD_SEAT_PY"
ENV_CHECKQ_PY = "LEAD_CHECKQ"
ENV_CATCHUP_PY = "ORCBOARD_CATCHUP_PY"

ENV_POOL_PY = "LEAD_POOL_SCRIPT"
ENV_VAULT_PY = "ORCBOARD_VAULT_PY"
ENV_HERDR_SKILL = "ORCBOARD_HERDR_SKILL"

SKILL_LEAD = "lead"
SKILL_CATCHUP = "catch-up"
SKILL_ACCOUNT_POOL = "account-pool"
SKILL_VAULT = "vault-project-secrets"
SKILL_HERDR = "herdr"

AUDIT_REL = Path("scripts") / "audit.py"
ROLES_REL = Path("scripts") / "roles.py"
SEAT_REL = Path("scripts") / "seat.py"
CHECKOUT_AUDIT_REL = Path("skills") / "lead" / "scripts" / "audit.py"

LEGACY_INSTALLED_PREFIXES: tuple[str, ...] = (
    "~/.claude/skills/",
    "$HOME/.claude/skills/",
    "${HOME}/.claude/skills/",
)


@dataclass(frozen=True)
class SkillResolution:
    """Resolved location and search trace for a built-in or external skill resource."""

    skill: str
    relpath: str
    path: Path | None
    source: str
    candidates: tuple[Path, ...]
    env_var: str | None = None
    installed_root: str | None = None
    config_path: Path | None = None
    missing_reason: str = ""

    @property
    def found(self) -> bool:
        return self.path is not None and self.source not in ("missing", "disabled")

    def format_missing(self) -> str:
        if self.missing_reason:
            return self.missing_reason
        target = f"{self.skill}/{self.relpath}" if self.relpath else self.skill
        searched = ", ".join(str(p) for p in self.candidates) if self.candidates else "(none)"
        return f"未找到技能资源 {target}；候选路径：{searched}"

    def to_dict(self) -> dict[str, object]:
        return {
            "skill": self.skill,
            "relpath": self.relpath,
            "path": str(self.path) if self.path is not None else None,
            "source": self.source,
            "candidates": [str(p) for p in self.candidates],
            "env_var": self.env_var,
            "installed_root": self.installed_root,
            "config_path": str(self.config_path) if self.config_path is not None else None,
            "missing_reason": self.missing_reason,
        }


def default_repo_dir() -> Path:
    """Return the product repository root containing this module."""
    return Path(__file__).resolve().parent.parent


def _resolve_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _resolve_home(home: Path | str | None, env_map: Mapping[str, str]) -> Path:
    if home is not None:
        return Path(os.path.expanduser(os.fspath(home)))
    env_home = env_map.get("HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path.home()


def _normalize_repo_dir(repo_dir: Path | str | None | object) -> Path | None:
    if repo_dir is _UNSET:
        return default_repo_dir()
    if repo_dir is None:
        return None
    return Path(repo_dir)


def expand_user_path(
    raw: str | os.PathLike[str],
    *,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Expand leading '~' against *home* or *env['HOME']* rather than global process HOME."""
    raw_str = os.fspath(raw)
    env_map = _resolve_env(env)
    if raw_str == "~":
        return _resolve_home(home, env_map)
    if raw_str.startswith("~/") or (os.sep != "/" and raw_str.startswith(f"~{os.sep}")):
        return _resolve_home(home, env_map) / raw_str[2:]
    return Path(os.path.expanduser(raw_str))


def has_parent_traversal(raw: str | os.PathLike[str]) -> bool:
    """Return True if *raw* contains any '..' path segment before symlink normalization."""
    raw_str = os.fspath(raw)
    if ".." in Path(raw_str).parts:
        return True
    return ".." in raw_str.replace("\\", "/").split("/")


def installed_skill_roots(
    *,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return installed skill directories under *home* in priority order."""
    env_map = _resolve_env(env)
    resolved_home = _resolve_home(home, env_map)
    return tuple(resolved_home.joinpath(*parts) for parts in INSTALLED_SKILL_ROOT_RELS)


def allowed_script_roots(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return trusted root directories allowed to hold whitelisted readonly scripts."""
    roots: list[Path] = []
    repo = _normalize_repo_dir(repo_dir)
    if repo is not None:
        roots.append(repo)
    roots.extend(installed_skill_roots(home=home, env=env))
    return tuple(roots)


def is_path_within_roots(
    path: Path | str | os.PathLike[str],
    roots: Sequence[Path | str | os.PathLike[str]],
) -> bool:
    """Return True when *path* has no '..' traversal and realpath stays inside one root."""
    if has_parent_traversal(path):
        return False
    try:
        resolved = Path(os.path.realpath(os.fspath(path)))
    except OSError:
        return False
    for root in roots:
        try:
            resolved_root = Path(os.path.realpath(os.fspath(root)))
            if resolved == resolved_root or resolved.is_relative_to(resolved_root):
                return True
        except (OSError, ValueError):
            continue
    return False


def validate_script_override(
    raw: str | os.PathLike[str] | None,
    *,
    roots: Sequence[Path | str | os.PathLike[str]] | None = None,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Validate and canonicalize a script path override against allowed *roots*."""
    if raw is None:
        return None
    raw_str = os.fspath(raw).strip()
    if not raw_str or has_parent_traversal(raw_str):
        return None
    expanded = expand_user_path(raw_str, home=home, env=env)
    if has_parent_traversal(expanded):
        return None
    trusted_roots = (
        allowed_script_roots(repo_dir=repo_dir, home=home, env=env)
        if roots is None
        else roots
    )
    if not is_path_within_roots(expanded, trusted_roots):
        return None
    try:
        return Path(os.path.realpath(expanded))
    except OSError:
        return None


def _matches_kind(path: Path, kind: str) -> bool:
    if kind == "file":
        return path.is_file()
    if kind == "dir":
        return path.is_dir()
    if kind == "any":
        return path.exists()
    raise ValueError(f"Unsupported path kind: {kind}")


def _format_missing_reason(
    skill: str,
    relpath: str,
    *,
    env_var: str | None,
    config_path: Path | None,
    candidates: Sequence[Path],
) -> str:
    target = f"{skill}/{relpath}" if relpath else skill
    hints: list[str] = []
    if env_var:
        hints.append(f"env={env_var}")
    if config_path is not None:
        hints.append(f"config={config_path}")
    hint_text = f"（{'，'.join(hints)}）" if hints else ""
    searched = "；".join(str(p) for p in candidates) if candidates else "无"
    return f"未找到 {target}{hint_text}；已查找：{searched}"


def builtin_candidate_paths(
    skill: str,
    relpath: str | os.PathLike[str] = "",
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    """Return ordered built-in candidate paths (checkout first, then installed roots)."""
    rel = Path(relpath) if relpath else None
    candidates: list[Path] = []
    repo = _normalize_repo_dir(repo_dir)
    if repo is not None:
        base = repo / "skills" / skill
        candidates.append(base / rel if rel is not None else base)
    for root in installed_skill_roots(home=home, env=env):
        base = root / skill
        candidates.append(base / rel if rel is not None else base)
    return tuple(candidates)


def resolve_builtin_skill(
    skill: str,
    relpath: str | os.PathLike[str] = "",
    *,
    env_var: str | None = None,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    kind: str = "file",
    allow_off: bool = False,
) -> SkillResolution:
    """Resolve a built-in skill path: explicit env > product checkout > installed roots."""
    env_map = _resolve_env(env)
    resolved_home = _resolve_home(home, env_map)
    resolved_repo = _normalize_repo_dir(repo_dir)
    rel_text = Path(relpath).as_posix() if relpath else ""

    if env_var:
        raw_env = env_map.get(env_var, "").strip()
        if raw_env:
            if allow_off and raw_env == "off":
                return SkillResolution(
                    skill=skill,
                    relpath=rel_text,
                    path=None,
                    source="disabled",
                    candidates=(),
                    env_var=env_var,
                    missing_reason=f"{env_var}=off",
                )
            env_cand = expand_user_path(raw_env, home=resolved_home, env=env_map)
            if _matches_kind(env_cand, kind):
                return SkillResolution(
                    skill=skill,
                    relpath=rel_text,
                    path=env_cand,
                    source="env",
                    candidates=(env_cand,),
                    env_var=env_var,
                )
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=None,
                source="missing",
                candidates=(env_cand,),
                env_var=env_var,
                missing_reason=f"环境变量 {env_var} 指向的路径不存在：{env_cand}",
            )

    candidates: list[Path] = []
    if resolved_repo is not None:
        checkout_base = resolved_repo / "skills" / skill
        checkout_cand = checkout_base / relpath if relpath else checkout_base
        candidates.append(checkout_cand)
        if _matches_kind(checkout_cand, kind):
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=checkout_cand,
                source="checkout",
                candidates=tuple(candidates),
                env_var=env_var,
            )

    roots = installed_skill_roots(home=resolved_home, env=env_map)
    for root_rel, root_dir in zip(INSTALLED_SKILL_ROOT_RELS, roots):
        inst_base = root_dir / skill
        inst_cand = inst_base / relpath if relpath else inst_base
        candidates.append(inst_cand)
        if _matches_kind(inst_cand, kind):
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=inst_cand,
                source="installed",
                installed_root="/".join(root_rel),
                candidates=tuple(candidates),
                env_var=env_var,
            )

    return SkillResolution(
        skill=skill,
        relpath=rel_text,
        path=None,
        source="missing",
        candidates=tuple(candidates),
        env_var=env_var,
        missing_reason=_format_missing_reason(
            skill,
            rel_text,
            env_var=env_var,
            config_path=None,
            candidates=candidates,
        ),
    )


def _resolve_config_path(
    *,
    config_path: Path | str | None,
    home: Path,
    env_map: Mapping[str, str],
) -> Path:
    if config_path is not None:
        return expand_user_path(config_path, home=home, env=env_map)
    raw_env = env_map.get(LOCAL_SKILLS_CONFIG_ENV, "").strip()
    if raw_env:
        return expand_user_path(raw_env, home=home, env=env_map)
    return home / LOCAL_SKILLS_CONFIG_REL


def _extract_config_entry(
    cfg_path: Path,
    skill: str,
    relpath: str,
    *,
    home: Path,
    env_map: Mapping[str, str],
) -> Path | None:
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    raw_entry = data.get(skill)
    if raw_entry is None and isinstance(data.get("skills"), dict):
        raw_entry = data["skills"].get(skill)
    if isinstance(raw_entry, dict):
        raw_entry = raw_entry.get("path")
    if not isinstance(raw_entry, str) or not raw_entry.strip():
        return None
    configured = expand_user_path(raw_entry.strip(), home=home, env=env_map)
    if relpath and configured.is_dir():
        nested = configured / relpath
        if nested.exists():
            return nested
        return nested
    return configured


def resolve_external_skill(
    skill: str,
    relpath: str | os.PathLike[str] = "",
    *,
    env_var: str | None = None,
    config_path: Path | str | None = None,
    sibling_dirs: Sequence[Path | str] = (),
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    kind: str = "file",
) -> SkillResolution:
    """Resolve an external skill path: env > local config > siblings > installed roots."""
    env_map = _resolve_env(env)
    resolved_home = _resolve_home(home, env_map)
    rel_text = Path(relpath).as_posix() if relpath else ""

    if env_var:
        raw_env = env_map.get(env_var, "").strip()
        if raw_env:
            env_cand = expand_user_path(raw_env, home=resolved_home, env=env_map)
            if _matches_kind(env_cand, kind):
                return SkillResolution(
                    skill=skill,
                    relpath=rel_text,
                    path=env_cand,
                    source="env",
                    candidates=(env_cand,),
                    env_var=env_var,
                )
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=None,
                source="missing",
                candidates=(env_cand,),
                env_var=env_var,
                missing_reason=f"环境变量 {env_var} 指向的路径不存在：{env_cand}",
            )

    candidates: list[Path] = []
    cfg_path = _resolve_config_path(config_path=config_path, home=resolved_home, env_map=env_map)
    cfg_cand = _extract_config_entry(
        cfg_path,
        skill,
        rel_text,
        home=resolved_home,
        env_map=env_map,
    )
    if cfg_cand is not None:
        candidates.append(cfg_cand)
        if _matches_kind(cfg_cand, kind):
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=cfg_cand,
                source="config",
                candidates=tuple(candidates),
                env_var=env_var,
                config_path=cfg_path,
            )

    for sibling in sibling_dirs:
        sib_base = expand_user_path(sibling, home=resolved_home, env=env_map) / skill
        sib_cand = sib_base / relpath if relpath else sib_base
        if sib_cand not in candidates:
            candidates.append(sib_cand)
        if _matches_kind(sib_cand, kind):
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=sib_cand,
                source="sibling",
                candidates=tuple(candidates),
                env_var=env_var,
                config_path=cfg_path if cfg_path.is_file() else None,
            )

    roots = installed_skill_roots(home=resolved_home, env=env_map)
    for root_rel, root_dir in zip(INSTALLED_SKILL_ROOT_RELS, roots):
        inst_base = root_dir / skill
        inst_cand = inst_base / relpath if relpath else inst_base
        if inst_cand not in candidates:
            candidates.append(inst_cand)
        if _matches_kind(inst_cand, kind):
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=inst_cand,
                source="installed",
                installed_root="/".join(root_rel),
                candidates=tuple(candidates),
                env_var=env_var,
                config_path=cfg_path if cfg_path.is_file() else None,
            )

    return SkillResolution(
        skill=skill,
        relpath=rel_text,
        path=None,
        source="missing",
        candidates=tuple(candidates),
        env_var=env_var,
        config_path=cfg_path if cfg_path.is_file() else None,
        missing_reason=_format_missing_reason(
            skill,
            rel_text,
            env_var=env_var,
            config_path=cfg_path,
            candidates=candidates,
        ),
    )


def _builtin_path_or_fallback(
    skill: str,
    relpath: str | os.PathLike[str],
    *,
    env_var: str | None = None,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    kind: str = "file",
) -> Path:
    """Return resolved path, honoring nonexistent explicit env overrides cleanly."""
    env_map = _resolve_env(env)
    res = resolve_builtin_skill(
        skill,
        relpath,
        env_var=env_var,
        repo_dir=repo_dir,
        home=home,
        env=env_map,
        kind=kind,
    )
    if res.path is not None:
        return res.path
    if env_var and env_map.get(env_var, "").strip():
        return res.candidates[0]
    if res.candidates:
        return res.candidates[0]
    return expand_user_path(f"~/.claude/skills/{skill}/{relpath}", home=home, env=env_map)


def lead_skill_dir(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return _builtin_path_or_fallback(
        "lead",
        "",
        repo_dir=repo_dir,
        home=home,
        env=env,
        kind="dir",
    )


def roles_json_path(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return _builtin_path_or_fallback(
        "lead",
        "roles.json",
        env_var=ENV_ROLES_JSON,
        repo_dir=repo_dir,
        home=home,
        env=env,
    )


def roles_script_path(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return _builtin_path_or_fallback(
        "lead",
        Path("scripts") / "roles.py",
        env_var=ENV_ROLES_PY,
        repo_dir=repo_dir,
        home=home,
        env=env,
    )


def audit_script_path(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return _builtin_path_or_fallback(
        "lead",
        Path("scripts") / "audit.py",
        env_var=ENV_AUDIT_PY,
        repo_dir=repo_dir,
        home=home,
        env=env,
    )


def seat_script_path(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve `skills/lead/scripts/seat.py` with `ORCBOARD_SEAT_PY` override support."""
    return _builtin_path_or_fallback(
        "lead",
        SEAT_REL,
        env_var=ENV_SEAT_PY,
        repo_dir=repo_dir,
        home=home,
        env=env,
    )


def checkq_script_path(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return _builtin_path_or_fallback(
        "lead",
        Path("scripts") / "checkq.py",
        env_var=ENV_CHECKQ_PY,
        repo_dir=repo_dir,
        home=home,
        env=env,
    )


def catchup_script_path(
    *,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return _builtin_path_or_fallback(
        "catch-up",
        Path("scripts") / "catchup.py",
        env_var=ENV_CATCHUP_PY,
        repo_dir=repo_dir,
        home=home,
        env=env,
    )


def pool_script_resolution(
    *,
    config_path: Path | str | None = None,
    sibling_dirs: Sequence[Path | str] = (),
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> SkillResolution:
    return resolve_external_skill(
        "account-pool",
        Path("scripts") / "pool.py",
        env_var=ENV_POOL_PY,
        config_path=config_path,
        sibling_dirs=sibling_dirs,
        home=home,
        env=env,
    )


def vault_script_resolution(
    *,
    config_path: Path | str | None = None,
    sibling_dirs: Sequence[Path | str] = (),
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> SkillResolution:
    return resolve_external_skill(
        "vault-project-secrets",
        Path("scripts") / "vault_project_secrets.py",
        env_var=ENV_VAULT_PY,
        config_path=config_path,
        sibling_dirs=sibling_dirs,
        home=home,
        env=env,
    )


def herdr_skill_resolution(
    *,
    config_path: Path | str | None = None,
    sibling_dirs: Sequence[Path | str] = (),
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> SkillResolution:
    return resolve_external_skill(
        "herdr",
        "SKILL.md",
        env_var=ENV_HERDR_SKILL,
        config_path=config_path,
        sibling_dirs=sibling_dirs,
        home=home,
        env=env,
    )


def _matching_skill_dir(skill: str, skill_dir: Path | str | None) -> Path | None:
    """Return *skill_dir* when it represents the running copy of *skill*."""
    if skill_dir is None:
        return None
    sd = Path(skill_dir)
    if sd.name == skill:
        return sd
    if skill == "lead" and (
        (sd / "SKILL.md").is_file()
        or (sd / "roles.json").is_file()
        or (sd / "scripts" / "roles.py").is_file()
    ):
        return sd
    return None


def expand_skill_arg(
    argument: str,
    *,
    repo_dir: Path | str | None | object = _UNSET,
    skill_dir: Path | str | None = None,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Expand a skill path argument like '~/.claude/skills/lead' via unified resolution."""
    env_map = _resolve_env(env)
    for prefix in LEGACY_INSTALLED_PREFIXES:
        if argument.startswith(prefix):
            rest = argument[len(prefix) :].strip("/")
            if rest:
                parts = rest.split("/", 1)
                skill = parts[0]
                rel = parts[1] if len(parts) > 1 else ""
                kind = "any" if rel else "dir"
                matched_dir = _matching_skill_dir(skill, skill_dir)
                if matched_dir is not None:
                    local_cand = (matched_dir / rel) if rel else matched_dir
                    if _matches_kind(local_cand, kind):
                        return str(local_cand)
                builtin_res = resolve_builtin_skill(
                    skill,
                    rel,
                    repo_dir=repo_dir,
                    home=home,
                    env=env_map,
                    kind=kind,
                )
                if builtin_res.path is not None:
                    return str(builtin_res.path)
                ext_res = resolve_external_skill(
                    skill,
                    rel,
                    home=home,
                    env=env_map,
                    kind=kind,
                )
                if ext_res.path is not None:
                    return str(ext_res.path)
                if builtin_res.candidates:
                    return str(builtin_res.candidates[0])
    if argument.startswith("$HOME/"):
        resolved_home = _resolve_home(home, env_map)
        return str(resolved_home / argument[len("$HOME/") :])
    if argument.startswith("${HOME}/"):
        resolved_home = _resolve_home(home, env_map)
        return str(resolved_home / argument[len("${HOME}/") :])
    if argument == "~" or argument.startswith("~/"):
        return str(expand_user_path(argument, home=home, env=env_map))
    return argument
