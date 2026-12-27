"""Configuration and local secrets management with atomic writes."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "brain_mode": "dual",
    "model_profiles": [],
    "chat_model": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "temperature": 0.75,
        "max_tokens": 220,
        "timeout_sec": 30,
    },
    "vision_model": {
        "enabled": False,
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "max_tokens": 1024,
        "timeout_sec": 25,
        "detail": "high",
    },
    "watch": {
        "direct_multiframe": True,
        "frame_interval_sec": 2.5,
        "phash_threshold": 8,
        "scene_change_phash": 18,
        "vision_interval_sec": 10.0,
        "vision_min_gap_sec": 4.0,
        "skip_retry_sec": 10.0,
        "max_height": 720,
        "jpeg_quality": 78,
        "audio_enabled": True,
        "audio_chunk_sec": 6.0,
        "balanced_cooldown_sec": 90,
        "talkative_cooldown_sec": 20,
        "privacy_keywords": [
            "微信",
            "WeChat",
            "QQ",
            "支付宝",
            "Alipay",
            "银行",
            "密码",
            "Password",
            "1Password",
            "Bitwarden",
            "KeePass",
            "登录",
            "隐私",
            "无痕",
            "InPrivate",
            "Incognito",
            "支付",
            "账单",
            "验证码",
            "短信",
        ],
        "privacy_processes": [
            "WeChat.exe",
            "Weixin.exe",
            "QQ.exe",
            "TIM.exe",
            "Telegram.exe",
            "KeePass.exe",
            "1Password.exe",
            "Bitwarden.exe",
        ],
    },
    "hotkeys": {
        "ptt_key": "F8",
        "capture_key": "F9",
        "min_hold_sec": 0.3,
        "poll_interval_ms": 30,
    },
    "tts": {
        "enabled": True,
        "provider": "auto",
        "colab_endpoint": "",
        "colab_timeout_sec": 30.0,
        "colab_auto_shutdown": True,
        "custom_base_url": "",
        "custom_model": "tts-1",
        "custom_voice": "alloy",
        "custom_timeout_sec": 30.0,
        "fallback_edge_voice": "zh-CN-XiaoyiNeural",
        "fallback_edge_rate": "+5%",
        "volume": 0.85,
    },
    "stt": {
        "engine": "local",
        "local_model": "sensevoice",
        "sensevoice_model_dir": "models/sensevoice",
        "sensevoice_language": "zh",
        "sensevoice_migrated": True,
        "fix_callname_mama": False,
        "hotword_replacements": {
            "妈猫": "猫猫",
            "猫妈": "猫猫",
            "妈么": "猫猫",
            "么么猫": "猫猫",
            "寐寐": "猫猫",
            "捉虫": "桌宠",
            "桌虫": "桌宠",
            "三角州": "三角洲",
        },
        "local_model_dir": "models/whisper",
        "input_device": "",
        "initial_prompt": "以下是普通话简体中文日常对话，包含猫猫、桌宠、B站、三角洲、游戏、视频、陪看、晚安等常用词。",
        "colab_endpoint": "",
        "cloud_base_url": "",
        "cloud_model": "FunAudioLLM/SenseVoiceSmall",
        "timeout_sec": 15.0,
    },
    "proactive": {
        "mode": "balanced",
        "idle_checkpoint_min": 5,
        "checkpoint_turns": 10,
        "late_night_hour": 23,
        "daily_voice_enabled": True,
        "balanced_min_gap_sec": 300,
        "talkative_min_gap_sec": 30,
        "talkative_max_gap_sec": 50,
        "video_invite_cooldown_sec": 900,
        "afk_idle_sec": 300,
        "custom_switch_dwell_sec": 30,
        "custom_first_stay_sec": 300,
        "custom_repeat_stay_sec": 600,
        "custom_idle_min_sec": 180,
        "custom_idle_max_sec": 360,
        "custom_video_invite_cooldown_sec": 900,
        "custom_afk_idle_sec": 300,
        "custom_generic_prob": 0.25,
        "custom_late_night_prob": 0.30,
        "disabled_daily_scenes": [],
        "meeting_processes": [
            "wemeetapp.exe",
            "Zoom.exe",
            "Teams.exe",
            "ms-teams.exe",
            "DingTalk.exe",
            "Feishu.exe",
            "Lark.exe",
            "TencentMeeting.exe",
        ],
    },
    "window": {
        "x": None,
        "y": None,
        "scale": 0.65,
        "click_through": False,
        "bubble_min_sec": 8.0,
    },
    "animation": {
        "base_height": 320,
        "idle_rotate_every": 2,
    },
    "games": {
        "auto_hide": True,
        "processes": [
            "DeltaForceClient-Win64-Shipping.exe",
            "DeltaForce.exe",
            "League of Legends.exe",
            "VALORANT-Win64-Shipping.exe",
        ],
    },
    "persona": {
        "pet_name": "猫猫",
        "user_callname": "",
        "custom_soul_prompt": "",
    },
    "memory": {
        "use_external_shared_dir": False,
        "shared_dir": "data/memory",
        "diary_mode": "shared",
        "diary_dir": "data/diary",
        "diary_external_path": "",
    },
}

DEFAULT_SECRETS: dict[str, str] = {
    "chat_api_key": "",
    "vision_api_key": "",
    "colab_token": "",
    "tts_api_key": "",
    "stt_api_key": "",
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override onto a deep copy of base."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically via a temporary sibling file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


class AppConfig:
    """Loads and persists non-sensitive config.json and local secrets.json."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = Path(project_root)
        self.data_dir = self.project_root / "data"
        self.config_path = self.data_dir / "config.json"
        self.secrets_path = self.data_dir / "secrets.json"
        self.config: dict[str, Any] = {}
        self.secrets: dict[str, str] = {}
        self._config_mtime: float = 0.0
        self.reload()

    def reload(self) -> None:
        """Reload config and secrets from disk with default fallbacks."""
        raw_cfg: dict[str, Any] = {}
        if self.config_path.exists():
            with open(self.config_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
                if isinstance(loaded, dict):
                    raw_cfg = loaded
        self.config = deep_merge(DEFAULT_CONFIG, raw_cfg)
        raw_stt = raw_cfg.get("stt") if isinstance(raw_cfg.get("stt"), dict) else {}
        if not raw_stt.get("sensevoice_migrated"):
            sv_dir = self.resolve_path(
                str(self.config.get("stt", {}).get("sensevoice_model_dir") or ""),
                "models/sensevoice",
            )
            if (sv_dir / "model.int8.onnx").exists() or (sv_dir / "model.onnx").exists():
                self.config["stt"]["local_model"] = "sensevoice"
                self.config["stt"]["sensevoice_migrated"] = True
                try:
                    self.save_config()
                except Exception:
                    pass

        # Backward compatibility: if an existing local config explicitly specifies an external
        # shared_dir without setting use_external_shared_dir, preserve that external mount.
        raw_mem = raw_cfg.get("memory") if isinstance(raw_cfg.get("memory"), dict) else {}
        if "use_external_shared_dir" not in raw_mem:
            raw_shared = str(raw_mem.get("shared_dir") or "").strip()
            if raw_shared and Path(raw_shared).is_absolute():
                self.config["memory"]["use_external_shared_dir"] = True

        raw_sec: dict[str, Any] = {}
        if self.secrets_path.exists():
            with open(self.secrets_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
                if isinstance(loaded, dict):
                    raw_sec = loaded
        merged_sec = deep_merge(DEFAULT_SECRETS, raw_sec)
        self.secrets = {k: str(v or "") for k, v in merged_sec.items()}
        try:
            self._config_mtime = self.config_path.stat().st_mtime if self.config_path.exists() else 0.0
        except OSError:
            self._config_mtime = 0.0

    def sync_external_tts_config(self) -> None:
        """Hot-pick up external tts.colab_endpoint updates (e.g. from catgirl-cloud) without clobbering."""
        try:
            if not self.config_path.exists():
                return
            mtime = self.config_path.stat().st_mtime
            if mtime <= self._config_mtime:
                return
            with open(self.config_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict) and isinstance(loaded.get("tts"), dict):
                disk_tts = loaded["tts"]
                mem_tts = self.config.setdefault("tts", {})
                for key in ("colab_endpoint", "colab_timeout_sec", "colab_auto_shutdown"):
                    if key in disk_tts:
                        mem_tts[key] = disk_tts[key]
            self._config_mtime = mtime
        except Exception:
            pass

    def save_config(self) -> None:
        """Persist config.json atomically."""
        atomic_write_json(self.config_path, self.config)
        try:
            self._config_mtime = self.config_path.stat().st_mtime
        except OSError:
            pass

    def save_secrets(self) -> None:
        """Persist secrets.json atomically."""
        atomic_write_json(self.secrets_path, self.secrets)

    def resolve_path(self, raw_path: str | None, default_rel: str) -> Path:
        """Resolve a config path relative to project_root unless already absolute."""
        text = str(raw_path or "").strip()
        if not text:
            return (self.project_root / default_rel).resolve()
        p = Path(text).expanduser()
        return p if p.is_absolute() else (self.project_root / p).resolve()

    def resolve_memory_dir(self) -> Path:
        """Return active memory directory (local data/memory by default, or optional external dir)."""
        mem = self.config.get("memory", {})
        use_ext = bool(mem.get("use_external_shared_dir", False))
        raw_dir = str(mem.get("shared_dir") or "").strip()
        if use_ext and raw_dir:
            target = self.resolve_path(raw_dir, "data/memory")
        else:
            target = (self.project_root / "data" / "memory").resolve()
        target.mkdir(parents=True, exist_ok=True)
        return target

    def resolve_diary_paths(self) -> tuple[Path, Path]:
        """Return (diary_json_path, diary_md_path) according to diary_mode."""
        mem = self.config.get("memory", {})
        mode = str(mem.get("diary_mode") or "shared").strip().lower()
        if mode == "external_file":
            raw_ext = str(mem.get("diary_external_path") or "").strip()
            if raw_ext:
                ext_path = self.resolve_path(raw_ext, "data/memory/diary.json")
                if ext_path.suffix.lower() == ".md":
                    return ext_path.with_suffix(".json"), ext_path
                return ext_path, ext_path.with_suffix(".md")
        if mode == "custom_dir":
            raw_dir = str(mem.get("diary_dir") or "data/diary").strip()
            d_dir = self.resolve_path(raw_dir, "data/diary")
            d_dir.mkdir(parents=True, exist_ok=True)
            return d_dir / "diary.json", d_dir / "diary.md"
        s_dir = self.resolve_memory_dir()
        return s_dir / "diary.json", s_dir / "diary.md"

    def get(self, section: str, key: str | None = None, default: Any = None) -> Any:
        """Convenience accessor for config sections and keys."""
        sec = self.config.get(section, {})
        if key is None:
            return sec
        if isinstance(sec, dict):
            return sec.get(key, default)
        return default
