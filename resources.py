"""Resources on this machine that can be reclaimed, and closing the ones Owner picks.

Reading goes through the lead skill's audit.py, which only reads. Cleaning runs
audit.py again first, then checks each item again right before acting on it, so an
item that started working or changed since the last look is left alone.

A worktree with no issue number, no uncommitted change and no process is 待你决定.
Its reason names the commits a clean would drop, counted from origin's default branch.
Python bytecode and tool caches (__pycache__, pytest, mypy, ruff) count as caches.
Merged PR state is read once per repository per check. snapshot()["audit_stages"]
breaks that check into stages, beside audit_seconds.

A clean of several directories re-reads each repository's worktree list before every
item. A directory that holds another .git, or whose repository's list cannot be read,
is not cleaned. Append-only flags (chflags uappnd) count as undeletable; a symlink is
judged by its own flags, not by the directory it points at. Leftover directories under
`<repo>/.claude/worktrees/` are reported and refused. A finished research window
(issue closed, no pull request, pane still idle or done) is 待你决定: the page offers
关闭窗口, and the close shuts only that pane. An HTTP clean that names no check is
refused for 待你决定 items. Resources.clean(ids) after a finished check() still removes
a directory that check showed. A tokenless clean does not make its own re-audit count.
"""

import ctypes
import fnmatch
import importlib.util
import json
import logging
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import infer
import readonly
import resources_text
import common.beats as beats
from common import lead_paths

from common.names import relay_letters
from orc.base import github, terminal
from orc.base.procs import SHELL_NAMES, process_info_dict

LOG = logging.getLogger(__name__)
AUDIT_SCRIPT = lead_paths.audit_script_path()
AUDIT_TIMEOUT = 600
# A full audit that takes longer than this is written to server.log, so a slow clean can be explained later.
SLOW_AUDIT_SECONDS = 180
COMMAND_TIMEOUT = 60

GROUPS = {"reclaim": "reclaim", "in-use": "in_use", "unsure": "unsure"}
OBJECTS = ("worker", "worktree", "process", "container", "terminal", "worktree-registration", "image", "volume",
           "session-temp")
# Kinds the board only reports: no command of the board ever stops, removes or deletes them.
REPORT_ONLY = {
    "image": "Docker 镜像只报告大小，面板不提供清理",
    "volume": "Docker 卷里可能有数据，只报告大小，面板不提供清理",
    "session-temp": "会话临时目录只报告大小，面板不提供清理",
}
# A registration whose directory is gone (#2099): git worktree prune drops it and loses nothing.
REGISTRATION_REASON = "目录已不存在，只剩 git 里的登记，删除登记不丢任何内容"
# audit.py's one-line totals for the #665 kinds, which carry no name.
TOTAL_RE = re.compile(r"^(?:reclaim|in-use|unsure): object=(images|volumes|session-temps) (count=.*)$")
NOTE_RE = re.compile(r"^(?:reclaim|in-use|unsure): (?!object=)(.*unavailable.*)$")
UNCHECKED_REASONS = {
    "herdr unavailable": "Herdr 用不了，工人窗口这一类未检查",
    "docker unavailable": "Docker 未运行，容器、镜像和卷这几类未检查",
    "ps unavailable": "ps 用不了，进程这一类未检查",
    "lsof cwd unavailable": "lsof 查不到进程的工作目录，进程这一类未检查",
    "lsof ports unavailable": "lsof 查不到进程的端口，进程这一类未检查",
    "docker images unavailable": "Docker 镜像列表读不出来，镜像这一类未检查",
    "docker volumes unavailable": "Docker 卷列表读不出来，卷这一类未检查",
}
REGISTRATION_NOTE = "worktree registrations unavailable project="
CHILD_PROBE_SECONDS = 5
LINE_RE = re.compile(r"^(reclaim|in-use|unsure): (object=.*)$")
KEY_RE = re.compile(r"(?:^| )([A-Za-z][\w?-]*)=")
# audit.py writes these after the process command, whose value may contain spaces and "=".
TAIL_RE = re.compile(r" (issue|issue_state|evidence)=")
# 被忽略的路径里，只有这些重新构建或重跑会再生成。按路径段匹配，不按子串。
# 拿不准的不收：.env、.dev.vars、.venv、样稿、设计稿。
CACHE_RULES = (
    ".wrangler/",            # wrangler 的本地状态
    ".tanstack/",            # TanStack 生成文件
    "*.tsbuildinfo",         # TypeScript 增量编译信息
    "test-results/",         # 测试运行输出
    "playwright-report/",    # Playwright 报告
    "dist/",                 # 构建产物
    "dist-*/",               # 带后缀的构建目录，例如 dist-web
    "node_modules/",         # 依赖目录，含嵌套的
    ".vite/",                # Vite 预构建缓存
    ".turbo/",               # Turborepo 缓存
    "coverage/",             # 覆盖率报告
    "tools/drive/",          # 本仓库页面检查的截图和浏览器目录
    "project.inlang/cache/", # inlang 插件缓存
    "__pycache__/",          # Python 字节码缓存，任意层级，目录名整段匹配
    ".pytest_cache/",        # pytest 缓存
    ".mypy_cache/",          # mypy 缓存
    ".ruff_cache/",          # ruff 缓存
)
# 审计无法替 Owner 决定、但 Owner 可以决定的依据。
OWNER_CALL = frozenset({"closed-no-pr", "no PR", "no-issue", "status-unavailable"})
CACHE_SENTENCE = "未纳入版本管理的只有可重新生成的缓存："
# A directory the main checkout's .lead-rebuildable declares rebuildable (#1578, #1583).
DECLARED_SENTENCE = "按仓库声明可重建："
BOARD_RECLAIM_MODULE = "board_reclaim"
# 没有工单号、目录本身干净时，Owner 决定是否清理；原因里列出相对 origin 默认分支多出的提交。
NO_TICKET_SENTENCE = "没有对应的工单，无法确认其中的提交是否已合入；清理会丢失这些提交："  # copy-ok: #554 验收规定的原句
# 每个仓库每次检查只查一次已合并的 PR。gh 单次上限是 1000。
PR_LIST_LIMIT = 1000
JUDGE_WORKERS = 8
# Background check (#702): the first one 10 minutes after start, then every 2 hours; the scheduler looks every 30 s.
BACKGROUND_FIRST_SECONDS = 600
BACKGROUND_SECONDS = 7200
BACKGROUND_SLOW_SECONDS = 14400  # the interval once a check made more than GH_LIMIT gh calls
BACKGROUND_TICK_SECONDS = 30
BACKGROUND_JUDGE_WORKERS = 3
# The directory judging of one background round stops starting new directories after this many seconds (#1579).
# A directory it did not reach is shown as ROUND_UNCHECKED and judged by a later round.
BACKGROUND_ROUND_SECONDS = 60
ROUND_UNCHECKED = "本轮未查"
BACKGROUND_NICE = 10  # the directory judging of a background check runs at this niceness
CHECK_NICE = 10  # audit.py runs at this niceness, for every check and clean
GH_LIMIT = 300  # gh calls in one check above which the background interval is lengthened
VIEWING_SECONDS = 120  # a 正在看 this recent means Owner has the list open
VIEWING_SKIP_LIMIT = 3600  # a background check is held back this long at most, in a row
GH_COUNT_DIR = Path(__file__).resolve().parent / "tools" / "gh-count"
READY_SEEN_NAME = "cleanable-since.json"
# Auto clean (#2025, plan #2013 B5): after each background check that succeeded, the board cleans what it may.
AUTO_CLEAN_GRACE_MARGIN = 600  # an item is cleaned once 可直接清理 for the current interval less this many seconds
AUTO_CLEAN_MAX = 50  # items one auto clean acts on at most
AUTO_CLEAN_OBJECTS = frozenset({"worktree", "worker", "terminal", "process"})
AUTO_CLEAN_OFF_NAME = "auto-clean.off"  # in the state directory: the lead's stop switch, and what a failed act writes
AUTO_CLEAN_RECENT_SECONDS = 7 * 86400
AUTO_CLEAN_RECENT_MAX = 500
AUTO_CLEAN_SKIPPED = "重新检查后已不是可直接清理，未处理"
AUTO_CLEAN_HALTED = "自动清理已暂停，未处理"
AUTO_CLEAN_NEVER = "自动清理从不动：主检出、未合并的、未提交的、保留名单里的、使用中的窗口、接力未结束的窗口、容器"
AUTO_PAUSE_LEAD = "领队技能还未更新到需要的版本，自动清理暂停"
AUTO_PAUSE_RECORD = "已投递的领队技能的投递记录无法读取，自动清理暂停"
AUTO_PAUSE_READONLY = "只读实例不自动清理"
# The squash merges of the three lead-skill tickets the auto clean relies on (plan 2.5), on main. The delivered
# lead skill's .ng-managed.json project_commit must contain all three (git merge-base --is-ancestor). A full checkout
# without any of them (a repository started afresh, #2761) instead asks whether its one root commit is an ancestor.
LEAD_SKILL_MERGES = (
    ("L1 #2016", "79c9c82728f24238be4649112ae8ed3591a2b32b"),
    ("L2 #2017", "e1f8a4fc621e19df6c3bc4ca1911d20f3f4656c6"),
    ("L3 #2018", "09c7cabf65e4439a566910cb67ff42537c160661"),
)
LEAD_DELIVERY_NAME = ".ng-managed.json"
CLEAN_LOG_NAME = "clean.jsonl"
SESSION_TEMP_PREFIXES = ("/private/tmp/claude-", "/tmp/claude-")
AGENT_GONE = "agent_not_found"
TITLE_MAX = 120
COMMAND_MAX = 120
IGNORED_SHOWN = 5
# A reason lists every file up to this many; past it, the first IGNORED_SHOWN (_listed).
LISTED_ALL = 8
# Where the directory rules leave the files they listed for _decide_worktree; never left on an item.
SHOWN_FILES = "_shown_files"
# 空终端（#688）：空闲不满这么多秒的不关，等下一次检查。audit.py 的 idle_s 是 tty 最后一次读写起算的下限。
TERMINAL_IDLE_SECONDS = 300
TERMINAL_RECENT = "空闲不满 5 分钟，下次检查时再查看"
TERMINAL_UNREADABLE = "无法读取这个终端的前台进程，不清理"
# #2021：领队给的两条终端保护，和关窗前再读进程表的两句拒绝。
TERMINAL_RELAY_PENDING = "接力停在半路，由领队续跑或收尾"
TERMINAL_TABLE_UNREADABLE = "读不到进程表，不清理"  # copy-ok: #2021 验收规定的原句
TERMINAL_BACKGROUND = "后台还有进程在跑，不清理"  # copy-ok: #2021 验收规定的原句
TERMINAL_FOCUSED = "这个窗格是当前焦点，不清理"
# A directory that is itself a main checkout, wherever git lists it (#2116): the check and the press say this.
MAIN_CHECKOUT = "这个目录是一个主检出，不清理"
# 「窗口仍开着」的两种终端，Owner 在页面上确认后才关。
TERMINAL_CHOOSE = {
    "unregistered-prefix": "标签名不带已登记的工人前缀，可能是手工打开的",
    "split-pane": "这个标签页里还有其他窗格",
}
# macOS chflags uchg / schg / uappnd / sappnd. Linux has no unprivileged equivalent; the mask stays 0 there.
_IMMUTABLE_FLAGS = (
    getattr(stat, "UF_IMMUTABLE", 0) | getattr(stat, "SF_IMMUTABLE", 0)
    | getattr(stat, "UF_APPEND", 0) | getattr(stat, "SF_APPEND", 0)
)
# Set by the HTTP handler for a clean that named no check. Python callers of clean(ids) leave it unset.
_http_ids_only = threading.local()


def note_http_ids_only(active):
    """Mark the clean running on this thread as an HTTP request that sent ids alone."""
    _http_ids_only.active = bool(active)


def _ids_only_http():
    return bool(getattr(_http_ids_only, "active", False))


def first_line(text):
    lines = (text or "").strip().splitlines()
    return lines[0] if lines else ""


def parse_line(line):
    """One audit.py row -> group, object, name and key=value fields.

    Notes such as "unsure: herdr unavailable" have no object, so they return None.
    """
    match = LINE_RE.match(line.rstrip("\r\n"))
    if match is None:
        return None
    group, body = match.groups()
    if body.startswith("object=terminal "):
        return _parse_terminal(GROUPS[group], body)
    # command= is last on process rows, followed only by these audit fields.
    head, marker, command = body.partition(" command=")
    obj, _, rest = head[len("object="):].partition(" ")
    if obj not in OBJECTS:
        return None
    # The name runs up to the first key=value field; paths and values may hold spaces,
    # so a value runs until the next key=.
    keys = list(KEY_RE.finditer(rest))
    name = (rest[:keys[0].start()] if keys else rest).strip()
    if not name:
        return None
    fields = {}
    for index, key in enumerate(keys):
        end = keys[index + 1].start() if index + 1 < len(keys) else len(rest)
        fields[key.group(1)] = rest[key.end():end].strip()
    record = {"group": GROUPS[group], "object": obj, "name": name, "fields": fields}
    # audit.py prints a directory as "<path> project=...". Any other first field means the path itself
    # holds a space and an "=" and was cut there, so the name is only the front part of the real path.
    if obj == "worktree" and keys and keys[0].group(1) != "project":
        record["suspect"] = "路径里有空格加等号，解析可能把路径截断了，不清理"
    if marker:
        tail = list(TAIL_RE.finditer(command))
        if tail:
            command, tail_text = command[:tail[0].start()], command[tail[0].start():]
            tail_keys = list(KEY_RE.finditer(tail_text))
            for index, key in enumerate(tail_keys):
                end = tail_keys[index + 1].start() if index + 1 < len(tail_keys) else len(tail_text)
                fields[key.group(1)] = tail_text[key.end():end].strip()
        fields["command"] = command
    return record


def _parse_terminal(group, body):
    """An object=terminal row (#688). Every value went through shlex.quote, so the row is read back with
    shlex.split: the pane id is the word after object=terminal, the rest are key=value. A row that does not
    split cleanly is skipped, so it never gets a button."""
    try:
        words = shlex.split(body)
    except ValueError:
        return None
    if len(words) < 2 or "=" in words[1] or not words[1].strip():
        return None
    fields = {}
    for word in words[2:]:
        key, sep, value = word.partition("=")
        if sep and key:
            fields[key] = value
    return {"group": group, "object": "terminal", "name": words[1], "fields": fields}


def _idle_seconds(fields):
    """audit.py's idle_s as an int, or None when it is unknown or not a number."""
    text = str(fields.get("idle_s", "")).strip()
    return int(text) if text.isdigit() else None


def _terminal_hold(record):
    """Why a terminal row gets no button, or None. Written before the relay-window rule: a terminal's
    tab label may look like a relay window (ab-q521), so the name never holds it. Only what the audit
    says holds it: relay-running (in use, counted only) and relay-pending (a relay stopped halfway, #2021),
    and process-table-unreadable (the audit could not read the process table, #2021)."""
    group, fields = record["group"], record["fields"]
    evidence = fields.get("evidence", "")
    if group == "in_use":
        return "使用中，不清理"
    if evidence == "process-info-unreadable":
        return TERMINAL_UNREADABLE
    if evidence == "relay-pending":
        return TERMINAL_RELAY_PENDING
    if evidence == "process-table-unreadable":
        return TERMINAL_TABLE_UNREADABLE
    offered = (group == "reclaim" and evidence == "empty-shell") or (group == "unsure" and evidence in TERMINAL_CHOOSE)
    if offered:
        idle = _idle_seconds(fields)
        if idle is None or idle < TERMINAL_IDLE_SECONDS:
            return TERMINAL_RECENT
    return None


def _pane_cwd(info):
    """The directory of a pane from herdr pane process-info (#703): the shell's own cwd, else the first
    foreground process that has one, else "". herdr puts cwd on each foreground process; there is no top-level cwd.
    """
    procs = info.get("foreground_processes")
    if not isinstance(procs, list):
        return ""
    procs = [proc for proc in procs if isinstance(proc, dict)]
    shell_pid = info.get("shell_pid")
    for proc in procs:
        cwd = str(proc.get("cwd") or "").strip()
        if cwd and shell_pid is not None and proc.get("pid") == shell_pid:
            return cwd
    for proc in procs:
        cwd = str(proc.get("cwd") or "").strip()
        if cwd:
            return cwd
    return ""


def _non_shell_foreground(info):
    """Names of the foreground processes that are not the shell, the way reclaim.non_shell_foreground reads them."""
    procs = info.get("foreground_processes")
    if not isinstance(procs, list):
        return ["unknown"]  # no list to read is not proof of an idle shell
    shell_pid = info.get("shell_pid")
    found = []
    for proc in procs:
        if not isinstance(proc, dict):
            continue
        name = os.path.basename(str(proc.get("name") or "").strip())
        argv0 = os.path.basename(str(proc.get("argv0") or "").strip())
        if shell_pid is not None and proc.get("pid") == shell_pid:
            continue
        if name in SHELL_NAMES or argv0 in SHELL_NAMES:
            continue
        found.append(name or argv0 or "unknown")
    return found


def _terminal_cleanable(record):
    group, evidence = record["group"], record["fields"].get("evidence", "")
    if group == "reclaim" and evidence == "empty-shell":
        return "auto"
    if group == "unsure" and evidence in TERMINAL_CHOOSE:
        return "choose"
    return "no"


def session_temp(path):
    """A directory inside a session's temp area: that session may still be using it."""
    return path.startswith(SESSION_TEMP_PREFIXES) or "/scratchpad/" in path


def _cache_dir(parts, is_dir, wanted):
    """True when wanted segments sit on a directory boundary inside parts."""
    width = len(wanted)
    if width == 0 or len(parts) < width:
        return False
    for index in range(len(parts) - width + 1):
        if parts[index:index + width] != wanted:
            continue
        end = index + width - 1
        if end == len(parts) - 1:
            return is_dir
        return True
    return False


def _glob_dir(parts, is_dir, body):
    """A one-segment directory glob, such as dist-*/. An empty match (dist-) does not count."""
    stem = body[:-1] if body.endswith("*") else body
    for index, name in enumerate(parts):
        if not (fnmatch.fnmatchcase(name, body) and name != stem):
            continue
        if index == len(parts) - 1:
            return is_dir
        return True
    return False


def _load_reclaim(audit):
    """reclaim.py from the directory of the audit.py this board runs, or None (#1583).

    The same file audit.py reads the declaration with (#1578), so the board and the skill cannot
    disagree. It is registered in sys.modules first: reclaim's dataclasses look their module up there.
    A copy that cannot be loaded, or has no read_declaration or _declared, declares nothing.
    """
    try:
        spec = importlib.util.spec_from_file_location(BOARD_RECLAIM_MODULE, Path(audit).parent / "reclaim.py")
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[BOARD_RECLAIM_MODULE] = module
        spec.loader.exec_module(module)
    except Exception:  # an old, missing or broken copy declares nothing; never a reason to fail a check
        sys.modules.pop(BOARD_RECLAIM_MODULE, None)
        return None
    if not (hasattr(module, "read_declaration") and hasattr(module, "_declared")):
        sys.modules.pop(BOARD_RECLAIM_MODULE, None)
        return None
    return module


def _rebuildable_reason(ignored, declared):
    """The 可直接清理 reason for ignored names: the cache sentence, and what the declaration names (#1583)."""
    cache = [name for name in ignored if name not in declared]
    parts = []
    if cache:
        parts.append(CACHE_SENTENCE + "、".join(cache))
    if declared:
        parts.append(DECLARED_SENTENCE + "、".join(declared))
    return "；".join(parts)


def _is_cache(path):
    """True when this git-status ignored path is on CACHE_RULES, by whole path segments."""
    is_dir = path.endswith("/")
    parts = [part for part in path.rstrip("/").split("/") if part]
    if not parts:
        return False
    for rule in CACHE_RULES:
        if not rule.endswith("/"):
            if not is_dir and fnmatch.fnmatchcase(parts[-1], rule):
                return True
            continue
        body = rule[:-1]
        if "*" in body and "/" not in body:
            if _glob_dir(parts, is_dir, body):
                return True
            continue
        if _cache_dir(parts, is_dir, body.split("/")):
            return True
    return False


def _unquote_git_path(path):
    """Git porcelain quotes a path and writes non-ASCII as octal bytes. The panel shows the path itself."""
    if len(path) < 2 or path[0] != '"' or path[-1] != '"':
        return path
    body = path[1:-1]
    raw = bytearray()
    index = 0
    while index < len(body):
        if body[index] != "\\":
            raw.extend(body[index].encode("utf-8"))
            index += 1
            continue
        chunk = body[index + 1:index + 4]
        if len(chunk) == 3 and all(char in "01234567" for char in chunk):
            raw.append(int(chunk, 8))
            index += 4
            continue
        nxt = body[index + 1] if index + 1 < len(body) else ""
        raw.extend({"n": b"\n", "t": b"\t", "\\": b"\\", '"': b'"'}.get(nxt, nxt.encode("utf-8")))
        index += 2
    return raw.decode("utf-8", "surrogateescape")


def ignored_paths(porcelain):
    """The ignored paths in `git status --ignored=matching --porcelain` output."""
    return [_unquote_git_path(line[3:].strip()) for line in porcelain.splitlines() if line.startswith("!! ")]


def untracked_paths(porcelain):
    """The untracked paths in `git status --porcelain` output."""
    return [_unquote_git_path(line[3:].strip()) for line in porcelain.splitlines() if line.startswith("?? ")]


def command_label(command):
    """The command as audit.py records it: whitespace collapsed and cut to 120 characters."""
    return " ".join(command.split())[:COMMAND_MAX]


def _names(paths):
    return "、".join(paths[:IGNORED_SHOWN])


def _listed(paths):
    """Every path when the list is short; otherwise the same cap the old reasons used."""
    if len(paths) <= LISTED_ALL:
        return "、".join(paths)
    return _names(paths)


def _issue_number(issue):
    """The digits of an audit issue field such as '#801', or '' when it is not one issue."""
    text = (issue or "").strip()
    if text.startswith("#"):
        text = text[1:]
    return text if text.isdigit() else ""


def _owned_by_owner(record):
    """Owner's own sessions and lead sessions are never cleaned."""
    return record["fields"].get("owner-or-unscoped") == "true" or record["name"].startswith("lead-")


def _unsaved_work(fields):
    """Why a worktree must be kept, or None when audit saw no unsaved work."""
    evidence = fields.get("evidence", "")
    if "uncommitted" in evidence:
        return "有未提交的改动，不清理"
    if "unmerged" in evidence or evidence == "commits-after-merge":
        return "有未合入的改动，不清理"
    return None


def _no_issue_unmerged(record):
    """Audit said unmerged, but the row names no issue, so the board looks itself (#554)."""
    if record.get("object") != "worktree":
        return False
    fields = record.get("fields") or {}
    if _issue_number(fields.get("issue", "")):
        return False
    evidence = fields.get("evidence", "")
    return "unmerged" in evidence or evidence == "commits-after-merge"


def _no_ticket_reason(ref, count, titles):
    """The 待你决定 sentence for a worktree that has no issue number."""
    shown = [title for title in titles if title][:3]
    body = f"比 {ref} 多 {count} 个提交"
    if shown:
        body += f"，最近 {len(shown)} 条：" + "、".join(shown)
    return NO_TICKET_SENTENCE + body


def duration_text(unchanged):
    """audit.py's elapsed_text (3h49m, 2d05h, 45m, 30s) in words."""
    found = re.fullmatch(r"(?:(\d+)d(\d+)h|(\d+)h(\d+)m|(\d+)m|(\d+)s)", unchanged or "")
    if not found:
        return ""
    days, day_hours, hours, minutes, only_minutes, seconds = found.groups()
    if days:
        return f"{int(days)} 天 {int(day_hours)} 小时"
    if hours:
        return f"{int(hours)} 小时 {int(minutes)} 分"
    if only_minutes:
        return f"{int(only_minutes)} 分"
    return f"{int(seconds)} 秒"


def _stalled(record):
    return record["object"] == "worker" and record["fields"].get("stalled?") == "true"


def _stalled_reason(fields):
    how_long = duration_text(fields.get("unchanged", ""))
    return f"卡住，屏幕 {how_long}无变化" if how_long else "卡住，屏幕一直没有变化"


def is_relay_window(name):
    """A relay window is named <prefix>-<relay letter><N>, and closes itself when its work ends. The letter is the one
    the home page reads for the relay role (relay_letters), not a fixed q (#605)."""
    letters = "|".join(sorted(re.escape(letter) for letter in relay_letters()))
    return bool(re.match(rf"^[a-z][a-z0-9]*-(?:{letters})\d+[b-z]?$", str(name or "")))


def _hold_reason(record):
    """Why an audit row must never be cleaned, or None. It only ever makes an item more careful."""
    group, obj, name, fields = record["group"], record["object"], record["name"], record["fields"]
    evidence, issue = fields.get("evidence", ""), fields.get("issue", "")
    if record.get("suspect"):
        return record["suspect"]
    if record.get("ambiguous"):
        return f"一行对应多个已登记目录，不清理：{record['name']}"
    if obj == "worktree" and evidence == "locked":
        return "目录被锁，不清理"
    if obj in REPORT_ONLY:
        return REPORT_ONLY[obj]
    if obj == "terminal":
        return _terminal_hold(record)
    if evidence == "relay-running" or is_relay_window(name):
        return "这是接力窗口，会自行收尾，不清理"
    if _stalled(record):
        return _stalled_reason(fields)
    if group == "in_use":
        return "工作中，不清理" if fields.get("status") == "working" else "使用中，不清理"
    if obj == "worker" and _owned_by_owner(record):
        return "Owner 或领队本人的会话，不清理"
    if obj == "worker" and fields.get("status") == "working":
        return "工作中，不清理"
    if evidence in ("closed-no-pr", "no PR") and obj != "worktree":
        # A finished research window has no pull request, so the panel has nothing safe to close.
        base = f"工单 {issue} 已关闭，但没有 PR，不清理" if issue else "工单已关闭，但没有 PR，不清理"
        return base + "，需手工关闭"
    if obj == "worktree":
        if session_temp(name) or evidence == "session-temp":
            return "位于某个会话的临时目录中，这个会话可能仍需使用，不清理"
        return _unsaved_work(fields)
    return None


def cleanable_of(record):
    """auto: clean without asking; choose: Owner picks it on the board; no: never touched."""
    if _hold_reason(record):
        return "no"
    # Ignored files cannot be told apart from lost work by the audit alone; _judge_worktrees looks at their names.
    obj, group, fields = record["object"], record["group"], record["fields"]
    evidence = fields.get("evidence", "")
    if obj == "terminal":
        return _terminal_cleanable(record)
    if obj == "worktree" and evidence == "ignored-files":
        return "no"
    if obj == "worktree" and (evidence in OWNER_CALL or group != "reclaim"):
        return "choose"
    if obj == "worker":
        if group == "reclaim":
            return "auto"
        if group == "unsure" and fields.get("status") in ("idle", "done"):
            return "choose"
        return "no"
    if obj == "container":
        # Its data cannot be got back, so Owner decides (#2025); the board never removes one by itself.
        return "choose" if group == "reclaim" else "no"
    return "auto" if group == "reclaim" else "no"


def _clean_reason(record):
    """Why an item audit.py calls reclaimable. Each sentence needs the field it names."""
    obj, name, fields = record["object"], record["name"], record["fields"]
    evidence, issue = fields.get("evidence", ""), fields.get("issue", "")
    if evidence == "delivered":
        target = issue if issue.startswith("#") else f"#{issue}" if issue else ""
        return f"已在工单 {target} 交了结论，窗口空闲" if target else "已在工单交了结论，窗口空闲"
    if evidence == "merged" and issue:
        if obj == "worker":
            return f"工单 {issue} 已关闭，PR 已合入；窗口空闲"
        if obj == "worktree":
            return f"工单 {issue} 已关闭，PR 已合入；目录没有改动，也没有进程使用"
        if obj == "process":
            return f"工单 {issue} 合入后遗留的进程"
    if obj == "container" and issue:
        return f"工单 {issue} 关闭后遗留的容器"
    if obj == "worktree" and evidence == "detached-clean-idle":
        return "分离的临时目录，没有改动，也没有进程使用"
    if obj == "process" and evidence == "cwd-deleted":
        return "工作目录已删除的遗留进程"
    if obj == "process" and evidence == "orphan":
        return "工单已合入，工作目录已不在的遗留进程"
    if obj == "process" and evidence == "lead-finished":
        return "领队已结束的工作区里的遗留进程"
    if obj == "terminal":
        return "空终端，前台没有运行的命令"
    if obj == "worktree-registration":
        return REGISTRATION_REASON
    return "审计判定可回收" + (f"：{evidence}" if evidence else "")


def reason_of(record, cleanable):
    hold = _hold_reason(record)
    if hold:
        return hold
    evidence = record["fields"].get("evidence", "")
    issue = record["fields"].get("issue", "")
    if record["object"] == "worktree" and evidence in ("closed-no-pr", "no PR"):
        return f"工单 {issue} 已关闭，但没有 PR" if issue else "工单已关闭，但没有 PR"
    if record["object"] == "worktree" and evidence == "ignored-files":
        return "审计发现目录中有被忽略的文件，删除后可能无法恢复，不清理"
    if record["object"] == "worktree" and evidence == "issue state unavailable":
        return "工单的关闭状态无法确认，待你决定"
    if cleanable == "auto":
        return _clean_reason(record)
    if cleanable == "choose" and record["object"] == "terminal":
        return TERMINAL_CHOOSE.get(evidence, "审计无法确认，待你决定")
    if cleanable == "choose" and record["object"] == "container":
        return f"{_clean_reason(record)}；{resources_text.CONTAINER_RECOVER}"
    if cleanable == "choose":
        return "已完成或空闲，但审计无法确认，待你决定"
    return "审计无法确定，待你查看"


# 无法自动判断（cleanable "choose"）的每一项归到一组原因，页面按组列出（#637，V11）：
# files 有未提交的文件、branch 分支未合并、window 窗口仍开着、idle 长期未使用。
CAUSES = ("files", "branch", "window", "idle")
BRANCH_EVIDENCE = frozenset({"no-issue", "unmerged", "commits-after-merge"})


def cause_of(item):
    """The reason group of a choose item. A cause set while judging (files) is kept."""
    if item.get("object") == "worker" or item.get("close") == "window":
        return "window"
    if item.get("commits") or item.get("evidence") in BRANCH_EVIDENCE:
        return "branch"
    if item.get("cause") in CAUSES:
        return item["cause"]
    return "idle"


def _set_causes(items):
    for item in items:
        if item.get("cleanable") == "choose":
            item["cause"] = cause_of(item)
        else:
            item.pop("cause", None)


def _make_item(record):
    """One parsed audit row -> the panel item. The id is object and name only."""
    cleanable = cleanable_of(record)
    fields = record["fields"]
    item = {
        "id": f"{record['object']}:{record['name']}",
        "group": record["group"],
        "object": record["object"],
        "project": fields.get("project", ""),
        "name": record["name"],
        "workspace": fields.get("workspace", ""),
        "status": fields.get("status", ""),
        "issue": fields.get("issue", ""),
        "evidence": fields.get("evidence", ""),
        "cwd": fields.get("cwd", ""),
        "pane": fields.get("pane", ""),
        "size": fields.get("size", ""),
        "stalled": _stalled(record),
        "reason": reason_of(record, cleanable),
        "cleanable": cleanable,
    }
    if "idle_days" in fields:
        item["idle_days"] = fields["idle_days"]
    if record["object"] == "terminal":
        # The id stays terminal:<pane>; the page shows the tab label and how long the pane has been idle.
        label = fields.get("name", "")
        item["name"] = label if label and label != "-" else record["name"]
        item["pane"] = record["name"]
        item["tab"] = fields.get("tab", "")
        item["workspace"] = fields.get("workspace_name", "") if fields.get("workspace_name", "-") != "-" else fields.get("workspace", "")
        item["idle"] = duration_text(fields.get("idle", ""))
        item["cwd"] = ""
        if item["cleanable"] != "no":
            item["close"] = "window"
    return item


def _boundary_prefix(text, path):
    """True when path is text, or text continues with a space. A shorter directory is not a match."""
    if not path or not text.startswith(path):
        return False
    return len(text) == len(path) or text[len(path)] in " \t"


def _record_with_path(line, name, suspect=""):
    """A worktree row whose name is a registered path, with fields read after that path."""
    match = LINE_RE.match(line.rstrip("\r\n"))
    group, body = match.groups()
    rest = body.split("object=worktree ", 1)[1]
    after = rest[len(name):].lstrip()
    keys = list(KEY_RE.finditer(after))
    fields = {}
    for index, key in enumerate(keys):
        end = keys[index + 1].start() if index + 1 < len(keys) else len(after)
        fields[key.group(1)] = after[key.end():end].strip()
    record = {"group": GROUPS[group], "object": "worktree", "name": name, "fields": fields}
    if suspect:
        record["suspect"] = suspect
    return record


def _parse_worktree_list(text):
    """Paths from `git worktree list --porcelain`, NUL-separated or one line per field."""
    if not text:
        return []
    if "\0" in text:
        return [record[len("worktree "):] for record in text.split("\0") if record.startswith("worktree ")]
    return [line[len("worktree "):] for line in text.splitlines() if line.startswith("worktree ")]


def _display_name(item_id, item):
    """The name a clean result shows. An unknown id shows the directory, not the whole id."""
    name = (item or {}).get("name")
    if name:
        return name
    rest = item_id.split(":", 1)[1] if ":" in item_id else item_id
    base = Path(rest).name
    return base or rest


def parse_output(text):
    """audit.py output -> ({id: item}, {id: parsed record}), in the order audit.py printed them.

    The id is object and name only, so one resource keeps its id across checks.
    Only what the text says is decided here; the board's own checks run in Resources.
    """
    items, raw = {}, {}
    for line in text.splitlines():
        record = parse_line(line)
        if record is None:
            continue
        item_id = f"{record['object']}:{record['name']}"
        if item_id in raw:
            continue
        items[item_id] = _make_item(record)
        raw[item_id] = record
    return items, raw


def unchecked_reason(line):
    if line.startswith(REGISTRATION_NOTE):
        project = line[len(REGISTRATION_NOTE):].strip()
        return f"项目 {project} 的目录登记读不出来，这个项目的目录未检查"
    return UNCHECKED_REASONS.get(line, f"审计报告「{line}」，这一类未检查")


def parse_notes(text):
    """audit.py's "<tool> unavailable" rows and the totals of the Docker and session-temp kinds.

    Returns (unchecked, totals). Each unchecked entry is {line, reason}: a kind audit.py could not
    check, which the panel must say instead of showing the check as complete.
    """
    unchecked, totals, seen = [], [], set()
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r\n")
        note = NOTE_RE.match(line)
        if note and note.group(1) not in seen:
            seen.add(note.group(1))
            unchecked.append({"line": note.group(1), "reason": unchecked_reason(note.group(1))})
            continue
        total = TOTAL_RE.match(line)
        if total:
            fields = {m.group(1): m.group(2) for m in re.finditer(r"(\w+)=(\S+)", total.group(2))}
            totals.append({"object": total.group(1), "count": fields.get("count", ""),
                           "unused": fields.get("unused", fields.get("stale", "")),
                           "size": fields.get("size", "")})
    return unchecked, totals


def _inside(child, parent):
    if not child:
        return False
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
    except ValueError:
        return False
    return True


def _local_cwds():
    """Current directories of processes on this machine, or None when they cannot be read.

    Read in this process. A later lsof would be blocked by the QA command gate, and the
    process that shows up after audit.py returns would be deleted.
    """
    if os.path.isdir("/proc"):
        found = []
        try:
            names = os.listdir("/proc")
        except OSError:
            return None
        for name in names:
            if not name.isdigit():
                continue
            try:
                found.append(os.readlink(f"/proc/{name}/cwd"))
            except OSError:
                continue
        return found
    return _darwin_cwds()


def _darwin_cwds():
    """macOS has no /proc. PROC_PIDVNODEPATHINFO (flavor 9) is 2352 bytes; the cwd is a C string at byte 152."""
    try:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    except OSError:
        return None
    needed = lib.proc_listpids(1, 0, None, 0)
    if needed <= 0:
        return None
    count = needed // 4 + 256
    buf = (ctypes.c_int * count)()
    filled = lib.proc_listpids(1, 0, buf, ctypes.sizeof(buf))
    if filled <= 0:
        return None
    size = 2352
    off = 152
    found = []
    for pid in buf[: filled // 4]:
        if not pid:
            continue
        raw = ctypes.create_string_buffer(size)
        if lib.proc_pidinfo(pid, 9, 0, raw, size) != size:
            continue
        end = raw.raw.find(b"\x00", off)
        if end <= off:
            continue
        found.append(raw.raw[off:end].decode("utf-8", "surrogateescape"))
    return found


# Set by Resources._run_audit around the one audit.py run: its environment (PATH with the gh counter first,
# and the count file). The real runner reads it here, so the audit's arguments stay what they were (#702).
_AUDIT_RUN = threading.local()


def _run_command(args, cwd=None, timeout=COMMAND_TIMEOUT):
    env = getattr(_AUDIT_RUN, "env", None)
    if env is not None:
        args = ["nice", "-n", str(CHECK_NICE), *args]
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)


def _count_lines(path):
    """How many lines the gh counter wrote to path, then the file is removed. 0 when it is not there."""
    try:
        with open(path, encoding="utf-8") as handle:
            count = sum(1 for _ in handle)
    except OSError:
        count = 0
    try:
        os.remove(path)
    except OSError:
        pass
    return count


def _load_text():
    try:
        return "/".join(f"{x:.1f}" for x in os.getloadavg())
    except OSError:
        return "?"


def ready_seen_path():
    """cleanable-since.json beside state.json: when each 可直接清理 item first showed up (#702). Never committed."""
    state = Path(os.environ.get("ORCBOARD_STATE", "~/.local/state/orcboard/state.json")).expanduser()
    return state.parent / READY_SEEN_NAME


def default_clean_log_path():
    """clean.jsonl beside state.json: two-step cleanup log (#715). Never committed."""
    state = Path(os.environ.get("ORCBOARD_STATE", "~/.local/state/orcboard/state.json")).expanduser()
    return state.parent / CLEAN_LOG_NAME


clean_log_path = default_clean_log_path


def _ready_key(record, item):
    """What makes an item the same thing from one check to the next. A pane with its tab, a pid with its command,
    a path, a container name. A change of key starts the clock again."""
    if not record:
        return json.dumps([item.get("object", ""), item.get("name", "")], ensure_ascii=False)
    fields = record.get("fields") or {}
    parts = [record["object"], record["name"], fields.get("pane", ""), fields.get("tab", ""),
             fields.get("pid", ""), fields.get("command", "")]
    return json.dumps(parts, ensure_ascii=False)


def _load_ready_seen(path):
    """{item id: {"key", "since"}} from the file. A missing or unreadable file starts every clock again."""
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        items = data["items"]
        return {str(k): {"key": str(v["key"]), "since": float(v["since"])} for k, v in items.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _result(item_id, ok, message):
    return {"id": item_id, "ok": ok, "message": message}


def _auto_result_row(line):
    """(epoch seconds, recent entry) for one clean.jsonl line that is an auto clean's result, else None."""
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict) or row.get("trigger") != "auto" or row.get("step") != "result":
        return None
    try:
        from datetime import datetime
        ts = datetime.fromisoformat(str(row.get("time", ""))).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None
    text = lambda key: row.get(key) if isinstance(row.get(key), str) and row.get(key) else None  # noqa: E731
    return ts, {
        "at": str(row.get("time")),
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or ""),
        "object": str(row.get("object") or ""),
        "ok": row.get("ok") is True,
        "does": text("does"),
        "recover": text("recover"),
        "message": str(row.get("message") or ""),
    }


# ---- 认识值表（#685）
# The evidence values audit.py and reclaim.py write, read from both files on 2026-11-13. A row whose
# evidence is not here (an empty one included) gets no button, whatever the rules above decided. A new
# value is added here before it can get one. This table only holds a new judgement back; keeping what
# Owner asked to keep is the job of protection_of.
KNOWN_EVIDENCE = frozenset({
    # issue and pull request state (reclaim.issue_verdict, relay)
    "OPEN", "merged", "relay-merged", "closed-no-pr", "pr-open", "pr-not-merged", "relay-running",
    "relay-pending", "issue-state-unavailable", "issue-state-unreadable", "pr-state-unavailable",
    "pr-state-unreadable", "issue-and-pr-missing", "repo-not-found", "repo-not-readable",
    # workers (audit.worker_findings, reclaim.pane_verdict)
    "delivered", "replaced", "status-working", "no-issue", "unknown-agent-state", "other-prefix", "owner-session",
    "lead-pane", "fast-lane",
    # directories (reclaim.worktree_verdict, audit.worktree_findings)
    "registrations-unavailable", "main-checkout", "not-registered", "prunable", "missing", "missing-directory",
    "not-a-directory", "locked", "process-unavailable", "process", "not-finished", "finished",
    "status-unavailable", "uncommitted", "ignored-files", "session-temp", "pr-head-unavailable",
    "commits-after-merge", "unmerged-unavailable", "unmerged", "recent", "detached-clean-idle",
    "branch-unavailable", "unmerged-commits", "unmerged-remote-commits", "no-unmerged-commits",
    # processes and containers (audit.process_findings, audit.container_findings)
    "cwd-not-readable", "shared-infra", "connections-unavailable", "connected", "cwd-deleted",
    "issue-not-in-cwd", "database-container", "unlabelled",
    # a leftover process whose directory is gone, or sits in a directory the lead declared finished (#2022;
    # reclaim.process_verdict): stopping the process is all a press does
    "orphan", "lead-finished",
    # report-only kinds
    "no-container", "idle-7d", "scan-unavailable",
    # terminals (#688; audit.terminal_findings, reclaim.pane_verdict): known on terminal rows only
    "empty-shell", "unregistered-prefix", "split-pane", "process-info-unreadable", "process-table-unreadable",
    # the two keep values (#859): protection_of rule 7 acts on them
    "owner-keep", "keep-unreadable",
    # the board's own rows and older spellings the board still reads
    "unregistered", "no PR", "issue state unavailable",
})
# 故意不认：audit.py writes these, and the board deliberately gives them no button yet.
DELIBERATELY_UNKNOWN = {
    "foreground-process": "终端使用中的行，看板只计入使用中，不给按钮",
    "background-job": "终端使用中的行，看板只计入使用中，不给按钮",
    "stalled?=true": "审计只把它写成字段，不写成 evidence 值",
}
# 故意不认的原因表（#2476）：audit.py 后来新写或补对出来的判断值，仍不给按钮，只写人话原因。
# 另设此表而不是放进 DELIBERATELY_UNKNOWN，免得顺带改变上面那三条写给开发者的说明。
UNKNOWN_EVIDENCE_REASONS = {
    "finished-unreadable": "工人的完成记录读不出来，不清理",
    "worker-root-missing": "容器挂载的工人目录已不在，交给领队清理",
    "本轮未查": "检查时间已到，未检查这个目录，不清理",
    "keep": "已列入保留名单，不清理",
    "pane-root": "这是终端窗格的 shell 进程，不清理",
    "herdr-unavailable": "无法读取 Herdr 状态，不清理",
    "ambiguous-group": "进程组跨多个工作目录，无法归属，不清理",
    "open-pr": "对应分支有未关闭的 PR，不清理",
    "worktree-gone": "容器关联的工作目录已不存在，不清理",
    "worktree-finished": "容器关联的工作目录对应工单已完成，暂不清理",
    "worktree-kept": "容器关联的工作目录仍保留，不清理",
    "has-git": "目录内含有 git 版本库信息，不清理",
    "content-unavailable": "无法读取或核对目录内容，不清理",
    "unsaved-files": "目录中有未纳入提交的文件，不清理",
    "in-git": "未登记目录的文件已全部纳入提交，暂不清理",
}


# Terminal values mean something only on a terminal row; on any other kind they are not known.
TERMINAL_EVIDENCE = frozenset({
    "empty-shell", "unregistered-prefix", "split-pane", "process-info-unreadable", "process-table-unreadable",
})


def unknown_evidence_reason(evidence, obj=None):
    """The 不可清理 reason for an evidence value the board does not know yet, or "" for a known one."""
    if evidence in KNOWN_EVIDENCE and (evidence not in TERMINAL_EVIDENCE or obj == "terminal"):
        return ""
    if evidence in UNKNOWN_EVIDENCE_REASONS:
        return UNKNOWN_EVIDENCE_REASONS[evidence]
    return f"看板还不认这种判断，不清理：{evidence or '（空）'}"


# ---- 保留闸（#685）
# protection_of(record, ctx) is the last word before a button and the first word of _act. It only ever
# makes an item more careful, and anything it cannot read counts as kept.
BOARD_KEEP_PATH = Path(__file__).resolve().parent / "config" / "board-keep.json"
LOCAL_KEEP_NAME = "board-keep.local.json"
OWNER_KEEP = "owner-keep"
KEEP_UNREADABLE = "keep-unreadable"
UNREADABLE_CWD = frozenset({"", "-", "unknown"})
CWD_KINDS = frozenset({"worker", "process", "terminal"})
UNKNOWN_PROJECTS = frozenset({"", "unknown"})
KEPT = "Owner 要求保留，不清理"
GUARD_LIST_UNREADABLE = "看板保留名单读不出，所有清理暂停"
GUARD_CWD = "读不出工作目录，不清理"
GUARD_LABEL = "读不出容器的 ng.worktree 标签，不清理"
GUARD_KEEP_UNREADABLE = "这个项目的保留清单读不出，不清理"
GUARD_KEEP_UNREADABLE_ALL = "有项目的保留清单读不出，且所属项目无法确定，所有清理暂停"
GUARD_REGISTRATION = "这个项目的目录登记读不出，不清理"
GUARD_LOCKED = "位于被锁的目录中，不清理"
GUARD_CONTEXT = "保留判断缺少信息，不清理"
GUARD_ERROR = "保留判断出错，不清理"
GUARD_KEYS = ("board_keep", "owner_keep_paths", "keep_unreadable_projects", "keep_unreadable_all",
              "registration_projects", "locked_paths", "acting")
REGISTRATION_RE = re.compile(r"^(?:reclaim|in-use|unsure): worktree registrations unavailable project=(.*)$")


def local_keep_path():
    """board-keep.local.json in the board's state directory, beside state.json. Never committed."""
    state = Path(os.environ.get("ORCBOARD_STATE", "~/.local/state/orcboard/state.json")).expanduser()
    return state.parent / LOCAL_KEEP_NAME


class KeepListError(ValueError):
    """A keep list file that exists (or must exist) and cannot be used."""


def _keep_file(path, required):
    """(names, paths, delivered) of one keep list. A missing file is empty unless it is required."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        if required:
            raise KeepListError(f"缺少 {path}") from None
        return [], [], []
    except OSError as e:
        raise KeepListError(str(e)) from None
    try:
        data = json.loads(text)
    except ValueError as e:
        raise KeepListError(f"{path}：{e}") from None
    if not isinstance(data, dict):
        raise KeepListError(f"{path}：不是 JSON 对象")
    names, paths = data.get("names", []), data.get("paths", [])
    if not isinstance(names, list) or not isinstance(paths, list):
        raise KeepListError(f"{path}：names、paths 必须是列表")
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise KeepListError(f"{path}：名字必须是非空文本")
    for item in paths:
        if not isinstance(item, str) or not (item.startswith("/") or item.startswith("~")):
            raise KeepListError(f"{path}：路径必须以 / 或 ~ 开头：{item!r}")
    delivered = data.get("delivered_projects")
    if delivered is not None:
        if not isinstance(delivered, list):
            raise KeepListError(f"{path}：delivered_projects 必须是列表")
        for proj in delivered:
            if not isinstance(proj, str) or not proj.strip():
                raise KeepListError(f"{path}：项目必须是非空文本")
        delivered_projects = [proj.strip() for proj in delivered]
    else:
        delivered_projects = []
    return [name.strip() for name in names], list(paths), delivered_projects


def path_key(path):
    """A path compared the way protection_of compares: realpath, split into parts, each casefolded.

    macOS volumes ignore case by default, so AB-S562 and ab-s562 are one directory. Raises on a path
    that cannot be resolved.
    """
    real = os.path.realpath(os.path.expanduser(str(path)))
    return tuple(part.casefold() for part in Path(real).parts)


def _at_or_under(child, parent):
    """True when child is parent or lies under it, segment by segment: ab-s56 is not under ab-s562."""
    return len(child) >= len(parent) and child[:len(parent)] == parent


def load_board_keep(repo_path=BOARD_KEEP_PATH, local_path=None):
    """The board keep list: {"names": casefolded names, "paths": path keys, "delivered_projects": frozenset},
    or None when it cannot be read.

    It is the committed config/board-keep.json joined with board-keep.local.json in the state directory.
    The committed file must exist; the local one may be missing. Any bad file makes the whole list unreadable.
    """
    try:
        names, paths, delivered = _keep_file(repo_path, required=True)
        local_names, local_paths, local_delivered = _keep_file(local_path or local_keep_path(), required=False)
        return {
            "names": frozenset(name.casefold() for name in names + local_names),
            "paths": tuple(path_key(item) for item in paths + local_paths),
            "delivered_projects": frozenset(delivered + local_delivered),
        }
    except Exception as e:  # noqa: BLE001 — any failure reads as an unreadable list
        LOG.warning("看板保留名单读不出，所有清理暂停：%s", e)
        return None


def _row_fields(line):
    """(evidence, project) of any audit row, including kinds parse_line skips (a terminal row)."""
    record = parse_line(line)
    if record is not None:
        fields = record["fields"]
        return fields.get("evidence", ""), fields.get("project", "")
    match = LINE_RE.match(line.rstrip("\r\n"))
    if match is None:
        return "", ""
    body = match.group(2)
    keys = list(KEY_RE.finditer(body))
    fields = {}
    for index, key in enumerate(keys):
        end = keys[index + 1].start() if index + 1 < len(keys) else len(body)
        fields[key.group(1)] = body[key.end():end].strip()
    return fields.get("evidence", ""), fields.get("project", "")


def guard_context(output, keep, unreadable_mains=()):
    """What protection_of needs from one audit. Built new for every audit and never reused.

    keep is load_board_keep()'s answer. unreadable_mains are main checkouts whose worktree list the
    board itself could not read. Raises when a part cannot be built; the caller then has no context.
    """
    owner_keep_paths, locked_paths = [], []
    keep_unreadable_projects, registration_projects = set(), set()
    keep_unreadable_all = False
    for line in (output or "").splitlines():
        note = REGISTRATION_RE.match(line.rstrip("\r\n"))
        if note:
            registration_projects.add(note.group(1).strip())
            continue
        evidence, project = _row_fields(line)
        if evidence == KEEP_UNREADABLE:
            if project in UNKNOWN_PROJECTS:
                keep_unreadable_all = True
            else:
                keep_unreadable_projects.add(project)
        record = parse_line(line)
        if record is None or record["object"] != "worktree":
            continue
        if evidence == OWNER_KEEP:
            owner_keep_paths.append(path_key(record["name"]))
        elif evidence == "locked":
            locked_paths.append(path_key(record["name"]))
    for main in unreadable_mains:
        registration_projects.add(Path(main).name)
    return {
        "board_keep": keep,
        "owner_keep_paths": tuple(owner_keep_paths),
        "keep_unreadable_projects": frozenset(keep_unreadable_projects),
        "keep_unreadable_all": keep_unreadable_all,
        "registration_projects": frozenset(registration_projects - {""}),
        "locked_paths": tuple(locked_paths),
        "acting": False,
    }


def _record_names(record):
    """The names a keep list name can match: a worker or terminal, each container name,
    a directory's last segment, a process's workspace."""
    obj, name, fields = record["object"], record["name"], record.get("fields") or {}
    if obj == "worker":
        return [name]
    if obj == "terminal":
        return [fields.get("name", "")]
    if obj == "container":
        return [part.strip() for part in name.split(",")]
    if obj in ("worktree", "worktree-registration"):
        return [Path(name).name]
    if obj == "process":
        return [fields.get("workspace", "")]
    return [name]


def _record_path(record, ctx):
    """(path key or None, why not readable). A directory is its own path; a worker, process or terminal
    its cwd; a container the ng.worktree label read by the board (only by name until it is read)."""
    obj, fields = record["object"], record.get("fields") or {}
    if obj in ("worktree", "worktree-registration"):
        return path_key(record["name"]), ""
    if obj in CWD_KINDS:
        cwd = str(fields.get("cwd", "")).strip()
        if cwd in UNREADABLE_CWD:
            return None, GUARD_CWD
        try:
            return path_key(cwd), ""
        except Exception:  # noqa: BLE001
            return None, GUARD_CWD
    if obj == "container":
        if "worktree" not in record and not ctx["acting"]:
            return None, ""
        label = str(record.get("worktree") or "").strip()
        if not label:
            return None, GUARD_LABEL
        try:
            return path_key(label), ""
        except Exception:  # noqa: BLE001
            return None, GUARD_LABEL
    return None, ""


def _board_list_hit(record, ctx):
    """True when the board keep list itself names this item (by name or path), whatever the audit said."""
    keep = ctx.get("board_keep")
    if not keep:
        return False
    if {name.casefold() for name in _record_names(record) if name} & keep["names"]:
        return True
    key, _why = _record_path(record, ctx)
    if key is None:
        return False
    return any(_at_or_under(key, kept) or (record["object"] == "worktree" and _at_or_under(kept, key))
               for kept in keep["paths"])


def _protection(record, ctx):
    keep = ctx["board_keep"]
    # 1. the board keep list cannot be read: nothing is cleaned
    if keep is None:
        return GUARD_LIST_UNREADABLE
    obj, fields = record["object"], record.get("fields") or {}
    evidence, project = fields.get("evidence", ""), fields.get("project", "")
    # 7. the audit's own keep answers (#859)
    if evidence == OWNER_KEEP:
        return KEPT
    if ctx["keep_unreadable_all"]:
        return GUARD_KEEP_UNREADABLE_ALL
    if evidence == KEEP_UNREADABLE or project in ctx["keep_unreadable_projects"]:
        return GUARD_KEEP_UNREADABLE
    # 2. a name on the board keep list
    if {name.casefold() for name in _record_names(record) if name} & keep["names"]:
        return KEPT
    # 4. a working directory (or a container label) that cannot be read
    key, why = _record_path(record, ctx)
    if why:
        return why
    # 3. at or under a kept path; a directory to delete that holds a kept path
    if key is not None:
        for kept in keep["paths"] + ctx["owner_keep_paths"]:
            if _at_or_under(key, kept) or (obj == "worktree" and _at_or_under(kept, key)):
                return KEPT
    # 5. the project's registrations cannot be read, or the item lies in a locked directory
    if project and project in ctx["registration_projects"]:
        return GUARD_REGISTRATION
    if key is not None and any(_at_or_under(key, locked) for locked in ctx["locked_paths"]):
        return GUARD_LOCKED
    return ""


def protection_of(record, ctx):
    """Why this item must not get a button or be acted on, or "" when nothing keeps it.

    Called in two places only: the last step of Resources._audit_run, and the first statement of
    Resources._act. It fails closed: a missing part of ctx (6) or an error while judging (8) keeps the item.
    """
    try:
        if not isinstance(ctx, dict) or any(key not in ctx for key in GUARD_KEYS):
            return GUARD_CONTEXT
        return _protection(record, ctx)
    except Exception as e:  # noqa: BLE001 — 8. an error is a hit
        LOG.warning("保留判断出错，按保留处理：%s %s", (record or {}).get("name") if isinstance(record, dict) else "", e)
        return GUARD_ERROR


def _stat_key(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _git_state(path):
    """What git keeps on disk for a worktree: HEAD, the branch file HEAD names, packed-refs and the index.

    Read from the files, so no git call is made (#1579). None when the layout is not the usual one.
    """
    try:
        dot = Path(path) / ".git"
        if dot.is_file():
            first = dot.read_text(encoding="utf-8").strip()
            if not first.startswith("gitdir:"):
                return None
            gitdir = (Path(path) / first[len("gitdir:"):].strip()).resolve()
        elif dot.is_dir():
            gitdir = dot
        else:
            return None
        head = (gitdir / "HEAD").read_text(encoding="utf-8")
        common = gitdir
        if (gitdir / "commondir").is_file():
            common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
        ref = ""
        if head.startswith("ref:"):
            ref_file = common / head[len("ref:"):].strip()
            if ref_file.is_file():
                ref = ref_file.read_text(encoding="utf-8")
        return (head, ref, _stat_key(common / "packed-refs"), _stat_key(gitdir / "index"))
    except (OSError, ValueError):
        return None


def _replay_judgement(item, changed, removed):
    """Put back what an earlier judging changed on an item (see Resources._decide_cached)."""
    for key in removed:
        item.pop(key, None)
    for key, value in changed.items():
        item[key] = list(value) if isinstance(value, list) else value


class Resources:
    def __init__(self, audit=None, audit_cwd=None, run=None, kill=None, clock=None,
                 keep_path=BOARD_KEEP_PATH, local_keep=None, seen_path=None, wall=None,
                 clean_log_path=None):
        self.audit = Path(audit) if audit is not None else lead_paths.audit_script_path()
        # The declaration reader of the audit.py this board runs (#1583); None declares nothing.
        self._reclaim = _load_reclaim(self.audit)
        # The board keep list (#685): the committed file, and the local one in the state directory.
        self._keep_path = Path(keep_path)
        self._local_keep = Path(local_keep) if local_keep else None
        # Two-step clean log (#715): clean.jsonl in the state directory.
        self._clean_log_path = Path(clean_log_path) if clean_log_path else default_clean_log_path()
        # What protection_of needs from the last audit; None until one finishes, so _act refuses.
        self._guard_ctx = None
        # Names held back by the board keep list alone (the audit did not say owner-keep). Should be empty.
        self._board_keep_only = []
        self.audit_cwd = audit_cwd or Path(__file__).resolve().parent
        self._run = readonly.guard_runner(run or _run_command)
        self._kill = readonly.guard_kill(kill or os.kill)
        self._clock = clock or time.monotonic
        # Held by one audit at a time: a background check, or a clean for its whole run.
        self._audit_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state = "idle"
        self._checked_at = None
        # Identifies the check the panel is showing. None until one check finishes.
        # Omitted from the idle snapshot so the empty shape stays stable.
        self._check_id = None
        self._error = ""
        self._last_audit_output = ""
        # The check id the page named on the clean that is running, captured before the re-audit.
        self._clean_token = None
        self._shown_check_id = None
        self._shown_checked_at = None
        # True only after a check() finished. A clean's re-audit is not a list Owner was shown,
        # so the next clean that names no check cannot treat it as a confirmation.
        self._list_was_shown = False
        self._shown_for_this_clean = False
        self._items = []
        self._unchecked = []
        self._totals = []
        # True while a background check runs; a clean holds _audit_lock too, but is reported as "cleaning".
        self._checking = False
        self._audit_seconds = None
        # Stages of the last check, beside audit_seconds: [{"stage", "seconds"}, ...].
        self._audit_stages = None
        # Merged PR heads for the check that is running, keyed by git common dir. One gh call per repo.
        self._pr_cache = {}
        self._pr_lock = threading.Lock()
        # The last clean, kept until the next one starts (or the server restarts): see _start_clean.
        self._clean = None
        # Set by stop_clean() while a clean runs: the clean starts no further item (#599).
        self._stop_requested = threading.Event()
        # Filled for one audit: registered worktrees, their sibling folder, and herdr agents.
        self._worktree_paths = []
        self._leftover_roots = []
        self._unreadable_mains = []
        self._agents = None
        self._cwd_users = None
        self._cwd_users_loaded = False
        # Background rounds only (#1579): directory -> (state key, what the last judging changed, keys it removed).
        self._judged = {}
        self._round_deadline = None  # the clock time after which a background round judges no more directories
        # Background check (#702). Set by start_background() (10 minutes on); a tick arms it when nothing did.
        self._next_check_at = None
        self._background_seconds = BACKGROUND_SECONDS
        self._held_since = None  # when the background check started being held back for Owner's 正在看
        self._viewed_at = None  # the clock time of the last 正在看
        self._background = False  # True while a background check runs: judging then runs niced, 3 at a time
        self._clean_waiting = False  # a clean is queued behind a running check
        self._gh_calls = 0  # gh calls the board itself made in this check
        self._gh_lock = threading.Lock()
        self._gh_count_file = None  # the file the gh counter appends to while a check's audit runs
        # When each 可直接清理 item first showed up: {id: {"key", "since"}}. Kept in memory when seen_path is None.
        self._seen_path = Path(seen_path) if seen_path else None
        self._wall = wall or time.time
        self._seen = _load_ready_seen(self._seen_path)
        # Auto clean (#2025): the wall time of its last run, why it stopped (None when it did not), and the auto rows
        # of clean.jsonl as last read ((size, mtime) of the file, rows), so a snapshot reads the file only when it grew.
        self._auto_last_run = None
        self._auto_paused = None
        self._auto_rows = (None, [])
        self._act_guarded = False  # set by _act: True when the keep guard held its last item

    def start_background(self):
        """Start the thread that runs the background check when one is due. Called once by the server."""
        self._next_check_at = self._clock() + BACKGROUND_FIRST_SECONDS
        threading.Thread(target=self._background_loop, name="resources-background", daemon=True).start()

    def _background_loop(self):
        while True:
            time.sleep(BACKGROUND_TICK_SECONDS)
            beats.begin("resources-background")
            try:
                self.background_tick()
            except Exception:  # noqa: BLE001 — the loop must go on; the next tick tries again
                LOG.exception("后台检查出错")
            finally:
                beats.end("resources-background")

    def note_viewing(self):
        """Owner's list is open (the page sends 正在看 every 30 s while visible). Holds a background check back."""
        with self._state_lock:
            self._viewed_at = self._clock()

    def _busy(self):
        with self._state_lock:
            cleaning = self._clean is not None and self._clean["finished_at"] is None
            return self._checking or cleaning or self._clean_waiting

    def _viewed_recently(self, now):
        return self._viewed_at is not None and now - self._viewed_at <= VIEWING_SECONDS

    def background_tick(self):
        """Run the background check if one is due. Returns True when it ran (#702).

        A due slot is skipped while a check or a clean is running: the next slot is one interval on. While Owner
        is looking at the list the check is held back and retried on each tick, but for at most VIEWING_SKIP_LIMIT
        in a row. The lock is taken without waiting, so a background check never queues behind a click.
        """
        now = self._clock()
        if self._next_check_at is None:
            self._next_check_at = now + BACKGROUND_FIRST_SECONDS
            return False
        if now < self._next_check_at:
            return False
        if self._busy():
            self._next_check_at = now + self._background_seconds
            self._held_since = None
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 后台检查跳过：检查或清理正在进行", flush=True)
            return False
        if self._viewed_recently(now):
            if self._held_since is None:
                self._held_since = now
            if now - self._held_since < VIEWING_SKIP_LIMIT:
                return False
        if not self._audit_lock.acquire(blocking=False):
            self._next_check_at = now + self._background_seconds
            return False
        try:
            self._held_since = None
            self._next_check_at = now + self._background_seconds
            with self._state_lock:
                self._checking = True
            self._background = True
            try:
                try:
                    outcome = self._timed_check("后台检查")
                finally:
                    self._background = False
                gh = outcome[1] if outcome else 0
                if gh > GH_LIMIT and self._background_seconds != BACKGROUND_SLOW_SECONDS:
                    self._background_seconds = BACKGROUND_SLOW_SECONDS
                    self._next_check_at = now + self._background_seconds
                    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 后台检查 gh={gh} 超过 {GH_LIMIT}，间隔改为 4 小时",
                          flush=True)
                if outcome is not None:
                    self._auto_clean_locked()
            finally:
                with self._state_lock:
                    self._checking = False
        finally:
            self._audit_lock.release()
        return True

    # ---- auto clean (#2025, plan #2013 B5, sections 2.2 and 2.3)

    def _off_path(self):
        """auto-clean.off in the state directory (beside clean.jsonl)."""
        return self._clean_log_path.parent / AUTO_CLEAN_OFF_NAME

    def _auto_pause_reason(self):
        """Why the auto clean must not act this round, or "" when it may. Checked before anything is picked."""
        if readonly.ENABLED:
            return AUTO_PAUSE_READONLY
        off = self._off_path()
        try:
            if off.exists():
                text = off.read_text(encoding="utf-8", errors="replace").strip()
                shown = infer.redact(first_line(text))[:200] if text else ""
                return f"状态目录里有 {AUTO_CLEAN_OFF_NAME}，自动清理暂停" + (f"：{shown}" if shown else "")
        except OSError as e:
            return f"无法读取 {AUTO_CLEAN_OFF_NAME}，自动清理暂停：{e}"
        ctx = self._guard_ctx
        if not isinstance(ctx, dict) or not ctx:
            return GUARD_CONTEXT
        if ctx.get("board_keep") is None:
            return GUARD_LIST_UNREADABLE
        if ctx.get("keep_unreadable_all"):
            return GUARD_KEEP_UNREADABLE_ALL
        return self._lead_gate_reason()

    def _is_checkout_audit(self, git):
        """True when self.audit points at the checkout audit script in audit_cwd or its main checkout."""
        rel_audit = lead_paths.CHECKOUT_AUDIT_REL
        try:
            audit_real = Path(os.path.realpath(self.audit))
        except OSError:
            return False
        cwd_path = Path(self.audit_cwd)
        candidate_roots = [cwd_path]
        if audit_real != Path(os.path.realpath(cwd_path / rel_audit)):
            ok_top, top_out = self._call([*git, "rev-parse", "--show-toplevel"])
            if ok_top and top_out.strip():
                candidate_roots.append(Path(top_out.strip()))
            ok_common, common_out = self._call([*git, "rev-parse", "--git-common-dir"])
            if ok_common and common_out.strip():
                common_dir = Path(common_out.strip())
                if not common_dir.is_absolute():
                    common_dir = cwd_path / common_dir
                try:
                    resolved_common = common_dir.resolve()
                except OSError:
                    resolved_common = common_dir
                if resolved_common.name == ".git":
                    candidate_roots.append(resolved_common.parent)
        for root in candidate_roots:
            try:
                if audit_real == Path(os.path.realpath(root / rel_audit)):
                    return True
            except OSError:
                continue
        return False

    def _lead_gate_reason(self):
        """"" when the delivered lead skill (the project_commit of its .ng-managed.json, beside the audit.py this board
        runs) or the checkout's own skills/lead/scripts/audit.py against HEAD contains the three lead merges L1-L3;
        otherwise why not. Asked of the board's own repository; one without any of the three is judged by _root_gate_reason."""
        git = ["git", "-C", str(self.audit_cwd)]
        record = self.audit.parent.parent / LEAD_DELIVERY_NAME
        if record.exists():
            try:
                data = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return AUTO_PAUSE_RECORD
            if not isinstance(data, dict):
                return AUTO_PAUSE_RECORD
            commit = data.get("project_commit")
            if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{7,64}", commit):
                return AUTO_PAUSE_RECORD
            managed_by = data.get("managed_by")
            if managed_by is not None and managed_by != "orcboard":
                return AUTO_PAUSE_RECORD
            if managed_by == "orcboard":
                ok_commit, _out = self._call([*git, "cat-file", "-e", f"{commit}^{{commit}}"])
                if not ok_commit:
                    return AUTO_PAUSE_RECORD
        elif self._is_checkout_audit(git):
            ok_head, head_out = self._call([*git, "rev-parse", "HEAD"])
            commit = head_out.strip() if ok_head else ""
            if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
                return f"{AUTO_PAUSE_LEAD}（缺 {LEAD_SKILL_MERGES[0][0]}）"
        else:
            return AUTO_PAUSE_RECORD
        inside = [self._call([*git, "cat-file", "-e", f"{merge}^{{commit}}"])[0] for _label, merge in LEAD_SKILL_MERGES]
        if any(inside):
            # The old history (or some of it): each merge asked as before; one not in the checkout fails its question.
            for label, merge in LEAD_SKILL_MERGES:
                ok, _out = self._call([*git, "merge-base", "--is-ancestor", merge, commit])
                if not ok:
                    return f"{AUTO_PAUSE_LEAD}（缺 {label}）"
            return ""
        return self._root_gate_reason(git, commit)

    def _root_gate_reason(self, git, commit):
        """The gate in a checkout without any of the three merges (#2761): a repository started afresh, whose one root
        commit already holds their content. "" only when the checkout is full, project_commit is a commit of it with
        exactly one root commit, and that root is its ancestor; anything else (git failing included) pauses."""
        paused = f"{AUTO_PAUSE_LEAD}（缺 {LEAD_SKILL_MERGES[0][0]}）"
        # cat-file fails alike for a commit that is not there and for git failing (a timeout). This one answers with
        # success and nothing only when none of the three is there.
        merges = [merge for _label, merge in LEAD_SKILL_MERGES]
        ok, out = self._call([*git, "rev-list", "--ignore-missing", "--no-walk", *merges])
        if not ok or out.strip():
            return paused
        ok, out = self._call([*git, "rev-parse", "--is-shallow-repository"])
        if not ok or out.strip() != "false":
            return paused
        ok, _out = self._call([*git, "cat-file", "-e", f"{commit}^{{commit}}"])
        if not ok:
            return paused
        ok, out = self._call([*git, "rev-list", "--max-parents=0", commit])
        roots = out.split() if ok else []
        if len(roots) != 1 or not re.fullmatch(r"[0-9a-f]{40,64}", roots[0]):
            return paused
        ok, _out = self._call([*git, "merge-base", "--is-ancestor", roots[0], commit])
        return "" if ok else paused

    def _auto_pick(self):
        """The ids this round may clean: 可直接清理 at this check, one of the four kinds, 可直接清理 without a break for
        the current interval less AUTO_CLEAN_GRACE_MARGIN, and for a worker window not the focused pane. At most
        AUTO_CLEAN_MAX, in the order of the list."""
        now = self._wall()
        wait = self._background_seconds - AUTO_CLEAN_GRACE_MARGIN
        with self._state_lock:
            items = [dict(item) for item in self._items]
            seen = dict(self._seen)
        agents = self._agents
        picked = []
        for item in items:
            if item.get("cleanable") != "auto" or item.get("object") not in AUTO_CLEAN_OBJECTS:
                continue
            entry = seen.get(item["id"])
            if entry is None or now - entry["since"] < wait:
                continue
            if item["object"] == "worker" and self._focused_or_unknown(item, agents):
                continue
            picked.append(item["id"])
            if len(picked) >= AUTO_CLEAN_MAX:
                break
        return picked

    @staticmethod
    def _focused_or_unknown(item, agents):
        """True when herdr's agent list of this check has the worker's pane focused, or has no answer for it."""
        if not isinstance(agents, list):
            return True
        found = next((agent for agent in agents if isinstance(agent, dict) and agent.get("pane_id") == item.get("pane")),
                     None)
        return found is None or found.get("focused") is True

    def _auto_clean_locked(self):
        """One auto clean, right after a background check that succeeded. Caller holds _audit_lock.

        Nothing is acted on while a stop condition holds. The pick goes through _clean_locked(..., auto=True): a fresh
        audit, the re-check and the keep guard, a prepare and a result line each. An act that fails writes
        auto-clean.off, so the auto clean stays stopped (a restart included) until the file is removed.
        """
        with self._state_lock:
            self._auto_last_run = self._wall()
        try:
            reason = self._auto_pause_reason()
            with self._state_lock:
                self._auto_paused = reason or None
            if reason:
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 自动清理暂停：{reason}", flush=True)
                return []
            picked = self._auto_pick()
            if not picked:
                return []
            # The auto clean confirms nothing Owner was shown: no page token, no list shown for it.
            with self._state_lock:
                self._clean_token = None
                self._shown_for_this_clean = False
            results = self._clean_locked(picked, auto=True)
        except Exception as e:  # noqa: BLE001 — an error stops the auto clean until the lead looks
            LOG.exception("自动清理出错")
            self._write_off(None, f"自动清理出错：{e}")
            return []
        cleaned = {result["id"] for result in results if result["ok"]}
        with self._state_lock:
            self._items = [item for item in self._items if item["id"] not in cleaned]
            self._seen = {key: value for key, value in self._seen.items() if key not in cleaned}
        done = sum(1 for result in results if result["ok"])
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 自动清理 {len(picked)} 项，完成 {done} 项", flush=True)
        return results

    def _write_off(self, item_id, reason):
        """Stop the auto clean: auto-clean.off with the time, the item and the reason. Survives a restart."""
        now = self._wall()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        body = {"time": stamp, "at": int(now), "id": item_id, "reason": str(reason or "")}
        text = (f"{stamp} 自动清理动手失败，已暂停：{item_id or '-'}：{reason}\n"
                + json.dumps(body, ensure_ascii=False) + "\n")
        try:
            off = self._off_path()
            off.parent.mkdir(parents=True, exist_ok=True)
            off.write_text(text, encoding="utf-8")
        except OSError as e:
            LOG.warning("写不进 %s：%s", self._off_path(), e)
        with self._state_lock:
            self._auto_paused = f"自动清理动手失败，已暂停：{item_id or '-'}：{reason}"

    def _auto_recent(self):
        """The auto clean's result rows of the last 7 days from clean.jsonl, newest first, at most 500."""
        path = self._clean_log_path
        try:
            st = path.stat()
            key = (st.st_size, st.st_mtime_ns)
        except OSError:
            return []
        with self._state_lock:
            cached_key, rows = self._auto_rows
        if cached_key != key:
            rows = []
            try:
                with path.open(encoding="utf-8", errors="replace") as f:
                    for line in f:
                        row = _auto_result_row(line)
                        if row is not None:
                            rows.append(row)
            except OSError:
                return []
            rows.sort(key=lambda entry: entry[0], reverse=True)
            with self._state_lock:
                self._auto_rows = (key, rows)
        since = self._wall() - AUTO_CLEAN_RECENT_SECONDS
        return [dict(entry) for ts, entry in rows if ts >= since][:AUTO_CLEAN_RECENT_MAX]

    def _auto_clean_block_locked(self):
        next_run = None
        if self._next_check_at is not None:
            next_run = self._wall() + max(0.0, self._next_check_at - self._clock())
        return {
            "enabled": not readonly.ENABLED,
            "paused_reason": self._auto_paused,
            "interval_seconds": int(self._background_seconds),
            "last_run_at": self._auto_last_run,
            "next_run_at": next_run,
            "recent": [],
            "never_touches": AUTO_CLEAN_NEVER,
            "log_path": str(self._clean_log_path),
        }

    def _timed_check(self, why):
        """One check, with its line in server.log: start, end, seconds, load and gh calls (#702).

        The gh calls are the board's own (_call) plus the ones tools/gh-count counted in audit.py's run.
        Caller holds _audit_lock. Returns (items, gh) or None when the audit failed.
        """
        fd, count_file = tempfile.mkstemp(prefix="gh-count-")
        os.close(fd)
        with self._gh_lock:
            self._gh_calls = 0
        self._gh_count_file = count_file
        wall = self._wall()
        started = time.monotonic()
        result = None
        try:
            result = self._audit_run(why, detail=True)
        finally:
            seconds = time.monotonic() - started
            counted = _count_lines(count_file)
            self._gh_count_file = None
            with self._gh_lock:
                gh = self._gh_calls + counted
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(wall))} 至 "
                  f"{time.strftime('%H:%M:%S')} {why} 耗时 {seconds:.1f}s load={_load_text()} gh={gh}", flush=True)
        return (result[0], gh) if result else None

    def snapshot(self):
        recent = self._auto_recent()
        with self._state_lock:
            snap = self._snapshot_locked()
        if "auto_clean" in snap:
            snap["auto_clean"]["recent"] = recent
        return snap

    def _snapshot_locked(self):
        if self._clean is not None and self._clean["finished_at"] is None:
            state = "cleaning"
        elif self._clean_waiting:
            state = "waiting"  # a clean is queued behind the check that is running (#702)
        else:
            state = "running" if self._checking else self._state
        clean = None
        if self._clean is not None:
            clean = dict(self._clean)
            clean["ids"] = [dict(i) for i in self._clean["ids"]]
            clean["results"] = [dict(r) for r in self._clean["results"]]
        snap = {
            "state": state,
            "checked_at": self._checked_at,
            "items": [dict(item) for item in self._items],
            "unchecked": [dict(entry) for entry in self._unchecked],
            "storage_totals": [dict(entry) for entry in self._totals],
            "error": self._error,
            "audit_seconds": self._audit_seconds,
            "audit_stages": [dict(stage) for stage in self._audit_stages] if self._audit_stages else self._audit_stages,
            "clean": clean,
        }
        if self._check_id:
            snap["check_id"] = self._check_id
            snap["board_keep_only"] = len(self._board_keep_only)
            snap["ready"] = self._ready_summary_locked()
            snap["decide_count"] = sum(1 for item in self._items if item.get("cleanable") == "choose")
            snap["clean_log_path"] = str(self._clean_log_path)
            snap["auto_clean"] = self._auto_clean_block_locked()
        return snap

    def _ready_summary_locked(self):
        """How many items a clean would act on now (可直接清理), how many issues they sit under, and when the
        first of them showed up (epoch seconds). A directory, window or process of one issue counts once; an
        item with no issue number counts alone (#702)."""
        ready = [item for item in self._items if item.get("cleanable") == "auto"]
        issues = {_issue_number(item.get("issue")) or ("item", item["id"]) for item in ready}
        since = [self._seen[item["id"]]["since"] for item in ready if item["id"] in self._seen]
        return {"items": len(ready), "issues": len(issues), "earliest": min(since) if since else None}

    def check(self):
        """Start one audit in the background and return at once; a running audit is not doubled."""
        if self._audit_lock.acquire(blocking=False):
            with self._state_lock:
                self._checking = True
            threading.Thread(target=self._check_in_background, daemon=True).start()
        return self.snapshot()

    def _check_in_background(self):
        try:
            self._timed_check("检查")
        finally:
            with self._state_lock:
                self._checking = False
            self._audit_lock.release()

    def clean(self, ids, token=None):
        """Re-run the audit, then act on each requested item that is still cleanable.

        Waits for any audit that is already running. The clean is recorded for snapshot()
        from the moment it starts until it ends, with its results at the end.
        token is the check the page says it is showing ({check_id, checked_at}), or None
        when the caller did not name one. 待你决定 items still need a previous choose row.
        """
        # A check that holds the lock makes this clean wait; the snapshot says so until the clean starts (#702).
        with self._state_lock:
            self._clean_waiting = self._audit_lock.locked()
        with self._audit_lock:
            with self._state_lock:
                self._clean_token = token if isinstance(token, dict) else None
                self._shown_check_id = self._check_id
                self._shown_checked_at = self._checked_at
                self._shown_for_this_clean = self._list_was_shown
            self._start_clean(ids)
            results = []
            try:
                results = self._clean_locked(ids)
            finally:
                self._finish_clean(results)
            return {"results": results, "log_path": str(self._clean_log_path)}

    def stop_clean(self):
        """Ask the clean that is running to start no further item. The item in progress finishes.

        With no clean running this does nothing, so it never carries over to the next clean.
        """
        with self._state_lock:
            if self._clean is not None and self._clean["finished_at"] is None:
                self._stop_requested.set()
        return self.snapshot()

    def _start_clean(self, ids):
        """Record a clean that is starting. Caller holds _audit_lock. The names come from the last check."""
        with self._state_lock:
            self._clean_waiting = False
            known = {item["id"]: item for item in self._items}
            wanted = []
            for item_id in dict.fromkeys(ids):
                item = known.get(item_id, {})
                wanted.append({
                    "id": item_id,
                    "project": item.get("project", ""),
                    "name": _display_name(item_id, item),
                })
            self._stop_requested.clear()
            self._clean = {"started_at": time.time(), "step": "audit", "ids": wanted, "results": [], "finished_at": None,
                           "current": None, "log_path": str(self._clean_log_path)}

    def _finish_clean(self, results):
        # Items that were just cleaned leave the list here, in the same lock as the results,
        # so the list never shows an item as both cleaned and still cleanable.
        cleaned = {r["id"] for r in results if r["ok"]}
        with self._state_lock:
            names = {i["id"]: i for i in self._clean["ids"]}
            self._clean["results"] = [
                {
                    "id": r["id"],
                    "project": names.get(r["id"], {}).get("project", ""),
                    "name": names.get(r["id"], {}).get("name", r["id"]),
                    "ok": r["ok"],
                    "message": r["message"],
                }
                for r in results
            ]
            self._items = [item for item in self._items if item["id"] not in cleaned]
            self._clean["step"] = "done"
            self._clean["current"] = None
            self._clean["finished_at"] = time.time()
            self._stop_requested.clear()

    def _set_clean_current(self, index, item_id):
        with self._state_lock:
            self._clean["current"] = {"index": index, "id": item_id}

    def _set_clean_step(self, step):
        with self._state_lock:
            self._clean["step"] = step

    def _clean_locked(self, ids, auto=False):
        """The clean itself. Caller holds _audit_lock and has recorded the clean (a press by Owner).

        auto=True is the board's own clean after a background check (#2025): it records no clean for the panel,
        acts only on what the fresh audit still calls 可直接清理 under the same cleanable-since key and of the four
        kinds, and stops at the first act that fails (writing auto-clean.off); the keep guard holding an item is no
        failure.
        """
        with self._state_lock:
            timed_out = self._state == "error" and "超时" in (self._error or "")
            previous = {item["id"]: dict(item) for item in self._items}
            seen_before = dict(self._seen)
            error = self._error
        # A timed-out check kept the last list. Its one-shot timeout is already spent, so a
        # fresh audit here would succeed and delete a directory the failed check never confirmed.
        if timed_out:
            return [_result(i, False, f"上次检查超时，未清理：{error}") for i in ids]
        fresh = self._audit_run("清理")
        if fresh is None:
            with self._state_lock:
                error = self._error
            return [_result(i, False, f"重新检查失败，未清理任何项：{error}") for i in ids]
        items, raw = fresh
        if not auto:
            self._set_clean_step("act")
        trigger = "auto" if auto else "manual"
        results = []
        halted = False
        for index, item_id in enumerate(dict.fromkeys(ids), start=1):
            # The only stop point (#599): checked before each item, never inside one.
            if halted or (not auto and self._stop_requested.is_set()):
                results.append(_result(item_id, False, AUTO_CLEAN_HALTED if halted else "已停止，未处理"))
                continue
            if not auto:
                self._set_clean_current(index, item_id)
            # A worktree added while an earlier item of this same clean was removed
            # (inside dist/, for example) is on this list. Read again before each item.
            self._collect_worktrees()
            item = items.get(item_id)
            if item is None:
                results.append(_result(item_id, False, "重新检查后已不存在，未处理"))
            elif auto and not self._still_auto(item, raw.get(item_id), seen_before.get(item_id)):
                results.append(_result(item_id, False, AUTO_CLEAN_SKIPPED))
            elif item["cleanable"] == "no":
                results.append(_result(item_id, False, f"未处理：{item['reason']}"))
            else:
                why = self._recheck(raw[item_id], previous.get(item_id), item, auto=auto)
                if why:
                    results.append(_result(item_id, False, f"未处理：{why}"))
                    continue
                record = raw[item_id]
                meta = self._clean_log_meta(record, item)
                try:
                    self._append_clean_log(self._clean_log_entry(record, item, meta, "prepare", trigger=trigger))
                except Exception as e:
                    LOG.warning("Failed to write clean prepare log for %s: %s", item_id, e)
                    results.append(_result(item_id, False, "记不下清理记录，未清理"))
                    continue
                ok, message = self._act(record)
                try:
                    self._append_clean_log(self._clean_log_entry(record, item, meta, "result", ok=ok, message=message,
                                                                 trigger=trigger))
                except Exception as e:
                    LOG.warning("Failed to write clean result log for %s: %s", item_id, e)
                results.append(_result(item_id, ok, message))
                # The keep guard in _act holding the item (an entry written since the re-audit) is a refusal, not an
                # act that failed.
                if auto and not ok and not self._act_guarded:
                    self._write_off(item_id, message)
                    halted = True
        return results

    @staticmethod
    def _still_auto(item, record, seen):
        """The auto clean's filter after its re-audit: still 可直接清理, one of the four kinds, same cleanable-since key."""
        if item.get("cleanable") != "auto" or item.get("object") not in AUTO_CLEAN_OBJECTS:
            return False
        return seen is not None and seen.get("key") == _ready_key(record, item)

    def _clean_log_meta(self, record, item):
        """Gather snapshot metadata for record/item before _act alters or deletes them (#715)."""
        obj, name, fields = record["object"], record["name"], record.get("fields") or {}
        meta = {
            "project": fields.get("project") or (item.get("project") if item else "") or "",
            "pane": fields.get("pane") or (item.get("pane") if item else "") or "",
            "cwd": fields.get("cwd") or (item.get("cwd") if item else "") or "",
            "branch": fields.get("branch") or (item.get("branch") if item else "") or None,
            "commit": None,
            "note": None,
            "agent_session": None,
        }
        # What the panel said this press does and how to get it back, word for word (#2023).
        meta["does"] = (item or {}).get("does") or None
        meta["recover"] = (item or {}).get("recover") or None
        meta["pr"] = None
        meta["command"] = None
        if obj == "worker":
            _kind, session = self._worker_session(meta["pane"], fields)
            if session:
                meta["agent_session"] = session
        elif obj == "process":
            meta["command"] = fields.get("command") or None
        elif obj == "worktree":
            path = name
            meta["cwd"] = path
            ok_branch, branch_out = self._call(["git", "-C", path, "branch", "--show-current"])
            branch = branch_out.strip() if ok_branch else ""
            ok_head, head_out = self._call(["git", "-C", path, "rev-parse", "HEAD"])
            commit = head_out.strip() if ok_head and head_out.strip() else (item.get("ahead_head") if item else "")
            if branch:
                meta["branch"] = branch
                if commit:
                    meta["commit"] = commit
            else:
                meta["branch"] = None
                meta["commit"] = commit or None
                meta["note"] = "只能按提交号重建"
            meta["pr"] = self._worktree_source(path, fields.get("issue", "")).get("pr")
        elif obj == "terminal":
            meta["pane"] = name
            if not meta["cwd"] and item and item.get("cwd"):
                meta["cwd"] = item["cwd"]
        return meta

    def _clean_log_entry(self, record, item, meta, step, ok=None, message=None, trigger="manual"):
        from datetime import datetime, timezone
        now_iso = datetime.fromtimestamp(self._wall(), tz=timezone.utc).astimezone().isoformat()
        entry = {
            "time": now_iso,
            "step": step,
            "object": record["object"],
            "name": record["name"],
            "id": item["id"] if item else f"{record['object']}:{record['name']}",
            "trigger": trigger,
        }
        if meta.get("project"):
            entry["project"] = meta["project"]
        if meta.get("pane"):
            entry["pane"] = meta["pane"]
        if meta.get("agent_session"):
            entry["agent_session"] = meta["agent_session"]
        if meta.get("cwd"):
            entry["cwd"] = meta["cwd"]
        if meta.get("branch"):
            entry["branch"] = meta["branch"]
        if meta.get("commit"):
            entry["commit"] = meta["commit"]
        if meta.get("note"):
            entry["note"] = meta["note"]
        for key in ("does", "recover", "pr", "command"):
            if meta.get(key):
                entry[key] = meta[key]
        if step == "result":
            entry["ok"] = bool(ok)
            entry["message"] = str(message or "")
        return entry

    def _append_clean_log(self, entry):
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        self._clean_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._clean_log_path.open("a", encoding="utf-8") as f:
            f.write(line)
            f.flush()

    def _audit_run(self, why, detail=False):
        """Run audit.py once and store what it says. Caller holds _audit_lock.

        why ("检查" or "清理") only says what the run was for, in the slow-audit log line.
        detail=True (the background check) also looks up what each choose item is doing.
        Returns (items, raw), or None when the audit failed.
        """
        with self._state_lock:
            self._audit_stages = []
        # The process cwd list is read at most once per round (#1579): the first clean item that asks reads it.
        self._cwd_users_loaded = False
        self._pr_cache = {}
        self._worktree_paths = []
        self._leftover_roots = []
        self._unreadable_mains = []
        self._agents = None
        self._guard_ctx = None
        error, output = self._audit_output(why)
        if error:
            # A timeout keeps the last finished check: the panel still has a time, and clean refuses it.
            # Any other failure drops the list, so a broken audit is not shown as a result.
            timed_out = "超时" in error
            with self._state_lock:
                self._state = "error"
                self._error = error
                if not timed_out:
                    self._items = []
                    self._unchecked = []
                    self._totals = []
            return None
        items, raw = parse_output(output)
        self._last_audit_output = output
        self._collect_worktrees()
        items, raw = self._rebind_worktrees(items, raw, output)
        self._add_directory_findings(items, raw)
        self._judge_registrations(items)
        self._load_agents()
        unchecked, totals = parse_notes(output)
        started = self._clock()
        self._judge_worktrees(items, raw)
        self._offer_closed_research_windows(items, raw)
        self._add_stage("判断目录", self._clock() - started)
        started = self._clock()
        self._read_terminal_cwds(items, raw)
        self._hold_focused_terminals(items)
        self._add_stage("读终端工作目录", self._clock() - started)
        if detail:
            started = self._clock()
            self._describe_choose(items, raw)
            self._add_stage("说明待决定项", self._clock() - started)
        else:
            self._keep_descriptions(items)
        # The last step before the buttons: the evidence table, then the keep guard. Nothing after
        # this may turn an item back into one with a button.
        self._hold_unknown_evidence(items)
        self._hold_delivered(items, raw)
        self._apply_protection(items, raw, output)
        _set_causes(items.values())
        self._describe_items(items, raw)
        self._stamp_ready(items, raw)
        with self._state_lock:
            self._state = "done"
            self._error = ""
            self._checked_at = time.time()
            self._check_id = uuid.uuid4().hex
            self._items = list(items.values())
            self._unchecked = unchecked
            self._totals = totals
            self._list_was_shown = why == "检查"
        return items, raw

    def _describe_items(self, items, raw):
        """Each item with a button says what pressing it does and how to get it back (#2023); an item without
        one says neither. A directory's two sentences were written while judging it (_decide_worktree)."""
        letters = relay_letters()
        for item_id, item in items.items():
            if item.get("cleanable") not in ("auto", "choose"):
                item.pop("does", None)
                item.pop("recover", None)
                continue
            obj = item.get("object")
            fields = (raw.get(item_id) or {}).get("fields") or {}
            if obj == "worker":
                kind, session = self._worker_session(item.get("pane", ""), fields)
                item["does"] = resources_text.WORKER_DOES
                item["recover"] = resources_text.worker_recover(item.get("cwd", ""), kind, session)
            elif obj == "terminal":
                item["does"] = resources_text.TERMINAL_DOES
                item["recover"] = resources_text.terminal_recover(resources_text.relay_issue(item.get("name"), letters))
            elif obj == "process":
                item["does"] = resources_text.process_does(item["name"])
                item["recover"] = resources_text.process_recover(item.get("cwd", ""), fields.get("command", ""))
            elif obj == "container":
                item["does"] = resources_text.container_does(item["name"])
                item["recover"] = resources_text.CONTAINER_RECOVER
            elif obj == "worktree-registration":
                item["does"] = resources_text.registration_does(item["name"])
                item["recover"] = resources_text.REGISTRATION_RECOVER

    def _worker_session(self, pane, fields):
        """(agent kind, session id) of the agent in pane: herdr's agent list of this check first, then agent get.
        Either is "" when herdr does not say."""
        found = next((agent for agent in self._agents or () if isinstance(agent, dict) and pane
                      and agent.get("pane_id") == pane), None)
        session = fields.get("agent_session") or (found or {}).get("agent_session")
        if not session and pane:
            info, _ = self._agent_get(pane)
            if isinstance(info, dict):
                found = found or info
                session = info.get("agent_session")
        if isinstance(session, dict):
            session = session.get("value")
        kind = (found or {}).get("agent")
        return (kind if isinstance(kind, str) else ""), (session if isinstance(session, str) else "")

    def _hold_unknown_evidence(self, items):
        """An item the board would offer whose evidence is not in KNOWN_EVIDENCE gets no button."""
        for item in items.values():
            if item.get("cleanable") == "no":
                continue
            why = unknown_evidence_reason(item.get("evidence", ""), item.get("object"))
            if why:
                item["cleanable"] = "no"
                item.pop("close", None)
                item["reason"] = why

    def _hold_delivered(self, items, raw):
        """A delivered row whose project has not confirmed its keep list gets no button (B2).

        The list is read from the board keep list's delivered_projects; a missing field counts
        as an empty list. An unreadable board keep list is left to protection_of (rule 1).
        """
        keep = self._keep_context()
        if keep is None:
            return
        delivered_projects = keep.get("delivered_projects") or frozenset()
        for item_id, item in items.items():
            if item.get("cleanable") == "no":
                continue
            record = raw.get(item_id) or {}
            fields = record.get("fields") or {}
            if fields.get("evidence") != "delivered":
                continue
            project = item.get("project") or fields.get("project", "")
            if project not in delivered_projects:
                item["cleanable"] = "no"
                item.pop("close", None)
                item["reason"] = "这个项目还没确认保留清单，不清理"  # copy-ok: #723 附录 D 验收规定的原句

    def _stamp_ready(self, items, raw):
        """Keep, for each 可直接清理 item, when it first showed up; an item that left the list loses its record (#702).

        An item whose key changed (a pane with a new tab, a pid with another command) starts over. The file is
        written only when it can be (seen_path is set), and a failed write is logged, not raised.
        """
        now = self._wall()
        with self._state_lock:
            old = self._seen
        seen = {}
        for item_id, item in items.items():
            if item.get("cleanable") != "auto":
                continue
            key = _ready_key(raw.get(item_id), item)
            previous = old.get(item_id)
            if previous and previous["key"] == key:
                seen[item_id] = previous
            else:
                seen[item_id] = {"key": key, "since": now}
        with self._state_lock:
            self._seen = seen
        if self._seen_path is None:
            return
        try:
            self._seen_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._seen_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"version": 1, "items": seen}, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._seen_path)
        except OSError as e:
            LOG.warning("可直接清理的首次时间写不进 %s：%s", self._seen_path, e)

    def _keep_context(self):
        """The board keep list as it is on disk right now."""
        return load_board_keep(self._keep_path, self._local_keep)

    def _apply_protection(self, items, raw, output):
        """Run protection_of on every item of this audit. A hit takes the button away.

        An item that already had no button keeps its own reason, except that Owner's keep is always
        named. The count of items held by the board keep list alone goes to the log and the snapshot.
        """
        try:
            ctx = guard_context(output, self._keep_context(), self._unreadable_mains)
        except Exception as e:  # noqa: BLE001 — no context: protection_of holds everything
            LOG.warning("保留判断的信息读不出，所有清理暂停：%s", e)
            ctx = {}
        self._guard_ctx = ctx
        board_only = []
        for item_id, item in items.items():
            record = raw.get(item_id) or {"object": item.get("object", ""), "name": item.get("name", ""), "fields": {}}
            if record["object"] == "container" and item.get("cleanable") != "no":
                record["worktree"] = self._container_worktree(record["name"])
            why = protection_of(record, ctx)
            if why and (item.get("cleanable") != "no" or why == KEPT):
                item["cleanable"] = "no"
                item.pop("close", None)
                item["reason"] = why
            # Rows the board made itself (an unregistered or ambiguous directory) carry no audit answer to compare.
            board_made = record.get("ambiguous") or (record.get("fields") or {}).get("evidence") == "unregistered"
            try:
                if not board_made and _board_list_hit(record, ctx) and (record.get("fields") or {}).get("evidence") != OWNER_KEEP:
                    board_only.append(item.get("name", item_id))
            except Exception:  # noqa: BLE001 — the count is only a hint for the lead
                pass
        self._board_keep_only = board_only
        # One line per audit in server.log (this process's stdout), the way server.log_timing writes.
        named = ("：" + "、".join(board_only)) if board_only else ""
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} 只靠看板名单挡住 {len(board_only)} 项{named}", flush=True)

    def _act_ctx(self):
        """The last audit's context with the board keep list read again now, so an entry added during a
        clean holds the next item. {} when there is no audit to go on."""
        try:
            base = self._guard_ctx
            if not isinstance(base, dict) or not base:
                return {}
            ctx = dict(base)
            ctx["board_keep"] = self._keep_context()
            ctx["acting"] = True
            return ctx
        except Exception:  # noqa: BLE001
            return {}

    def _keep_descriptions(self, items):
        """A clean re-audits without describing, so keep what the last check found for the same items.

        on_branch stays too. A detached directory is false; dropping it makes the confirmation
        say the branch is kept when the page is still showing this list.
        """
        with self._state_lock:
            previous = {item["id"]: item for item in self._items}
        for item_id, item in items.items():
            old = previous.get(item_id)
            if item["cleanable"] == "choose" and old:
                item.update({key: old[key] for key in ("title", "branch", "on_branch") if key in old})

    def _add_stage(self, name, seconds):
        """One named slice of the check, kept beside audit_seconds."""
        entry = {"stage": name, "seconds": round(max(0.0, seconds), 3)}
        with self._state_lock:
            if not isinstance(self._audit_stages, list):
                self._audit_stages = []
            self._audit_stages.append(entry)

    def _checkout_mains(self):
        """Main checkouts audit.py can see, plus any repository named in this audit's output.

        The audit directory and its children stay, which is how a board started above
        several checkouts finds them. When the audit directory is itself a main checkout,
        its sibling checkouts are included too: that is orc.base.projects.workspace_repos, and
        the nested-worktree, path-binding and leftover scans all read this list.
        Never walk above the audit directory. A temporary directory must not discover
        the real repository that contains it.
        """
        cwd = Path(self.audit_cwd)
        candidates = []
        if (cwd / ".git").exists():
            candidates.append(cwd)
        if cwd.is_dir():
            try:
                children = list(cwd.iterdir())
            except OSError:
                children = []
            for child in children:
                if child.is_dir() and (child / ".git").exists():
                    candidates.append(child)
        if (cwd / ".git").is_dir():
            try:
                siblings = list(cwd.parent.iterdir())
            except OSError:
                siblings = []
            for item in siblings:
                if item.is_dir() and (item / ".git").is_dir():
                    candidates.append(item)
        for path in self._audit_worktree_paths():
            candidates.append(path)
        mains, seen = [], set()
        for cand in candidates:
            ok, common = self._call(["git", "-C", str(cand), "rev-parse", "--path-format=absolute", "--git-common-dir"])
            if not ok or not common.strip():
                continue
            main = Path(common.strip()).parent
            if not main.is_dir():
                continue
            key = os.path.normpath(str(main))
            if key in seen:
                continue
            seen.add(key)
            mains.append(main)
        return mains

    def _audit_worktree_paths(self):
        """Directory paths named on this audit's worktree rows, when they exist on disk."""
        found = []
        for line in (self._last_audit_output or "").splitlines():
            parsed = parse_line(line)
            if parsed is None or parsed["object"] not in ("worktree", "worktree-registration"):
                continue
            name = parsed["name"]
            if name and os.path.isdir(name):
                found.append(name)
        return found

    def _registered_paths_of(self, main):
        """Registered worktree paths, or None when git could not list them."""
        ok, out = self._call(["git", "-C", str(main), "worktree", "list", "--porcelain", "-z"])
        if not ok:
            ok, out = self._call(["git", "-C", str(main), "worktree", "list", "--porcelain"])
        if not ok:
            return None
        return [path for path in _parse_worktree_list(out) if path and path != "None"]

    def _collect_worktrees(self):
        """Registered paths, and the folders where an unregistered directory is reported.

        A repository whose list cannot be read is remembered. Its directories are not
        treated as having no nested worktree. `<checkout>-wt` and `<checkout>/.claude/worktrees`
        are both scanned once the list is known.
        """
        paths, roots, unreadable = [], [], []
        for main in self._checkout_mains():
            listed = self._registered_paths_of(main)
            if listed is None:
                unreadable.append(os.path.normpath(str(main)))
                continue
            paths.extend(listed)
            for folder in (main.parent / f"{main.name}-wt", main / ".claude" / "worktrees"):
                if folder.is_dir():
                    roots.append((folder, listed))
        # A path listed by two mains (a clone standing where its repository registered a worktree lists itself)
        # is one path, not a line that matches two directories (#2116).
        self._worktree_paths = list(dict.fromkeys(paths))
        self._leftover_roots = roots
        self._unreadable_mains = unreadable

    def _repo_list_failed(self, path):
        """True when path's repository is one whose worktree list could not be read."""
        if not self._unreadable_mains or not path:
            return False
        ok, common = self._call(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"])
        if not ok or not common.strip():
            return True
        main = os.path.normpath(str(Path(common.strip()).parent))
        return main in self._unreadable_mains

    def _offer_closed_research_windows(self, items, raw):
        """A finished research window stays 待你决定, with a close for that pane alone.

        parse_output still reports these rows as 不可清理. The check and the clean
        both pass through here, so the panel and a later clean see the same row.
        """
        for item_id, item in items.items():
            record = raw.get(item_id)
            if not record or record["object"] != "worker" or item.get("cleanable") != "no":
                continue
            fields = record["fields"]
            if fields.get("evidence") not in ("closed-no-pr", "no PR"):
                continue
            if fields.get("status") not in ("idle", "done") or record["group"] == "in_use":
                continue
            issue = fields.get("issue", "")
            item["cleanable"] = "choose"
            item["close"] = "window"
            item["reason"] = f"工单 {issue} 已关闭，窗口仍开着" if issue else "工单已关闭，窗口仍开着"

    def _read_terminal_cwds(self, items, raw):
        """The cwd of every terminal that could get a button, from herdr pane process-info (#688).

        The audit row carries no cwd. The keep guard compares this one; a pane whose cwd cannot be read
        stays with an empty cwd, and the guard holds it. Panes are read in parallel.
        """
        wanted = [item_id for item_id, item in items.items()
                  if item.get("object") == "terminal" and item.get("cleanable") != "no"]
        if not wanted:
            return

        def one(item_id):
            info, _why = self._process_info(raw[item_id]["name"])
            return item_id, _pane_cwd(info or {})

        with ThreadPoolExecutor(max_workers=JUDGE_WORKERS) as pool:
            for item_id, cwd in pool.map(one, wanted):
                raw[item_id]["fields"]["cwd"] = cwd
                items[item_id]["cwd"] = cwd

    def _hold_focused_terminals(self, items):
        """A terminal that has the focus is in use at the check, with the reason the press gives (#2116).

        Focus is herdr's pane list, the one _recheck_terminal reads. A list that cannot be read changes nothing
        here; the press reads it again and refuses then."""
        wanted = [item for item in items.values()
                  if item.get("object") == "terminal" and item.get("cleanable") != "no"]
        if not wanted:
            return
        panes, _why = self._snapshot_list("panes")
        if not isinstance(panes, list):
            return
        focused = {p.get("pane_id") for p in panes if isinstance(p, dict) and p.get("focused") is True}
        for item in wanted:
            if item.get("pane") in focused:
                item["cleanable"] = "no"
                item["group"] = "in_use"
                item.pop("close", None)
                item["reason"] = TERMINAL_FOCUSED

    def _rebind_worktrees(self, items, raw, output):
        """Bind each worktree row to the registered path it actually names.

        audit.py cuts a path at the first `key=`. A directory named
        `<other> project=<project>` is then a prefix of the other directory's row.
        A line that matches more than one registered path is ambiguous: every path
        it matches is listed and not cleaned, and neither row keeps the other's
        fields. A line that matches exactly one path binds that path. A second
        line for a path already bound is ignored. A registered path that no line
        mentions is left to the leftover scan, not invented here.
        """
        paths = [path for path in self._worktree_paths if path and "\n" not in path]
        if not paths:
            return items, raw
        new_items, new_raw = {}, {}
        for item_id, record in raw.items():
            if record["object"] != "worktree":
                new_items[item_id] = items[item_id]
                new_raw[item_id] = record
        bound = {}
        ambiguous = set()
        for line in output.splitlines():
            if "object=worktree " not in line or "object=worktree-registration" in line:
                continue
            parsed = parse_line(line)
            if parsed is None or parsed["object"] != "worktree":
                continue
            rest = line.split("object=worktree ", 1)[1]
            matches = [path for path in paths if _boundary_prefix(rest, path)]
            # `<other> project=<name>` is a prefix of the real other directory's row.
            # Longest-match would hide the shorter directory, or give this one its fields.
            if len(matches) > 1:
                ambiguous.update(matches)
                continue
            if len(matches) == 1:
                path = matches[0]
                if path in bound:
                    continue
                record = parsed
                if len(path) > len(parsed["name"]):
                    record = _record_with_path(line, path, parsed.get("suspect", ""))
                bound[path] = record
                continue
            item_id = f"worktree:{parsed['name']}"
            if item_id in new_raw:
                continue
            new_items[item_id] = _make_item(parsed)
            new_raw[item_id] = parsed
        for path, record in bound.items():
            if path in ambiguous:
                continue
            item_id = f"worktree:{record['name']}"
            if item_id in new_raw:
                continue
            new_items[item_id] = _make_item(record)
            new_raw[item_id] = record
        for path in ambiguous:
            record = {
                "group": "unsure", "object": "worktree", "name": path,
                "fields": {}, "ambiguous": True,
            }
            item_id = f"worktree:{path}"
            new_items[item_id] = _make_item(record)
            new_raw[item_id] = record
        return new_items, new_raw

    def _add_directory_findings(self, items, raw):
        """Directories git no longer lists, and registered paths a one-line audit row cannot carry."""
        known = set()
        for path in self._worktree_paths:
            known.add(os.path.normpath(path))
            try:
                known.add(os.path.normpath(str(Path(path).resolve())))
            except OSError:
                pass
        for wt, _listed in self._leftover_roots:
            try:
                children = list(wt.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                try:
                    resolved = os.path.normpath(str(child.resolve()))
                except OSError:
                    resolved = os.path.normpath(str(child))
                if os.path.normpath(str(child)) in known or resolved in known:
                    continue
                self._add_blocked_dir(items, raw, child, "未登记的目录，只报告，不清理")
        for path in self._worktree_paths:
            if "\n" not in path:
                continue
            cut = path.split("\n", 1)[0]
            for item in items.values():
                if item.get("object") == "worktree-registration" and item.get("name") == cut:
                    item["cleanable"] = "no"
                    item["reason"] = "路径含换行，截断后的登记无法处理"
            self._add_blocked_dir(items, raw, Path(path), "路径含换行，不清理")

    def _add_blocked_dir(self, items, raw, path, reason):
        path_s = str(path)
        item_id = f"worktree:{path_s}"
        if item_id in items:
            return
        record = {
            "group": "unsure",
            "object": "worktree",
            "name": path_s,
            "fields": {"evidence": "unregistered"},
        }
        item = _make_item(record)
        item["cleanable"] = "no"
        item["reason"] = f"{reason}：{path_s}"
        items[item_id] = item
        raw[item_id] = record

    def _load_agents(self):
        """Herdr's agents for this check. A failure leaves the list unknown and does not fail the check."""
        agents, _msg = self._snapshot_list("agents")
        self._agents = agents if isinstance(agents, list) else None

    def _apply_pane(self, item, path):
        agents = self._agents
        if not agents:
            return
        if any(
            isinstance(agent, dict) and (_inside(agent.get("cwd"), path) or _inside(agent.get("foreground_cwd"), path))
            for agent in agents
        ):
            item["cleanable"] = "no"
            item["reason"] = "有 agent 正在使用这个目录，不清理"

    def _nested_worktree(self, path):
        """Another registered worktree inside path, or None. The path string is the one git listed."""
        if not path or not Path(path).exists():
            return None
        try:
            base = Path(path).resolve()
        except OSError:
            return None
        for other in self._worktree_paths:
            if not other or other == "None" or "\n" in str(path) and other == path:
                continue
            try:
                other_path = Path(other).resolve()
            except OSError:
                continue
            if other_path == base:
                continue
            if _inside(str(other_path), str(base)):
                return other
        return None

    def _trusted_refs(self, path, prs=()):
        """The refs whose commits count as merged work: origin's default branch (origin/HEAD) and the
        target branch of each given merged PR (origin/<base>). Never another origin branch: a commit
        pushed to origin/issue-N after the merge is still unmerged work (#2022, plan 1.4)."""
        refs = ["origin/HEAD"]
        for pr in prs:
            base = pr.get("base")
            if isinstance(base, str) and base and f"origin/{base}" not in refs:
                refs.append(f"origin/{base}")
        return refs

    def _inside_any(self, path, commit, refs):
        return any(self._is_ancestor(path, commit, ref) for ref in refs)

    def _clean_merge(self, path, commit):
        """True only when the lead's own reclaim.clean_merge says merging the parents again gives this tree.

        A reclaim.py without clean_merge, or one that cannot say, makes no merge clean."""
        helper = getattr(self._reclaim, "clean_merge", None) if self._reclaim is not None else None
        if helper is None:
            return False
        try:
            return helper(Path(path), commit) is True
        except Exception:  # a broken copy never makes a merge clean
            return False

    def _clean_origin_merge(self, path, issue):
        """(sha, subject, pr, merged ref) when HEAD is only a clean local merge of the PR's target branch (or
        origin's default branch) past a merged PR head. pr is the {oid, number, base} of that head; merged ref
        is the branch the other parent sits in, origin/<base> when it does, else origin's default branch."""
        number = _issue_number(issue)
        if not number:
            return None
        ok, _ = self._call(["git", "-C", path, "merge-base", "--is-ancestor", "HEAD", "origin/HEAD"])
        if ok:
            return None
        prs = self._merged_prs(path, number)
        if not prs:
            return None
        if self._inside_any(path, "HEAD", self._trusted_refs(path, prs)):
            return None
        ok, line = self._call(["git", "-C", path, "rev-list", "--parents", "-n", "1", "HEAD"])
        if not ok:
            return None
        parts = line.split()
        if len(parts) != 3:
            return None
        head, parent_a, parent_b = parts
        for pr in prs:
            pr_head = pr["oid"]
            ok, _ = self._call(["git", "-C", path, "cat-file", "-e", f"{pr_head}^{{commit}}"])
            if not ok:
                continue
            refs = self._trusted_refs(path, [pr])
            # Commits on the target are reachable through the merge's second parent, so `pr..HEAD`
            # counts them too. The only new commit is the merge itself.
            ok, count = self._call(["git", "-C", path, "rev-list", "--count", head, "--not", pr_head, *refs])
            if not ok or count.strip() != "1":
                continue
            first = self._is_ancestor(path, parent_a, pr_head) and self._inside_any(path, parent_b, refs)
            second = self._is_ancestor(path, parent_b, pr_head) and self._inside_any(path, parent_a, refs)
            if not (first or second):
                continue
            if not self._clean_merge(path, head):
                continue
            ok, subject = self._call(["git", "-C", path, "log", "-1", "--format=%s", head])
            if not ok or not subject.strip():
                continue
            other = parent_b if first else parent_a
            base = f"origin/{pr['base']}" if pr.get("base") else ""
            ref = base if base and self._is_ancestor(path, other, base) else self._origin_default_ref(path) or base
            return head, subject.strip(), pr, ref
        return None

    def _is_ancestor(self, path, commit, tip):
        ok, _ = self._call(["git", "-C", path, "merge-base", "--is-ancestor", commit, tip])
        return ok

    def _tree_deletable(self, path):
        """False when the directory cannot be removed whole. A missing path is left to the later check."""
        return self._tree_block(path) == ""

    def _tree_block(self, path):
        """"" when the directory can be removed whole, else why not.

        A read-only directory, an unreadable directory, an immutable or append-only file
        (chflags uchg / uappnd) or a parent that is not writable all refuse the clean
        before git runs. A symlink is judged by its own flags: the directory it points
        at is not what would be deleted. Another .git inside the tree is a worktree or
        repository the registration list may not have shown.
        """
        root = Path(path)
        try:
            if not root.exists():
                return ""
        except OSError:
            return "目录里有无法删除的内容，不清理"
        parent = root.parent
        try:
            if not os.access(parent, os.W_OK | os.X_OK):
                return "目录里有无法删除的内容，不清理"
        except OSError:
            return "目录里有无法删除的内容，不清理"
        if self._flagged_immutable(root):
            return "目录里有无法删除的内容，不清理"
        undeletable = "目录里有无法删除的内容，不清理"
        try:
            root_key = os.path.normpath(str(root))
            for top, dirs, files in os.walk(root, followlinks=False):
                top_key = os.path.normpath(top)
                if top_key != root_key and (".git" in dirs or ".git" in files):
                    return f"里面还有工作目录 {top}，不清理"
                if not os.access(top, os.R_OK | os.W_OK | os.X_OK):
                    return undeletable
                for name in dirs:
                    child = Path(top) / name
                    if child.is_symlink():
                        if self._flagged_immutable(child):
                            return undeletable
                        continue
                    if not os.access(child, os.R_OK | os.W_OK | os.X_OK) or self._flagged_immutable(child):
                        return undeletable
                for name in files:
                    if self._flagged_immutable(Path(top) / name):
                        return undeletable
        except OSError:
            return undeletable
        return ""

    def _flagged_immutable(self, path):
        """True when the path carries an immutable flag, or when its flags cannot be read."""
        if not _IMMUTABLE_FLAGS:
            return False
        try:
            flags = getattr(os.lstat(path), "st_flags", 0)
        except OSError:
            return True
        return bool(flags & _IMMUTABLE_FLAGS)

    def _still_registered(self, path, main):
        """False when git's list does not contain path. None when the list could not be read."""
        listed = self._registered_paths_of(main)
        if listed is None:
            return None
        try:
            target = Path(path).resolve()
        except OSError:
            target = Path(path)
        for entry in listed:
            try:
                if Path(entry).resolve() == target:
                    return True
            except OSError:
                if os.path.normpath(entry) == os.path.normpath(str(path)):
                    return True
        return False

    def _process_inside(self, path):
        """True when lsof shows a process cwd inside path. Unknown lsof does not refuse the clean."""
        users = self._cwd_users_now()
        if not users:
            return False
        return any(_inside(user, path) for user in users)

    def _cwd_users_now(self):
        if self._cwd_users_loaded:
            return self._cwd_users
        self._cwd_users_loaded = True
        local = _local_cwds()
        if local is not None:
            self._cwd_users = local
            return local
        self._cwd_users = []
        try:
            proc = self._run(["lsof", "-n", "-P", "-d", "cwd", "-F", "n"], cwd=None, timeout=COMMAND_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            self._cwd_users = None
            return None
        if proc.returncode not in (0, 1):
            self._cwd_users = None
            return None
        found = []
        for line in (proc.stdout or "").splitlines():
            if line.startswith("n") and len(line) > 1:
                found.append(line[1:])
        self._cwd_users = found
        return found

    def _judge_worktrees(self, items, raw):
        """List the ignored files of each directory audit.py might clean, and decide from the names.

        Directories are judged together. GitHub is read once per repository, not once per directory.
        """
        pairs = [
            (items[item_id], record)
            for item_id, record in raw.items()
            if record["object"] == "worktree" and (not _hold_reason(record) or _no_issue_unmerged(record))
        ]
        self._round_deadline = self._clock() + BACKGROUND_ROUND_SECONDS if self._background else None
        if self._background:
            # A directory that is gone or no longer judged drops its conclusion (#1579).
            live = {record["name"] for _item, record in pairs}
            self._judged = {path: entry for path, entry in self._judged.items() if path in live}
        if len(pairs) <= 1:
            for item, record in pairs:
                self._judge_one(item, record)
            return
        workers = min(BACKGROUND_JUDGE_WORKERS if self._background else JUDGE_WORKERS, len(pairs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda pair: self._judge_one(pair[0], pair[1]), pairs))

    def _judge_one(self, item, record):
        if self._round_deadline is not None and self._clock() >= self._round_deadline:
            item["cleanable"] = "no"
            item["reason"] = ROUND_UNCHECKED
            return
        if self._background:
            self._decide_cached(item, record)
        else:
            # A check by hand or a clean judges again, and what it found is what the next background round
            # shows until the directory changes (#2497).
            audit_part, before = self._audit_part(item, record), dict(item)
            self._decide_worktree(item, record)
            self._store_judgement(record["name"], audit_part, before, item)
        if record["object"] == "worktree" and item["cleanable"] != "no":
            if self._repo_list_failed(record["name"]):
                item["cleanable"] = "no"
                item["reason"] = "读不出这个仓库登记的目录，不清理"
                return
            block = self._tree_block(record["name"])
            if block:
                item["cleanable"] = "no"
                item["reason"] = block
                return
            self._apply_pane(item, record["name"])

    def _decide_cached(self, item, record):
        """_decide_worktree for a background round. A directory whose git state did not change keeps its
        last conclusion (#1579).

        The state is HEAD, the branch file it names, packed-refs and the index, read from disk. The item
        part of the key is the evidence, issue and 可直接清理 state audit.py gave. A hit replays what the
        last judging changed on the item. A hit left 不可清理 or 待你决定 runs no git. A hit left 可直接清理
        runs one git status first, since files git does not track are not in that state (#2497): any change
        in what it lists, a file outside the rebuild caches, untracked or ignored, or a tracked change judges
        the directory again.
        """
        path = record["name"]
        audit_part = self._audit_part(item, record)
        hit = self._judged.get(path)
        before = dict(item)
        if hit is not None and hit[0] == (_git_state(path), audit_part):
            _replay_judgement(item, hit[1], hit[2])
            if item.get("cleanable") != "auto" or self._still_rebuildable(path, item):
                return
            item.clear()
            item.update(before)
            self._judged.pop(path, None)
        self._decide_worktree(item, record)
        self._store_judgement(path, audit_part, before, item)

    def _audit_part(self, item, record):
        fields = record["fields"]
        return (fields.get("evidence", ""), fields.get("issue", ""), item.get("cleanable"))

    def _still_rebuildable(self, path, item):
        """True when git status lists the same ignored files a 可直接清理 conclusion was drawn from, all of them
        rebuildable, and nothing untracked or changed (#2497)."""
        ignored, outside, untracked, dirty = self._ignored_check(path)
        return ignored is not None and ignored == (item.get("ignored") or []) and not (outside or untracked or dirty)

    def _store_judgement(self, path, audit_part, before, item):
        """Keep what judging changed on an item for the next background round, under the git state read now."""
        # Stored after judging: a git status run here may have refreshed the index, and the next round reads that.
        state = _git_state(path)
        if state is None:
            self._judged.pop(path, None)
            return
        changed = {key: value for key, value in item.items() if key not in before or before[key] != value}
        removed = [key for key in before if key not in item]
        self._judged[path] = ((state, audit_part), changed, removed)

    def _decide_worktree(self, item, record):
        """The board's rules for one directory; a directory left 可直接清理 also gets its does and recover here,
        so a background round that replays this conclusion replays the sentences too (#2023)."""
        self._worktree_rules(item, record)
        shown = item.pop(SHOWN_FILES, None)
        if item.get("cleanable") == "auto":
            path = record["name"]
            source = self._worktree_source(path, record["fields"].get("issue", ""))
            item["does"] = resources_text.worktree_does(path, item.get("ignored") or [])
            item["recover"] = resources_text.worktree_recover(path, **source)
        elif item.get("cleanable") == "choose":
            self._choose_text(item, record, shown)

    def _choose_text(self, item, record, shown):
        """does and recover of a 待你决定 directory (#2099): what a press loses and whether it comes back.

        shown: the files outside the rebuild caches the rules listed in the reason, or None when they did not
        look; the same names, in git's order, go into does. Commits are lost only when no origin ref has them
        and they are not on a branch (git worktree remove keeps the branch); a merged PR or an origin branch
        that holds HEAD brings them all back.
        """
        path = record["name"]
        if shown is None:
            ignored, outside, untracked, _dirty = self._ignored_check(path)
            shown = (outside + untracked) if ignored is not None else []
        files = [name for name in shown if name]
        rest = [entry for entry in item.get("ignored") or [] if entry not in files]
        source = self._worktree_source(path, record["fields"].get("issue", ""))
        ok, out = self._call(["git", "-C", path, "rev-list", "--count", "HEAD", "--not", "--remotes"])
        unpushed = int(out.strip()) if ok and out.strip().isdigit() else None
        if source:
            unpushed = 0
        ok, out = self._call(["git", "-C", path, "branch", "--show-current"])
        branch = out.strip() if ok else ""
        ok, out = self._call(["git", "-C", path, "rev-parse", "HEAD"])
        head = out.strip() if ok else ""
        listed = len(files) if len(files) <= LISTED_ALL else IGNORED_SHOWN
        item["does"] = resources_text.choose_does(path, unpushed, files, listed, rest)
        item["recover"] = resources_text.choose_recover(path, branch, unpushed, head, files, source)

    def _worktree_source(self, path, issue):
        """Where a removed directory's commits are found again, as resources_text.worktree_recover's arguments.

        HEAD already inside origin's default branch: that branch (the same first check _unmerged_reason makes,
        so no PR is read for it). Otherwise the merged PR whose head has HEAD in it (or that head plus one clean
        local merge); with no such PR, the PR's target branch that already holds HEAD; {} when none."""
        ok, _ = self._call(["git", "-C", path, "merge-base", "--is-ancestor", "HEAD", "origin/HEAD"])
        if ok:
            ok, head = self._call(["git", "-C", path, "rev-parse", "HEAD"])
            return {"head": head.strip(), "inside_ref": "origin/HEAD"} if ok and head.strip() else {}
        number = _issue_number(issue)
        prs = (self._merged_prs(path, number) or []) if number else []
        extra = self._clean_origin_merge(path, issue) if prs else None
        if extra:
            pr = extra[2]
            if pr.get("number"):
                return {"pr": pr["number"], "head": pr["oid"], "merge_ref": extra[3]}
        for pr in prs:
            if not pr.get("number"):
                continue
            ok, _ = self._call(["git", "-C", path, "cat-file", "-e", f"{pr['oid']}^{{commit}}"])
            if ok and self._is_ancestor(path, "HEAD", pr["oid"]):
                return {"pr": pr["number"], "head": pr["oid"]}
        ok, head = self._call(["git", "-C", path, "rev-parse", "HEAD"])
        head = head.strip() if ok else ""
        if not head:
            return {}
        for ref in dict.fromkeys(f"origin/{pr['base']}" for pr in prs if pr.get("base")):
            if self._is_ancestor(path, head, ref):
                return {"head": head, "inside_ref": ref}
        return {}

    def _worktree_rules(self, item, record):
        evidence = record["fields"].get("evidence", "")
        issue = record["fields"].get("issue", "")
        path = record["name"]
        if self._main_checkout(path):
            item["cleanable"] = "no"
            item["reason"] = MAIN_CHECKOUT
            return
        # A submodule checkout is not a directory git worktree remove can drop on its own.
        if (Path(path) / ".gitmodules").is_file():
            item["cleanable"] = "no"
            item["reason"] = "带子模块，不清理"
            return
        nested = self._nested_worktree(path)
        if nested:
            item["cleanable"] = "no"
            item["reason"] = f"里面还有工作目录 {nested}，不清理"
            return
        # No issue number: commits beyond origin's default branch are Owner's decision (#554).
        # A directory that is merely at that branch keeps the rules from #547.
        if not _issue_number(issue) and self._no_ticket_case(item, evidence):
            if self._apply_no_ticket(item, record):
                return
        # The board's own merged rule, including rows audit.py already called reclaimable:
        # HEAD must be inside origin's default branch or the merged PR's target branch, be the merged
        # PR head or an ancestor of it, or be that head plus one local merge of those branches that
        # merges again to the same tree (the lead's reclaim.clean_merge, #2022). Anything else past
        # that head stays uncleanable. ignored-files starts as "no" and still has to be judged (#547).
        extra_note = ""
        if item["cleanable"] != "no" or evidence == "ignored-files":
            extra = self._clean_origin_merge(path, issue)
            if extra:
                extra_note = f"工单 #{_issue_number(issue)} 已合入；多出的一次本地合入没有改动"
            else:
                unmerged = self._unmerged_reason(path, issue)
                # Not knowing whether HEAD is the merged PR head is not a reason to trust audit.py.
                if unmerged:
                    item["cleanable"] = "no"
                    item["reason"] = unmerged
                    return
            if extra_note and item["cleanable"] == "auto":
                item["reason"] = extra_note
        if item["cleanable"] != "auto" and evidence != "ignored-files":
            if item["cleanable"] == "choose":
                self._choose_status(item, path)
            self._remember_head(item, record)
            return
        ignored, outside, untracked, dirty = self._ignored_check(path)
        if ignored is None:
            item["cleanable"] = "no"
            item["reason"] = "无法确认目录中有无被忽略的文件，不清理"
            return
        item["ignored"] = ignored
        if dirty:
            item["cleanable"] = "no"
            item["reason"] = "有未提交的改动，不清理"
            return
        shown = outside + untracked
        item[SHOWN_FILES] = shown
        if shown:
            item["cleanable"] = "choose"
            item["cause"] = "files"
            item["reason"] = f"目录中有缓存以外的文件：{_listed(shown)}，清理后无法恢复"
            self._remember_head(item, record)
            return
        if evidence != "ignored-files":
            declared = self._declared_ignored(path, ignored)
            if declared:
                named = DECLARED_SENTENCE + "、".join(declared)
                item["reason"] = "；".join(part for part in (item.get("reason"), named) if part)
            self._remember_head(item, record)
            return
        if issue and ignored:
            item["cleanable"] = "auto"
            reason = _rebuildable_reason(ignored, self._declared_ignored(path, ignored))
            item["reason"] = "；".join(part for part in (extra_note, reason) if part)
            return
        item["cleanable"] = "choose"
        item["reason"] = (
            "审计没有给出已关闭且已合入的工单" if not issue
            else "审计报告有被忽略的文件，这次没有列出"
        )
        self._remember_head(item, record)

    def _no_ticket_case(self, item, evidence):
        return evidence in ("no-issue", "unmerged", "commits-after-merge", "ignored-files") or item["cleanable"] == "choose"

    def _apply_no_ticket(self, item, record):
        """Decide a worktree that has no issue number. True when nothing else should look at it.

        Clean, and HEAD is ahead of origin's default branch: 待你决定, naming those commits.
        Uncommitted changes, or a git failure: 不可清理. Zero commits ahead: the older rules.
        """
        path = record["name"]
        evidence = record["fields"].get("evidence", "")
        ignored, outside, untracked, dirty = self._ignored_check(path)
        if ignored is None:
            item["cleanable"] = "no"
            item["reason"] = "无法确认目录中有无被忽略的文件，不清理"
            return True
        item["ignored"] = ignored
        if dirty or (untracked and evidence in ("no-issue", "unmerged", "commits-after-merge")):
            item["cleanable"] = "no"
            item["reason"] = "有未提交的改动，不清理"
            return True
        found = self._commits_beyond_default(path)
        if found is None:
            item["cleanable"] = "no"
            item["reason"] = "无法确认有无未合入的提交，不清理"
            return True
        head, ref, count, titles = found
        item["ahead_head"] = head
        if count <= 0:
            return False
        item["cleanable"] = "choose"
        item["commits"] = titles
        item["reason"] = _no_ticket_reason(ref, count, titles)
        shown = [name for name in outside + untracked if name]
        item[SHOWN_FILES] = shown
        if shown:
            item["reason"] += f"。目录中有缓存以外的文件：{_listed(shown)}，清理后无法恢复"
        return True

    def _choose_status(self, item, path):
        """A 待你决定 directory: unreadable or dirty becomes 不可清理; ignored names are kept for 将丢失."""
        ignored, outside, untracked, dirty = self._ignored_check(path)
        if ignored is None:
            item["cleanable"] = "no"
            item["reason"] = "无法读取目录状态，不清理"
            return
        item["ignored"] = ignored
        item[SHOWN_FILES] = outside + untracked
        if dirty or untracked:
            item["cleanable"] = "no"
            item["reason"] = "有未提交的改动，不清理"

    def _remember_head(self, item, record):
        """Remember HEAD so a commit that lands after the check refuses the clean."""
        if item.get("ahead_head"):
            return
        if item.get("cleanable") == "no":
            return
        ok, head = self._call(["git", "-C", record["name"], "rev-parse", "HEAD"])
        if ok and head.strip():
            item["ahead_head"] = head.strip()

    def _origin_default_ref(self, path):
        """origin's default branch (origin/HEAD), or origin/main when that is all the clone has."""
        ok, name = self._call(["git", "-C", path, "rev-parse", "--abbrev-ref", "origin/HEAD"])
        if ok:
            name = name.strip()
            if name and name != "HEAD" and not name.endswith("/HEAD"):
                verified, _ = self._call(["git", "-C", path, "rev-parse", "--verify", "--quiet", name])
                if verified:
                    return name
        ok, _ = self._call(["git", "-C", path, "rev-parse", "--verify", "--quiet", "origin/main"])
        if ok:
            return "origin/main"
        return None

    def _commits_beyond_default(self, path):
        """(head, ref, count, newest titles) of commits origin's default branch does not have.

        None when git cannot say. count is 0 when HEAD is contained in that branch.
        """
        ref = self._origin_default_ref(path)
        if not ref:
            return None
        ok, head = self._call(["git", "-C", path, "rev-parse", "HEAD"])
        if not ok or not head.strip():
            return None
        ok, count_out = self._call(["git", "-C", path, "rev-list", "--count", f"{ref}..HEAD"])
        if not ok or not count_out.strip().isdigit():
            return None
        count = int(count_out.strip())
        titles = []
        if count:
            ok, log = self._call(["git", "-C", path, "log", "--format=%s", f"{ref}..HEAD"])
            if not ok:
                return None
            titles = [line.strip() for line in log.splitlines() if line.strip()]
        return head.strip(), ref, count, titles

    def _describe_choose(self, items, raw):
        """Say what a choose worker is doing: its terminal title, its directory and its branch."""
        for item_id, item in items.items():
            if item["cleanable"] != "choose":
                continue
            fields = raw[item_id]["fields"]
            agent, _ = self._agent_get(fields.get("pane", ""))
            title = ((agent or {}).get("terminal_title_stripped") or "").strip()[:TITLE_MAX]
            if title:
                item["title"] = title
            cwd = fields.get("cwd", "")
            if cwd and Path(cwd).is_dir():
                ok, out = self._call(["git", "-C", cwd, "branch", "--show-current"])
                if ok:
                    item["branch"] = out.strip() or "分离 HEAD"
            if item["object"] == "worktree" and item.get("name") and Path(item["name"]).is_dir():
                ok, out = self._call(["git", "-C", item["name"], "branch", "--show-current"])
                if ok:
                    item["on_branch"] = bool(out.strip())
                    if not item.get("branch"):
                        item["branch"] = out.strip() or "分离 HEAD"

    def _audit_output(self, why):
        if not self.audit.is_file():
            return f"未找到 audit.py：{self.audit}", ""
        try:
            proc = self._run_audit(why)
        except subprocess.TimeoutExpired:
            with self._state_lock:
                seconds = self._audit_seconds
            used = int(seconds) if isinstance(seconds, (int, float)) else AUDIT_TIMEOUT
            return f"audit.py 超时，用了 {used} 秒，上限 {AUDIT_TIMEOUT} 秒", ""
        except OSError as e:
            return infer.redact(f"audit.py 无法运行：{e}")[:200], ""
        if proc.returncode != 0:
            return infer.redact(first_line(proc.stderr) or f"audit.py 退出码 {proc.returncode}")[:200], ""
        return "", proc.stdout

    def _audit_env(self):
        """audit.py's environment: tools/gh-count first on PATH, so its gh calls are counted (#702).
        The board's own environment is not touched; only this child gets it."""
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join(p for p in (str(GH_COUNT_DIR), env.get("PATH", "")) if p)
        if self._gh_count_file:
            env["AB_GH_COUNT_FILE"] = self._gh_count_file
        return env

    def _run_audit(self, why):
        """One audit.py run, timed. Its duration is kept for snapshot() and logged when it is slow."""
        started = self._clock()
        _AUDIT_RUN.env = self._audit_env()
        try:
            return self._run([sys.executable, str(self.audit)], cwd=self.audit_cwd, timeout=AUDIT_TIMEOUT)
        finally:
            _AUDIT_RUN.env = None
            seconds = self._clock() - started
            with self._state_lock:
                self._audit_seconds = round(seconds, 1)
            self._add_stage("audit.py", seconds)
            if seconds > SLOW_AUDIT_SECONDS:
                LOG.warning("audit.py 用了 %d 秒，用于%s", seconds, why)

    def _recheck(self, record, previous=None, item=None, auto=False):
        """Just before acting: is the item still what audit.py said? Returns "" to go ahead, else why not.
        auto: the board's own clean, which also leaves a worker window Owner has focused (#2025)."""
        obj = record["object"]
        if obj == "worker":
            # A finished research window, a request that names a check, or an HTTP request
            # that names none, must be a row this process showed. Other choose workers keep
            # the older clean(ids) path, which does not ask for a previous row.
            if item and item.get("cleanable") == "choose" and (
                _ids_only_http() or self._clean_token is not None or item.get("close") == "window"
            ):
                why = self._unconfirmed_choose(item, previous)
                if why:
                    return why
            return self._recheck_worker(record, auto=auto)
        if obj == "worktree":
            return self._recheck_worktree(record, previous, item)
        if obj == "process":
            return self._recheck_process(record)
        if obj == "container":
            return self._recheck_container(record)
        if obj == "terminal":
            return self._recheck_terminal(record, previous, item)
        if obj == "worktree-registration":
            return self._registration_main(record["name"], self._checkout_mains())[1]
        return "这一类面板不提供清理"

    def _recheck_worker(self, record, auto=False):
        fields = record["fields"]
        agent, msg = self._agent_get(fields.get("pane", ""))
        if agent is None:
            return "这个工人已不存在" if msg == AGENT_GONE else f"核对失败：{msg}"
        if agent.get("name") != record["name"]:
            return "名字不一致，已不是原来的工人"
        if agent.get("tab_id") != fields.get("tab"):
            return "标签页不一致，已不是原来的工人"
        status = agent.get("agent_status")
        if status not in ("idle", "done"):
            return f"当前状态为 {status}，不清理"
        if auto:
            return self._worker_focus(agent, fields.get("pane", ""))
        return ""

    def _worker_focus(self, agent, pane):
        """"" unless the worker's pane is the focused one now; herdr's pane list answers when the agent record
        does not say. Anything unreadable counts as focused."""
        focused = agent.get("focused")
        if not isinstance(focused, bool):
            panes, why = self._snapshot_list("panes")
            if not isinstance(panes, list):
                return f"核对失败：{why or '无法读取窗格列表'}"
            found = next((p for p in panes if isinstance(p, dict) and p.get("pane_id") == pane), None)
            if found is None:
                return "核对失败：窗格列表里找不到这个工人的窗格"
            focused = found.get("focused") is True
        return "这个窗口是当前焦点，不清理" if focused else ""

    def _unconfirmed_choose(self, item, previous):
        """Why a 待你决定 directory must not be removed, or "" when Owner was shown this row.

        A fresh board has no record of the row. A row that was 不可清理 at the last check
        was never offered for confirmation. A token that names a different check is the
        page showing a list this process does not have.
        """
        if not item or item.get("cleanable") != "choose":
            return ""
        # An HTTP request that names no check is not a confirmation, even after another page checked.
        if _ids_only_http():
            return "先重新检查"
        # Closing a pane needs the check the page is showing. Ids alone are not that check.
        if item.get("close") == "window" and self._clean_token is None:
            return "先重新检查"
        # The list a tokenless clean just stored was not shown. The next tokenless clean is not a confirmation.
        if self._clean_token is None and not self._shown_for_this_clean:
            return "先重新检查"
        if not previous or previous.get("cleanable") != "choose":
            return "先重新检查"
        if self._clean_token is not None and not self._token_matches(self._clean_token):
            return "先重新检查"
        return ""

    def _token_matches(self, token):
        """True when the page's check id or check time is the one captured before this clean."""
        check_id = token.get("check_id")
        if isinstance(check_id, str) and check_id and check_id == self._shown_check_id:
            return True
        checked_at = token.get("checked_at")
        shown = self._shown_checked_at
        if checked_at is None or shown is None:
            return False
        try:
            return abs(float(checked_at) - float(shown)) < 1
        except (TypeError, ValueError):
            return False

    def _recheck_worktree(self, record, previous=None, item=None):
        path = record["name"]
        if session_temp(path):
            return "位于某个会话的临时目录中，这个会话可能仍需使用，不清理"
        if not Path(path).is_dir():
            return "这个目录已不存在"
        if self._repo_list_failed(path):
            return "读不出这个仓库登记的目录，不清理"
        listed = self._registered_worktree(path)
        if listed:
            return listed
        nested = self._nested_worktree(path)
        if nested:
            return f"里面还有工作目录 {nested}，不清理"
        if (Path(path) / ".gitmodules").is_file():
            return "带子模块，不清理"
        ok, out = self._call(["git", "-C", path, "status", "--porcelain"])
        if not ok:
            return f"核对失败：{out}"
        if out.strip():
            return "目录中有改动，不清理"
        ignored, outside, _, _ = self._ignored_check(path)
        if ignored is None:
            return "无法确认目录中有无被忽略的文件，不清理"
        # A file outside the cache list that the last check did not show is never deleted.
        seen = set((previous or {}).get("ignored") or [])
        unseen = [name for name in outside if name not in seen]
        if unseen:
            return f"目录中有检查时没有列出的被忽略文件：{_listed(unseen)}，不清理"
        # 待你决定 and ignored-files both reach here still cleanable. A commit that landed
        # after the check, or one audit.py never looked for, refuses the delete.
        # A merge the lead's clean_merge cannot reproduce was never shown as 可直接清理; the no-ticket
        # 待你决定 rows keep their ahead_head.
        previous_choose = (previous or {}).get("cleanable") == "choose"
        issue = record["fields"].get("issue", "")
        seen_head = (previous or {}).get("ahead_head")
        if seen_head:
            ok, head = self._call(["git", "-C", path, "rev-parse", "HEAD"])
            if not ok or head.strip() != seen_head:
                return "检查之后有新的提交，不清理"
        skip_unmerged = not _issue_number(issue) and previous_choose and seen_head
        # 可直接清理 is checked again here. A row audit.py called merged still has to be
        # the PR head, inside origin/HEAD or the PR's target branch, or one clean merge past the PR head,
        # at the moment of the delete.
        previous_auto = (previous or {}).get("cleanable") == "auto"
        if not skip_unmerged and (
            record["fields"].get("evidence") == "ignored-files" or previous_choose or previous_auto
        ):
            unmerged = self._unmerged_reason(path, issue)
            if unmerged:
                return unmerged
        # A concrete change is named above. 「先重新检查」 only covers a row Owner was not shown.
        why = self._unconfirmed_choose(item, previous)
        if why:
            return why
        agents, msg = self._snapshot_list("agents")
        if agents is None:
            return f"核对失败：{msg}"
        if any(
            isinstance(a, dict) and (_inside(a.get("cwd"), path) or _inside(a.get("foreground_cwd"), path))
            for a in agents
        ):
            return "有 agent 正在使用这个目录，不清理"
        if self._process_inside(path):
            return "有进程的当前目录在这个目录中，不清理"
        return ""

    def _main_checkout(self, path):
        """True when path is itself the main checkout of its repository, compared by realpath (#2116): a clone
        standing where another repository registered a worktree, reached through a symbolic link or not."""
        ok, common = self._call(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"])
        if not ok or not common.strip():
            return False
        try:
            return Path(common.strip()).parent.resolve() == Path(path).resolve()
        except OSError:
            return False

    def _registered_worktree(self, path):
        """"" when git lists path as a linked worktree of its repository, else why the board refuses it."""
        ok, common = self._call(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"])
        if not ok:
            return f"核对失败，查不出这个目录属于哪个仓库：{common}"
        main = Path(common.strip()).parent
        if main.resolve() == Path(path).resolve():
            return MAIN_CHECKOUT
        ok, out = self._call(["git", "-C", str(main), "worktree", "list", "--porcelain"])
        if not ok:
            return f"核对失败，读不出 git 登记的目录：{out}"
        listed = [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]
        target = Path(path).resolve()
        # The first entry is the main checkout, which is never removed.
        if not any(Path(entry).resolve() == target for entry in listed[1:]):
            return "这个目录不在 git worktree list 里，不是登记过的工作目录"
        return ""

    def _recheck_process(self, record):
        command = record["fields"].get("command")
        if not command:
            return "没有命令行信息，不清理"
        ok, now = self._call(["ps", "-o", "command=", "-p", record["name"]])
        if not ok:
            return "进程已不存在或无法查询，不清理"
        if command_label(now) != command_label(command):
            return "命令行已变化，不清理"
        return ""

    def _recheck_terminal(self, record, previous=None, item=None):
        """Just before closing a terminal (#688): the pane is still an idle shell nobody is looking at.

        A 窗口仍开着 row must be one the page showed. The re-audit already held a pane idle under five
        minutes; it is read again here. Then process-info must still show only a shell in front, and pane
        list must still have this pane, in the same tab, with no agent and no focus. The cwd read now goes
        into the record, so protection_of in _act compares it, not the one from the check.
        """
        fields = record["fields"]
        fields["cwd"] = ""
        why = self._unconfirmed_choose(item, previous)
        if why:
            return why
        idle = _idle_seconds(fields)
        if idle is None or idle < TERMINAL_IDLE_SECONDS:
            return TERMINAL_RECENT
        pane = record["name"]
        info, why = self._process_info(pane)
        if info is None:
            return f"{TERMINAL_UNREADABLE}：{why}" if why else TERMINAL_UNREADABLE
        front = _non_shell_foreground(info)
        if front:
            return f"前台正在运行 {front[0]}，不清理"
        why = self._background_child(info)
        if why:
            return why
        panes, why = self._snapshot_list("panes")
        if not isinstance(panes, list):
            return f"核对失败：{why or '无法读取窗格列表'}"
        found = next((p for p in panes if isinstance(p, dict) and p.get("pane_id") == pane), None)
        if found is None:
            return "这个窗格已不存在"
        if "agent" in found:
            return "这个窗格里已有 agent，不清理"
        if fields.get("tab") and found.get("tab_id") != fields.get("tab"):
            return "标签页不一致，已不是原来的窗格"
        if found.get("focused") is True:
            return TERMINAL_FOCUSED
        fields["cwd"] = _pane_cwd(info)
        return ""

    def _background_child(self, info):
        """Why the shell of a pane has a child outside the foreground list (#2021), or "".

        Read the whole process table once more right before the close. It is the same reading as the audit's
        background_child_count (reclaim.py): children of the shell that the foreground list does not name. A
        table that cannot be read, or a pane with no shell pid, is not proof of an idle shell.
        """
        shell_pid = info.get("shell_pid")
        if isinstance(shell_pid, bool) or not isinstance(shell_pid, int):
            return TERMINAL_TABLE_UNREADABLE
        ok, text = self._call(["ps", "-ax", "-o", "pid=,ppid="])
        if not ok:
            return f"{TERMINAL_TABLE_UNREADABLE}：{text}" if text else TERMINAL_TABLE_UNREADABLE
        foreground = set()
        for proc in info.get("foreground_processes") or []:
            if isinstance(proc, dict) and isinstance(proc.get("pid"), int) and not isinstance(proc.get("pid"), bool):
                foreground.add(proc["pid"])
        for line in text.splitlines():
            words = line.split()
            if len(words) != 2 or not all(w.isdigit() for w in words):
                continue
            pid, ppid = int(words[0]), int(words[1])
            if ppid == shell_pid and pid not in foreground:
                return TERMINAL_BACKGROUND
        return ""

    def _process_info(self, pane):
        """(process_info, "") of a pane from terminal.processes, or (None, why)."""
        try:
            info = terminal.processes(pane)
        except terminal.TerminalError as e:
            return None, infer.redact(str(e))[:200]
        return process_info_dict(info), ""

    def _container_labels(self, name):
        """(labels, "") of a container, read now with docker container inspect, or (None, why)."""
        ok, out = self._call(["docker", "container", "inspect", "--format", "{{json .Config.Labels}}", name])
        if not ok:
            return None, f"核对失败，容器可能已不存在：{out}"
        try:
            labels = json.loads(out)
        except ValueError:
            labels = None
        if not isinstance(labels, dict):
            return None, "容器的标签读不出来，不停也不删"
        return labels, ""

    def _container_worktree(self, name):
        """The container's ng.worktree label, or "" when it has none or it cannot be read."""
        labels, _why = self._container_labels(name)
        return str((labels or {}).get("ng.worktree") or "").strip()

    def _recheck_container(self, record):
        # The label is read now, not taken from the audit: whatever the audit says, a container
        # that does not carry ng.worktree is not one this board's workers started.
        # The label goes into the record, so protection_of in _act compares the path read now.
        record["worktree"] = ""
        labels, why = self._container_labels(record["name"])
        if labels is None:
            return why
        label = str(labels.get("ng.worktree") or "").strip()
        if not label:
            return "容器没有 ng.worktree 标签，不是工人起的，不停也不删"
        record["worktree"] = label
        return ""

    def _ignored_check(self, path):
        """(ignored, outside the cache list, untracked, dirty tracked) of a directory.

        ignored is None when git could not say. dirty is a tracked change (not ?? and not !!).
        """
        ok, out = self._call(["git", "-C", path, "status", "--ignored=matching", "--porcelain"])
        if not ok:
            return None, [], [], False
        ignored = ignored_paths(out)
        declared = self._declared_ignored(path, ignored)
        dirty = any(
            line.strip() and not line.startswith("!! ") and not line.startswith("?? ")
            for line in out.splitlines()
        )
        return ignored, [p for p in ignored if not _is_cache(p) and p not in declared], untracked_paths(out), dirty

    def _declared_ignored(self, path, ignored):
        """The ignored entries the main checkout's .lead-rebuildable declares rebuildable (#1583).

        Only the main checkout's file counts, never the one in path itself. Nothing is declared when
        the reader did not load, or git cannot name the main checkout.
        """
        if not ignored or self._reclaim is None:
            return []
        ok, common = self._call(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"])
        if not ok or not common.strip():
            return []
        patterns = self._reclaim.read_declaration(Path(common.strip()).parent)[0]
        return [entry for entry in ignored if self._reclaim._declared(entry, patterns)]

    def _unmerged_reason(self, path, issue=""):
        """"" when HEAD carries no commit that has not been merged, else why the directory stays.

        HEAD inside origin's default branch (origin/HEAD) or inside the target branch of the issue's merged
        PR has nothing to lose (#2022). Otherwise only GitHub's word counts (lead ruling on #547): the PR of
        branch issue-<n> is merged, and HEAD is that PR's head commit or an ancestor of it, checked with
        local objects only, or one clean local merge of those branches on top of it. One ordinary commit
        beyond the PR head is unmerged work, and so is a commit pushed to origin/issue-<n>. No PR, a PR not
        merged, a head the repository does not have, or any failure: the board cannot tell, so it keeps it.
        Merged PRs are read once per repository (#554), not once per directory.
        A directory with no issue number is not blocked here when its commits can be listed;
        Owner decides those (#554). A commit past the default branch still blocks a clean
        that was not shown to Owner.
        """
        unsure = "无法确认有无未合入的提交，不清理"
        ok, _ = self._call(["git", "-C", path, "merge-base", "--is-ancestor", "HEAD", "origin/HEAD"])
        if ok:
            return ""
        number = _issue_number(issue)
        if not number:
            found = self._commits_beyond_default(path)
            if found is None or found[2] > 0:
                return unsure if found is None else "有未合入的提交，不清理"
            return ""
        prs = self._merged_prs(path, number)
        if not prs:
            return unsure
        if self._inside_any(path, "HEAD", self._trusted_refs(path, prs)):
            return ""
        known = False
        for pr in prs:
            ok, _ = self._call(["git", "-C", path, "cat-file", "-e", f"{pr['oid']}^{{commit}}"])
            if not ok:
                continue
            known = True
            ok, _ = self._call(["git", "-C", path, "merge-base", "--is-ancestor", "HEAD", pr["oid"]])
            if ok:
                return ""
        if known and self._clean_origin_merge(path, issue):
            return ""
        return "有未合入的提交，不清理" if known else unsure

    def _repo_key(self, path):
        """The git common directory, shared by every worktree of one repository."""
        ok, common = self._call(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"])
        if not ok or not common.strip():
            return None
        return str(Path(common.strip()).resolve())

    def _merged_prs(self, path, number):
        """[{oid, number, base}] of the merged PRs of branch issue-<number> in path's repository, or None on failure.

        base is the PR's target branch, "" when gh did not say.
        """
        repo = self._repo_key(path)
        if repo is None:
            return None
        with self._pr_lock:
            if repo not in self._pr_cache:
                self._pr_cache[repo] = self._fetch_merged_prs(path)
            found = self._pr_cache[repo]
        if found is None:
            return None
        return found.get(f"issue-{number}", [])

    def _fetch_merged_prs(self, path):
        """{branch: [{oid, number, base}]} for merged PRs of path's repository, or None when the read failed.

        base is baseRefName, the branch the PR landed on; "" when gh's JSON has no such field, and then
        only origin/HEAD counts as merged work (#2022). One `gh pr list` for the whole repository. A
        per-branch `--head` lookup is not used.
        """
        with self._gh_lock:
            self._gh_calls += 1
        try:
            res = github.call([
                "pr", "list", "--state", "merged",
                "--json", "number,headRefName,headRefOid,baseRefName",
                "--limit", str(PR_LIST_LIMIT),
            ], cwd=path, timeout=COMMAND_TIMEOUT)
        except github.GitHubError:
            return None
        if not res.ok:
            return None
        try:
            prs = json.loads(res.stdout)
        except ValueError:
            return None
        if not isinstance(prs, list):
            return None
        by_branch = {}
        for pr in prs:
            if not isinstance(pr, dict):
                continue
            if pr.get("state") not in (None, "MERGED"):
                continue
            name, oid = pr.get("headRefName"), pr.get("headRefOid")
            if not isinstance(name, str) or not isinstance(oid, str) or not oid:
                continue
            number, base = pr.get("number"), pr.get("baseRefName")
            by_branch.setdefault(name, []).append({
                "oid": oid,
                "number": number if isinstance(number, int) else None,
                "base": base if isinstance(base, str) else "",
            })
        return by_branch

    def _snapshot_list(self, key):
        """Return (snap[key], "") from terminal.snapshot(), or (None, why)."""
        try:
            snap = terminal.snapshot()
        except terminal.TerminalError as e:
            return None, infer.redact(str(e))[:200]
        items = snap.get(key) if isinstance(snap, dict) else None
        if not isinstance(items, list):
            return None, "无法解析 herdr 返回的内容"
        return items, ""

    def _agent_get(self, pane):
        """(agent, "") for a live worker; (None, AGENT_GONE) when herdr no longer has it; (None, why) otherwise."""
        if not pane:
            return None, "没有窗格信息"
        agents, why = self._snapshot_list("agents")
        if agents is None:
            return None, why
        found = next((a for a in agents if isinstance(a, dict) and a.get("pane_id") == pane), None)
        if found is None:
            return None, AGENT_GONE
        return found, ""

    def _act(self, record):
        """The one place anything is closed, removed or stopped. The keep guard comes first; a kind
        added later is written after it."""
        why = protection_of(record, self._act_ctx())
        self._act_guarded = bool(why)
        if why:
            return False, f"未处理：{why}"
        obj, name, fields = record["object"], record["name"], record["fields"]
        if obj == "worker":
            tab = fields.get("tab")
            if not tab:
                return False, "没有标签页信息，未处理"
            return self._close_worker(tab, fields.get("pane", ""))
        if obj == "worktree":
            return self._remove_worktree(name)
        if obj == "worktree-registration":
            # Looked up again first: the directory still gone, the path registered in a main checkout, prunable
            # and not locked. Prune drops only registrations like it and touches no file (#2099).
            main, why = self._registration_main(name, self._checkout_mains())
            if why:
                return False, f"未处理：{why}"
            ok, out = self._call(["git", "-C", str(main), "worktree", "prune"])
            if not ok:
                return False, out
            if self._still_registered(name, main) is not False:
                return False, "执行 git worktree prune 后，这条登记仍在"
            return True, "已删除这条登记"
        if obj == "process":
            return self._stop_process(name)
        if obj == "terminal":
            return self._close_terminal(name)
        if obj == "container":
            ok, out = self._call(["docker", "stop", name])
            if not ok:
                return False, out
            ok, out = self._call(["docker", "rm", name])
            if ok:
                return True, "已停止并删除容器"
            return False, f"已停止，但删除失败：{out}"
        return False, "未处理：这一类面板不提供清理"

    def _close_worker(self, tab, pane):
        """Close the worker's tab only when it is the tab's one pane; otherwise close just its pane."""
        try:
            snap = terminal.snapshot()
        except terminal.TerminalError as e:
            return False, f"读不出 tab 里的窗格数：{infer.redact(str(e))[:200]}"
        tabs = snap.get("tabs") if isinstance(snap, dict) else None
        if not isinstance(tabs, list):
            return False, "读不出 tab 里的窗格数：无法解析 herdr 返回的内容"
        tab_info = next((t for t in tabs if isinstance(t, dict) and t.get("tab_id") == tab), None)
        count = tab_info.get("pane_count") if isinstance(tab_info, dict) else None
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            return False, "读不出 tab 里的窗格数：herdr 未给出窗格数"
        target_pane = pane
        if count == 1 and not target_pane:
            panes = snap.get("panes") if isinstance(snap, dict) else None
            matches = [
                p.get("pane_id")
                for p in (panes if isinstance(panes, list) else ())
                if isinstance(p, dict) and p.get("tab_id") == tab and isinstance(p.get("pane_id"), str) and p.get("pane_id")
            ]
            if not matches:
                return False, "herdr 里已找不到这个工人的窗格"
            if len(matches) == 1:
                target_pane = matches[0]
        if not target_pane:
            return False, "tab 里还有别的窗格，且缺少这个工人的 pane 信息"
        try:
            closed = terminal.close(target_pane, whole_group=(count == 1))
        except terminal.TerminalError as e:
            return False, infer.redact(str(e))[:200]
        if not closed:
            return False, "herdr 里已找不到这个工人的窗格"
        if count == 1:
            return True, "已关闭这个工人的标签页"
        return True, f"tab 里还有其他窗格，只关闭了这个工人的窗格 {target_pane}"

    def _close_terminal(self, pane):
        """Close this one pane. Never the tab: another pane of the same tab stays (AUDIT.md section 8)."""
        if not pane:
            return False, "没有窗格信息，未处理"
        try:
            closed = terminal.close(pane, whole_group=False)
        except terminal.TerminalError as e:
            return False, infer.redact(str(e))[:200]
        if not closed:
            return False, "找不到这个终端窗格"
        return True, "已关闭这个终端窗格"

    def _remove_worktree(self, path):
        # git refuses to remove the checkout you are standing in, so ask from the main checkout.
        # --force is never passed: git keeps a directory that has changes.
        # A directory that cannot be removed entirely is refused before git runs, so a
        # permission error cannot drop the registration and leave the files behind.
        block = self._tree_block(path)
        if block:
            if block == "目录里有无法删除的内容，不清理":
                return False, "目录里有无法删除的内容，未开始清理"
            return False, block
        ok, common = self._call(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"])
        if not ok:
            return False, common
        main = Path(common.strip()).parent
        ok, out = self._call(["git", "-C", str(main), "worktree", "remove", path])
        if ok:
            # Only what was removed: no recovery leans on the branch.
            return True, "已删除工作目录"
        if Path(path).exists() and self._still_registered(path, main) is False:
            return False, f"登记已移除，文件残留在 {path}"
        return False, out

    def _judge_registrations(self, items):
        """A registration audit.py offers is 可直接清理 only when the board sees it gone too (#2099)."""
        wanted = [item for item in items.values()
                  if item.get("object") == "worktree-registration" and item.get("cleanable") != "no"]
        if not wanted:
            return
        mains = self._checkout_mains()
        for item in wanted:
            why = self._registration_main(item["name"], mains)[1]
            if why:
                item["cleanable"] = "no"
                item["reason"] = why

    def _registration_main(self, path, mains):
        """(main checkout, "") when path is a registration git would prune there, else (None, why not)."""
        if not path or os.path.lexists(path):
            return None, "目录仍存在，不清理这条登记"
        wanted = {f"worktree {path}", f"worktree {os.path.realpath(path)}"}
        for main in mains:
            ok, out = self._call(["git", "-C", str(main), "worktree", "list", "--porcelain", "-z"])
            if not ok:
                continue
            for entry in out.split("\0\0"):
                fields = [field for field in entry.split("\0") if field]
                if not fields or (fields[0] not in wanted
                                  and f"worktree {os.path.realpath(fields[0][len('worktree '):])}" not in wanted):
                    continue
                if any(field == "locked" or field.startswith("locked ") for field in fields):
                    return None, "这条登记被锁，不清理"
                if not any(field == "prunable" or field.startswith("prunable ") for field in fields):
                    return None, "git 未把这条登记列为可清理，不清理"
                return main, ""
        return None, "找不到这条登记所属的仓库，不清理"

    def _stop_process(self, name):
        if not name.isdigit() or int(name) <= 1:
            return False, "进程号不可结束，未处理"
        pid = int(name)
        children, children_known = self._descendants(pid)
        try:
            self._kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return False, "进程已不存在"
        except PermissionError:
            return False, "没有权限结束这个进程"
        except OSError as e:
            return False, infer.redact(str(e))[:200]
        if not self._wait_gone(pid):
            return False, f"已发送 SIGTERM，{CHILD_PROBE_SECONDS} 秒后进程还在，没有结束"
        left = [child for child in children if self._alive(child)]
        if left:
            return True, f"已结束进程 {pid}；它的子进程还在，没有处理：{'、'.join(str(c) for c in left)}"
        if not children_known:
            return True, f"已结束进程 {pid}；它的子进程情况未能查到"
        return True, f"已结束进程 {pid}"

    def _alive(self, pid):
        try:
            self._kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    def _wait_gone(self, pid):
        """True once pid has exited, polling for at most CHILD_PROBE_SECONDS."""
        deadline = self._clock() + CHILD_PROBE_SECONDS
        while self._alive(pid):
            if self._clock() >= deadline:
                return False
            time.sleep(0.2)
        return True

    def _descendants(self, pid):
        """(pids below pid, True), or ([], False) when pgrep could not say. Depth and count are capped."""
        found, queue = [], [pid]
        while queue and len(found) < 200:
            parent = queue.pop(0)
            try:
                proc = self._run(["pgrep", "-P", str(parent)], cwd=None, timeout=COMMAND_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                return [], False
            if proc.returncode not in (0, 1):
                return [], False
            for word in proc.stdout.split():
                if word.isdigit() and int(word) not in found:
                    found.append(int(word))
                    queue.append(int(word))
        return found, True

    def _call(self, args, cwd=None):
        """Run one command. Returns (True, stdout) or (False, message).

        The board's own gh calls are counted for the check's log line (#702). During a background check the git
        calls of the directory judging run niced.
        """
        if args and args[0] == "gh":
            with self._gh_lock:
                self._gh_calls += 1
        run_args = ["nice", "-n", str(BACKGROUND_NICE), *args] if self._background and args[0] == "git" else args
        try:
            proc = self._run(run_args, cwd=cwd, timeout=COMMAND_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, infer.redact(f"{args[0]} 失败：{e}")[:200]
        if proc.returncode != 0:
            return False, infer.redact(first_line(proc.stderr) or f"{args[0]} 退出码 {proc.returncode}")[:200]
        return True, proc.stdout
