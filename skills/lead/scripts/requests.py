#!/usr/bin/env python3
"""Write the lead's record of what the Owner asked for to requests.json (format v1, issue #691).

The dashboard reads this file; the lead never writes its JSON by hand. Every
write validates the whole document, then replaces the file atomically. The
shared parts (coordination directory, lead name and pane, file reading, atomic
writes) live in coordfile.py, which questions.py also uses.

Exit codes: 0 done; 1 the existing file cannot be read (only --reset starts
over); 2 bad input, unknown id, or failed validation (the file is untouched).
`check` is read only: exit 0 and `ok: <N> 条` when every record is valid, exit 1
and one `bad:` line per problem otherwise.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys
from typing import Any

import coldread
from coordfile import (
    ArchiveError,
    UnreadableError,
    UsageError,
    add_common_options,
    default_coord_dir,
    herdr_agent_name,
    is_aware_timestamp,
    now_iso,
    read_archive,
    read_document,
    resolve_pane,
    write_document,
)

FORMAT_VERSION = 1
FILE_NAME = "requests.json"
ARCHIVE_NAME = "requests-archive.jsonl"
STATES = ("done", "doing", "queued", "waiting_owner", "unplanned", "declined", "handed_off")
ORIGINS = ("owner", "lead")
OPEN_STATES = ("doing", "queued", "waiting_owner", "unplanned")
ENDED_STATES = ("done", "declined", "handed_off")
ENDED_KEEP = 50
# Optional text fields for the board (issue #710), in characters. A record without
# them is an older one and stays valid; the board shows what it can from said.
TITLE_LIMIT = 24
NOW_LIMIT = 60
NEXT_LIMIT = 40
TEXT_LIMITS = {"title": TITLE_LIMIT, "now": NOW_LIMIT, "next": NEXT_LIMIT}
BOARD_SHOWS = "这些看板会自己显示，这里不写。"
# Issue numbers such as #123 are shown by the board from the issue itself.
ISSUE_REF = re.compile(r"#\d")
# Herdr pane numbers such as w7:pQW or wP:pM4, or hc terminal IDs such as t1 or t1b.
PANE_REF = re.compile(r"(?<![0-9A-Za-z])(?:w[0-9A-Za-z]+:p[0-9A-Za-z]+|t\d+[0-9a-z]*)(?![0-9A-Za-z])")
# File paths (anything with a slash) and .md file names.
PATH_REF = re.compile(r"[\w.~-]*/[\w.~-]+|\.md(?![0-9A-Za-z])")
ID_NUMBER = re.compile(r"^R(\d+)$")
TOOK_OVER_RE = re.compile(r"^([^\s:]+):R(\d+)$")
# Words that say the work is not finished (issue #902). A request moves to done only
# when its did, result, and now carry none of them: a tail keeps it doing, a part
# given up is declined, and a part moved to another issue stays doing until that
# issue closes.
UNFINISHED_WORDS = ("尚未", "还没", "待做", "要时再提", "以后再", "一半")
# 未 or 没 plus a verb: 未做, 没复核, 未完成, and so on.
UNFINISHED_VERB = re.compile(r"[未没](?:做|改|实现|接|上线|复核|完成|处理)")
# 并入 … 计划 or 并入 … 再做, as in 并入评审计划的第二节; 「修复已并入本单一起合入」 is finished.
UNFINISHED_MERGED = re.compile(r"并入[^。；;\n]{0,24}?(?:计划|再做)")
DONE_HINT = "还有尾巴就保持 doing 并写清 now／next；放弃的部分用 declined 另记一条；挪到别的单的，写明单号后用 doing，直到那张单关掉。"
REQUEST_FIELDS = (
    "id",
    "said",
    "said_at",
    "did",
    "result",
    "state",
    "issues",
    "waiting_on",
    "reason",
    "updated_at",
)


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {text!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {text!r}")
    return value


def empty_document() -> dict[str, Any]:
    return {
        "version": FORMAT_VERSION,
        "updated_at": now_iso(),
        "lead": {"name": "", "pane": ""},
        "requests": [],
    }


def load_document(path: Path) -> dict[str, Any] | None:
    """Return the parsed document, or None when the file does not exist."""
    return read_document(path, FORMAT_VERSION, "requests")


def find_request(doc: dict[str, Any], rid: str) -> dict[str, Any]:
    for request in doc["requests"]:
        if request.get("id") == rid:
            return request
    raise UsageError(f"no request with id {rid!r}")


def next_id(doc: dict[str, Any]) -> str:
    """One more than the largest R<n> already in the file, starting at R1."""
    numbers = []
    for request in doc["requests"]:
        match = ID_NUMBER.match(str(request.get("id", "")))
        if match:
            numbers.append(int(match.group(1)))
    return f"R{max(numbers, default=0) + 1}"


def unfinished_word(text: str) -> str | None:
    """The first word or phrase in text that says the work is not finished, or None."""
    for word in UNFINISHED_WORDS:
        if word in text:
            return word
    for pattern in (UNFINISHED_VERB, UNFINISHED_MERGED):
        match = pattern.search(text)
        if match:
            return match.group(0)
    return None


def refuse_unfinished_done(*fields: tuple[str, str]) -> None:
    """Refuse to record a request as done while one of its texts says the work is not finished."""
    for field, text in fields:
        word = unfinished_word(text)
        if word is not None:
            raise UsageError(f"{field} 含「{word}」，这件事还没做完，不能记为 done。{DONE_HINT}")


def prune(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep every unfinished request and the ENDED_KEEP most recently ended ones; return the rows dropped."""
    ended = [r for r in doc["requests"] if r["state"] in ENDED_STATES]
    if len(ended) <= ENDED_KEEP:
        return []
    newest = sorted(
        ended,
        key=lambda r: datetime.fromisoformat(r["updated_at"]),
        reverse=True,
    )[:ENDED_KEEP]
    keep = {id(r) for r in newest}
    dropped = [r for r in doc["requests"] if r["state"] in ENDED_STATES and id(r) not in keep]
    doc["requests"] = [
        r for r in doc["requests"]
        if r["state"] not in ENDED_STATES or id(r) in keep
    ]
    return dropped


def validate(doc: dict[str, Any]) -> None:
    """Check the whole document; raise UsageError naming the first bad request and field."""
    check_header(doc)
    seen: set[str] = set()
    for index, r in enumerate(doc["requests"]):
        check_request(r, index, seen)


def document_problems(doc: dict[str, Any]) -> list[str]:
    """Every problem in the document as one message each; an empty list when it is valid.

    The header counts once, and each request reports its first problem; each one
    is caught here, so `check` lists every bad record in one run.
    """
    found: list[str] = []
    try:
        check_header(doc)
    except UsageError as exc:
        found.append(str(exc))
    seen: set[str] = set()
    for index, r in enumerate(doc["requests"]):
        try:
            check_request(r, index, seen)
        except UsageError as exc:
            found.append(str(exc))
    return found


def check_header(doc: dict[str, Any]) -> None:
    if doc.get("version") != FORMAT_VERSION:
        raise UsageError(f"version must be {FORMAT_VERSION}")
    if not is_aware_timestamp(doc.get("updated_at")):
        raise UsageError("updated_at must be an ISO 8601 timestamp with an offset")
    lead = doc.get("lead")
    if not isinstance(lead, dict) or not isinstance(lead.get("name"), str) \
            or not isinstance(lead.get("pane"), str):
        raise UsageError("lead must have string fields name and pane")


def check_request(r: dict[str, Any], index: int, seen: set[str]) -> None:
    """Check one request; raise UsageError naming it and the field at fault."""
    rid = r.get("id")
    label = f"request {rid!r}" if isinstance(rid, str) and rid.strip() else f"request #{index + 1}"

    def fail(field: str, why: str) -> None:
        raise UsageError(f"{label} field {field}: {why}")

    missing = [field for field in REQUEST_FIELDS if field not in r]
    if missing:
        fail(missing[0], "missing")
    if not isinstance(rid, str) or not rid.strip():
        fail("id", "must be a non-empty string")
    if rid in seen:
        fail("id", "duplicate id")
    seen.add(rid)

    said = r["said"]
    if not isinstance(said, str) or not said.strip():
        fail("said", "must be a non-empty string")
    if not is_aware_timestamp(r["said_at"]):
        fail("said_at", "must be an ISO 8601 timestamp with an offset")
    if not isinstance(r["did"], str):
        fail("did", "must be a string")
    if not isinstance(r["result"], str):
        fail("result", "must be a string")

    state = r["state"]
    if state not in STATES:
        fail("state", f"must be one of {', '.join(STATES)}")

    issues = r["issues"]
    if not isinstance(issues, list):
        fail("issues", "must be a list")
    for number in issues:
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            fail("issues", f"each issue must be a positive integer, got {number!r}")
    if len(set(issues)) != len(issues):
        fail("issues", "must not repeat an issue number")

    waiting_on = r["waiting_on"]
    if state == "queued":
        if not (isinstance(waiting_on, dict) and set(waiting_on) == {"issue"}
                and isinstance(waiting_on["issue"], int)
                and not isinstance(waiting_on["issue"], bool)
                and waiting_on["issue"] > 0):
            fail("waiting_on", "a queued request needs {\"issue\": <positive integer>}")
    elif state == "waiting_owner":
        if not (isinstance(waiting_on, dict) and set(waiting_on) == {"question"}
                and isinstance(waiting_on["question"], str)
                and waiting_on["question"].strip()):
            fail("waiting_on", "a waiting_owner request needs {\"question\": <non-empty string>}")
    elif waiting_on is not None:
        fail("waiting_on", "must be null unless the state is queued or waiting_owner")

    reason = r["reason"]
    if not isinstance(reason, str):
        fail("reason", "must be a string")
    if state in ("unplanned", "declined"):
        if not reason.strip():
            fail("reason", f"{state} request needs a reason")
    elif reason != "":
        fail("reason", "must be an empty string unless the state is unplanned or declined")

    # origin: optional, must be one of ORIGINS when present (null is invalid, matching lead_requests.py).
    if "origin" in r:
        origin = r["origin"]
        if not isinstance(origin, str) or origin not in ORIGINS:
            fail("origin", f"must be one of {', '.join(ORIGINS)}")

    # handed_to: required when handed_off, absent or null otherwise.
    handed_to = r.get("handed_to")
    if state == "handed_off":
        if not isinstance(handed_to, str) or not handed_to.strip():
            fail("handed_to", "handed_off request needs handed_to (the project name)")
    elif handed_to is not None:
        fail("handed_to", "must not be set unless the state is handed_off")

    # taken_from: optional object {project, id}.
    if "planned_count" in r:
        planned_count = r["planned_count"]
        if isinstance(planned_count, bool) or not isinstance(planned_count, int) or planned_count <= 0:
            fail("planned_count", "must be a positive integer")

    taken_from = r.get("taken_from")
    if taken_from is not None:
        if not isinstance(taken_from, dict):
            fail("taken_from", "must be an object")
        tf_project = taken_from.get("project")
        tf_id = taken_from.get("id")
        if not isinstance(tf_project, str) or not tf_project.strip():
            fail("taken_from", "must have a non-empty project")
        if not isinstance(tf_id, str) or not tf_id.strip():
            fail("taken_from", "must have a non-empty id")

    if state == "done":
        if not r["did"].strip():
            fail("did", "a done request needs what was done")
        if not r["result"].strip():
            fail("result", "a done request needs its result")

    for field, limit in TEXT_LIMITS.items():
        if field not in r:
            continue
        text = r[field]
        if not isinstance(text, str):
            fail(field, "必须是字符串")
        if field != "next" and not text.strip():
            fail(field, "不能为空")
        if len(text) > limit:
            fail(field, f"{len(text)} 字，超过上限 {limit} 字")
        problem = text_problem(text)
        if problem:
            fail(field, f"{problem}；{BOARD_SHOWS}")


def text_problem(text: str) -> str | None:
    """Why a board text cannot carry this text (an issue number, a Herdr pane, a path), or None."""
    if ISSUE_REF.search(text):
        return "含单号（#数字）"
    if PANE_REF.search(text):
        return "含 Herdr 窗格号"
    if PATH_REF.search(text):
        return "含文件路径或 .md 文件名"
    return None


def fit(field: str, text: str, rid: str, notes: list[str]) -> str:
    """Refuse a reference in what the lead wrote; otherwise cut text to its field's limit, noting the cut.

    The reference check runs on the text as written, so a reference past the cut point still refuses.
    A cut keeps the first limit-1 characters and an ellipsis, so the stored text is exactly the limit.
    """
    problem = text_problem(text)
    if problem:
        raise UsageError(f"{field} {problem}；{BOARD_SHOWS}")
    # Only newly written fields go through fit(); existing records stay untouched in validate/check_request.
    internal = coldread.record_text_problem(text, check_issue_ref=False)
    if internal:
        raise UsageError(f"{field} {internal}")
    limit = TEXT_LIMITS[field]
    if len(text) <= limit:
        return text
    cut = text[: limit - 1] + "…"
    notes.append(f"truncated: {rid} {field} {len(text)}→{limit} 字：「{cut}」")
    return cut


def required_text(flag: str, value: str) -> str:
    text = value.strip()
    if not text:
        raise UsageError(f"{flag} 不能为空")
    return text


def shown_title(request: dict[str, Any]) -> str:
    """The title; for an older record without one, the first characters of what the Owner said."""
    title = request.get("title")
    if isinstance(title, str) and title.strip():
        return " ".join(title.split())
    said = " ".join(str(request.get("said", "")).split())
    if len(said) > TITLE_LIMIT:
        return said[:TITLE_LIMIT] + "…"
    return said


def add_command(args: argparse.Namespace, doc: dict[str, Any], notes: list[str]) -> str:
    rid = args.id if args.id is not None else next_id(doc)
    if any(r.get("id") == rid for r in doc["requests"]):
        raise UsageError(f"request id {rid!r} already exists")
    issues: list[int] = []
    for number in args.issue:
        if number not in issues:
            issues.append(number)

    # --origin: validate value.
    origin = getattr(args, "origin", None)
    if origin is not None and origin not in ORIGINS:
        raise UsageError(f"--origin must be one of {', '.join(ORIGINS)}")

    # --planned-count: optional positive integer baseline.
    planned_count = getattr(args, "planned_count", None)
    if planned_count is not None:
        if isinstance(planned_count, bool) or not isinstance(planned_count, int) or planned_count <= 0:
            raise UsageError("--planned-count must be a positive integer")

    # --took-over: validate shape <project>:R<n>.
    took_over = getattr(args, "took_over", None)
    taken_from: dict[str, str] | None = None
    if took_over is not None:
        m = TOOK_OVER_RE.match(took_over)
        if not m:
            raise UsageError(f"--took-over must be <project>:R<n>, got {took_over!r}")
        taken_from = {"project": m.group(1), "id": f"R{m.group(2)}"}

    # --handed-to: add and hand off in one step.
    raw_handed_to = getattr(args, "handed_to", None)
    handed_to = required_text("--handed-to", raw_handed_to) if raw_handed_to is not None else None

    if handed_to is not None:
        if args.state is not None and args.state != "handed_off":
            raise UsageError("--handed-to 不能和别的 --state 一起用")
        state = "handed_off"
    else:
        state = args.state or ("doing" if issues else "unplanned")

    title = fit("title", required_text("--title", args.title), rid, notes)
    now = fit("now", required_text("--now", args.now), rid, notes)
    next_text = fit("next", (args.next or "").strip(), rid, notes) if handed_to is None else ""
    record: dict[str, Any] = {
        "id": rid,
        "said": args.said,
        "said_at": args.said_at if args.said_at is not None else now_iso(),
        "did": "",
        "result": "",
        "state": state,
        "issues": issues,
        "waiting_on": None,
        "reason": args.reason or "",
        "updated_at": now_iso(),
        "title": title,
        "now": now,
        "next": next_text,
    }
    if origin == "lead":
        record["origin"] = origin
    if planned_count is not None:
        record["planned_count"] = planned_count
    if handed_to is not None:
        record["handed_to"] = handed_to
    if taken_from is not None:
        record["taken_from"] = taken_from
    doc["requests"].append(record)
    return rid


def ensure_owned(request: dict[str, Any]) -> None:
    """Refuse mutating a request that has already been handed off to another lead."""
    if request["state"] == "handed_off":
        handed_to = request.get("handed_to", "?")
        raise UsageError(f"已转给 {handed_to} 领队")


def update_command(args: argparse.Namespace, doc: dict[str, Any], notes: list[str]) -> str:
    request = find_request(doc, args.id)
    rid = request["id"]
    ensure_owned(request)
    if args.state == "handed_off":
        raise UsageError("转给别的项目请用 handoff --id <R> --to <项目名> --now \"...\"")
    becomes_done = args.state == "done" and request["state"] != "done"
    if args.state is not None and args.state != request["state"]:
        # Every state change needs the one-line status that goes with it.
        if args.now is None:
            raise UsageError("改状态时必须同时带 --now（一句现状）")
        # A state change drops what the old state needed; explicit values below win.
        request["state"] = args.state
        request["waiting_on"] = None
        request["reason"] = ""
    if args.did is not None:
        request["did"] = args.did
    if args.result is not None:
        request["result"] = args.result
    for number in args.issue:
        if number not in request["issues"]:
            request["issues"].append(number)
    if args.waiting_issue is not None:
        request["waiting_on"] = {"issue": args.waiting_issue}
    if args.waiting_question is not None:
        request["waiting_on"] = {"question": args.waiting_question}
    if args.reason is not None:
        request["reason"] = args.reason
    if args.title is not None:
        request["title"] = fit("title", required_text("--title", args.title), rid, notes)
    if args.now is not None:
        request["now"] = fit("now", required_text("--now", args.now), rid, notes)
    if args.next is not None:
        request["next"] = fit("next", args.next.strip(), rid, notes)
    planned_count = getattr(args, "planned_count", None)
    if planned_count is not None:
        if isinstance(planned_count, bool) or not isinstance(planned_count, int) or planned_count <= 0:
            raise UsageError("--planned-count must be a positive integer")
        request["planned_count"] = planned_count
    if request["state"] in ENDED_STATES:
        request["next"] = ""
    if becomes_done:
        # The final record: a result written by an earlier update counts too.
        refuse_unfinished_done(("did", request["did"]), ("result", request["result"]), ("now", args.now))
    request["updated_at"] = now_iso()
    return f"{request['id']} {request['state']}"


def handoff_command(args: argparse.Namespace, doc: dict[str, Any], notes: list[str]) -> str:
    request = find_request(doc, args.id)
    ensure_owned(request)
    if args.now is None:
        raise UsageError("handoff 必须带 --now（一句现状）")
    request["state"] = "handed_off"
    request["handed_to"] = required_text("--to", args.to)
    request["now"] = fit("now", required_text("--now", args.now), request["id"], notes)
    request["next"] = ""
    request["waiting_on"] = None
    request["reason"] = ""
    request["updated_at"] = now_iso()
    return f"{request['id']} handed_off"


def done_command(args: argparse.Namespace, doc: dict[str, Any], notes: list[str]) -> str:
    request = find_request(doc, args.id)
    ensure_owned(request)
    refuse_unfinished_done(("did", args.did), ("result", args.result), ("now", args.now))
    request["state"] = "done"
    request["did"] = args.did
    request["result"] = args.result
    request["now"] = fit("now", required_text("--now", args.now), request["id"], notes)
    request["next"] = ""
    request["waiting_on"] = None
    request["reason"] = ""
    request["updated_at"] = now_iso()
    return f"{request['id']} done"


def stamp_command(args: argparse.Namespace, doc: dict[str, Any], notes: list[str]) -> str:
    return "stamped"


def write_command(args: argparse.Namespace, path: Path) -> str:
    try:
        doc = load_document(path)
    except UnreadableError:
        if not args.reset:
            raise
        doc = None
    if doc is None:
        doc = empty_document()

    pane = resolve_pane(args.pane)
    name = args.name if args.name is not None else herdr_agent_name(pane)
    doc["lead"] = {"name": name, "pane": pane}
    doc["updated_at"] = now_iso()

    actions = {
        "add": add_command,
        "update": update_command,
        "done": done_command,
        "handoff": handoff_command,
        "stamp": stamp_command,
    }
    notes: list[str] = []
    summary = actions[args.command](args, doc, notes)
    dropped = prune(doc) if args.command != "stamp" else []
    validate(doc)
    # Validate the document as it will be read back from the file, so the
    # file is replaced only with content that reads back valid.
    written = json.loads(json.dumps(doc, ensure_ascii=False, indent=2))
    validate(written)
    write_document(path, written, prefix=".requests-", archive=path.with_name(ARCHIVE_NAME), dropped=dropped)
    for note in notes:
        print(note)
    return summary


def request_line(r: dict[str, Any]) -> str:
    now = " ".join(str(r.get("now") or "").split()) or "-"
    return f"{r.get('id')}\t{r.get('state')}\t{shown_title(r)}\t{now}"


def list_command(args: argparse.Namespace, path: Path) -> str:
    doc = load_document(path)
    requests = doc["requests"] if doc is not None else []
    if not args.all:
        requests = [r for r in requests if r.get("state") in OPEN_STATES]
    lines = [request_line(r) for r in requests]
    if args.archived:
        lines += [request_line(r) for r in read_archive(path.with_name(ARCHIVE_NAME))]
    return "\n".join(lines) if lines else "(none)"


def check_command(path: Path) -> int:
    """Print every problem in the file as a `bad:` line; read only, never writes."""
    try:
        doc = load_document(path)
    except UnreadableError as exc:
        print(f"bad: file {exc}")
        return 1
    if doc is None:
        print("ok: 0 条（还没有文件）")
        return 0
    found = document_problems(doc)
    if found:
        for problem in found:
            print(f"bad: {problem}")
        return 1
    print(f"ok: {len(doc['requests'])} 条")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Write the lead's requests to requests.json.")
    add_common_options(parser, None)
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    add_common_options(common, argparse.SUPPRESS)

    writer = argparse.ArgumentParser(add_help=False, parents=[common])
    writer.add_argument(
        "--reset",
        action="store_true",
        help="start from an empty document when the existing file cannot be read",
    )

    add = sub.add_parser("add", parents=[writer], help="record a new request and print its id")
    add.add_argument("--said", required=True, help="the Owner's words, verbatim")
    add.add_argument("--id", help="request id (default: the next R<n>)")
    add.add_argument("--said-at", help="when the Owner said it, ISO 8601 with offset (default: now)")
    add.add_argument("--state", choices=STATES, help="default: doing with --issue, else unplanned")
    add.add_argument("--issue", action="append", default=[], type=positive_int, metavar="N")
    add.add_argument("--reason", help="required for unplanned and declined")
    add.add_argument("--title", required=True, help="one line naming the request, 24 characters at most")
    add.add_argument("--now", required=True, help="one line on where it stands, 60 characters at most")
    add.add_argument("--next", help="what happens next, 40 characters at most")
    add.add_argument("--origin", choices=ORIGINS, help="who raised it: owner (default, not written) or lead")
    add.add_argument("--planned-count", type=positive_int, default=None, metavar="N",
                     help="planned issue count baseline for expansion checks (positive integer)")
    add.add_argument("--handed-to", dest="handed_to", metavar="PROJECT",
                     help="hand off to another project's lead in one step")
    add.add_argument("--took-over", dest="took_over", metavar="PROJECT:R<n>",
                     help="take over a record from another project's lead, format: <project>:R<n>")

    update = sub.add_parser("update", parents=[writer], help="change the given fields of one request")
    update.add_argument("--id", required=True)
    update.add_argument("--did")
    update.add_argument("--result")
    update.add_argument("--state", choices=STATES, help="a change needs --now")
    update.add_argument("--issue", action="append", default=[], type=positive_int, metavar="N",
                        help="add an issue (repeatable; never replaces)")
    waiting = update.add_mutually_exclusive_group()
    waiting.add_argument("--waiting-issue", type=positive_int, metavar="N")
    waiting.add_argument("--waiting-question", metavar="QUESTION_ID")
    update.add_argument("--reason")
    update.add_argument("--title", help="one line naming the request, 24 characters at most")
    update.add_argument("--now", help="one line on where it stands, 60 characters at most")
    update.add_argument("--next", help="what happens next, 40 characters at most; empty clears it")
    update.add_argument("--planned-count", type=positive_int, default=None, metavar="N",
                        help="planned issue count baseline for expansion checks (positive integer)")

    done = sub.add_parser("done", parents=[writer], help="mark a request done")
    done.add_argument("--id", required=True)
    done.add_argument("--did", required=True)
    done.add_argument("--result", required=True)
    done.add_argument("--now", required=True, help="one line on how it ended, 60 characters at most")

    handoff = sub.add_parser("handoff", parents=[writer], help="hand a request off to another project's lead")
    handoff.add_argument("--id", required=True)
    handoff.add_argument("--to", required=True, metavar="PROJECT", help="the project to hand off to")
    handoff.add_argument("--now", help="one line on how it was handed off, 60 characters at most")

    listing = sub.add_parser("list", parents=[common], help="print requests (read only)")
    listing.add_argument("--all", action="store_true", help="include done, declined, and handed_off requests")
    listing.add_argument("--archived", action="store_true",
                         help="also print the requests pruned from requests.json (requests-archive.jsonl)")

    sub.add_parser("check", parents=[common],
                   help="list every bad record in the file (read only)")

    sub.add_parser("stamp", parents=[writer], help="make this lead the one recorded in the file")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    coord = Path(args.coord_dir) if args.coord_dir else default_coord_dir(Path.cwd())
    path = coord / FILE_NAME
    try:
        if args.command == "list":
            print(list_command(args, path))
            return 0
        if args.command == "check":
            return check_command(path)
        summary = write_command(args, path)
    except UsageError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    except ArchiveError as exc:
        sys.stderr.write(f"requests.py: {exc}; requests.json is unchanged\n")
        return 1
    except UnreadableError as exc:
        sys.stderr.write(f"requests.py: {exc}; pass --reset to start over\n")
        return 1
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
