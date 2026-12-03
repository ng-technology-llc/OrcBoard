"""Time and timestamp formatting utilities."""

from datetime import datetime, timezone


def _iso_at(now):
    return datetime.fromtimestamp(float(now or 0), timezone.utc).isoformat()


def _in_local_tz(value, local_tz):
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    else:
        dt = datetime.fromtimestamp(value, tz=timezone.utc)
    return dt.astimezone(local_tz) if local_tz is not None else dt.astimezone()


def clock_text(epoch, now=None, local_tz=None):
    """Format `epoch` in `local_tz` relative to `now`: HH:MM today, M月D日 HH:MM same year, YYYY年M月D日 HH:MM else."""
    moment = _in_local_tz(epoch, local_tz)
    ref = _in_local_tz(utc_now() if now is None else now, local_tz)
    hhmm = f"{moment.hour:02d}:{moment.minute:02d}"
    if moment.date() == ref.date():
        return hhmm
    if moment.year == ref.year:
        return f"{moment.month}月{moment.day}日 {hhmm}"
    return f"{moment.year}年{moment.month}月{moment.day}日 {hhmm}"


def _age(iso, now):
    try:
        return max(0.0, now - datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except (AttributeError, ValueError):
        return None


def _parse_ts(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError, AttributeError):
            return None
    return None


def _utc_z(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now():
    """The current UTC time, replaceable by tests that need a fixed clock."""
    return datetime.now(timezone.utc)

