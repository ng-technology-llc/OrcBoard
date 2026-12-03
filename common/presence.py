"""看板页面前台心跳状态（仅存内存，#2552）。"""

from __future__ import annotations

import threading

OPEN_SECONDS = 75

_LOCK = threading.Lock()
_DEVICES: dict[str, tuple[bool, float]] = {}


def note(device: str, visible: bool, now: float) -> None:
    """记录一台设备最近一次的前台心跳状态与时刻（由调用方传入时钟）。"""
    with _LOCK:
        _DEVICES[device] = (bool(visible), float(now))


def board_open(now: float) -> bool:
    """任一设备最近一次心跳为 visible=True 且距今不超过 OPEN_SECONDS 秒时返回 True。"""
    current = float(now)
    with _LOCK:
        return any(
            visible and (current - seen_at) <= OPEN_SECONDS
            for visible, seen_at in _DEVICES.values()
        )


_exported = (OPEN_SECONDS, note, board_open)
