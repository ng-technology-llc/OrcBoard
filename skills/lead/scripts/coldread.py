#!/usr/bin/env python3
"""Cold-read check for messages a lead is about to send to the Owner (issue #2196).

Reads a draft from --file or stdin, checks the machine-verifiable items in
TALK.md (items 1, 2, 3, 5, 6, 9), prints one `coldread: <item> <problem>` line
per issue or `coldread: ok`, records `--file` drafts that pass with
`coldread: ok` in owed-replies.json (never recording stdin or drafts with
reminders; write errors log one line to stderr), and always exits 0.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True

# 出处：issue #2196 第 1 条（第一句是结论或现状；过长说明还在铺垫背景）。
FIRST_SENTENCE_MAX_CHARS = 60

# 出处：issue #2196 第 2 条（一段里两个以上问号即 >= 2；一次只问一件事）。
PARAGRAPH_MAX_QUESTIONS = 1

# 出处：issue #2196 第 5 条（GOV.UK / 调研第 5 条，每段不超过 5 句）。
PARAGRAPH_MAX_SENTENCES = 5

# 出处：issue #2196 第 6 条（Cowan 3～5 个组块，每段最多带三条细节）。
PARAGRAPH_MAX_DETAILS = 3

# 出处：调研第 9 条推断中文句长「20～30 个汉字比较稳」，
# 这里放宽到 40 个字只做提醒（issue #2196 第 9 条，只提醒最长的 3 句）。
SENTENCE_MAX_CHARS = 40
MAX_LONG_SENTENCE_REMINDERS = 3

TALK_FILE = Path(__file__).resolve().parent.parent / "TALK.md"
EXPLAIN_SECTION_TITLE = "要先解释的词"
# 「工人」是看板界面自己用的词（「工人和需求」按钮、「工人」段），写入交办或问题时放过；冷读仍提醒。
RECORD_EXEMPT_WORDS = frozenset({"工人"})

HEADING_RE = re.compile(r"^(#{1,6})\s")
TABLE_SEP_RE = re.compile(r"^\|\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?$")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)、])\s+")

# 第 3 条正则（单号、窗格号同 requests.py:54-56；路径要求含 ASCII 字母、下划线或扩展名，避免误伤 2/4 或 中文/中文）。
ISSUE_REF_RE = re.compile(r"#\d+")
LEAD_TICKET_START_RE = re.compile(r"^(?:#\d+|(?:PR|issue)\s*#?\d+(?![A-Za-z0-9_]))", re.IGNORECASE)
PANE_REF_RE = re.compile(r"(?<![0-9A-Za-z])(?:w[0-9A-Za-z]+:p[0-9A-Za-z]+|t[a-z]*[0-9][0-9a-z]*)(?![0-9A-Za-z])")
PATH_PATTERN = (
    r"(?:"
    r"(?<![A-Za-z0-9_./~-])(?:~|\.{1,2})?/[A-Za-z0-9_./~-]+"
    r"|[A-Za-z0-9_.~-]*[A-Za-z_][A-Za-z0-9_.~-]*/[A-Za-z0-9_./~-]+"
    r"|[A-Za-z0-9_.~-]+/[A-Za-z0-9_./~-]*[A-Za-z_][A-Za-z0-9_./~-]*"
    r"|[A-Za-z0-9_.-]+\.(?:md|py|json|sh|ts|tsx|js|jsx|yaml|yml|txt|log)(?![A-Za-z0-9_])"
    r")"
)
PATH_REF_RE = re.compile(PATH_PATTERN)
GIVE_PATH_SENTENCE_RE = re.compile(
    rf"^(?:(?:排查|过程|完整|详细|其余)?(?:细节|详情|记录|过程|内容|结果|附件|全文)|其余)"
    rf"(?:都|已)?(?:放在|写在|记在|在|见)\s*[`「\"']?(?P<path>{PATH_PATTERN})[`」\"']?(?:里)?[。.]?$"
)

# 句末标点：中文句号/问号/叹号，或后跟空白/行尾的英文句点（不拆缩写点、路径点、省略号）。
SENTENCE_END_RE = re.compile(r"(?:[。！？!?]+|(?<!\.)\.(?=\s|$))[”’」』\"')）]*")


def extract_explain_section(text: str) -> str:
    """Return the 「要先解释的词」 section from TALK.md, or empty string if absent."""
    lines = text.splitlines(keepends=True)
    starts: list[tuple[int, re.Match[str] | None]] = []
    offset = 0
    for line in lines:
        if EXPLAIN_SECTION_TITLE in line:
            starts.append((offset, HEADING_RE.match(line)))
        offset += len(line)
    if not starts:
        return ""
    headed = [item for item in starts if item[1]]
    start, heading = headed[0] if headed else starts[0]
    level = len(heading.group(1)) if heading else 7
    offset = 0
    for line in lines:
        if offset > start:
            match = HEADING_RE.match(line)
            if match and len(match.group(1)) <= level:
                return text[start:offset]
        offset += len(line)
    return text[start:]


def load_explain_table(talk_path: Path = TALK_FILE) -> list[tuple[str, str]]:
    """Read (term, replacement) pairs from TALK.md's 「要先解释的词」 table."""
    try:
        text = talk_path.read_text(encoding="utf-8")
    except OSError:
        return []
    section = extract_explain_section(text)
    if not section:
        return []

    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    in_table = False
    after_separator = False

    for raw in section.splitlines():
        line = raw.strip()
        if not line.startswith("|"):
            in_table = False
            after_separator = False
            continue
        if TABLE_SEP_RE.match(line):
            in_table = True
            after_separator = True
            continue
        if not in_table:
            in_table = True
            after_separator = False
            continue
        if not after_separator:
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if not cells:
            continue
        term = cells[0].strip().strip("`").strip()
        replacement = cells[1].strip() if len(cells) >= 2 else ""
        if term and term not in seen:
            seen.add(term)
            rows.append((term, replacement))
    return rows


def load_internal_words(talk_path: Path = TALK_FILE) -> list[str]:
    """Read the internal-terms column from TALK.md's 「要先解释的词」 table."""
    return [term for term, _replacement in load_explain_table(talk_path)]


def compile_word_pattern(term: str) -> re.Pattern[str]:
    if term.isascii():
        return re.compile(r"(?<![A-Za-z0-9_])" + re.escape(term) + r"(?![A-Za-z0-9_])", re.IGNORECASE)
    return re.compile(re.escape(term))


def compile_record_word_pattern(term: str) -> re.Pattern[str]:
    """Match an internal term in written records: exact case for ASCII and '-' kept inside tokens."""
    if term.isascii():
        return re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(term) + r"(?![A-Za-z0-9_-])")
    return re.compile(re.escape(term))


def find_record_internal_word(
    text: str,
    *,
    talk_path: Path = TALK_FILE,
    exempt: frozenset[str] = RECORD_EXEMPT_WORDS,
) -> tuple[str, str] | None:
    """Return the first (term, replacement) from TALK.md matched in record text, or None."""
    for term, replacement in load_explain_table(talk_path):
        if term in exempt:
            continue
        if compile_record_word_pattern(term).search(text):
            return term, replacement
    return None


def record_text_problem(
    text: str,
    *,
    check_issue_ref: bool = True,
    talk_path: Path = TALK_FILE,
) -> str | None:
    """Describe why lead-written record text is refused (#<N> or internal term), or None."""
    if check_issue_ref:
        match = ISSUE_REF_RE.search(text)
        if match:
            return f"含单号（{match.group(0)}），直接说那件事是什么，不写单号"
    hit = find_record_internal_word(text, talk_path=talk_path)
    if hit is not None:
        term, replacement = hit
        if replacement:
            return f"含内部词「{term}」，请换用：{replacement}"
        return f"含内部词「{term}」"
    return None


def split_paragraphs(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return []
    return [para.strip() for para in re.split(r"\n\s*\n", normalized) if para.strip()]


def split_sentences(paragraph: str) -> list[str]:
    """Split a paragraph on sentence terminators (ignoring newlines inside a list)."""
    sentences: list[str] = []
    start = 0
    for match in SENTENCE_END_RE.finditer(paragraph):
        piece = paragraph[start : match.end()].strip()
        if piece:
            sentences.append(piece)
        start = match.end()
    tail = paragraph[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def split_units_for_lines(paragraph: str) -> list[str]:
    """Split a paragraph into sentences, breaking list items onto separate units for length/item3 checks."""
    units: list[str] = []
    for sentence in split_sentences(paragraph):
        if "\n" not in sentence:
            units.append(sentence)
            continue
        parts = [line.strip() for line in sentence.splitlines() if line.strip()]
        buf: list[str] = []
        for part in parts:
            if LIST_ITEM_RE.match(part):
                if buf:
                    units.append(" ".join(buf))
                    buf = []
                units.append(part)
            else:
                buf.append(part)
        if buf:
            units.append(" ".join(buf))
    return units


def count_list_items(paragraph: str) -> int:
    return sum(1 for line in paragraph.splitlines() if LIST_ITEM_RE.match(line))


def preview_sentence(sentence: str, limit: int = 25) -> str:
    clean = " ".join(sentence.split())
    return clean if len(clean) <= limit + 5 else clean[:limit] + "…"


def check_item3_unit(unit: str, word_patterns: list[tuple[str, re.Pattern[str]]]) -> list[str]:
    """Check one sentence/unit against Rule 3 and return problem descriptions."""
    issues: list[str] = []
    give_match = GIVE_PATH_SENTENCE_RE.match(unit)

    if LEAD_TICKET_START_RE.match(unit):
        issues.append(f"拿单号开头：「{preview_sentence(unit)}」")
    elif ISSUE_REF_RE.search(unit):
        refs = "、".join(dict.fromkeys(ISSUE_REF_RE.findall(unit)))
        issues.append(f"含单号 {refs}，请换成大白话或放括号里")

    if PANE_REF_RE.search(unit):
        panes = "、".join(dict.fromkeys(PANE_REF_RE.findall(unit)))
        issues.append(f"含 Herdr 窗格号 {panes}")

    text_for_words = unit
    if give_match:
        start, end = give_match.span("path")
        text_for_words = unit[:start] + " " + unit[end:]
    else:
        paths = PATH_REF_RE.findall(unit)
        if paths:
            shown = "、".join(dict.fromkeys(paths))
            issues.append(f"含路径 {shown}，路径请放到「细节在 <路径>」这类句子里")

    matched_words = [term for term, pattern in word_patterns if pattern.search(text_for_words)]
    if matched_words:
        shown_words = "、".join(matched_words)
        issues.append(f"含需先解释的内部词（{shown_words}），请用大白话讲清或换说法")

    return issues


def analyze_draft(text: str, *, talk_path: Path = TALK_FILE) -> list[str]:
    """Return formatted `coldread: <item> <problem>` lines for draft text."""
    paragraphs = split_paragraphs(text)
    if not paragraphs:
        return []

    word_patterns = [(term, compile_word_pattern(term)) for term in load_internal_words(talk_path)]
    problems: list[str] = []

    all_units: list[str] = []
    for p_idx, para in enumerate(paragraphs, start=1):
        para_sentences = split_sentences(para)
        para_units = split_units_for_lines(para)
        all_units.extend(para_units)

        if p_idx == 1 and para_units:
            first = para_units[0]
            if len(first) > FIRST_SENTENCE_MAX_CHARS:
                problems.append(
                    f"coldread: 1 第一句 {len(first)} 字（超过 {FIRST_SENTENCE_MAX_CHARS} 字），"
                    "请把结论或现状放到第一句"
                )

        q_count = para.count("？") + para.count("?")
        if q_count > PARAGRAPH_MAX_QUESTIONS:
            problems.append(
                f"coldread: 2 第 {p_idx} 段有 {q_count} 个问号（超过 {PARAGRAPH_MAX_QUESTIONS} 个），"
                "建议一次只问一件事"
            )

        for unit in para_units:
            for msg in check_item3_unit(unit, word_patterns):
                problems.append(f"coldread: 3 {msg}")

        if len(para_sentences) > PARAGRAPH_MAX_SENTENCES:
            problems.append(
                f"coldread: 5 第 {p_idx} 段有 {len(para_sentences)} 句"
                f"（超过 {PARAGRAPH_MAX_SENTENCES} 句），建议一段只讲一件事"
            )

        list_count = count_list_items(para)
        punct_count = para.count("、") + para.count("；")
        punct_details = (punct_count + 1) if punct_count > 0 else 0
        detail_count = max(list_count, punct_details)
        if detail_count > PARAGRAPH_MAX_DETAILS:
            problems.append(
                f"coldread: 6 第 {p_idx} 段列了 {detail_count} 条细节"
                f"（超过 {PARAGRAPH_MAX_DETAILS} 条），多余细节请写进文件并给路径"
            )

    long_units = [
        (len(unit), idx, unit)
        for idx, unit in enumerate(all_units)
        if len(unit) > SENTENCE_MAX_CHARS
    ]
    long_units.sort(key=lambda item: (-item[0], item[1]))
    for length, _idx, unit in long_units[:MAX_LONG_SENTENCE_REMINDERS]:
        problems.append(
            f"coldread: 9 这句 {length} 字（超过 {SENTENCE_MAX_CHARS} 字），建议拆短：「{preview_sentence(unit)}」"
        )

    return problems


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="对领队发给 Owner 的草稿做冷读提醒（只提醒不挡，退出码恒 0）。"
    )
    parser.add_argument("--file", metavar="DRAFT", help="草稿文件路径（缺省读标准输入）")
    return parser


def read_draft(file_path: str | None) -> str:
    if file_path is not None:
        raw = Path(file_path).read_bytes()
    else:
        raw = sys.stdin.buffer.read()
    return raw.decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 0

    try:
        text = read_draft(args.file)
    except OSError as exc:
        sys.stderr.write(f"coldread: 无法读取草稿：{exc}\n")
        return 0

    problems = analyze_draft(text)
    if not problems:
        print("coldread: ok")
        if args.file is not None:
            try:
                script_dir = str(Path(__file__).resolve().parent)
                if script_dir not in sys.path:
                    sys.path.insert(0, script_dir)
                import owed

                owed.record_draft(Path(args.file), text)
            except Exception as exc:
                msg = str(exc).splitlines()[0] if str(exc).splitlines() else repr(exc)
                sys.stderr.write(f"coldread: 无法记录待发答复：{msg}\n")
    else:
        for line in problems:
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
