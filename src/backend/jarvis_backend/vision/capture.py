"""Screen capture (Windows GDI) and PNG encoding without third-party imaging libraries."""

from __future__ import annotations

import os
import struct
import sys
import time
import zlib


def encode_png(rgb: bytes, width: int, height: int) -> bytes:
    """Encode 8-bit RGB pixels as PNG (filter type 0 per row)."""
    stride = width * 3
    raw = b"".join(b"\x00" + rgb[y * stride:(y + 1) * stride] for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


class CaptureError(RuntimeError):
    pass


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    # Private library instances: argtypes set here must not affect other modules using ctypes.windll.
    _user32 = ctypes.WinDLL("user32")
    _gdi32 = ctypes.WinDLL("gdi32")

    _user32.GetDC.restype = wintypes.HDC
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    _gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
    _gdi32.SetBrushOrgEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    _gdi32.StretchBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    _gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                                 ctypes.c_void_p, wintypes.UINT]
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                    ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    _dpi_done = False

    def _dpi_aware() -> None:
        global _dpi_done
        if not _dpi_done:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor: real pixel coordinates
            except Exception:  # noqa: BLE001
                try:
                    _user32.SetProcessDPIAware()
                except Exception:  # noqa: BLE001
                    pass
            _dpi_done = True

    def _jarvis_windows() -> list[int]:
        """Visible top-level windows of the JARVIS desktop app (our parent process)."""
        pid = int(os.environ.get("JARVIS_PARENT_PID") or 0)
        if not pid:
            return []
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lparam):
            owner = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == pid and _user32.IsWindowVisible(hwnd):
                found.append(hwnd)
            return True

        _user32.EnumWindows(_cb, 0)
        return found

    def capture_screen(max_width: int | None = 1600, hide_jarvis: bool = True) -> tuple[bytes, int, int]:
        """Capture the primary monitor; returns (png, width, height)."""
        _dpi_aware()
        hidden: list[int] = []
        foreground = _user32.GetForegroundWindow()
        if hide_jarvis:
            hidden = _jarvis_windows()
            for hwnd in hidden:
                _user32.ShowWindow(hwnd, 0)  # SW_HIDE
            if hidden:
                time.sleep(0.35)  # let the desktop compositor redraw what was behind
        try:
            sw, sh = _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)
            if sw <= 0 or sh <= 0:
                raise CaptureError("Не удалось определить размер экрана")
            scale = min(1.0, (max_width / sw) if max_width else 1.0)
            tw, th = max(1, int(sw * scale)), max(1, int(sh * scale))
            screen = _user32.GetDC(None)
            mem = _gdi32.CreateCompatibleDC(screen)
            bmp = _gdi32.CreateCompatibleBitmap(screen, tw, th)
            old = _gdi32.SelectObject(mem, bmp)
            try:
                _gdi32.SetStretchBltMode(mem, 4)  # HALFTONE: smooth downscaling
                _gdi32.SetBrushOrgEx(mem, 0, 0, None)
                if not _gdi32.StretchBlt(mem, 0, 0, tw, th, screen, 0, 0, sw, sh, 0x00CC0020 | 0x40000000):
                    raise CaptureError("Windows не дал сделать снимок экрана")
                header = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), tw, -th, 1, 32, 0, 0, 0, 0, 0, 0)
                buf = ctypes.create_string_buffer(tw * th * 4)
                if not _gdi32.GetDIBits(mem, bmp, 0, th, buf, ctypes.byref(header), 0):
                    raise CaptureError("Не удалось прочитать снимок экрана")
            finally:
                _gdi32.SelectObject(mem, old)
                _gdi32.DeleteObject(bmp)
                _gdi32.DeleteDC(mem)
                _user32.ReleaseDC(None, screen)
        finally:
            for hwnd in hidden:
                # The window that had focus gets it back; others reappear without stealing focus.
                _user32.ShowWindow(hwnd, 5 if hwnd == foreground else 8)  # SW_SHOW / SW_SHOWNA
            if foreground in hidden:
                _user32.SetForegroundWindow(foreground)
        bgra = buf.raw
        rgb = bytearray(tw * th * 3)
        rgb[0::3] = bgra[2::4]
        rgb[1::3] = bgra[1::4]
        rgb[2::3] = bgra[0::4]
        return encode_png(bytes(rgb), tw, th), tw, th

else:
    def capture_screen(max_width: int | None = 1600, hide_jarvis: bool = True) -> tuple[bytes, int, int]:
        """Test stand-in: a small gradient image (real capture is Windows-only)."""
        w, h = 320, 180
        rgb = bytearray(w * h * 3)
        for y in range(h):
            for x in range(w):
                i = (y * w + x) * 3
                rgb[i], rgb[i + 1], rgb[i + 2] = x * 255 // w, y * 255 // h, 160
        return encode_png(bytes(rgb), w, h), w, h
