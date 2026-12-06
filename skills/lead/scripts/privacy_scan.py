#!/usr/bin/env python3
"""隐私扫描与批量替换（issue #2751）。提交前、推送前、合入前、发评论前、公开前都调这一处。

子命令：
  tree [--staged] [路径…]  扫受版本控制的文件和文件名（默认读工作树，`--staged` 读暂存区）；有命中退出 1（仍接受 `--strict`，带不带一样）
  text              扫标准输入
  commits [--ref 引用…] [修订…]   扫一段提交：说明、作者和提交人邮箱、引用名、每个提交新增的行（含后来又删掉的）
  rewrite --map F   按对照表 {"旧词": "新词"} 整词替换，可重复跑；只有这个子命令写文件
  names --fingerprint  只打印名单各类的条数和整份名单的 sha256

输出每行是 `类别 文件:行 规则序号`，`--counts` 时是 `类别 条数`，任何情况下都不打印命中的值；文件名里的命中
打成 `***`，行号写 0。规则序号：通用规则是数字，名单规则是 `L<该类第几条>`。
退出码：0 干净，1 有命中，2 用法或名单问题（含内部错误，不当作通过）。

名单：环境变量 `PRIVACY_TERMS`（单行 JSON），否则 `~/.config/orcboard/privacy-terms.json`（权限必须是 600）。
格式 `{"account|machine|project": [{"term": "…", "word": true, "allow": ["…"]}], "allow": ["…"]}`。
`allow` 按整词匹配，连同含它的整个标识符（字母、数字、下划线连成的一段）一起放行；连字符不算进标识符，
否则 `-home-<名>-…-<放行词>` 这种目录名会整段漏掉。命中整个落在放行范围里才不报。
检出里可以有 `config/privacy-examples.txt`，每行一个，`#` 开头的是注释，不分大小写：`machine` 的通用规则遇到
列出的地址或主机名放行；`project` 的通用规则（别的仓库的单号写法）遇到列出的光名字只放行不带组织的写法，
整条列出的 `<组织>/<名字>` 才放行带组织的写法。不在检出里跑 `text` 时读不到它，只认内置的通用词。
`--rules-only` 只去掉名单规则：`project` 的通用规则照跑，`account` 只有名单规则，单查它时没有规则可跑。

通用规则里几处放行：`git@` 只对公共代码托管站和示例域名放行，`noreply@` 只对点了名的域名放行；
systemd 带实例的单元名（`<名>@<实例>.service` 这类七种后缀）不当邮箱，`target` 是真实的顶级域名，不在其中。
`machine` 规则序号 4 是内网后缀的主机名：`.lan`、`.corp` 这类在哪都报，`.local`、`.internal` 只在紧跟 `://` 时报。
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Iterable, Iterator, NamedTuple

sys.dont_write_bytecode = True

CLASSES = ("email", "path", "machine", "speech", "said", "qid", "account", "project")
LIST_CLASSES = ("account", "machine", "project")
PARTS = ("message", "email", "ref", "lines")
TERMS_ENV = "PRIVACY_TERMS"
TERMS_FILE = Path(".config/orcboard/privacy-terms.json")
EXAMPLES_FILE = "config/privacy-examples.txt"
FICTION_DIRS = ("skills/lead/privacy-fiction", "config/privacy-fiction")
SHORT_TERM = 5
SAID_MIN_HAN = 4
BINARY_PROBE = 8000
MASK = "***"
# 钩子里 git 会带上这些变量，留着会盖过 --repo-dir（与 tools/check-fast.sh 同一组）。
GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
REF_PREFIX_RE = re.compile(r"^refs/(?:heads/|tags/|remotes/[^/]+/)")
SHA_REV_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})(?:[~^].*|@\{.*\})?$")
HEAD_REV_RE = re.compile(r"^(?:HEAD|@)(?:[~^].*|@\{.*\})?$")
BINARY_MAGIC_PREFIXES = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x7fELF",
    b"GIF87a",
    b"GIF89a",
    b"\x1f\x8b",
    b"BZh",
    b"\xfd7zXZ\x00",
)


class Refuse(Exception):
    """用法或名单问题：退出 2。信息里不许带用户给的值。"""


class Hit(NamedTuple):
    cls: str
    rule: str
    start: int
    end: int


# ---------- 通用规则 ----------

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])(?P<local>[A-Za-z0-9._%+-]+)@"
    r"(?P<domain>(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,})(?![A-Za-z0-9])"
)
EMAIL_OK_DOMAIN = re.compile(
    r"(?:[a-z0-9-]+\.)*example\.[a-z]{2,}(?:\.[a-z]{2})?|(?:.+\.)?(?:invalid|test)|test\.local|users\.noreply\.github\.com"
)
# `git@<主机>` 是 ssh 地址，只对公共代码托管站放行（GitHub 连同子域，和 tools/privacy_gate.py 的认法一致）。
GIT_HOST_OK = re.compile(r"(?:[a-z0-9-]+\.)*github\.com|gitlab\.com|bitbucket\.org|codeberg\.org")
NOREPLY_DOMAIN_OK = frozenset({"github.com", "anthropic.com"})
# systemd 带实例的单元名 <名>@<实例>.<后缀>。这七个都不是 IANA 的顶级域名；target 是，不放。
UNIT_SUFFIXES = frozenset({"service", "socket", "timer", "mount", "path", "slice", "scope"})
# icon@2x.png 这类倍率图的文件名不是邮箱。只认「倍率.图片后缀」：单看后缀会放过 <邮箱>.json 这种导出文件名。
SCALED_IMAGE = re.compile(r"\d+(?:\.\d+)?x\.(?:png|jpe?g|gif|svg|webp)")

HOME_NAMES_OK = frozenset({"owner", "example", "u", "user", "runner", "me"})
NAME = r"(?P<name>[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*)"
PATH_RULES = (
    # 仓库里的相对路径 src/home/…、x-y/home/… 不算；/mnt/c/Users/…、/Volumes/Data/Users/…、紧贴选项的 -I/home/… 算。
    # 选项的连字符在文字最开头、或者前面不是字母、数字、下划线、连字符时，就当选项。
    re.compile(r"(?:(?<![A-Za-z0-9_.~)-])|(?<=/mnt/[a-z])|(?<=/Data)|(?<=(?<![A-Za-z0-9_-])-[A-Za-z]))/(?:home|Users)/"
               + NAME),
    re.compile(r"(?<![A-Za-z0-9_-])-(?:home|Users)-(?P<name>[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)"),
    re.compile(r"%(?:25)*2[Ff](?:home|Users)%(?:25)*2[Ff]" + NAME),
)

IPV4_RE = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?!\.?\d)")
# 私网三段和组网地址段，写成整数，免得本文件自己命中。
PRIVATE_NETS = tuple(
    ipaddress.ip_network((first << 24 | second << 16, bits))
    for first, second, bits in ((10, 0, 8), (172, 16, 12), (192, 168, 16), (100, 64, 10))
)
IPV6_LOCAL_RE = re.compile(r"(?<![0-9A-Za-z:])[fF][cdCD][0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{0,4}){2,7}(?![0-9A-Za-z])")
TAILNET_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+(?:ts\.net|beta\.tailscale\.net)(?![A-Za-z0-9-])", re.IGNORECASE
)
# 内网后缀的主机名。.local、.internal 在代码里太常见（threading.local、settings.local.json），只认紧跟 :// 的。
_HOST_LABELS = r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"
INTERNAL_HOST_RE = re.compile(
    rf"(?<![A-Za-z0-9.-]){_HOST_LABELS}(?:lan|corp|intranet|localdomain|home\.arpa)(?![A-Za-z0-9-])"
    rf"|(?<=://){_HOST_LABELS}(?:local|internal)(?!\.?[A-Za-z0-9-])",
    re.IGNORECASE,
)
INTERNAL_HOST_OK = frozenset({"host.docker.internal", "gateway.docker.internal"})

# 别的仓库的单号写法：<名字>#<数字>、<组织>/<名字>#<数字>，命中的是井号前面那一段。前面不许连着路径里的字符，
# 所以匹配总从整串路径的开头起：斜杠超过一个的（网址、相对路径，含紧跟 :// 的主机）对不上，不报。
REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:(?P<org>[A-Za-z][A-Za-z0-9_-]+)/)?(?P<name>[A-Za-z][A-Za-z0-9_.-]+)(?=#\d+(?![A-Za-z0-9]))"
)
# 内置的通用词：只放行不带组织的写法，不分大小写。
REF_WORDS_OK = frozenset({
    "pr", "mr", "issue", "issues", "pull", "gh", "pkcs", "fix", "fixes", "fixed", "close", "closes", "closed",
    "resolve", "resolves", "resolved", "bug", "ticket", "task", "step", "item",
})

# 交办人 + （日期、时间、单号、「说／定／问…」）+ 引号。中间夹了别的动作（例如「点」某个按钮）不算原话。
_WHO = r"(?<![A-Za-z0-9_])(?:Owner(?![A-Za-z0-9_])|交办人)"
_MARK = (
    r"(?:[\s，,、:：（(）)·—*`-]|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}|\d{1,2}\s*月\s*\d{1,2}\s*日|YYYY-MM-DD"
    r"|\d{1,2}:[\dx]{2}|#\d+|R\d+|Q\d+|Q-[A-Z][A-Z0-9-]*(?:=\w)?)"
)
_VERB = (
    r"(?:原话|说|定|问|答|回复?|写|要求|确认|选|拍板|批准?|同意|反馈|提出|指出|强调|补充|点名|决定|一句|的话"
    r"|今天|昨天|当天|后来|又|也|还|只|仅|已|再|明确|是|过|了|的原话|说的|道|said|says|wrote|asked|chose|replied)"
)
_QUOTED = r"(?:「[^」\n]{2,}|『[^』\n]{2,}|“[^”\n]{2,}|\\?\"(?=[^\"\\\n]*[一-鿿])[A-Za-z0-9一-鿿][^\"\\\n]+)"
SPEECH_RULES = (
    re.compile(rf"{_WHO}(?:{_MARK}|{_VERB}){{0,24}}{_QUOTED}"),
    # 中间夹了别的话，但引号紧跟着「说」「问」「原话」的也算。
    re.compile(rf"{_WHO}[^「」『』“”\"。；\n]{{1,16}}(?:说过?|问过?|原话)[是：:，,\s]*{_QUOTED}"),
    re.compile(rf"[「『“][^「『“」』”\n]{{4,}}[」』”]\s*(?:[（(]|—{{1,2}}|--)\s*{_WHO}(?:{_MARK}|{_VERB}){{0,24}}(?=[）)\s，,。；;]|$)",
               re.MULTILINE),
)

SAID_RE = re.compile(r'"(?:said|quote)"\s*:\s*(?P<value>"(?:[^"\\\n]|\\.)*")')
HAN_RE = re.compile(r"[㐀-䶿一-鿿]")
NOT_WORD_RE = re.compile(r"[\W_]+")

QID_RE = re.compile(r"(?<![A-Za-z0-9_-])Q-(?!DEMO|EXAMPLE)[A-Z][A-Za-z0-9_-]*")


def email_ok(local: str, domain: str) -> bool:
    local, domain = local.lower(), domain.lower()
    return (
        (local == "git" and GIT_HOST_OK.fullmatch(domain) is not None)
        or (local == "noreply" and domain in NOREPLY_DOMAIN_OK)
        or domain.rpartition(".")[2] in UNIT_SUFFIXES
        or EMAIL_OK_DOMAIN.fullmatch(domain) is not None
        or SCALED_IMAGE.fullmatch(domain) is not None
    )


def private_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return any(address in net for net in PRIVATE_NETS)


# ---------- 名单 ----------


TOKEN_RE = re.compile(r"[a-z0-9]+")


def term_pattern(term: str, word: bool) -> str:
    """一个词的正则：连字符、下划线、空格当成同一个分隔符；整词指两头不再连着字母或数字。"""
    body = "[-_ ]".join(re.escape(part) for part in re.split(r"[-_ ]", term))
    if word:
        head = r"(?<![A-Za-z0-9])" if re.match(r"[A-Za-z0-9]", term) else ""
        tail = r"(?![A-Za-z0-9])" if re.search(r"[A-Za-z0-9]\Z", term) else ""
        body = head + body + tail
    return body


class Term(NamedTuple):
    pattern: re.Pattern
    key: str
    token: bool  # key 是整词里的一段，按切好的词查；否则按子串查


def compile_term(term: str, word: bool = True) -> Term:
    """短词必须整词且区分大小写；其余不分大小写。"""
    short = len(term) < SHORT_TERM
    word = word or short
    runs = TOKEN_RE.findall(term.lower()) if word else []
    key = max(runs or re.split(r"[-_ ]", term.lower()), key=len)
    return Term(re.compile(term_pattern(term, word), 0 if short else re.IGNORECASE), key, bool(runs))


class Words:
    """一段文字里有哪些词：名单有几百条，逐条跑正则太慢，先用它排除不可能命中的。"""

    def __init__(self, text: str) -> None:
        self.lower = text.lower()
        self.tokens = frozenset(TOKEN_RE.findall(self.lower))

    def may_have(self, term: Term) -> bool:
        return term.key in self.tokens if term.token else term.key in self.lower


class Entry(NamedTuple):
    cls: str
    rule: str
    term: Term
    allow: tuple[Term, ...]


class Terms(NamedTuple):
    entries: tuple[Entry, ...]
    allow: tuple[Term, ...]
    counts: dict[str, int]
    digest: str


def check_words(value: object, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise Refuse(f"名单格式不对：{where} 要是非空字符串的列表")
    return [item.strip() for item in value]


def read_terms_source() -> bytes:
    raw = os.environ.get(TERMS_ENV, "")
    if raw.strip():
        return os.fsencode(raw)
    path = Path.home() / TERMS_FILE
    try:
        with open(path, "rb") as handle:
            if stat.S_IMODE(os.fstat(handle.fileno()).st_mode) != 0o600:
                raise Refuse(f"名单文件 ~/{TERMS_FILE} 的权限必须是 600")
            return handle.read()
    except FileNotFoundError:
        raise Refuse(f"名单缺失：没有环境变量 {TERMS_ENV}，也没有 ~/{TERMS_FILE}；只跑通用规则要显式加 --rules-only") from None
    except OSError:
        raise Refuse(f"名单文件 ~/{TERMS_FILE} 读不了") from None


def load_terms() -> Terms:
    source = read_terms_source()
    try:
        data = json.loads(source.decode("utf-8"))
    except ValueError:
        raise Refuse("名单不是合法的 JSON") from None
    if not isinstance(data, dict) or not set(data) <= {*LIST_CLASSES, "allow"}:
        raise Refuse("名单格式不对：顶层只许有 " + "、".join((*LIST_CLASSES, "allow")))
    entries, counts = [], {}
    for cls in LIST_CLASSES:
        rows = data.get(cls, [])
        if not isinstance(rows, list):
            raise Refuse(f"名单格式不对：{cls} 要是列表")
        counts[cls] = len(rows)
        for index, row in enumerate(rows, 1):
            where = f"{cls} 第 {index} 条"
            if not isinstance(row, dict) or not set(row) <= {"term", "word", "allow"}:
                raise Refuse(f"名单格式不对：{where}只许有 term、word、allow")
            term = check_words([row.get("term")], f"{where}的 term")[0]
            word = row.get("word", True)
            if not isinstance(word, bool):
                raise Refuse(f"名单格式不对：{where}的 word 要是 true 或 false")
            allow = tuple(compile_term(item) for item in check_words(row.get("allow", []), f"{where}的 allow"))
            entries.append(Entry(cls, f"L{index}", compile_term(term, word), allow))
    if not entries:
        raise Refuse("名单缺失：名单里一条都没有")
    allow_words = check_words(data.get("allow", []), "allow")
    counts["allow"] = len(allow_words)
    return Terms(tuple(entries), tuple(compile_term(item) for item in allow_words), counts,
                 hashlib.sha256(source).hexdigest())


def allow_spans(line: str, terms: Iterable[Term]) -> list[tuple[int, int]]:
    """放行词在这一行里的范围，各自扩到所在的整个标识符。"""
    spans = []
    for term in terms:
        for match in term.pattern.finditer(line):
            start, end = match.span()
            while start > 0 and line[start - 1].isascii() and (line[start - 1].isalnum() or line[start - 1] == "_"):
                start -= 1
            while end < len(line) and line[end].isascii() and (line[end].isalnum() or line[end] == "_"):
                end += 1
            spans.append((start, end))
    return spans


# ---------- 扫描 ----------


class Scanner:
    def __init__(self, classes: Iterable[str], terms: Terms | None, root: Path | None) -> None:
        self.classes = frozenset(classes)
        self.terms = terms
        self.entries = terms.entries if terms else ()
        self.fiction = self._load_fiction(root)
        self.fiction_seen: dict[str, bool] = {}
        self.examples = self._load_examples(root)

    @staticmethod
    def _load_fiction(root: Path | None) -> list[str]:
        folders = [Path(__file__).resolve().parent.parent / "privacy-fiction"]
        folders += [root / name for name in FICTION_DIRS] if root else []
        sentences = set()
        for folder in folders:
            for path in folder.glob("*.txt"):
                for line in path.read_text(encoding="utf-8").splitlines():
                    sentences.add(NOT_WORD_RE.sub("", line))
        return sorted(sentences - {""})

    @staticmethod
    def _load_examples(root: Path | None) -> frozenset[str]:
        path = root / EXAMPLES_FILE if root else None
        if path is None or not path.is_file():
            return frozenset()
        lines = (line.strip().lower() for line in path.read_text(encoding="utf-8").splitlines())
        return frozenset(line for line in lines if line and not line.startswith("#"))

    def _is_fiction(self, value: str) -> bool:
        if value not in self.fiction_seen:
            self.fiction_seen[value] = any(
                value in sentence * (len(value) // len(sentence) + 2) for sentence in self.fiction
            )
        return self.fiction_seen[value]

    def _generic(self, text: str, suffix: str) -> Iterator[Hit]:
        for match in EMAIL_RE.finditer(text):
            if not email_ok(match["local"], match["domain"]):
                yield Hit("email", "1", *match.span())
        for index, pattern in enumerate(PATH_RULES, 1):
            for match in pattern.finditer(text):
                if match["name"].lower() not in HOME_NAMES_OK:
                    yield Hit("path", str(index), *match.span("name"))
        for index, pattern in enumerate((IPV4_RE, IPV6_LOCAL_RE, TAILNET_RE), 1):
            for match in pattern.finditer(text):
                if match[0].lower() not in self.examples and (index > 1 or private_ip(match[0])):
                    yield Hit("machine", str(index), *match.span())
        for match in INTERNAL_HOST_RE.finditer(text):
            name = match[0].lower()
            if name not in self.examples and name not in INTERNAL_HOST_OK and not EMAIL_OK_DOMAIN.fullmatch(name):
                yield Hit("machine", "4", *match.span())
        for match in REF_RE.finditer(text):
            name = match[0].lower()
            if name not in self.examples and not (match["org"] is None and name in REF_WORDS_OK):
                yield Hit("project", "1", *match.span())
        for index, pattern in enumerate(SPEECH_RULES, 1):
            for match in pattern.finditer(text):
                yield Hit("speech", str(index), *match.span())
        for match in QID_RE.finditer(text):
            yield Hit("qid", "1", *match.span())
        if suffix in (".json", ".jsonl"):
            for match in SAID_RE.finditer(text):
                try:
                    value = json.loads(match["value"], strict=False)
                except ValueError:
                    value = match["value"]
                value = NOT_WORD_RE.sub("", value)
                if len(HAN_RE.findall(value)) >= SAID_MIN_HAN and not self._is_fiction(value):
                    yield Hit("said", "1", *match.span("value"))

    def find(self, text: str, suffix: str = "", every_class: bool = False) -> Iterator[Hit]:
        """一段文字里的全部命中，已去掉放行的。"""
        lines: dict[int, str] = {}

        def allowed(hit: Hit, allow: tuple[Term, ...]) -> bool:
            if not allow:
                return False
            begin = text.rfind("\n", 0, hit.start) + 1
            if begin not in lines:
                stop = text.find("\n", begin)
                lines[begin] = text[begin:] if stop < 0 else text[begin:stop]
            return any(start <= hit.start - begin and hit.end - begin <= end
                       for start, end in allow_spans(lines[begin], allow))

        shared = self.terms.allow if self.terms else ()
        for hit in self._generic(text, suffix):
            if (every_class or hit.cls in self.classes) and not allowed(hit, shared):
                yield hit
        words = Words(text) if self.entries else None
        for entry in self.entries:
            if (every_class or entry.cls in self.classes) and words.may_have(entry.term):
                for match in entry.term.pattern.finditer(text):
                    hit = Hit(entry.cls, entry.rule, *match.span())
                    if not allowed(hit, shared + entry.allow):
                        yield hit

    def safe_name(self, name: str) -> str:
        """能打印的文件名：任何一类的命中（不看 --classes）都盖掉，空白和控制字符转义。"""
        covered = set()
        for hit in self.find(name, every_class=True):
            covered.update(range(hit.start, hit.end))
        name = "".join("" if index in covered and index - 1 in covered else MASK if index in covered else char
                       for index, char in enumerate(name))
        return re.sub(r"[\s\x00-\x20\x7f-\x9f\ud800-\udfff]", lambda match: f"%{ord(match[0]):02X}", name)


class Report:
    def __init__(self, scanner: Scanner) -> None:
        self.scanner = scanner
        self.rows: dict[tuple[str, str, int, str], None] = {}

    def add_text(self, text: str, where: str, suffix: str = "", numbers: list[int] | None = None) -> None:
        """`numbers` 是每一行的真实行号；不给就从 1 数。"""
        hits = list(self.scanner.find(text, suffix))
        if not hits:
            return
        breaks = [match.start() for match in re.finditer("\n", text)]
        rows = []
        for hit in hits:
            index = bisect.bisect_left(breaks, hit.start)
            rows.append((hit.cls, where, numbers[index] if numbers else index + 1, hit.rule))
        for row in sorted(rows, key=lambda item: item[2]):
            self.rows[row] = None

    def add_name(self, name: str, where: str) -> None:
        for hit in self.scanner.find(name):
            self.rows[(hit.cls, where, 0, hit.rule)] = None

    def show(self, counts: bool, classes: Iterable[str]) -> None:
        if counts:
            for cls in classes:
                print(cls, sum(1 for row in self.rows if row[0] == cls))
        else:
            for cls, where, line, rule in self.rows:
                print(f"{cls} {where}:{line} {rule}")


# ---------- git ----------


def git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in GIT_ENV_DROP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def git_argv(repo: Path, *args: str) -> list[str]:
    return ["git", "--no-replace-objects", "-C", str(repo), "-c", "core.quotePath=false", "-c", "log.showSignature=false",
            "-c", "log.showRoot=true", *args]


def git(repo: Path, *args: str, stdin: bytes = b"", problem: str) -> bytes:
    # git 的报错可能带着文件名或分支名，不转出来。
    res = subprocess.run(git_argv(repo, *args), input=stdin, capture_output=True, env=git_env())
    if res.returncode != 0:
        raise Refuse(problem)
    return res.stdout


def toplevel(repo: Path) -> Path:
    out = git(repo, "rev-parse", "--show-toplevel", problem="--repo-dir 不是 git 检出")
    return Path(os.fsdecode(out.removesuffix(b"\n")))


def tracked(repo: Path, paths: list[str]) -> Iterator[tuple[str, str]]:
    """受控文件的（模式，相对检出根的路径）；合并冲突时同一个文件只给一次。"""
    out = git(repo, "ls-files", "-z", "-s", "--full-name", "--error-unmatch", "--", *(paths or [":/"]),
              problem="给的路径里有一个没有对上任何受版本控制的文件")
    seen = set()
    for record in out.split(b"\0"):
        if record:
            meta, _, name = record.partition(b"\t")
            if name not in seen:
                seen.add(name)
                yield meta[:6].decode("ascii"), os.fsdecode(name)


def staged_git_env(repo: Path, root: Path) -> dict[str, str]:
    """保留属于当前检出的 GIT_INDEX_FILE（如 git commit -a / <路径> 生成的临时索引），同时丢掉别的仓库的钩子变量。"""
    env = git_env()
    index_file = os.environ.get("GIT_INDEX_FILE")
    if not index_file:
        return env
    raw_git_dir = os.fsdecode(git(repo, "rev-parse", "--git-dir", problem="--repo-dir 不是 git 检出").removesuffix(b"\n"))
    git_dir_path = Path(raw_git_dir)
    repo_git_dir = (git_dir_path if git_dir_path.is_absolute() else repo / git_dir_path).resolve()
    env_git_dir = os.environ.get("GIT_DIR")
    if env_git_dir:
        same_repo = Path(os.path.abspath(env_git_dir)).resolve() == repo_git_dir
    else:
        abs_index = Path(os.path.abspath(index_file)).resolve()
        if repo_git_dir in abs_index.parents:
            same_repo = True
        else:
            probe = subprocess.run(git_argv(Path("."), "rev-parse", "--show-toplevel"), capture_output=True, env=env)
            same_repo = (
                probe.returncode == 0
                and Path(os.fsdecode(probe.stdout.removesuffix(b"\n"))).resolve() == root.resolve()
            )
    if same_repo:
        env["GIT_INDEX_FILE"] = os.path.abspath(index_file)
        for key in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


def staged_entries(repo: Path, root: Path, paths: list[str]) -> list[tuple[str, str, str]]:
    """暂存区受控条目的（模式，对象号，相对检出根的路径）；合并冲突时同一个文件只给一次。"""
    cmd = ["ls-files", "-z", "-s", "--full-name"]
    if paths:
        cmd.append("--error-unmatch")
    cmd.extend(["--", *(paths or [":/"])])
    res = subprocess.run(git_argv(repo, *cmd), input=b"", capture_output=True, env=staged_git_env(repo, root))
    if res.returncode != 0:
        raise Refuse("给的路径里有一个没有对上任何受版本控制的文件")
    entries: list[tuple[str, str, str]] = []
    seen: set[bytes] = set()
    for record in res.stdout.split(b"\0"):
        if not record:
            continue
        meta, _, raw_name = record.partition(b"\t")
        if raw_name in seen:
            continue
        seen.add(raw_name)
        fields = meta.decode("ascii").split()
        if len(fields) < 2:
            raise Refuse("暂存区索引格式不对")
        entries.append((fields[0][:6], fields[1], os.fsdecode(raw_name)))
    return entries


def read_staged_blobs(repo: Path, root: Path, oids: Iterable[str]) -> dict[str, bytes]:
    """用一次 `git cat-file --batch` 批量读取暂存区对象内容。"""
    unique_oids = list(dict.fromkeys(oids))
    if not unique_oids:
        return {}
    feed = "".join(f"{oid}\n" for oid in unique_oids).encode("ascii")
    res = subprocess.run(git_argv(repo, "cat-file", "--batch"), input=feed, capture_output=True,
                         env=staged_git_env(repo, root))
    if res.returncode != 0:
        raise Refuse("暂存区对象读不了")
    out = res.stdout
    pos = 0
    blobs: dict[str, bytes] = {}
    for oid in unique_oids:
        nl = out.find(b"\n", pos)
        if nl < 0:
            raise Refuse("暂存区对象读不了")
        header = out[pos:nl].decode("ascii", "replace").split()
        pos = nl + 1
        if len(header) != 3 or header[0] != oid or header[1] != "blob" or not header[2].isdigit():
            raise Refuse("暂存区对象读不了")
        size = int(header[2])
        end = pos + size
        if end + 1 > len(out) or out[end:end + 1] != b"\n":
            raise Refuse("暂存区对象读不了")
        blobs[oid] = out[pos:end]
        pos = end + 1
    return blobs


def _is_readable_text(text: str) -> bool:
    """判断解码结果是否为正常可读文本（允许极少量截断替身符或 ANSI 控制序列）。"""
    if not text:
        return True
    bad = sum(
        1 for ch in text
        if ch == "\ufffd"
        or (0xD800 <= ord(ch) <= 0xDFFF)
        or (ord(ch) < 32 and ch not in "\n\r\t\x0c\x1b")
        or ord(ch) == 127
    )
    # 8000 字节截断处可能正好切开最后一个多字节 UTF-8 字符，容许至多 1 个替身符。
    return bad <= max(1, len(text) // 50)


def _detect_utf16(data: bytes) -> tuple[str, int] | None:
    """能按 UTF-16LE/BE 解码时返回 `(编码名, BOM 长度)`，否则返回 None。"""
    if not data or data.startswith(BINARY_MAGIC_PREFIXES):
        return None
    if data.startswith(b"\xff\xfe") and not data.startswith(b"\xff\xfe\x00\x00"):
        return "utf-16-le", 2
    if data.startswith(b"\xfe\xff"):
        return "utf-16-be", 2
    probe = data[:BINARY_PROBE]
    if b"\x00" not in probe or len(probe) < 2:
        return None
    even = probe[0::2]
    odd = probe[1::2]
    even_zero = even.count(0)
    odd_zero = odd.count(0)
    if odd_zero == even_zero:
        return None
    if odd_zero > even_zero:
        codec, major, minor, half = "utf-16-le", odd_zero, even_zero, len(odd)
    else:
        codec, major, minor, half = "utf-16-be", even_zero, odd_zero, len(even)
    if major < (1 if len(probe) == 2 else 2):
        return None
    if major * 10 < half * 3 or minor * 10 > major:
        return None
    even_len = len(probe) - (len(probe) % 2)
    sample = probe[:even_len].decode(codec, "replace")
    if not _is_readable_text(sample):
        return None
    return codec, 0


def is_binary(data: bytes) -> bool:
    if not data:
        return False
    if data.startswith(BINARY_MAGIC_PREFIXES):
        return True
    if _detect_utf16(data) is not None:
        return False
    probe = data[:BINARY_PROBE]
    if b"\x00" not in probe:
        return False
    if probe.count(0) * 4 > len(probe) and len(probe) >= 16:
        return True
    stripped = probe.replace(b"\x00", b"")
    if not stripped:
        return len(probe) >= 16
    return not _is_readable_text(stripped.decode("utf-8", "replace"))


def decode_text(data: bytes) -> str:
    """共享文本解码：支持 UTF-16LE/BE（含奇数切片对齐清洗）和夹带 NUL 的 UTF-8 文本。"""
    if not data:
        return ""
    utf16 = _detect_utf16(data)
    if utf16 is not None:
        codec, bom = utf16
        body = data[bom:]
        even_len = len(body) - (len(body) % 2)
        return body[:even_len].decode(codec, "replace").replace("\x00", "")
    return data.decode("utf-8", "replace").replace("\x00", "")


def read_tracked(root: Path, mode: str, name: str) -> bytes | None:
    """受控文件在工作树里的内容；子模块、工作树里已删掉的给 None。"""
    path = root / name
    try:
        if mode == "120000" and path.is_symlink():
            return os.fsencode(os.readlink(path))
        return None if mode == "160000" else path.read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    except OSError:
        raise Refuse("有受版本控制的文件读不了") from None


# ---------- commits ----------

HUNK_RE = re.compile(rb"^(@@+) ((?:-\d+(?:,\d+)? )+)\+(\d+)(?:,(\d+))? @@+")


def added_lines(repo: Path, shas: list[str]) -> Iterator[tuple[str, str, bool, list[tuple[int, bytes]]]]:
    """逐个提交、逐个文件给出（提交，文件名，是不是新文件名，新增的行）。合并提交只算各父提交里都没有的行。"""
    argv = git_argv(repo, "log", "--no-walk=unsorted", "--stdin", "--format=%x01%H", "-p", "-c", "-M", "-U0", "--text",
                    "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")
    sha = name = ""
    fresh = False
    rows: list[tuple[int, bytes]] = []
    old: list[int] = []
    new = number = 0
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_env())
    with proc:
        # rev-list 已经全部算完，git 要读完标准输入才开始输出，这里不会互相等。
        proc.stdin.write("".join(f"{item}\n" for item in shas).encode("ascii"))
        proc.stdin.close()
        for raw in proc.stdout:
            line = raw.removesuffix(b"\n")
            if new > 0 or any(count > 0 for count in old):
                marks = line[:len(old)]
                if line.startswith(b"\\"):
                    continue
                if b"-" in marks:
                    old = [count - (mark == 45) for count, mark in zip(old, marks)]
                    continue
                old = [count - (mark == 32) for count, mark in zip(old, marks)]
                if marks == b"+" * len(old):
                    rows.append((number, line[len(old):]))
                new -= 1
                number += 1
            elif line.startswith((b"\x01", b"diff --")):
                if sha and (rows or fresh):
                    yield sha, name, fresh, rows
                rows, fresh, name = [], False, ""
                if line.startswith(b"\x01"):
                    sha = line[1:].decode("ascii")
                elif line.startswith(b"diff --git "):
                    both = line[len(b"diff --git "):]  # a/X b/X，两半一样长
                    name = os.fsdecode(both[len(both) // 2 + 1:].strip(b'"'))[2:]
                else:
                    name = os.fsdecode(line.split(b" ", 2)[2].strip(b'"'))
            elif line.startswith(b"new file mode "):
                fresh = True
            elif line.startswith(b"rename to "):
                name, fresh = os.fsdecode(line[len(b"rename to "):].strip(b'"')), True
            elif match := HUNK_RE.match(line):
                old = [int(part.partition(b",")[2] or 1) for part in match[2].split()]
                number, new = int(match[3]), int(match[4] if match[4] is not None else 1)
        if sha and (rows or fresh):
            yield sha, name, fresh, rows
    if proc.returncode != 0:
        raise Refuse("git log 失败")


def strip_ref_prefix(ref: str) -> str:
    """剥去 Git 标准引用层级前缀，保留供扫描的分支/标签本体。"""
    return REF_PREFIX_RE.sub("", ref)


def _rev_ref_names(revs: Iterable[str]) -> Iterator[str]:
    for rev in revs:
        body = rev[1:] if rev.startswith("^") else rev
        parts = body.split("...") if "..." in body else body.split("..") if ".." in body else [body]
        for part in parts:
            if not part or HEAD_REV_RE.fullmatch(part) or SHA_REV_RE.fullmatch(part):
                continue
            yield strip_ref_prefix(part)


def pre_push_revs(repo: Path, report: Report, parts: set[str]) -> list[str]:
    """读 git 给推送钩子的引用行：检查引用名，返回要扫的修订。删除引用的行不用扫。"""
    tips, bases = [], []
    for row in sys.stdin.buffer.read().splitlines():
        fields = os.fsdecode(row).split(" ")
        if len(fields) != 4 or not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", fields[i]) for i in (1, 3)):
            raise Refuse("标准输入不是 git 给推送钩子的引用行")
        if set(fields[1]) == {"0"}:
            continue
        tips.append(fields[1])
        bases += [fields[3]] if set(fields[3]) != {"0"} else []
        if "ref" in parts:
            report.add_name(strip_ref_prefix(fields[2]), "ref")
    if bases:
        # 远端有、本地没有的提交没法当排除项，去掉它只会多扫。
        out = git(repo, "cat-file", "--batch-check=%(objecttype)", stdin="\n".join(bases).encode() + b"\n",
                  problem="git cat-file 失败")
        bases = [sha for sha, kind in zip(bases, out.splitlines()) if kind in (b"commit", b"tag")]
    return tips + [f"^{sha}" for sha in bases] if tips else []


def scan_commits(repo: Path, revs: list[str], parts: set[str], pre_push: bool, report: Report,
                 refs: list[str] | None = None) -> None:
    if any(rev.startswith("-") or "\n" in rev for rev in revs):
        raise Refuse("修订写法不对")
    if any("\n" in item for item in (refs or ())):
        raise Refuse("引用写法不对")
    if pre_push:
        pushed = pre_push_revs(repo, report, parts)
        if not pushed:
            return
        revs = pushed + revs
    elif not revs:
        raise Refuse("commits 要给修订范围，或者用 --pre-push")
    elif "ref" in parts:
        branch = subprocess.run(git_argv(repo, "symbolic-ref", "-q", "HEAD"), capture_output=True, env=git_env())
        head_ref = os.fsdecode(branch.stdout.strip())
        if head_ref:
            report.add_name(strip_ref_prefix(head_ref), "ref")
        for ref_name in _rev_ref_names(revs):
            report.add_name(ref_name, "ref")
    if "ref" in parts and refs:
        for ref_name in refs:
            if ref_name:
                report.add_name(strip_ref_prefix(ref_name), "ref")
    shas = git(repo, "rev-list", "--stdin", stdin="".join(f"{rev}\n" for rev in revs).encode("utf-8", "surrogateescape"),
               problem="修订范围认不出").decode("ascii").split()
    if not shas:
        return
    feed = "".join(f"{sha}\n" for sha in shas).encode("ascii")
    if parts & {"message", "email"}:
        out = git(repo, "log", "--no-walk=unsorted", "--stdin", "--encoding=UTF-8", "-z", "--format=%H%n%ae%n%ce%n%B",
                  stdin=feed, problem="git log 失败")
        for record in out.decode("utf-8", "replace").split("\0"):
            if record:
                sha, author, committer, message = record.split("\n", 3)
                if "email" in parts:
                    report.add_text(author, f"{sha[:12]}/author")
                    report.add_text(committer, f"{sha[:12]}/committer")
                if "message" in parts:
                    report.add_text(message, f"{sha[:12]}/message")
    if "lines" in parts:
        for sha, name, fresh, rows in added_lines(repo, shas):
            where = f"{sha[:12]}/{report.scanner.safe_name(name)}"
            if fresh:
                report.add_name(name, where)
            data = b"\n".join(line for _number, line in rows)
            if not is_binary(data):
                report.add_text(decode_text(data), where, Path(name).suffix.lower(),
                                [number for number, _line in rows])


# ---------- rewrite ----------


def in_checkout(path: Path) -> bool:
    places = {Path(os.path.abspath(path)), path.resolve()}
    return any((parent / ".git").exists() or parent.name == ".git" for place in places for parent in place.parents)


def load_map(path: Path) -> list[tuple[str, str]]:
    if in_checkout(path):
        raise Refuse("--map 的文件在 git 检出里：对照表就是隐私值，放到检出外面再跑")
    try:
        pairs = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=list)
    except OSError:
        raise Refuse("--map 的文件读不了") from None
    except ValueError:
        raise Refuse("对照表不是合法的 JSON") from None
    if not isinstance(pairs, list) or not pairs or not all(isinstance(pair, tuple) for pair in pairs):
        raise Refuse('对照表要是非空的 JSON 对象 {"旧词": "新词"}')
    for index, (old, new) in enumerate(pairs, 1):
        if not old.strip() or old != old.strip() or not isinstance(new, str) or re.search(r"[\r\n]", old + new):
            raise Refuse(f"对照表第 {index} 条格式不对：旧词、新词要是单行字符串，旧词两头不许有空白")
    return pairs


def reshape(old: str, new: str, found: str) -> str:
    """新词跟着原文的大小写形式和分隔符走，标识符换完还是标识符。"""
    used, wanted = set(re.findall(r"[-_ ]", found)), set(re.findall(r"[-_ ]", old))
    if len(used) == len(wanted) == 1:
        new = new.replace(wanted.pop(), used.pop())
    if re.sub(r"[-_ ]", "-", found) == re.sub(r"[-_ ]", "-", old):
        return new
    if found.isupper():
        return new.upper()
    if found.islower():
        return new.lower()
    parts = re.split(r"[-_ ]", found)
    if len(parts) > 1 and all(part[:1].isupper() for part in parts):
        return re.sub(r"(?<![A-Za-z0-9])[a-z]", lambda match: match[0].upper(), new)
    return new[:1].upper() + new[1:] if found[:1].isupper() else new


def rewrite(repo: Path, paths: list[str], map_file: Path, dry_run: bool) -> None:
    terms = load_terms()
    pairs = load_map(map_file)
    allow = terms.allow + tuple(term for entry in terms.entries for term in entry.allow)
    olds = [compile_term(old) for old, _new in pairs]
    for index, (old, new) in enumerate(pairs, 1):
        if allow_spans(old, allow):
            raise Refuse(f"对照表第 {index} 条和名单的 allow 冲突，一条都没有换")
        forms = {new, new.upper(), new.lower(), new[:1].upper() + new[1:]}
        if any(term.pattern.search(form) for term in olds for form in forms):
            raise Refuse(f"对照表第 {index} 条的新词里含有某条旧词，再跑一次会接着变，一条都没有换")
    # 长的在前，短的旧词不抢长的。
    order = sorted(range(len(pairs)), key=lambda index: -len(pairs[index][0]))
    root = toplevel(repo)
    done = [0] * len(pairs)
    changed: list[tuple[Path, bytes]] = []

    def union_of(text: str) -> re.Pattern | None:
        """这个文件里可能出现的旧词合成一条正则，组名 r<第几条>。"""
        words = Words(text)
        found = [f"(?P<r{index}>(?{'' if olds[index].pattern.flags & re.IGNORECASE else '-'}i:{olds[index].pattern.pattern}))"
                 for index in order if words.may_have(olds[index])]
        return re.compile("|".join(found)) if found else None

    def replace_line(union: re.Pattern, line: str) -> str:
        if not union.search(line):
            return line
        kept = allow_spans(line, allow)

        def swap(match: re.Match) -> str:
            if any(start < match.end() and match.start() < end for start, end in kept):
                return match[0]
            index = int(match.lastgroup[1:])
            done[index] += 1
            return reshape(*pairs[index], match[0])

        return union.sub(swap, line)

    for mode, name in tracked(repo, paths):
        path = root / name
        data = None if mode == "120000" or path.is_symlink() else read_tracked(root, mode, name)
        if data is None or is_binary(data) or _detect_utf16(data) is not None:
            continue
        text = data.decode("utf-8", "surrogateescape")
        if union := union_of(text):
            result = "\n".join(replace_line(union, line) for line in text.split("\n")).encode("utf-8", "surrogateescape")
            if result != data:
                changed.append((path, result))
    if not dry_run:
        for path, data in changed:
            path.write_bytes(data)
    for index, count in enumerate(done, 1):
        print(f"第 {index} 条 {count}")
    print(f"{'会改' if dry_run else '已改'} {sum(done)} 处，{len(changed)} 个文件")


# ---------- 命令行 ----------


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse 的原话会带上用户给的参数，参数里可能就有名单词。
        raise Refuse("参数不对，看 --help")


def csv_of(choices: tuple[str, ...]):
    def parse(value: str) -> list[str]:
        picked = [item.strip() for item in value.split(",")]
        if not set(picked) <= set(choices):
            raise argparse.ArgumentTypeError("不认识的取值")
        return [item for item in choices if item in picked]
    return parse


def build_parser() -> Parser:
    parser = Parser(description="隐私扫描与批量替换；输出不带命中的值。", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)

    def command(name: str, text: str, scan: bool = True) -> Parser:
        sub = commands.add_parser(name, help=text, description=text, allow_abbrev=False)
        sub.add_argument("--repo-dir", type=Path, default=Path("."), help="检出目录，默认当前目录")
        if scan:
            sub.add_argument("--classes", type=csv_of(CLASSES), default=list(CLASSES), help="只查这几类，逗号分隔")
            sub.add_argument("--rules-only", action="store_true", help="不读名单，只跑通用规则")
            sub.add_argument("--counts", action="store_true", help="只打印类别和条数")
        return sub

    tree = command("tree", "扫受版本控制的文件和文件名")
    tree.add_argument("--strict", action="store_true", help="兼容保留：带不带结果一样，有命中都退出 1")
    tree.add_argument("--staged", action="store_true", help="从暂存区读取文件内容和符号链接目标，不读工作树")
    tree.add_argument("paths", nargs="*", help="只扫这些路径（git 路径写法）")
    command("text", "扫标准输入")
    commits = command("commits", "扫一段提交")
    commits.add_argument("--parts", type=csv_of(PARTS), default=list(PARTS), help="只查 message,email,ref,lines 里的几样")
    commits.add_argument("--pre-push", action="store_true",
                         help="从标准输入读 git 给推送钩子的引用行；另给的修订（如 ^<提交>）并进范围")
    commits.add_argument("--ref", action="append", default=[], dest="refs",
                         help="额外要扫的引用名，可传多次（如 CI 传入的分支或标签引用）")
    commits.add_argument("revs", nargs="*", help="修订范围，如 main..HEAD")
    replace = command("rewrite", "按对照表整词替换受版本控制的文件", scan=False)
    replace.add_argument("--map", type=Path, required=True, help='JSON 对象 {"旧词": "新词"}，放在任何 git 检出之外')
    replace.add_argument("--dry-run", action="store_true", help="只计数，不写文件")
    replace.add_argument("paths", nargs="*", help="只改这些路径（git 路径写法）")
    names = command("names", "核对名单版本", scan=False)
    names.add_argument("--fingerprint", action="store_true", required=True, help="打印各类条数和整份名单的 sha256")
    return parser


def run(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "names":
        terms = load_terms()
        for cls, count in terms.counts.items():
            print(cls, count)
        print("sha256", terms.digest)
        return 0
    if args.command == "rewrite":
        rewrite(args.repo_dir, args.paths, args.map, args.dry_run)
        return 0

    # account 只有名单规则；project 还有一条通用规则，--rules-only 时照跑。
    classes = [cls for cls in args.classes if not (args.rules_only and cls == "account")]
    if not classes:
        raise Refuse("--rules-only 时这几类没有规则可跑")
    terms = None if args.rules_only else load_terms()
    root = None
    if args.command == "text":
        probe = subprocess.run(git_argv(args.repo_dir, "rev-parse", "--show-toplevel"), capture_output=True, env=git_env())
        root = Path(os.fsdecode(probe.stdout.removesuffix(b"\n"))) if probe.returncode == 0 else None
    else:
        root = toplevel(args.repo_dir)
    scanner = Scanner(classes, terms, root)
    report = Report(scanner)
    if args.command == "text":
        report.add_text(decode_text(sys.stdin.buffer.read()), "stdin")
    elif args.command == "commits":
        scan_commits(args.repo_dir, args.revs, set(args.parts), args.pre_push, report, args.refs)
    else:
        if args.staged:
            entries = staged_entries(args.repo_dir, root, args.paths)
            blobs = read_staged_blobs(args.repo_dir, root, (oid for mode, oid, _name in entries if mode != "160000"))
            items = ((name, None if mode == "160000" else blobs[oid]) for mode, oid, name in entries)
        else:
            items = ((name, read_tracked(root, mode, name)) for mode, name in tracked(args.repo_dir, args.paths))
        for name, data in items:
            where = scanner.safe_name(name)
            report.add_name(name, where)
            if data is not None and not is_binary(data):
                report.add_text(decode_text(data), where, Path(name).suffix.lower())
    report.show(args.counts, classes)
    return 1 if report.rows else 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        code = run(sys.argv[1:])
        sys.stdout.flush()
        return code
    except Refuse as problem:
        print(f"privacy_scan: {problem}", file=sys.stderr)
    except Exception as problem:  # 堆栈和异常信息可能带着文件内容，只说类型和行号
        last = problem.__traceback__
        while last.tb_next:
            last = last.tb_next
        print(f"privacy_scan: 内部错误 {type(problem).__name__}（第 {last.tb_lineno} 行）", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
