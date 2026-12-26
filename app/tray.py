"""System tray controller for catgirl-pet."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from app.pet_window import SCALE_PRESETS
from core.proactive import MODE_LABELS, MODES


class PetTray(QObject):
    """Manages system tray icon and quick actions."""

    toggle_visible_requested = Signal()
    toggle_click_through_requested = Signal()
    watch_toggle_requested = Signal()
    watch_switch_requested = Signal()
    open_chat_requested = Signal()
    open_settings_requested = Signal()
    reload_pools_requested = Signal()
    goodnight_requested = Signal()
    open_diary_requested = Signal()
    create_shortcut_requested = Signal()
    open_project_dir_requested = Signal()
    mode_selected = Signal(str)
    scale_selected = Signal(float)
    quit_requested = Signal()

    def __init__(self, icon_path: Path, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.tray = QSystemTrayIcon(QIcon(str(icon_path)), self)
        self.tray.setToolTip("猫猫桌宠 · 星芒陪伴中")

        menu = QMenu()
        self.act_watch = menu.addAction("🎬 开启陪看视频模式…")
        self.act_watch.triggered.connect(self.watch_toggle_requested.emit)

        self.act_watch_switch = menu.addAction("🔄 切换陪看窗口…")
        self.act_watch_switch.triggered.connect(self.watch_switch_requested.emit)
        self.act_watch_switch.setVisible(False)
        menu.addSeparator()

        self.act_toggle = menu.addAction("👀 显示 / 隐藏猫猫")
        self.act_toggle.triggered.connect(self.toggle_visible_requested.emit)

        self.act_ct = menu.addAction("👻 全穿透模式（防误遮挡）")
        self.act_ct.setCheckable(True)
        self.act_ct.triggered.connect(self.toggle_click_through_requested.emit)

        act_chat = menu.addAction("💬 打开聊天框")
        act_chat.triggered.connect(self.open_chat_requested.emit)

        size_menu = menu.addMenu("📏 调节大小")
        self._scale_actions: list[tuple[float, QAction]] = []
        for label, val in SCALE_PRESETS:
            act = size_menu.addAction(label)
            act.setCheckable(True)
            act.triggered.connect(lambda _=False, sv=val: self.scale_selected.emit(sv))
            self._scale_actions.append((val, act))

        mode_menu = menu.addMenu("🎛️ 主动陪伴档位")
        self._mode_actions = {}
        for m in MODES:
            act = mode_menu.addAction(MODE_LABELS[m])
            act.setCheckable(True)
            act.triggered.connect(lambda _=False, mv=m: self.mode_selected.emit(mv))
            self._mode_actions[m] = act

        menu.addSeparator()
        act_reload = menu.addAction("🎞️ 重新加载动态 WebP 动画池")
        act_reload.triggered.connect(self.reload_pools_requested.emit)

        act_diary = menu.addAction("🌙 整理今日相处日记")
        act_diary.triggered.connect(self.goodnight_requested.emit)

        act_open_diary = menu.addAction("📔 打开相处日记")
        act_open_diary.triggered.connect(self.open_diary_requested.emit)

        act_shortcut = menu.addAction("✨ 创建桌面图标快捷方式")
        act_shortcut.triggered.connect(self.create_shortcut_requested.emit)

        act_dir = menu.addAction("📂 打开桌宠目录")
        act_dir.triggered.connect(self.open_project_dir_requested.emit)

        act_cfg = menu.addAction("⚙️ 设置")
        act_cfg.triggered.connect(self.open_settings_requested.emit)

        menu.addSeparator()
        act_quit = menu.addAction("🚪 退出")
        act_quit.triggered.connect(self.quit_requested.emit)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_activated)

    def show(self) -> None:
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()

    def set_click_through_checked(self, checked: bool) -> None:
        self.act_ct.setChecked(checked)

    def set_watch_state(self, active: bool, status_text: str = "") -> None:
        if active:
            self.act_watch.setText("⏹️ 结束陪看视频")
            self.act_watch_switch.setVisible(True)
            self.tray.setToolTip(status_text or "猫猫桌宠 · 一起看视频中")
        else:
            self.act_watch.setText("🎬 开启陪看视频模式…")
            self.act_watch_switch.setVisible(False)
            self.tray.setToolTip("猫猫桌宠 · 星芒陪伴中")

    def set_mode_checked(self, mode: str) -> None:
        for m, act in self._mode_actions.items():
            act.setChecked(m == mode)

    def set_scale_checked(self, scale: float) -> None:
        for val, act in self._scale_actions:
            act.setChecked(abs(scale - val) < 0.03)

    def notify(self, title: str, message: str) -> None:
        if self.tray.isVisible():
            self.tray.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, 3500)

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_visible_requested.emit()
