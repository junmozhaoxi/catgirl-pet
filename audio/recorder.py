"""Microphone recorder using sounddevice with native-rate capture, device selection, and 16kHz resampling."""

from __future__ import annotations

import io
import math
import threading
import wave
from typing import Any

import numpy as np
import sounddevice as sd


def resample_audio_f32(audio: np.ndarray, src_rate: int, dst_rate: int = 16000) -> np.ndarray:
    """Anti-aliased polyphase resampling to dst_rate with linear fallback."""
    if src_rate == dst_rate or audio.size <= 1:
        return np.ascontiguousarray(audio, dtype=np.float32)
    try:
        from scipy.signal import resample_poly

        g = math.gcd(int(src_rate), int(dst_rate))
        up = max(1, int(dst_rate) // g)
        down = max(1, int(src_rate) // g)
        resampled = resample_poly(audio, up, down).astype(np.float32, copy=False)
        return np.ascontiguousarray(resampled, dtype=np.float32)
    except Exception:
        new_len = max(1, int(round(audio.size * dst_rate / float(src_rate))))
        x_old = np.linspace(0.0, 1.0, audio.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
        return np.ascontiguousarray(np.interp(x_new, x_old, audio), dtype=np.float32)


def normalize_mic_audio_f32(audio: np.ndarray) -> np.ndarray:
    """Gentle RMS/peak normalization for quiet speech without boosting pure room noise."""
    if audio.size == 0:
        return audio
    peak = float(np.max(np.abs(audio)))
    if peak < 0.008:
        # Pure background noise or muted mic: do not amplify
        return audio
    rms = float(np.sqrt(np.mean(audio * audio)))
    if rms < 1e-5 or peak >= 0.6:
        return audio
    target_rms = 0.09
    gain = min(6.0, target_rms / rms, 0.88 / peak)
    if gain > 1.05:
        return np.clip(audio * gain, -1.0, 1.0).astype(np.float32, copy=False)
    return audio

_API_PRIORITY = {
    "Windows WASAPI": 0,
    "Windows DirectSound": 1,
    "MME": 2,
    "Windows WDM-KS": 3,
}


def list_input_devices() -> list[tuple[int, str]]:
    """Return available input devices as (device_index, 'Device Name [HostAPI]') sorted by clarity."""
    try:
        devices = sd.query_devices()
        apis = sd.query_hostapis()
    except Exception:
        return []

    rows: list[tuple[int, int, int, str]] = []
    for idx, dev in enumerate(devices):
        if int(dev.get("max_input_channels") or 0) <= 0:
            continue
        name = str(dev.get("name") or "").strip()
        if not name:
            continue
        api_idx = int(dev.get("hostapi") or 0)
        api_name = str(apis[api_idx]["name"]) if 0 <= api_idx < len(apis) else ""
        label = f"{name} [{api_name}]" if api_name else name
        low = name.lower()
        is_mix = 1 if ("立体声混音" in name or "stereo mix" in low or "loopback" in low or "output" in low) else 0
        prio = _API_PRIORITY.get(api_name, 4)
        rows.append((is_mix, prio, idx, label))

    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return [(r[2], r[3]) for r in rows]


def _resolve_device(device_label: str) -> tuple[int | None, int, int]:
    """Resolve configured label to (device_index_or_None, native_samplerate, max_channels)."""
    target = (device_label or "").strip()
    if target:
        for idx, label in list_input_devices():
            if label == target:
                info = sd.query_devices(idx, kind="input")
                sr = max(8000, int(round(float(info.get("default_samplerate") or 48000))))
                ch = max(1, min(2, int(info.get("max_input_channels") or 1)))
                return idx, sr, ch
    try:
        info = sd.query_devices(kind="input")
        sr = max(8000, int(round(float(info.get("default_samplerate") or 44100))))
        ch = max(1, min(2, int(info.get("max_input_channels") or 1)))
        return None, sr, ch
    except Exception:
        return None, 44100, 1


def resample_to_16k_mono_int16(chunks: list[np.ndarray], src_rate: int) -> bytes:
    """Mix channels, remove DC offset, resample from src_rate to 16kHz, and pack WAV bytes."""
    if not chunks:
        return b""
    audio = np.concatenate(chunks, axis=0)
    if audio.size == 0:
        return b""
    if audio.ndim == 2:
        if audio.shape[1] > 1:
            f32 = audio.astype(np.float32).mean(axis=1) / 32768.0
        else:
            f32 = audio[:, 0].astype(np.float32) / 32768.0
    else:
        f32 = audio.astype(np.float32) / 32768.0

    # Strip DC offset & check minimum duration (0.15s)
    f32 = f32 - float(np.mean(f32))
    if f32.size < int(src_rate * 0.15):
        return b""

    f32 = resample_audio_f32(f32, src_rate, 16000)
    if f32.size < int(16000 * 0.15):
        return b""

    f32 = normalize_mic_audio_f32(f32)
    pcm16 = np.clip(f32 * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


class AudioRecorder:
    """Captures microphone audio at its native sample rate into memory and exports 16kHz mono WAV."""

    def __init__(self, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._lock = threading.Lock()
        self._stream: sd.InputStream | None = None
        self._chunks: list[np.ndarray] = []
        self._recording = False
        self._device_name = ""
        self._active_rate = sample_rate
        self.last_error: str = ""

    def set_device(self, device_name: str) -> None:
        with self._lock:
            self._device_name = (device_name or "").strip()

    def start(self) -> bool:
        """Start non-blocking microphone capture at device native sample rate."""
        with self._lock:
            if self._recording:
                return True
            self._chunks = []
            self.last_error = ""
            dev_idx, native_sr, max_ch = _resolve_device(self._device_name)

            def _callback(indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
                if self._recording:
                    self._chunks.append(indata.copy())

            last_exc: Exception | None = None
            for sr_try, ch_try in (
                (native_sr, 1),
                (native_sr, max_ch),
                (16000, 1),
            ):
                try:
                    self._stream = sd.InputStream(
                        device=dev_idx,
                        samplerate=sr_try,
                        channels=ch_try,
                        dtype="int16",
                        callback=_callback,
                    )
                    self._active_rate = sr_try
                    self._recording = True
                    self._stream.start()
                    return True
                except Exception as exc:
                    last_exc = exc
                    self._stream = None

            self._recording = False
            self.last_error = f"麦克风启动失败：{last_exc}"
            return False

    def snapshot_wav(self) -> tuple[bytes, float]:
        """Non-destructively snapshot captured audio so far as (16kHz WAV, duration_sec)."""
        with self._lock:
            if not self._recording or not self._chunks:
                return b"", 0.0
            chunks = list(self._chunks)
            active_rate = max(8000, int(self._active_rate))
        total_frames = sum(int(c.shape[0]) for c in chunks)
        dur_sec = total_frames / float(active_rate)
        if dur_sec < 0.35:
            return b"", dur_sec
        return resample_to_16k_mono_int16(chunks, active_rate), dur_sec

    def stop_and_get_wav(self) -> bytes:
        """Stop recording and return 16kHz mono WAV bytes (empty if nothing captured)."""
        with self._lock:
            self._recording = False
            stream = self._stream
            self._stream = None
            chunks = list(self._chunks)
            self._chunks = []
            active_rate = self._active_rate

        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

        return resample_to_16k_mono_int16(chunks, active_rate)

    def discard(self) -> None:
        """Stop recording immediately without building WAV bytes."""
        with self._lock:
            self._recording = False
            stream = self._stream
            self._stream = None
            self._chunks = []
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
