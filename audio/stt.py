"""Speech-to-text client: zero-VRAM local CPU SenseVoiceSmall (sherpa-onnx) / faster-whisper <-> Colab <-> cloud."""

from __future__ import annotations

import io
import os
import re
import threading
import time
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np

from audio.recorder import resample_audio_f32

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SENSEVOICE_DIR = str(PROJECT_ROOT / "models" / "sensevoice")
DEFAULT_WHISPER_DIR = str(PROJECT_ROOT / "models" / "whisper")


def _resolve_model_dir(raw_dir: str | None, default_dir: str) -> str:
    text = str(raw_dir or "").strip()
    if not text:
        return default_dir
    p = Path(text).expanduser()
    return str(p if p.is_absolute() else (PROJECT_ROOT / p).resolve())

DEFAULT_STT_PROMPT = (
    "以下是普通话简体中文日常对话，包含猫猫、桌宠、B站、三角洲、游戏、视频、陪看、晚安等常用词。"
)

MEDIA_HALLUCINATION_EXACT = {
    "谢谢观看",
    "谢谢大家",
    "感谢观看",
    "字幕由",
    "请不吝点赞",
    "点赞订阅",
    "字幕提供",
    "敬请期待",
    "未完待续",
}

_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|>]+\|>")
_END_PUNCT = set("。！？!?…~～，,；;：:")

DEFAULT_HOTWORD_REPLACEMENTS: dict[str, str] = {
    "妈猫": "猫猫",
    "猫妈": "猫猫",
    "妈么": "猫猫",
    "么么猫": "猫猫",
    "寐寐": "猫猫",
    "捉虫": "桌宠",
    "桌虫": "桌宠",
    "三角州": "三角洲",
}

_SOLO_MAMA_RE = re.compile(r"^(?:妈妈)+([呀啊呢吗啦哦喂嘛～~！!？?。.,，\s]*)$")
_LEADING_CALL_MAMA_RE = re.compile(
    r"^((?:喂|哎|诶|嗨|哈喽)?[，,\s]*)妈妈(?=[，,\s]|你|您|快|帮|看|听|在|来|今|咱|我|给|能|会|要|再|怎|为|刚|这|那|说|讲|陪|玩|别|好|早|晚)"
)


def apply_hotword_fixes(text: str, stt_cfg: dict[str, Any] | None = None) -> str:
    """Apply user hotword replacements and context-aware leading call-name fix without touching normal mentions."""
    out = (text or "").strip()
    if not out:
        return out
    cfg = stt_cfg or {}
    repl = cfg.get("hotword_replacements")
    if not isinstance(repl, dict):
        repl = DEFAULT_HOTWORD_REPLACEMENTS
    # Longest key first to avoid partial overlap
    for wrong, right in sorted(repl.items(), key=lambda kv: len(str(kv[0])), reverse=True):
        w = str(wrong or "").strip()
        r = str(right or "").strip()
        if w and r and w in out:
            out = out.replace(w, r)

    if cfg.get("fix_callname_mama", True):
        m_solo = _SOLO_MAMA_RE.match(out)
        if m_solo:
            cnt = len(out[: len(out) - len(m_solo.group(1))]) // 2
            out = ("猫猫" * max(1, cnt)) + m_solo.group(1)
        else:
            out = _LEADING_CALL_MAMA_RE.sub(r"\1猫猫", out, count=1)
    return out


def _wav_bytes_to_16k_float32(wav_bytes: bytes) -> np.ndarray:
    """Decode WAV bytes in memory to mono 16kHz float32 numpy array without PyAV."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())

    if sampwidth == 2:
        audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 4:
        audio = np.frombuffer(frames, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sampwidth == 1:
        audio = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"不支持的采样位宽：{sampwidth * 8}-bit")

    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)

    if framerate != 16000 and len(audio) > 1:
        audio = resample_audio_f32(audio, framerate, 16000)

    return np.ascontiguousarray(audio, dtype=np.float32)


def _trim_edge_silence(
    audio_16k: np.ndarray,
    sr: int = 16000,
    pad_sec: float = 0.25,
) -> np.ndarray:
    """Gently trim long leading/trailing silence while preserving breathing pads."""
    if audio_16k.size < int(sr * 1.2):
        return audio_16k
    frame = int(sr * 0.02)  # 20ms
    n_frames = audio_16k.size // frame
    if n_frames <= 10:
        return audio_16k
    blocks = audio_16k[: n_frames * frame].reshape(n_frames, frame)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    peak_rms = float(np.max(rms))
    if peak_rms < 0.004:
        return audio_16k
    thresh = max(0.004, peak_rms * 0.06)
    active = np.flatnonzero(rms >= thresh)
    if active.size == 0:
        return audio_16k
    pad_samples = int(sr * pad_sec)
    start = max(0, int(active[0]) * frame - pad_samples)
    end = min(audio_16k.size, int(active[-1] + 1) * frame + pad_samples)
    if end - start < int(sr * 0.2):
        return audio_16k
    return np.ascontiguousarray(audio_16k[start:end], dtype=np.float32)


def _split_long_audio(
    audio_16k: np.ndarray,
    sr: int = 16000,
    max_chunk_sec: float = 22.0,
    min_chunk_sec: float = 10.0,
) -> list[np.ndarray]:
    """Split long utterances (>22s) at natural low-energy pauses so SenseVoice stays in its optimal window."""
    max_samples = int(sr * max_chunk_sec)
    if audio_16k.size <= max_samples:
        return [audio_16k]

    frame = int(sr * 0.02)  # 20ms frame
    min_samples = int(sr * min_chunk_sec)
    tail_merge_samples = int(sr * 4.0)
    chunks: list[np.ndarray] = []
    pos = 0
    total = audio_16k.size

    while pos < total:
        if total - pos <= max_samples:
            chunks.append(np.ascontiguousarray(audio_16k[pos:], dtype=np.float32))
            break

        search_start = pos + min_samples
        search_end = min(total, pos + max_samples)
        # Keep remaining tail at least 3s when possible so the last chunk isn't tiny
        if total - search_end < tail_merge_samples and total - search_start > tail_merge_samples:
            search_end = max(search_start + frame * 10, total - tail_merge_samples)

        segment = audio_16k[search_start:search_end]
        n_frames = segment.size // frame
        if n_frames >= 8:
            blocks = segment[: n_frames * frame].reshape(n_frames, frame)
            rms = np.sqrt(np.mean(blocks * blocks, axis=1))
            # 160ms moving average to locate genuine pause valleys rather than single zero-crossings
            win = min(8, n_frames)
            kernel = np.ones(win, dtype=np.float32) / float(win)
            smooth = np.convolve(rms, kernel, mode="same")
            best_idx = int(np.argmin(smooth))
            cut = search_start + best_idx * frame + frame // 2
        else:
            cut = search_end

        chunks.append(np.ascontiguousarray(audio_16k[pos:cut], dtype=np.float32))
        pos = cut

    return [c for c in chunks if c.size >= int(sr * 0.15)]


def _clean_sensevoice_text(raw: str) -> str:
    cleaned = _SENSEVOICE_TAG_RE.sub("", raw or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _join_chunk_texts(parts: list[str]) -> str:
    out = ""
    for part in parts:
        p = part.strip()
        if not p:
            continue
        if not out:
            out = p
            continue
        if out[-1] in _END_PUNCT:
            out += p
        elif out[-1].isascii() and out[-1].isalnum() and p[0].isascii() and p[0].isalnum():
            out += " " + p
        else:
            out += "，" + p
    return out


class STTEngine:
    """Transcribes WAV bytes via local CPU SenseVoiceSmall / faster-whisper (0 VRAM), Colab, or cloud STT."""

    def __init__(self, get_cfg_fn: Any) -> None:
        self._get_cfg = get_cfg_fn
        self._model_lock = threading.Lock()
        self._transcribe_lock = threading.Lock()
        self._local_model: Any = None
        self._loaded_key: tuple[str, ...] | None = None

    def warmup_async(self, delay_sec: float = 1.2) -> None:
        """Silently preload local CPU STT model in a background thread after UI startup."""
        def _worker() -> None:
            if delay_sec > 0:
                time.sleep(delay_sec)
            try:
                cfg, _ = self._get_cfg()
                stt_cfg = cfg.get("stt", {})
                engine = str(stt_cfg.get("engine") or "local").strip().lower()
                if engine not in ("local", ""):
                    return
                local_model = str(stt_cfg.get("local_model") or "sensevoice").strip().lower()
                if local_model == "sensevoice":
                    model_dir = _resolve_model_dir(stt_cfg.get("sensevoice_model_dir"), DEFAULT_SENSEVOICE_DIR)
                    language = str(stt_cfg.get("sensevoice_language") or "zh").strip() or "zh"
                    self._get_or_load_sensevoice(model_dir, language)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _get_or_load_sensevoice(self, model_dir: str, language: str) -> Any:
        key = ("sensevoice", model_dir, language)
        with self._model_lock:
            if self._local_model is None or self._loaded_key != key:
                try:
                    import sherpa_onnx
                except ImportError as exc:
                    raise RuntimeError(
                        "未安装本地语音依赖 sherpa-onnx（请运行 pip install sherpa-onnx，或在设置中切换为云端 STT）"
                    ) from exc

                base = Path(model_dir)
                model_path = base / "model.int8.onnx"
                if not model_path.exists():
                    model_path = base / "model.onnx"
                tokens_path = base / "tokens.txt"
                if not model_path.exists() or not tokens_path.exists():
                    raise FileNotFoundError(
                        f"未找到 SenseVoiceSmall 模型文件（需要 {base / 'model.int8.onnx'} 和 tokens.txt；"
                        "可运行 python tools/download_sensevoice.py 下载，或在设置中切换云端 STT）"
                    )

                num_threads = min(4, max(2, (os.cpu_count() or 4) // 2))
                self._local_model = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=str(model_path),
                    tokens=str(tokens_path),
                    language=language or "zh",
                    use_itn=True,
                    num_threads=num_threads,
                    provider="cpu",
                    debug=False,
                )
                self._loaded_key = key
            return self._local_model

    def _get_or_load_whisper(self, model_name: str, model_dir: str) -> Any:
        key = ("whisper", model_name, model_dir)
        with self._model_lock:
            if self._local_model is None or self._loaded_key != key:
                from faster_whisper import WhisperModel

                Path(model_dir).mkdir(parents=True, exist_ok=True)
                self._local_model = WhisperModel(
                    model_name,
                    device="cpu",
                    compute_type="int8",
                    download_root=model_dir,
                )
                self._loaded_key = key
            return self._local_model

    def _transcribe_sensevoice(self, audio_16k: np.ndarray, stt_cfg: dict[str, Any], is_media: bool = False) -> str:
        model_dir = _resolve_model_dir(stt_cfg.get("sensevoice_model_dir"), DEFAULT_SENSEVOICE_DIR)
        language = str(stt_cfg.get("sensevoice_language") or "zh").strip() or "zh"
        recognizer = self._get_or_load_sensevoice(model_dir, language)

        trimmed = audio_16k if is_media else _trim_edge_silence(audio_16k, 16000)
        chunks = [trimmed] if is_media else _split_long_audio(trimmed, 16000, max_chunk_sec=22.0, min_chunk_sec=10.0)
        texts: list[str] = []
        for chunk in chunks:
            if chunk.size < 1600:
                continue
            stream = recognizer.create_stream()
            stream.accept_waveform(16000, chunk)
            recognizer.decode_stream(stream)
            piece = _clean_sensevoice_text(stream.result.text)
            if piece:
                texts.append(piece)
        joined = _join_chunk_texts(texts).strip()
        return joined if is_media else apply_hotword_fixes(joined, stt_cfg)

    def _transcribe_whisper(
        self,
        audio_16k: np.ndarray,
        stt_cfg: dict[str, Any],
        is_media: bool = False,
    ) -> str:
        model_name = str(stt_cfg.get("local_model") or "small").strip()
        model_dir = _resolve_model_dir(stt_cfg.get("local_model_dir"), DEFAULT_WHISPER_DIR)
        prompt = str(stt_cfg.get("initial_prompt") or DEFAULT_STT_PROMPT).strip()
        model = self._get_or_load_whisper(model_name, model_dir)
        kwargs: dict[str, Any] = {
            "language": "zh",
            "initial_prompt": prompt,
            "vad_filter": True,
            "vad_parameters": {
                "threshold": 0.35,
                "min_silence_duration_ms": 700,
                "speech_pad_ms": 300,
            },
            "condition_on_previous_text": False,
        }
        if is_media:
            kwargs["beam_size"] = 1
        segments, _ = model.transcribe(audio_16k, **kwargs)
        raw = "".join(seg.text for seg in segments).strip()
        return raw if is_media else apply_hotword_fixes(raw, stt_cfg)

    def _transcribe_local(self, wav_bytes: bytes, stt_cfg: dict[str, Any]) -> tuple[bool, str]:
        local_model = str(stt_cfg.get("local_model") or "sensevoice").strip().lower()
        try:
            audio_16k = _wav_bytes_to_16k_float32(wav_bytes)
            if audio_16k.size < 1600:
                return False, "刚刚声音太短啦，没录到内容哦。"
            with self._transcribe_lock:
                if local_model == "sensevoice":
                    text = self._transcribe_sensevoice(audio_16k, stt_cfg, is_media=False)
                else:
                    text = self._transcribe_whisper(audio_16k, stt_cfg, is_media=False)
            if text:
                return True, text
            return False, "没听清刚刚那句，再贴近麦克风说一遍试试？"
        except Exception as exc:
            return False, f"本机离线语音识别失败：{exc}"

    def transcribe_preview(self, wav_bytes: bytes) -> str:
        """Non-blocking live preview while the PTT key is held (enabled for fast local SenseVoice)."""
        if not wav_bytes:
            return ""
        if not self._transcribe_lock.acquire(blocking=False):
            return ""
        try:
            cfg, _ = self._get_cfg()
            stt_cfg = cfg.get("stt", {})
            engine = str(stt_cfg.get("engine") or "local").strip().lower()
            colab_url = str(stt_cfg.get("colab_endpoint") or "").strip()
            local_model = str(stt_cfg.get("local_model") or "sensevoice").strip().lower()
            if (engine == "colab" and colab_url) or local_model != "sensevoice":
                return ""
            audio_16k = _wav_bytes_to_16k_float32(wav_bytes)
            if audio_16k.size < 4800:  # < 0.3s
                return ""
            return self._transcribe_sensevoice(audio_16k, stt_cfg, is_media=False)
        except Exception:
            return ""
        finally:
            self._transcribe_lock.release()

    def transcribe_media_chunk(self, wav_bytes: bytes) -> str:
        """Non-blocking local CPU transcription for background video loopback chunks."""
        if not wav_bytes:
            return ""
        if not self._transcribe_lock.acquire(blocking=False):
            return ""
        try:
            cfg, _ = self._get_cfg()
            stt_cfg = cfg.get("stt", {})
            local_model = str(stt_cfg.get("local_model") or "sensevoice").strip().lower()
            audio_16k = _wav_bytes_to_16k_float32(wav_bytes)
            if audio_16k.size < 4000:
                return ""
            if local_model == "sensevoice":
                text = self._transcribe_sensevoice(audio_16k, stt_cfg, is_media=True)
            else:
                text = self._transcribe_whisper(audio_16k, stt_cfg, is_media=True)
            cleaned = text.strip(" ，。！？、,.!?~～…")
            if len(cleaned) < 2 or cleaned in MEDIA_HALLUCINATION_EXACT:
                return ""
            return text
        except Exception:
            return ""
        finally:
            self._transcribe_lock.release()

    def _transcribe_colab(
        self,
        wav_bytes: bytes,
        colab_url: str,
        colab_token: str,
        timeout_sec: float,
    ) -> tuple[bool, str]:
        headers = {"ngrok-skip-browser-warning": "1"}
        if colab_token:
            headers["Authorization"] = f"Bearer {colab_token}"
        try:
            with httpx.Client(timeout=timeout_sec) as client:
                resp = client.post(
                    colab_url,
                    headers=headers,
                    files={"file": ("voice.wav", wav_bytes, "audio/wav")},
                )
            if resp.status_code < 400:
                data = resp.json()
                text = str(data.get("text") or "").strip()
                if text:
                    return True, text
                return False, "没听清刚刚那句，再贴近麦克风说一遍试试？"
            return False, f"Colab 语音识别报错（HTTP {resp.status_code}）。"
        except httpx.TimeoutException:
            return False, "Colab 语音识别超时啦。"
        except Exception:
            return False, "没连上 Colab 语音识别接口。"

    def transcribe(self, wav_bytes: bytes) -> tuple[bool, str]:
        """Return (ok, text_or_notice)."""
        if not wav_bytes:
            return False, "刚刚声音太短啦，没录到内容哦。"

        cfg, secrets = self._get_cfg()
        stt_cfg = cfg.get("stt", {})
        engine = str(stt_cfg.get("engine") or "local").strip().lower()
        colab_url = str(stt_cfg.get("colab_endpoint") or "").strip()
        colab_token = str(secrets.get("colab_token") or "").strip()
        cloud_base = str(stt_cfg.get("cloud_base_url") or "").strip().rstrip("/")
        cloud_model = str(stt_cfg.get("cloud_model") or "FunAudioLLM/SenseVoiceSmall").strip()
        stt_key = str(secrets.get("stt_api_key") or secrets.get("chat_api_key") or "").strip()
        timeout_sec = float(stt_cfg.get("timeout_sec", 15.0))

        # Mode A: Colab priority -> local offline fallback
        if engine == "colab" and colab_url:
            ok, msg = self._transcribe_colab(wav_bytes, colab_url, colab_token, timeout_sec)
            if ok:
                return True, msg
            local_ok, local_msg = self._transcribe_local(wav_bytes, stt_cfg)
            if local_ok:
                return True, local_msg
            return False, f"{msg} 可以先双击我打字聊～"

        # Mode B: Cloud OpenAI-compatible STT priority (zero local model download, e.g. SiliconFlow SenseVoice)
        if engine == "cloud":
            ok, msg = self._transcribe_cloud(wav_bytes, cloud_base, cloud_model, stt_key, timeout_sec, stt_cfg)
            if ok:
                return True, msg
            return False, msg

        # Mode C (Default): Local zero-VRAM CPU SenseVoiceSmall/faster-whisper -> Colab/cloud fallback
        local_ok, local_msg = self._transcribe_local(wav_bytes, stt_cfg)
        if local_ok:
            return True, local_msg

        if colab_url:
            ok, msg = self._transcribe_colab(wav_bytes, colab_url, colab_token, timeout_sec)
            if ok:
                return True, msg

        if cloud_base and stt_key:
            return self._transcribe_cloud(wav_bytes, cloud_base, cloud_model, stt_key, timeout_sec, stt_cfg)

        return False, local_msg

    def _transcribe_cloud(
        self,
        wav_bytes: bytes,
        cloud_base: str,
        cloud_model: str,
        stt_key: str,
        timeout_sec: float,
        stt_cfg: dict[str, Any],
    ) -> tuple[bool, str]:
        """Transcribe via OpenAI-compatible /audio/transcriptions endpoint (e.g. SiliconFlow)."""
        if not cloud_base:
            return False, "还没填云端 STT Base URL（可在「设置 → 语音与外观」填写，例如 https://api.siliconflow.cn/v1）。"
        if not stt_key:
            return False, "还没填云端 STT API Key（可在「设置 → 语音与外观」填写，或与主脑同平台时留空自动复用）。"
        endpoint = (
            cloud_base
            if cloud_base.endswith("/audio/transcriptions")
            else f"{cloud_base}/audio/transcriptions"
        )
        try:
            with httpx.Client(timeout=timeout_sec) as client:
                resp = client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {stt_key}"},
                    data={"model": cloud_model or "FunAudioLLM/SenseVoiceSmall"},
                    files={"file": ("voice.wav", wav_bytes, "audio/wav")},
                )
            if resp.status_code < 400:
                text = str(resp.json().get("text") or "").strip()
                if text:
                    return True, apply_hotword_fixes(text, stt_cfg)
                return False, "没听清刚刚那句，再贴近麦克风说一遍试试？"
            if resp.status_code == 401:
                return False, "云端 STT 鉴权失败（HTTP 401），请检查云端 STT API Key。"
            return False, f"云端语音识别报错（HTTP {resp.status_code}）。"
        except httpx.TimeoutException:
            return False, "云端语音识别超时啦，可以先双击我直接打字聊～"
        except Exception as exc:
            return False, f"云端语音识别连接失败（{exc.__class__.__name__}），可以先双击我打字聊～"
