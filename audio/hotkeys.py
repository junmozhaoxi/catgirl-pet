"""Hookless Windows hotkey poller via GetAsyncKeyState (100% anti-cheat safe)."""

from __future__ import annotations

import ctypes
import time

from PySide6.QtCore import QObject, QTimer, Signal

# Standard Windows virtual-key codes
VK_MAP: dict[str, int] = {
    "[": 0xDB,
    "]": 0xDD,
    "SCROLLLOCK": 0x91,
    "SCROLL": 0x91,
    "PAUSE": 0x13,
    "BREAK": 0x13,
    "RIGHTALT": 0xA5,
    "RALT": 0xA5,
    "LEFTALT": 0xA4,
    "CAPSLOCK": 0x14,
    "INSERT": 0x2D,
    "HOME": 0x24,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "BACKSLASH": 0xDC,
    "\\": 0xDC,
    "SEMICOLON": 0xBA,
    ";": 0xBA,
    "APOSTROPHE": 0xDE,
    "'": 0xDE,
    "COMMA": 0xBC,
    ",": 0xBC,
    "PERIOD": 0xBE,
    ".": 0xBE,
    "GRAVE": 0xC0,
    "`": 0xC0,
}

FULLWIDTH_KEY_ALIASES: dict[str, str] = {
    "；": ";",
    "‘": "'",
    "’": "'",
    "“": "'",
    "”": "'",
    "【": "[",
    "】": "]",
    "、": "\\",
    "·": "`",
    "，": ",",
    "。": ".",
}

for _i in range(1, 25):
    VK_MAP[f"F{_i}"] = 0x70 + (_i - 1)


def normalize_key_name(key_name: str, default: str = "F8") -> str:
    """Trim whitespace and normalize common Chinese fullwidth punctuation to ASCII key names."""
    raw = (key_name or "").strip()
    if not raw:
        return default
    mapped = "".join(FULLWIDTH_KEY_ALIASES.get(ch, ch) for ch in raw)
    return mapped.strip() or default


def resolve_vk(key_name: str, fallback: int) -> int:
    """Resolve human-readable key name (including fullwidth aliases) to Windows virtual-key code."""
    ascii_key = normalize_key_name(key_name, "")
    normalized = ascii_key.upper().replace(" ", "").replace("_", "")
    if normalized in VK_MAP:
        return VK_MAP[normalized]
    if len(normalized) == 1 and normalized.isalnum():
        return ord(normalized)
    return fallback


class HotkeyPoller(QObject):
    """Polls PTT and capture keys without installing global keyboard hooks."""

    ptt_barge_in = Signal()       # Fired immediately when PTT key goes down
    ptt_committed = Signal()      # Fired on release if held >= min_hold_sec
    ptt_cancelled = Signal()      # Fired on release if held < min_hold_sec (anti-misclick)
    capture_triggered = Signal()  # Fired once on capture key down

    def __init__(
        self,
        ptt_key: str = "F8",
        capture_key: str = "F9",
        min_hold_sec: float = 0.3,
        poll_interval_ms: int = 30,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._user32 = ctypes.windll.user32
        self._ptt_vk = resolve_vk(ptt_key, 0x77)
        self._cap_vk = resolve_vk(capture_key, 0x78)
        self._min_hold_sec = max(0.15, float(min_hold_sec))

        self._ptt_down = False
        self._ptt_down_ts = 0.0
        self._cap_down = False

        self._timer = QTimer(self)
        self._timer.setInterval(max(15, int(poll_interval_ms)))
        self._timer.timeout.connect(self._poll)

    def configure(self, ptt_key: str, capture_key: str, min_hold_sec: float = 0.3) -> None:
        self._ptt_vk = resolve_vk(ptt_key, 0x77)
        self._cap_vk = resolve_vk(capture_key, 0x78)
        self._min_hold_sec = max(0.15, float(min_hold_sec))
        self._ptt_down = False
        self._cap_down = False

    def start(self) -> None:
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def _is_pressed(self, vk: int) -> bool:
        return bool(self._user32.GetAsyncKeyState(vk) & 0x8000)

    def _poll(self) -> None:
        ptt_now = self._is_pressed(self._ptt_vk)
        if ptt_now and not self._ptt_down:
            self._ptt_down = True
            self._ptt_down_ts = time.monotonic()
            self.ptt_barge_in.emit()
        elif not ptt_now and self._ptt_down:
            self._ptt_down = False
            held = time.monotonic() - self._ptt_down_ts
            if held >= self._min_hold_sec:
                self.ptt_committed.emit()
            else:
                self.ptt_cancelled.emit()

        cap_now = self._is_pressed(self._cap_vk)
        if cap_now and not self._cap_down:
            self._cap_down = True
            self.capture_triggered.emit()
        elif not cap_now and self._cap_down:
            self._cap_down = False
