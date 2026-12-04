#!/usr/bin/env python3
"""对外写 GitHub 的把关程序（issue #2752），由 `shim/gh`、`shim/git` 在 LEAD_PRIVACY=required 时调用。

  gh_guard.py gh <真 gh> <参数…>                      认识的命令才放行；要发布的文字先取全、扫干净
  gh_guard.py git-push <真 git> <push 前的参数个数> <参数…>  推往网络地址的先确认推送钩子在

放行就用 exec 换成真的程序，退出码、输出、信号都是它的。主动拒发一律退出 3；本程序自己出错也退出 3。
输出里只有类别、规则名、第几行和固定的提示，不打印命中的值，也不打印参数和文件名。隐私扫描调 `privacy_scan.py`，密钥扫描调固定版本的 gitleaks。

默认拒发：表外的子命令、写命令里认不出的选项都拒。加命令时照 `gh help <命令>` 补进下面的表。
"""
from __future__ import annotations

import os
import re
import signal
import sys
from typing import Any, Iterable, NamedTuple, NoReturn

sys.dont_write_bytecode = True  # 技能副本里不留 __pycache__

REFUSED = 3
FALSE_WORDS = ("0", "f", "F", "false", "FALSE", "False")


class Refuse(Exception):
    """不发。信息是给人看的固定文字，不许带用户给的值。"""


# ---------- 命令表 ----------

READ_GROUPS = frozenset("cache discussion gist issue label org pr project release repo ruleset run secret variable workflow".split())
READ_SUBS = frozenset("view list status diff checks watch download".split())
READ_PAIRS = frozenset({("auth", "status"), ("auth", "login"), ("auth", "git-credential"), ("repo", "clone"), ("pr", "checkout")})
SILENT_WRITES = frozenset({
    ("run", "rerun"), ("run", "cancel"), ("run", "delete"), ("workflow", "enable"), ("workflow", "disable"),
    ("issue", "pin"), ("issue", "lock"), ("pr", "ready"), ("pr", "update-branch"), ("cache", "delete"),
})

LEAD_ONLY = "建仓、改仓库、写加密设置和变量只由领队在交办人点头后做；工人发 BLOCKED 写明需要什么"
REFUSED_GROUPS = {"alias": "直接写完整的 gh 命令，不用别名", "extension": "用 gh 自带的命令，不装扩展"}
REFUSED_PAIRS = {
    ("gist", "create"): "改用 gh issue comment --body-file，长内容提交进仓库",
    ("gist", "edit"): "改用 gh issue comment --body-file，长内容提交进仓库",
    ("release", "upload"): "附件扫不了；把内容写进发布说明，用 gh release edit --notes-file",
    **{("repo", sub): LEAD_ONLY for sub in ("create", "edit", "delete", "rename", "archive", "fork", "sync")},
    **{(group, sub): LEAD_ONLY for group in ("secret", "variable") for sub in ("set", "delete")},
}

# 选项写成「长名/短名=种类」。种类：
#   bool 开关；skip 带值但不发布新文字（编号、已有的分支、登录名、要移除的标签）；text 值就是要发布的文字；
#   file 值是文件名，`-` 是标准输入；raw、field 是「键=值」，field 的值可以是 @文件；json 从标准输入读 JSON；
#   web、fill、unseen-switch 是开关，attach、unseen 带值，这五种一律拒。
COMMON = "repo/R=skip help/h=bool "
BODY = "body/b=text body-file/F=file "
NOTES = "title/t=text notes/n=text notes-file/F=file discussion-category=text target=skip verify-tag=bool latest=bool prerelease{p}=bool draft{d}=bool "
EDIT = (
    "title/t=text " + BODY + "attach=attach add-label=text add-assignee=skip add-project=text milestone/m=text "
    "remove-label=skip remove-assignee=skip remove-project=skip remove-milestone=bool "
)
COMMENT = BODY + "attach=attach editor/e=web web/w=web create-if-none=bool delete-last=bool edit-last=bool yes=bool "
CREATE = (
    "title/t=text " + BODY + "attach=attach assignee/a=skip label/l=text milestone/m=text project/p=text "
    "template/T=skip recover=unseen editor/e=web web/w=web "
)


class Command(NamedTuple):
    options: str
    need: tuple[tuple[str, ...], ...] = ()  # 每组至少给一个，否则 gh 会打开编辑器或逐项询问
    edits: bool = False  # 一个选项都不给就会逐项询问


TEXT_COMMANDS = {
    ("issue", "create"): Command(
        CREATE + "blocked-by=skip blocking=skip parent=skip type=text", (("title",), ("body", "body-file"))),
    ("issue", "edit"): Command(
        EDIT + "add-blocked-by=skip add-blocking=skip add-sub-issue=skip parent=skip remove-blocked-by=skip "
        "remove-blocking=skip remove-parent=bool remove-sub-issue=skip remove-type=bool type=text", edits=True),
    ("issue", "comment"): Command(COMMENT, (("body", "body-file", "delete-last"),)),
    ("issue", "close"): Command("comment/c=text duplicate-of=skip reason/r=skip"),
    ("issue", "reopen"): Command("comment/c=text"),
    ("issue", "develop"): Command("name/n=text base/b=skip branch-repo=skip checkout/c=bool list/l=bool worktree=skip"),
    ("pr", "create"): Command(
        CREATE + "base/B=skip head/H=skip draft/d=bool dry-run=bool no-maintainer-edit=bool reviewer/r=skip "
        "fill/f=fill fill-first=fill fill-verbose=fill", (("title",), ("body", "body-file"))),
    ("pr", "edit"): Command(EDIT + "base/B=skip add-reviewer=skip remove-reviewer=skip", edits=True),
    ("pr", "comment"): Command(COMMENT, (("body", "body-file", "delete-last"),)),
    ("pr", "review"): Command(
        BODY + "approve/a=bool comment/c=bool request-changes/r=bool", (("approve", "comment", "request-changes"),)),
    ("pr", "close"): Command("comment/c=text delete-branch/d=bool"),
    # 没给 --subject、--body 时文字来自标题和提交说明，那两样建请求和推送时已经扫过。
    ("pr", "merge"): Command(
        BODY + "subject/t=text author-email/A=text admin=bool auto=bool delete-branch/d=bool disable-auto=bool "
        "match-head-commit=skip merge/m=bool rebase/r=bool squash/s=bool"),
    ("release", "create"): Command(
        NOTES.format(p="/p", d="/d") + "fail-on-no-commits=bool generate-notes=unseen-switch notes-from-tag=unseen-switch "
        "notes-start-tag=skip", (("notes", "notes-file"),)),
    ("release", "edit"): Command(NOTES.format(p="", d="") + "tag=text", edits=True),
    ("label", "create"): Command("color/c=skip description/d=text force/f=bool"),
    ("label", "edit"): Command("color/c=skip description/d=text name/n=text", edits=True),
    ("workflow", "run"): Command("raw-field/f=raw field/F=field json=json ref/r=skip"),
}

BROWSE = ("actions/a=bool blame=bool branch/b=skip commit/c=bool no-browser/n=bool projects/p=bool releases/r=bool "
          "settings/s=bool wiki/w=bool")
API = ("raw-field/f=raw field/F=field input=skip method/X=skip header/H=skip cache=skip hostname=skip jq/q=skip "
       "preview/p=skip template/t=skip allow-escape-sequences=bool include/i=bool paginate=bool silent=bool slurp=bool "
       "verbose=bool")

# 不带值的；json 也是（内容在标准输入里）。
SWITCHES = ("bool", "json", "web", "fill", "unseen-switch")
REFUSED_KINDS = {
    "web": "不许用 --web、--editor（文字在别处写，扫不到）；改用 --title 和 --body-file",
    "fill": "--fill 的文字在提交说明里，取不到；改用 --title 和 --body-file",
    "attach": "附件扫不了；把内容写进正文，用 --body-file",
    "unseen": "这个选项的文字取不到；改用 --title 和 --body-file",
    "unseen-switch": "自动生成的说明取不到；改用 --notes-file",
}


class Parsed(NamedTuple):
    given: list[tuple[str, str, str]]  # （长名, 种类, 值），按给的顺序
    rest: list[str]

    def last(self, name: str) -> str | None:
        return next((value for key, _kind, value in reversed(self.given) if key == name), None)

    def on(self, name: str) -> bool:
        value = self.last(name)
        return value is not None and value not in FALSE_WORDS


def parse_options(options: str, args: list[str]) -> Parsed:
    """照 gh 用的 pflag 解析：长名不许缩写，短名可以连写，选项和位置参数可以混排。"""
    kinds: dict[str, str] = {}
    shorts: dict[str, str] = {}
    for item in (COMMON + options).split():
        names, _, kind = item.partition("=")
        name, _, short = names.partition("/")
        kinds[name] = kind
        if short:
            shorts[short] = name
    given: list[tuple[str, str, str]] = []
    rest: list[str] = []
    queue = list(args)

    def take(name: str | None, value: str | None) -> None:
        if name is None or name not in kinds:
            raise Refuse("有认不出的选项，取不全文字；照 gh help 核对，确实要用的找领队加进表")
        kind = kinds[name]
        if value is None:
            if kind in SWITCHES:
                value = "true"
            elif queue:
                value = queue.pop(0)
            else:
                raise Refuse("最后一个选项缺值")
        given.append((name, kind, value))

    while queue:
        arg = queue.pop(0)
        if arg == "--":
            rest += queue
            break
        if arg.startswith("--"):
            name, equal, value = arg[2:].partition("=")
            take(name, value if equal else None)
        elif arg.startswith("-") and arg != "-":
            cluster = arg[1:]
            while cluster:
                name = shorts.get(cluster[0])
                if len(cluster) > 2 and cluster[1] == "=":
                    take(name, cluster[2:])
                    break
                if kinds.get(name or "") in SWITCHES or len(cluster) == 1:
                    take(name, None)
                    cluster = cluster[1:]
                else:
                    take(name, cluster[1:])
                    break
        else:
            rest.append(arg)
    return Parsed(given, rest)


# ---------- 取文字 ----------

# 报第几行时能照原样打印的键；别的键可能就是要拦的值。
KNOWN_KEYS = frozenset("body title name description message comment comments query variables labels labels[] note".split())


def _sanitize_text(text: str) -> str:
    """参数或文件里的坏字节按替换字符处理，避免传给扫描工具时编码失败。"""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


class Texts:
    """要发布的文字，连同它从哪来；标准输入读过就留着，放行时原样还给真的程序。"""

    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []
        self.secret_items: list[tuple[str, str]] = []
        self.stdin: bytes | None = None

    def add(self, where: str, text: str) -> None:
        # 参数里的坏字节按替换字符扫；转发用的是原来的参数，不受影响。
        self.items.append((where, _sanitize_text(text)))

    def add_secret(self, where: str, text: str) -> None:
        """只交给密钥检查的附加段（键=值原样、--input/--json 原始全文）。"""
        self.secret_items.append((where, _sanitize_text(text)))

    def read(self, name: str) -> str:
        """文件或标准输入（`-`）的全文。读不全、不是文本都拒。"""
        if name == "-":
            if self.stdin is None:
                self.stdin = sys.stdin.buffer.read()
            data = self.stdin
        else:
            try:
                # 管道只能读一遍，这里读了真的 gh 就没得读。
                if os.path.exists(name) and not os.path.isfile(name):
                    raise Refuse("文字文件不是普通文件；先写成文件，或者用 - 从标准输入给")
                with open(name, "rb") as handle:
                    data = handle.read()
            except (OSError, ValueError):
                raise Refuse("有一个文字文件读不了，取不全文字") from None
        if b"\0" in data:
            raise Refuse("文字里有 NUL 字节，不是 UTF-8 文本，扫不了")
        return data.decode("utf-8", "surrogateescape")

    def add_json(self, value: Any, where: str = "JSON") -> None:
        """解开以后的每个字符串和键。对象是（键, 值）的列表，重复的键也都在。"""
        if isinstance(value, str):
            self.items.append((where, value))
        elif isinstance(value, tuple):
            self.items.append(("JSON 的键", value[0]))
            self.add_json(value[1], f"JSON 的 {value[0]}" if value[0] in KNOWN_KEYS else where)
        elif isinstance(value, list):
            for item in value:
                self.add_json(item, where)

    def fields(self, parsed: Parsed) -> list[tuple[str, str]]:
        """-f、-F 的（键, 值），@文件 已经读进来。"""
        found = []
        for name, kind, value in parsed.given:
            if kind in ("raw", "field"):
                key, sep, text = value.partition("=")
                if kind == "field" and text.startswith("@"):
                    text = self.read(text[1:])
                found.append((key, text))
                self.add(f"--{name} 的键", key)
                self.add(f"--{name} {key}" if key in KNOWN_KEYS else f"--{name} 的值", text)
                if sep:
                    self.add_secret(f"--{name} {key}" if key in KNOWN_KEYS else f"--{name} 的字段", f"{key}={text}")
        return found


def load_json(text: str) -> Any:
    import json
    try:
        text.encode("utf-8")  # 坏的 UTF-8 各家解法不一样，扫到的可能不是发出去的
        # 对象解成（键, 值）元组的列表：重复的键一个都不丢。
        return json.loads(text, object_pairs_hook=list, strict=False)
    except (ValueError, RecursionError):
        raise Refuse("JSON 解不开，取不全文字") from None


# ---------- 扫描 ----------

HINTS = {
    "email": "邮箱删掉，账号只写序号",
    "path": "本机路径写「工作树内 `<相对路径>`」",
    "machine": "机器写角色：「本机」「测试机」",
    "project": "其他项目写「另一个项目」",
    "speech": "不引原话，写成结论",
    "said": "不引原话，写成结论",
    "qid": "不写题号，写这件事本身",
    "account": "账号只写序号或角色",
}

GITLEAKS_VERSION = "8.30.1"
GITLEAKS_ENV = "ORCBOARD_GITLEAKS"
GITLEAKS_LEAKS_EXIT = 10
GITLEAKS_VERSION_TIMEOUT = 15
GITLEAKS_SCAN_TIMEOUT = 300
GITLEAKS_RULES_FILENAME = "gitleaks.toml"
ASSIGNED_SECRET_RULE = "orcboard-assigned-secret"
RE_REVIEW_TOKEN_LINE = re.compile(
    r"^Review token: ([0-9a-f]{32})(?:\s*[.。,，])?\s*$"
)
REVIEW_TOKEN_PLACEHOLDER = "<review-token>"
# gitleaks 8.30.1 的 stdin 用法怎么读（实测）：
# - 一次读一块，一块最多 100,000 字节；读完一块，若不是以空行收尾，再往后读到下一处空行为止（最多再读 25,000 字节）。
#   各块分开查，跨在切口上的密钥（比如中间带空行的私钥块）两边都认不出。从管道读时第一次只拿到管道里现有的那么多
#   （64 KiB），切口就落进正文里；所以送检的文字写进一个普通文件，从它读，每次都读满一块。
# - 第一块先看像不像某种二进制文件（开头的字节，也看第 128、257、32769 字节起的那几种），像就整份跳过：退出 0、
#   报告是空表、日志里 `scanned ~0 bytes`。
# 所以送检的文字前面垫正好一块（100,000 字节）固定的普通文字、以空行收尾：第一块只有垫的内容，认不出文件类型，
# 也不往后多读；正文不超过 100,000 字节时第二块就是整份正文，没有切口。超过的直接拒发，叫人拆开发。
# 命中的行号减去垫的行数再对回原文。
GITLEAKS_CHUNK = 100_000
GITLEAKS_PAD = ("." * 63 + "\n") * 1562 + "." * 30 + "\n" + "\n"  # 正好 GITLEAKS_CHUNK 字节，最后是一行空行
GITLEAKS_PAD_LINES = GITLEAKS_PAD.count("\n")
GITLEAKS_TEXT_LIMIT = GITLEAKS_CHUNK
GITLEAKS_TOO_LONG = (
    f"这一次要发的文字超过 {GITLEAKS_TEXT_LIMIT} 字节，密钥扫描没法整份一次查完；拆成几条分开发"
)
RE_GITLEAKS_SCANNED = re.compile(r"\bscanned ~(\d+) bytes\b")
GITLEAKS_UNAVAILABLE = (
    f"找不到固定版本（{GITLEAKS_VERSION}）的 gitleaks 或运行失败；"
    "请在本仓库的检出里运行 python3 tools/get_gitleaks.py 安装"
)
GITLEAKS_RULES_UNAVAILABLE = (
    "找不到脚本旁边的密钥扫描规则拷贝或无法读取；请重新投递领队技能，或联系领队核对脚本同目录下的规则文件"
)


def _cache_gitleaks_path():
    """固定版本 gitleaks 的缓存安装路径。"""
    from pathlib import Path
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    cache_root = Path(os.path.abspath(os.path.expanduser(xdg))) if xdg else (Path.home() / ".cache")
    return cache_root / "orcboard" / "gitleaks" / GITLEAKS_VERSION / "gitleaks"


def _is_pinned_gitleaks(binary) -> bool:
    """确认可执行文件存在、可执行且版本报告与 GITLEAKS_VERSION 相符。"""
    import subprocess
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return False
    try:
        res = subprocess.run(
            [str(binary), "version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GITLEAKS_VERSION_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if res.returncode != 0:
        return False
    return bool(re.search(rf"(?<!\d){re.escape(GITLEAKS_VERSION)}(?!\d)", res.stdout))


def _resolve_gitleaks():
    """先看 ORCBOARD_GITLEAKS，再看固定缓存路径；不走 PATH，两处都要核对版本。"""
    from pathlib import Path
    override = os.environ.get(GITLEAKS_ENV, "").strip()
    if override:
        candidate = Path(os.path.abspath(os.path.expanduser(override)))
        if _is_pinned_gitleaks(candidate):
            return candidate
        raise Refuse(GITLEAKS_UNAVAILABLE)
    cache_bin = _cache_gitleaks_path()
    if _is_pinned_gitleaks(cache_bin):
        return cache_bin
    raise Refuse(GITLEAKS_UNAVAILABLE)


def _stderr_has_error(stderr: str) -> bool:
    """gitleaks 遇到异常时可能只打 ERR 或 FTL 日志而退出 0；有就判工具出错。"""
    for line in stderr.splitlines():
        tokens = line.split()
        if tokens and tokens[0] in ("ERR", "FTL"):
            return True
        if len(tokens) >= 2 and tokens[1] in ("ERR", "FTL"):
            return True
    return False


def _prepare_gitleaks_input(segments: list[tuple[str, str]]) -> tuple[bytes, list[tuple[str, int]]]:
    """把各段文字拼成一次 stdin 扫描的内容，并记住每个全局行号（从 1 起）对应的（来自哪里, 段内行号）。"""
    out_lines: list[str] = []
    line_map: list[tuple[str, int]] = []
    for where, text in segments:
        if not text.strip():
            continue
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        for line_no, line in enumerate(lines, 1):
            out_lines.append(REVIEW_TOKEN_PLACEHOLDER if RE_REVIEW_TOKEN_LINE.fullmatch(line) else line)
            line_map.append((where, line_no))
    if not out_lines:
        return b"", []
    return ("\n".join(out_lines) + "\n").encode("utf-8", "replace"), line_map


def _validate_gitleaks_rules(rules: str) -> bytes:
    """校验规则文本：必须可编成 UTF-8 且至少含默认规则开关或自定义规则，避免空壳配置静默放行。"""
    try:
        rules_bytes = rules.encode("utf-8")
    except UnicodeEncodeError:
        raise Refuse(GITLEAKS_RULES_UNAVAILABLE) from None
    if not any(line.strip() and not line.lstrip().startswith("#") for line in rules.splitlines()):
        raise Refuse(GITLEAKS_RULES_UNAVAILABLE)
    try:
        import tomllib
    except ImportError:
        return rules_bytes
    try:
        parsed = tomllib.loads(rules)
    except tomllib.TOMLDecodeError:
        raise Refuse(GITLEAKS_RULES_UNAVAILABLE) from None
    extend = parsed.get("extend")
    has_default = isinstance(extend, dict) and extend.get("useDefault") is True
    defined_rules = parsed.get("rules")
    has_rules = isinstance(defined_rules, list) and any(isinstance(rule, dict) and bool(rule) for rule in defined_rules)
    if not has_default and not has_rules:
        raise Refuse(GITLEAKS_RULES_UNAVAILABLE)
    return rules_bytes


def _load_gitleaks_rules() -> str:
    """按脚本自身位置读取旁边的规则拷贝；缺失、读不出、不是 UTF-8 或没有规则内容一律拒发。"""
    from pathlib import Path
    try:
        rules_path = Path(__file__).resolve().parent / GITLEAKS_RULES_FILENAME
        if not rules_path.is_file():
            raise Refuse(GITLEAKS_RULES_UNAVAILABLE)
        rules = rules_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise Refuse(GITLEAKS_RULES_UNAVAILABLE) from None
    _validate_gitleaks_rules(rules)
    return rules


def run_gitleaks_stdin(binary, payload: bytes, rules: str) -> list[dict[str, Any]]:
    """在新建的空临时目录里运行 gitleaks stdin，用完即删；出错一律拒发。

    payload 为 UTF-8 的 bytes，rules 为规则文件文字；返回的命中里 StartLine 已减掉垫块行数，从 payload 第 1 行起。
    标准输入是一个不留名的临时文件（垫的那块加上 payload），不是管道：见 GITLEAKS_PAD 上面的说明。"""
    import json
    from pathlib import Path
    import subprocess
    import tempfile

    if not payload:
        return []
    if len(payload) > GITLEAKS_TEXT_LIMIT:
        raise Refuse(GITLEAKS_TOO_LONG)
    rules_bytes = _validate_gitleaks_rules(rules)

    # GITLEAKS_CONFIG、GITLEAKS_CONFIG_TOML 之外的 GITLEAKS_* 也一并去掉：要用的开关都在下面显式给出。
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")}
    with tempfile.TemporaryDirectory(prefix="gh-guard-gitleaks-") as tmpdir:
        rules_path = Path(tmpdir) / GITLEAKS_RULES_FILENAME
        rules_path.write_bytes(rules_bytes)
        argv = [
            str(binary),
            "stdin",
            "--no-banner",
            "--no-color",
            "--redact",
            "--ignore-gitleaks-allow",
            "--log-level",
            "info",
            "--exit-code",
            str(GITLEAKS_LEAKS_EXIT),
            "-c",
            str(rules_path),
            "-i",
            tmpdir,
            "-f",
            "json",
            "-r",
            "-",
        ]
        try:
            with tempfile.TemporaryFile() as feed:
                feed.write(GITLEAKS_PAD.encode("ascii") + payload)
                feed.seek(0)
                res = subprocess.run(
                    argv,
                    cwd=tmpdir,
                    env=child_env,
                    stdin=feed,
                    capture_output=True,
                    timeout=GITLEAKS_SCAN_TIMEOUT,
                )
        except (OSError, subprocess.TimeoutExpired):
            raise Refuse(GITLEAKS_UNAVAILABLE) from None

    stdout = res.stdout.decode("utf-8", "replace")
    stderr = res.stderr.decode("utf-8", "replace")
    if res.returncode == GITLEAKS_LEAKS_EXIT:
        try:
            data = json.loads(stdout)
        except ValueError:
            raise Refuse(GITLEAKS_UNAVAILABLE) from None
        if not isinstance(data, list) or not data or not all(isinstance(item, dict) for item in data):
            raise Refuse(GITLEAKS_UNAVAILABLE)
        for item in data:
            for field in ("StartLine", "EndLine"):
                line = item.get(field)
                if isinstance(line, int) and not isinstance(line, bool):
                    item[field] = line - GITLEAKS_PAD_LINES
        return data
    if res.returncode == 0 and not _stderr_has_error(stderr):
        try:
            data = json.loads(stdout)
        except ValueError:
            raise Refuse(GITLEAKS_UNAVAILABLE) from None
        # 「干净」只在它真的读过文字时才算：整份被当成二进制文件跳过时日志里是 `scanned ~0 bytes`。
        scanned = RE_GITLEAKS_SCANNED.search(stderr)
        if data in ([], None) and scanned and int(scanned.group(1)) > 0:
            return []
    raise Refuse(GITLEAKS_UNAVAILABLE)


def _scan_secrets(texts: Texts) -> None:
    """把各段文字拼成一份交给固定版本的 gitleaks；有命中就拒发，绝不打印命中值。"""
    payload, line_map = _prepare_gitleaks_input([*texts.items, *texts.secret_items])
    if not payload:
        return
    if len(payload) > GITLEAKS_TEXT_LIMIT:
        raise Refuse(GITLEAKS_TOO_LONG)
    rules = _load_gitleaks_rules()
    binary = _resolve_gitleaks()
    findings = run_gitleaks_stdin(binary, payload, rules)
    if not findings:
        return

    def sort_key(item: dict[str, Any]) -> tuple[int, str]:
        raw_line = item.get("StartLine")
        return (
            raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) else 0,
            str(item.get("RuleID") or "unknown"),
        )

    grouped: dict[tuple[str, int], list[str]] = {}
    all_rules: list[str] = []
    for item in sorted(findings, key=sort_key):
        rule = str(item.get("RuleID") or "unknown")
        start_line = item.get("StartLine")
        if isinstance(start_line, int) and not isinstance(start_line, bool) and 1 <= start_line <= len(line_map):
            where, local_line = line_map[start_line - 1]
        else:
            valid_line = isinstance(start_line, int) and not isinstance(start_line, bool) and start_line > 0
            where, local_line = "文本", start_line if valid_line else 1
        grouped.setdefault((where, local_line), []).append(rule)
        all_rules.append(rule)

    unique_rules = list(dict.fromkeys(all_rules))
    hints = ["密钥、令牌、密码不写进文字；要举例就写「一个令牌」"]
    if ASSIGNED_SECRET_RULE in unique_rules:
        hints.append("真的口令、令牌，把值整个删掉，写成「一个口令」或尖括号占位（如 DB_PASSWORD=<口令>）")
        hints.append("讨论检查规则、要举样例时，值整个写成尖括号占位，或者写样本表里的行号，不贴整行")
    _raise_scan_refusal(
        "密钥扫描拦下",
        (f"  {'、'.join(dict.fromkeys(rules))}：{where}，第 {line} 行" for (where, line), rules in grouped.items()),
        hints,
        unique_rules,
    )


def _raise_scan_refusal(header: str, hit_rows: Iterable[str], hints: Iterable[str], found: list[str]) -> NoReturn:
    """统一拼出拦截提示并拒发，不带命中原文、参数和文件路径。"""
    lines = [f"{header}："]
    lines += dict.fromkeys(hit_rows)
    lines.append("改法（按提示改了再发，不换办法绕开）：")
    lines += dict.fromkeys(f"  {hint}" for hint in hints)
    lines.append(f"连续两次被拦仍写不出来，就发一条只有这一行的评论：BLOCKED {header}：{'、'.join(found)}")
    raise Refuse("\n".join(lines))


def scan(texts: Texts) -> None:
    """有命中就拒发。名单缺失、扫描程序或 gitleaks 坏了也会抛出来，同样不发。"""
    if not any(text.strip() for _where, text in texts.items):
        return
    import subprocess
    from pathlib import Path
    import privacy_scan

    probe = subprocess.run(privacy_scan.git_argv(Path("."), "rev-parse", "--show-toplevel"),
                           stdin=subprocess.DEVNULL, capture_output=True, env=privacy_scan.git_env())
    root = Path(os.fsdecode(probe.stdout.removesuffix(b"\n"))) if probe.returncode == 0 else None
    try:
        scanner = privacy_scan.Scanner(privacy_scan.CLASSES, privacy_scan.load_terms(), root)
    except privacy_scan.Refuse as problem:
        raise Refuse(f"扫描跑不了：{problem}") from None
    report = privacy_scan.Report(scanner)
    for where, text in texts.items:
        report.add_text(text, where)
    if report.rows:
        found = list(dict.fromkeys(row[0] for row in report.rows))
        _raise_scan_refusal(
            "隐私扫描拦下",
            (f"  {cls}：{where}，第 {line} 行" for cls, where, line, _rule in report.rows),
            (HINTS.get(cls, "删掉这一处") for cls in found),
            found,
        )
    _scan_secrets(texts)


# ---------- gh api ----------

# 写请求一律拒的路径，对规整过的小写路径匹配。repositories/<编号> 是 repos/<主>/<库> 的另一种写法。
REPO_PATH = r"(?:repos/[^/]+/[^/]+|repositories/[^/]+)"
API_REFUSED = (
    (re.compile(rf"{REPO_PATH}/(?:contents|git/blobs)(?:/|$)|gists(?:/|$)|{REPO_PATH}/releases/[^/]+/assets(?:/|$)"),
     "文件内容在接口里扫不了；改用提交加 git push，说明文字用 gh issue comment --body-file"),
    (re.compile(
        rf"{REPO_PATH}$|{REPO_PATH}/(?:forks|transfer|generate|merge-upstream)(?:/|$)|orgs/[^/]+/repos$|user/repos$"
        r"|(?:.*/)?(?:actions|dependabot|codespaces|environments/[^/]+)/(?:secrets|variables)"
        r"|(?:.*/)?actions/(?:permissions|runner)|(?:.*/)?interaction-limits(?:/|$)|.*/branches/.+/protection|(?:.*/)?rulesets(?:/|$)"),
     LEAD_ONLY),
)
# 上面那些路径在 graphql 里的写法；createCommitOnBranch 等于写 contents。
GRAPHQL_REFUSED = re.compile(
    r"(?:create|update|delete|cloneTemplate|archive|unarchive)Repository|BranchProtectionRule|InteractionLimit"
    r"|createCommitOnBranch")
GRAPHQL_TOKEN = re.compile(r'"""(?:\\"""|[\s\S])*?"""|"(?:\\.|[^"\\\r\n])*"|#[^\r\n]*')


def api_path(endpoint: str) -> tuple[str, str]:
    """（规整过的路径, 查询串）。绕法（大小写、百分号、多余的斜杠、整条网址）都归成一种。"""
    from urllib.parse import unquote

    path, _, query = endpoint.partition("#")[0].partition("?")
    path = re.sub(r"^https?://[^/]*", "", path, flags=re.IGNORECASE)
    parts = [part for part in unquote(path).split("/") if part not in ("", ".")]
    if ".." in parts:
        raise Refuse("gh api 的路径里有 ..，认不出写到哪里")
    if parts[:2] == ["api", "v3"] or parts[:2] == ["api", "graphql"]:  # 企业版的前缀
        parts = parts[2:] if parts[1] == "v3" else parts[1:]
    return "/".join(parts), unquote(query)


def check_graphql(texts: Texts, parsed: Parsed) -> bool:
    """是 mutation 时返回 True，要扫的都已放进 texts。取不出 query 的拒。"""
    queries = [text for key, text in texts.fields(parsed) if re.match(r"query(?:\[|$)", key)]
    source = parsed.last("input")
    if source is not None:
        raw_input = texts.read(source)
        body = load_json(raw_input)
        pairs = [pair for pair in body if isinstance(pair, tuple)] if isinstance(body, list) else []
        found = [value for key, value in pairs if key == "query"]
        if not found or not all(isinstance(value, str) for value in found):
            raise Refuse("--input 里取不出 query，分不清是不是 mutation")
        queries += found
        texts.add_json(body)
        texts.add_secret("--input", raw_input)
    if not queries:
        raise Refuse("取不出 query，分不清是不是 mutation")
    # 先认出字符串再去注释，字符串里的 # 不算注释。
    bare = [GRAPHQL_TOKEN.sub(lambda match: "" if match[0][0] == "#" else match[0], query) for query in queries]
    if not any("mutation" in query for query in bare):
        return False
    if any(GRAPHQL_REFUSED.search(query) for query in bare):
        raise Refuse(f"这个 mutation 一律不发。{LEAD_ONLY}；改文件用提交加 git push")
    for query in queries:
        for token in GRAPHQL_TOKEN.findall(query):
            if token[0] == '"' and not token.startswith('"""'):
                texts.add_json(load_json(token), "query 里的字符串")  # 解开 \n、\uXXXX
    return True


def check_api(args: list[str], texts: Texts) -> None:
    parsed = parse_options(API, args)
    if parsed.on("help"):
        return
    if len(parsed.rest) != 1:
        raise Refuse("gh api 要恰好一个路径")
    if any(name == "header" and "method-override" in value.lower() for name, _kind, value in parsed.given):
        raise Refuse("不许用请求头改请求方法；直接写 --method")
    path, query = api_path(parsed.rest[0])
    if path.lower() == "graphql":
        if check_graphql(texts, parsed):
            scan(texts)
        return
    source = parsed.last("input")
    sends = source is not None or any(kind in ("raw", "field") for _name, kind, _value in parsed.given)
    method = parsed.last("method")
    method = ("POST" if sends else "GET") if method is None else method.upper()
    if method == "GET" and not sends:
        return
    if method != "GET":
        for pattern, instead in API_REFUSED:
            if pattern.match(path.lower()):
                raise Refuse(f"这个接口的写请求一律不发。{instead}")
        texts.add("查询串", query)
        if method in ("PUT", "POST"):  # 这两种会按路径里的名字新建东西；仓库自己的名字不扫
            texts.add("接口路径", re.sub(rf"^{REPO_PATH}", "", path, flags=re.IGNORECASE))
    texts.fields(parsed)
    if source is not None:
        body = texts.read(source)
        if body.strip():
            texts.add_json(load_json(body))
            texts.add_secret("--input", body)
    scan(texts)


# ---------- gh ----------


def split_command(args: list[str]) -> tuple[list[str], list[str]]:
    """（组和子命令, 其余参数）。前面只认 -R、--repo，别的选项认不出后面哪个是子命令。"""
    words: list[str] = []
    other: list[str] = []
    index = 0
    while index < len(args) and len(words) < 2:
        arg = args[index]
        if arg in ("-R", "--repo"):
            other += args[index:index + 2]
            index += 2
        elif arg.startswith(("-R", "--repo=")):
            other.append(arg)
            index += 1
        elif arg.startswith("-"):
            break
        else:
            words.append(arg)
            index += 1
            if words[0] in ("api", "browse", "help"):  # 没有子命令
                break
    return words, other + args[index:]


def check_text_command(pair: tuple[str, str], args: list[str], texts: Texts) -> None:
    command = TEXT_COMMANDS[pair]
    parsed = parse_options(command.options, args)
    if parsed.on("help"):
        return
    for name, kind, value in parsed.given:
        if kind in REFUSED_KINDS and not (kind in SWITCHES and value in FALSE_WORDS):
            raise Refuse(REFUSED_KINDS[kind])
        if kind == "text":
            texts.add(f"--{name}", value)
        elif kind == "file":
            texts.add(f"--{name}", texts.read(value))
        elif kind == "json" and value not in FALSE_WORDS:
            raw_json = texts.read("-")
            texts.add_json(load_json(raw_json))
            texts.add_secret("--json", raw_json)
    texts.fields(parsed)
    names = {name for name, kind, value in parsed.given if kind != "bool" or value not in FALSE_WORDS}
    if not all(names & set(group) for group in command.need):
        wanted = "、".join("或".join(f"--{name}" for name in group) for group in command.need)
        raise Refuse(f"文字没给全，gh 会打开编辑器或逐项询问；要给 {wanted}")
    if command.edits and not names - {"repo"}:
        raise Refuse("没给要改什么，gh 会打开编辑器或逐项询问；写明 --title、--body-file 等选项")
    if pair == ("release", "create"):
        if len(parsed.rest) != 1:
            raise Refuse("要恰好一个标签名；附件扫不了，把内容写进 --notes-file")
    if pair in (("release", "create"), ("label", "create")):
        for value in parsed.rest:
            texts.add("名字", value)
    if pair == ("workflow", "run") and not parsed.rest:
        raise Refuse("没给工作流，gh 会逐项询问；写明工作流文件名")
    scan(texts)


def check_gh(args: list[str], texts: Texts) -> None:
    """返回就是放行，拒发抛 Refuse。"""
    words, rest = split_command(args)
    if not words:
        if not args or args in (["--version"], ["--help"], ["-h"]):
            return
        raise Refuse("不认识的命令，找领队加进表")
    if words[0] == "help":
        return
    if words[0] == "api":
        return check_api(rest, texts)
    if words[0] == "browse":
        parsed = parse_options(BROWSE, rest)
        if parsed.on("no-browser") or parsed.on("help"):
            return
        raise Refuse("gh browse 要带 --no-browser，只打印网址")
    if words[0] in REFUSED_GROUPS:
        raise Refuse(f"这个命令一律不发。{REFUSED_GROUPS[words[0]]}")
    if words[0] == "search":
        pair = ("search", words[1] if len(words) > 1 else "")
    elif len(words) < 2:
        if words[0] in READ_GROUPS | {"auth"} and rest in ([], ["--help"], ["-h"]):
            return  # 只打印帮助
        raise Refuse("不认识的命令，找领队加进表")
    else:
        pair = (words[0], words[1])
    if pair in REFUSED_PAIRS:
        raise Refuse(f"这个命令一律不发。{REFUSED_PAIRS[pair]}")
    if pair in TEXT_COMMANDS:
        return check_text_command(pair, rest, texts)
    if pair in SILENT_WRITES:
        return
    if pair in READ_PAIRS or pair[0] == "search" or (pair[0] in READ_GROUPS and pair[1] in READ_SUBS):
        # gh run list 的 -w 是 --workflow
        if "--web" in rest or "--web=true" in rest or ("-w" in rest and pair != ("run", "list")):
            raise Refuse("不许用 --web 开浏览器；去掉它，直接看命令输出")
        return
    raise Refuse("不认识的命令，找领队加进表")


# ---------- git push ----------

PUSH_VALUES = ("repo", "receive-pack", "exec", "push-option", "recurse-submodules")
PUSH_SWITCHES = (
    "verbose", "quiet", "all", "branches", "mirror", "delete", "tags", "dry-run", "porcelain", "force", "force-with-lease",
    "force-if-includes", "thin", "set-upstream", "progress", "prune", "verify", "follow-tags", "signed", "atomic", "ipv4",
    "ipv6", "help",
)
PUSH_SHORTS = "vqdnfu46h"


def parse_push(args: list[str]) -> tuple[str | None, bool]:
    """（命令行上写的目的地, 有没有跳过钩子）。长选项可以缩写，照 git 的规则认。"""
    names = [prefix + name for name in PUSH_VALUES + PUSH_SWITCHES for prefix in ("", "no-")]
    repo = None
    rest: list[str] = []
    skips = False
    queue = list(args)
    while queue:
        arg = queue.pop(0)
        if arg == "--":
            rest += queue
            break
        if arg.startswith("--"):
            name, equal, value = arg[2:].partition("=")
            matches = [name] if name in names else [full for full in names if full.startswith(name)]
            if "no-verify" in matches:
                skips = True
            elif len(matches) != 1:
                raise Refuse("有认不出的 git push 选项，认不出推到哪里；写全选项名")
            elif matches[0] in PUSH_VALUES:
                if not equal:
                    value = queue.pop(0) if queue else ""
                repo = value if matches[0] == "repo" else repo
            elif matches[0] == "no-repo":
                repo = None
        elif arg.startswith("-") and arg != "-":
            flags, option, value = arg[1:].partition("o")
            if flags.strip(PUSH_SHORTS):
                raise Refuse("有认不出的 git push 选项，认不出推到哪里")
            if option and not value and queue:
                queue.pop(0)
        else:
            rest.append(arg)
    return (rest[0] if rest else repo), skips


def is_local(url: str) -> bool:
    """只把认得出是本地的去处当本地；其余（包括主机别名、方括号、ext:: 等）一律按网络地址查。"""
    if url.lower().startswith("file://"):
        return True
    if url in (".", "..") or url.startswith(("/", "./", "../", "~/")):
        return True
    return "/" in url.split(":", 1)[0]


def push_urls(config: list[tuple[str, str]], dest: str) -> list[str]:
    """目的地真正的推送地址：先看远端的 pushurl，再看 url，最后套上 insteadOf、pushInsteadOf。"""

    def values(key: str) -> list[str]:
        return [value for name, value in config if name == key]

    def rewritten(url: str, kind: str) -> str | None:
        rules = [(value, name[len("url."):-len(kind) - 1]) for name, value in config
                 if name.startswith("url.") and name.endswith("." + kind) and url.startswith(value)]
        if not rules:
            return None
        old, new = max(rules, key=lambda rule: len(rule[0]))
        return new + url[len(old):]

    explicit = values(f"remote.{dest}.pushurl")
    urls = explicit or values(f"remote.{dest}.url")
    if not urls:
        if not re.search(r"[/:]", dest) and not dest.startswith("."):
            raise Refuse("认不出推送目的地：没有这个远端；写明远端名或完整地址")
        urls = [dest]
    return [(None if explicit else rewritten(url, "pushinsteadof")) or rewritten(url, "insteadof") or url for url in urls]


def check_push(real: str, before: list[str], args: list[str]) -> None:
    """返回就是放行，拒发抛 Refuse。`before` 是 push 前面的全局选项，查配置时照样带上。"""
    import subprocess

    def ask(*query: str, missing_ok: bool = False) -> str:
        res = subprocess.run([real, *before, *query], stdin=subprocess.DEVNULL, capture_output=True)
        if res.returncode != 0 and not (missing_ok and res.returncode == 1):
            raise Refuse("git 配置读不了，认不出推到哪里")
        return os.fsdecode(res.stdout)

    if args in (["-h"], ["--help"]):
        return
    dest, skips = parse_push(args)
    config: list[tuple[str, str]] = []
    for record in ask("config", "-z", "--list").split("\0"):
        key, _, value = record.partition("\n")
        config.append((key, value))
    last = dict(config)
    if dest is None:
        ref = ask("symbolic-ref", "-q", "HEAD", missing_ok=True).removesuffix("\n")
        branch = ref.removeprefix("refs/heads/")
        remotes = {match[1] for match in (re.fullmatch(r"remote\.(.+)\.(?:push)?url", key) for key in last) if match}
        dest = (last.get(f"branch.{branch}.pushremote") or last.get("remote.pushdefault")
                or last.get(f"branch.{branch}.remote") or (remotes.pop() if len(remotes) == 1 else "origin"))
    if all(is_local(url) for url in push_urls(config, dest)):
        return
    if skips:
        raise Refuse("推往网络地址不许带 --no-verify；去掉它再推")
    if any(re.match(r"(?:--config-env=)?core\.hookspath(?:=|$)", arg, re.IGNORECASE) for arg in before):
        raise Refuse("推往网络地址不许临时改 core.hooksPath；去掉它再推")
    hooks = last.get("core.hookspath")
    if hooks:
        hooks = os.path.expanduser(hooks)
        if not os.path.isabs(hooks):  # 相对路径从检出根算起
            hooks = os.path.join(ask("rev-parse", "--show-toplevel").removesuffix("\n"), hooks)
        hook = os.path.join(hooks, "pre-push")
        if os.path.isfile(hook) and os.access(hook, os.X_OK):
            return
    raise Refuse("推往网络地址要有可执行的 pre-push 钩子。先运行：git config core.hooksPath .githooks")


# ---------- 入口 ----------


def forward(real: str, args: list[str], stdin: bytes | None = None) -> NoReturn:
    if stdin is not None:
        import tempfile
        # 已经读过的标准输入放进无名临时文件，真的程序从头读到一样的字节。
        handle = tempfile.TemporaryFile()
        handle.write(stdin)
        handle.seek(0)
        os.dup2(handle.fileno(), 0)
    for name in ("SIGPIPE", "SIGXFSZ"):  # Python 把它们设成忽略，exec 以后会留给真的程序
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    os.execv(real, [real, *args])


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        mode, real, *args = argv
        if mode == "gh":
            texts = Texts()
            check_gh(args, texts)
            forward(real, args, texts.stdin)
        if mode == "git-push":
            count = int(args[0])
            args = args[1:]
            check_push(real, args[:count], args[count + 1:])
            forward(real, args)
        raise Refuse("只由 shim/gh、shim/git 调用")
    except Refuse as problem:
        print(f"gh_guard 没有放行（退出 {REFUSED}）：{problem}", file=sys.stderr)
    except BaseException as problem:  # 检查阶段任何非正常退出或异常都拒发，只说类型避免带出原文
        print(f"gh_guard 自己出错，没有放行（退出 {REFUSED}）：{type(problem).__name__}", file=sys.stderr)
    return REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
