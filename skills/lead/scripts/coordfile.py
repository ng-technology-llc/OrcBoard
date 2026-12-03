#!/usr/bin/env python3
"""Shared helpers for the lead's coordination-file writers (issues #677, #692).

questions.py writes questions.json and requests.py writes requests.json. Both
find the same coordination directory, take the lead's name and pane the same
way, read an existing document the same way, and replace the file atomically
the same way. Those parts live here; each writer keeps its own document rules.

This module is imported only; it has no command line of its own.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

import boardcontract


class UsageError(Exception):
    """Bad input or a document that fails validation: exit 2, file untouched."""


class UnreadableError(Exception):
    """The existing file is not a readable document of the expected version: exit 1 unless --reset."""


class ArchiveError(Exception):
    """The archive could not take the rows a write drops: exit 1, and the document is not written."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def is_aware_timestamp(value: Any) -> bool:
    """ISO 8601 with a capital T between date and time, and a time zone (the contract's date-time)."""
    if not isinstance(value, str) or value[10:11] != "T":
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def main_checkout(cwd: Path) -> Path:
    """The main checkout that owns cwd, also when cwd is a worktree of it."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return cwd
    if res.returncode != 0 or not res.stdout.strip():
        return cwd
    common = Path(res.stdout.strip())
    if not common.is_absolute():
        common = (cwd / common).resolve()
    return common.parent


def default_coord_dir(cwd: Path) -> Path:
    main = main_checkout(cwd)
    for name in (".claude/coord", ".scratch/coord"):
        if (main / name).is_dir():
            return main / name
    return main / ".scratch" / "coord"


def herdr_agent_name(pane: str) -> str:
    if not pane:
        return ""
    try:
        res = subprocess.run(
            ["herdr", "agent", "get", pane],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if res.returncode != 0:
        return ""
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    result = data.get("result")
    agent = result.get("agent") if isinstance(result, dict) else None
    name = agent.get("name") if isinstance(agent, dict) else None
    return name if isinstance(name, str) else ""


def read_document(path: Path, version: int, list_key: str) -> dict[str, Any] | None:
    """Return the parsed document, or None when the file does not exist.

    Raises UnreadableError when the file is not JSON, is not an object, has the
    wrong version, or lacks the lead object or the list named by list_key.
    """
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UnreadableError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise UnreadableError(f"{path} is not a JSON object")
    found_version = data.get("version")
    if isinstance(found_version, bool) or found_version != version:
        raise UnreadableError(f"{path} has version {found_version!r}, expected {version}")
    if not isinstance(data.get("lead"), dict):
        raise UnreadableError(f"{path} has no lead object")
    items = data.get(list_key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise UnreadableError(f"{path} has no {list_key} list of objects")
    return data


def contract_lines(report: boardcontract.Report) -> list[str]:
    """The stderr lines for a passed check: one per warning, and one for an unavailable copy."""
    lines = [f"contract-warn: {entry}" for entry in report.warns]
    if report.unavailable:
        lines.append(f"contract-unavailable: {report.unavailable}")
    return lines


def check_contract(path: Path, doc: dict[str, Any]) -> list[str]:
    """Check doc against the board contract: raise UsageError on an error, else return the warning lines."""
    report = boardcontract.check(path.name, doc)
    if report.errors:
        raise UsageError("contract-error: " + "; ".join(report.errors))
    return contract_lines(report)


def replace_file(path: Path, doc: dict[str, Any], prefix: str, *, ensure_ascii: bool = False) -> None:
    """Write doc to a temporary file beside path and rename it over path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(doc, ensure_ascii=ensure_ascii, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_atomic(path: Path, doc: dict[str, Any], prefix: str, *, ensure_ascii: bool = False) -> None:
    """Check doc against the board contract, then write it to a temporary file beside path and rename it over path.

    An error raises UsageError before anything is created, so the file stays as it was. A warning or an
    unavailable copy is written, with its lines on stderr.
    """
    for line in check_contract(path, doc):
        sys.stderr.write(line + "\n")
    replace_file(path, doc, prefix, ensure_ascii=ensure_ascii)


def append_archive(path: Path, rows: list[dict[str, Any]]) -> int | None:
    """Append rows to the archive file as JSON lines; return its size before, or None if it did not exist.

    A failure raises ArchiveError after the archive is put back as it was, so nothing half-written stays.
    """
    prior = path.stat().st_size if path.is_file() else None
    payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")
    except OSError as exc:
        raise ArchiveError(f"cannot open archive {path}: {exc}") from exc
    try:
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        restore_archive(path, prior)
        raise ArchiveError(f"cannot append to archive {path}: {exc}") from exc
    return prior


def restore_archive(path: Path, prior: int | None) -> None:
    """Put the archive back to its size before an append; None means it did not exist before."""
    try:
        if prior is None:
            os.unlink(path)
        else:
            os.truncate(path, prior)
    except OSError:
        pass


def write_document(
    path: Path,
    doc: dict[str, Any],
    prefix: str,
    *,
    archive: Path,
    dropped: list[dict[str, Any]],
    ensure_ascii: bool = False,
) -> None:
    """Write doc all or nothing: check it, archive the dropped rows, then replace path.

    Each dropped row goes to the archive with archived_at added. If any step fails, path and the archive
    are left as they were.
    """
    for line in check_contract(path, doc):
        sys.stderr.write(line + "\n")
    prior: int | None = None
    appended = False
    if dropped:
        stamp = now_iso()
        prior = append_archive(archive, [{**row, "archived_at": stamp} for row in dropped])
        appended = True
    try:
        replace_file(path, doc, prefix, ensure_ascii=ensure_ascii)
    except BaseException:
        if appended:
            restore_archive(archive, prior)
        raise


def read_archive(path: Path) -> list[dict[str, Any]]:
    """The archived rows in file order; an empty list when there is no archive yet."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"line {number} is not a JSON object")
            rows.append(row)
    except (OSError, ValueError) as exc:
        raise UsageError(f"archive {path} is not readable: {exc}") from exc
    return rows


def resolve_pane(pane_arg: str | None) -> str:
    pane = (pane_arg if pane_arg is not None else os.environ.get("HERDR_PANE_ID", "")).strip()
    if not pane:
        raise UsageError("no pane: set HERDR_PANE_ID or pass --pane")
    return pane


def add_common_options(parser: argparse.ArgumentParser, default: Any) -> None:
    # Accepted before or after the subcommand; the subcommand copy uses SUPPRESS
    # so it never overwrites a value given before it.
    parser.add_argument(
        "--coord-dir",
        default=default,
        help="coordination directory (default: main checkout's .claude/coord, else .scratch/coord)",
    )
    parser.add_argument("--pane", default=default, help="lead's Herdr pane (default: $HERDR_PANE_ID)")
    parser.add_argument("--name", default=default, help="lead's name (default: herdr agent get <pane>)")
