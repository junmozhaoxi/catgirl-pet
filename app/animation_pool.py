"""Multi-scene animated WebP pool player with lazy on-demand decoding, LRU cache, and 3-tier adaptive FPS."""

from __future__ import annotations

import gc
import math
import random
import threading
import time
from collections import OrderedDict
from pathlib import Path

from PIL import Image, ImageSequence
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap

POOL_NAMES = (
    "idle",
    "rotate",
    "speak",
    "watch",
    "game",
    "night",
    "poke",
    "sit_idle",
    "sit_rotate",
    "sleep_idle",
    "sleep_rotate",
    "transitions",
    "edge",
    "walk",
)

POSTURE_ORDER = ("stand", "sit", "sleep")
POSTURE_BASE_POOL: dict[str, str] = {
    "stand": "idle",
    "sit": "sit_idle",
    "sleep": "sleep_idle",
}
POSTURE_ROTATE_POOL: dict[str, str] = {
    "stand": "rotate",
    "sit": "sit_rotate",
    "sleep": "sleep_rotate",
}

EMOTION_TO_POOL: dict[str, str] = {
    "开心": "speak",
    "吐槽": "speak",
    "惊讶": "poke",
    "思考": "idle",
    "委屈": "idle",
    "困": "night",
}


class WebPClip:
    """Decoded animated WebP clip stored as QPixmap frames + durations."""

    def __init__(self, path: Path, frames: list[QPixmap], durations_ms: list[int]) -> None:
        self.path = path
        self.frames = frames
        self.durations_ms = durations_ms


class AnimationPool(QObject):
    """Manages resident idle animation, periodic rotate pool playback, LRU cache, and 3-tier adaptive FPS."""

    frame_changed = Signal()

    def __init__(
        self,
        pools_dir: Path,
        default_png_path: Path,
        idle_rotate_every: int = 2,
        parent: QObject | None = None,
        max_cached_clips: int = 4,
    ) -> None:
        super().__init__(parent)
        self.pools_dir = Path(pools_dir)
        self.default_png_path = Path(default_png_path)
        # Stores indexed .webp file paths per pool (zero memory until decoded)
        self.pools: dict[str, list[Path]] = {name: [] for name in POOL_NAMES}
        self.default_pixmap = QPixmap(str(self.default_png_path))

        # Bounded LRU cache for decoded QPixmap clips + background QImage prefetch slot
        self._max_cached_clips = max(2, int(max_cached_clips))
        self._cache: OrderedDict[Path, WebPClip] = OrderedDict()
        self._predecoded_lock = threading.Lock()
        self._predecoded: OrderedDict[Path, tuple[list[QImage], list[int]]] = OrderedDict()
        self._prefetching_path: Path | None = None
        self._prefetch_done_for_clip = False

        self._idle_rotate_every = max(0, int(idle_rotate_every))
        self._idle_loops_done = 0
        self._current_pool = "idle"
        self._current_clip: WebPClip | None = None
        self._frame_idx = 0
        self._last_clip_path: dict[str, Path] = {}

        # Posture state machine: stand <-> sit <-> sleep
        self._posture = "stand"
        self._target_posture: str | None = None
        self._transition_queue: list[tuple[str, str]] = []
        self._active_transition: tuple[str, str] | None = None
        self._pending_action_pool: str | None = None
        self._pending_clip_stem: str | None = None
        self._manual_posture_lock = False
        self._auto_sit_after_sec = 180.0
        self._auto_sleep_after_sec = 900.0
        self._demo_loop_active = False
        self._demo_targets: list[str] = []

        self._paused_zero_fps = False
        self._edge_mode = False
        self._walking = False
        self._flip_x = False
        self._watch_mode = False
        self._is_speaking = False
        self._is_active_interaction = False
        self._last_interaction_ts = time.monotonic()
        self._breath_phase = 0.0

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._advance_frame)
        self.reload_pools()
        self._select_clip("idle")
        self._schedule_next_tick()

    def set_idle_rotate_every(self, every: int) -> None:
        self._idle_rotate_every = max(0, int(every))
        self._idle_loops_done = 0

    def cached_clip_count(self) -> int:
        return len(self._cache)

    def reload_pools(self) -> int:
        """Scan assets/webp_pools/* and index .webp paths without decoding all clips upfront."""
        self.pools = {name: [] for name in POOL_NAMES}
        total = 0
        for name in POOL_NAMES:
            folder = self.pools_dir / name
            if not folder.exists():
                continue
            for file in sorted(folder.glob("*.webp")):
                self.pools[name].append(file)
                total += 1
        if self.default_png_path.exists():
            self.default_pixmap = QPixmap(str(self.default_png_path))
        self._cache.clear()
        with self._predecoded_lock:
            self._predecoded.clear()
            self._prefetching_path = None
        self._current_clip = None
        self._idle_loops_done = 0
        self._select_clip(self._current_pool)
        if self.pools.get("speak"):
            self._prefetch_async(self.pools["speak"][0])
        self.frame_changed.emit()
        return total

    @staticmethod
    def _decode_to_qimages(path: Path) -> tuple[list[QImage], list[int]] | None:
        """Thread-safe decode of an animated WebP into QImage frames (safe off the GUI thread)."""
        try:
            qimages: list[QImage] = []
            durations: list[int] = []
            with Image.open(path) as im:
                for frame in ImageSequence.Iterator(im):
                    rgba = frame.convert("RGBA")
                    w, h = rgba.size
                    raw = rgba.tobytes("raw", "RGBA")
                    qimg = QImage(raw, w, h, w * 4, QImage.Format.Format_RGBA8888).copy()
                    qimages.append(qimg)
                    dur = int(frame.info.get("duration", 42) or 42)
                    durations.append(max(25, dur))
            return (qimages, durations) if qimages else None
        except Exception:
            return None

    def _load_clip(self, path: Path) -> WebPClip | None:
        """Return a decoded WebPClip from LRU cache, background prefetch slot, or on-demand decode."""
        cached = self._cache.get(path)
        if cached is not None:
            self._cache.move_to_end(path)
            return cached

        pre: tuple[list[QImage], list[int]] | None = None
        with self._predecoded_lock:
            pre = self._predecoded.pop(path, None)

        if pre is None:
            pre = self._decode_to_qimages(path)
        if pre is None:
            return None

        qimages, durations = pre
        frames = [QPixmap.fromImage(q) for q in qimages]
        clip = WebPClip(path, frames, durations)
        self._cache[path] = clip
        self._cache.move_to_end(path)
        self._trim_cache(self._max_cached_clips, protect_path=path)
        return clip

    def _trim_cache(self, keep_limit: int, protect_path: Path | None = None) -> None:
        """Evict least-recently-used clips above keep_limit while protecting the active clip."""
        cur_path = self._current_clip.path if self._current_clip else None
        protected = {p for p in (cur_path, protect_path) if p is not None}
        evicted = False
        while len(self._cache) > keep_limit:
            victim: Path | None = None
            for k in self._cache.keys():
                if k not in protected:
                    victim = k
                    break
            if victim is None:
                break
            del self._cache[victim]
            evicted = True
        if evicted:
            gc.collect()

    def _prefetch_async(self, path: Path | None) -> None:
        """Decode the next likely clip into QImage off the GUI thread to keep transitions hitch-free."""
        if path is None or path in self._cache:
            return
        with self._predecoded_lock:
            if path in self._predecoded or self._prefetching_path == path:
                return
            self._prefetching_path = path

        def _worker(target: Path) -> None:
            decoded = self._decode_to_qimages(target)
            with self._predecoded_lock:
                if self._prefetching_path == target:
                    self._prefetching_path = None
                if decoded is not None and not self._paused_zero_fps:
                    self._predecoded[target] = decoded
                    self._predecoded.move_to_end(target)
                    while len(self._predecoded) > 2:
                        self._predecoded.popitem(last=False)

        threading.Thread(target=_worker, args=(path,), daemon=True).start()

    def _maybe_prefetch_next(self) -> None:
        """Predict and prefetch the next transition or base clip near the midpoint of the current clip."""
        if self._paused_zero_fps:
            return
        if self._transition_queue:
            src, dst = self._transition_queue[0]
            self._prefetch_async(self._find_transition_path(src, dst))
            return
        if self._demo_loop_active and self._demo_targets:
            steps = self._build_posture_path(self._posture, self._demo_targets[0])
            if steps:
                self._prefetch_async(self._find_transition_path(*steps[0]))
            return
        if self._target_posture and self._target_posture != self._posture:
            steps = self._build_posture_path(self._posture, self._target_posture)
            if steps:
                self._prefetch_async(self._find_transition_path(*steps[0]))
            return
        if self._current_pool in ("rotate", "sit_rotate", "sleep_rotate", "poke", "speak"):
            _, cands = self._resolve_pool_candidates(self._base_pool())
            if cands:
                self._prefetch_async(cands[0])

    def current_posture(self) -> str:
        return self._posture

    def current_pool(self) -> str:
        return self._current_pool

    def current_clip_stem(self) -> str:
        return self._current_clip.path.stem if self._current_clip else ""

    def is_demo_loop_active(self) -> bool:
        return self._demo_loop_active

    def has_posture_assets(self, posture: str) -> bool:
        base = POSTURE_BASE_POOL.get(posture)
        return bool(base and self.pools.get(base))

    def has_edge_assets(self) -> bool:
        return bool(self.pools.get("edge"))

    def has_walk_assets(self) -> bool:
        return bool(self.pools.get("walk"))

    def is_edge_mode(self) -> bool:
        return self._edge_mode

    def is_walking(self) -> bool:
        return self._walking

    def is_flipped_x(self) -> bool:
        return self._flip_x

    def set_walking(self, active: bool, facing_right: bool = False) -> bool:
        """Start or stop continuous treadmill walk loop (horizontally mirrored when walking right)."""
        if active:
            self._edge_mode = False
            self._demo_loop_active = False
            self._active_transition = None
            self._transition_queue.clear()
            self._target_posture = None
            self._pending_action_pool = None
            self._manual_posture_lock = False
            self._posture = "stand"
            self._walking = True
            self._flip_x = bool(facing_right)
            self._last_interaction_ts = time.monotonic()
            if self.has_walk_assets():
                if self._current_pool != "walk":
                    self._select_clip("walk")
            elif self._current_pool != "idle":
                self._select_clip("idle")
            self.frame_changed.emit()
            self._schedule_next_tick()
            return True
        if self._walking:
            self._walking = False
            self._flip_x = False
            self._posture = "stand"
            self._idle_loops_done = 0
            self._select_clip("idle")
            self.frame_changed.emit()
            self._schedule_next_tick()
        return True

    def set_edge_mode(self, active: bool, preferred_stem: str | None = None) -> bool:
        """Toggle window-edge clinging mode (edge_sit_dangle / edge_peek)."""
        if active:
            if not self.has_edge_assets():
                return False
            self._walking = False
            self._flip_x = False
            self._edge_mode = True
            self._demo_loop_active = False
            self._active_transition = None
            self._transition_queue.clear()
            self._target_posture = None
            self._pending_action_pool = None
            self._manual_posture_lock = True
            self._last_interaction_ts = time.monotonic()
            self._select_clip("edge", preferred_stem=preferred_stem)
            self.frame_changed.emit()
            self._schedule_next_tick()
            return True
        if self._edge_mode:
            self._edge_mode = False
            self._manual_posture_lock = False
            self._posture = "stand"
            self._idle_loops_done = 0
            self._select_clip("idle")
            self.frame_changed.emit()
            self._schedule_next_tick()
        return True

    def _find_transition_path(self, src: str, dst: str) -> Path | None:
        target_stem = f"trans_{src}_to_{dst}".lower()
        for path in self.pools.get("transitions", []):
            if path.stem.lower() == target_stem:
                return path
        return None

    def _build_posture_path(self, src: str, dst: str) -> list[tuple[str, str]]:
        if src == dst or src not in POSTURE_ORDER or dst not in POSTURE_ORDER:
            return []
        i_src = POSTURE_ORDER.index(src)
        i_dst = POSTURE_ORDER.index(dst)
        step = 1 if i_dst > i_src else -1
        path: list[tuple[str, str]] = []
        cur = i_src
        while cur != i_dst:
            nxt = cur + step
            path.append((POSTURE_ORDER[cur], POSTURE_ORDER[nxt]))
            cur = nxt
        return path

    def request_posture(
        self,
        target: str,
        *,
        immediate: bool = False,
        manual: bool = False,
        after_pool: str | None = None,
    ) -> bool:
        """Transition smoothly to stand / sit / sleep via transitions/ clips."""
        if target not in POSTURE_ORDER:
            return False
        if self._walking:
            self._walking = False
            self._flip_x = False
        if self._edge_mode:
            self._edge_mode = False
            self._posture = "stand"
        if target != "stand" and not self.has_posture_assets(target):
            return False
        if manual:
            self._demo_loop_active = False
            self._manual_posture_lock = target != "stand"
            self._last_interaction_ts = time.monotonic()
        self._pending_action_pool = after_pool
        if self._posture == target and not self._active_transition and not self._transition_queue:
            if after_pool:
                self._select_clip(after_pool)
                self._pending_action_pool = None
            return True
        self._target_posture = target
        if immediate and not self._active_transition:
            self._begin_transition_to(target)
        else:
            steps = self._build_posture_path(self._posture, target)
            if steps:
                self._prefetch_async(self._find_transition_path(*steps[0]))
        return True

    def start_stand_sit_demo(self) -> bool:
        """Play one seamless full loop across all available postures (stand -> sit -> sleep -> sit -> stand)."""
        if not self.has_posture_assets("sit"):
            return False
        self._manual_posture_lock = False
        self._demo_loop_active = True
        if self.has_posture_assets("sleep"):
            self._demo_targets = ["sit", "sleep", "sit", "stand"]
        else:
            self._demo_targets = ["sit", "stand"]
        self._active_transition = None
        self._transition_queue.clear()
        self._target_posture = None
        self._pending_action_pool = None
        self._posture = "stand"
        self._idle_loops_done = 0
        self._is_active_interaction = True
        self._last_interaction_ts = time.monotonic()
        self._select_clip("idle")
        self.frame_changed.emit()
        self._schedule_next_tick()
        return True

    def stop_demo_loop(self) -> None:
        self._demo_loop_active = False
        self._demo_targets.clear()

    def _begin_transition_to(self, target: str) -> None:
        steps = self._build_posture_path(self._posture, target)
        self._target_posture = None
        if not steps:
            self._enter_posture_base(target)
            return
        self._transition_queue = steps
        self._play_next_transition_step()

    def _play_next_transition_step(self) -> None:
        while self._transition_queue:
            src, dst = self._transition_queue.pop(0)
            clip_path = self._find_transition_path(src, dst)
            clip = self._load_clip(clip_path) if clip_path is not None else None
            if clip and clip.frames:
                self._active_transition = (src, dst)
                self._current_pool = "transitions"
                self._current_clip = clip
                self._frame_idx = 0
                self._prefetch_done_for_clip = False
                self._is_active_interaction = True
                self.frame_changed.emit()
                self._schedule_next_tick()
                return
            # Fallback if transition clip doesn't exist yet
            self._posture = dst
        self._active_transition = None
        self._enter_posture_base(self._posture)

    def _enter_posture_base(self, posture: str) -> None:
        self._posture = posture
        self._idle_loops_done = 0
        if self._pending_action_pool and posture == "stand":
            act = self._pending_action_pool
            stem = self._pending_clip_stem
            self._pending_action_pool = None
            self._pending_clip_stem = None
            if act == "speak" and not self._is_speaking:
                self._select_clip(self._base_pool())
            else:
                self._select_clip(act, preferred_stem=stem)
        else:
            self._select_clip(self._base_pool())
        self.frame_changed.emit()
        self._schedule_next_tick()

    def set_emotion(self, emotion: str) -> None:
        """Switch animation pool based on emotion tag; stay seated/sleeping/walking for chat emotions."""
        if self._edge_mode or self._walking:
            self.mark_interaction()
            return
        target = EMOTION_TO_POOL.get(emotion, "idle")
        if self._posture != "stand":
            # 坐姿或打盹时聊天/日常吐槽不强行站起来打断姿势，仅在受惊(poke)时起身
            if target == "poke":
                self.mark_interaction()
                self.request_posture("stand", immediate=True, after_pool=target)
            else:
                self._last_interaction_ts = time.monotonic()
            return
        self.mark_interaction()
        self._select_clip(target)

    def _pick_next_stem(self, pool_name: str) -> str:
        resolved_pool, candidates = self._resolve_pool_candidates(pool_name)
        if not candidates:
            return ""
        last = self._last_clip_path.get(resolved_pool)
        pool_choices = [p for p in candidates if p != last] if len(candidates) > 1 else candidates
        return random.choice(pool_choices).stem

    def set_pool(self, pool_name: str) -> str:
        if (self._edge_mode and pool_name != "edge") or (self._walking and pool_name != "walk"):
            self.mark_interaction()
            return self.current_clip_stem()
        if pool_name not in POOL_NAMES:
            pool_name = "idle"
        self.mark_interaction()
        if self._posture != "stand" and pool_name in ("poke", "speak", "rotate"):
            stem = self._pick_next_stem(pool_name) if pool_name == "poke" else None
            self._pending_clip_stem = stem
            self.request_posture("stand", immediate=True, after_pool=pool_name)
            return stem or ""
        self._select_clip(pool_name)
        return self.current_clip_stem()

    def mark_interaction(self) -> None:
        self._is_active_interaction = True
        self._last_interaction_ts = time.monotonic()
        self._manual_posture_lock = False
        if self._demo_loop_active:
            self._demo_loop_active = False
        if not self._paused_zero_fps:
            self._schedule_next_tick()

    def _base_pool(self) -> str:
        if self._posture == "sit":
            if self._watch_mode and self.pools.get("watch"):
                return "watch"
            return "sit_idle" if self.pools.get("sit_idle") else "idle"
        if self._posture == "sleep":
            return "sleep_idle" if self.pools.get("sleep_idle") else "idle"
        if self._watch_mode and self.pools.get("watch"):
            return "watch"
        return "idle"

    def set_watch_mode(self, active: bool) -> None:
        self._watch_mode = bool(active)
        if active and self._posture == "stand" and not self.pools.get("watch") and self.has_posture_assets("sit"):
            self.request_posture("sit", immediate=False)
            return
        if not self._paused_zero_fps and self._current_pool in ("idle", "watch", "rotate", "sit_idle"):
            self._select_clip(self._base_pool())
            self.frame_changed.emit()

    def set_speaking(self, speaking: bool) -> None:
        self._is_speaking = bool(speaking)
        if self._edge_mode or self._walking:
            if speaking:
                self.mark_interaction()
            return
        if self._posture != "stand":
            # 坐姿/打盹状态下说话不触发站立说话动画，保持当前姿势与自然轮播
            self._last_interaction_ts = time.monotonic()
            return
        if speaking:
            self.mark_interaction()
            # 正在播放戳一戳专属反应或已经在播说话动画时，不强行覆盖打断
            if self._current_pool in ("poke", "speak"):
                return
            self._select_clip("speak")
        else:
            # 绝不中途截断动画：等当前循环自然播回首尾锚点后再切回待机
            self._last_interaction_ts = time.monotonic()

    def set_zero_fps_paused(self, paused: bool) -> None:
        """0fps sleep mode when hidden in tray or during competitive fullscreen games."""
        self._paused_zero_fps = paused
        if paused:
            self._timer.stop()
            with self._predecoded_lock:
                self._predecoded.clear()
            self._trim_cache(keep_limit=1)
        else:
            self.mark_interaction()
            self._schedule_next_tick()

    def _resolve_pool_candidates(self, pool_name: str) -> tuple[str, list[Path]]:
        if self.pools.get(pool_name):
            return pool_name, self.pools[pool_name]
        if pool_name in ("speak", "poke") and self.pools.get("rotate"):
            return "rotate", self.pools["rotate"]
        if self.pools.get("idle"):
            return "idle", self.pools["idle"]
        if self.pools.get("rotate"):
            return "rotate", self.pools["rotate"]
        return pool_name, []

    def _select_clip(self, pool_name: str, preferred_stem: str | None = None) -> None:
        resolved_pool, candidates = self._resolve_pool_candidates(pool_name)
        self._current_pool = resolved_pool
        if not candidates:
            self._current_clip = None
            self._frame_idx = 0
            return
        chosen_path: Path | None = None
        if preferred_stem:
            for p in candidates:
                if p.stem.lower() == preferred_stem.lower():
                    chosen_path = p
                    break
        if chosen_path is None:
            last = self._last_clip_path.get(resolved_pool)
            pool_choices = [p for p in candidates if p != last] if len(candidates) > 1 else candidates
            chosen_path = random.choice(pool_choices)
        clip = self._load_clip(chosen_path)
        if clip is None:
            self._current_clip = None
            self._frame_idx = 0
            return
        self._last_clip_path[resolved_pool] = chosen_path
        self._current_clip = clip
        self._frame_idx = 0
        self._prefetch_done_for_clip = False

    def current_pixmap(self) -> QPixmap:
        if self._current_clip and self._current_clip.frames:
            return self._current_clip.frames[self._frame_idx % len(self._current_clip.frames)]
        return self.default_pixmap

    def current_breath_offset_y(self) -> float:
        """Gentle breathing float only when falling back to static PNG."""
        if self._current_clip and len(self._current_clip.frames) > 1:
            return 0.0
        return math.sin(self._breath_phase) * 2.5

    def current_fps_tier(self) -> str:
        if self._paused_zero_fps:
            return "0fps"
        if self._walking or self._edge_mode or self._demo_loop_active or self._current_pool in ("rotate", "speak", "poke", "transitions", "sit_rotate", "sleep_rotate", "edge", "walk"):
            return "24-30fps"
        idle_elapsed = time.monotonic() - self._last_interaction_ts
        if idle_elapsed > 10.0:
            return "12-15fps"
        return "24-30fps"

    def _schedule_next_tick(self) -> None:
        if self._paused_zero_fps:
            self._timer.stop()
            return
        idle_elapsed = time.monotonic() - self._last_interaction_ts
        active_pools = ("rotate", "speak", "poke", "transitions", "sit_rotate", "sleep_rotate", "edge", "walk")
        if not self._walking and not self._edge_mode and not self._demo_loop_active and idle_elapsed > 10.0 and self._current_pool not in active_pools:
            self._is_active_interaction = False
            interval = 75  # ~13.3 fps idle throttle
        else:
            if self._current_clip and self._current_clip.durations_ms:
                base_dur = self._current_clip.durations_ms[
                    self._frame_idx % len(self._current_clip.durations_ms)
                ]
                interval = max(33, min(45, base_dur))
            else:
                interval = 40
        self._timer.start(interval)

    def _advance_frame(self) -> None:
        if self._paused_zero_fps:
            return
        if self._current_clip and len(self._current_clip.frames) > 1:
            self._frame_idx += 1
            if not self._prefetch_done_for_clip and self._frame_idx >= len(self._current_clip.frames) // 2:
                self._prefetch_done_for_clip = True
                self._maybe_prefetch_next()
            if self._frame_idx >= len(self._current_clip.frames):
                self._frame_idx = 0
                self._on_clip_loop_finished()
        else:
            self._breath_phase += 0.14 if not self._is_active_interaction else 0.08
        self.frame_changed.emit()
        self._schedule_next_tick()

    def _on_clip_loop_finished(self) -> None:
        """Advance posture transitions, demo loop, auto-idle posture, or pool rotation cleanly at loop boundary."""
        if self._edge_mode or self._walking:
            return
        # 1. Active transition step finished
        if self._active_transition is not None:
            _src, dst = self._active_transition
            self._posture = dst
            if self._transition_queue:
                self._play_next_transition_step()
                return
            self._active_transition = None
            if self._demo_loop_active:
                if not self._demo_targets:
                    self._demo_loop_active = False
                self._enter_posture_base(dst)
                return
            self._enter_posture_base(dst)
            return

        # 2. Demo big-loop progression at exact frame 0/end boundary
        if self._demo_loop_active:
            if self._demo_targets:
                next_posture = self._demo_targets.pop(0)
                self._begin_transition_to(next_posture)
                return
            self._demo_loop_active = False

        # 3. Queued posture transition waiting for clean loop boundary
        if self._target_posture and self._target_posture != self._posture:
            self._begin_transition_to(self._target_posture)
            return

        # 4. Automatic idle posture progression (stand -> sit -> sleep)
        idle_elapsed = time.monotonic() - self._last_interaction_ts
        if not self._manual_posture_lock:
            if (
                self._posture == "stand"
                and self._current_pool == "idle"
                and idle_elapsed >= self._auto_sit_after_sec
                and self.has_posture_assets("sit")
            ):
                self._begin_transition_to("sit")
                return
            if (
                self._posture == "sit"
                and self._current_pool == "sit_idle"
                and idle_elapsed >= self._auto_sleep_after_sec
                and self.has_posture_assets("sleep")
            ):
                self._begin_transition_to("sleep")
                return

        # 5. Normal rotation within the current posture pool
        base_pool = self._base_pool()
        rot_pool = POSTURE_ROTATE_POOL.get(self._posture, "rotate")
        if self._current_pool in ("idle", "watch", "sit_idle", "sleep_idle"):
            if self._idle_rotate_every > 0 and self.pools.get(rot_pool):
                self._idle_loops_done += 1
                if self._idle_loops_done >= self._idle_rotate_every:
                    self._idle_loops_done = 0
                    self._select_clip(rot_pool)
            elif len(self.pools.get(self._current_pool, [])) > 1:
                self._select_clip(self._current_pool)
        elif self._current_pool == "speak":
            self._idle_loops_done = 0
            if self._is_speaking:
                self._select_clip("speak")
            else:
                self._select_clip(base_pool)
        elif self._current_pool == "poke":
            self._idle_loops_done = 0
            if self._is_speaking:
                self._select_clip("speak")
            else:
                self._select_clip(base_pool)
        elif self._current_pool in ("rotate", "sit_rotate", "sleep_rotate"):
            self._idle_loops_done = 0
            self._select_clip(base_pool)
        elif len(self.pools.get(self._current_pool, [])) > 1:
            self._select_clip(self._current_pool)
