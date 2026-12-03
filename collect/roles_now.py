"""此刻会用谁（#2674）：GET /api/roles 的快照带上领队技能 `roles.py now --json` 的结果。

只由领队技能算，看板只起这一个命令、不读 agy-swap、账本或用量文件。自己的锁和缓存，跟表的缓存
（roles_view）分开：额度状态不随表文件变，表的 600 秒缓存不能拿来缓存它。

- 缓存超过 60 秒，或缓存算的时候的表哈希和这次快照的 ``sha256`` 不同，就在后台一次性线程里重算
  （同时只跑一个，15 秒超时）；本次 GET 不等，带上手里已有的那份。看板起来后还没有结果时两个字段都不带。
- 只在 GET /api/roles 路由上调；``roles_view.snapshot()`` 本身、写入后的重读、远程闸都不经过这里。
- ``ORCBOARD_ROLES_NOW=off``（只给测试用）：不起进程、两个字段都不带。调用时读，不在导入时读。
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any

import readonly
import roles_view

logger = logging.getLogger(__name__)

CACHE_SECONDS = 60
TIMEOUT_SECONDS = 15
NOW_KEYS = ("checked_at", "sha256", "roles")

# 人话失败原因，写法同 roles_view.py
ERR_MISSING = "没有找到领队技能"  # copy-ok: 人话失败原因
ERR_TIMEOUT = f"领队技能 {TIMEOUT_SECONDS} 秒没有回应"  # copy-ok: 人话失败原因
ERR_TABLE = "领队技能的表有错，领队需要先修好"  # copy-ok: 人话失败原因
ERR_GARBLED = "领队技能返回的内容看不懂"  # copy-ok: 人话失败原因
ERR_UNAVAILABLE = "领队技能还不能告诉看板此刻会用谁"  # copy-ok: 人话失败原因

_lock = threading.Lock()
_now: dict[str, Any] | None = None
_error: str | None = None
_has_result = False
_done_at = 0.0  # 上次结果到手的时刻（monotonic）
_for_sha: str | None = None  # 上次起算时快照的表哈希
_running = False


def _enabled() -> bool:
    return os.environ.get("ORCBOARD_ROLES_NOW", "").strip().lower() != "off"


def _read_now() -> tuple[dict[str, Any] | None, str | None]:
    """跑 roles.py now --json，返回 (now, now_error)。now 只留 checked_at、sha256、roles。"""
    script = roles_view.get_roles_script()
    if not script.is_file():
        return None, ERR_MISSING
    cmd = [sys.executable, str(script), "now", "--json"]
    try:
        readonly.check_exec(cmd)
    except readonly.ReadOnlyRefused as exc:
        logger.warning("roles.py now readonly check refused: %s", exc)
        return None, ERR_GARBLED
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("roles.py now timeout after %ss", TIMEOUT_SECONDS)
        return None, ERR_TIMEOUT
    except OSError as exc:
        logger.warning("roles.py now OSError: %s", exc)
        return None, ERR_MISSING
    if proc.returncode == 2:
        # 领队技能还没有 now 子命令：argparse 退出 2
        return None, ERR_UNAVAILABLE
    if proc.returncode == 4:
        logger.warning("roles.py now failed with code 4: %s", proc.stderr.strip())
        return None, ERR_TABLE
    if proc.returncode != 0:
        logger.warning("roles.py now exit %s: %s", proc.returncode, proc.stderr.strip())
        return None, ERR_GARBLED
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        logger.warning("roles.py now output not JSON: %s", exc)
        return None, ERR_GARBLED
    if not isinstance(data, dict) or not all(key in data for key in NOW_KEYS) or not isinstance(data["roles"], dict):
        logger.warning("roles.py now output missing checked_at, sha256 or roles")
        return None, ERR_GARBLED
    return {key: data[key] for key in NOW_KEYS}, None


def _refresh() -> None:
    """后台一次性线程：算一次，存进缓存，跑完即退。"""
    global _now, _error, _has_result, _done_at, _running
    try:
        now, error = _read_now()
    except Exception:  # noqa: BLE001 — 后台线程不能把异常丢掉不管，也不能让 _running 卡住
        logger.exception("roles.py now failed")
        now, error = None, ERR_GARBLED
    with _lock:
        _now, _error = now, error
        _has_result = True
        _done_at = time.monotonic()
        _running = False


def with_now(snap: dict[str, Any]) -> dict[str, Any]:
    """把手里已有的 now、now_error 合进快照；缓存过期或表哈希变了就在后台重算，不等它。"""
    global _for_sha, _running
    if not _enabled() or not isinstance(snap.get("roles"), dict):
        return snap
    sha = snap.get("sha256")
    with _lock:
        stale = not _has_result or time.monotonic() - _done_at >= CACHE_SECONDS or _for_sha != sha
        start = stale and not _running
        if start:
            _running = True
            _for_sha = sha
        has_result, now, error = _has_result, _now, _error
    if start:
        try:
            threading.Thread(target=_refresh, name="roles-now", daemon=True).start()
        except RuntimeError:
            with _lock:
                _running = False
            logger.warning("roles.py now: could not start the background thread")
    if not has_result:
        return snap
    res = dict(snap)
    if now is not None:
        res["now"] = now
    else:
        res["now_error"] = error
    return res
