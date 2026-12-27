"""Convert a Google Flow pure-green-screen MP4 into a lightweight transparent looping WebP."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FFMPEG = Path(shutil.which("ffmpeg") or "ffmpeg")
DEFAULT_FFPROBE = Path(shutil.which("ffprobe") or "ffprobe")
POOL_ROOT = PROJECT_ROOT / "assets" / "webp_pools"
POOL_CHOICES = (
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


def find_tool(name: str, fallback: Path) -> str:
    found = shutil.which(name)
    if found:
        return found
    if fallback.exists():
        return str(fallback)
    raise FileNotFoundError(f"未找到 {name}.exe，请先确认路径。")


def probe_video_size(input_video: Path) -> tuple[int, int]:
    ffprobe_bin = find_tool("ffprobe", DEFAULT_FFPROBE)
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "json",
        str(input_video),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    stream = json.loads(proc.stdout)["streams"][0]
    return int(stream["width"]), int(stream["height"])


def detect_green_key_hex(input_video: Path) -> str:
    """Sample corner pixels from a few frames to detect exact chroma-key green color."""
    ffmpeg_bin = find_tool("ffmpeg", DEFAULT_FFMPEG)
    w, h = probe_video_size(input_video)
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-i",
        str(input_video),
        "-vf",
        "fps=2",
        "-frames:v",
        "4",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    raw = subprocess.run(cmd, capture_output=True, check=False).stdout
    frame_bytes = w * h * 3
    if not raw or len(raw) < frame_bytes:
        return "00FF00"
    n_frames = len(raw) // frame_bytes
    frames = np.frombuffer(raw[: n_frames * frame_bytes], dtype=np.uint8).reshape(n_frames, h, w, 3)
    patch = max(8, min(20, w // 16, h // 16))
    corners = np.concatenate(
        [
            frames[:, :patch, :patch, :].reshape(-1, 3),
            frames[:, :patch, -patch:, :].reshape(-1, 3),
            frames[:, -patch:, :patch, :].reshape(-1, 3),
            frames[:, -patch:, -patch:, :].reshape(-1, 3),
        ],
        axis=0,
    )
    med = np.median(corners, axis=0).astype(int)
    if med[1] > max(med[0], med[2]) + 40:
        return f"{med[0]:02X}{med[1]:02X}{med[2]:02X}"
    return "00FF00"


def _compute_scaled_size(src_w: int, src_h: int, crop: str | None, target_h: int) -> tuple[int, int]:
    if crop:
        parts = [int(p) for p in crop.split(":")[:2]]
        cw, ch = parts[0], parts[1]
    else:
        cw, ch = src_w, src_h
    scaled_w = int(round(cw * (target_h / ch)))
    scaled_w += scaled_w % 2
    return scaled_w, target_h


def convert_to_transparent_webp(
    input_video: Path,
    pool: str = "idle",
    output_name: str | None = None,
    height: int = 340,
    fps: int = 24,
    crop: str | None = None,
    key_hex: str | None = None,
    similarity: float = 0.22,
    blend: float = 0.07,
    quality: int = 82,
    reverse: bool = False,
    floor_lock: int | None = None,
) -> Path:
    ffmpeg_bin = find_tool("ffmpeg", DEFAULT_FFMPEG)
    out_dir = POOL_ROOT / pool
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = output_name or input_video.stem
    out_path = out_dir / f"{stem}.webp"

    src_w, src_h = probe_video_size(input_video)
    if crop is None and src_w == 360 and src_h == 640:
        crop = "360:530:0:60"
    elif crop is None and src_w == 720 and src_h == 1280:
        crop = "720:1060:0:120"
    out_w, out_h = _compute_scaled_size(src_w, src_h, crop, height)
    chroma_hex = (key_hex or detect_green_key_hex(input_video)).lstrip("#")

    filters: list[str] = []
    if crop:
        filters.append(f"crop={crop}")
    filters.extend(
        [
            f"fps={fps}",
            f"scale={out_w}:{out_h}:flags=lanczos",
            "format=rgba",
            f"chromakey=0x{chroma_hex}:{similarity}:{blend}",
            "despill=type=green:mix=0.45:expand=0.1",
        ]
    )
    vf = ",".join(filters)
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-i",
        str(input_video),
        "-vf",
        vf,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"ffmpeg 解码抠绿失败：\n{err[-800:]}")

    frame_bytes = out_w * out_h * 4
    n_frames = len(proc.stdout) // frame_bytes
    if n_frames == 0:
        raise RuntimeError("未解码出任何有效帧。")

    frames = [
        Image.frombytes(
            "RGBA",
            (out_w, out_h),
            proc.stdout[i * frame_bytes : (i + 1) * frame_bytes],
        )
        for i in range(n_frames)
    ]
    if floor_lock is not None and frames:
        bottoms = []
        for fr in frames:
            a = fr.getchannel("A").point(lambda v: 255 if v > 30 else 0)
            bb = a.getbbox()
            bottoms.append(float(bb[3]) if bb else float(floor_lock))
        arr_b = np.array(bottoms, dtype=float)
        if np.ptp(arr_b) > 6.0:
            # Smooth per-frame baseline lock for transition clips (e.g. stand -> sit)
            kernel = np.ones(9) / 9.0
            smooth_b = np.convolve(np.pad(arr_b, 4, mode="edge"), kernel, mode="valid")
            dys = floor_lock - smooth_b
        else:
            # Uniform shift for stationary pose loops (e.g. sit_idle / sleep_idle)
            dys = np.full(len(frames), floor_lock - float(np.median(arr_b)), dtype=float)
        shifted = []
        for fr, dy in zip(frames, dys):
            idy = int(round(float(dy)))
            if idy == 0:
                shifted.append(fr)
            else:
                canvas = Image.new("RGBA", fr.size, (0, 0, 0, 0))
                canvas.paste(fr, (0, idy))
                shifted.append(canvas)
        frames = shifted
    if reverse:
        frames.reverse()
    duration_ms = max(20, int(round(1000 / fps)))
    # Use Pillow save_all with background=(0,0,0,0) & disposal=2 (no ghosting trails!)
    frames[0].save(
        out_path,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=duration_ms,
        loop=0,
        lossless=False,
        quality=quality,
        method=4,
        background=(0, 0, 0, 0),
        allow_mixed=True,
    )
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="绿幕 MP4 一键转猫猫桌宠透明动态 WebP")
    parser.add_argument("input", type=Path, help="Google Flow 导出的绿幕 MP4 文件路径")
    parser.add_argument("--pool", default="idle", choices=POOL_CHOICES, help="目标动画池目录（默认 idle）")
    parser.add_argument("--name", default=None, help="输出文件名（不含 .webp）")
    parser.add_argument("--height", type=int, default=340, help="缩放高度（默认 340px）")
    parser.add_argument("--fps", type=int, default=24, help="输出帧率（默认 24fps）")
    parser.add_argument("--crop", default=None, help="先裁切再缩放，格式 W:H:X:Y")
    parser.add_argument("--key-hex", default=None, help="手动指定绿幕色值（如 0EF415），默认自动采样")
    parser.add_argument("--similarity", type=float, default=0.22, help="绿幕抠图容差（0.15~0.35）")
    parser.add_argument("--blend", type=float, default=0.07, help="边缘柔化过渡")
    parser.add_argument("--quality", type=int, default=82, help="WebP 画质 1~100")
    parser.add_argument("--reverse", action="store_true", help="倒放帧序列（用于快速生成反向过渡动画）")
    parser.add_argument("--floor-lock", type=int, default=None, help="将人物底边平滑锁定到指定像素高度（如 336，消除坐下/趴下浮空感）")
    args = parser.parse_args()

    out = convert_to_transparent_webp(
        args.input,
        pool=args.pool,
        output_name=args.name,
        height=args.height,
        fps=args.fps,
        crop=args.crop,
        key_hex=args.key_hex,
        similarity=args.similarity,
        blend=args.blend,
        quality=args.quality,
        reverse=args.reverse,
        floor_lock=args.floor_lock,
    )
    print(f"转换成功：{out} ({out.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
