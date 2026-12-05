"""产品自有技能自装、同步与状态检查命令外壳：orcboard skills install|sync|status。"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid

from common import lead_paths
from orc import entry

OWN_SKILLS: tuple[str, ...] = (lead_paths.SKILL_LEAD, lead_paths.SKILL_CATCHUP)
MARKER_NAME = ".ng-managed.json"
MANAGED_BY = "orcboard"
_COMMIT_RE = re.compile(r"^[0-9a-f]{7,64}$")
_GIT_OVERRIDE_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)


class _SkillCmdError(Exception):
    """命令执行失败（携带规范错误码、退出码与说明）。"""

    def __init__(self, word: str, message: str, *, code: int) -> None:
        super().__init__(message)
        self.word = word
        self.code = code


@dataclass(frozen=True)
class _TargetStatus:
    root: Path
    skill: str
    path: Path
    state: str
    managed_by: str | None
    project_commit: str | None
    content_hash: str | None
    installed_at: str | None
    in_sync: bool
    detail: str | None


@dataclass(frozen=True)
class _PreparedSkill:
    skill: str
    source_dir: Path
    rel_paths: tuple[str, ...]
    content_hash: str


def _parse(parser: argparse.ArgumentParser, args: list[str]) -> argparse.Namespace | int:
    """解析参数，遇到 --help 或用法错误时返回退出码而非抛出 SystemExit。"""
    try:
        return parser.parse_args(args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else entry.USAGE


def _print_json(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def _clean_git_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _GIT_OVERRIDE_VARS:
        env.pop(key, None)
    return env


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            env=_clean_git_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _SkillCmdError("error", f"无法执行 git：{exc}", code=entry.TOOL) from exc


def _checkout_commit(repo: Path) -> str:
    proc = _run_git(repo, "rev-parse", "HEAD")
    sha = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not _COMMIT_RE.fullmatch(sha):
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise _SkillCmdError(
            "error",
            f"无法读取 OrcBoard 检出提交号（{repo}）：{err or 'HEAD 无效'}",
            code=entry.TOOL,
        )
    return sha


def _tracked_skill_files(repo: Path, skill: str) -> tuple[str, ...]:
    skill_dir = repo / "skills" / skill
    if not skill_dir.is_dir():
        raise _SkillCmdError("missing", f"检出缺少自有技能目录：{skill_dir}", code=entry.TOOL)
    proc = _run_git(repo, "ls-files", "-z", "--", f"skills/{skill}")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise _SkillCmdError(
            "error",
            f"无法列出检出里的技能文件（skills/{skill}）：{err or f'git 退出 {proc.returncode}'}",
            code=entry.TOOL,
        )
    prefix = f"skills/{skill}/"
    rels: list[str] = []
    for raw_entry in proc.stdout.decode("utf-8", errors="replace").split("\0"):
        if not raw_entry.startswith(prefix):
            continue
        rel = raw_entry[len(prefix) :]
        if not rel or rel == MARKER_NAME or rel.startswith("/"):
            continue
        if ".." in Path(rel).parts:
            continue
        if (skill_dir / rel).is_file():
            rels.append(rel)
    if not rels:
        raise _SkillCmdError("missing", f"检出里没有受跟踪的技能文件：{skill_dir}", code=entry.TOOL)
    return tuple(sorted(rels))


def _skill_content_hash(skill_dir: Path, rel_paths: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for rel in rel_paths:
        src = skill_dir / rel
        try:
            data = src.read_bytes()
        except OSError as exc:
            raise _SkillCmdError("error", f"读取技能源文件失败（{src}）：{exc}", code=entry.TOOL) from exc
        exec_flag = b"1" if os.access(src, os.X_OK) else b"0"
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(exec_flag)
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b":")
        digest.update(data)
        digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def _prepare_own_skills(repo: Path) -> list[_PreparedSkill]:
    prepared: list[_PreparedSkill] = []
    for skill in OWN_SKILLS:
        rel_paths = _tracked_skill_files(repo, skill)
        source_dir = repo / "skills" / skill
        content_hash = _skill_content_hash(source_dir, rel_paths)
        prepared.append(
            _PreparedSkill(
                skill=skill,
                source_dir=source_dir,
                rel_paths=rel_paths,
                content_hash=content_hash,
            )
        )
    return prepared


def _resolve_roots(dir_arg: str | None) -> list[Path]:
    if dir_arg is not None:
        raw = dir_arg.strip()
        if not raw or "\n" in dir_arg or "\r" in dir_arg:
            raise _SkillCmdError("invalid", "目标目录不能为空或包含换行", code=entry.USAGE)
        target = Path(os.path.abspath(os.path.expanduser(raw)))
        if (target.exists() or target.is_symlink()) and not target.is_dir():
            raise _SkillCmdError("invalid", f"目标路径不是目录：{target}", code=entry.USAGE)
        return [target]

    roots = list(lead_paths.installed_skill_roots())
    for root in roots:
        if (root.exists() or root.is_symlink()) and not root.is_dir():
            raise _SkillCmdError("invalid", f"目标根路径不是目录：{root}", code=entry.USAGE)
    return roots


def _inspect_target(
    root: Path,
    skill: str,
    checkout_commit: str,
    checkout_hash: str,
) -> _TargetStatus:
    target = root / skill
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="unmanaged",
            managed_by=None,
            project_commit=None,
            content_hash=None,
            installed_at=None,
            in_sync=False,
            detail="目标位置存在非目录文件或符号链接，非 OrcBoard 托管",
        )
    if not target.exists():
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="missing",
            managed_by=None,
            project_commit=None,
            content_hash=None,
            installed_at=None,
            in_sync=False,
            detail=None,
        )

    marker_path = target / MARKER_NAME
    if marker_path.is_symlink() or not marker_path.is_file():
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="unmanaged",
            managed_by=None,
            project_commit=None,
            content_hash=None,
            installed_at=None,
            in_sync=False,
            detail=f"缺少 {MARKER_NAME} 托管标记（疑似外部同步目录或手工目录）",
        )
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="unmanaged",
            managed_by=None,
            project_commit=None,
            content_hash=None,
            installed_at=None,
            in_sync=False,
            detail=f"托管标记 {MARKER_NAME} 无法读取或不是合法 JSON",
        )
    if not isinstance(data, dict):
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="unmanaged",
            managed_by=None,
            project_commit=None,
            content_hash=None,
            installed_at=None,
            in_sync=False,
            detail=f"托管标记 {MARKER_NAME} 顶层不是 JSON 对象",
        )

    raw_managed_by = data.get("managed_by")
    managed_by = raw_managed_by if isinstance(raw_managed_by, str) else None
    raw_commit = data.get("project_commit")
    project_commit = raw_commit if isinstance(raw_commit, str) else None
    raw_hash = data.get("content_hash")
    content_hash = raw_hash if isinstance(raw_hash, str) else None
    raw_installed = data.get("installed_at")
    installed_at = raw_installed if isinstance(raw_installed, str) else None

    if raw_managed_by != MANAGED_BY:
        owner = managed_by or (data.get("source") if isinstance(data.get("source"), str) else None)
        if owner:
            detail = f"检测到外部托管目录（来源：{owner}，非 {MANAGED_BY}）"
        else:
            detail = f'检测到外部同步或未托管目录（缺少 managed_by == "{MANAGED_BY}"）'
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="unmanaged",
            managed_by=managed_by,
            project_commit=project_commit,
            content_hash=content_hash,
            installed_at=installed_at,
            in_sync=False,
            detail=detail,
        )

    if not project_commit or not project_commit.strip() or not content_hash or not content_hash.strip():
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="unmanaged",
            managed_by=managed_by,
            project_commit=project_commit,
            content_hash=content_hash,
            installed_at=installed_at,
            in_sync=False,
            detail=f"托管标记 {MARKER_NAME} 缺少有效的 project_commit 或 content_hash",
        )
    if raw_installed is not None and not isinstance(raw_installed, str):
        return _TargetStatus(
            root=root,
            skill=skill,
            path=target,
            state="unmanaged",
            managed_by=managed_by,
            project_commit=project_commit,
            content_hash=content_hash,
            installed_at=None,
            in_sync=False,
            detail=f"托管标记 {MARKER_NAME} 的 installed_at 类型不合法",
        )

    in_sync = project_commit == checkout_commit and content_hash == checkout_hash
    return _TargetStatus(
        root=root,
        skill=skill,
        path=target,
        state="managed",
        managed_by=managed_by,
        project_commit=project_commit,
        content_hash=content_hash,
        installed_at=installed_at,
        in_sync=in_sync,
        detail=None if in_sync else "已装版本与当前检出不一致，可运行 orcboard skills sync 更新",
    )


def _unmanaged_block_message(conflicts: Sequence[_TargetStatus]) -> str:
    paths_text = "、".join(str(item.path) for item in conflicts)
    lines = [
        f"检测到外部同步或未受 OrcBoard 托管的既有目录：{paths_text}；"
        "已拒绝覆盖且未改动任何文件。请先备份或手动移出冲突目录，再运行 orcboard skills install",
    ]
    for item in conflicts:
        reason = item.detail or "未受 OrcBoard 托管"
        lines.append(f'  - {item.path}：{reason}；迁移命令：mv "{item.path}" "{item.path}.bak"')
    return "\n".join(lines)


def _stage_skill_dir(
    root: Path,
    item: _PreparedSkill,
    commit: str,
    installed_at: str,
) -> Path:
    stage_dir = Path(tempfile.mkdtemp(prefix=f".ng-staging-{item.skill}-", dir=root))
    os.chmod(stage_dir, 0o755)
    for rel in item.rel_paths:
        dst = stage_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item.source_dir / rel, dst)
    marker = {
        "managed_by": MANAGED_BY,
        "project_commit": commit,
        "content_hash": item.content_hash,
        "installed_at": installed_at,
    }
    marker_path = stage_dir / MARKER_NAME
    marker_path.write_text(json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(marker_path, 0o644)
    return stage_dir


def _apply_install(
    roots: Sequence[Path],
    prepared: Sequence[_PreparedSkill],
    commit: str,
    installed_at: str,
) -> None:
    """将全部待装技能放入各根下的临时目录后原子替换，任一步失败则全量回滚。"""
    staged: list[tuple[Path, str, Path]] = []
    backups: list[Path] = []
    swapped: list[tuple[Path, Path | None, bool]] = []
    created_roots: list[Path] = []
    succeeded = False

    try:
        for root in roots:
            if not root.exists():
                root.mkdir(parents=True, exist_ok=True)
                created_roots.append(root)
            for item in prepared:
                staged.append((root, item.skill, _stage_skill_dir(root, item, commit, installed_at)))

        for root, skill, stage_dir in staged:
            target = root / skill
            backup_path: Path | None = None
            if target.exists() or target.is_symlink():
                backup_path = root / f".ng-backup-{skill}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                os.replace(target, backup_path)
                backups.append(backup_path)
                swapped.append((target, backup_path, False))
            os.replace(stage_dir, target)
            if backup_path is not None:
                swapped[-1] = (target, backup_path, True)
            else:
                swapped.append((target, None, True))

        succeeded = True
    except OSError as exc:
        for target, backup_path, replaced in reversed(swapped):
            if replaced:
                shutil.rmtree(target, ignore_errors=True)
            if backup_path is not None and backup_path.exists():
                try:
                    os.replace(backup_path, target)
                except OSError:
                    pass
        for root in reversed(created_roots):
            try:
                if root.is_dir() and not any(root.iterdir()):
                    root.rmdir()
            except OSError:
                pass
        raise _SkillCmdError("error", f"安装技能失败并已回滚：{exc}", code=entry.TOOL) from exc
    finally:
        for _root, _skill, stage_dir in staged:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
        if succeeded:
            for backup_path in backups:
                if backup_path.exists():
                    shutil.rmtree(backup_path, ignore_errors=True)


def _install_or_sync(action: str, args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"orcboard skills {action}",
        description="安装或同步 OrcBoard 自有技能到本机 AI 工具目录。",
    )
    parser.add_argument("--dir", default=None, help="改写目标根目录（只装到这一个目录下）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    repo = lead_paths.default_repo_dir()
    installed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        roots = _resolve_roots(ns.dir)
        commit = _checkout_commit(repo)
        prepared = _prepare_own_skills(repo)
        conflicts = [
            status
            for root in roots
            for item in prepared
            if (status := _inspect_target(root, item.skill, commit, item.content_hash)).state == "unmanaged"
        ]
        if conflicts:
            raise _SkillCmdError("unmanaged", _unmanaged_block_message(conflicts), code=entry.BLOCKED)
        _apply_install(roots, prepared, commit, installed_at)
    except _SkillCmdError as exc:
        return entry.fail(exc.word, str(exc), code=exc.code, json_mode=ns.json)

    by_skill = {item.skill: item for item in prepared}
    records = [
        {
            "root": str(root),
            "skill": skill,
            "path": str(root / skill),
            "managed_by": MANAGED_BY,
            "project_commit": commit,
            "content_hash": by_skill[skill].content_hash,
            "installed_at": installed_at,
        }
        for root in roots
        for skill in OWN_SKILLS
    ]
    if ns.json:
        _print_json(
            {
                "ok": True,
                "action": action,
                "project_commit": commit,
                "skills": list(OWN_SKILLS),
                "roots": [str(r) for r in roots],
                "installed": records,
            }
        )
    else:
        verb = "installed" if action == "install" else "synced"
        for rec in records:
            print(f"{verb}: {rec['path']} ({commit[:7]})")
    return entry.OK


def cmd_install(args: list[str]) -> int:
    """安装 OrcBoard 自有技能到目标目录。"""
    return _install_or_sync("install", args)


def cmd_sync(args: list[str]) -> int:
    """同步更新 OrcBoard 自有技能到目标目录。"""
    return _install_or_sync("sync", args)


def cmd_status(args: list[str]) -> int:
    """只读检查目标目录里 OrcBoard 自有技能的托管与版本状态。"""
    parser = argparse.ArgumentParser(
        prog="orcboard skills status",
        description="检查目标目录里 OrcBoard 自有技能的安装与托管状态。",
    )
    parser.add_argument("--dir", default=None, help="只检查指定目录")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    ns = _parse(parser, args)
    if isinstance(ns, int):
        return ns

    repo = lead_paths.default_repo_dir()
    try:
        roots = _resolve_roots(ns.dir)
        commit = _checkout_commit(repo)
        prepared = _prepare_own_skills(repo)
    except _SkillCmdError as exc:
        return entry.fail(exc.word, str(exc), code=exc.code, json_mode=ns.json)

    by_skill = {item.skill: item for item in prepared}
    entries: list[_TargetStatus] = []
    for root in roots:
        for skill in OWN_SKILLS:
            entries.append(_inspect_target(root, skill, commit, by_skill[skill].content_hash))

    all_managed = all(item.state == "managed" for item in entries)
    if ns.json:
        _print_json(
            {
                "ok": True,
                "project_commit": commit,
                "skills": list(OWN_SKILLS),
                "roots": [str(r) for r in roots],
                "entries": [
                    {
                        "root": str(item.root),
                        "skill": item.skill,
                        "path": str(item.path),
                        "state": item.state,
                        "managed_by": item.managed_by,
                        "project_commit": item.project_commit,
                        "content_hash": item.content_hash,
                        "installed_at": item.installed_at,
                        "in_sync": item.in_sync,
                        "detail": item.detail,
                    }
                    for item in entries
                ],
            }
        )
    else:
        for item in entries:
            owner = item.managed_by or "-"
            short_commit = item.project_commit[:7] if item.project_commit else "-"
            note = item.detail or ("in-sync" if item.in_sync else "out-of-sync")
            print(f"skill: {item.path}\t{item.state}\t{owner}\t{short_commit}\t{note}")
    return entry.OK if all_managed else entry.NO


WORDS: dict[str, Callable[[list[str]], int]] = {
    "install": cmd_install,
    "sync": cmd_sync,
    "status": cmd_status,
}
