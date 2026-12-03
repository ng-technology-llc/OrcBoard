"""Read the lead's `questions.json`: the questions the lead has asked the Owner.

The format is written up in docs/lead-questions-file.md. This module only reads
and checks the file, and turns the open questions into answer-card data. It has
no clock, no subprocess and no global state. `load` is the only function that
touches the disk.

A file is either fully valid or fully rejected: a bad question makes the whole
file unreadable, so the Owner never sees a partial list and thinks nothing is
pending.
"""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path


VERSION = 1
REPLY_KINDS = ("choice", "text", "fixed")
# 题头标签（卡顶）的字数上限；超过就整个文件读不懂，和其它字段一样
HEADER_MAX = 12
STATUSES = ("open", "answered", "withdrawn")
# A lone one of these, once the ends are stripped, means 按建议 when the question has one.
OK_WORDS = frozenset({"ok", "OK", "好", "好的", "可以", "行", "同意"})
_FILE_OPTION_REPLY = re.compile(r"^选\s*(\S+?)\s*[：:]\s*(.*\S)\s*$")


@dataclass
class Parsed:
    """A checked file: its questions in file order, plus the header fields."""

    questions: list = field(default_factory=list)
    lead: dict | None = None
    updated_at: str | None = None


class _Unreadable(Exception):
    """Raised inside `parse` with the one-sentence reason to show the Owner."""


def parse(text):
    """Check the file's text. Returns `(Parsed, error)`; `error` is None when valid.

    On error the `Parsed` has no questions.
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


def bare_ok(text):
    """The ok-word when `text` is only that word plus surrounding space and punctuation.

    Returns the word, or None. Internal punctuation stays, so 「ok，但先别动」 is not a match.
    Case is kept: 「Ok」 is not 「ok」.
    """
    value = str(text or "").strip()
    while value and _ok_edge(value[0]):
        value = value[1:]
    while value and _ok_edge(value[-1]):
        value = value[:-1]
    value = value.strip()
    if value in OK_WORDS:
        return value
    return None


def option_send_text(reply, ask):
    """The reply as the lead reads it.

    A file card's own choice option `选 <key>：<label>` goes out as `<key>（<label>）`.
    Anything else, including text the Owner wrote, stays as it is.
    """
    text = str(reply or "").strip()
    if not isinstance(ask, dict) or ask.get("source") != "file":
        return text
    options = ask.get("options")
    if not isinstance(options, list):
        return text
    owned = any(
        isinstance(option, dict) and str(option.get("reply") or "").strip() == text
        for option in options
    )
    if not owned:
        return text
    match = _FILE_OPTION_REPLY.match(text)
    if not match:
        return text
    return f"{match.group(1)}（{match.group(2)}）"


def answer_outdated(record, card):
    """Whether the lead rewrote this question after the answer in `record` went out (#595).

    Both sides need a fingerprint: an answer kept before fingerprints existed counts as unchanged.
    """
    if not isinstance(record, dict) or not isinstance(card, dict):
        return False
    sent = str(record.get("fingerprint") or "")
    now = str(card.get("fingerprint") or "")
    return bool(sent and now and sent != now)


def reply_answers(record, card):
    """Whether the reply kept in `record` answers `card`, by rule (#692).

    A chosen option, an ok-word, text that names an option (its key, 「选 <key>」, its label or the line the option
    sends), and any reply to a question with no options all answer it. Anything else, such as a new request,
    does not: the lead may still be waiting on the Owner.
    """
    if not isinstance(record, dict) or not isinstance(card, dict):
        return True
    if "option" in record:
        return True
    options = [o for o in (card.get("options") or []) if isinstance(o, dict)]
    if not options:
        return True
    text = _bare(record.get("reply") or record.get("text") or record.get("answer"))
    if not text or bare_ok(text) is not None:
        return True
    names = set()
    for option in options:
        key = _bare(option.get("label"))
        reply = str(option.get("reply") or "").strip()
        names.update({key, _bare(reply), _bare(option_send_text(reply, card))})
        match = _FILE_OPTION_REPLY.match(reply)
        if match:
            names.update({_bare(match.group(1)), _bare(match.group(2)), _bare("选" + match.group(1))})
    names.discard("")
    folded = text.casefold()
    return any(folded == name.casefold() or folded == ("选" + name).casefold() for name in names)


def _bare(value):
    """`value` without surrounding space and punctuation, and without spaces inside 「选 A」."""
    text = str(value or "").strip()
    while text and _ok_edge(text[0]):
        text = text[1:]
    while text and _ok_edge(text[-1]):
        text = text[:-1]
    return re.sub(r"^选\s+", "选", text.strip())


def _fingerprint(q):
    """What the Owner answered: title, body, reply kind and options. Times, status and the answer are left out."""
    shown = [
        q["title"].strip(),
        q["body"].strip(),
        q["reply"],
        [[o["key"], o["label"].strip(), o["detail"].strip()] for o in q["options"]],
    ]
    text = json.dumps(shown, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _ok_edge(ch):
    if ch.isspace():
        return True
    return unicodedata.category(ch)[:1] in ("P", "S")


def cards(parsed):
    """Answer-card data for the open questions, in file order.

    Each card has the same keys as the cards the board builds from replies, so
    the desk can show either kind.
    """
    if parsed is None:
        return []
    return [_card(q) for q in parsed.questions if q["status"] == "open"]


def _check_file(data):
    if not isinstance(data, dict):
        raise _Unreadable("顶层必须是一个 JSON 对象")
    if "version" not in data:
        raise _Unreadable("缺 version")
    version = data["version"]
    if type(version) is not int or version != VERSION:
        raise _Unreadable(f"版本 {json.dumps(version, ensure_ascii=False)} 不认识")
    raw_questions = data.get("questions")
    if not isinstance(raw_questions, list):
        raise _Unreadable("questions 必须是列表")

    questions = []
    seen = set()
    for index, raw in enumerate(raw_questions, start=1):
        question = _check_question(raw, index)
        if question["id"] in seen:
            raise _Unreadable(f"id {question['id']} 重复")
        seen.add(question["id"])
        questions.append(question)

    lead = data.get("lead")
    updated_at = data.get("updated_at")
    return Parsed(
        questions=questions,
        lead=lead if isinstance(lead, dict) else None,
        updated_at=updated_at if isinstance(updated_at, str) else None,
    )


def _check_question(raw, index):
    if not isinstance(raw, dict):
        raise _Unreadable(f"第 {index} 道题不是对象")
    qid = _required_text(raw, "id", f"第 {index} 道题")
    title = _required_text(raw, "title", qid)
    reply = _required_text(raw, "reply", qid)
    if reply not in REPLY_KINDS:
        raise _Unreadable(f"{qid} 的 reply 只能是 choice、text 或 fixed，不是 {json.dumps(reply, ensure_ascii=False)}")
    status = _required_text(raw, "status", qid)
    if status not in STATUSES:
        raise _Unreadable(f"{qid} 的 status 只能是 open、answered 或 withdrawn，不是 {json.dumps(status, ensure_ascii=False)}")

    header = _optional_header(raw, qid)
    body = _optional_text(raw, "body", qid)
    reason = _optional_text(raw, "reason", qid)
    options = _check_options(raw.get("options"), qid)

    if reply == "choice" and len(options) < 2:
        raise _Unreadable(f"{qid} 是 choice，至少要两个选项")
    if reply == "fixed" and len(options) != 1:
        raise _Unreadable(f"{qid} 是 fixed，只能有一个选项")
    if reply == "text" and options:
        raise _Unreadable(f"{qid} 是 text，不能有选项")

    recommended = raw.get("recommended")
    if recommended is not None and recommended not in [o["key"] for o in options]:
        raise _Unreadable(f"{qid} 的推荐 {json.dumps(recommended, ensure_ascii=False)} 不是它的选项")

    asked_at = raw.get("asked_at")
    return {
        "id": qid,
        "title": title,
        "header": header,
        "body": body,
        "reply": reply,
        "options": options,
        "recommended": recommended,
        "reason": reason,
        "asked_at": asked_at if isinstance(asked_at, str) else None,
        "status": status,
    }


def _check_options(raw, qid):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _Unreadable(f"{qid} 的 options 必须是列表")
    options = []
    keys = set()
    for item in raw:
        if not isinstance(item, dict):
            raise _Unreadable(f"{qid} 的选项必须是对象")
        key = _required_text(item, "key", f"{qid} 的选项")
        label = _required_text(item, "label", f"{qid} 的选项 {key}")
        if key in keys:
            raise _Unreadable(f"{qid} 的选项 key {key} 重复")
        keys.add(key)
        options.append({
            "key": key,
            "label": label,
            "detail": _optional_text(item, "detail", f"{qid} 的选项 {key}"),
        })
    return options


def _optional_header(raw, qid):
    """The optional card-top label. Missing or null is an empty string; longer than HEADER_MAX is unreadable."""
    text = _optional_text(raw, "header", qid).strip()
    if len(text) > HEADER_MAX:
        raise _Unreadable(f"{qid} 的 header 超过 {HEADER_MAX} 个字（{len(text)} 个）")
    return text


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
        raise _Unreadable(f"{where}的 {key} 必须是字符串")
    return value


def _card(q):
    qid = q["id"]
    options = q["options"]
    if q["reply"] == "choice":
        # label 仍是选项的字母（回答按它认）；name、detail 给卡面写全文和说明
        card_options = [
            {
                "label": o["key"],
                "reply": f"选 {o['key']}：{o['label']}",
                "name": o["label"],
                "detail": o["detail"],
            }
            for o in options
        ]
    elif q["reply"] == "fixed":
        card_options = [{"label": options[0]["label"], "reply": options[0]["label"]}]
    else:
        card_options = []

    recommended = None
    recommend = ""
    if q["recommended"] is not None:
        keys = [o["key"] for o in options]
        recommended = keys.index(q["recommended"])
        recommend = f"推荐 {q['recommended']}"
        if q["reason"].strip():
            recommend += f"。理由：{q['reason']}"

    return {
        "question": _question_text(q),
        "recommend": recommend,
        "recommend_reason": "",
        "pro": "",
        "con": "",
        "kind": "input" if q["reply"] == "text" else "choice",
        "options": card_options,
        "recommended": recommended,
        "from_at": q["asked_at"],
        "q": qid,
        "title": q["title"],
        "header": q["header"],
        "ask_id": f"file:{qid}",
        "card_key": f"file:{qid}",
        "answered": False,
        "source": "file",
        "fingerprint": _fingerprint(q),
    }


def _question_text(q):
    parts = [q["title"]]
    if q["body"].strip():
        parts.append(q["body"])
    if q["reply"] == "choice":
        lines = []
        for option in q["options"]:
            line = f"- {option['key']}. {option['label']}"
            if option["detail"].strip():
                line += f"：{option['detail']}"
            lines.append(line)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)
