"""Download SenseVoiceSmall INT8 ONNX model into models/sensevoice/ for offline 0-VRAM CPU STT."""

from __future__ import annotations

import argparse
import shutil
import sys
import tarfile
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TARGET_DIR = PROJECT_ROOT / "models" / "sensevoice"
ARCHIVE_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2"
GITHUB_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    + ARCHIVE_NAME
)
# Automatic fallback chain: CN mirrors first for faster domestic downloads, then GitHub direct
DEFAULT_CANDIDATE_URLS = [
    f"https://ghfast.top/{GITHUB_URL}",
    f"https://gh-proxy.com/{GITHUB_URL}",
    GITHUB_URL,
]


def _download_with_timeout(url: str, dest: Path, timeout: float = 25.0) -> None:
    print(f"[download] 正在尝试下载源：{url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "catgirl-pet-downloader/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total_size = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        last_pct = -5
        with open(dest, "wb") as fh:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if total_size > 0:
                    pct = int(downloaded * 100 / total_size)
                    if pct >= last_pct + 5 or pct == 100:
                        last_pct = pct
                        mb = downloaded / (1024 * 1024)
                        tot_mb = total_size / (1024 * 1024)
                        print(f"[progress] {pct:3d}%  ({mb:6.1f} / {tot_mb:6.1f} MB)", flush=True)
                elif downloaded % (5 * 1024 * 1024) < 256 * 1024:
                    mb = downloaded / (1024 * 1024)
                    print(f"[progress] 已下载 {mb:6.1f} MB ...", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Download SenseVoiceSmall INT8 model for catgirl-pet.")
    parser.add_argument("--url", default="", help="Override download URL (single source).")
    parser.add_argument("--direct", action="store_true", help="Skip CN mirrors and download directly from GitHub.")
    parser.add_argument("--force", action="store_true", help="Re-download even if model files already exist.")
    args = parser.parse_args()

    model_file = TARGET_DIR / "model.int8.onnx"
    tokens_file = TARGET_DIR / "tokens.txt"
    if not args.force and model_file.exists() and tokens_file.exists():
        print(f"[ok] SenseVoiceSmall 模型已就绪：{TARGET_DIR}", flush=True)
        return 0

    if args.url.strip():
        candidates = [args.url.strip()]
    elif args.direct:
        candidates = [GITHUB_URL]
    else:
        candidates = list(DEFAULT_CANDIDATE_URLS)

    TARGET_DIR.mkdir(parents=True, exist_ok=True)
    archive_path = TARGET_DIR / ARCHIVE_NAME
    last_err: Exception | None = None
    downloaded_ok = False
    try:
        for url in candidates:
            try:
                if archive_path.exists():
                    archive_path.unlink()
                _download_with_timeout(url, archive_path)
                if archive_path.exists() and archive_path.stat().st_size > 10 * 1024 * 1024:
                    downloaded_ok = True
                    break
                print("[warn] 下载文件不完整，尝试下一个镜像源...", flush=True)
            except Exception as exc:
                last_err = exc
                print(f"[warn] 该下载源失败（{exc}），自动切换下一个源...", flush=True)

        if not downloaded_ok:
            print(f"[error] 所有下载源均失败：{last_err}", file=sys.stderr, flush=True)
            return 1

        print("[extract] 正在解压 model.int8.onnx 与 tokens.txt ...", flush=True)
        with tarfile.open(archive_path, "r:bz2") as tf:
            for member in tf.getmembers():
                name = Path(member.name).name
                if name in ("model.int8.onnx", "tokens.txt"):
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    with open(TARGET_DIR / name, "wb") as out:
                        shutil.copyfileobj(src, out)
                    print(f"  + {TARGET_DIR / name}", flush=True)
    finally:
        if archive_path.exists():
            archive_path.unlink()

    if model_file.exists() and tokens_file.exists():
        print(f"[done] SenseVoiceSmall 模型安装完成：{TARGET_DIR}", flush=True)
        return 0
    print("[error] 解压后未找到 model.int8.onnx 或 tokens.txt，请检查下载包。", file=sys.stderr, flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
