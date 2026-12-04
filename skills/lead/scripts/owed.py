#!/usr/bin/env python3
"""Track cold-read replies owed to the Owner until sent or dropped (#42).

Stores unsettled drafts in `<coord-dir>/owed-replies.json`. `coldread.py --file`
records a draft on `coldread: ok`; `wake.py`, `seat.py mine`, and `ledger.py`
read and report unsettled entries (`ledger.py` is strictly read-only).

Subcommands:
- `list`: print unsettled owed replies (and settle transcript-matched entries).
- `sent <draft>`: manually settle an owed reply (e.g. for non-Claude leads).
- `drop <draft> --why "<reason>"`: settle and append a decision line to decisions.md.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _product  # noqa: E402
from orc.base import terminal  # noqa: E402
import coordfile  # noqa: E402

FORMAT_VERSION = 1
FILE_NAME = "owed-replies.json"
SEAT_FILE = "seat.json"
DECISIONS_FILE = "decisions.md"
NOW_ENV = "LEAD_OWED_NOW"
CLAUDE_CONFIG_ENV = "CLAUDE_CONFIG_DIR"
OPENING_CHARS = 24
OVERDUE_SECONDS = 2 * 60
HERDR_TIMEOUT_SECONDS = 5

CODE_FENCE_RE = re.compile(r"(?m)^\s*(?:```|~~~).*$")
HR_RE = re.compile(r"(?m)^\s*(?:[-*_]\s*){3,}$")
BLOCKQUOTE_PREFIX_RE = re.compile(r"(?m)^\s*(?:>\s*)+")
HEADING_PREFIX_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
LIST_PREFIX_RE = re.compile(r"(?m)^\s*(?:[-*+•]|\d+[.)、])\s+")
LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!~>|])")
INLINE_MD_RE = re.compile(r"[`*~\u200b]+")
EDGE_UNDERSCORE_RE = re.compile(r"(?<![A-Za-z0-9])_+|_+(?![A-Za-z0-9])")
WHITESPACE_RE = re.compile(r"\s+")


class NotFoundError(Exception):
    """Named draft does not match any currently owed reply."""


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def current_time(now: datetime | None = None) -> datetime:
    if now is not None:
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    raw = os.environ.get(NOW_ENV, "").strip()
    if raw:
        parsed = parse_time(raw)
        if parsed is not None:
            return parsed
    return datetime.now().astimezone()


def local_minute(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def decision_stamp(moment: datetime) -> str:
    local = moment.astimezone()
    tz = local.strftime("%Z") or local.strftime("%z") or "UTC"
    return f"{local.strftime('%Y-%m-%d %H:%M')} {tz}"


def normalize_text(text: str) -> str:
    """Strip whitespace and Markdown formatting markers for reply matching."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = CODE_FENCE_RE.sub("", cleaned)
    cleaned = HR_RE.sub("", cleaned)
    cleaned = BLOCKQUOTE_PREFIX_RE.sub("", cleaned)
    cleaned = HEADING_PREFIX_RE.sub("", cleaned)
    cleaned = LIST_PREFIX_RE.sub("", cleaned)
    cleaned = LINK_RE.sub(r"\1", cleaned)
    cleaned = ESCAPE_RE.sub(r"\1", cleaned)
    cleaned = INLINE_MD_RE.sub("", cleaned)
    cleaned = EDGE_UNDERSCORE_RE.sub("", cleaned)
    return WHITESPACE_RE.sub("", cleaned)


def extract_opening(text: str) -> str:
    """Normalized leading segment (>= 14 chars when available) used for send matching."""
    return normalize_text(text)[:OPENING_CHARS]


def canonical_path(path: str | Path) -> str:
    return str(Path(path).expanduser().resolve())


def extract_session_value(agent_data: dict[str, Any] | None) -> str | None:
    """Extract session ID string matching seat.extract_session_value."""
    if not isinstance(agent_data, dict):
        return None
    session = agent_data.get("agent_session")
    if isinstance(session, dict):
        val = session.get("value")
        text = str(val).strip() if val is not None else ""
        return text or None
    if isinstance(session, str):
        text = session.strip()
        return text or None
    return None


def herdr_agent_session(pane: str | None = None) -> str | None:
    """Look up the lead's current Claude session id from Herdr, or None if unavailable."""
    target = (pane if pane is not None else os.environ.get("HERDR_PANE_ID", "")).strip()
    if not target:
        return None
    # 不用 terminal.get()：底座只认 agent_session.kind == "id"，而假 herdr 给 "session_id" 或省略 kind，改用 get 会让测试无法获取会话号。
    try:
        snap = terminal.snapshot(timeout=HERDR_TIMEOUT_SECONDS)
    except terminal.TerminalError:
        return None
    agents = snap.get("agents") if isinstance(snap, dict) else None
    if not isinstance(agents, list):
        return None
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        if agent.get("pane_id") == target or agent.get("name") == target:
            return extract_session_value(agent)
    return None


def seat_session(coord_dir: Path) -> str | None:
    """Current agent_session recorded in <coord-dir>/seat.json, or None."""
    seat_file = coord_dir / SEAT_FILE
    if not seat_file.is_file():
        return None
    try:
        data = json.loads(seat_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return extract_session_value(data)


def session_transcript_paths(session: str, paths: Iterable[Path] = ()) -> list[Path]:
    """Candidate Claude transcript paths for `session` (#2391, #42).

    The session id is `agent_session.value` from `herdr agent get <target>`; the
    file is `<claude config>/projects/<cwd with non-alphanumerics as ->/<id>.jsonl`,
    falling back to `<claude config>/projects/*/<id>.jsonl`.
    """
    if (
        not isinstance(session, str)
        or not re.fullmatch(r"[A-Za-z0-9._-]+", session)
        or session.startswith(".")
    ):
        return []
    config_raw = os.environ.get(CLAUDE_CONFIG_ENV, "").strip()
    config_dir = Path(config_raw).expanduser() if config_raw else (Path.home() / ".claude")
    projects = config_dir / "projects"
    candidates = [
        projects / re.sub(r"[^A-Za-z0-9]", "-", str(path)) / f"{session}.jsonl"
        for path in paths
    ]
    return list(dict.fromkeys([*candidates, *sorted(projects.glob(f"*/{session}.jsonl"))]))


def repo_search_paths(coord_dir: Path) -> list[Path]:
    paths: list[Path] = []
    for candidate in (Path.cwd(), coord_dir.parent.parent, coordfile.main_checkout(Path.cwd())):
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved not in paths:
            paths.append(resolved)
    return paths


def load_document(path: Path) -> dict[str, Any] | None:
    """Return parsed owed-replies.json, or None when it does not exist."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise coordfile.UnreadableError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise coordfile.UnreadableError(f"{path} is not a JSON object")
    found_version = data.get("version")
    if isinstance(found_version, bool) or found_version != FORMAT_VERSION:
        raise coordfile.UnreadableError(
            f"{path} has version {found_version!r}, expected {FORMAT_VERSION}"
        )
    entries = data.get("entries")
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise coordfile.UnreadableError(f"{path} has no entries list of objects")
    for index, entry in enumerate(entries):
        if (
            not isinstance(entry.get("path"), str)
            or not isinstance(entry.get("opening"), str)
            or parse_time(entry.get("recorded_at")) is None
        ):
            raise coordfile.UnreadableError(f"{path} entry {index} is missing required fields")
    return data


def assistant_texts(record: dict[str, Any]) -> list[str]:
    """Return non-empty `type: text` block strings from an assistant transcript record."""
    if record.get("type") != "assistant" or record.get("isSidechain") is True:
        return []
    message = record.get("message")
    if not isinstance(message, dict):
        return []
    role = message.get("role")
    if role is not None and role != "assistant":
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [content] if content else []
    if not isinstance(content, list):
        return []
    return [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block["text"]
    ]


def _settled_indices(coord_dir: Path, entries: list[dict[str, Any]]) -> set[int]:
    """Read-only check: indices of entries whose opening was sent after recorded_at."""
    if not entries:
        return set()
    current_seat = seat_session(coord_dir)
    by_session: dict[str, list[tuple[int, datetime, str]]] = {}
    for idx, entry in enumerate(entries):
        opening = entry.get("opening") or ""
        recorded_at = parse_time(entry.get("recorded_at"))
        if not opening or recorded_at is None:
            continue
        sessions = []
        recorded_session = entry.get("session")
        if isinstance(recorded_session, str) and recorded_session.strip():
            sessions.append(recorded_session.strip())
        if current_seat and current_seat not in sessions:
            sessions.append(current_seat)
        for session in sessions:
            by_session.setdefault(session, []).append((idx, recorded_at, opening))

    if not by_session:
        return set()

    settled: set[int] = set()
    search_paths = repo_search_paths(coord_dir)
    for session, targets in by_session.items():
        pending = [item for item in targets if item[0] not in settled]
        if not pending:
            continue
        earliest = min(item[1] for item in pending)
        for transcript in session_transcript_paths(session, search_paths):
            try:
                with transcript.open(encoding="utf-8", errors="replace") as handle:
                    for raw in handle:
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(record, dict):
                            continue
                        texts = assistant_texts(record)
                        if not texts:
                            continue
                        moment = parse_time(record.get("timestamp"))
                        if moment is None or moment <= earliest:
                            continue
                        normalized = [normalize_text(piece) for piece in texts]
                        if len(normalized) > 1:
                            normalized.append("".join(normalized))
                        for idx, recorded_at, opening in list(pending):
                            if idx in settled or moment <= recorded_at:
                                continue
                            if any(opening in piece for piece in normalized):
                                settled.add(idx)
                        pending = [item for item in pending if item[0] not in settled]
                        if not pending:
                            break
            except OSError:
                continue
            if not pending:
                break
    return settled


def pending_entries(coord_dir: Path) -> list[dict[str, Any]]:
    """Read-only: return unsettled entries from `owed-replies.json` without writing any file."""
    doc = load_document(coord_dir / FILE_NAME)
    if doc is None or not doc["entries"]:
        return []
    settled = _settled_indices(coord_dir, doc["entries"])
    return [entry for idx, entry in enumerate(doc["entries"]) if idx not in settled]


def reconcile_entries(coord_dir: Path) -> list[dict[str, Any]]:
    """Settle transcript-matched entries, persist only if changed, and return remaining entries."""
    path = coord_dir / FILE_NAME
    doc = load_document(path)
    if doc is None or not doc["entries"]:
        return []
    settled = _settled_indices(coord_dir, doc["entries"])
    remaining = [entry for idx, entry in enumerate(doc["entries"]) if idx not in settled]
    if settled:
        doc["entries"] = remaining
        coordfile.replace_file(path, doc, prefix=".owed-")
    return remaining


def record_draft(
    draft_path: Path,
    text: str,
    *,
    coord_dir: Path | None = None,
    now: datetime | None = None,
    session: str | None = None,
) -> bool:
    """Record a coldread-passed draft into `<coord-dir>/owed-replies.json`."""
    opening = extract_opening(text)
    if not opening:
        return False
    coord = coord_dir if coord_dir is not None else coordfile.default_coord_dir(Path.cwd())
    moment = current_time(now)
    recorded_session = session if session is not None else herdr_agent_session()
    canonical = canonical_path(draft_path)
    path = coord / FILE_NAME
    doc = load_document(path)
    if doc is None:
        doc = {"version": FORMAT_VERSION, "entries": []}
    entries = [item for item in doc["entries"] if canonical_path(item["path"]) != canonical]
    entries.append(
        {
            "path": canonical,
            "recorded_at": moment.isoformat(),
            "opening": opening,
            "session": recorded_session,
        }
    )
    doc["entries"] = entries
    coordfile.replace_file(path, doc, prefix=".owed-")
    return True


def overdue_lines(
    coord_dir: Path,
    *,
    now: datetime | None = None,
    reconcile: bool = True,
) -> list[str]:
    """Return `owed:` alert lines for unsettled drafts older than 2 minutes."""
    moment = current_time(now)
    entries = reconcile_entries(coord_dir) if reconcile else pending_entries(coord_dir)
    lines: list[str] = []
    for entry in entries:
        recorded_at = parse_time(entry.get("recorded_at"))
        if recorded_at is None:
            continue
        elapsed = (moment - recorded_at).total_seconds()
        if elapsed > OVERDUE_SECONDS:
            mins = int(elapsed // 60)
            name = Path(entry["path"]).name
            lines.append(f"owed: 欠 Owner 一条答复 {name}（{mins} 分钟前冷读过）")
    return lines


def ledger_items(coord_dir: Path) -> list[str]:
    """Read-only overview lines for `ledger.py`."""
    items: list[str] = []
    for entry in pending_entries(coord_dir):
        recorded_at = parse_time(entry.get("recorded_at"))
        if recorded_at is None:
            continue
        name = Path(entry["path"]).name
        items.append(f"{name}（{local_minute(recorded_at)} 冷读）")
    return items


def match_entry_index(entries: list[dict[str, Any]], draft_arg: str) -> int:
    canonical = canonical_path(draft_arg)
    abs_path = os.path.abspath(os.path.expanduser(draft_arg))
    for idx, entry in enumerate(entries):
        entry_path = entry["path"]
        if canonical_path(entry_path) == canonical or entry_path in (abs_path, draft_arg):
            return idx
    if Path(draft_arg).name == draft_arg:
        matches = [idx for idx, entry in enumerate(entries) if Path(entry["path"]).name == draft_arg]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise coordfile.UsageError(f"不止一条欠着的答复叫 {draft_arg!r}，请传完整路径")
    raise NotFoundError(f"没有这条欠着的答复：{draft_arg}")


def list_command(coord_dir: Path) -> int:
    entries = reconcile_entries(coord_dir)
    if not entries:
        print("owed: 0 条")
        return 0
    moment = current_time()
    for entry in entries:
        recorded_at = parse_time(entry["recorded_at"])
        name = Path(entry["path"]).name
        mins = max(0, int((moment - recorded_at).total_seconds() // 60)) if recorded_at else 0
        stamp = local_minute(recorded_at) if recorded_at else "-"
        print(f"{name}（{stamp} 冷读，{mins} 分钟前）")
    return 0


def sent_command(coord_dir: Path, draft_arg: str) -> int:
    path = coord_dir / FILE_NAME
    doc = load_document(path)
    if doc is None or not doc["entries"]:
        raise NotFoundError(f"没有这条欠着的答复：{draft_arg}")
    idx = match_entry_index(doc["entries"], draft_arg)
    removed = doc["entries"].pop(idx)
    coordfile.replace_file(path, doc, prefix=".owed-")
    print(f"sent: {Path(removed['path']).name}")
    return 0


def drop_command(coord_dir: Path, draft_arg: str, why: str) -> int:
    why_line = " ".join(why.splitlines()).strip()
    if not why_line:
        raise coordfile.UsageError("--why 不能为空")
    path = coord_dir / FILE_NAME
    doc = load_document(path)
    if doc is None or not doc["entries"]:
        raise NotFoundError(f"没有这条欠着的答复：{draft_arg}")
    idx = match_entry_index(doc["entries"], draft_arg)
    removed = doc["entries"].pop(idx)
    coordfile.replace_file(path, doc, prefix=".owed-")

    name = Path(removed["path"]).name
    decisions = coord_dir / DECISIONS_FILE
    stamped = decision_stamp(current_time())
    line = f"- {stamped} 不发答复 {name}：{why_line}\n"
    prefix = ""
    if decisions.is_file():
        existing = decisions.read_text(encoding="utf-8")
        if existing and not existing.endswith("\n"):
            prefix = "\n"
    with open(decisions, "a", encoding="utf-8") as handle:
        handle.write(prefix + line)
    print(f"dropped: {name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="管理冷读通过但还未发给 Owner 的答复。")
    parser.add_argument(
        "--coord-dir",
        default=None,
        help="coordination directory (default: main checkout's .claude/coord, else .scratch/coord)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--coord-dir", default=argparse.SUPPRESS)

    sub.add_parser("list", parents=[common], help="列出还没发出的答复")

    sent = sub.add_parser("sent", parents=[common], help="手动销账（读不到会话记录时用）")
    sent.add_argument("draft", help="草稿路径或文件名")

    drop = sub.add_parser("drop", parents=[common], help="决定不发，销账并追加一行到 decisions.md")
    drop.add_argument("draft", help="草稿路径或文件名")
    drop.add_argument("--why", required=True, help="不发的理由")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    coord = Path(args.coord_dir).expanduser().resolve() if args.coord_dir else coordfile.default_coord_dir(Path.cwd())
    try:
        if args.command == "list":
            return list_command(coord)
        if args.command == "sent":
            return sent_command(coord, args.draft)
        if args.command == "drop":
            return drop_command(coord, args.draft, args.why)
    except coordfile.UsageError as exc:
        sys.stderr.write(f"owed.py: {exc}\n")
        return 2
    except (coordfile.UnreadableError, NotFoundError, OSError) as exc:
        sys.stderr.write(f"owed.py: {exc}\n")
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
