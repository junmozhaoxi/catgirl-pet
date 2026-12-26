"""Target-window capture, privacy guard, 720p JPEG encoding, and Pillow+NumPy pHash."""

from __future__ import annotations

import ctypes
import io
import os
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Iterable

import mss
import numpy as np
import psutil
from PIL import Image, ImageDraw, ImageFont

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PW_RENDERFULLCONTENT = 0x00000002
DIB_RGB_COLORS = 0
BI_RGB = 0

PREFERRED_MEDIA_PROCS = {
    "bilibili.exe",
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "potplayermini64.exe",
    "potplayermini.exe",
    "vlc.exe",
    "mpv.exe",
    "iina.exe",
    "qqplayer.exe",
    "iqiyi.exe",
    "youku.exe",
}
PREFERRED_TITLE_HINTS = ("哔哩哔哩", "bilibili", "youtube", "视频", "直播", "番剧", "电影", "剧集")

_DCT_MATRIX_CACHE: np.ndarray | None = None


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    pid: int

    def display_label(self) -> str:
        proc = self.process_name or "未知进程"
        title = self.title if len(self.title) <= 58 else self.title[:57] + "…"
        return f"[{proc}] {title}"


def _get_dct_matrix(n: int = 32) -> np.ndarray:
    global _DCT_MATRIX_CACHE
    if _DCT_MATRIX_CACHE is not None and _DCT_MATRIX_CACHE.shape == (n, n):
        return _DCT_MATRIX_CACHE
    k = np.arange(n)[:, None]
    i = np.arange(n)[None, :]
    mat = np.cos(np.pi * (2 * i + 1) * k / (2.0 * n))
    mat[0, :] *= np.sqrt(1.0 / n)
    mat[1:, :] *= np.sqrt(2.0 / n)
    _DCT_MATRIX_CACHE = mat.astype(np.float32)
    return _DCT_MATRIX_CACHE


def _get_window_title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


def _get_window_pid_proc(hwnd: int) -> tuple[int, str]:
    user32 = ctypes.windll.user32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return 0, ""
    try:
        name = psutil.Process(pid.value).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        name = ""
    return int(pid.value), name


def _is_window_cloaked(hwnd: int) -> bool:
    try:
        dwmapi = ctypes.windll.dwmapi
        cloaked = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = RECT()
    try:
        dwmapi = ctypes.windll.dwmapi
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        pass
    if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        if rect.right > rect.left and rect.bottom > rect.top:
            return rect.left, rect.top, rect.right, rect.bottom
    return None


def is_window_valid(hwnd: int) -> bool:
    return bool(hwnd and ctypes.windll.user32.IsWindow(hwnd))


def is_window_minimized(hwnd: int) -> bool:
    return bool(hwnd and ctypes.windll.user32.IsIconic(hwnd))


def get_window_info(hwnd: int) -> WindowInfo | None:
    if not is_window_valid(hwnd):
        return None
    title = _get_window_title(hwnd)
    pid, proc = _get_window_pid_proc(hwnd)
    return WindowInfo(hwnd=int(hwnd), title=title, process_name=proc, pid=pid)


def get_foreground_window_info() -> WindowInfo | None:
    hwnd = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    if not hwnd:
        return None
    return get_window_info(hwnd)


def list_capturable_windows(exclude_pid: int | None = None) -> list[WindowInfo]:
    """Enumerate visible top-level non-cloaked windows, prioritizing browsers & video players."""
    user32 = ctypes.windll.user32
    my_pid = exclude_pid if exclude_pid is not None else os.getpid()
    results: list[WindowInfo] = []

    enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        title = _get_window_title(hwnd)
        if not title:
            return True
        rect = _get_window_rect(hwnd)
        if not rect:
            return True
        w = rect[2] - rect[0]
        h = rect[3] - rect[1]
        if w < 240 or h < 160:
            return True
        pid, proc = _get_window_pid_proc(hwnd)
        if pid == my_pid:
            return True
        results.append(WindowInfo(hwnd=int(hwnd), title=title, process_name=proc, pid=pid))
        return True

    cb = enum_proc_t(_callback)
    user32.EnumWindows(cb, 0)

    def _sort_key(win: WindowInfo) -> tuple[int, str]:
        p_low = win.process_name.lower()
        t_low = win.title.lower()
        score = 2
        if p_low in PREFERRED_MEDIA_PROCS:
            score -= 1
        if any(hint in t_low for hint in PREFERRED_TITLE_HINTS):
            score -= 1
        return (score, win.title.lower())

    results.sort(key=_sort_key)
    return results


def is_privacy_sensitive(
    win: WindowInfo | None,
    keywords: Iterable[str],
    processes: Iterable[str],
) -> tuple[bool, str]:
    """Return (True, matched_rule) if window matches privacy process or title keyword."""
    if win is None:
        return False, ""
    proc_low = win.process_name.lower()
    for p in processes:
        ps = str(p).strip().lower()
        if ps and proc_low == ps:
            return True, win.process_name
    title_low = win.title.lower()
    for kw in keywords:
        ks = str(kw).strip().lower()
        if ks and ks in title_low:
            return True, str(kw).strip()
    return False, ""


def _capture_via_print_window(hwnd: int, width: int, height: int) -> Image.Image | None:
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    hwnd_dc = 0
    mem_dc = 0
    bmp = 0
    old_bmp = 0
    try:
        hwnd_dc = user32.GetWindowDC(hwnd)
        if not hwnd_dc:
            return None
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        if not mem_dc:
            return None
        bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
        if not bmp:
            return None
        old_bmp = gdi32.SelectObject(mem_dc, bmp)
        ok = user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 0)
        if not ok:
            return None

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = BI_RGB

        buf_size = width * height * 4
        raw = (ctypes.c_ubyte * buf_size)()
        lines = gdi32.GetDIBits(mem_dc, bmp, 0, height, raw, ctypes.byref(bmi), DIB_RGB_COLORS)
        if lines <= 0:
            return None

        arr = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 4))
        # Reject solid-black/empty DWM hardware surfaces so foreground MSS fallback can kick in
        if float(arr[:, :, :3].mean()) < 1.2:
            return None
        rgb = arr[:, :, [2, 1, 0]]
        return Image.fromarray(rgb, mode="RGB")
    except Exception:
        return None
    finally:
        if old_bmp and mem_dc:
            gdi32.SelectObject(mem_dc, old_bmp)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if hwnd_dc:
            user32.ReleaseDC(hwnd, hwnd_dc)


def capture_window_image(hwnd: int) -> Image.Image | None:
    """Capture ONLY the locked target window; never falls back to capturing unrelated windows."""
    if not is_window_valid(hwnd) or is_window_minimized(hwnd):
        return None
    rect = _get_window_rect(hwnd)
    if not rect:
        return None
    left, top, right, bottom = rect
    width = right - left
    height = bottom - top
    if width < 64 or height < 64:
        return None

    img = _capture_via_print_window(hwnd, width, height)
    if img is not None:
        return img

    # Strict foreground-only MSS fallback (for hardware-accelerated video layers)
    fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
    if fg != hwnd:
        return None

    try:
        with mss.MSS() as sct:
            v = sct.monitors[0]
            cl = max(v["left"], left)
            ct = max(v["top"], top)
            cr = min(v["left"] + v["width"], right)
            cb = min(v["top"] + v["height"], bottom)
            cw = cr - cl
            ch = cb - ct
            if cw < 64 or ch < 64:
                return None
            shot = sct.grab({"left": cl, "top": ct, "width": cw, "height": ch})
            return Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception:
        return None


def compute_phash(img: Image.Image) -> int:
    """Compute a 64-bit perceptual hash using Pillow + NumPy 2D DCT-II (no scipy needed)."""
    gray = img.convert("L").resize((32, 32), Image.Resampling.BILINEAR)
    pixels = np.asarray(gray, dtype=np.float32)
    dct_mat = _get_dct_matrix(32)
    dct_2d = (dct_mat @ pixels) @ dct_mat.T
    low_freq = dct_2d[:8, :8].flatten()
    ac_coeffs = low_freq[1:]  # exclude DC term [0, 0]
    median_val = float(np.median(ac_coeffs))
    bits = low_freq > median_val
    h = 0
    for b in bits:
        h = (h << 1) | int(bool(b))
    return h


def hamming_distance(h1: int, h2: int) -> int:
    """Return Hamming distance between two 64-bit integer hashes."""
    return int((h1 ^ h2).bit_count())


def encode_jpeg_720p(img: Image.Image, max_height: int = 720, quality: int = 78) -> bytes:
    """Downscale image proportionally to at most max_height and encode as compact JPEG bytes."""
    work = img if img.mode == "RGB" else img.convert("RGB")
    w, h = work.size
    max_h = max(240, int(max_height))
    if h > max_h and h > 0:
        new_w = max(1, int(round(w * (max_h / float(h)))))
        work = work.resize((new_w, max_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=max(40, min(95, int(quality))), optimize=True)
    return buf.getvalue()


def _fit_into_cell(img: Image.Image, cell_w: int, cell_h: int) -> Image.Image:
    """Resize image preserving aspect ratio and letterbox-center onto a dark canvas."""
    src = img if img.mode == "RGB" else img.convert("RGB")
    sw, sh = src.size
    if sw <= 0 or sh <= 0:
        return Image.new("RGB", (cell_w, cell_h), (16, 16, 20))
    scale = min(cell_w / float(sw), cell_h / float(sh))
    nw = max(1, int(round(sw * scale)))
    nh = max(1, int(round(sh * scale)))
    resized = src.resize((nw, nh), Image.Resampling.LANCZOS)
    cell = Image.new("RGB", (cell_w, cell_h), (16, 16, 20))
    cell.paste(resized, ((cell_w - nw) // 2, (cell_h - nh) // 2))
    return cell


def _load_badge_font(size: int = 18) -> Any:
    for path in (
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\msyh.ttc",
    ):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def build_storyboard_jpeg(
    frames: list[tuple[Image.Image, str]],
    cell_width: int = 640,
    cell_height: int = 360,
    quality: int = 82,
) -> bytes:
    """Compose 1..4 chronological frames into one labeled storyboard JPEG (1280x720 for 2x2)."""
    if not frames:
        return b""
    if len(frames) == 1:
        return encode_jpeg_720p(frames[0][0], max_height=720, quality=quality)

    selected = frames[-4:]
    gap = 4
    n = len(selected)
    cols = 2
    rows = 1 if n <= 2 else 2
    canvas_w = cols * cell_width + (cols - 1) * gap
    canvas_h = rows * cell_height + (rows - 1) * gap
    canvas = Image.new("RGB", (canvas_w, canvas_h), (10, 10, 14))
    draw = ImageDraw.Draw(canvas)
    font = _load_badge_font(18)

    for idx, (img, label) in enumerate(selected):
        r = idx // cols
        c = idx % cols
        x0 = c * (cell_width + gap)
        y0 = r * (cell_height + gap)
        tile = _fit_into_cell(img, cell_width, cell_height)
        canvas.paste(tile, (x0, y0))

        badge = f"#{idx + 1} {label}".strip()
        try:
            bbox = draw.textbbox((0, 0), badge, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        except Exception:
            tw, th = len(badge) * 10, 18
        pad_x, pad_y = 8, 4
        draw.rectangle(
            [x0 + 6, y0 + 6, x0 + 6 + tw + pad_x * 2, y0 + 6 + th + pad_y * 2],
            fill=(12, 12, 22),
            outline=(150, 130, 255),
            width=1,
        )
        draw.text((x0 + 6 + pad_x, y0 + 6 + pad_y - 1), badge, fill=(255, 255, 255), font=font)

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=max(50, min(95, int(quality))), optimize=True)
    return buf.getvalue()
