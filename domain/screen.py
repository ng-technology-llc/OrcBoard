"""Screen text parsing and recognition of harness status."""

import math
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import common.timefmt
import screen_dialog


_EFFORTS = "minimal|low|medium|high|xhigh|max"
# Claude Code status line: "Opus 5.5 · effort high │ repo │ branch"
_CLAUDE_MODEL = re.compile(r"^\s*(?P<model>[^│·\n]+?) · effort (?P<effort>\w+)", re.M)
# Without an effort set: "Opus 5.5 │ repo │ branch", a versioned model name, then the "ctx …" line right below (#2655).
_CLAUDE_MODEL_BARE = re.compile(r"^[ \t]*(?P<model>[A-Za-z][^│·\n]*?\d[\d.]*) │[^\n]*\n[ \t]*ctx\b", re.M)
# Codex footer: "DeepSeek V4.1 Flash high · ~/project/..."
_CODEX_MODEL = re.compile(rf"^\s*(?P<model>[^·\n]+?) (?P<effort>{_EFFORTS}) · [~/]", re.M)
# Cursor footer: "Grok 4.7 256K High Fast · 43.5%"
_CURSOR_MODEL = re.compile(r"^\s*(?P<model>[A-Z][^·\n]*?)\s+·\s+[\d.]+%", re.M)
_VERSIONED = re.compile(r"^(.*?\d[\d.]*)\b")

# Context use from the same status lines: Claude "ctx ████░░  42%", Cursor "· 43.5%", Codex "37% context left".
_CTX_USED = {"claude": re.compile(r"\bctx\s+\S*\s*(\d+)%"), "cursor": re.compile(r"·\s+([\d.]+)%")}
_CTX_LEFT = re.compile(r"(\d+)%\s+context left")
_CTX_USAGE = re.compile(r"(?<![A-Za-z0-9./])(\d+(?:\.\d+)?[kKmM]?/\d+(?:\.\d+)?[kKmM]?)(?![A-Za-z0-9./])")
_CTX_STATUS_LINE = re.compile(r"(?:\bctx\b|\bcontext\b|\btokens\b)", re.I)
_TOKEN_COUNT = re.compile(r"^\s*(\d[\d,]*(?:\.\d+)?)\s*([kKmM]?)\s*$")
CONTEXT_WARN = 85
HANDOVER_CONTEXT_TOKENS = 320_000
HANDOVER_IDLE_SECONDS = 30 * 60

# A usage limit, as the harness's own line: it opens with the message, after at most a box edge and one marker:
# Claude "  ⎿  You've hit your weekly limit · resets …", Codex "■ You've hit your usage limit. …".
# A quote does not: a diff or file view puts a line number or +/- first, a reply puts words or a backtick first (#647).
_QUOTA_LIMIT = re.compile(
    r"^\s*(?:[│┃]\s*)?(?:[⎿●⏺■⚠✗✘]\s*)?(?:claude (?:ai )?)?"
    r"(?:usage limit reached\b|you(?:'|’)ve hit your (?P<limit>5-hour|session|usage|weekly) limit\b)",
    re.I,
)
_LIMIT_WINDOWS = {
    "5-hour": "five_hour",
    "session": "five_hour",
    "weekly": "seven_day",
}
# Something the agent wrote after the limit line: a Claude message or tool call (⏺ ●), a Codex one (•), each at the
# left edge. A right-aligned hint such as "● high · /effort" is not one.
_AGENT_OUTPUT = re.compile(r"^ {0,2}[⏺●•]\s")
# Claude's turn-end line, in the machine's local time: "✻ Cooked for 23s · done 5:51 AM".
_TURN_DONE = re.compile(r"·\s*done\s+(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*(?P<ampm>am|pm)?\s*$", re.I)
_QUOTA_BAR = re.compile(r"(?m)^\s*(?:5h|7d)\b[^\n]*?\b100(?:\.0+)?%", re.I)
# "resets 5:50pm", "resets 3pm", "resets Sat 00:00", "resets Nov 7 at 12am", "resets Dec 2, 8am", and
# "continue automatically at Dec 2, 8am".
_QUOTA_RESET = re.compile(
    r"\b(?P<kind>resets?|try again|continu(?:e|ing) automatically)(?:\s+at)?\s+"
    r"(?:(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+(?P<day>\d{1,2})(?:\s+at\s+|,\s*))?"
    r"(?:(?P<weekday>mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|"
    r"fri(?:day)?|sat(?:urday)?|sun(?:day)?)\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?",
    re.I,
)
_QUOTA_TZ = re.compile(r"\(([A-Za-z]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)\)")
_LIMIT_DIALOG_BORDER = re.compile(r"^\s*▔{8,}")
_LIMIT_DIALOG_QUESTION = "What do you want to do?"
_LIMIT_DIALOG_FOOTER = "Enter to confirm · Esc to cancel"
_LIMIT_DIALOG_OPTION2_PREFIX = "Wait here, then continue automatically at"
_LIMIT_DIALOG_STATIC_OPTIONS = {
    1: "Stop and wait for limit to reset",
    3: "Switch to usage credits",
    4: "Upgrade your plan",
}
_WEEKDAYS = {
    "mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3, "fri": 4, "friday": 4, "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

_RATE_LIMIT = re.compile(r"\b429\b[^\n]{0,60}?(?:too many|rate|limit|retry|error)|too many requests"
                         r"|rate[ _-]?limit(?:ed)?\b|resource_exhausted", re.I)
_BACKGROUND_WAIT = re.compile(r"Waiting for background terminal\s*\((?:(\d+)h\s*)?(\d+)m", re.I)
# Three tag fragments in a row, like </dev/null></dev/null></de, or a status line that is only a tag, like • </tool (3m).
_TAG_RUN = re.compile(r"(?:</?[A-Za-z_][\w./-]*>?\s*){3,}|^[^\w<]*</?[A-Za-z_][\w./-]*>?\s*(?:\(|$)")
_SAME_TEXT = re.compile(r"(.{4,40}?)\1{2,}")
_SHELL_PROMPT = re.compile(r"^(?:\S+@\S+(?:\s\S+)*\s?|[~/]\S*\s?)?[%$#]$")


def parse_context(kind, screen):
    """Percent of the context window in use, or None."""
    m = _CTX_USED.get(kind) and _CTX_USED[kind].search(screen)
    if m:
        return float(m[1])
    m = _CTX_LEFT.search(screen)
    return 100 - float(m[1]) if m else None


def parse_context_used(kind, screen):
    """Human-readable token usage from the context status line, or None."""
    used = _CTX_USED.get(kind)
    for line in (screen or "").splitlines():
        if not ((used and used.search(line)) or _CTX_LEFT.search(line)):
            continue
        m = _CTX_USAGE.search(line)
        if m:
            return m[1]
    return None


def parse_token_count(value):
    """Parse a token count like 331000, '331k', or '1.2M' into an int, or None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(value)) if math.isfinite(value) and value >= 0 else None
    if not isinstance(value, str):
        return None
    m = _TOKEN_COUNT.match(value)
    if not m:
        return None
    try:
        base = float(m[1].replace(",", ""))
    except ValueError:
        return None
    if not math.isfinite(base) or base < 0:
        return None
    suffix = m[2].lower()
    scale = 1_000_000 if suffix == "m" else 1_000 if suffix == "k" else 1
    return int(round(base * scale))


def parse_context_used_tokens(context_used):
    """Extract used token count from a status ratio like '331k/1M', or None."""
    if context_used is None or isinstance(context_used, bool):
        return None
    if isinstance(context_used, (int, float)):
        return parse_token_count(context_used)
    if not isinstance(context_used, str):
        return None
    head = context_used.split("/", 1)[0].strip()
    return parse_token_count(head)


def parse_context_tokens(kind, screen):
    """Extract numeric context tokens from the rendered terminal screen, or None."""
    used = parse_context_used(kind, screen)
    if used is not None:
        return parse_context_used_tokens(used)
    for line in (screen or "").splitlines():
        if not _CTX_STATUS_LINE.search(line):
            continue
        m = _CTX_USAGE.search(line)
        if m:
            return parse_context_used_tokens(m[1])
    return None


def effective_context_tokens(context_used=None, *, transcript_tokens=None):
    """Best known current context token count, preferring live screen over transcript fallback."""
    screen_tokens = parse_context_used_tokens(context_used)
    if screen_tokens is not None:
        return screen_tokens
    return parse_token_count(transcript_tokens)


def is_context_over_limit(context_used=None, *, transcript_tokens=None, threshold=HANDOVER_CONTEXT_TOKENS):
    """Whether known context usage meets or exceeds the handover threshold (default 320,000)."""
    tokens = effective_context_tokens(context_used, transcript_tokens=transcript_tokens)
    return tokens is not None and tokens >= threshold


def _quota_reset_at(match, tz_name, now, local_tz=None):
    """Resolve a reset clock in its stated timezone and return an epoch timestamp.
    A clock that names no timezone is read in local_tz (the machine's by default)."""
    fallback = local_tz or datetime.fromtimestamp(now).astimezone().tzinfo
    try:
        tz = ZoneInfo(tz_name) if tz_name else fallback
    except (KeyError, TypeError, ValueError):
        tz = fallback
    if tz is None:
        return None

    hour = int(match["hour"])
    minute = int(match["minute"] or 0)
    ampm = (match["ampm"] or "").lower()
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return None

    current = datetime.fromtimestamp(now, tz=tz)
    reset_time = time(hour, minute)
    month = _MONTHS.get((match["month"] or "")[:3].lower())
    if month:
        # A dated reset ("Nov 7 at 12am") is the nearest such date to now, in whichever year that falls.
        dates = []
        for year in (current.year - 1, current.year, current.year + 1):
            try:
                dates.append(date(year, month, int(match["day"])))
            except ValueError:
                continue
        if not dates:
            return None
        day = min(dates, key=lambda d: abs((d - current.date()).days))
        return int(datetime.combine(day, reset_time, tzinfo=tz).timestamp())
    weekday = _WEEKDAYS.get((match["weekday"] or "").lower())
    if weekday is None:
        candidate = datetime.combine(current.date(), reset_time, tzinfo=tz)
        if candidate.timestamp() <= now:
            candidate += timedelta(days=1)
    else:
        days = (weekday - current.weekday()) % 7
        candidate = datetime.combine(current.date() + timedelta(days=days), reset_time, tzinfo=tz)
        if candidate.timestamp() <= now:
            candidate += timedelta(days=7)
    return int(candidate.timestamp())


def _last_limit_line(lines):
    """Index of the last real limit line on the screen, else None. Quoted copies do not count: in a code fence, or not
    at the start of their line. Fences count only when they pair up on the screen; an odd number means the top one
    scrolled off."""
    fences = [i for i, line in enumerate(lines) if line.strip().startswith("```")]
    fenced = set()
    if len(fences) % 2 == 0:
        for start, end in zip(fences[::2], fences[1::2]):
            fenced.update(range(start, end + 1))
    found = None
    for i, line in enumerate(lines):
        if i not in fenced and _QUOTA_LIMIT.match(line):
            found = i
    return found


def _current_limit(lines):
    """(index of the limit line, its text with wrapped continuation) when a usage limit is still the last thing the
    agent wrote, else None (#647)."""
    found = _last_limit_line(lines)
    if found is None or any(_AGENT_OUTPUT.match(line) for line in lines[found + 1:]):
        return None
    message = [lines[found]]
    for line in lines[found + 1:found + 3]:  # a long message wraps onto indented lines below it
        if not line.strip() or not line[:1].isspace():
            break
        message.append(line)
    return found, " ".join(part.strip() for part in message)


def _turn_end(lines, now, local_tz=None):
    """The epoch of the first Claude turn-end clock in lines, taken as its latest occurrence not after now."""
    tz = local_tz or datetime.fromtimestamp(now).astimezone().tzinfo
    for line in lines:
        m = _TURN_DONE.search(line)
        if not m:
            continue
        hour, minute = int(m["hour"]), int(m["minute"])
        if m["ampm"]:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if m["ampm"].lower() == "pm" else 0)
        if hour > 23 or minute > 59:
            return None
        current = datetime.fromtimestamp(now, tz=tz)
        moment = datetime.combine(current.date(), time(hour, minute), tzinfo=tz)
        if moment.timestamp() > now:
            moment -= timedelta(days=1)
        return moment.timestamp()
    return None


def _parse_reset_at(source, base, local_tz=None):
    """Extract the reset epoch timestamp from a limit message or dialog option, or None."""
    tz_match = _QUOTA_TZ.search(source)
    matches = list(_QUOTA_RESET.finditer(source))
    if not matches:
        return None
    match = max(matches, key=lambda m: m["kind"].lower().startswith("reset"))
    return _quota_reset_at(match, tz_match[1] if tz_match else None, base, local_tz)


def parse_usage_limit(kind, screen, now, local_tz=None, bar=True):
    """Recognize an exhausted harness from the existing detection screen and read its reset time.

    Exhausted means the harness's limit message is still the last thing the agent wrote (#647), or, for Claude, a 5h
    or 7d bar on the status line reads 100%. The reset time is read only from that message or that bar line, and is
    None once it has passed: a bare clock counts from the turn-end line under the message when there is one.
    local_tz is the zone of that turn-end clock and of a reset clock that names no zone (the machine's by default).
    A limit message the agent went on from (#1835) says the agent is not stopped, whatever the status line still reads:
    every pane of one login shows the same 100% bar after the account is switched, so the bar counts only on a screen
    that has no limit message at all. bar=False leaves the bar out (a pane that is working has no business on it)."""
    if kind not in ("claude", "codex"):
        return None
    lines = (screen or "").splitlines()
    current = _current_limit(lines)
    base = now
    if current is not None:
        found, source = current
        base = _turn_end(lines[found + 1:], now, local_tz) or now
    else:
        went_on = _last_limit_line(lines) is not None
        source = next((line for line in lines if _QUOTA_BAR.match(line)), None) if kind == "claude" and bar and not went_on else None
        if source is None:
            return None

    reset_at = _parse_reset_at(source, base, local_tz)
    return {"reset_at": reset_at if reset_at is not None and reset_at > now else None}


def usage_limit_reset(text, now):
    """Reset time (epoch seconds) that a usage-limit message names, read in the timezone it names.
    None when the message is not a limit, or gives no reset time or no timezone."""
    if not _QUOTA_TZ.search(text or ""):
        return None
    return (parse_usage_limit("claude", text, now) or {}).get("reset_at")


def usage_limit_window(text):
    """Usage window name ('five_hour' or 'seven_day') for a limit message, else None."""
    current = _current_limit((text or "").splitlines())
    if current is None:
        return None
    match = _QUOTA_LIMIT.match(current[1])
    return _LIMIT_WINDOWS.get((match.group("limit") or "").lower()) if match else None


def _skip_blank_lines_up(lines, idx):
    while idx >= 0 and not lines[idx].strip():
        idx -= 1
    return idx


def _match_limit_dialog_options(opt_lines):
    """Verify the 4 numbered option lines in order and return option 2's label, or None."""
    option2 = None
    for expected_num, line in enumerate(opt_lines, 1):
        match = screen_dialog.OPTION.match(line)
        if not match or match.group("number") != str(expected_num):
            return None
        label = match.group("label")
        if expected_num == 2:
            prefix = _LIMIT_DIALOG_OPTION2_PREFIX
            if label != prefix and not (label.startswith(prefix) and label[len(prefix)].isspace()):
                return None
            option2 = label
        elif label != _LIMIT_DIALOG_STATIC_OPTIONS[expected_num]:
            return None
    return option2


def parse_limit_dialog(screen, now, local_tz=None):
    """Recognize Claude Code's 4-option usage-limit dialog anchored at the bottom of `screen`.

    Returns {"reset_at": epoch_or_None} when the bottom block matches the dialog line by line
    (only blank lines may separate the border, question, 4-option block, and footer), else None.
    """
    if not isinstance(screen, str) or not screen:
        return None
    lines = screen.splitlines()
    idx = _skip_blank_lines_up(lines, len(lines) - 1)
    if idx < 0 or lines[idx].strip() != _LIMIT_DIALOG_FOOTER:
        return None

    idx = _skip_blank_lines_up(lines, idx - 1)
    if idx < 3:
        return None
    option2 = _match_limit_dialog_options(lines[idx - 3 : idx + 1])
    if option2 is None:
        return None

    idx = _skip_blank_lines_up(lines, idx - 4)
    if idx < 0 or lines[idx].strip() != _LIMIT_DIALOG_QUESTION:
        return None

    idx = _skip_blank_lines_up(lines, idx - 1)
    if idx < 0 or not _LIMIT_DIALOG_BORDER.match(lines[idx]):
        return None

    return {"reset_at": _parse_reset_at(option2, now, local_tz)}


def quota_label(quota, local_tz=None, now=None):
    """The stalled status shown for an exhausted agent. `auto` is the lead auto-wake state, if any."""
    quota = quota or {}
    auto = quota.get("auto") or {}
    if auto.get("state") == "failed":
        return "自动唤醒未发出"
    if auto.get("state") == "sent" and isinstance(auto.get("at"), (int, float)):
        return f"{common.timefmt.clock_text(auto['at'], now=now, local_tz=local_tz)} 已自动唤醒"
    reset_at = quota.get("reset_at")
    if isinstance(reset_at, (int, float)):
        clock = common.timefmt.clock_text(reset_at, now=now, local_tz=local_tz)
        if auto.get("state") == "waiting":
            return f"额度用完 · {clock} 恢复后自动唤醒"
        return f"额度用完 · {clock} 恢复"
    if auto.get("state") == "waiting":
        return "额度用完 · 恢复后自动唤醒"
    return "额度用完"


def _repeats(line):
    m = _SAME_TEXT.search(line)
    return bool(m and re.search(r"[A-Za-z\u4e00-\u9fff]", m[1]))


def parse_stall_screen(kind, screen, now):
    """Why the bottom of a pane says an agent is not moving: {"kind": quota | background | repeat | rate_limit | shell}.
    Only read for agents whose transcript already shows no tool call for a while."""
    text = screen or ""
    quota = parse_usage_limit(kind, text, now, bar=False)
    if quota:
        return {"kind": "quota", "quota": quota}
    m = _BACKGROUND_WAIT.search(text)
    if m:
        return {"kind": "background", "seconds": (int(m[1] or 0) * 60 + int(m[2])) * 60}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    tail = lines[-12:]
    if any(_TAG_RUN.search(line) or _repeats(line) for line in tail):
        return {"kind": "repeat"}
    if _RATE_LIMIT.search("\n".join(tail)):
        return {"kind": "rate_limit"}
    if lines and _SHELL_PROMPT.match(lines[-1]):
        return {"kind": "shell"}
    return None


def parse_model(kind, screen):
    """Read the model and effort from the bottom of a pane, or (None, None)."""
    if kind == "claude":
        m = _CLAUDE_MODEL.search(screen)
        if m:
            return m["model"].strip(), m["effort"].lower()
        bare = list(_CLAUDE_MODEL_BARE.finditer(screen))
        if bare:
            return bare[-1]["model"], None
    elif kind == "codex":
        m = _CODEX_MODEL.search(screen)
        if m:
            return m["model"].strip(), m["effort"].lower()
    elif kind == "cursor":
        m = _CURSOR_MODEL.search(screen)
        if m:
            raw = m["model"].strip()
            short = _VERSIONED.match(raw)
            effort = re.search(rf"\b({_EFFORTS})\b", raw, re.I)
            return (short[1] if short else raw), (effort[1].lower() if effort else None)
    return None, None


def parse_model_arg(args):
    """Parse --model x or --model=x from argv (list of str, or command string). Return None if not found."""
    if not args:
        return None
    if isinstance(args, str):
        import shlex
        try:
            tokens = shlex.split(args)
        except ValueError:
            tokens = args.split()
    elif isinstance(args, (list, tuple)):
        tokens = list(args)
    else:
        return None

    for i, tok in enumerate(tokens):
        if tok == "--model":
            if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                return tokens[i + 1]
            return None
        if tok.startswith("--model="):
            val = tok.split("=", 1)[1]
            return val if val else None
    return None
