#!/usr/bin/env python3
"""List code and tests that still reference a ticket's scope but are not in it (#1514).

Run before filing each ticket of a plan:

  scope-closure.py --repo-dir <checkout> (--issue <n> [--repo <owner/name>] | --body <file>)
                   [--name <identifier> ...] [--strict]

Scope is the first backtick path of each entry under `## Scope` and
`## 可写的文件` (whichever exist, unioned). For every scope path P the script
searches the whole checkout with `git grep` and reports a line, outside the
scope files themselves, that

- imports P by module path (extension dropped; relative paths are resolved
  against the importing file, other paths compared by path segments),
- writes P as a full path string (for example `'vite.config.ts'`), or
- builds P by concatenation: the line has `/<suffix of P>` right after a
  non-path character (for example `${DIR}/list.tsx`) and the same file has a
  string literal equal to the remaining directory (`'src/components/x'`).
  The reported line is the one with the file name.

Every `--name` is searched with `git grep -w`, outside the scope files.

Output: one line per hit, `<scope path or name> <- <file>:<line> <first 120
characters>`, then `closure: N files outside scope`. Read-only. Exit 0; with
`--strict`, exit 1 when anything was reported. Exit 2 when the body cannot be
read or names no scope.
"""
from __future__ import annotations

import argparse
import posixpath
import re
import subprocess
import sys
from pathlib import Path

SCOPE_SECTIONS = ("Scope", "可写的文件")
HEADING_RE = re.compile(r"^##\s+(.+?)\s*#*\s*$")
ENTRY_RE = re.compile(r"^\s*(?:[-*•+]|\d+[.)])\s+(.*)$")
BACKTICK_RE = re.compile(r"`([^`\s]+)`")
# A quoted string on one line: '…', "…" or `…`.
QUOTED_RE = re.compile(r"""(['"`])((?:(?!\1).)*?)\1""")
PATH_CHARS = re.compile(r"[A-Za-z0-9_.@~-]")
TEXT_LIMIT = 120


class Failure(Exception):
    pass


# ---------- reading the ticket ----------

def read_body(args: argparse.Namespace) -> str:
    if args.body:
        try:
            return Path(args.body).read_text(encoding="utf-8")
        except OSError as exc:
            raise Failure(f"cannot read --body {args.body}: {exc}") from exc
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import _product  # noqa: E402
    from orc.base import github  # noqa: E402

    command = ["issue", "view", str(args.issue), "--json", "body", "--jq", ".body"]
    if args.repo:
        command += ["--repo", args.repo]
    try:
        result = github.call(command, cwd=args.repo_dir, timeout=None)
    except github.GitHubError as exc:
        raise Failure(f"cannot run gh: {exc}") from exc
    if result.returncode != 0:
        raise Failure(f"gh issue view {args.issue} failed: {result.stderr.strip()}")
    return result.stdout


def scope_paths(body: str) -> list[str]:
    """First backtick path of each entry under the scope sections, in order, deduplicated."""
    paths: list[str] = []
    current: str | None = None
    for line in body.splitlines():
        heading = HEADING_RE.match(line)
        if heading:
            current = heading.group(1).strip()
            continue
        if current not in SCOPE_SECTIONS:
            continue
        entry = ENTRY_RE.match(line)
        if not entry:
            continue
        found = BACKTICK_RE.search(entry.group(1))
        if not found:
            continue
        path = normalize(found.group(1))
        if path and path not in paths:
            paths.append(path)
    return paths


def normalize(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.rstrip("/")


# ---------- searching ----------

def git_grep(repo_dir: str, pattern: str, *, word: bool = False) -> list[tuple[str, int, str]]:
    command = ["git", "-C", repo_dir, "grep", "-n", "-I", "-F", "--null"]
    if word:
        command.append("-w")
    command += ["-e", pattern]
    result = subprocess.run(command, capture_output=True)
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        raise Failure(f"git grep failed in {repo_dir}: {result.stderr.decode(errors='replace').strip()}")
    hits: list[tuple[str, int, str]] = []
    for raw in result.stdout.decode("utf-8", errors="replace").splitlines():
        parts = raw.split("\0", 2)
        if len(parts) != 3:
            continue
        name, number, text = parts
        hits.append((name, int(number), text))
    return hits


def strip_ext(path: str) -> str:
    head, base = posixpath.split(path)
    dot = base.rfind(".")
    return posixpath.join(head, base[:dot]) if dot > 0 else path


def quoted_strings(text: str) -> list[str]:
    return [match.group(2) for match in QUOTED_RE.finditer(text)]


def ends_with_segments(value: str, target: str) -> bool:
    value_parts = [part for part in value.split("/") if part not in ("", ".")]
    target_parts = target.split("/")
    return len(value_parts) >= len(target_parts) and value_parts[-len(target_parts):] == target_parts


def refers_by_module(value: str, hit_file: str, path: str) -> bool:
    """`value` (one quoted string) imports `path` by module path.

    The specifier must end with the parent directory and the name of P without
    its extension (`owner-questions/list`; just the name for a root file), as
    the ticket rule says; a relative one must also resolve to P from the
    importing file, so `src/b/list` never matches `src/a/list.tsx`.
    """
    if not value or "${" in value:
        return False
    stem = strip_ext(path)
    tail = "/".join(stem.split("/")[-2:])
    # The specifier may keep or drop an extension (`../../vite.config`, `./list.tsx`).
    if not (ends_with_segments(value, tail) or ends_with_segments(strip_ext(value), tail)):
        return False
    if value.startswith("./") or value.startswith("../"):
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(hit_file), value))
        return resolved in (path, stem)
    # A bare or aliased specifier (`@/components/x/list`): segments compared above.
    # A root file has no parent directory to compare, so only a relative import counts.
    return "/" in stem and "/" in value


def names_full_path(value: str, path: str) -> bool:
    """`value` is P itself, or P after one interpolated root (`${ROOT}/src/a/list.tsx`)."""
    value = normalize(value)
    return value == path or re.fullmatch(r"\$\{[^}]*\}/" + re.escape(path), value) is not None


def concat_suffixes(path: str) -> list[tuple[str, str]]:
    """(directory prefix, suffix) pairs: `a/b/c.tsx` → (`a/b`, `c.tsx`), (`a`, `b/c.tsx`)."""
    parts = path.split("/")
    return [("/".join(parts[:k]), "/".join(parts[k:])) for k in range(len(parts) - 1, 0, -1)]


def builds_by_concat(text: str, suffix: str) -> bool:
    """`text` has `/<suffix>` after a non-path character and ending at a path boundary."""
    needle = "/" + suffix
    start = text.find(needle)
    while start != -1:
        before = text[start - 1] if start > 0 else ""
        after_index = start + len(needle)
        after = text[after_index] if after_index < len(text) else ""
        if not (before and PATH_CHARS.match(before)) and not (after and (PATH_CHARS.match(after) or after == "/")):
            return True
        start = text.find(needle, start + 1)
    return False


class Repo:
    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = repo_dir
        self._literals: dict[str, set[str]] = {}

    def literals(self, relative: str) -> set[str]:
        """Plain string literals in one file (no interpolation), normalized as paths."""
        if relative not in self._literals:
            try:
                text = (Path(self.repo_dir) / relative).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            values = set()
            for line in text.splitlines():
                for value in quoted_strings(line):
                    if "${" not in value:
                        values.add(normalize(value))
            self._literals[relative] = values
        return self._literals[relative]


def path_hits(repo: Repo, path: str, scope: set[str]) -> list[tuple[str, int, str]]:
    base = posixpath.basename(path)
    stem_base = posixpath.basename(strip_ext(path))
    hits: list[tuple[str, int, str]] = []
    for name, number, text in git_grep(repo.repo_dir, stem_base):
        if name in scope:
            continue
        values = quoted_strings(text)
        matched = any(names_full_path(v, path) or refers_by_module(v, name, path) for v in values)
        if not matched and base in text:
            for prefix, suffix in concat_suffixes(path):
                if builds_by_concat(text, suffix) and prefix in repo.literals(name):
                    matched = True
                    break
        if matched:
            hits.append((name, number, text))
    return hits


def name_hits(repo: Repo, identifier: str, scope: set[str]) -> list[tuple[str, int, str]]:
    return [hit for hit in git_grep(repo.repo_dir, identifier, word=True) if hit[0] not in scope]


# ---------- main ----------

def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo-dir", required=True, help="checkout to search")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--issue", help="issue number; the body is read with gh issue view")
    source.add_argument("--body", help="file holding the issue body")
    parser.add_argument("--repo", help="owner/name passed to gh")
    parser.add_argument("--name", action="append", default=[], help="identifier the ticket renames, removes or redefines")
    parser.add_argument("--strict", action="store_true", help="exit 1 when anything is reported")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        body = read_body(args)
        paths = scope_paths(body)
        if not paths:
            raise Failure("the body names no path under `## Scope` or `## 可写的文件`")
        repo = Repo(args.repo_dir)
        scope = set(paths)
        reported: set[str] = set()
        out: list[str] = []
        for key, hits in [(p, path_hits(repo, p, scope)) for p in paths] + \
                         [(n, name_hits(repo, n, scope)) for n in dict.fromkeys(args.name)]:
            for name, number, text in hits:
                reported.add(name)
                out.append(f"{key} <- {name}:{number} {text.strip()[:TEXT_LIMIT]}".rstrip())
    except Failure as exc:
        print(f"scope-closure: {exc}", file=sys.stderr)
        return 2
    for line in out:
        print(line)
    count = len(reported)
    print(f"closure: {count} files outside scope")
    return 1 if args.strict and reported else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
