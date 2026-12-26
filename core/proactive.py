"""Proactive companionship scheduler, checkpoint tracking, and late-night reminders."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal


MODES = ("silent", "balanced", "talkative", "custom")
MODE_LABELS = {
    "silent": "静默档（仅响应按键/戳戳）",
    "balanced": "克制陪伴档（默认）",
    "talkative": "话痨解说档",
    "custom": "自定义档（下方自由调频率）",
}


class ProactiveManager(QObject):
    """Handles idle checkpoints (shared_context), late-night nudges, and game-exit greetings."""

    checkpoint_due = Signal()
    proactive_nudge = Signal(str, str)  # (emotion, text)

    def __init__(self, get_mode_fn: Callable[[], str], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._get_mode = get_mode_fn
        self._last_activity_ts = time.monotonic()
        self._turns_since_checkpoint = 0
        self._checkpoint_dirty = False
        self._reminded_hours: set[tuple[str, int]] = set()
        self._last_nudge_ts = 0.0
        self._idle_min = 5
        self._checkpoint_turns = 10
        self._late_night_hour = 23

        self._timer = QTimer(self)
        self._timer.setInterval(30_000)  # check every 30s
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

    def configure(self, idle_min: int, checkpoint_turns: int, late_night_hour: int) -> None:
        self._idle_min = max(1, idle_min)
        self._checkpoint_turns = max(2, checkpoint_turns)
        self._late_night_hour = max(20, min(23, late_night_hour))

    def record_turn(self) -> None:
        """Record a completed user+assistant conversation turn."""
        self._last_activity_ts = time.monotonic()
        self._turns_since_checkpoint += 1
        self._checkpoint_dirty = True
        if self._turns_since_checkpoint >= self._checkpoint_turns:
            self.mark_checkpoint_flushed()
            self.checkpoint_due.emit()

    def touch_activity(self) -> None:
        self._last_activity_ts = time.monotonic()

    def has_pending_checkpoint(self) -> bool:
        return self._checkpoint_dirty

    def mark_checkpoint_flushed(self) -> None:
        self._turns_since_checkpoint = 0
        self._checkpoint_dirty = False

    def _on_tick(self) -> None:
        now_m = time.monotonic()
        idle_sec = now_m - self._last_activity_ts
        if self._checkpoint_dirty and idle_sec >= self._idle_min * 60:
            self.mark_checkpoint_flushed()
            self.checkpoint_due.emit()

        mode = self._get_mode()
        if mode == "silent":
            return

        dt = datetime.now()
        key = (dt.strftime("%Y-%m-%d"), dt.hour)
        if dt.hour >= self._late_night_hour and dt.minute < 5 and key not in self._reminded_hours:
            if now_m - self._last_nudge_ts > 1800:
                self._reminded_hours.add(key)
                self._last_nudge_ts = now_m
                self.proactive_nudge.emit(
                    "困",
                    "已经很晚啦，眼睛累了就早点去睡吧～",
                )
                return

        if mode == "talkative" and idle_sec >= 120 and (now_m - self._last_nudge_ts) >= 240:
            self._last_nudge_ts = now_m
            self.proactive_nudge.emit(
                "开心",
                "我在桌面边蹲好啦，想聊天随时按住说话键喊我～",
            )
