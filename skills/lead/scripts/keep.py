#!/usr/bin/env python3
"""Write the Owner's keep list to keep.json in the project's coordination directory (#859).

audit.py and cleanup.py read keep.json through reclaim.owner_keep_verdict and
never reclaim what it names. This script is the only writer; never edit the
JSON by hand. A target is a name (worker, tab, worktree directory) or a path
(a worktree, or a directory in the main checkout). Every entry keeps the
Owner's words and the date they were given.

Exit codes: 0 done; 1 keep.json cannot be read, or remove found no entry (the
file is untouched); 2 bad input (for example --said missing; the file is untouched).
"""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path
import sys

from coordfile import default_coord_dir, replace_file
from reclaim import KEEP_FILE_NAME, KEEP_VERSION, keep_entries, keep_is_path, keep_target_text


def load(coord: Path) -> list[dict] | None:
    """The current entries, [] when there is no file, None when the file cannot be read."""
    return keep_entries(coord)


def unreadable(coord: Path) -> str:
    return f"{coord / KEEP_FILE_NAME} exists but cannot be read as version {KEEP_VERSION}"


def add_command(coord: Path, target: str, said: str, day: str) -> int:
    entries = load(coord)
    if entries is None:
        sys.stderr.write(f"keep.py: {unreadable(coord)}; keep.json is unchanged\n")
        return 1
    stored = keep_target_text(target)
    row = {"target": stored, "said": said, "date": day}
    for index, entry in enumerate(entries):
        if keep_target_text(str(entry["target"])) == stored:
            entries[index] = row
            verb = "updated"
            break
    else:
        entries.append(row)
        verb = "kept"
    replace_file(coord / KEEP_FILE_NAME, {"version": KEEP_VERSION, "entries": entries}, "keep-")
    print(f"{verb}: {stored} {day}")
    return 0


def remove_command(coord: Path, target: str) -> int:
    entries = load(coord)
    if entries is None:
        sys.stderr.write(f"keep.py: {unreadable(coord)}; keep.json is unchanged\n")
        return 1
    stored = keep_target_text(target)
    kept = [entry for entry in entries if keep_target_text(str(entry["target"])) != stored]
    if len(kept) == len(entries):
        print(f"not kept: {stored}")
        return 1
    replace_file(coord / KEEP_FILE_NAME, {"version": KEEP_VERSION, "entries": kept}, "keep-")
    print(f"removed: {stored}")
    return 0


def list_command(coord: Path) -> int:
    entries = load(coord)
    if entries is None:
        sys.stderr.write(f"keep.py: {unreadable(coord)}\n")
        return 1
    if not entries:
        print("keep: 0 条（还没有文件）")
        return 0
    for entry in entries:
        kind = "path" if keep_is_path(str(entry["target"])) else "name"
        print(f"{kind}\t{entry['target']}\t{entry.get('date', '-')}\t{entry.get('said', '')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Write the Owner's keep list to keep.json.")
    parser.add_argument(
        "--coord-dir",
        type=Path,
        default=None,
        help="coordination directory (default: main checkout's .claude/coord, else .scratch/coord)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="keep a name or path; an existing entry for it is updated")
    add.add_argument("target", help="a worker, tab or worktree name, or a path")
    add.add_argument("--said", required=True, help="the Owner's words, verbatim")
    add.add_argument("--date", default=None, help="when the Owner said it, YYYY-MM-DD (default: today)")

    remove = sub.add_parser("remove", help="stop keeping a name or path")
    remove.add_argument("target")

    sub.add_parser("list", help="print the kept targets (read only)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    coord = args.coord_dir if args.coord_dir is not None else default_coord_dir(Path.cwd())
    if args.command == "list":
        return list_command(coord)
    target = str(args.target).strip()
    if not target:
        sys.stderr.write("keep.py: the target is empty; keep.json is unchanged\n")
        return 2
    if args.command == "remove":
        return remove_command(coord, target)
    said = str(args.said).strip()
    if not said:
        sys.stderr.write("keep.py: --said is empty; keep.json is unchanged\n")
        return 2
    day = args.date or date.today().isoformat()
    return add_command(coord, target, said, day)


if __name__ == "__main__":
    sys.exit(main())
