"""Main single-instance entry point wiring PySide6 UI, audio, hotkeys, memory, and game watcher."""

from __future__ import annotations

import ctypes
import os
import random
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from app.animation_pool import AnimationPool
from app.pet_window import POKE_LINES, ChatDrawerWindow, PetWindow, SettingsDialog, WatchWindowDialog
from app.tray import PetTray
from audio.hotkeys import HotkeyPoller
from audio.recorder import AudioRecorder
from audio.stt import STTEngine
from audio.tts import TTSEngine
from core.config import AppConfig
from core.daily_voice import DailyCompanionWatcher, VoicePoolStore
from core.game_bridge import DuckovGameBridge, VALID_GAME_ACTIONS
from core.llm_client import LLMClient
from core.memory_store import MemoryStore
from core.proactive import MODE_LABELS, ProactiveManager
from vision.game_watcher import GameWatcher
from vision.watch_session import WatchSession

PROJECT_ROOT = Path(__file__).resolve().parent
GOODNIGHT_RE = re.compile(r"(晚安|先睡了|睡觉去|我去睡了)")
POSTURE_ACTION_PROMPT = (
    "【桌面动作与走动指令】你可以根据用户的话自主切换姿势或在桌面上迈步走动。"
    "当用户用任何口语表达让你改变姿势或移动位置时（即使语音识别有同音错别字），"
    "请在回复最前面附带对应动作标签之一（紧跟在情绪标签前或后均可）："
    "[ACTION:sit]（坐下/蹲下/歇会儿）、[ACTION:sleep]（打盹/休息/眯会儿）、[ACTION:stand]（站起来/起立/醒醒）、"
    "[ACTION:edge_sit]（坐窗口顶边晃小脚）、[ACTION:edge_peek]（扒窗口顶边偷看）、"
    "[ACTION:walk_left]（往左边走一点/去左侧）、[ACTION:walk_right]（往右边走一点/去右侧）、"
    "[ACTION:walk_center]（走到屏幕中间）、[ACTION:walk_cursor]（过来/走到鼠标旁边）、"
    "[ACTION:walk_dodge]（别挡着我/让一让/躲到屏幕另一边）、[ACTION:walk_corner]（回右下角角落待着）。"
    "示例：[ACTION:walk_right] [开心] 好嘞，我这就哒哒哒往右边挪过去～。"
    "注意：只有在用户明确让你改变姿势或移动时才加 [ACTION:...]，普通聊天或用户说自己累了/睡了时不要乱加。"
)


class PetController(QObject):
    """Coordinates background workers and marshals replies safely back to the Qt main thread."""

    _llm_done = Signal(str, str, str, bool)   # (action_or_empty, emotion, reply_text, trigger_diary)
    _game_event_llm_done = Signal(str, str, str)  # (game_action_or_empty, emotion, reply_text)
    _stt_done = Signal(int, bool, str)        # (session_id, ok, text_or_error)
    _stt_preview_ready = Signal(int, str)     # (session_id, preview_text)
    _diary_done = Signal(str, str)            # (emotion, message)
    _capture_done = Signal(bool, str, str)    # (ok, window_title, desc_or_err)

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        self.cfg_mgr = AppConfig(PROJECT_ROOT)
        shared_dir = self.cfg_mgr.resolve_memory_dir()
        diary_json_path, diary_md_path = self.cfg_mgr.resolve_diary_paths()
        self.memory = MemoryStore(
            shared_dir,
            PROJECT_ROOT / "data" / "pet_sessions.db",
            diary_json_path=diary_json_path,
            diary_md_path=diary_md_path,
        )
        self.memory.set_persona(self.cfg_mgr.config.get("persona"))
        self.llm = LLMClient(lambda: (self.cfg_mgr.config, self.cfg_mgr.secrets))
        self.stt = STTEngine(lambda: (self.cfg_mgr.config, self.cfg_mgr.secrets))
        self.recorder = AudioRecorder(16000)

        self.anim_pool = AnimationPool(
            PROJECT_ROOT / "assets" / "webp_pools",
            PROJECT_ROOT / "assets" / "default_pet.png",
            idle_rotate_every=int(self.cfg_mgr.get("animation", "idle_rotate_every", 2)),
        )
        self.pet = PetWindow(
            self.anim_pool,
            scale=float(self.cfg_mgr.get("window", "scale", 0.65)),
            base_height=int(self.cfg_mgr.get("animation", "base_height", 320)),
        )
        self.chat_drawer = ChatDrawerWindow()
        self.tray = PetTray(PROJECT_ROOT / "assets" / "tray_icon.png")
        self.tts = TTSEngine(
            PROJECT_ROOT / "assets" / "phrase_cache",
            PROJECT_ROOT / "data" / "temp_audio",
            self._get_live_tts_cfg,
            self,
        )
        self.proactive = ProactiveManager(lambda: self.cfg_mgr.get("proactive", "mode", "balanced"), self)
        self.hotkeys = HotkeyPoller(
            ptt_key=self.cfg_mgr.get("hotkeys", "ptt_key", "F8"),
            capture_key=self.cfg_mgr.get("hotkeys", "capture_key", "F9"),
            min_hold_sec=self.cfg_mgr.get("hotkeys", "min_hold_sec", 0.3),
            poll_interval_ms=self.cfg_mgr.get("hotkeys", "poll_interval_ms", 30),
            parent=self,
        )
        self.game_watcher = GameWatcher(
            lambda: (
                bool(self.cfg_mgr.get("games", "auto_hide", True)),
                list(self.cfg_mgr.get("games", "processes", [])),
            ),
            self,
        )

        self._busy_chat = False
        self._busy_capture = False
        self._busy_game_event = False
        self._hidden_by_game = False
        self._duckov_active = False
        self._suppress_speak_posture = False
        self._tts_pending = False
        self._last_chat_activity_ts = 0.0
        self._last_poke_text = ""
        self._last_poke_ts = 0.0
        self._last_poke_special_ts = -9999.0
        self._poke_debounce_sec = 3.0
        self._poke_special_cooldown_sec = 120.0
        self._voice_session_id = 0
        self._ptt_active = False
        self._live_stt_busy = False
        self._last_preview_sec = 0.0
        self._last_preview_text = ""
        self._live_stt_timer = QTimer(self)
        self._live_stt_timer.setInterval(550)
        self._live_stt_timer.timeout.connect(self._on_live_stt_tick)
        self._colab_hb_timer = QTimer(self)
        self._colab_hb_timer.setInterval(60000)
        self._colab_hb_timer.timeout.connect(self._send_colab_heartbeat_async)
        self.watch_session = WatchSession(
            lambda: (self.cfg_mgr.config, self.cfg_mgr.secrets),
            self.llm,
            self.stt,
            self.memory,
            lambda: self._busy_chat or self._busy_capture,
            self,
        )
        self.voice_pools = VoicePoolStore(PROJECT_ROOT / "assets" / "voice_pools")
        self.game_bridge = DuckovGameBridge(host="127.0.0.1", port=18765, parent=self)
        self.daily_watcher = DailyCompanionWatcher(
            self.voice_pools,
            lambda: (self.cfg_mgr.config, self.cfg_mgr.secrets),
            lambda: (
                self._hidden_by_game
                or self._duckov_active
                or self.watch_session.is_active()
                or self._busy_chat
                or self._busy_capture
                or self._ptt_active
                or self._tts_pending
                or self.tts._is_speaking
                or self.anim_pool.is_walking()
                or (time.monotonic() - self._last_chat_activity_ts) < 25.0
            ),
            self,
        )
        self._wire_signals()
        self._apply_runtime_settings()

    def _wire_signals(self) -> None:
        self._llm_done.connect(self._on_llm_done)
        self._game_event_llm_done.connect(self._on_game_event_llm_done)
        self._stt_done.connect(self._on_stt_done)
        self._stt_preview_ready.connect(self._on_stt_preview_ready)
        self._diary_done.connect(self._on_diary_done)
        self._capture_done.connect(self._on_capture_done)

        # TTS <-> Animation & Watch echo suppression (silent degradation when TTS fails)
        self.tts.speaking_started.connect(self._on_tts_started)
        self.tts.speaking_finished.connect(self._on_tts_finished)
        self.tts.tts_notice.connect(self._log_silent_notice)

        # Hotkeys (B4 PTT + B5 capture)
        self.hotkeys.ptt_barge_in.connect(self._on_ptt_down)
        self.hotkeys.ptt_committed.connect(self._on_ptt_committed)
        self.hotkeys.ptt_cancelled.connect(self._on_ptt_cancelled)
        self.hotkeys.capture_triggered.connect(self._on_capture_key)

        # Pet window
        self.pet.chat_open_requested.connect(self._open_chat_drawer)
        self.pet.watch_toggle_requested.connect(self._toggle_watch_mode)
        self.pet.watch_switch_requested.connect(self._open_watch_picker)
        self.pet.settings_requested.connect(self._open_settings)
        self.pet.reload_pools_requested.connect(self._reload_pools)
        self.pet.goodnight_requested.connect(self._trigger_goodnight_diary)
        self.pet.click_through_toggled.connect(self._on_click_through_changed)
        self.pet.mode_changed.connect(self._set_proactive_mode)
        self.pet.quit_requested.connect(self.shutdown)
        self.pet.position_or_scale_changed.connect(self._save_window_state)
        self.pet.poked.connect(self._on_poked)

        # Chat drawer
        self.chat_drawer.message_submitted.connect(self._handle_user_message)
        self.chat_drawer.goodnight_requested.connect(self._trigger_goodnight_diary)
        self.chat_drawer.clear_history_requested.connect(self._clear_history)

        # Tray
        self.tray.watch_toggle_requested.connect(self._toggle_watch_mode)
        self.tray.watch_switch_requested.connect(self._open_watch_picker)
        self.tray.toggle_visible_requested.connect(self._toggle_pet_visible)
        self.tray.toggle_click_through_requested.connect(
            lambda: self.pet.set_click_through(not self.pet.is_click_through())
        )
        self.tray.open_chat_requested.connect(self._open_chat_drawer)
        self.tray.open_settings_requested.connect(self._open_settings)
        self.tray.reload_pools_requested.connect(self._reload_pools)
        self.tray.goodnight_requested.connect(self._trigger_goodnight_diary)
        self.tray.open_diary_requested.connect(lambda: os.startfile(str(self.memory.ensure_diary_markdown())))
        self.tray.create_shortcut_requested.connect(self._create_desktop_shortcut)
        self.tray.open_project_dir_requested.connect(lambda: os.startfile(str(PROJECT_ROOT)))
        self.tray.mode_selected.connect(self._set_proactive_mode)
        self.tray.scale_selected.connect(self.pet.set_scale)
        self.tray.quit_requested.connect(self.shutdown)

        # Proactive, watch session & game watcher
        self.proactive.checkpoint_due.connect(self._flush_shared_context_async)
        self.proactive.proactive_nudge.connect(self._on_proactive_nudge)
        self.watch_session.state_changed.connect(self._on_watch_state_changed)
        self.watch_session.pause_notice.connect(self._on_watch_notice)
        self.watch_session.commentary_ready.connect(self._on_watch_commentary)
        self.watch_session.session_ended.connect(self._on_watch_ended)
        self.game_watcher.game_entered.connect(self._on_game_entered)
        self.game_watcher.game_exited.connect(self._on_game_exited)
        self.game_bridge.game_connected.connect(self._on_duckov_connected)
        self.game_bridge.game_disconnected.connect(self._on_duckov_disconnected)
        self.game_bridge.game_event_received.connect(self._on_duckov_event)
        self.game_bridge.bridge_notice.connect(self._log_silent_notice)
        self.daily_watcher.voice_line_triggered.connect(self._on_daily_voice_triggered)
        self.stt.warmup_async(delay_sec=1.2)

    def _ptt_label(self) -> str:
        return str(self.cfg_mgr.get("hotkeys", "ptt_key", "F8") or "F8").strip()

    def _cap_label(self) -> str:
        return str(self.cfg_mgr.get("hotkeys", "capture_key", "F9") or "F9").strip()

    def _apply_runtime_settings(self) -> None:
        self.memory.set_diary_paths(*self.cfg_mgr.resolve_diary_paths())
        self.memory.set_persona(self.cfg_mgr.config.get("persona"))
        self.proactive.configure(
            int(self.cfg_mgr.get("proactive", "idle_checkpoint_min", 5)),
            int(self.cfg_mgr.get("proactive", "checkpoint_turns", 10)),
            int(self.cfg_mgr.get("proactive", "late_night_hour", 23)),
        )
        self.hotkeys.configure(
            str(self.cfg_mgr.get("hotkeys", "ptt_key", "F8")),
            str(self.cfg_mgr.get("hotkeys", "capture_key", "F9")),
            float(self.cfg_mgr.get("hotkeys", "min_hold_sec", 0.3)),
        )
        self.tts.sync_volume()
        self.recorder.set_device(str(self.cfg_mgr.get("stt", "input_device", "")))
        self.anim_pool.set_idle_rotate_every(
            int(self.cfg_mgr.get("animation", "idle_rotate_every", 2))
        )
        cur_scale = float(self.cfg_mgr.get("window", "scale", 0.65))
        if abs(self.pet._scale - cur_scale) >= 0.01:
            self.pet.set_scale(cur_scale)
        self.tray.set_scale_checked(self.pet._scale)
        self.tray.set_mode_checked(str(self.cfg_mgr.get("proactive", "mode", "balanced")))
        ct = bool(self.cfg_mgr.get("window", "click_through", False))
        self.pet.set_click_through(ct)
        self.tray.set_click_through_checked(ct)
        self.watch_session.apply_settings()

    def start(self) -> None:
        self.pet.place_initial(
            self.cfg_mgr.get("window", "x"),
            self.cfg_mgr.get("window", "y"),
        )
        self.pet.show_pet()
        self.tray.show()
        self.hotkeys.start()
        self.game_bridge.start()
        self._colab_hb_timer.start()
        self._send_colab_heartbeat_async()

        has_key = bool(self.cfg_mgr.secrets.get("chat_api_key", "").strip())
        if has_key:
            self.pet.show_bubble(f"我上线啦！双击我可以打字聊，按住 {self._ptt_label()} 键也能喊我～", 5500)
            hour = datetime.now().hour
            greet = "早呀！" if 5 <= hour < 11 else "我在呢～"
            self.tts.speak(greet, "开心")
        else:
            self.pet.show_bubble("我上线啦！右键打开「设置」填好 API Key 就能陪你聊咯～", 6500)

    def _get_live_tts_cfg(self) -> tuple[dict, dict]:
        self.cfg_mgr.sync_external_tts_config()
        return self.cfg_mgr.config, self.cfg_mgr.secrets

    def _colab_base_and_headers(self) -> tuple[str, dict[str, str]]:
        self.cfg_mgr.sync_external_tts_config()
        tts_url = str(self.cfg_mgr.get("tts", "colab_endpoint", "") or "").strip()
        if not tts_url:
            return "", {}
        base = re.sub(r"/(?:tts|stt|health|heartbeat|shutdown)/?$", "", tts_url.rstrip("/"), flags=re.IGNORECASE)
        token = str(self.cfg_mgr.secrets.get("colab_token", "") or "").strip()
        headers = {"ngrok-skip-browser-warning": "1"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return base, headers

    def _send_colab_heartbeat_async(self) -> None:
        base, headers = self._colab_base_and_headers()
        if not base:
            return

        def _worker() -> None:
            try:
                with httpx.Client(timeout=4.0) as client:
                    client.post(f"{base}/heartbeat", headers=headers)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _notify_colab_shutdown_sync(self, grace_sec: int = 45) -> None:
        if not bool(self.cfg_mgr.get("tts", "colab_auto_shutdown", True)):
            return
        base, headers = self._colab_base_and_headers()
        if not base:
            return
        try:
            with httpx.Client(timeout=3.0) as client:
                client.post(
                    f"{base}/shutdown",
                    headers=headers,
                    json={"delay_sec": max(0, int(grace_sec))},
                )
        except Exception:
            pass

    def _log_silent_notice(self, msg: str) -> None:
        if sys.stderr is not None:
            print(f"[catgirl-pet] {msg}", file=sys.stderr)
        try:
            log_path = PROJECT_ROOT / "data" / "tts_notice.log"
            if log_path.exists() and log_path.stat().st_size > 512 * 1024:
                raw_tail = log_path.read_bytes()[-256 * 1024:]
                nl = raw_tail.find(b"\n")
                if nl >= 0:
                    raw_tail = raw_tail[nl + 1:]
                log_path.write_bytes(raw_tail)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
        except Exception:
            pass

    def _reply_bubble_ms(self, text: str) -> int:
        base_sec = float(self.cfg_mgr.get("window", "bubble_min_sec", 8.0))
        base_ms = max(3000, int(round(base_sec * 1000)))
        return max(base_ms, min(22000, int(base_ms * 0.65) + len(text or "") * 220))

    def _voice_bubble_ms(self, text: str) -> int:
        base_sec = float(self.cfg_mgr.get("window", "bubble_min_sec", 8.0))
        base_ms = max(8000, int(round(base_sec * 1000)))
        return max(base_ms, min(18000, 5000 + len(text or "") * 220))

    def _on_tts_started(self) -> None:
        if not self._suppress_speak_posture:
            self.anim_pool.set_speaking(True)
        self.watch_session.set_audio_suppressed(True)
        self.pet.bubble.set_speech_hold(True)

    def _on_tts_finished(self) -> None:
        self._tts_pending = False
        self._last_chat_activity_ts = time.monotonic()
        was_suppressed = self._suppress_speak_posture
        self._suppress_speak_posture = False
        if not was_suppressed:
            self.anim_pool.set_speaking(False)
        self.watch_session.mark_spoken_completed()
        self.watch_session.set_audio_suppressed(False)
        self.pet.bubble.set_speech_hold(False, min_tail_ms=3500)

    def _on_ptt_down(self) -> None:
        # Barge-in: stop TTS immediately and start live voice transcription
        self._tts_pending = False
        self._last_chat_activity_ts = time.monotonic()
        self.tts.stop()
        self.watch_session.set_audio_suppressed(True)
        self._live_stt_timer.stop()
        self._voice_session_id += 1
        self._last_preview_sec = 0.0
        self._last_preview_text = ""
        self._live_stt_busy = False

        ok = self.recorder.start()
        if ok:
            self._ptt_active = True
            if self._duckov_active and self.game_bridge.is_active():
                self.game_bridge.enqueue_say("🎤 听着呢，说吧～", "思考", 2.2)
            else:
                self.anim_pool.mark_interaction()
                self.pet.bubble.hide_now()
                self.pet.show_voice_bubble("🎤 正在听你说…", 0)
            self._live_stt_timer.start()
        else:
            self._ptt_active = False
            self.watch_session.set_audio_suppressed(False)
            if self._duckov_active and self.game_bridge.is_active():
                self.game_bridge.enqueue_say(self.recorder.last_error or "没检测到麦克风哦", "委屈", 3.0)
            else:
                self.pet.hide_voice_bubble()
                self.pet.show_bubble(self.recorder.last_error or "没检测到可用麦克风哦。", 4000)

    def _on_live_stt_tick(self) -> None:
        if not self._ptt_active or self._live_stt_busy:
            return
        wav_bytes, dur_sec = self.recorder.snapshot_wav()
        if not wav_bytes or dur_sec - self._last_preview_sec < 0.35:
            return
        self._last_preview_sec = dur_sec
        self._live_stt_busy = True
        sid = self._voice_session_id
        threading.Thread(
            target=self._stt_preview_worker,
            args=(sid, wav_bytes),
            daemon=True,
        ).start()

    def _stt_preview_worker(self, sid: int, wav_bytes: bytes) -> None:
        try:
            text = self.stt.transcribe_preview(wav_bytes)
            self._stt_preview_ready.emit(sid, text)
        except Exception:
            self._stt_preview_ready.emit(sid, "")

    def _on_stt_preview_ready(self, sid: int, preview_text: str) -> None:
        self._live_stt_busy = False
        if sid != self._voice_session_id or not self._ptt_active:
            return
        clean = (preview_text or "").strip()
        if clean:
            self._last_preview_text = clean
            if not self._duckov_active:
                self.pet.show_voice_bubble(f"🎤 {clean}", 0)

    def _on_ptt_cancelled(self) -> None:
        self._ptt_active = False
        self._live_stt_timer.stop()
        self._voice_session_id += 1
        self.recorder.discard()
        self.watch_session.set_audio_suppressed(False)
        self.pet.hide_voice_bubble()

    def _on_ptt_committed(self) -> None:
        self._ptt_active = False
        self._live_stt_timer.stop()
        sid = self._voice_session_id
        wav_bytes = self.recorder.stop_and_get_wav()
        self.watch_session.set_audio_suppressed(False)
        if not wav_bytes:
            if not self._duckov_active:
                self.pet.hide_voice_bubble()
                msg = "刚刚太短啦没录到，再按久一点点试试～"
                self.pet.show_bubble(msg, 4500)
                self.tts.speak(msg, "委屈")
            return
        if not self._duckov_active:
            if self._last_preview_text:
                self.pet.show_voice_bubble(f"🎤 {self._last_preview_text}", 0)
            else:
                self.pet.show_voice_bubble("🎤 正在识别…", 0)
        threading.Thread(target=self._stt_worker, args=(sid, wav_bytes), daemon=True).start()

    def _stt_worker(self, sid: int, wav_bytes: bytes) -> None:
        ok, text_or_err = self.stt.transcribe(wav_bytes)
        self._stt_done.emit(sid, ok, text_or_err)

    def _on_stt_done(self, sid: int, ok: bool, text_or_err: str) -> None:
        if sid != self._voice_session_id:
            return
        if not ok:
            if self._duckov_active and self.game_bridge.is_active():
                self.game_bridge.enqueue_say(text_or_err, "委屈", 3.2)
            else:
                self.pet.hide_voice_bubble()
                self.anim_pool.set_emotion("委屈")
                self.pet.show_bubble(text_or_err, 5500)
            if text_or_err in (
                "刚刚声音太短啦，没录到内容哦。",
                "没听清刚刚那句，再贴近麦克风说一遍试试？",
            ):
                self.tts.speak(text_or_err, "委屈")
            return
        if not self._duckov_active:
            self.pet.show_voice_bubble(f"🎤 {text_or_err}", self._voice_bubble_ms(text_or_err))
        self._handle_user_message(text_or_err, from_voice=True)

    def _on_capture_key(self) -> None:
        if self._busy_capture or self._busy_chat:
            self.pet.show_bubble("等我把刚刚这句看完/说完哦～", 2500)
            return
        ready, reason = self.llm.is_vision_ready()
        if not ready:
            self.anim_pool.set_emotion("思考")
            self.pet.show_bubble(
                f"收到 {self._cap_label()} 抓屏键！当前{reason}，填好后我就能看懂你屏幕啦～",
                5000,
            )
            return
        self._busy_capture = True
        self.tts.stop()
        self.anim_pool.set_emotion("思考")
        self.pet.show_bubble("我凑近看看屏幕在放什么…", 0)
        threading.Thread(target=self._capture_worker, daemon=True).start()

    def _capture_worker(self) -> None:
        ok, title, desc_or_err = self.watch_session.capture_and_describe_now(fallback_foreground=True)
        self._capture_done.emit(ok, title, desc_or_err)

    def _on_capture_done(self, ok: bool, title: str, desc_or_err: str) -> None:
        self._busy_capture = False
        if not ok:
            self.anim_pool.set_emotion("委屈")
            self.pet.show_bubble(desc_or_err, 6500)
            return
        prompt = f"用户按抓屏键让我看看当前窗口《{title[:80]}》，画面里是：{desc_or_err}\n请自然接一句短评或回应。"
        self._busy_chat = True
        messages = self.memory.build_messages(prompt, history_limit=8)
        threading.Thread(
            target=self._llm_worker,
            args=(messages, False),
            daemon=True,
        ).start()

    def _toggle_watch_mode(self) -> None:
        if self.watch_session.is_active():
            self.watch_session.stop("好哒，先退出一起看视频模式，有想看的随时再叫我～")
            self._flush_shared_context_async()
        else:
            self._open_watch_picker()

    def _open_watch_picker(self) -> None:
        default_audio = bool(self.cfg_mgr.get("watch", "audio_enabled", True))
        vision_ready, vision_status = self.llm.is_vision_ready()
        dlg = WatchWindowDialog(default_audio, vision_ready, vision_status, self.pet)
        if dlg.exec() == WatchWindowDialog.DialogCode.Accepted:
            win = dlg.selected_window()
            if win is None:
                return
            self.watch_session.start(
                win,
                enable_audio=dlg.audio_cb.isChecked(),
                enable_vision=dlg.vision_cb.isChecked() and vision_ready,
            )
            self.anim_pool.set_watch_mode(True)
            mode_bits = []
            if dlg.audio_cb.isChecked():
                mode_bits.append("听台词")
            if dlg.vision_cb.isChecked() and vision_ready:
                mode_bits.append("看画面")
            cap_hint = " + ".join(mode_bits) if mode_bits else "只陪在旁边蹲着"
            self.pet.show_bubble(f"已锁定《{win.title[:28]}》，开启「{cap_hint}」陪看啦！", 4800)

    def _on_watch_state_changed(self, active: bool, status_text: str) -> None:
        self.tray.set_watch_state(active, status_text)
        self.pet.set_watch_state(active, status_text)
        self.anim_pool.set_watch_mode(active)

    def _on_watch_notice(self, msg: str) -> None:
        if self._hidden_by_game:
            return
        self.pet.show_bubble(msg, 6000)

    def _on_watch_commentary(self, emotion: str, reply: str) -> None:
        if self._hidden_by_game or self._busy_chat:
            return
        self.memory.append_chat_message("assistant", reply, emotion)
        self.proactive.record_turn()
        if self.chat_drawer.isVisible():
            self.chat_drawer.set_history(self.memory.get_recent_messages(30))
        self.anim_pool.set_emotion(emotion)
        self.pet.show_bubble(reply, self._reply_bubble_ms(reply))
        self.tts.speak(reply, emotion)

    def _on_watch_ended(self, reason: str) -> None:
        self.anim_pool.set_watch_mode(False)
        self.pet.show_bubble(reason, 6000)

    def _build_poke_candidates(self, hour: int | None = None) -> list[tuple[str, str, str | None]]:
        cur_hour = datetime.now().hour if hour is None else int(hour)
        late_night_hour = int(self.cfg_mgr.get("proactive", "late_night_hour", 23))
        candidates: list[tuple[str, str, str | None]] = [
            (emo, line, None) for emo, line in POKE_LINES
        ]
        if 5 <= cur_hour < 11:
            candidates.append(("开心", "早呀！", None))
        for item in self.voice_pools.list_lines("daily_ambient"):
            candidates.append((item.emotion, item.text, str(item.wav_path)))
        if cur_hour >= late_night_hour or cur_hour < 5:
            candidates.append(("困", "已经很晚啦，眼睛累了就早点去睡吧～", None))
            for item in self.voice_pools.list_lines("late_night"):
                candidates.append((item.emotion, item.text, str(item.wav_path)))
        return candidates

    def _pick_poke_reply(
        self,
        fallback_emo: str,
        fallback_line: str,
        hour: int | None = None,
    ) -> tuple[str, str, str | None]:
        candidates = self._build_poke_candidates(hour=hour)
        if not candidates:
            return fallback_emo, fallback_line, None
        pool = (
            [c for c in candidates if c[1] != self._last_poke_text]
            if len(candidates) > 1 and self._last_poke_text
            else candidates
        )
        chosen = random.choice(pool or candidates)
        self._last_poke_text = chosen[1]
        return chosen

    POKE_CLIP_LINES: dict[str, tuple[str, str]] = {
        "stand_shock": ("惊讶", "呀，突然戳一下吓我一跳！"),
        "stand_pout": ("吐槽", "别老戳脑袋啦，耳朵都要被你揉扁咯。"),
    }

    def _on_poked(self, emotion: str, line: str) -> None:
        now = time.monotonic()
        # 1) 防狂点鬼畜：正在播 poke 反应动画，或距上次点击不足 3 秒，直接忽略
        if self.anim_pool.current_pool() == "poke" or (now - self._last_poke_ts) < self._poke_debounce_sec:
            return
        self._last_poke_ts = now

        # 2) 专属受惊/傲娇反应带 30 秒长冷却，避免一直复读这两句盖掉日常语音
        if (now - self._last_poke_special_ts) >= self._poke_special_cooldown_sec:
            self._last_poke_special_ts = now
            clip_stem = self.anim_pool.set_pool("poke").lower()
            paired = self.POKE_CLIP_LINES.get(clip_stem)
            if paired is not None:
                emo, text = paired
                self._last_poke_text = text
                self.pet.show_bubble(text, self._reply_bubble_ms(text))
                self.tts.speak(text, emo)
                return

        # 3) 30 秒内再次戳她：走几十条日常/深夜语音池 + 正常说话动画
        emo, text, wav_path = self._pick_poke_reply(emotion, line)
        self.pet.show_bubble(text, self._reply_bubble_ms(text))
        if wav_path and self.tts.play_local_file(wav_path):
            return
        self.tts.speak(text, emo)

    def _open_chat_drawer(self) -> None:
        self.chat_drawer.set_history(self.memory.get_recent_messages(30))
        self.chat_drawer.popup_near(self.pet)

    def _apply_pet_action(self, action: str) -> None:
        """Execute a semantic posture/edge action returned by the LLM brain."""
        act = (action or "").strip().lower()
        if not act:
            return
        if act == "sit" and self.anim_pool.has_posture_assets("sit"):
            self._suppress_speak_posture = True
            self.pet.set_edge_snap_mode(False)
            self.anim_pool.request_posture("sit", immediate=True, manual=True)
        elif act == "sleep" and self.anim_pool.has_posture_assets("sleep"):
            self._suppress_speak_posture = True
            self.pet.set_edge_snap_mode(False)
            self.anim_pool.request_posture("sleep", immediate=True, manual=True)
        elif act == "stand":
            self._suppress_speak_posture = False
            self.pet.set_edge_snap_mode(False)
            self.anim_pool.request_posture("stand", immediate=True, manual=True)
        elif act == "edge_sit" and self.anim_pool.has_edge_assets():
            self._suppress_speak_posture = True
            self.pet.set_edge_snap_mode(True, "edge_sit_dangle")
        elif act == "edge_peek" and self.anim_pool.has_edge_assets():
            self._suppress_speak_posture = True
            self.pet.set_edge_snap_mode(True, "edge_peek")
        elif act in ("walk_left", "walk_right", "walk_center", "walk_cursor", "walk_dodge", "walk_corner"):
            self._suppress_speak_posture = True
            self.pet.walk_command(act)

    def _handle_user_message(self, user_text: str, from_voice: bool = False) -> None:
        clean = user_text.strip()
        if not clean:
            return
        if self._busy_chat:
            msg = "慢一点慢一点，我还在想上一句呢～"
            self.pet.show_bubble(msg, 3200)
            self.tts.speak(msg, "委屈")
            return

        self._busy_chat = True
        self._last_chat_activity_ts = time.monotonic()
        self.tts.stop()
        in_duckov = self._duckov_active and self.game_bridge.is_active()
        if not in_duckov:
            self.anim_pool.set_emotion("思考")
            self.pet.show_bubble("嗯…我想想", 0)
        self.memory.append_chat_message("user", clean, "")
        if self.chat_drawer.isVisible():
            self.chat_drawer.set_history(self.memory.get_recent_messages(30))

        is_goodnight = bool(GOODNIGHT_RE.search(clean))
        extra_parts: list[str] = []
        if in_duckov:
            extra_parts.append(self.game_bridge.build_live_game_context())
        else:
            extra_parts.append(POSTURE_ACTION_PROMPT)
            watch_ctx = self.watch_session.get_live_watch_context()
            if watch_ctx:
                extra_parts.append(watch_ctx)
        if is_goodnight:
            extra_parts.append("用户正在道晚安，请温柔收尾并提醒早点休息。")
        extra = "\n\n".join(p for p in extra_parts if p)
        messages = self.memory.build_messages(clean, history_limit=12, extra_instruction=extra)

        threading.Thread(
            target=self._llm_worker,
            args=(messages, is_goodnight),
            daemon=True,
        ).start()

    def _llm_worker(self, messages: list[dict[str, str]], is_goodnight: bool) -> None:
        action, emotion, reply = self.llm.chat_with_action(messages)
        self._llm_done.emit(action or "", emotion, reply, is_goodnight)

    def _on_llm_done(self, action: str, emotion: str, reply: str, trigger_diary: bool) -> None:
        self._busy_chat = False
        clean_reply = (reply or "").strip()
        if emotion == "跳过" or not clean_reply:
            emotion = "思考"
            clean_reply = "唔，刚刚走神没接上，能再说一遍嘛～"
        self.memory.append_chat_message("assistant", clean_reply, emotion)
        self.proactive.record_turn()
        if self.chat_drawer.isVisible():
            self.chat_drawer.set_history(self.memory.get_recent_messages(30))

        in_duckov = self._duckov_active and self.game_bridge.is_active()
        if in_duckov:
            if action and action in VALID_GAME_ACTIONS:
                self.game_bridge.enqueue_action(action)
            self.game_bridge.enqueue_say(clean_reply, emotion)
            self._tts_pending = True
            self._last_chat_activity_ts = time.monotonic()
            self.tts.speak(clean_reply, emotion)
        else:
            if action and action not in VALID_GAME_ACTIONS:
                self._apply_pet_action(action)
            else:
                self.anim_pool.set_emotion(emotion)
            self._tts_pending = True
            self._last_chat_activity_ts = time.monotonic()
            self.pet.show_bubble(clean_reply, self._reply_bubble_ms(clean_reply))
            self.tts.speak(clean_reply, emotion)

        if trigger_diary:
            self._trigger_goodnight_diary(silent_bubble=True)

    def _flush_shared_context_async(self) -> None:
        watch_active = self.watch_session.is_active()
        since_iso = self.watch_session.current_epoch_iso() if watch_active else ""
        watch_title = self.watch_session.current_clean_title() if watch_active else ""
        after_id = self.memory.get_last_checkpoint_msg_id()
        turns = self.memory.get_recent_messages(14, since_iso=since_iso, after_id=after_id)
        if not turns:
            return
        max_msg_id = int(turns[-1]["id"])

        def _worker() -> None:
            try:
                summary, topics, mood = self.llm.summarize_for_shared_context(
                    turns,
                    watch_title=watch_title,
                )
                if summary:
                    self.memory.append_shared_context(summary, topics=topics, mood=mood)
                self.memory.set_last_checkpoint_msg_id(max_msg_id)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _trigger_goodnight_diary(self, silent_bubble: bool = False) -> None:
        turns = self.memory.get_recent_messages(24)
        max_msg_id = int(turns[-1]["id"]) if turns else 0
        if not silent_bubble:
            self.pet.show_bubble("正在把今天的桌面点滴整理进相处日记…", 3500)

        def _worker() -> None:
            try:
                existing = self.memory.get_today_diary_entry()
                title, content, mood, tags = self.llm.compose_goodnight_diary(turns, existing)
                self.memory.merge_today_diary(title, content, mood, tags)
                summary, topics, smood = self.llm.summarize_for_shared_context(turns)
                if summary:
                    self.memory.append_shared_context(summary, topics=topics, mood=smood)
                if max_msg_id > 0:
                    self.memory.set_last_checkpoint_msg_id(max_msg_id)
                self.proactive.mark_checkpoint_flushed()
                self._diary_done.emit("开心", "今天的桌面相处已经合并写进共用日记本啦～")
            except Exception as exc:
                self._diary_done.emit("委屈", f"写日记时出了点小状况：{exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_diary_done(self, emotion: str, msg: str) -> None:
        self.anim_pool.set_emotion(emotion)
        self.pet.show_bubble(msg, 5000)
        if msg == "今天的桌面相处已经合并写进共用日记本啦～":
            self.tts.speak(msg, emotion)

    def _on_proactive_nudge(self, emotion: str, text: str) -> None:
        if self._hidden_by_game:
            return
        use_local_pool = bool(self.cfg_mgr.get("proactive", "daily_voice_enabled", True)) and self.voice_pools.count() > 0
        if use_local_pool:
            # 旧版话痨兜底句不在本地 100 条语音包中，交由 DailyCompanionWatcher 用 IndexTTS2 语音池接管
            if text.startswith("我在桌面边蹲好啦"):
                return
            if emotion == "困":
                self.anim_pool.set_emotion(emotion)
                self.pet.show_bubble(text, self._reply_bubble_ms(text))
                if not self.tts.speak_phrase_only(text):
                    night_line = self.voice_pools.pick("late_night", "any")
                    if night_line is not None:
                        self.tts.play_local_file(night_line.wav_path)
                    else:
                        self.tts.speak(text, emotion)
                return
        self.anim_pool.set_emotion(emotion)
        self.pet.show_bubble(text, self._reply_bubble_ms(text))
        self.tts.speak(text, emotion)

    def _on_daily_voice_triggered(self, emotion: str, text: str, wav_path: str) -> None:
        if (
            self._hidden_by_game
            or self._busy_chat
            or self._busy_capture
            or self._ptt_active
            or self._tts_pending
            or self.tts._is_speaking
            or self.anim_pool.is_walking()
            or (time.monotonic() - self._last_chat_activity_ts) < 25.0
        ):
            return
        self.anim_pool.set_emotion(emotion)
        self.pet.show_bubble(text, self._reply_bubble_ms(text))
        if not self.tts.play_local_file(wav_path):
            self.tts.speak(text, emotion)

    def _on_duckov_connected(self, game_name: str) -> None:
        self._duckov_active = True
        self._hidden_by_game = True
        if self.watch_session.is_active():
            self.watch_session.stop("检测到《逃离鸭科夫》副驾驶连接，已自动切入游戏星芒光球模式。")
        self.pet.hide_pet()
        ptt = self._ptt_label()
        self.game_bridge.enqueue_say(f"猫猫星芒光球已就位！按住 {ptt} 键就能直接喊我奶血或补刀～", "开心", 4.5)
        self.tray.notify(
            "猫猫已化作星芒光球进入游戏",
            f"已连接《{game_name}》副驾驶 Mod，桌面 2D 形象自动隐身，按住 {ptt} 键可随时语音对话。",
        )

    def _on_duckov_disconnected(self, game_name: str, duration_min: float, stats: dict) -> None:
        self._duckov_active = False
        self._hidden_by_game = False
        self._busy_game_event = False
        self.pet.show_pet()
        mins = max(1, int(round(duration_min)))
        evacs = int(stats.get("evacuations", 0) or 0)
        deaths = int(stats.get("deaths", 0) or 0)
        ckills = int(stats.get("total_copilot_kills", 0) or 0)
        mkills = int(stats.get("max_raid_kills", 0) or 0)

        if evacs > 0 or deaths > 0 or ckills > 0:
            bits = []
            if evacs > 0:
                bits.append(f"撤离 {evacs} 次")
            if deaths > 0:
                bits.append(f"翻车 {deaths} 次")
            if ckills > 0:
                bits.append(f"我用星芒弹补刀了 {ckills} 个")
            msg = f"从鸭科夫溜回桌面啦！刚刚打了 {mins} 分钟（{'，'.join(bits)}），快喝口水歇会儿～"
            summary = f"陪用户在《逃离鸭科夫》当星芒光球副驾驶打了约 {mins} 分钟（{'，'.join(bits)}，单局最高击杀 {mkills}）。"
            threading.Thread(
                target=lambda: self.memory.append_shared_context(
                    summary,
                    topics=["逃离鸭科夫", "游戏副驾驶Mod"],
                    mood="开心" if evacs >= deaths else "轻松吐槽",
                ),
                daemon=True,
            ).start()
        elif mins >= 3:
            msg = f"从《{game_name}》出来啦（玩了约 {mins} 分钟），战果怎么样？快歇会儿～"
        else:
            msg = "星芒光球收工回桌面啦，有事随时喊我～"

        self.anim_pool.set_emotion("开心")
        self.pet.show_bubble(msg, self._reply_bubble_ms(msg))
        self.tts.speak(msg, "开心")

    def _on_duckov_event(self, event_type: str, detail: str, urgent: bool, state: dict) -> None:
        if not (self._duckov_active and self.game_bridge.is_active()):
            return
        if self._busy_chat or self._busy_game_event or self._ptt_active:
            return
        if not urgent and (self._tts_pending or self.tts._is_speaking):
            return

        self._busy_game_event = True
        game_ctx = self.game_bridge.build_live_game_context()
        prompt = (
            f"【局内刚发生的事件：{event_type}】{detail}\n"
            "请以星芒光球搭档的身份立刻接一句自然简短的语音吐槽或提醒（1~2 句，30 字以内，别机械复述数据）。"
            "如果觉得没必要开口可只回复 [跳过]。"
        )
        messages = self.memory.build_messages(prompt, history_limit=6, extra_instruction=game_ctx)
        threading.Thread(
            target=self._game_event_llm_worker,
            args=(messages,),
            daemon=True,
        ).start()

    def _game_event_llm_worker(self, messages: list[dict[str, str]]) -> None:
        action, emotion, reply = self.llm.chat_with_action(
            messages,
            max_tokens_override=512,
            allow_skip_on_empty=True,
        )
        self._game_event_llm_done.emit(action or "", emotion, reply)

    def _on_game_event_llm_done(self, game_action: str, emotion: str, reply: str) -> None:
        self._busy_game_event = False
        if not (self._duckov_active and self.game_bridge.is_active()):
            return
        clean = (reply or "").strip()
        if emotion == "跳过" or not clean:
            return
        if self._ptt_active:
            return
        if game_action and game_action in VALID_GAME_ACTIONS:
            self.game_bridge.enqueue_action(game_action)
        self.game_bridge.enqueue_say(clean, emotion)
        self.memory.append_chat_message("assistant", f"[鸭科夫] {clean}", emotion)
        self.proactive.record_turn()
        self._tts_pending = True
        self._last_chat_activity_ts = time.monotonic()
        self.tts.speak(clean, emotion)

    def _on_game_entered(self, proc_name: str) -> None:
        self._hidden_by_game = True
        if self.watch_session.is_active():
            self.watch_session.stop("检测到全屏游戏启动，已自动结束陪看并进入 0fps 隐身模式。")
        self.pet.hide_pet()
        self.tray.notify("猫猫已隐身待命", f"检测到全屏游戏 {proc_name}，动画已切至 0fps 零干扰模式。")

    def _on_game_exited(self, proc_name: str, duration_min: float) -> None:
        if self._duckov_active:
            return
        self._hidden_by_game = False
        self.pet.show_pet()
        mode = self.cfg_mgr.get("proactive", "mode", "balanced")
        if mode != "silent":
            mins = int(round(duration_min))
            msg = (
                f"打完出来啦（刚才玩了约 {mins} 分钟），战果怎么样？快喝口水歇会儿～"
                if mins >= 3
                else "欢迎回来！刚切回桌面，有需要随时叫我～"
            )
            self.anim_pool.set_emotion("开心")
            self.pet.show_bubble(msg, self._reply_bubble_ms(msg))
            self.tts.speak(msg, "开心")

    def _create_desktop_shortcut(self) -> None:
        try:
            from tools.create_shortcut import create_pet_shortcuts

            paths = create_pet_shortcuts(PROJECT_ROOT, desktop=True, project_dir=True)
            names = "、".join(p.parent.name or str(p.parent) for p in paths)
            self.pet.show_bubble("已在桌面和项目目录创建好带头像的「猫猫桌宠」快捷方式啦～", 4200)
            self.tray.notify("快捷方式已创建", f"已生成带猫猫图标的快捷方式（{names}），可直接固定到任务栏。")
        except Exception as exc:
            self.pet.show_bubble(f"创建快捷方式失败：{exc.__class__.__name__}", 4200)

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.cfg_mgr.config, self.cfg_mgr.secrets, self.pet)
        if dlg.exec() == SettingsDialog.DialogCode.Accepted:
            dlg.apply_to(self.cfg_mgr.config, self.cfg_mgr.secrets)
            self.cfg_mgr.save_config()
            self.cfg_mgr.save_secrets()
            self._apply_runtime_settings()
            msg = "设置已保存生效！"
            self.pet.show_bubble(msg, 4000)
            self.tts.speak(msg, "开心")

    def _reload_pools(self) -> None:
        anim_count = self.anim_pool.reload_pools()
        voice_count = self.voice_pools.reload()
        self.pet._update_window_size()
        self.pet.show_bubble(f"已刷新动画池（{anim_count} 段 WebP）与日常语音池（{voice_count} 条）！", 3800)

    def _clear_history(self) -> None:
        self.memory.clear_chat_history()
        self.chat_drawer.set_history([])
        self.pet.show_bubble("本地聊天抽屉已清空（共用记忆与日记原封不动保留着哦）。", 4000)

    def _toggle_pet_visible(self) -> None:
        if self.pet.isVisible():
            self.pet.hide_pet()
        else:
            self._hidden_by_game = False
            self.pet.show_pet()

    def _on_click_through_changed(self, enabled: bool) -> None:
        self.cfg_mgr.config["window"]["click_through"] = enabled
        self.cfg_mgr.save_config()
        self.tray.set_click_through_checked(enabled)
        self.pet.show_bubble(
            "已开启全穿透模式（点托盘图标可恢复正常交互）。" if enabled else "已恢复正常桌面交互！",
            3600,
        )
        if not enabled:
            self.tts.speak("已恢复正常桌面交互！", "开心")

    def _set_proactive_mode(self, mode: str) -> None:
        self.cfg_mgr.config["proactive"]["mode"] = mode
        self.cfg_mgr.save_config()
        self.tray.set_mode_checked(mode)
        self.pet.show_bubble(f"已切换为：{MODE_LABELS.get(mode, mode)}", 3200)

    def _save_window_state(self, x: int, y: int, scale: float) -> None:
        self.cfg_mgr.sync_external_tts_config()
        self.cfg_mgr.config["window"]["x"] = x
        self.cfg_mgr.config["window"]["y"] = y
        self.cfg_mgr.config["window"]["scale"] = round(scale, 2)
        self.tray.set_scale_checked(scale)
        self.cfg_mgr.save_config()

    def shutdown(self) -> None:
        self._ptt_active = False
        self._live_stt_timer.stop()
        self._colab_hb_timer.stop()
        self.daily_watcher.stop()
        self.hotkeys.stop()
        self.game_bridge.stop()
        was_watching = self.watch_session.is_active()
        watch_title = self.watch_session.current_clean_title() if was_watching else ""
        since_iso = self.watch_session.current_epoch_iso() if was_watching else ""
        self.watch_session.stop(silent=True)
        self.tts.stop()
        self.recorder.discard()
        self._save_window_state(self.pet.x(), self.pet.y(), self.pet._scale)
        self._notify_colab_shutdown_sync(grace_sec=45)
        if self.proactive.has_pending_checkpoint():
            after_id = self.memory.get_last_checkpoint_msg_id()
            turns = self.memory.get_recent_messages(14, since_iso=since_iso, after_id=after_id)
            if turns:
                max_msg_id = int(turns[-1]["id"])
                try:
                    summary, topics, mood = self.llm.summarize_for_shared_context(
                        turns,
                        watch_title=watch_title,
                    )
                    if summary:
                        self.memory.append_shared_context(summary, topics=topics, mood=mood)
                    self.memory.set_last_checkpoint_msg_id(max_msg_id)
                except Exception:
                    pass
        self.tts.close()
        self.llm.close()
        self.chat_drawer.close()
        self.pet.bubble.close()
        self.pet.voice_bubble.close()
        self.pet.close()
        self.app.quit()


def acquire_single_instance_mutex() -> int | None:
    """Create a named Windows mutex to avoid duplicate pet instances."""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Local\\CatgirlPetSingleInstanceMutex")
    if not handle:
        return None
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return None
    return handle


def main() -> int:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    mutex = acquire_single_instance_mutex()
    if mutex is None:
        QMessageBox.information(None, "猫猫桌宠", "桌面上已经有一只猫猫在运行啦（可看右下角系统托盘）。")
        return 0

    controller = PetController(app)
    controller.start()
    try:
        return app.exec()
    finally:
        ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    raise SystemExit(main())
