"""TTS engine: phrase cache -> pipelined sentence-by-sentence Colab custom voice -> automatic edge-tts fallback."""

from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import re
import threading
from pathlib import Path
from typing import Any

import edge_tts
import httpx
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

PUNCT_STRIP_RE = re.compile(r"[\s，。！？、,.!?~～…“”\"'（）()【】\[\]:：；;—\-]+")
SENTENCE_END_RE = re.compile(r"(?<=[。！？!?；;\n])\s*")
CLAUSE_SPLIT_RE = re.compile(r"(?<=[，,、…～~])\s*")


def split_tts_sentences(text: str, min_split_len: int = 24, max_chunks: int = 4) -> list[str]:
    """Split longer replies into natural playable chunks so the first sentence starts speaking ASAP."""
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return []
    if len(clean) <= min_split_len:
        return [clean]

    raw_parts = [p.strip() for p in SENTENCE_END_RE.split(clean) if p.strip()]
    if len(raw_parts) <= 1 and len(clean) > 32:
        # No terminal punctuation in a long utterance: split gently on commas/pauses
        raw_parts = [p.strip() for p in CLAUSE_SPLIT_RE.split(clean) if p.strip()]

    if len(raw_parts) <= 1:
        return [clean]

    # Merge tiny fragments (< 6 visible chars) with neighbors so we don't fire micro-requests
    merged: list[str] = []
    for part in raw_parts:
        vis_len = len(PUNCT_STRIP_RE.sub("", part))
        if not merged:
            merged.append(part)
        elif vis_len < 6 or (len(PUNCT_STRIP_RE.sub("", merged[-1])) < 8 and len(merged[-1]) + len(part) <= 26):
            merged[-1] += part
        else:
            merged.append(part)

    # Cap total chunks by merging trailing parts so latency and network overhead stay bounded
    while len(merged) > max_chunks:
        tail = merged.pop()
        merged[-1] += tail

    return merged


class TTSEngine(QObject):
    """Synthesizes speech off the UI thread with sentence-pipelined playback and instant barge-in."""

    speaking_started = Signal()
    speaking_finished = Signal()
    tts_notice = Signal(str)
    _audio_chunk_ready = Signal(int, str)  # (seq_id, file_path)
    _stream_finished = Signal(int)         # (seq_id,)

    def __init__(
        self,
        phrase_cache_dir: Path,
        temp_audio_dir: Path,
        get_cfg_fn: Any,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.phrase_cache_dir = Path(phrase_cache_dir)
        self.temp_audio_dir = Path(temp_audio_dir)
        self.phrase_cache_dir.mkdir(parents=True, exist_ok=True)
        self.temp_audio_dir.mkdir(parents=True, exist_ok=True)
        self._get_cfg = get_cfg_fn

        self._seq = 0
        self._is_speaking = False
        self._play_queue: deque[str] = deque()
        self._stream_done_for_seq = True
        self._synth_count = 0
        self._http = httpx.Client(
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
        )

        self._player = QMediaPlayer(self)
        self._audio_out = QAudioOutput(self)
        self._player.setAudioOutput(self._audio_out)
        self._player.mediaStatusChanged.connect(self._on_media_status)
        self._audio_chunk_ready.connect(self._enqueue_and_play_on_main)
        self._stream_finished.connect(self._on_stream_finished_on_main)
        self.sync_volume()
        self._prune_temp_audio_cache()

    def close(self) -> None:
        """Stop playback and close pooled HTTP connections."""
        self.stop()
        try:
            self._http.close()
        except Exception:
            pass

    def _prune_temp_audio_cache(
        self,
        max_files: int = 200,
        max_bytes: int = 30 * 1024 * 1024,
    ) -> None:
        """Keep temp_audio bounded by file count and total size using mtime LRU eviction."""
        try:
            active_paths = {str(Path(p).resolve()) for p in list(self._play_queue)}
            cur_src = self._player.source().toLocalFile()
            if cur_src:
                active_paths.add(str(Path(cur_src).resolve()))
            entries: list[tuple[int, int, Path]] = []
            total_size = 0
            for p in self.temp_audio_dir.iterdir():
                if not p.is_file():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                entries.append((st.st_mtime_ns, st.st_size, p))
                total_size += st.st_size
            if len(entries) <= max_files and total_size <= max_bytes:
                return
            entries.sort(key=lambda item: item[0])  # oldest first
            remaining = len(entries)
            for _mtime, sz, p in entries:
                if remaining <= max_files and total_size <= max_bytes:
                    break
                if str(p.resolve()) in active_paths:
                    continue
                try:
                    p.unlink()
                    remaining -= 1
                    total_size -= sz
                except OSError:
                    pass
        except Exception:
            pass

    def sync_volume(self) -> None:
        cfg, _ = self._get_cfg()
        vol = float(cfg.get("tts", {}).get("volume", 0.85))
        self._audio_out.setVolume(max(0.0, min(1.0, vol)))

    def stop(self) -> None:
        """Immediately interrupt playback, clear queued chunks, and invalidate in-flight synthesis."""
        self._seq += 1
        self._play_queue.clear()
        self._stream_done_for_seq = True
        if self._player.playbackState() != QMediaPlayer.PlaybackState.StoppedState:
            self._player.stop()
        self._player.setSource(QUrl())
        if self._is_speaking:
            self._is_speaking = False
            self.speaking_finished.emit()

    def speak(self, text: str, emotion: str = "开心") -> None:
        """Synthesize and play text (pipelined by sentence for long replies) unless TTS is disabled."""
        cfg, secrets = self._get_cfg()
        tts_cfg = cfg.get("tts", {})
        if not tts_cfg.get("enabled", True):
            return
        clean_text = (text or "").strip()
        if not clean_text:
            return

        self.stop()
        self.sync_volume()
        self._seq += 1
        my_seq = self._seq
        self._stream_done_for_seq = False

        # 1. Check local F-drive custom voice phrase cache first (0ms latency)
        norm = PUNCT_STRIP_RE.sub("", clean_text)
        if norm:
            for ext in (".wav", ".mp3", ".ogg"):
                candidate = self.phrase_cache_dir / f"{norm}{ext}"
                if candidate.exists():
                    self._stream_done_for_seq = True
                    self._enqueue_and_play_on_main(my_seq, str(candidate))
                    return

        # 2. Split long replies so the first sentence starts speaking ASAP while next sentences prefetch
        sentences = split_tts_sentences(clean_text)
        worker = threading.Thread(
            target=self._synthesize_pipeline_worker,
            args=(my_seq, sentences, emotion, dict(tts_cfg), dict(secrets)),
            daemon=True,
        )
        worker.start()

    def play_local_file(self, file_path: Path | str) -> bool:
        """Play a pre-rendered local audio file with zero synthesis latency and full barge-in/signal support."""
        cfg, _ = self._get_cfg()
        if not cfg.get("tts", {}).get("enabled", True):
            return False
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            return False
        self.stop()
        self.sync_volume()
        self._seq += 1
        my_seq = self._seq
        self._stream_done_for_seq = True
        self._enqueue_and_play_on_main(my_seq, str(path))
        return True

    def speak_phrase_only(self, text: str) -> bool:
        """Play matching text strictly from local phrase_cache; returns False if missing (never falls back online)."""
        norm = PUNCT_STRIP_RE.sub("", (text or "").strip())
        if not norm:
            return False
        for ext in (".wav", ".mp3", ".ogg"):
            candidate = self.phrase_cache_dir / f"{norm}{ext}"
            if candidate.exists():
                return self.play_local_file(candidate)
        return False

    def _synthesize_one(
        self,
        text: str,
        emotion: str,
        tts_cfg: dict[str, Any],
        secrets: dict[str, str],
        use_colab: bool,
    ) -> tuple[str | None, bool]:
        """Synthesize one chunk and return (file_path_or_None, colab_still_healthy)."""
        provider = str(tts_cfg.get("provider") or "auto").strip().lower()
        colab_url = str(tts_cfg.get("colab_endpoint") or "").strip() if (use_colab and provider in ("auto", "colab")) else ""
        if colab_url and not colab_url.rstrip("/").endswith("/tts"):
            colab_url = colab_url.rstrip("/") + "/tts"
        colab_token = str(secrets.get("colab_token") or "").strip()
        colab_timeout = max(25.0, float(tts_cfg.get("colab_timeout_sec", 30.0)))

        # Channel A1: OpenAI-compatible /v1/audio/speech (local Qwen3-TTS/GPT-SoVITS/CosyVoice or 3rd-party cloud)
        if provider == "openai_compat":
            custom_base = str(tts_cfg.get("custom_base_url") or "").strip().rstrip("/")
            if custom_base:
                speech_url = custom_base if custom_base.endswith("/audio/speech") else f"{custom_base}/audio/speech"
                c_model = str(tts_cfg.get("custom_model") or "tts-1").strip()
                c_voice = str(tts_cfg.get("custom_voice") or "alloy").strip()
                c_timeout = max(10.0, float(tts_cfg.get("custom_timeout_sec", 30.0)))
                c_key = str(secrets.get("tts_api_key") or "").strip()
                key = hashlib.sha1(f"oai:{speech_url}:{c_model}:{c_voice}:{text}".encode("utf-8")).hexdigest()[:16]
                for ext in (".mp3", ".wav"):
                    cached = self.temp_audio_dir / f"tts_{key}{ext}"
                    if cached.exists() and cached.stat().st_size > 256:
                        return str(cached), use_colab
                headers = {"Content-Type": "application/json"}
                if c_key:
                    headers["Authorization"] = f"Bearer {c_key}"
                try:
                    resp = self._http.post(
                        speech_url,
                        headers=headers,
                        json={"model": c_model, "input": text, "voice": c_voice, "response_format": "mp3"},
                        timeout=c_timeout,
                    )
                    if resp.status_code < 400 and len(resp.content) > 256:
                        ctype = resp.headers.get("content-type", "").lower()
                        ext = ".wav" if "wav" in ctype else ".mp3"
                        out_path = self.temp_audio_dir / f"tts_{key}{ext}"
                        out_path.write_bytes(resp.content)
                        self._maybe_prune_cache()
                        return str(out_path), use_colab
                    self.tts_notice.emit(f"自定义 TTS 返回异常（HTTP {resp.status_code}），已临时切回 Edge-TTS。")
                except Exception as exc:
                    self.tts_notice.emit(f"自定义 TTS 连接失败（{exc.__class__.__name__}），已自动切回 Edge-TTS。")

        # Channel A2: Colab custom voice server (with disk cache for repeated short lines)
        if colab_url:
            key = hashlib.sha1(f"colab:{emotion}:{text}".encode("utf-8")).hexdigest()[:16]
            for ext in (".mp3", ".wav"):
                cached = self.temp_audio_dir / f"tts_{key}{ext}"
                if cached.exists() and cached.stat().st_size > 256:
                    return str(cached), True

            headers = {
                "Content-Type": "application/json",
                "ngrok-skip-browser-warning": "1",
            }
            if colab_token:
                headers["Authorization"] = f"Bearer {colab_token}"
            try:
                resp = self._http.post(
                    colab_url,
                    headers=headers,
                    json={"text": text, "emotion": emotion},
                    timeout=colab_timeout,
                )
                if resp.status_code < 400 and len(resp.content) > 256:
                    ctype = resp.headers.get("content-type", "").lower()
                    ext = ".wav" if "wav" in ctype else ".mp3"
                    out_path = self.temp_audio_dir / f"tts_{key}{ext}"
                    out_path.write_bytes(resp.content)
                    self._maybe_prune_cache()
                    return str(out_path), True
                if resp.status_code == 401:
                    self.tts_notice.emit("云服务器 TTS 鉴权失败（HTTP 401）：请核对设置里的云服务器 Token，已临时切回 Edge-TTS。")
                else:
                    self.tts_notice.emit(f"云服务器 TTS 返回异常（HTTP {resp.status_code}），已临时切回 Edge-TTS。")
            except httpx.TimeoutException:
                self.tts_notice.emit(f"云服务器 TTS 超过 {colab_timeout:.0f}s 未返回，已临时切回 Edge-TTS。")
            except Exception as exc:
                self.tts_notice.emit(f"云服务器语音端点未连接（{exc.__class__.__name__}），已自动切回 Edge-TTS 播放～")
            use_colab = False

        # Channel B: Zero-VRAM Edge-TTS fallback
        voice = str(tts_cfg.get("fallback_edge_voice") or "zh-CN-XiaoyiNeural")
        rate = str(tts_cfg.get("fallback_edge_rate") or "+5%")
        key = hashlib.sha1(f"edge:{voice}:{rate}:{text}".encode("utf-8")).hexdigest()[:16]
        out_path = self.temp_audio_dir / f"edge_{key}.mp3"
        try:
            if not out_path.exists() or out_path.stat().st_size < 128:
                async def _save() -> None:
                    comm = edge_tts.Communicate(text=text, voice=voice, rate=rate)
                    await comm.save(str(out_path))
                asyncio.run(_save())
            if out_path.exists():
                self._maybe_prune_cache()
                return str(out_path), use_colab
        except Exception as exc:
            self.tts_notice.emit(f"语音合成失败（{exc.__class__.__name__}），当前仅显示文字气泡。")
        return None, use_colab

    def _maybe_prune_cache(self) -> None:
        self._synth_count += 1
        if self._synth_count % 20 == 0:
            self._prune_temp_audio_cache()

    def _synthesize_pipeline_worker(
        self,
        seq_id: int,
        sentences: list[str],
        emotion: str,
        tts_cfg: dict[str, Any],
        secrets: dict[str, str],
    ) -> None:
        use_colab = bool(str(tts_cfg.get("colab_endpoint") or "").strip())
        try:
            for chunk in sentences:
                if seq_id != self._seq:
                    return
                path, use_colab = self._synthesize_one(chunk, emotion, tts_cfg, secrets, use_colab)
                if seq_id != self._seq:
                    return
                if path:
                    self._audio_chunk_ready.emit(seq_id, path)
        finally:
            if seq_id == self._seq:
                self._stream_finished.emit(seq_id)

    def _start_next_from_queue(self) -> None:
        if not self._play_queue:
            if self._stream_done_for_seq and self._is_speaking:
                self._is_speaking = False
                self.speaking_finished.emit()
            return
        next_file = self._play_queue.popleft()
        self._player.setSource(QUrl.fromLocalFile(next_file))
        if not self._is_speaking:
            self._is_speaking = True
            self.speaking_started.emit()
        self._player.play()

    def _enqueue_and_play_on_main(self, seq_id: int, file_path: str) -> None:
        if seq_id != self._seq:
            return
        self._play_queue.append(file_path)
        if self._player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self._start_next_from_queue()

    def _on_stream_finished_on_main(self, seq_id: int) -> None:
        if seq_id != self._seq:
            return
        self._stream_done_for_seq = True
        if (
            self._is_speaking
            and not self._play_queue
            and self._player.playbackState() != QMediaPlayer.PlaybackState.PlayingState
        ):
            self._is_speaking = False
            self.speaking_finished.emit()

    def _on_media_status(self, status: QMediaPlayer.MediaStatus) -> None:
        if status in (
            QMediaPlayer.MediaStatus.EndOfMedia,
            QMediaPlayer.MediaStatus.InvalidMedia,
        ):
            if self._play_queue:
                self._start_next_from_queue()
            elif self._stream_done_for_seq and self._is_speaking:
                self._is_speaking = False
                self.speaking_finished.emit()
