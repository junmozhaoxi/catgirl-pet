"""Windows WASAPI system audio loopback capture with TTS echo suppression and silence gating."""

from __future__ import annotations

import io
import threading
import time
import wave
from typing import Callable

import numpy as np

from audio.recorder import resample_audio_f32


def _to_mono_16k_int16(
    raw_bytes: bytes,
    channels: int,
    src_rate: int,
) -> tuple[np.ndarray, float]:
    """Convert interleaved int16 PCM bytes to mono 16kHz int16 array and return (samples, rms)."""
    pcm = np.frombuffer(raw_bytes, dtype=np.int16)
    if pcm.size == 0:
        return np.empty(0, dtype=np.int16), 0.0
    if channels > 1:
        usable = (pcm.size // channels) * channels
        if usable == 0:
            return np.empty(0, dtype=np.int16), 0.0
        mono_f32 = pcm[:usable].reshape(-1, channels).astype(np.float32).mean(axis=1) / 32768.0
    else:
        mono_f32 = pcm.astype(np.float32) / 32768.0

    rms = float(np.sqrt(np.mean(mono_f32 * mono_f32))) if mono_f32.size else 0.0

    if src_rate != 16000 and mono_f32.size > 1:
        mono_f32 = resample_audio_f32(mono_f32, src_rate, 16000)

    clipped = np.clip(mono_f32 * 32767.0, -32768.0, 32767.0).astype(np.int16)
    return clipped, rms


def _pack_wav_16k(samples: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


class LoopbackAudioCapture:
    """Captures default Windows WASAPI output loopback in chunks when non-silent and unsuppressed."""

    def __init__(
        self,
        chunk_sec: float = 6.0,
        rms_threshold: float = 0.008,
        on_chunk: Callable[[bytes], None] | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        self._chunk_sec = max(3.0, min(15.0, float(chunk_sec)))
        self._rms_threshold = max(0.001, float(rms_threshold))
        self._on_chunk = on_chunk
        self._on_status = on_status

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False

        self._suppressed = False
        self._suppress_until = 0.0
        self._clear_buffer_flag = False

    def configure(self, chunk_sec: float) -> None:
        with self._lock:
            self._chunk_sec = max(3.0, min(15.0, float(chunk_sec)))

    def set_suppressed(self, suppressed: bool, tail_guard_sec: float = 0.7) -> None:
        """Mute capture during catgirl TTS playback or PTT recording to avoid echo feedback."""
        with self._lock:
            if suppressed:
                self._suppressed = True
                self._clear_buffer_flag = True
            else:
                self._suppressed = False
                self._suppress_until = time.monotonic() + max(0.0, tail_guard_sec)
                self._clear_buffer_flag = True

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        with self._lock:
            if self.is_running():
                return True
            self._stop_event.clear()
            self._clear_buffer_flag = True
            self._running = True
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False
        th = self._thread
        if th is not None and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=2.0)
        self._thread = None

    def _emit_status(self, msg: str) -> None:
        if self._on_status:
            try:
                self._on_status(msg)
            except Exception:
                pass

    def _run_loop(self) -> None:
        try:
            import pyaudiowpatch as pyaudio
        except Exception as exc:
            self._running = False
            self._emit_status(f"未检测到 pyaudiowpatch，已跳过系统音频回环：{exc}")
            return

        backoff_sec = 2.0
        while not self._stop_event.is_set():
            pa = None
            stream = None
            try:
                pa = pyaudio.PyAudio()
                dev = pa.get_default_wasapi_loopback()
                channels = max(1, int(dev.get("maxInputChannels") or 2))
                src_rate = max(8000, int(round(float(dev.get("defaultSampleRate") or 48000))))
                frames_per_buffer = max(512, int(src_rate * 0.1))  # 100ms block

                stream = pa.open(
                    format=pyaudio.paInt16,
                    channels=channels,
                    rate=src_rate,
                    frames_per_buffer=frames_per_buffer,
                    input=True,
                    input_device_index=int(dev["index"]),
                )
                backoff_sec = 2.0

                pcm_chunks: list[np.ndarray] = []
                total_samples = 0
                active_blocks = 0
                total_blocks = 0

                while not self._stop_event.is_set():
                    raw = stream.read(frames_per_buffer, exception_on_overflow=False)
                    with self._lock:
                        now = time.monotonic()
                        suppressed = self._suppressed or (now < self._suppress_until)
                        clear_req = self._clear_buffer_flag
                        self._clear_buffer_flag = False
                        chunk_sec = self._chunk_sec

                    if suppressed or clear_req:
                        pcm_chunks.clear()
                        total_samples = 0
                        active_blocks = 0
                        total_blocks = 0
                        if suppressed:
                            continue

                    mono_16k, rms = _to_mono_16k_int16(raw, channels, src_rate)
                    if mono_16k.size == 0:
                        continue

                    total_blocks += 1
                    if rms >= self._rms_threshold:
                        active_blocks += 1

                    # Wait until actual speech/sound begins before accumulating a window
                    if not pcm_chunks and rms < self._rms_threshold:
                        total_blocks = 0
                        active_blocks = 0
                        continue

                    pcm_chunks.append(mono_16k)
                    total_samples += int(mono_16k.size)

                    target_samples = int(16000 * chunk_sec)
                    if total_samples >= target_samples:
                        voiced_ratio = active_blocks / max(1, total_blocks)
                        if voiced_ratio >= 0.12 and self._on_chunk is not None:
                            merged = np.concatenate(pcm_chunks, axis=0)
                            wav_bytes = _pack_wav_16k(merged)
                            try:
                                self._on_chunk(wav_bytes)
                            except Exception:
                                pass
                        pcm_chunks.clear()
                        total_samples = 0
                        active_blocks = 0
                        total_blocks = 0
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                self._emit_status(f"系统音频回环暂时不可用，将自动重试：{exc}")
                if self._stop_event.wait(backoff_sec):
                    break
                backoff_sec = min(10.0, backoff_sec * 1.5)
            finally:
                if stream is not None:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                if pa is not None:
                    try:
                        pa.terminate()
                    except Exception:
                        pass

        self._running = False
