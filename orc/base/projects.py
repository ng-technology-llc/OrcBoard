"""底座：找仓库和同组的检出，认领队守则里的工人前缀。"""

import re
from pathlib import Path

CHARTER_PREFIX_RE = re.compile(r"^Worker prefix:\s*([a-z][a-z0-9]*)\b", re.MULTILINE)


def find_repo(path: Path) -> Path | None:
    current = path if path.is_dir() else path.parent
    for candidate in (current, *current.parents):
        marker = candidate / ".git"
        if marker.is_dir():
            return candidate
        if not marker.is_file():
            continue
        main = find_main_checkout(candidate)
        if main is not None and (main / ".git").exists():
            return main
        project, _ = split_worktree_path(candidate)
        if project is not None:
            return project
    return None

def split_worktree_path(cwd: Path) -> tuple[Path | None, str]:
    """Return the project checkout and workspace from a worktree path."""
    parts = cwd.parts
    for index, part in enumerate(parts):
        if part == ".claude" and index + 2 < len(parts) and parts[index + 1] == "worktrees":
            return Path(*parts[:index]), parts[index + 2]
        if part.endswith("-wt") and index + 1 < len(parts):
            project = Path(*parts[:index]) / part[:-3]
            return project, parts[index + 1]
    return None, "unknown"

def find_main_checkout(worktree: Path) -> Path | None:
    git_marker = worktree / ".git"
    if git_marker.is_dir():
        return worktree
    if not git_marker.is_file():
        return None
    try:
        content = git_marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        project, _ = split_worktree_path(worktree)
        return project or worktree
    git_dir = Path(content.split(":", 1)[1].strip())
    if not git_dir.is_absolute():
        git_dir = (worktree / git_dir).resolve()
    try:
        common = (git_dir / "commondir").read_text(encoding="utf-8").strip()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = (git_dir / common_path).resolve()
        return common_path.parent
    except OSError:
        if git_dir.parent.name == "worktrees":
            return git_dir.parent.parent.parent
    return None

def coord_dir_for(repo: Path) -> Path:
    claude = repo / ".claude" / "coord"
    if claude.is_dir():
        return claude
    return repo / ".scratch" / "coord"

def workspace_repos(cwd: Path) -> list[Path]:
    """The repo that contains cwd plus its sibling checkouts, where lead charters live."""
    repo = find_repo(cwd)
    if repo is None:
        return []
    try:
        siblings = sorted(repo.parent.iterdir())
    except OSError:
        siblings = []
    repos = [repo]
    repos.extend(item for item in siblings if item != repo and (item / ".git").is_dir())
    return repos

def charter_prefixes(repos: list[Path]) -> dict[str, Path]:
    """Map each worker prefix a lead charter names to its repo; a prefix claimed twice is not guessed."""
    claims: dict[str, set[Path]] = {}
    for repo in repos:
        prefix = charter_prefix(repo)
        if prefix is not None:
            claims.setdefault(prefix, set()).add(repo)
    return {
        prefix: next(iter(owners))
        for prefix, owners in claims.items()
        if len(owners) == 1
    }

def charter_prefix(repo: Path) -> str | None:
    try:
        text = (coord_dir_for(repo) / "lead.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = CHARTER_PREFIX_RE.search(text)
    return match.group(1) if match else None
