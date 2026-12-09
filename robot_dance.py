"""Stream the live YouTube video screen directly onto an ESP32 128x64 SSD1306 OLED.

Zero OpenCV/Pillow/pywin32 dependencies: uses native Windows Win32 GDI via ctypes,
built-in tkinter for optional drag-selection/preview, numpy, and pyserial.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import msvcrt
import os
import subprocess
import sys
import time
import tkinter as tk
from typing import Optional


def _maybe_reexec_python() -> None:
    """If launched via python3.14t.exe (missing deps), hand off to sibling python.exe."""
    if os.environ.get("_YT_REEXEC") == "1":
        return
    candidates = [
        os.path.join(os.path.dirname(sys.executable), "python.exe"),
        r"C:\Python314\python.exe",
    ]
    cur = os.path.normcase(os.path.abspath(sys.executable))
    for alt in candidates:
        alt_abs = os.path.normcase(os.path.abspath(alt))
        if alt_abs != cur and os.path.isfile(alt):
            env = os.environ.copy()
            env["_YT_REEXEC"] = "1"
            res = subprocess.run([alt, os.path.abspath(__file__), *sys.argv[1:]], env=env)
            sys.exit(res.returncode)


try:
    import numpy as np
    import serial
    import serial.tools.list_ports
except ImportError as exc:
    _maybe_reexec_python()
    print(f"[ERROR] Missing package ({exc.name}) in {sys.executable}")
    print("Install with: pip install numpy pyserial")
    sys.exit(1)

try:
    from PIL import Image
except ImportError:
    Image = None  # optional fast box filter; pure-numpy fallback used automatically


OLED_W = 128
OLED_H = 64
FRAME_BYTES = (OLED_W * OLED_H) // 8
SYNC_MAGIC = b"\xAA\x55\xF0\x0F"
DEFAULT_PORT = "COM5"
DEFAULT_BAUD = 921600
ROI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "yt_region.json")

DITHER_MODES = ("bayer", "thresh", "edge")
LAYOUT_MODES = ("std", "theater", "full")

# 4x4 Bayer ordered dithering threshold matrix normalized to [0..255]
_BAYER_4X4 = (
    np.array(
        [
            [0, 8, 2, 10],
            [12, 4, 14, 6],
            [3, 11, 1, 9],
            [15, 7, 13, 5],
        ],
        dtype=np.float32,
    )
    + 0.5
) * (255.0 / 16.0)
BAYER_TILE = np.tile(_BAYER_4X4, (OLED_H // 4, OLED_W // 4)).astype(np.uint8)


# --- Win32 GDI / User32 bindings via ctypes (64-bit safe) ---
class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


_u32 = ctypes.WinDLL("user32", use_last_error=True)
_g32 = ctypes.WinDLL("gdi32", use_last_error=True)
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

_u32.GetDC.argtypes = [wintypes.HWND]
_u32.GetDC.restype = wintypes.HDC
_u32.GetWindowDC.argtypes = [wintypes.HWND]
_u32.GetWindowDC.restype = wintypes.HDC
_u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_u32.ReleaseDC.restype = ctypes.c_int
_u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_u32.GetClientRect.restype = wintypes.BOOL
_u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
_u32.ClientToScreen.restype = wintypes.BOOL
_u32.IsWindowVisible.argtypes = [wintypes.HWND]
_u32.IsWindowVisible.restype = wintypes.BOOL
_u32.IsIconic.argtypes = [wintypes.HWND]
_u32.IsIconic.restype = wintypes.BOOL
_u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_u32.GetWindowTextLengthW.restype = ctypes.c_int
_u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_u32.GetWindowTextW.restype = ctypes.c_int
_u32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_u32.EnumWindows.restype = wintypes.BOOL
_u32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
_u32.PrintWindow.restype = wintypes.BOOL
_u32.GetSystemMetrics.argtypes = [ctypes.c_int]
_u32.GetSystemMetrics.restype = ctypes.c_int
_u32.SetProcessDPIAware.argtypes = []
_u32.SetProcessDPIAware.restype = wintypes.BOOL

_g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_g32.CreateCompatibleDC.restype = wintypes.HDC
_g32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
_g32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
_g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_g32.SelectObject.restype = wintypes.HGDIOBJ
_g32.BitBlt.argtypes = [
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
]
_g32.BitBlt.restype = wintypes.BOOL
_g32.GetDIBits.argtypes = [
    wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
    ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
]
_g32.GetDIBits.restype = ctypes.c_int
_g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_g32.DeleteObject.restype = wintypes.BOOL
_g32.DeleteDC.argtypes = [wintypes.HDC]
_g32.DeleteDC.restype = wintypes.BOOL


@dataclass
class CaptureTarget:
    kind: str  # "pip" | "youtube" | "roi" | "screen"
    bbox: tuple[int, int, int, int]  # (left, top, right, bottom) in physical screen px
    hwnd: int = 0
    client_origin: tuple[int, int] = (0, 0)
    client_size: tuple[int, int] = (0, 0)
    label: str = ""


def enable_dpi_awareness() -> None:
    """Ensure Win32 coordinates match physical pixels on high-DPI Windows screens."""
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            _u32.SetProcessDPIAware()
        except Exception:
            pass


def get_primary_screen_size() -> tuple[int, int]:
    return int(_u32.GetSystemMetrics(0)), int(_u32.GetSystemMetrics(1))


def load_saved_roi(path: str = ROI_FILE) -> Optional[tuple[int, int, int, int]]:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        bbox = tuple(int(v) for v in data["bbox"])
        if len(bbox) == 4 and bbox[2] - bbox[0] >= 20 and bbox[3] - bbox[1] >= 20:
            return bbox  # type: ignore[return-value]
    except Exception:
        return None
    return None


def save_roi(bbox: tuple[int, int, int, int], path: str = ROI_FILE) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"bbox": list(bbox)}, fh)


def clear_saved_roi(path: str = ROI_FILE) -> None:
    if os.path.isfile(path):
        os.remove(path)


def _get_client_rect_screen(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    if not hwnd or not _u32.IsWindowVisible(hwnd) or _u32.IsIconic(hwnd):
        return None
    rect = wintypes.RECT()
    if not _u32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w < 80 or h < 60:
        return None
    pt = wintypes.POINT(0, 0)
    if not _u32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return (int(pt.x), int(pt.y), int(pt.x + w), int(pt.y + h))


def _enum_visible_windows() -> list[tuple[int, str]]:
    windows: list[tuple[int, str]] = []

    def cb(hwnd: int, _lparam: int) -> bool:
        if _u32.IsWindowVisible(hwnd) and not _u32.IsIconic(hwnd):
            n = _u32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                _u32.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value
                if title:
                    windows.append((int(hwnd), title))
        return True

    _u32.EnumWindows(_WNDENUMPROC(cb), 0)
    return windows


def compute_youtube_crop(
    client_rect: tuple[int, int, int, int],
    screen_size: tuple[int, int],
    layout: str,
) -> tuple[int, int, int, int]:
    """Compute the player bounding box inside a YouTube browser client rectangle."""
    cl, ct, cr, cb = client_rect
    cw, ch = cr - cl, cb - ct
    sw, sh = screen_size

    if cw >= sw - 20 and ch >= sh - 20 and ct <= 4:
        return client_rect
    if layout == "full":
        return client_rect

    top_trim = min(int(ch * 0.145), 145)
    vx0 = cl
    vy0 = ct + top_trim
    avail_h = max(60, cb - vy0)

    if layout == "theater":
        vw = cw
        vh = min(avail_h, int(vw * 9 / 16))
        return (vx0, vy0, vx0 + vw, vy0 + max(60, vh))

    if cw >= 1100:
        margin_x = int(cw * 0.018)
        vw = int(cw * 0.655)
        vx0 = cl + margin_x
        vh = min(avail_h, int(vw * 9 / 16))
        return (vx0, vy0, vx0 + vw, vy0 + max(60, vh))

    vw = cw
    vh = min(avail_h, int(vw * 9 / 16))
    return (vx0, vy0, vx0 + vw, vy0 + max(60, vh))


def find_capture_target(
    source_mode: str,
    layout: str,
    custom_roi: Optional[tuple[int, int, int, int]],
) -> CaptureTarget:
    """Resolve the active YouTube screen/window region to capture."""
    sw, sh = get_primary_screen_size()
    screen_box = (0, 0, sw, sh)

    if source_mode == "screen":
        return CaptureTarget(kind="screen", bbox=screen_box, label="Full Screen")

    if custom_roi is not None and source_mode in ("auto", "roi"):
        return CaptureTarget(kind="roi", bbox=custom_roi, label="Custom YT Region")

    if source_mode == "auto":
        windows = _enum_visible_windows()

        # Priority 1: Picture-in-Picture window (pure YouTube video, zero UI)
        for hwnd, title in windows:
            tl = title.lower()
            if "picture in picture" in tl or "picture-in-picture" in tl:
                rect = _get_client_rect_screen(hwnd)
                if rect:
                    return CaptureTarget(
                        kind="pip",
                        bbox=rect,
                        hwnd=hwnd,
                        client_origin=(rect[0], rect[1]),
                        client_size=(rect[2] - rect[0], rect[3] - rect[1]),
                        label="YouTube PiP",
                    )

        # Priority 2: Active YouTube browser tab
        for hwnd, title in windows:
            if " - youtube" in title.lower():
                rect = _get_client_rect_screen(hwnd)
                if rect:
                    crop = compute_youtube_crop(rect, (sw, sh), layout)
                    short_title = title.split(" - YouTube")[0][:36]
                    return CaptureTarget(
                        kind="youtube",
                        bbox=crop,
                        hwnd=hwnd,
                        client_origin=(rect[0], rect[1]),
                        client_size=(rect[2] - rect[0], rect[3] - rect[1]),
                        label=f"YT ({layout}): {short_title}",
                    )

    return CaptureTarget(kind="screen", bbox=screen_box, label="Full Screen (fallback)")


def _read_dib_bgra(src_dc: int, bmp: int, mem_dc: int, w: int, h: int) -> Optional[np.ndarray]:
    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h  # negative = top-down DIB
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0  # BI_RGB

    buf = np.empty((h, w, 4), dtype=np.uint8)
    lines = _g32.GetDIBits(mem_dc, bmp, 0, h, buf.ctypes.data, ctypes.byref(bmi), 0)
    if lines != h:
        return None
    return buf[:, :, :3]


def _capture_dc_region(
    hwnd_for_dc: Optional[int],
    w: int,
    h: int,
    draw_fn,
) -> Optional[np.ndarray]:
    """Shared GDI capture wrapper ensuring strict cleanup of DCs and bitmaps."""
    if w < 10 or h < 10:
        return None
    src_dc = _u32.GetWindowDC(hwnd_for_dc) if hwnd_for_dc else _u32.GetDC(None)
    if not src_dc:
        return None
    mem_dc = 0
    bmp = 0
    old_bmp = 0
    try:
        mem_dc = _g32.CreateCompatibleDC(src_dc)
        if not mem_dc:
            return None
        bmp = _g32.CreateCompatibleBitmap(src_dc, w, h)
        if not bmp:
            return None
        old_bmp = _g32.SelectObject(mem_dc, bmp)
        if not draw_fn(src_dc, mem_dc):
            return None
        # Deselect bitmap before calling GetDIBits per Win32 spec
        _g32.SelectObject(mem_dc, old_bmp)
        old_bmp = 0
        return _read_dib_bgra(src_dc, bmp, mem_dc, w, h)
    finally:
        if old_bmp and mem_dc:
            _g32.SelectObject(mem_dc, old_bmp)
        if bmp:
            _g32.DeleteObject(bmp)
        if mem_dc:
            _g32.DeleteDC(mem_dc)
        _u32.ReleaseDC(hwnd_for_dc, src_dc)


def capture_window_printwindow(
    hwnd: int,
    client_size: tuple[int, int],
    crop_rel: tuple[int, int, int, int],
) -> Optional[np.ndarray]:
    """Capture browser client area via DWM PrintWindow even behind other windows."""
    w, h = client_size
    if w < 20 or h < 20 or not hwnd:
        return None

    def do_print(_src_dc: int, mem_dc: int) -> bool:
        # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) = 3
        return bool(_u32.PrintWindow(hwnd, mem_dc, 3) or _u32.PrintWindow(hwnd, mem_dc, 2))

    bgr = _capture_dc_region(hwnd, w, h, do_print)
    if bgr is None:
        return None

    x0, y0, x1, y1 = crop_rel
    x0 = max(0, min(w - 1, x0))
    y0 = max(0, min(h - 1, y0))
    x1 = max(x0 + 1, min(w, x1))
    y1 = max(y0 + 1, min(h, y1))
    return np.ascontiguousarray(bgr[y0:y1, x0:x1])


def capture_screen_bbox(bbox: tuple[int, int, int, int]) -> Optional[np.ndarray]:
    """Capture an arbitrary physical screen rectangle via GDI BitBlt."""
    left, top, right, bottom = bbox
    w, h = right - left, bottom - top
    if w < 10 or h < 10:
        return None

    def do_blt(src_dc: int, mem_dc: int) -> bool:
        return bool(_g32.BitBlt(mem_dc, 0, 0, w, h, src_dc, left, top, 0x00CC0020))

    return _capture_dc_region(None, w, h, do_blt)


def capture_target_frame(target: CaptureTarget, allow_printwindow: bool) -> Optional[np.ndarray]:
    """Capture BGR frame from the resolved target."""
    if allow_printwindow and target.hwnd and target.kind in ("pip", "youtube"):
        ox, oy = target.client_origin
        bl, bt, br, bb = target.bbox
        crop_rel = (bl - ox, bt - oy, br - ox, bb - oy)
        frame = capture_window_printwindow(target.hwnd, target.client_size, crop_rel)
        if frame is not None and int(frame.max()) > 4:
            return frame

    return capture_screen_bbox(target.bbox)


def _resize_gray_2d(gray: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    """Resize grayscale array using Pillow BOX filter if present, else pure-numpy 2x2 grid."""
    if Image is not None:
        return np.asarray(
            Image.fromarray(gray).resize((out_w, out_h), Image.Resampling.BOX),
            dtype=np.uint8,
        )

    src_h, src_w = gray.shape
    ys = np.linspace(0, max(0, src_h - 1), out_h)
    xs = np.linspace(0, max(0, src_w - 1), out_w)
    y0 = np.clip(np.floor(ys).astype(np.intp), 0, src_h - 1)
    x0 = np.clip(np.floor(xs).astype(np.intp), 0, src_w - 1)
    y1 = np.clip(y0 + max(1, src_h // (out_h * 2)), 0, src_h - 1)
    x1 = np.clip(x0 + max(1, src_w // (out_w * 2)), 0, src_w - 1)

    acc = (
        gray[y0[:, None], x0[None, :]].astype(np.uint16)
        + gray[y0[:, None], x1[None, :]].astype(np.uint16)
        + gray[y1[:, None], x0[None, :]].astype(np.uint16)
        + gray[y1[:, None], x1[None, :]].astype(np.uint16)
    ) >> 2
    return acc.astype(np.uint8)


def resize_to_oled(gray: np.ndarray) -> np.ndarray:
    """Resize grayscale frame to 128x64, letterboxing portrait sources (e.g. Shorts)."""
    h, w = gray.shape[:2]
    if w <= 0 or h <= 0:
        return np.zeros((OLED_H, OLED_W), dtype=np.uint8)

    aspect = w / float(h)
    if aspect < 1.15:
        new_h = OLED_H
        new_w = max(1, min(OLED_W, int(round(OLED_H * aspect))))
        resized = _resize_gray_2d(gray, new_w, new_h)
        canvas = np.zeros((OLED_H, OLED_W), dtype=np.uint8)
        x_off = (OLED_W - new_w) // 2
        canvas[:, x_off : x_off + new_w] = resized
        return canvas

    return _resize_gray_2d(gray, OLED_W, OLED_H)


def enhance_contrast(gray: np.ndarray) -> np.ndarray:
    """Gentle percentile contrast stretch so dark YouTube scenes stay readable."""
    lo, hi = np.percentile(gray, (2, 98))
    if hi - lo < 18:
        return gray
    scaled = np.clip((gray.astype(np.float32) - lo) * (255.0 / (hi - lo)), 0, 255)
    return scaled.astype(np.uint8)


def otsu_threshold(gray: np.ndarray) -> int:
    """Compute Otsu optimal global threshold in pure numpy."""
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total = gray.size
    if total == 0:
        return 127
    bins = np.arange(256, dtype=np.float64)
    w1 = np.cumsum(hist)
    w2 = total - w1
    m1 = np.cumsum(hist * bins)
    total_mean = m1[-1]
    denom = w1 * w2
    valid = denom > 0
    if not np.any(valid):
        return 127
    mean1 = np.zeros(256, dtype=np.float64)
    mean2 = np.zeros(256, dtype=np.float64)
    mean1[valid] = m1[valid] / w1[valid]
    mean2[valid] = (total_mean - m1[valid]) / w2[valid]
    var_between = np.zeros(256, dtype=np.float64)
    var_between[valid] = w1[valid] * w2[valid] * (mean1[valid] - mean2[valid]) ** 2
    return int(np.argmax(var_between))


def edge_mask(gray: np.ndarray, threshold: int = 75) -> np.ndarray:
    """Fast pure-numpy gradient edge mask matching (H, W) shape."""
    g = gray.astype(np.int16)
    mag = np.zeros_like(g)
    mag[1:-1, 1:-1] = np.abs(g[1:-1, 2:] - g[1:-1, :-2]) + np.abs(g[2:, 1:-1] - g[:-2, 1:-1])
    return (mag > threshold).astype(np.uint8)


def binarize_for_oled(
    bgr_frame: np.ndarray,
    dither_mode: str = "bayer",
    invert: bool = False,
) -> np.ndarray:
    """Convert a BGR frame into a (64, 128) uint8 binary mask (0 or 1)."""
    b = bgr_frame[:, :, 0].astype(np.uint16)
    g = bgr_frame[:, :, 1].astype(np.uint16)
    r = bgr_frame[:, :, 2].astype(np.uint16)
    gray = ((29 * b + 150 * g + 77 * r) >> 8).astype(np.uint8)

    small = resize_to_oled(gray)
    small = enhance_contrast(small)

    if dither_mode == "thresh":
        thr = otsu_threshold(small)
        bits = (small > thr).astype(np.uint8)
    elif dither_mode == "edge":
        edges = edge_mask(small)
        dithered = (small > BAYER_TILE).astype(np.uint8)
        bits = np.where(edges > 0, 1, dithered).astype(np.uint8)
    else:
        bits = (small > BAYER_TILE).astype(np.uint8)

    if invert:
        bits = 1 - bits
    return bits


def pack_ssd1306_buffer(bits: np.ndarray) -> bytes:
    """Pack a (64, 128) binary array into exact 1024-byte SSD1306 page buffer."""
    if bits.shape != (OLED_H, OLED_W):
        raise ValueError(f"Expected ({OLED_H}, {OLED_W}), got {bits.shape}")
    pages = (bits != 0).astype(np.uint8).reshape(OLED_H // 8, 8, OLED_W)
    packed = np.packbits(pages, axis=1, bitorder="little").reshape(-1)
    return packed.tobytes()


def select_region_interactive() -> Optional[tuple[int, int, int, int]]:
    """Open a transparent overlay so the user can drag a box directly over YouTube."""
    selected: dict[str, Optional[tuple[int, int, int, int]]] = {"bbox": None}
    start_scr = {"x": 0, "y": 0}
    start_cvs = {"x": 0, "y": 0}
    rect_id = {"id": None}

    root = tk.Tk()
    root.attributes("-fullscreen", True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.28)
    root.configure(bg="black", cursor="crosshair")

    canvas = tk.Canvas(root, bg="black", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.create_text(
        root.winfo_screenwidth() // 2,
        40,
        text="Drag box over YouTube video (ESC to cancel)",
        fill="yellow",
        font=("Segoe UI", 16, "bold"),
    )

    def on_press(evt: tk.Event) -> None:
        start_scr["x"], start_scr["y"] = evt.x_root, evt.y_root
        start_cvs["x"], start_cvs["y"] = evt.x, evt.y
        if rect_id["id"] is not None:
            canvas.delete(rect_id["id"])
        rect_id["id"] = canvas.create_rectangle(
            evt.x, evt.y, evt.x, evt.y, outline="#00FF66", width=3
        )

    def on_drag(evt: tk.Event) -> None:
        if rect_id["id"] is not None:
            canvas.coords(rect_id["id"], start_cvs["x"], start_cvs["y"], evt.x, evt.y)

    def on_release(evt: tk.Event) -> None:
        x0, x1 = sorted((int(start_scr["x"]), int(evt.x_root)))
        y0, y1 = sorted((int(start_scr["y"]), int(evt.y_root)))
        if (x1 - x0) >= 20 and (y1 - y0) >= 20:
            selected["bbox"] = (x0, y0, x1, y1)
        root.destroy()

    def on_escape(_evt: tk.Event) -> None:
        root.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    root.bind("<Escape>", on_escape)
    root.mainloop()

    if selected["bbox"] is not None:
        save_roi(selected["bbox"])
        print(f"[ROI] Saved region: {selected['bbox']}")
    return selected["bbox"]


class TkPreviewWindow:
    """Lightweight built-in 4x OLED preview window without OpenCV."""

    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("ESP32 OLED Preview (press v in console to hide)")
        self.root.resizable(False, False)
        self.w = OLED_W * 4
        self.h = OLED_H * 4
        self.label = tk.Label(self.root, bg="black")
        self.label.pack()
        self.photo: Optional[tk.PhotoImage] = None
        self.closed = False
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self) -> None:
        self.closed = True
        self.close()

    def update(self, bits: np.ndarray) -> None:
        if self.closed:
            return
        up = np.repeat(np.repeat((bits * 255).astype(np.uint8), 4, axis=0), 4, axis=1)
        rgb = np.repeat(up[:, :, None], 3, axis=2)
        ppm = f"P6 {self.w} {self.h} 255\n".encode("ascii") + rgb.tobytes()
        self.photo = tk.PhotoImage(data=ppm, format="PPM")
        self.label.configure(image=self.photo)
        self.root.update_idletasks()
        self.root.update()

    def close(self) -> None:
        self.closed = True
        try:
            self.root.destroy()
        except Exception:
            pass


def find_esp32_port(preferred: str = DEFAULT_PORT) -> str:
    ports = list(serial.tools.list_ports.comports())
    for p in ports:
        if p.device.upper() == preferred.upper():
            return p.device
    for p in ports:
        desc = f"{p.description} {p.manufacturer or ''}".lower()
        if any(k in desc for k in ("cp210", "ch340", "ch9102", "ftdi", "usb serial", "esp32", "jtag")):
            return p.device
    return preferred


class VideoSerialStream:
    """High-speed USB Serial frame sender with ACK flow control and auto-reconnect."""

    def __init__(self, port: str, baud: int = DEFAULT_BAUD) -> None:
        self.preferred_port = port
        self.baud = baud
        self.ser: Optional[serial.Serial] = None
        self.last_connect_attempt = 0.0

    def ensure_connected(self) -> bool:
        if self.ser and self.ser.is_open:
            return True
        now = time.monotonic()
        if now - self.last_connect_attempt < 1.5:
            return False
        self.last_connect_attempt = now
        port = find_esp32_port(self.preferred_port)
        try:
            self.ser = serial.Serial(port, self.baud, timeout=0.045, write_timeout=0.2)
            print(f"[ESP32] Connected on {port} @ {self.baud} baud")
            time.sleep(1.6)
            self.ser.reset_input_buffer()
            return True
        except serial.SerialException as exc:
            print(f"[ESP32] Waiting for {port} ({exc})...")
            self.ser = None
            return False

    def send_frame(self, packed_1024: bytes) -> bool:
        if not self.ser or not self.ser.is_open:
            return False
        try:
            self.ser.reset_input_buffer()
            self.ser.write(SYNC_MAGIC + packed_1024)
            self.ser.flush()
            ack = self.ser.read(1)
            return ack == b"K"
        except serial.SerialException:
            print("[ESP32] Connection lost, reconnecting...")
            self.close()
            return False

    def close(self) -> None:
        if self.ser:
            try:
                self.ser.close()
            except serial.SerialException:
                pass
            self.ser = None


def main() -> None:
    parser = argparse.ArgumentParser(description="Mirror YouTube video screen onto ESP32 128x64 OLED")
    parser.add_argument("--port", default=DEFAULT_PORT, help="ESP32 COM port (default: COM5)")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD, help="Serial baud rate (default: 921600)")
    parser.add_argument("--select", action="store_true", help="Drag box over YouTube video at startup")
    parser.add_argument("--screen", action="store_true", help="Mirror full screen instead of auto YouTube window")
    parser.add_argument("--preview", action="store_true", help="Show local 4x OLED preview window on PC")
    args = parser.parse_args()

    enable_dpi_awareness()

    custom_roi = select_region_interactive() if args.select else load_saved_roi()
    source_mode = "screen" if args.screen else ("roi" if custom_roi else "auto")
    dither_idx = 0
    layout_idx = 0
    invert = False
    preview_win: Optional[TkPreviewWindow] = TkPreviewWindow() if args.preview else None
    allow_pw = True
    pw_black_streak = 0

    print("=== ESP32 YouTube Screen Mirror (128x64 OLED) ===")
    print("Hotkeys: [s] drag YT box | [a] auto YT detect | [t] layout (std/theater/full)")
    print("         [m] screen/auto | [d] dither (bayer/thresh/edge) | [i] invert | [v] preview | [q] quit")

    stream = VideoSerialStream(args.port, args.baud)
    last_target_check = 0.0
    target = find_capture_target(source_mode, LAYOUT_MODES[layout_idx], custom_roi)
    fps_count = 0
    fps_timer = time.monotonic()

    try:
        while True:
            while msvcrt.kbhit():
                ch = msvcrt.getwch().lower()
                if ch == "q":
                    return
                if ch == "d":
                    dither_idx = (dither_idx + 1) % len(DITHER_MODES)
                    print(f"[RENDER] Mode: {DITHER_MODES[dither_idx]}")
                elif ch == "t":
                    layout_idx = (layout_idx + 1) % len(LAYOUT_MODES)
                    last_target_check = 0.0
                    print(f"[LAYOUT] YT crop: {LAYOUT_MODES[layout_idx]}")
                elif ch == "i":
                    invert = not invert
                    print(f"[RENDER] Invert: {invert}")
                elif ch == "v":
                    if preview_win is None or preview_win.closed:
                        preview_win = TkPreviewWindow()
                    else:
                        preview_win.close()
                        preview_win = None
                elif ch == "s":
                    picked = select_region_interactive()
                    if picked:
                        custom_roi = picked
                        source_mode = "roi"
                        last_target_check = 0.0
                elif ch == "a":
                    clear_saved_roi()
                    custom_roi = None
                    source_mode = "auto"
                    allow_pw = True
                    pw_black_streak = 0
                    last_target_check = 0.0
                    print("[TARGET] Reset to auto YouTube detection")
                elif ch == "m":
                    source_mode = "screen" if source_mode != "screen" else "auto"
                    last_target_check = 0.0
                    print(f"[TARGET] Source mode: {source_mode}")

            if not stream.ensure_connected():
                time.sleep(0.1)
                continue

            now = time.monotonic()
            if now - last_target_check >= 0.5:
                target = find_capture_target(source_mode, LAYOUT_MODES[layout_idx], custom_roi)
                last_target_check = now

            frame = capture_target_frame(target, allow_printwindow=allow_pw)
            if frame is None:
                time.sleep(0.05)
                continue

            if allow_pw and target.kind in ("pip", "youtube"):
                if int(frame.max()) <= 4:
                    pw_black_streak += 1
                    if pw_black_streak >= 8:
                        allow_pw = False
                        print("[CAPTURE] Switched to screen grab fallback for visible YT window")
                else:
                    pw_black_streak = 0

            bits = binarize_for_oled(frame, dither_mode=DITHER_MODES[dither_idx], invert=invert)
            packed = pack_ssd1306_buffer(bits)
            stream.send_frame(packed)

            if preview_win is not None and not preview_win.closed:
                preview_win.update(bits)

            fps_count += 1
            if now - fps_timer >= 1.5:
                fps = fps_count / (now - fps_timer)
                print(f"[{fps:4.1f} FPS] {target.label} | {DITHER_MODES[dither_idx]}")
                fps_count = 0
                fps_timer = now
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        if preview_win is not None:
            preview_win.close()
        stream.close()


if __name__ == "__main__":
    main()
