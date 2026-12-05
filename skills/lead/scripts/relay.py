#!/usr/bin/env python3
"""lead relay: implement -> review -> merge.

Wake comment filtering rule:
When relay emits a wake triggered by a worker comment (blocked, sha-mismatch,
no-conclusion, etc.), the triggering comment's creation timestamp (or id)
is recorded in relay state. After restart, only comments strictly newer than the
wake-triggering comment for that role are considered fresh, even when
dispatched_at is not present in state. Existing dispatched_at filtering is
preserved, and newer comments for the role still trigger wakes or conclusions.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
import fcntl
import hashlib
import hmac
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, NamedTuple
from zoneinfo import ZoneInfo

import boardcontract
import checkq
import cisignal
import cleanup as lead_cleanup
import roles as lead_roles
import reruns as lead_reruns
import stats as lead_stats
import _product
from orc.base import github, screen, terminal

SETTLE_RETRY_INTERVAL = 60.0
SETTLE_QUIET_DEADLINE = 1800.0  # 30 minutes
SETTLE_TOTAL_DEADLINE = 14400.0  # 4 hours
WORKER_ERROR_WINDOW = 300.0  # worker must stay stuck for 5 minutes
WORKER_LOOP_TIMEOUT = 900.0  # 15 minutes
WORKER_LOOP_WINDOW = WORKER_LOOP_TIMEOUT
WORKER_LOOP_ESC_TIMEOUT = 30.0  # 30 seconds wait after esc
MAX_REVIEW_SWITCHES = 2
MAX_AUTO_REDISPATCHES = 2  # per role per issue; quota and capacity share the count
POOL_SWITCH_MAX = 12
WORKER_WAIT_TIMEOUT = 7200.0  # 2 hours; past it, a working worker with recent activity keeps waiting
WORKER_QUIET_WINDOW = 1200.0  # 20 minutes without output or a new commit means no activity
WORKER_WAIT_HARD_CAP = 21600.0  # 6 hours from the start of a wait, whatever the activity
WORKER_STALL_TIMEOUT = 600.0  # 10 minutes; an idle worker this long without new output has stopped
DONE_STALL_TIMEOUT = 90.0  # 90 seconds; a done worker this long without a conclusion has stopped
BLOCKED_RECHECK_SECONDS = 45.0  # a blocked worker is rechecked after this wait; Claude Code auto-denies its prompt in about 16 s
BLOCKED_PANE_CHANGING_CAP_SECONDS = 900.0  # 15 minutes; Herdr continuously reporting blocked wakes after this cap
# Self-heal reasons: a silent worker is prompted once, replaced once, then woken.
# They count in self_heal.<role>, not MAX_AUTO_REDISPATCHES.
SELF_HEAL_REDISPATCH_REASONS = ("no-conclusion", "loop")
# #1004: roles.py could not get the worker to its prompt, so its tab is closed
# before the wake. The worker never received the brief, so this is not a retirement.
UNSTARTED_DISPATCH_CODES = ("agent_not_ready", "agent_name_taken", "dispatch_paused")
DISPATCH_PAUSED_FILE = "dispatch-paused.json"
RE_COMMIT_SHA = re.compile(r"[0-9a-f]{7,40}")
DISPATCH_RETRY_INTERVAL = 300.0  # 5 minutes between dispatch retries (busy or no agent)
DISPATCH_RETRY_ATTEMPTS = 12
CAPACITY_WAIT_MAX = 0.0  # 保险线：第一次碰到就叫醒
CAPACITY_LOG_INTERVAL = 600.0  # a long capacity wait logs at least this often
# `busy: github-quota` (#891): GitHub's quota cannot cover one more worker yet. It is its
# own wait: not the account-pool retries, not the capacity limit.
GITHUB_QUOTA_RETRY_INTERVAL = 60.0  # 1 minute between quota checks
GITHUB_QUOTA_RESET_MARGIN = 300.0  # the quota wait runs this long past the reset
# #1018: after a failed `gh pr merge`, GitHub's PR state is read this many times
# (about 5 minutes at the 15-second production interval) before the relay wakes.
MERGE_ERROR_MAX_POLLS = 20
GEMINI_503_RETRY_INTERVALS = [60.0, 180.0, 300.0]  # 1m, 3m, 5m
# A Claude Code worker that stopped with background shells still running is
# waited on for this long before it is treated as stopped (#852).
BACKGROUND_WAIT_CAP = 5400.0  # 90 minutes
# Gaps before each retry of a temporary API error on a Claude Code worker, then
# the wait after the last retry before the worker is woken as `api-error` (#852).
API_ERROR_RETRY_INTERVALS = (120.0, 600.0, 1800.0)  # 2m, 10m, 30m
API_ERROR_PROMPT = "刚才是一次临时的 API 错误，不是你的问题。请从停下的地方继续；做完照简报发结论评论。"
CHECK_FAILURE_STATES = {
    "ACTION_REQUIRED",
    "CANCELLED",
    "ERROR",
    "FAILURE",
    "STARTUP_FAILURE",
    "STALE",
    "TIMED_OUT",
    "TIMEDOUT",
}
CHECK_PENDING_STATES = {
    "EXPECTED",
    "IN_PROGRESS",
    "PENDING",
    "QUEUED",
    "REQUESTED",
    "WAITING",
}
CHECK_SUCCESS_STATES = {"SUCCESS"}
CHECK_SUCCESS_CONCLUSIONS = {"NEUTRAL", "SKIPPED", "SUCCESS"}
DONE_HEAD_RETRY_ATTEMPTS = 6
# #1020: most update-branch calls per issue, and how many head reads wait for the new head.
UPDATE_BRANCH_LIMIT = 3
UPDATE_BRANCH_WAIT_ATTEMPTS = 40
# #1519: one project has at most this many PRs that were just brought up to the
# target and whose checks have no result yet. A constant, not an option.
UPDATE_SLOT_LIMIT = 2
UPDATE_SLOT_MAX_AGE_SECONDS = 2 * 60 * 60  # a slot held this long counts as released
UPDATE_SLOT_POLL_SECONDS = 60.0
UPDATE_SLOT_FILE = "update-slots.json"
UPDATE_SLOT_LOCK = "update-slots.lock"
DONE_HEAD_RETRY_INTERVAL = 10.0
# A DONE that does not name the pull request head (or a missing pull request
# after DONE) gets one nudge, then this bounded wait, then sha-mismatch / no-pr.
HEAL_WAIT_ATTEMPTS = 10
HEAL_WAIT_INTERVAL = 60.0
POST_MERGE_LOCK_ENV = "LEAD_POST_MERGE_LOCK"
CHECKQ_ENV = "LEAD_CHECKQ"
CHECKQ_SCRIPT = Path(__file__).resolve().parent / "checkq.py"
POST_MERGE_LOCK_POLL_SECONDS = 1.0
POST_MERGE_LOCK_LOG_SECONDS = 60.0  # one "waiting" line per minute while blocked
# Roles whose conclusions are issue comments (DONE/BLOCKED on the issue).
ISSUE_WORKER_ROLES = {"test-writer", "implement", "fixer", "merge-main"}
TEST_TIMING_ENV = "LEAD_RELAY_TEST_TIMING"
GITHUB_RATE_LIMIT_WAKE_SECONDS = 65 * 60
# While a PR's checks are pending, the conditional probes run this often (#807).
CI_PROBE_INTERVAL = 30.0
# A failed probe still reads the rollup, but no more often than this.
CI_PROBE_FAILED_ROLLUP_INTERVAL = 60.0
# Read the rollup at least this often, whatever the probes say.
CI_ROLLUP_FALLBACK_INTERVAL = 600.0
# How long a red commit whose failed job ran under a lit CI incident light waits
# for it to go out before the lead is woken (#1520; --ci-incident-max-wait).
CI_INCIDENT_MAX_WAIT = 2700.0
# Relay state key of that wait: {"head", "since" (epoch seconds, self.clock), "runs"}.
CI_INCIDENT_WAIT_KEY = "ci_incident_wait"
# Wake this long after a rollup passed but a check seen earlier on the PR is
# gone from it, so a CI change that retires a name no longer waits the full
# main-red limit (#986).
MISSING_CHECKS_WAIT = 900.0
# Grace period while `agy-swap run` switches accounts or restarts `agy` in place (#2187).
AGY_SWAP_HOP_GRACE = 120.0
AGY_SWAP_HOP_PROBE_INTERVAL = 5.0
AGY_SWAP_NO_OTHER_ACCOUNT_PHRASES = (
    "no other account is free",
    "no other account could be made the default login",
)
# Wait-in-place quota fallback intervals for Claude workers with no non-Claude fallback (#2327).
QUOTA_WAIT_AGENT_LIST_INTERVAL = 60.0
QUOTA_WAIT_STUCK_SECONDS = 1200.0  # 20 minutes
QUOTA_WAIT_RESET_GRACE = 3600.0  # 1 hour past the stated reset time
# Contract log lines already written by this process (contract-warn / contract-unavailable).
_CONTRACT_LOG_SEEN: set[str] = set()


class RelayShutdown(BaseException):
    """Unwind relay through its normal finally blocks after a terminating signal."""


def request_shutdown(signum: int, _frame: object) -> None:
    raise RelayShutdown(signal.Signals(signum).name)


def keep_awake(
    pid: int,
    which: Callable[[str], str | None] = shutil.which,
    popen: Callable[..., Any] = subprocess.Popen,
) -> None:
    """Keep the Mac awake for as long as the relay process is alive."""
    path = which("caffeinate")
    if path is None:
        return
    try:
        popen(
            [path, "-i", "-w", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


class ConclusionResult(NamedTuple):
    kind: str
    payload: Any = None


ISO_REGEX = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)
RE_429_TOO_MANY = re.compile(r"^(?:429(?::)?\s+)?Too Many Requests\b", re.IGNORECASE)
RE_429_RESOURCE = re.compile(r"^RESOURCE_EXHAUSTED\b", re.IGNORECASE)
# Claude Code's account-limit lines, usage, session, 5-hour or weekly. The
# line may start with a `⏺` or `⎿` marker (or a warning mark), so the marker
# is optional before `You've hit` or `You have reached`.
RE_429_CLAUDE_LIMIT = re.compile(
    r"^(?:[⚠■⏺⎿]\s*)?(?:you[’']ve hit|you have reached) your "
    r"(?:usage|session|5-hour|weekly) limit",
    re.IGNORECASE,
)
RE_CLOCK_RESET = re.compile(r"\bresets\s+(\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?)\b", re.IGNORECASE)
RE_CLOCK_TIME = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", re.IGNORECASE)
RE_AGY_QUOTA = re.compile(r"^Individual quota reached", re.IGNORECASE)
RE_WARNING_PREFIX = re.compile(r"^([⚠■])(?:\s+|$)")
RE_ERROR_PREFIX = re.compile(r"^Error:\s*", re.IGNORECASE)
RE_HTTP_STATUS_LINE = re.compile(r"^HTTP/\S+\s+(\d{3})\b")


class HttpResponse(NamedTuple):
    status_line: str | None  # the first line when it is `HTTP/<ver> <code>`
    status: int | None
    headers: dict[str, str]  # names lower-cased
    body: str


def parse_http_response(stdout: str) -> HttpResponse:
    """Split `gh api -i` stdout into status, headers and body.

    Only the first line can carry the status: without an `HTTP/<ver> <code>`
    line the answer is unknown, so `status` is None.
    """
    head, _, body = stdout.replace("\r\n", "\n").partition("\n\n")
    first, *header_lines = head.split("\n")
    match = RE_HTTP_STATUS_LINE.match(first.strip())
    if not match:
        return HttpResponse(None, None, {}, "")
    headers: dict[str, str] = {}
    for line in header_lines:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return HttpResponse(first.strip(), int(match.group(1)), headers, body)


RE_GITHUB_RATE_LIMIT_TEXT = re.compile(
    r"\b(?:api\s+)?rate\s+limit(?:ed)?\b", re.IGNORECASE
)
RE_GITHUB_CONTEXT = re.compile(r"github|graphql|(?:^|[\s`])gh(?:\s|$)", re.IGNORECASE)
RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
RE_REVIEW_TOKEN_LINE = re.compile(
    r"^Review token: ([0-9a-f]{32})(?:\s*[.。,，])?\s*$"
)
RE_REVIEW_TOKEN_ARG = re.compile(r"REVIEW_TOKEN=[0-9a-f]{32}")
RE_REVIEW_TOKEN_COMMENT = re.compile(r"Review token: [0-9a-f]{32}")
RE_LOOP_TAG = re.compile(r"</?[A-Za-z_][\w/.-]*")
RE_LOOP_ACTIVITY_TAG = re.compile(r"^[•⏺]\s*(</?[A-Za-z_][\w/.-]*)")
RE_ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
RE_LITERAL_ANSI_ESCAPE = re.compile(r"\^\[(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
RE_CI_LOG_PREFIX = re.compile(
    r"^(?:[^\t\r\n]*\t[^\t\r\n]*\t)?(?:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\s*)?"
)
RE_CI_FAIL_TAG = re.compile(r"^(?:FAIL(?:ED)?(?::|\s+)|FAIL$|FAILED$)", re.IGNORECASE)
RE_CI_CROSS_TAG = re.compile(r"^[×✖✘](?:\s+|$)")
RE_CI_ERROR_LINE = re.compile(r"(?:[:(]\d+.*?|\s+-\s+)\berror\b", re.IGNORECASE)
RE_GEMINI_503 = re.compile(
    r"(?:UNAVAILABLE\s*\(code\s*503\)|high\s+traffic|No\s+capacity)",
    re.IGNORECASE,
)
RE_GEMINI_503_RETRY = re.compile(
    r"Model\s+unavailable\s*\(attempt\s+\d+/\d+\)",
    re.IGNORECASE,
)
RE_CLAUDE_DIVIDER = re.compile(r"─{2,}")
RE_CLAUDE_BG_TASKS = re.compile(r"(\d+) (?:shell|monitor)s?\b")
RE_AGY_BG_LINE = re.compile(r"^●\s+\[\d{2}:\d{2}:\d{2}\]\s+.+\s+running$")
RE_AGY_STATUS_TASKS = re.compile(r"·\s*(\d+)\s+task\(s\)(?:\s*·|\s*$)", re.MULTILINE)
RE_CLAUDE_END_LINE = re.compile(r"✻ .+ · done\b")
RE_CLAUDE_API_ERROR = re.compile(r"API Error: .+ The response above may be incomplete\.")
CLAUDE_API_ERROR_LOGIN_403 = "Please run /login · API Error: 403 Attention Required! | Cloudflare"
RE_GEMINI_503_ERROR_ID = re.compile(r"^Error\s+ID\s*:", re.IGNORECASE)
RE_503_NUDGE_ECHO = re.compile(r"^[>❯]\s*继续\s*$")
RE_PANE_DIVIDER = re.compile(r"^[─━═┄┈\-_=]{2,}$")
RE_PANE_SPINNER = re.compile(r"^[\u2800-\u28ff✻✳✶✢⣷⣯…\s]+$")
RE_PANE_STATUS = re.compile(
    r"^(?:\S+\s+)?(?:Working|Thinking|Waiting|Running|Idle|Done)"
    r"(?:…|\.\.\.)?(?:\s*\(\d+s\))?$",
    re.IGNORECASE,
)
RE_PANE_STATUS_BAR = re.compile(
    r"^(?:(?:Model|Context|Session|Tokens?|Status)\b.*(?:│|\|)"
    r"|.*\b(?:esc to interrupt|shift\+tab|ctrl\+c)\b)",
    re.IGNORECASE,
)

RE_ERROR_LINE_START = re.compile(r"^(?:\[ERROR\]|ERROR:)")
RE_UNKNOWN_PROVIDER = re.compile(r"unknown\s+provider", re.IGNORECASE)
RE_STATUS_CODE = re.compile(r'["\']?status_code["\']?\s*:\s*"?[45]', re.IGNORECASE)
# A bare `429` is only an error next to a status or quota word. The `429:`
# colon form needs an `HTTP` prefix, because a line number or issue number
# (`Error at line 429: boom`, `Closes #429: ...`) has the same shape. The
# lookbehind excludes `:`, `/`, `.` and `-` so a file:line reference or a URL
# path is not a worker error either.
RE_429 = re.compile(
    r"(?:(?<![\w./:-])HTTP\s*429\s*:|(?<![\w./:-])429\s*(?:\btoo\b|\bresource\b)"
    r"|(?<![\w./:-])(?:error|status|code|http|response)\W{0,3}429\b)",
    re.IGNORECASE,
)
RE_TOO_MANY_REQUESTS = re.compile(
    r"(?<![\w/.-])too\s+many\s+requests", re.IGNORECASE
)
RE_EXCEEDED_RETRY = re.compile(
    r"(?<![\w/.-])exceeded\s+retry\s+limit", re.IGNORECASE
)
# A limit word counts as exhausted when a verb precedes it or when it is
# followed by a status word, including the passive "has been reached" form.
RE_USAGE_LIMIT = re.compile(
    r"(?:(?:hit|reached|exceeded)\b[^\n]{0,40}?usage\s+limit"
    r"|usage\s+limit\s+(?:(?:has|have|had|was|were)\s+been\s+)?"
    r"(?:reached|exceeded|hit)\b)",
    re.IGNORECASE,
)
RE_RATE_LIMIT = re.compile(
    r"(?:(?:hit|reached|exceeded)\b[^\n]{0,40}?rate\s+limit"
    r"|rate\s+limit(?:ed)?\s+(?:(?:has|have|had|was|were)\s+been\s+)?"
    r"(?:reached|exceeded|hit)\b)",
    re.IGNORECASE,
)
RE_SESSION_LIMIT = re.compile(
    r"(?:(?:hit|reached|exceeded)\b[^\n]{0,40}?session\s+limit"
    r"|session\s+limit\s+(?:(?:has|have|had|was|were)\s+been\s+)?"
    r"(?:reached|exceeded|hit)\b)",
    re.IGNORECASE,
)
RE_RESOURCE_EXHAUSTED = re.compile(
    r"(?<![\w.-])resource_exhausted(?!\w)", re.IGNORECASE
)
RE_QUOTA_REACHED = re.compile(
    r"(?:individual\s+quota\s+reached|quota\s+(?:exhausted|exceeded))",
    re.IGNORECASE,
)

# Pane-text features that mean the worker itself errored. Each pattern is
# anchored so a line quoting documentation, code, or a test name is not a
# worker error.
ERROR_FEATURE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("error_line_start", RE_ERROR_LINE_START),
    ("unknown_provider", RE_UNKNOWN_PROVIDER),
    ("status_code", RE_STATUS_CODE),
    ("429", RE_429),
    ("too_many_requests", RE_TOO_MANY_REQUESTS),
    ("exceeded_retry", RE_EXCEEDED_RETRY),
    ("usage_limit", RE_USAGE_LIMIT),
    ("rate_limit", RE_RATE_LIMIT),
    ("session_limit", RE_SESSION_LIMIT),
    ("claude_limit", RE_429_CLAUDE_LIMIT),
    ("resource_exhausted", RE_RESOURCE_EXHAUSTED),
    ("quota_reached", RE_QUOTA_REACHED),
]

# Lines the agent's own UI prints as errors (#863). While a worker is
# `working` or `blocked`, only these lines count as a new error: a source,
# diff, command-output or narration line that contains an error word does not.
# The mark comes first (`⎿` tool result, `⏺` reply, `⚠` or `■` warning), then
# one of the sentences the agent prints for its own error. `ERROR: unknown
# provider` is the one bare (unmarked) line the agent prints alone.
RE_AGENT_UI_MARK = re.compile(r"^[⎿⏺⚠■]\s*")
RE_AGENT_ERROR_SENTENCE = re.compile(
    r"(?:API Error:"
    r"|(?:you[’']ve hit|you have reached) your (?:usage|session|5-hour|weekly) limit"
    r"|(?:individual quota|usage limit) reached\b"
    r"|quota (?:exhausted|exceeded)\b"
    r"|exceeded retry limit\b"
    r"|\{\s*[\"']?(?:message|error)[\"']?\s*:"
    r"|(?:429:?\s+)?Too Many Requests\b"
    r"|RESOURCE_EXHAUSTED\b)",
    re.IGNORECASE,
)
RE_AGENT_BARE_ERROR = re.compile(
    r"^(?:\[ERROR\]|ERROR:)\s*unknown\s+provider\b", re.IGNORECASE
)


def is_agent_ui_error_line(line: str) -> bool:
    """Return True when a screen line is an error the agent UI printed itself.

    The line is stripped first. It counts only when it starts with an agent
    mark and the text after the mark (and, after `⚠` or `■`, after an optional
    `Error:`) starts with an agent error sentence, so a tool output or source
    line that merely contains the same words does not.
    """
    stripped = line.strip()
    if RE_AGENT_BARE_ERROR.match(stripped):
        return True
    mark = RE_AGENT_UI_MARK.match(stripped)
    if mark is None:
        return False
    rest = stripped[mark.end():]
    if RE_WARNING_PREFIX.match(stripped):
        # A warning mark may carry `Error:` before the sentence, as detect_429
        # strips it: `⚠ Error: 429 Too Many Requests`.
        rest = RE_ERROR_PREFIX.sub("", rest, count=1)
    return RE_AGENT_ERROR_SENTENCE.match(rest) is not None


_CLAUDE_LIMIT_DIALOG_BORDER = re.compile(r"^\s*▔{8,}")
_CLAUDE_LIMIT_DIALOG_QUESTION = "What do you want to do?"
_CLAUDE_LIMIT_DIALOG_FOOTER = "Enter to confirm · Esc to cancel"
_CLAUDE_LIMIT_DIALOG_OPTION = re.compile(
    r"^\s*(?:❯\s*)?(?P<number>\d+)\.\s+(?P<label>.+?)\s*$"
)
_CLAUDE_LIMIT_DIALOG_OPTION2_PREFIX = "Wait here, then continue automatically at"
_CLAUDE_LIMIT_DIALOG_STATIC_OPTIONS = {
    1: "Stop and wait for limit to reset",
    3: "Switch to usage credits",
    4: "Upgrade your plan",
}
_CLAUDE_AGENT_OUTPUT = re.compile(r"^ {0,2}[⏺●]\s")
_CLAUDE_HIT_LIMIT = re.compile(
    r"hit your (?:usage|session|5-hour|weekly) limit\b",
    re.IGNORECASE,
)
_CLAUDE_QUOTA_RESET = re.compile(
    r"\b(?P<kind>resets?|try again|continu(?:e|ing) automatically)(?:\s+at)?\s+"
    r"(?:(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(?P<day>\d{1,2})(?:\s+at\s+|,\s*))?"
    r"(?:(?P<weekday>mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?",
    re.IGNORECASE,
)
_CLAUDE_QUOTA_TZ = re.compile(r"\(([A-Za-z]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)\)")
_CLAUDE_QUOTA_WEEKDAYS = {
    "mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
_CLAUDE_QUOTA_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _resolve_quota_reset_at(
    match: re.Match[str],
    tz_name: str | None,
    now: float,
    local_tz: Any = None,
) -> float | None:
    """Resolve a matched reset clock in its stated timezone (or machine local tz) to an epoch."""
    fallback = local_tz or datetime.fromtimestamp(now).astimezone().tzinfo
    try:
        tz = ZoneInfo(tz_name) if tz_name else fallback
    except (KeyError, TypeError, ValueError):
        tz = fallback
    if tz is None:
        return None

    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    ampm = (match.group("ampm") or "").lower()
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return None

    current = datetime.fromtimestamp(now, tz=tz)
    reset_time = dt_time(hour, minute)
    month = _CLAUDE_QUOTA_MONTHS.get((match.group("month") or "")[:3].lower())
    if month:
        dates = []
        day_num = int(match.group("day"))
        for year in (current.year - 1, current.year, current.year + 1):
            try:
                dates.append(date(year, month, day_num))
            except ValueError:
                continue
        if not dates:
            return None
        chosen = min(dates, key=lambda d: abs((d - current.date()).days))
        return float(datetime.combine(chosen, reset_time, tzinfo=tz).timestamp())
    weekday = _CLAUDE_QUOTA_WEEKDAYS.get((match.group("weekday") or "").lower())
    if weekday is None:
        candidate = datetime.combine(current.date(), reset_time, tzinfo=tz)
        if candidate.timestamp() <= now:
            candidate += timedelta(days=1)
    else:
        days = (weekday - current.weekday()) % 7
        candidate = datetime.combine(
            current.date() + timedelta(days=days), reset_time, tzinfo=tz
        )
        if candidate.timestamp() <= now:
            candidate += timedelta(days=7)
    return float(candidate.timestamp())


def _parse_claude_reset_at(
    source: str, base: float, local_tz: Any = None
) -> float | None:
    """Extract a reset epoch from a Claude limit line or limit-dialog option, or None."""
    tz_match = _CLAUDE_QUOTA_TZ.search(source)
    matches = list(_CLAUDE_QUOTA_RESET.finditer(source))
    if not matches:
        return None
    match = max(matches, key=lambda m: m.group("kind").lower().startswith("reset"))
    return _resolve_quota_reset_at(
        match, tz_match.group(1) if tz_match else None, base, local_tz
    )


def _skip_blank_lines_up(lines: list[str], idx: int) -> int:
    while idx >= 0 and not lines[idx].strip():
        idx -= 1
    return idx


def _match_claude_limit_dialog_options(opt_lines: list[str]) -> str | None:
    """Verify the 4 numbered option lines in order and return option 2's label, or None."""
    option2: str | None = None
    for expected_num, line in enumerate(opt_lines, 1):
        match = _CLAUDE_LIMIT_DIALOG_OPTION.match(line)
        if not match or match.group("number") != str(expected_num):
            return None
        label = match.group("label")
        if expected_num == 2:
            prefix = _CLAUDE_LIMIT_DIALOG_OPTION2_PREFIX
            if label != prefix and not (
                label.startswith(prefix) and label[len(prefix)].isspace()
            ):
                return None
            option2 = label
        elif label != _CLAUDE_LIMIT_DIALOG_STATIC_OPTIONS[expected_num]:
            return None
    return option2


def parse_claude_limit_dialog(
    screen: str, now: float, local_tz: Any = None
) -> dict[str, float | None] | None:
    """Recognize Claude Code's 4-option usage-limit dialog anchored at the bottom of *screen*."""
    if not isinstance(screen, str) or not screen:
        return None
    lines = [RE_ANSI_ESCAPE.sub("", line) for line in screen.splitlines()]
    idx = _skip_blank_lines_up(lines, len(lines) - 1)
    if idx < 0 or lines[idx].strip() != _CLAUDE_LIMIT_DIALOG_FOOTER:
        return None

    idx = _skip_blank_lines_up(lines, idx - 1)
    if idx < 3:
        return None
    option2 = _match_claude_limit_dialog_options(lines[idx - 3 : idx + 1])
    if option2 is None:
        return None

    idx = _skip_blank_lines_up(lines, idx - 4)
    if idx < 0 or lines[idx].strip() != _CLAUDE_LIMIT_DIALOG_QUESTION:
        return None

    idx = _skip_blank_lines_up(lines, idx - 1)
    if idx < 0 or not _CLAUDE_LIMIT_DIALOG_BORDER.match(lines[idx]):
        return None

    return {"reset_at": _parse_claude_reset_at(option2, now, local_tz)}


def _current_claude_limit_line(screen: str) -> str | None:
    """Return the last Claude hit-limit UI line when no agent output follows it, else None."""
    if not isinstance(screen, str) or not screen:
        return None
    lines = [RE_ANSI_ESCAPE.sub("", line) for line in screen.splitlines()]
    fences = [i for i, line in enumerate(lines) if line.strip().startswith("```")]
    fenced: set[int] = set()
    if len(fences) % 2 == 0:
        for start, end in zip(fences[::2], fences[1::2]):
            fenced.update(range(start, end + 1))
    found: int | None = None
    for i, line in enumerate(lines):
        if i in fenced:
            continue
        if is_agent_ui_error_line(line) and _CLAUDE_HIT_LIMIT.search(line):
            found = i
    if found is None:
        return None
    if any(_CLAUDE_AGENT_OUTPUT.match(line) for line in lines[found + 1 :]):
        return None
    message = [lines[found]]
    for line in lines[found + 1 : found + 3]:
        if not line.strip() or not line[:1].isspace():
            break
        message.append(line)
    return " ".join(part.strip() for part in message)


def detect_claude_quota_stall(
    pane_text: str, now: float
) -> tuple[bool, float | None]:
    """Return (matched, reset_at_epoch_or_None) for Claude's limit dialog or current limit line."""
    dialog = parse_claude_limit_dialog(pane_text, now)
    if dialog is not None:
        reset_at = dialog["reset_at"]
        if reset_at is not None and reset_at <= now:
            reset_at = None
        return True, reset_at
    limit_text = _current_claude_limit_line(pane_text)
    if limit_text is not None:
        reset_at = _parse_claude_reset_at(limit_text, now)
        if reset_at is not None and reset_at <= now:
            reset_at = None
        return True, reset_at
    return False, None


def redact(text: str) -> str:
    """Remove review-token values and email addresses from relay-visible text."""
    text = RE_REVIEW_TOKEN_ARG.sub("REVIEW_TOKEN=***", text)
    text = RE_REVIEW_TOKEN_COMMENT.sub("Review token: ***", text)
    return RE_EMAIL.sub("<email>", text)


def redact_value(value: Any) -> Any:
    """Redact every string in a JSON-ready value, keeping its structure.

    Redaction must run on the values, not on serialized JSON text: an escape
    such as `\\n` or `\\uff1a` sits right before the token the email pattern
    matches, and replacing that token leaves an invalid escape behind.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact_value(key): redact_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    return value


def first_error_line(text: str) -> str:
    """The first non-empty line of a failed command's output, redacted for a wake."""
    for line in text.splitlines():
        if line.strip():
            return redact(line.strip())
    return ""


def extract_reviewed_head(comment_body: str) -> str | None:
    """Extracts reviewed head SHA from a review comment.
    Recognizes:
    - REVIEW PASS <sha>, REVIEW FAIL <sha>, or REVIEW CONFLICT <sha> on first line
    - Reviewed head: <sha>
    - Head: <sha>
    Never falls back to pr_head or arbitrary SHA strings.
    """
    lines = comment_body.strip().splitlines()
    if not lines:
        return None
    line1 = lines[0].strip()
    m_first = re.match(r"^REVIEW\s+(?:PASS|FAIL|CONFLICT)\s+([0-9a-f]{7,40})\b", line1)
    if m_first:
        return m_first.group(1)

    m_field = re.search(
        r"(?:^|[\r\n])\s*[-*]?\s*\*?(?:Reviewed\s+head|Head)\*?:\s*`?([0-9a-f]{7,40})`?",
        comment_body,
        re.IGNORECASE,
    )
    if m_field:
        return m_field.group(1)

    return None


def parse_review_conclusion(body: str) -> tuple[str, str | None]:
    """Parse a review comment body into (kind, sha | None).
    kind ∈ {'pass', 'fail', 'conflict', 'blocked'}.
    """
    lines = body.strip().splitlines()
    if not lines:
        return ("blocked", None)
    first_line = lines[0].strip()
    if first_line.startswith("BLOCKED"):
        return ("blocked", None)
    m = re.match(r"^REVIEW\s+(PASS|FAIL|CONFLICT)(?:\s+([0-9a-f]{7,40}))?\b", first_line)
    if m:
        kind = m.group(1).lower()
        sha = m.group(2)  # may be None
        return (kind, sha)
    return ("blocked", None)


def parse_review_fail_categories(body: str) -> list[str]:
    """Parse FAIL category numbers from lines starting with '类别 N' (N in 1..6)."""
    if not body:
        return []
    found: list[str] = []
    for line in body.splitlines():
        line = line.strip()
        m = re.match(r"^(?:[-*•]\s+|\d+\.\s+)?类别\s*([1-6])(?=[：:\s]|$)", line)
        if m:
            cat = m.group(1)
            if cat not in found:
                found.append(cat)
    return sorted(found, key=int)


def _sha_matches(sha: str | None, head: str) -> bool | None:
    """Check whether *sha* matches *head*.  Returns True/False/None (no sha)."""
    if sha is None:
        return None
    if sha == head:
        return True
    if 7 <= len(sha) < 40 and head.startswith(sha):
        return True
    return False


def conclusion_is_qualified(body: str) -> bool:
    """Whether a DONE/BLOCKED candidate is a usable conclusion.

    BLOCKED always is. DONE must carry a commit sha after the word, so a literal
    `DONE $(git rev-parse HEAD)` that a worker pasted unexpanded does not count.
    """
    lines = body.strip().splitlines()
    if not lines:
        return False
    first = lines[0].strip()
    if first.startswith("BLOCKED"):
        return True
    parts = first.split()
    return len(parts) >= 2 and parts[0] == "DONE" and RE_COMMIT_SHA.fullmatch(parts[1]) is not None


ONLY_TESTS_BLOCKED_PREFIX = "BLOCKED 只差测试文件"
RELAY_HANDOFF_NOTE_LEAD_IN = "接力将只差测试文件的修复交给测试写手"


def parse_only_tests_blocked(body: str) -> list[str]:
    """Return test paths from `BLOCKED 只差测试文件 <path>...`, or [] when not matched."""
    lines = body.strip().splitlines()
    if not lines:
        return []
    first = lines[0].strip()
    if not first.startswith(ONLY_TESTS_BLOCKED_PREFIX):
        return []
    rest = first[len(ONLY_TESTS_BLOCKED_PREFIX):]
    if not rest or not rest[0].isspace():
        return []
    paths = [tok.strip().strip("`") for tok in rest.split()]
    return [p for p in paths if p]


# The relay stamps a wake with its own clock and GitHub stamps a comment with its
# server clock. A DONE less than this long after a local-clock failure event is
# read as "not later": the lead would rather ask for one more DONE (#1019).
CONCLUSION_CLOCK_SKEW = timedelta(seconds=10)


def _comment_first_line(comment: dict[str, Any]) -> str:
    body = comment.get("body")
    if not isinstance(body, str):
        return ""
    lines = body.strip().splitlines()
    return lines[0].strip() if lines else ""


def comment_key(comment: dict[str, Any]) -> str:
    """The identity the wake record uses for a comment: its id, else its body."""
    cid = comment.get("id")
    if cid:
        return str(cid)
    body = comment.get("body")
    return "body:" + (body.strip() if isinstance(body, str) else "")


def conclusion_inputs(
    state: dict[str, Any],
    issue_comments: list[dict[str, Any]],
    pr_comments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the failure_times and handled_ids that conclusion_order takes.

    Everything comes from records the relay already keeps; the state is not
    changed. The state has no "round started" field, so the start of the
    current round is read as the latest failure event:
    - a `checks-failed` wake in stage_times.wakes (local clock, so the skew
      margin is added to its woken_at);
    - a worker BLOCKED on the issue that no wake has answered yet.
    A BLOCKED is answered when its id (or, without an id, its body) is in
    wake_comment_ids / wake_comment_bodies of any role, or it is no newer than
    a wake_comment_at. REVIEW FAIL times are read by conclusion_order itself
    from *pr_comments*.
    """
    wake_ids = {
        str(i) for ids in (state.get("wake_comment_ids") or {}).values() for i in ids or []
    }
    wake_bodies = {
        b for bodies in (state.get("wake_comment_bodies") or {}).values() for b in bodies or []
    }
    wake_times = [
        t
        for t in (github.comment_time(v) for v in (state.get("wake_comment_at") or {}).values())
        if t is not None
    ]
    # Deliberately across roles: conclusion_inputs does not know which role posted
    # a BLOCKED, so a later wake of any role counts as having answered it. This is
    # looser than filter_fresh_comments (per role) and errs toward keeping a DONE.
    last_wake_comment = max(wake_times) if wake_times else None

    failure_times: list[datetime] = []
    for wake in (state.get("stage_times") or {}).get("wakes") or []:
        if isinstance(wake, dict) and wake.get("reason") == "checks-failed":
            woken = github.comment_time(wake.get("woken_at"))
            if woken is not None:
                failure_times.append(woken + CONCLUSION_CLOCK_SKEW)

    handled: set[str] = set()
    for c in issue_comments:
        if not _comment_first_line(c).startswith("BLOCKED"):
            continue
        cid = c.get("id")
        body = c.get("body", "").strip() if isinstance(c.get("body"), str) else ""
        created = github.comment_time(c.get("createdAt"))
        if (
            (cid and str(cid) in wake_ids)
            or (not cid and body and body in wake_bodies)
            or (created is not None and last_wake_comment is not None and created <= last_wake_comment)
        ):
            handled.add(comment_key(c))
        elif created is not None:
            failure_times.append(created)
    return {"failure_times": failure_times, "handled_ids": handled}


def conclusion_order(
    issue_comments: list[dict[str, Any]],
    pr_comments: list[dict[str, Any]],
    head: str,
    failure_times: Any,
    handled_ids: Any = (),
    branch_updates: Any = (),
) -> dict[str, Any]:
    """Order the DONE, BLOCKED and failure events on one issue and its PR (#1019).

    - latest_fail: the latest failure time: a REVIEW FAIL on *pr_comments* or
      any of *failure_times* (datetimes), or None.
    - latest_done: the last issue comment `DONE <sha>` whose sha matches *head*
      and that is later than latest_fail (a DONE without a usable createdAt is
      read as fresh).
    - latest_blocked: the last issue BLOCKED not in *handled_ids* (comment_key
      values) that comes after latest_done.
    - last_kind: `done`, `blocked`, `review_fail` or `none`, whichever is latest.
    A BLOCKED the reviewer posts on the PR is not read here: it decides whether
    to wake, it does not void a DONE. REVIEW PASS, REVIEW CONFLICT, the start-head
    rule of repair rounds and same_head_rereview_allowed are not touched.

    *branch_updates* is the relay's own record of its update-branch calls (#1020,
    dicts with `from` and `to`). A DONE for a head the recorded chain of updates
    starts from also counts for *head* when the `to` links reach *head*; a head
    somebody else pushed is not on the chain.
    """
    handled = set(handled_ids or ())
    chain_heads = [head]
    for _ in range(len(branch_updates or ())):
        grew = False
        for update in branch_updates or ():
            if not isinstance(update, dict):
                continue
            src, dst = str(update.get("from") or ""), str(update.get("to") or "")
            if (
                src
                and dst
                and any(_sha_matches(dst, known) is True for known in chain_heads)
                and not any(_sha_matches(src, known) is True for known in chain_heads)
            ):
                chain_heads.append(src)
                grew = True
        if not grew:
            break
    fails = [t for t in (failure_times or ()) if isinstance(t, datetime)]
    for c in pr_comments:
        if _comment_first_line(c).startswith("REVIEW FAIL"):
            created = github.comment_time(c.get("createdAt"))
            if created is not None:
                fails.append(created)
    latest_fail = max(fails) if fails else None

    latest_done: tuple[int, dict[str, Any]] | None = None
    for index, c in enumerate(issue_comments):
        parts = _comment_first_line(c).split()
        if len(parts) < 2 or parts[0] != "DONE" or not conclusion_is_qualified(" ".join(parts[:2])):
            continue
        if not any(_sha_matches(parts[1], known) is True for known in chain_heads):
            continue
        if latest_fail is not None:
            created = github.comment_time(c.get("createdAt"))
            # A comment without a usable time is read as fresh, as everywhere else.
            if created is not None and created <= latest_fail:
                continue
        latest_done = (index, c)

    latest_blocked: dict[str, Any] | None = None
    for index, c in enumerate(issue_comments):
        if not _comment_first_line(c).startswith("BLOCKED") or comment_key(c) in handled:
            continue
        if latest_done is not None:
            done_index, done = latest_done
            done_time, blocked_time = github.comment_time(done.get("createdAt")), github.comment_time(c.get("createdAt"))
            if done_time is not None and blocked_time is not None and done_time != blocked_time:
                if blocked_time < done_time:
                    continue
            elif index < done_index:
                continue
        latest_blocked = c

    if latest_blocked is not None:
        blocked_time = github.comment_time(latest_blocked.get("createdAt"))
        later_fail = latest_fail is not None and blocked_time is not None and latest_fail > blocked_time
        kind = "review_fail" if later_fail else "blocked"
    elif latest_done is not None:
        kind = "done"
    elif latest_fail is not None:
        kind = "review_fail"
    else:
        kind = "none"
    return {
        "latest_done": latest_done[1] if latest_done else None,
        "latest_blocked": latest_blocked,
        "latest_fail": latest_fail,
        "last_kind": kind,
    }


def comment_is_later(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether comment *a* is strictly later than *b*; unknown times are not later."""
    a_time, b_time = github.comment_time(a.get("createdAt")), github.comment_time(b.get("createdAt"))
    return a_time is not None and b_time is not None and a_time > b_time


def self_heal_prompt(role: str, issue: int, start_head: str | None = None) -> str:
    """The fixed one-line nudge sent to a worker that stopped without a conclusion."""
    text = (
        f"你已停下，但 #{issue} 上还没有合格的结论。做完了：在 #{issue} 发首行 "
        "`DONE <PR head 的 40 位 sha>` 的评论（sha 用 git rev-parse 生成）；"
        "卡住或要领队定的事：发首行 `BLOCKED <要领队定什么>`。"
    )
    if role == "fixer" and start_head:
        text += f" DONE 的 sha 必须是你修完推上去的新 head，不能是 {start_head}。"
    return text


def conclusion_for_head(
    comments: list[dict[str, Any]],
    head: str,
    dispatched_at: str | None = None,
    log_fn: Any = None,
    review_token_sha256: str | None = None,
    invalid_pass_urls: set[str] | None = None,
    blocked_superseded: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[str, str] | None:
    """Return (kind, body) of the last valid review conclusion for *head*, or None.

    Rules (evaluated in comment-order):
    - When *dispatched_at* is set, only comments created after it are considered
      (missing createdAt ⇒ treated as fresh).
    - PASS with sha matching head and a valid review token → candidate PASS.
    - PASS with a matching head but no valid token is ignored and may be
      recorded for the eventual review-token-missing wake.
    - PASS with sha not matching / no sha → ignored.
    - FAIL with sha matching head → this-round FAIL.
    - FAIL with no sha: if dispatched_at is set, this-round FAIL;
      otherwise "unknown-head FAIL" that invalidates earlier PASS but does not trigger repair.
    - FAIL with sha NOT matching head → ignored (caller handles via step-4 logic).
    - BLOCKED: only counted when dispatched_at is set; otherwise ignored. It is
      also ignored when *blocked_superseded* says a newer valid DONE on the
      issue answers it (#1019).
    - A later FAIL (this-round or unknown-head) invalidates any earlier PASS.
    - Returns the last valid conclusion; PASS only if no subsequent FAIL invalidated it.
    """

    # --- time-filter when dispatched_at is available ---
    filtered = comments
    has_valid_dispatched_at = False
    if dispatched_at:
        try:
            cleaned = dispatched_at.strip().replace("Z", "+00:00")
            d_dt = datetime.fromisoformat(cleaned)
            if d_dt.tzinfo is None:
                d_dt = d_dt.replace(tzinfo=timezone.utc)
            has_valid_dispatched_at = True
        except Exception:
            d_dt = None
            if log_fn:
                log_fn(f"dispatched_at for review invalid ({dispatched_at}), keeping all comments")

        if d_dt is not None:
            filtered = []
            for c in comments:
                cat = c.get("createdAt")
                if not cat:
                    if log_fn:
                        log_fn("comment missing createdAt, treating as fresh for review")
                    filtered.append(c)
                    continue
                try:
                    c_cleaned = cat.strip().replace("Z", "+00:00")
                    c_dt = datetime.fromisoformat(c_cleaned)
                    if c_dt.tzinfo is None:
                        c_dt = c_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    if log_fn:
                        log_fn(f"comment createdAt {cat!r} parse failed, treating as fresh for review")
                    filtered.append(c)
                    continue
                if c_dt > d_dt:
                    filtered.append(c)
                else:
                    if log_fn:
                        log_fn(f"skipping old comment from {cat} (<= dispatched_at {dispatched_at}) for review")
    else:
        if log_fn:
            log_fn("no dispatched_at for review, keeping existing behavior")

    # --- walk filtered comments in order ---
    best: tuple[str, str] | None = None  # (kind, body)
    for c in filtered:
        body = c.get("body", "").strip()
        first_line = body.splitlines()[0].strip() if body else ""
        if not (
            first_line.startswith("REVIEW PASS")
            or first_line.startswith("REVIEW FAIL")
            or first_line.startswith("REVIEW CONFLICT")
            or first_line.startswith("BLOCKED")
        ):
            continue

        kind, sha = parse_review_conclusion(body)
        match = _sha_matches(sha, head)

        if kind == "pass":
            if match is True:
                token = None
                for token_line in body.splitlines()[1:]:
                    token_match = RE_REVIEW_TOKEN_LINE.fullmatch(token_line)
                    if token_match:
                        token = token_match.group(1)
                        break
                token_sha = (
                    hashlib.sha256(token.encode("utf-8")).hexdigest()
                    if token is not None
                    else None
                )
                if (
                    review_token_sha256
                    and token_sha is not None
                    and hmac.compare_digest(token_sha, review_token_sha256)
                ):
                    if log_fn and sha and len(sha) < 40:
                        log_fn(f"short sha accepted: {sha} matches head {head}")
                    best = ("pass", body)
                else:
                    comment_url = str(c.get("url") or "<unknown>")
                    if invalid_pass_urls is not None:
                        invalid_pass_urls.add(comment_url)
                    if log_fn:
                        log_fn(
                            "ignoring PASS without valid review token "
                            f"(comment {comment_url})"
                        )
            else:
                if log_fn:
                    log_fn(f"ignoring PASS: sha={sha!r} does not match head {head}")
        elif kind == "conflict":
            if match is True:
                token = None
                for token_line in body.splitlines()[1:]:
                    token_match = RE_REVIEW_TOKEN_LINE.fullmatch(token_line)
                    if token_match:
                        token = token_match.group(1)
                        break
                token_sha = (
                    hashlib.sha256(token.encode("utf-8")).hexdigest()
                    if token is not None
                    else None
                )
                if (
                    review_token_sha256
                    and token_sha is not None
                    and hmac.compare_digest(token_sha, review_token_sha256)
                ):
                    if log_fn and sha and len(sha) < 40:
                        log_fn(f"short sha accepted: {sha} matches head {head}")
                    best = ("conflict", body)
                elif not review_token_sha256:
                    best = ("conflict", body)
                else:
                    if log_fn:
                        log_fn(
                            "ignoring CONFLICT without valid review token"
                        )
            else:
                if log_fn:
                    log_fn(f"ignoring CONFLICT: sha={sha!r} does not match head {head}")
        elif kind == "fail":
            if match is True:
                # this-round FAIL for the current head
                best = ("fail", body)
            elif match is None:
                # no sha on FAIL
                if has_valid_dispatched_at:
                    # already time-filtered, counts as this-round FAIL
                    best = ("fail", body)
                else:
                    # unknown-head FAIL: invalidate any earlier PASS but don't become a conclusion
                    if best and best[0] == "pass":
                        best = None
                    # Do NOT set best to fail — this prevents repair_round trigger
            else:
                # sha mismatch on FAIL — ignore here, caller handles via step-4 logic
                if log_fn:
                    log_fn(f"ignoring FAIL: sha={sha!r} does not match head {head}")
        elif kind == "blocked":
            if has_valid_dispatched_at:
                if blocked_superseded is not None and blocked_superseded(c):
                    if log_fn:
                        log_fn("ignoring BLOCKED: a newer valid DONE on the issue answers it")
                else:
                    best = ("blocked", body)
            else:
                if log_fn:
                    log_fn("ignoring BLOCKED without dispatched_at")

    return best


def get_coord_dir(repo: Path) -> Path:
    claude_coord = repo / ".claude" / "coord"
    if claude_coord.is_dir():
        return claude_coord
    return repo / ".scratch" / "coord"


def get_brief_path(role: str) -> Path:
    return Path(__file__).resolve().parent.parent / "briefs" / f"{role}.md"


def find_script(name: str) -> Path | None:
    on_path = shutil.which(name)
    if on_path:
        return Path(on_path)
    scripts_dir = Path(__file__).resolve().parent
    sibling = scripts_dir / name
    if sibling.is_file():
        return sibling
    lead_dir = scripts_dir.parent
    if name == "pool.py":
        return _product.find_pool_script_resolution(skill_dir=lead_dir).path
    ext_res = _product.resolve_external_skill(
        "account-pool",
        Path("scripts") / name,
        skill_dir=lead_dir,
    )
    return ext_res.path


_PIN_ROLE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_PIN_AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(:[a-z]+)?")
_PINNED_WAKE_REASONS = {"exhausted", "worker-error", "no-start"}


def _is_claude_agent_name(agent: str) -> bool:
    """Whether *agent* refers to a Claude agent family."""
    cleaned = agent.strip()
    if not cleaned:
        return False
    kind = agent_kind(cleaned)
    if kind:
        return kind == "claude"
    family = cleaned.split(":", 1)[0].split("-", 1)[0].lower()
    return family in ("claude", "opus", "sonnet", "haiku")


def worker_record(started_info: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """The worker record relay-<N>.json keeps for one dispatched worker (#835).

    agent, account and model always come from the started: line. effort joins
    them only when that line carried one, so an unset level leaves no key.
    """
    record: dict[str, Any] = {
        "agent": started_info.get("agent", ""),
        "account": started_info.get("account", ""),
        "model": started_info.get("model", ""),
    }
    if started_info.get("effort"):
        record["effort"] = started_info["effort"]
    if started_info.get("session_id"):
        record["session_id"] = str(started_info["session_id"])
    record.update(extra)
    if not record.get("session_id"):
        record.pop("session_id", None)
    return record


def parse_pins(values: list[str] | None) -> dict[str, str]:
    """Parse repeated ROLE=AGENT pins. An empty list is no pins."""
    pins: dict[str, str] = {}
    for raw in values or []:
        role, sep, agent = raw.partition("=")
        if (
            not sep
            or _PIN_ROLE.fullmatch(role) is None
            or _PIN_AGENT.fullmatch(agent) is None
        ):
            raise ValueError(f"--pin must be ROLE=AGENT, got {raw!r}")
        if role in pins:
            raise ValueError(f"--pin role {role} given more than once")
        pins[role] = agent
    return pins


def parse_picks(values: list[str] | None) -> dict[str, str]:
    """Parse repeated ROLE=AGENT[:LEVEL] picks. An empty list is no picks."""
    try:
        return parse_pins(values)
    except ValueError as exc:
        raise ValueError(str(exc).replace("--pin", "--pick")) from exc


def _agent_table_entry(agent: str) -> dict[str, Any]:
    """Return the merged role-table entry for *agent*, or {} when unavailable."""
    try:
        table, _warnings = lead_roles.valid_table(lead_roles.get_default_table_path())
    except (lead_roles.TableError, OSError, ValueError):
        return {}
    entry = table.get("agents", {}).get(agent)
    return entry if isinstance(entry, dict) else {}


def agent_kind(agent: str) -> str:
    """Return the kind the merged role table (default plus local) gives an agent.

    An unreadable table or an agent it does not list gives "".
    """
    return str(_agent_table_entry(agent).get("kind") or "")


def agent_launcher(agent: str) -> str:
    """Return the launcher the merged role table (default plus local) gives an agent.

    An unreadable table, an agent it does not list, or an entry without a
    launcher gives "".
    """
    return str(_agent_table_entry(agent).get("launcher") or "")


def agy_swap_no_other_account(pane_text: str) -> bool:
    """Return whether agy-swap reported no other account is available in the last 40 lines."""
    recent = "\n".join(
        RE_ANSI_ESCAPE.sub("", line) for line in pane_text.splitlines()[-40:]
    ).lower()
    return any(phrase in recent for phrase in AGY_SWAP_NO_OTHER_ACCOUNT_PHRASES)


def ci_red_marker_name(target: str) -> str:
    """The marker a failed post-merge CI check on `target` writes (#1794).

    main keeps `main-ci-red`; any other target writes `<target>-ci-red`, so a red dev or ui-a is
    not reported as a red main. A slash in a branch name becomes `-` to keep it one file name.
    """
    return f"{target.replace('/', '-')}-ci-red"


def post_merge_lock_path(coord_dir: Path) -> Path | None:
    """The post-merge lock file of one project; None means no lock.

    LEAD_POST_MERGE_LOCK overrides the path (tests use a temporary one); an
    empty value turns the lock off. Without it the lock sits in the project's
    coord_dir, so relays of one project take turns while different projects
    share the machine-wide budget that checkq.py keeps (#884).
    """
    raw = os.environ.get(POST_MERGE_LOCK_ENV)
    if raw is None:
        return coord_dir / "post-merge.lock"
    if raw == "":
        return None
    return Path(raw)


def checkq_wrap(cmd: list[str]) -> list[str]:
    """Run cmd through checkq.py's machine-wide admission as a merge-priority check.

    LEAD_CHECKQ=off, or a missing checkq.py, runs cmd unchanged. checkq takes
    the project name from the git directory of its working directory.
    """
    if os.environ.get(CHECKQ_ENV) == "off":
        return cmd
    override = os.environ.get(CHECKQ_ENV, "").strip()
    if override:
        target = Path(os.path.expanduser(override))
        if not target.is_file():
            return cmd
        return [sys.executable, str(target), "run", "--priority", "merge", "--", *cmd]
    if CHECKQ_SCRIPT.is_file():
        return [sys.executable, str(CHECKQ_SCRIPT), "run", "--priority", "merge", "--", *cmd]
    res = _product.resolve_builtin_skill(
        "lead",
        Path("scripts") / "checkq.py",
        env_var=CHECKQ_ENV,
        skill_dir=Path(__file__).resolve().parent.parent,
    )
    if not res.found or res.path is None:
        return cmd
    return [sys.executable, str(res.path), "run", "--priority", "merge", "--", *cmd]


CI_RERUNS_FILE = lead_reruns.CI_RERUNS_FILE
CI_RERUNS_LOCK = lead_reruns.CI_RERUNS_LOCK


def path_in_log(rel_path: str, log: str) -> bool:
    """True when rel_path occurs in log, bounded by '/' or the start of a line.

    CI logs usually print an absolute path. The repository-relative path matches
    that suffix, and does not match the middle of a longer path segment.
    """
    if not rel_path:
        return False
    start = 0
    while True:
        index = log.find(rel_path, start)
        if index < 0:
            return False
        if index == 0 or log[index - 1] in "/\n":
            return True
        start = index + 1


def tracked_paths_in_log(tracked: list[str], log: str) -> list[str]:
    """Return tracked paths that occur in log, in the order tracked gives them."""
    found: list[str] = []
    for rel_path in tracked:
        if rel_path and path_in_log(rel_path, log) and rel_path not in found:
            found.append(rel_path)
    return found


def clean_ci_log_line(line: str) -> str:
    """Strip ANSI escapes (real bytes and literal ^[[...m) and CI prefix."""
    s = line.lstrip("\ufeff")
    s = RE_ANSI_ESCAPE.sub("", s)
    s = RE_LITERAL_ANSI_ESCAPE.sub("", s)
    return RE_CI_LOG_PREFIX.sub("", s)


def is_ci_failure_line(raw: str, cleaned: str) -> bool:
    """True when a line represents a test or check failure (#928)."""
    if "##[error]" in raw or "##[error]" in cleaned:
        return True
    s = cleaned.strip()
    if not s:
        return False
    if RE_CI_FAIL_TAG.match(s):
        return True
    if RE_CI_CROSS_TAG.match(s):
        return True
    if RE_CI_ERROR_LINE.search(s):
        return True
    return False


def path_matches_in_failure_line(rel_path: str, line: str) -> bool:
    """True when rel_path occurs in line bounded by non-path characters."""
    if not rel_path:
        return False
    start = 0
    forbidden = lambda c: c.isalnum() or c in "_-."
    while True:
        idx = line.find(rel_path, start)
        if idx < 0:
            return False
        valid_start = (idx == 0) or not forbidden(line[idx - 1])
        end = idx + len(rel_path)
        valid_end = (end == len(line)) or not forbidden(line[end])
        if valid_start and valid_end:
            return True
        start = idx + 1


def _is_ci_path_char(ch: str) -> bool:
    return ch.isalnum() or ch in "_-./+@"


def _ci_failure_line_tokens(line: str) -> list[str]:
    """Extract maximal path-like spans from a cleaned CI failure line."""
    tokens: list[str] = []
    start: int | None = None
    for idx, ch in enumerate(line):
        if _is_ci_path_char(ch):
            if start is None:
                start = idx
        elif start is not None:
            tokens.append(line[start:idx])
            start = None
    if start is not None:
        tokens.append(line[start:])
    return tokens


def _build_ci_path_index(
    tracked: list[str],
) -> tuple[list[str], set[str], dict[str, str | None], list[str]]:
    """Index tracked paths for exact, unique `/suffix`, and special-char matches."""
    unique_tracked = list(dict.fromkeys(p for p in tracked if p))
    tracked_set = set(unique_tracked)
    suffix_map: dict[str, str | None] = {}
    special_tracked: list[str] = []
    for rel_path in unique_tracked:
        if any(not _is_ci_path_char(ch) for ch in rel_path):
            special_tracked.append(rel_path)
        idx = rel_path.find("/")
        while idx >= 0:
            tail = rel_path[idx + 1 :]
            if "/" in tail:
                if tail in suffix_map:
                    suffix_map[tail] = None
                else:
                    suffix_map[tail] = rel_path
            idx = rel_path.find("/", idx + 1)
    return unique_tracked, tracked_set, suffix_map, special_tracked


def _resolve_ci_path_token(
    raw_tok: str,
    tracked_set: set[str],
    suffix_map: dict[str, str | None],
) -> str | None:
    """Resolve one printed path token against tracked files (#2392).

    The printed path matches as before first: the whole path, or the longest
    tracked path it ends with at a `/` (absolute CI paths), so an exact tracked
    match always wins. Only when nothing matches does a relative printed path
    with `/` resolve to the single tracked file ending with `/<path>`; more
    than one such file is not guessed.
    """
    if not raw_tok or raw_tok.endswith("/"):
        return None
    sub = posixpath.normpath(raw_tok).lstrip("/")
    while sub:
        if sub in tracked_set:
            return sub
        _, sep, sub = sub.partition("/")
        if not sep:
            break
    if raw_tok.startswith("/") or "/" not in raw_tok:
        return None
    return suffix_map.get(posixpath.normpath(raw_tok))


def failed_paths_in_log(tracked: list[str], log: str) -> list[str]:
    """Return tracked paths from CI failure lines, in tracked order (#928, #2392)."""
    unique_tracked, tracked_set, suffix_map, special_tracked = _build_ci_path_index(tracked)
    if not unique_tracked:
        return []
    found: list[str] = []
    found_set: set[str] = set()
    for raw in log.splitlines():
        cleaned = clean_ci_log_line(raw)
        if not is_ci_failure_line(raw, cleaned):
            continue
        line_matches: set[str] = set()
        for raw_tok in _ci_failure_line_tokens(cleaned):
            matched = _resolve_ci_path_token(raw_tok, tracked_set, suffix_map)
            if matched is not None:
                line_matches.add(matched)
        for rel_path in special_tracked:
            if path_matches_in_failure_line(rel_path, cleaned):
                line_matches.add(rel_path)
        if not line_matches:
            continue
        if len(line_matches) == 1:
            only = next(iter(line_matches))
            if only not in found_set:
                found_set.add(only)
                found.append(only)
        else:
            for rel_path in unique_tracked:
                if rel_path in line_matches and rel_path not in found_set:
                    found_set.add(rel_path)
                    found.append(rel_path)
    return found


# A fix ticket lists the test files it repairs under this heading (#1518);
# ticket-gate.py checks the format, the relay and rerun.py read it.
FIXED_TESTS_HEADING = "修的测试"
FIXED_TESTS_LINE_RE = re.compile(r"^[-*•]\s+`([^`]+)`$")
# A PR held back for a fix ticket is woken after this long.
FIX_WAIT_MAX_SECONDS = 24 * 3600
FIX_ISSUE_LIST_LIMIT = "500"


def fixed_tests_in_body(body: object) -> list[str]:
    """Test files an issue body lists under `## 修的测试`; [] unless every line is a path."""
    if not isinstance(body, str):
        return []
    lines: list[str] = []
    inside = False
    for raw in body.splitlines():
        text = raw.strip()
        if re.match(r"^##\s+", raw.rstrip()):
            inside = text[2:].strip() == FIXED_TESTS_HEADING
            continue
        if inside and text:
            lines.append(text)
    paths: list[str] = []
    for line in lines:
        match = FIXED_TESTS_LINE_RE.match(line)
        if not match:
            return []
        paths.append(posixpath.normpath(match.group(1).strip()))
    return paths


def open_fix_ticket_covering(
    run_gh: Callable[[list[str]], Any],
    failed: list[str],
    own_issue: int | None = None,
) -> int | None:
    """The lowest-numbered open fix ticket whose `## 修的测试` holds every file in failed.

    None when failed is empty, no single open ticket covers all of it, or the
    ticket list cannot be read: the caller then goes the existing way. The ticket
    `own_issue` is skipped, so a fix ticket's own PR never waits for itself.
    """
    wanted = {posixpath.normpath(path) for path in failed if path}
    if not wanted:
        return None
    res = run_gh(
        [
            "issue", "list", "--state", "open", "--limit", FIX_ISSUE_LIST_LIMIT,
            "--json", "number,title,body,state",
        ]
    )
    if res.returncode != 0:
        return None
    try:
        rows = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list):
        return None
    best: int | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        number = _workflow_run_id(row.get("number"))
        if number is None or number == own_issue:
            continue
        if str(row.get("state") or "OPEN").upper() != "OPEN":
            continue
        if wanted <= set(fixed_tests_in_body(row.get("body"))):
            if best is None or number < best:
                best = number
    return best


def fix_ticket_outcome(
    run_gh: Callable[[list[str]], Any],
    number: int,
) -> str:
    """Where a fix ticket stands: open, merged, closed (closed, nothing merged) or unknown.

    unknown means GitHub could not be read; the caller keeps waiting. A closed
    ticket counts as merged when a pull request that closes it is merged: the
    ticket's own closing references first, then merged pull requests that say
    they close it (a merge into a branch other than the default one closes no
    ticket by itself).
    """
    res = run_gh(
        ["issue", "view", str(number), "--json", "state,closedByPullRequestsReferences"]
    )
    if res.returncode != 0:
        return "unknown"
    try:
        issue = json.loads(res.stdout)
    except json.JSONDecodeError:
        return "unknown"
    if not isinstance(issue, dict):
        return "unknown"
    state = str(issue.get("state") or "").upper()
    if state == "OPEN":
        return "open"
    if state != "CLOSED":
        return "unknown"
    refs = issue.get("closedByPullRequestsReferences")
    for ref in refs if isinstance(refs, list) else []:
        pr_number = _workflow_run_id(ref.get("number")) if isinstance(ref, dict) else None
        if pr_number is None:
            continue
        view = run_gh(["pr", "view", str(pr_number), "--json", "state,mergedAt"])
        if view.returncode != 0:
            return "unknown"
        try:
            pr = json.loads(view.stdout)
        except json.JSONDecodeError:
            return "unknown"
        if isinstance(pr, dict) and pr.get("mergedAt"):
            return "merged"
    listed = run_gh(
        [
            "pr", "list", "--state", "merged", "--limit", "20",
            "--search", f"closes #{number}",
            "--json", "number,mergedAt,body,closingIssuesReferences",
        ]
    )
    if listed.returncode != 0:
        return "unknown"
    try:
        prs = json.loads(listed.stdout)
    except json.JSONDecodeError:
        return "unknown"
    says_closes = re.compile(rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#{number}\b", re.I)
    for pr in prs if isinstance(prs, list) else []:
        if not isinstance(pr, dict) or not pr.get("mergedAt"):
            continue
        closing = pr.get("closingIssuesReferences")
        numbers = {
            _workflow_run_id(c.get("number")) for c in closing if isinstance(c, dict)
        } if isinstance(closing, list) else set()
        if number in numbers or says_closes.search(str(pr.get("body") or "")):
            return "merged"
    return "closed"


def _workflow_run_id(value: object) -> int | None:
    """Return a workflow run id, or None when the value is not one."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def background_tasks_on_screen(text: str) -> int:
    """Background shells and monitors a Claude Code worker still runs (#852).

    Read from the status-bar lines (`⏵⏵ …`) below the last divider. Zero when
    there is no divider, no status bar, or no count on it.
    """
    lines = [RE_ANSI_ESCAPE.sub("", line).strip() for line in text.splitlines()]
    dividers = [i for i, line in enumerate(lines) if RE_CLAUDE_DIVIDER.fullmatch(line)]
    if not dividers:
        return 0
    total = 0
    for line in lines[dividers[-1] + 1:]:
        if line.startswith("⏵⏵ "):
            total += sum(int(n) for n in RE_CLAUDE_BG_TASKS.findall(line))
    return total


def agy_background_tasks_on_screen(text: str) -> int:
    """Running background commands shown below the last agy input box (#2393).

    Locates the last input box (`>` framed by dividers), counts lines below it
    whose text matches `● [hh:mm:ss] <command> running`, and cross-checks
    against `· N task(s) ·` on the status bar below the bottom divider.
    """
    lines = [RE_ANSI_ESCAPE.sub("", line).strip() for line in text.splitlines()]
    input_bottom = -1
    for i in range(1, len(lines) - 1):
        if not RE_CLAUDE_DIVIDER.fullmatch(lines[i - 1]):
            continue
        if lines[i] != ">" and not lines[i].startswith(("> ", ">\xa0")):
            continue
        for j in range(i + 1, min(len(lines), i + 21)):
            if RE_CLAUDE_DIVIDER.fullmatch(lines[j]):
                input_bottom = j
                break
            if lines[j].startswith(("● ", "○ ")):
                break
    if input_bottom < 0:
        return 0

    tail = lines[input_bottom + 1 :]
    tail_dividers = [
        idx for idx, line in enumerate(tail) if RE_CLAUDE_DIVIDER.fullmatch(line)
    ]
    bg_lines = tail[: tail_dividers[0]] if tail_dividers else tail
    running = sum(1 for line in bg_lines if RE_AGY_BG_LINE.fullmatch(line))
    if running <= 0:
        return 0
    status_lines = tail[tail_dividers[-1] + 1 :] if tail_dividers else tail
    match = RE_AGY_STATUS_TASKS.search("\n".join(status_lines))
    if match is None and len(status_lines) > 1:
        match = RE_AGY_STATUS_TASKS.search(" ".join(status_lines))
    if match is None:
        return 0
    return min(running, int(match.group(1)))


def api_error_on_screen(text: str) -> str:
    """The temporary API error a Claude Code worker stopped on, or "" (#852).

    Only the last content line above the input box counts, so an old error
    higher up the scrollback does not. The returned line has its `⏺`/`⎿`
    prefix removed.
    """
    lines = [RE_ANSI_ESCAPE.sub("", line).rstrip() for line in text.splitlines()]
    dividers = [i for i, line in enumerate(lines) if RE_CLAUDE_DIVIDER.fullmatch(line.strip())]
    body = lines[: dividers[-2]] if len(dividers) >= 2 else lines
    for raw in reversed(body):
        line = raw.strip()
        if not line or RE_CLAUDE_END_LINE.search(line) or line.startswith("⏵⏵ "):
            continue
        line = re.sub(r"^[⏺⎿]\s*", "", line)
        if RE_CLAUDE_API_ERROR.fullmatch(line) or line == CLAUDE_API_ERROR_LOGIN_403:
            return line
        return ""
    return ""


def has_new_api_retry_output(pane_text: str, snapshot: str | None) -> bool:
    """Whether a Claude Code worker printed work after an API retry prompt (#852).

    The retry prompt's own echo, the error line, the end line, the status bar,
    spinner and divider lines are not work. Any other new line with a letter
    or digit is.
    """
    if snapshot is None:
        return False

    def clean_lines(text: str) -> list[str]:
        return [
            cleaned
            for cleaned in (RE_ANSI_ESCAPE.sub("", line).strip() for line in text.splitlines())
            if cleaned
        ]

    before = Counter(clean_lines(snapshot))
    seen: Counter[str] = Counter()
    for line in clean_lines(pane_text):
        seen[line] += 1
        if seen[line] <= before[line]:
            continue
        if not any(char.isalnum() for char in line):
            continue
        if line[0] in ">❯" or line.startswith("⏵⏵") or line in API_ERROR_PROMPT:
            continue
        if line.startswith("API Error") or line == CLAUDE_API_ERROR_LOGIN_403:
            continue
        if RE_CLAUDE_END_LINE.search(line) or RE_PANE_SPINNER.fullmatch(line):
            continue
        if RE_PANE_STATUS.fullmatch(line) or RE_PANE_STATUS_BAR.fullmatch(line):
            continue
        return True
    return False


class Relay:
    # Set only while step_merge re-reviews a head that moved after PASS (#816):
    # the PASS head that was superseded, so step_review can explain a wake.
    _moved_head_rereview: str | None = None
    # An unreadable check rollup is read again after this wait, once (#818).
    CHECKS_REREAD_SECONDS: float = 60.0

    def __init__(self, args: argparse.Namespace) -> None:
        self.issue = args.issue
        self.prefix = args.prefix
        self.repo = args.repo.resolve()
        self.target = args.target
        # Per REST path: the last weak-normalized ETag this process observed (200 or 304).
        self._github_seen_etags: dict[str, str | None] = {}
        # reruns.count per (head, failed (run, attempt)s): the incident scope or None (#2139).
        self._incident_scope_cache: dict[
            tuple[str, tuple[tuple[int, int], ...]], str | None
        ] = {}
        self.worktree_root = args.worktree_root.resolve()
        self.risk = args.risk
        self.impl_agent = args.impl_agent
        self.impl_account = args.impl_account
        self.impl_model = args.impl_model
        self.impl_effort = getattr(args, "impl_effort", "") or ""
        self.start = args.start
        self.max_rounds = args.max_rounds
        if getattr(args, "roles_table", None):
            raise ValueError(
                "--roles-table is removed; lead models only follow the "
                "machine-wide table (模型只认全机表)"
            )
        self.poll_interval = args.poll_interval
        # #1020: update-branch calls per issue (before review plus before merge).
        self.update_branch_limit = UPDATE_BRANCH_LIMIT
        self.update_branch_wait_attempts = UPDATE_BRANCH_WAIT_ATTEMPTS
        retry_interval = getattr(args, "done_head_retry_interval", None)
        self.done_head_retry_interval = (
            float(retry_interval)
            if retry_interval is not None
            else (DONE_HEAD_RETRY_INTERVAL if self.poll_interval >= 10.0 else self.poll_interval)
        )
        self.done_head_retry_attempts = int(
            getattr(args, "done_head_retry_attempts", DONE_HEAD_RETRY_ATTEMPTS)
        )
        self.heal_wait_attempts = HEAL_WAIT_ATTEMPTS
        self.heal_wait_interval = HEAL_WAIT_INTERVAL
        self.fast_check_cmd = getattr(args, "fast_check_cmd", None)
        self.deploy_check_cmd = getattr(args, "deploy_check_cmd", None) or None
        if getattr(args, "dispatch_retry_interval", None) is not None:
            self.dispatch_retry_interval = args.dispatch_retry_interval
        else:
            self.dispatch_retry_interval = (
                DISPATCH_RETRY_INTERVAL if self.poll_interval >= 10.0 else self.poll_interval
            )
        self.github_quota_retry_interval = (
            GITHUB_QUOTA_RETRY_INTERVAL if self.poll_interval >= 10.0 else self.poll_interval
        )
        self._capacity_logged: tuple[tuple[str, str], float] | None = None
        # Tabs closed for a worker this dispatch could not start (#1004).
        self._unstarted_tabs_closed: set[str] = set()
        if getattr(args, "main_red_poll_interval", None) is not None:
            self.main_red_poll_interval = args.main_red_poll_interval
        else:
            self.main_red_poll_interval = 300.0 if self.poll_interval >= 10.0 else self.poll_interval
        self.main_red_max_wait = float(getattr(args, "main_red_max_wait", 14400.0))
        self.pause_merge_poll_interval = (
            60.0 if self.poll_interval >= 10.0 else self.poll_interval
        )
        self._merge_pause_log_key: str | None = None
        self.ci_incident_max_wait = float(
            getattr(args, "ci_incident_max_wait", CI_INCIDENT_MAX_WAIT)
        )
        # Jobs of a finished attempt do not change: read each one once (#1520).
        self._ci_incident_jobs: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.missing_checks_wait = float(
            getattr(args, "missing_checks_wait", MISSING_CHECKS_WAIT)
        )
        if getattr(args, "main_ci_poll_interval", None) is not None:
            self.main_ci_poll_interval = args.main_ci_poll_interval
        else:
            self.main_ci_poll_interval = 15.0 if self.poll_interval >= 10.0 else self.poll_interval
        self.main_ci_max_wait = float(getattr(args, "main_ci_max_wait", 3600.0))
        self.merge_error_poll_interval = 15.0 if self.poll_interval >= 10.0 else self.poll_interval
        self.merge_error_max_polls = MERGE_ERROR_MAX_POLLS
        if getattr(args, "settle_retry_interval", None) is not None:
            self.settle_retry_interval = args.settle_retry_interval
        else:
            self.settle_retry_interval = (
                SETTLE_RETRY_INTERVAL if self.poll_interval >= 10.0 else self.poll_interval
            )
        if getattr(args, "settle_quiet_deadline", None) is not None:
            self.settle_quiet_deadline = args.settle_quiet_deadline
        else:
            self.settle_quiet_deadline = (
                SETTLE_QUIET_DEADLINE if self.poll_interval >= 10.0 else 0.05
            )
        if getattr(args, "settle_total_deadline", None) is not None:
            self.settle_total_deadline = args.settle_total_deadline
        else:
            self.settle_total_deadline = (
                SETTLE_TOTAL_DEADLINE if self.poll_interval >= 10.0 else 0.2
            )
        if getattr(args, "worker_error_window", None) is not None:
            self.worker_error_window = float(args.worker_error_window)
        elif self.poll_interval >= 10.0:
            self.worker_error_window = WORKER_ERROR_WINDOW
        else:
            # Tests poll far faster than production; keep the same number of
            # observed polls as five minutes of ten-second polls.
            self.worker_error_window = max(
                self.poll_interval * (WORKER_ERROR_WINDOW / 10.0), 0.05
            )
        self.worker_wait_timeout = float(
            getattr(args, "worker_wait_timeout", None) or WORKER_WAIT_TIMEOUT
        )
        loop_timeout = getattr(args, "worker_loop_timeout", None)
        if loop_timeout is None:
            loop_timeout = getattr(args, "worker_loop_window", None)
        if loop_timeout is not None:
            self.worker_loop_timeout = float(loop_timeout)
        elif self.poll_interval >= 10.0:
            self.worker_loop_timeout = WORKER_LOOP_TIMEOUT
        else:
            self.worker_loop_timeout = max(
                self.poll_interval * (WORKER_LOOP_TIMEOUT / 10.0), 0.05
            )
        loop_esc_timeout = getattr(args, "worker_loop_esc_timeout", None)
        if loop_esc_timeout is not None:
            self.worker_loop_esc_timeout = float(loop_esc_timeout)
        elif self.poll_interval >= 10.0:
            self.worker_loop_esc_timeout = WORKER_LOOP_ESC_TIMEOUT
        else:
            self.worker_loop_esc_timeout = max(
                self.poll_interval * (WORKER_LOOP_ESC_TIMEOUT / 10.0), 0.05
            )
        explicit_worker_stall = (
            getattr(args, "worker_stall_timeout", None) is not None
            or getattr(args, "worker_stalled_timeout", None) is not None
        )
        if getattr(args, "worker_stall_timeout", None) is not None:
            self.worker_stall_timeout = float(args.worker_stall_timeout)
        elif getattr(args, "worker_stalled_timeout", None) is not None:
            self.worker_stall_timeout = float(args.worker_stalled_timeout)
        elif self.poll_interval >= 10.0:
            self.worker_stall_timeout = WORKER_STALL_TIMEOUT
        else:
            self.worker_stall_timeout = max(
                self.poll_interval * (WORKER_STALL_TIMEOUT / 10.0), 0.05
            )
        done_stall_arg = getattr(args, "done_stall_timeout", None)
        if done_stall_arg is not None:
            self.done_stall_timeout = float(done_stall_arg)
        elif explicit_worker_stall:
            self.done_stall_timeout = min(self.worker_stall_timeout, DONE_STALL_TIMEOUT)
        elif self.poll_interval >= 10.0:
            self.done_stall_timeout = DONE_STALL_TIMEOUT
        else:
            self.done_stall_timeout = max(
                self.poll_interval * (DONE_STALL_TIMEOUT / 10.0), 0.05
            )
        blocked_recheck = getattr(args, "blocked_recheck_seconds", None)
        self.blocked_recheck_seconds = (
            float(blocked_recheck) if blocked_recheck is not None else BLOCKED_RECHECK_SECONDS
        )
        blocked_cap = getattr(args, "blocked_pane_changing_cap_seconds", None)
        self.blocked_pane_changing_cap_seconds = (
            float(blocked_cap) if blocked_cap is not None else BLOCKED_PANE_CHANGING_CAP_SECONDS
        )
        self._blocked_recheck_pane_changing: bool = False
        self._blocked_recheck_waited_seconds: float | None = None
        gemini_arg = getattr(args, "gemini_503_retry_intervals", None)
        if gemini_arg is not None:
            if isinstance(gemini_arg, (list, tuple)):
                self.gemini_503_retry_intervals = [float(x) for x in gemini_arg]
            else:
                self.gemini_503_retry_intervals = [
                    float(x.strip()) for x in str(gemini_arg).split(",") if x.strip()
                ]
        elif self.poll_interval >= 10.0:
            self.gemini_503_retry_intervals = list(GEMINI_503_RETRY_INTERVALS)
        else:
            self.gemini_503_retry_intervals = [
                max(self.poll_interval * (x / 10.0), 0.01 * (i + 1))
                for i, x in enumerate(GEMINI_503_RETRY_INTERVALS)
            ]
        background_cap = getattr(args, "background_wait_cap", None)
        self.background_wait_cap = (
            float(background_cap) if background_cap is not None else BACKGROUND_WAIT_CAP
        )
        api_retry_arg = getattr(args, "api_error_retry_intervals", None)
        if api_retry_arg is not None:
            self.api_error_retry_intervals = [
                float(x.strip()) for x in str(api_retry_arg).split(",") if x.strip()
            ]
        elif self.poll_interval >= 10.0:
            self.api_error_retry_intervals = list(API_ERROR_RETRY_INTERVALS)
        else:
            self.api_error_retry_intervals = [
                max(self.poll_interval * (x / 10.0), 0.01 * (i + 1))
                for i, x in enumerate(API_ERROR_RETRY_INTERVALS)
            ]
        if not self.api_error_retry_intervals:
            self.api_error_retry_intervals = list(API_ERROR_RETRY_INTERVALS)
        self.dispatch_max_retries = args.dispatch_max_retries

        if args.coord_dir:
            self.coord_dir = args.coord_dir.resolve()
        else:
            self.coord_dir = get_coord_dir(self.repo)
        self.coord_dir.mkdir(parents=True, exist_ok=True)
        # #2753: filled by load_guard_env; empty while the project's privacy is off.
        self.guard_env: dict[str, str] = {}

        self.watch_target_ci_mode = bool(getattr(args, "watch_target_ci", False))
        self.state_file = self.coord_dir / f"relay-{self.issue}.json"
        self.log_file = self.coord_dir / f"relay-{self.issue}.log"
        private_paths = (
            (self.log_file,) if self.watch_target_ci_mode else (self.state_file, self.log_file)
        )
        for private_path in private_paths:
            if private_path.is_file():
                os.chmod(private_path, 0o600)

        self.workspace = args.workspace or (terminal.current_place() or "").strip() or "default"
        if not args.workspace and (self.coord_dir / "seat.json").is_file():
            try:
                seat_data = json.loads((self.coord_dir / "seat.json").read_text(encoding="utf-8"))
                ws = seat_data.get("workspace_id")
                if ws:
                    self.workspace = ws
            except Exception:
                pass

        self.state: dict[str, Any] = {} if self.watch_target_ci_mode else self.load_state()
        self.worker_loop_counts: dict[str, int] = self.state.setdefault("worker_loop_counts", {})
        self._last_candidate_comment: dict[str, dict[str, Any] | None] = {}
        self._update_slot_touched = False  # #1519: this relay has used update-slots.json
        # #2609: per holder slot, the last full read's head, result, read time and PR marker
        self._update_slot_seen: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
        self._worker_agent_kinds: dict[str, str] = {}
        self._active_role: str | None = None
        self.clock: Callable[[], float] = time.time
        self.sleep: Callable[[float], None] = time.sleep
        self.popen: Callable[..., Any] = subprocess.Popen
        if os.environ.get(TEST_TIMING_ENV) == "1":
            self._apply_test_timing()
        try:
            self.pins = parse_pins(getattr(args, "pin", None))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        # Launch arguments win over a pin map left in state. Omit the key
        # when empty so a run without --pin keeps the previous state shape.
        if self.pins:
            self.state["pins"] = dict(self.pins)
        else:
            self.state.pop("pins", None)
        try:
            self.picks = parse_picks(getattr(args, "pick", None))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
        # The same rule as pins: no --pick leaves the state shape unchanged.
        if self.picks:
            self.state["picks"] = dict(self.picks)
        else:
            self.state.pop("picks", None)

    def _apply_test_timing(self) -> None:
        """Use tiny waits in tests; production values above stay unchanged."""
        self.done_head_retry_interval = 0.0
        self.heal_wait_interval = 0.0
        self.dispatch_retry_interval = 0.01
        self.github_quota_retry_interval = 0.01
        self.main_red_poll_interval = 0.01
        self.main_ci_poll_interval = 0.01
        self.merge_error_poll_interval = 0.01
        self.merge_error_max_polls = 5
        self.pause_merge_poll_interval = 0.01

    def read_dispatch_paused(self) -> dict[str, Any]:
        """Read <coord-dir>/dispatch-paused.json; malformed files fail closed."""
        coord_dir = getattr(self, "coord_dir", None)
        if coord_dir is None:
            return {"paused": False, "pause_merge": False, "reason": "", "error": None}
        path = Path(coord_dir) / DISPATCH_PAUSED_FILE
        try:
            raw_text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if path.is_symlink():
                return {
                    "paused": True,
                    "pause_merge": True,
                    "reason": "dispatch-paused.json broken symlink",
                    "error": "broken symlink",
                }
            return {"paused": False, "pause_merge": False, "reason": "", "error": None}
        except (OSError, UnicodeDecodeError) as exc:
            return {
                "paused": True,
                "pause_merge": True,
                "reason": f"dispatch-paused.json unreadable: {exc}",
                "error": str(exc),
            }
        try:
            data = json.loads(raw_text)
        except ValueError as exc:
            return {
                "paused": True,
                "pause_merge": True,
                "reason": f"dispatch-paused.json malformed: {exc}",
                "error": str(exc),
            }
        if not isinstance(data, dict):
            return {
                "paused": True,
                "pause_merge": True,
                "reason": "dispatch-paused.json must be a JSON object",
                "error": "not an object",
            }
        paused = data.get("paused", False)
        pause_merge = data.get("pause_merge", False)
        if not isinstance(paused, bool) or not isinstance(pause_merge, bool):
            return {
                "paused": True,
                "pause_merge": True,
                "reason": "dispatch-paused.json paused flags must be booleans",
                "error": "invalid boolean",
            }
        return {
            "paused": paused,
            "pause_merge": pause_merge,
            "reason": str(data.get("reason") or "").strip(),
            "error": None,
        }

    def wait_if_merge_paused(self, pr: int) -> bool:
        """Hold before gh pr merge while pause_merge is true, keeping step='merging'."""
        pause_state = self.read_dispatch_paused()
        if not pause_state["pause_merge"]:
            if getattr(self, "_merge_pause_log_key", None) is not None:
                self._merge_pause_log_key = None
                self.log(f"PR #{pr}: pause_merge cleared, resuming merge")
            return False

        reason = pause_state["reason"]
        log_key = reason or "__paused__"
        if getattr(self, "_merge_pause_log_key", None) != log_key:
            first_enter = getattr(self, "_merge_pause_log_key", None) is None
            self._merge_pause_log_key = log_key
            detail = f" ({reason})" if reason else ""
            self.log(f"PR #{pr}: merge held by dispatch-paused.json{detail}")
            if first_enter:
                self.save_state()

        interval = float(getattr(self, "pause_merge_poll_interval", 0.01))
        self.sleep(interval)
        return True

    def log(self, message: str) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        line = f"[{timestamp}] {redact(message)}\n"
        fd = os.open(
            self.log_file,
            os.O_APPEND | os.O_CREAT | os.O_WRONLY,
            0o600,
        )
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line)

    def load_state(self) -> dict[str, Any]:
        if self.state_file.is_file():
            try:
                data = json.loads(self.state_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    old_pid = data.get("pid")
                    if (
                        isinstance(old_pid, int)
                        and not isinstance(old_pid, bool)
                        and old_pid > 0
                        and old_pid != os.getpid()
                    ):
                        try:
                            os.kill(old_pid, 0)
                        except ProcessLookupError:
                            self.log(f"taking over from dead relay pid {old_pid}")
                        except OSError as exc:
                            self.log(
                                f"taking over from relay pid {old_pid}: process check failed: {exc}"
                            )
                        else:
                            ps_res = subprocess.run(
                                ["ps", "-p", str(old_pid), "-o", "command="],
                                capture_output=True,
                                text=True,
                            )
                            if ps_res.returncode != 0:
                                self.log(
                                    f"taking over from relay pid {old_pid}: ps exited {ps_res.returncode}"
                                )
                            else:
                                try:
                                    argv = shlex.split(ps_res.stdout)
                                except ValueError as exc:
                                    self.log(
                                        f"taking over from relay pid {old_pid}: command line parse failed: {exc}"
                                    )
                                    argv = []
                                same_relay = any(
                                    Path(arg).name == "relay.py" for arg in argv
                                ) and any(
                                    arg == f"--issue={self.issue}"
                                    or (
                                        arg == "--issue"
                                        and idx + 1 < len(argv)
                                        and argv[idx + 1] == str(self.issue)
                                    )
                                    for idx, arg in enumerate(argv)
                                )
                                if same_relay:
                                    self.log(f"relay already running for issue #{self.issue}: {old_pid}")
                                    print(f"wake: relay-running {old_pid}", flush=True)
                                    sys.exit(1)
                                self.log(
                                    f"taking over from relay pid {old_pid}: command line does not match issue #{self.issue}"
                                )
                    data["pid"] = os.getpid()
                    data.setdefault("dispatched_at", {})
                    data.setdefault("stage_times", {})
                    data.setdefault("wake_comment_at", {})
                    data.setdefault("wake_comment_ids", {})
                    data.setdefault("wake_comment_bodies", {})
                    return data
            except Exception as exc:
                self.log(f"failed to read state file: {exc}")
        init_step = "waiting_test_writer" if self.start == "test-writer" else "waiting_implementer"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        st: dict[str, Any] = {
            "events": [],
        }
        if self.start not in ("test-writer", "queued-implement"):
            st["first_dispatched_at"] = now_iso
            st["first_implement_dispatched_at"] = now_iso
            st["events"].append({"event": "first_implement_dispatched", "timestamp": now_iso})
        return {
            "pid": os.getpid(),
            "step": init_step,
            "dispatched_at": {},
            "workers": {
                "implement": worker_record(
                    {
                        "agent": self.impl_agent,
                        "account": self.impl_account,
                        "model": self.impl_model,
                        "effort": self.impl_effort,
                    },
                    name=f"{self.prefix}-x{self.issue}",
                )
            },
            "pr": None,
            "head": None,
            "reviewed_head": None,
            "round": 1,
            "failed_heads": [],
            "stats_recorded": [],
            "stage_times": st,
            "wake_comment_at": {},
            "wake_comment_ids": {},
            "wake_comment_bodies": {},
            "updated": datetime.now(timezone.utc).isoformat(),
        }

    def record_stage_time(self, event: str, **kwargs: Any) -> str:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        st = self.state.setdefault("stage_times", {})
        events = st.setdefault("events", [])
        events.append({"event": event, "timestamp": ts, **kwargs})

        if event == "first_implement_dispatched":
            st.setdefault("first_implement_dispatched_at", ts)
        elif event == "implement_done":
            st["implement_done_at"] = ts
        elif event == "review_dispatched":
            st.setdefault("first_review_dispatched_at", ts)
            st.setdefault("review_dispatches", []).append(ts)
        elif event in ("review_pass", "review_fail"):
            verdict = kwargs.get("verdict", "PASS" if event == "review_pass" else "FAIL")
            st.setdefault("review_verdicts", []).append({
                "verdict": verdict,
                "timestamp": ts,
                "round": kwargs.get("round"),
                "sha": kwargs.get("sha"),
            })
        elif event == "fix_dispatched":
            st.setdefault("fix_dispatches", []).append(ts)
        elif event == "enter_waiting_main_red":
            st.setdefault("waiting_main_red", []).append({
                "entered_at": ts,
                "left_at": None,
            })
        elif event == "leave_waiting_main_red":
            wmr = st.get("waiting_main_red", [])
            if wmr and wmr[-1].get("left_at") is None:
                wmr[-1]["left_at"] = ts
            else:
                wmr.append({"entered_at": ts, "left_at": ts})
        elif event == "wake":
            reason = kwargs.get("reason", "")
            st.setdefault("wakes", []).append({
                "woken_at": ts,
                "resumed_at": None,
                "reason": reason,
            })
        elif event == "resume":
            wakes = st.get("wakes", [])
            if wakes and wakes[-1].get("resumed_at") is None:
                wakes[-1]["resumed_at"] = ts
        elif event == "merged":
            st["merged_at"] = ts
        elif event == "post_merge_check_ended":
            st["post_merge_check_ended_at"] = ts

        self.save_state()
        return ts

    def record_dispatched_at(self, role: str) -> str:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if role in ("test-writer", "implement"):
            self.state.setdefault("stage_times", {}).setdefault("first_dispatched_at", ts)
        if role == "implement":
            self.state.setdefault("implement_dispatched_at", ts)
            if "first_implement_dispatched_at" not in self.state.setdefault("stage_times", {}):
                self.record_stage_time("first_implement_dispatched")
        elif role == "review":
            self.record_stage_time("review_dispatched")
        self.state.setdefault("dispatched_at", {})[role] = ts
        self.save_state()
        self.log(f"recorded dispatched_at for {role}: {ts}")
        return ts

    def rotate_review_token(self) -> str:
        token = secrets.token_hex(16)
        self.state["review_token_sha256"] = hashlib.sha256(
            token.encode("utf-8")
        ).hexdigest()
        self.save_state()
        return token

    def run_worktree_add(self, argv: list[str]) -> tuple[Any, str]:
        """Run `git worktree add`; on an invalid ref, fetch the issue branch and retry once (#818).

        Returns the last result and the `tried=` note the wake text carries.
        """
        res = self.run_cmd(argv)
        output = f"{res.stderr or ''}{res.stdout or ''}"
        if res.returncode == 0 or "invalid reference" not in output:
            return res, "none"
        self.log(
            f"SELF-HEAL: error worktree retry after fetch origin {self.target} issue-{self.issue}"
        )
        self.run_cmd(["git", "fetch", "origin", self.target, f"issue-{self.issue}"])
        return self.run_cmd(argv), "fetch-retry"

    def review_worktree_head(self, worktree: Path) -> str:
        res = self.run_cmd(["git", "-C", str(worktree), "rev-parse", "HEAD"])
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or "git rev-parse failed"
            self.wake("error", f"worktree review_worktree_head: review worktree HEAD unreadable: {detail}")
        head = res.stdout.strip()
        if len(head) != 40:
            self.wake("error", f"worktree review_worktree_head: review worktree HEAD invalid: {head or 'empty'}")
        return head

    def ensure_review_worktree(self, worktree: Path, head: str) -> bool:
        if worktree.exists():
            return False
        res, tried = self.run_worktree_add(
            ["git", "worktree", "add", "--detach", str(worktree), head]
        )
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or "git worktree add failed"
            self.wake(
                "error",
                f"worktree ensure_review_worktree: review worktree add failed: {detail} tried={tried}",
            )
        return True

    def checkout_review_worktree(self, worktree: Path, head: str) -> None:
        self.run_cmd(["git", "-C", str(worktree), "merge", "--abort"])
        self.run_cmd(["git", "-C", str(worktree), "fetch", "origin"])
        res = self.run_cmd(
            ["git", "-C", str(worktree), "checkout", "--detach", head]
        )
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or "git checkout failed"
            self.wake("error", f"worktree checkout_review_worktree: git checkout --detach failed: {detail}")
        actual = self.review_worktree_head(worktree)
        if actual != head:
            self.wake(
                "error",
                f"worktree checkout_review_worktree: review worktree HEAD mismatch: expected {head}, got {actual}",
            )

    def prompt_live_reviewer(
        self,
        reviewer_name: str,
        worker_info: dict[str, Any],
        pr: int,
        worktree: Path,
        head: str,
        curr_round: int,
        *,
        reprompt: bool,
        pr_comments: list[dict[str, Any]] | None = None,
        pr_body: str | None = None,
    ) -> bool:
        review_token = self.rotate_review_token()
        prompt = self.get_review_prompt(
            worktree,
            pr,
            head,
            review_token,
            pr_comments=pr_comments,
            pr_body=pr_body,
        )
        if not self._send(reviewer_name, prompt):
            return False
        worker_info["prompted_head"] = head
        worker_info["prompted_round"] = curr_round
        worker_info.pop("retire_pending", None)
        if reprompt:
            worker_info["reprompted_head"] = head
            self.note_self_heal("review", "prompt", "no-conclusion", reviewer_name, cause="reprompt")
        elif worker_info.get("reprompted_head") != head:
            worker_info.pop("reprompted_head", None)
        self.record_dispatched_at("review")
        self.save_state()
        return True

    def parse_iso_datetime(self, ts: str) -> datetime | None:
        if not ts or not isinstance(ts, str):
            return None
        try:
            cleaned = ts.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(cleaned)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None

    def filter_fresh_comments(
        self, comments: list[dict[str, Any]], role: str
    ) -> list[dict[str, Any]]:
        """Filter comments for *role* to only those newer than dispatch or last wake.

        Rules:
        - When dispatched_at is set for *role*, only comments created after it
          are considered.
        - When a wake was previously triggered by a worker comment for *role*,
          only comments whose first line starts with BLOCKED continue to be
          filtered out after restart. Comments starting with DONE are never
          skipped due to a previous wake; on restart they are re-evaluated.
        - Comments rejected as unqualified for *role* (see wait_healed) are
          never candidates again.
        """
        roles_for_filter = (
            ("implement", "fixer")
            if role == "implement" and self.state.get("step") == "waiting_fixer"
            else (role,)
        )
        rejected = {
            str(i)
            for r in roles_for_filter
            for i in self.state.get("self_heal_rejected", {}).get(r, [])
        }
        if rejected:
            comments = [
                c for c in comments
                if str(c.get("id")) not in rejected
                and ("body:" + str(c.get("body", "")).strip()) not in rejected
            ]
        dispatched_candidates: list[tuple[datetime, str]] = []
        invalid_dispatched: list[str] = []
        for r in roles_for_filter:
            d_str = self.state.get("dispatched_at", {}).get(r)
            if not d_str:
                continue
            d_dt = self.parse_iso_datetime(d_str)
            if d_dt:
                dispatched_candidates.append((d_dt, d_str))
            else:
                invalid_dispatched.append(d_str)
        if dispatched_candidates:
            dispatched_dt, dispatched_str = max(dispatched_candidates, key=lambda item: item[0])
        else:
            dispatched_dt, dispatched_str = None, ""
            if invalid_dispatched:
                self.log(
                    f"dispatched_at for role {role} invalid ({invalid_dispatched[-1]}), keeping existing behavior"
                )

        wake_dts = [
            dt
            for r in roles_for_filter
            for w_str in (self.state.get("wake_comment_at", {}).get(r),)
            if w_str
            for dt in (self.parse_iso_datetime(w_str),)
            if dt is not None
        ]
        wake_dt = max(wake_dts) if wake_dts else None
        wake_ids = {
            str(i)
            for r in roles_for_filter
            for i in self.state.get("wake_comment_ids", {}).get(r, [])
        }
        wake_bodies = {
            b
            for r in roles_for_filter
            for b in self.state.get("wake_comment_bodies", {}).get(r, [])
        }

        if not dispatched_dt and not invalid_dispatched and not wake_dt and not wake_ids and not wake_bodies:
            self.log(f"no dispatched_at for role {role}, keeping existing behavior")
            return comments

        fresh: list[dict[str, Any]] = []
        for c in comments:
            cid = c.get("id")
            c_body = c.get("body", "").strip() if isinstance(c.get("body"), str) else ""
            first_line = c_body.splitlines()[0].strip() if c_body else ""
            is_blocked = first_line.startswith("BLOCKED")

            created_at_raw = c.get("createdAt")
            if not created_at_raw:
                if is_blocked and ((cid and str(cid) in wake_ids) or (not cid and c_body and c_body in wake_bodies)):
                    self.log(f"skipping wake BLOCKED comment matching id/body for {role}")
                    continue
                self.log(f"comment missing createdAt, treating as fresh for {role}")
                fresh.append(c)
                continue

            c_dt = self.parse_iso_datetime(created_at_raw)
            if c_dt is None:
                if is_blocked and ((cid and str(cid) in wake_ids) or (not cid and c_body and c_body in wake_bodies)):
                    self.log(f"skipping wake BLOCKED comment with unparseable createdAt for {role}")
                    continue
                self.log(f"comment createdAt {created_at_raw!r} parse failed, treating as fresh for {role}")
                fresh.append(c)
                continue

            if dispatched_dt and c_dt <= dispatched_dt:
                self.log(f"skipping old comment from {created_at_raw} (<= dispatched_at {dispatched_str}) for {role}")
                continue

            if is_blocked:
                if (cid and str(cid) in wake_ids) or (not cid and c_body and c_body in wake_bodies) or (wake_dt and c_dt <= wake_dt):
                    self.log(f"skipping wake BLOCKED comment from {created_at_raw} for {role}")
                    continue

            fresh.append(c)
        return fresh

    def has_done_for_unfailed_head(
        self,
        head: str,
        failed_head: str,
        issue: int,
    ) -> bool:
        """Return whether *head* is a repaired head named by an issue DONE.

        The head must differ from the reviewed FAIL and must not already be
        among the failed heads. The DONE must name *head* and be later than the
        latest REVIEW FAIL and checks-failed wake (conclusion_order).
        """
        if _sha_matches(failed_head, head) is not False:
            return False
        if any(
            _sha_matches(failed, head) is True
            for failed in self.state.get("failed_heads", [])
        ):
            return False

        issue_res = self.gh(
            ["issue", "view", str(issue), "--json", "comments"]
        )
        comments: list[dict[str, Any]] = []
        if issue_res.returncode == 0:
            try:
                comments = json.loads(issue_res.stdout).get("comments", [])
            except Exception:
                comments = []

        pr_comments = self.pr_comments_for_conclusion()
        inputs = conclusion_inputs(self.state, comments, pr_comments)
        order = conclusion_order(
            comments, pr_comments, head, inputs["failure_times"], inputs["handled_ids"],
            branch_updates=self.state.get("branch_updates") or (),
        )
        return order["latest_done"] is not None

    def valid_done_before_replace(self, start_head: str | None = None) -> dict[str, Any] | None:
        """The issue DONE that already answers the PR head, or None.

        Valid means conclusion_order's rule (names the live PR head, later than the
        latest failure) and the head is not one that already failed, so a worker
        that repeats an old DONE is still replaced. A round that began on
        *start_head* (repair, conflict, missing changeset) never takes a DONE for
        that head here: its own start-head rule, and for a repair round
        same_head_rereview_allowed, decide that, as before (#1019).
        """
        pr = self.state.get("pr")
        if not pr:
            return None
        head = str(self.state.get("head") or "")
        head_res = self.gh(["pr", "view", str(pr), "--json", "headRefOid"])
        if head_res.returncode == 0:
            try:
                head = str(json.loads(head_res.stdout).get("headRefOid") or head)
            except Exception:
                pass
        if not head or any(
            _sha_matches(failed, head) is True for failed in self.state.get("failed_heads", [])
        ):
            return None
        if start_head and _sha_matches(start_head, head) is True:
            return None
        issue_res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
        if issue_res.returncode != 0:
            return None
        try:
            issue_comments = json.loads(issue_res.stdout).get("comments", [])
        except Exception:
            return None
        pr_comments = self.pr_comments_for_conclusion()
        inputs = conclusion_inputs(self.state, issue_comments, pr_comments)
        order = conclusion_order(
            issue_comments, pr_comments, head, inputs["failure_times"], inputs["handled_ids"],
            branch_updates=self.state.get("branch_updates") or (),
        )
        return order["latest_done"] if order["last_kind"] == "done" else None

    def pr_comments_for_conclusion(self) -> list[dict[str, Any]]:
        """The PR's comments, or [] when the PR is unknown or gh fails."""
        pr = self.state.get("pr")
        if not pr:
            return []
        res = self.gh(["pr", "view", str(pr), "--json", "comments"])
        if res.returncode != 0:
            return []
        try:
            comments = json.loads(res.stdout).get("comments", [])
        except Exception:
            return []
        return comments if isinstance(comments, list) else []

    def comment_time(self, comment: dict[str, Any]) -> datetime | None:
        created = comment.get("createdAt")
        return self.parse_iso_datetime(created) if isinstance(created, str) else None

    def latest_blocked_issue_comment(self) -> dict[str, Any] | None:
        """Return the newest BLOCKED comment on the issue, or None."""
        res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
        if res.returncode != 0:
            return None
        try:
            comments = json.loads(res.stdout).get("comments", [])
        except Exception:
            return None
        found: dict[str, Any] | None = None
        for c in comments:
            body = c.get("body", "") if isinstance(c.get("body"), str) else ""
            lines = body.strip().splitlines()
            if lines and lines[0].strip().startswith("BLOCKED"):
                found = c
        return found

    def same_head_rereview_allowed(
        self,
        done: dict[str, Any],
        issue_comments: list[dict[str, Any]],
        pr_comments: list[dict[str, Any]],
        head: str,
    ) -> bool:
        """Return whether a DONE that repeats the failed *head* asks for a new review.

        It does only when the lead amended the issue after the latest timed
        REVIEW FAIL on *head*, and the DONE comes after that amendment. Without
        such an amendment a same-head DONE stays ignored, so a worker cannot ask
        for a re-review of unchanged code.
        """
        done_dt = self.comment_time(done)
        if done_dt is None:
            return False
        fail_times: list[datetime] = []
        for c in pr_comments:
            body = c.get("body", "").strip() if isinstance(c.get("body"), str) else ""
            if not body.startswith("REVIEW FAIL"):
                continue
            if _sha_matches(extract_reviewed_head(body), head) is not True:
                continue
            fail_dt = self.comment_time(c)
            if fail_dt is not None:
                fail_times.append(fail_dt)
        if not fail_times:
            return False
        fail_dt = max(fail_times)
        amendment_times: list[datetime] = []
        for c in issue_comments:
            body = c.get("body", "").strip() if isinstance(c.get("body"), str) else ""
            if not body or body.splitlines()[0].strip().startswith(
                ("DONE", "BLOCKED", RELAY_HANDOFF_NOTE_LEAD_IN)
            ):
                continue
            amended_dt = self.comment_time(c)
            if amended_dt is not None and amended_dt > fail_dt:
                amendment_times.append(amended_dt)
        if not amendment_times:
            return False
        return done_dt > max(amendment_times)

    def save_state(self, step: str | None = None) -> None:
        if getattr(self, "watch_target_ci_mode", False):
            return
        if step is not None:
            self.state["step"] = step
        self.state["pid"] = os.getpid()
        self.state["updated"] = datetime.now(timezone.utc).isoformat()
        temp_path = self.coord_dir / f"relay-{self.issue}.tmp"
        payload = json.dumps(redact_value(self.state), indent=2)
        self.check_board_contract(payload)
        fd = os.open(
            temp_path,
            os.O_CREAT | os.O_TRUNC | os.O_WRONLY,
            0o600,
        )
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(temp_path, self.state_file)
        os.chmod(self.state_file, 0o600)

    def check_board_contract(self, payload: str) -> None:
        """Check the record about to be written against the board contract.

        An error keeps the previous record, logs each error, prints the wake line
        and exits without waking. A warning or an unavailable contract copy is
        written, and logged once per process.
        """
        report = boardcontract.check(self.state_file.name, json.loads(payload))
        if report.errors:
            for entry in report.errors:
                self.log(f"contract-error: {entry}")
            field_name = boardcontract.field_of(report.errors[0])
            print(f"wake: contract-error {self.state_file.name} {field_name}", flush=True)
            sys.exit(1)
        lines = [f"contract-warn: {entry}" for entry in report.warns]
        if report.unavailable:
            lines.append(f"contract-unavailable: {report.unavailable}")
        for line in lines:
            if line not in _CONTRACT_LOG_SEEN:
                _CONTRACT_LOG_SEEN.add(line)
                self.log(line)

    def run_cmd(
        self,
        cmd: list[str],
        cwd: Path | None = None,
        check: bool = False,
        summary_log: bool = False,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command. `summary_log` logs only an HTTP status line and ETag, never the body.

        `env` replaces the child's environment when given; None inherits this process's.
        The guard environment (#2753) goes on top of either.
        """
        if self.guard_env:
            env = {**(os.environ if env is None else env), **self.guard_env}
        cmd_str = " ".join(shlex.quote(c) for c in cmd)
        self.log(f"RUN: {cmd_str} (cwd={cwd or self.repo})")
        res = subprocess.run(
            cmd,
            cwd=str(cwd or self.repo),
            capture_output=True,
            text=True,
            env=env,
        )
        if summary_log:
            parsed = parse_http_response(res.stdout)
            self.log(
                f"EXIT {res.returncode}: status={parsed.status_line!r} "
                f"etag={parsed.headers.get('etag')!r} stderr={res.stderr.strip()!r}"
            )
        else:
            self.log(
                f"EXIT {res.returncode}: stdout={res.stdout.strip()!r} "
                f"stderr={res.stderr.strip()!r}"
            )
        if check and res.returncode != 0:
            raise RuntimeError(f"Command failed ({res.returncode}): {cmd_str}\n{res.stderr}")
        return res

    def load_guard_env(self) -> None:
        """Read the project's privacy setting; wake instead of going on unguarded."""
        try:
            self.guard_env = lead_roles.privacy_guard_env(self.coord_dir)
        except lead_roles.PrivacyGuardError as error:
            self.wake("error", f"tab load_guard_env: {error}")

    def open_tab(self, label: str, cwd: Path) -> terminal.TermInfo:
        """Open a worker tab carrying the guard environment; the caller reports a failure."""
        self.load_guard_env()
        info = terminal.launch(
            terminal.LaunchSpec(
                name=label,
                place=terminal.Place(project=self.workspace),
                cwd=Path(cwd),
                argv=None,
                env=dict(self.guard_env),
            )
        )
        self.log(f"opened tab {label} pane={info.ref} tab={info.group}")
        return info

    def _gh_env(self) -> dict[str, str] | None:
        return {**os.environ, **self.guard_env} if self.guard_env else None

    def gh(
        self,
        args: Sequence[str],
        *,
        cwd: Path | str | None = None,
        summary_log: bool = False,
    ) -> github.Result:
        """Run `gh` through `orc.base.github.call`, carrying `guard_env` when set."""
        env = self._gh_env()
        target_cwd = cwd or self.repo
        cmd_text = "gh " + shlex.join(str(arg) for arg in args)
        self.log(f"RUN: {cmd_text} (cwd={target_cwd})")
        res = github.call(
            args,
            cwd=str(target_cwd),
            env=env,
            timeout=None,
            on_rate_limit=self._github_rate_limit_waiter(args),
        )
        if summary_log:
            parsed = parse_http_response(res.stdout)
            self.log(
                f"EXIT {res.returncode}: status={parsed.status_line!r} "
                f"etag={parsed.headers.get('etag')!r} stderr={res.stderr.strip()!r}"
            )
        else:
            self.log(
                f"EXIT {res.returncode}: stdout={res.stdout.strip()!r} "
                f"stderr={res.stderr.strip()!r}"
            )
        return res

    def _github_rate_limit_waiter(
        self, args: Sequence[str]
    ) -> Callable[[Any], bool]:
        """Return an `on_rate_limit` callback bound to one `gh` call's budget."""
        started: float | None = None

        def wait(_result: Any) -> bool:
            nonlocal started
            if started is None:
                started = self.clock()
            env = self._gh_env()
            quotas: list[tuple[str, github.Quota]] = []
            try:
                for kind in ("core", "graphql"):
                    quotas.append((kind, github.quota(kind, env=env)))
            except github.GitHubError as exc:
                self.log(f"github rate limited, quota unreadable: {exc}")
                return False
            now = self.clock()
            waited = now - started
            if waited >= GITHUB_RATE_LIMIT_WAKE_SECONDS:
                self.wake("github-rate-limit")
                return False
            spent = [(kind, info) for kind, info in quotas if info.remaining <= 0]
            if spent:
                latest_reset = max(info.reset for _, info in spent)
                wait_seconds = max(
                    latest_reset - now,
                    GITHUB_QUOTA_RETRY_INTERVAL,
                )
                spent_label = ",".join(kind for kind, _ in spent)
            else:
                wait_seconds = GITHUB_QUOTA_RETRY_INTERVAL
                spent_label = "none"
            wait_seconds = min(
                wait_seconds,
                GITHUB_RATE_LIMIT_WAKE_SECONDS - waited,
            )
            wait_until = datetime.fromtimestamp(
                now + wait_seconds, timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.log(
                f"github rate limited ({spent_label}), waiting until {wait_until}"
            )
            self.sleep(wait_seconds)
            return True

        return wait

    def github_conditional_get(self, path: str) -> tuple[str, str | None]:
        """Read one REST path through `orc.base.github.rest_get`; a 304 spends no quota.

        Returns ("unchanged", None) on 304 when this process has already seen the
        same ETag (weak comparison, stripping any leading `W/`), ("changed", body)
        on 200 or when 304 carries an ETag this process has not seen yet, and
        ("failed", None) on recoverable `GitHubError`s (`missing` and `readonly`
        still propagate).
        """
        try:
            res = github.rest_get(path, cwd=self.repo, env=self._gh_env())
        except github.GitHubError as exc:
            self.log(f"conditional get {path}: {exc.kind}")
            if exc.kind in ("missing", "readonly"):
                raise
            return ("failed", None)
        self.log(f"conditional get {path}: {res.status}")
        etag = res.etag.removeprefix("W/") if res.etag is not None else None
        if (
            res.status == 304
            and path in self._github_seen_etags
            and etag is not None
            and etag == self._github_seen_etags[path]
        ):
            return ("unchanged", None)
        if res.status in (200, 304):
            self._github_seen_etags[path] = etag
            return ("changed", res.body)
        return ("failed", None)

    def github_update_marker(
        self, kind: str, number: int | str
    ) -> str | None:
        """Read an issue or pull request's REST update time, spending no quota on 304.

        Returns None when the read failed, so the caller falls back to its
        once-a-minute read.
        """
        return github.changed(
            kind, int(number), cwd=self.repo, env=self._gh_env()
        )

    def get_brief_path(self, role: str) -> Path:
        return get_brief_path(role)

    def find_script(self, name: str) -> Path | None:
        return find_script(name)

    def record_wake_comment(
        self, role: str, comment: dict[str, Any] | None
    ) -> None:
        if not comment or not isinstance(comment, dict):
            return
        cat = comment.get("createdAt")
        if cat and isinstance(cat, str):
            self.state.setdefault("wake_comment_at", {})[role] = cat
        cid = comment.get("id")
        if cid:
            ids = self.state.setdefault("wake_comment_ids", {}).setdefault(role, [])
            if str(cid) not in ids:
                ids.append(str(cid))
        body = comment.get("body", "").strip()
        if body:
            bodies = self.state.setdefault("wake_comment_bodies", {}).setdefault(role, [])
            if body not in bodies:
                bodies.append(body)

    def wake(
        self,
        reason: str,
        detail: str = "",
        role: str | None = None,
        comment: dict[str, Any] | None = None,
    ) -> None:
        active_role = role or self._active_role
        c = comment or (self._last_candidate_comment.get(active_role) if active_role else None)
        if c is None and reason == "blocked" and active_role in ISSUE_WORKER_ROLES:
            # A pane-level "blocked" wake can fire while a BLOCKED comment is
            # already on the issue and was never picked as a candidate. Record
            # the newest one now, so a restart does not read it as a new conclusion.
            c = self.latest_blocked_issue_comment()
        if active_role and c:
            self.record_wake_comment(active_role, c)
        detail_clean = detail.strip()
        msg = f"wake: {reason} {detail_clean}".strip() if detail_clean else f"wake: {reason}"
        self._release_update_slot()
        self.log(f"WAKE EMITTED: {msg}")
        self.record_stage_time("wake", reason=reason, detail=detail_clean)
        if self.state.get("step") != "woken":
            self.state["woken_from"] = self.state.get("step")
        self.save_state("woken")
        print(msg, flush=True)
        sys.exit(1)

    def _selected_rollup_checks(self, checks: list[Any]) -> list[Any]:
        """Pick one row per check name, preferring the newest start time."""
        checks_by_name: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        selected: list[Any] = []
        for index, check in enumerate(checks):
            if not isinstance(check, dict):
                selected.append(check)
                continue
            name = str(check.get("name") or check.get("context") or "").strip()
            if not name:
                selected.append(check)
                continue
            checks_by_name.setdefault(name, []).append((index, check))

        for named_checks in checks_by_name.values():
            dated_checks: list[tuple[datetime, int, dict[str, Any]]] = []
            for index, check in named_checks:
                parsed = None
                for field in ("startedAt", "completedAt"):
                    timestamp = check.get(field)
                    if not timestamp:
                        continue
                    try:
                        candidate = datetime.fromisoformat(
                            str(timestamp).replace("Z", "+00:00")
                        )
                    except ValueError:
                        continue
                    if candidate.year == 1:
                        continue
                    parsed = candidate
                    break
                if parsed is None:
                    dated_checks = []
                    break
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                dated_checks.append((parsed, index, check))

            if dated_checks:
                selected.append(
                    max(dated_checks, key=lambda item: (item[0], item[1]))[2]
                )
            else:
                selected.extend(check for _, check in named_checks)
        return selected

    def read_dispatch_checks_config(self) -> tuple[list[str], list[str]]:
        """Read required_checks and skippable_checks from <coord_dir>/dispatch.json."""
        dispatch_file = self.coord_dir / "dispatch.json"
        if not dispatch_file.is_file():
            return [], []
        try:
            raw_text = dispatch_file.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except Exception as exc:
            raise ValueError(f"dispatch.json invalid ({exc})")

        if not isinstance(data, dict):
            raise ValueError("dispatch.json invalid (root must be a json object)")

        required_checks: list[str] = []
        if "required_checks" in data:
            val = data["required_checks"]
            if not isinstance(val, list):
                raise ValueError(
                    "dispatch.json required_checks invalid (must be a list of non-empty strings)"
                )
            for item in val:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(
                        "dispatch.json required_checks invalid (items must be non-empty strings)"
                    )
                required_checks.append(item.strip())

        skippable_checks: list[str] = []
        if "skippable_checks" in data:
            val = data["skippable_checks"]
            if not isinstance(val, list):
                raise ValueError(
                    "dispatch.json skippable_checks invalid (must be a list of non-empty strings)"
                )
            for item in val:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(
                        "dispatch.json skippable_checks invalid (items must be non-empty strings)"
                    )
                skippable_checks.append(item.strip())

        return required_checks, skippable_checks

    def _check_outcome(
        self,
        check: Any,
        required_checks: list[str] | None = None,
        skippable_checks: list[str] | None = None,
    ) -> tuple[str, str]:
        """Classify one selected check as passed, pending, or failed."""
        if not isinstance(check, dict):
            return "failed", "unreadable"
        name = str(
            check.get("name")
            or check.get("context")
            or check.get("__typename")
            or "check"
        ).strip()
        status = str(check.get("status") or "").upper()
        conclusion = str(check.get("conclusion") or "").strip().upper()
        state = str(check.get("state") or "").upper()
        # A written conclusion is final: status can still say IN_PROGRESS (#205).
        if conclusion:
            if conclusion == "SKIPPED" and required_checks:
                if not skippable_checks or name not in skippable_checks:
                    return "failed", f"{name}:SKIPPED"
            if conclusion in CHECK_SUCCESS_CONCLUSIONS:
                return "passed", name
            return "failed", f"{name}:{conclusion}"
        if state in CHECK_FAILURE_STATES:
            return "failed", f"{name}:{state}"
        if status in CHECK_PENDING_STATES or state in CHECK_PENDING_STATES:
            return "pending", f"{name}:{status or state}"
        if state in CHECK_SUCCESS_STATES:
            return "passed", name
        return "failed", f"{name}:{status or state or 'unknown'}"

    def check_rollup_result(
        self,
        checks: list[Any],
        required_checks: list[str] | None = None,
        skippable_checks: list[str] | None = None,
    ) -> str:
        """Return passed, pending, or failed for a GitHub status rollup.

        When required_checks are configured, an empty rollup or one missing any
        required check returns 'pending'. A check with conclusion SKIPPED passes
        only if its name is in skippable_checks; otherwise it returns 'failed'.
        When required_checks are not configured, an empty rollup returns 'passed'.
        """
        if required_checks is None or skippable_checks is None:
            try:
                cfg_req, cfg_skip = self.read_dispatch_checks_config()
            except ValueError:
                cfg_req, cfg_skip = [], []
            if required_checks is None:
                required_checks = cfg_req
            if skippable_checks is None:
                skippable_checks = cfg_skip

        if not required_checks:
            if not checks:
                return "passed"

            pending: list[str] = []
            failed: list[str] = []
            for check in self._selected_rollup_checks(checks):
                outcome, label = self._check_outcome(check)
                if outcome == "failed":
                    failed.append(label)
                elif outcome == "pending":
                    pending.append(label)

            if failed:
                self.log(f"Configured checks failed: {', '.join(failed)}")
                return "failed"
            if pending:
                self.log(f"Configured checks pending: {', '.join(pending)}")
                return "pending"
            return "passed"

        if not checks:
            self.log(
                f"Configured checks pending (empty rollup): {', '.join(required_checks)}"
            )
            return "pending"

        present_names = set(self.check_names(checks))
        missing_required = [
            req for req in required_checks if req not in present_names
        ]

        pending = []
        failed = []
        for check in self._selected_rollup_checks(checks):
            outcome, label = self._check_outcome(
                check,
                required_checks=required_checks,
                skippable_checks=skippable_checks,
            )
            if outcome == "failed":
                failed.append(label)
            elif outcome == "pending":
                pending.append(label)

        if failed:
            self.log(f"Configured checks failed: {', '.join(failed)}")
            return "failed"
        if missing_required:
            self.log(
                f"Configured checks pending (missing from rollup): {', '.join(missing_required)}"
            )
            return "pending"
        if pending:
            self.log(f"Configured checks pending: {', '.join(pending)}")
            return "pending"
        return "passed"

    @staticmethod
    def _check_started_at(check: Any) -> datetime | None:
        """Return a check's start time, or None when it cannot be read."""
        if not isinstance(check, dict):
            return None
        timestamp = check.get("startedAt")
        if not timestamp:
            return None
        try:
            candidate = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        except ValueError:
            return None
        if candidate.year == 1:
            return None
        if candidate.tzinfo is None:
            candidate = candidate.replace(tzinfo=timezone.utc)
        return candidate

    def _head_was_rerun(self) -> bool:
        head = str(self.state.get("head") or "")
        recorded = self.state.get("ci_rerun_heads")
        return bool(head) and isinstance(recorded, list) and head in recorded

    def _update_after_red_checks(self, pr: int, head: str) -> bool:
        """Merge-stage red checks while the target is ahead of `head` (#1795).

        A PR that stays on an old base keeps failing after the target has fixed
        the failure, and rerunning its jobs on that base does not help. So when
        the target has moved, the relay brings the PR up to it with the same
        update-branch call and per-issue limit as #1020, and the caller judges the
        new head. Returns True only when the head moved. "current" (target not
        ahead, or a refused update already tried for this head) and "conflict" or
        "failed" return False, and the existing rerun or wake path answers.
        """
        status, _ = self.update_pr_branch("merge", pr, head)
        return status in ("updated", "moved")

    def _rerun_failure_is_stale(
        self,
        checks: list[Any],
        required_checks: list[str] | None = None,
        skippable_checks: list[str] | None = None,
    ) -> bool:
        """True when this head was rerun and every current failure started earlier.

        A failure with no readable start time is not stale: the caller wakes
        instead of waiting on a result it cannot place.
        """
        head = str(self.state.get("head") or "")
        recorded = self.state.get("ci_rerun_heads")
        if not head or not isinstance(recorded, list) or head not in recorded:
            return False
        moments = self.state.get("ci_rerun_at")
        raw_moment = moments.get(head, "") if isinstance(moments, dict) else ""
        moment = self.parse_iso_datetime(str(raw_moment))
        if moment is None:
            return False
        starts: list[datetime | None] = []
        for check in self._selected_rollup_checks(checks):
            outcome, _label = self._check_outcome(
                check,
                required_checks=required_checks,
                skippable_checks=skippable_checks,
            )
            if outcome != "failed":
                continue
            starts.append(self._check_started_at(check))
        if not starts:
            return False
        return all(started is not None and started < moment for started in starts)

    # --- waiting for the fix ticket of a failing test (#1518) -------------------

    def _red_log_commands(self, runs: list[Any]) -> list[list[str]] | None:
        """The `gh` commands that print the failure lines of the red runs on a head.

        返回的是不含开头 `gh` 的参数。A finished run that failed has one command: its failed log. A run that
        has not finished (`conclusion` empty: one job already red, the others
        still going) gives no `gh run view --log-failed` yet, neither for the
        run nor for a finished job of it: gh refuses both while the run is in
        progress. Each of its failed jobs is read from the job log endpoint
        instead, which answers mid-run; `--allow-escape-sequences` because gh
        otherwise refuses a log with colour codes in it (#1518). That log is
        the whole job with a timestamp on each line, which
        failed_paths_in_log reads as well. A run with no red job gives none.
        None when a row or a job cannot be read.
        """
        commands: list[list[str]] = []
        for run in runs:
            if not isinstance(run, dict):
                return None
            conclusion = str(run.get("conclusion") or "").lower()
            run_id = _workflow_run_id(run.get("databaseId"))
            if conclusion == "failure":
                if run_id is None:
                    return None
                commands.append(["run", "view", str(run_id), "--log-failed"])
            elif not conclusion and run_id is not None:
                view = self.gh(["run", "view", str(run_id), "--json", "jobs"])
                if view.returncode != 0:
                    return None
                try:
                    jobs = json.loads(view.stdout).get("jobs")
                except (json.JSONDecodeError, AttributeError):
                    return None
                for job in jobs if isinstance(jobs, list) else []:
                    if not isinstance(job, dict):
                        return None
                    if str(job.get("conclusion") or "").lower() not in ("failure", "timed_out"):
                        continue
                    job_id = _workflow_run_id(job.get("databaseId"))
                    if job_id is None:
                        return None
                    commands.append(
                        [
                            "api", "--allow-escape-sequences",
                            f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}/logs",
                        ]
                    )
        return commands

    def _read_red_failure(self, pr: int, head: str) -> tuple[list[str], list[str], set[str]] | None:
        """(failed files, every tracked file the logs name, files the PR changes) of the red runs.

        Red means a finished run that failed, or a failed job of a run that is
        still going (#1518). None when anything cannot be read, nothing is red,
        or a red log names no tracked file in its failure lines: nothing then
        shows the failure belongs to a fix ticket, and the existing path
        answers. Reads only; it never wakes.
        """
        list_res = self.gh(
            [
                "run", "list", "--commit", head, "--limit", lead_reruns.RUN_LIST_LIMIT,
                "--json", "databaseId,conclusion,name,attempt",
            ]
        )
        if list_res.returncode != 0:
            return None
        try:
            runs = json.loads(list_res.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(runs, list):
            return None
        commands = self._red_log_commands(runs)
        if not commands:
            return None
        tree_res = self.run_cmd(["git", "ls-tree", "-r", "--name-only", head])
        if tree_res.returncode != 0:
            return None
        tracked = [line.strip() for line in tree_res.stdout.splitlines() if line.strip()]
        all_failed: list[str] = []
        all_mentioned: list[str] = []
        for command in commands:
            log_res = self.gh(command)
            if log_res.returncode != 0:
                return None
            failed = failed_paths_in_log(tracked, log_res.stdout)
            if not failed:
                return None
            for rel_path in tracked_paths_in_log(tracked, log_res.stdout) + failed:
                if rel_path not in all_mentioned:
                    all_mentioned.append(rel_path)
            for rel_path in failed:
                if rel_path not in all_failed:
                    all_failed.append(rel_path)
        diff_res = self.gh(["pr", "diff", str(pr), "--name-only"])
        if diff_res.returncode != 0:
            return None
        diff_files = {line.strip() for line in diff_res.stdout.splitlines() if line.strip()}
        return all_failed, all_mentioned, diff_files

    def _end_fix_wait(self, outcome: str, head: str = "") -> int:
        """Leave waiting_fix: remember which ticket it was and how it ended. Returns the ticket."""
        waiting = self.state.pop("waiting_fix", None)
        self.state.pop("fix_wait_head", None)
        issue = _workflow_run_id(waiting.get("issue")) if isinstance(waiting, dict) else None
        used: dict[str, Any] = {"issue": issue, "outcome": outcome}
        if head:
            used["head"] = head
        # One wait per relay: a PR that came back red after its fix, or whose
        # wait ended some other way, is never held a second time.
        self.state["fix_wait_used"] = used
        self.save_state("merging")
        return issue or 0

    def _continue_fix_wait(self, pr: int, head: str) -> str:
        """Red checks while the PR may be waiting for a fix ticket (#1518).

        Returns "none" (go the existing way), "wait" (keep waiting) or
        "released" (the fix merged and the branch was updated: the head moved).
        Wakes checks-failed when the ticket was closed without a merge, the wait
        passed 24 hours, or the fix merged and the PR is red again.
        """
        waiting = self.state.get("waiting_fix")
        if not isinstance(waiting, dict):
            used = self.state.get("fix_wait_used")
            if (
                isinstance(used, dict)
                and used.get("outcome") == "merged"
                and used.get("head") == head
            ):
                self.wake("checks-failed", f"PR #{pr} #{used.get('issue')} 合入后仍红")
            return "none"
        issue = _workflow_run_id(waiting.get("issue"))
        since = self.parse_iso_datetime(str(waiting.get("since") or ""))
        waited_head = self.state.get("fix_wait_head")
        if issue is None or since is None or (waited_head and waited_head != head):
            self.log(f"waiting_fix: PR #{pr} 挂起记录不能用或 head 变了，放开，照常处理红检查")
            self._end_fix_wait("dropped")
            return "none"
        if (datetime.now(timezone.utc) - since).total_seconds() >= FIX_WAIT_MAX_SECONDS:
            self._end_fix_wait("timeout")
            self.log(f"waiting_fix: PR #{pr} 等 #{issue} 超过 24 小时，叫醒")
            self.wake("checks-failed", f"PR #{pr} 等 #{issue} 超过 24 小时")
        outcome = fix_ticket_outcome(self.gh, issue)
        if outcome in ("open", "unknown"):
            if outcome == "unknown":
                self.log(f"waiting_fix: PR #{pr} 读不出 #{issue} 的状态，继续等")
            if self.state.get("step") != "waiting_fix":
                # Back from a restart: step_merge starts by writing "merging".
                self.save_state("waiting_fix")
            return "wait"
        if outcome == "closed":
            self._end_fix_wait("closed")
            self.log(f"waiting_fix: PR #{pr} 等的 #{issue} 关了没合入，叫醒")
            self.wake("checks-failed", f"PR #{pr} #{issue} 关了没合入")
        # The fix merged: bring the PR up to the target once and judge the new head.
        # PRs queue for the update slot in the order they were held (#1519). The
        # wait record stays until the update has an answer, so a relay restarted
        # while it waits for a slot is held again from the same time and does not
        # read the old red head as "red again after the fix".
        self.log(f"waiting_fix: #{issue} 已合入，PR #{pr} 更新一次分支后放行")
        status, new_head = self.update_pr_branch(
            "merge", pr, head, queue_since=since.timestamp()
        )
        self._end_fix_wait("merged", head)
        if status in ("updated", "moved"):
            used = self.state.get("fix_wait_used")
            if isinstance(used, dict):
                used["head"] = new_head
            self.save_state("merging")
            return "released"
        if status == "current":
            self.wake(
                "checks-failed",
                f"PR #{pr} #{issue} 合入后仍红（分支没有更新：目标分支不比 head 新，或这个 head 已试过更新）",
            )
        self.wake("checks-failed", f"PR #{pr} #{issue} 合入后更新分支没成（{status}）")
        return "none"

    def _start_fix_wait(self, pr: int, head: str) -> bool:
        """Hold the PR when an open fix ticket already covers every failed file (#1518).

        Every failed file is on one open ticket's `## 修的测试`, and none of the
        files the logs name is in the PR's diff. Records step waiting_fix, the
        ticket and the time, writes one log line, and returns True: no rerun, no
        wake. Any other case (a file off every list, a file in the diff, an
        unreadable log, a wait already used by this relay) returns False.
        """
        if self.state.get("fix_wait_used"):
            return False
        red = self._read_red_failure(pr, head)
        if red is None:
            return False
        failed, mentioned, diff_files = red
        if any(path in diff_files for path in mentioned):
            return False
        issue = open_fix_ticket_covering(self.gh, failed, own_issue=self.issue)
        if issue is None:
            return False
        self.state["waiting_fix"] = {
            "issue": issue,
            "since": datetime.now(timezone.utc).isoformat(),
        }
        self.state["fix_wait_head"] = head
        self.save_state("waiting_fix")
        self.log(
            f"waiting_fix: PR #{pr} 失败的 {', '.join(failed)} 都在开着的 #{issue} 的"
            "「修的测试」里，不重跑、不叫醒，等它合入"
        )
        return True

    def _remember_ci_rerun(self, head: str) -> None:
        heads = self.state.get("ci_rerun_heads")
        if not isinstance(heads, list):
            heads = []
        if head not in heads:
            heads.append(head)
        self.state["ci_rerun_heads"] = heads
        moments = self.state.get("ci_rerun_at")
        if not isinstance(moments, dict):
            moments = {}
        moments[head] = datetime.now(timezone.utc).isoformat()
        self.state["ci_rerun_at"] = moments
        self.save_state()

    def _append_ci_reruns(
        self,
        files: list[str],
        entries: list[dict[str, Any]],
    ) -> tuple[str, str]:
        """Record entries unless one of files is already present.

        Returns ("appended", ""), ("repeat", path), or ("unreadable", ""). The
        records are read and written by reruns.py, under one exclusive lock.
        """
        return lead_reruns.append_records(self.coord_dir, files, entries)

    def _ci_incident_light(self, runs: list[tuple[int, int]]) -> dict[str, Any] | None:
        """The lit CI incident light one of these failed runs' jobs ran under, or None (#1520)."""

        def read_jobs(run_id: int, attempt: int) -> list[dict[str, Any]] | None:
            key = (run_id, attempt)
            if key not in self._ci_incident_jobs:
                jobs = lead_reruns.attempt_job_runners(self.gh, run_id, attempt)
                if jobs is None:
                    return None
                self._ci_incident_jobs[key] = jobs
            return self._ci_incident_jobs[key]

        return cisignal.light_for_runs(runs, read_jobs, log=self.log)

    def _clear_ci_incident_wait(self, pr: int, why: str) -> None:
        if self.state.pop(CI_INCIDENT_WAIT_KEY, None) is not None:
            self.log(f"ci-incident: PR #{pr} 不再等事故灯（{why}）")
            self.save_state()

    def _hold_for_ci_incident(
        self, pr: int, head: str, runs: list[tuple[int, int]]
    ) -> bool:
        """Hold the whole commit while a failed job of it ran under a lit light (#1520).

        Returns True while it holds: nothing is recorded or rerun, the step stays
        merging. The wait counts from the first time this relay saw the light on
        this head (kept in state, so a restart without a wake goes on counting);
        after ci_incident_max_wait it wakes checks-failed `ci-incident`. The
        record is cleared on that wake, when the light is out, and when the head
        changed.
        """
        light = self._ci_incident_light(runs)
        if light is None:
            self._clear_ci_incident_wait(pr, "灯灭了或对不上")
            return False
        lit = cisignal.describe(light)
        record = self.state.get(CI_INCIDENT_WAIT_KEY)
        now = self.clock()
        since = record.get("since") if isinstance(record, dict) else None
        if (
            not isinstance(record, dict)
            or record.get("head") != head
            or not isinstance(since, (int, float))
            or isinstance(since, bool)
        ):
            since = now
            self.state[CI_INCIDENT_WAIT_KEY] = {
                "head": head,
                "since": now,
                "runs": [[run_id, attempt] for run_id, attempt in runs],
            }
            self.save_state()
            self.log(
                f"ci-incident: PR #{pr} head {head} 失败的任务对上了亮着的事故灯 {lit}，"
                f"整个提交不记账、不重跑，等灯灭（最多 {self.ci_incident_max_wait:g} 秒）"
            )
        if now - since >= self.ci_incident_max_wait:
            self.state.pop(CI_INCIDENT_WAIT_KEY, None)
            self.log(f"ci-incident: PR #{pr} 事故灯 {lit} 等了 {now - since:.0f} 秒未灭，叫醒")
            self.wake("checks-failed", f"PR #{pr} ci-incident {lit}")
        return True

    def _ci_incident_round(self, pr: int, head: str) -> str:
        """One round's look at a running incident wait (#1520).

        Returns "none" (no wait on this head), "hold" (still lit; wakes on
        timeout) or "out" (the light went out: walk the red-check steps again).
        """
        record = self.state.get(CI_INCIDENT_WAIT_KEY)
        if not isinstance(record, dict):
            return "none"
        if record.get("head") != head:
            self._clear_ci_incident_wait(pr, "head 变了")
            return "none"
        runs: list[tuple[int, int]] = []
        for item in record.get("runs") or []:
            if isinstance(item, list) and len(item) == 2:
                run_id, attempt = _workflow_run_id(item[0]), _workflow_run_id(item[1])
                if run_id is not None and attempt is not None:
                    runs.append((run_id, attempt))
        if runs and self._hold_for_ci_incident(pr, head, runs):
            return "hold"
        self._clear_ci_incident_wait(pr, "灯灭了")
        return "out"

    def _wake_checks_failed(self, pr: int, reason: str) -> None:
        self.log(f"Out-of-scope rerun skipped for PR #{pr}: {reason}")
        self.wake("checks-failed", f"PR #{pr}")

    def _failed_attempts_key(
        self, head: str
    ) -> tuple[tuple[tuple[int, int], ...], list[dict[str, Any]] | None]:
        """The failed (run, attempt)s of `head` that key the incident-scope cache (#2139).

        While the commit waits for a CI incident light they come from the wait
        record (the same runs `_rerun_out_of_scope_failures` held on), so a
        round reads nothing from GitHub; otherwise from `gh run list`, whose
        rows are returned too (None when the wait record answered). Raises
        RerunsError when the list cannot be read.
        """
        record = self.state.get(CI_INCIDENT_WAIT_KEY)
        if isinstance(record, dict) and record.get("head") == head:
            held: list[tuple[int, int]] = []
            for item in record.get("runs") or []:
                if isinstance(item, list) and len(item) == 2:
                    run_id, attempt = _workflow_run_id(item[0]), _workflow_run_id(item[1])
                    if run_id is not None and attempt is not None:
                        held.append((run_id, attempt))
            if held:
                return tuple(sorted(set(held))), None
        listed = lead_reruns.list_runs(head, self.gh)
        failed: set[tuple[int, int]] = set()
        for run in listed:
            if str(run.get("conclusion") or "").lower() != "failure":
                continue
            run_id = _workflow_run_id(run.get("databaseId"))
            if run_id is not None:
                failed.add((run_id, lead_reruns.run_attempt_of(run)))
        return tuple(sorted(failed)), listed

    def _rerun_incident_scope(self, pr: int, head: str) -> str | None:
        """The incident scope that frees a rerun of an already rerun head, or None (#1521).

        The relay reran this head once; when that rerun's attempt ran into a CI
        incident (reruns.count: by the incident history, once per commit, only
        with a readable signal) the commit still has its rerun, and this is the
        incident's scope. None (the caller wakes checks-failed rerun-limit) when
        no rerun is exempt or the limit is used up anyway; a count that cannot
        be read wakes checks-failed here, without rerun-limit.

        The answer is kept per (head, failed run attempts) for the life of the
        process (#2139): a commit waiting for a light reads the same red checks
        every round and counts, and logs the exemption, only once; a new head or
        a new attempt counts again.
        """
        try:
            attempts, listed = self._failed_attempts_key(head)
            key = (head, attempts)
            if key in self._incident_scope_cache:
                return self._incident_scope_cache[key]
            used, exempt = lead_reruns.count(head, self.coord_dir, self.gh, listed)
        except lead_reruns.RerunsError as exc:
            self.log(f"Rerun count unreadable for head {head}: {exc}")
            self.wake("checks-failed", f"PR #{pr}")
            return None
        scope: str | None = None
        if exempt is not None and used < lead_reruns.RERUN_LIMIT:
            scope = exempt[2]
            self.log(
                f"ci-incident: head {head} 的重跑（run {exempt[0]} 第 {exempt[1]} 次尝试）撞上事故 "
                f"{exempt[2]}，不计数，再重跑一次"
            )
        self._incident_scope_cache[key] = scope
        return scope

    def _rerun_out_of_scope_failures(self, pr: int, incident: str | None = None) -> bool:
        """Rerun failed jobs once when every failed file is outside the diff.

        Wakes checks-failed when the failure touches the diff, when a file was
        already recorded, or when the logs, the diff, or a command cannot be
        read. Returns False only after the rerun commands succeed; the caller keeps
        waiting. A head with no rerun left (relay's or the lead's, reruns.py counts
        both) wakes with rerun-limit; each head is also recorded in
        ci_rerun_heads. Returns True, recording and rerunning nothing, while a
        failed job of the commit ran under a lit CI incident light (#1520).

        `incident` is the scope when this rerun follows one that ran into a CI
        incident (#1521): its records carry `incident: <scope>` and its files
        skip the repeat check, as rerun.py's manual reruns do.
        """
        head = str(self.state.get("head") or "")
        if not head:
            self._wake_checks_failed(pr, "no head")

        list_res = self.gh(
            [
                "run",
                "list",
                "--commit",
                head,
                "--limit",
                lead_reruns.RUN_LIST_LIMIT,
                "--json",
                "databaseId,conclusion,name,attempt",
            ]
        )
        if list_res.returncode != 0:
            self._wake_checks_failed(pr, "run list failed")
        try:
            runs = json.loads(list_res.stdout)
        except json.JSONDecodeError:
            self._wake_checks_failed(pr, "run list unreadable")
        if not isinstance(runs, list):
            self._wake_checks_failed(pr, "run list unreadable")

        failed_ids: list[int] = []
        attempts: dict[int, int] = {}
        for run in runs:
            if not isinstance(run, dict):
                self._wake_checks_failed(pr, "run list unreadable")
            if str(run.get("conclusion") or "").lower() != "failure":
                continue
            run_id = _workflow_run_id(run.get("databaseId"))
            if run_id is None:
                self._wake_checks_failed(pr, "run id unreadable")
            failed_ids.append(run_id)
            attempts[run_id] = lead_reruns.run_attempt_of(run)
        if not failed_ids:
            self._wake_checks_failed(pr, "no failed run")

        logs_by_run: list[tuple[int, str]] = []
        for run_id in failed_ids:
            log_res = self.gh(
                ["run", "view", str(run_id), "--log-failed"]
            )
            if log_res.returncode != 0:
                self._wake_checks_failed(pr, f"run view {run_id} failed")
            logs_by_run.append((run_id, log_res.stdout))

        tree_res = self.run_cmd(["git", "ls-tree", "-r", "--name-only", head])
        if tree_res.returncode != 0:
            self._wake_checks_failed(pr, "ls-tree failed")
        tracked = [line.strip() for line in tree_res.stdout.splitlines() if line.strip()]

        all_mentioned: list[str] = []
        per_run_failed: list[tuple[int, list[str]]] = []
        all_failed: list[str] = []
        for run_id, log in logs_by_run:
            for rel_path in tracked_paths_in_log(tracked, log):
                if rel_path not in all_mentioned:
                    all_mentioned.append(rel_path)
            failed = failed_paths_in_log(tracked, log)
            per_run_failed.append((run_id, failed))
            for rel_path in failed:
                if rel_path not in all_mentioned:
                    all_mentioned.append(rel_path)
                if rel_path not in all_failed:
                    all_failed.append(rel_path)

        diff_res = self.gh(["pr", "diff", str(pr), "--name-only"])
        if diff_res.returncode != 0:
            self._wake_checks_failed(pr, "diff failed")
        diff_files = {line.strip() for line in diff_res.stdout.splitlines() if line.strip()}
        in_diff = [rel_path for rel_path in all_mentioned if rel_path in diff_files]
        if in_diff:
            self._wake_checks_failed(pr, "diff contains " + ", ".join(in_diff))

        for run_id, failed in per_run_failed:
            if not failed:
                self._wake_checks_failed(pr, f"run {run_id} has no tracked file")

        # One budget per commit, shared with the lead's manual reruns (#1516).
        try:
            limit_used = lead_reruns.limit_used(
                head, self.coord_dir, self.gh, runs
            )
        except lead_reruns.RerunsError as exc:
            self._wake_checks_failed(pr, f"rerun count unreadable: {exc}")
        if limit_used:
            self.log(f"Rerun limit used up for PR #{pr} head {head}")
            self.wake("checks-failed", f"PR #{pr} rerun-limit")

        # The whole commit waits while one failed job ran under a lit light; a
        # partial rerun would use its only rerun while that job is still red.
        failed_runs = [(run_id, attempts.get(run_id, 1)) for run_id, _failed in per_run_failed]
        if self._hold_for_ci_incident(pr, head, failed_runs):
            return True

        recorded_at = datetime.now(timezone.utc).isoformat()
        entries: list[dict[str, Any]] = []
        for run_id, failed in per_run_failed:
            entry: dict[str, Any] = {
                "kind": "auto",
                "attempt": attempts.get(run_id, 1) + 1,
                "files": list(failed),
                "issue": self.issue,
                "pr": pr,
                "head": head,
                "run": run_id,
                "at": recorded_at,
            }
            if incident is not None:
                entry[lead_reruns.INCIDENT_KEY] = incident
            entries.append(entry)
        try:
            # After an incident the files were already recorded by the rerun
            # the incident spoiled; that is no repeat (#1521).
            decision, repeat_file = self._append_ci_reruns(
                [] if incident is not None else all_failed, entries
            )
        except OSError as exc:
            self._wake_checks_failed(pr, f"ci-reruns write failed: {exc}")
        if decision == "unreadable":
            self._wake_checks_failed(pr, "ci-reruns unreadable")
        if decision == "repeat":
            self.log(
                f"Out-of-scope failure already recorded for PR #{pr}: {repeat_file}"
            )
            self.wake("checks-failed", f"PR #{pr} repeat {repeat_file}")

        self._remember_ci_rerun(head)
        names = ", ".join(str(run_id) for run_id, _failed in per_run_failed)
        self.log(
            f"Rerunning failed jobs outside the PR diff on PR #{pr} head {head}: {names}"
        )
        for run_id, _failed in per_run_failed:
            rerun_res = self.gh(
                ["run", "rerun", str(run_id), "--failed"]
            )
            if rerun_res.returncode != 0:
                self._wake_checks_failed(pr, f"rerun {run_id} failed")
        self.log(f"Reran failed jobs for PR #{pr}; waiting for a newer result")
        return False

    @staticmethod
    def check_names(checks: list[Any]) -> list[str]:
        """Return the ordered, de-duplicated check names in a status rollup."""
        names: list[str] = []
        for check in checks:
            if not isinstance(check, dict):
                continue
            name = str(check.get("name") or check.get("context") or "").strip()
            if name and name not in names:
                names.append(name)
        return names

    def read_check_rollup_once(self, pr: int) -> tuple[list[Any], str]:
        """One read of the PR's status rollup: (checks, "") or ([], why it failed)."""
        try:
            res = self.gh(
                ["pr", "view", str(pr), "--json", "statusCheckRollup"]
            )
        except Exception as exc:
            self.log(f"Could not read configured checks for PR #{pr}: {exc}")
            return [], str(exc).strip() or "gh failed"
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or "gh failed"
            self.log(f"Could not read configured checks for PR #{pr}: {detail}")
            return [], detail
        try:
            checks = json.loads(res.stdout).get("statusCheckRollup", [])
        except Exception as exc:
            self.log(f"Could not parse configured checks for PR #{pr}: {exc}")
            return [], f"unparsable: {exc}"
        if not isinstance(checks, list):
            self.log(f"Configured checks for PR #{pr} were not a list")
            return [], "not a list"
        return checks, ""

    def read_check_rollup(self, pr: int) -> list[Any]:
        """Read the PR's status rollup and remember every check name seen on it.

        An unreadable rollup is read again once after CHECKS_REREAD_SECONDS (#818);
        only a second failure wakes the lead.
        """
        checks, why = self.read_check_rollup_once(pr)
        tried = "none"
        if why:
            self.log(
                f"SELF-HEAL: error checks retry PR #{pr} after {self.CHECKS_REREAD_SECONDS:g}s"
            )
            self.sleep(self.CHECKS_REREAD_SECONDS)
            checks, why = self.read_check_rollup_once(pr)
            tried = "reread"
        if why:
            self.wake(
                "error",
                f"checks read_check_rollup: PR #{pr} checks-unreadable ({why}) tried={tried}",
            )

        seen = self.state.get("seen_checks")
        if not isinstance(seen, list) or self.state.get("seen_checks_pr") != pr:
            seen = []
        merged = list(seen)
        for name in self.check_names(checks):
            if name not in merged:
                merged.append(name)
        if merged != self.state.get("seen_checks") or self.state.get(
            "seen_checks_pr"
        ) != pr:
            self.state["seen_checks"] = merged
            self.state["seen_checks_pr"] = pr
            self.save_state()
        return checks

    def _ci_wait_intervals(self) -> tuple[float, float, float]:
        """Return the probe wait, the failed-probe rollup wait, and the rollup fallback wait.

        Test timing (poll_interval < 10) shrinks all three to poll_interval, as
        the other waits do, so a probe-failure test still reads every round.
        """
        if self.poll_interval >= 10.0:
            return (
                CI_PROBE_INTERVAL,
                CI_PROBE_FAILED_ROLLUP_INTERVAL,
                CI_ROLLUP_FALLBACK_INTERVAL,
            )
        return self.poll_interval, self.poll_interval, self.poll_interval

    def _ci_probe_changed(self, head: str) -> tuple[bool, bool]:
        """Probe the head's check runs and commit status with conditional GETs.

        Returns (changed, failed). A 304 costs no quota and means no change;
        a 200 on either path means it moved; a path that gave no usable answer
        sets failed.
        """
        changed = False
        failed = False
        for suffix in ("check-runs?per_page=100", "status"):
            state, _body = self.github_conditional_get(
                f"repos/{{owner}}/{{repo}}/commits/{head}/{suffix}"
            )
            changed = changed or state == "changed"
            failed = failed or state == "failed"
        return changed, failed

    def wait_for_checks(self, pr: int, head: str) -> bool:
        """Block the merge until every configured check passes or the wait expires.

        When required_checks are configured in <coord_dir>/dispatch.json, an
        empty rollup or one missing any required check waits (pending) instead
        of passing. A check with conclusion SKIPPED only passes if its name is
        in skippable_checks; otherwise it fails immediately (waking checks-failed
        without rerun). When required_checks are not configured, an empty rollup
        passes.

        A check seen on this PR in any earlier read must be present and passing
        now; an empty or shortened rollup waits instead of passing. Between
        rollup reads, conditional probes on `head` decide whether the rollup may
        have moved (#807). A pass is taken only from a rollup read in the same
        round, never from an earlier one.

        Returns True when red checks came with a target that moved past `head`
        and the relay updated the branch (#1795): the PR head changed, so the
        caller judges the new head instead of merging this one. Returns False
        when every check passed.
        """
        try:
            required_checks, skippable_checks = self.read_dispatch_checks_config()
        except ValueError as exc:
            self.wake("error", f"checks wait_for_checks: {exc}")
        started = self.clock()
        missing_since: float | None = None
        last_missing: list[str] = []
        probe_wait, failed_wait, fallback_wait = self._ci_wait_intervals()
        incident = self.state.get(CI_INCIDENT_WAIT_KEY)
        if isinstance(incident, dict) and incident.get("head") != head:
            self._clear_ci_incident_wait(pr, "head 变了")
        last_read_at: float | None = None
        force_read = False
        last_checks: list[Any] = []
        while True:
            try:
                required_checks, skippable_checks = self.read_dispatch_checks_config()
            except ValueError as exc:
                self.wake("error", f"checks wait_for_checks: {exc}")
            changed, failed = self._ci_probe_changed(head)
            # A commit held by a CI incident light looks at the light and its
            # limit every round, not only when the rollup is due (#1520).
            incident_round = self._ci_incident_round(pr, head)
            if incident_round == "hold":
                # The wait is bounded by --ci-incident-max-wait, not by this loop's.
                started = self.clock()
            elif incident_round == "out":
                force_read = True
            now = self.clock()
            since_read = None if last_read_at is None else now - last_read_at
            due = (
                since_read is None
                or force_read
                or changed
                or (failed and since_read >= failed_wait)
                or since_read >= fallback_wait
            )
            if due:
                incident_scope: str | None = None
                checks = self.read_check_rollup(pr)
                last_checks = checks
                last_read_at = self.clock()
                force_read = False
                result = self.check_rollup_result(
                    checks,
                    required_checks=required_checks,
                    skippable_checks=skippable_checks,
                )
                if result == "failed":
                    unallowed_skipped: list[str] = []
                    if required_checks:
                        for check in self._selected_rollup_checks(checks):
                            if not isinstance(check, dict):
                                continue
                            c_name = str(
                                check.get("name")
                                or check.get("context")
                                or check.get("__typename")
                                or ""
                            ).strip()
                            c_conclusion = str(check.get("conclusion") or "").upper()
                            if c_conclusion == "SKIPPED" and c_name not in skippable_checks:
                                unallowed_skipped.append(c_name)

                    if unallowed_skipped:
                        self.wake(
                            "checks-failed",
                            f"PR #{pr} skipped {', '.join(unallowed_skipped)}",
                        )
                    elif (fix_wait := self._continue_fix_wait(pr, head)) != "none":
                        if fix_wait == "released":
                            return True
                        result = "pending"
                        # The wait is bounded by its own 24 hours, not by this loop's.
                        started = self.clock()
                    elif self._rerun_failure_is_stale(
                        checks,
                        required_checks=required_checks,
                        skippable_checks=skippable_checks,
                    ):
                        result = "pending"
                    elif self._update_after_red_checks(pr, head):
                        return True
                    elif self._start_fix_wait(pr, head):
                        result = "pending"
                        started = self.clock()
                    elif self._head_was_rerun() and (
                        incident_scope := self._rerun_incident_scope(pr, head)
                    ) is None:
                        # Same words as a used-up limit in _rerun_out_of_scope_failures (#2139).
                        self.log(f"Rerun limit used up for PR #{pr} head {head}")
                        self.wake("checks-failed", f"PR #{pr} rerun-limit")
                    else:
                        held = False
                        try:
                            if incident_scope is None:
                                held = self._rerun_out_of_scope_failures(pr)
                            else:
                                held = self._rerun_out_of_scope_failures(pr, incident_scope)
                        except OSError as exc:
                            self.log(f"Out-of-scope rerun failed for PR #{pr}: {exc}")
                            self.wake("checks-failed", f"PR #{pr}")
                        result = "pending"
                        if held:
                            # Waiting for a CI incident light: bounded by its own limit.
                            started = self.clock()
                        else:
                            # The rerun's own result must be read, not waited out.
                            force_read = True
                if result == "passed":
                    if isinstance(self.state.get("waiting_fix"), dict):
                        self.log(f"waiting_fix: PR #{pr} 检查已经绿了，不用再等")
                        self._end_fix_wait("green")
                    present = set(self.check_names(checks))
                    missing = [
                        name
                        for name in self.state.get("seen_checks", [])
                        if name not in present
                    ]
                    if not missing:
                        self._clear_ci_incident_wait(pr, "检查已经绿了")
                        return False
                    if missing_since is None:
                        missing_since = self.clock()
                    last_missing = missing
                    self.log(
                        f"Configured checks missing from rollup on PR #{pr}: "
                        f"{', '.join(missing)}"
                    )
                else:
                    # The wait restarts whenever a read is not a bare pass.
                    missing_since = None
                    last_missing = []

            now = self.clock()
            elapsed = now - started
            if missing_since is not None:
                missing_deadline = missing_since + self.missing_checks_wait
                # A limit that reaches the main-red limit or further keeps the
                # old wake text: whichever limit lands first still speaks.
                if (
                    missing_deadline < started + self.main_red_max_wait
                    and now >= missing_deadline
                ):
                    self.wake(
                        "checks-pending",
                        f"PR #{pr} seen-missing={', '.join(last_missing)}",
                    )
            if elapsed >= self.main_red_max_wait:
                if required_checks:
                    present = set(self.check_names(last_checks))
                    missing = [
                        name for name in required_checks if name not in present
                    ]
                    if missing:
                        self.wake(
                            "checks-pending",
                            f"PR #{pr} missing={', '.join(missing)}",
                        )
                self.wake("checks-pending", f"PR #{pr}")
            wait_for = max(0.0, min(probe_wait, self.main_red_max_wait - elapsed))
            incident = self.state.get(CI_INCIDENT_WAIT_KEY)
            incident_since = incident.get("since") if isinstance(incident, dict) else None
            if isinstance(incident_since, (int, float)) and not isinstance(incident_since, bool):
                wait_for = max(
                    0.0,
                    min(wait_for, incident_since + self.ci_incident_max_wait - now),
                )
            if missing_since is not None:
                wait_for = max(
                    0.0,
                    min(wait_for, missing_since + self.missing_checks_wait - now),
                )
            self.log(f"Configured checks pending on PR #{pr}, waiting...")
            self.sleep(wait_for)

    def close_merged_issue(self, pr: int) -> None:
        """Close an issue left open when its PR did not merge into the default branch."""
        try:
            state_res = self.gh(
                ["issue", "view", str(self.issue), "--json", "state"]
            )
        except Exception as exc:
            self.log(f"Issue close skipped: could not read #{self.issue} state: {exc}")
            return
        if state_res.returncode != 0:
            detail = state_res.stderr.strip() or state_res.stdout.strip() or "gh failed"
            self.log(f"Issue close skipped: could not read #{self.issue} state: {detail}")
            return
        try:
            issue_state = str(json.loads(state_res.stdout).get("state") or "").upper()
        except Exception as exc:
            self.log(f"Issue close skipped: could not parse #{self.issue} state: {exc}")
            return
        if issue_state != "OPEN":
            return
        try:
            close_res = self.gh(
                [
                    "issue",
                    "close",
                    str(self.issue),
                    "--comment",
                    f"Merged in PR #{pr}",
                ]
            )
        except Exception as exc:
            self.log(f"Issue close failed for #{self.issue}: {exc}")
            return
        if close_res.returncode != 0:
            detail = close_res.stderr.strip() or close_res.stdout.strip() or "gh failed"
            self.log(f"Issue close failed for #{self.issue}: {detail}")

    def spawn_target_ci_watcher(self, waiting_sha: str) -> None:
        """Spawn a detached process in the main repo checkout to monitor non-main CI."""
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--watch-target-ci",
            "--waiting-main-sha",
            waiting_sha,
            "--issue",
            str(self.issue),
            "--prefix",
            self.prefix,
            "--repo",
            str(self.repo),
            "--target",
            self.target,
            "--worktree-root",
            str(self.worktree_root),
            "--risk",
            self.risk,
            "--coord-dir",
            str(self.coord_dir),
            "--workspace",
            self.workspace,
            "--poll-interval",
            str(self.poll_interval),
            "--main-ci-poll-interval",
            str(self.main_ci_poll_interval),
            "--main-ci-max-wait",
            str(self.main_ci_max_wait),
        ]
        try:
            self.popen(
                cmd,
                cwd=str(self.repo),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            self.log(f"failed to spawn target CI watcher for {waiting_sha}: {exc}")
            return
        self.log(f"spawned target CI watcher for {self.target} ({waiting_sha})")

    def watch_target_ci(self, waiting_sha: str) -> None:
        """Monitor target branch push CI asynchronously without touching relay-<N>.json."""
        if not waiting_sha:
            self.log("watch_target_ci skipped: missing waiting_main_sha")
            return
        try:
            required_checks, skippable_checks = self.read_dispatch_checks_config()
        except ValueError as exc:
            self.log(f"dispatch.json read error in watch_target_ci: {exc}")
            return
        if not required_checks:
            self.log(f"watch_target_ci skipped for {waiting_sha}: no required_checks")
            return

        outcome, detail = self.wait_main_ci(waiting_sha, required_checks, skippable_checks)
        if outcome == "failed":
            woke = self.record_main_ci_failure(waiting_sha, detail or "check failed")
            marker = ci_red_marker_name(self.target)
            if woke:
                self.log(f"{marker} set for {waiting_sha}: {detail or 'check failed'}")
            else:
                self.log(f"{marker} already set for {waiting_sha}, no wake")
        elif outcome == "passed":
            self.clear_main_ci_red(waiting_sha)
        elif outcome == "cancelled":
            self.log(
                f"target CI for {self.target} ({waiting_sha}) was cancelled (preempted), not treated as red"
            )
        elif outcome == "timeout":
            self.log(f"target CI for {self.target} ({waiting_sha}) timed out, no wake")

    def finish_merged(
        self,
        pr: int,
        sha: str,
        final_line: str | None = None,
        *,
        target_sha: str | None = None,
    ) -> None:
        self.close_merged_issue(pr)
        self.log(f"MERGED SUCCESS: #{self.issue} PR #{pr} {sha}")
        stage_times = self.state.get("stage_times")
        if not isinstance(stage_times, dict):
            stage_times = {}
            self.state["stage_times"] = stage_times
        stage_times.setdefault("merged_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.run_cleanup()

        waiting_sha = target_sha or self.state.get("waiting_main_sha") or sha
        try:
            required_checks, skippable_checks = self.read_dispatch_checks_config()
        except ValueError as exc:
            self.log(f"dispatch.json read error in post_merge: {exc}")
            required_checks, skippable_checks = [], []

        if self.target != "main":
            self.record_delivery_stat(sha)
            self.record_test_defect_stats()
            self.save_state("merged")
            if required_checks:
                self.spawn_target_ci_watcher(waiting_sha)
            print(final_line or f"merged: #{self.issue} PR #{pr} {sha}", flush=True)
            sys.exit(0)

        if required_checks:
            outcome, detail = self.wait_main_ci(waiting_sha, required_checks, skippable_checks)
            if outcome == "failed":
                woke = self.record_main_ci_failure(waiting_sha, detail or "check failed")
                marker = ci_red_marker_name(self.target)
                if woke:
                    ci_wake_line = f"wake: {marker} {waiting_sha} {detail or 'check failed'}"
                    if final_line:
                        self.log(f"{marker} also set for {waiting_sha}")
                    else:
                        final_line = ci_wake_line
                else:
                    self.log(f"{marker} already set for {waiting_sha}, no wake")
            elif outcome == "passed":
                self.clear_main_ci_red(waiting_sha)
            elif outcome == "cancelled":
                self.log(f"main CI for {waiting_sha} was cancelled (preempted), not treated as red")
            elif outcome == "timeout":
                self.log(f"main CI for {waiting_sha} timed out, no wake")

        # Processes of just-closed windows usually exited during the main CI wait; collect what the first cleanup kept
        if required_checks:
            self.log("cleanup retry after main CI")
            self.run_cleanup()
        else:
            self.log("cleanup retry skipped: no main CI wait")

        self.record_delivery_stat(sha)
        self.record_test_defect_stats()
        self.save_state("merged")
        # Print the single final line; a first deploy failure replaces it with its wake line
        print(final_line or f"merged: #{self.issue} PR #{pr} {sha}", flush=True)
        sys.exit(0)

    def resume_woken(self) -> str:
        self.record_stage_time("resume")
        step = self.state.get("woken_from")
        if not step or step == "woken":
            if self.state.get("merged_sha"):
                step = "post_merge_check"
            elif self.state.get("reviewed_head"):
                step = "reviewed"
            elif self.state.get("pr") and self.state.get("head"):
                step = "implementer_done"
            else:
                step = "waiting_implementer"
        step = self.rereview_pushed_head(step)
        self.log(f"resume from woken ({step})")
        self.save_state(step)
        return step

    def rereview_pushed_head(self, step: str) -> str:
        """Drop a stale PASS when a restart finds a newly pushed PR head.

        A relay that is still running keeps its sha-mismatch wake unless
        step_merge finds that the new head contains the PASS head (#816), in
        which case step_merge calls this same conversion in its own process. A
        start that is already in reviewed, merging, or waiting_main_red does
        not come through here. Merge-equivalent heads and a merged PR stay on
        the step the caller already chose. This does not change failed_heads,
        round, or max_rounds; a later review of the new head is not a FAIL.
        """
        if step not in ("reviewed", "merging", "waiting_main_red", "waiting_fix"):
            return step
        reviewed_head = self.state.get("reviewed_head")
        pr = self.state.get("pr")
        if not reviewed_head or not pr:
            return step
        had_head = "head" in self.state
        previous_head = self.state.get("head")
        current_head, pr_state = self.current_pr_head_and_state(
            int(pr), str(reviewed_head)
        )

        def restore_head() -> None:
            if had_head:
                self.state["head"] = previous_head
            else:
                self.state.pop("head", None)

        if pr_state != "OPEN" or current_head == reviewed_head:
            restore_head()
            return step
        is_equiv, _reason = self.is_merge_equivalent(current_head, str(reviewed_head))
        if is_equiv:
            restore_head()
            return step
        superseded = self.state.get("superseded_reviewed_heads")
        if not isinstance(superseded, list):
            superseded = []
        superseded.append(reviewed_head)
        self.state["superseded_reviewed_heads"] = superseded
        self.state.pop("reviewed_head", None)
        self.state["head"] = current_head
        self.log(
            "resume: PR head "
            f"{current_head} differs from reviewed_head {reviewed_head}, re-review"
        )
        return "implementer_done"

    def report_already_merged(self) -> None:
        pr = self.state.get("pr")
        sha = self.state.get("merged_sha") or self.state.get("head") or ""
        print(f"relay: #{self.issue} already merged PR #{pr} {sha}", flush=True)
        sys.exit(0)

    def detect_429(self, text: str, agent_lines_only: bool = False) -> tuple[bool, str]:
        lines = text.splitlines()[-40:]
        for idx in range(len(lines) - 1, -1, -1):
            line = lines[idx]
            if agent_lines_only and not is_agent_ui_error_line(line):
                continue
            normalized = line.strip()
            warning_prefix = RE_WARNING_PREFIX.match(normalized)
            has_warning = warning_prefix is not None
            if warning_prefix:
                normalized = normalized[warning_prefix.end():].lstrip()
            normalized = RE_ERROR_PREFIX.sub("", normalized, count=1)

            if has_warning and RE_AGY_QUOTA.search(normalized):
                matched = line.strip()
                if idx + 1 < len(lines):
                    next_line = lines[idx + 1].strip()
                    if re.search(r"Resets in", next_line, re.IGNORECASE):
                        matched = f"{matched} {next_line}"
                return True, matched
            if (
                RE_429_TOO_MANY.search(normalized)
                or RE_429_RESOURCE.search(normalized)
                or RE_429_CLAUDE_LIMIT.search(normalized)
            ):
                return True, line.strip()
        return False, ""

    def detect_gemini_503(self, text: str) -> tuple[bool, str]:
        """Detect Gemini temporary error in the last 40 lines of pane text.

        Matches UNAVAILABLE (code 503), high traffic, No capacity (case-insensitive).
        Returns (has_error, matched_line).
        """
        lines = text.splitlines()[-40:]
        for line in reversed(lines):
            normalized = line.strip()
            if RE_GEMINI_503.search(normalized):
                return True, normalized
        return False, ""

    def has_new_non_503_output(self, pane_text: str, snapshot: str | None) -> bool:
        """Return whether new work output appeared after a retry nudge snapshot.

        A repeated 503 typically adds its own prompt echo, error ID, retry line,
        spinner, and terminal chrome. Those are not progress; a new work line
        is.
        """
        if snapshot is None:
            return False

        def clean_lines(text: str) -> list[str]:
            return [
                RE_ANSI_ESCAPE.sub("", line).strip()
                for line in text.splitlines()
                if RE_ANSI_ESCAPE.sub("", line).strip()
            ]

        lines = clean_lines(pane_text)
        snapshot_counts = Counter(clean_lines(snapshot))
        current_counts: Counter[str] = Counter()
        separator_indices = [
            i for i, line in enumerate(lines) if RE_PANE_DIVIDER.fullmatch(line)
        ]
        input_box_start = input_box_end = -1
        if len(separator_indices) >= 2:
            input_box_start, input_box_end = separator_indices[-2:]

        for index, line in enumerate(lines):
            current_counts[line] += 1
            if current_counts[line] <= snapshot_counts[line]:
                continue

            if RE_GEMINI_503.search(line) or RE_GEMINI_503_RETRY.search(line):
                continue
            if any(char.isalnum() for char in line) is False:
                continue
            if RE_PANE_SPINNER.fullmatch(line) or RE_PANE_STATUS.fullmatch(line):
                continue
            if RE_PANE_STATUS_BAR.fullmatch(line):
                continue
            if RE_503_NUDGE_ECHO.fullmatch(line):
                continue
            previous = lines[index - 1] if index > 0 else ""
            if RE_GEMINI_503_ERROR_ID.match(line) and (
                RE_GEMINI_503.search(previous)
                or RE_GEMINI_503_RETRY.search(previous)
            ):
                continue
            if input_box_start <= index <= input_box_end:
                continue
            return True
        return False

    def detect_worker_error(
        self, text: str, agent_lines_only: bool = False
    ) -> tuple[bool, str, str]:
        """Detect worker error features in the last 40 lines of pane text.
        Returns (has_error, last_error_line, feature_id).

        With `agent_lines_only`, only lines the agent UI printed as errors
        count (#863); a worker that is working or blocked uses it.
        """
        lines = text.splitlines()[-40:]
        for line in reversed(lines):
            normalized = line.strip()
            if agent_lines_only and not is_agent_ui_error_line(normalized):
                continue
            if (
                RE_GITHUB_RATE_LIMIT_TEXT.search(normalized)
                and RE_GITHUB_CONTEXT.search(normalized)
            ):
                continue
            for feature_id, pattern in ERROR_FEATURE_PATTERNS:
                if pattern.search(normalized):
                    return True, normalized, feature_id
        return False, "", ""

    def find_all_error_lines(self, text: str, agent_lines_only: bool = False) -> list[str]:
        """Return all matching error lines in text."""
        errors: list[str] = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            has_err, _, _ = self.detect_worker_error(s, agent_lines_only=agent_lines_only)
            if has_err or self.detect_429(s, agent_lines_only=agent_lines_only)[0]:
                errors.append(s)
        return errors

    def parse_reset_clock(self, value: str) -> datetime | None:
        """Turn a bare reset time such as `5:50pm` into the next such moment.

        Reviewers print "limit resets 5:50pm" instead of a duration, so the
        clock reading is resolved against the local zone and rolled forward
        when it has already passed today.
        """
        m = RE_CLOCK_TIME.fullmatch(value.strip())
        if not m:
            return None
        hour = int(m.group(1))
        minute = int(m.group(2)) if m.group(2) else 0
        is_pm = (m.group(3) or "").lower().startswith("p")
        if is_pm and hour != 12:
            hour += 12
        elif not is_pm and hour == 12:
            hour = 0
        local_zone = datetime.now().astimezone().tzinfo
        now_local = datetime.now(local_zone)
        reset_local = now_local.replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if reset_local <= now_local:
            reset_local += timedelta(days=1)
        return reset_local.astimezone(timezone.utc)

    def parse_resets_in(self, text: str) -> datetime | None:
        m = re.search(r"Resets\s+in\s+([^\r\n.]+)", text, re.IGNORECASE)
        if not m:
            clock = RE_CLOCK_RESET.search(text)
            if not clock:
                return None
            return self.parse_reset_clock(clock.group(1))
        duration_str = m.group(1)
        matches = re.findall(r"(\d+)\s*([dhms])", duration_str, re.IGNORECASE)
        if not matches:
            return None
        days = 0
        hours = 0
        minutes = 0
        seconds = 0
        for val_str, unit in matches:
            val = int(val_str)
            u = unit.lower()
            if u == "d":
                days += val
            elif u == "h":
                hours += val
            elif u == "m":
                minutes += val
            elif u == "s":
                seconds += val
        if days == 0 and hours == 0 and minutes == 0 and seconds == 0:
            return None
        return datetime.now(timezone.utc) + timedelta(
            days=days, hours=hours, minutes=minutes, seconds=seconds
        )

    def report_exhausted(
        self, agent: str, account: str, model: str, raw_line: str
    ) -> None:
        if not agent or not account:
            self.log("exhausted not recorded: worker info missing")
            return
        pool_script = self.find_script("pool.py")
        if not pool_script:
            self.log("pool.py not found, skipping exhausted recording")
            return
        report_agent = (
            "claude-code"
            if agent == "claude-code" or agent_kind(agent) == "claude"
            else agent
        )
        cmd = [
            sys.executable,
            str(pool_script),
            "exhausted",
            "--agent",
            report_agent,
            "--kind",
            "quota",
        ]
        if account:
            cmd.extend(["--account", str(account)])
        if model:
            cmd.extend(["--model", str(model)])
        clean_raw = redact(raw_line)
        match = ISO_REGEX.search(clean_raw)
        now = datetime.now(timezone.utc)
        if match:
            parsed_until = self.parse_iso_datetime(match.group(1))
            if parsed_until is not None and parsed_until > now:
                cmd.extend(["--until", match.group(1)])
            else:
                resets_dt = self.parse_resets_in(clean_raw)
                if resets_dt:
                    cmd.extend(["--until", resets_dt.strftime("%Y-%m-%dT%H:%M:%SZ")])
        else:
            resets_dt = self.parse_resets_in(clean_raw)
            if resets_dt:
                cmd.extend(["--until", resets_dt.strftime("%Y-%m-%dT%H:%M:%SZ")])
        if clean_raw:
            cmd.extend(["--raw", clean_raw])
        self.run_cmd(cmd)

    def next_suffix(self, curr: str) -> str:
        if not curr:
            return "b"
        return chr(ord(curr) + 1)

    def get_author_model(self) -> str:
        last = self.state.get("last_author_model")
        if last:
            return last
        workers = self.state.get("workers", {})
        fixer_m = workers.get("fixer", {}).get("model")
        if fixer_m:
            return fixer_m
        impl_m = workers.get("implement", {}).get("model")
        if impl_m:
            return impl_m
        return ""

    def pin_for(self, role: str) -> str | None:
        """Agent pinned for role. Review is never pinned; fixer falls back."""
        if role == "review":
            return None
        direct = self.pins.get(role)
        if direct:
            return direct
        if role == "fixer":
            return self.pins.get("implement") or None
        return None

    def pick_for(self, role: str) -> tuple[str, str] | None:
        """(key, AGENT[:LEVEL]) of the pick that applies to role. Fixer with no pick of its own uses implement's."""
        if role in self.picks:
            return role, self.picks[role]
        if role == "fixer" and "implement" in self.picks:
            return "implement", self.picks["implement"]
        return None

    def _append_pin(self, role: str, detail: str) -> str:
        pinned = self.pin_for(role)
        if not pinned:
            return detail
        suffix = f"pin={role}={pinned}"
        text = detail.strip()
        if text.endswith(suffix):
            return text
        if text:
            return f"{text} {suffix}"
        return suffix

    def _wake_pinned(self, role: str, reason: str, detail: str = "") -> None:
        if reason in _PINNED_WAKE_REASONS:
            detail = self._append_pin(role, detail)
        self.wake(reason, detail)

    def _wake_dispatch_failure(
        self,
        role: str,
        reason: str,
        detail: str,
        on_dispatch_failure: Callable[[str, str], tuple[str, str]] | None,
    ) -> None:
        if on_dispatch_failure:
            mapped_reason, mapped_detail = on_dispatch_failure(reason, detail)
            self._wake_pinned(role, mapped_reason, mapped_detail)
        self._wake_pinned(role, reason, detail)

    def _extend_dispatch_pin(self, cmd: list[str], role: str) -> None:
        pinned = self.pin_for(role)
        if pinned:
            cmd.extend(["--pin", f"{role}={pinned}"])

    def _extend_dispatch_pick(self, cmd: list[str], role: str) -> None:
        # A pin wins over a pick, so a pinned role gets no --pick.
        if self.pin_for(role):
            return
        picked = self.pick_for(role)
        if picked:
            key, value = picked
            cmd.extend(["--pick", f"{key}={value}"])

    def _reject_pin_mismatch(self, role: str, info: dict[str, str]) -> None:
        pinned = self.pin_for(role)
        # The pin may carry an effort after a colon; only the agent name is compared.
        if pinned and info.get("agent") != pinned.split(":", 1)[0]:
            self._wake_pinned(
                role,
                "no-start",
                f"pin mismatch role={role} pin={pinned} actual={info.get('agent', '')}",
            )

    def _maybe_log_pool_fallback(self, role: str, info: dict[str, str]) -> None:
        pool_reason = info.get("pool")
        if pool_reason in ("exhausted", "error", "missing"):
            logged = self.state.setdefault("pool_fallbacks", {})
            if not isinstance(logged, dict):
                logged = {}
                self.state["pool_fallbacks"] = logged
            role_reasons = logged.setdefault(role, [])
            if not isinstance(role_reasons, list):
                role_reasons = list(role_reasons)
                logged[role] = role_reasons
            if pool_reason not in role_reasons:
                role_reasons.append(pool_reason)
                self.save_state()
                msg = (
                    f"pool-fallback: issue={self.issue} role={role} "
                    f"agent={info.get('agent', '')} model={info.get('model', '')} "
                    f"reason={pool_reason}"
                )
                self.log(msg)
                print(msg, flush=True)

    def _handle_model_failure_retry(
        self,
        role: str,
        stdout: str,
        cmd: list[str],
        current_skipped: list[str],
        retries: int,
    ) -> bool:
        if retries >= self.dispatch_max_retries:
            return False
        line = stdout.strip().splitlines()[0] if stdout.strip() else ""
        m_acc = re.search(r"\baccount=([^\s]+)", line)
        m_agent = re.search(r"\bagent=([^\s]+)", line)
        acc = m_acc.group(1) if m_acc else ""
        agent = m_agent.group(1) if m_agent else ""
        if not (acc and acc != "none"):
            if not self.pin_for(role) and agent:
                if agent not in current_skipped:
                    current_skipped.append(agent)
                if "--skip" in cmd:
                    skip_idx = cmd.index("--skip")
                    cmd[skip_idx + 1] = ",".join(current_skipped)
                else:
                    cmd.extend(["--skip", ",".join(current_skipped)])
        self.log(
            f"dispatch model failure for role {role!r} "
            f"(attempt {retries}/{self.dispatch_max_retries}), "
            f"retrying immediately"
        )
        self.sleep(0)
        return True

    def _note_impl_switch(self, info: dict[str, str]) -> None:
        """Report when a test-writer or queued start's implementer is not the planned one."""
        if self.start not in ("test-writer", "queued-implement") or self.pin_for("implement"):
            return
        actual_agent = info.get("agent", "")
        actual_model = info.get("model", "")
        if actual_agent == self.impl_agent and actual_model == self.impl_model:
            return
        line = (
            f"impl-switch: issue={self.issue} "
            f"planned={self.impl_agent}/{self.impl_model} "
            f"actual={actual_agent}/{actual_model}"
        )
        self.log(line)
        print(line, flush=True)

    def queue_for_capacity(self, role: str, stdout: str, slept: float = 0.0) -> float | None:
        """Record one wait for the worker cap (#808).

        Returns None once the wait limit is spent. A capacity wait never uses the
        account-pool retry count.
        """
        line = stdout.strip().splitlines()[0]
        self._record_capacity_wait(role, line)
        if slept >= CAPACITY_WAIT_MAX:
            self.state.pop("capacity_wait", None)
            return None
        return None

    def _record_capacity_wait(self, role: str, line: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = self.state.get("capacity_wait")
        since = existing.get("since", now_iso) if isinstance(existing, dict) else now_iso
        self.state["capacity_wait"] = {"role": role, "since": since, "detail": line}
        fields = dict(re.findall(r"\b(rank|working)=(\S+)", line))
        key = (fields.get("rank", ""), fields.get("working", ""))
        now = time.monotonic()
        logged = self._capacity_logged
        if logged is None or logged[0] != key or now - logged[1] >= CAPACITY_LOG_INTERVAL:
            self.log(f"dispatch queued: {line}")
            self._capacity_logged = (key, now)
        self.save_state()

    def queue_for_github_quota(
        self, role: str, stdout: str, wait: dict[str, float] | None
    ) -> dict[str, float]:
        """Record one wait for GitHub's quota and sleep one interval (#891).

        A quota wait never uses the account-pool retry count or the capacity limit. It
        lasts until the quota resets plus a few minutes, at most GITHUB_RATE_LIMIT_WAKE_SECONDS,
        and then wakes `github-rate-limit` as a GitHub rate limit does.
        """
        line = stdout.strip().splitlines()[0]
        self._record_capacity_wait(role, line)
        if wait is None:
            wait = {"slept": 0.0, "limit": self._github_quota_wait_limit(line)}
        if wait["slept"] >= wait["limit"]:
            self.state.pop("capacity_wait", None)
            self.wake("github-rate-limit")
        self.sleep(self.github_quota_retry_interval)
        wait["slept"] += self.github_quota_retry_interval
        return wait

    def _github_quota_wait_limit(self, line: str) -> float:
        """How long a quota wait may last: the reset named in the line, plus a margin."""
        match = re.search(r"\bresets=(\S+)", line)
        if match is None:
            return GITHUB_RATE_LIMIT_WAKE_SECONDS
        try:
            reset = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return GITHUB_RATE_LIMIT_WAKE_SECONDS
        until_reset = reset.replace(tzinfo=timezone.utc).timestamp() - time.time()
        return min(
            max(until_reset, 0.0) + GITHUB_QUOTA_RESET_MARGIN,
            GITHUB_RATE_LIMIT_WAKE_SECONDS,
        )

    def close_unstarted_tab(self, tab_id: str | None, code: str) -> None:
        """Close the tab this dispatch just created when its worker never got the brief (#1004).

        Herdr keeps a worker's name while its startup dialog sits unanswered, so
        leaving that tab open makes the next dispatch fail with agent_name_taken.
        The close happens before the wake, which exits the relay.
        """
        if not tab_id or tab_id in self._unstarted_tabs_closed:
            return
        self._unstarted_tabs_closed.add(tab_id)
        try:
            closed = lead_cleanup.close_herdr_tab(tab_id, dry_run=False, quiet=True)
        except Exception as exc:
            self.log(f"failed to close unstarted tab {tab_id} after {code}: {exc}")
            return
        if closed:
            self.log(f"closed unstarted tab {tab_id} after {code}")
        else:
            self.log(f"failed to close unstarted tab {tab_id} after {code}")

    def _close_failed_unstarted_tab(
        self, tab_id: str | None, code: str, line: str
    ) -> None:
        """Close the tab only when the failure line says the worker never started.

        A failure after the prompt was accepted keeps the tab: that worker did
        receive the brief, and its tab is retired the usual way.
        """
        if tab_id and any(name in line for name in UNSTARTED_DISPATCH_CODES):
            self.close_unstarted_tab(tab_id, code)

    def dispatch_worker(
        self,
        role: str,
        name: str,
        pane: str,
        risk: str,
        prompt: str,
        skipped: list[str],
        on_dispatch_failure: Callable[[str, str], tuple[str, str]] | None = None,
        avoid_model: str | None = None,
        unstarted_tab_id: str | None = None,
        resume_session: str | None = None,
    ) -> dict[str, str]:
        roles_script = self.find_script("roles.py")
        if not roles_script:
            self._wake_dispatch_failure(
                role,
                "no-start",
                f"roles.py not found for {role}",
                on_dispatch_failure,
            )

        cmd = [
            sys.executable,
            str(roles_script),
            "dispatch",
            role,
            "--name",
            name,
            "--pane",
            pane,
            "--risk",
            risk,
            "--prompt",
            prompt,
        ]
        if getattr(self, "coord_dir", None) is not None:
            cmd.extend(["--coord-dir", str(self.coord_dir)])
        current_skipped = list(skipped)
        if current_skipped:
            cmd.extend(["--skip", ",".join(current_skipped)])
        target_avoid = avoid_model or (self.get_author_model() if role == "review" else None)
        if target_avoid:
            cmd.extend(["--avoid-model", target_avoid])
        self._extend_dispatch_pin(cmd, role)
        self._extend_dispatch_pick(cmd, role)
        resume_id = str(resume_session or "").strip()
        if resume_id:
            cmd.extend(["--resume", resume_id])

        retries = 0
        capacity_slept = 0.0
        capacity_line: str = ""
        quota_wait: dict[str, float] | None = None
        while retries < self.dispatch_max_retries:
            res = self.run_cmd(cmd)
            if res.returncode == 0:
                info = {}
                for part in res.stdout.strip().split():
                    if "=" in part:
                        k, v = part.split("=", 1)
                        info[k] = v
                self.state.pop("capacity_wait", None)
                self._reject_pin_mismatch(role, info)
                self.record_dispatched_at(role)
                self._maybe_log_pool_fallback(role, info)
                if role in ("implement", "fixer") and info.get("model"):
                    self.state["last_author_model"] = info["model"]
                return info
            if res.stdout.startswith("busy: capacity"):
                waited = self.queue_for_capacity(role, res.stdout, capacity_slept)
                if waited is None:
                    capacity_line = res.stdout.strip().splitlines()[0]
                    break
                capacity_slept = waited
                continue
            if res.stdout.startswith("busy: github-quota"):
                quota_wait = self.queue_for_github_quota(role, res.stdout, quota_wait)
                continue
            if res.stdout.startswith("exhausted:"):
                earliest = ""
                m = re.search(r"earliest=([^\s]+)", res.stdout)
                if m:
                    earliest = m.group(1)
                self._wake_dispatch_failure(
                    role, "exhausted", earliest, on_dispatch_failure
                )
            if res.stdout.startswith("failed: no available agent"):
                retries += 1
                if retries < self.dispatch_max_retries:
                    self.log(
                        f"dispatch failed: no available agent for role {role!r} "
                        f"(attempt {retries}/{self.dispatch_max_retries}), "
                        f"retrying in {self.dispatch_retry_interval:g}s"
                    )
                    self.sleep(self.dispatch_retry_interval)
                    continue
                # Out of attempts: fall through to the no-start wake below.
            elif res.returncode == 3 or res.stdout.startswith("busy:"):
                retries += 1
                self.log(
                    f"dispatch busy (attempt {retries}/{self.dispatch_max_retries}), retrying..."
                )
                if retries >= self.dispatch_max_retries:
                    break
                self.sleep(self.dispatch_retry_interval)
                continue
            if res.stdout.lstrip().startswith(("failed: model error", "failed: model mismatch")):
                retries += 1
                if self._handle_model_failure_retry(
                    role, res.stdout, cmd, current_skipped, retries
                ):
                    continue
                # Out of attempts: fall through to the no-start wake below.
            stdout_lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
            stderr_lines = [line.strip() for line in res.stderr.splitlines() if line.strip()]
            if stdout_lines:
                detail = stdout_lines[0]
            elif stderr_lines:
                detail = stderr_lines[-1]
            else:
                detail = f"exit code {res.returncode}"
            if on_dispatch_failure:
                mapped_reason, mapped_detail = on_dispatch_failure(
                    "no-start", redact(detail)[:200]
                )
                self._close_failed_unstarted_tab(
                    unstarted_tab_id,
                    mapped_reason,
                    f"{mapped_reason if mapped_reason != 'no-start' else ''} "
                    f"{mapped_detail} {detail}",
                )
                self._wake_pinned(role, mapped_reason, mapped_detail)
            self._close_failed_unstarted_tab(
                unstarted_tab_id, "no-start", f"no-start {detail}"
            )
            self._wake_pinned(role, "no-start", f"{role} {redact(detail)[:200]}")
        if capacity_line:
            detail = f"capacity guard line: {capacity_line}"
            if on_dispatch_failure:
                self._close_failed_unstarted_tab(unstarted_tab_id, "busy", detail)
                self.wake(*on_dispatch_failure("busy", detail))
            self._close_failed_unstarted_tab(unstarted_tab_id, "busy", detail)
            self.wake("busy", detail)
        if on_dispatch_failure:
            self.wake(*on_dispatch_failure("busy", ""))
        self.wake("busy")
        return {}

    def _uses_hc_backend(self) -> bool:
        ws = (self.workspace or "").strip()
        if re.fullmatch(r"w[0-9]+", ws) and not os.environ.get("HC_TERMINAL_ID"):
            return False
        if ws and ws != "default":
            return terminal.backend(terminal.Place(project=ws)) == "hc"
        return terminal.backend() == "hc"

    def _dispatch_worker_with_tab(
        self,
        role: str,
        name: str,
        cwd: Path,
        risk: str,
        prompt: str,
        skipped: list[str],
        *,
        create_tab: Callable[[], tuple[str, str]],
        on_dispatch_failure: Callable[[str, str], tuple[str, str]] | None = None,
        resume_session: str | None = None,
    ) -> tuple[dict[str, str], str, str]:
        if self._uses_hc_backend():
            started_info = self.dispatch_worker_new_tab(
                role,
                name,
                cwd,
                risk,
                prompt,
                skipped,
                on_dispatch_failure=on_dispatch_failure,
                resume_session=resume_session,
            )
            return started_info, started_info.get("pane", ""), started_info.get("tab_id", "")
        pane, tab_id = create_tab()
        started_info = self.dispatch_worker(
            role,
            name,
            pane,
            risk,
            prompt,
            skipped,
            on_dispatch_failure=on_dispatch_failure,
            unstarted_tab_id=tab_id or None,
            resume_session=resume_session,
        )
        return started_info, pane, tab_id

    def dispatch_worker_new_tab(
        self,
        role: str,
        name: str,
        cwd: Path,
        risk: str,
        prompt: str,
        skipped: list[str],
        on_dispatch_failure: Callable[[str, str], tuple[str, str]] | None = None,
        avoid_model: str | None = None,
        resume_session: str | None = None,
    ) -> dict[str, str]:
        """Dispatch a replacement worker through roles.py's own tab naming."""
        roles_script = self.find_script("roles.py")
        if not roles_script:
            self._wake_dispatch_failure(
                role,
                "no-start",
                f"roles.py not found for {role}",
                on_dispatch_failure,
            )

        role_letter = ""
        table_override = os.environ.get("LEAD_ROLES_DEFAULT_TABLE", "").strip()
        roles_table = (
            Path(table_override)
            if table_override
            else Path(__file__).resolve().parent.parent / "roles.json"
        )
        try:
            table_data = json.loads(roles_table.read_text(encoding="utf-8"))
            role_letter = str(
                table_data.get("roles", {}).get(role, {}).get("letter") or ""
            )
        except (OSError, json.JSONDecodeError, AttributeError):
            role_letter = ""
        tab_suffix = ""
        worker_match = re.fullmatch(
            rf"{re.escape(self.prefix)}-[a-z](\d+)([a-z]*)", name
        )
        if role_letter:
            role_match = re.fullmatch(
                rf"{re.escape(self.prefix)}-{re.escape(role_letter)}(\d+)([a-z]*)",
                name,
            )
            if role_match and role_match.group(1) == str(self.issue):
                tab_suffix = f"{role_match.group(1)}{role_match.group(2)}"
        if not role_letter and worker_match and worker_match.group(1) == str(self.issue):
            tab_suffix = f"{worker_match.group(1)}{worker_match.group(2)}"
        cmd = [
            sys.executable,
            str(roles_script),
            "dispatch",
            role,
            "--new-tab",
            "--prefix",
            self.prefix,
            "--cwd",
            str(cwd),
            "--risk",
            risk,
            "--prompt",
            prompt,
        ]
        if tab_suffix:
            cmd.extend(["--tag", tab_suffix])
        else:
            cmd.extend(["--issue", str(self.issue)])
        if getattr(self, "coord_dir", None) is not None:
            cmd.extend(["--coord-dir", str(self.coord_dir)])
        current_skipped = list(skipped)
        if current_skipped:
            cmd.extend(["--skip", ",".join(current_skipped)])
        target_avoid = avoid_model or (self.get_author_model() if role == "review" else None)
        if target_avoid:
            cmd.extend(["--avoid-model", target_avoid])
        self._extend_dispatch_pin(cmd, role)
        self._extend_dispatch_pick(cmd, role)
        resume_id = str(resume_session or "").strip()
        if resume_id:
            cmd.extend(["--resume", resume_id])

        retries = 0
        capacity_slept = 0.0
        capacity_line: str = ""
        quota_wait: dict[str, float] | None = None
        while retries < self.dispatch_max_retries:
            res = self.run_cmd(cmd)
            if res.returncode == 0:
                info: dict[str, str] = {}
                for part in res.stdout.strip().splitlines():
                    tokens = part.split()
                    if not tokens:
                        continue
                    if tokens[0] == "tab:" and len(tokens) >= 4:
                        info["tab_id"] = tokens[1]
                        info["pane"] = tokens[3]
                        continue
                    for token in tokens:
                        if "=" in token:
                            key, value = token.split("=", 1)
                            info.setdefault(key, value)
                self.state.pop("capacity_wait", None)
                self._reject_pin_mismatch(role, info)
                self.record_dispatched_at(role)
                self._maybe_log_pool_fallback(role, info)
                if role in ("implement", "fixer") and info.get("model"):
                    self.state["last_author_model"] = info["model"]
                return info
            if res.stdout.startswith("busy: capacity"):
                waited = self.queue_for_capacity(role, res.stdout, capacity_slept)
                if waited is None:
                    capacity_line = res.stdout.strip().splitlines()[0]
                    break
                capacity_slept = waited
                continue
            if res.stdout.startswith("busy: github-quota"):
                quota_wait = self.queue_for_github_quota(role, res.stdout, quota_wait)
                continue
            if res.stdout.startswith("exhausted:"):
                earliest = ""
                match = re.search(r"earliest=([^\s]+)", res.stdout)
                if match:
                    earliest = match.group(1)
                self._wake_dispatch_failure(
                    role, "exhausted", earliest, on_dispatch_failure
                )
            if res.stdout.startswith("failed: no available agent"):
                retries += 1
                if retries < self.dispatch_max_retries:
                    self.log(
                        f"dispatch failed: no available agent for role {role!r} "
                        f"(attempt {retries}/{self.dispatch_max_retries}), "
                        f"retrying in {self.dispatch_retry_interval:g}s"
                    )
                    self.sleep(self.dispatch_retry_interval)
                    continue
                # Out of attempts: fall through to the no-start wake below.
            elif res.returncode == 3 or res.stdout.startswith("busy:"):
                retries += 1
                self.log(
                    f"dispatch busy (attempt {retries}/{self.dispatch_max_retries}), retrying..."
                )
                if retries >= self.dispatch_max_retries:
                    break
                self.sleep(self.dispatch_retry_interval)
                continue
            if res.stdout.lstrip().startswith(("failed: model error", "failed: model mismatch")):
                retries += 1
                if self._handle_model_failure_retry(
                    role, res.stdout, cmd, current_skipped, retries
                ):
                    continue
                # Out of attempts: fall through to the no-start wake below.
            detail = (
                res.stdout.strip().splitlines()[0]
                if res.stdout.strip()
                else res.stderr.strip().splitlines()[-1]
                if res.stderr.strip()
                else f"exit code {res.returncode}"
            )
            if on_dispatch_failure:
                mapped_reason, mapped_detail = on_dispatch_failure(
                    "no-start", redact(detail)[:200]
                )
                self._wake_pinned(role, mapped_reason, mapped_detail)
            self._wake_pinned(role, "no-start", f"{role} {redact(detail)[:200]}")
        if capacity_line:
            detail = f"capacity guard line: {capacity_line}"
            if on_dispatch_failure:
                self.wake(*on_dispatch_failure("busy", detail))
            self.wake("busy", detail)
        if on_dispatch_failure:
            self.wake(*on_dispatch_failure("busy", ""))
        self.wake("busy")
        return {}

    def redispatch_worker(
        self,
        role: str,
        reason: str = "capacity",
        avoid_model: str | None = None,
        error_line: str = "",
    ) -> str:
        """Redispatch a worker to a replacement in a new tab with RESUME=yes in the same worktree."""
        is_tw_fixer = self._is_test_writer_fixer(role)
        dispatch_role = "test-writer" if is_tw_fixer else role
        worker = self.state.get("workers", {}).get(role, {})
        worker_name = worker.get("name") or (
            f"{self.prefix}-x{self.issue}" if role == "implement"
            else f"{self.prefix}-f{self.issue}" if role == "fixer"
            else f"{self.prefix}-t{self.issue}" if role == "test-writer"
            else f"{self.prefix}-m{self.issue}" if role == "merge-main"
            else f"{self.prefix}-{role[:1]}{self.issue}"
        )
        old_agent = worker.get("agent", "")
        old_model = worker.get("model", "")
        old_account = worker.get("account", "")
        is_pool_worker = bool(old_account and old_account != "none")
        branch = f"issue-{self.issue}"
        default_wt = (
            self.worktree_root / f"{self.prefix}-m{self.issue}"
            if role == "merge-main"
            else self.worktree_root / f"{self.prefix}-x{self.issue}"
        )
        worktree = Path(worker.get("worktree", default_wt))
        role_risk = (
            "high"
            if dispatch_role == "test-writer"
            else (worker.get("risk") or self.risk)
        )
        pinned = self.pin_for(dispatch_role)
        if reason == "quota" and pinned and not is_pool_worker:
            self._wake_pinned(
                dispatch_role,
                "exhausted",
                f"issue={self.issue} role={dispatch_role} agent={worker_name} "
                f"reason={reason} line={error_line[:200]}",
            )

        # Self-heal replacements have their own once-per-role count (self_heal),
        # so they neither use nor consume the quota and capacity budget.
        if reason not in SELF_HEAL_REDISPATCH_REASONS:
            if reason == "quota" and is_pool_worker:
                pool_counts: dict[str, Any] = self.state.setdefault("pool_switches", {})
                switches = int(pool_counts.get(role, 0) or 0)
                if switches >= POOL_SWITCH_MAX:
                    self._wake_pinned(
                        dispatch_role,
                        "exhausted",
                        f"issue={self.issue} role={dispatch_role} agent={worker_name} pool_switches={switches} "
                        f"reason={reason} line={error_line[:200]}",
                    )
                pool_counts[role] = switches + 1
                self.save_state()
            else:
                auto_counts: dict[str, Any] = self.state.setdefault("auto_redispatches", {})
                redispatched = int(auto_counts.get(role, 0) or 0)
                if redispatched >= MAX_AUTO_REDISPATCHES:
                    self._wake_pinned(
                        dispatch_role,
                        "exhausted",
                        f"issue={self.issue} role={dispatch_role} agent={worker_name} redispatched={redispatched} "
                        f"reason={reason} line={error_line[:200]}",
                    )
                auto_counts[role] = redispatched + 1
                self.save_state()

        # A static agent (no account pool) that just hit quota is skipped so
        # roles.py does not pick the same agent again. Pool workers keep their
        # agent: the pool has already recorded the exhausted account.
        # A pin keeps that agent: do not skip it and do not avoid its model.
        skipped: list[str] = []
        avoid_model_arg: str | None = None
        if not pinned:
            if reason == "quota" and old_agent and not is_pool_worker:
                skipped = [old_agent]
            if reason in SELF_HEAL_REDISPATCH_REASONS and old_agent:
                skipped = [old_agent]
            if reason == "capacity":
                avoid_model_arg = avoid_model or old_model or None

        self.log(
            f"redispatch_worker [{role}->{dispatch_role}]: worker {worker_name} stopped ({reason}), "
            f"closing tab and redispatching (avoid_model={avoid_model_arg})"
        )
        # The stopped worker is the active role and its replacement continues
        # in the same worktree, so neither gate applies here.
        self._close_worker_tab_status(worker_name, check_active=False, check_dirty=False)

        if is_tw_fixer:
            prompt = self._fixer_test_writer_prompt(
                worktree=worktree,
                allowed_test_files=self._allowed_test_files_for_fixer(role),
                pr_value=self._repair_pr_link(),
            )
        else:
            brief_path = self.get_brief_path(role)
            pr = self.state.get("pr")
            pr_part = (
                f" PR=https://github.com/{self.get_repo_name_with_owner()}/pull/{pr}."
                if pr
                else "."
            )
            prompt = (
                f"Read and follow {brief_path} exactly. "
                f"Parameters: ISSUE={self.issue} BRANCH={branch} WORKTREE={worktree} TARGET={self.target} RESUME=yes{pr_part}"
            )

        def on_fail(fail_reason: str, detail: str) -> tuple[str, str]:
            if fail_reason == "exhausted":
                return ("exhausted", detail)
            return (
                "worker-error",
                f"issue={self.issue} role={dispatch_role} agent={worker_name} line={error_line[:200]}",
            )

        info = self.dispatch_worker_new_tab(
            dispatch_role,
            worker_name,
            worktree,
            role_risk,
            prompt,
            skipped,
            on_dispatch_failure=on_fail,
            avoid_model=avoid_model_arg,
        )
        if not info or not info.get("pane"):
            self._wake_pinned(
                dispatch_role,
                "worker-error",
                f"issue={self.issue} role={dispatch_role} agent={worker_name} line={error_line[:200]}",
            )
        actual_name = info.get("name") or worker_name
        new_pane = info.get("pane") or ""

        extra_fields: dict[str, Any] = {}
        if is_tw_fixer:
            extra_fields["as"] = "test-writer"
            allowed_files = self._allowed_test_files_for_fixer(role)
            if allowed_files:
                extra_fields["allowed_test_files"] = allowed_files
        rec = worker_record(
            info,
            name=actual_name,
            pane=new_pane,
            tab_id=info.get("tab_id", ""),
            worktree=str(worktree),
            risk=role_risk,
            **extra_fields,
        )
        workers = self.state.setdefault("workers", {})
        if is_tw_fixer:
            workers["fixer"] = dict(rec)
            workers["implement"] = dict(rec)
            workers["test-writer"] = worker_record(
                info,
                name=actual_name,
                pane=new_pane,
                tab_id=info.get("tab_id", ""),
                worktree=str(worktree),
                risk=role_risk,
            )
            if info.get("model"):
                self.state["last_author_model"] = info["model"]
            self.record_dispatched_at("fixer")
            self.record_dispatched_at("implement")
        else:
            workers[role] = rec
        step_map = {
            "implement": (
                "waiting_fixer"
                if (is_tw_fixer or self.state.get("step") == "waiting_fixer")
                else "waiting_implementer"
            ),
            "test-writer": "waiting_test_writer",
            "fixer": "waiting_fixer",
            "merge-main": "waiting_merge_main",
        }
        self._pop_quota_wait(role)
        self.save_state(step_map.get(role, f"waiting_{role}"))
        self.log(
            f"{role} redispatched ({dispatch_role}): agent={info.get('agent')} account={info.get('account')} model={info.get('model')} pane={new_pane}"
        )
        return new_pane

    def redispatch_implementer_503(self, impl_name: str, error_line: str) -> str:
        """Backward-compatible wrapper for redispatch_worker."""
        return self.redispatch_worker("implement", "capacity", error_line=error_line)

    def record_merge_main_worker(self, mm_name: str, mm_worktree: Path) -> str | None:
        """Record the merge-main worker that already holds its name, then save state.

        A pane that cannot be resolved is recorded as "" so the record stays valid.
        """
        mm_pane = self.resolve_worker_pane("merge-main", mm_name)[0]
        workers = self.state.setdefault("workers", {})
        if not isinstance(workers, dict):
            workers = {}
            self.state["workers"] = workers
        mm_info = workers.setdefault("merge-main", {})
        if not isinstance(mm_info, dict):
            mm_info = {}
            workers["merge-main"] = mm_info
        mm_info["name"] = mm_name
        mm_info["pane"] = mm_pane if isinstance(mm_pane, str) else ""
        mm_info["worktree"] = str(mm_worktree)
        self.save_state("waiting_merge_main")
        return mm_pane

    def _update_worker_pane(self, role: str, resolved_pane: str) -> None:
        workers = self.state.setdefault("workers", {})
        if not isinstance(workers, dict):
            workers = {}
            self.state["workers"] = workers
        worker_dict = workers.setdefault(role, {})
        if not isinstance(worker_dict, dict):
            worker_dict = {}
            workers[role] = worker_dict
        if worker_dict.get("pane") != resolved_pane:
            worker_dict["pane"] = resolved_pane
            self.save_state()

    def is_agy_swap_worker(self, role: str) -> bool:
        """Return whether *role*'s recorded worker runs agy via agy-swap-run."""
        worker = self.state.get("workers", {}).get(role, {})
        if not isinstance(worker, dict):
            return False
        agent = str(worker.get("agent") or "")
        if not agent:
            return False
        return agent_kind(agent) == "agy" and agent_launcher(agent) == "agy-swap-run"

    def _probe_pane_agy(self, pane_id: str) -> terminal.TermInfo | None:
        """Return the live agy terminal occupying *pane_id*, or None."""
        try:
            term = terminal.get(pane_id)
        except terminal.TerminalError:
            return None
        if term is None or not self._term_here(term) or term.kind != "agy":
            return None
        return term

    def _answer_trust_after_reclaim(
        self, role: str, name: str, pane_id: str, term: terminal.TermInfo
    ) -> None:
        """Answer a folder-trust dialog shown by the restarted agy, if any."""
        pane_text = self.get_pane_content(pane_id=pane_id, name=name)
        if not pane_text or not screen.find_trust_folder_dialog(pane_text):
            return
        worker = self.state.get("workers", {}).get(role, {})
        worktree = (
            str(worker.get("worktree") or "") if isinstance(worker, dict) else ""
        ) or str(term.pane_cwd or "")
        if not worktree:
            default_wt = (
                self.worktree_root / f"{self.prefix}-m{self.issue}"
                if role == "merge-main"
                else self.worktree_root / f"{self.prefix}-x{self.issue}"
            )
            worktree = str(default_wt)
        ok, _ = lead_roles.answer_folder_trust(name, worktree, pane_text)
        if ok:
            self.log(
                f"wait_for_conclusion [{role}]: answered folder trust dialog for {name} after agy-swap hop"
            )

    def reclaim_agy_swap_worker(self, role: str, name: str, pane: str | None) -> bool:
        """Wait up to AGY_SWAP_HOP_GRACE for a new agy in *pane* and rename it to *name*."""
        worker = self.state.get("workers", {}).get(role, {})
        pane_id = pane or (str(worker.get("pane") or "") if isinstance(worker, dict) else "")
        if not pane_id:
            return False

        deadline = self.clock() + AGY_SWAP_HOP_GRACE
        while True:
            term = self._probe_pane_agy(pane_id)
            if term is not None:
                renamed = False
                alias_unsupported = False
                try:
                    terminal.set_alias(pane_id, name)
                    renamed = True
                except terminal.TerminalError as err:
                    if err.kind == "unsupported":
                        renamed = True
                        alias_unsupported = True
                    else:
                        self.log(f"reclaim_agy_swap_worker: rename {pane_id} to {name} failed: {err}")
                if renamed:
                    resolved_pane = str(term.ref or pane_id)
                    if alias_unsupported:
                        self.log(f"worker {name} re-claimed in place after agy-swap hop on {pane_id}")
                        trust_target = name if term.name == name else resolved_pane
                    else:
                        self.log(f"worker {name} re-claimed after agy-swap hop on {pane_id}")
                        trust_target = name
                    self._update_worker_pane(role, resolved_pane)
                    self._worker_agent_kinds.pop(name, None)
                    self._answer_trust_after_reclaim(role, trust_target, resolved_pane, term)
                    return True
            now = self.clock()
            remaining = deadline - now
            if remaining <= 0:
                return False
            self.sleep(min(AGY_SWAP_HOP_PROBE_INTERVAL, remaining))

    def resolve_worker_pane(self, role: str, name: str) -> tuple[str | None, str]:
        """Resolves (pane_id, wake_detail) for a worker.

        Queries `terminal.get(name)` first to find its current pane.
        If found:
          - if different from state workers.<role>.pane (or if pane not set),
            updates workers.<role>.pane and saves state.
          - returns (resolved_pane, resolved_pane).
        If terminal get fails or has no ref:
          - falls back to state's workers.<role>.pane if present, returning (pane_id, pane_id).
          - otherwise returns (None, name).
        """
        resolved_pane = None
        try:
            term = terminal.get(name)
        except terminal.TerminalError:
            term = None
        if term is not None:
            resolved_pane = term.ref

        if resolved_pane:
            self._update_worker_pane(role, resolved_pane)
            return resolved_pane, resolved_pane

        worker_info = self.state.get("workers", {}).get(role, {})
        pane_id = worker_info.get("pane") if isinstance(worker_info, dict) else None
        if pane_id:
            return pane_id, pane_id

        return None, name

    def worker_status(self, name: str) -> tuple[bool, str, int | None]:
        """Return whether a worker is alive, its status, and completion sequence."""
        try:
            term = terminal.get(name)
        except terminal.TerminalError:
            return False, "", None
        if term is None:
            return False, "", None
        if term.status == "unknown" and re.fullmatch(r"t[a-z]*[0-9][0-9a-z]*", term.ref or ""):
            try:
                proc = terminal.processes(term.ref)
            except terminal.TerminalError as err:
                if err.kind == "gone":
                    return False, "", None
            else:
                if proc.shell_pid is None and not proc.foreground:
                    return False, "", None
        return True, term.status, term.completion_seq

    def worker_alive(self, name: str) -> bool:
        alive, _, _ = self.worker_status(name)
        return alive

    def get_pane_content(self, pane_id: str | None = None, name: str | None = None) -> str:
        if pane_id:
            target = pane_id
            read_kwargs: dict[str, Any] = {"source": "recent"}
        elif name:
            target = name
            read_kwargs = {"source": "recent-unwrapped", "lines": 200}
        else:
            return ""
        try:
            text = terminal.read(target, **read_kwargs)
        except terminal.TerminalError as exc:
            self.log(f"READ {target}: failed ({exc.kind})")
            return ""
        text_bytes = len(text.encode("utf-8"))
        text_lines = len(text.splitlines())
        self.log(f"READ {target}: {text_bytes} bytes, {text_lines} lines")
        return text

    def _term_here(self, term: terminal.TermInfo) -> bool:
        """Return whether *term* belongs to this relay's workspace."""
        try:
            place = terminal.place_name(self.workspace)
        except terminal.TerminalError:
            return False
        if place is None:
            return False
        return term.project == place

    def worker_tab_id(self, name: str) -> str | None:
        """Return the recorded or discovered Herdr tab id for a worker."""
        workers = self.state.get("workers", {})
        if isinstance(workers, dict):
            recorded_tabs = [
                str(info["tab_id"])
                for info in workers.values()
                if isinstance(info, dict) and info.get("name") == name and info.get("tab_id")
            ]
            if recorded_tabs:
                try:
                    terms = terminal.list_terms()
                except terminal.TerminalError:
                    terms = None
                if terms is not None:
                    for tab_id in recorded_tabs:
                        if any(t.group == tab_id and self._term_here(t) for t in terms):
                            return tab_id

        try:
            term = terminal.get(name)
        except terminal.TerminalError:
            term = None
        if term is not None:
            if not self._term_here(term):
                return None
            if term.group:
                return term.group

        try:
            terms = terminal.list_terms()
        except terminal.TerminalError:
            terms = None
        if terms is not None:
            for term in terms:
                if term.group_name == name and self._term_here(term) and term.group:
                    return term.group
        return None

    def _record_worker_session(self, name: str, session_id: str) -> None:
        """Persist a worker's Claude session ID onto any matching worker record."""
        if not session_id:
            return
        workers = self.state.get("workers")
        if not isinstance(workers, dict):
            return
        updated = False
        for info in workers.values():
            if isinstance(info, dict) and info.get("name") == name:
                if info.get("session_id") != session_id:
                    info["session_id"] = session_id
                    updated = True
        if updated:
            self.save_state()

    def _is_active_role_worker(self, name: str) -> bool:
        """Return whether *name* identifies the worker this relay is currently waiting on."""
        role = self._active_role
        if not role:
            return False
        workers = self.state.get("workers", {})
        if isinstance(workers, dict):
            info = workers.get(role)
            if isinstance(info, dict) and info.get("name") == name:
                return True
        role_letters = {
            "test-writer": "t",
            "implement": "x",
            "fixer": "f",
            "review": "r",
            "merge-main": "m",
        }
        letter = role_letters.get(role)
        if not letter:
            return False
        expected = f"{self.prefix}-{letter}{self.issue}"
        if name == expected:
            return True
        if name.startswith(expected):
            return name[len(expected):].isalpha()
        return False

    def _worker_worktrees(self, name: str, pane_cwd: str | None) -> list[Path]:
        """Collect deduplicated git worktree paths associated with *name*."""
        raw_paths: list[str] = []
        workers = self.state.get("workers", {})
        if isinstance(workers, dict):
            for info in workers.values():
                if isinstance(info, dict) and info.get("name") == name:
                    wt = str(info.get("worktree") or "").strip()
                    if wt:
                        raw_paths.append(wt)
        cwd = str(pane_cwd or "").strip()
        if cwd:
            raw_paths.append(cwd)

        worktrees: list[Path] = []
        seen: set[str] = set()
        for raw in raw_paths:
            path = Path(raw)
            if not path.is_dir():
                continue
            try:
                key = str(path.resolve())
            except OSError:
                key = os.path.abspath(raw)
            if key in seen:
                continue
            seen.add(key)
            git_dir = self.run_cmd(["git", "-C", str(path), "rev-parse", "--git-dir"])
            if git_dir.returncode == 0:
                worktrees.append(path)
        return worktrees

    def _worktree_has_unpushed_changes(self, worktree: Path) -> tuple[bool, str]:
        """Return (True, reason) if *worktree* has uncommitted changes or unpushed commits.

        Merge commits on a detached HEAD do not count as unpushed changes,
        because reviewers create a trial merge of the target branch there.
        """
        status_res = self.run_cmd(["git", "-C", str(worktree), "status", "--porcelain"])
        if status_res.returncode != 0:
            return True, "git status check failed"
        if status_res.stdout.strip():
            return True, "uncommitted changes"

        head_res = self.run_cmd(["git", "-C", str(worktree), "rev-parse", "--abbrev-ref", "HEAD"])
        if head_res.returncode != 0:
            return True, "git HEAD check failed"
        branch = head_res.stdout.strip()
        head_spec = branch if (branch and branch != "HEAD") else "HEAD"
        if head_spec != "HEAD":
            for ref in (f"origin/{head_spec}", f"origin/{self.target}"):
                if (
                    self.run_cmd(["git", "-C", str(worktree), "rev-parse", "--verify", f"refs/remotes/{ref}"]).returncode
                    == 0
                ):
                    cnt_res = self.run_cmd(["git", "-C", str(worktree), "rev-list", "--count", f"{ref}..{head_spec}"])
                    if cnt_res.returncode != 0 or int(cnt_res.stdout.strip() or "0") > 0:
                        return True, "unpushed commits"
                    return False, ""
        else:
            existing_refs = [
                ref
                for ref in (f"origin/issue-{self.issue}", f"origin/{self.target}")
                if self.run_cmd(["git", "-C", str(worktree), "rev-parse", "--verify", f"refs/remotes/{ref}"]).returncode
                == 0
            ]
            if existing_refs:
                cnt_res = self.run_cmd(
                    ["git", "-C", str(worktree), "rev-list", "--count", "--no-merges", "HEAD", "--not", *existing_refs]
                )
                if cnt_res.returncode != 0 or int(cnt_res.stdout.strip() or "0") > 0:
                    return True, "unpushed commits"
                return False, ""

        rem_res = self.run_cmd(["git", "-C", str(worktree), "for-each-ref", "--count=1", "refs/remotes/origin"])
        if rem_res.returncode == 0 and rem_res.stdout.strip():
            cnt_res = self.run_cmd(
                ["git", "-C", str(worktree), "rev-list", "--count", head_spec, "--not", "--remotes=origin"]
            )
            if cnt_res.returncode != 0 or int(cnt_res.stdout.strip() or "0") > 0:
                return True, "unpushed commits"
        return False, ""

    def _close_worker_tab_status(
        self, name: str, *, check_active: bool = True, check_dirty: bool = True
    ) -> tuple[bool, bool]:
        """Try to close *name*'s tab and return (closed, retry_later)."""
        try:
            term = terminal.get(name)
        except terminal.TerminalError:
            self.log(f"keeping {name} tab: worker status unavailable")
            return False, False
        if term is None:
            self.log(f"keeping {name} tab: worker status unavailable")
            return False, False
        if not self._term_here(term):
            return False, False
        if term.kind == "claude" and term.session_id:
            self._record_worker_session(name, term.session_id)
        status = term.status.strip().lower()
        if status not in ("idle", "done"):
            self.log(f"keeping {name} tab: worker status is {status or 'unknown'}")
            return False, status == "working"
        if check_active and self._is_active_role_worker(name):
            self.log(f"keeping {name} tab: role {self._active_role} is active")
            return False, True
        if check_dirty:
            for worktree in self._worker_worktrees(name, term.pane_cwd):
                dirty, reason = self._worktree_has_unpushed_changes(worktree)
                if dirty:
                    self.log(f"keeping {name} tab: {reason}")
                    return False, True
        tab_id = self.worker_tab_id(name)
        if not tab_id:
            return False, False
        try:
            closed = lead_cleanup.close_herdr_tab(tab_id, dry_run=False, quiet=True)
        except Exception as exc:
            self.log(f"failed to close {name} tab {tab_id}: {exc}")
            return False, True
        if not closed:
            self.log(f"failed to close {name} tab {tab_id}")
            return False, True
        return True, False

    def close_worker_tab(self, name: str) -> None:
        """Close a worker tab once its work is finished.

        A live worker that is still working, active, or holding uncommitted/
        unpushed changes keeps its tab, and an unavailable status keeps it too.
        Tab closure is a cleanup courtesy and must never decide whether the
        relay continues.
        """
        self._close_worker_tab_status(name)

    def retire_worker(self, role: str) -> bool:
        """Close the finished tab for *role* without interrupting live work."""
        worker = self.state.get("workers", {}).get(role, {})
        if not isinstance(worker, dict):
            return False
        name = str(worker.get("name") or "").strip()
        if not name:
            return False
        closed, retry_later = self._close_worker_tab_status(name)
        worker = self.state.get("workers", {}).get(role, {})
        if isinstance(worker, dict):
            if retry_later and not closed:
                if not worker.get("retire_pending"):
                    worker["retire_pending"] = True
                    self.save_state()
            elif worker.pop("retire_pending", None) is not None:
                self.save_state()
        return closed

    def _retry_pending_retire(self, role: str) -> bool:
        """Retry retiring *role* when an earlier close deferred while working."""
        worker = self.state.get("workers", {}).get(role, {})
        if isinstance(worker, dict) and worker.get("retire_pending"):
            return self.retire_worker(role)
        return False

    def close_author_tabs(self) -> None:
        """Retire the implementer and, when distinct, the escalated fixer."""
        workers = self.state.get("workers", {})
        if not isinstance(workers, dict):
            return
        author_names: list[str] = []
        for role in ("implement", "fixer"):
            worker = workers.get(role, {})
            if isinstance(worker, dict):
                name = str(worker.get("name") or "").strip()
                if name and name not in author_names:
                    author_names.append(name)
        for name in author_names:
            self.close_worker_tab(name)

    def _role_worker_name(self, role: str) -> str:
        return str(self.state.get("workers", {}).get(role, {}).get("name", "") or "")

    def _send(self, name: str, text: str) -> bool:
        """Send *text* to worker *name* via terminal.send."""
        self.log(f"send {name}: {text}")
        try:
            terminal.send(name, text)
        except terminal.TerminalError as exc:
            self.log(f"send {name}: failed {exc}")
            return False
        self.log(f"send {name}: ok")
        return True

    def _interrupt(self, name: str) -> None:
        """Send an esc key to interrupt a worker."""
        try:
            terminal.press(name, "esc")
        except terminal.TerminalError as exc:
            self.log(f"interrupt {name}: failed {exc}")

    def _send_heal_prompt(self, name: str, text: str) -> None:
        if name.startswith(f"{self.prefix}-"):
            self._send(name, text)

    def _note_heal_prompt(self, role: str, key: str, reason: str) -> None:
        """Count one nudge in a per-role heal key (capped at 1 by the callers) and log it."""
        record = self.self_heal_record(role)
        record[key] = int(record.get(key, 0)) + 1
        stamp = datetime.now(timezone.utc).strftime("%H:%MZ")
        record["tried"].append(f"prompt@{stamp}")
        self.log(f"SELF-HEAL: {reason} prompt role={role} key={key}")
        self.save_state()

    def _read_pr_head(self, pr: int, fallback: str) -> str:
        res = self.gh(["pr", "view", str(pr), "--json", "headRefOid"])
        if res.returncode == 0:
            try:
                return str(json.loads(res.stdout).get("headRefOid", fallback))
            except Exception:
                return fallback
        return fallback

    def _fresh_done_for(self, role: str, head: str) -> bool:
        """Whether a fresh issue comment for *role* has a first line `DONE <sha>` naming *head*."""
        res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
        comments: list[dict[str, Any]] = []
        if res.returncode == 0:
            try:
                comments = json.loads(res.stdout).get("comments", [])
            except Exception:
                comments = []
        for c in self.filter_fresh_comments(comments, role):
            body = str(c.get("body", "")).strip()
            if not body.startswith("DONE "):
                continue
            parts = body.splitlines()[0].split()
            if len(parts) >= 2 and _sha_matches(parts[1], head) is True:
                return True
        return False

    def heal_done_head(
        self,
        *,
        role: str,
        name: str,
        pane: str | None,
        pr: int,
        done_sha: str | None,
        current: str,
        need: str,
        failed: list[str] | None = None,
        ok: Callable[[str], bool] | None = None,
    ) -> str:
        """Nudge a worker once to post DONE for the PR head, wait a bounded time, then wake.

        Used when a DONE does not name the current pull request head (or a
        failed head is still the one named). A busy worker is waited on, not
        nudged. A worker that is gone is woken at once with `tried=工人已不在`.
        Returns the head once a fresh DONE names it; otherwise wakes
        `sha-mismatch` with what was tried.
        """
        name = name or self._role_worker_name(role)
        need = f"PR #{pr}：{need}"

        def matched(head: str) -> bool:
            if ok is not None:
                return ok(head)
            if failed and any(_sha_matches(fh, head) is True for fh in failed):
                return False
            return self._fresh_done_for(role, head)

        said = f"你在 #{self.issue} 的 DONE 写的是 {done_sha}，" if done_sha else ""
        prompted = int(self.self_heal_record(role).get("done_mismatch", 0)) >= 1
        head = current
        for _ in range(self.heal_wait_attempts):
            head = self._read_pr_head(pr, head)
            if matched(head):
                self.log(f"DONE for PR #{pr} head {head} arrived after heal role={role}")
                return head
            alive, status, _ = self.worker_status(name) if name else (False, "", None)
            if not alive:
                self.wake_with_attempts(
                    "sha-mismatch", role=role, agent=name, pane=pane, need=need, gone=True
                )
            if not prompted and status != "working":
                self._send_heal_prompt(
                    name,
                    f"{said}PR #{pr} 的 head 是 {head}。{head} 是你的最终提交就重发首行 "
                    f"`DONE {head}`；否则把最终提交推上去再发；卡住发 `BLOCKED <…>`。",
                )
                self._note_heal_prompt(role, "done_mismatch", "sha-mismatch")
                prompted = True
            self.sleep(max(self.heal_wait_interval, 0.0))
        head = self._read_pr_head(pr, head)
        if matched(head):
            return head
        self.wake_with_attempts("sha-mismatch", role=role, agent=name, pane=pane, need=need)
        return head

    def wait_for_pr_after_done(self, name: str, pane: str | None) -> list[dict[str, Any]]:
        """A DONE is out but `issue-<n>` has no pull request: nudge once, wait, then wake no-pr."""
        def list_prs() -> list[dict[str, Any]]:
            res = self.gh(
                ["pr", "list", "--head", f"issue-{self.issue}", "--json", "number,headRefOid"]
            )
            if res.returncode == 0:
                try:
                    return list(json.loads(res.stdout) or [])
                except Exception:
                    return []
            return []

        prompted = int(self.self_heal_record("implement").get("no_pr", 0)) >= 1
        for _ in range(self.heal_wait_attempts):
            prs = list_prs()
            if prs:
                return prs
            alive, status, _ = self.worker_status(name)
            if not alive:
                self.wake_with_attempts(
                    "no-pr", role="implement", agent=name, pane=pane,
                    need="读工人屏幕后决定：补上 PR，或改单", gone=True,
                )
            if not prompted and status != "working":
                self._send_heal_prompt(
                    name,
                    f"你已在 #{self.issue} 发了 DONE，但 issue-{self.issue} 还没有 PR。"
                    f"推上去、对 {self.target} 开 PR，再发首行 `DONE <head>`。",
                )
                self._note_heal_prompt("implement", "no_pr", "no-pr")
                prompted = True
            self.sleep(max(self.heal_wait_interval, 0.0))
        prs = list_prs()
        if prs:
            return prs
        ls = self.run_cmd(["git", "ls-remote", "origin", f"refs/heads/issue-{self.issue}"])
        exists = ls.returncode == 0 and bool(ls.stdout.strip())
        remote = f"远端 issue-{self.issue} 分支{'存在' if exists else '不存在'}"
        self.wake_with_attempts(
            "no-pr", role="implement", agent=name, pane=pane,
            need="读工人屏幕后决定：补上 PR，或改单", what=remote,
        )
        return []

    def verify_done_head(
        self,
        done_head: str,
        *,
        pr: int,
        initial_head: str,
        role: str | None = None,
        name: str | None = None,
        pane: str | None = None,
    ) -> str:
        """Return a DONE head after the PR has caught up, or heal a real mismatch.

        A worker can post DONE just before GitHub exposes the pushed branch as
        the PR head. Reread only the PR head at the bounded retry cadence. A
        short DONE SHA is accepted when it remains a prefix of the long head.
        A DONE that still names another head gets one nudge and a bounded wait
        (heal_done_head) before sha-mismatch wakes the lead.
        """
        active_role = role or self._active_role or "implement"
        current_head = initial_head
        if _sha_matches(done_head, current_head) is True:
            return current_head

        for _ in range(self.done_head_retry_attempts):
            time.sleep(max(self.done_head_retry_interval, 0.0))
            pr_view = self.gh(
                ["pr", "view", str(pr), "--json", "headRefOid"]
            )
            if pr_view.returncode == 0:
                try:
                    current_head = json.loads(pr_view.stdout).get(
                        "headRefOid", done_head
                    )
                except Exception:
                    current_head = done_head
            if _sha_matches(done_head, current_head) is True:
                self.log(
                    f"DONE head {done_head} matched PR #{pr} head {current_head} "
                    "after rereading"
                )
                return current_head
        return self.heal_done_head(
            role=active_role,
            name=name or self._role_worker_name(active_role),
            pane=pane,
            pr=pr,
            done_sha=done_head,
            current=current_head,
            need="读 what 决定：工人是否该重报 DONE、推上新提交，或改单",
        )

    def wait_worker(self, name: str, pane_id: str | None = None) -> tuple[str, str]:
        """Wait one poll interval on a worker. Returns (status, pane_text).

        The wait is bounded by the poll interval so a worker stuck on a quota
        message cannot hide behind Herdr's long settled-state wait. A bounded
        wait that expires is `timeout` only when Herdr cannot report a live
        working agent; a live working agent keeps the relay polling.
        """
        timeout = min(self.poll_interval, 60.0)
        try:
            status = terminal.wait_status(
                name, until=("idle", "done", "blocked"), timeout=timeout
            )
        except terminal.TerminalError:
            status = None
        pane_text = self.get_pane_content(pane_id=pane_id, name=name)
        if status is None:
            alive, agent_status, _ = self.worker_status(name)
            if alive and agent_status == "working":
                return "working", pane_text
            if alive and agent_status in ("idle", "done"):
                return agent_status, pane_text
            return "timeout", pane_text
        if status in ("blocked", "working", "idle", "done"):
            return status, pane_text
        return "done", pane_text

    def wait_worker_leave_working(self, name: str) -> tuple[str, float]:
        """Wait for worker to leave working state after esc.

        Returns (status, elapsed_seconds).
        """
        timeout = max(self.worker_loop_esc_timeout, 0.001)
        t0 = time.time()
        try:
            status = terminal.wait_status(
                name, until=("idle", "done", "blocked"), timeout=timeout
            )
        except terminal.TerminalError:
            status = None
        elapsed = time.time() - t0
        if status is not None:
            return status, elapsed

        alive, agent_status, _ = self.worker_status(name)
        if alive and agent_status in ("idle", "done", "blocked"):
            return agent_status, elapsed
        if alive and agent_status == "working":
            return "working", elapsed
        return "working", elapsed

    def issue_branch_commit_time(self) -> float | None:
        """Committer time of the issue branch tip, or None when it cannot be read."""
        res = self.run_cmd(
            [
                "git",
                "-C",
                str(self.repo),
                "log",
                "-1",
                "--format=%ct",
                f"refs/heads/issue-{self.issue}",
            ]
        )
        if res.returncode != 0:
            return None
        try:
            return float(res.stdout.strip())
        except ValueError:
            return None

    def worker_still_active(
        self, name: str, wait_started: float, last_output_change_at: float
    ) -> bool:
        """Whether a worker past WORKER_WAIT_TIMEOUT should keep being waited on.

        It keeps waiting only while it is working, its output or its issue
        branch changed within WORKER_QUIET_WINDOW, and the wait is younger than
        WORKER_WAIT_HARD_CAP.
        """
        now = self.clock()
        if now - wait_started >= WORKER_WAIT_HARD_CAP:
            return False
        _, agent_status, _ = self.worker_status(name)
        if agent_status != "working":
            return False
        branch_at = self.issue_branch_commit_time() or last_output_change_at
        last_change = max(last_output_change_at, branch_at)
        return now - last_change < WORKER_QUIET_WINDOW

    def detect_worker_stall(
        self,
        status: str,
        pane_text: str,
        worker_alive: bool,
        first_seen: dict[str, float],
        initial_pane_text: str = "",
        screen_changed: bool = False,
        has_progress: bool = False,
    ) -> tuple[str, str] | None:
        """Return (kind, error_line) for a worker that errored or stalled on quota.

        A worker that is idle or done counts immediately: its pane still
        carries the error it stopped on. A worker that is working or blocked
        may be retrying inside a quota loop, so the same feature must persist
        for `worker_error_window` seconds before it counts. `kind` is
        `429` when the feature is quota or rate-limit text and `worker-error`
        otherwise, so each role keeps the wake reason it already had.

        Stale error lines present on the worker's pane at startup or before
        the last prompt do not count as a stall while the worker is working
        and making progress. Only newly appeared error lines, or the last
        error line when a worker settles in idle/done, count.

        Whatever the status, only lines the agent UI printed as errors count
        (#863 for working/blocked, #2399 for idle/done): a source, diff,
        command-output or narration line that contains an error word is not
        a worker error.
        """
        has_error, error_line, feature_id = self.detect_worker_error(
            pane_text, agent_lines_only=True
        )
        now = time.time()
        if not has_error:
            first_seen.clear()
            return None

        # Check if error is new compared to initial pane content
        initial_errors = (
            self.find_all_error_lines(initial_pane_text, agent_lines_only=True)
            if initial_pane_text
            else []
        )
        current_active_errors = self.find_all_error_lines(
            "\n".join(pane_text.splitlines()[-40:]), agent_lines_only=True
        )
        initial_counts = Counter(initial_errors)
        current_counts = Counter(current_active_errors)
        has_new_error = any(current_counts[err] > initial_counts.get(err, 0) for err in current_counts)

        if worker_alive and status in ("working", "blocked"):
            # Stale error from before startup/prompt does not count as quota exhaustion
            # or worker error while worker is working and has progress.
            if not has_new_error and has_progress:
                first_seen.clear()
                return None

            seen_at = first_seen.get(feature_id)
            if seen_at is None:
                first_seen.clear()
                first_seen[feature_id] = now
                return None
            if (now - seen_at) < self.worker_error_window:
                return None

        # `detect_429` also folds the agy "Resets in ..." continuation into
        # its payload, which the exhausted reporter needs for --until.
        has_quota, quota_line = self.detect_429(pane_text, agent_lines_only=True)
        if has_quota:
            return "429", quota_line
        return "worker-error", error_line

    def review_switch_failure_resolver(
        self, switch_info: dict[str, str]
    ) -> Callable[[str, str], tuple[str, str]]:
        """Map a failed replacement dispatch to the wake the lead should see.

        Once the reviewer that failed can no longer be replaced, relay stops
        switching and hands the decision to the lead. Every dispatch failure
        keeps its own log line, but the wake names the reviewer and the line
        it failed on, because that is what the lead needs to pick a worker.
        """
        def resolve(reason: str, detail: str) -> tuple[str, str]:
            self.log(f"review switch dispatch failed: {reason} {detail}".strip())
            return (
                "worker-error",
                f"issue={self.issue} role=review "
                f"agent={switch_info['reviewer']} line={switch_info['line'][:200]}",
            )

        return resolve

    def detect_loop_tag(self, pane_text: str) -> tuple[bool, str, int]:
        """Detect if any tag shaped like </?[A-Za-z_][\\w/.-]* appears >= 5 times in last 20 non-empty lines.

        A worker whose newest activity line (bullet removed) starts with a raw
        tag is looping too, even when no fragment repeats five times.

        Returns (has_loop, matched_tag_fragment, count).
        """
        non_empty = [
            RE_ANSI_ESCAPE.sub("", line).strip()
            for line in pane_text.splitlines()
        ]
        non_empty = [line for line in non_empty if line]
        last_20 = non_empty[-20:]
        fragments: list[str] = []
        for line in last_20:
            fragments.extend(RE_LOOP_TAG.findall(line))
        counts = Counter(fragments)
        for frag, count in counts.most_common():
            if count >= 5:
                return True, frag, count
        latest_activity = ""
        for line in non_empty:
            if line.startswith(("•", "⏺")):
                latest_activity = line
        match = RE_LOOP_ACTIVITY_TAG.match(latest_activity)
        if match:
            return True, match.group(1), 1
        return False, "", 0

    def extract_activity_lines(self, pane_text: str) -> set[str]:
        """Extract lines starting with bullet (•) or record (⏺) from pane text."""
        activity_lines: set[str] = set()
        for line in pane_text.splitlines():
            clean = RE_ANSI_ESCAPE.sub("", line).strip()
            if clean.startswith(("•", "⏺")):
                activity_lines.add(clean)
        return activity_lines

    def self_heal_record(self, role: str) -> dict[str, Any]:
        """Per-role self-heal counters for this issue: prompted and replaced, and what was tried."""
        records = self.state.setdefault("self_heal", {})
        record = records.setdefault(role, {})
        record.setdefault("prompted", 0)
        record.setdefault("replaced", 0)
        record.setdefault("tried", [])
        return record

    def self_heal_peek(self, role: str) -> dict[str, Any]:
        """The role's self-heal record without creating it; empty when there is none."""
        record = self.state.get("self_heal", {}).get(role)
        return record if isinstance(record, dict) else {}

    def worker_agent_kind(self, name: str) -> str:
        """The Herdr agent kind (`claude`, `codex`, ...) of a worker, cached per name (#852).

        "" when Herdr cannot report it; that is not cached, so the next call asks again.
        """
        if name in self._worker_agent_kinds:
            return self._worker_agent_kinds[name]
        try:
            term = terminal.get(name)
        except terminal.TerminalError:
            return ""
        if term is None:
            return ""
        kind = term.kind or ""
        self._worker_agent_kinds[name] = kind
        return kind

    def end_background_wait(self, role: str, name: str) -> None:
        """Close a background wait that no longer has background shells running (#852)."""
        record = self.self_heal_record(role)
        record.pop("background_since", None)
        self.log(f"SELF-HEAL: background-wait end role={role} agent={name} tasks=0")
        self.save_state()

    def end_api_error(self, role: str, name: str) -> None:
        """Clear the API retry count once the worker has recovered (#852)."""
        record = self.self_heal_record(role)
        record["api_retries"] = 0
        self.log(f"SELF-HEAL: api-error recovered role={role} agent={name}")
        self.save_state()

    def _has_non_claude_candidate_after(self, role: str) -> bool:
        """Whether the merged role table has a non-Claude candidate after *role*'s current agent."""
        dispatch_role = "test-writer" if self._is_test_writer_fixer(role) else role
        if self.pin_for(dispatch_role):
            return False
        worker = self.state.get("workers", {}).get(role, {})
        current_agent = ""
        role_risk = self.risk
        if isinstance(worker, dict):
            current_agent = str(worker.get("agent") or "").split(":", 1)[0]
            if worker.get("risk"):
                role_risk = str(worker.get("risk"))
        if dispatch_role == "test-writer":
            role_risk = "high"

        try:
            table, _warnings = lead_roles.valid_table(lead_roles.get_default_table_path())
        except (lead_roles.TableError, OSError, ValueError):
            return False

        agents = table.get("agents")
        roles = table.get("roles")
        if not isinstance(agents, dict) or not isinstance(roles, dict):
            return False
        definition = roles.get(dispatch_role)
        if not isinstance(definition, dict):
            return False
        effective = lead_roles.risk_definition(definition, role_risk or "normal")
        raw_candidates: list[Any] = []
        if effective.get("use"):
            raw_candidates.append(effective["use"])
        if isinstance(effective.get("fallback"), list):
            raw_candidates.extend(effective["fallback"])

        ordered: list[str] = []
        for item in raw_candidates:
            agent_name = lead_roles.candidate_agent(item)
            if agent_name:
                ordered.append(agent_name)

        if not ordered:
            return False
        if current_agent and current_agent in ordered:
            tail = ordered[ordered.index(current_agent) + 1 :]
        else:
            tail = ordered

        for cand in tail:
            info = agents.get(cand)
            if isinstance(info, dict) and info.get("kind") and info.get("kind") != "claude":
                return True
        return False

    def _pop_quota_wait(self, role: str) -> dict[str, Any] | None:
        qw_map = self.state.get("quota_wait")
        if not isinstance(qw_map, dict) or role not in qw_map:
            return None
        removed = qw_map.pop(role, None)
        if not qw_map:
            self.state.pop("quota_wait", None)
        return removed if isinstance(removed, dict) else None

    def _begin_or_keep_quota_wait(
        self,
        role: str,
        name: str,
        now: float,
        reset_at: float | None,
        logged_in_process: bool,
    ) -> tuple[float, float, bool]:
        """Ensure quota_wait.<role> is recorded in state; return (since, until, logged_in_process)."""
        qw_map = self.state.get("quota_wait")
        if not isinstance(qw_map, dict):
            qw_map = {}
            self.state["quota_wait"] = qw_map
        existing = qw_map.get(role)
        is_new = False
        if (
            isinstance(existing, dict)
            and isinstance(existing.get("since"), (int, float))
            and not isinstance(existing.get("since"), bool)
        ):
            since = float(existing["since"])
            hard_cap_until = since + WORKER_WAIT_HARD_CAP
            if (
                isinstance(existing.get("until"), (int, float))
                and not isinstance(existing.get("until"), bool)
            ):
                until = min(float(existing["until"]), hard_cap_until)
            elif reset_at is not None and reset_at > since:
                until = min(float(reset_at) + QUOTA_WAIT_RESET_GRACE, hard_cap_until)
            else:
                until = hard_cap_until
            if existing.get("until") != until:
                existing["until"] = until
                self.save_state()
        else:
            is_new = True
            since = float(now)
            hard_cap_until = since + WORKER_WAIT_HARD_CAP
            if reset_at is not None and reset_at > since:
                until = min(float(reset_at) + QUOTA_WAIT_RESET_GRACE, hard_cap_until)
            else:
                until = hard_cap_until
            qw_map[role] = {"since": since, "until": until}
            self.save_state()

        if not logged_in_process:
            until_iso = datetime.fromtimestamp(until, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            tag = "start" if is_new else "resume"
            self.log(f"QUOTA-WAIT {tag} role={role} agent={name} until={until_iso}")
            logged_in_process = True
        return since, until, logged_in_process

    def _end_quota_wait(self, role: str, name: str, now: float) -> None:
        removed = self._pop_quota_wait(role)
        if removed is None:
            return
        since = removed.get("since")
        waited = (
            max(0.0, now - float(since))
            if isinstance(since, (int, float)) and not isinstance(since, bool)
            else 0.0
        )
        self.log(f"QUOTA-WAIT end role={role} agent={name} waited={int(round(waited))}")
        self.save_state()

    def _poll_other_claude_working(
        self,
        worker_name: str,
        worker_pane: str | None,
        now: float,
        other_states: dict[str, dict[str, Any]],
    ) -> bool:
        """Read terminal list and return True if another Claude agent entered working
        after the wait began and stayed continuously working for QUOTA_WAIT_STUCK_SECONDS.
        """
        try:
            terms = terminal.list_terms()
        except terminal.TerminalError:
            return False

        seen_keys: set[str] = set()
        for term in terms:
            if term.kind != "claude":
                continue
            if (worker_name and term.name == worker_name) or (
                worker_pane and term.ref == worker_pane
            ):
                continue
            key = term.ref or term.name
            if not key:
                continue
            seen_keys.add(key)
            status = term.status.strip().lower()
            rec = other_states.setdefault(
                key, {"saw_non_working": False, "working_since": None}
            )
            if status != "working":
                rec["saw_non_working"] = True
                rec["working_since"] = None
            elif rec["saw_non_working"]:
                if rec["working_since"] is None:
                    rec["working_since"] = now
                if (now - float(rec["working_since"])) >= QUOTA_WAIT_STUCK_SECONDS:
                    return True

        for missing in list(other_states):
            if missing not in seen_keys:
                del other_states[missing]
        return False

    def worker_waiting_out_retry_or_background(
        self, role: str, wait_started: float, api_error_active: bool
    ) -> bool:
        """Whether a worker past WORKER_WAIT_TIMEOUT still counts as waiting (#852).

        An API retry in progress or counted, or a background wait under its cap,
        keeps it waiting. WORKER_WAIT_HARD_CAP still ends every wait.
        """
        now = self.clock()
        if now - wait_started >= WORKER_WAIT_HARD_CAP:
            return False
        record = self.self_heal_peek(role)
        if api_error_active or int(record.get("api_retries", 0) or 0) > 0:
            return True
        started = record.get("background_since")
        return started is not None and now - float(started) < self.background_wait_cap

    def worker_parked_on_api_or_background(self, role: str, name: str, pane: str | None) -> bool:
        """Whether an idle Claude or agy worker is really waiting, not stopped (#852, #2393).

        True when a Claude worker's last line is a temporary API error, or when
        the worker still has background commands (Claude shells, or agy's
        running lines below its input box) and its background wait is under the
        cap. Other agent kinds are never parked this way.
        """
        kind = self.worker_agent_kind(name)
        if kind not in ("claude", "agy"):
            return False
        text = self.get_pane_content(pane_id=pane, name=name)
        if kind == "claude":
            if api_error_on_screen(text):
                return True
            tasks = background_tasks_on_screen(text)
        else:
            tasks = agy_background_tasks_on_screen(text)
        if tasks <= 0:
            return False
        started = self.self_heal_peek(role).get("background_since")
        return started is None or self.clock() - float(started) < self.background_wait_cap

    def note_self_heal(self, role: str, kind: str, reason: str, detail: str, cause: str = "") -> None:
        """Count one self-heal action (kind is `prompt` or `replace`), log it, and save state.

        kind `api-retry` (#852) counts one retry of a temporary API error in
        `api_retries` only; `prompted` and `replaced` are left alone.
        """
        record = self.self_heal_record(role)
        if kind == "api-retry":
            record["api_retries"] = int(record.get("api_retries", 0) or 0) + 1
            stamp = datetime.now(timezone.utc).strftime("%H:%MZ")
            record["tried"].append(f"api-retry@{stamp}")
            self.log(
                f"SELF-HEAL: api-error retry {record['api_retries']}/{len(self.api_error_retry_intervals)} "
                f"role={role} {detail}"
            )
            self.save_state()
            return
        key = "prompted" if kind == "prompt" else "replaced"
        record[key] = int(record.get(key, 0)) + 1
        stamp = datetime.now(timezone.utc).strftime("%H:%MZ")
        record["tried"].append(
            f"prompt@{stamp}" if kind == "prompt" else f"replaced:{detail}@{stamp}"
        )
        self.log(f"SELF-HEAL: {reason} {kind} role={role} {detail} cause={cause or '-'}".rstrip())
        self.save_state()

    def reject_candidate(self, role: str) -> None:
        """Keep an unqualified DONE from being read as a conclusion again."""
        candidate = self._last_candidate_comment.get(role)
        self._last_candidate_comment[role] = None
        if not isinstance(candidate, dict):
            return
        cid = candidate.get("id")
        key = str(cid) if cid is not None else "body:" + str(candidate.get("body", "")).strip()
        rejected = self.state.setdefault("self_heal_rejected", {}).setdefault(role, [])
        if key not in [str(i) for i in rejected]:
            rejected.append(key)
        self.log(f"SELF-HEAL: unqualified conclusion rejected role={role} key={key[:80]}")
        self.save_state()

    def wake_with_attempts(
        self,
        reason: str,
        *,
        role: str,
        agent: str,
        pane: str | None,
        need: str,
        gone: bool = False,
        what: str | None = None,
    ) -> None:
        """Wake with what the worker last showed and what the relay already tried.

        *gone* means the worker had already left, so no nudge was sent. *what*
        overrides the worker's last screen line when the relay has its own fact.
        """
        record = self.self_heal_record(role)
        tried = ",".join(record.get("tried", [])) or "none"
        if gone:
            tried = "工人已不在"
        if what is None:
            what = ""
            text = self.get_pane_content(pane_id=pane, name=agent) or ""
            for raw in reversed(text.splitlines()):
                line = RE_ANSI_ESCAPE.sub("", raw).strip()
                if line:
                    what = line[:120]
                    break
        detail = f"#{self.issue} role={role} agent={agent} what={what or '(empty)'} tried={tried} need={need}"
        self.wake(reason, detail, role=role)

    def blocked_recheck_note(self) -> str:
        """The wake text that says a blocked worker was rechecked, not woken at once."""
        if getattr(self, "_blocked_recheck_pane_changing", False):
            elapsed = getattr(self, "_blocked_recheck_waited_seconds", None)
            if elapsed is not None:
                if elapsed >= 1.0:
                    waited_str = f"{int(round(elapsed))}"
                else:
                    waited_str = f"{round(elapsed, 3):g}"
            else:
                waited_str = f"{self.blocked_recheck_seconds:g}"
            return f"waited={waited_str}s rechecked=blocked pane=changing"
        return f"waited={self.blocked_recheck_seconds:g}s rechecked=blocked"

    def wait_healed(
        self,
        role: str,
        name: str,
        pane: str | None,
        find_fn: Callable[[], str | None],
        github_probe: Callable[[], str | None] | None = None,
        *,
        prompt: str = "",
        qualifies: Callable[[str], bool] | None = None,
        on_silent: Callable[[], None] | None = None,
        start_head: str | None = None,
    ) -> ConclusionResult:
        """wait_for_conclusion plus the self-heal for a worker that stopped silently.

        A worker that stops without a qualified conclusion (deadline, stalled,
        gone, timeout while not working, an unqualified DONE, or a repeated loop)
        is healed in a fixed order: one fixed prompt while it is alive, one
        replacement (RESUME=yes, the original agent skipped unless pinned), then
        one `wake: no-conclusion` that names what was tried. Results the callers
        already handle (429, worker-error, blocked, timeout while working) come
        back unchanged. For `review` nothing is sent here: the result is
        ConclusionResult("heal", "prompt" | "replace") and step_review applies it.
        """
        while True:
            res = self.wait_for_conclusion(name, pane, find_fn, role, github_probe=github_probe)
            if res.kind == "conclusion" and qualifies is not None and not qualifies(res.payload):
                reason = "no-conclusion"
                cause = "unqualified"
                self.reject_candidate(role)
            elif res.kind in ("deadline", "stalled"):
                reason, cause = "no-conclusion", res.kind
            elif res.kind == "gone":
                reason, cause = "no-conclusion", "gone"
            elif res.kind == "timeout" and self.worker_status(name)[1] != "working":
                reason, cause = "no-conclusion", "timeout"
            elif res.kind == "loop":
                reason, cause = "loop", "loop"
            elif res.kind == "error":
                self.wake(
                    "error",
                    f"state wait_healed: issue={self.issue} role={role} agent={name} step={self.state.get('step')} herdr 查询失败",
                )
            elif res.kind == "api-error":
                # The API retries are spent. Nothing on the worker side is fixed by
                # another nudge or replacement, so the lead is woken at once (#852).
                self.wake_with_attempts(
                    "api-error",
                    role=role,
                    agent=name,
                    pane=pane,
                    need="查本机网络和 Claude 登录（claude auth status），恢复后 relay-restart",
                    what=str(res.payload or ""),
                )
                return res
            else:
                return res

            if reason == "no-conclusion" and cause != "unqualified" and on_silent is not None:
                on_silent()
            record = self.self_heal_record(role)
            alive = False
            agent_status = ""
            if cause != "gone":
                alive, agent_status, _ = self.worker_status(name)
            if cause == "unqualified" and agent_status == "working":
                # An unqualified DONE is often read while the worker is still
                # writing its summary: the comment is already rejected, so keep
                # waiting without prompting, replacing, waking, or counting. A
                # later stop comes back as deadline, stalled, gone, or timeout.
                self.log(
                    f"SELF-HEAL: no-conclusion deferred role={role} {name} cause=unqualified still working, keep waiting"
                )
                continue
            if reason != "loop" and agent_status == "working":
                # The wait settled but Herdr still reports working: the relay
                # neither prompts nor replaces a busy worker.
                self.wake_with_attempts(
                    reason,
                    role=role,
                    agent=name,
                    pane=pane,
                    need="读工人屏幕后决定：答复它、换模型重派，或改单",
                )
            if reason != "loop" and alive and int(record.get("prompted", 0)) < 1:
                action = "prompt"
            elif int(record.get("replaced", 0)) < 1:
                action = "replace"
            else:
                action = "wake"

            if action == "wake":
                self.wake_with_attempts(
                    reason,
                    role=role,
                    agent=name,
                    pane=pane,
                    need="读工人屏幕后决定：答复它、换模型重派，或改单",
                )
            if role == "review":
                return ConclusionResult("heal", action)
            if action == "prompt":
                if name.startswith(f"{self.prefix}-"):
                    self._send(name, prompt)
                self.note_self_heal(role, "prompt", reason, name, cause=cause)
                continue
            if role in ("implement", "fixer"):
                kept = self.valid_done_before_replace(start_head=start_head)
                if kept is not None:
                    # A valid DONE already on the issue (for instance from a worker
                    # sent by hand before dispatched_at moved) is the conclusion:
                    # a replacement would only repeat the work (#1019).
                    self.log(
                        f"SELF-HEAL: replace skipped role={role} {name}: issue already has a valid DONE"
                    )
                    self._last_candidate_comment[role] = kept
                    return ConclusionResult("conclusion", str(kept.get("body", "")).strip())
            old_agent = self.state.get("workers", {}).get(role, {}).get("agent", "")
            pane = self.redispatch_worker(role, reason)
            new_worker = self.state.get("workers", {}).get(role, {})
            name = str(new_worker.get("name") or name)
            new_agent = new_worker.get("agent", "")
            self.note_self_heal(role, "replace", reason, f"{old_agent}->{new_agent}", cause=cause)

    def wait_for_conclusion(
        self,
        name: str,
        pane: str | None,
        find_fn: Callable[[], str | None],
        role: str,
        github_probe: Callable[[], str | None] | None = None,
    ) -> ConclusionResult:
        first_settle_time: float | None = None
        quiet_start_time: float | None = None
        last_completion_seq: int | None = None
        error_first_seen: dict[str, float] = {}
        quota_hop_first_seen: float | None = None
        loop_start_time: float | None = None
        last_activity_lines: set[str] | None = None
        blocked_first_seen: float | None = None
        self._blocked_recheck_pane_changing = False
        self._blocked_recheck_waited_seconds = None
        wait_started = self.clock()
        last_output_change_at = wait_started
        extended_logged = False
        initial_pane_text: str | None = None
        last_pane_text: str | None = None
        last_status: str | None = None
        last_github_marker: str | None = None
        last_find_at: float | None = None
        probe_initialized = False

        stall_start_time: float | None = None
        last_pane_text_for_stall: str | None = None
        last_stall_status: str | None = None

        gemini_503_count: int = 0
        gemini_503_last_attempt_time: float | None = None
        gemini_503_prompt_sent_pane: str | None = None
        gemini_503_active: bool = False

        # Claude Code API-error retry state (#852); the count lives in self_heal.
        api_error_active: bool = False
        api_error_last_attempt_time: float | None = None
        api_error_snapshot: str | None = None
        api_error_last_line = ""
        background_cap_logged = False

        # Claude Code wait-in-place quota state (#2327).
        quota_wait_logged = False
        quota_wait_tick_at: float | None = None
        quota_wait_last_list_at: float | None = None
        quota_wait_other_states: dict[str, dict[str, Any]] = {}

        while True:
            loop_now = self.clock()
            was_in_quota_wait = quota_wait_tick_at is not None
            if quota_wait_tick_at is not None:
                paused_delta = max(0.0, loop_now - quota_wait_tick_at)
                quota_wait_tick_at = None
                if paused_delta > 0.0:
                    wait_started += paused_delta
                    last_output_change_at = min(last_output_change_at + paused_delta, loop_now)
                    if first_settle_time is not None:
                        first_settle_time = min(first_settle_time + paused_delta, loop_now)
                    if quiet_start_time is not None:
                        quiet_start_time = min(quiet_start_time + paused_delta, loop_now)
                    if stall_start_time is not None:
                        stall_start_time = min(stall_start_time + paused_delta, loop_now)
                    if blocked_first_seen is not None:
                        blocked_first_seen = min(blocked_first_seen + paused_delta, loop_now)
                    if loop_start_time is not None:
                        loop_start_time = min(loop_start_time + paused_delta, loop_now)

            # Defer returning timeout until after checking whether the worker
            # just stopped on a Claude quota wait (#2327).
            timed_out = False
            if not was_in_quota_wait and (self.clock() - wait_started) >= self.worker_wait_timeout:
                if self.worker_still_active(name, wait_started, last_output_change_at):
                    kept_by = "still working with recent activity"
                elif self.worker_waiting_out_retry_or_background(role, wait_started, api_error_active):
                    kept_by = "waiting on an API retry or background shells (#852)"
                else:
                    timed_out = True
                if not timed_out and not extended_logged:
                    extended_logged = True
                    self.log(
                        f"wait_for_conclusion [{role}]: worker {name} is past "
                        f"{self.worker_wait_timeout:g}s but {kept_by}, keep waiting"
                    )

            current_pane, _ = self.resolve_worker_pane(role, name)
            if current_pane:
                pane = current_pane

            status, pane_text = self.wait_worker(name, pane)

            if initial_pane_text is None:
                initial_pane_text = pane_text
                last_pane_text = pane_text
                screen_changed = False
                has_progress = False
            else:
                screen_changed = (pane_text != last_pane_text)
                if screen_changed:
                    last_pane_text = pane_text
                has_progress = (pane_text != initial_pane_text)

            now = self.clock()
            if screen_changed:
                last_output_change_at = now

            # 1. Read conclusions only when the issue or PR may have changed.
            should_read = (
                last_find_at is None
                or status in ("idle", "done")
                or (last_status is not None and status != last_status)
            )
            if github_probe is None:
                should_read = True
            elif not should_read:
                marker = github_probe()
                if marker is not None:
                    if not probe_initialized or marker != last_github_marker:
                        should_read = True
                    last_github_marker = marker
                elif last_find_at is None or (
                    now - last_find_at
                ) >= (60.0 if self.poll_interval >= 10.0 else self.poll_interval):
                    should_read = True
                probe_initialized = True
            if should_read:
                conclusion = find_fn()
                last_find_at = now
                if conclusion:
                    if (
                        isinstance(self.state.get("quota_wait"), dict)
                        and role in self.state["quota_wait"]
                    ):
                        self._end_quota_wait(role, name, now)
                    return ConclusionResult("conclusion", conclusion)
            last_status = status

            worker_alive, agent_status, completion_seq = self.worker_status(name)

            if timed_out and not worker_alive:
                return ConclusionResult("timeout", pane)

            has_quota, quota_line = self.detect_429(pane_text)

            # An agy-swap worker loses its Herdr name when agy-swap kills the old
            # agy to switch accounts; herdr 0.9.5 turns `agent wait` into timeout.
            # Re-claim the new agy in the same pane before evaluating timeout/429/gone.
            if (
                not worker_alive
                and status != "error"
                and pane
                and self.is_agy_swap_worker(role)
                and not (has_quota and agy_swap_no_other_account(pane_text))
            ):
                if self.reclaim_agy_swap_worker(role, name, pane):
                    first_settle_time = None
                    quiet_start_time = None
                    last_completion_seq = None
                    error_first_seen.clear()
                    quota_hop_first_seen = None
                    loop_start_time = None
                    last_activity_lines = None
                    blocked_first_seen = None
                    self._blocked_recheck_pane_changing = False
                    self._blocked_recheck_waited_seconds = None
                    stall_start_time = None
                    last_pane_text_for_stall = None
                    last_stall_status = None
                    gemini_503_count = 0
                    gemini_503_last_attempt_time = None
                    gemini_503_prompt_sent_pane = None
                    gemini_503_active = False
                    initial_pane_text = None
                    last_pane_text = None
                    last_status = None
                    last_find_at = None
                    last_output_change_at = self.clock()
                    continue
                return ConclusionResult("gone", None)

            # 1b. Claude Code wait-in-place on quota dialog or hit-limit line (#2327).
            # Check the screen before worker_agent_kind(name) so non-matching screens
            # never emit an extra `herdr agent get`.
            claude_quota_hit = False
            claude_reset_at: float | None = None
            if worker_alive and status in ("blocked", "idle", "done"):
                claude_quota_hit, claude_reset_at = detect_claude_quota_stall(
                    pane_text, now
                )
            if (
                claude_quota_hit
                and self.worker_agent_kind(name) == "claude"
                and not self._has_non_claude_candidate_after(role)
            ):
                error_first_seen.clear()
                blocked_first_seen = None
                self._blocked_recheck_pane_changing = False
                self._blocked_recheck_waited_seconds = None
                stall_start_time = None
                last_pane_text_for_stall = None
                last_stall_status = None
                since, until, quota_wait_logged = self._begin_or_keep_quota_wait(
                    role, name, now, claude_reset_at, quota_wait_logged
                )
                dispatch_role = (
                    "test-writer" if self._is_test_writer_fixer(role) else role
                )
                since_hhmm = datetime.fromtimestamp(since, timezone.utc).strftime(
                    "%H:%MZ"
                )
                if now >= until:
                    self._pop_quota_wait(role)
                    self.log(
                        f"QUOTA-WAIT expired role={role} agent={name} since={since_hhmm}"
                    )
                    self._wake_pinned(
                        dispatch_role,
                        "exhausted",
                        f"issue={self.issue} role={role} agent={name} "
                        f"quota-wait expired since={since_hhmm}",
                    )
                if (
                    quota_wait_last_list_at is None
                    or (now - quota_wait_last_list_at) >= QUOTA_WAIT_AGENT_LIST_INTERVAL
                ):
                    quota_wait_last_list_at = now
                    if self._poll_other_claude_working(
                        name, pane, now, quota_wait_other_states
                    ):
                        self._pop_quota_wait(role)
                        self.log(
                            f"QUOTA-WAIT stuck role={role} agent={name} since={since_hhmm}"
                        )
                        self._wake_pinned(
                            dispatch_role,
                            "exhausted",
                            f"issue={self.issue} role={role} agent={name} "
                            f"quota-wait stuck since={since_hhmm}",
                        )
                remaining_until = max(until - now, 0.001)
                sleep_duration = min(self.settle_retry_interval, remaining_until)
                quota_wait_tick_at = loop_now
                self.sleep(max(sleep_duration, 0.001))
                continue

            if (
                worker_alive
                and status != "error"
                and isinstance(self.state.get("quota_wait"), dict)
                and role in self.state["quota_wait"]
            ):
                self._end_quota_wait(role, name, now)
                quota_wait_logged = False
                quota_wait_last_list_at = None
                quota_wait_other_states.clear()
                if status == "working":
                    initial_pane_text = pane_text
                    error_first_seen.clear()

            if timed_out:
                return ConclusionResult("timeout", pane)

            has_503, error_503_line = (
                self.detect_gemini_503(pane_text) if not has_quota else (False, "")
            )

            if status in ("idle", "done") and has_503:
                non_empty = [l.strip() for l in pane_text.splitlines() if l.strip()]
                clean_lines = [RE_ANSI_ESCAPE.sub("", l).strip() for l in non_empty]
                last_lines = clean_lines[-5:] if clean_lines else []
                is_error_last = any(
                    RE_GEMINI_503.search(l) or RE_GEMINI_503_RETRY.search(l)
                    for l in last_lines
                )
                screen_progressed = self.has_new_non_503_output(
                    pane_text, gemini_503_prompt_sent_pane
                )
                if gemini_503_count > 0 and (not is_error_last or screen_progressed):
                    self.log(
                        f"wait_for_conclusion [{role}]: worker {name} recovered from 503 "
                        f"(is_error_last={is_error_last}, screen_progressed={screen_progressed}), resuming normal wait"
                    )
                    gemini_503_count = 0
                    gemini_503_last_attempt_time = None
                    gemini_503_prompt_sent_pane = None
                    gemini_503_active = False
                    stall_start_time = None
                    last_pane_text_for_stall = None
                    last_stall_status = None
                else:
                    gemini_503_active = True
                    if gemini_503_last_attempt_time is None:
                        gemini_503_last_attempt_time = now

                    if gemini_503_count < len(self.gemini_503_retry_intervals):
                        target_interval = self.gemini_503_retry_intervals[gemini_503_count]
                        if (now - gemini_503_last_attempt_time) >= target_interval:
                            if name.startswith(f"{self.prefix}-"):
                                self.log(
                                    f"wait_for_conclusion [{role}]: worker {name} Gemini 503 detected "
                                    f"(attempt {gemini_503_count + 1}/{len(self.gemini_503_retry_intervals)}), sending 继续"
                                )
                                self._send(name, "继续")
                            gemini_503_count += 1
                            gemini_503_last_attempt_time = now
                            gemini_503_prompt_sent_pane = pane_text
                    else:
                        target_interval = self.gemini_503_retry_intervals[-1]
                        if (now - gemini_503_last_attempt_time) >= target_interval:
                            if role != "review":
                                current_worker = self.state.get("workers", {}).get(role, {})
                                current_model = current_worker.get("model", "")
                                if not current_model:
                                    m = re.search(r"model\s+([A-Za-z0-9._-]+)", error_503_line)
                                    if m:
                                        current_model = m.group(1)
                                self.log(
                                    f"wait_for_conclusion [{role}]: worker {name} 3 503 retries exhausted, "
                                    f"redispatching with avoid_model={current_model}"
                                )
                                pane = self.redispatch_worker(
                                    role,
                                    "capacity",
                                    avoid_model=current_model or None,
                                    error_line=error_503_line,
                                )
                                gemini_503_count = 0
                                gemini_503_last_attempt_time = None
                                gemini_503_prompt_sent_pane = None
                                gemini_503_active = False
                                stall_start_time = None
                                last_pane_text_for_stall = None
                                last_stall_status = None
                                first_settle_time = None
                                quiet_start_time = None
                                last_completion_seq = None
                                wait_started = time.time()
                                last_output_change_at = wait_started
                                initial_pane_text = None
                                last_pane_text = None
                            else:
                                self.log(
                                    f"wait_for_conclusion [{role}]: worker {name} 3 503 retries exhausted for non-implement role, waking worker-error"
                                )
                                self.wake(
                                    "worker-error",
                                    f"issue={self.issue} role={role} agent={name} line={error_503_line[:200]}",
                                )
                                return ConclusionResult("worker-error", error_503_line)
            else:
                if status == "working":
                    screen_progressed = self.has_new_non_503_output(
                        pane_text, gemini_503_prompt_sent_pane
                    )
                    if screen_progressed:
                        gemini_503_count = 0
                        gemini_503_last_attempt_time = None
                        gemini_503_prompt_sent_pane = None
                        gemini_503_active = False

            deferring_quota_hop = False
            if not gemini_503_active:
                # 2. Quota, rate-limit, and error text. Quota-shaped text keeps
                # the `429` conclusion each non-review role already dispatched on;
                # every other feature is a `worker-error`. Both obey the same rule:
                # a settled worker counts at once, a working one must persist.
                stalled = self.detect_worker_stall(
                    status,
                    pane_text,
                    worker_alive,
                    error_first_seen,
                    initial_pane_text,
                    screen_changed,
                    has_progress,
                )
                if stalled is not None:
                    if (
                        stalled[0] == "429"
                        and self.is_agy_swap_worker(role)
                        and not agy_swap_no_other_account(pane_text)
                    ):
                        if quota_hop_first_seen is None:
                            quota_hop_first_seen = now
                        if (now - quota_hop_first_seen) >= AGY_SWAP_HOP_GRACE:
                            return ConclusionResult(*stalled)
                        deferring_quota_hop = True
                    else:
                        return ConclusionResult(*stalled)
            if quota_hop_first_seen is not None and status == "working" and not has_quota:
                quota_hop_first_seen = None

            # 2b. Claude Code API-error retry & background wait (#852), plus agy
            # background wait (#2393). API errors apply only to a live Claude Code
            # worker; background commands keep live Claude Code or agy workers waiting.
            api_line = ""
            background_tasks = 0
            if worker_alive and not gemini_503_active and status in ("idle", "done", "working"):
                agy_tasks = 0
                if status in ("idle", "done"):
                    api_line = api_error_on_screen(pane_text)
                    if not api_line:
                        background_tasks = background_tasks_on_screen(pane_text)
                    agy_tasks = agy_background_tasks_on_screen(pane_text)
                if api_line or background_tasks or agy_tasks or api_error_active:
                    kind = self.worker_agent_kind(name)
                    if kind != "claude":
                        api_line = ""
                        background_tasks = agy_tasks if kind == "agy" else 0
            if background_tasks == 0 and self.self_heal_peek(role).get("background_since") is not None:
                self.end_background_wait(role, name)
                background_cap_logged = False

            if (
                api_error_active
                and status in ("idle", "done")
                and not api_line
                and has_new_api_retry_output(pane_text, api_error_snapshot)
            ):
                self.end_api_error(role, name)
                api_error_active = False
                api_error_last_attempt_time = None
                api_error_snapshot = None
            elif (
                not api_error_active
                and not api_line
                and worker_alive
                and status in ("idle", "done")
                and int(self.self_heal_peek(role).get("api_retries", 0) or 0) > 0
            ):
                # A count left by an earlier relay run, with no error on screen now.
                self.end_api_error(role, name)

            if worker_alive and (api_line or api_error_active) and status in ("idle", "done", "working"):
                if api_line:
                    api_error_last_line = api_line
                if not api_error_active:
                    api_error_active = True
                    api_error_last_attempt_time = now
                    api_error_snapshot = pane_text
                    self.log(
                        f"wait_for_conclusion [{role}]: worker {name} stopped on a temporary API error: "
                        f"{api_error_last_line[:120]}"
                    )
                if status != "working":
                    retries = int(self.self_heal_peek(role).get("api_retries", 0) or 0)
                    intervals = self.api_error_retry_intervals
                    if retries < len(intervals):
                        if now - api_error_last_attempt_time >= intervals[retries]:
                            if name.startswith(f"{self.prefix}-"):
                                self._send(name, API_ERROR_PROMPT)
                            self.note_self_heal(
                                role, "api-retry", "api-error", f"agent={name} line={api_error_last_line[:120]}"
                            )
                            api_error_last_attempt_time = now
                            api_error_snapshot = pane_text
                    elif now - api_error_last_attempt_time >= intervals[-1]:
                        self.log(
                            f"wait_for_conclusion [{role}]: worker {name} still on the API error after "
                            f"{len(intervals)} retries, waking api-error"
                        )
                        return ConclusionResult("api-error", api_error_last_line)
                # The episode pauses the settle, stall and deadline timers.
                self.sleep(max(min(self.settle_retry_interval, min(self.api_error_retry_intervals)), 0.001))
                continue

            if background_tasks > 0:
                record = self.self_heal_record(role)
                if record.get("background_since") is None:
                    record["background_since"] = now
                    self.save_state()
                    self.log(f"SELF-HEAL: background-wait start role={role} agent={name} tasks={background_tasks}")
                elapsed = now - float(record["background_since"])
                if elapsed < self.background_wait_cap:
                    # Waiting on its own shells is not a settle, stall or quiet period.
                    first_settle_time = None
                    quiet_start_time = None
                    stall_start_time = None
                    last_pane_text_for_stall = None
                    last_stall_status = None
                    self.sleep(max(self.settle_retry_interval, 0.001))
                    continue
                if not background_cap_logged:
                    background_cap_logged = True
                    stamp = datetime.now(timezone.utc).strftime("%H:%MZ")
                    self.log(f"SELF-HEAL: background-wait cap role={role} agent={name} tasks={background_tasks}")
                    record["tried"].append(f"background-wait:{int(elapsed // 60)}m@{stamp}")
                    self.save_state()

            # 3. blocked: recheck once after a wait. Claude Code auto-denies a
            # prompt it considers dangerous within seconds and the worker goes on,
            # so only a worker still blocked after the wait is a real block.
            if status == "blocked":
                now = self.clock()
                if blocked_first_seen is None:
                    blocked_first_seen = now
                pane_before = RE_ANSI_ESCAPE.sub("", pane_text or "")
                self.log(
                    f"wait_for_conclusion [{role}]: worker {name} blocked, rechecking after {self.blocked_recheck_seconds:g}s"
                )
                self.sleep(self.blocked_recheck_seconds)
                _, recheck_status, _ = self.worker_status(name)
                if recheck_status != "blocked":
                    blocked_first_seen = None
                    self._blocked_recheck_pane_changing = False
                    self._blocked_recheck_waited_seconds = None
                    self.log(
                        f"wait_for_conclusion [{role}]: worker {name} no longer blocked (status={recheck_status or 'gone'}), keep waiting"
                    )
                    continue

                recheck_pane = self.get_pane_content(pane_id=pane, name=name)
                pane_after = RE_ANSI_ESCAPE.sub("", recheck_pane or "")
                pane_changed = (pane_after != pane_before)
                elapsed = self.clock() - blocked_first_seen

                if elapsed >= self.blocked_pane_changing_cap_seconds:
                    self._blocked_recheck_pane_changing = True
                    self._blocked_recheck_waited_seconds = elapsed
                    self.log(
                        f"wait_for_conclusion [{role}]: worker {name} blocked for {elapsed:g}s "
                        f"(cap {self.blocked_pane_changing_cap_seconds:g}s reached, pane_changed={pane_changed}), waking blocked"
                    )
                    return ConclusionResult("blocked", pane)

                if pane_changed:
                    self.log(
                        f"wait_for_conclusion [{role}]: worker {name} blocked but pane changed, keep waiting"
                    )
                    continue

                self._blocked_recheck_pane_changing = False
                self._blocked_recheck_waited_seconds = None
                return ConclusionResult("blocked", pane)
            else:
                blocked_first_seen = None

            # 4. timeout (Herdr could not report a live working agent)
            if status == "timeout" and not deferring_quota_hop:
                return ConclusionResult("timeout", pane)

            # 5. error (herdr 故障直接结束，不算 settle、不重等)
            if status == "error":
                return ConclusionResult("error", pane_text)

            # 6. gone (每次重等前 herdr agent get <name>)
            if not worker_alive:
                return ConclusionResult("gone", None)

            # A worker that keeps reporting working has not settled. Keep
            # watching its pane; settle deadlines start once it stops.
            if status == "working":
                first_settle_time = None
                quiet_start_time = None
                stall_start_time = None
                last_pane_text_for_stall = None
                last_stall_status = None

                now = self.clock()
                activity_lines = self.extract_activity_lines(pane_text)
                if loop_start_time is None:
                    loop_start_time = now
                    last_activity_lines = activity_lines
                elif activity_lines != last_activity_lines:
                    self.log(
                        f"wait_for_conclusion [{role}]: activity lines changed for {name}, resetting loop timer"
                    )
                    loop_start_time = now
                    last_activity_lines = activity_lines

                if (now - loop_start_time) >= self.worker_loop_timeout:
                    has_repeated, frag, count = self.detect_loop_tag(pane_text)
                    if has_repeated:
                        counts = getattr(self, "worker_loop_counts", None)
                        if counts is None:
                            counts = self.worker_loop_counts = self.state.setdefault("worker_loop_counts", {})
                        loop_count = counts.get(name, 0) + 1
                        counts[name] = loop_count
                        if loop_count == 1:
                            max_esc_attempts = 2
                            last_wait_status = "working"
                            for attempt in range(1, max_esc_attempts + 1):
                                self.log(
                                    f"wait_for_conclusion [{role}]: worker {name} loop detected (1st time, tag='{frag}' count={count}), sending esc (attempt {attempt}/{max_esc_attempts})"
                                )
                                self._interrupt(name)
                                wait_status, elapsed = self.wait_worker_leave_working(name)
                                self.log(
                                    f"wait_for_conclusion [{role}]: worker {name} wait after esc (attempt {attempt}/{max_esc_attempts}): status={wait_status}, elapsed={elapsed:.3f}s"
                                )
                                last_wait_status = wait_status
                                if wait_status == "blocked":
                                    self.log(
                                        f"wait_for_conclusion [{role}]: worker {name} blocked after esc, prompt not sent, treating as loop"
                                    )
                                    counts[name] = 2
                                    return ConclusionResult("loop", pane)
                                if wait_status != "working":
                                    # Left working (e.g. idle or done)
                                    break

                            if last_wait_status == "working":
                                self.log(
                                    f"wait_for_conclusion [{role}]: worker {name} still working after {max_esc_attempts} esc attempts, prompt not sent, treating as loop"
                                )
                                counts[name] = 2
                                return ConclusionResult("loop", pane)

                            self.log(
                                f"wait_for_conclusion [{role}]: worker {name} left working (status={last_wait_status}), sending prompt"
                            )
                            self._send(name, "继续做完，不要重复已经做过的探索。")
                            loop_start_time = time.time()
                        else:
                            self.log(
                                f"wait_for_conclusion [{role}]: worker {name} loop detected (2nd time, tag='{frag}' count={count})"
                            )
                            return ConclusionResult("loop", pane)

                self.sleep(self.poll_interval)
                continue
            else:
                loop_start_time = None
                last_activity_lines = None

            if status in ("idle", "done") and not gemini_503_active and not deferring_quota_hop:
                stall_limit = (
                    self.done_stall_timeout
                    if status == "done"
                    else self.worker_stall_timeout
                )
                if last_pane_text_for_stall is None:
                    last_pane_text_for_stall = pane_text
                    stall_start_time = now
                    last_stall_status = status
                elif pane_text != last_pane_text_for_stall:
                    self.log(
                        f"wait_for_conclusion [{role}]: pane text changed for {name}, resetting stall timer"
                    )
                    last_pane_text_for_stall = pane_text
                    stall_start_time = now
                    last_stall_status = status
                elif status != last_stall_status:
                    self.log(
                        f"wait_for_conclusion [{role}]: worker {name} status changed "
                        f"({last_stall_status} -> {status}), resetting stall timer"
                    )
                    last_pane_text_for_stall = pane_text
                    stall_start_time = now
                    last_stall_status = status
                else:
                    elapsed = now - stall_start_time
                    if elapsed >= stall_limit:
                        # Settled with no new output for a whole stall window: the
                        # caller's self-heal prompts, replaces, then wakes.
                        self.log(
                            f"wait_for_conclusion [{role}]: worker {name} stalled in {status} for {stall_limit}s, no conclusion"
                        )
                        return ConclusionResult(
                            "stalled",
                            f"issue={self.issue} role={role} agent={name}",
                        )
            elif deferring_quota_hop:
                stall_start_time = None
                last_pane_text_for_stall = None
                last_stall_status = None

            if first_settle_time is None:
                first_settle_time = now
                quiet_start_time = now
                last_completion_seq = completion_seq
            else:
                if (
                    completion_seq is not None
                    and last_completion_seq is not None
                    and completion_seq > last_completion_seq
                ):
                    self.log(
                        f"wait_for_conclusion [{role}]: completion_seq increased ({last_completion_seq} -> {completion_seq}), resetting quiet deadline timer"
                    )
                    quiet_start_time = now
                if completion_seq is not None:
                    last_completion_seq = completion_seq

            if gemini_503_active or deferring_quota_hop:
                first_settle_time = now
                quiet_start_time = now

            # 7. 到时限
            if not gemini_503_active and not deferring_quota_hop:
                if (now - first_settle_time) >= self.settle_total_deadline:
                    self.log(
                        f"wait_for_conclusion [{role}]: total deadline ({self.settle_total_deadline}s) reached"
                    )
                    if role == "review":
                        conclusion = find_fn()
                        if conclusion:
                            return ConclusionResult("conclusion", conclusion)
                    return ConclusionResult("deadline", None)
                if quiet_start_time is not None and (now - quiet_start_time) >= self.settle_quiet_deadline:
                    self.log(
                        f"wait_for_conclusion [{role}]: quiet deadline ({self.settle_quiet_deadline}s) reached"
                    )
                    if role == "review":
                        conclusion = find_fn()
                        if conclusion:
                            return ConclusionResult("conclusion", conclusion)
                    return ConclusionResult("deadline", None)

            # 未到时限就重等
            sleep_duration = self.settle_retry_interval
            if gemini_503_active:
                sleep_duration = min(sleep_duration, min(self.gemini_503_retry_intervals))
            if deferring_quota_hop and quota_hop_first_seen is not None:
                remaining = AGY_SWAP_HOP_GRACE - (now - quota_hop_first_seen)
                if remaining > 0:
                    sleep_duration = min(sleep_duration, remaining)
            if (
                status in ("idle", "done")
                and not gemini_503_active
                and not deferring_quota_hop
                and stall_start_time is not None
            ):
                stall_limit = (
                    self.done_stall_timeout
                    if status == "done"
                    else self.worker_stall_timeout
                )
                remaining_stall = stall_limit - (now - stall_start_time)
                if remaining_stall > 0:
                    sleep_duration = min(sleep_duration, remaining_stall)
            self.sleep(max(sleep_duration, 0.001))

    def target_is_behind(self, head: str) -> bool:
        """Whether origin/<target> has commits that PR head *head* does not contain (#1020).

        Anything git cannot answer (exit other than 0 or 1) counts as not behind,
        so an unreadable state never triggers an update.
        """
        self.run_cmd(["git", "fetch", "origin", self.target])
        res = self.run_cmd(["git", "merge-base", "--is-ancestor", f"origin/{self.target}", head])
        if res.returncode not in (0, 1):
            present, _ = self.ensure_commit_local(head)
            if present:
                res = self.run_cmd(
                    ["git", "merge-base", "--is-ancestor", f"origin/{self.target}", head]
                )
        return res.returncode == 1

    def update_pr_branch(
        self,
        stage: str,
        pr: int,
        head: str,
        queue_since: float | None = None,
    ) -> tuple[str, str]:
        """Bring the PR up to the target with GitHub's update-branch (#1020).

        stage is `review` or `merge`. Returns (status, head):
        - ("current", head): nothing to do, or an earlier try for this head failed;
        - ("updated", new_head): GitHub made a merge commit; it is fetched, recorded
          in state["branch_updates"] and state["head"] is the new head;
        - ("moved", new_head): the head changed but is not that merge (somebody
          else pushed meanwhile); nothing is recorded and the caller looks again;
        - ("conflict", head): GitHub refused with a merge conflict;
        - ("failed", head): another error; the same head is not tried again.
        At the per-issue limit it wakes `update-branch-limit` and does not call.
        Before it calls, it takes one of the project's UPDATE_SLOT_LIMIT update slots
        and waits in line when none is free (#1519); queue_since (epoch seconds) puts
        a PR that was held for a fix ticket in line by when it was held.
        """
        if not head or self.state.get("update_branch_failed_head") == head:
            return "current", head
        if not self.target_is_behind(head):
            return "current", head
        updates = self.state.get("branch_updates")
        count = len(updates) if isinstance(updates, list) else 0
        if count >= self.update_branch_limit:
            self.wake("update-branch-limit", f"PR #{pr} {count}")
        self._acquire_update_slot(pr, head, queue_since)
        if stage == "merge":
            # Remember the checks seen before the update, so an empty rollup right
            # after it keeps waiting (#690).
            self.read_check_rollup(pr)
        repo_nwo = self.get_repo_name_with_owner()
        res = self.gh(
            [
                "api", "-X", "PUT",
                f"repos/{repo_nwo}/pulls/{pr}/update-branch",
                "-f", f"expected_head_sha={head}",
            ]
        )
        if res.returncode != 0:
            text = (res.stderr or res.stdout or "").strip()
            self.log(f"update-branch {stage}: PR #{pr} head {head[:7]} refused: {text[:200]}")
            self._release_update_slot()
            self.state["update_branch_failed_head"] = head
            if "conflict" in text.lower():
                self.save_state()
                return "conflict", head
            self.save_state()
            return "failed", head

        new_head = head
        for attempt in range(self.update_branch_wait_attempts):
            view = self.gh(["pr", "view", str(pr), "--json", "headRefOid"])
            if view.returncode == 0:
                try:
                    new_head = str(json.loads(view.stdout).get("headRefOid") or head)
                except Exception:
                    new_head = head
            if new_head != head:
                break
            self.sleep(max(min(self.poll_interval, 5.0), 0.001))
        if new_head == head:
            self.log(f"update-branch {stage}: PR #{pr} head did not change after the call")
            self._release_update_slot()
            self.state["update_branch_failed_head"] = head
            self.save_state()
            return "failed", head

        # Only GitHub's own merge of the target into `head` is the relay's update:
        # two parents, the first is `head`, the second is on origin/<target>. A
        # head somebody pushed while the call was running is not recorded, so it
        # inherits no DONE and goes the existing way (FAIL gate, re-review,
        # sha-mismatch).
        present, _ = self.ensure_commit_local(new_head)
        if present:
            parents = self.run_cmd(["git", "rev-list", "--parents", "-n", "1", new_head])
            parts = parents.stdout.strip().split()
            is_update = False
            if len(parts) == 3 and parts[1] == head:
                anc = self.run_cmd(
                    ["git", "merge-base", "--is-ancestor", parts[2], f"origin/{self.target}"]
                )
                is_update = anc.returncode == 0
        else:
            is_update = False
        if not is_update:
            self.log(
                f"update-branch {stage}: PR #{pr} head {new_head[:7]} is not the merge of "
                f"{self.target} into {head[:7]}; not recorded"
            )
            self.state["head"] = new_head
            self.save_state()
            return "moved", new_head
        self.state.setdefault("branch_updates", []).append(
            {
                "from": head,
                "to": new_head,
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "stage": stage,
            }
        )
        self.state["head"] = new_head
        self.save_state()
        self.log(f"update-branch {stage}: PR #{pr} head {head[:7]} -> {new_head[:7]}")
        return "updated", new_head

    # --- update slots (#1519) ---------------------------------------------------

    def _update_slot_paths(self) -> tuple[Path, Path]:
        return self.coord_dir / UPDATE_SLOT_FILE, self.coord_dir / UPDATE_SLOT_LOCK

    def _with_update_slots(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Read, change and write update-slots.json under an exclusive lock.

        The file is `{"seq": n, "holders": [...], "waiters": [...]}`. `change`
        edits it in place and its return value is returned. An unreadable file
        is started over.
        """
        slot_path, lock_path = self._update_slot_paths()
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data: dict[str, Any] = {}
            if slot_path.is_file():
                try:
                    loaded = json.loads(slot_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, ValueError):
                    self.log(f"{UPDATE_SLOT_FILE} 读不出来，重新开始记")
            for key in ("holders", "waiters"):
                if not isinstance(data.get(key), list):
                    data[key] = []
                data[key] = [item for item in data[key] if isinstance(item, dict)]
            if not isinstance(data.get("seq"), int):
                data["seq"] = 0
            result = change(data)
            tmp = slot_path.with_name(slot_path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, slot_path)
            return result
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @staticmethod
    def _pid_is_gone(pid: Any) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return False

    def _update_slot_checks_concluded(self, holder: dict[str, Any]) -> bool:
        """True when the held PR's updated head has a result on every check.

        After the first full read of a holder, conditional GETs on the PR and on
        the head's check runs and status decide whether to read again (#2609):
        when all answer 304 the last result stands and no GraphQL is spent. A
        change, a failed probe, or CI_ROLLUP_FALLBACK_INTERVAL since the last full
        read reads the whole rollup again.
        """
        pr = holder.get("pr")
        if not isinstance(pr, int):
            return True
        key = self._update_slot_key(holder)
        seen = self._update_slot_seen.get(key)
        if seen is not None:
            marker = self.github_update_marker("pull", pr)
            # All three are asked every round, so each keeps a fresh ETag.
            changed, failed = self._ci_probe_changed(str(seen["head"]))
            moved = marker is None or marker != seen.get("marker") or changed or failed
            seen["marker"] = marker
            if not moved and self.clock() - float(seen["at"]) < CI_ROLLUP_FALLBACK_INTERVAL:
                return bool(seen["concluded"])
        concluded, head = self._update_slot_read_checks(holder, pr)
        if head is None:
            self._update_slot_seen.pop(key, None)
        else:
            self._update_slot_seen[key] = {
                "head": head,
                "concluded": concluded,
                "at": self.clock(),
                "marker": seen.get("marker") if seen is not None else None,
            }
        return concluded

    def _update_slot_read_checks(
        self, holder: dict[str, Any], pr: int
    ) -> tuple[bool, str | None]:
        """Read the held PR's whole rollup: (concluded, head), head None when unread."""
        try:
            res = self.gh(
                ["pr", "view", str(pr), "--json", "statusCheckRollup,headRefOid,state"]
            )
            if res.returncode != 0:
                return False, None
            view = json.loads(res.stdout)
        except Exception:
            return False, None
        if not isinstance(view, dict):
            return False, None
        head = view.get("headRefOid")
        head = str(head) if isinstance(head, str) and head else None
        if str(view.get("state") or "").upper() in ("MERGED", "CLOSED"):
            return True, head
        # Until the PR's head is no longer the one before the update, the checks
        # on it are the old ones.
        if head is None or head == holder.get("from"):
            return False, head
        rollup = view.get("statusCheckRollup")
        if not isinstance(rollup, list):
            return False, None
        rows = self._selected_rollup_checks(rollup)
        if not rows:
            return False, head
        return all(self._check_outcome(row)[0] != "pending" for row in rows), head

    def _acquire_update_slot(self, pr: int, head: str, queue_since: float | None) -> None:
        """Take one update slot for this relay's PR, waiting in line for it (#1519).

        Waiting logs 「等更新名额（前面还有 N 张）」 and never wakes the lead.
        """
        if not self.coord_dir.is_dir():
            return
        me = {"issue": self.issue, "pr": pr, "pid": os.getpid()}
        logged_ahead: int | None = None

        def enter(data: dict[str, Any]) -> None:
            data["holders"] = [h for h in data["holders"] if h.get("issue") != self.issue]
            data["waiters"] = [w for w in data["waiters"] if w.get("issue") != self.issue]
            data["seq"] += 1
            data["waiters"].append(
                {
                    **me,
                    "key": queue_since if queue_since is not None else self.clock(),
                    "seq": data["seq"],
                }
            )

        def try_take(
            data: dict[str, Any], concluded: set[tuple[Any, Any, Any]]
        ) -> tuple[int, list[dict[str, Any]]] | None:
            """Take the slot (returns None) or return (PRs ahead, holders).

            Only the local file is read and written here: the lock is never held
            across a gh call or a wake.
            """
            now = self.clock()
            data["waiters"] = [w for w in data["waiters"] if not self._pid_is_gone(w.get("pid"))]
            data["holders"] = [
                h
                for h in data["holders"]
                if not self._pid_is_gone(h.get("pid"))
                and now - float(h.get("at") or 0) < UPDATE_SLOT_MAX_AGE_SECONDS
                and self._update_slot_key(h) not in concluded
            ]
            waiters = sorted(
                data["waiters"],
                key=lambda w: (float(w.get("key") or 0), int(w.get("seq") or 0)),
            )
            free = UPDATE_SLOT_LIMIT - len(data["holders"])
            place = next(
                (i for i, w in enumerate(waiters) if w.get("issue") == self.issue), len(waiters)
            )
            if place < free:
                data["waiters"] = [w for w in data["waiters"] if w.get("issue") != self.issue]
                data["holders"].append({**me, "at": now, "from": head})
                return None
            return place + len(data["holders"]), [dict(h) for h in data["holders"]]

        self._update_slot_touched = True
        try:
            self._with_update_slots(enter)
        except OSError as exc:
            self.wake("error", f"state _acquire_update_slot: {UPDATE_SLOT_FILE} failed: {exc}")
        taken = False
        try:
            while True:
                try:
                    blocked = self._with_update_slots(lambda data: try_take(data, set()))
                    if blocked is not None and len(blocked[1]) >= UPDATE_SLOT_LIMIT:
                        # The holders' checks are read with the lock let go: a gh
                        # call can wait out a rate limit.
                        concluded = {
                            self._update_slot_key(h)
                            for h in blocked[1]
                            if self._update_slot_checks_concluded(h)
                        }
                        if concluded:
                            blocked = self._with_update_slots(
                                lambda data: try_take(data, concluded)
                            )
                except OSError as exc:
                    self.wake("error", f"state _acquire_update_slot: {UPDATE_SLOT_FILE} failed: {exc}")
                if blocked is None:
                    taken = True
                    return
                ahead = blocked[0]
                if ahead != logged_ahead:
                    self.log(f"等更新名额（前面还有 {ahead} 张）")
                    logged_ahead = ahead
                self.sleep(UPDATE_SLOT_POLL_SECONDS)
        finally:
            if not taken:
                self._drop_update_slot_waiter()

    @staticmethod
    def _update_slot_key(holder: dict[str, Any]) -> tuple[Any, Any, Any]:
        return holder.get("issue"), holder.get("pr"), holder.get("at")

    def _drop_update_slot_waiter(self) -> None:
        def drop(data: dict[str, Any]) -> None:
            data["waiters"] = [w for w in data["waiters"] if w.get("issue") != self.issue]

        try:
            self._with_update_slots(drop)
        except OSError:
            pass

    def _release_update_slot(self) -> None:
        """Give this relay's update slot back (the PR was not updated, or the relay is leaving).

        Does nothing, and takes no lock, for a relay that never used the slot file.
        """
        if not self._update_slot_touched or not self.coord_dir.is_dir():
            return
        self._update_slot_touched = False

        def drop(data: dict[str, Any]) -> None:
            data["holders"] = [h for h in data["holders"] if h.get("issue") != self.issue]
            data["waiters"] = [w for w in data["waiters"] if w.get("issue") != self.issue]

        try:
            self._with_update_slots(drop)
        except OSError:
            pass

    def sync_worker_workspace(self, worktree: Path) -> None:
        """Bring a worker's workspace to the PR branch the relay updated (#1020).

        The merge commit GitHub made is not in the worker's local branch, so the
        fixer brief would BLOCK and the worker's push would be refused. Only runs
        once the relay has recorded an update. A clean workspace is fetched and
        fast-forwarded; anything else is left as it is and the existing path (the
        worker's own BLOCKED, then a wake) answers.
        """
        if not self.state.get("branch_updates"):
            return
        branch = f"issue-{self.issue}"
        status = self.run_cmd(["git", "-C", str(worktree), "status", "--porcelain"])
        if status.returncode != 0 or status.stdout.strip():
            self.log(f"workspace {worktree}: not synced to {branch} (unreadable or not clean)")
            return
        fetched = self.run_cmd(["git", "-C", str(worktree), "fetch", "origin", branch])
        if fetched.returncode != 0:
            self.log(f"workspace {worktree}: fetch {branch} failed: {fetched.stderr.strip()[:200]}")
            return
        merged = self.run_cmd(["git", "-C", str(worktree), "merge", "--ff-only", "FETCH_HEAD"])
        if merged.returncode != 0:
            self.log(
                f"workspace {worktree}: not fast-forwarded to {branch}: "
                f"{(merged.stderr or merged.stdout).strip()[:200]}"
            )

    def get_trial_merge_conflicts(self, target: str, head_sha: str) -> list[str]:
        self.run_cmd(["git", "fetch", "origin", target])
        tmp_dir = tempfile.mkdtemp(prefix="relay-trial-merge-")
        try:
            res_add, tried = self.run_worktree_add(
                ["git", "worktree", "add", "--detach", tmp_dir, head_sha]
            )
            if res_add.returncode != 0:
                self.wake(
                    "error",
                    f"worktree get_trial_merge_conflicts: git worktree add failed: {res_add.stderr.strip() or res_add.stdout.strip()} tried={tried}",
                )
            self.run_cmd(["git", "-C", tmp_dir, "merge", "--no-commit", "--no-ff", f"origin/{target}"])
            res = self.run_cmd(["git", "-C", tmp_dir, "diff", "--name-only", "--diff-filter=U"])
            conflicts = [f.strip() for f in res.stdout.splitlines() if f.strip()]
            self.run_cmd(["git", "-C", tmp_dir, "merge", "--abort"])
            return conflicts
        finally:
            self.run_cmd(["git", "worktree", "remove", "--force", tmp_dir])

    def pass_head_containment(self, reviewed_head: str, current_head: str) -> str:
        """Whether the moved PR head contains the PASS head (#816).

        Returns "contains", "not_contained" (git exit 1), or "unknown" for any
        other git result, such as a PASS head that git no longer has (exit 128).
        Only the issue branch is fetched; the target branch is not needed here.
        """
        self.run_cmd(["git", "fetch", "origin", f"issue-{self.issue}"])
        res = self.run_cmd(
            ["git", "merge-base", "--is-ancestor", reviewed_head, current_head]
        )
        if res.returncode == 0:
            return "contains"
        if res.returncode == 1:
            return "not_contained"
        return "unknown"

    def ensure_commit_local(self, sha: str) -> tuple[bool, str]:
        """Make sure commit `sha` exists in the local repository (#1026).

        A head that GitHub's update-branch made exists only on the remote until
        it is fetched. Returns (True, "") when the commit is local after at most
        one fetch. Otherwise returns (False, reason) with the fetch's first error
        line, and the reason is also logged. Success is judged by cat-file, not
        by the fetch's exit code.
        """
        def present() -> bool:
            res = self.run_cmd(["git", "cat-file", "-e", f"{sha}^{{commit}}"])
            return res.returncode == 0

        if present():
            return True, ""
        fetched = self.run_cmd(["git", "fetch", "origin", sha])
        if present():
            return True, ""
        detail = (fetched.stderr or fetched.stdout).strip().splitlines()
        first_line = detail[0] if detail else f"fetch exit {fetched.returncode}"
        reason = f"commit {sha} is not available locally after fetch: {first_line}"
        self.log(f"equivalence: {reason}")
        return False, reason

    def is_merge_equivalent(
        self, current_head: str, reviewed_head: str
    ) -> tuple[bool, str]:
        present, missing_reason = self.ensure_commit_local(current_head)
        if not present:
            return False, missing_reason
        parents_res = self.run_cmd(
            ["git", "rev-list", "--parents", "-n", "1", current_head]
        )
        parts = parents_res.stdout.strip().split()
        if len(parts) != 3:
            return False, f"current_head is not a 2-parent merge commit: {parts}"
        p1 = parts[1]
        p2 = parts[2]

        if p1 != reviewed_head:
            is_parent_equiv, reason = self.is_merge_equivalent(p1, reviewed_head)
            if not is_parent_equiv:
                return False, f"first parent {p1} does not match reviewed_head {reviewed_head}: {reason}"
            base_head = p1
        else:
            base_head = reviewed_head

        # Fetch origin target to verify p2 is an ancestor of origin/<target>
        self.run_cmd(["git", "fetch", "origin", self.target])
        anc = self.run_cmd(
            ["git", "merge-base", "--is-ancestor", p2, f"origin/{self.target}"]
        )
        if anc.returncode != 0:
            return False, f"second parent {p2} is not on origin/{self.target}"

        tmp_dir = tempfile.mkdtemp(prefix="relay-equiv-")
        try:
            res_add = self.run_cmd(
                ["git", "worktree", "add", "--detach", tmp_dir, base_head]
            )
            if res_add.returncode != 0:
                return False, f"worktree add failed: {res_add.stderr.strip() or res_add.stdout.strip()}"
            self.run_cmd(["git", "-C", tmp_dir, "merge", "--no-commit", "--no-ff", p2])

            res_conf = self.run_cmd(
                ["git", "-C", tmp_dir, "diff", "--name-only", "--diff-filter=U"]
            )
            conflicts = [f.strip() for f in res_conf.stdout.splitlines() if f.strip()]
            for c in conflicts:
                if not (c.startswith("memory/") or c.startswith(".changeset/")):
                    return False, f"conflict outside memory/ or .changeset/: {c}"

            for p in ("memory", ".changeset"):
                chk = self.run_cmd(
                    ["git", "-C", tmp_dir, "cat-file", "-e", f"{current_head}:{p}"]
                )
                if chk.returncode == 0:
                    self.run_cmd(
                        ["git", "-C", tmp_dir, "checkout", current_head, "--", p]
                    )
                    self.run_cmd(["git", "-C", tmp_dir, "add", "-A", p])

            diff_res = self.run_cmd(
                ["git", "-C", tmp_dir, "diff", "--cached", current_head, "--", ".", ":!memory", ":!.changeset"]
            )
            if diff_res.stdout.strip():
                return False, f"diff outside memory/.changeset:\n{diff_res.stdout.strip()}"

            return True, "equivalent"
        finally:
            self.run_cmd(["git", "-C", tmp_dir, "merge", "--abort"])
            self.run_cmd(["git", "worktree", "remove", "--force", tmp_dir])

    def get_last_reviewed_pass_head(
        self, pr_comments: list[dict[str, Any]]
    ) -> str | None:
        latest_verdict: str | None = None
        latest_pass_sha: str | None = None
        for c in reversed(pr_comments):
            kind, sha = parse_review_conclusion(c.get("body", ""))
            if kind in ("pass", "fail"):
                latest_verdict = kind
                if kind == "pass":
                    latest_pass_sha = sha
                break

        if latest_verdict == "fail":
            return None
        if latest_pass_sha:
            if len(latest_pass_sha) < 40:
                chk = self.run_cmd(["git", "rev-parse", "--verify", latest_pass_sha])
                if chk.returncode == 0 and len(chk.stdout.strip()) == 40:
                    latest_pass_sha = chk.stdout.strip()
            return latest_pass_sha

        reviewed_head = self.state.get("reviewed_head")
        if reviewed_head:
            failed_heads = self.state.get("failed_heads", [])
            if any(_sha_matches(fh, reviewed_head) is True for fh in failed_heads):
                return None
            return reviewed_head
        return None

    def check_conflict_only(
        self, new_head: str, pr_comments: list[dict[str, Any]]
    ) -> tuple[bool, str, list[str]]:
        if self.risk == "high":
            self.log(f"conflict-only check for {new_head}: skipped (risk is high)")
            return False, "", []

        reviewed_head = self.get_last_reviewed_pass_head(pr_comments)
        if not reviewed_head:
            self.log(f"conflict-only check for {new_head}: no previous REVIEW PASS head")
            return False, "", []

        parents_res = self.run_cmd(
            ["git", "rev-list", "--parents", "-n", "1", new_head]
        )
        parts = parents_res.stdout.strip().split()
        if len(parts) != 3:
            self.log(
                f"conflict-only check for {new_head}: not a 2-parent merge commit: {parts}"
            )
            return False, "", []
        p1 = parts[1]
        p2 = parts[2]

        chk_p1 = self.run_cmd(["git", "rev-parse", "--verify", p1])
        full_p1 = chk_p1.stdout.strip() if chk_p1.returncode == 0 else p1
        chk_rev = self.run_cmd(["git", "rev-parse", "--verify", reviewed_head])
        full_reviewed_head = chk_rev.stdout.strip() if chk_rev.returncode == 0 else reviewed_head

        if full_p1 != full_reviewed_head:
            self.log(
                f"conflict-only check for {new_head}: first parent {p1} does not match reviewed_head {reviewed_head}"
            )
            return False, "", []

        self.run_cmd(["git", "fetch", "origin", self.target])
        anc = self.run_cmd(
            ["git", "merge-base", "--is-ancestor", p2, f"origin/{self.target}"]
        )
        if anc.returncode != 0:
            self.log(
                f"conflict-only check for {new_head}: second parent {p2} is not on origin/{self.target}"
            )
            return False, "", []

        tmp_dir = tempfile.mkdtemp(prefix="relay-conflict-only-")
        try:
            res_add = self.run_cmd(
                ["git", "worktree", "add", "--detach", tmp_dir, full_reviewed_head]
            )
            if res_add.returncode != 0:
                self.log(
                    f"conflict-only check for {new_head}: worktree add failed: {res_add.stderr.strip() or res_add.stdout.strip()}"
                )
                return False, "", []

            self.run_cmd(["git", "-C", tmp_dir, "merge", "--no-commit", "--no-ff", p2])
            res_conf = self.run_cmd(
                ["git", "-C", tmp_dir, "diff", "--name-only", "--diff-filter=U"]
            )
            conflicts = sorted([f.strip() for f in res_conf.stdout.splitlines() if f.strip()])
            if not conflicts:
                self.log(
                    f"conflict-only check for {new_head}: no conflict files found between {reviewed_head} and {p2}"
                )
                return False, "", []

            for c in conflicts:
                chk = self.run_cmd(
                    ["git", "-C", tmp_dir, "cat-file", "-e", f"{new_head}:{c}"]
                )
                if chk.returncode == 0:
                    self.run_cmd(
                        ["git", "-C", tmp_dir, "checkout", new_head, "--", c]
                    )
                    self.run_cmd(["git", "-C", tmp_dir, "add", "-A", "--", c])
                else:
                    self.run_cmd(["git", "-C", tmp_dir, "rm", "-f", "--", c])

            diff_res = self.run_cmd(
                ["git", "-C", tmp_dir, "diff", "--cached", new_head]
            )
            diff_output = diff_res.stdout.strip()
            if diff_output:
                self.log(
                    f"conflict-only check for {new_head}: diff outside conflict files ({','.join(conflicts)}):\n{diff_output}"
                )
                return False, "", []

            self.log(
                f"conflict-only check for {new_head}: PASS (conflict_files={','.join(conflicts)})"
            )
            return True, full_reviewed_head, conflicts
        finally:
            self.run_cmd(["git", "-C", tmp_dir, "merge", "--abort"])
            self.run_cmd(["git", "worktree", "remove", "--force", tmp_dir])

    def check_untrusted_check_lines(
        self,
        pr_head: str,
        pr_body: str,
        pr_comments: list[dict[str, Any]],
    ) -> list[str]:
        checkq_enabled = False
        dispatch_path = self.coord_dir / "dispatch.json"
        try:
            if dispatch_path.is_file():
                data = json.loads(dispatch_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("checkq") is True:
                    checkq_enabled = True
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            checkq_enabled = False

        texts: list[str] = []
        if pr_body:
            texts.append(pr_body)
        for c in pr_comments:
            body = c.get("body", "")
            if body:
                texts.append(body)

        untrusted_notes: list[str] = []
        for text in texts:
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split(None, 4)
                if len(parts) < 5 or parts[0] != "CHECK":
                    continue
                exit_code, head_sha, target_sha, command = parts[1], parts[2], parts[3], parts[4]
                if not re.match(r"^-?\d+$", exit_code):
                    continue

                reasons: list[str] = []
                if len(head_sha) != 40 or not re.match(r"^[0-9a-fA-F]{40}$", head_sha):
                    reasons.append("head 不是 40 位 SHA")
                elif head_sha.lower() != pr_head.lower():
                    reasons.append("head 与当前 PR head 不一致")

                res_target = self.run_cmd(
                    ["git", "cat-file", "-e", f"{target_sha}^{{commit}}"]
                )
                if res_target.returncode != 0:
                    reasons.append("target 提交不存在")

                if checkq_enabled and not reasons:
                    try:
                        code_int = int(exit_code)
                    except ValueError:
                        code_int = None
                    if code_int is not None:
                        if checkq.find_receipt(head_sha, code_int) is None:
                            reasons.append("没有全机排队记录")

                if reasons:
                    reason_str = "、".join(reasons)
                    note = f"不可采信：{line}（{reason_str}）"
                    if note not in untrusted_notes:
                        untrusted_notes.append(note)
                        self.log(note)

        return untrusted_notes

    def check_changeset(self, pr_head: str) -> bool:
        config_path = self.repo / ".changeset" / "config.json"
        if not config_path.is_file():
            return True

        self.run_cmd(["git", "fetch", "origin", self.target])
        has_origin_target = (
            self.run_cmd(["git", "rev-parse", "--verify", f"origin/{self.target}"]).returncode == 0
        )
        target_ref = f"origin/{self.target}" if has_origin_target else self.target

        res = self.run_cmd(["git", "diff", "--name-status", f"{target_ref}...{pr_head}"])
        if res.returncode != 0:
            res = self.run_cmd(["git", "diff", "--name-status", target_ref, pr_head])
        if res.returncode != 0:
            self.log(f"check_changeset: git diff failed between {target_ref} and {pr_head}")
            return True

        changed_outside = False
        has_new_changeset = False

        for raw_line in res.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if not parts:
                continue
            status = parts[0]
            file_path = parts[-1].strip('"')
            norm_path = file_path.replace("\\", "/")

            if not (norm_path.startswith(".changeset/") or norm_path.startswith("memory/")):
                changed_outside = True

            if status.startswith("A") or status.startswith("R"):
                if norm_path.startswith(".changeset/") and norm_path.endswith(".md"):
                    filename = os.path.basename(norm_path)
                    if filename != "README.md" and norm_path.count("/") == 1:
                        has_new_changeset = True

        if changed_outside and not has_new_changeset:
            return False
        return True

    def handle_missing_changeset(
        self,
        pr_comments: list[dict[str, Any]] | None = None,
    ) -> None:
        pr = self.state["pr"]
        head_at_start = self.state.get("head")
        impl = self.state.get("workers", {}).get("implement", {})
        impl_worktree = Path(impl.get("worktree", self.worktree_root / f"{self.prefix}-x{self.issue}"))

        prompt_instruction = "请补一个 changeset（在 .changeset/ 下新增非 README 的 .md 描述文件），提交并 push 后重新发送 DONE。"
        repo_nwo = self.get_repo_name_with_owner()
        review_link = f"https://github.com/{repo_nwo}/pull/{pr}"

        active_role, active_name, active_pane, active_wake_detail = self._prompt_or_dispatch_repair_worker(
            worktree=impl_worktree,
            review_link=review_link,
            fixer_risk=self.risk,
            extra_instruction=prompt_instruction,
        )
        self._active_role = active_role

        def find_changeset_conclusion() -> str | None:
            iss_res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
            comments = []
            if iss_res.returncode == 0:
                try:
                    comments = json.loads(iss_res.stdout).get("comments", [])
                except Exception:
                    comments = []
            fresh_comments = self.filter_fresh_comments(comments, active_role)
            for c in reversed(fresh_comments):
                body = c.get("body", "").strip()
                if body.startswith("BLOCKED"):
                    self._last_candidate_comment[active_role] = c
                    return body
                if body.startswith("DONE "):
                    parts = body.splitlines()[0].split()
                    if len(parts) >= 2 and _sha_matches(parts[1], head_at_start) is True:
                        self.log(
                            f"handle_missing_changeset: ignoring DONE with sha {parts[1]} equal to start head ({head_at_start})"
                        )
                        continue
                    self._last_candidate_comment[active_role] = c
                    return body
            self._last_candidate_comment[active_role] = None
            return None

        while True:
            res = self.wait_healed(
                active_role,
                active_name,
                active_pane,
                find_changeset_conclusion,
                github_probe=lambda: self.github_update_marker("issue", self.issue),
                prompt=self_heal_prompt(active_role, self.issue),
                qualifies=conclusion_is_qualified,
                start_head=head_at_start,
            )
            if res.kind == "worker-error":
                self._wake_pinned(active_role, "worker-error", f"issue={self.issue} role={active_role} agent={active_name} line={res.payload[:200]}")
            if res.kind == "429":
                active_w = self.state.get("workers", {}).get(active_role, {})
                self.report_exhausted(
                    active_w.get("agent", ""),
                    active_w.get("account", ""),
                    active_w.get("model", ""),
                    res.payload,
                )
                active_pane = self.redispatch_worker(active_role, "quota", error_line=res.payload)
                active_w = self.state.get("workers", {}).get(active_role, {})
                active_name = active_w.get("name", active_name)
                active_wake_detail = active_pane
                continue
            if res.kind == "blocked":
                self.wake("blocked", f"{active_wake_detail} {self.blocked_recheck_note()}")
            if res.kind == "timeout":
                self.wake("timeout", active_wake_detail)
            if res.kind != "conclusion":
                self.wake("error", f"state handle_missing_changeset: issue={self.issue} role={active_role} unexpected wait result {res.kind}")
            break

        done_comment = res.payload
        first_line = done_comment.splitlines()[0].strip()
        if first_line.startswith("BLOCKED"):
            self.wake("blocked", first_line, role=active_role)
        parts = first_line.split()
        new_head = parts[1]

        # Verify PR exists and matches new_head.
        pr_view = self.gh(["pr", "view", str(pr), "--json", "headRefOid"])
        pr_head = new_head
        if pr_view.returncode == 0:
            try:
                pr_head = json.loads(pr_view.stdout).get("headRefOid", new_head)
            except Exception:
                pr_head = new_head
        pr_head = self.verify_done_head(
            new_head, pr=pr, initial_head=pr_head, role=active_role,
            name=active_name, pane=active_pane,
        )

        failed_heads = self.state.setdefault("failed_heads", [])
        if (
            new_head in failed_heads
            or pr_head in failed_heads
            or any(_sha_matches(fh, new_head) is True for fh in failed_heads)
            or any(_sha_matches(fh, pr_head) is True for fh in failed_heads)
        ):
            pr_head = self.heal_done_head(
                role=active_role, name=active_name, pane=active_pane, pr=pr,
                done_sha=new_head, current=pr_head, failed=failed_heads,
                need="读 what 决定：工人是否该按新 head 重报 DONE，或改单",
            )

        self.state["head"] = pr_head
        self._last_candidate_comment[active_role] = None
        self._active_role = None
        self._retry_pending_retire("review")
        if "review" in self.state.get("dispatched_at", {}):
            del self.state["dispatched_at"]["review"]
        self.save_state("waiting_review")

    def get_review_prompt(
        self,
        worktree: Path,
        pr: int,
        head: str,
        review_token: str,
        pr_comments: list[dict[str, Any]] | None = None,
        pr_body: str | None = None,
    ) -> str:
        brief_path = self.get_brief_path("review")
        if pr_comments is None or pr_body is None:
            pr_res = self.gh(["pr", "view", str(pr), "--json", "body,comments"])
            if pr_res.returncode == 0:
                try:
                    data = json.loads(pr_res.stdout)
                    if pr_comments is None:
                        pr_comments = data.get("comments", [])
                    if pr_body is None:
                        pr_body = data.get("body", "")
                except Exception:
                    pass

        is_conflict_only, reviewed_head, conflict_files = self.check_conflict_only(
            head, pr_comments or []
        )
        extra_scope = ""
        if is_conflict_only and reviewed_head and conflict_files:
            extra_scope = f" SCOPE=conflict-only REVIEWED={reviewed_head} CONFLICT_FILES={','.join(conflict_files)}"

        untrusted_notes = self.check_untrusted_check_lines(
            head, pr_body or "", pr_comments or []
        )
        extra_untrusted = ""
        if untrusted_notes:
            extra_untrusted = "\n" + "\n".join(untrusted_notes)

        return (
            f"Read and follow {brief_path} exactly. "
            f"Parameters: ISSUE={self.issue} PR={pr} "
            f"WORKTREE={worktree} TARGET={self.target} "
            f"REVIEW_TOKEN={review_token}{extra_scope}."
            f"{extra_untrusted}"
        )

    def run_cleanup(self) -> None:
        cleanup_script = self.find_script("cleanup.py")
        if not cleanup_script:
            self.log("cleanup.py not found, skipping cleanup")
            return
        cmd = [
            sys.executable,
            str(cleanup_script),
            "--prefix",
            self.prefix,
            "--repo",
            str(self.repo),
            "--worktree-root",
            str(self.worktree_root),
            "--self",
            str(self.issue),
            "--keep",
            f"{self.prefix}-q{self.issue}",
        ]
        res = self.run_cmd(cmd)
        self.log(f"cleanup.py finished with {res.returncode}")

    def run_stats(
        self,
        verdict: str,
        review_model: str,
        round_num: int | None = None,
        sha: str | None = None,
        fail_categories: str | list[str] | list[int] | None = None,
    ) -> None:
        stats_script = self.find_script("stats.py")
        if not stats_script:
            self.log("stats.py not found, skipping stats recording")
            return

        head = sha or self.state.get("head") or ""
        failed_heads = self.state.setdefault("failed_heads", [])
        if round_num is None:
            if verdict == "FAIL" and head in failed_heads:
                round_num = failed_heads.index(head) + 1
            else:
                round_num = self.state.get("round", len(failed_heads) + 1)

        key = f"{round_num}:{verdict}:{head}"
        self.record_stage_time(
            f"review_{verdict.lower()}",
            verdict=verdict,
            round=round_num,
            sha=head,
        )
        recorded = self.state.setdefault("stats_recorded", [])
        if key in recorded:
            self.log(f"stats already recorded for {key}, skipping")
            return

        impl = self.state.get("workers", {}).get("implement", {})
        cmd = [
            sys.executable,
            str(stats_script),
            "record",
            "--project",
            self.prefix,
            "--issue",
            str(self.issue),
            "--round",
            str(round_num),
            "--verdict",
            verdict,
            "--impl-agent",
            impl.get("agent", ""),
            "--impl-account",
            impl.get("account", ""),
            "--impl-model",
            impl.get("model", ""),
            "--review-model",
            review_model,
            "--risk",
            self.risk,
        ]
        if fail_categories:
            if isinstance(fail_categories, (list, tuple)):
                cats_str = ",".join(str(c) for c in fail_categories)
            else:
                cats_str = str(fail_categories).strip()
            if cats_str:
                cmd.extend(["--fail-categories", cats_str])
        if impl.get("effort"):
            cmd.extend(["--impl-effort", impl["effort"]])
        review_effort = self.state.get("workers", {}).get("review", {}).get("effort")
        if review_effort:
            cmd.extend(["--review-effort", review_effort])
        if self.state.get("workers", {}).get("review", {}).get("same_model"):
            cmd.append("--same-model")
        res = self.run_cmd(cmd)
        self.log(f"stats.py finished with {res.returncode}")
        recorded.append(key)
        self.save_state()

    def record_stat_event(
        self,
        command: str,
        key: str,
        arguments: list[str],
    ) -> bool:
        stats_script = self.find_script("stats.py")
        if not stats_script:
            self.log(f"stats.py not found, skipping {command}")
            return False

        recorded = self.state.setdefault("stats_recorded", [])
        if not isinstance(recorded, list):
            recorded = []
            self.state["stats_recorded"] = recorded
        if key in recorded:
            self.log(f"stats already recorded for {key}, skipping")
            return False

        cmd = [
            sys.executable,
            str(stats_script),
            command,
            "--project",
            self.prefix,
            "--issue",
            str(self.issue),
            *arguments,
        ]
        res = self.run_cmd(cmd)
        self.log(f"{command} finished with {res.returncode}")
        if res.returncode != 0:
            return False
        recorded.append(key)
        self.save_state()
        return True

    def record_delivery_stat(self, sha: str) -> None:
        dispatched_at = (
            self.state.get("implement_dispatched_at")
            or self.state.get("dispatched_at", {}).get("implement", "")
        )
        merged_at = (
            self.state.get("stage_times", {}).get("merged_at")
            or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        arguments = ["--merged-at", merged_at, "--risk", self.risk]
        if dispatched_at:
            arguments[0:0] = ["--dispatched-at", dispatched_at]
        stage_times = self.state.get("stage_times")
        if stage_times:
            if "first_implement_dispatched_at" not in stage_times and dispatched_at:
                stage_times["first_implement_dispatched_at"] = dispatched_at
            if "merged_at" not in stage_times:
                stage_times["merged_at"] = merged_at
            arguments.extend(["--stage-times", json.dumps(stage_times, ensure_ascii=False)])
        self.record_stat_event(
            "record-delivery",
            f"delivery:{sha}",
            arguments,
        )

    def record_test_defect_stats(self) -> None:
        res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
        if res.returncode != 0:
            self.log(f"skipping test-defect stats: gh issue view exited {res.returncode}")
            return
        try:
            data = json.loads(res.stdout)
        except Exception as exc:
            self.log(f"skipping test-defect stats: invalid json from gh issue view ({exc})")
            return
        comments = data.get("comments", []) if isinstance(data, dict) else []
        if not isinstance(comments, list):
            return
        valid_rules = lead_stats.load_valid_rule_numbers()
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            body = comment.get("body")
            if not isinstance(body, str) or not body.strip():
                continue
            first_line = _comment_first_line(comment)
            if not re.match(r"^DONE(?:\s|$)", first_line):
                continue
            for raw_line in body.splitlines():
                stripped = raw_line.strip()
                if not lead_stats.RE_TEST_DEFECT_PREFIX.match(stripped):
                    continue
                parsed = lead_stats.parse_test_defect_line(stripped, valid_rules)
                if parsed is None:
                    self.log(f"invalid test defect line in issue #{self.issue}: {stripped}")
                    continue
                test_file, defect_type, cause = parsed
                key = f"test-defect:{test_file}:{defect_type}:{cause}"
                self.record_stat_event(
                    "record-test-defect",
                    key,
                    ["--test-file", test_file, "--type", defect_type, "--cause", cause],
                )

    def record_main_red_stat(self, sha: str, failure: str = "") -> None:
        arguments = ["--sha", sha]
        if failure:
            # One token, so a failure line such as "-}" is not read as an option.
            arguments.append(f"--failure={failure}")
        self.record_stat_event(
            "record-main-red",
            f"main-red:{sha}",
            arguments,
        )

    def step_test_writer(self) -> None:
        """Sets up worktree/branch, dispatches test-writer, waits for DONE, then dispatches implementer."""
        self._active_role = "test-writer"
        impl_name = f"{self.prefix}-x{self.issue}"
        impl_worktree = self.worktree_root / impl_name
        branch = f"issue-{self.issue}"

        if not impl_worktree.exists():
            chk_br = self.run_cmd(["git", "rev-parse", "--verify", f"refs/heads/{branch}"])
            if chk_br.returncode == 0:
                res_wt, tried = self.run_worktree_add(["git", "worktree", "add", str(impl_worktree), branch])
            else:
                res_wt, tried = self.run_worktree_add(
                    ["git", "worktree", "add", "-b", branch, str(impl_worktree), f"origin/{self.target}"]
                )
            if res_wt.returncode != 0:
                self.wake(
                    "error",
                    f"worktree step_test_writer: git worktree add failed: {res_wt.stderr.strip() or res_wt.stdout.strip()} tried={tried}",
                )

        def find_tw_conclusion() -> str | None:
            iss_res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
            comments = []
            if iss_res.returncode == 0:
                try:
                    comments = json.loads(iss_res.stdout).get("comments", [])
                except Exception:
                    comments = []
            fresh_comments = self.filter_fresh_comments(comments, "test-writer")
            for c in reversed(fresh_comments):
                body = c.get("body", "").strip()
                if body.startswith("DONE ") or body.startswith("BLOCKED"):
                    self._last_candidate_comment["test-writer"] = c
                    return body
            self._last_candidate_comment["test-writer"] = None
            return None

        tw_name = f"{self.prefix}-t{self.issue}"
        tw_worker = self.state.get("workers", {}).get("test-writer", {})
        if tw_worker.get("name") and tw_worker.get("name") != tw_name:
            tw_worker = {}
        tw_pane, _ = self.resolve_worker_pane("test-writer", tw_name)
        tw_comment = None
        if self.state.get("dispatched_at", {}).get("test-writer"):
            tw_comment = find_tw_conclusion()
            if tw_comment and not conclusion_is_qualified(tw_comment):
                self.reject_candidate("test-writer")
                tw_comment = None

        if tw_comment is None and tw_worker.get("name") == tw_name:
            if self.worker_alive(tw_name):
                res = self.wait_healed(
                    "test-writer",
                    tw_name,
                    tw_pane,
                    find_tw_conclusion,
                    github_probe=lambda: self.github_update_marker("issue", self.issue),
                    prompt=self_heal_prompt("test-writer", self.issue),
                    qualifies=conclusion_is_qualified,
                )
            else:
                res = None
        else:
            res = None

        if tw_comment is None and res is None:
            def _open_tw_tab() -> tuple[str, str]:
                try:
                    info = self.open_tab(tw_name, impl_worktree)
                except terminal.TerminalError as err:
                    self.wake("error", f"tab step_test_writer: herdr tab create failed: {err}")
                return info.ref, info.group

            brief_path = self.get_brief_path("test-writer")
            prompt = (
                f"Read and follow {brief_path} exactly. "
                f"Parameters: ISSUE={self.issue} BRANCH={branch} WORKTREE={impl_worktree} TARGET={self.target}."
            )
            started_info, tw_pane, _ = self._dispatch_worker_with_tab(
                "test-writer",
                tw_name,
                impl_worktree,
                "high",
                prompt,
                [],
                create_tab=_open_tw_tab,
            )
            self.state.setdefault("workers", {})["test-writer"] = worker_record(
                started_info,
                name=tw_name,
                pane=tw_pane,
                worktree=str(impl_worktree),
            )
            self.save_state("waiting_test_writer")
            res = self.wait_healed(
                "test-writer",
                tw_name,
                tw_pane,
                find_tw_conclusion,
                github_probe=lambda: self.github_update_marker("issue", self.issue),
                prompt=self_heal_prompt("test-writer", self.issue),
                qualifies=conclusion_is_qualified,
            )

        while res is not None:
            if res.kind == "worker-error":
                self._wake_pinned("test-writer", "worker-error", f"issue={self.issue} role=test-writer agent={tw_name} line={res.payload[:200]}")
            if res.kind == "429":
                tw_w = self.state.get("workers", {}).get("test-writer", {})
                self.report_exhausted(
                    tw_w.get("agent", ""),
                    tw_w.get("account", ""),
                    tw_w.get("model", ""),
                    res.payload,
                )
                tw_pane = self.redispatch_worker("test-writer", "quota", error_line=res.payload)
                tw_w = self.state.get("workers", {}).get("test-writer", {})
                tw_name = tw_w.get("name", tw_name)
                res = self.wait_healed(
                    "test-writer",
                    tw_name,
                    tw_pane,
                    find_tw_conclusion,
                    github_probe=lambda: self.github_update_marker("issue", self.issue),
                    prompt=self_heal_prompt("test-writer", self.issue),
                    qualifies=conclusion_is_qualified,
                )
                continue
            if res.kind == "blocked":
                self.wake("blocked", f"{tw_pane} {self.blocked_recheck_note()}")
            if res.kind == "timeout":
                self.wake("timeout", tw_pane)
            if res.kind != "conclusion":
                self.wake("error", f"state step_test_writer: issue={self.issue} role=test-writer unexpected wait result {res.kind}")
            tw_comment = res.payload
            break

        if tw_comment is None:
            tw_comment = res.payload
        first_line = tw_comment.splitlines()[0].strip()
        if first_line.startswith("BLOCKED"):
            self.wake("blocked", first_line, role="test-writer")

        self._last_candidate_comment["test-writer"] = None
        self._active_role = None

        # test-writer finished. Dispatch implementer in new tab
        def _open_impl_tab() -> tuple[str, str]:
            try:
                info = self.open_tab(impl_name, impl_worktree)
            except terminal.TerminalError as err:
                self.wake("error", f"tab step_test_writer: herdr tab create failed: {err}")
            return info.ref, info.group

        brief_path = self.get_brief_path("implement")
        prompt = (
            f"Read and follow {brief_path} exactly. "
            f"Parameters: ISSUE={self.issue} BRANCH={branch} WORKTREE={impl_worktree} TARGET={self.target}."
        )
        impl_info, impl_pane, _ = self._dispatch_worker_with_tab(
            "implement",
            impl_name,
            impl_worktree,
            "high",
            prompt,
            [],
            create_tab=_open_impl_tab,
        )
        self._note_impl_switch(impl_info)
        self.state.setdefault("workers", {})["implement"] = worker_record(
            impl_info,
            name=impl_name,
            pane=impl_pane,
            worktree=str(impl_worktree),
        )
        self.save_state("waiting_implementer")
        self.retire_worker("test-writer")

    def start_queued_implementer(self) -> None:
        """Start the first implementer of a relay that roles.py queued for capacity (#810).

        roles.py opened no tab for it. dispatch_worker_new_tab opens the tab
        only when a slot is free, and waits in the queue until then.
        """
        impl_name = f"{self.prefix}-x{self.issue}"
        impl_worktree = self.worktree_root / impl_name
        if not impl_worktree.exists():
            self.wake("error", f"worktree start_queued_implementer: worktree missing: {impl_worktree}")
        branch = f"issue-{self.issue}"
        brief_path = self.get_brief_path("implement")
        prompt = (
            f"Read and follow {brief_path} exactly. "
            f"Parameters: ISSUE={self.issue} BRANCH={branch} WORKTREE={impl_worktree} TARGET={self.target}."
        )
        impl_info = self.dispatch_worker_new_tab(
            "implement", impl_name, impl_worktree, self.risk, prompt, []
        )
        self._note_impl_switch(impl_info)
        self.state.setdefault("workers", {})["implement"] = worker_record(
            impl_info,
            name=impl_name,
            pane=impl_info.get("pane", ""),
            worktree=str(impl_worktree),
        )
        self.save_state("waiting_implementer")

    def step_implementer(self) -> str:
        """Waits on implementer and checks comment. Returns done_sha."""
        self._active_role = "implement"
        impl = self.state.get("workers", {}).get("implement", {})
        impl_name = impl.get("name", f"{self.prefix}-x{self.issue}")
        impl_pane, wake_detail = self.resolve_worker_pane("implement", impl_name)

        def find_impl_conclusion() -> str | None:
            iss_res = self.gh(
                ["issue", "view", str(self.issue), "--json", "comments"]
            )
            comments = []
            if iss_res.returncode == 0:
                try:
                    comments = json.loads(iss_res.stdout).get("comments", [])
                except Exception:
                    comments = []
            fresh_comments = self.filter_fresh_comments(comments, "implement")
            for c in reversed(fresh_comments):
                body = c.get("body", "").strip()
                if body.startswith("DONE ") or body.startswith("BLOCKED"):
                    self._last_candidate_comment["implement"] = c
                    return body
            self._last_candidate_comment["implement"] = None
            return None

        while True:
            done_comment = find_impl_conclusion()
            if done_comment and not conclusion_is_qualified(done_comment):
                self.reject_candidate("implement")
                done_comment = None
            while not done_comment:
                res = self.wait_healed(
                    "implement",
                    impl_name,
                    impl_pane,
                    find_impl_conclusion,
                    github_probe=lambda: self.github_update_marker("issue", self.issue),
                    prompt=self_heal_prompt("implement", self.issue),
                    qualifies=conclusion_is_qualified,
                )
                if res.kind == "worker-error":
                    self._wake_pinned("implement", "worker-error", f"issue={self.issue} role=implement agent={impl_name} line={res.payload[:200]}")
                if res.kind == "429":
                    self.report_exhausted(
                        impl.get("agent", ""),
                        impl.get("account", ""),
                        impl.get("model", ""),
                        res.payload,
                    )
                    impl_pane = self.redispatch_worker("implement", "quota", error_line=res.payload)
                    impl = self.state.get("workers", {}).get("implement", {})
                    impl_name = impl.get("name", impl_name)
                    wake_detail = impl_pane
                    continue
                if res.kind == "blocked":
                    self.wake("blocked", f"{wake_detail} {self.blocked_recheck_note()}")
                if res.kind == "timeout":
                    self.wake("timeout", wake_detail)
                if res.kind != "conclusion":
                    self.wake("error", f"state step_implementer: issue={self.issue} role=implement unexpected wait result {res.kind}")
                done_comment = res.payload
                break

            lines = done_comment.splitlines()
            first_line = lines[0].strip()
            if first_line.startswith("BLOCKED"):
                test_files = parse_only_tests_blocked(done_comment)
                if (
                    self.state.get("step") == "waiting_fixer"
                    and self.state.get("pr")
                    and test_files
                    and not self._is_test_writer_fixer("implement")
                    and not self._is_fixer_pinned_to_opus()
                ):
                    impl_worktree = Path(
                        impl.get("worktree", self.worktree_root / f"{self.prefix}-x{self.issue}")
                    )
                    self.sync_worker_workspace(impl_worktree)
                    impl_name, impl_pane, wake_detail = self.handoff_fixer_to_test_writer(
                        test_files=test_files,
                        old_worker_name=impl_name,
                        old_role="implement",
                        worktree=impl_worktree,
                        review_link=self._repair_pr_link(),
                        curr_round=int(self.state.get("round", 1) or 1),
                        post_note=True,
                    )
                    impl = self.state.get("workers", {}).get("implement", {})
                    self._active_role = "implement"
                    continue
                self.wake("blocked", first_line, role="implement")
            break

        parts = first_line.split()
        done_sha = parts[1]
        self.record_stage_time("implement_done", sha=done_sha)

        # Verify PR exists and head equals done_sha.
        pr_res = self.gh(
            ["pr", "list", "--head", f"issue-{self.issue}", "--json", "number,headRefOid"]
        )
        prs = []
        if pr_res.returncode == 0:
            try:
                prs = json.loads(pr_res.stdout)
            except Exception:
                prs = []
        if not prs:
            prs = self.wait_for_pr_after_done(impl_name, impl_pane)

        pr_info = prs[0]
        pr_number = pr_info["number"]
        pr_head = self.verify_done_head(
            done_sha,
            pr=pr_number,
            initial_head=pr_info["headRefOid"],
            role="implement",
            name=impl_name,
            pane=impl_pane,
        )

        self.state["pr"] = pr_number
        self.state["head"] = pr_head
        self.save_state("implementer_done")
        self._last_candidate_comment["implement"] = None
        self._active_role = None
        self._retry_pending_retire("test-writer")
        return pr_head

    def get_repo_name_with_owner(self) -> str:
        res = self.gh(["repo", "view", "--json", "nameWithOwner"])
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout)
                nwo = data.get("nameWithOwner")
                if nwo:
                    return nwo
            except Exception:
                pass
        res_git = self.run_cmd(["git", "config", "--get", "remote.origin.url"])
        if res_git.returncode == 0 and res_git.stdout.strip():
            url = res_git.stdout.strip()
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
            if m:
                return m.group(1)
        return self.prefix

    def _create_worker_tab(self, label: str, cwd: Path) -> tuple[str, str]:
        """Create a Herdr tab for a worker and return (pane_id, tab_id)."""
        try:
            info = self.open_tab(label, cwd)
        except terminal.TerminalError as err:
            self.wake(
                "error",
                f"tab _create_worker_tab: herdr tab create failed: {err}",
            )
        return info.ref, info.group

    def _is_fixer_pinned_to_opus(self) -> bool:
        fixer_pin = (self.pins.get("fixer") or "").split(":", 1)[0]
        return fixer_pin == "opus"

    def _is_test_writer_fixer(self, role: str) -> bool:
        if role not in ("implement", "fixer"):
            return False
        workers = self.state.get("workers", {})
        if not isinstance(workers, dict):
            return False
        worker = workers.get(role, {})
        if not isinstance(worker, dict):
            return False
        if worker.get("as") == "test-writer":
            return True
        tw = workers.get("test-writer", {})
        fixer = workers.get("fixer", {})
        if (
            isinstance(tw, dict)
            and isinstance(fixer, dict)
            and tw.get("name")
            and worker.get("name") == tw.get("name")
        ):
            return True
        return False

    def _allowed_test_files_for_fixer(self, role: str) -> list[str]:
        workers = self.state.get("workers", {})
        if not isinstance(workers, dict):
            return []
        for candidate in (role, "fixer", "implement"):
            info = workers.get(candidate)
            if isinstance(info, dict):
                files = info.get("allowed_test_files")
                if isinstance(files, list) and files:
                    return [str(p) for p in files if p]
        return []

    def _fixer_test_writer_prompt(
        self,
        *,
        worktree: Path,
        allowed_test_files: list[str],
        pr_value: str,
        extra_instruction: str = "",
    ) -> str:
        brief_path = self.get_brief_path("fixer")
        branch = f"issue-{self.issue}"
        pr_param = f" PR={pr_value}" if pr_value else ""
        files_param = f" ALLOWED_TEST_FILES={','.join(allowed_test_files)}" if allowed_test_files else ""
        files_note = (
            f"这次当修复人，可以改这几个测试文件：{' '.join(allowed_test_files)}。"
            if allowed_test_files
            else "这次当修复人，按 issue 评论或领队说明修改指定测试文件。"
        )
        extra_part = f" {extra_instruction}" if extra_instruction else ""
        return (
            f"Read and follow {brief_path} exactly. "
            f"Parameters: ISSUE={self.issue}{pr_param} BRANCH={branch} "
            f"WORKTREE={worktree} TARGET={self.target} RESUME=yes ROLE=test-writer{files_param}. "
            f"{files_note}{extra_part}"
        )

    def _repair_pr_link(self, pr_comments: list[dict[str, Any]] | None = None) -> str:
        pr = self.state.get("pr")
        if pr_comments:
            for c in reversed(pr_comments):
                body = str(c.get("body", "")).strip()
                if body.startswith("REVIEW FAIL") or body.startswith("REVIEW CONFLICT"):
                    if c.get("url"):
                        return str(c["url"])
        saved = self.state.get("review_link")
        if isinstance(saved, str) and saved:
            return saved
        if pr:
            repo_nwo = self.get_repo_name_with_owner()
            count = len(pr_comments) if pr_comments else 0
            return f"https://github.com/{repo_nwo}/pull/{pr}" + (
                f"#issuecomment-{count}" if pr_comments is not None else ""
            )
        return ""

    def _post_test_writer_handoff_note(self, worker_name: str, test_files: list[str]) -> None:
        files_text = " ".join(test_files)
        note = (
            f"{RELAY_HANDOFF_NOTE_LEAD_IN} {worker_name}，准许修改测试文件：{files_text}\n"
            "原因：修复人仅差上述测试文件且无其他待领队裁定事项，按 #2256 转由测试写手按 fixer.md 修复。"
        )
        res = self.gh(["issue", "comment", str(self.issue), "--body", note])
        if res.returncode != 0:
            detail = res.stderr.strip() or res.stdout.strip() or "gh failed"
            self.log(f"warning: failed to post handoff note on #{self.issue}: {detail}")

    def _set_test_writer_fixer_state(
        self,
        *,
        tw_info: dict[str, Any],
        allowed_test_files: list[str],
        review_link: str = "",
    ) -> dict[str, Any]:
        record = dict(tw_info)
        record["as"] = "test-writer"
        if allowed_test_files:
            record["allowed_test_files"] = list(allowed_test_files)
        workers = self.state.setdefault("workers", {})
        workers["fixer"] = dict(record)
        workers["implement"] = dict(record)
        if record.get("model"):
            self.state["last_author_model"] = record["model"]
        if review_link:
            self.state["review_link"] = review_link
        self_heal = self.state.get("self_heal")
        if isinstance(self_heal, dict):
            self_heal.pop("fixer", None)
            self_heal.pop("implement", None)
        self.record_dispatched_at("fixer")
        self.record_dispatched_at("implement")
        self.save_state("waiting_fixer")
        return record

    def handoff_fixer_to_test_writer(
        self,
        *,
        test_files: list[str],
        old_worker_name: str,
        old_role: str,
        worktree: Path,
        review_link: str,
        curr_round: int,
        post_note: bool = True,
        extra_instruction: str = "",
    ) -> tuple[str, str, str]:
        """Hand repair over to the ticket's Opus test-writer (live pane or fresh dispatch)."""
        workers = self.state.get("workers", {})
        tw_worker = workers.get("test-writer") if isinstance(workers, dict) else {}
        tw_name = (
            str(tw_worker.get("name") or "").strip()
            if isinstance(tw_worker, dict)
            else ""
        ) or f"{self.prefix}-t{self.issue}"

        self._active_role = None
        if old_worker_name and old_worker_name != tw_name:
            self.close_worker_tab(old_worker_name)
        self._last_candidate_comment[old_role] = None

        tw_alive = False
        tw_pane = ""
        try:
            term = terminal.get(tw_name)
        except terminal.TerminalError:
            term = None
        if term is not None and self._term_here(term):
            tw_alive = True
            tw_pane = term.ref

        prompt = self._fixer_test_writer_prompt(
            worktree=worktree,
            allowed_test_files=test_files,
            pr_value=review_link,
            extra_instruction=extra_instruction,
        )

        tw_info: dict[str, Any] | None = None
        if tw_alive:
            if not tw_pane and isinstance(tw_worker, dict):
                tw_pane = str(tw_worker.get("pane") or "")
            if self._send(tw_name, prompt):
                base_info = dict(tw_worker) if isinstance(tw_worker, dict) else {}
                base_info.pop("retire_pending", None)
                if isinstance(tw_worker, dict):
                    tw_worker.pop("retire_pending", None)
                tw_info = worker_record(
                    base_info,
                    name=tw_name,
                    pane=tw_pane or str(base_info.get("pane") or ""),
                    tab_id=str(base_info.get("tab_id") or self.worker_tab_id(tw_name) or ""),
                    worktree=str(worktree),
                )
            else:
                self.log(f"handoff_fixer_to_test_writer: prompt to live {tw_name} failed, dispatching new test-writer")

        if tw_info is None:
            resume_session = (
                str(tw_worker.get("session_id") or "").strip()
                if isinstance(tw_worker, dict)
                else ""
            ) or None
            started_info, tw_pane, tw_tab_id = self._dispatch_worker_with_tab(
                "test-writer",
                tw_name,
                worktree,
                "high",
                prompt,
                [],
                create_tab=lambda: self._create_worker_tab(tw_name, worktree),
                resume_session=resume_session,
            )
            actual_name = started_info.get("name") or tw_name
            kept_session = (
                resume_session
                if resume_session and _is_claude_agent_name(started_info.get("agent", ""))
                else ""
            )
            tw_info = worker_record(
                started_info,
                name=actual_name,
                pane=tw_pane,
                tab_id=tw_tab_id,
                worktree=str(worktree),
                **({"session_id": kept_session} if kept_session else {}),
            )
            self.state.setdefault("workers", {})["test-writer"] = dict(tw_info)

        self.record_stage_time("fix_dispatched", role="test-writer", round=curr_round)
        saved = self._set_test_writer_fixer_state(
            tw_info=tw_info,
            allowed_test_files=test_files,
            review_link=review_link,
        )
        if post_note:
            self._post_test_writer_handoff_note(str(saved["name"]), test_files)
        active_name = str(saved["name"])
        active_pane = str(saved.get("pane") or "")
        return active_name, active_pane, active_pane or active_name

    def _prompt_or_dispatch_repair_worker(
        self,
        *,
        worktree: Path,
        review_link: str,
        escalate: bool = False,
        fixer_risk: str | None = None,
        extra_instruction: str = "",
        live_role_brief: bool = False,
        record_stage_round: int | None = None,
    ) -> tuple[str, str, str | None, str]:
        """Prompt the live repair/implement worker, or dispatch a fixer / test-writer."""
        branch = f"issue-{self.issue}"
        impl = self.state.get("workers", {}).get("implement", {})
        impl_name = impl.get("name", f"{self.prefix}-x{self.issue}")
        impl_pane, impl_wake_detail = self.resolve_worker_pane("implement", impl_name)
        fixer = self.state.get("workers", {}).get("fixer")
        impl_is_fixer = isinstance(fixer, dict) and fixer.get("name") == impl_name
        tw_fixer_active = self._is_test_writer_fixer("implement") or (
            impl_is_fixer and self._is_test_writer_fixer("fixer")
        )
        if review_link:
            self.state["review_link"] = review_link

        if escalate:
            self.close_worker_tab(impl_name)
            is_alive = False
        else:
            try:
                is_alive = terminal.get(impl_name) is not None
            except terminal.TerminalError:
                is_alive = False

        if is_alive:
            if tw_fixer_active:
                prompt = self._fixer_test_writer_prompt(
                    worktree=worktree,
                    allowed_test_files=self._allowed_test_files_for_fixer("implement"),
                    pr_value=review_link,
                    extra_instruction=extra_instruction,
                )
            else:
                brief_role = "fixer" if (live_role_brief and impl_is_fixer) else "implement"
                brief_path = self.get_brief_path(brief_role)
                extra_part = f" {extra_instruction}" if extra_instruction else ""
                prompt = (
                    f"Read and follow {brief_path} exactly. "
                    f"Parameters: ISSUE={self.issue} PR={review_link} BRANCH={branch} "
                    f"WORKTREE={worktree} TARGET={self.target} RESUME=yes.{extra_part}"
                )
            if not self._send(impl_name, prompt):
                is_alive = False
            else:
                self.record_dispatched_at("implement")
                if impl_is_fixer or tw_fixer_active:
                    self.record_dispatched_at("fixer")
                if record_stage_round is not None:
                    self.record_stage_time("fix_dispatched", role="implement", round=record_stage_round)
                return "implement", impl_name, impl_pane, impl_wake_detail

        if tw_fixer_active:
            active_name, active_pane, active_wake_detail = self.handoff_fixer_to_test_writer(
                test_files=self._allowed_test_files_for_fixer("fixer"),
                old_worker_name=impl_name if impl_is_fixer else "",
                old_role="implement",
                worktree=worktree,
                review_link=review_link,
                curr_round=record_stage_round or int(self.state.get("round", 1) or 1),
                post_note=False,
                extra_instruction=extra_instruction,
            )
            return "fixer", active_name, active_pane, active_wake_detail

        fixer_name = f"{self.prefix}-f{self.issue}"
        brief_path = self.get_brief_path("fixer")
        extra_part = f" {extra_instruction}" if extra_instruction else ""
        prompt = (
            f"Read and follow {brief_path} exactly. "
            f"Parameters: ISSUE={self.issue} PR={review_link} BRANCH={branch} "
            f"WORKTREE={worktree} TARGET={self.target} RESUME=yes.{extra_part}"
        )
        started_info, fixer_pane, _ = self._dispatch_worker_with_tab(
            "fixer",
            fixer_name,
            worktree,
            fixer_risk or self.risk,
            prompt,
            [],
            create_tab=lambda: self._create_worker_tab(fixer_name, worktree),
        )
        if record_stage_round is not None:
            self.record_stage_time("fix_dispatched", role="fixer", round=record_stage_round)
        self.state.setdefault("workers", {})["implement"] = worker_record(
            started_info,
            name=fixer_name,
            pane=fixer_pane,
            worktree=str(worktree),
        )
        self.state.setdefault("workers", {})["fixer"] = {
            **started_info,
            "name": fixer_name,
            "pane": fixer_pane,
            "worktree": str(worktree),
        }
        self.save_state("waiting_fixer")
        return "fixer", fixer_name, fixer_pane, fixer_pane

    def repair_round(self, curr_round: int, pr_comments: list[dict[str, Any]]) -> None:
        pr = self.state["pr"]
        head_at_start = self.state.get("head")
        impl = self.state.get("workers", {}).get("implement", {})
        impl_name = impl.get("name", f"{self.prefix}-x{self.issue}")
        impl_worktree = Path(impl.get("worktree", self.worktree_root / f"{self.prefix}-x{self.issue}"))
        self.sync_worker_workspace(impl_worktree)
        fixer = self.state.get("workers", {}).get("fixer")
        impl_is_fixer = isinstance(fixer, dict) and fixer.get("name") == impl_name

        review_link = self._repair_pr_link(pr_comments)

        failed_heads = self.state.get("failed_heads", [])
        escalate = (
            len(failed_heads) == 1
            and self.risk in ("low", "normal")
            and not impl_is_fixer
        )
        fixer_risk = "high" if (escalate or self.risk in ("low", "normal")) else self.risk

        active_role, active_name, active_pane, active_wake_detail = self._prompt_or_dispatch_repair_worker(
            worktree=impl_worktree,
            review_link=review_link,
            escalate=escalate,
            fixer_risk=fixer_risk,
            live_role_brief=True,
            record_stage_round=curr_round,
        )
        self._active_role = active_role

        # Set by find_repair_conclusion when it accepts a DONE that repeats the
        # failed head because the lead amended the issue after the FAIL.
        rereview_accepted = False

        def find_repair_conclusion() -> str | None:
            nonlocal rereview_accepted
            rereview_accepted = False
            iss_res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
            comments = []
            if iss_res.returncode == 0:
                try:
                    comments = json.loads(iss_res.stdout).get("comments", [])
                except Exception:
                    comments = []
            fresh_comments = self.filter_fresh_comments(comments, active_role)
            for c in reversed(fresh_comments):
                body = c.get("body", "").strip()
                if body.startswith("BLOCKED"):
                    self._last_candidate_comment[active_role] = c
                    return body
                if body.startswith("DONE "):
                    parts = body.splitlines()[0].split()
                    if c.get("createdAt") and len(parts) >= 2 and parts[1] == head_at_start:
                        if not self.same_head_rereview_allowed(c, comments, pr_comments, head_at_start):
                            self.log(
                                f"repair_round: ignoring DONE with sha {parts[1]} equal to repair_round start head ({head_at_start})"
                            )
                            continue
                        self.log(
                            f"repair_round: accepting DONE with sha {parts[1]} after the lead amended the issue; re-reviewing it"
                        )
                        rereview_accepted = True
                    self._last_candidate_comment[active_role] = c
                    return body
            self._last_candidate_comment[active_role] = None
            return None

        while True:
            while True:
                res = self.wait_healed(
                    active_role,
                    active_name,
                    active_pane,
                    find_repair_conclusion,
                    github_probe=lambda: self.github_update_marker("issue", self.issue),
                    prompt=self_heal_prompt(active_role, self.issue, start_head=head_at_start),
                    qualifies=conclusion_is_qualified,
                    start_head=head_at_start,
                )
                if res.kind == "worker-error":
                    self._wake_pinned(active_role, "worker-error", f"issue={self.issue} role={active_role} agent={active_name} line={res.payload[:200]}")
                if res.kind == "429":
                    active_w = self.state.get("workers", {}).get(active_role, {})
                    self.report_exhausted(
                        active_w.get("agent", ""),
                        active_w.get("account", ""),
                        active_w.get("model", ""),
                        res.payload,
                    )
                    active_pane = self.redispatch_worker(active_role, "quota", error_line=res.payload)
                    active_w = self.state.get("workers", {}).get(active_role, {})
                    active_name = active_w.get("name", active_name)
                    active_wake_detail = active_pane
                    continue
                if res.kind == "blocked":
                    self.wake("blocked", f"{active_wake_detail} {self.blocked_recheck_note()}")
                if res.kind == "timeout":
                    self.wake("timeout", active_wake_detail)
                if res.kind != "conclusion":
                    self.wake("error", f"state repair_round: issue={self.issue} role={active_role} unexpected wait result {res.kind}")
                break

            done_comment = res.payload
            first_line = done_comment.splitlines()[0].strip()
            if first_line.startswith("BLOCKED"):
                test_files = parse_only_tests_blocked(done_comment)
                if (
                    test_files
                    and not self._is_test_writer_fixer(active_role)
                    and not self._is_fixer_pinned_to_opus()
                ):
                    active_name, active_pane, active_wake_detail = self.handoff_fixer_to_test_writer(
                        test_files=test_files,
                        old_worker_name=active_name,
                        old_role=active_role,
                        worktree=impl_worktree,
                        review_link=review_link,
                        curr_round=curr_round,
                        post_note=True,
                    )
                    active_role = "fixer"
                    self._active_role = active_role
                    continue
                self.wake("blocked", first_line, role=active_role)
            break
        parts = first_line.split()
        new_head = parts[1]

        # Verify PR exists and matches new_head.
        pr_view = self.gh(["pr", "view", str(pr), "--json", "headRefOid"])
        pr_head = new_head
        if pr_view.returncode == 0:
            try:
                pr_head = json.loads(pr_view.stdout).get("headRefOid", new_head)
            except Exception:
                pr_head = new_head
        pr_head = self.verify_done_head(
            new_head, pr=pr, initial_head=pr_head, role=active_role,
            name=active_name, pane=active_pane,
        )

        failed_heads = self.state.setdefault("failed_heads", [])
        rereview = rereview_accepted and _sha_matches(pr_head, head_at_start) is True
        if rereview:
            # The failed head is unchanged on purpose: a re-review of it is
            # a round like any other, so max_rounds still bounds the loop.
            failed_heads.append(pr_head)
            self.log(f"repair_round: re-reviewing unchanged head {pr_head} after the lead amended the issue")
        elif (
            new_head in failed_heads
            or pr_head in failed_heads
            or any(_sha_matches(fh, new_head) is True for fh in failed_heads)
            or any(_sha_matches(fh, pr_head) is True for fh in failed_heads)
        ):
            pr_head = self.heal_done_head(
                role=active_role, name=active_name, pane=active_pane, pr=pr,
                done_sha=new_head, current=pr_head, failed=failed_heads,
                need="读 what 决定：工人是否该按新 head 重报 DONE，或改单",
            )

        self.state["round"] = len(failed_heads) + 1
        self.state["head"] = pr_head
        self._last_candidate_comment[active_role] = None
        self._active_role = None
        self._retry_pending_retire("review")
        if rereview:
            # Only a review dispatched from now on may speak for this head;
            # the FAIL that is being re-reviewed is older than this point.
            self.state.setdefault("dispatched_at", {})["review"] = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        elif "review" in self.state.get("dispatched_at", {}):
            del self.state["dispatched_at"]["review"]
        self.save_state("waiting_review")

    def handle_conflict(
        self,
        conflicts: list[str],
        pr_comments: list[dict[str, Any]] | None = None,
        review_link: str = "",
    ) -> None:
        pr = self.state["pr"]
        head_at_start = self.state.get("head")
        impl = self.state.get("workers", {}).get("implement", {})
        impl_worktree = Path(impl.get("worktree", self.worktree_root / f"{self.prefix}-x{self.issue}"))
        self.sync_worker_workspace(impl_worktree)

        if not review_link and pr_comments:
            for c in reversed(pr_comments):
                body = c.get("body", "").strip()
                if body.startswith("REVIEW CONFLICT") or body.startswith("REVIEW FAIL"):
                    review_link = c.get("url", "")
                    break
        if not review_link:
            repo_nwo = self.get_repo_name_with_owner()
            count = len(pr_comments) if pr_comments else 0
            review_link = f"https://github.com/{repo_nwo}/pull/{pr}#issuecomment-{count}"

        conflict_info = f" ({', '.join(conflicts)})" if conflicts else ""
        prompt_instruction = (
            f"目标分支 origin/{self.target} 存在冲突{conflict_info}。"
            f"请在 PR 分支上普通合并 origin/{self.target} 解决冲突、跑检查、push、发 DONE。"
        )

        active_role, active_name, active_pane, active_wake_detail = self._prompt_or_dispatch_repair_worker(
            worktree=impl_worktree,
            review_link=review_link,
            fixer_risk=self.risk,
            extra_instruction=prompt_instruction,
        )
        self._active_role = active_role

        def find_repair_conclusion() -> str | None:
            iss_res = self.gh(["issue", "view", str(self.issue), "--json", "comments"])
            comments = []
            if iss_res.returncode == 0:
                try:
                    comments = json.loads(iss_res.stdout).get("comments", [])
                except Exception:
                    comments = []
            fresh_comments = self.filter_fresh_comments(comments, active_role)
            for c in reversed(fresh_comments):
                body = c.get("body", "").strip()
                if body.startswith("BLOCKED"):
                    self._last_candidate_comment[active_role] = c
                    return body
                if body.startswith("DONE "):
                    parts = body.splitlines()[0].split()
                    if c.get("createdAt") and len(parts) >= 2 and parts[1] == head_at_start:
                        self.log(
                            f"handle_conflict: ignoring DONE with sha {parts[1]} equal to conflict start head ({head_at_start})"
                        )
                        continue
                    self._last_candidate_comment[active_role] = c
                    return body
            self._last_candidate_comment[active_role] = None
            return None

        while True:
            res = self.wait_healed(
                active_role,
                active_name,
                active_pane,
                find_repair_conclusion,
                github_probe=lambda: self.github_update_marker("issue", self.issue),
                prompt=self_heal_prompt(active_role, self.issue, start_head=head_at_start),
                qualifies=conclusion_is_qualified,
                start_head=head_at_start,
            )
            if res.kind == "worker-error":
                self._wake_pinned(active_role, "worker-error", f"issue={self.issue} role={active_role} agent={active_name} line={res.payload[:200]}")
            if res.kind == "429":
                active_w = self.state.get("workers", {}).get(active_role, {})
                self.report_exhausted(
                    active_w.get("agent", ""),
                    active_w.get("account", ""),
                    active_w.get("model", ""),
                    res.payload,
                )
                active_pane = self.redispatch_worker(active_role, "quota", error_line=res.payload)
                active_w = self.state.get("workers", {}).get(active_role, {})
                active_name = active_w.get("name", active_name)
                active_wake_detail = active_pane
                continue
            if res.kind == "blocked":
                self.wake("blocked", f"{active_wake_detail} {self.blocked_recheck_note()}")
            if res.kind == "timeout":
                self.wake("timeout", active_wake_detail)
            if res.kind != "conclusion":
                self.wake("error", f"state handle_conflict: issue={self.issue} role={active_role} unexpected wait result {res.kind}")
            break

        done_comment = res.payload
        first_line = done_comment.splitlines()[0].strip()
        if first_line.startswith("BLOCKED"):
            self.wake("blocked", first_line, role=active_role)
        parts = first_line.split()
        new_head = parts[1]

        # Verify PR exists and matches new_head.
        pr_view = self.gh(["pr", "view", str(pr), "--json", "headRefOid"])
        pr_head = new_head
        if pr_view.returncode == 0:
            try:
                pr_head = json.loads(pr_view.stdout).get("headRefOid", new_head)
            except Exception:
                pr_head = new_head
        pr_head = self.verify_done_head(
            new_head, pr=pr, initial_head=pr_head, role=active_role,
            name=active_name, pane=active_pane,
        )

        failed_heads = self.state.setdefault("failed_heads", [])
        if (
            new_head in failed_heads
            or pr_head in failed_heads
            or any(_sha_matches(fh, new_head) is True for fh in failed_heads)
            or any(_sha_matches(fh, pr_head) is True for fh in failed_heads)
        ):
            pr_head = self.heal_done_head(
                role=active_role, name=active_name, pane=active_pane, pr=pr,
                done_sha=new_head, current=pr_head, failed=failed_heads,
                need="读 what 决定：工人是否该按新 head 重报 DONE，或改单",
            )

        self.state["head"] = pr_head
        self._last_candidate_comment[active_role] = None
        self._active_role = None
        self._retry_pending_retire("review")
        if "review" in self.state.get("dispatched_at", {}):
            del self.state["dispatched_at"]["review"]
        self.save_state("waiting_review")

    def review_heal_replace(
        self,
        reviewer_name: str,
        worker_info: dict[str, Any] | None,
        skipped_agents: list[str],
        reason: str = "no-conclusion",
    ) -> None:
        """Replace a silent reviewer once: close its tab, skip its agent, take the next suffix.

        The reviewer's own prompt (with a new REVIEW_TOKEN) is sent by the next
        dispatch. A second silent stop wakes `no-conclusion` with what was tried.
        """
        record = self.self_heal_record("review")
        if int(record.get("replaced", 0)) >= 1:
            self.wake_with_attempts(
                reason,
                role="review",
                agent=reviewer_name,
                pane=None,
                need="读评审屏幕后决定：答复它、换模型重派，或改单",
            )
        old_agent = worker_info.get("agent", "") if worker_info else ""
        old_suffix = worker_info.get("suffix", "") if worker_info else ""
        self.close_worker_tab(reviewer_name)
        if old_agent:
            skipped_agents.append(old_agent)
        new_suffix = self.next_suffix(old_suffix)
        self.state.setdefault("workers", {})["review"] = {
            "suffix": new_suffix,
            "agent_status": "idle",
        }
        if "review" in self.state.get("dispatched_at", {}):
            del self.state["dispatched_at"]["review"]
        self.note_self_heal(
            "review",
            "replace",
            reason,
            f"{old_agent}->{self.prefix}-r{self.issue}{new_suffix}",
        )
        self.save_state("waiting_review")

    def step_review(self) -> str:
        """Dispatches reviewer and waits for REVIEW PASS. Handles repair loop up to max_rounds."""
        skipped_agents: list[str] = []
        pending_switch_info: dict[str, str] | None = None
        review_prompt_pending = False  # a silent reviewer gets its one prompt on the next pass

        while True:
            pr = self.state["pr"]
            pr_head = self.state["head"]
            invalid_pass_urls: set[str] = set()

            # Check existing comments and head on PR
            pr_res = self.gh(["pr", "view", str(pr), "--json", "body,comments,headRefOid"])
            pr_comments = []
            pr_body = ""
            if pr_res.returncode == 0:
                try:
                    data = json.loads(pr_res.stdout)
                    pr_comments = data.get("comments", [])
                    pr_body = data.get("body", "")
                    gh_head = data.get("headRefOid")
                    if gh_head and gh_head != pr_head:
                        self.log(f"PR #{pr} head updated from {pr_head} to {gh_head}")
                        pr_head = gh_head
                        self.state["head"] = gh_head
                        self.save_state()
                except Exception:
                    pr_comments = []

            # Legacy state without failed_heads: derive from PR comments
            if "failed_heads" not in self.state:
                derived: list[str] = []
                for c in pr_comments:
                    body = c.get("body", "").strip()
                    kind, sha = parse_review_conclusion(body)
                    if kind == "fail" and sha:
                        full_sha = sha
                        if len(sha) < 40:
                            chk = self.run_cmd(["git", "rev-parse", "--verify", sha])
                            if chk.returncode == 0 and len(chk.stdout.strip()) == 40:
                                full_sha = chk.stdout.strip()
                        if _sha_matches(full_sha, pr_head) is not True:
                            if full_sha not in derived:
                                derived.append(full_sha)
                self.state["failed_heads"] = derived
                if not derived and "round" in self.state:
                    pass
                else:
                    self.state["round"] = len(derived) + 1
                if "stats_recorded" not in self.state:
                    self.state["stats_recorded"] = [
                        f"{idx + 1}:FAIL:{h}" for idx, h in enumerate(derived)
                    ]
                self.save_state()
            else:
                self.state["round"] = len(self.state.get("failed_heads", [])) + 1

            curr_round = self.state["round"]

            dispatched_review = self.state.get("dispatched_at", {}).get("review")
            latest_done_cache: list[dict[str, Any] | None] = []

            def blocked_superseded(blocked: dict[str, Any]) -> bool:
                # Read the issue only when a review BLOCKED is in play (#1019).
                if not latest_done_cache:
                    issue_res = self.gh(
                        ["issue", "view", str(self.issue), "--json", "comments"]
                    )
                    issue_comments: list[dict[str, Any]] = []
                    if issue_res.returncode == 0:
                        try:
                            issue_comments = json.loads(issue_res.stdout).get("comments", [])
                        except Exception:
                            issue_comments = []
                    inputs = conclusion_inputs(self.state, issue_comments, pr_comments)
                    order = conclusion_order(
                        issue_comments, pr_comments, pr_head,
                        inputs["failure_times"], inputs["handled_ids"],
                        branch_updates=self.state.get("branch_updates") or (),
                    )
                    latest_done_cache.append(order["latest_done"])
                done = latest_done_cache[0]
                return done is not None and comment_is_later(done, blocked)

            conclusion = conclusion_for_head(
                pr_comments,
                pr_head,
                dispatched_review,
                self.log,
                self.state.get("review_token_sha256"),
                invalid_pass_urls,
                blocked_superseded=blocked_superseded,
            )

            if conclusion:
                conclusion_kind, last_comment_text = conclusion
                if conclusion_kind == "blocked":
                    self.wake("blocked", f"PR #{pr}")
                elif conclusion_kind == "pass":
                    self.state["consecutive_conflicts"] = 0
                    review_model = self.state.get("workers", {}).get("review", {}).get("model", "")
                    self.run_stats("PASS", review_model)
                    self.close_author_tabs()
                    self.retire_worker("review")
                    self.state["reviewed_head"] = pr_head
                    self.save_state("reviewed")
                    return pr_head
                elif conclusion_kind == "fail":
                    self.state["consecutive_conflicts"] = 0
                    review_model = self.state.get("workers", {}).get("review", {}).get("model", "")
                    if pr_head not in self.state.setdefault("failed_heads", []):
                        self.state["failed_heads"].append(pr_head)
                    self.state["round"] = len(self.state["failed_heads"]) + 1
                    cats = parse_review_fail_categories(last_comment_text)
                    self.run_stats(
                        "FAIL",
                        review_model,
                        round_num=len(self.state["failed_heads"]),
                        sha=pr_head,
                        fail_categories=cats,
                    )
                    self.save_state()
                    if len(self.state["failed_heads"]) >= self.max_rounds:
                        self.log(f"Review failed in round {curr_round}: {last_comment_text}")
                        self.state["last_review_finding"] = last_comment_text
                        self.retire_worker("review")
                        self.wake("review-failed", f"PR #{pr}")
                    self.state["review_switches_this_round"] = 0
                    self.retire_worker("review")
                    self.repair_round(curr_round, pr_comments)
                    continue
                elif conclusion_kind == "conflict":
                    conflicts_count = self.state.get("consecutive_conflicts", 0) + 1
                    self.state["consecutive_conflicts"] = conflicts_count
                    self.save_state()
                    if conflicts_count >= 3:
                        self.wake("conflict", f"PR #{pr}")
                    conflicts = self.get_trial_merge_conflicts(self.target, pr_head)
                    review_link = ""
                    for c in reversed(pr_comments):
                        body = c.get("body", "").strip()
                        if body.startswith("REVIEW CONFLICT"):
                            review_link = c.get("url", "")
                            break
                    self.retire_worker("review")
                    self.handle_conflict(conflicts, pr_comments, review_link=review_link)
                    continue

            # A sha-bearing FAIL from an earlier head is not a review of the
            # current candidate. It is safe to move on only when a DONE names
            # the current head and that head has not already failed.
            latest_failed_head: str | None = None
            latest_failed_body: str = ""
            for comment in reversed(pr_comments):
                body = comment.get("body", "").strip()
                if not body.startswith("REVIEW FAIL"):
                    continue
                failed_head = extract_reviewed_head(body)
                if failed_head and _sha_matches(failed_head, pr_head) is False:
                    latest_failed_head = failed_head
                    latest_failed_body = body
                    break
            if latest_failed_head:
                failed_head = latest_failed_head
                if not self.has_done_for_unfailed_head(
                    pr_head, failed_head, self.issue
                ):
                    # The worker that owns the current head is nudged once to
                    # post its DONE; a fixer, when one exists, owns the head.
                    head_role = "fixer" if self._role_worker_name("fixer") else "implement"
                    need = "读 what 决定：工人是否该发 DONE <新 head>，或改单"
                    if self._moved_head_rereview:
                        # #816: the relay already re-reviewed this head in step_merge.
                        need = (
                            f"新 head {pr_head} 没有 DONE {pr_head}：之前的 REVIEW FAIL "
                            f"指向 {failed_head[:7]}；relay 已自动重审"
                            f"（从 {self._moved_head_rereview[:7]} 起），仍需该 head 的 DONE"
                        )
                    pr_head = self.heal_done_head(
                        role=head_role,
                        name=self._role_worker_name(head_role),
                        pane=None,
                        pr=pr,
                        done_sha=None,
                        current=pr_head,
                        need=need,
                        ok=lambda head: self.has_done_for_unfailed_head(
                            head, failed_head, self.issue
                        ),
                    )
                self.log(
                    f"ignoring REVIEW FAIL for {failed_head}: DONE names current head {pr_head}"
                )
                full_failed_head = failed_head
                if len(failed_head) < 40:
                    chk = self.run_cmd(["git", "rev-parse", "--verify", failed_head])
                    if chk.returncode == 0 and len(chk.stdout.strip()) == 40:
                        full_failed_head = chk.stdout.strip()

                if full_failed_head not in self.state.setdefault("failed_heads", []):
                    self.state["failed_heads"].append(full_failed_head)
                    self.state["round"] = len(self.state["failed_heads"]) + 1
                    rev_model = self.state.get("workers", {}).get("review", {}).get("model", "")
                    cats = parse_review_fail_categories(latest_failed_body)
                    self.run_stats(
                        "FAIL",
                        rev_model,
                        round_num=self.state["failed_heads"].index(full_failed_head) + 1,
                        sha=full_failed_head,
                        fail_categories=cats,
                    )
                    self.save_state()

            self._retry_pending_retire("review")
            # Reuse a live reviewer; only a replacement takes a new suffix.
            review_worker_info = self.state.get("workers", {}).get("review")
            current_suffix = review_worker_info.get("suffix", "") if review_worker_info else ""
            resume_session: str | None = None

            if curr_round >= 3:
                target_suffix = chr(ord("b") + (curr_round - 3))
                if not current_suffix or current_suffix < target_suffix:
                    current_suffix = target_suffix
                reviewer_name = f"{self.prefix}-r{self.issue}{current_suffix}"
                reviewer_worktree = self.worktree_root / reviewer_name
            elif curr_round == 2:
                reviewer_name = f"{self.prefix}-r{self.issue}{current_suffix}"
                reviewer_worktree = (
                    Path(
                        review_worker_info.get(
                            "worktree", self.worktree_root / reviewer_name
                        )
                    )
                    if review_worker_info
                    else self.worktree_root / reviewer_name
                )
            else:
                reviewer_name = f"{self.prefix}-r{self.issue}{current_suffix}"
                reviewer_worktree = self.worktree_root / reviewer_name

            pane_id = None
            review_wake_detail = reviewer_name
            needs_dispatch = True
            head_mismatch = False
            same_worker = bool(
                review_worker_info
                and review_worker_info.get("name") == reviewer_name
            )
            if same_worker:
                pane_id, review_wake_detail = self.resolve_worker_pane(
                    "review", reviewer_name
                )

                alive, agent_status, _ = self.worker_status(reviewer_name)
                if not alive:
                    saved_session = (
                        str(review_worker_info.get("session_id") or "").strip()
                        if curr_round == 2 and isinstance(review_worker_info, dict)
                        else ""
                    )
                    if saved_session:
                        resume_session = saved_session
                        pane_id = None
                        review_wake_detail = reviewer_name
                        if "review" in self.state.get("dispatched_at", {}):
                            del self.state["dispatched_at"]["review"]
                        needs_dispatch = True
                    else:
                        current_suffix = self.next_suffix(current_suffix)
                        reviewer_name = f"{self.prefix}-r{self.issue}{current_suffix}"
                        reviewer_worktree = self.worktree_root / reviewer_name
                        pane_id = None
                        review_wake_detail = reviewer_name
                        if "review" in self.state.get("dispatched_at", {}):
                            del self.state["dispatched_at"]["review"]
                        self.state.setdefault("workers", {})["review"] = {
                            "suffix": current_suffix,
                            "agent_status": "idle",
                        }
                        self.save_state()
                        review_worker_info = None
                        needs_dispatch = True
                else:
                    needs_dispatch = False
                    prompted_head = review_worker_info.get("prompted_head")
                    reprompted_head = review_worker_info.get("reprompted_head")
                    head_mismatch = prompted_head != pr_head

                    needs_reprompt = False
                    reprompt = False
                    if head_mismatch:
                        needs_reprompt = True
                    elif not invalid_pass_urls and (
                        review_prompt_pending
                        or (
                            agent_status in ("idle", "done")
                            # A Claude or agy reviewer waiting on its background commands, or a
                            # Claude reviewer retrying an API error, is not stopped;
                            # wait_for_conclusion handles it (#852, #2393).
                            and not self.worker_parked_on_api_or_background(
                                "review", reviewer_name, review_worker_info.get("pane")
                            )
                        )
                    ):
                        review_prompt_pending = False
                        if int(self.self_heal_record("review").get("prompted", 0)) >= 1:
                            # The one re-prompt of this review is spent and it stopped again.
                            self.review_heal_replace(reviewer_name, review_worker_info, skipped_agents)
                            continue
                        needs_reprompt = True
                        reprompt = True

            if needs_dispatch or head_mismatch:
                # #1020: bring the PR up to the target before it is reviewed.
                update_status, pr_head = self.update_pr_branch("review", pr, pr_head)
                if update_status in ("updated", "moved"):
                    continue
                if update_status == "conflict":
                    conflicts = self.get_trial_merge_conflicts(self.target, pr_head)
                    # A conflict only in memory/ or .changeset/ keeps the old path
                    # (review now, merge-main at merge time).
                    if not conflicts or any(
                        not (f.startswith("memory/") or f.startswith(".changeset/"))
                        for f in conflicts
                    ):
                        conflicts_count = self.state.get("consecutive_conflicts", 0) + 1
                        self.state["consecutive_conflicts"] = conflicts_count
                        self.save_state()
                        if conflicts_count >= 3:
                            self.wake("conflict", f"PR #{pr}")
                        self.handle_conflict(conflicts, pr_comments)
                        continue
                conflicts = self.get_trial_merge_conflicts(self.target, pr_head)
                non_exempt = [
                    f for f in conflicts
                    if not (f.startswith("memory/") or f.startswith(".changeset/"))
                ]
                if non_exempt:
                    conflicts_count = self.state.get("consecutive_conflicts", 0) + 1
                    self.state["consecutive_conflicts"] = conflicts_count
                    self.save_state()
                    if conflicts_count >= 3:
                        self.wake("conflict", f"PR #{pr}")
                    self.handle_conflict(non_exempt, pr_comments)
                    continue
                else:
                    self.state["consecutive_conflicts"] = 0
                    self.save_state()

                if not self.check_changeset(pr_head):
                    self.log(f"PR #{pr} is missing a changeset; prompting implementer")
                    self.handle_missing_changeset(pr_comments)
                    continue

            if same_worker and not needs_dispatch:
                if needs_reprompt:
                    self.ensure_review_worktree(reviewer_worktree, pr_head)
                    worktree_head = self.review_worktree_head(reviewer_worktree)
                    if worktree_head != pr_head:
                        self.checkout_review_worktree(reviewer_worktree, pr_head)
                    if self.prompt_live_reviewer(
                        reviewer_name,
                        review_worker_info,
                        pr,
                        reviewer_worktree,
                        pr_head,
                        curr_round,
                        reprompt=reprompt,
                        pr_comments=pr_comments,
                        pr_body=pr_body,
                    ):
                        needs_dispatch = False
                    else:
                        needs_dispatch = True

            if needs_dispatch:
                if not reviewer_worktree.exists():
                    res_wt, tried = self.run_worktree_add(
                        ["git", "worktree", "add", "--detach", str(reviewer_worktree), pr_head]
                    )
                    if res_wt.returncode != 0:
                        self.wake(
                            "error",
                            f"worktree step_review: git worktree add failed: {res_wt.stderr.strip() or res_wt.stdout.strip()} tried={tried}",
                        )
                elif (reviewer_worktree / ".git").exists() and self.review_worktree_head(reviewer_worktree) != pr_head:
                    self.checkout_review_worktree(reviewer_worktree, pr_head)

                def _open_review_tab() -> tuple[str, str]:
                    try:
                        info = self.open_tab(reviewer_name, reviewer_worktree)
                    except terminal.TerminalError as err:
                        self.wake("error", f"tab step_review: herdr tab create failed: {err}")
                    return info.ref, info.group

                review_token = self.rotate_review_token()
                prompt = self.get_review_prompt(
                    reviewer_worktree,
                    pr,
                    pr_head,
                    review_token,
                    pr_comments=pr_comments,
                    pr_body=pr_body,
                )
                on_dispatch_failure = None
                if pending_switch_info:
                    on_dispatch_failure = self.review_switch_failure_resolver(
                        pending_switch_info
                    )
                started_info, pane_id, tab_id = self._dispatch_worker_with_tab(
                    "review",
                    reviewer_name,
                    reviewer_worktree,
                    self.risk,
                    prompt,
                    skipped_agents,
                    create_tab=_open_review_tab,
                    on_dispatch_failure=on_dispatch_failure,
                    resume_session=resume_session,
                )
                review_wake_detail = pane_id or reviewer_name
                if pending_switch_info:
                    switch_line = (
                        f"review-switch: issue={self.issue} "
                        f"from={pending_switch_info['from']} "
                        f"to={started_info.get('agent', '')} "
                        f"line={pending_switch_info['line'][:200]}"
                    )
                    self.log(switch_line)
                    print(switch_line, flush=True)
                    pending_switch_info = None

                kept_session = (
                    resume_session
                    if curr_round == 2 and resume_session and _is_claude_agent_name(started_info.get("agent", ""))
                    else ""
                )
                review_worker_info = worker_record(
                    started_info,
                    name=reviewer_name,
                    same_model=started_info.get("same-model") == "yes",
                    pane=pane_id,
                    tab_id=tab_id,
                    worktree=str(reviewer_worktree),
                    suffix=current_suffix,
                    prompted_head=pr_head,
                    prompted_round=curr_round,
                    **({"session_id": kept_session} if kept_session else {}),
                )
                self.state.setdefault("workers", {})["review"] = review_worker_info
                self.save_state("waiting_review")

            # Wait for review worker
            def find_rev_conclusion() -> str | None:
                pr_res = self.gh(["pr", "view", str(pr), "--json", "comments"])
                pr_comments = []
                if pr_res.returncode == 0:
                    try:
                        pr_comments = json.loads(pr_res.stdout).get("comments", [])
                    except Exception:
                        pr_comments = []
                conclusion = conclusion_for_head(
                    pr_comments,
                    self.state.get("head") or pr_head,
                    self.state.get("dispatched_at", {}).get("review"),
                    self.log,
                    self.state.get("review_token_sha256"),
                    invalid_pass_urls,
                )
                return conclusion[1] if conclusion else None

            res = self.wait_healed(
                "review",
                reviewer_name,
                pane_id,
                find_rev_conclusion,
                github_probe=lambda: self.github_update_marker("pull", pr),
                on_silent=lambda: self.wake("review-token-missing", f"PR #{pr}") if invalid_pass_urls else None,
            )
            if res.kind in ("429", "worker-error"):
                review_agent = review_worker_info.get("agent", "") if review_worker_info else ""
                review_account = review_worker_info.get("account", "") if review_worker_info else ""
                review_model = review_worker_info.get("model", "") if review_worker_info else ""
                error_line = str(res.payload or "")

                if res.kind == "429" or self.detect_429(error_line)[0]:
                    self.report_exhausted(review_agent, review_account, review_model, error_line)

                if not review_agent:
                    self.wake("exhausted", review_wake_detail)
                switches = int(self.state.get("review_switches_this_round", 0))
                if switches >= MAX_REVIEW_SWITCHES:
                    self.wake(
                        "worker-error",
                        f"issue={self.issue} role=review agent={reviewer_name} line={error_line[:200]}",
                    )

                self.state["review_switches_this_round"] = switches + 1
                self.close_worker_tab(reviewer_name)
                skipped_agents.append(review_agent)
                current_suffix = self.next_suffix(current_suffix)
                self.state.setdefault("workers", {})["review"] = {
                    "suffix": current_suffix,
                    "agent_status": "idle",
                }
                if "review" in self.state.get("dispatched_at", {}):
                    del self.state["dispatched_at"]["review"]
                pending_switch_info = {
                    "from": review_agent,
                    "line": error_line,
                    "reviewer": reviewer_name,
                }
                self.log(
                    f"review worker {reviewer_name} failed ({review_agent}): {error_line[:200]}"
                )
                review_worker_info = None
                self.save_state("waiting_review")
                continue

            if res.kind == "heal":
                if res.payload == "prompt":
                    review_prompt_pending = True
                else:
                    self.review_heal_replace(reviewer_name, review_worker_info, skipped_agents)
                continue
            if res.kind == "blocked":
                self.wake("blocked", f"{review_wake_detail} {self.blocked_recheck_note()}")
            if res.kind == "timeout":
                self.wake("timeout", review_wake_detail)
            if res.kind != "conclusion":
                self.wake("error", f"state step_review: issue={self.issue} role=review unexpected wait result {res.kind}")

            last_comment = res.payload
            first_line = last_comment.splitlines()[0].strip()
            if first_line.startswith("BLOCKED"):
                self.wake("blocked", f"PR #{pr}")
            elif first_line.startswith("REVIEW PASS"):
                self.state["consecutive_conflicts"] = 0
                reviewed_head = self.state["head"]
                review_model = review_worker_info.get("model", "")
                self.run_stats("PASS", review_model)
                self.close_author_tabs()
                self.retire_worker("review")
                self.state["reviewed_head"] = reviewed_head
                self.save_state("reviewed")
                return reviewed_head
            elif first_line.startswith("REVIEW FAIL"):
                self.state["consecutive_conflicts"] = 0
                review_model = review_worker_info.get("model", "")
                pr_head = self.state["head"]
                if pr_head not in self.state.setdefault("failed_heads", []):
                    self.state["failed_heads"].append(pr_head)
                self.state["round"] = len(self.state["failed_heads"]) + 1
                cats = parse_review_fail_categories(last_comment)
                self.run_stats(
                    "FAIL",
                    review_model,
                    round_num=len(self.state["failed_heads"]),
                    sha=pr_head,
                    fail_categories=cats,
                )
                self.save_state()
                if len(self.state["failed_heads"]) >= self.max_rounds:
                    self.log(f"Review failed in round {curr_round}: {last_comment}")
                    self.state["last_review_finding"] = last_comment
                    self.retire_worker("review")
                    self.wake("review-failed", f"PR #{pr}")
                self.retire_worker("review")
                self.repair_round(curr_round, pr_comments)
                continue
            elif first_line.startswith("REVIEW CONFLICT"):
                conflicts_count = self.state.get("consecutive_conflicts", 0) + 1
                self.state["consecutive_conflicts"] = conflicts_count
                self.save_state()
                if conflicts_count >= 3:
                    self.wake("conflict", f"PR #{pr}")
                conflicts = self.get_trial_merge_conflicts(self.target, pr_head)
                review_link = ""
                for c in reversed(pr_comments):
                    body = c.get("body", "").strip()
                    if body.startswith("REVIEW CONFLICT"):
                        review_link = c.get("url", "")
                        break
                self.retire_worker("review")
                self.handle_conflict(conflicts, pr_comments, review_link=review_link)
                continue
            else:
                # A verdict line the relay does not know: prompt once, then replace, then wake.
                review_prompt_pending = int(self.self_heal_record("review").get("prompted", 0)) < 1
                if not review_prompt_pending:
                    self.review_heal_replace(reviewer_name, review_worker_info, skipped_agents)

    def merged_sha_env(self, pr: Any, target_sha: str) -> dict[str, str]:
        """Environment for the post-merge fast check, with LEAD_MERGED_SHA set to this PR's squash commit.

        The variable is exported only when GitHub gives the squash commit (`mergeCommit`), that
        commit is an ancestor of target_sha, and no main-red marker is present. Otherwise it is
        removed from the environment, even when the relay itself inherited it, so
        `${LEAD_MERGED_SHA}~1` expands to `~1` and validate_all.py runs the core check (both
        layers). The decision and its reason go to the relay log. The PR head is never used
        here: a multi-commit PR squash-merged to main has a different commit on main.
        """
        env = {k: v for k, v in os.environ.items() if k != "LEAD_MERGED_SHA"}
        if (self.coord_dir / "main-red").is_file():
            self.log("LEAD_MERGED_SHA 未导出：main-red 标记在，本次按核心档全量检查")
            return env
        res = self.gh(["pr", "view", str(pr), "--json", "mergeCommit"])
        oid = ""
        if res.returncode == 0:
            try:
                merge_commit = json.loads(res.stdout).get("mergeCommit")
            except (ValueError, AttributeError):
                merge_commit = None
            if isinstance(merge_commit, dict):
                oid = str(merge_commit.get("oid") or "").strip()
        if not oid:
            self.log("LEAD_MERGED_SHA 未导出：读不到 PR 的 mergeCommit（gh pr view --json mergeCommit）")
            return env
        anc = self.run_cmd(["git", "merge-base", "--is-ancestor", oid, target_sha])
        if anc.returncode != 0:
            self.log(
                f"LEAD_MERGED_SHA 未导出：{oid} 不是 {target_sha} 的祖先"
                f"（git merge-base 返回 {anc.returncode}）"
            )
            return env
        self.log(f"LEAD_MERGED_SHA 导出为 {oid}，合入后检查按改动范围选")
        return {**env, "LEAD_MERGED_SHA": oid}

    def post_merge_check(self) -> None:
        pr = self.state["pr"]
        merged_sha = self.state.get("merged_sha") or self.state.get("head") or self.state.get("reviewed_head")
        if not merged_sha:
            self.wake("error", "state post_merge_check: post-merge state has no merged SHA")

        main_red_file = self.coord_dir / "main-red"
        rerun = bool(self.state.pop("post_merge_rerun", False))
        if not rerun and main_red_file.is_file():
            self.log("main-red marker present, left for lead")
            self.record_stage_time("post_merge_check_ended")
            self.finish_merged(pr, merged_sha)
            return

        if self.state.get("post_merge_fast_check") == "passed":
            target_sha = self.state.get("waiting_main_sha") or merged_sha
            deploy_failure = self.state.get("deploy_failure")
            self.log(f"post-merge fast check already passed for {target_sha}, resuming main CI wait")
            self.record_stage_time("post_merge_check_ended")
            final_line = None
            if deploy_failure is not None:
                final_line = f"wake: deploy-failed {target_sha} {deploy_failure}"
            self.finish_merged(pr, merged_sha, final_line, target_sha=target_sha)
            return

        self.run_cmd(["git", "fetch", "origin", self.target])
        sha_res = self.run_cmd(["git", "rev-parse", f"origin/{self.target}"])
        target_sha = sha_res.stdout.strip()

        lock_fd = self.acquire_post_merge_lock()
        tmp_dir: str | None = None
        check_failed = False
        already_red = False
        failure_line = ""
        deploy_ran = False
        deploy_failure: str | None = None
        try:
            try:
                if self.main_red_points_at(target_sha):
                    self.log(f"main-red 已指向 {target_sha}，不重复检查")
                    already_red = True
                else:
                    tmp_dir = tempfile.mkdtemp(prefix="relay-post-merge-")
                    wt_res, tried = self.run_worktree_add(
                        ["git", "worktree", "add", "--detach", tmp_dir, target_sha]
                    )
                    if wt_res.returncode != 0:
                        self.wake(
                            "error",
                            f"post-merge post_merge_check: git worktree add failed: {wt_res.stderr.strip() or wt_res.stdout.strip()} tried={tried}",
                        )

                    cmd_to_run = None
                    check_env: dict[str, str] | None = None
                    if self.fast_check_cmd:
                        cmd_to_run = ["/bin/sh", "-c", self.fast_check_cmd]
                        check_env = self.merged_sha_env(pr, target_sha)
                    elif (Path(tmp_dir) / "tools" / "validate_all.py").is_file():
                        cmd_to_run = [sys.executable, "tools/validate_all.py"]

                    if cmd_to_run:
                        self.log(f"Running post-merge fast check on {self.target} ({target_sha})")
                        res_chk = self.run_post_merge_command(
                            cmd_to_run,
                            Path(tmp_dir),
                            target_sha=target_sha,
                            on_fail=lambda res: self.write_main_red_marker(
                                main_red_file, target_sha, self.failure_line_of(res)
                            ),
                            held_lock=True,
                            env=check_env,
                        )
                        if res_chk is None:
                            # Another relay already checked this sha under the lock and left main-red for it.
                            already_red = True
                        elif res_chk.returncode != 0:
                            check_failed = True
                            failure_line = self.failure_line_of(res_chk)
            finally:
                self.release_post_merge_lock(lock_fd)

            if not check_failed and not already_red and tmp_dir:
                # Main is green (or has no code check): clear main-red before
                # the deploy confirmation, so a deploy failure never leaves it behind.
                if main_red_file.is_file():
                    try:
                        main_red_file.unlink()
                    except OSError:
                        pass
                if self.deploy_check_cmd:
                    deploy_ran = True
                    deploy_failure = self.run_deploy_check(Path(tmp_dir), target_sha)
        finally:
            if tmp_dir:
                self.run_cmd(["git", "worktree", "remove", "--force", tmp_dir])
                shutil.rmtree(tmp_dir, ignore_errors=True)

        if check_failed:
            # The marker was already written under the lock, before the next relay could read it.
            self.record_main_red_stat(target_sha, failure_line)
            self.wake("main-red", target_sha)

        final_line = None
        if deploy_failure is not None:
            if self.record_deploy_failure(target_sha, deploy_failure):
                final_line = f"wake: deploy-failed {target_sha} {deploy_failure}"
        elif deploy_ran:
            self.clear_deploy_red(target_sha)

        self.state["post_merge_fast_check"] = "passed"
        self.state["waiting_main_sha"] = target_sha
        self.state["deploy_failure"] = deploy_failure
        self.state["deploy_ran"] = deploy_ran
        self.save_state("post_merge_check")

        self.record_stage_time("post_merge_check_ended")
        self.finish_merged(pr, merged_sha, final_line, target_sha=target_sha)

    @staticmethod
    def failure_line_of(res: subprocess.CompletedProcess[str]) -> str:
        """The line that names a failed check: the last line saying fail or error, else the last line."""
        lines = [l.strip() for l in (res.stdout + "\n" + res.stderr).splitlines() if l.strip()]
        failed_lines = [l for l in lines if "fail" in l.lower() or "error" in l.lower()]
        return failed_lines[-1] if failed_lines else (lines[-1] if lines else "check failed")

    def run_deploy_check(self, cwd: Path, sha: str) -> str | None:
        """Run the project's deploy confirmation in the check worktree; None means it passed.

        It takes no machine-wide lock: a deploy can take half an hour, and the
        lock is for the code check only. Several relays may wait on the same
        deploy at once, which is why record_deploy_failure creates the marker
        atomically.
        """
        self.log(f"Running deploy confirmation on {self.target} ({sha})")
        res = self.run_cmd(["/bin/sh", "-c", self.deploy_check_cmd], cwd=cwd)
        if res.returncode == 0:
            return None
        return self.failure_line_of(res)

    def record_deploy_failure(self, sha: str, failure: str) -> bool:
        """Mark a failed deploy confirmation in deploy-red; True means this relay raised it.

        The first failure creates deploy-red with O_EXCL: the relay that wins
        the create wakes the lead and records the stat, and the others only
        move last_sha and count, so one incident wakes the lead once.
        """
        path = self.coord_dir / "deploy-red"
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            fd = None
        if fd is not None:
            data = {"sha": sha, "failure": failure, "first_seen": now, "last_sha": sha, "count": 1}
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=2, ensure_ascii=False))
            self.log(f"deploy-red created for {sha}: {failure}")
            self.record_stat_event(
                "record-deploy-failed",
                f"deploy-failed:{sha}",
                ["--sha", sha, "--failure", failure],
            )
            return True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        count = data.get("count") if isinstance(data.get("count"), int) else 1
        data.setdefault("sha", sha)
        data.setdefault("failure", failure)
        data.setdefault("first_seen", now)
        data["last_sha"] = sha
        data["count"] = count + 1
        tmp_path = path.with_name(f"deploy-red.tmp-{os.getpid()}")
        tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, path)
        self.log(
            f"deploy-red already present (first failed sha {data['sha']}); "
            f"{sha} failed the deploy confirmation too, count {count + 1}, no wake"
        )
        return False

    def clear_deploy_red(self, sha: str) -> None:
        path = self.coord_dir / "deploy-red"
        existed = path.is_file()
        if existed:
            try:
                path.unlink()
            except OSError:
                pass
        suffix = ", deploy-red removed" if existed else ""
        self.log(f"deploy confirmation passed for {sha}{suffix}")

    def record_main_ci_failure(self, sha: str, failure: str) -> bool:
        """Mark a failed CI check on the target in its red marker; True means this relay raised it (#1794)."""
        name = ci_red_marker_name(self.target)
        path = self.coord_dir / name
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            fd = None
        if fd is not None:
            data = {"sha": sha, "failure": failure, "first_seen": now, "last_sha": sha, "count": 1}
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=2, ensure_ascii=False))
            self.log(f"{name} created for {sha}: {failure}")
            return True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        count = data.get("count") if isinstance(data.get("count"), int) else 1
        data.setdefault("sha", sha)
        data.setdefault("failure", failure)
        data.setdefault("first_seen", now)
        data["last_sha"] = sha
        data["count"] = count + 1
        tmp_path = path.with_name(f"{name}.tmp-{os.getpid()}")
        tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_path, path)
        self.log(
            f"{name} already present (first failed sha {data['sha']}); "
            f"{sha} failed CI on {self.target} too, count {count + 1}, no wake"
        )
        return False

    def clear_main_ci_red(self, green_sha: str) -> None:
        name = ci_red_marker_name(self.target)
        path = self.coord_dir / name
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        marker_sha = data.get("last_sha") or data.get("sha")
        if not marker_sha:
            try:
                path.unlink()
            except OSError:
                pass
            self.log(f"{name} removed (unreadable marker)")
            return

        res = self.run_cmd(["git", "merge-base", "--is-ancestor", marker_sha, green_sha])
        if res.returncode == 0:
            try:
                path.unlink()
            except OSError:
                pass
            self.log(f"{name} removed: {green_sha} is descendant of {marker_sha}")
        else:
            self.log(f"{name} retained: {green_sha} is not descendant of {marker_sha}")

    def wait_main_ci(
        self,
        target_sha: str,
        required_checks: list[str],
        skippable_checks: list[str],
    ) -> tuple[str, str | None]:
        """Wait for main CI required checks on target_sha.

        Returns (outcome, detail) where outcome is:
        - "passed": all required checks completed successfully
        - "failed": at least one required check failed in a completed run
        - "cancelled": the run was cancelled/preempted
        - "timeout": wait timed out
        """
        started = self.clock()
        self.log(f"Waiting for main CI on {self.target} ({target_sha})")
        while True:
            elapsed = self.clock() - started
            if elapsed >= self.main_ci_max_wait:
                self.log(f"main CI wait timed out for {target_sha} after {elapsed:.1f}s, no wake")
                return "timeout", None

            res = self.gh(
                [
                    "run",
                    "list",
                    "--commit",
                    target_sha,
                    "--branch",
                    self.target,
                    "--event",
                    "push",
                    "--json",
                    "databaseId,name,workflowName,status,conclusion",
                ]
            )
            if res.returncode != 0:
                self.log(f"gh run list failed for {target_sha}: {res.stderr.strip() or res.stdout.strip()}")
                self.sleep(self.main_ci_poll_interval)
                continue

            try:
                runs = json.loads(res.stdout)
            except Exception:
                runs = []

            if not isinstance(runs, list) or not runs:
                self.log(f"main CI runs pending for {target_sha} (empty run list)")
                self.sleep(self.main_ci_poll_interval)
                continue

            any_pending = False
            has_cancelled = False
            failed_check: str | None = None
            found_required: set[str] = set()

            for run in runs:
                if not isinstance(run, dict):
                    continue
                run_status = str(run.get("status") or "").lower()
                run_conclusion = str(run.get("conclusion") or "").lower()
                run_name = str(run.get("name") or run.get("workflowName") or "").strip()
                run_id = run.get("databaseId")

                if run_conclusion == "cancelled":
                    has_cancelled = True
                    self.log(f"main CI run {run_id} ({run_name}) was cancelled/preempted")
                    jobs = run.get("jobs")
                    if isinstance(jobs, list):
                        for job in jobs:
                            if isinstance(job, dict):
                                jname = str(job.get("name") or "").strip()
                                if jname in required_checks:
                                    found_required.add(jname)
                    if run_name in required_checks:
                        found_required.add(run_name)
                    continue

                if run_status != "completed" or not run_conclusion:
                    any_pending = True
                    continue

                jobs = run.get("jobs")
                if jobs is None and run_id is not None:
                    view_res = self.gh(
                        ["run", "view", str(run_id), "--json", "jobs,conclusion"]
                    )
                    if view_res.returncode == 0:
                        try:
                            vdata = json.loads(view_res.stdout)
                            if isinstance(vdata, dict):
                                jobs = vdata.get("jobs")
                        except Exception:
                            pass

                if isinstance(jobs, list):
                    for job in jobs:
                        if not isinstance(job, dict):
                            continue
                        jname = str(job.get("name") or "").strip()
                        jconc = str(job.get("conclusion") or "").lower()
                        jstat = str(job.get("status") or "").lower()
                        if jname in required_checks:
                            found_required.add(jname)
                            if jstat != "completed":
                                any_pending = True
                            elif jconc in ("failure", "timed_out", "action_required", "startup_failure"):
                                failed_check = f"{jname} failed"
                                break
                            elif jconc == "skipped" and jname not in skippable_checks:
                                failed_check = f"{jname} skipped"
                                break

                if failed_check:
                    break

                if run_name in required_checks:
                    found_required.add(run_name)
                    if run_conclusion in ("failure", "timed_out", "action_required", "startup_failure"):
                        failed_check = f"{run_name} failed"
                        break
                    elif run_conclusion == "skipped" and run_name not in skippable_checks:
                        failed_check = f"{run_name} skipped"
                        break

            if failed_check:
                self.log(f"main CI check failed on {target_sha}: {failed_check}")
                return "failed", failed_check

            missing = [req for req in required_checks if req not in found_required]
            if any_pending or (missing and not has_cancelled):
                self.log(f"main CI pending on {target_sha} (missing: {missing}, any_pending: {any_pending})")
                self.sleep(self.main_ci_poll_interval)
                continue

            if has_cancelled and not any_pending:
                self.log(f"main CI on {target_sha} had cancelled/preempted run, not treated as red")
                return "cancelled", None

            return "passed", None

    def run_post_merge_command(
        self,
        cmd: list[str],
        cwd: Path,
        *,
        target_sha: str | None = None,
        on_fail: Callable[[subprocess.CompletedProcess[str]], None] | None = None,
        held_lock: bool = False,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str] | None:
        """Run the post-merge check while holding the project's post-merge lock.

        Relays of one project take turns: a waiting relay blocks here, keeps
        its state step, and logs its wait once a minute. The lock is released
        on every exit path, and the OS frees it if the holder dies. Across
        projects the command goes through checkq.py (merge priority), which
        bounds the machine-wide load.

        With target_sha, the main-red marker is read under the lock: when it
        already names target_sha, another relay checked this sha and failed it,
        so this relay returns None without running the check. A failed check
        calls on_fail while the lock is still held, so the marker is in place
        before the next relay gets the lock.
        """
        lock_fd = None if held_lock else self.acquire_post_merge_lock()
        try:
            if target_sha is not None and self.main_red_points_at(target_sha):
                self.log(f"main-red 已指向 {target_sha}，不重复检查")
                return None
            # env is passed only when set, so callers and stubs that predate it see the same call.
            env_kwargs = {} if env is None else {"env": env}
            res = self.run_cmd(checkq_wrap(cmd), cwd=cwd, **env_kwargs)
            if res.returncode != 0 and on_fail is not None:
                on_fail(res)
            return res
        finally:
            if not held_lock:
                self.release_post_merge_lock(lock_fd)

    def main_red_points_at(self, sha: str) -> bool:
        """True when the main-red marker names sha; an unreadable marker names nothing."""
        try:
            data = json.loads((self.coord_dir / "main-red").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and data.get("sha") == sha

    def write_main_red_marker(self, path: Path, sha: str, failure: str) -> None:
        data = {"sha": sha, "failure": failure, "fix_issue": None}
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def acquire_post_merge_lock(self) -> int | None:
        lock_path = post_merge_lock_path(self.coord_dir)
        if lock_path is None:
            return None
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            self.wake("error", f"post-merge acquire_post_merge_lock: post-merge lock failed: {exc}")
        last_log: float | None = None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                now = time.monotonic()
                if last_log is None or now - last_log >= POST_MERGE_LOCK_LOG_SECONDS:
                    holder = os.pread(fd, 256, 0).decode("utf-8", "replace").strip() or "未知"
                    self.log(f"等待本项目合并后检查的锁，持有者 {holder}")
                    last_log = now
                time.sleep(POST_MERGE_LOCK_POLL_SECONDS)
        os.ftruncate(fd, 0)
        os.write(fd, f"pid {os.getpid()} issue #{self.issue}\n".encode("utf-8"))
        return fd

    @staticmethod
    def release_post_merge_lock(fd: int | None) -> None:
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def current_pr_head_and_state(self, pr: int, fallback_head: str) -> tuple[str, str]:
        pr_view = self.gh(
            ["pr", "view", str(pr), "--json", "headRefOid,state"]
        )
        current_head = fallback_head
        pr_state = "OPEN"
        if pr_view.returncode == 0:
            try:
                data = json.loads(pr_view.stdout)
                current_head = data.get("headRefOid", fallback_head)
                pr_state = data.get("state", "OPEN")
            except Exception:
                pass
        self.state["head"] = current_head
        return current_head, pr_state

    def wait_for_merged_after_merge_error(self, pr: int, head: str) -> bool:
        """After a failed gh pr merge, ask GitHub whether the PR merged anyway (#1018).

        True only when GitHub reports MERGED within the poll ceiling. The error
        text is never used to decide that the PR merged.
        """
        for poll in range(self.merge_error_max_polls):
            if poll:
                time.sleep(self.merge_error_poll_interval)
            _, pr_state = self.current_pr_head_and_state(pr, head)
            if pr_state == "MERGED":
                return True
        return False

    def find_merge_main_conclusion(self) -> str | None:
        iss_res = self.gh(
            ["issue", "view", str(self.issue), "--json", "comments"]
        )
        comments = []
        if iss_res.returncode == 0:
            try:
                comments = json.loads(iss_res.stdout).get("comments", [])
            except Exception:
                comments = []
        fresh_comments = self.filter_fresh_comments(comments, "merge-main")
        for comment in reversed(fresh_comments):
            body = comment.get("body", "").strip()
            if body.startswith("DONE ") or body.startswith("BLOCKED"):
                self._last_candidate_comment["merge-main"] = comment
                return body
        self._last_candidate_comment["merge-main"] = None
        return None

    def handle_merge_main(
        self,
        reviewed_head: str,
        mm_name: str,
        mm_pane: str | None,
        conclusion: str | None = None,
    ) -> str:
        """Wait for or consume one merge-main conclusion and apply its new head."""
        self._active_role = "merge-main"
        if conclusion and not conclusion_is_qualified(conclusion):
            self.reject_candidate("merge-main")
            conclusion = None
        if conclusion is None:
            while True:
                res = self.wait_healed(
                    "merge-main",
                    mm_name,
                    mm_pane,
                    self.find_merge_main_conclusion,
                    github_probe=lambda: self.github_update_marker("issue", self.issue),
                    prompt=self_heal_prompt("merge-main", self.issue),
                    qualifies=conclusion_is_qualified,
                )
                if res.kind == "worker-error":
                    self._wake_pinned("merge-main", "worker-error", f"issue={self.issue} role=merge-main agent={mm_name} line={res.payload[:200]}")
                if res.kind == "429":
                    mm_worker = self.state.get("workers", {}).get("merge-main", {})
                    self.report_exhausted(
                        mm_worker.get("agent", ""),
                        mm_worker.get("account", ""),
                        mm_worker.get("model", ""),
                        res.payload,
                    )
                    mm_pane = self.redispatch_worker("merge-main", "quota", error_line=res.payload)
                    mm_worker = self.state.get("workers", {}).get("merge-main", {})
                    mm_name = mm_worker.get("name", mm_name)
                    continue
                if res.kind == "blocked":
                    self.wake("blocked", f"{mm_pane or mm_name} {self.blocked_recheck_note()}")
                if res.kind == "timeout":
                    self.wake("timeout", mm_pane or mm_name)
                if res.kind != "conclusion":
                    self.wake("error", f"state handle_merge_main: issue={self.issue} role=merge-main unexpected wait result {res.kind}")
                conclusion = res.payload
                break

        first_line = conclusion.splitlines()[0].strip()
        if first_line.startswith("BLOCKED"):
            self.wake("blocked", first_line, role="merge-main")
        parts = first_line.split()
        new_head = parts[1]

        is_equiv, _ = self.is_merge_equivalent(new_head, reviewed_head)
        if not is_equiv:
            self.wake("difference-outside-memory", f"PR #{self.state['pr']}")

        self.state["head"] = new_head
        self._last_candidate_comment["merge-main"] = None
        self._active_role = None
        self.save_state("merging")
        self.close_worker_tab(mm_name)
        return new_head

    def resume_waiting_merge_main(self) -> None:
        reviewed_head = self.state.get("reviewed_head")
        if not reviewed_head:
            self.wake("error", "state resume_waiting_merge_main: waiting_merge_main state has no reviewed head")
        mm_worker = self.state.get("workers", {}).get("merge-main", {})
        mm_name = mm_worker.get("name", f"{self.prefix}-m{self.issue}")
        mm_pane, _ = self.resolve_worker_pane("merge-main", mm_name)

        conclusion = self.find_merge_main_conclusion()
        if conclusion is None and not self.worker_alive(mm_name):
            self.step_merge(reviewed_head)
            return
        self.handle_merge_main(reviewed_head, mm_name, mm_pane, conclusion)
        self.step_merge(reviewed_head)

    def step_merge(self, reviewed_head: str) -> None:
        """Handles mergeability check, merge-main dispatch if memory conflict, and final squash merge."""
        pr = self.state["pr"]
        self.save_state("merging")

        while True:
            current_head, pr_state = self.current_pr_head_and_state(pr, reviewed_head)
            if pr_state == "MERGED":
                if "merged_at" not in self.state.get("stage_times", {}):
                    self.record_stage_time("merged", sha=current_head)
                self.state["merged_sha"] = current_head
                self.save_state("post_merge_check")
                self.post_merge_check()
                return

            main_red_file = self.coord_dir / "main-red"
            waited_for_main_red = False
            while main_red_file.is_file():
                if not waited_for_main_red:
                    self.record_stage_time("enter_waiting_main_red")
                self.save_state("waiting_main_red")
                marker_unreadable = False
                try:
                    mr_data = json.loads(main_red_file.read_text(encoding="utf-8"))
                except Exception:
                    mr_data = {}
                    marker_unreadable = True
                if not isinstance(mr_data, dict):
                    mr_data = {}
                    marker_unreadable = True
                marker_sha = str(mr_data.get("sha") or "unreadable")
                if marker_unreadable:
                    self.wake("main-red-waiting", "unreadable")
                fix_issue = mr_data.get("fix_issue")
                fix_issue_text = (
                    str(fix_issue).strip().lstrip("#")
                    if fix_issue is not None
                    else ""
                )
                if fix_issue_text == str(self.issue):
                    self.log(f"main-red fix_issue matches #{self.issue}, proceeding to merge")
                    self.state.pop("main_red_wait_started", None)
                    self.save_state("merging")
                    break
                if not fix_issue_text:
                    self.wake("main-red-waiting", marker_sha)

                wait_started = self.parse_iso_datetime(
                    self.state.get("main_red_wait_started", "")
                )
                if wait_started is None:
                    wait_started = datetime.now(timezone.utc)
                    self.state["main_red_wait_started"] = wait_started.isoformat()
                    self.save_state()
                elapsed = (datetime.now(timezone.utc) - wait_started).total_seconds()
                if elapsed >= self.main_red_max_wait:
                    self.wake(
                        "main-red-waiting",
                        f"{marker_sha} fix=#{fix_issue_text}",
                    )
                self.log(
                    f"main-red present with fix_issue={fix_issue}, "
                    "not merging, waiting..."
                )
                self.save_state()
                time.sleep(self.main_red_poll_interval)
                waited_for_main_red = True

            if not main_red_file.is_file() and self.state.pop(
                "main_red_wait_started", None
            ) is not None:
                self.save_state("merging")

            if waited_for_main_red:
                self.record_stage_time("leave_waiting_main_red")
                current_head, pr_state = self.current_pr_head_and_state(pr, current_head)
                if pr_state == "MERGED":
                    if "merged_at" not in self.state.get("stage_times", {}):
                        self.record_stage_time("merged", sha=current_head)
                    self.state["merged_sha"] = current_head
                    self.save_state("post_merge_check")
                    self.post_merge_check()
                    return

            # Check head equivalence
            if current_head != reviewed_head:
                is_equiv, reason = self.is_merge_equivalent(current_head, reviewed_head)
                if not is_equiv:
                    # #816: a head that moved after PASS but still contains the
                    # PASS head is re-reviewed here, at most twice per issue.
                    # Nothing merges until a PASS names the new head.
                    old_head = reviewed_head
                    containment = self.pass_head_containment(old_head, current_head)
                    record = self.self_heal_record("merge")
                    rereviews = int(record.get("rereviews", 0))
                    if containment == "contains" and rereviews < 2:
                        if self.rereview_pushed_head("merging") == "implementer_done":
                            rereviews += 1
                            record["rereviews"] = rereviews
                            self.log(
                                f"SELF-HEAL: sha-mismatch rereview "
                                f"{old_head[:7]}->{current_head[:7]} count={rereviews}"
                            )
                            self.save_state("implementer_done")
                            self._moved_head_rereview = old_head
                            try:
                                reviewed_head = self.step_review()
                            finally:
                                self._moved_head_rereview = None
                            self.save_state("merging")
                            continue
                    verdict = {
                        "contains": "包含",
                        "not_contained": "不包含",
                    }.get(containment, "无法判断")
                    self.wake(
                        "sha-mismatch",
                        f"#{self.issue} what=PR head 从 {old_head[:7]} 变成 {current_head[:7]}，"
                        f"{verdict} 已通过的提交 tried=已自动重审 {rereviews} 次 "
                        "need=确认是谁推的、要不要接受这个 head",
                    )

            # #1020: bring the PR up to the target once before it merges. The new
            # head goes round the loop again to be judged against the reviewed one.
            if not self.state.get("merge_update_done"):
                update_status, _ = self.update_pr_branch("merge", pr, current_head)
                if update_status != "current":
                    self.state["merge_update_done"] = True
                    self.save_state()
                if update_status in ("updated", "moved"):
                    continue

            # A draft waits for the Owner. An unreadable flag keeps the old path.
            is_draft: bool | None = None
            draft_res = self.gh(
                ["pr", "view", str(pr), "--json", "isDraft"]
            )
            if draft_res.returncode == 0:
                try:
                    draft_payload = json.loads(draft_res.stdout)
                except Exception:
                    draft_payload = None
                if isinstance(draft_payload, dict) and isinstance(
                    draft_payload.get("isDraft"), bool
                ):
                    is_draft = draft_payload["isDraft"]
            if is_draft is True:
                self.wake("awaiting-approval", f"PR #{pr}")

            # Check mergeable status
            mergeable = "UNKNOWN"
            for attempt in range(6):
                m_res = self.gh(["pr", "view", str(pr), "--json", "mergeable"])
                if m_res.returncode == 0:
                    try:
                        mergeable = json.loads(m_res.stdout).get("mergeable", "UNKNOWN")
                    except Exception:
                        mergeable = "UNKNOWN"
                if mergeable != "UNKNOWN":
                    break
                time.sleep(self.poll_interval if self.poll_interval < 10 else 10)

            if mergeable == "UNKNOWN":
                # #1018: GitHub can report UNKNOWN while a merge is in progress. Read
                # the PR state once before waking; MERGED takes the already-merged path.
                _, unknown_state = self.current_pr_head_and_state(pr, current_head)
                if unknown_state == "MERGED":
                    if "merged_at" not in self.state.get("stage_times", {}):
                        self.record_stage_time("merged", sha=current_head)
                    self.state["merged_sha"] = current_head
                    self.save_state("post_merge_check")
                    self.post_merge_check()
                    return
                self.wake("mergeable-unknown", f"PR #{pr}")

            if mergeable == "CONFLICTING":
                # Trial merge to see conflicting files
                conflicts = self.get_trial_merge_conflicts(self.target, current_head)
                for f in conflicts:
                    if not (f.startswith("memory/") or f.startswith(".changeset/")):
                        self.wake("conflict", f"PR #{pr}")

                # Confined to memory/ or .changeset/: dispatch merge-main
                # Remember the checks seen before merge-main pushes, so an empty
                # rollup right after the push keeps waiting (#690).
                self.read_check_rollup(pr)
                mm_name = f"{self.prefix}-m{self.issue}"
                mm_worktree = self.worktree_root / mm_name
                if not mm_worktree.exists():
                    res_wt, tried = self.run_worktree_add(
                        [
                            "git",
                            "worktree",
                            "add",
                            "--detach",
                            str(mm_worktree),
                            f"issue-{self.issue}",
                        ]
                    )
                    if res_wt.returncode != 0:
                        self.wake(
                            "error",
                            f"worktree step_merge: git worktree add failed: {res_wt.stderr.strip() or res_wt.stdout.strip()} tried={tried}",
                        )

                existing_worker: terminal.TermInfo | None = None
                other_ws_worker = False
                try:
                    mm_term = terminal.get(mm_name)
                except terminal.TerminalError:
                    mm_term = None
                if mm_term is not None:
                    if self._term_here(mm_term):
                        existing_worker = mm_term
                    else:
                        other_ws_worker = True

                if other_ws_worker:
                    self._wake_pinned("merge-main", "no-start", f"agent_name_taken {mm_name}")
                elif existing_worker is not None:
                    existing_status = existing_worker.status.lower()
                    if existing_status in ("working", "blocked"):
                        mm_pane = self.record_merge_main_worker(mm_name, mm_worktree)
                        self.handle_merge_main(reviewed_head, mm_name, mm_pane)
                        continue
                    self.close_worker_tab(mm_name)
                    if isinstance(self.state.get("workers"), dict):
                        self.state["workers"].pop("merge-main", None)

                brief_path = self.get_brief_path("merge-main")
                prompt = (
                    f"Read and follow {brief_path} exactly. "
                    f"Parameters: ISSUE={self.issue} PR={pr} BRANCH=issue-{self.issue} WORKTREE={mm_worktree} TARGET={self.target}."
                )
                started_info = self.dispatch_worker_new_tab(
                    "merge-main", mm_name, mm_worktree, self.risk, prompt, []
                )
                mm_pane = started_info.get("pane", "")
                if not mm_pane:
                    self.wake("error", "tab step_merge: merge-main tab create returned no pane")
                mm_worker_info = worker_record(
                    started_info,
                    name=mm_name,
                    pane=mm_pane,
                    tab_id=started_info.get("tab_id", ""),
                    worktree=str(mm_worktree),
                )
                self.state.setdefault("workers", {})["merge-main"] = mm_worker_info
                self.save_state("waiting_merge_main")
                self.handle_merge_main(
                    reviewed_head, mm_name, mm_pane
                )
                continue

            if mergeable == "MERGEABLE":
                if self.wait_for_checks(pr, current_head):
                    # #1795: the target moved and the branch was updated; the new
                    # head goes round the loop to be judged, and nothing merges yet.
                    continue
                if self.wait_if_merge_paused(pr):
                    # pause_merge is active: hold at step="merging", then re-check PR state.
                    continue
                # gh pr merge <pr> --squash --match-head-commit <当前 head>
                merge_res = self.gh(
                    [
                        "pr",
                        "merge",
                        str(pr),
                        "--squash",
                        "--match-head-commit",
                        current_head,
                    ]
                )
                if merge_res.returncode != 0:
                    # #1018: a failed merge may still have merged (a 502, or "Merge
                    # already in progress"). Ask GitHub; wake only if it never merged.
                    error_line = first_error_line(merge_res.stderr or merge_res.stdout or "")
                    if not self.wait_for_merged_after_merge_error(pr, current_head):
                        self.wake("merge-failed", f"PR #{pr} {error_line}")
                    self.log(f"merge-error-but-merged: PR #{pr} {error_line}")

                self.record_stage_time("merged", sha=current_head)
                self.state["merged_sha"] = current_head
                self.state["post_merge_rerun"] = True
                self.save_state("post_merge_check")
                self.post_merge_check()
                return

    def ensure_pr(self) -> None:
        """Recover a missing PR from the branch before entering steps that require one."""
        if self.state.get("pr"):
            return

        res = self.gh(
            [
                "pr",
                "list",
                "--head",
                f"issue-{self.issue}",
                "--state",
                "open",
                "--json",
                "number,headRefOid",
            ]
        )
        prs: list[dict[str, Any]] = []
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout)
                if isinstance(data, list):
                    prs = data
            except Exception:
                prs = []

        if len(prs) == 1:
            pr_info = prs[0]
            pr_number = pr_info["number"]
            self.state["pr"] = pr_number
            if pr_info.get("headRefOid"):
                self.state["head"] = pr_info["headRefOid"]
            self.save_state()
            self.log(f"pr recovered: #{pr_number} from branch issue-{self.issue}")
            return

        self.wake(
            "no-pr",
            f"pr missing in state and branch issue-{self.issue} has {len(prs)} open PR",
        )

    def run(self) -> None:
        self.log(f"Starting relay for #{self.issue}")
        self.load_guard_env()
        step = self.state.get("step")

        def start_test_writer() -> None:
            self.step_test_writer()
            start_implementer()

        def start_implementer() -> None:
            self.step_implementer()
            self.step_merge(self.step_review())

        def start_review() -> None:
            reviewed_head = self.step_review()
            self.step_merge(reviewed_head)

        def start_merge() -> None:
            reviewed_head = self.state.get("reviewed_head")
            if not reviewed_head:
                reviewed_head = self.step_review()
            self.step_merge(reviewed_head)

        handlers: dict[str | None, Callable[[], None]] = {
            None: start_implementer,
            "waiting_test_writer": start_test_writer,
            "waiting_implementer": start_implementer,
            "waiting_fixer": start_implementer,
            "implementer_done": start_review,
            "waiting_review": start_review,
            "reviewed": start_merge,
            "merging": start_merge,
            "waiting_main_red": start_merge,
            "waiting_fix": start_merge,
            "waiting_merge_main": self.resume_waiting_merge_main,
            "post_merge_check": self.post_merge_check,
            "merged": self.report_already_merged,
            "woken": self.resume_woken,
        }

        if step == "woken":
            step = self.resume_woken()
        if (
            step == "waiting_implementer"
            and self.start == "queued-implement"
            and not self.state.get("workers", {}).get("implement", {}).get("pane")
        ):
            self.start_queued_implementer()
        if step in (
            "implementer_done",
            "waiting_review",
            "reviewed",
            "merging",
            "waiting_main_red",
            "waiting_fix",
            "waiting_merge_main",
        ):
            self.ensure_pr()
        handler = handlers.get(step)
        if handler is None:
            self.wake("error", f"state run: unknown step {step}")
        handler()


def main() -> None:
    parser = argparse.ArgumentParser(description="Lead relay runner.")
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--prefix", type=str, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--target", type=str, required=True)
    parser.add_argument("--worktree-root", type=Path, required=True)
    parser.add_argument(
        "--risk", type=str, choices=["low", "normal", "high"], required=True
    )
    parser.add_argument("--impl-agent", type=str, default="")
    parser.add_argument("--impl-account", type=str, default="")
    parser.add_argument("--impl-model", type=str, default="")
    parser.add_argument("--impl-effort", type=str, default="")
    parser.add_argument(
        "--pin",
        action="append",
        default=None,
        help="Pin one dispatched role to an agent, as ROLE=AGENT or ROLE=AGENT:LEVEL. Repeat to pin more than one role.",
    )
    parser.add_argument(
        "--pick",
        action="append",
        default=None,
        help="Pick one dispatched role's agent from its choices, as ROLE=AGENT or ROLE=AGENT:LEVEL. Repeat to pick more than one role.",
    )
    parser.add_argument(
        "--start",
        type=str,
        choices=["implement", "test-writer", "queued-implement"],
        default="implement",
    )
    parser.add_argument("--max-rounds", type=int, default=2)

    class RejectRolesTable(argparse.Action):
        def __call__(self, parser, namespace, values, option_string=None):
            parser.error(
                "--roles-table is removed; lead models only follow the "
                "machine-wide table (模型只认全机表)"
            )

    parser.add_argument(
        "--roles-table",
        action=RejectRolesTable,
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--coord-dir", type=Path, default=None)
    parser.add_argument("--workspace", type=str, default=None)
    parser.add_argument("--poll-interval", type=float, default=10.0)
    parser.add_argument("--done-head-retry-interval", type=float, default=None)
    parser.add_argument(
        "--done-head-retry-attempts",
        type=int,
        default=DONE_HEAD_RETRY_ATTEMPTS,
    )
    parser.add_argument("--dispatch-retry-interval", type=float, default=None)
    parser.add_argument("--dispatch-max-retries", type=int, default=DISPATCH_RETRY_ATTEMPTS)
    parser.add_argument("--main-red-poll-interval", type=float, default=None)
    parser.add_argument("--main-red-max-wait", type=float, default=14400.0)
    parser.add_argument(
        "--ci-incident-max-wait",
        type=float,
        default=CI_INCIDENT_MAX_WAIT,
        help=(
            "seconds a red commit held by a lit CI incident light waits for it to go "
            "out before waking checks-failed ci-incident (default 2700)"
        ),
    )
    parser.add_argument(
        "--missing-checks-wait",
        type=float,
        default=MISSING_CHECKS_WAIT,
        help=(
            "wake this many seconds after a passing rollup stopped showing a "
            "check seen earlier on the PR"
        ),
    )
    parser.add_argument("--main-ci-poll-interval", type=float, default=None)
    parser.add_argument("--main-ci-max-wait", type=float, default=3600.0)
    parser.add_argument("--fast-check-cmd", type=str, default=None)
    parser.add_argument(
        "--deploy-check-cmd",
        type=str,
        default=None,
        help="Deploy confirmation run after a green code check; it takes no lock and its failure never blocks other relays.",
    )
    parser.add_argument("--settle-retry-interval", type=float, default=None)
    parser.add_argument("--settle-quiet-deadline", type=float, default=None)
    parser.add_argument("--settle-total-deadline", type=float, default=None)
    parser.add_argument("--worker-error-window", type=float, default=None)
    parser.add_argument("--worker-wait-timeout", type=float, default=7200.0)
    parser.add_argument(
        "--worker-loop-timeout",
        "--worker-loop-window",
        dest="worker_loop_timeout",
        type=float,
        default=None,
    )
    parser.add_argument(
        "--worker-loop-esc-timeout",
        dest="worker_loop_esc_timeout",
        type=float,
        default=None,
    )
    parser.add_argument(
        "--worker-stall-timeout",
        "--worker-stalled-timeout",
        dest="worker_stall_timeout",
        type=float,
        default=None,
    )
    parser.add_argument(
        "--done-stall-timeout",
        dest="done_stall_timeout",
        type=float,
        default=None,
    )
    parser.add_argument("--watch-target-ci", action="store_true", default=False)
    parser.add_argument("--waiting-main-sha", type=str, default="")
    parser.add_argument("--blocked-recheck-seconds", type=float, default=None)
    parser.add_argument("--blocked-pane-changing-cap-seconds", type=float, default=None)
    parser.add_argument("--gemini-503-retry-intervals", type=str, default=None)
    parser.add_argument("--background-wait-cap", type=float, default=None)
    parser.add_argument("--api-error-retry-intervals", type=str, default=None)

    args = parser.parse_args()
    signal.signal(signal.SIGHUP, request_shutdown)
    signal.signal(signal.SIGTERM, request_shutdown)
    keep_awake(os.getpid())
    relay = None
    try:
        relay = Relay(args)
        if getattr(args, "watch_target_ci", False):
            relay.watch_target_ci(getattr(args, "waiting_main_sha", "") or "")
            return
        relay.state.setdefault("launch_args", list(sys.argv[1:]))
        relay.save_state()
        relay.run()
    except RelayShutdown:
        if relay:
            relay.log("stopped by terminating signal")
    except Exception as exc:
        err_msg = str(exc).strip().splitlines()[0] if str(exc).strip() else "unexpected failure"
        if relay and getattr(args, "watch_target_ci", False):
            relay.log(f"watch_target_ci error: {err_msg}")
            sys.exit(1)
        elif relay:
            relay.wake("error", f"internal main: {err_msg}")
        else:
            print(f"wake: error internal main: {err_msg}", flush=True)
            sys.exit(1)


if __name__ == "__main__":
    main()
