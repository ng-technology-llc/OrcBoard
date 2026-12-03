"""Read the lead's `requests.json`: the things the Owner asked the lead to do.

The format is written up in docs/lead-requests-file.md. This module only reads
and checks the file, and turns each request into a row the board can show. It
has no clock, no subprocess and no global state. `load` is the only function
that touches the disk.

A file is either fully valid or fully rejected: one bad request makes the whole
file unreadable, so the Owner never sees a partial list and thinks a request is
missing or finished when it is not.

The optional `title`, `now` and `next` fields (#465) are the exception: a bad one
spoils only its own row (`field_error` says why), and the rest of the file is read.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path


VERSION = 1
STATES = ("done", "doing", "queued", "waiting_owner", "unplanned", "declined", "handed_off")
ORIGINS = ("owner", "lead")  # copy-ok: 接口字段值
# States that must say why: the board shows the reason in place of a result.
REASON_LABELS = {"unplanned": "还没安排", "declined": "不做"}
# The optional sentences the board shows, with their length limits in characters (docs/lead-requests-file.md).
NOTE_LIMITS = {"title": 24, "now": 60, "next": 40}


@dataclass
class Parsed:
    """A checked file: its requests in file order, plus the header fields."""

    requests: list = field(default_factory=list)
    lead: dict | None = None
    updated_at: str | None = None


class _Unreadable(Exception):
    """Raised inside `parse` with the one-sentence reason to show the Owner."""


def parse(text):
    """Check the file's text. Returns `(Parsed, error)`; `error` is None when valid.

    On error the `Parsed` has no requests.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return Parsed(), "不是合法的 JSON"
    try:
        return _check_file(data), None
    except _Unreadable as exc:
        return Parsed(), str(exc)


def load(path):
    """Read and check the file at `path`.

    Returns `(None, None)` when the file does not exist: this project does not
    use the file yet. Otherwise returns `parse`'s result, and a read error is
    reported as the reason.
    """
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return Parsed(), f"读不了文件：{exc.strerror or exc}"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return Parsed(), "不是合法的 UTF-8 文本"
    return parse(text)


def rows(parsed):
    """One board row per request, in file order.

    `group` is the state itself: the board groups rows by state, so the two
    names line up one to one.
    """
    if parsed is None:
        return []
    return [_row(r) for r in parsed.requests]


def _check_file(data):
    if not isinstance(data, dict):
        raise _Unreadable("顶层必须是一个 JSON 对象")
    if "version" not in data:
        raise _Unreadable("缺 version")
    version = data["version"]
    if type(version) is not int or version != VERSION:
        raise _Unreadable(f"版本 {json.dumps(version, ensure_ascii=False)} 不认识")
    raw_requests = data.get("requests")
    if not isinstance(raw_requests, list):
        raise _Unreadable("requests 必须是列表")

    requests = []
    seen = set()
    for index, raw in enumerate(raw_requests, start=1):
        request = _check_request(raw, index)
        if request["id"] in seen:
            raise _Unreadable(f"id {request['id']} 重复")
        seen.add(request["id"])
        requests.append(request)

    lead = data.get("lead")
    updated_at = data.get("updated_at")
    return Parsed(
        requests=requests,
        lead=lead if isinstance(lead, dict) else None,
        updated_at=updated_at if isinstance(updated_at, str) else None,
    )


def _check_request(raw, index):
    if not isinstance(raw, dict):
        raise _Unreadable(f"第 {index} 条不是对象")
    rid = _required_text(raw, "id", f"第 {index} 条")
    said = _required_text(raw, "said", rid)
    said_at = _required_text(raw, "said_at", rid)
    state = _required_text(raw, "state", rid)
    if state not in STATES:
        raise _Unreadable(f"{rid} 的状态 {state} 不认识")

    origin = _check_origin(raw, rid)
    did = _optional_text(raw, "did", rid)
    result = _optional_text(raw, "result", rid)
    reason = _optional_text(raw, "reason", rid)
    if state in REASON_LABELS and not reason.strip():
        raise _Unreadable(f"{rid} 是「{REASON_LABELS[state]}」，却没写原因")
    handed_to = _check_handed_to(raw, state, rid)
    issues = _check_issues(raw.get("issues"), rid)
    waiting_issue, waiting_question = _check_waiting(raw.get("waiting_on"), state, rid)
    notes, field_error = _check_notes(raw, rid)

    return {
        "id": rid,
        "origin": origin,
        "said": said,
        "said_at": said_at,
        "did": did,
        "result": result,
        "state": state,
        "handed_to": handed_to,
        "issues": issues,
        "waiting_issue": waiting_issue,
        "waiting_question": waiting_question,
        "reason": reason,
        "title": notes["title"],
        "now": notes["now"],
        "next": notes["next"],
        "updated_at": notes["updated_at"],
        "taken_from": notes["taken_from"],
        "field_error": field_error,
    }


def _check_notes(raw, rid):
    """The optional sentences and the row's own updated_at (#465). Returns `(values, error)`.

    A value that is missing or blank reads as None. A value that is not text, or is over its limit, reads as None and
    the row carries one sentence of `error`; nothing else in the file is affected.
    """
    values = {}
    problems = []
    for key, limit in NOTE_LIMITS.items():
        text = _note_text(raw.get(key), key, limit, problems)
        values[key] = text
    updated = raw.get("updated_at")
    if updated is not None and not isinstance(updated, str):
        problems.append("updated_at 必须是字符串")
        updated = None
    values["updated_at"] = updated if updated and updated.strip() else None
    values["taken_from"] = _check_taken_from(raw.get("taken_from"), problems)
    error = f"{rid} 的 " + "；".join(problems) if problems else None
    return values, error


def _check_origin(raw, rid):
    if "origin" not in raw:
        return "owner"
    val = raw["origin"]
    if not isinstance(val, str) or val not in ORIGINS:
        raise _Unreadable(f"{rid} 的 origin 必须是 owner 或 lead")  # copy-ok: 接口字段值
    return val


def _check_handed_to(raw, state, rid):
    val = raw.get("handed_to")
    if state == "handed_off":
        if not isinstance(val, str) or not val.strip():
            raise _Unreadable(f"{rid} 是已转出的状态，却未填写转给哪个项目")
        return val.strip()
    if val is None:
        return None
    if not isinstance(val, str):
        raise _Unreadable(f"{rid} 的 handed_to 必须是字符串")
    return val.strip() or None


def _check_taken_from(raw_val, problems):
    if raw_val is None:
        return None
    if not isinstance(raw_val, dict):
        problems.append("taken_from 必须是对象")
        return None
    project = raw_val.get("project")
    tid = raw_val.get("id")
    if (
        not isinstance(project, str)
        or not project.strip()
        or not isinstance(tid, str)
        or not tid.strip()
    ):
        problems.append("taken_from 必须含非空 project 和 id")
        return None
    return {"project": project.strip(), "id": tid.strip()}


def _note_text(value, key, limit, problems):
    if value is None:
        return None
    if not isinstance(value, str):
        problems.append(f"{key} 必须是字符串")
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) > limit:
        problems.append(f"{key} 超过 {limit} 字")
        return None
    return text


def _check_issues(raw, rid):
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(_is_issue_number(n) for n in raw):
        raise _Unreadable(f"{rid} 的 issues 必须是正整数的列表")
    return list(raw)


def _check_waiting(raw, state, rid):
    """Returns `(waiting_issue, waiting_question)`; the other states wait on nothing."""
    if state == "queued":
        issue = raw.get("issue") if isinstance(raw, dict) else None
        if not _is_issue_number(issue):
            raise _Unreadable(f"{rid} 是排队状态，却没写在等哪张单")
        return issue, None
    if state == "waiting_owner":
        question = raw.get("question") if isinstance(raw, dict) else None
        if not isinstance(question, str) or not question.strip():
            raise _Unreadable(f"{rid} 是等你回答的状态，却没写在等哪道题")
        return None, question
    return None, None


def _is_issue_number(value):
    return type(value) is int and value > 0


def _required_text(raw, key, where):
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _Unreadable(f"{where}缺 {key}")
    return value


def _optional_text(raw, key, where):
    value = raw.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _Unreadable(f"{where} 的 {key} 必须是字符串")
    return value


def _row(r):
    return {
        "id": r["id"],
        "origin": r["origin"],
        "said": r["said"],
        "said_at": r["said_at"],
        "did": r["did"],
        "result": r["result"],
        "state": r["state"],
        "handed_to": r["handed_to"],
        "issues": list(r["issues"]),
        "waiting_issue": r["waiting_issue"],
        "waiting_question": r["waiting_question"],
        "reason": r["reason"],
        "title": r["title"],
        "now": r["now"],
        "next": r["next"],
        "updated_at": r["updated_at"],
        "taken_from": dict(r["taken_from"]) if r["taken_from"] else None,
        "field_error": r["field_error"],
        "group": r["state"],
        "source": "file",
    }
