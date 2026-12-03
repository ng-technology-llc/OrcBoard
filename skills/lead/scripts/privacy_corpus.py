#!/usr/bin/env python3
"""原话比对（issue #2755）：从固定语料提取交办人说过的话，和仓库逐行比。只在领队那台机器上跑。

子命令：
  build --from <语料目录…> --out <摘录文件>            提取；语料只读，多个目录合并成一份
  check --against <摘录文件> --repo-dir <检出> [路径…]  比受版本控制的文件（读工作树里的内容）；
                                                        `--base <提交>` 时只比这之后新增的行

算命中：两边都按行去掉标点和空白后，连续 10 个以上汉字相同，或连续 8 个以上英文词相同（不分大小写；数字和汉字会断开英文）。
命中行是 `corpus 文件:行`，任何情况下都不打印内容。退出码同 privacy_scan.py：0 干净，1 有命中，2 用法或来源问题。

放行表 `~/.local/state/lead/corpus-allow.tsv`，每行三列（制表符隔开）：路径、那一行原文（不带换行）的 sha256、理由。
摘录和放行表都要是 600，而且不在任何 git 检出里，否则拒绝读写。
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Iterable, Iterator, NamedTuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))  # python3 -I 不带脚本所在目录

import privacy_scan as core  # noqa: E402
from privacy_scan import Refuse  # noqa: E402

ALLOW_FILE = Path(".local/state/lead/corpus-allow.tsv")
HAN_RUN = 10
WORD_RUN = 8
LONG_MESSAGE = 3000
LONG_KEEP = 500
DISPATCH_HEAD = 400
DISPATCH_MARK = "Read and follow"


class Said(NamedTuple):
    kind: str  # message，或结构化文件名
    at: str  # 消息的日期（本机时间）；结构化文件不记
    text: str


# ---------- 对话记录 ----------

# 粘贴块的结尾标签也带 id；优先配同一个 id 的，免得粘贴内容里自带的结尾标签提前收尾。没有结尾的不删，宁可多报。
PASTE_RE = re.compile(r"<pasted_content(?P<attrs>[^>]*)>(?:.*?</pasted_content(?P=attrs)>|.*?</pasted_content>)", re.DOTALL)
SYSTEM_RE = re.compile(r"<[A-Za-z]")
# 去掉闭合的粘贴块以后还以粘贴开头标签起头的，就是没闭合的：分不清后面哪些是粘贴、哪些是交办人的话，只去标签、全收。
OPEN_PASTE_RE = re.compile(r"<pasted_content[^>]*>")


def split_owner_part(text: str) -> tuple[bool, str]:
    """一个文字块里交办人的话：返回 `(是否由没闭合粘贴标签起头, 留下的文字)`。"""
    text = PASTE_RE.sub("\n", text).strip()
    if opened := OPEN_PASTE_RE.match(text):
        return True, text[opened.end():].strip()
    return False, "" if SYSTEM_RE.match(text) else text


def owner_message(row: object) -> str:
    """这条记录里交办人说的话；不是交办人说的给空串。"""
    if not isinstance(row, dict) or row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain"):
        return ""
    if row.get("isCompactSummary") is True:  # 会话压缩后程序写的摘要
        return ""
    origin = row.get("origin")
    if isinstance(origin, dict) and origin.get("kind", "human") != "human":
        return ""
    if row.get("promptSource", "typed") not in ("typed", "queued"):
        return ""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    if not isinstance(blocks, list):
        return ""
    blocks = [block for block in blocks if isinstance(block, dict)]
    if any(block.get("type") == "tool_result" for block in blocks):
        return ""
    # 先去粘贴块再看开头；没闭合粘贴标签起头的新增部分单独记，不能把同一条消息里别的块的话挤掉或按派工标记整条丢掉。
    parts = [split_owner_part(block["text"]) for block in blocks if isinstance(block.get("text"), str)]
    kept_text = "\n".join(part for unclosed, part in parts if part and not unclosed)
    if DISPATCH_MARK in kept_text[:DISPATCH_HEAD]:
        return ""
    if len(kept_text) <= LONG_MESSAGE:
        return "\n".join(part for _, part in parts if part)
    kept_text = f"{kept_text[:LONG_KEEP]}\n{kept_text[-LONG_KEEP:]}"
    extra = [part for unclosed, part in parts if part and unclosed]
    return "\n".join((kept_text, *extra))


def local_date(value: object) -> str:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return ""


def read_conversation(path: Path) -> tuple[list[Said], int]:
    """这份对话里交办人的话，和压缩摘要的条数（别的规则本来也会挡掉的照样算）。"""
    said, summaries = [], 0
    with open(path, "rb") as handle:
        for line in handle:
            # 语料有几十 GB，先按字节排除。字符串里的引号是转义过的，不会误中第二、三个条件。
            if b'"isCompactSummary"' not in line and (b'"user"' not in line or b'"type":"tool_result"' in line):
                continue
            try:
                row = json.loads(line)
            except ValueError:  # 会话中断时最后一行会写一半
                continue
            if isinstance(row, dict) and row.get("isCompactSummary") is True:
                summaries += 1
            elif text := owner_message(row):
                said.append(Said("message", local_date(row.get("timestamp")), text))
    return said, summaries


# ---------- 结构化文件 ----------

# 一行里交办人之后的每一段引号。
OWNER_RE = re.compile(core._WHO)
QUOTE_RE = re.compile(r'「([^」]+)」|『([^』]+)』|“([^”]+)”|"([^"]+)"')


def fields(rows: object, keys: tuple[str, ...]) -> list[str]:
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError
    values = [row.get(key) for row in rows for key in keys]
    if not all(value is None or isinstance(value, str) for value in values):
        raise ValueError
    return [value for value in values if value and value.strip()]


def json_rows(text: str) -> list[object]:
    return [json.loads(line) for line in text.split("\n") if line.strip()]


def quotes(text: str) -> list[str]:
    found = []
    for line in text.split("\n"):
        if owner := OWNER_RE.search(line):
            found += ["".join(filter(None, match.groups())) for match in QUOTE_RE.finditer(line, owner.end())]
    return found


STRUCTURED = {
    "requests.json": lambda text: fields(json.loads(text)["requests"], ("said",)),
    "requests-archive.jsonl": lambda text: fields(json_rows(text), ("said",)),
    "questions.json": lambda text: fields(json.loads(text)["questions"], ("answer", "reply")),
    "questions-archive.jsonl": lambda text: fields(json_rows(text), ("answer", "reply")),
    "decisions.md": quotes,
    "HANDOFF-archive.md": quotes,
}


# ---------- build ----------


def span(rows: Iterable[Said]) -> str:
    dates = sorted(row.at for row in rows if row.at)
    return f"{dates[0]} 至 {dates[-1]}" if dates else "没有日期"


def read_source(source: Path) -> tuple[int, list[Said], int]:
    if not source.is_dir():
        raise Refuse("语料目录缺失")
    conversations = sorted(path for path in (source / "projects").rglob("*.jsonl") if path.is_file())
    if not conversations:
        raise Refuse("语料里一份对话都没有")
    rows = []
    for name, read in STRUCTURED.items():
        try:
            rows += [Said(name, "", text) for text in read((source / name).read_text(encoding="utf-8"))]
        except OSError:
            raise Refuse(f"语料里缺 {name}，或者读不了") from None
        except (ValueError, KeyError, TypeError):
            raise Refuse(f"语料里的 {name} 格式不对") from None
    summaries = 0
    for path in conversations:
        try:
            said, skipped = read_conversation(path)
        except OSError:
            raise Refuse("有一份对话读不了") from None
        rows += said
        summaries += skipped
    return len(conversations), rows, summaries


def write_private(path: Path, rows: list[Said]) -> None:
    temp = None
    try:
        handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # mkstemp 建的就是 600
        # 孤立的代理字符（半个表情符号）写成 \ud83d 这样的转义：一个字不丢，读回来还是原样，文件仍是合法的 UTF-8。
        with open(handle, "w", encoding="utf-8", errors="backslashreplace") as out:
            for row in rows:
                out.write(json.dumps(row._asdict(), ensure_ascii=False) + "\n")
        os.replace(temp, path)
        temp = None
    except Exception:  # 不管出什么错都不留带原话的临时文件；异常信息可能带着语料内容，不往外带
        raise Refuse("摘录文件写不了") from None
    finally:
        if temp:
            with contextlib.suppress(OSError):
                os.unlink(temp)


def counts(rows: list[Said]) -> str:
    return "，".join(f"{name} {sum(row.kind == name for row in rows)} 条" for name in STRUCTURED)


def build(sources: list[Path], out: Path) -> None:
    refuse_checkout(out, "摘录文件")
    if any(source.resolve() in (out.resolve(), *out.resolve().parents) for source in sources):
        raise Refuse("摘录文件不能写进语料目录：语料只读")
    everything: list[Said] = []
    total = summaries = 0
    report = []
    for source in sources:
        conversations, rows, skipped = read_source(source)
        messages = [row for row in rows if row.kind == "message"]
        report.append(f"来源 {source}：{span(messages)}，对话 {conversations} 份，有效消息 {len(messages)} 条，"
                      f"排除压缩摘要 {skipped} 条")
        total += conversations
        summaries += skipped
        everything += rows
    if not everything:
        raise Refuse("语料里没有交办人的话")
    write_private(out, everything)
    for line in report:
        print(line)
    messages = [row for row in everything if row.kind == "message"]
    print(f"合计 {span(messages)}，对话 {total} 份，有效消息 {len(messages)} 条，排除压缩摘要 {summaries} 条")
    print(f"结构化文件：{counts(everything)}")


# ---------- 私有文件 ----------


def refuse_checkout(path: Path, what: str) -> None:
    if core.in_checkout(path):
        raise Refuse(f"{what}在 git 检出里，拒绝读写：放到检出外面再跑")


def read_private(path: Path, what: str) -> str:
    refuse_checkout(path, what)
    try:
        with open(path, "rb") as handle:
            if stat.S_IMODE(os.fstat(handle.fileno()).st_mode) != 0o600:
                raise Refuse(f"{what}的权限必须是 600")
            return handle.read().decode("utf-8")
    except FileNotFoundError:
        raise Refuse(f"{what}缺失") from None
    except (OSError, UnicodeDecodeError):
        raise Refuse(f"{what}读不了") from None


def load_extract(path: Path) -> list[Said]:
    try:
        rows = [Said(**row) for row in json_rows(read_private(path, "摘录文件"))]
    except (ValueError, TypeError):
        raise Refuse("摘录文件格式不对，重新 build") from None
    if not rows:
        raise Refuse("摘录文件是空的，不当作通过")
    return rows


def load_allow() -> set[tuple[str, str]]:
    path = Path.home() / ALLOW_FILE
    if not os.path.lexists(path):
        return set()
    allowed = set()
    for number, line in enumerate(read_private(path, "放行表").split("\n"), 1):
        if line.strip():
            parts = line.split("\t")
            if len(parts) != 3 or not re.fullmatch(r"[0-9a-f]{64}", parts[1]) or not (parts[0] and parts[2].strip()):
                raise Refuse(f"放行表第 {number} 行格式不对：要三列，路径、sha256、理由")
            allowed.add((parts[0], parts[1]))
    return allowed


# ---------- 比对 ----------

HAN_RUN_RE = re.compile(f"(?:{core.HAN_RE.pattern}){{{HAN_RUN},}}")
# 数字、汉字等别的文字断开英文；标点和空白只隔开词。撇号不拆词：don't 是一个词。
NOT_ENGLISH_RE = re.compile(r"[^\W_a-z]+")
WORD_RE = re.compile(r"[a-z]+(?:['’][a-z]+)*")


def grams(line: str) -> Iterator[str]:
    """一行里每一段连续 10 个汉字、连续 8 个英文词。两边各有一段相同，就有至少这么长的一段相同。"""
    for match in HAN_RUN_RE.finditer(core.NOT_WORD_RE.sub("", line)):
        run = match[0]
        for at in range(len(run) - HAN_RUN + 1):
            yield run[at:at + HAN_RUN]
    for part in NOT_ENGLISH_RE.split(line.lower()):
        words = WORD_RE.findall(part)
        for at in range(len(words) - WORD_RUN + 1):
            yield " ".join(words[at:at + WORD_RUN]).replace("’", "'")


HUNK_RE = re.compile(rb"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def added_since(repo: Path, base: str) -> dict[str, set[int]]:
    """从 base 到工作树，每个文件新增的行号。"""
    sha = core.git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}",
                   problem="--base 认不出这个提交").decode("ascii").strip()
    # 文件名一律转义成 ASCII，好还原；--text：属性里标成二进制的文本也要比。
    patch = core.git(repo, "-c", "core.quotePath=true", "diff", "-U0", "--inter-hunk-context=0", "-M", "--text", "--no-color",
                     "--no-ext-diff", "--no-textconv", "--no-relative", "--submodule=short", "--src-prefix=a/",
                     "--dst-prefix=b/", sha, "--", problem="git diff 失败")
    added: dict[str, set[int]] = {}
    name, body = "", 0
    for line in patch.split(b"\n"):
        if line.startswith(b"\\"):  # \ No newline at end of file
            continue
        if body:
            body -= 1
        elif line.startswith(b"+++ "):
            raw = line[4:].removesuffix(b"\t")
            if raw.startswith(b'"'):
                raw = re.sub(rb"\\([0-7]{3}|.)", unescape, raw[1:-1])
            name = os.fsdecode(raw.removeprefix(b"b/"))
        elif match := HUNK_RE.match(line):
            old, start, new = (int(value) if value is not None else 1 for value in match.groups())
            added.setdefault(name, set()).update(range(start, start + new))
            body = old + new
    return added


def unescape(match: re.Match) -> bytes:
    code = match[1]
    if len(code) == 3:
        return bytes([int(code, 8)])
    return {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}.get(code, code)


def check(against: Path, repo: Path, paths: list[str], base: str | None) -> int:
    extract = load_extract(against)
    allow = load_allow()
    messages = [row for row in extract if row.kind == "message"]
    print(f"摘录 {span(messages)}，共 {len(extract)} 条")
    known = {gram for row in extract for line in row.text.splitlines() for gram in grams(line)}
    if not known:
        raise Refuse("摘录里没有一句够长、能拿来比的话，不当作通过")
    root = core.toplevel(repo)
    added = None if base is None else added_since(repo, base)
    scanner = core.Scanner(core.CLASSES, None, None)  # 只用它的 safe_name
    found = passed = 0
    for mode, name in core.tracked(repo, paths):
        if added is not None and name not in added:
            continue
        data = core.read_tracked(root, mode, name)
        if data is None or core.is_binary(data):
            continue
        for number, line in enumerate(data.split(b"\n"), 1):
            if added is not None and number not in added[name]:
                continue
            if known.isdisjoint(grams(line.decode("utf-8", "replace"))):
                continue
            if (name, hashlib.sha256(line).hexdigest()) in allow:
                passed += 1
            else:
                found += 1
                print(f"corpus {scanner.safe_name(name)}:{number}")
    print(f"命中 {found} 行，放行 {passed} 行（放行表 {len(allow)} 条）")
    return 1 if found else 0


# ---------- 命令行 ----------


def build_parser() -> core.Parser:
    parser = core.Parser(description="拿固定语料和仓库比对交办人的原话；输出不带内容。", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=core.Parser)
    make = commands.add_parser("build", help="从固定语料提取交办人说过的话", allow_abbrev=False)
    make.add_argument("--from", dest="sources", type=Path, nargs="+", action="extend", required=True,
                      help="语料目录，可以给多个：固定语料加之后的增量")
    make.add_argument("--out", type=Path, required=True, help="摘录文件，放在任何 git 检出之外")
    compare = commands.add_parser("check", help="和仓库逐行比，有命中退出 1", allow_abbrev=False)
    compare.add_argument("--against", type=Path, required=True, help="build 写出的摘录文件")
    compare.add_argument("--repo-dir", type=Path, required=True, help="检出目录")
    compare.add_argument("--base", help="只比这个提交之后新增的行")
    compare.add_argument("paths", nargs="*", help="只比这些路径（git 路径写法）")
    return parser


def run(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "build":
        build(args.sources, args.out)
        return 0
    return check(args.against, args.repo_dir, args.paths, args.base)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        code = run(sys.argv[1:])
        sys.stdout.flush()
        return code
    except Refuse as problem:
        print(f"privacy_corpus: {problem}", file=sys.stderr)
    except Exception as problem:  # 堆栈和异常信息可能带着语料内容，只说类型和行号
        last = problem.__traceback__
        while last.tb_next:
            last = last.tb_next
        print(f"privacy_corpus: 内部错误 {type(problem).__name__}（第 {last.tb_lineno} 行）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
