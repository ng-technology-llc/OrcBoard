#!/usr/bin/env python3
"""Write the lead's questions for the Owner to questions.json (format v1, issue #677).

The dashboard reads this file; the lead never writes its JSON by hand. Every
write validates the whole document, then replaces the file atomically. The
shared parts (coordination directory, lead name and pane, file reading, atomic
writes) live in coordfile.py.

Exit codes: 0 done; 1 the existing file cannot be read (only --reset starts
over); 2 bad input, unknown id, or failed validation (the file is untouched).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

import coldread
from coordfile import (
    ArchiveError,
    UnreadableError,
    UsageError,
    add_common_options,
    check_contract,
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
FILE_NAME = "questions.json"
ARCHIVE_NAME = "questions-archive.jsonl"
DECISIONS_FILE = "decisions.md"
ROLES_FILE = Path(__file__).resolve().parent.parent / "roles.json"
LAY_READER_ENV = "LEAD_LAY_READER_BIN"
LAY_READER_TIMEOUT_SECONDS = 60
REQUESTS_SCRIPT = Path(__file__).resolve().parent / "requests.py"
REQUESTS_FILE_NAME = "requests.json"
REQUESTS_FORMAT_VERSION = 1
ANSWERED_REQUEST_NOW = "你已回答，按答复在做"
WITHDRAWN_REQUEST_NOW = "题已撤回，接着做"
REPLY_KINDS = ("choice", "text", "fixed")
STATUSES = ("open", "answered", "withdrawn")
ENDED_KEEP = 20
# Matches domain/catchup.py:_ask_advice first-clause cut (split on '，'/'；', strip trailing '。').
REASON_CLAUSE_LIMIT = 25
REASON_CLAUSE_HINT = "简报只显示理由的第一小句，请把最要紧的理由放在前 25 字"
QUESTION_FIELDS = (
    "id",
    "title",
    "body",
    "reply",
    "options",
    "recommended",
    "reason",
    "asked_at",
    "status",
    "answer",
    "answered_at",
)


def empty_document() -> dict[str, Any]:
    return {
        "version": FORMAT_VERSION,
        "updated_at": now_iso(),
        "lead": {"name": "", "pane": ""},
        "questions": [],
    }


def load_document(path: Path) -> dict[str, Any] | None:
    """Return the parsed document, or None when the file does not exist."""
    return read_document(path, FORMAT_VERSION, "questions")


def find_question(doc: dict[str, Any], qid: str) -> dict[str, Any]:
    for question in doc["questions"]:
        if question.get("id") == qid:
            return question
    raise UsageError(f"no question with id {qid!r}")


def move_to_end(doc: dict[str, Any], question: dict[str, Any]) -> None:
    """Keep the list in order of last status change, so pruning can use position."""
    doc["questions"].remove(question)
    doc["questions"].append(question)


def prune(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep every open question and the most recently ended ENDED_KEEP ones; return the questions dropped."""
    ended = [q for q in doc["questions"] if q["status"] != "open"]
    if len(ended) <= ENDED_KEEP:
        return []
    drop = {id(q) for q in ended[:-ENDED_KEEP]}
    dropped = [q for q in doc["questions"] if id(q) in drop]
    doc["questions"] = [q for q in doc["questions"] if id(q) not in drop]
    return dropped


def fix_title(text: str) -> str:
    """Full-width colons and no backticks, so the title is plain text on the board; the cut is reported."""
    return text.replace(":", "：").replace("`", "")


def parse_option(text: str) -> dict[str, str]:
    parts = text.split("|", 2)
    if len(parts) < 2:
        raise UsageError(f"--option needs 'key|label' or 'key|label|detail', got {text!r}")
    option = {"key": parts[0].strip(), "label": parts[1].strip()}
    if len(parts) == 3 and parts[2].strip():
        option["detail"] = parts[2].strip()
    return option


def bare_text(text: str) -> str:
    """The label without surrounding spaces and punctuation: `b.` -> `b`, `（A）` -> `A`."""
    return re.sub(r"^[\W_]+|[\W_]+$", "", text.strip())


def is_bare_mark(key: str, label: str) -> bool:
    """True when the button would show only a mark, not the option's words (issue #1560).

    A label that is one Latin letter or digit is a mark. A Latin key repeated as its
    own label (`fix|FIX`) is a mark too. A Chinese label, or a Chinese key repeated
    as its label (`继续|继续`), already shows the words, so it passes.
    """
    core = bare_text(label)
    if re.fullmatch(r"[A-Za-z0-9]", core):
        return True
    return re.fullmatch(r"[A-Za-z0-9]+", key) is not None and core.lower() == key.lower()


def check_recommendation(args: argparse.Namespace) -> None:
    """A choice question gives the lead's pick and why, or says it has no lean and why (issue #902)."""
    if args.no_recommendation is not None:
        if args.reply != "choice":
            raise UsageError("--no-recommendation 只用于选择题（--reply choice）")
        if args.recommended is not None or args.reason is not None:
            raise UsageError("--no-recommendation 不能和 --recommended、--reason 同时用")
        if not args.no_recommendation.strip():
            raise UsageError("--no-recommendation 的原因不能为空")
        return
    if args.reply != "choice":
        return
    if args.recommended is None or args.reason is None:
        raise UsageError(
            "选择题必须同时带 --recommended（推荐选项的键）和 --reason（理由）；"
            "确实没有倾向时改用 --no-recommendation \"<为什么>\""
        )
    if not args.reason.strip():
        raise UsageError("--reason 不能为空；确实没有倾向时改用 --no-recommendation \"<为什么>\"")


def check_record_text(field: str, text: str) -> None:
    """Refuse issue numbers or TALK.md internal words in newly written question fields."""
    problem = coldread.record_text_problem(text, check_issue_ref=True)
    if problem:
        raise UsageError(f"{field} {problem}")


def check_reason_clause_limit(reason: str) -> None:
    """Refuse --reason when its first clause exceeds the catch-up brief's 25-char limit."""
    normalized = re.sub(r"[\r\n]+", " ", reason).strip()
    clause = re.split(r"[，；]", normalized, maxsplit=1)[0].strip().rstrip("。")
    if len(clause) > REASON_CLAUSE_LIMIT:
        raise UsageError(
            f"reason 第一小句 {len(clause)} 字（超过 {REASON_CLAUSE_LIMIT} 字）：{REASON_CLAUSE_HINT}"
        )


def apply_ask(doc: dict[str, Any], args: argparse.Namespace, notes: list[str]) -> str:
    check_recommendation(args)
    if args.lay_override is not None and not args.lay_override.strip():
        raise UsageError("--lay-override 的理由不能为空")
    if args.body_file is not None:
        try:
            body = Path(args.body_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"cannot read --body-file: {exc}") from exc
    else:
        body = args.body or ""
    if body:
        check_record_text("body", body)
    title = fix_title(args.title)
    if title != args.title:
        notes.append(f"fixed: {args.id} title「{title}」")
    check_record_text("title", title)
    options = [parse_option(text) for text in args.option]
    for option in options:
        if is_bare_mark(option["key"], option["label"]):
            raise UsageError(
                f"选项 {option['key']} 只写了记号：按钮上的字要写选项全文，例如『采用方案甲，继续』"
            )
        check_record_text(f"选项 {option['key']} label", option["label"])
        if "detail" in option:
            check_record_text(f"选项 {option['key']} detail", option["detail"])
    reason = args.reason or ""
    if args.no_recommendation is not None:
        reason = args.no_recommendation.strip()
    if reason:
        check_record_text("reason", reason)
    if args.reason is not None:
        check_reason_clause_limit(args.reason)
    fields = {
        "title": title,
        "body": body,
        "reply": args.reply,
        "options": options,
        "recommended": args.recommended,
        "reason": reason,
    }
    existing = next((q for q in doc["questions"] if q.get("id") == args.id), None)
    if existing is None:
        doc["questions"].append({
            "id": args.id,
            **fields,
            "asked_at": now_iso(),
            "status": "open",
            "answer": None,
            "answered_at": None,
        })
    else:
        existing.update(fields)
        existing["status"] = "open"
        existing["answer"] = None
        existing["answered_at"] = None
    return "open"


def apply_answer(doc: dict[str, Any], args: argparse.Namespace, notes: list[str]) -> str:
    if not args.answer or not args.answer.strip():
        raise UsageError("--answer must not be empty")
    question = find_question(doc, args.id)
    question["status"] = "answered"
    question["answer"] = args.answer
    question["answered_at"] = now_iso()
    move_to_end(doc, question)
    return "answered"


def apply_withdraw(doc: dict[str, Any], args: argparse.Namespace, notes: list[str]) -> str:
    question = find_question(doc, args.id)
    question["status"] = "withdrawn"
    question["answer"] = None
    question["answered_at"] = None
    move_to_end(doc, question)
    return "withdrawn"


def apply_stamp(doc: dict[str, Any], args: argparse.Namespace, notes: list[str]) -> str:
    return "stamped"


def validate(doc: dict[str, Any]) -> None:
    """Check the whole document; raise UsageError naming the question and field."""
    if doc.get("version") != FORMAT_VERSION:
        raise UsageError(f"version must be {FORMAT_VERSION}")
    if not is_aware_timestamp(doc.get("updated_at")):
        raise UsageError("updated_at must be an ISO 8601 timestamp with an offset")
    lead = doc.get("lead")
    if not isinstance(lead, dict) or not isinstance(lead.get("name"), str) \
            or not isinstance(lead.get("pane"), str):
        raise UsageError("lead must have string fields name and pane")

    seen: set[str] = set()
    for index, q in enumerate(doc["questions"]):
        qid = q.get("id")
        label = f"question {qid!r}" if isinstance(qid, str) and qid.strip() else f"question #{index + 1}"

        def fail(field: str, why: str) -> None:
            raise UsageError(f"{label} field {field}: {why}")

        missing = [field for field in QUESTION_FIELDS if field not in q]
        if missing:
            fail(missing[0], "missing")
        if not isinstance(qid, str) or not qid.strip():
            fail("id", "must be a non-empty string")
        if qid in seen:
            fail("id", "duplicate id")
        seen.add(qid)

        title = q["title"]
        if not isinstance(title, str) or not title.strip():
            fail("title", "must be a non-empty string")
        if ":" in title:
            fail("title", "must not contain a half-width colon ':'")
        if "`" in title:
            fail("title", "must not contain a backtick")
        if not isinstance(q["body"], str):
            fail("body", "must be a string")
        if not isinstance(q["reason"], str):
            fail("reason", "must be a string")

        reply = q["reply"]
        if reply not in REPLY_KINDS:
            fail("reply", f"must be one of {', '.join(REPLY_KINDS)}")
        options = q["options"]
        if not isinstance(options, list):
            fail("options", "must be a list")
        keys: list[str] = []
        for option in options:
            if not isinstance(option, dict):
                fail("options", "each option must be an object")
            key, label = option.get("key"), option.get("label")
            if not isinstance(key, str) or not key.strip():
                fail("options", "each option needs a non-empty key")
            if not isinstance(label, str) or not label.strip():
                fail("options", f"option {key!r} needs a non-empty label")
            if "detail" in option and not isinstance(option["detail"], str):
                fail("options", f"option {key!r} detail must be a string")
            if key in keys:
                fail("options", f"duplicate option key {key!r}")
            keys.append(key)
        if reply == "choice" and not keys:
            fail("options", "a choice question needs at least one option")
        if reply == "text" and keys:
            fail("options", "a text question takes no options")
        if reply == "fixed" and len(keys) != 1:
            fail("options", "a fixed question takes exactly one option")

        recommended = q["recommended"]
        if recommended is not None and recommended not in keys:
            fail("recommended", "must be null or one of the option keys")

        status = q["status"]
        if status not in STATUSES:
            fail("status", f"must be one of {', '.join(STATUSES)}")
        if not is_aware_timestamp(q["asked_at"]):
            fail("asked_at", "must be an ISO 8601 timestamp with an offset")

        answer, answered_at = q["answer"], q["answered_at"]
        if status == "answered":
            if not isinstance(answer, str) or not answer.strip():
                fail("answer", "an answered question needs its answer")
            if not is_aware_timestamp(answered_at):
                fail("answered_at", "an answered question needs an offset timestamp")
        else:
            if answer is not None:
                fail("answer", "must be null unless the question is answered")
            if answered_at is not None:
                fail("answered_at", "must be null unless the question is answered")


class LayReaderRefusedError(Exception):
    """The lay reader refused the question: exit 2, print lay-reader lines, file untouched."""

    def __init__(self, lines: list[str]) -> None:
        super().__init__("\n".join(lines))
        self.lines = lines


@dataclass(frozen=True)
class LayReaderResult:
    """Outcome of running the context-free lay reader on an ask payload."""

    status: str  # "ok", "refused", or "no_verdict"
    lines: tuple[str, ...] = ()
    reason: str = ""


def single_line(text: str) -> str:
    """Collapse line breaks and surrounding whitespace so stderr and decision entries stay single-line."""
    return " ".join(text.splitlines()).strip()


def decision_stamp() -> str:
    """Timestamp prefix matching roles.py and ledger.py entries in decisions.md."""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()


def append_decision(coord_dir: Path, line: str) -> None:
    """Append one decision line to decisions.md, starting a new line when the file lacks a trailing newline."""
    decisions = coord_dir / DECISIONS_FILE
    prefix = ""
    if decisions.is_file():
        content = decisions.read_text(encoding="utf-8")
        if content and not content.endswith("\n"):
            prefix = "\n"
    coord_dir.mkdir(parents=True, exist_ok=True)
    with open(decisions, "a", encoding="utf-8") as handle:
        handle.write(f"{prefix}{line}\n")


def load_haiku_model(roles_path: Path = ROLES_FILE) -> str:
    """Read the haiku agent's --model argument from roles.json."""
    table = json.loads(roles_path.read_text(encoding="utf-8"))
    args = table["agents"]["haiku"]["args"]
    if not isinstance(args, list):
        raise ValueError("agents.haiku.args must be a list")
    for index, word in enumerate(args):
        if word == "--model" and index + 1 < len(args):
            model = str(args[index + 1]).strip()
            if model:
                return model
        elif isinstance(word, str) and word.startswith("--model="):
            model = word.split("=", 1)[1].strip()
            if model:
                return model
    raise ValueError(f"haiku --model not found in {roles_path}")


def build_lay_reader_prompt(
    title: str,
    body: str,
    reply: str,
    options: list[dict[str, str]],
) -> str:
    """Build the context-free prompt for the lay reader from title, body, and options only."""
    lines = [
        "你是一个完全不看代码、不懂技术内部术语的普通读者。只看下面这道题目的文字本身来判断，不要猜测代码内部实现。",
        "",
        f"题目：{title}",
        f"正文：{body.strip() if body.strip() else '（无）'}",
        "",
    ]
    if options:
        lines.append("需要你确认回复的内容：" if reply == "fixed" else "选项：")
        for option in options:
            lines.append(f"- {option['label']}")
            if "detail" in option:
                lines.append(f"  说明：{option['detail']}")
    else:
        lines.append("选项：（开放题，无预设选项，需要直接写出答复）")
    lines.extend([
        "",
        "请判断以下三件事，并只输出一个 JSON 对象（不要输出代码块标记或额外说明），包含以下五个键：",
        '- "can_choose": 布尔值，只看上面文字、不看代码能不能做出选择或给出答复',
        '- "can_choose_reason": 字符串，说明为什么能或不能',
        '- "unknown_words": 字符串列表，上面文字里有哪些你看不懂的内部词或行话；都看得懂就填 []',
        '- "knows_consequence": 布尔值，选错了或答错了会怎么样，从上面文字里知不知道后果',
        '- "consequence_reason": 字符串，说明后果是什么，或者为什么不知道后果',
    ])
    return "\n".join(lines) + "\n"


def parse_reader_json(raw: str) -> dict[str, Any] | None:
    """Parse a JSON object from raw reader stdout, tolerating markdown fences or surrounding prose."""
    text = raw.strip()
    if not text:
        return None
    candidates = [text]
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL | re.IGNORECASE)
    if fence:
        candidates.append(fence.group(1).strip())
    elif "{" in text and "}" in text:
        candidates.append(text[text.find("{"):text.rfind("}") + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def interpret_lay_reader_reply(stdout: str) -> LayReaderResult:
    """Interpret the lay reader's JSON reply into ok, refused, or no_verdict."""
    data = parse_reader_json(stdout)
    if data is None:
        preview = single_line(stdout)[:80]
        detail = f"读者返回不是有效 JSON：{preview}" if preview else "读者未返回任何内容"
        return LayReaderResult(status="no_verdict", reason=detail)

    can_choose = data.get("can_choose")
    unknown_words = data.get("unknown_words")
    knows_consequence = data.get("knows_consequence")
    if (
        not isinstance(can_choose, bool)
        or not isinstance(knows_consequence, bool)
        or not isinstance(unknown_words, list)
        or not all(isinstance(word, str) for word in unknown_words)
    ):
        return LayReaderResult(status="no_verdict", reason="读者返回缺少必要判断或字段类型不对")

    cleaned_words = [word for word in (single_line(item) for item in unknown_words) if word]
    can_choose_reason = data.get("can_choose_reason")
    choose_text = (
        single_line(can_choose_reason)
        if isinstance(can_choose_reason, str) and single_line(can_choose_reason)
        else "不看代码无法做出判断"
    )
    consequence_reason = data.get("consequence_reason")
    consequence_text = (
        single_line(consequence_reason)
        if isinstance(consequence_reason, str) and single_line(consequence_reason)
        else "未说明选错或答错的后果"
    )

    lines: list[str] = []
    if not can_choose:
        lines.append(f"lay-reader: 不能选 {choose_text}")
    if cleaned_words:
        lines.append(f"lay-reader: 不懂的词 {'、'.join(cleaned_words)}")
    if not knows_consequence:
        lines.append(f"lay-reader: 不知道后果 {consequence_text}")
    if cleaned_words:
        lines.append("确实是内部词，请加进 skills/lead/TALK.md 的「要先解释的词」表")

    if lines:
        return LayReaderResult(status="refused", lines=tuple(lines))
    return LayReaderResult(status="ok")


def run_lay_reader(
    title: str,
    body: str,
    reply: str,
    options: list[dict[str, str]],
    roles_path: Path = ROLES_FILE,
) -> LayReaderResult:
    """Invoke the haiku model in an empty temporary directory with no external context."""
    try:
        model = load_haiku_model(roles_path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return LayReaderResult(status="no_verdict", reason=f"无法读取模型配置：{single_line(str(exc))}")

    reader_bin = os.environ.get(LAY_READER_ENV, "").strip() or "claude"
    command = [
        reader_bin,
        "-p",
        "--model",
        model,
        "--setting-sources",
        "",
        "--tools",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
    ]
    prompt = build_lay_reader_prompt(title, body, reply, options)

    try:
        with tempfile.TemporaryDirectory(prefix="lead-lay-reader-") as empty_dir:
            result = subprocess.run(
                command,
                input=prompt,
                cwd=empty_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=LAY_READER_TIMEOUT_SECONDS,
            )
    except subprocess.TimeoutExpired:
        return LayReaderResult(
            status="no_verdict",
            reason=f"读者超过 {LAY_READER_TIMEOUT_SECONDS} 秒未返回",
        )
    except OSError as exc:
        return LayReaderResult(
            status="no_verdict",
            reason=f"无法启动读者：{first_output_line(str(exc), default=exc.__class__.__name__)}",
        )

    if result.returncode != 0:
        detail = first_output_line(
            result.stderr,
            result.stdout,
            default=f"退出码 {result.returncode}",
        )
        return LayReaderResult(
            status="no_verdict",
            reason=f"读者运行失败（退出码 {result.returncode}）：{detail}",
        )

    return interpret_lay_reader_reply(result.stdout)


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
        "ask": apply_ask,
        "answer": apply_answer,
        "withdraw": apply_withdraw,
        "stamp": apply_stamp,
    }
    notes: list[str] = []
    summary = actions[args.command](doc, args, notes)
    dropped = prune(doc) if args.command != "stamp" else []
    validate(doc)
    check_contract(path, doc)

    decision_line: str | None = None
    stderr_notes: list[str] = []
    if args.command == "ask":
        asked = find_question(doc, args.id)
        if args.lay_override is not None:
            decision_line = (
                f"- {decision_stamp()} {args.id} 放行外行读者拦截：{single_line(args.lay_override)}"
            )
        else:
            outcome = run_lay_reader(
                title=asked["title"],
                body=asked["body"],
                reply=asked["reply"],
                options=asked["options"],
            )
            if outcome.status == "refused":
                raise LayReaderRefusedError(list(outcome.lines))
            if outcome.status == "no_verdict":
                decision_line = (
                    f"- {decision_stamp()} {args.id} 外行读者没有结论（照常写入）：{outcome.reason}"
                )
                stderr_notes.append(f"lay-reader: 没有结论 {outcome.reason}")

    write_document(path, doc, prefix=".questions-", archive=path.with_name(ARCHIVE_NAME), dropped=dropped)
    if decision_line is not None:
        append_decision(path.parent, decision_line)
    for note in stderr_notes:
        sys.stderr.write(f"{note}\n")
    for note in notes:
        print(note)
    return summary


def question_line(q: dict[str, Any]) -> str:
    asked = str(q.get("asked_at", ""))
    try:
        asked = datetime.fromisoformat(asked).date().isoformat()
    except ValueError:
        pass
    answer = q.get("answer") or "-"
    return f"{q.get('id')}\t{q.get('title')}\t{asked}\t{q.get('status')}\t{answer}"


def list_command(args: argparse.Namespace, path: Path) -> str:
    doc = load_document(path)
    questions = doc["questions"] if doc is not None else []
    if not args.all:
        questions = [q for q in questions if q.get("status") == "open"]
    lines = [question_line(q) for q in questions]
    if args.archived:
        lines += [question_line(q) for q in read_archive(path.with_name(ARCHIVE_NAME))]
    return "\n".join(lines) if lines else "(none)"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Write the lead's questions to questions.json.")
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

    ask = sub.add_parser("ask", parents=[writer], help="add a question, or reopen and update one with the same id")
    ask.add_argument("--id", required=True)
    ask.add_argument("--title", required=True)
    body = ask.add_mutually_exclusive_group()
    body.add_argument("--body")
    body.add_argument("--body-file")
    ask.add_argument("--reply", choices=REPLY_KINDS, required=True)
    ask.add_argument("--option", action="append", default=[], metavar="KEY|LABEL[|DETAIL]")
    ask.add_argument("--recommended", help="choice: the option key the lead recommends")
    ask.add_argument("--reason", help="choice: why that option; required with --recommended")
    ask.add_argument("--no-recommendation", metavar="WHY",
                     help="choice: the lead has no lean; WHY goes in reason (instead of --recommended/--reason)")
    ask.add_argument("--request", default=None,
                     help="request id to mark waiting_owner on this question")
    ask.add_argument("--lay-override", metavar="WHY",
                     help="override a lay-reader refusal and append WHY to decisions.md")

    answer = sub.add_parser("answer", parents=[writer], help="record the Owner's answer")
    answer.add_argument("--id", required=True)
    answer.add_argument("--answer", required=True)

    withdraw = sub.add_parser("withdraw", parents=[writer], help="stop asking a question")
    withdraw.add_argument("--id", required=True)

    listing = sub.add_parser("list", parents=[common], help="print questions (read only)")
    listing.add_argument("--all", action="store_true", help="include answered and withdrawn questions")
    listing.add_argument("--archived", action="store_true",
                         help="also print the questions pruned from questions.json (questions-archive.jsonl)")

    sub.add_parser("stamp", parents=[writer], help="make this lead the one recorded in the file")
    return parser


def first_output_line(*streams: str, default: str = "requests.py failed") -> str:
    """Return the first non-empty stripped line from output streams, or default."""
    for text in streams:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
    return default


def run_requests_update(
    request_id: str,
    *extra_args: str,
    coord: Path,
    pane: str | None = None,
    name: str | None = None,
) -> tuple[bool, str]:
    """Run `requests.py update` for request_id; return (ok, first_error_line)."""
    command = [
        sys.executable,
        str(REQUESTS_SCRIPT),
        "update",
        "--id",
        request_id,
        *extra_args,
        "--coord-dir",
        str(coord),
    ]
    if pane is not None:
        command += ["--pane", pane]
    if name is not None:
        command += ["--name", name]
    try:
        result = subprocess.run(command, capture_output=True, text=True)
    except OSError as exc:
        return False, first_output_line(str(exc))
    if result.returncode != 0:
        return False, first_output_line(result.stderr, result.stdout)
    return True, ""


def link_request(
    request_id: str,
    question_id: str,
    title: str,
    coord: Path,
    pane: str | None = None,
    name: str | None = None,
) -> None:
    """Link the recorded question onto request_id as waiting_owner; never fails the question write."""
    now = f"待你决定：{fix_title(title)[:50]}"
    ok, reason = run_requests_update(
        request_id,
        "--state",
        "waiting_owner",
        "--waiting-question",
        question_id,
        "--now",
        now,
        coord=coord,
        pane=pane,
        name=name,
    )
    if not ok:
        sys.stderr.write(f"request-not-linked: {request_id} {question_id} {reason}\n")


def waiting_request_ids(coord: Path, question_id: str) -> list[str]:
    """Return ids of waiting_owner requests pointing at question_id, or [] when requests.json is absent."""
    req_path = coord / REQUESTS_FILE_NAME
    doc = read_document(req_path, REQUESTS_FORMAT_VERSION, "requests")
    if doc is None:
        return []
    ids: list[str] = []
    for request in doc["requests"]:
        if request.get("state") != "waiting_owner":
            continue
        waiting_on = request.get("waiting_on")
        if not isinstance(waiting_on, dict) or waiting_on.get("question") != question_id:
            continue
        rid = request.get("id")
        if not isinstance(rid, str) or not rid.strip():
            raise UnreadableError(f"{req_path} has a waiting_owner request without an id")
        ids.append(rid)
    return ids


def move_waiting_requests(
    question_id: str,
    now_text: str,
    coord: Path,
    pane: str | None = None,
    name: str | None = None,
) -> None:
    """Move requests waiting on question_id back to doing; never fails the question write."""
    try:
        request_ids = waiting_request_ids(coord, question_id)
    except UnreadableError as exc:
        sys.stderr.write(f"request-not-updated: {question_id} {first_output_line(str(exc))}\n")
        return
    for idx, request_id in enumerate(request_ids):
        ok, reason = run_requests_update(
            request_id,
            "--state",
            "doing",
            "--now",
            now_text,
            coord=coord,
            pane=pane,
            name=name,
        )
        if not ok:
            remaining = ",".join(request_ids[idx:])
            sys.stderr.write(f"request-not-updated: {remaining} {question_id} {reason}\n")
            return
        print(f"request: {request_id} doing")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    coord = Path(args.coord_dir) if args.coord_dir else default_coord_dir(Path.cwd())
    path = coord / FILE_NAME
    try:
        if args.command == "list":
            print(list_command(args, path))
            return 0
        summary = write_command(args, path)
    except LayReaderRefusedError as exc:
        for line in exc.lines:
            sys.stderr.write(f"{line}\n")
        return 2
    except UsageError as exc:
        sys.stderr.write(f"questions.py: {exc}\n")
        return 2
    except ArchiveError as exc:
        sys.stderr.write(f"questions.py: {exc}; questions.json is unchanged\n")
        return 1
    except UnreadableError as exc:
        sys.stderr.write(f"questions.py: {exc}; pass --reset to start over\n")
        return 1
    qid = getattr(args, "id", None)
    print(f"{qid} {summary}" if qid else summary)
    if args.command == "ask":
        if args.request is not None:
            link_request(args.request, args.id, args.title, coord, pane=args.pane, name=args.name)
        else:
            sys.stderr.write(
                f"question-unlinked: {args.id} 这道题没挂到任何一件交办；"
                f"用 requests.py update --id <R> --state waiting_owner --waiting-question {args.id} 挂上；"
                "领队自己发现的事先 requests.py add --origin lead 再挂\n"
            )
    elif args.command in ("answer", "withdraw"):
        now_text = ANSWERED_REQUEST_NOW if args.command == "answer" else WITHDRAWN_REQUEST_NOW
        move_waiting_requests(args.id, now_text, coord, pane=args.pane, name=args.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
