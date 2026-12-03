"""已放行设备的网页推送订阅持久化存储（#2552）。"""

from __future__ import annotations

import base64
import binascii
import builtins
import json
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import store.state

SUBS_FILENAME = "push-subscriptions.json"
MAX_DEVICES = 10
ALLOWED_HOST_SUFFIXES = (
    "push.apple.com",
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "notify.windows.com",
)
_RECORD_KEYS = frozenset({"device", "endpoint", "p256dh", "auth", "created_at"})
_LOCK = threading.Lock()


def _subs_path() -> Path:
    return Path(store.state.STATE_PATH).expanduser().parent / SUBS_FILENAME


def _decode_b64url(value: str, expected_len: int) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    if not builtins.all(ch.isascii() and (ch.isalnum() or ch in "-_=") for ch in value):
        return None
    stripped = value.rstrip("=")
    if not stripped or "=" in stripped or len(value) - len(stripped) > 2:
        return None
    if len(value) != len(stripped) and len(value) % 4 != 0:
        return None
    padded = stripped + "=" * (-len(stripped) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError):
        return None
    if len(raw) != expected_len:
        return None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != stripped:
        return None
    return raw


def _validate_endpoint(endpoint: object) -> str:
    if not isinstance(endpoint, str) or not endpoint or any(ch.isspace() for ch in endpoint):
        raise ValueError("推送地址必须是有效的 HTTPS 地址")
    if not endpoint.startswith("https://"):
        raise ValueError("推送地址必须以 https:// 开头")
    try:
        parsed = urlsplit(endpoint)
    except ValueError:
        raise ValueError("推送地址格式不正确") from None
    if parsed.scheme != "https" or not parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("推送地址格式不正确")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("推送地址缺少主机名")
    if not any(host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_HOST_SUFFIXES):
        raise ValueError("不支持的推送服务主机")
    return endpoint


def _validate_subscription(subscription: object, device: object) -> tuple[str, str, str, str]:
    if not isinstance(device, str) or not device.strip():
        raise ValueError("设备名称无效")
    if not isinstance(subscription, dict):
        raise ValueError("订阅信息必须是对象")
    endpoint = _validate_endpoint(subscription.get("endpoint"))
    keys = subscription.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("订阅缺少密钥对象")
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    p256dh_bytes = _decode_b64url(p256dh, 65) if isinstance(p256dh, str) else None
    if p256dh_bytes is None or p256dh_bytes[0] != 0x04:
        raise ValueError("推送公钥格式或长度不正确")
    auth_bytes = _decode_b64url(auth, 16) if isinstance(auth, str) else None
    if auth_bytes is None:
        raise ValueError("推送认证密钥格式或长度不正确")
    return device, endpoint, p256dh, auth


def _read_records(path: Path) -> list[dict]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    records = []
    for item in raw:
        if isinstance(item, dict) and set(item.keys()) == _RECORD_KEYS:
            records.append(dict(item))
    return records


def _write_records(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(records, ensure_ascii=False, indent=2) + "\n"
    tmp_path = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(content)
            fh.flush()
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def add(subscription: dict, device: str, now: float | None = None) -> None:
    """校验并保存一条设备的推送订阅；同设备、同地址只保留最新一份，最多 10 台设备。"""
    device_name, endpoint, p256dh, auth = _validate_subscription(subscription, device)
    ts = float(time.time() if now is None else now)
    record = {
        "device": device_name,
        "endpoint": endpoint,
        "p256dh": p256dh,
        "auth": auth,
        "created_at": ts,
    }
    with _LOCK:
        path = _subs_path()
        records = [
            item for item in _read_records(path)
            if item.get("device") != device_name and item.get("endpoint") != endpoint
        ]
        records.append(record)
        records.sort(key=lambda item: float(item.get("created_at") or 0.0))
        if len(records) > MAX_DEVICES:
            records = records[-MAX_DEVICES:]
        _write_records(path, records)


def remove(endpoint: str) -> None:
    """删除指定 endpoint 的推送订阅；不存在时不报错。"""
    if not isinstance(endpoint, str) or not endpoint:
        return
    with _LOCK:
        path = _subs_path()
        if not path.exists():
            return
        records = _read_records(path)
        filtered = [item for item in records if item.get("endpoint") != endpoint]
        if len(filtered) == len(records):
            return
        _write_records(path, filtered)


def all() -> list[dict]:
    """返回当前全部已保存订阅记录的副本列表。"""
    with _LOCK:
        path = _subs_path()
        return [dict(item) for item in _read_records(path)]


_exported = (SUBS_FILENAME, MAX_DEVICES, ALLOWED_HOST_SUFFIXES, add, remove, all)
