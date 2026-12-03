"""Read the single-choice dialog Claude Code draws in a terminal."""

import hashlib
import re


HEADER = re.compile(r"^\s*(?P<mark>☐|☒|\[[ xX]\])\s*(?P<header>.+?)\s*$")
QUESTION = re.compile(r"^\s*│\s?(?P<text>.*?)\s*$")
OPTION = re.compile(r"^\s*(?:❯\s*)?(?P<number>\d+)\.\s+(?P<label>.+?)\s*$")
SEPARATOR = re.compile(r"^\s*[─-]{8,}\s*$")
HINT = "Enter to select"
SKIPPED_OPTIONS = {"Type something.", "Chat about this"}


def _tool_id(header, question, options):
    source = header + question + "".join(option["label"] for option in options)
    return "screen:" + hashlib.sha1(source.encode("utf-8")).hexdigest()[:16]


def parse(screen):
    """Return the visible single-choice question, or None for anything else."""
    text = screen if isinstance(screen, str) else ""
    if HINT not in text:
        return None

    lines = text.splitlines()
    header_rows = []
    for index, line in enumerate(lines):
        for match in HEADER.finditer(line):
            header_rows.append((index, match))
    if len(header_rows) != 1:
        return None

    header_index, header_match = header_rows[0]
    if header_match.group("mark") != "☐":
        return None

    hint_index = next(
        (index for index in range(header_index + 1, len(lines)) if HINT in lines[index]),
        None,
    )
    if hint_index is None:
        return None
    dialog_lines = lines[header_index + 1:hint_index]
    if any("☒" in line or re.search(r"\[[ xX]\]", line) for line in dialog_lines):
        return None

    question_lines = []
    for line in dialog_lines:
        match = QUESTION.match(line)
        if match:
            question_lines.append(match.group("text"))
    if not question_lines:
        option_index = next(
            (index for index, line in enumerate(dialog_lines) if OPTION.match(line)),
            len(dialog_lines),
        )
        question_lines = [
            line.strip()
            for line in dialog_lines[:option_index]
            if line.strip() and not OPTION.match(line) and not SEPARATOR.match(line)
        ]
    question = "\n".join(question_lines).strip()
    if not question:
        return None

    indexed = []
    for index, line in enumerate(dialog_lines):
        match = OPTION.match(line)
        if match:
            indexed.append((index, int(match.group("number")), match.group("label").strip()))
    if not indexed:
        return None

    options = []
    for position, (index, number, label) in enumerate(indexed):
        if label in SKIPPED_OPTIONS:
            continue
        end = indexed[position + 1][0] if position + 1 < len(indexed) else len(dialog_lines)
        description_lines = []
        for line in dialog_lines[index + 1:end]:
            if SEPARATOR.match(line):
                break
            if not line.strip():
                continue
            if line[:1].isspace():
                description_lines.append(line.strip())
        description = " ".join(description_lines).strip()
        if not description:
            return None
        options.append({"label": label, "description": description})

    if not options or [number for _, number, _ in indexed if _ not in SKIPPED_OPTIONS] != list(
        range(1, len(options) + 1)
    ):
        return None
    if any(label in SKIPPED_OPTIONS for _, _, label in indexed):
        if len(indexed) != len(options) + sum(
            label in SKIPPED_OPTIONS for _, _, label in indexed
        ):
            return None

    header = header_match.group("header").strip()
    return {
        "tool_id": _tool_id(header, question, options),
        "header": header,
        "question": question,
        "options": options,
    }
