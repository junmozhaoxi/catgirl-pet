"""Anti-cheat-safe foreground game detector (read-only GetForegroundWindow + psutil)."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import Callable

import psutil
from PySide6.QtCore import QObject, QTimer, Signal


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class GameWatcher(QObject):
    """Detects foreground competitive games and emits game_entered / game_exited signals."""

    game_entered = Signal(str)           # process name
    game_exited = Signal(str, float)     # (process name, duration_minutes)

    def __init__(
        self,
        get_game_cfg_fn: Callable[[], tuple[bool, list[str]]],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_game_cfg = get_game_cfg_fn
        self._user32 = ctypes.windll.user32
        self._active_game: str | None = None
        self._entered_ts = 0.0

        self._timer = QTimer(self)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self._check)
        self._timer.start()

    def _get_foreground_process(self) -> tuple[str, bool]:
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd:
            return "", False

        pid = wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return "", False

        proc_name = ""
        try:
            proc_name = psutil.Process(pid.value).name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return "", False

        rect = RECT()
        is_fullscreen = False
        if self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            sw = self._user32.GetSystemMetrics(0)
            sh = self._user32.GetSystemMetrics(1)
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if sw > 0 and sh > 0 and w >= int(sw * 0.92) and h >= int(sh * 0.92):
                is_fullscreen = True
        return proc_name, is_fullscreen

    def _check(self) -> None:
        enabled, processes = self._get_game_cfg()
        if not enabled:
            if self._active_game is not None:
                name = self._active_game
                mins = max(0.1, (time.monotonic() - self._entered_ts) / 60.0)
                self._active_game = None
                self.game_exited.emit(name, mins)
            return

        watch_set = {p.strip().lower() for p in processes if p.strip()}
        proc_name, is_fullscreen = self._get_foreground_process()
        matched = bool(proc_name) and (proc_name.lower() in watch_set) and is_fullscreen

        if matched and self._active_game is None:
            self._active_game = proc_name
            self._entered_ts = time.monotonic()
            self.game_entered.emit(proc_name)
        elif not matched and self._active_game is not None:
            name = self._active_game
            mins = max(0.1, (time.monotonic() - self._entered_ts) / 60.0)
            self._active_game = None
            self.game_exited.emit(name, mins)
