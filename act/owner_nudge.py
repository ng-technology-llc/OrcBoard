"""Owner nudge phone push via ntfy (#2203): items waiting >= 2h unseen are pushed, batched overnight, capped daily."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import subprocess
import threading
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import common.beats
import readonly
import store.state

LOG = logging.getLogger("server")

DAILY_LIMIT = 3
WAIT_SECONDS = 2 * 3600
NIGHT_START_HOUR = 22
NIGHT_END_HOUR = 8
DEFAULT_TZ = "America/Los_Angeles"
PUSH_CONFIG_PATH = "~/.config/orcboard/push.json"
NTFY_BASE_URL = "https://ntfy.sh/"
SEND_TIMEOUT = 10
COMMAND_TIMEOUT = 5
CHECK_INTERVAL_SECONDS = 60.0
KEEP_PUSHED = 500
THREAD_NAME = "owner-nudge"

_TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _pacific_tz():
    try:
        return ZoneInfo(DEFAULT_TZ)
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=-8))


def _parse_dt(val) -> datetime | None:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _pacific_now(now_dt: datetime) -> datetime:
    return now_dt.astimezone(_pacific_tz())


def is_night(now_dt: datetime) -> bool:
    """Return True during Pacific 22:00-08:00."""
    pt_dt = _pacific_now(now_dt)
    return pt_dt.hour >= NIGHT_START_HOUR or pt_dt.hour < NIGHT_END_HOUR


def pacific_day(now_dt: datetime) -> str:
    """Return YYYY-MM-DD in Pacific time."""
    return _pacific_now(now_dt).strftime("%Y-%m-%d")


def due_items(items, pushed: dict[str, str], now_dt: datetime) -> tuple[list[dict], list[dict]]:
    """Pure selection: return (all_wait_items, newly_due_unseen_unpushed_items)."""
    waits = [
        item
        for item in (items or ())
        if isinstance(item, dict) and item.get("section") == "wait" and not item.get("all")
    ]
    due = []
    for item in waits:
        key = item.get("key")
        if not isinstance(key, str) or not key or key in pushed:
            continue
        seen_at = item.get("seen_at")
        if isinstance(seen_at, str):
            seen_at = seen_at.strip()
        if seen_at:
            continue
        since_dt = _parse_dt(item.get("waiting_since"))
        if since_dt is None:
            continue
        if (now_dt - since_dt).total_seconds() >= WAIT_SECONDS:
            due.append(item)
    return waits, due


def build_message(waits: list[dict], now_dt: datetime) -> tuple[str, str]:
    """Build (title, body) counting all wait items across projects without leaking project or issue names."""
    n = len(waits)
    projects = {
        item.get("project")
        for item in waits
        if isinstance(item.get("project"), str) and item.get("project")
    }
    x = len(projects)
    title = f"等你定：{x} 个项目有 {n} 件"
    wait_secs = [
        max(0.0, (now_dt - dt).total_seconds())
        for item in waits
        if (dt := _parse_dt(item.get("waiting_since"))) is not None
    ]
    body = f"最早一件已等 {int(max(wait_secs) // 3600)} 小时" if wait_secs else ""
    return title, body


def _encode_header_value(value: str) -> str:
    """Encode non-ASCII header value as a single RFC 2047 UTF-8 Base64 word."""
    if value.isascii():
        return value
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"=?UTF-8?B?{encoded}?="


def _detect_instance_kind() -> str:
    """Determine live, copy, or readonly using the same rule as jobs/usage.py and readonly.py."""
    if readonly.ENABLED:
        return "readonly"
    state_val = store.state.STATE_PATH
    if not state_val:
        return "copy"
    live_dir = Path("~/.local/state/orcboard").expanduser().resolve()
    try:
        state_path = Path(state_val).expanduser().resolve()
        state_path.relative_to(live_dir)
        return "live"
    except ValueError:
        return "copy"


def _read_topic_command() -> Path | None:
    """Read ntfy_topic_command from ~/.config/orcboard/push.json, or None when unconfigured."""
    cfg_path = Path(PUSH_CONFIG_PATH).expanduser()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    cmd = raw.get("ntfy_topic_command")
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    cmd_path = Path(cmd.strip()).expanduser()
    if not cmd_path.is_absolute():
        LOG.info("owner-nudge: 取值命令不是绝对路径，跳过推送")
        return None
    return cmd_path


def _fetch_topic() -> str | None:
    """Run ntfy_topic_command without shell/args, validate [A-Za-z0-9_-]{1,64}, and never log its value."""
    cmd_path = _read_topic_command()
    if cmd_path is None:
        return None
    try:
        res = subprocess.run(
            [str(cmd_path)],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=COMMAND_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        LOG.info("owner-nudge: 频道名命令运行失败（%s），跳过推送", type(exc).__name__)
        return None
    if res.returncode != 0:
        LOG.info("owner-nudge: 频道名命令退出码 %s，跳过推送", res.returncode)
        return None
    topic = (res.stdout or b"").decode("utf-8", "replace").strip()
    if not topic:
        LOG.info("owner-nudge: 频道名命令输出为空，跳过推送")
        return None
    if not _TOPIC_RE.fullmatch(topic):
        LOG.warning("owner-nudge: 频道名格式不对，跳过推送")
        return None
    return topic


def _post_ntfy(topic: str, title: str, body: str, *, priority: str = "low") -> bool:
    """POST to https://ntfy.sh/<topic> using stdlib urllib only; never log URL, topic, or exception text."""
    url = f"{NTFY_BASE_URL}{topic}"
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        method="POST",
        headers={
            "Title": _encode_header_value(title),
            "Priority": str(priority or "low"),
            "Content-Type": "text/plain; charset=utf-8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=SEND_TIMEOUT) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            if not (200 <= int(status) < 300):
                LOG.warning("owner-nudge: 推送返回异常状态码 %s", status)
                return False
            return True
    except urllib.error.HTTPError as exc:
        LOG.warning("owner-nudge: 推送失败（HTTPError status=%s）", exc.code)
        return False
    except Exception as exc:
        LOG.warning("owner-nudge: 推送失败（%s）", type(exc).__name__)
        return False


def send_urgent_ntfy(
    title: str,
    body: str,
    *,
    priority: str = "high",
    detect_kind=None,
    fetch_topic=None,
    post_ntfy=None,
) -> bool:
    """Send an urgent phone notification via ntfy immediately (live instances only)."""
    kind = (detect_kind or _detect_instance_kind)()
    if kind != "live":
        LOG.info("owner-nudge: 不是线上实例（%s），跳过紧急推送", kind)
        return False
    topic = (fetch_topic or _fetch_topic)()
    if not topic:
        return False
    poster = post_ntfy or _post_ntfy
    try:
        return bool(poster(topic, str(title or ""), str(body or ""), priority=priority))
    except TypeError:
        return bool(poster(topic, str(title or ""), str(body or "")))


class OwnerNudge:
    """Stateful owner nudge tracker persisted via store/state.py."""

    def __init__(self, data=None):
        self._lock = threading.Lock()
        self._pushed: dict[str, str] = {}
        self._day: str | None = None
        self._sent: int = 0
        self._logged_non_live = False
        self._restore(data)

    def _restore(self, data) -> None:
        if not isinstance(data, dict):
            return
        raw_pushed = data.get("pushed")
        if isinstance(raw_pushed, dict):
            cleaned = {
                k: v
                for k, v in raw_pushed.items()
                if isinstance(k, str) and k and isinstance(v, str)
            }
            if len(cleaned) > KEEP_PUSHED:
                keys = list(cleaned.keys())[-KEEP_PUSHED:]
                cleaned = {k: cleaned[k] for k in keys}
            self._pushed = cleaned
        raw_day = data.get("day")
        if isinstance(raw_day, str) and raw_day:
            self._day = raw_day
        raw_sent = data.get("sent")
        if isinstance(raw_sent, int) and not isinstance(raw_sent, bool) and raw_sent >= 0:
            self._sent = raw_sent

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "pushed": dict(self._pushed),
                "day": self._day,
                "sent": self._sent,
            }

    def has_records(self) -> bool:
        with self._lock:
            return bool(self._pushed) or self._day is not None or self._sent > 0

    def tick(self, items, now=None) -> bool:
        """Evaluate wait items at `now` and send at most one ntfy push synchronously if due."""
        kind = _detect_instance_kind()
        if kind != "live":
            if not self._logged_non_live:
                LOG.info("owner-nudge: 非线上实例（%s），不推送", kind)
                self._logged_non_live = True
            return False

        now_dt = _parse_dt(now) if now is not None else datetime.now(timezone.utc)
        if now_dt is None:
            now_dt = datetime.now(timezone.utc)
        day = pacific_day(now_dt)

        with self._lock:
            if self._day is not None and self._day != day:
                self._day = day
                self._sent = 0
            pushed_snapshot = dict(self._pushed)
            sent_today = self._sent if self._day == day else 0

        waits, due = due_items(items, pushed_snapshot, now_dt)
        if not due:
            return False

        if is_night(now_dt):
            LOG.info("owner-nudge: 夜间时段暂缓推送（待推 %d 项）", len(due))
            return False

        if sent_today >= DAILY_LIMIT:
            LOG.info("owner-nudge: 今日推送已达上限 %d 条，跳过推送（待推 %d 项）", DAILY_LIMIT, len(due))
            return False

        topic = _fetch_topic()
        if not topic:
            return False

        title, body = build_message(waits, now_dt)
        ok = _post_ntfy(topic, title, body)
        del topic
        if not ok:
            return False

        now_iso = now_dt.isoformat(timespec="seconds")
        with self._lock:
            if self._day != day:
                self._day = day
                self._sent = 0
            self._sent += 1
            for item in due:
                self._pushed[item["key"]] = now_iso
            if len(self._pushed) > KEEP_PUSHED:
                drop = len(self._pushed) - KEEP_PUSHED
                for old_key in list(self._pushed.keys())[:drop]:
                    del self._pushed[old_key]
        return True


class OwnerNudgeRunner(threading.Thread):
    """Daemon thread polling catch-up items and persisting nudge state under caller's lock."""

    def __init__(
        self,
        get_catchup,
        initial_data=None,
        save_state=None,
        interval: float = CHECK_INTERVAL_SECONDS,
        clock=None,
    ):
        super().__init__(daemon=True, name=THREAD_NAME)
        self.nudge = OwnerNudge(data=initial_data)
        self._get_catchup = get_catchup
        self._save_state = save_state
        self._interval = float(interval)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run_once(self) -> None:
        common.beats.begin(THREAD_NAME, step="catchup")
        try:
            if _detect_instance_kind() != "live":
                self.nudge.tick([], self._clock())
                return
            payload = self._get_catchup()
            items = payload.get("items") if isinstance(payload, dict) else []
            common.beats.step(THREAD_NAME, "send")
            before = self.nudge.to_dict()
            self.nudge.tick(items or [], self._clock())
            after = self.nudge.to_dict()
            if after != before and self.nudge.has_records() and self._save_state is not None:
                common.beats.step(THREAD_NAME, "save")
                self._save_state(after)
        except Exception as exc:
            LOG.warning("owner-nudge 轮次出错（%s）", type(exc).__name__)
        finally:
            common.beats.end(THREAD_NAME)

    def run(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(timeout=self._interval)
