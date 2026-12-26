"""Offline daily voice pool loader and privacy-safe foreground scene watcher."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import json
import random
import time
from pathlib import Path
from typing import Any, Callable

import psutil
from PySide6.QtCore import QObject, QTimer, Signal

BLOCKED_SCENE = "__blocked__"

CHAT_PROCESSES = {
    "qq.exe",
    "tim.exe",
    "wechat.exe",
    "weixin.exe",
}

BROWSER_PROCESSES = {
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "arc.exe",
    "opera.exe",
}

LOCAL_PLAYER_PROCESSES = {
    "potplayermini64.exe",
    "potplayer64.exe",
    "vlc.exe",
    "mpv.exe",
    "mpc-hc64.exe",
}

OFFICE_PROCESSES = {
    "notepad.exe",
    "notepad++.exe",
    "winword.exe",
    "excel.exe",
    "powerpnt.exe",
    "wps.exe",
    "acrobat.exe",
    "acrord32.exe",
    "photoshop.exe",
    "obsidian.exe",
    "typora.exe",
}

MUSIC_PROCESSES = {
    "qqmusic.exe",
    "cloudmusic.exe",
    "spotify.exe",
    "lx-music-desktop.exe",
}

GAME_LAUNCHER_PROCESSES = {
    "steam.exe",
    "epicgameslauncher.exe",
    "wegame.exe",
    "tgp_daemon.exe",
    "hyp.exe",
    "battle.net.exe",
    "ubisoftconnect.exe",
    "eaapp.exe",
    "eadesktop.exe",
}

VIDEO_SITE_KEYWORDS = (
    "bilibili",
    "哔哩哔哩",
    "youtube",
    "爱奇艺",
    "iqiyi",
    "腾讯视频",
    "优酷",
    "youku",
    "芒果tv",
    "mgtv",
    "抖音",
    "douyin",
)

VIDEO_BROWSE_KEYWORDS = (
    "首页",
    "动态",
    "搜索",
    "分区",
    "频道",
    "热门",
    "排行榜",
    "发现",
    "history",
    "历史记录",
    "稍后再看",
    "订阅",
    "home",
    "search",
    "feed",
    "哔哩哔哩 (゜-゜)つロ 干杯~-bilibili",
)

LAUNCHER_TITLE_KEYWORDS = ("鹰角", "明日方舟", "终末地", "hypergryph", "arknights")


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


@dataclass(frozen=True)
class VoiceLine:
    scene_id: str
    phase: str
    emotion: str
    text: str
    wav_path: Path


class VoicePoolStore:
    """Loads pre-rendered daily voice lines from assets/voice_pools/manifest.json."""

    def __init__(self, pool_dir: Path) -> None:
        self.pool_dir = Path(pool_dir)
        self._lines: dict[str, list[VoiceLine]] = {}
        self._last_picked: dict[tuple[str, str], Path] = {}
        self.reload()

    def reload(self) -> int:
        self._lines = {}
        manifest_path = self.pool_dir / "manifest.json"
        if not manifest_path.exists():
            return 0
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return 0

        raw_items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            return 0

        total = 0
        base_resolved = self.pool_dir.resolve()
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            scene_id = str(entry.get("scene_id") or "").strip()
            phase = str(entry.get("phase") or "any").strip() or "any"
            emotion = str(entry.get("emotion") or "开心").strip() or "开心"
            text = str(entry.get("text") or "").strip()
            rel_file = str(entry.get("file") or "").strip().replace("\\", "/")
            if not scene_id or not text or not rel_file or ".." in rel_file.split("/"):
                continue
            wav_path = (base_resolved / rel_file).resolve()
            try:
                wav_path.relative_to(base_resolved)
            except ValueError:
                continue
            if not wav_path.exists() or wav_path.stat().st_size < 256:
                continue
            self._lines.setdefault(scene_id, []).append(
                VoiceLine(
                    scene_id=scene_id,
                    phase=phase,
                    emotion=emotion,
                    text=text,
                    wav_path=wav_path,
                )
            )
            total += 1
        return total

    def count(self) -> int:
        return sum(len(v) for v in self._lines.values())

    def list_lines(self, scene_id: str) -> list[VoiceLine]:
        return list(self._lines.get(scene_id) or [])

    def pick(self, scene_id: str, phase: str = "any") -> VoiceLine | None:
        items = self._lines.get(scene_id) or []
        if not items:
            return None
        if phase and phase != "any":
            candidates = [x for x in items if x.phase == phase]
            if not candidates:
                candidates = [x for x in items if x.phase == "any"]
            if not candidates:
                candidates = items
        else:
            candidates = items

        key = (scene_id, phase or "any")
        last_path = self._last_picked.get(key)
        if len(candidates) > 1 and last_path is not None:
            filtered = [x for x in candidates if x.wav_path != last_path]
            if filtered:
                candidates = filtered

        chosen = random.choice(candidates)
        self._last_picked[key] = chosen.wav_path
        return chosen


def classify_foreground(
    proc_name: str,
    title: str,
    privacy_procs: list[str] | set[str],
    privacy_kws: list[str] | set[str],
    meeting_procs: list[str] | set[str],
) -> str | None:
    """Classify the foreground app/window into a daily scene ID or BLOCKED_SCENE."""
    proc_low = (proc_name or "").strip().lower()
    if not proc_low:
        return None

    priv_proc_set = {p.strip().lower() for p in privacy_procs if p and p.strip()}
    meet_proc_set = {p.strip().lower() for p in meeting_procs if p and p.strip()}

    # 1. Meeting software always silenced
    if proc_low in meet_proc_set:
        return BLOCKED_SCENE

    # 2. Chat apps: strictly identified by process name ONLY (never inspect title)
    if proc_low in CHAT_PROCESSES:
        return "chat_app"

    # 3. Other privacy processes
    if proc_low in priv_proc_set:
        return BLOCKED_SCENE

    title_str = (title or "").strip()
    title_low = title_str.lower()

    # 4. Privacy keyword check on window title
    for kw in privacy_kws:
        kw_clean = (kw or "").strip().lower()
        if kw_clean and kw_clean in title_low:
            return BLOCKED_SCENE

    # 5. Game launchers (including Hypergryph / Arknights launcher variants)
    if (
        proc_low in GAME_LAUNCHER_PROCESSES
        or proc_low.startswith("hypergryph")
        or (proc_low == "launcher.exe" and any(k in title_low for k in LAUNCHER_TITLE_KEYWORDS))
    ):
        return "game_launcher"

    # 6. Local video players
    if proc_low in LOCAL_PLAYER_PROCESSES:
        return "video_invite"

    # 7. Browsers: distinguish video watching / video site browsing / other web surfing
    if proc_low in BROWSER_PROCESSES:
        if any(site in title_low for site in VIDEO_SITE_KEYWORDS):
            if (
                any(bkw in title_low for bkw in VIDEO_BROWSE_KEYWORDS)
                or title_low.startswith("bilibili -")
                or title_low == "bilibili"
                or title_low.startswith("youtube -")
                or title_low == "youtube"
            ):
                return "web_video"
            return "video_invite"
        return "web_other"

    # 8. Office / document / editor apps
    if proc_low in OFFICE_PROCESSES:
        return "office_doc"

    # 9. Music players
    if proc_low in MUSIC_PROCESSES:
        return "music"

    return None


class DailyCompanionWatcher(QObject):
    """Polls foreground window (privacy-safe) and idle duration to emit pre-rendered daily voice lines."""

    voice_line_triggered = Signal(str, str, str)  # (emotion, text, wav_path)

    def __init__(
        self,
        pool_store: VoicePoolStore,
        get_cfg_fn: Callable[[], tuple[dict[str, Any], dict[str, str]]],
        is_suppressed_fn: Callable[[], bool],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._pool_store = pool_store
        self._get_cfg = get_cfg_fn
        self._is_suppressed = is_suppressed_fn
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32

        self._started_ts = time.monotonic()
        self._cur_scene: str | None = None
        self._scene_entered_ts = self._started_ts
        self._scene_arrive_fired = False
        self._scene_next_stay_ts = 0.0

        self._last_any_speak_ts = 0.0
        self._next_talkative_speak_ts = 0.0
        self._last_video_invite_ts = 0.0
        self._is_afk = False

        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def _get_idle_seconds(self) -> float:
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not self._user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        tick_now = self._kernel32.GetTickCount() & 0xFFFFFFFF
        elapsed_ms = (tick_now - (lii.dwTime & 0xFFFFFFFF)) & 0xFFFFFFFF
        return elapsed_ms / 1000.0

    def _get_foreground_info(self) -> tuple[str, str]:
        """Return (process_name, window_title). Skips GetWindowTextW completely for chat apps."""
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd:
            return "", ""
        pid = wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return "", ""
        try:
            proc_name = psutil.Process(pid.value).name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return "", ""

        # Strict privacy guarantee: never read window title of chat apps
        if proc_name.strip().lower() in CHAT_PROCESSES:
            return proc_name, ""

        buf_len = self._user32.GetWindowTextLengthW(hwnd)
        if buf_len <= 0:
            return proc_name, ""
        buf = ctypes.create_unicode_buffer(min(buf_len + 1, 512))
        self._user32.GetWindowTextW(hwnd, buf, len(buf))
        return proc_name, buf.value

    def _emit_line(
        self,
        scene_id: str,
        phase: str,
        now_m: float,
        *,
        allow_ambient_mix: bool,
        late_night_hour: int,
        generic_prob: float = 0.25,
        late_night_prob: float = 0.35,
        disabled_scenes: set[str] | None = None,
    ) -> bool:
        if disabled_scenes and scene_id in disabled_scenes:
            return False
        target_scene = scene_id
        target_phase = phase

        hour = datetime.now().hour
        if scene_id not in ("video_invite", "afk_idle") and hour >= late_night_hour and random.random() < late_night_prob:
            if not disabled_scenes or "late_night" not in disabled_scenes:
                target_scene = "late_night"
                target_phase = "any"
        elif allow_ambient_mix and scene_id not in ("video_invite", "afk_idle") and random.random() < generic_prob:
            if not disabled_scenes or "daily_ambient" not in disabled_scenes:
                target_scene = "daily_ambient"
                target_phase = "any"

        line = self._pool_store.pick(target_scene, target_phase)
        if line is None and target_scene != scene_id:
            line = self._pool_store.pick(scene_id, phase)
        if line is None:
            return False

        self._last_any_speak_ts = now_m
        if scene_id == "video_invite":
            self._last_video_invite_ts = now_m
        self.voice_line_triggered.emit(line.emotion, line.text, str(line.wav_path))
        return True

    def _on_tick(self) -> None:
        cfg, _ = self._get_cfg()
        pro_cfg = cfg.get("proactive", {})
        mode = str(pro_cfg.get("mode", "balanced"))
        if mode == "silent" or not bool(pro_cfg.get("daily_voice_enabled", True)):
            return
        if self._pool_store.count() == 0:
            return
        if self._is_suppressed():
            return

        now_m = time.monotonic()
        watch_cfg = cfg.get("watch", {})
        late_night_hour = int(pro_cfg.get("late_night_hour", 23))
        disabled_scenes = {str(s).strip() for s in (pro_cfg.get("disabled_daily_scenes") or []) if str(s).strip()}
        if mode == "custom":
            afk_sec = max(60.0, float(pro_cfg.get("custom_afk_idle_sec", 300)))
            video_cd = max(60.0, float(pro_cfg.get("custom_video_invite_cooldown_sec", 900)))
            c_min = max(10.0, float(pro_cfg.get("custom_idle_min_sec", 180)))
            c_max = max(c_min, float(pro_cfg.get("custom_idle_max_sec", 360)))
            t_min, t_max = c_min, c_max
            min_gap = c_min
            arrive_dwell = max(5.0, float(pro_cfg.get("custom_switch_dwell_sec", 30)))
            stay_first_gap = max(30.0, float(pro_cfg.get("custom_first_stay_sec", 300)))
            stay_repeat_gap = max(30.0, float(pro_cfg.get("custom_repeat_stay_sec", 600)))
            generic_prob = max(0.0, min(1.0, float(pro_cfg.get("custom_generic_prob", 0.25))))
            late_night_prob = max(0.0, min(1.0, float(pro_cfg.get("custom_late_night_prob", 0.30))))
        else:
            afk_sec = max(60.0, float(pro_cfg.get("afk_idle_sec", 300)))
            video_cd = max(60.0, float(pro_cfg.get("video_invite_cooldown_sec", 900)))
            t_min = max(10.0, float(pro_cfg.get("talkative_min_gap_sec", 30)))
            t_max = max(t_min, float(pro_cfg.get("talkative_max_gap_sec", 50)))
            min_gap = (
                t_min
                if mode == "talkative"
                else float(pro_cfg.get("balanced_min_gap_sec", 300))
            )
            arrive_dwell = 12.0 if mode == "talkative" else 30.0
            stay_first_gap = t_min if mode == "talkative" else 300.0
            stay_repeat_gap = t_min if mode == "talkative" else 450.0
            generic_prob = 0.25
            late_night_prob = 0.35

        def _emit(scene_id: str, phase: str, *, allow_ambient_mix: bool) -> bool:
            return self._emit_line(
                scene_id,
                phase,
                now_m,
                allow_ambient_mix=allow_ambient_mix,
                late_night_hour=late_night_hour,
                generic_prob=generic_prob,
                late_night_prob=late_night_prob,
                disabled_scenes=disabled_scenes,
            )

        # 1. Inspect foreground app first so privacy/meeting/video always blocks AFK chatter
        proc_name, title = self._get_foreground_info()
        scene = classify_foreground(
            proc_name,
            title,
            watch_cfg.get("privacy_processes", []),
            watch_cfg.get("privacy_keywords", []),
            pro_cfg.get("meeting_processes", []),
        )
        if scene == BLOCKED_SCENE:
            return

        # 2. Check system AFK / return transitions
        idle_sec = self._get_idle_seconds()
        if not self._is_afk and idle_sec >= afk_sec and scene != "video_invite":
            self._is_afk = True
            self._cur_scene = None
            self._scene_arrive_fired = False
            _emit("afk_idle", "afk", allow_ambient_mix=False)
            return
        if self._is_afk and idle_sec < 10.0:
            self._is_afk = False
            _emit("afk_idle", "return", allow_ambient_mix=False)
            return
        if self._is_afk:
            return

        # 3. Track foreground scene dwell timers
        def _schedule_next_random() -> float:
            wait_sec = random.uniform(t_min, t_max)
            self._next_talkative_speak_ts = now_m + wait_sec
            return wait_sec

        if scene != self._cur_scene:
            self._cur_scene = scene
            self._scene_entered_ts = now_m
            self._scene_arrive_fired = False
            self._scene_next_stay_ts = now_m + stay_first_gap
            return

        dwell_sec = now_m - self._scene_entered_ts

        # Unclassified window / desktop / Antigravity: stay quiet in balanced mode,
        # chat from local daily_ambient pool in talkative/custom modes.
        if not scene:
            if mode not in ("talkative", "custom"):
                return
            min_boot = 12.0 if mode == "talkative" else min(arrive_dwell, t_min)
            if (now_m - self._started_ts) < min_boot or dwell_sec < min_boot:
                return
            if self._next_talkative_speak_ts > 0.0 and now_m < self._next_talkative_speak_ts:
                return
            if _emit("daily_ambient", "any", allow_ambient_mix=False):
                _schedule_next_random()
            return

        if dwell_sec < arrive_dwell:
            return

        if scene == "video_invite":
            if not self._scene_arrive_fired and (now_m - self._last_video_invite_ts) >= video_cd:
                self._scene_arrive_fired = True
                if _emit("video_invite", "any", allow_ambient_mix=False) and mode in ("talkative", "custom"):
                    _schedule_next_random()
            return

        if mode == "talkative":
            if self._next_talkative_speak_ts > 0.0 and now_m < self._next_talkative_speak_ts:
                return
        elif self._last_any_speak_ts > 0.0 and (now_m - self._last_any_speak_ts) < min_gap:
            return

        if not self._scene_arrive_fired:
            self._scene_arrive_fired = True
            if _emit(scene, "arrive", allow_ambient_mix=True):
                gap = _schedule_next_random() if mode == "talkative" else stay_first_gap
                self._scene_next_stay_ts = now_m + gap
            else:
                self._scene_next_stay_ts = now_m + stay_first_gap
        elif now_m >= self._scene_next_stay_ts:
            if _emit(scene, "stay", allow_ambient_mix=True):
                gap = _schedule_next_random() if mode == "talkative" else stay_repeat_gap
                self._scene_next_stay_ts = now_m + gap
            else:
                self._scene_next_stay_ts = now_m + stay_repeat_gap
