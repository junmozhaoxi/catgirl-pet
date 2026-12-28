"""PySide6 floating transparent pet window, speech bubble, chat drawer, and settings dialog."""

from __future__ import annotations

import ctypes
from concurrent.futures import ThreadPoolExecutor
import html
import math
import queue
import random
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from PySide6.QtCore import QPoint, QProcess, QRect, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QCursor, QDesktopServices, QFont, QMouseEvent, QPainter, QPixmap, QTextCursor, QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.animation_pool import AnimationPool
from audio.hotkeys import normalize_key_name
from audio.recorder import list_input_devices
from audio.tts import TTSEngine
from core.llm_client import (
    fetch_llm_models,
    load_usage_stats,
    query_provider_balance_detail,
    reset_usage_stats,
    test_llm_endpoint,
)
from core.proactive import MODE_LABELS, MODES
from vision.screen_capture import WindowInfo, list_capturable_windows

SCALE_MIN = 0.35
SCALE_MAX = 1.60

# Relative Y anchor line (within normalized pixmap height) that locks onto a target window's top edge
EDGE_ANCHOR_Y_RATIO: dict[str, float] = {
    "edge_sit_dangle": 220.0 / 340.0,
    "edge_peek": 168.0 / 340.0,
}
_EDGE_IGNORE_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "#32768"}


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]
SCALE_PRESETS = (
    ("迷你 (45%)", 0.45),
    ("小巧 (65% · 默认)", 0.65),
    ("标准 (85%)", 0.85),
    ("偏大 (110%)", 1.10),
    ("超大 (140%)", 1.40),
)
MODEL_PRESETS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-3.1-pro-preview",
    "gemini-3.1-flash-lite",
    "deepseek-flash",
    "deepseek-v4-pro",
    "deepseek-chat",
    "deepseek-reasoner",
    "Qwen/Qwen2.5-72B-Instruct",
    "gpt-4.1-mini",
)
VISION_MODEL_PRESETS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
    "gemini-3.1-flash-lite",
    "glm-5.3-flash",
    "glm-4v-flash",
    "glm-4.6v-flash",
    "Qwen/Qwen2.5-VL-7B-Instruct",
    "Qwen/Qwen2.5-VL-32B-Instruct",
    "gpt-4.1-mini",
)

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

POKE_LINES = [
    ("开心", "嘿嘿，我在呢！有事直接喊我就好～"),
    ("惊讶", "呀，突然戳一下吓我一跳！"),
    ("吐槽", "别老戳脑袋啦，耳朵都要被你揉扁咯。"),
    ("开心", "收到收到，今天也要开心摸鱼或者顺利上分呀～"),
    ("开心", "我在呢～"),
    ("思考", "嗯哼？"),
    ("开心", "喵呜～"),
    ("开心", "快喝口水歇会儿～"),
]


class SpeechBubble(QWidget):
    """Floating translucent speech bubble positioned near the pet."""

    hidden = Signal()

    def __init__(
        self,
        *,
        bg_color: QColor | None = None,
        border_color: QColor | None = None,
        text_color: str = "#F4F1FF",
        max_width: int = 290,
        font_size: int = 10,
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._bg_color = bg_color or QColor(22, 20, 44, 224)
        self._border_color = border_color or QColor(168, 138, 255, 190)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        self._label = QLabel("")
        self._label.setWordWrap(True)
        self._label.setMaximumWidth(max_width)
        self._label.setFont(QFont("Microsoft YaHei UI", font_size))
        self._label.setStyleSheet(
            f"color: {text_color}; background: transparent; padding: 2px;"
        )
        layout.addWidget(self._label)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide_now)
        self._anchor_widget: QWidget | None = None
        self._speech_hold: bool = False
        self._pending_after_speech_ms: int = 0
        self._sticky_infinite: bool = False

    def hide_now(self) -> None:
        self._hide_timer.stop()
        self._speech_hold = False
        self._pending_after_speech_ms = 0
        was_visible = self.isVisible()
        self.hide()
        if was_visible:
            self.hidden.emit()

    def show_message(
        self,
        text: str,
        anchor: QWidget,
        duration_ms: int = 8000,
        stack_above: QWidget | None = None,
    ) -> None:
        self._anchor_widget = anchor
        self._speech_hold = False
        self._pending_after_speech_ms = 0
        self._sticky_infinite = duration_ms <= 0
        self._label.setText(text)
        self._label.adjustSize()
        self.adjustSize()
        self.reposition(anchor, stack_above=stack_above)
        self.show()
        self.raise_()
        if duration_ms > 0:
            self._hide_timer.start(duration_ms)
        else:
            self._hide_timer.stop()

    def set_speech_hold(self, holding: bool, min_tail_ms: int = 3500) -> None:
        """Pause bubble countdown during TTS playback and keep at least min_tail_ms after it ends."""
        if not self.isVisible() or self._sticky_infinite:
            self._speech_hold = False
            self._pending_after_speech_ms = 0
            return
        if holding:
            if self._hide_timer.isActive():
                rem = self._hide_timer.remainingTime()
                self._pending_after_speech_ms = max(0, rem)
                self._hide_timer.stop()
            elif not self._speech_hold:
                self._pending_after_speech_ms = 0
            self._speech_hold = True
        else:
            if not self._speech_hold:
                return
            self._speech_hold = False
            resume_ms = max(self._pending_after_speech_ms, max(1000, int(min_tail_ms)))
            self._pending_after_speech_ms = 0
            self._hide_timer.start(resume_ms)

    def reposition(
        self,
        anchor: QWidget | None = None,
        stack_above: QWidget | None = None,
    ) -> None:
        target = anchor or self._anchor_widget
        if target is None:
            return
        geo = target.geometry()
        bw = self.width()
        bh = self.height()
        x = geo.x() + (geo.width() - bw) // 2
        if stack_above is not None and stack_above.isVisible():
            sgeo = stack_above.geometry()
            # Stack above the pet reply bubble when pet bubble is above the pet; otherwise below it.
            if sgeo.y() <= geo.y():
                y = sgeo.y() - bh - 6
            else:
                y = sgeo.y() + sgeo.height() + 6
        else:
            y = geo.y() - bh - 6

        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            x = max(avail.left() + 8, min(x, avail.right() - bw - 8))
            if stack_above is not None and stack_above.isVisible():
                sgeo = stack_above.geometry()
                if y < avail.top() + 8:
                    # Not enough space above reply bubble: place on the opposite side of pet or clamp
                    alt_y = geo.y() + geo.height() + 6
                    if alt_y + bh <= avail.bottom() - 8:
                        y = alt_y
                    else:
                        y = avail.top() + 8
                elif y + bh > avail.bottom() - 8:
                    alt_y = sgeo.y() - bh - 6
                    y = max(avail.top() + 8, alt_y)
            else:
                if y < avail.top() + 8:
                    y = geo.y() + geo.height() + 6
        self.move(x, y)

    def paintEvent(self, event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(self._bg_color)
        painter.setPen(self._border_color)
        painter.drawRoundedRect(rect, 12, 12)


class ChatDrawerWindow(QWidget):
    """Compact text input bar with expandable history drawer."""

    message_submitted = Signal(str)
    goodnight_requested = Signal()
    clear_history_requested = Signal()

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(340)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # Header row
        top_row = QHBoxLayout()
        title = QLabel("✦ 猫猫聊天框")
        title.setFont(QFont("Microsoft YaHei UI", 9, QFont.Weight.Bold))
        title.setStyleSheet("color: #DCCEFF; background: transparent;")
        top_row.addWidget(title)
        top_row.addStretch()

        self._history_btn = QPushButton("历史记录 ▾")
        self._history_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._history_btn.setStyleSheet(
            "QPushButton { color: #C9BDFF; background: rgba(75,62,128,120); border: 1px solid rgba(168,138,255,110); "
            "border-radius: 6px; padding: 2px 8px; font-size: 11px; }"
            "QPushButton:hover { background: rgba(110,92,180,170); }"
        )
        self._history_btn.clicked.connect(self._toggle_history)
        top_row.addWidget(self._history_btn)

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(22, 22)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            "QPushButton { color: #B8B2D8; background: transparent; border: none; font-size: 12px; }"
            "QPushButton:hover { color: #FFFFFF; }"
        )
        close_btn.clicked.connect(self.hide)
        top_row.addWidget(close_btn)
        root.addLayout(top_row)

        # Expandable history drawer
        self._history_panel = QWidget()
        hp_layout = QVBoxLayout(self._history_panel)
        hp_layout.setContentsMargins(0, 0, 0, 0)
        hp_layout.setSpacing(4)

        self._history_view = QTextEdit()
        self._history_view.setReadOnly(True)
        self._history_view.setFixedHeight(190)
        self._history_view.setStyleSheet(
            "QTextEdit { background: rgba(14,13,30,210); color: #EAE6FF; border: 1px solid rgba(168,138,255,90); "
            "border-radius: 8px; padding: 6px; font-size: 12px; }"
        )
        hp_layout.addWidget(self._history_view)

        hp_actions = QHBoxLayout()
        diary_btn = QPushButton("🌙 整理今日日记")
        diary_btn.setStyleSheet(
            "QPushButton { color: #F5E6FF; background: rgba(92,70,150,140); border-radius: 6px; padding: 3px 8px; font-size: 11px; }"
            "QPushButton:hover { background: rgba(125,95,195,180); }"
        )
        diary_btn.clicked.connect(self.goodnight_requested.emit)
        hp_actions.addWidget(diary_btn)
        hp_actions.addStretch()

        clear_btn = QPushButton("清空本地记录")
        clear_btn.setStyleSheet(
            "QPushButton { color: #D7C4D8; background: rgba(70,45,65,120); border-radius: 6px; padding: 3px 8px; font-size: 11px; }"
            "QPushButton:hover { background: rgba(120,65,90,170); }"
        )
        clear_btn.clicked.connect(self.clear_history_requested.emit)
        hp_actions.addWidget(clear_btn)
        hp_layout.addLayout(hp_actions)

        self._history_panel.hide()
        root.addWidget(self._history_panel)

        # Input row
        input_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText("跟猫猫说点什么…（Enter 发送）")
        self._input.setStyleSheet(
            "QLineEdit { background: rgba(14,13,30,220); color: #FFFFFF; border: 1px solid rgba(168,138,255,140); "
            "border-radius: 8px; padding: 6px 10px; font-size: 12px; }"
        )
        self._input.returnPressed.connect(self._send)
        input_row.addWidget(self._input)

        send_btn = QPushButton("发送")
        send_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        send_btn.setStyleSheet(
            "QPushButton { color: #FFFFFF; background: #7456DF; border-radius: 8px; padding: 6px 12px; font-size: 12px; font-weight: bold; }"
            "QPushButton:hover { background: #8A6DF0; }"
        )
        send_btn.clicked.connect(self._send)
        input_row.addWidget(send_btn)
        root.addLayout(input_row)
        self.adjustSize()

    def _scroll_history_to_bottom(self) -> None:
        self._history_view.moveCursor(QTextCursor.MoveOperation.End)
        sb = self._history_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _toggle_history(self) -> None:
        showing = not self._history_panel.isVisible()
        self._history_panel.setVisible(showing)
        self._history_btn.setText("收起历史 ▴" if showing else "历史记录 ▾")
        self.adjustSize()
        if showing:
            QTimer.singleShot(0, self._scroll_history_to_bottom)

    def _send(self) -> None:
        text = self._input.text().strip()
        if not text:
            return
        self._input.clear()
        self.message_submitted.emit(text)

    def set_history(self, messages: list[dict[str, str]]) -> None:
        # Cap rendered HTML history to latest 120 items to prevent QTextEdit DOM slowdown
        recent = messages[-120:] if len(messages) > 120 else messages
        lines: list[str] = []
        if len(messages) > 120:
            lines.append("<i>（仅展示最近 120 条，完整记录已保存在本地数据库）</i>")
        for m in recent:
            who = "你" if m["role"] == "user" else "猫猫"
            emo = f"[{html.escape(str(m['emotion']))}] " if m.get("emotion") else ""
            content_safe = html.escape(str(m.get("content", ""))).replace("\n", "<br>")
            lines.append(f"<b>{who}</b>：{emo}{content_safe}")
        self._history_view.setHtml("<br>".join(lines) if lines else "<i>还没有本地聊天记录～</i>")
        self._scroll_history_to_bottom()
        QTimer.singleShot(0, self._scroll_history_to_bottom)

    def popup_near(self, anchor: QWidget) -> None:
        geo = anchor.geometry()
        x = geo.x() + geo.width() + 10
        y = geo.y() + geo.height() // 3
        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            if x + self.width() > avail.right() - 8:
                x = geo.x() - self.width() - 10
            x = max(avail.left() + 8, x)
            y = max(avail.top() + 8, min(y, avail.bottom() - self.height() - 8))
        self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        if self._history_panel.isVisible():
            QTimer.singleShot(0, self._scroll_history_to_bottom)
        self._input.setFocus()

    def paintEvent(self, event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(QColor(22, 20, 44, 236))
        painter.setPen(QColor(168, 138, 255, 200))
        painter.drawRoundedRect(rect, 12, 12)


class WatchWindowDialog(QDialog):
    """Window picker dialog for Phase 2 Watch Mode."""

    def __init__(
        self,
        default_audio: bool,
        vision_ready: bool,
        vision_status: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("猫猫陪看 · 选择要一起看的窗口")
        self.resize(520, 420)
        self._windows: list[WindowInfo] = []

        root = QVBoxLayout(self)
        tip = QLabel("请选定唯一要锁定的视频/浏览器窗口（切到微信、密码或无痕页会自动隐私暂停截屏与收音）：")
        tip.setWordWrap(True)
        root.addWidget(tip)

        self._list = QListWidget()
        self._list.itemDoubleClicked.connect(lambda _item: self.accept())
        root.addWidget(self._list, 1)

        refresh_row = QHBoxLayout()
        refresh_btn = QPushButton("🔄 刷新窗口列表")
        refresh_btn.clicked.connect(self._refresh)
        refresh_row.addWidget(refresh_btn)
        refresh_row.addStretch()
        root.addLayout(refresh_row)

        self.audio_cb = QCheckBox("开启 WASAPI 系统声音听台词（本机 CPU 0 显存，静音自动跳过）")
        self.audio_cb.setChecked(default_audio)
        root.addWidget(self.audio_cb)

        self.vision_cb = QCheckBox(f"开启视觉眼看关键帧（{vision_status}）")
        self.vision_cb.setChecked(vision_ready)
        self.vision_cb.setEnabled(vision_ready)
        root.addWidget(self.vision_cb)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("开始陪看")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        self._refresh()

    def _refresh(self) -> None:
        self._list.clear()
        self._windows = list_capturable_windows()
        for idx, win in enumerate(self._windows):
            item = QListWidgetItem(win.display_label())
            item.setData(Qt.ItemDataRole.UserRole, idx)
            self._list.addItem(item)
        if self._windows:
            self._list.setCurrentRow(0)

    def _on_accept(self) -> None:
        if self.selected_window() is None:
            QMessageBox.information(self, "提示", "请先选择一个要一起看的窗口哦。")
            return
        self.accept()

    def selected_window(self) -> WindowInfo | None:
        row = self._list.currentRow()
        if 0 <= row < len(self._windows):
            return self._windows[row]
        return None


class SettingsDialog(QDialog):
    """GUI settings editor for chat/vision models, audio endpoints, watch mode, hotkeys, and game stealth."""

    def __init__(self, cfg: dict[str, Any], secrets: dict[str, str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("猫猫桌宠 · 设置")
        self.resize(520, 560)

        layout = QVBoxLayout(self)
        tabs = QTabWidget()

        chat = cfg.get("chat_model", {})
        vision = cfg.get("vision_model", {})
        watch = cfg.get("watch", {})
        tts = cfg.get("tts", {})
        stt = cfg.get("stt", {})
        hotkeys = cfg.get("hotkeys", {})
        proactive = cfg.get("proactive", {})
        games = cfg.get("games", {})
        memory_cfg = cfg.get("memory", {})
        window_cfg = cfg.get("window", {})
        anim_cfg = cfg.get("animation", {})

        # --- Tab 1: 大脑与视觉 ---
        tab_llm = QWidget()
        form_llm = QFormLayout(tab_llm)

        self._profiles: list[dict[str, Any]] = [
            dict(p) for p in (cfg.get("model_profiles") or []) if isinstance(p, dict) and p.get("name")
        ]
        self._secrets_ref = secrets
        self.profile_combo = QComboBox()
        self.profile_combo.addItem("当前配置（未选择档案）", "")
        for p in self._profiles:
            self.profile_combo.addItem(str(p["name"]), str(p["name"]))

        def _on_profile_selected(_idx: int) -> None:
            pname = self.profile_combo.currentData()
            if not pname:
                return
            match = next((p for p in self._profiles if p.get("name") == pname), None)
            if not match:
                return
            bm_i = self.brain_mode_combo.findData(str(match.get("brain_mode") or "dual"))
            if bm_i >= 0:
                self.brain_mode_combo.setCurrentIndex(bm_i)
            self.base_url_edit.setText(str(match.get("chat_base_url") or ""))
            self.model_combo.setCurrentText(str(match.get("chat_model") or ""))
            self.chat_key_edit.setText(str(self._secrets_ref.get(f"profile_{pname}_chat_key", "")))
            self.vision_enabled_cb.setChecked(bool(match.get("vision_enabled", False)))
            self.vision_base_edit.setText(str(match.get("vision_base_url") or ""))
            self.vision_model_combo.setCurrentText(str(match.get("vision_model") or ""))
            self.vision_key_edit.setText(str(self._secrets_ref.get(f"profile_{pname}_vision_key", "")))

        self.profile_combo.currentIndexChanged.connect(_on_profile_selected)

        self.save_profile_btn = QPushButton("💾 存为档案")
        self.del_profile_btn = QPushButton("🗑️")
        self.del_profile_btn.setFixedWidth(34)
        self.usage_btn = QPushButton("📊 用量/余额")

        def _save_profile() -> None:
            pname, ok = QInputDialog.getText(self, "保存模型配置档案", "请输入档案名称（如 DeepSeek主力 / GLM备用）：")
            pname = pname.strip()
            if not ok or not pname:
                return
            entry = {
                "name": pname,
                "brain_mode": self.brain_mode_combo.currentData() or "dual",
                "chat_base_url": self.base_url_edit.text().strip(),
                "chat_model": self.model_combo.currentText().strip(),
                "vision_enabled": self.vision_enabled_cb.isChecked(),
                "vision_base_url": self.vision_base_edit.text().strip(),
                "vision_model": self.vision_model_combo.currentText().strip(),
            }
            self._secrets_ref[f"profile_{pname}_chat_key"] = self.chat_key_edit.text().strip()
            self._secrets_ref[f"profile_{pname}_vision_key"] = self.vision_key_edit.text().strip()
            self._profiles = [p for p in self._profiles if p.get("name") != pname]
            self._profiles.append(entry)
            if self.profile_combo.findData(pname) < 0:
                self.profile_combo.addItem(pname, pname)
            self.profile_combo.setCurrentText(pname)

        def _del_profile() -> None:
            pname = self.profile_combo.currentData()
            if not pname:
                return
            self._profiles = [p for p in self._profiles if p.get("name") != pname]
            idx = self.profile_combo.findData(pname)
            if idx >= 0:
                self.profile_combo.removeItem(idx)

        def _show_usage_and_balance() -> None:
            stats = load_usage_stats()
            rows: list[dict[str, str]] = [
                {
                    "source": "★ 当前主脑",
                    "base_url": self.base_url_edit.text().strip(),
                    "model": self.model_combo.currentText().strip(),
                    "api_key": self.chat_key_edit.text().strip(),
                    "profile_name": "",
                }
            ]
            if self.vision_enabled_cb.isChecked() or self.vision_base_edit.text().strip():
                v_tag = "★ 当前视觉眼" if self.vision_enabled_cb.isChecked() else "当前视觉眼（未启用）"
                rows.append(
                    {
                        "source": v_tag,
                        "base_url": self.vision_base_edit.text().strip(),
                        "model": self.vision_model_combo.currentText().strip(),
                        "api_key": self.vision_key_edit.text().strip(),
                        "profile_name": "",
                    }
                )
            for p in self._profiles:
                pname = str(p.get("name") or "")
                rows.append(
                    {
                        "source": f"档案 · {pname}",
                        "base_url": str(p.get("chat_base_url") or ""),
                        "model": str(p.get("chat_model") or ""),
                        "api_key": str(self._secrets_ref.get(f"profile_{pname}_chat_key", "")),
                        "profile_name": pname,
                    }
                )

            dlg = QDialog(self)
            dlg.setWindowTitle("模型用量与剩余额度总览")
            dlg.resize(920, 420)
            vlay = QVBoxLayout(dlg)

            hint_lbl = QLabel(
                "自动实时查询：DeepSeek / 硅基流动 / 月之暗面 Kimi / OpenRouter / OneAPI 中转站 / 本地服务在线状态；"
                "智谱、通义千问等平台可点右侧「账单页 ↗」直达官方控制台。"
            )
            hint_lbl.setWordWrap(True)
            hint_lbl.setStyleSheet("color: #666; font-size: 12px; margin-bottom: 4px;")
            vlay.addWidget(hint_lbl)

            table = QTableWidget(len(rows), 6, dlg)
            table.setHorizontalHeaderLabels(["来源 / 档案", "服务商", "模型", "实时余额 / 状态", "本地累计用量", "操作"])
            table.verticalHeader().setVisible(False)
            table.verticalHeader().setDefaultSectionSize(34)
            table.setAlternatingRowColors(True)
            table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
            table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

            level_colors = {
                "ok": QColor("#15803d"),
                "free": QColor("#1d4ed8"),
                "warn": QColor("#c2410c"),
                "muted": QColor("#64748b"),
            }

            result_queue: queue.Queue[tuple[int, dict[str, str]]] = queue.Queue()

            def _fill_usage_cells(cur_stats: dict[str, Any]) -> None:
                for r_idx, item in enumerate(rows):
                    m_name = item["model"]
                    st = cur_stats.get(m_name) if isinstance(cur_stats, dict) else None
                    if isinstance(st, dict):
                        usage_str = f"{st.get('calls', 0)} 次 / {st.get('total_tokens', 0):,} tok"
                        tip = (
                            f"输入: {st.get('prompt_tokens', 0):,} tok\n"
                            f"输出: {st.get('completion_tokens', 0):,} tok\n"
                            f"最近使用: {st.get('last_used', '-')}"
                        )
                    else:
                        usage_str = "0 次"
                        tip = "暂无本地调用记录"
                    u_item = QTableWidgetItem(usage_str)
                    u_item.setToolTip(tip)
                    table.setItem(r_idx, 4, u_item)

            def _build_action_cell(r_idx: int, pname: str, console_url: str) -> None:
                cell_w = QWidget(table)
                h = QHBoxLayout(cell_w)
                h.setContentsMargins(4, 2, 4, 2)
                h.setSpacing(4)
                if pname:
                    use_btn = QPushButton("选用")
                    use_btn.clicked.connect(
                        lambda _checked=False, n=pname: (
                            self.profile_combo.setCurrentText(n),
                            dlg.accept(),
                        )
                    )
                    h.addWidget(use_btn)
                else:
                    tag_lbl = QLabel("使用中" if r_idx == 0 else "当前")
                    tag_lbl.setStyleSheet("color: #475569; padding: 0 4px;")
                    h.addWidget(tag_lbl)
                if console_url:
                    web_btn = QPushButton("账单页 ↗")
                    web_btn.setToolTip(f"在浏览器打开：{console_url}")
                    web_btn.clicked.connect(
                        lambda _checked=False, u=console_url: QDesktopServices.openUrl(QUrl(u))
                    )
                    h.addWidget(web_btn)
                table.setCellWidget(r_idx, 5, cell_w)

            for r_idx, item in enumerate(rows):
                table.setItem(r_idx, 0, QTableWidgetItem(item["source"]))
                table.setItem(r_idx, 1, QTableWidgetItem("识别中..."))
                table.setItem(r_idx, 2, QTableWidgetItem(item["model"] or "—"))
                loading_item = QTableWidgetItem("查询中...")
                loading_item.setForeground(QColor("#64748b"))
                table.setItem(r_idx, 3, loading_item)
                _build_action_cell(r_idx, item["profile_name"], "")
            _fill_usage_cells(stats)

            poll_timer = QTimer(dlg)
            poll_timer.setInterval(80)
            active_pool: list[ThreadPoolExecutor] = []

            def _drain_results() -> None:
                while True:
                    try:
                        r_idx, detail = result_queue.get_nowait()
                    except queue.Empty:
                        break
                    table.setItem(r_idx, 1, QTableWidgetItem(detail.get("provider", "—")))
                    bal_item = QTableWidgetItem(detail.get("text", "—"))
                    bal_item.setForeground(level_colors.get(detail.get("level", "muted"), QColor("#64748b")))
                    table.setItem(r_idx, 3, bal_item)
                    _build_action_cell(r_idx, rows[r_idx]["profile_name"], detail.get("console_url", ""))

            poll_timer.timeout.connect(_drain_results)
            poll_timer.start()

            def _start_refresh() -> None:
                for old_pool in active_pool:
                    old_pool.shutdown(wait=False, cancel_futures=True)
                active_pool.clear()
                for r_idx in range(len(rows)):
                    it = QTableWidgetItem("查询中...")
                    it.setForeground(QColor("#64748b"))
                    table.setItem(r_idx, 3, it)
                _fill_usage_cells(load_usage_stats())
                pool = ThreadPoolExecutor(max_workers=min(6, max(1, len(rows))))
                active_pool.append(pool)
                for r_idx, item in enumerate(rows):
                    def _task(idx: int = r_idx, b: str = item["base_url"], k: str = item["api_key"]) -> None:
                        result_queue.put((idx, query_provider_balance_detail(b, k)))
                    pool.submit(_task)

            def _on_clear_usage() -> None:
                if (
                    QMessageBox.question(dlg, "清空本地用量", "确定清空 data/usage.json 中的本地累计调用与 Token 统计吗？")
                    == QMessageBox.StandardButton.Yes
                ):
                    reset_usage_stats()
                    _fill_usage_cells({})

            _start_refresh()
            vlay.addWidget(table)

            btn_row = QHBoxLayout()
            refresh_btn = QPushButton("🔄 刷新余额")
            refresh_btn.clicked.connect(_start_refresh)
            clear_btn = QPushButton("🧹 清空本地统计")
            clear_btn.clicked.connect(_on_clear_usage)
            close_btn = QPushButton("关闭")
            close_btn.clicked.connect(dlg.reject)
            btn_row.addWidget(refresh_btn)
            btn_row.addWidget(clear_btn)
            btn_row.addStretch(1)
            btn_row.addWidget(close_btn)
            vlay.addLayout(btn_row)

            def _cleanup() -> None:
                poll_timer.stop()
                for pool in active_pool:
                    pool.shutdown(wait=False, cancel_futures=True)

            dlg.finished.connect(lambda _code: _cleanup())
            dlg.exec()

        self.save_profile_btn.clicked.connect(_save_profile)
        self.del_profile_btn.clicked.connect(_del_profile)
        self.usage_btn.clicked.connect(_show_usage_and_balance)

        profile_row = QHBoxLayout()
        profile_row.addWidget(self.profile_combo, 1)
        profile_row.addWidget(self.save_profile_btn)
        profile_row.addWidget(self.del_profile_btn)
        profile_row.addWidget(self.usage_btn)

        self.brain_mode_combo = QComboBox()
        self.brain_mode_combo.addItem("双模型分离（轻量视觉眼 + 纯语言主脑 · 推荐）", "dual")
        self.brain_mode_combo.addItem("单多模态全包（仅用主脑直接看图，省去双份 Key）", "single_multimodal")
        cur_brain_mode = str(cfg.get("brain_mode") or "dual").strip().lower()
        bm_idx = self.brain_mode_combo.findData(cur_brain_mode)
        if bm_idx >= 0:
            self.brain_mode_combo.setCurrentIndex(bm_idx)

        self.sync_vision_to_chat_btn = QPushButton("⇄ 交换主脑/视觉眼")
        self.sync_vision_to_chat_btn.setToolTip("一键互换主脑与视觉眼的 Base URL / 模型名 / Key，切回时再点一次即可恢复")

        def _swap_chat_and_vision() -> None:
            c_base = self.base_url_edit.text().strip()
            c_model = self.model_combo.currentText().strip()
            c_key = self.chat_key_edit.text().strip()

            v_base = self.vision_base_edit.text().strip()
            v_model = self.vision_model_combo.currentText().strip()
            v_key = self.vision_key_edit.text().strip()

            self.base_url_edit.setText(v_base)
            self.model_combo.setCurrentText(v_model)
            self.chat_key_edit.setText(v_key)

            self.vision_base_edit.setText(c_base)
            self.vision_model_combo.setCurrentText(c_model)
            self.vision_key_edit.setText(c_key)

        self.sync_vision_to_chat_btn.clicked.connect(_swap_chat_and_vision)
        brain_mode_row = QHBoxLayout()
        brain_mode_row.addWidget(self.brain_mode_combo, 1)
        brain_mode_row.addWidget(self.sync_vision_to_chat_btn)

        self.provider_preset_combo = QComboBox()
        self.provider_preset_combo.addItem("选择服务商预设（自动填 Base URL）...", "")
        self.provider_preset_combo.addItem(
            "Google Vertex AI (港区/赠金直连 · 服务账号 JSON / ADC / Key)",
            "https://aiplatform.googleapis.com/v1/publishers/google/models",
        )
        self.provider_preset_combo.addItem(
            "Google Vertex AI (指定项目端点模板)",
            "https://aiplatform.googleapis.com/v1/projects/你的PROJECT_ID/locations/global/publishers/google/models",
        )
        self.provider_preset_combo.addItem(
            "Google AI Studio (OpenAI 兼容)",
            "https://generativelanguage.googleapis.com/v1beta/openai",
        )
        self.provider_preset_combo.addItem("DeepSeek (api.deepseek.com)", "https://api.deepseek.com/v1")
        self.provider_preset_combo.addItem("智谱 GLM (open.bigmodel.cn)", "https://open.bigmodel.cn/api/paas/v4")
        self.provider_preset_combo.addItem("通义千问 DashScope", "https://dashscope.aliyuncs.com/compatible-mode/v1")
        self.provider_preset_combo.addItem("硅基流动 SiliconFlow", "https://api.siliconflow.cn/v1")
        self.provider_preset_combo.addItem("月之暗面 Kimi (Moonshot)", "https://api.moonshot.cn/v1")
        self.provider_preset_combo.addItem("OpenRouter", "https://openrouter.ai/api/v1")
        self.provider_preset_combo.addItem("本地 Ollama (11434)", "http://127.0.0.1:11434/v1")
        self.provider_preset_combo.addItem("本地 LM Studio (1234)", "http://127.0.0.1:1234/v1")

        self.base_url_edit = QLineEdit(str(chat.get("base_url", "")))
        self.provider_preset_combo.currentIndexChanged.connect(
            lambda _idx: (
                self.base_url_edit.setText(self.provider_preset_combo.currentData())
                if self.provider_preset_combo.currentData()
                else None
            )
        )
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        cur_model = str(chat.get("model", "deepseek-flash")).strip() or "deepseek-flash"
        items = list(MODEL_PRESETS)
        if cur_model not in items:
            items.insert(0, cur_model)
        self.model_combo.addItems(items)
        self.model_combo.setCurrentText(cur_model)

        self.fetch_models_btn = QPushButton("🔄 拉取")
        self.fetch_models_btn.setToolTip("从当前主脑 Base URL 自动拉取可用模型列表")
        self.fetch_models_btn.clicked.connect(
            lambda: self._fetch_models_into(
                self.base_url_edit, self.chat_key_edit, self.model_combo, self.fetch_models_btn, "主脑"
            )
        )
        model_row = QHBoxLayout()
        model_row.addWidget(self.model_combo, 1)
        model_row.addWidget(self.fetch_models_btn)

        self.chat_key_edit = QLineEdit(str(secrets.get("chat_api_key", "")))
        self.chat_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.chat_key_edit.setPlaceholderText("API Key、Vertex 服务账号 .json 路径或填 ADC")
        self.pick_chat_json_btn = QPushButton("📄 JSON")
        self.pick_chat_json_btn.setToolTip("选择 Google Vertex AI 服务账号 .json 凭据文件（自动刷新令牌、免手动配 PROJECT_ID）")
        self.pick_chat_json_btn.clicked.connect(lambda: self._pick_google_cred_json(self.chat_key_edit))
        self.test_chat_btn = QPushButton("⚡ 测试")
        self.test_chat_btn.setToolTip("测试当前主脑 Base URL、模型名与 API Key / JSON 凭据是否连通")
        self.test_chat_btn.clicked.connect(
            lambda: self._test_llm_connection(
                self.base_url_edit, self.model_combo, self.chat_key_edit, self.test_chat_btn, "主脑"
            )
        )
        chat_key_row = QHBoxLayout()
        chat_key_row.addWidget(self.chat_key_edit, 1)
        chat_key_row.addWidget(self.pick_chat_json_btn)
        chat_key_row.addWidget(self.test_chat_btn)

        self.vision_enabled_cb = QCheckBox("启用独立轻量视觉眼（仅在关键帧变化或按抓屏热键时按需看图）")
        self.vision_enabled_cb.setChecked(bool(vision.get("enabled", False)))

        self.vision_base_edit = QLineEdit(
            str(vision.get("base_url") or "https://open.bigmodel.cn/api/paas/v4")
        )
        self.vision_model_combo = QComboBox()
        self.vision_model_combo.setEditable(True)
        self.vision_model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        cur_v_model = str(vision.get("model") or "glm-4v-flash").strip() or "glm-4v-flash"
        v_items = list(VISION_MODEL_PRESETS)
        if cur_v_model not in v_items:
            v_items.insert(0, cur_v_model)
        self.vision_model_combo.addItems(v_items)
        self.vision_model_combo.setCurrentText(cur_v_model)

        self.fetch_vision_btn = QPushButton("🔄 拉取")
        self.fetch_vision_btn.setToolTip("从当前视觉眼 Base URL 自动拉取可用模型列表")
        self.fetch_vision_btn.clicked.connect(
            lambda: self._fetch_models_into(
                self.vision_base_edit,
                self.vision_key_edit,
                self.vision_model_combo,
                self.fetch_vision_btn,
                "视觉眼",
            )
        )
        v_model_row = QHBoxLayout()
        v_model_row.addWidget(self.vision_model_combo, 1)
        v_model_row.addWidget(self.fetch_vision_btn)

        self.vision_key_edit = QLineEdit(str(secrets.get("vision_api_key", "")))
        self.vision_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.vision_key_edit.setPlaceholderText("视觉接口密钥、Vertex 服务账号 .json 路径或填 ADC")
        self.pick_vision_json_btn = QPushButton("📄 JSON")
        self.pick_vision_json_btn.setToolTip("选择 Google Vertex AI 服务账号 .json 凭据文件")
        self.pick_vision_json_btn.clicked.connect(lambda: self._pick_google_cred_json(self.vision_key_edit))
        self.test_vision_btn = QPushButton("⚡ 测试")
        self.test_vision_btn.setToolTip("测试当前视觉眼 Base URL、模型名与 API Key / JSON 凭据是否连通")
        self.test_vision_btn.clicked.connect(
            lambda: self._test_llm_connection(
                self.vision_base_edit, self.vision_model_combo, self.vision_key_edit, self.test_vision_btn, "视觉眼"
            )
        )
        vision_key_row = QHBoxLayout()
        vision_key_row.addWidget(self.vision_key_edit, 1)
        vision_key_row.addWidget(self.pick_vision_json_btn)
        vision_key_row.addWidget(self.test_vision_btn)

        self.vision_detail_combo = QComboBox()
        self.vision_detail_combo.addItem("低分辨率控费模式 (low · 推荐)", "low")
        self.vision_detail_combo.addItem("高细节模式 (high)", "high")
        self.vision_detail_combo.addItem("自动 (auto)", "auto")
        cur_detail = str(vision.get("detail", "low"))
        d_idx = self.vision_detail_combo.findData(cur_detail)
        if d_idx >= 0:
            self.vision_detail_combo.setCurrentIndex(d_idx)

        vision_sep = QLabel(" ")
        form_llm.addRow("配置档案：", profile_row)
        form_llm.addRow("大脑架构模式：", brain_mode_row)
        form_llm.addRow("服务商预设：", self.provider_preset_combo)
        form_llm.addRow("主脑 Base URL：", self.base_url_edit)
        form_llm.addRow("主脑模型名：", model_row)
        form_llm.addRow("主脑 API Key：", chat_key_row)
        form_llm.addRow("", vision_sep)
        form_llm.addRow("", self.vision_enabled_cb)
        form_llm.addRow("视觉眼 Base URL：", self.vision_base_edit)
        form_llm.addRow("视觉眼模型名：", v_model_row)
        form_llm.addRow("视觉眼 API Key：", vision_key_row)
        form_llm.addRow("看图清晰度：", self.vision_detail_combo)

        def _sync_llm_visibility() -> None:
            is_dual = (self.brain_mode_combo.currentData() or "dual") != "single_multimodal"
            show_vis = is_dual and self.vision_enabled_cb.isChecked()
            form_llm.setRowVisible(vision_sep, is_dual)
            form_llm.setRowVisible(self.vision_enabled_cb, is_dual)
            form_llm.setRowVisible(self.vision_base_edit, show_vis)
            form_llm.setRowVisible(v_model_row, show_vis)
            form_llm.setRowVisible(vision_key_row, show_vis)
            form_llm.setRowVisible(self.vision_detail_combo, (not is_dual) or show_vis)

        self.brain_mode_combo.currentIndexChanged.connect(lambda _i: _sync_llm_visibility())
        self.vision_enabled_cb.toggled.connect(lambda _c: _sync_llm_visibility())
        _sync_llm_visibility()
        tabs.addTab(tab_llm, "大脑与视觉")

        # --- Tab 2: 语音与外观 ---
        tab_av = QWidget()
        form_av = QFormLayout(tab_av)

        self.tts_enabled_cb = QCheckBox("开启语音朗读（云服务器优先，未连自动回退 Edge-TTS）")
        self.tts_enabled_cb.setChecked(bool(tts.get("enabled", True)))
        self.colab_auto_shutdown_cb = QCheckBox("退出桌宠时自动释放云服务器 GPU（如 Colab 省算力额度，45 秒内重开可撤销）")
        self.colab_auto_shutdown_cb.setChecked(bool(tts.get("colab_auto_shutdown", True)))
        self.colab_tts_edit = QLineEdit(str(tts.get("colab_endpoint", "")))
        self.colab_tts_edit.setPlaceholderText("选填：https://your-cloud-server/tts")
        self.stt_engine_combo = QComboBox()
        self.stt_engine_combo.addItem("本机 CPU 离线（0 显存 · 推荐）", "local")
        self.stt_engine_combo.addItem("云端 STT 接口（免下载模型，如硅基流动免费）", "cloud")
        cur_stt_engine = str(stt.get("engine", "local")).strip().lower()
        if cur_stt_engine not in ("local", "cloud"):
            cur_stt_engine = "local"
        s_idx = self.stt_engine_combo.findData(cur_stt_engine)
        if s_idx >= 0:
            self.stt_engine_combo.setCurrentIndex(s_idx)

        self.stt_model_combo = QComboBox()
        self.stt_model_combo.addItem("SenseVoiceSmall（中文长句推荐 · 极速 0 显存）", "sensevoice")
        self.stt_model_combo.addItem("Whisper small（备用多语种，0 显存）", "small")
        self.stt_model_combo.addItem("Whisper base（轻量备用，0 显存）", "base")
        self.stt_model_combo.addItem("Whisper medium（备用高精度 · 较慢）", "medium")
        cur_local_model = str(stt.get("local_model", "sensevoice")).strip() or "sensevoice"
        m_idx = self.stt_model_combo.findData(cur_local_model)
        if m_idx >= 0:
            self.stt_model_combo.setCurrentIndex(m_idx)

        self.dl_stt_btn = QPushButton("⬇️ 下载/检查模型")
        self.dl_stt_btn.setToolTip("检查本机 SenseVoiceSmall 模型是否就绪，缺失时自动通过国内镜像一键下载")

        def _download_sensevoice_model() -> None:
            proj_root = Path(__file__).resolve().parent.parent
            model_dir = proj_root / "models" / "sensevoice"
            force = False
            if (model_dir / "model.int8.onnx").exists() and (model_dir / "tokens.txt").exists():
                ans = QMessageBox.question(
                    self,
                    "本机语音模型已就绪",
                    f"SenseVoiceSmall 模型已存在于：\n{model_dir}\n\n是否仍要重新下载覆盖？",
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
                force = True

            dl_dlg = QDialog(self)
            dl_dlg.setWindowTitle("下载本机语音识别模型（SenseVoiceSmall）")
            dl_dlg.resize(560, 300)
            v = QVBoxLayout(dl_dlg)
            status_lbl = QLabel("正在连接国内镜像下载 SenseVoiceSmall INT8（约 220 MB），下载失败会自动切换备用源...")
            status_lbl.setWordWrap(True)
            log_box = QPlainTextEdit(dl_dlg)
            log_box.setReadOnly(True)
            close_btn = QPushButton("取消 / 关闭")
            v.addWidget(status_lbl)
            v.addWidget(log_box, 1)
            v.addWidget(close_btn)

            proc = QProcess(dl_dlg)
            script = str(proj_root / "tools" / "download_sensevoice.py")
            args = [script] + (["--force"] if force else [])

            def _append_out() -> None:
                raw = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace")
                if raw:
                    log_box.appendPlainText(raw.rstrip())

            def _append_err() -> None:
                raw = bytes(proc.readAllStandardError()).decode("utf-8", errors="replace")
                if raw:
                    log_box.appendPlainText(raw.rstrip())

            def _on_done(code: int, _status: Any) -> None:
                if code == 0:
                    status_lbl.setText("✅ SenseVoiceSmall 模型已就绪，现在可以直接使用本机离线语音识别了！")
                    close_btn.setText("完成")
                else:
                    status_lbl.setText("❌ 下载未完成，可查看下方日志，或先切到「云端 STT 接口」免下载使用。")
                    close_btn.setText("关闭")

            proc.readyReadStandardOutput.connect(_append_out)
            proc.readyReadStandardError.connect(_append_err)
            proc.finished.connect(_on_done)
            close_btn.clicked.connect(
                lambda: (
                    proc.kill() if proc.state() != QProcess.ProcessState.NotRunning else None,
                    dl_dlg.accept(),
                )
            )
            proc.start(sys.executable, args)
            dl_dlg.exec()

        self.dl_stt_btn.clicked.connect(_download_sensevoice_model)
        stt_model_row = QHBoxLayout()
        stt_model_row.addWidget(self.stt_model_combo, 1)
        stt_model_row.addWidget(self.dl_stt_btn)

        self.cloud_stt_url_edit = QLineEdit(str(stt.get("cloud_base_url", "")))
        self.cloud_stt_url_edit.setPlaceholderText("例如：https://api.siliconflow.cn/v1")
        self.cloud_stt_model_edit = QLineEdit(str(stt.get("cloud_model", "FunAudioLLM/SenseVoiceSmall")))
        self.cloud_stt_key_edit = QLineEdit(str(secrets.get("stt_api_key", "")))
        self.cloud_stt_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.cloud_stt_key_edit.setPlaceholderText("与主脑同平台可留空自动复用")
        self.fill_sf_stt_btn = QPushButton("填硅基流动免费")
        self.fill_sf_stt_btn.setToolTip("一键填入硅基流动免费的 FunAudioLLM/SenseVoiceSmall 云端 STT")
        self.fill_sf_stt_btn.clicked.connect(
            lambda: (
                self.cloud_stt_url_edit.setText("https://api.siliconflow.cn/v1"),
                self.cloud_stt_model_edit.setText("FunAudioLLM/SenseVoiceSmall"),
                self.stt_engine_combo.setCurrentIndex(max(0, self.stt_engine_combo.findData("cloud"))),
            )
        )
        cloud_stt_url_row = QHBoxLayout()
        cloud_stt_url_row.addWidget(self.cloud_stt_url_edit, 1)
        cloud_stt_url_row.addWidget(self.fill_sf_stt_btn)
        cloud_stt_mk_row = QHBoxLayout()
        cloud_stt_mk_row.addWidget(self.cloud_stt_model_edit, 1)
        cloud_stt_mk_row.addWidget(self.cloud_stt_key_edit, 1)

        self.mic_combo = QComboBox()
        self.mic_combo.addItem("系统默认麦克风", "")
        cur_mic = str(stt.get("input_device", "")).strip()
        seen_mics = {""}
        for _, label in list_input_devices():
            if label not in seen_mics:
                self.mic_combo.addItem(label, label)
                seen_mics.add(label)
        if cur_mic and cur_mic not in seen_mics:
            self.mic_combo.addItem(f"{cur_mic}（当前未连接）", cur_mic)
        mic_idx = self.mic_combo.findData(cur_mic)
        if mic_idx >= 0:
            self.mic_combo.setCurrentIndex(mic_idx)

        self.colab_token_edit = QLineEdit(str(secrets.get("colab_token", "")))
        self.colab_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.colab_token_edit.setPlaceholderText("仅云服务器端点开启鉴权时填写")

        raw_hw = stt.get("hotword_replacements")
        hw_pairs = (
            ", ".join(f"{k}={v}" for k, v in raw_hw.items())
            if isinstance(raw_hw, dict)
            else "妈猫=猫猫, 妈么=猫猫, 寐寐=猫猫, 捉虫=桌宠, 三角州=三角洲"
        )
        self.hotword_edit = QLineEdit(hw_pairs)
        self.hotword_edit.setPlaceholderText("格式：错词=正词，逗号分隔（例：妈猫=猫猫, 捉虫=桌宠）")

        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(int(float(tts.get("volume", 0.85)) * 100))

        cur_scale_pct = int(round(float(window_cfg.get("scale", 0.65)) * 100))
        cur_scale_pct = max(int(SCALE_MIN * 100), min(int(SCALE_MAX * 100), cur_scale_pct))
        self.scale_slider = QSlider(Qt.Orientation.Horizontal)
        self.scale_slider.setRange(int(SCALE_MIN * 100), int(SCALE_MAX * 100))
        self.scale_slider.setValue(cur_scale_pct)
        self.scale_pct_label = QLabel(f"{cur_scale_pct}%")
        self.scale_pct_label.setMinimumWidth(42)
        self.scale_slider.valueChanged.connect(lambda v: self.scale_pct_label.setText(f"{v}%"))
        scale_row = QHBoxLayout()
        scale_row.addWidget(self.scale_slider)
        scale_row.addWidget(self.scale_pct_label)

        self.rotate_every_spin = QSpinBox()
        self.rotate_every_spin.setRange(0, 10)
        self.rotate_every_spin.setValue(int(anim_cfg.get("idle_rotate_every", 2)))
        self.rotate_every_spin.setToolTip("每播放 N 轮常驻待机动画后，自动插播 1 遍轮换动作（0 = 仅播待机）")

        self.bubble_sec_spin = QDoubleSpinBox()
        self.bubble_sec_spin.setRange(3.0, 30.0)
        self.bubble_sec_spin.setSingleStep(1.0)
        self.bubble_sec_spin.setDecimals(1)
        self.bubble_sec_spin.setValue(float(window_cfg.get("bubble_min_sec", 8.0)))
        self.bubble_sec_spin.setToolTip("猫猫说话气泡最短停留秒数（朗读期间自动暂停倒计时）")

        self.tts_provider_combo = QComboBox()
        self.tts_provider_combo.addItem("自动（云服务器优先，未连回退 Edge-TTS）", "auto")
        self.tts_provider_combo.addItem("云服务器在线语音端点", "colab")
        self.tts_provider_combo.addItem("OpenAI 兼容 /v1/audio/speech（本地或第三方）", "openai_compat")
        self.tts_provider_combo.addItem("仅 Edge-TTS（零显存离线兜底）", "edge")
        cur_tts_provider = str(tts.get("provider") or "auto").strip().lower()
        tp_idx = self.tts_provider_combo.findData(cur_tts_provider)
        if tp_idx >= 0:
            self.tts_provider_combo.setCurrentIndex(tp_idx)

        self.tts_custom_url_edit = QLineEdit(str(tts.get("custom_base_url", "")))
        self.tts_custom_url_edit.setPlaceholderText("例如：http://127.0.0.1:9880/v1 或 https://api.openai.com/v1")
        self.tts_custom_key_edit = QLineEdit(str(secrets.get("tts_api_key", "")))
        self.tts_custom_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.tts_custom_key_edit.setPlaceholderText("本地无鉴权可留空")
        self.tts_custom_model_edit = QLineEdit(str(tts.get("custom_model", "tts-1")))
        self.tts_custom_model_edit.setPlaceholderText("Model（如 tts-1）")
        self.tts_custom_voice_edit = QLineEdit(str(tts.get("custom_voice", "alloy")))
        self.tts_custom_voice_edit.setPlaceholderText("Voice（如 alloy）")

        self.colab_guide_btn = QPushButton("📖 打开云服务器语音部署教程")
        self.colab_guide_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(
                QUrl.fromLocalFile(str((Path(__file__).resolve().parent.parent / "docs" / "cloud_voice_guide.md")))
            )
        )

        self._preview_tts_engine: TTSEngine | None = None
        self._preview_tts_state: tuple[dict[str, Any], dict[str, str]] = ({"tts": {}}, {})
        self.test_tts_btn = QPushButton("🔊 试听一句")
        self.test_tts_btn.setToolTip("按当前所选 TTS 引擎与参数立即合成并播放测试语音")

        def _preview_tts() -> None:
            proj_root = Path(__file__).resolve().parent.parent
            tmp_cfg = {
                "tts": {
                    "enabled": True,
                    "provider": self.tts_provider_combo.currentData() or "auto",
                    "colab_endpoint": self.colab_tts_edit.text().strip(),
                    "colab_timeout_sec": 25.0,
                    "custom_base_url": self.tts_custom_url_edit.text().strip(),
                    "custom_model": self.tts_custom_model_edit.text().strip() or "tts-1",
                    "custom_voice": self.tts_custom_voice_edit.text().strip() or "alloy",
                    "custom_timeout_sec": 25.0,
                    "fallback_edge_voice": str(tts.get("fallback_edge_voice") or "zh-CN-XiaoyiNeural"),
                    "fallback_edge_rate": str(tts.get("fallback_edge_rate") or "+5%"),
                    "volume": round(self.volume_slider.value() / 100.0, 2),
                }
            }
            tmp_sec = {
                "colab_token": self.colab_token_edit.text().strip(),
                "tts_api_key": self.tts_custom_key_edit.text().strip(),
            }
            self._preview_tts_state = (tmp_cfg, tmp_sec)
            self.test_tts_btn.setEnabled(False)
            self.test_tts_btn.setText("🔊 合成中...")

            def _reset_btn() -> None:
                self.test_tts_btn.setText("🔊 试听一句")
                self.test_tts_btn.setEnabled(True)

            if self._preview_tts_engine is None:
                eng = TTSEngine(
                    proj_root / "assets" / "phrase_cache",
                    proj_root / "data" / "temp_audio",
                    lambda: self._preview_tts_state,
                    parent=self,
                )
                eng.speaking_started.connect(lambda: self.test_tts_btn.setText("🔊 播放中..."))
                eng.speaking_finished.connect(_reset_btn)
                eng.tts_notice.connect(lambda m: (_reset_btn(), QMessageBox.warning(self, "语音试听提示", m)))
                self._preview_tts_engine = eng
            else:
                self._preview_tts_engine.stop()

            QTimer.singleShot(15000, _reset_btn)
            self._preview_tts_engine.speak("你好呀，语音测试正常！", "开心")

        self.test_tts_btn.clicked.connect(_preview_tts)
        tts_provider_row = QHBoxLayout()
        tts_provider_row.addWidget(self.tts_provider_combo, 1)
        tts_provider_row.addWidget(self.test_tts_btn)

        tts_mv_row = QHBoxLayout()
        tts_mv_row.addWidget(self.tts_custom_model_edit, 1)
        tts_mv_row.addWidget(self.tts_custom_voice_edit, 1)

        form_av.addRow("", self.tts_enabled_cb)
        form_av.addRow("TTS 语音引擎：", tts_provider_row)
        form_av.addRow("", self.colab_auto_shutdown_cb)
        form_av.addRow("云服务器定制语音 TTS：", self.colab_tts_edit)
        form_av.addRow("云服务器 Token（选填）：", self.colab_token_edit)
        form_av.addRow("", self.colab_guide_btn)
        form_av.addRow("自定义 TTS Base URL：", self.tts_custom_url_edit)
        form_av.addRow("自定义 TTS API Key：", self.tts_custom_key_edit)
        form_av.addRow("Model / Voice：", tts_mv_row)
        form_av.addRow("朗读音量：", self.volume_slider)
        form_av.addRow("语音识别方式（STT）：", self.stt_engine_combo)
        form_av.addRow("本机识别模型：", stt_model_row)
        form_av.addRow("云端 STT Base URL：", cloud_stt_url_row)
        form_av.addRow("云端 STT Model / Key：", cloud_stt_mk_row)
        form_av.addRow("麦克风设备：", self.mic_combo)
        form_av.addRow("语音纠错词表：", self.hotword_edit)
        form_av.addRow("桌宠大小：", scale_row)
        form_av.addRow("待机轮换间隔(轮)：", self.rotate_every_spin)
        form_av.addRow("气泡最短停留(秒)：", self.bubble_sec_spin)

        def _sync_av_visibility() -> None:
            tts_on = self.tts_enabled_cb.isChecked()
            tts_p = self.tts_provider_combo.currentData() or "auto"
            show_colab = tts_on and tts_p in ("auto", "colab")
            show_custom = tts_on and tts_p == "openai_compat"
            form_av.setRowVisible(tts_provider_row, tts_on)
            form_av.setRowVisible(self.volume_slider, tts_on)
            form_av.setRowVisible(self.colab_auto_shutdown_cb, show_colab)
            form_av.setRowVisible(self.colab_tts_edit, show_colab)
            form_av.setRowVisible(self.colab_token_edit, show_colab)
            form_av.setRowVisible(self.colab_guide_btn, show_colab)
            form_av.setRowVisible(self.tts_custom_url_edit, show_custom)
            form_av.setRowVisible(self.tts_custom_key_edit, show_custom)
            form_av.setRowVisible(tts_mv_row, show_custom)

            stt_e = self.stt_engine_combo.currentData() or "local"
            form_av.setRowVisible(stt_model_row, stt_e == "local")
            form_av.setRowVisible(cloud_stt_url_row, stt_e == "cloud")
            form_av.setRowVisible(cloud_stt_mk_row, stt_e == "cloud")

        self.tts_enabled_cb.toggled.connect(lambda _c: _sync_av_visibility())
        self.tts_provider_combo.currentIndexChanged.connect(lambda _i: _sync_av_visibility())
        self.stt_engine_combo.currentIndexChanged.connect(lambda _i: _sync_av_visibility())
        _sync_av_visibility()
        tabs.addTab(tab_av, "语音与外观")

        # --- Tab 3: 陪看与热键 ---
        tab_watch = QWidget()
        form_watch = QFormLayout(tab_watch)

        self.mode_combo = QComboBox()
        for m in MODES:
            self.mode_combo.addItem(MODE_LABELS[m], m)
        cur_mode = proactive.get("mode", "balanced")
        idx = self.mode_combo.findData(cur_mode)
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)

        self.watch_audio_cb = QCheckBox("陪看默认开启 WASAPI 系统声音听台词")
        self.watch_audio_cb.setChecked(bool(watch.get("audio_enabled", True)))
        self.watch_direct_cb = QCheckBox("陪看启用多帧连环画直出吐槽（去传话筒 · 更准更省 API，推荐）")
        self.watch_direct_cb.setChecked(bool(watch.get("direct_multiframe", True)))

        self.frame_interval_spin = QDoubleSpinBox()
        self.frame_interval_spin.setRange(1.2, 10.0)
        self.frame_interval_spin.setSingleStep(0.5)
        self.frame_interval_spin.setValue(float(watch.get("frame_interval_sec", 2.5)))

        self.vision_interval_spin = QDoubleSpinBox()
        self.vision_interval_spin.setRange(4.0, 30.0)
        self.vision_interval_spin.setSingleStep(1.0)
        self.vision_interval_spin.setDecimals(1)
        self.vision_interval_spin.setValue(float(watch.get("vision_interval_sec", 10.0)))
        self.vision_interval_spin.setToolTip("画面有变化时后台悄悄看图的周期，不会每次都说话")

        self.scene_phash_spin = QSpinBox()
        self.scene_phash_spin.setRange(10, 32)
        self.scene_phash_spin.setValue(int(watch.get("scene_change_phash", 18)))
        self.scene_phash_spin.setToolTip("画面剧烈切镜超过此值会提前看一眼，越小越敏感（默认 18）")

        self.bal_cool_spin = QSpinBox()
        self.bal_cool_spin.setRange(15, 300)
        self.bal_cool_spin.setValue(int(watch.get("balanced_cooldown_sec", 90)))
        self.bal_cool_spin.setToolTip("克制陪伴档每次说完闭嘴后的最少安静间隔（秒），平淡片段还会自动跳过")

        self.talk_cool_spin = QSpinBox()
        self.talk_cool_spin.setRange(8, 120)
        self.talk_cool_spin.setValue(int(watch.get("talkative_cooldown_sec", 20)))
        self.talk_cool_spin.setToolTip("话痨解说档每次说完闭嘴后的最少安静间隔（秒）")

        self.privacy_kw_edit = QLineEdit("，".join(watch.get("privacy_keywords", [])))
        self.privacy_kw_edit.setToolTip("窗口标题包含任意关键词时自动暂停陪看截屏与收音，支持中英文逗号分隔")

        self.ptt_key_edit = QLineEdit(str(hotkeys.get("ptt_key", "F8")))
        self.ptt_key_edit.setToolTip("支持 F1~F24、RightAlt、ScrollLock、Pause、单字母或鼠标侧键映射键")
        self.cap_key_edit = QLineEdit(str(hotkeys.get("capture_key", "F9")))
        self.cap_key_edit.setToolTip("支持 F1~F24、RightAlt、ScrollLock、Pause、单字母或鼠标侧键映射键")
        self.hold_spin = QDoubleSpinBox()
        self.hold_spin.setRange(0.15, 1.5)
        self.hold_spin.setSingleStep(0.05)
        self.hold_spin.setValue(float(hotkeys.get("min_hold_sec", 0.3)))

        self.ext_mem_cb = QCheckBox("挂载外部共享记忆目录（默认使用项目内 data/memory/）")
        self.ext_mem_cb.setChecked(bool(memory_cfg.get("use_external_shared_dir", False)))
        self.ext_mem_edit = QLineEdit(str(memory_cfg.get("shared_dir", "data/memory")))
        self.ext_mem_edit.setPlaceholderText("例如：F:\\Antigravity\\global-memory-data（重启后生效）")
        self.ext_mem_edit.setEnabled(self.ext_mem_cb.isChecked())
        self.ext_mem_cb.toggled.connect(self.ext_mem_edit.setEnabled)

        self.game_hide_cb = QCheckBox("检测到全屏网游时自动隐身进托盘（0fps 零干扰）")
        self.game_hide_cb.setChecked(bool(games.get("auto_hide", True)))
        self.game_procs_edit = QPlainTextEdit("\n".join(games.get("processes", [])))
        self.game_procs_edit.setFixedHeight(72)

        self.custom_idle_min_spin = QSpinBox()
        self.custom_idle_min_spin.setRange(15, 3600)
        self.custom_idle_min_spin.setValue(int(proactive.get("custom_idle_min_sec", 180)))
        self.custom_idle_max_spin = QSpinBox()
        self.custom_idle_max_spin.setRange(30, 7200)
        self.custom_idle_max_spin.setValue(int(proactive.get("custom_idle_max_sec", 360)))
        custom_gap_row = QHBoxLayout()
        custom_gap_row.addWidget(QLabel("静置最短(秒):"))
        custom_gap_row.addWidget(self.custom_idle_min_spin)
        custom_gap_row.addWidget(QLabel("最长(秒):"))
        custom_gap_row.addWidget(self.custom_idle_max_spin)

        form_watch.addRow("主动陪伴档位：", self.mode_combo)
        form_watch.addRow("自定义静置间隔：", custom_gap_row)
        form_watch.addRow("克制档吐槽冷却(秒)：", self.bal_cool_spin)
        form_watch.addRow("话痨档吐槽冷却(秒)：", self.talk_cool_spin)
        form_watch.addRow("", self.watch_audio_cb)
        form_watch.addRow("", self.watch_direct_cb)
        form_watch.addRow("锁窗抽帧间隔(秒)：", self.frame_interval_spin)
        form_watch.addRow("常规看图间隔(秒)：", self.vision_interval_spin)
        form_watch.addRow("剧变触发灵敏度(pHash)：", self.scene_phash_spin)
        form_watch.addRow("隐私暂停标题词：", self.privacy_kw_edit)
        form_watch.addRow("按住说话热键：", self.ptt_key_edit)
        form_watch.addRow("抓屏提问热键：", self.cap_key_edit)
        form_watch.addRow("防误触最短按住(秒)：", self.hold_spin)
        form_watch.addRow("", self.ext_mem_cb)
        form_watch.addRow("外部记忆目录：", self.ext_mem_edit)
        form_watch.addRow("", self.game_hide_cb)
        form_watch.addRow("网游进程名单：", self.game_procs_edit)

        def _sync_watch_visibility() -> None:
            m = self.mode_combo.currentData() or "balanced"
            form_watch.setRowVisible(custom_gap_row, m == "custom")
            form_watch.setRowVisible(self.bal_cool_spin, m == "balanced")
            form_watch.setRowVisible(self.talk_cool_spin, m == "talkative")
            form_watch.setRowVisible(self.ext_mem_edit, self.ext_mem_cb.isChecked())
            form_watch.setRowVisible(self.game_procs_edit, self.game_hide_cb.isChecked())

        self.mode_combo.currentIndexChanged.connect(lambda _i: _sync_watch_visibility())
        self.ext_mem_cb.toggled.connect(lambda _c: _sync_watch_visibility())
        self.game_hide_cb.toggled.connect(lambda _c: _sync_watch_visibility())
        _sync_watch_visibility()
        tabs.addTab(tab_watch, "陪看与热键")

        # --- Tab 4: 角色与日记 ---
        tab_persona = QWidget()
        form_persona = QFormLayout(tab_persona)
        persona_cfg = cfg.get("persona", {}) if isinstance(cfg.get("persona"), dict) else {}

        self.pet_name_edit = QLineEdit(str(persona_cfg.get("pet_name", "猫猫")))
        self.user_callname_edit = QLineEdit(str(persona_cfg.get("user_callname", "")))
        self.user_callname_edit.setPlaceholderText("选填：希望桌宠怎么称呼你（留空则中性）")
        self.custom_soul_edit = QPlainTextEdit(str(persona_cfg.get("custom_soul_prompt", "")))
        self.custom_soul_edit.setFixedHeight(76)
        self.custom_soul_edit.setPlaceholderText("选填：自定义人设提示词（留空则使用默认 soul_anchor.md）")

        self.diary_mode_combo = QComboBox()
        self.diary_mode_combo.addItem("跟随记忆目录（默认）", "shared")
        self.diary_mode_combo.addItem("独立日记目录（自定义文件夹）", "custom_dir")
        self.diary_mode_combo.addItem("接入外部 Harness 日记文件（diary.json / .md）", "external_file")
        cur_d_mode = str(memory_cfg.get("diary_mode") or "shared").strip().lower()
        dm_idx = self.diary_mode_combo.findData(cur_d_mode)
        if dm_idx >= 0:
            self.diary_mode_combo.setCurrentIndex(dm_idx)

        self.diary_path_edit = QLineEdit(
            str(
                memory_cfg.get("diary_external_path")
                if cur_d_mode == "external_file"
                else memory_cfg.get("diary_dir", "data/diary")
            )
        )
        self.diary_path_edit.setPlaceholderText("选择独立日记目录，或外部 harness 的 diary.json / diary.md")
        self.diary_browse_btn = QPushButton("浏览...")

        def _browse_diary() -> None:
            mode = self.diary_mode_combo.currentData()
            if mode == "external_file":
                p, _ = QFileDialog.getOpenFileName(
                    self, "选择外部日记文件", str(Path.home()), "Diary Files (*.json *.md);;All Files (*)"
                )
            else:
                p = QFileDialog.getExistingDirectory(self, "选择日记存放目录", str(Path.home()))
            if p:
                self.diary_path_edit.setText(p)

        self.diary_browse_btn.clicked.connect(_browse_diary)
        diary_row = QHBoxLayout()
        diary_row.addWidget(self.diary_path_edit, 1)
        diary_row.addWidget(self.diary_browse_btn)

        self.open_diary_btn = QPushButton("📔 打开日记")
        self.open_diary_btn.setToolTip("用系统默认编辑器直接查看当前配置的相处日记文件")

        def _open_current_diary() -> None:
            proj_root = Path(__file__).resolve().parent.parent
            d_mode = self.diary_mode_combo.currentData() or "shared"
            raw_p = self.diary_path_edit.text().strip()
            if d_mode == "external_file" and raw_p:
                ep = Path(raw_p).expanduser()
                ep = ep if ep.is_absolute() else (proj_root / ep).resolve()
                target_md = ep if ep.suffix.lower() == ".md" else ep.with_suffix(".md")
            elif d_mode == "custom_dir" and raw_p:
                dp = Path(raw_p).expanduser()
                dp = dp if dp.is_absolute() else (proj_root / dp).resolve()
                target_md = dp / "diary.md"
            else:
                use_ext = self.ext_mem_cb.isChecked()
                raw_mem = self.ext_mem_edit.text().strip()
                if use_ext and raw_mem:
                    mp = Path(raw_mem).expanduser()
                    mp = mp if mp.is_absolute() else (proj_root / mp).resolve()
                else:
                    mp = (proj_root / "data" / "memory").resolve()
                target_md = mp / "diary.md"
            target_md.parent.mkdir(parents=True, exist_ok=True)
            if not target_md.exists():
                target_md.write_text("# 相处日记\n\n> 暂无记录，说「晚安」会自动写入。\n", encoding="utf-8")
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(target_md)))

        self.open_diary_btn.clicked.connect(_open_current_diary)
        diary_mode_row = QHBoxLayout()
        diary_mode_row.addWidget(self.diary_mode_combo, 1)
        diary_mode_row.addWidget(self.open_diary_btn)

        form_persona.addRow("桌宠名字：", self.pet_name_edit)
        form_persona.addRow("对你的称呼：", self.user_callname_edit)
        form_persona.addRow("自定义人设：", self.custom_soul_edit)
        form_persona.addRow("日记存储模式：", diary_mode_row)
        form_persona.addRow("日记路径：", diary_row)

        def _sync_diary_visibility() -> None:
            d_mode = self.diary_mode_combo.currentData() or "shared"
            form_persona.setRowVisible(diary_row, d_mode != "shared")
            if d_mode == "external_file":
                self.diary_path_edit.setPlaceholderText("选择外部 harness 的 diary.json 或 diary.md 文件")
            elif d_mode == "custom_dir":
                self.diary_path_edit.setPlaceholderText("选择独立日记存放文件夹（例如 D:\\MyDiary）")

        self.diary_mode_combo.currentIndexChanged.connect(lambda _i: _sync_diary_visibility())
        _sync_diary_visibility()
        tabs.addTab(tab_persona, "角色与日记")

        layout.addWidget(tabs)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.finished.connect(
            lambda _code: (
                self._preview_tts_engine.close() if self._preview_tts_engine is not None else None
            )
        )
        layout.addWidget(buttons)

    def apply_to(self, cfg: dict[str, Any], secrets: dict[str, str]) -> None:
        cfg["model_profiles"] = list(self._profiles)
        cfg["brain_mode"] = self.brain_mode_combo.currentData() or "dual"
        cfg["chat_model"]["base_url"] = self.base_url_edit.text().strip()
        cfg["chat_model"]["model"] = self.model_combo.currentText().strip() or "deepseek-flash"
        secrets["chat_api_key"] = self.chat_key_edit.text().strip()

        vis = cfg.setdefault("vision_model", {})
        vis["enabled"] = self.vision_enabled_cb.isChecked()
        vis["base_url"] = self.vision_base_edit.text().strip()
        vis["model"] = self.vision_model_combo.currentText().strip() or "glm-4v-flash"
        vis["detail"] = self.vision_detail_combo.currentData() or "low"
        secrets["vision_api_key"] = self.vision_key_edit.text().strip()
        secrets["colab_token"] = self.colab_token_edit.text().strip()

        cfg["tts"]["enabled"] = self.tts_enabled_cb.isChecked()
        cfg["tts"]["provider"] = self.tts_provider_combo.currentData() or "auto"
        cfg["tts"]["colab_auto_shutdown"] = self.colab_auto_shutdown_cb.isChecked()
        cfg["tts"]["custom_base_url"] = self.tts_custom_url_edit.text().strip()
        cfg["tts"]["custom_model"] = self.tts_custom_model_edit.text().strip() or "tts-1"
        cfg["tts"]["custom_voice"] = self.tts_custom_voice_edit.text().strip() or "alloy"
        secrets["tts_api_key"] = self.tts_custom_key_edit.text().strip()
        tts_url = self.colab_tts_edit.text().strip()
        if tts_url and not tts_url.rstrip("/").endswith("/tts"):
            tts_url = tts_url.rstrip("/") + "/tts"
        cfg["tts"]["colab_endpoint"] = tts_url
        if tts_url:
            cfg["tts"]["colab_timeout_sec"] = max(30.0, float(cfg["tts"].get("colab_timeout_sec", 30.0)))
        cfg["tts"]["volume"] = round(self.volume_slider.value() / 100.0, 2)
        cfg["stt"]["engine"] = self.stt_engine_combo.currentData()
        cfg["stt"]["local_model"] = self.stt_model_combo.currentData() or "sensevoice"
        cfg["stt"]["cloud_base_url"] = self.cloud_stt_url_edit.text().strip()
        cfg["stt"]["cloud_model"] = self.cloud_stt_model_edit.text().strip() or "FunAudioLLM/SenseVoiceSmall"
        secrets["stt_api_key"] = self.cloud_stt_key_edit.text().strip()
        cfg["stt"]["input_device"] = self.mic_combo.currentData() or ""
        cfg["stt"]["colab_endpoint"] = ""
        hw_map: dict[str, str] = {}
        raw_hw_text = self.hotword_edit.text().replace("，", ",").replace("＝", "=")
        for item in raw_hw_text.split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                k, v = k.strip(), v.strip()
                if k and v:
                    hw_map[k] = v
        cfg["stt"]["hotword_replacements"] = hw_map

        watch = cfg.setdefault("watch", {})
        watch["audio_enabled"] = self.watch_audio_cb.isChecked()
        watch["direct_multiframe"] = self.watch_direct_cb.isChecked()
        watch["frame_interval_sec"] = round(self.frame_interval_spin.value(), 1)
        watch["vision_interval_sec"] = round(self.vision_interval_spin.value(), 1)
        watch["scene_change_phash"] = int(self.scene_phash_spin.value())
        watch["balanced_cooldown_sec"] = int(self.bal_cool_spin.value())
        watch["talkative_cooldown_sec"] = int(self.talk_cool_spin.value())
        raw_kws = self.privacy_kw_edit.text().replace("，", ",")
        watch["privacy_keywords"] = [k.strip() for k in raw_kws.split(",") if k.strip()]

        cfg["hotkeys"]["ptt_key"] = normalize_key_name(self.ptt_key_edit.text(), "F8")
        cfg["hotkeys"]["capture_key"] = normalize_key_name(self.cap_key_edit.text(), "F9")
        cfg["hotkeys"]["min_hold_sec"] = round(self.hold_spin.value(), 2)
        mem = cfg.setdefault("memory", {})
        mem["use_external_shared_dir"] = self.ext_mem_cb.isChecked()
        ext_dir = self.ext_mem_edit.text().strip()
        if ext_dir:
            mem["shared_dir"] = ext_dir
        d_mode = self.diary_mode_combo.currentData() or "shared"
        mem["diary_mode"] = d_mode
        d_path = self.diary_path_edit.text().strip()
        if d_mode == "external_file":
            mem["diary_external_path"] = d_path
        elif d_mode == "custom_dir" and d_path:
            mem["diary_dir"] = d_path

        persona = cfg.setdefault("persona", {})
        persona["pet_name"] = self.pet_name_edit.text().strip() or "猫猫"
        persona["user_callname"] = self.user_callname_edit.text().strip()
        persona["custom_soul_prompt"] = self.custom_soul_edit.toPlainText().strip()

        cfg["proactive"]["mode"] = self.mode_combo.currentData()
        cfg["proactive"]["custom_idle_min_sec"] = int(self.custom_idle_min_spin.value())
        cfg["proactive"]["custom_idle_max_sec"] = max(
            int(self.custom_idle_min_spin.value()),
            int(self.custom_idle_max_spin.value()),
        )

        cfg["games"]["auto_hide"] = self.game_hide_cb.isChecked()
        procs = [line.strip() for line in self.game_procs_edit.toPlainText().splitlines() if line.strip()]
        cfg["games"]["processes"] = procs
        cfg.setdefault("window", {})["scale"] = round(self.scale_slider.value() / 100.0, 2)
        cfg.setdefault("window", {})["bubble_min_sec"] = round(self.bubble_sec_spin.value(), 1)
        cfg.setdefault("animation", {})["idle_rotate_every"] = self.rotate_every_spin.value()

    def _pick_google_cred_json(self, key_edit: QLineEdit) -> None:
        start_dir = str(Path(key_edit.text().strip()).parent) if key_edit.text().strip().lower().endswith(".json") else str(Path("data").resolve())
        p, _ = QFileDialog.getOpenFileName(
            self,
            "选择 Google Vertex AI 服务账号 / ADC 凭据 (.json)",
            start_dir if Path(start_dir).exists() else str(Path.home()),
            "JSON 凭据文件 (*.json);;所有文件 (*)",
        )
        if p:
            key_edit.setText(p)

    def _test_llm_connection(
        self,
        url_edit: QLineEdit,
        model_combo: QComboBox,
        key_edit: QLineEdit,
        btn: QPushButton,
        label: str,
    ) -> None:
        base_url = url_edit.text().strip().rstrip("/")
        model = model_combo.currentText().strip()
        api_key = key_edit.text().strip()
        if not base_url or not model:
            QMessageBox.warning(self, f"{label}连接测试", f"请先填好 {label} 的 Base URL 和模型名。")
            return
        btn.setEnabled(False)
        btn.setText("测试中...")
        res_q: queue.Queue[tuple[str, str]] = queue.Queue()

        def _worker() -> None:
            res_q.put(test_llm_endpoint(base_url, model, api_key, label=label))

        poll = QTimer(self)
        poll.setInterval(60)

        def _check() -> None:
            try:
                kind, msg = res_q.get_nowait()
            except queue.Empty:
                return
            poll.stop()
            btn.setText("⚡ 测试")
            btn.setEnabled(True)
            if not self.isVisible():
                return
            if kind == "info":
                QMessageBox.information(self, f"{label}连接测试", msg)
            else:
                QMessageBox.warning(self, f"{label}连接测试", msg)

        poll.timeout.connect(_check)
        poll.start()
        threading.Thread(target=_worker, daemon=True).start()

    def _fetch_models_into(
        self,
        url_edit: QLineEdit,
        key_edit: QLineEdit,
        combo: QComboBox,
        btn: QPushButton,
        label: str,
    ) -> None:
        base_url = url_edit.text().strip().rstrip("/")
        api_key = key_edit.text().strip()
        if not api_key and label == "视觉眼" and base_url == self.base_url_edit.text().strip().rstrip("/"):
            api_key = self.chat_key_edit.text().strip()
        if not base_url:
            QMessageBox.warning(self, "提示", f"请先填写{label} Base URL。")
            return
        if not api_key:
            QMessageBox.warning(self, "提示", f"请先填写{label} API Key，再拉取模型列表。")
            return
        btn.setEnabled(False)
        btn.setText("拉取中…")
        res_q: queue.Queue[tuple[str, Any]] = queue.Queue()

        def _worker() -> None:
            res_q.put(fetch_llm_models(base_url, api_key))

        poll = QTimer(self)
        poll.setInterval(60)

        def _check() -> None:
            try:
                kind, payload = res_q.get_nowait()
            except queue.Empty:
                return
            poll.stop()
            btn.setEnabled(True)
            btn.setText("🔄 拉取")
            if not self.isVisible():
                return
            if kind == "ok":
                cur = combo.currentText().strip()
                combo.clear()
                combo.addItems(payload)
                if cur in payload:
                    combo.setCurrentText(cur)
                else:
                    combo.setCurrentIndex(0)
                combo.showPopup()
            elif kind == "info":
                QMessageBox.information(self, "提示", str(payload))
            else:
                QMessageBox.warning(self, "拉取失败", str(payload))

        poll.timeout.connect(_check)
        poll.start()
        threading.Thread(target=_worker, daemon=True).start()


class PetWindow(QWidget):
    """Frameless transparent always-on-top desktop pet sprite window."""

    chat_open_requested = Signal()
    watch_toggle_requested = Signal()
    watch_switch_requested = Signal()
    settings_requested = Signal()
    reload_pools_requested = Signal()
    goodnight_requested = Signal()
    click_through_toggled = Signal(bool)
    mode_changed = Signal(str)
    quit_requested = Signal()
    position_or_scale_changed = Signal(int, int, float)
    poked = Signal(str, str)  # (emotion, line)

    def __init__(self, anim_pool: AnimationPool, scale: float = 0.65, base_height: int = 320) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.anim_pool = anim_pool
        self._base_height = max(120, int(base_height))
        self._scale = max(SCALE_MIN, min(SCALE_MAX, float(scale)))
        self._click_through = False
        self._watch_active = False
        self._watch_title = ""
        self._dragging = False
        self._drag_offset = QPoint()
        self._press_global = QPoint()
        self._moved_on_drag = False

        # Window-edge clinging mode state
        self._edge_snap_active = False
        self._edge_target_hwnd: int = 0
        self._edge_x_ratio: float = 0.78
        self._pre_edge_pos: tuple[int, int] | None = None
        self._own_pid = ctypes.windll.kernel32.GetCurrentProcessId()
        self._edge_timer = QTimer(self)
        self._edge_timer.setInterval(80)
        self._edge_timer.timeout.connect(self._tick_edge_snap)

        # Smooth desktop walking engine (60Hz constant-speed interpolation)
        self._walk_pos_x: float = 0.0
        self._walk_pos_y: float = 0.0
        self._walk_target: tuple[float, float] | None = None
        self._walk_speed_px_s: float = 190.0
        self._walk_on_arrived: Callable[[], None] | None = None
        self._walk_timer = QTimer(self)
        self._walk_timer.setInterval(16)
        self._walk_timer.timeout.connect(self._tick_walk)

        self.bubble = SpeechBubble()
        self.voice_bubble = SpeechBubble(
            bg_color=QColor(16, 30, 52, 222),
            border_color=QColor(112, 196, 255, 195),
            text_color="#E8F6FF",
            max_width=310,
            font_size=9,
        )
        self.bubble.hidden.connect(self.reposition_bubbles)
        self.anim_pool.frame_changed.connect(self._on_frame)
        self._update_window_size()

    def _normalized_draw_size(self, pm: QPixmap) -> tuple[int, int]:
        draw_h = max(60, int(round(self._base_height * self._scale)))
        if pm.isNull() or pm.height() <= 0:
            return max(40, int(round(draw_h * 0.635))), draw_h
        draw_w = max(40, int(round(draw_h * (pm.width() / pm.height()))))
        return draw_w, draw_h

    def _update_window_size(self) -> None:
        pm = self.anim_pool.current_pixmap()
        draw_w, draw_h = self._normalized_draw_size(pm)
        w = draw_w + 16
        h = draw_h + 20
        self.setFixedSize(w, h)
        self.update()
        self.reposition_bubbles()

    def set_scale(self, scale: float) -> None:
        old_bottom_cx = self.x() + self.width() // 2
        old_bottom_y = self.y() + self.height()
        self._scale = max(SCALE_MIN, min(SCALE_MAX, round(float(scale), 2)))
        self._update_window_size()
        new_x = old_bottom_cx - self.width() // 2
        new_y = old_bottom_y - self.height()
        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            new_x = max(avail.left(), min(new_x, avail.right() - self.width()))
            new_y = max(avail.top(), min(new_y, avail.bottom() - self.height()))
        self.move(new_x, new_y)
        self.reposition_bubbles()
        self.position_or_scale_changed.emit(self.x(), self.y(), self._scale)

    def set_click_through(self, enabled: bool) -> None:
        self._click_through = enabled
        hwnd = int(self.winId())
        user32 = ctypes.windll.user32
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if enabled:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT)
        else:
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, (ex_style | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT)
        self.click_through_toggled.emit(enabled)

    def is_click_through(self) -> bool:
        return self._click_through

    def set_watch_state(self, active: bool, title: str = "") -> None:
        self._watch_active = bool(active)
        self._watch_title = title

    def place_initial(self, x: int | None, y: int | None) -> None:
        screen = QApplication.primaryScreen()
        if x is None or y is None:
            if screen:
                avail = screen.availableGeometry()
                x = avail.right() - self.width() - 42
                y = avail.bottom() - self.height() - 28
            else:
                x, y = 1200, 600
        elif screen:
            avail = screen.availableGeometry()
            x = max(avail.left(), min(int(x), avail.right() - self.width()))
            y = max(avail.top(), min(int(y), avail.bottom() - self.height()))
        self.move(int(x), int(y))

    def reposition_bubbles(self) -> None:
        if self.bubble.isVisible():
            self.bubble.reposition(self)
        if self.voice_bubble.isVisible():
            self.voice_bubble.reposition(
                self,
                stack_above=self.bubble if self.bubble.isVisible() else None,
            )

    def show_bubble(self, text: str, duration_ms: int = 5500) -> None:
        if not self.isVisible():
            return
        self.bubble.show_message(text, self, duration_ms=duration_ms)
        if self.voice_bubble.isVisible():
            self.voice_bubble.reposition(self, stack_above=self.bubble)
            self.voice_bubble.raise_()

    def show_voice_bubble(self, text: str, duration_ms: int = 0) -> None:
        if not self.isVisible():
            return
        stack = self.bubble if self.bubble.isVisible() else None
        self.voice_bubble.show_message(text, self, duration_ms=duration_ms, stack_above=stack)

    def hide_voice_bubble(self) -> None:
        self.voice_bubble.hide_now()

    def hide_pet(self) -> None:
        self._edge_timer.stop()
        self.stop_walking()
        self.anim_pool.set_zero_fps_paused(True)
        self.bubble.hide_now()
        self.voice_bubble.hide_now()
        self.hide()

    def show_pet(self) -> None:
        self.show()
        self.raise_()
        self.anim_pool.set_zero_fps_paused(False)
        if self._edge_snap_active:
            self._edge_timer.start()

    def _get_window_rect_logical(self, hwnd: int) -> tuple[int, int, int, int] | None:
        user32 = ctypes.windll.user32
        if not hwnd or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return None
        rect = _WinRect()
        DWMWA_EXTENDED_FRAME_BOUNDS = 9
        ok = False
        try:
            hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(DWMWA_EXTENDED_FRAME_BOUNDS),
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
            ok = hr == 0
        except Exception:
            ok = False
        if not ok:
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
        if rect.right - rect.left < 220 or rect.bottom - rect.top < 140:
            return None
        screen = QApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen and screen.devicePixelRatio() > 0 else 1.0
        return (
            int(round(rect.left / dpr)),
            int(round(rect.top / dpr)),
            int(round(rect.right / dpr)),
            int(round(rect.bottom / dpr)),
        )

    def _iter_visible_edge_windows(self) -> list[tuple[int, tuple[int, int, int, int]]]:
        """Enumerate top-level visible windows in Z-order (front to back) eligible for edge-clinging."""
        user32 = ctypes.windll.user32
        results: list[tuple[int, tuple[int, int, int, int]]] = []
        own_pid = int(self._own_pid)
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd: int, _lparam: int) -> bool:
            if not hwnd or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == own_pid:
                return True
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls_buf, 128)
            if cls_buf.value in _EDGE_IGNORE_CLASSES:
                return True
            rect = self._get_window_rect_logical(hwnd)
            if rect is None:
                return True
            _l, top, _r, _b = rect
            if top < avail.top() + 20:
                return True
            results.append((int(hwnd), rect))
            return True

        try:
            user32.EnumWindows(WNDENUMPROC(_cb), 0)
        except Exception:
            pass
        return results

    def _find_nearby_window_top_edge(self, snap_margin: int = 52) -> tuple[int, tuple[int, int, int, int]] | None:
        """Check if the pet is dropped near the top edge of any visible window."""
        cx = self.x() + self.width() / 2.0
        if self._edge_snap_active:
            ref_y = self.y() + self._edge_anchor_y_offset()
        else:
            pm = self.anim_pool.current_pixmap()
            _dw, dh = self._normalized_draw_size(pm)
            draw_top = (self.height() - dh) // 2
            # Match either seat line (~70%) or bottom (~92%) so dropping onto a title bar feels effortless
            ref_y_seat = self.y() + draw_top + dh * 0.72
            ref_y_foot = self.y() + draw_top + dh * 0.92
            ref_y = None
        for hwnd, rect in self._iter_visible_edge_windows():
            left, top, right, _bottom = rect
            if left + 8 <= cx <= right - 8:
                if ref_y is not None:
                    if abs(ref_y - top) <= snap_margin:
                        return hwnd, rect
                else:
                    if abs(ref_y_seat - top) <= snap_margin or abs(ref_y_foot - top) <= snap_margin:
                        return hwnd, rect
        return None

    def _find_edge_target_hwnd(self) -> int:
        if self._edge_target_hwnd and self._get_window_rect_logical(self._edge_target_hwnd) is not None:
            return self._edge_target_hwnd
        user32 = ctypes.windll.user32
        fg = int(user32.GetForegroundWindow())
        if not fg:
            return 0
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        if int(pid.value) == int(self._own_pid):
            return 0
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(fg, cls_buf, 128)
        if cls_buf.value in _EDGE_IGNORE_CLASSES:
            return 0
        if self._get_window_rect_logical(fg) is not None:
            return fg
        return 0

    def _edge_anchor_y_offset(self) -> int:
        pm = self.anim_pool.current_pixmap()
        _draw_w, draw_h = self._normalized_draw_size(pm)
        draw_top = (self.height() - draw_h) // 2
        stem = self.anim_pool.current_clip_stem().lower()
        ratio = EDGE_ANCHOR_Y_RATIO.get(stem, 0.70)
        return draw_top + int(round(draw_h * ratio))

    def _tick_edge_snap(self) -> None:
        if not self._edge_snap_active or self._dragging or not self.isVisible():
            return
        hwnd = self._edge_target_hwnd or self._find_edge_target_hwnd()
        if not hwnd:
            self.set_edge_snap_mode(False, restore_pos=False)
            return
        rect = self._get_window_rect_logical(hwnd)
        if rect is None:
            # Target window was minimized or closed -> land gracefully in place
            self.set_edge_snap_mode(False, restore_pos=False)
            return
        self._edge_target_hwnd = hwnd
        left, top, right, _bottom = rect
        win_w = right - left
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        anchor_y = self._edge_anchor_y_offset()
        # If target window becomes maximized flush against screen top, hold still instead of clipping off-screen
        if top < avail.top() + max(20, anchor_y // 4):
            return
        target_x = left + int(round(win_w * self._edge_x_ratio)) - self.width() // 2
        target_x = max(left + 12, min(target_x, right - self.width() - 12))
        target_x = max(avail.left(), min(target_x, avail.right() - self.width()))
        target_y = top - anchor_y
        target_y = max(avail.top() - 18, min(target_y, avail.bottom() - self.height()))
        if abs(self.x() - target_x) > 1 or abs(self.y() - target_y) > 1:
            self.move(target_x, target_y)
            self.reposition_bubbles()

    def set_edge_snap_mode(
        self,
        active: bool,
        stem: str | None = None,
        *,
        target_hwnd: int | None = None,
        restore_pos: bool = True,
    ) -> None:
        if active:
            if not self.anim_pool.set_edge_mode(True, preferred_stem=stem):
                return
            if not self._edge_snap_active:
                self._pre_edge_pos = (self.x(), self.y())
            if target_hwnd is not None:
                self._edge_target_hwnd = int(target_hwnd)
            self._edge_snap_active = True
            self._edge_timer.start()
            self._tick_edge_snap()
        else:
            was_edge = self._edge_snap_active
            self._edge_snap_active = False
            self._edge_timer.stop()
            self._edge_target_hwnd = 0
            self.anim_pool.set_edge_mode(False)
            if was_edge and restore_pos and self._pre_edge_pos is not None:
                px, py = self._pre_edge_pos
                self._pre_edge_pos = None
                self.place_initial(px, py)
                self.reposition_bubbles()
            else:
                self._pre_edge_pos = None

    def _on_frame(self) -> None:
        self.update()

    def stop_walking(self) -> None:
        if self._walk_timer.isActive():
            self._walk_timer.stop()
        self._walk_target = None
        self._walk_on_arrived = None
        if self.anim_pool.is_walking():
            self.anim_pool.set_walking(False)

    def walk_to(
        self,
        target_x: int,
        target_y: int,
        *,
        speed_px_s: float = 190.0,
        on_arrived: Callable[[], None] | None = None,
    ) -> None:
        """Walk smoothly across the desktop toward (target_x, target_y) using the walk cycle."""
        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            target_x = max(avail.left() + 8, min(int(target_x), avail.right() - self.width() - 8))
            target_y = max(avail.top() + 8, min(int(target_y), avail.bottom() - self.height() - 8))
        if self._edge_snap_active:
            self.set_edge_snap_mode(False, restore_pos=False)
        self._walk_pos_x = float(self.x())
        self._walk_pos_y = float(self.y())
        dx = target_x - self._walk_pos_x
        dy = target_y - self._walk_pos_y
        if math.hypot(dx, dy) < 8.0:
            if on_arrived:
                on_arrived()
            return
        self._walk_target = (float(target_x), float(target_y))
        self._walk_speed_px_s = max(80.0, float(speed_px_s))
        self._walk_on_arrived = on_arrived
        self.anim_pool.set_walking(True, facing_right=(dx > 0))
        self._walk_timer.start()

    def _tick_walk(self) -> None:
        if self._walk_target is None or self._dragging or not self.isVisible():
            self.stop_walking()
            return
        tx, ty = self._walk_target
        dx = tx - self._walk_pos_x
        dy = ty - self._walk_pos_y
        dist = math.hypot(dx, dy)
        step = self._walk_speed_px_s * (self._walk_timer.interval() / 1000.0)
        if dist <= step + 1.5:
            self._walk_pos_x, self._walk_pos_y = tx, ty
            self.move(int(round(tx)), int(round(ty)))
            self.reposition_bubbles()
            cb = self._walk_on_arrived
            self._walk_timer.stop()
            self._walk_target = None
            self._walk_on_arrived = None
            self.anim_pool.set_walking(False)
            self.position_or_scale_changed.emit(self.x(), self.y(), self._scale)
            if cb:
                cb()
            return
        self._walk_pos_x += (dx / dist) * step
        self._walk_pos_y += (dy / dist) * step
        self.move(int(round(self._walk_pos_x)), int(round(self._walk_pos_y)))
        self.reposition_bubbles()

    def walk_command(self, cmd: str) -> bool:
        """Execute high-level semantic walk commands (walk_left/right/center/cursor/dodge/corner)."""
        screen = QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        cur_x, cur_y = self.x(), self.y()
        step_x = max(280, int(avail.width() * 0.24))
        if cmd == "walk_left":
            tx = max(avail.left() + 36, cur_x - step_x)
            ty = cur_y
        elif cmd == "walk_right":
            tx = min(avail.right() - self.width() - 36, cur_x + step_x)
            ty = cur_y
        elif cmd == "walk_center":
            tx = avail.left() + (avail.width() - self.width()) // 2
            ty = avail.bottom() - self.height() - 48
        elif cmd == "walk_cursor":
            cpos = QCursor.pos()
            offset_x = -self.width() - 16 if cpos.x() > avail.left() + avail.width() // 2 else 24
            tx = cpos.x() + offset_x
            ty = cpos.y() - self.height() // 2
        elif cmd == "walk_dodge":
            mid_x = avail.left() + avail.width() // 2
            if cur_x + self.width() // 2 >= mid_x:
                tx = avail.left() + 42
            else:
                tx = avail.right() - self.width() - 42
            ty = avail.bottom() - self.height() - 28
        elif cmd == "walk_corner":
            tx = avail.right() - self.width() - 42
            ty = avail.bottom() - self.height() - 28
        else:
            return False
        self.walk_to(tx, ty)
        return True

    def paintEvent(self, event: Any) -> None:
        pm = self.anim_pool.current_pixmap()
        if pm.isNull():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        draw_w, draw_h = self._normalized_draw_size(pm)
        x = (self.width() - draw_w) // 2
        y = (self.height() - draw_h) // 2 + int(round(self.anim_pool.current_breath_offset_y()))
        if self.anim_pool.is_flipped_x():
            painter.translate(self.width(), 0)
            painter.scale(-1.0, 1.0)
        painter.drawPixmap(QRect(x, y, draw_w, draw_h), pm)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.stop_walking()
            self._dragging = True
            self._moved_on_drag = False
            self._press_global = event.globalPosition().toPoint()
            self._drag_offset = self._press_global - self.frameGeometry().topLeft()
            self.anim_pool.mark_interaction()
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and (event.buttons() & Qt.MouseButton.LeftButton):
            cur = event.globalPosition().toPoint()
            if (cur - self._press_global).manhattanLength() > 4:
                self._moved_on_drag = True
            self.move(cur - self._drag_offset)
            self.reposition_bubbles()
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            if self._moved_on_drag:
                near = self._find_nearby_window_top_edge() if self.anim_pool.has_edge_assets() else None
                if near is not None:
                    hwnd, (left, _top, right, _bottom) = near
                    win_w = max(1, right - left)
                    cx = self.x() + self.width() / 2.0
                    self._edge_x_ratio = max(0.08, min(0.92, (cx - left) / win_w))
                    if self._edge_snap_active:
                        self._edge_target_hwnd = hwnd
                        self._tick_edge_snap()
                    else:
                        chosen = random.choice(["edge_sit_dangle", "edge_sit_dangle", "edge_peek"])
                        self.set_edge_snap_mode(True, chosen, target_hwnd=hwnd)
                else:
                    if self._edge_snap_active:
                        self.set_edge_snap_mode(False, restore_pos=False)
                    self.position_or_scale_changed.emit(self.x(), self.y(), self._scale)
            else:
                emo, line = random.choice(POKE_LINES)
                self.poked.emit(emo, line)
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.anim_pool.mark_interaction()
            self.chat_open_requested.emit()
            event.accept()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta != 0:
            step = 0.05 if delta > 0 else -0.05
            self.set_scale(self._scale + step)
            event.accept()

    def _show_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        if self._watch_active:
            act_watch = menu.addAction("⏹️ 结束陪看视频")
            act_watch.triggered.connect(self.watch_toggle_requested.emit)
            act_switch = menu.addAction("🔄 切换陪看窗口…")
            act_switch.triggered.connect(self.watch_switch_requested.emit)
        else:
            act_watch = menu.addAction("🎬 开启陪看视频模式…")
            act_watch.triggered.connect(self.watch_toggle_requested.emit)
        menu.addSeparator()

        act_chat = menu.addAction("💬 打开聊天框")
        act_chat.triggered.connect(self.chat_open_requested.emit)

        act_ct = menu.addAction("👻 切换全穿透模式")
        act_ct.setCheckable(True)
        act_ct.setChecked(self._click_through)
        act_ct.triggered.connect(lambda checked: self.set_click_through(checked))

        size_menu = menu.addMenu(f"📏 调节大小（当前 {int(round(self._scale * 100))}%）")
        for label, val in SCALE_PRESETS:
            act = size_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(abs(self._scale - val) < 0.03)
            act.triggered.connect(lambda _=False, sv=val: self.set_scale(sv))

        mode_menu = menu.addMenu("🎛️ 主动吐槽频率")
        for m in MODES:
            act = mode_menu.addAction(MODE_LABELS[m])
            act.triggered.connect(lambda _=False, mode_val=m: self.mode_changed.emit(mode_val))

        posture_labels = {"stand": "站立", "sit": "坐姿", "sleep": "打盹"}
        if self._edge_snap_active:
            cur_p = "窗口贴边"
        else:
            cur_p = posture_labels.get(self.anim_pool.current_posture(), "站立")
        posture_menu = menu.addMenu(f"🐾 姿势切换（当前：{cur_p}）")
        demo_label = (
            "🎞️ 演示「站 → 坐 → 打盹 → 起身」全循环"
            if self.anim_pool.has_posture_assets("sleep")
            else "🎞️ 演示「站 → 坐 → 起身」大循环"
        )
        act_demo = posture_menu.addAction(demo_label)
        act_demo.setEnabled(self.anim_pool.has_posture_assets("sit"))
        act_demo.triggered.connect(lambda _=False: (self.set_edge_snap_mode(False), self.anim_pool.start_stand_sit_demo()))
        posture_menu.addSeparator()

        act_stand = posture_menu.addAction("🧍 切回站立")
        act_stand.setCheckable(True)
        act_stand.setChecked(not self._edge_snap_active and self.anim_pool.current_posture() == "stand")
        act_stand.triggered.connect(
            lambda _=False: (
                self.set_edge_snap_mode(False),
                self.anim_pool.request_posture("stand", immediate=True, manual=True),
            )
        )

        act_sit = posture_menu.addAction("🪑 乖乖坐下")
        act_sit.setCheckable(True)
        act_sit.setEnabled(self.anim_pool.has_posture_assets("sit"))
        act_sit.setChecked(not self._edge_snap_active and self.anim_pool.current_posture() == "sit")
        act_sit.triggered.connect(
            lambda _=False: (
                self.set_edge_snap_mode(False),
                self.anim_pool.request_posture("sit", immediate=True, manual=True),
            )
        )

        act_sleep = posture_menu.addAction("😴 抱膝打盹")
        act_sleep.setCheckable(True)
        act_sleep.setEnabled(self.anim_pool.has_posture_assets("sleep"))
        act_sleep.setChecked(not self._edge_snap_active and self.anim_pool.current_posture() == "sleep")
        act_sleep.triggered.connect(
            lambda _=False: (
                self.set_edge_snap_mode(False),
                self.anim_pool.request_posture("sleep", immediate=True, manual=True),
            )
        )

        if self.anim_pool.has_edge_assets():
            posture_menu.addSeparator()
            cur_stem = self.anim_pool.current_clip_stem().lower()
            act_edge_sit = posture_menu.addAction("🪟 窗口贴边 · 坐边晃小脚")
            act_edge_sit.setCheckable(True)
            act_edge_sit.setChecked(self._edge_snap_active and cur_stem == "edge_sit_dangle")
            act_edge_sit.triggered.connect(lambda _=False: self.set_edge_snap_mode(True, "edge_sit_dangle"))

            act_edge_peek = posture_menu.addAction("👀 窗口贴边 · 扒边偷偷看")
            act_edge_peek.setCheckable(True)
            act_edge_peek.setChecked(self._edge_snap_active and cur_stem == "edge_peek")
            act_edge_peek.triggered.connect(lambda _=False: self.set_edge_snap_mode(True, "edge_peek"))

        menu.addSeparator()
        act_reload = menu.addAction("🎞️ 重新扫描动态 WebP 动画池")
        act_reload.triggered.connect(self.reload_pools_requested.emit)

        act_diary = menu.addAction("🌙 整理今日相处日记")
        act_diary.triggered.connect(self.goodnight_requested.emit)

        act_cfg = menu.addAction("⚙️ 设置")
        act_cfg.triggered.connect(self.settings_requested.emit)

        menu.addSeparator()
        act_hide = menu.addAction("📥 隐藏到系统托盘")
        act_hide.triggered.connect(self.hide_pet)
        act_quit = menu.addAction("🚪 退出猫猫")
        act_quit.triggered.connect(self.quit_requested.emit)
        menu.exec(global_pos)
