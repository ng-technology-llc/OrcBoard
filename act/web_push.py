"""Web Push sender using the local VAPID key file and a Node crypto helper (#2551)."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import threading

import readonly
import store.state

LOG = logging.getLogger("server")

KEY_FILE_ENV = "ORCBOARD_WEB_PUSH_KEY_FILE"
KEY_FILE = "~/.config/orcboard/web-push.json"
DEFAULT_TTL = 43200
SEND_TIMEOUT_SECONDS = 15

_SEND_MJS = Path(__file__).resolve().with_name("web_push_send.mjs")
_REQUIRED_KEYS = frozenset({"subject", "public_key", "private_key"})

_KEY_LOG_LOCK = threading.Lock()
_last_key_state: str | None = None


def _key_file_path() -> Path:
    raw = (os.environ.get(KEY_FILE_ENV) or "").strip()
    return Path(raw or KEY_FILE).expanduser()


def _record_key_state(state_code: str, message: str, *, level: int = logging.INFO) -> None:
    global _last_key_state
    with _KEY_LOG_LOCK:
        if _last_key_state == state_code:
            return
        _last_key_state = state_code
        LOG.log(level, message)


def _decode_b64url_unpadded(value: str, expected_len: int) -> bytes | None:
    if not value or "=" in value:
        return None
    if not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in value):
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError):
        return None
    if len(raw) != expected_len:
        return None
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
        return None
    return raw


def _detect_instance_kind() -> str:
    """Determine live, copy, or readonly using the same rule as act/owner_nudge.py and jobs/usage.py."""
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


def is_live_instance() -> bool:
    """Return True when this backend runs against the live state directory and is not read-only."""
    return _detect_instance_kind() == "live"


def load_key() -> dict | None:
    """Load and validate the local VAPID key file without exposing its private key."""
    path = _key_file_path()
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        _record_key_state("missing", "web-push: 推送密钥文件不存在", level=logging.WARNING)
        return None
    except (OSError, ValueError):
        _record_key_state("unreadable", "web-push: 无法读取推送密钥文件", level=logging.WARNING)
        return None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            _record_key_state("not_regular", "web-push: 推送密钥路径不是普通文件", level=logging.WARNING)
            return None
        if st.st_uid != os.geteuid():
            _record_key_state("bad_owner", "web-push: 推送密钥文件属主不是当前用户", level=logging.WARNING)
            return None
        if st.st_mode & 0o077 != 0:
            _record_key_state("bad_mode", "web-push: 推送密钥文件权限过宽，须为 0600", level=logging.WARNING)
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw_text = fh.read()
    except (OSError, UnicodeDecodeError):
        _record_key_state("unreadable", "web-push: 无法读取推送密钥文件", level=logging.WARNING)
        return None
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        data = json.loads(raw_text)
    except ValueError:
        _record_key_state("bad_json", "web-push: 推送密钥文件 JSON 格式不正确", level=logging.WARNING)
        return None

    if not isinstance(data, dict):
        _record_key_state("not_object", "web-push: 推送密钥文件不是 JSON 对象", level=logging.WARNING)
        return None
    if set(data.keys()) != _REQUIRED_KEYS:
        _record_key_state("bad_keys", "web-push: 推送密钥文件键名不符合要求", level=logging.WARNING)
        return None

    subject = data["subject"]
    pub_str = data["public_key"]
    priv_str = data["private_key"]
    if not (isinstance(subject, str) and isinstance(pub_str, str) and isinstance(priv_str, str)):
        _record_key_state("non_str_value", "web-push: 推送密钥字段必须是字符串", level=logging.WARNING)
        return None

    if not (
        (subject.startswith("mailto:") and len(subject) > len("mailto:"))
        or (subject.startswith("https://") and len(subject) > len("https://"))
    ):
        _record_key_state(
            "bad_subject",
            "web-push: 推送密钥 subject 必须以 mailto: 或 https:// 开头",
            level=logging.WARNING,
        )
        return None

    pub_bytes = _decode_b64url_unpadded(pub_str, 65)
    if pub_bytes is None or pub_bytes[0] != 0x04:
        _record_key_state("bad_public_key", "web-push: 推送公钥格式不正确", level=logging.WARNING)
        return None

    priv_bytes = _decode_b64url_unpadded(priv_str, 32)
    if priv_bytes is None:
        _record_key_state("bad_private_key", "web-push: 推送私钥格式不正确", level=logging.WARNING)
        return None

    _record_key_state("ready", "web-push: 推送密钥已就绪", level=logging.INFO)
    return {
        "subject": subject,
        "public_key": pub_str,
        "private_key": priv_str,
    }


def public_key() -> str | None:
    """Return the validated VAPID public key string, or None when unavailable."""
    key = load_key()
    if key is None:
        return None
    return key["public_key"]


def _parse_sender_output(stdout: str, returncode: int | None) -> dict:
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    if len(lines) != 1:
        return {
            "status": None,
            "gone": False,
            "error": f"发送子进程异常退出（{returncode}）" if returncode else "发送子进程输出异常",
        }
    try:
        res = json.loads(lines[0])
    except ValueError:
        return {"status": None, "gone": False, "error": "发送子进程输出无法解析"}
    if not isinstance(res, dict):
        return {"status": None, "gone": False, "error": "发送子进程输出无法解析"}
    if res.get("error") is not None:
        return {"status": None, "gone": False, "error": str(res["error"]) or "发送失败"}
    status = res.get("status")
    if isinstance(status, int) and not isinstance(status, bool):
        gone = status in (404, 410)
        error = None if 200 <= status < 300 else f"HTTP {status}"
        return {"status": status, "gone": gone, "error": error}
    return {"status": None, "gone": False, "error": "发送子进程状态无效"}


def send(subscription: dict, payload: dict) -> dict:
    """Encrypt and send a single Web Push notification via Node helper."""
    if _detect_instance_kind() != "live":
        return {"status": None, "gone": False, "error": "非线上实例"}

    if load_key() is None:
        return {"status": None, "gone": False, "error": "推送密钥不可用"}

    if not isinstance(subscription, dict):
        return {"status": None, "gone": False, "error": "订阅信息格式不正确"}
    endpoint = subscription.get("endpoint")
    keys = subscription.get("keys")
    if not isinstance(endpoint, str) or not endpoint or not isinstance(keys, dict):
        return {"status": None, "gone": False, "error": "订阅信息格式不正确"}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if not isinstance(p256dh, str) or not p256dh or not isinstance(auth, str) or not auth:
        return {"status": None, "gone": False, "error": "订阅信息格式不正确"}

    if not isinstance(payload, dict):
        return {"status": None, "gone": False, "error": "推送内容格式不正确"}
    try:
        payload_text = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        return {"status": None, "gone": False, "error": "推送内容格式不正确"}

    node = shutil.which("node")
    if not node:
        return {"status": None, "gone": False, "error": "找不到 node"}

    if not _SEND_MJS.is_file():
        return {"status": None, "gone": False, "error": "发送脚本不存在"}

    key_path = _key_file_path()
    stdin_data = json.dumps(
        {
            "endpoint": endpoint,
            "p256dh": p256dh,
            "auth": auth,
            "payload": payload_text,
            "key_file": str(key_path),
            "ttl": DEFAULT_TTL,
        },
        ensure_ascii=False,
    )

    try:
        with subprocess.Popen(
            [node, str(_SEND_MJS)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        ) as proc:
            try:
                stdout, _ = proc.communicate(input=stdin_data, timeout=SEND_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                LOG.warning("web-push: 发送子进程超时")
                return {"status": None, "gone": False, "error": "发送超时"}
    except OSError as exc:
        LOG.warning("web-push: 无法启动发送子进程（%s）", type(exc).__name__)
        return {"status": None, "gone": False, "error": type(exc).__name__}

    return _parse_sender_output(stdout, proc.returncode)
