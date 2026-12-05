"""导入时保证产品检出已在 sys.path 上，使 `import orc` 可用（#121）。

要用底座（`orc.base`）的领队脚本按这个次序导入：

    _SCRIPT_DIR = str(Path(__file__).resolve().parent)
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    import _product  # noqa: E402
    from orc.base import ...  # noqa: E402

两条限制：
1. 钩子脚本（`lead-guard.py`）不许在顶层 `import _product`：直接跑领队脚本时，
   找不到检出会退出 2，而 PreToolUse 钩子退出 2 会拦下每一次工具调用，
   违背钩子「出任何错都放行」的规矩。
2. 一个领队脚本被同目录的另一个领队脚本按路径加载时（如 `wake.py` 按路径
   加载 `roles.py`），`__main__` 与 `_product.py` 仍在同一个目录，找不到检出
   会直接退出 2，加载它的那一方 `except Exception` 接不住。

只用标准库，不起子进程，不写文件；找到或已可导入时什么都不打印，仅把检出
根目录追加到 `sys.path` 末尾。
"""
from __future__ import annotations

from dataclasses import dataclass
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Mapping, Sequence

_ERROR_MESSAGE = "error: 找不到 OrcBoard 检出：设 ORCBOARD_HOME 或装 orcboard 链接"
_UNSET = object()

INSTALLED_SKILL_ROOT_RELS: tuple[tuple[str, str], ...] = (
    (".claude", "skills"),
    (".codex", "skills"),
    (".agents", "skills"),
)
LOCAL_SKILLS_CONFIG_ENV = "ORCBOARD_SKILLS_CONFIG"
LOCAL_SKILLS_CONFIG_REL = Path(".config") / "orcboard" / "skills.json"
LEGACY_INSTALLED_PREFIXES: tuple[str, ...] = (
    "~/.claude/skills/",
    "$HOME/.claude/skills/",
    "${HOME}/.claude/skills/",
)


def _is_checkout(path: Path) -> bool:
    """当且仅当目录下存在 `orc/base/__init__.py` 文件时视为产品检出。"""
    return (path / "orc" / "base" / "__init__.py").is_file()


def _resolve_checkout(path: Path) -> Path | None:
    """解析路径；如果是产品检出则返回解析后的目录，否则返回 None。"""
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return None
    return resolved if _is_checkout(resolved) else None


def _checkout_from_link(link_path: str | Path) -> Path | None:
    """解析命令或链接的真实路径，若其所在目录为产品检出则返回之。"""
    try:
        candidate = Path(os.path.realpath(link_path)).parent
    except (OSError, RuntimeError):
        return None
    return candidate if _is_checkout(candidate) else None


def _find_checkout() -> Path | None:
    """按既定顺序寻找产品检出，命中第一个即返回。"""
    # 1. 自己所在的检出：<checkout>/skills/lead/scripts/_product.py
    try:
        resolved_self = Path(__file__).resolve()
    except (OSError, RuntimeError):
        resolved_self = None
    if resolved_self is not None and len(resolved_self.parents) > 3:
        own_checkout = resolved_self.parents[3]
        if _is_checkout(own_checkout):
            return own_checkout

    # 2. 环境变量 ORCBOARD_HOME：非空串时只认它，不算检出则停止继续查找。
    env_home = os.environ.get("ORCBOARD_HOME", "")
    if env_home:
        return _resolve_checkout(Path(env_home).expanduser())

    # 3. PATH 上 orcboard 的真实路径所在目录。
    which_bin = shutil.which("orcboard")
    if which_bin:
        found = _checkout_from_link(which_bin)
        if found is not None:
            return found

    # 4. ~/.local/bin/orcboard 的真实路径所在目录。
    local_bin = Path.home() / ".local" / "bin" / "orcboard"
    return _checkout_from_link(local_bin)


def _is_direct_script() -> bool:
    """`__main__` 是与 `_product.py` 同目录的真实脚本文件时返回 True。"""
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None)
    if not isinstance(main_file, str) or not main_file or main_file == "<stdin>":
        return False
    try:
        main_dir = Path(main_file).resolve().parent
        product_dir = Path(__file__).resolve().parent
    except (OSError, RuntimeError):
        return False
    return main_dir == product_dir


def _ensure_product_on_path() -> None:
    if importlib.util.find_spec("orc") is not None:
        return
    checkout = _find_checkout()
    if checkout is None:
        if _is_direct_script():
            sys.stderr.write(f"{_ERROR_MESSAGE}\n")
            raise SystemExit(2)
        raise ImportError(_ERROR_MESSAGE)
    checkout_str = str(checkout)
    if checkout_str not in sys.path:
        sys.path.append(checkout_str)


_ensure_product_on_path()


@dataclass(frozen=True)
class SkillResolution:
    """Resolved location and search trace for a skill resource."""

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
        searched = "；".join(str(p) for p in self.candidates) if self.candidates else "无"
        return f"未找到 {target}；已查找：{searched}"


def _resolve_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _resolve_home(home: Path | str | None, env_map: Mapping[str, str]) -> Path:
    if home is not None:
        return Path(os.path.expanduser(os.fspath(home)))
    env_home = env_map.get("HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path.home()


def expand_user_path(
    raw: str | os.PathLike[str],
    *,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    raw_str = os.fspath(raw)
    env_map = _resolve_env(env)
    if raw_str == "~":
        return _resolve_home(home, env_map)
    if raw_str.startswith("~/") or (os.sep != "/" and raw_str.startswith(f"~{os.sep}")):
        return _resolve_home(home, env_map) / raw_str[2:]
    return Path(os.path.expanduser(raw_str))


def installed_skill_roots(
    *,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    env_map = _resolve_env(env)
    resolved_home = _resolve_home(home, env_map)
    return tuple(resolved_home.joinpath(*parts) for parts in INSTALLED_SKILL_ROOT_RELS)


def _matches_kind(path: Path, kind: str) -> bool:
    if kind == "file":
        return path.is_file()
    if kind == "dir":
        return path.is_dir()
    if kind == "any":
        return path.exists()
    raise ValueError(f"Unsupported path kind: {kind}")


def _format_missing(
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


def _try_common_lead_paths():
    if "common.lead_paths" in sys.modules:
        return sys.modules["common.lead_paths"]
    for attempt in (False, True):
        if attempt:
            checkout = _find_checkout()
            if checkout is None:
                return None
            checkout_str = str(checkout)
            if checkout_str not in sys.path:
                sys.path.append(checkout_str)
        try:
            if importlib.util.find_spec("common") is not None and importlib.util.find_spec("common.lead_paths") is not None:
                from common import lead_paths

                return lead_paths
        except (ImportError, ValueError):
            continue
    return None


def _wrap_common_resolution(res) -> SkillResolution:
    return SkillResolution(
        skill=res.skill,
        relpath=res.relpath,
        path=res.path,
        source=res.source,
        candidates=tuple(res.candidates),
        env_var=res.env_var,
        installed_root=res.installed_root,
        config_path=res.config_path,
        missing_reason=res.missing_reason,
    )


def _infer_repo_dir(
    repo_dir: Path | str | None | object,
    skill_dir: Path | str | None,
) -> Path | None:
    if repo_dir is None:
        return None
    if repo_dir is not _UNSET:
        return Path(repo_dir)
    if skill_dir is not None:
        sd = Path(skill_dir)
        if len(sd.parents) >= 2 and sd.parent.name == "skills" and _is_checkout(sd.parents[1]):
            return sd.parents[1]
    return _find_checkout()


def resolve_builtin_skill(
    skill: str,
    relpath: str | os.PathLike[str] = "",
    *,
    env_var: str | None = None,
    skill_dir: Path | str | None = None,
    repo_dir: Path | str | None | object = _UNSET,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    kind: str = "file",
    allow_off: bool = False,
) -> SkillResolution:
    """Resolve a built-in skill path (env > product checkout > local skill_dir > installed roots)."""
    env_map = _resolve_env(env)
    resolved_home = _resolve_home(home, env_map)
    resolved_repo = _infer_repo_dir(repo_dir, skill_dir)
    rel_text = Path(relpath).as_posix() if relpath else ""

    common_lp = _try_common_lead_paths()
    if common_lp is not None:
        res = common_lp.resolve_builtin_skill(
            skill,
            relpath,
            env_var=env_var,
            repo_dir=resolved_repo,
            home=resolved_home,
            env=env_map,
            kind=kind,
            allow_off=allow_off,
        )
        if res.found or res.source == "disabled" or (env_var and env_map.get(env_var, "").strip()):
            return _wrap_common_resolution(res)
        if skill_dir is not None and Path(skill_dir).name == skill:
            local_cand = Path(skill_dir) / relpath if relpath else Path(skill_dir)
            if local_cand not in res.candidates and _matches_kind(local_cand, kind):
                return SkillResolution(
                    skill=skill,
                    relpath=rel_text,
                    path=local_cand,
                    source="sibling",
                    candidates=(local_cand, *res.candidates),
                    env_var=env_var,
                )
        return _wrap_common_resolution(res)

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
        cand = (resolved_repo / "skills" / skill / relpath) if relpath else (resolved_repo / "skills" / skill)
        candidates.append(cand)
        if _matches_kind(cand, kind):
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=cand,
                source="checkout",
                candidates=tuple(candidates),
                env_var=env_var,
            )

    if skill_dir is not None and Path(skill_dir).name == skill:
        local_cand = Path(skill_dir) / relpath if relpath else Path(skill_dir)
        if local_cand not in candidates:
            candidates.append(local_cand)
            if _matches_kind(local_cand, kind):
                return SkillResolution(
                    skill=skill,
                    relpath=rel_text,
                    path=local_cand,
                    source="sibling",
                    candidates=tuple(candidates),
                    env_var=env_var,
                )

    for root_rel, root_dir in zip(INSTALLED_SKILL_ROOT_RELS, installed_skill_roots(home=resolved_home, env=env_map)):
        cand = (root_dir / skill / relpath) if relpath else (root_dir / skill)
        if cand not in candidates:
            candidates.append(cand)
        if _matches_kind(cand, kind):
            return SkillResolution(
                skill=skill,
                relpath=rel_text,
                path=cand,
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
        missing_reason=_format_missing(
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
        return configured / relpath
    return configured


def resolve_external_skill(
    skill: str,
    relpath: str | os.PathLike[str] = "",
    *,
    env_var: str | None = None,
    config_path: Path | str | None = None,
    skill_dir: Path | str | None = None,
    sibling_dirs: Sequence[Path | str] = (),
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    kind: str = "file",
) -> SkillResolution:
    """Resolve an external skill (env > local config > siblings > installed roots)."""
    env_map = _resolve_env(env)
    resolved_home = _resolve_home(home, env_map)
    effective_siblings = tuple(sibling_dirs)
    if not effective_siblings and skill_dir is not None:
        effective_siblings = (Path(skill_dir).parent,)

    common_lp = _try_common_lead_paths()
    if common_lp is not None:
        res = common_lp.resolve_external_skill(
            skill,
            relpath,
            env_var=env_var,
            config_path=config_path,
            sibling_dirs=effective_siblings,
            home=resolved_home,
            env=env_map,
            kind=kind,
        )
        return _wrap_common_resolution(res)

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

    for sibling in effective_siblings:
        sib_base = expand_user_path(sibling, home=resolved_home, env=env_map) / skill
        sib_cand = (sib_base / relpath) if relpath else sib_base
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

    for root_rel, root_dir in zip(INSTALLED_SKILL_ROOT_RELS, installed_skill_roots(home=resolved_home, env=env_map)):
        inst_base = root_dir / skill
        inst_cand = (inst_base / relpath) if relpath else inst_base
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
        missing_reason=_format_missing(
            skill,
            rel_text,
            env_var=env_var,
            config_path=cfg_path,
            candidates=candidates,
        ),
    )


def find_pool_script_resolution(
    *,
    skill_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> SkillResolution:
    return resolve_external_skill(
        "account-pool",
        Path("scripts") / "pool.py",
        env_var="LEAD_POOL_SCRIPT",
        config_path=config_path,
        skill_dir=skill_dir,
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
    env_map = _resolve_env(env)
    resolved_home = _resolve_home(home, env_map)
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
                    skill_dir=skill_dir,
                    repo_dir=repo_dir,
                    home=resolved_home,
                    env=env_map,
                    kind=kind,
                )
                if builtin_res.path is not None:
                    return str(builtin_res.path)
                ext_res = resolve_external_skill(
                    skill,
                    rel,
                    skill_dir=skill_dir,
                    home=resolved_home,
                    env=env_map,
                    kind=kind,
                )
                if ext_res.path is not None:
                    return str(ext_res.path)
                if builtin_res.candidates:
                    return str(builtin_res.candidates[0])
    if argument.startswith("$HOME/"):
        return str(resolved_home / argument[len("$HOME/") :])
    if argument.startswith("${HOME}/"):
        return str(resolved_home / argument[len("${HOME}/") :])
    if argument == "~" or argument.startswith("~/"):
        return str(expand_user_path(argument, home=resolved_home, env=env_map))
    return argument
