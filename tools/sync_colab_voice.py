"""Sync Colab TTS/STT tunnel URL, token, and offline catgirl_voice_pack.zip / phrase_cache.zip into catgirl-pet."""

from __future__ import annotations

import argparse
from datetime import datetime
import shutil
import sys
import zipfile
from pathlib import Path, PurePosixPath

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.config import AppConfig

ALLOWED_AUDIO_EXTS = {".wav", ".mp3", ".ogg"}


def verify_health(base_url: str) -> dict:
    health_url = f"{base_url.rstrip('/')}/health"
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(health_url, headers={"ngrok-skip-browser-warning": "1"})
        resp.raise_for_status()
        return resp.json()


def sync_endpoint(
    base_url: str,
    token: str,
    verify: bool = True,
    project_root: Path = PROJECT_ROOT,
) -> None:
    clean_url = base_url.strip().rstrip("/")
    if not clean_url.startswith(("http://", "https://")):
        raise ValueError("URL 必须以 https:// 或 http:// 开头")

    if verify:
        info = verify_health(clean_url)
        print(f"健康检查通过：{info}")

    mgr = AppConfig(project_root)
    mgr.config["tts"]["colab_endpoint"] = f"{clean_url}/tts"
    mgr.config["tts"]["colab_timeout_sec"] = max(25.0, float(mgr.config["tts"].get("colab_timeout_sec", 25.0)))
    mgr.config["stt"]["colab_endpoint"] = f"{clean_url}/stt"
    mgr.secrets["colab_token"] = token.strip()
    mgr.save_config()
    mgr.save_secrets()
    print("已更新：", mgr.config_path)
    print("已更新：", mgr.secrets_path)


def clear_endpoint(project_root: Path = PROJECT_ROOT) -> None:
    mgr = AppConfig(project_root)
    mgr.config["tts"]["colab_endpoint"] = ""
    mgr.config["stt"]["colab_endpoint"] = ""
    mgr.secrets["colab_token"] = ""
    mgr.save_config()
    mgr.save_secrets()
    print("已清空 Colab 远程语音端点，当前仅使用本地口头禅缓存与 Edge-TTS。")


def _safe_child(base_dir: Path, *parts: str) -> Path | None:
    """Resolve a relative path strictly inside base_dir, blocking path traversal."""
    base_resolved = base_dir.resolve()
    dest = (base_resolved.joinpath(*parts)).resolve()
    try:
        dest.relative_to(base_resolved)
    except ValueError:
        return None
    return dest


def _backup_existing_phrase_cache(phrase_dir: Path, assets_dir: Path) -> Path | None:
    existing = [p for p in phrase_dir.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_AUDIO_EXTS] if phrase_dir.exists() else []
    if not existing:
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = assets_dir / f"phrase_cache_backup_{stamp}"
    suffix = 1
    while backup_dir.exists():
        suffix += 1
        backup_dir = assets_dir / f"phrase_cache_backup_{stamp}_{suffix}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    for src in existing:
        shutil.copy2(src, backup_dir / src.name)
    return backup_dir


def import_phrase_zip(
    zip_path: Path,
    target_dir: Path | None = None,
    project_root: Path = PROJECT_ROOT,
) -> dict[str, object]:
    """Import either new catgirl_voice_pack.zip or legacy flat phrase_cache.zip with automatic backups."""
    if not zip_path.exists():
        raise FileNotFoundError(f"未找到文件：{zip_path}")

    assets_dir = (project_root / "assets").resolve()
    phrase_dir = (target_dir or (assets_dir / "phrase_cache")).resolve()
    pool_dir = (assets_dir / "voice_pools").resolve()
    colab_dir = (project_root / "colab").resolve()

    stats: dict[str, object] = {
        "mode": "legacy",
        "phrase_files": 0,
        "daily_files": 0,
        "daily_scenes": set(),
        "manifest_imported": False,
        "ref_imported": [],
        "backup_dir": None,
        "ref_backup": None,
    }

    with zipfile.ZipFile(zip_path, "r") as zf:
        file_infos = [m for m in zf.infolist() if not m.is_dir()]
        norm_pairs = [(m, PurePosixPath(m.filename.replace("\\", "/"))) for m in file_infos]
        is_pack = any(
            len(p.parts) >= 2 and p.parts[0] in ("phrase_cache", "voice_pools")
            for _, p in norm_pairs
        )
        stats["mode"] = "pack" if is_pack else "legacy"

        # Backup existing phrase_cache audio before overwriting
        has_phrase_incoming = False
        if is_pack:
            has_phrase_incoming = any(
                len(p.parts) >= 2
                and p.parts[0] == "phrase_cache"
                and p.suffix.lower() in ALLOWED_AUDIO_EXTS
                for _, p in norm_pairs
            )
        else:
            has_phrase_incoming = any(p.suffix.lower() in ALLOWED_AUDIO_EXTS for _, p in norm_pairs)

        if has_phrase_incoming and phrase_dir.exists():
            stats["backup_dir"] = _backup_existing_phrase_cache(phrase_dir, phrase_dir.parent)

        if not is_pack:
            phrase_dir.mkdir(parents=True, exist_ok=True)
            for member, pp in norm_pairs:
                if ".." in pp.parts:
                    continue
                name = pp.name
                if not name or Path(name).suffix.lower() not in ALLOWED_AUDIO_EXTS:
                    continue
                dest_file = _safe_child(phrase_dir, name)
                if dest_file is None:
                    continue
                with zf.open(member, "r") as src, open(dest_file, "wb") as dst:
                    dst.write(src.read())
                stats["phrase_files"] = int(stats["phrase_files"]) + 1
            return stats

        # New structured catgirl_voice_pack.zip
        for member, pp in norm_pairs:
            parts = pp.parts
            if not parts or ".." in parts:
                continue

            top = parts[0]
            dest_file: Path | None = None

            if top == "phrase_cache" and len(parts) == 2 and pp.suffix.lower() in ALLOWED_AUDIO_EXTS:
                phrase_dir.mkdir(parents=True, exist_ok=True)
                dest_file = _safe_child(phrase_dir, pp.name)
                if dest_file is not None:
                    with zf.open(member, "r") as src, open(dest_file, "wb") as dst:
                        dst.write(src.read())
                    stats["phrase_files"] = int(stats["phrase_files"]) + 1

            elif top == "voice_pools" and len(parts) == 2 and parts[1] == "manifest.json":
                pool_dir.mkdir(parents=True, exist_ok=True)
                dest_file = _safe_child(pool_dir, "manifest.json")
                if dest_file is not None:
                    with zf.open(member, "r") as src, open(dest_file, "wb") as dst:
                        dst.write(src.read())
                    stats["manifest_imported"] = True

            elif top == "voice_pools" and len(parts) == 3 and pp.suffix.lower() in ALLOWED_AUDIO_EXTS:
                scene_id = parts[1]
                scene_dir = _safe_child(pool_dir, scene_id)
                if scene_dir is None:
                    continue
                scene_dir.mkdir(parents=True, exist_ok=True)
                dest_file = _safe_child(scene_dir, pp.name)
                if dest_file is not None:
                    with zf.open(member, "r") as src, open(dest_file, "wb") as dst:
                        dst.write(src.read())
                    stats["daily_files"] = int(stats["daily_files"]) + 1
                    scenes = stats["daily_scenes"]
                    assert isinstance(scenes, set)
                    scenes.add(scene_id)

            elif len(parts) == 1 and parts[0] in ("catgirl_ref.wav", "catgirl_ref.txt"):
                colab_dir.mkdir(parents=True, exist_ok=True)
                dest_file = _safe_child(colab_dir, parts[0])
                if dest_file is None:
                    continue
                if parts[0] == "catgirl_ref.wav" and dest_file.exists():
                    prev_path = colab_dir / "catgirl_ref.prev.wav"
                    shutil.copy2(dest_file, prev_path)
                    stats["ref_backup"] = prev_path
                with zf.open(member, "r") as src, open(dest_file, "wb") as dst:
                    dst.write(src.read())
                refs = stats["ref_imported"]
                assert isinstance(refs, list)
                refs.append(parts[0])

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Colab 专属猫猫音色一键同步工具")
    parser.add_argument("--url", help="Colab 输出的公网基地址，如 https://xxxx.trycloudflare.com")
    parser.add_argument("--token", default="", help="Colab 输出的 Bearer Token")
    parser.add_argument("--no-verify", action="store_true", help="跳过 /health 连通性检查直接写入")
    parser.add_argument("--clear", action="store_true", help="清空 Colab 端点配置")
    parser.add_argument("--import-zip", type=Path, help="导入从 Colab 下载的 catgirl_voice_pack.zip 或旧版 phrase_cache.zip")
    args = parser.parse_args()

    if not args.clear and not args.url and not args.import_zip:
        parser.print_help()
        return 1

    if args.import_zip:
        stats = import_phrase_zip(args.import_zip)
        scenes = sorted(stats["daily_scenes"]) if isinstance(stats["daily_scenes"], set) else []
        print(f"导入模式：{'新版完整语音包 (catgirl_voice_pack)' if stats['mode'] == 'pack' else '旧版扁平口头禅包 (phrase_cache)'}")
        print(f"  - 高频口头禅：{stats['phrase_files']} 条 -> assets/phrase_cache/")
        if stats["mode"] == "pack":
            print(f"  - 日常语音池：{stats['daily_files']} 条（{len(scenes)} 个场景：{', '.join(scenes) or '无'}） -> assets/voice_pools/")
            print(f"  - manifest.json：{'已导入' if stats['manifest_imported'] else '未包含'}")
            refs = stats["ref_imported"]
            if refs:
                print(f"  - 参考母带：{', '.join(refs)} -> colab/")
        if stats["backup_dir"]:
            print(f"  - 旧口头禅已备份至：{stats['backup_dir']}")
        if stats["ref_backup"]:
            print(f"  - 旧参考母带已备份至：{stats['ref_backup']}")

    if args.clear:
        clear_endpoint()
    elif args.url:
        sync_endpoint(args.url, args.token, verify=not args.no_verify)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
