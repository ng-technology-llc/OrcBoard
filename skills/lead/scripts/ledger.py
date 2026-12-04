#!/usr/bin/env python3
"""Print the lead's coordination overview, and keep the after-merge confirmations (issues #828, #829).

Without a subcommand the overview has nine sections in a fixed order: 在跑
(in-flight relays), 计划 (dispatch plan from gate snapshot), 主干 (main-branch state),
欠 Owner 的答复 (unsettled cold-read replies), 待答的题 (open questions),
未完成的交办 (unfinished requests), 最近的决定 (recent decisions),
领队手记 (HANDOFF.md), and 待做的合入后确认 (open after-merge confirmations). The overview
reads files only: it never calls gh or herdr and never writes.

Subcommands:
- `sync`: read the issues closed since the last sync, register each line of their
  `## 合入后确认` section in confirms.json, and print what is due.
- `confirmed`: record the result of one confirmation and append a decision line.
- `later`: push one open confirmation's due time to now plus N hours or days.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _product  # noqa: E402
from orc.base import github  # noqa: E402
import coordfile  # noqa: E402
import owed  # noqa: E402


def load_sibling(module_name: str, file_name: str) -> Any:
    """Load a sibling script by file name; ticket-gate.py has a hyphen, so it cannot be imported by name."""
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS_DIR / file_name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


ticket_gate = load_sibling("lead_ticket_gate", "ticket-gate.py")
questions = load_sibling("lead_questions", "questions.py")
requests = load_sibling("lead_requests", "requests.py")

DEFAULT_DECISIONS = 10
DECISION_LIMIT = 200
HANDOFF_LINE_LIMIT = 30
MAIN_RED_FILE = "main-red"
GATE_LAST_FILE = "gate-last.json"
GATE_PLAN_LIMIT = 15
GATE_STALE_MINUTES = 30
DECISIONS_FILE = "decisions.md"
HANDOFF_FILE = "HANDOFF.md"
CONFIRMS_FILE = "confirms.json"
CONFIRMS_VERSION = 1
CONFIRM_SECTION = "合入后确认"
CONFIRM_OVERVIEW_LIMIT = 80
CONFIRM_DUE_LIMIT = 5
CONFIRM_TEXT_LIMIT = 100
QUESTION_UNLINKED_LIMIT = 5
SYNC_LOOKBACK = timedelta(hours=72)
SYNC_OVERLAP = timedelta(minutes=10)
IMMEDIATE_DELAY = timedelta(minutes=30)
EVENT_DELAY = timedelta(days=7)
ISSUE_PAGE_SIZE = 100
ISSUE_PAGE_LIMIT = 10
RESULT_WORDS = {"pass": "通过", "fail": "未通过", "drop": "不再确认"}
DATED = re.compile(r"^到\s*(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?")
AFTER = re.compile(r"后\s*(\d+)\s*(小时|天)|（或\s*(\d+)\s*(小时|天)）")
HEAD_SPLIT = re.compile(r"[:：]")
BY_OPTION = re.compile(r"^(\d+)([hd])$")
NONE_LINE = re.compile(r"^无[:：]")
LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0].strip() if lines else ""


def in_flight_lines(coord: Path) -> list[str]:
    return ticket_gate.read_inflight_lines(str(coord)) or ["在跑：无"]


def plan_lines(coord: Path, now: datetime | None = None) -> list[str]:
    path = coord / GATE_LAST_FILE
    if not path.is_file():
        return ["计划：没有闸记录，先跑 ticket-gate.py"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ["计划：没有闸记录，先跑 ticket-gate.py"]

    if not isinstance(data, dict):
        return ["计划：没有闸记录，先跑 ticket-gate.py"]

    at_dt = parse_time(data.get("at"))
    if at_dt is None:
        return ["计划：没有闸记录，先跑 ticket-gate.py"]

    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    elapsed = (now - at_dt).total_seconds()
    stale_suffix = ""
    if elapsed > GATE_STALE_MINUTES * 60:
        minutes = int(elapsed // 60)
        stale_suffix = f"（已过 {minutes} 分钟，先跑 ticket-gate.py）"

    title = f"计划（闸 {local_minute(at_dt)}）{stale_suffix}："

    items: list[str] = []
    startable = data.get("startable")
    if isinstance(startable, list) and startable:
        items.append("可派：" + " ".join(f"#{num}" for num in startable))
    else:
        items.append("可派：无")

    waits = data.get("wait")
    if isinstance(waits, list):
        for entry in waits:
            if isinstance(entry, dict):
                issue = entry.get("issue")
                reason = entry.get("reason", "")
                if issue is not None:
                    items.append(f"wait: #{issue} {reason}".rstrip())

    missings = data.get("missing")
    if isinstance(missings, list):
        for entry in missings:
            if isinstance(entry, dict):
                issue = entry.get("issue")
                what = entry.get("what", "")
                if issue is not None:
                    items.append(f"missing: #{issue} {what}".rstrip())

    if len(items) > GATE_PLAN_LIMIT:
        extra = len(items) - GATE_PLAN_LIMIT
        items = items[:GATE_PLAN_LIMIT]
        items.append(f"另有 {extra} 行，跑 ticket-gate.py 看全")

    return [title] + items


def main_line(coord: Path) -> str:
    if not (coord / MAIN_RED_FILE).is_file():
        return "主干：正常"
    fix_issue = ticket_gate.read_main_red_fix_issue(str(coord))
    if fix_issue is None:
        return "主干：变红，未开修复单"
    return f"主干：变红，修复单 #{fix_issue}"


def linked_question_ids(requests_path: Path) -> set[str]:
    """Question ids that at least one `waiting_owner` request waits on."""
    try:
        doc = requests.load_document(requests_path)
    except coordfile.UnreadableError:
        return set()
    if doc is None:
        return set()
    linked: set[str] = set()
    for request in doc["requests"]:
        if request.get("state") != "waiting_owner":
            continue
        waiting_on = request.get("waiting_on")
        if isinstance(waiting_on, dict):
            qid = waiting_on.get("question")
            if isinstance(qid, str) and qid.strip():
                linked.add(qid.strip())
    return linked


def unlinked_questions(
    questions_doc: dict[str, Any] | None, requests_path: Path
) -> list[dict[str, Any]]:
    """Open questions in questions_doc that no `waiting_owner` request waits on."""
    if questions_doc is None:
        return []
    linked = linked_question_ids(requests_path)
    unlinked: list[dict[str, Any]] = []
    for question in questions_doc["questions"]:
        if question.get("status") != "open":
            continue
        qid = question.get("id")
        if isinstance(qid, str) and qid.strip() and qid.strip() not in linked:
            unlinked.append(question)
    return unlinked


def format_unlinked_question(question: dict[str, Any]) -> str:
    """Format one unlinked open question as a `question-unlinked:` reminder line."""
    qid = str(question.get("id") or "").strip()
    title = one_line(question.get("title"))[:CONFIRM_TEXT_LIMIT]
    return f"question-unlinked: {qid} {title}".rstrip()


def question_items(path: Path) -> list[str]:
    doc = questions.load_document(path)
    items: list[str] = []
    for question in doc["questions"] if doc is not None else []:
        if question.get("status") != "open":
            continue
        asked = str(question.get("asked_at", ""))
        try:
            asked = datetime.fromisoformat(asked).date().isoformat()
        except ValueError:
            pass
        items.append(f"{question.get('id')} {one_line(question.get('title'))}（{asked}）")
    for question in unlinked_questions(doc, path.with_name(requests.FILE_NAME)):
        items.append(format_unlinked_question(question))
    return items


def request_items(path: Path) -> list[str]:
    doc = requests.load_document(path)
    items: list[str] = []
    for request in doc["requests"] if doc is not None else []:
        if request.get("state") not in requests.OPEN_STATES:
            continue
        title = requests.shown_title(request) or "-"
        now = one_line(request.get("now")) or "-"
        nxt = one_line(request.get("next")) or "-"
        issues = " ".join(f"#{number}" for number in request.get("issues") or []) or "-"
        items.append(f"{request.get('id')} {request.get('state')} {title} | {now} | {nxt} | {issues}")
    return items


def decision_items(path: Path, count: int) -> list[str]:
    if count <= 0 or not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    bullets = [line.rstrip() for line in text.splitlines() if line.startswith("- ")]
    items: list[str] = []
    for line in bullets[-count:]:
        if len(line) > DECISION_LIMIT:
            line = line[: DECISION_LIMIT - 1] + "…"
        items.append(line)
    return items


def handoff_items(path: Path) -> list[str]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    items = lines[:HANDOFF_LINE_LIMIT]
    if len(lines) > HANDOFF_LINE_LIMIT:
        items.append(
            f"HANDOFF.md 共 {len(lines)} 行；手记只写正在想什么、下一步"
        )
    return items


def section(title: str, file_name: str, build: Callable[[], list[str]]) -> list[str]:
    """A heading line, then the items, or 「无」; a read failure prints its own line and keeps the heading."""
    try:
        items = build()
    except Exception as exc:  # any read or parse failure stays inside this section
        return [title, f"无法读取 {file_name}：{exc}"]
    return [title] + (items or ["无"])


# --- confirmations: file, time, and the rules for each line -----------------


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


def gh_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_minute(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def load_confirms(path: Path) -> dict[str, Any] | None:
    """The confirms document, or None when the file does not exist; an unreadable file raises UnreadableError."""
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise coordfile.UnreadableError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("version") != CONFIRMS_VERSION:
        raise coordfile.UnreadableError(f"{path} is not a version {CONFIRMS_VERSION} confirms document")
    items = doc.get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise coordfile.UnreadableError(f"{path} has no items list of objects")
    return doc


def empty_confirms() -> dict[str, Any]:
    return {"version": CONFIRMS_VERSION, "synced_at": None, "etag": None, "items": []}


def save_confirms(path: Path, doc: dict[str, Any]) -> None:
    coordfile.replace_file(path, doc, "confirms-")


def body_confirmations(body: Any) -> list[tuple[int, str]]:
    """The numbered lines of the 合入后确认 section; `- 无：…` lines and blank lines are not confirmations."""
    lines = ticket_gate.split_sections(str(body or "")).get(CONFIRM_SECTION)
    if lines is None:
        return []
    texts: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line.startswith("- "):
            continue
        text = line[2:].strip()
        if not text or NONE_LINE.match(text):
            continue
        texts.append(text)
    return list(enumerate(texts, start=1))


def due_rule(text: str, closed_at: datetime) -> tuple[str, datetime]:
    """The kind and the due time of one confirmation line, from its text and the close time."""
    if not text.startswith("到"):
        return "now", closed_at + IMMEDIATE_DELAY
    dated = DATED.match(text)
    if dated:
        day, clock = dated.group(1), dated.group(2) or "00:00"
        return "dated", datetime.fromisoformat(f"{day} {clock}").astimezone()
    head = HEAD_SPLIT.split(text, maxsplit=1)[0]
    after = AFTER.search(head)
    if after:
        number = int(after.group(1) or after.group(3))
        unit = after.group(2) or after.group(4)
        span = timedelta(hours=number) if unit == "小时" else timedelta(days=number)
        return "after", closed_at + span
    return "event", closed_at + EVENT_DELAY


def find_item(doc: dict[str, Any], issue: int, item: int) -> dict[str, Any] | None:
    for entry in doc["items"]:
        if entry.get("issue") == issue and entry.get("item") == item:
            return entry
    return None


def due_lines(doc: dict[str, Any], now: datetime) -> list[str]:
    due = [
        entry
        for entry in doc["items"]
        if entry.get("status") == "open" and (parse_time(entry.get("due_at")) or now) <= now
    ]
    lines = [
        f"confirm-due: #{entry.get('issue')}.{entry.get('item')} {one_line(entry.get('text'))[:CONFIRM_TEXT_LIMIT]}"
        for entry in due[:CONFIRM_DUE_LIMIT]
    ]
    if len(due) > CONFIRM_DUE_LIMIT:
        lines.append(f"confirm-due: 另有 {len(due) - CONFIRM_DUE_LIMIT} 条，见 ledger.py")
    return lines


def request_problem_lines(coord: Path) -> list[str]:
    """The same judgement as `requests.py check`, plus the two fields an unfinished request must have."""
    try:
        doc = requests.load_document(coord / requests.FILE_NAME)
    except coordfile.UnreadableError as exc:
        return [f"request-bad: {first_line(str(exc))}"]
    if doc is None:
        return []
    lines = [f"request-bad: {problem}" for problem in requests.document_problems(doc)]
    for request in doc["requests"]:
        if request.get("state") not in requests.OPEN_STATES:
            continue
        for field in ("title", "now"):
            if not one_line(request.get(field)):
                lines.append(f"request-missing: {request.get('id')} {field}")
    return lines


def unlinked_question_lines(coord: Path) -> list[str]:
    """Open questions that no `waiting_owner` request waits on, capped at QUESTION_UNLINKED_LIMIT."""
    try:
        doc = questions.load_document(coord / questions.FILE_NAME)
    except coordfile.UnreadableError as exc:
        return [f"error: ledger sync {first_line(str(exc))}"]
    unlinked = unlinked_questions(doc, coord / requests.FILE_NAME)
    lines = [format_unlinked_question(question) for question in unlinked[:QUESTION_UNLINKED_LIMIT]]
    if len(unlinked) > QUESTION_UNLINKED_LIMIT:
        lines.append(
            f"question-unlinked: 另有 {len(unlinked) - QUESTION_UNLINKED_LIMIT} 道，见 ledger.py"
        )
    return lines


def parse_http(stdout: str) -> tuple[int | None, dict[str, str], str]:
    """Status, lower-cased headers, and body of a `gh api -i` answer; status is None without an HTTP line."""
    text = stdout.replace("\r\n", "\n")
    head, _, body = text.partition("\n\n")
    lines = head.splitlines()
    if not lines or not lines[0].startswith("HTTP/"):
        return None, {}, ""
    parts = lines[0].split()
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return status, headers, body


def first_page_target(repo: str, since: datetime) -> str:
    """Closed items updated since `since`, oldest update first, so a read cut off at the page limit can resume."""
    return (
        f"repos/{repo}/issues?state=closed&sort=updated&direction=asc"
        f"&since={gh_time(since)}&per_page={ISSUE_PAGE_SIZE}"
    )


def next_page_url(headers: dict[str, str]) -> str | None:
    """The rel="next" target of a Link header, or None on the last page."""
    match = LINK_NEXT.search(headers.get("link", ""))
    return match.group(1) if match else None


def fetch_page(target: str, etag: str | None) -> tuple[int | None, dict[str, str], str, str]:
    """One REST read of a page; returns status, headers, body, and an error line."""
    command = ["api", "-i"]
    if etag:
        command += ["-H", f"If-None-Match: {etag}"]
    command.append(target)
    try:
        result = github.call(command, timeout=None)
    except github.GitHubError as exc:
        return None, {}, "", f"gh 不可用：{exc}"
    status, headers, body = parse_http(result.stdout)
    if status in (200, 304):
        return status, headers, body, ""
    reason = first_line(result.stderr) or first_line(result.stdout) or f"exit {result.returncode}"
    return None, {}, "", reason


def read_closed_issues(headers: dict[str, str], body: str) -> tuple[list[Any], str, bool]:
    """Items of the closed-issue pages from the first page on, following rel="next" for at most ISSUE_PAGE_LIMIT pages.

    Returns every item read, an error line (empty unless a page failed), and whether
    the read stopped at the page limit with more pages left."""
    items: list[Any] = []
    pages = 1
    while True:
        try:
            page = json.loads(body)
        except ValueError:
            page = None
        if not isinstance(page, list):
            return items, "error: ledger sync 返回的不是关单列表", False
        items.extend(page)
        target = next_page_url(headers)
        if target is None:
            return items, "", False
        if pages >= ISSUE_PAGE_LIMIT:
            return items, "", True
        status, headers, body, reason = fetch_page(target, None)
        if status is None:
            return items, f"error: ledger sync {reason}", False
        pages += 1


def last_update(items: list[Any]) -> datetime | None:
    """The `updated_at` of the last item read; pages come oldest update first."""
    for item in reversed(items):
        if isinstance(item, dict):
            return parse_time(item.get("updated_at"))
    return None


def register_issue(doc: dict[str, Any], issue: dict[str, Any], closed: datetime) -> None:
    number = issue.get("number")
    known = {(entry.get("issue"), entry.get("item")) for entry in doc["items"]}
    for index, text in body_confirmations(issue.get("body")):
        if (number, index) in known:
            continue
        kind, due = due_rule(text, closed)
        doc["items"].append(
            {
                "issue": number,
                "item": index,
                "text": text,
                "closed_at": issue.get("closed_at"),
                "due_at": due.isoformat(timespec="seconds"),
                "kind": kind,
                "status": "open",
                "result_at": None,
                "note": "",
            }
        )


def sync_command(args: argparse.Namespace, coord: Path) -> int:
    path = coord / CONFIRMS_FILE
    now = datetime.now(timezone.utc)
    try:
        existing = load_confirms(path)
    except coordfile.UnreadableError as exc:
        print(f"error: ledger sync {first_line(str(exc))}")
        return 1
    doc = existing if existing is not None else empty_confirms()
    if args.since is not None:
        since = parse_time(args.since)
        if since is None:
            print("error: --since 要写成 ISO 8601 时间", file=sys.stderr)
            return 2
        closed_floor = since
    else:
        synced = parse_time(doc.get("synced_at"))
        since = synced - SYNC_OVERLAP if synced is not None else now - SYNC_LOOKBACK
        # While catching up, an item closed inside the unfinished window but updated
        # after the last item read is read only now: keep the window's start as the floor.
        closed_floor = parse_time(doc.get("closed_since")) or since
    repo = args.repo or ticket_gate.get_origin_repo()
    lines: list[str] = []
    if not repo:
        print("error: ledger sync 没有 --repo，origin 也不是 GitHub 仓库")
        return 1
    status, headers, body, reason = fetch_page(first_page_target(repo, since), doc.get("etag"))
    if status is None:
        lines.append(f"error: ledger sync {reason}")
    elif status == 304:
        doc["synced_at"] = now.isoformat(timespec="seconds")
        doc.pop("closed_since", None)
        save_confirms(path, doc)
    else:
        issues, error, cut_off = read_closed_issues(headers, body)
        for issue in issues:
            if not isinstance(issue, dict) or "pull_request" in issue:
                continue
            if issue.get("state_reason") != "completed":
                continue
            closed = parse_time(issue.get("closed_at"))
            if closed is None or closed < closed_floor:
                continue
            register_issue(doc, issue, closed)
        reached = last_update(issues) if cut_off else None
        if error:
            lines.append(error)
        elif cut_off and reached is None:
            lines.append(f"error: ledger sync 读到 {len(issues)} 张关单仍未读完，最后一条没有更新时间，同步时间未推进")
        elif cut_off:
            # Resume from the last item read; the stored tag belongs to an older
            # query, and a 304 on the next start must not end the catch-up early.
            doc["synced_at"] = reached.isoformat(timespec="seconds")
            doc["etag"] = None
            doc["closed_since"] = closed_floor.isoformat(timespec="seconds")
            save_confirms(path, doc)
            print(
                f"ledger: 同步还没追平，本次读了 {len(issues)} 张关单，"
                f"下次从 {doc['synced_at']} 接着读",
                file=sys.stderr,
            )
        else:
            doc["synced_at"] = now.isoformat(timespec="seconds")
            # Pages come oldest update first, so new items land after the first page:
            # its tag stands for the whole window only when the first page is not full.
            doc["etag"] = headers.get("etag") if len(json.loads(body)) < ISSUE_PAGE_SIZE else None
            doc.pop("closed_since", None)
            save_confirms(path, doc)
    lines.extend(due_lines(doc, now))
    lines.extend(request_problem_lines(coord))
    lines.extend(unlinked_question_lines(coord))
    for line in lines:
        print(line)
    return 1 if any(line.startswith("error:") for line in lines) else 0


def confirmed_command(args: argparse.Namespace, coord: Path) -> int:
    path = coord / CONFIRMS_FILE
    try:
        doc = load_confirms(path)
    except coordfile.UnreadableError as exc:
        print(f"error: {first_line(str(exc))}", file=sys.stderr)
        return 1
    if doc is None:
        print("error: 还没有 confirms.json，先跑 ledger.py sync", file=sys.stderr)
        return 2
    note = one_line(args.note)
    if not note:
        print("error: --note 不能为空", file=sys.stderr)
        return 2
    if args.item is not None:
        entry = find_item(doc, args.issue, args.item)
        if entry is None:
            print(f"error: 没有 #{args.issue}.{args.item}", file=sys.stderr)
            return 2
        if entry.get("status") != "open":
            print(f"error: #{args.issue}.{args.item} 已有结果：{entry.get('status')}", file=sys.stderr)
            return 2
        targets = [entry]
    else:
        targets = [
            entry for entry in doc["items"]
            if entry.get("issue") == args.issue and entry.get("status") == "open"
        ]
        if not targets:
            print(f"error: #{args.issue} 没有待确认的项", file=sys.stderr)
            return 2
    stamp = datetime.now().astimezone()
    for entry in targets:
        entry["status"] = args.result
        entry["result_at"] = stamp.isoformat(timespec="seconds")
        entry["note"] = note
    save_confirms(path, doc)
    decisions = coord / DECISIONS_FILE
    stamped = stamp.strftime("%Y-%m-%d %H:%M %Z")
    rows = [
        f"- {stamped} #{entry.get('issue')} 合入后确认 {entry.get('item')}："
        f"{RESULT_WORDS[args.result]}。{note}"
        for entry in targets
    ]
    prefix = ""
    if decisions.is_file() and decisions.read_text(encoding="utf-8")[-1:] not in ("", "\n"):
        prefix = "\n"
    with open(decisions, "a", encoding="utf-8") as handle:
        handle.write(prefix + "\n".join(rows) + "\n")
    if args.result == "fail":
        print("next: 开缺陷单；对应交办事项保持未完成")
    return 0


def later_command(args: argparse.Namespace, coord: Path) -> int:
    match = BY_OPTION.match(args.by)
    if match is None:
        print("error: --by 要写成 <N>h 或 <N>d", file=sys.stderr)
        return 2
    path = coord / CONFIRMS_FILE
    try:
        doc = load_confirms(path)
    except coordfile.UnreadableError as exc:
        print(f"error: {first_line(str(exc))}", file=sys.stderr)
        return 1
    entry = find_item(doc, args.issue, args.item) if doc is not None else None
    if entry is None:
        print(f"error: 没有 #{args.issue}.{args.item}", file=sys.stderr)
        return 2
    if entry.get("status") != "open":
        print(f"error: #{args.issue}.{args.item} 已有结果：{entry.get('status')}", file=sys.stderr)
        return 2
    count = int(match.group(1))
    span = timedelta(hours=count) if match.group(2) == "h" else timedelta(days=count)
    due = datetime.now(timezone.utc) + span
    entry["due_at"] = due.isoformat(timespec="seconds")
    save_confirms(path, doc)
    print(f"later: #{args.issue}.{args.item} 到期改为 {local_minute(due)}")
    return 0


def confirm_items(coord: Path) -> list[str]:
    """The open confirmations for the overview: `#n.k <due or 已到期> <text>`, with the request that holds the issue."""
    doc = load_confirms(coord / CONFIRMS_FILE)
    if doc is None:
        return []
    holders: dict[int, str] = {}
    try:
        requests_doc = requests.load_document(coord / requests.FILE_NAME)
    except coordfile.UnreadableError:
        requests_doc = None
    for request in requests_doc["requests"] if requests_doc is not None else []:
        if request.get("state") not in requests.OPEN_STATES:
            continue
        for number in request.get("issues") or []:
            holders.setdefault(number, str(request.get("id")))
    now = datetime.now(timezone.utc)
    items: list[str] = []
    for entry in doc["items"]:
        if entry.get("status") != "open":
            continue
        due = parse_time(entry.get("due_at"))
        when = "已到期" if due is None or due <= now else local_minute(due)
        text = one_line(entry.get("text"))[:CONFIRM_OVERVIEW_LIMIT]
        holder = holders.get(entry.get("issue"))
        suffix = f"（交办 {holder}）" if holder else ""
        items.append(f"#{entry.get('issue')}.{entry.get('item')} {when} {text}{suffix}")
    return items


# --- overview ---------------------------------------------------------------


def ledger_lines(coord: Path, decisions: int, now: datetime | None = None) -> list[str]:
    lines = [f"协作目录：{coord}"]
    lines.extend(in_flight_lines(coord))
    lines.extend(plan_lines(coord, now=now))
    lines.append(main_line(coord))
    lines.extend(
        section("欠 Owner 的答复：", owed.FILE_NAME, lambda: owed.ledger_items(coord))
    )
    lines.extend(
        section("待答的题：", questions.FILE_NAME, lambda: question_items(coord / questions.FILE_NAME))
    )
    lines.extend(
        section("未完成的交办：", requests.FILE_NAME, lambda: request_items(coord / requests.FILE_NAME))
    )
    lines.extend(
        section("最近的决定：", DECISIONS_FILE, lambda: decision_items(coord / DECISIONS_FILE, decisions))
    )
    lines.extend(
        section("领队手记：", HANDOFF_FILE, lambda: handoff_items(coord / HANDOFF_FILE))
    )
    lines.extend(
        section("待做的合入后确认：", CONFIRMS_FILE, lambda: confirm_items(coord))
    )
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Print the lead's overview from the coordination directory, or run a confirmation subcommand."
    )
    parser.add_argument(
        "--coord-dir",
        default=None,
        help="coordination directory (default: main checkout's .claude/coord, else .scratch/coord)",
    )
    parser.add_argument(
        "--decisions",
        type=int,
        default=DEFAULT_DECISIONS,
        help=f"how many recent decision lines to print (default: {DEFAULT_DECISIONS})",
    )
    commands = parser.add_subparsers(dest="command")
    # Each subcommand also takes --coord-dir; SUPPRESS keeps a value given before the subcommand.
    sync = commands.add_parser("sync", help="register closed issues' confirmations and print what is due")
    sync.add_argument("--coord-dir", default=argparse.SUPPRESS)
    sync.add_argument("--repo", default=None, help="owner/name (default: the origin remote)")
    sync.add_argument(
        "--since",
        default=None,
        help="window start, ISO 8601 (default: last sync minus 10 minutes; 72 hours back at the first run)",
    )
    confirmed = commands.add_parser("confirmed", help="record the result of a confirmation")
    confirmed.add_argument("--coord-dir", default=argparse.SUPPRESS)
    confirmed.add_argument("--issue", type=requests.positive_int, required=True)
    confirmed.add_argument("--item", type=requests.positive_int, default=None)
    confirmed.add_argument("--result", choices=("pass", "fail", "drop"), required=True)
    confirmed.add_argument("--note", required=True)
    later = commands.add_parser("later", help="move an open confirmation's due time")
    later.add_argument("--coord-dir", default=argparse.SUPPRESS)
    later.add_argument("--issue", type=requests.positive_int, required=True)
    later.add_argument("--item", type=requests.positive_int, required=True)
    later.add_argument("--by", required=True, help="<N>h or <N>d, counted from now")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.decisions < 0:
        parser.error("--decisions must be zero or more")
    coord = Path(args.coord_dir) if args.coord_dir else coordfile.default_coord_dir(Path.cwd())
    if args.command == "sync":
        return sync_command(args, coord)
    if args.command == "confirmed":
        return confirmed_command(args, coord)
    if args.command == "later":
        return later_command(args, coord)
    for line in ledger_lines(coord, args.decisions):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
