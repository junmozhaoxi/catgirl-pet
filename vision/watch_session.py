"""Phase 2 Watch Mode scheduler: decoupled high-frequency/scene-jump vision observer + selective commentary."""

from __future__ import annotations

import re
import sys
import threading
import time
from collections import deque
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, Signal

from audio.loopback import LoopbackAudioCapture
from audio.stt import STTEngine
from core.llm_client import LLMClient
from core.memory_store import MemoryStore, now_iso

_BROWSER_SUFFIX_RE = re.compile(
    r"(?:\s*[-–—|_]\s*(?:"
    r"哔哩哔哩_bilibili|哔哩哔哩|bilibili|YouTube|爱奇艺|腾讯视频|优酷|芒果TV|"
    r"Google Chrome|Microsoft\u200b?\s*Edge|Edge|Chrome|Firefox|Opera|Brave|VLC media player|PotPlayer|mpv"
    r"))+\s*$",
    re.IGNORECASE,
)
_UNREAD_PREFIX_RE = re.compile(r"^\(\d+\+?\)\s*")


def normalize_video_title(raw_title: str) -> str:
    """Strip browser/player suffix and unread badge to obtain a clean video title anchor."""
    t = (raw_title or "").strip()
    if not t:
        return ""
    t = _UNREAD_PREFIX_RE.sub("", t)
    # Strip trailing platform/browser suffixes iteratively
    for _ in range(3):
        nt = _BROWSER_SUFFIX_RE.sub("", t).strip(" -–—|_")
        if nt == t:
            break
        t = nt
    return t or (raw_title or "").strip()
from vision.screen_capture import (
    WindowInfo,
    build_storyboard_jpeg,
    capture_window_image,
    compute_phash,
    encode_jpeg_720p,
    get_foreground_window_info,
    get_window_info,
    hamming_distance,
    is_privacy_sensitive,
    is_window_minimized,
    is_window_valid,
)


class WatchSession(QObject):
    """Decouples frequent/scene-jump frame observation from selective, low-spam commentary."""

    state_changed = Signal(bool, str)       # (active, summary_text)
    pause_notice = Signal(str)              # privacy/external pause/resume bubble hint
    commentary_ready = Signal(str, str)     # (emotion, reply)
    session_ended = Signal(str)             # reason message
    _vision_obs_ready = Signal()            # emitted when background vision observer adds a note

    def __init__(
        self,
        get_cfg_fn: Callable[[], tuple[dict[str, Any], dict[str, str]]],
        llm: LLMClient,
        stt: STTEngine,
        memory: MemoryStore,
        is_busy_fn: Callable[[], bool],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_cfg = get_cfg_fn
        self._llm = llm
        self._stt = stt
        self._memory = memory
        self._is_busy_fn = is_busy_fn

        self._lock = threading.Lock()
        self._active = False
        self._target: WindowInfo | None = None
        self._enable_audio = True
        self._enable_vision = False

        self._privacy_paused = False
        self._privacy_reason = ""
        self._external_paused = False
        self._tts_or_ptt_suppressed = False

        # Stage A: Vision observer / local multi-frame ring buffer state
        self._last_looked_phash: int | None = None
        self._last_vision_ts: float = 0.0
        self._last_scene_jump_ts: float = 0.0
        self._visual_buf: deque[tuple[float, str]] = deque(maxlen=5)
        self._frame_ring: deque[tuple[float, int, Any]] = deque(maxlen=4)
        self._last_visual_desc: str = ""
        self._last_visual_ts: float = 0.0
        self._has_fresh_visual_obs = False
        self._vision_busy = False

        # Stage B: Audio & commentary evaluation state
        self._transcript_buf: deque[tuple[float, str]] = deque(maxlen=12)
        self._has_fresh_transcript = False
        self._recent_comments: deque[str] = deque(maxlen=4)

        self._last_spoken_ts: float = 0.0
        self._last_eval_ts: float = 0.0
        self._comment_busy = False
        self._capturing_frame = False
        self._last_audio_notice_ts: float = 0.0
        self._started_ts: float = 0.0
        self._watch_epoch_iso: str = ""
        self._active_clean_title: str = ""

        self._loopback = LoopbackAudioCapture(
            chunk_sec=6.0,
            on_chunk=self._on_audio_chunk,
            on_status=self._on_audio_status,
        )

        self._tick_timer = QTimer(self)
        self._tick_timer.timeout.connect(self._on_tick)
        self._vision_obs_ready.connect(self._on_vision_obs_ready)

    def is_active(self) -> bool:
        return self._active

    def target_window(self) -> WindowInfo | None:
        return self._target

    def current_epoch_iso(self) -> str:
        return self._watch_epoch_iso

    def current_clean_title(self) -> str:
        if self._active_clean_title:
            return self._active_clean_title
        if self._target is not None:
            return normalize_video_title(self._target.title)
        return ""

    def _reset_buffers_for_new_video(self, clean_title: str, now: float) -> None:
        """Clear stale visual, audio, and recent commentary buffers when switching to a new video."""
        self._last_looked_phash = None
        self._last_vision_ts = 0.0
        self._last_scene_jump_ts = 0.0
        self._visual_buf.clear()
        self._frame_ring.clear()
        self._last_visual_desc = ""
        self._last_visual_ts = 0.0
        self._has_fresh_visual_obs = False
        self._transcript_buf.clear()
        self._has_fresh_transcript = False
        self._recent_comments.clear()
        self._watch_epoch_iso = now_iso()
        self._active_clean_title = clean_title
        self._last_spoken_ts = now - 15.0
        self._last_eval_ts = now - 8.0

    def mark_spoken_completed(self) -> None:
        """Reset commentary cooldown anchor when TTS finishes speaking so cooldown measures true quiet time."""
        with self._lock:
            if not self._active:
                return
            now = time.monotonic()
            if now > self._last_spoken_ts:
                self._last_spoken_ts = now

    def start(self, win: WindowInfo, enable_audio: bool = True, enable_vision: bool = False) -> None:
        """Start watching the selected target window."""
        if self._active:
            self.stop(silent=True)

        cfg, _ = self._get_cfg()
        watch_cfg = cfg.get("watch", {})
        interval_ms = max(1200, int(round(float(watch_cfg.get("frame_interval_sec", 2.5)) * 1000)))
        chunk_sec = float(watch_cfg.get("audio_chunk_sec", 6.0))
        now = time.monotonic()

        with self._lock:
            self._active = True
            self._target = win
            self._enable_audio = bool(enable_audio)
            self._enable_vision = bool(enable_vision)
            self._privacy_paused = False
            self._privacy_reason = ""
            self._external_paused = False
            self._vision_busy = False
            self._comment_busy = False
            self._started_ts = now
            self._reset_buffers_for_new_video(normalize_video_title(win.title), now)

        self._loopback.configure(chunk_sec=chunk_sec)
        self._sync_audio_suppression()
        if self._enable_audio:
            self._loopback.start()

        self._tick_timer.start(interval_ms)
        self.state_changed.emit(True, f"陪看中：{win.display_label()}")
        QTimer.singleShot(300, self._on_tick)

    def stop(self, reason: str = "", silent: bool = False) -> None:
        """Stop watching and tear down loopback audio and timers cleanly."""
        was_active = self._active
        self._tick_timer.stop()
        self._loopback.stop()
        with self._lock:
            self._active = False
            self._target = None
            self._privacy_paused = False
            self._privacy_reason = ""
            self._has_fresh_visual_obs = False
            self._has_fresh_transcript = False
        if was_active:
            self.state_changed.emit(False, "")
            if reason and not silent:
                self.session_ended.emit(reason)

    def apply_settings(self) -> None:
        """Apply updated watch interval / chunk length on the fly."""
        if not self._active:
            return
        cfg, _ = self._get_cfg()
        watch_cfg = cfg.get("watch", {})
        interval_ms = max(1200, int(round(float(watch_cfg.get("frame_interval_sec", 2.5)) * 1000)))
        self._tick_timer.setInterval(interval_ms)
        self._loopback.configure(float(watch_cfg.get("audio_chunk_sec", 6.0)))

    def set_audio_suppressed(self, suppressed: bool) -> None:
        self._tts_or_ptt_suppressed = bool(suppressed)
        self._sync_audio_suppression()

    def set_paused_external(self, paused: bool) -> None:
        self._external_paused = bool(paused)
        self._sync_audio_suppression()

    def _sync_audio_suppression(self) -> None:
        should_mute = self._tts_or_ptt_suppressed or self._privacy_paused or self._external_paused
        self._loopback.set_suppressed(should_mute)

    def _on_audio_status(self, msg: str) -> None:
        now = time.monotonic()
        if now - self._last_audio_notice_ts < 45.0:
            return
        self._last_audio_notice_ts = now
        if sys.stderr is not None:
            print(f"[catgirl-pet] {msg}", file=sys.stderr)

    def _on_audio_chunk(self, wav_bytes: bytes) -> None:
        if not self._active or self._privacy_paused or self._external_paused:
            return
        threading.Thread(
            target=self._transcribe_chunk_worker,
            args=(wav_bytes,),
            daemon=True,
        ).start()

    def _transcribe_chunk_worker(self, wav_bytes: bytes) -> None:
        text = self._stt.transcribe_media_chunk(wav_bytes)
        if not text:
            return
        now = time.monotonic()
        with self._lock:
            if not self._active:
                return
            self._transcript_buf.append((now, text))
            self._has_fresh_transcript = True

    def _recent_transcript_text(self, max_age_sec: float = 55.0) -> str:
        cutoff = time.monotonic() - max_age_sec
        with self._lock:
            lines = [txt for ts, txt in self._transcript_buf if ts >= cutoff]
        return " / ".join(lines[-5:])

    def _recent_visual_timeline(self, max_age_sec: float = 90.0, limit: int = 4) -> list[str]:
        now = time.monotonic()
        cutoff = now - max_age_sec
        with self._lock:
            items = [(ts, desc) for ts, desc in self._visual_buf if ts >= cutoff][-limit:]
        lines: list[str] = []
        for ts, desc in items:
            ago = max(0, int(round(now - ts)))
            label = "刚刚" if ago <= 3 else f"{ago}秒前"
            lines.append(f"[{label}] {desc}")
        return lines

    def get_live_watch_context(self) -> str:
        """Return compact live watch timeline for injection when the user speaks/chats."""
        if not self._active or self._target is None:
            return ""
        parts = [f"当前正在陪用户一起看窗口：《{self._target.title}》（{self._target.process_name}）"]
        if self._privacy_paused:
            parts.append("（当前因切到私密/非目标页面，画面与收音已自动隐私暂停）")
            return "\n".join(parts)
        transcript = self._recent_transcript_text(60.0)
        if transcript:
            parts.append(f"最近听到的视频声音/台词：{transcript}")
        timeline = self._recent_visual_timeline(max_age_sec=90.0, limit=3)
        if timeline:
            parts.append("近期看到的画面变化：\n" + "\n".join(timeline))
        elif self._recent_comments:
            parts.append("刚刚陪看聊过的片段：" + " | ".join(list(self._recent_comments)[-3:]))
        return "\n".join(parts)

    def capture_and_describe_now(self, fallback_foreground: bool = True) -> tuple[bool, str, str]:
        """On-demand capture & vision describe (for B5 key or chat-with-screen)."""
        cfg, _ = self._get_cfg()
        watch_cfg = cfg.get("watch", {})
        keywords = list(watch_cfg.get("privacy_keywords", []))
        processes = list(watch_cfg.get("privacy_processes", []))
        max_h = int(watch_cfg.get("max_height", 720))
        quality = int(watch_cfg.get("jpeg_quality", 78))

        win = self._target if (self._active and self._target is not None) else None
        if win is None and fallback_foreground:
            win = get_foreground_window_info()
        if win is None:
            return False, "", "没找到可抓屏的目标窗口哦。"

        fg = get_foreground_window_info()
        hit_fg, reason_fg = is_privacy_sensitive(fg, keywords, processes)
        hit_tgt, reason_tgt = is_privacy_sensitive(win, keywords, processes)
        if hit_fg or hit_tgt:
            rule = reason_fg or reason_tgt
            return False, win.title, f"检测到隐私敏感窗口（{rule}），为保护隐私已拦截这次抓屏。"

        img = capture_window_image(win.hwnd)
        if img is None:
            return False, win.title, "没抓到这个窗口的画面（可能被最小化或受系统保护层遮挡）。"

        jpeg = encode_jpeg_720p(img, max_height=max_h, quality=quality)
        ok, desc = self._llm.describe_frame(
            jpeg,
            window_title=win.title,
            transcript_hint=self._recent_transcript_text(40.0),
        )
        if not ok:
            return False, win.title, desc
        now = time.monotonic()
        with self._lock:
            self._last_visual_desc = desc
            self._last_visual_ts = now
            self._visual_buf.append((now, desc))
        return True, win.title, desc

    def _on_tick(self) -> None:
        if not self._active or self._target is None:
            return
        if self._external_paused:
            return

        hwnd = self._target.hwnd
        if not is_window_valid(hwnd):
            self.stop("目标视频窗口已关闭，陪看模式已自动结束啦～")
            return

        refreshed = get_window_info(hwnd)
        if refreshed is not None:
            self._target = refreshed

        cfg, _ = self._get_cfg()
        watch_cfg = cfg.get("watch", {})
        keywords = list(watch_cfg.get("privacy_keywords", []))
        processes = list(watch_cfg.get("privacy_processes", []))

        fg = get_foreground_window_info()
        hit_fg, reason_fg = is_privacy_sensitive(fg, keywords, processes)
        hit_tgt, reason_tgt = is_privacy_sensitive(self._target, keywords, processes)
        minimized = is_window_minimized(hwnd)

        should_privacy_pause = hit_fg or hit_tgt or minimized
        if should_privacy_pause:
            reason = reason_fg or reason_tgt or ("目标窗口已最小化" if minimized else "私密页面")
            if not self._privacy_paused:
                self._privacy_paused = True
                self._privacy_reason = reason
                self._sync_audio_suppression()
                self.pause_notice.emit(f"检测到「{reason}」，陪看截屏与听台词已自动隐私暂停～")
            return
        elif self._privacy_paused:
            self._privacy_paused = False
            self._privacy_reason = ""
            self._sync_audio_suppression()
            self.pause_notice.emit("已切回安全画面，陪看模式继续啦～")

        # Detect switching to a new video/tab inside the same locked browser/player window
        new_clean_title = normalize_video_title(self._target.title)
        if new_clean_title and self._active_clean_title and new_clean_title != self._active_clean_title:
            now_mono = time.monotonic()
            with self._lock:
                self._reset_buffers_for_new_video(new_clean_title, now_mono)
            # Clear stale loopback audio chunks so previous video's dialogue won't bleed in
            self._loopback.set_suppressed(True)
            self._sync_audio_suppression()
            self.state_changed.emit(True, f"陪看中：{self._target.display_label()}")

        # Stage A: capture frame & decide whether vision_model should inspect (frequent + scene-jump)
        if not self._capturing_frame:
            self._capturing_frame = True
            threading.Thread(
                target=self._capture_frame_worker,
                args=(hwnd, dict(watch_cfg)),
                daemon=True,
            ).start()

        # Stage B: selective commentary evaluation
        self._maybe_trigger_commentary(cfg, watch_cfg)

    def _on_vision_obs_ready(self) -> None:
        if not self._active or self._privacy_paused or self._external_paused:
            return
        cfg, _ = self._get_cfg()
        self._maybe_trigger_commentary(cfg, cfg.get("watch", {}))

    def _should_inspect_frame(
        self,
        phash: int,
        now: float,
        phash_threshold: int,
        scene_change_phash: int,
        vision_interval_sec: float,
        vision_min_gap_sec: float,
    ) -> tuple[bool, bool]:
        """Return (should_call_vision, is_scene_jump) based on pHash change and elapsed time."""
        if self._last_looked_phash is None:
            return True, True
        dist = hamming_distance(self._last_looked_phash, phash)
        if dist < phash_threshold:
            return False, False
        elapsed = now - self._last_vision_ts
        if dist >= scene_change_phash and elapsed >= vision_min_gap_sec:
            return True, True
        if elapsed >= vision_interval_sec:
            return True, False
        return False, False

    def _capture_frame_worker(self, hwnd: int, watch_cfg: dict[str, Any]) -> None:
        try:
            img = capture_window_image(hwnd)
            if img is None:
                return
            phash = compute_phash(img)
            now = time.monotonic()

            phash_threshold = max(2, int(watch_cfg.get("phash_threshold", 8)))
            scene_change_phash = max(phash_threshold + 2, int(watch_cfg.get("scene_change_phash", 18)))
            vision_interval_sec = max(3.0, float(watch_cfg.get("vision_interval_sec", 10.0)))
            vision_min_gap_sec = max(2.0, float(watch_cfg.get("vision_min_gap_sec", 4.0)))
            max_h = int(watch_cfg.get("max_height", 720))
            quality = int(watch_cfg.get("jpeg_quality", 78))
            direct_multiframe = bool(watch_cfg.get("direct_multiframe", True))

            if direct_multiframe and self._enable_vision:
                # Zero-cost local frame ring: collect distinct recent frames in memory without calling vision API yet
                with self._lock:
                    if not self._active or not self._enable_vision:
                        return
                    prev_hash = self._frame_ring[-1][1] if self._frame_ring else None
                    prev_ts = self._frame_ring[-1][0] if self._frame_ring else 0.0
                dist = hamming_distance(prev_hash, phash) if prev_hash is not None else 64
                if prev_hash is None or dist >= phash_threshold or (now - prev_ts) >= max(4.5, vision_min_gap_sec):
                    thumb = img if img.mode == "RGB" else img.convert("RGB")
                    tw, th = thumb.size
                    if tw > 640 and tw > 0:
                        nh = max(1, int(round(th * (640.0 / float(tw)))))
                        thumb = thumb.resize((640, nh))
                    with self._lock:
                        if not self._active:
                            return
                        self._frame_ring.append((now, phash, thumb))
                        self._last_looked_phash = phash
                        self._last_vision_ts = now
                        self._has_fresh_visual_obs = True
                        if dist >= scene_change_phash:
                            self._last_scene_jump_ts = now
                    self._vision_obs_ready.emit()
                return

            with self._lock:
                if not self._active or not self._enable_vision or self._vision_busy:
                    return
                should_look, is_jump = self._should_inspect_frame(
                    phash,
                    now,
                    phash_threshold,
                    scene_change_phash,
                    vision_interval_sec,
                    vision_min_gap_sec,
                )
                if not should_look:
                    return
                vision_ready, _ = self._llm.is_vision_ready()
                if not vision_ready:
                    return
                self._vision_busy = True
                title = self._target.title if self._target else ""

            jpeg = encode_jpeg_720p(img, max_height=max_h, quality=quality)
            self._vision_observer_worker(jpeg, phash, title, is_jump)
        finally:
            self._capturing_frame = False

    def _vision_observer_worker(self, jpeg: bytes, phash: int, title: str, is_jump: bool) -> None:
        try:
            transcript_hint = self._recent_transcript_text(35.0)
            ok, desc = self._llm.describe_frame(jpeg, window_title=title, transcript_hint=transcript_hint)
            now = time.monotonic()
            with self._lock:
                self._last_vision_ts = now
                if not ok or not desc or not self._active:
                    return
                self._last_looked_phash = phash
                self._last_visual_desc = desc
                self._last_visual_ts = now
                self._visual_buf.append((now, desc))
                self._has_fresh_visual_obs = True
                if is_jump:
                    self._last_scene_jump_ts = now
            self._vision_obs_ready.emit()
        finally:
            with self._lock:
                self._vision_busy = False

    def _maybe_trigger_commentary(self, cfg: dict[str, Any], watch_cfg: dict[str, Any]) -> None:
        mode = str(cfg.get("proactive", {}).get("mode", "balanced")).strip().lower()
        if mode == "silent":
            return
        if self._comment_busy or self._is_busy_fn() or self._tts_or_ptt_suppressed:
            return
        if self._privacy_paused or self._external_paused:
            return

        spoken_cooldown = (
            float(watch_cfg.get("talkative_cooldown_sec", 20))
            if mode == "talkative"
            else float(watch_cfg.get("balanced_cooldown_sec", 90))
        )
        skip_retry = float(watch_cfg.get("skip_retry_sec", 10.0))
        eval_gap = min(skip_retry, 8.0) if mode == "talkative" else max(15.0, skip_retry)

        now = time.monotonic()
        if (now - self._last_spoken_ts) < max(8.0, spoken_cooldown):
            return
        if (now - self._last_eval_ts) < eval_gap:
            return

        direct_multiframe = bool(watch_cfg.get("direct_multiframe", True))
        vision_ready, _ = self._llm.is_vision_ready()
        use_direct = direct_multiframe and self._enable_vision and vision_ready

        with self._lock:
            has_audio = self._has_fresh_transcript
            has_visual = self._has_fresh_visual_obs
            if not has_audio and not has_visual:
                return
            title_snapshot = self._target.title if self._target else ""
            recent_comments = list(self._recent_comments)
            is_recent_jump = (now - self._last_scene_jump_ts) <= 8.0
            cutoff_frames = now - 45.0
            frame_snapshots = (
                [(ts, im.copy()) for ts, _, im in self._frame_ring if ts >= cutoff_frames][-4:]
                if use_direct
                else []
            )
            self._has_fresh_transcript = False
            self._has_fresh_visual_obs = False

        transcript_hint = self._recent_transcript_text(55.0)
        visual_timeline = [] if use_direct else self._recent_visual_timeline(max_age_sec=90.0, limit=4)
        if not transcript_hint and not visual_timeline and not frame_snapshots:
            return

        self._comment_busy = True
        self._last_eval_ts = now
        threading.Thread(
            target=self._commentary_worker,
            args=(
                title_snapshot,
                transcript_hint,
                visual_timeline,
                is_recent_jump,
                recent_comments,
                frame_snapshots,
                int(watch_cfg.get("jpeg_quality", 82)),
                mode,
            ),
            daemon=True,
        ).start()

    def _commentary_worker(
        self,
        title: str,
        transcript: str,
        visual_timeline: list[str],
        is_recent_jump: bool,
        recent_comments: list[str],
        frame_snapshots: list[tuple[float, Any]] | None = None,
        jpeg_quality: int = 82,
        proactive_mode: str = "balanced",
    ) -> None:
        try:
            frames_list = frame_snapshots or []
            if not transcript and not visual_timeline and not frames_list:
                return

            clean_title = normalize_video_title(title)
            obs_lines = [f"当前视频窗口标题（片名锚点）：《{clean_title[:90]}》"]
            storyboard_jpeg = b""
            if frames_list:
                now_ref = frames_list[-1][0]
                labeled_frames: list[tuple[Any, str]] = []
                for ts, im in frames_list:
                    ago = max(0, int(round(now_ref - ts)))
                    lbl = "NOW" if ago <= 1 else f"-{ago}s"
                    labeled_frames.append((im, lbl))
                storyboard_jpeg = build_storyboard_jpeg(labeled_frames, quality=max(78, int(jpeg_quality)))
                obs_lines.append(
                    f"附图是按时间顺序拼成的最近 {len(labeled_frames)} 帧连环画（从左到右、从上到下，左上角标了时间如 #1 -8s 到 #{len(labeled_frames)} NOW）。请直接看图里的正片画面、人物微表情、动作变化和正片字幕！"
                )
            elif visual_timeline:
                obs_lines.append("连续画面观察：\n" + "\n".join(visual_timeline))
            if is_recent_jump:
                obs_lines.append("提示：刚刚画面发生了明显切镜/大变化。")
            if transcript:
                obs_lines.append(f"近期听到的台词/声音（音频识别可能有轻微同音/数字误差）：{transcript}")
            if recent_comments:
                obs_lines.append("你刚刚已经吐槽过的句子（别重复）：" + " | ".join(recent_comments))

            if proactive_mode == "talkative":
                pacing_rule = (
                    "4. 当前为【话痨解说档】：遇到有梗、好笑、操作亮眼、情绪到位或有反差的瞬间，就自然短评 1 句（严格控制在 30 字以内，开头直接带裸情绪标签如 [吐槽] [开心] [惊讶] [思考] [委屈]，不要加反引号、星号或成堆 emoji，不要写两三句长篇大论）；\n"
                    "5. 如果只是纯过场、重复画面或没什么新鲜点，请直接只回复 [跳过]。"
                )
            else:
                pacing_rule = (
                    "4. 当前为【克制陪伴档】：默认保持安静陪看！请非常挑剔——平淡过场、普通对话、常规走路/交代背景等 70%～80% 的时刻都请直接只回复 [跳过]，不要为了显得在看而硬挤一句话！\n"
                    "5. 只有出现明显反转、高燃名场面、强烈笑点或情绪高潮时，才像真朋友一样轻轻接 1 句精炼短评（严格控制在 25 字以内、最多 1 个句子，开头直接带裸情绪标签如 [吐槽] [开心] [惊讶] [思考] [委屈]，不要加反引号、星号或成堆 emoji）。"
                )

            extra_inst = (
                "你现在正坐在用户旁边一起看上面这个视频，处于后台持续观察模式——宁缺毋滥，不要打断用户看正片的沉浸感！\n"
                "请先判断现在是不是有意思、值得开口的瞬间：\n"
                "1. 请以【正片画面、人物微表情/动作变化与主线台词】为主，弹幕仅作偶尔轻度点缀，不要连续几轮只围绕弹幕玩梗。\n"
                "2. 请优先以当前窗口标题作为片名锚点，不要把上一部视频或历史热记忆里的片名套用到当前视频上。\n"
                "3. 听到的具体数字/倒计时/年份若不太确定，请用自然模糊表述（如“倒计时”“关键读数”），避免复述听偏的精确数字。\n"
                + pacing_rule
            )
            prompt = "\n".join(obs_lines)
            epoch_iso = self._watch_epoch_iso
            messages = self._memory.build_messages(
                prompt,
                history_limit=6,
                extra_instruction=extra_inst,
                history_since_iso=epoch_iso,
            )
            if storyboard_jpeg:
                emotion, reply = self._llm.comment_on_watch_frames(
                    storyboard_jpeg,
                    messages,
                    frame_count=len(frames_list),
                    temperature=0.78,
                )
            else:
                emotion, reply = self._llm.chat(messages, max_tokens_override=120, temperature_override=0.8)
            now = time.monotonic()
            self._last_eval_ts = now
            if emotion == "跳过" or not reply:
                return
            if not self._active or self._privacy_paused or self._external_paused:
                return

            with self._lock:
                self._recent_comments.append(reply[:50])
                self._last_spoken_ts = now
            self.commentary_ready.emit(emotion, reply)
        finally:
            self._comment_busy = False
