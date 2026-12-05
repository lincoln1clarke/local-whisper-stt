"""The tray recorder's icon and popup.

A notification-area icon that is always there, and a small popup beside it
with one button (Record / Stop), the transcript path (click to copy), progress
while the transcript is still being written, and a history of recent
recordings.

PLAN.md rejected a tray icon for the live dictation, because Windows 11 hides
new icons in the overflow and an icon that only appears while recording would
often go unseen. This one is different: it is permanent, and it is something
you go to rather than something that has to catch your eye -- the recording
square beside the tray does that job. Pin it out of the overflow once and it
stays.

Everything is drawn with GDI through ctypes, like the recording dot. No
tkinter, no third-party UI toolkit: the supervisor stays stdlib-and-ctypes, and
the popup costs a window, not a runtime.

It runs on its own thread with its own message loop -- never the main thread,
which runs the keyboard hook. A slow paint, or a click that opens the
microphone, must not be able to stall keyboard input for the whole machine.
It talks to the supervisor only through ``RecordingManager``, whose lock is
never the supervisor's own.
"""

from __future__ import annotations

import ctypes
import math
import threading
import time
from ctypes import wintypes

from ..core import transcript as tx
from ..core.tray_view import icon_state, tooltip_for, view_for
from .indicator import SQUARE_COLOR, SQUARE_OFFSET, SQUARE_SIZE, RecordingDot

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
try:
    dwmapi = ctypes.WinDLL("dwmapi")
except OSError:  # pragma: no cover - always present on Windows 10+
    dwmapi = None

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

# -- messages and flags ---------------------------------------------------

WM_DESTROY = 0x0002
WM_ACTIVATE = 0x0006
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_ERASEBKGND = 0x0014
WM_SETCURSOR = 0x0020
WM_KEYDOWN = 0x0100
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_MOUSELEAVE = 0x02A3
WM_DISPLAYCHANGE = 0x007E
WM_DPICHANGED = 0x02E0
WM_APP = 0x8000
WM_TRAY = WM_APP + 1
WM_SHUTDOWN = WM_APP + 2
WM_SHOW_POPUP = WM_APP + 3

WA_INACTIVE = 0
VK_ESCAPE = 0x1B

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
CS_DROPSHADOW = 0x00020000

SW_HIDE = 0
HWND_TOPMOST = -1
SWP_SHOWWINDOW = 0x0040

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4

IDC_ARROW = 32512
IDC_HAND = 32649
TME_LEAVE = 0x2
TRANSPARENT = 1
NULL_PEN = 8
DT_LEFT = 0x0
DT_CENTER = 0x1
DT_VCENTER = 0x4
DT_SINGLELINE = 0x20
DT_NOPREFIX = 0x800
DT_CALCRECT = 0x400
DT_END_ELLIPSIS = 0x8000
DT_PATH_ELLIPSIS = 0x4000
SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
MONITOR_DEFAULTTONEAREST = 2
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
SM_CXSMICON = 49
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWCP_ROUND = 2

TIMER_ID = 1
FAST_TICK_MS = 80  # while the popup is open: spinner and clock
SLOW_TICK_MS = 500  # otherwise: just the tray icon and tooltip
COPIED_FLASH_S = 1.6


def rgb(r: int, g: int, b: int) -> int:
    return r | (g << 8) | (b << 16)


# Windows 11 flyout colours, dark.
BG = rgb(32, 32, 32)
SURFACE = rgb(45, 45, 45)
SURFACE_HOVER = rgb(58, 58, 58)
BORDER = rgb(64, 64, 64)
TEXT = rgb(240, 240, 240)
MUTED = rgb(170, 170, 170)
RED = rgb(196, 43, 28)
RED_HOVER = rgb(214, 60, 45)
CRIMSON = rgb(220, 20, 60)
BLUE = rgb(96, 165, 250)
WARN = rgb(252, 211, 77)
GREEN = rgb(108, 203, 95)

TONES = {"idle": TEXT, "recording": CRIMSON, "busy": BLUE, "warn": WARN}

# -- structures -----------------------------------------------------------


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("hwndTrack", wintypes.HWND), ("dwHoverTime", wintypes.DWORD)]


class BITMAPINFOHEADER(ctypes.Structure):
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


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HBITMAP),
                ("hbmColor", wintypes.HBITMAP)]


# -- prototypes: without these ctypes truncates 64-bit handles -------------

H = wintypes.HANDLE
user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
user32.RegisterClassW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
)
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = (wintypes.HWND,)
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT)
user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
user32.InvalidateRect.argtypes = (wintypes.HWND, ctypes.c_void_p, wintypes.BOOL)
user32.BeginPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = (wintypes.HWND, ctypes.POINTER(PAINTSTRUCT))
user32.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
user32.FillRect.argtypes = (wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH)
user32.DrawTextW.argtypes = (wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int,
                             ctypes.POINTER(wintypes.RECT), wintypes.UINT)
user32.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p)
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)
user32.LoadCursorW.argtypes = (wintypes.HINSTANCE, ctypes.c_void_p)
user32.LoadCursorW.restype = H
user32.SetCursor.argtypes = (H,)
user32.GetCursorPos.argtypes = (ctypes.POINTER(wintypes.POINT),)
user32.MonitorFromPoint.argtypes = (wintypes.POINT, wintypes.DWORD)
user32.MonitorFromPoint.restype = H
user32.GetMonitorInfoW.argtypes = (H, ctypes.POINTER(MONITORINFO))
user32.TrackMouseEvent.argtypes = (ctypes.POINTER(TRACKMOUSEEVENT),)
user32.RegisterWindowMessageW.argtypes = (wintypes.LPCWSTR,)
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.GetMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = (ctypes.c_int,)
user32.OpenClipboard.argtypes = (wintypes.HWND,)
user32.SetClipboardData.argtypes = (wintypes.UINT, H)
user32.SetClipboardData.restype = H
user32.CreateIconIndirect.argtypes = (ctypes.POINTER(ICONINFO),)
user32.CreateIconIndirect.restype = wintypes.HICON
user32.DestroyIcon.argtypes = (wintypes.HICON,)
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
try:
    user32.SetThreadDpiAwarenessContext.argtypes = (ctypes.c_void_p,)
    user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user32.GetDpiForWindow.argtypes = (wintypes.HWND,)
    user32.GetDpiForWindow.restype = wintypes.UINT
    user32.GetSystemMetricsForDpi.argtypes = (ctypes.c_int, wintypes.UINT)
    _HAS_DPI = True
except AttributeError:  # pragma: no cover - pre-1703 Windows 10
    _HAS_DPI = False

shell32.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
user32.FindWindowW.restype = wintypes.HWND
user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
user32.MonitorFromWindow.restype = H
try:
    shcore = ctypes.WinDLL("shcore")
    shcore.GetDpiForMonitor.argtypes = (H, ctypes.c_int, ctypes.POINTER(wintypes.UINT),
                                        ctypes.POINTER(wintypes.UINT))
except (OSError, AttributeError):  # pragma: no cover - Windows 8.1+
    shcore = None

kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
kernel32.GlobalAlloc.restype = H
kernel32.GlobalLock.argtypes = (H,)
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = (H,)
kernel32.GlobalFree.argtypes = (H,)
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

gdi32.CreateCompatibleDC.argtypes = (wintypes.HDC,)
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int)
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = (wintypes.HDC, H)
gdi32.SelectObject.restype = H
gdi32.DeleteObject.argtypes = (H,)
gdi32.DeleteDC.argtypes = (wintypes.HDC,)
gdi32.BitBlt.argtypes = (wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD)
gdi32.CreateSolidBrush.argtypes = (wintypes.COLORREF,)
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.CreatePen.argtypes = (ctypes.c_int, ctypes.c_int, wintypes.COLORREF)
gdi32.CreatePen.restype = H
gdi32.GetStockObject.argtypes = (ctypes.c_int,)
gdi32.GetStockObject.restype = H
gdi32.RoundRect.argtypes = (wintypes.HDC,) + (ctypes.c_int,) * 6
gdi32.Ellipse.argtypes = (wintypes.HDC,) + (ctypes.c_int,) * 4
gdi32.Rectangle.argtypes = (wintypes.HDC,) + (ctypes.c_int,) * 4
gdi32.SetTextColor.argtypes = (wintypes.HDC, wintypes.COLORREF)
gdi32.SetBkMode.argtypes = (wintypes.HDC, ctypes.c_int)
gdi32.CreateFontW.argtypes = (
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
)
gdi32.CreateFontW.restype = H
gdi32.CreateDIBSection.argtypes = (wintypes.HDC, ctypes.POINTER(BITMAPINFOHEADER), wintypes.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), H, wintypes.DWORD)
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.CreateBitmap.argtypes = (ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p)
gdi32.CreateBitmap.restype = wintypes.HBITMAP

if dwmapi is not None:
    dwmapi.DwmSetWindowAttribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p,
                                             wintypes.DWORD)


# -- clipboard --------------------------------------------------------------


def monitor_dpi(monitor) -> int:
    """Effective DPI of a monitor; 96 when it cannot be read."""
    if shcore is None or not monitor:
        return 96
    x, y = wintypes.UINT(), wintypes.UINT()
    if shcore.GetDpiForMonitor(monitor, 0, ctypes.byref(x), ctypes.byref(y)) != 0:
        return 96
    return x.value or 96


def tray_dpi() -> int:
    """The scale of the display the taskbar is on, which sizes tray icons."""
    tray = user32.FindWindowW("Shell_TrayWnd", None)
    return monitor_dpi(user32.MonitorFromWindow(tray, MONITOR_DEFAULTTONEAREST)) if tray else 96


def copy_to_clipboard(text: str, owner: int | None = None) -> bool:
    """Put ``text`` on the clipboard. Only ever called on a click."""
    data = (text + "\0").encode("utf-16-le")
    for _ in range(10):  # another app may hold it for a moment
        if user32.OpenClipboard(owner):
            break
        time.sleep(0.02)
    else:
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)  # ownership did not transfer
            return False
        return True
    finally:
        user32.CloseClipboard()


# -- the icon -------------------------------------------------------------


def _taskbar_is_light() -> bool:
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        )
        value, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
        return bool(value)
    except OSError:
        return False


def _mic_coverage(x: float, y: float) -> bool:
    """A microphone glyph on the unit square: capsule, cradle, stem, base."""
    # capsule
    if 0.35 <= x <= 0.65 and 0.08 <= y <= 0.62:
        if y < 0.23:
            return (x - 0.5) ** 2 + (y - 0.23) ** 2 <= 0.15**2
        if y > 0.47:
            return (x - 0.5) ** 2 + (y - 0.47) ** 2 <= 0.15**2
        return True
    # cradle: the lower half of a ring around the capsule
    d = math.hypot(x - 0.5, y - 0.47)
    if y >= 0.40 and 0.215 <= d <= 0.29:
        return True
    # stem and base
    if abs(x - 0.5) <= 0.04 and 0.75 <= y <= 0.88:
        return True
    if abs(x - 0.5) <= 0.2 and 0.86 <= y <= 0.93:
        return True
    return False


def make_icon(size: int, color: int, badge: int | None = None) -> int:
    """Draw the tray icon into a 32-bit DIB with real alpha, 4x supersampled."""
    samples = 4
    pixels = bytearray(size * size * 4)
    r, g, b = color & 0xFF, (color >> 8) & 0xFF, (color >> 16) & 0xFF
    for py in range(size):
        for px in range(size):
            hits = 0
            for sy in range(samples):
                for sx in range(samples):
                    u = (px + (sx + 0.5) / samples) / size
                    v = (py + (sy + 0.5) / samples) / size
                    if _mic_coverage(u, v):
                        hits += 1
            alpha = hits * 255 // (samples * samples)
            cr, cg, cb = r, g, b
            if badge is not None:
                bd = math.hypot((px + 0.5) / size - 0.8, (py + 0.5) / size - 0.78)
                if bd <= 0.2:
                    cr, cg, cb = badge & 0xFF, (badge >> 8) & 0xFF, (badge >> 16) & 0xFF
                    alpha = 255 if bd <= 0.17 else max(alpha, int(255 * (0.2 - bd) / 0.03))
            i = (py * size + px) * 4
            pixels[i : i + 4] = bytes((cb, cg, cr, alpha))

    header = BITMAPINFOHEADER(
        biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=size, biHeight=-size,
        biPlanes=1, biBitCount=32, biCompression=0,
    )
    bits = ctypes.c_void_p()
    color_bmp = gdi32.CreateDIBSection(None, ctypes.byref(header), DIB_RGB_COLORS,
                                       ctypes.byref(bits), None, 0)
    if not color_bmp:
        raise ctypes.WinError(ctypes.get_last_error())
    ctypes.memmove(bits, bytes(pixels), len(pixels))
    mask_bytes = ((size + 15) // 16) * 2 * size
    mask = (ctypes.c_ubyte * mask_bytes)()
    mask_bmp = gdi32.CreateBitmap(size, size, 1, 1, mask)
    info = ICONINFO(fIcon=True, xHotspot=0, yHotspot=0, hbmMask=mask_bmp, hbmColor=color_bmp)
    icon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject(color_bmp)
    gdi32.DeleteObject(mask_bmp)
    if not icon:
        raise ctypes.WinError(ctypes.get_last_error())
    return icon


# -- the popup ----------------------------------------------------------------

WIDTH = 384
MAIN_HEIGHT = 184
HEADER_H = 48
ROW_H = 52
MAX_ROWS = 6
PAD = 16


class TrayUI:
    """Owns the icon, the popup and the recording square, on one thread."""

    def __init__(self, manager, log=lambda _m: None) -> None:
        self.manager = manager
        self.log = log
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._proc = WNDPROC(self._wndproc)  # referenced for the window's lifetime
        self.hwnd_host = None
        self.hwnd_popup = None
        self._icons: dict[str, int] = {}
        self._icon_key = ""
        self._tooltip = ""
        self._taskbar_created = 0
        self._dpi = 96
        self._icon_dpi = 96
        self._fonts: dict[str, int] = {}
        self._view_mode = "main"  # or "history"
        self._history: list = []
        self._hover = ""
        self._tracking = False
        self._hidden_at = 0.0
        self._copied: tuple[str, float] = ("", 0.0)
        self._spin = 0
        self._tick_ms = 0
        self.square: RecordingDot | None = None

    # -- thread ------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="lwstt-tray", daemon=True)
        self._thread.start()
        self._ready.wait(5.0)

    def stop(self) -> None:
        if self.hwnd_host:
            user32.PostMessageW(self.hwnd_host, WM_SHUTDOWN, 0, 0)
        if self._thread:
            self._thread.join(timeout=2.0)

    def show_popup(self) -> None:
        """Open the popup from another thread (the control pipe)."""
        if self.hwnd_host:
            user32.PostMessageW(self.hwnd_host, WM_SHOW_POPUP, 0, 0)

    def _run(self) -> None:
        try:
            self._setup()
        except Exception as exc:
            self.log(f"tray: could not start: {exc}")
            self._ready.set()
            return
        self._ready.set()
        msg = wintypes.MSG()
        while True:
            result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result in (0, -1):
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _setup(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()
        if _HAS_DPI:
            # This thread only: crisp at any scaling, without changing how
            # the rest of the supervisor sees coordinates.
            user32.SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        instance = kernel32.GetModuleHandleW(None)
        for name, style in (("LwsttTrayHost", 0), ("LwsttTrayPopup", CS_DROPSHADOW)):
            wc = WNDCLASSW()
            wc.style = style
            wc.lpfnWndProc = self._proc
            wc.hInstance = instance
            wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
            wc.lpszClassName = name
            user32.RegisterClassW(ctypes.byref(wc))
        # A real (hidden) top-level window rather than a message-only one:
        # only top-level windows hear "TaskbarCreated" when Explorer restarts.
        self.hwnd_host = user32.CreateWindowExW(
            WS_EX_TOOLWINDOW, "LwsttTrayHost", "local-whisper-stt", WS_POPUP,
            0, 0, 0, 0, None, None, instance, None,
        )
        self.hwnd_popup = user32.CreateWindowExW(
            WS_EX_TOOLWINDOW | WS_EX_TOPMOST, "LwsttTrayPopup", "Recorder", WS_POPUP,
            0, 0, WIDTH, MAIN_HEIGHT, None, None, instance, None,
        )
        if not self.hwnd_host or not self.hwnd_popup:
            raise ctypes.WinError(ctypes.get_last_error())
        if dwmapi is not None:
            corner = ctypes.c_int(DWMWCP_ROUND)
            dwmapi.DwmSetWindowAttribute(self.hwnd_popup, DWMWA_WINDOW_CORNER_PREFERENCE,
                                         ctypes.byref(corner), 4)
            border = wintypes.DWORD(BORDER)
            dwmapi.DwmSetWindowAttribute(self.hwnd_popup, DWMWA_BORDER_COLOR,
                                         ctypes.byref(border), 4)
        self._dpi = user32.GetDpiForWindow(self.hwnd_popup) if _HAS_DPI else 96
        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        self._icon_dpi = tray_dpi()
        self.square = RecordingDot(color=SQUARE_COLOR, square=True)
        self._size_square()
        try:
            self.square.create()
            self.manager.indicator = self.square
        except OSError as exc:
            self.log(f"tray: recording square unavailable: {exc}")
        self._add_icon()
        self._set_tick(SLOW_TICK_MS)

    # -- displays --------------------------------------------------------------
    #
    # A laptop that docks to a monitor changes scale under a running app: one
    # screen at 125%, the panel alone at 250%. Anything sized once at startup
    # comes out half or double size after the next plug or unplug, and this
    # app runs for days. So the popup takes the scale of the display it opens
    # on, and the icon and square follow the taskbar's.

    def _size_square(self) -> None:
        scale = self._icon_dpi / 96
        self.square.size = max(6, round(SQUARE_SIZE * scale))
        self.square.offset = round(SQUARE_OFFSET * scale)

    def _set_dpi(self, dpi: int) -> None:
        if dpi and dpi != self._dpi:
            self._dpi = dpi
            for font in self._fonts.values():
                gdi32.DeleteObject(font)
            self._fonts.clear()

    def _on_display_change(self) -> None:
        dpi = tray_dpi()
        if dpi == self._icon_dpi:
            return
        self._icon_dpi = dpi
        for icon in self._icons.values():
            user32.DestroyIcon(icon)
        self._icons.clear()
        if self.square:
            self._size_square()
        self._icon_key = ""  # forces the next refresh to resend the icon
        self._refresh_icon(self.manager.status())

    def _set_tick(self, ms: int) -> None:
        if ms != self._tick_ms:
            self._tick_ms = ms
            user32.SetTimer(self.hwnd_host, TIMER_ID, ms, None)

    # -- icon ----------------------------------------------------------------

    def _icon(self, state: str) -> int:
        if state not in self._icons:
            size = 16
            if _HAS_DPI:
                size = user32.GetSystemMetricsForDpi(SM_CXSMICON, self._icon_dpi) or 16
            base = rgb(32, 32, 32) if _taskbar_is_light() else rgb(255, 255, 255)
            if state == "recording":
                self._icons[state] = make_icon(size, CRIMSON)
            elif state == "transcribing":
                self._icons[state] = make_icon(size, base, badge=BLUE)
            else:
                self._icons[state] = make_icon(size, base)
        return self._icons[state]

    def _notify_data(self) -> NOTIFYICONDATAW:
        data = NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        data.hWnd = self.hwnd_host
        data.uID = 1
        return data

    def _add_icon(self) -> None:
        status = self.manager.status()
        data = self._notify_data()
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        data.uCallbackMessage = WM_TRAY
        self._icon_key = icon_state(status)
        data.hIcon = self._icon(self._icon_key)
        self._tooltip = tooltip_for(status)
        data.szTip = self._tooltip[:127]
        if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(data)):
            # Already there (Explorer kept it across a restart of ours).
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))

    def _refresh_icon(self, status) -> None:
        key = icon_state(status)
        tip = tooltip_for(status)
        if key == self._icon_key and tip == self._tooltip:
            return
        data = self._notify_data()
        data.uFlags = NIF_ICON | NIF_TIP
        data.hIcon = self._icon(key)
        data.szTip = tip[:127]
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))
        self._icon_key, self._tooltip = key, tip

    # -- window procedure -----------------------------------------------------

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            handled = self._handle(hwnd, msg, wparam, lparam)
            if handled is not None:
                return handled
        except Exception as exc:
            # An exception escaping into Windows from a WNDPROC is lost and
            # leaves the message half-handled. Log it and carry on.
            self.log(f"tray: {msg:#x} failed: {exc}")
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _handle(self, hwnd, msg, wparam, lparam):
        if hwnd == self.hwnd_host:
            if msg == WM_TRAY:
                if lparam in (WM_LBUTTONUP, WM_RBUTTONUP):
                    self._toggle_popup()
                return 0
            if msg == WM_TIMER:
                self._on_tick()
                return 0
            if msg == WM_SHOW_POPUP:
                self._show_popup()
                return 0
            if msg == WM_SHUTDOWN:
                self._teardown()
                return 0
            if msg in (WM_DISPLAYCHANGE, WM_DPICHANGED):
                self._on_display_change()
                return 0
            if self._taskbar_created and msg == self._taskbar_created:
                self._on_display_change()
                self._add_icon()
                return 0
            return None
        if hwnd == self.hwnd_popup:
            if msg == WM_PAINT:
                self._paint(hwnd)
                return 0
            if msg == WM_DPICHANGED:
                # Sized by _place for the display it is going to; the rect
                # Windows suggests here would fight that.
                self._set_dpi(wparam & 0xFFFF)
                user32.InvalidateRect(hwnd, None, False)
                return 0
            if msg == WM_ERASEBKGND:
                return 1  # painted whole in WM_PAINT; erasing first flickers
            if msg == WM_ACTIVATE:
                if (wparam & 0xFFFF) == WA_INACTIVE:
                    self._hide_popup()
                return 0
            if msg == WM_KEYDOWN and wparam == VK_ESCAPE:
                self._hide_popup()
                return 0
            if msg == WM_MOUSEMOVE:
                self._on_mouse(*self._point(lparam))
                return 0
            if msg == WM_MOUSELEAVE:
                self._tracking = False
                self._set_hover("")
                return 0
            if msg == WM_SETCURSOR:
                if self._hover:
                    user32.SetCursor(user32.LoadCursorW(None, ctypes.c_void_p(IDC_HAND)))
                    return 1
                return None
            if msg == WM_LBUTTONUP:
                self._click(*self._point(lparam))
                return 0
        return None

    @staticmethod
    def _point(lparam) -> tuple[int, int]:
        x = lparam & 0xFFFF
        y = (lparam >> 16) & 0xFFFF
        return (x - 0x10000 if x & 0x8000 else x), (y - 0x10000 if y & 0x8000 else y)

    def _teardown(self) -> None:
        user32.KillTimer(self.hwnd_host, TIMER_ID)
        data = self._notify_data()
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(data))
        if self.square:
            self.square.destroy()
        for icon in self._icons.values():
            user32.DestroyIcon(icon)
        for font in self._fonts.values():
            gdi32.DeleteObject(font)
        user32.DestroyWindow(self.hwnd_popup)
        user32.DestroyWindow(self.hwnd_host)
        user32.PostQuitMessage(0)

    # -- popup visibility -------------------------------------------------------

    def _popup_visible(self) -> bool:
        return bool(self.hwnd_popup and user32.IsWindowVisible(self.hwnd_popup))

    def _toggle_popup(self) -> None:
        if self._popup_visible():
            self._hide_popup()
        elif time.monotonic() - self._hidden_at > 0.3:
            # A click on the icon while the popup is open first deactivates
            # (and hides) it; without this pause the same click reopens it.
            self._show_popup()

    def _size(self) -> tuple[int, int]:
        s = self._dpi / 96
        if self._view_mode == "history":
            rows = max(1, min(MAX_ROWS, len(self._history)))
            return round(WIDTH * s), round((HEADER_H + rows * ROW_H + 12) * s)
        return round(WIDTH * s), round(MAIN_HEIGHT * s)

    def _place(self) -> None:
        cursor = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(cursor))
        info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        monitor = user32.MonitorFromPoint(cursor, MONITOR_DEFAULTTONEAREST)
        user32.GetMonitorInfoW(monitor, ctypes.byref(info))
        # The scale of the display it is about to appear on, before sizing.
        self._set_dpi(monitor_dpi(monitor))
        width, height = self._size()
        work = info.rcWork
        gap = round(12 * self._dpi / 96)
        x = min(max(cursor.x - width // 2, work.left + gap), work.right - width - gap)
        # Beside the taskbar, wherever it is: above it when it is at the
        # bottom, below it when it is at the top.
        if cursor.y >= (work.top + work.bottom) // 2:
            y = work.bottom - height - gap
        else:
            y = work.top + gap
        user32.SetWindowPos(self.hwnd_popup, HWND_TOPMOST, x, y, width, height, SWP_SHOWWINDOW)

    def _show_popup(self) -> None:
        self._view_mode = "main"
        self._hover = ""
        self._place()
        user32.SetForegroundWindow(self.hwnd_popup)
        user32.InvalidateRect(self.hwnd_popup, None, False)
        self._set_tick(FAST_TICK_MS)

    def _hide_popup(self) -> None:
        if self._popup_visible():
            user32.ShowWindow(self.hwnd_popup, SW_HIDE)
            self._hidden_at = time.monotonic()
        self._set_tick(SLOW_TICK_MS)

    def _on_tick(self) -> None:
        status = self.manager.status()
        self._refresh_icon(status)
        if self._popup_visible():
            self._spin = (self._spin + 1) % 12
            user32.InvalidateRect(self.hwnd_popup, None, False)

    # -- layout -------------------------------------------------------------------

    def _rects(self) -> dict[str, tuple[int, int, int, int]]:
        """Every clickable region, in client pixels."""
        s = self._dpi / 96
        width, _ = self._size()

        def r(x0, y0, x1, y1):
            return (round(x0 * s), round(y0 * s), round(x1 * s), round(y1 * s))

        w = width / s
        rects = {
            "close": r(w - PAD - 30, 10, w - PAD, 40),
            "history": r(w - PAD - 66, 10, w - PAD - 36, 40),
        }
        if self._view_mode == "history":
            rects["back"] = rects.pop("history")
            for i, _entry in enumerate(self._history[:MAX_ROWS]):
                top = HEADER_H + i * ROW_H
                rects[f"row{i}"] = r(8, top, w - 8, top + ROW_H - 4)
        else:
            rects["button"] = r(PAD, 54, w - PAD, 98)
            rects["path"] = r(PAD, 108, w - PAD, 142)
        return rects

    def _hit(self, x: int, y: int) -> str:
        view = view_for(self.manager.status())
        for name, (x0, y0, x1, y1) in self._rects().items():
            if x0 <= x < x1 and y0 <= y < y1:
                if name == "button" and not view.button_enabled:
                    return ""
                if name == "path" and not view.path:
                    return ""
                return name
        return ""

    def _on_mouse(self, x: int, y: int) -> None:
        if not self._tracking:
            track = TRACKMOUSEEVENT(cbSize=ctypes.sizeof(TRACKMOUSEEVENT), dwFlags=TME_LEAVE,
                                    hwndTrack=self.hwnd_popup)
            user32.TrackMouseEvent(ctypes.byref(track))
            self._tracking = True
        self._set_hover(self._hit(x, y))

    def _set_hover(self, name: str) -> None:
        if name != self._hover:
            self._hover = name
            user32.InvalidateRect(self.hwnd_popup, None, False)

    # -- actions --------------------------------------------------------------------

    def _click(self, x: int, y: int) -> None:
        target = self._hit(x, y)
        if not target:
            return
        if target == "close":
            self._hide_popup()
            return
        if target == "history":
            self._history = self.manager.history(limit=MAX_ROWS)
            self._view_mode = "history"
            self._place()
        elif target == "back":
            self._view_mode = "main"
            self._place()
        elif target == "button":
            status = self.manager.status()
            if status.state == "recording":
                self.manager.stop_recording()
            elif status.state == "idle":
                self.manager.start_recording()
        elif target == "path":
            path = self.manager.status().path
            if path and copy_to_clipboard(path, self.hwnd_popup):
                self._copied = ("path", time.monotonic())
        elif target.startswith("row"):
            entry = self._history[int(target[3:])]
            if copy_to_clipboard(str(entry.path), self.hwnd_popup):
                self._copied = (target, time.monotonic())
        self._hover = self._hit(x, y)
        user32.InvalidateRect(self.hwnd_popup, None, False)

    def _flashing(self, name: str) -> bool:
        which, when = self._copied
        return which == name and time.monotonic() - when < COPIED_FLASH_S

    # -- painting ---------------------------------------------------------------------

    def _font(self, key: str) -> int:
        if key not in self._fonts:
            face, points, weight = {
                "title": ("Segoe UI Semibold", 11, 600),
                "body": ("Segoe UI", 9.5, 400),
                "small": ("Segoe UI", 8.5, 400),
                "button": ("Segoe UI Semibold", 10.5, 600),
                "glyph": ("Segoe MDL2 Assets", 10, 400),
            }[key]
            height = -round(points * self._dpi / 72)
            self._fonts[key] = gdi32.CreateFontW(height, 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 5, 0, face)
        return self._fonts[key]

    def _paint(self, hwnd) -> None:
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            client = wintypes.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(client))
            width, height = client.right, client.bottom
            # Into an off-screen bitmap, then one blit: the spinner repaints
            # ~12 times a second and would flicker drawn straight to screen.
            mem = gdi32.CreateCompatibleDC(hdc)
            bitmap = gdi32.CreateCompatibleBitmap(hdc, width, height)
            old = gdi32.SelectObject(mem, bitmap)
            try:
                gdi32.SetBkMode(mem, TRANSPARENT)
                self._fill(mem, (0, 0, width, height), BG)
                if self._view_mode == "history":
                    self._paint_history(mem)
                else:
                    self._paint_main(mem)
                gdi32.BitBlt(hdc, 0, 0, width, height, mem, 0, 0, SRCCOPY)
            finally:
                gdi32.SelectObject(mem, old)
                gdi32.DeleteObject(bitmap)
                gdi32.DeleteDC(mem)
        finally:
            user32.EndPaint(hwnd, ctypes.byref(ps))

    def _s(self, value: float) -> int:
        return round(value * self._dpi / 96)

    def _fill(self, hdc, rect, color) -> None:
        brush = gdi32.CreateSolidBrush(color)
        r = wintypes.RECT(*rect)
        user32.FillRect(hdc, ctypes.byref(r), brush)
        gdi32.DeleteObject(brush)

    def _round(self, hdc, rect, color, radius: float = 6, ellipse: bool = False) -> None:
        brush = gdi32.CreateSolidBrush(color)
        old_brush = gdi32.SelectObject(hdc, brush)
        old_pen = gdi32.SelectObject(hdc, gdi32.GetStockObject(NULL_PEN))
        x0, y0, x1, y1 = rect
        if ellipse:
            gdi32.Ellipse(hdc, x0, y0, x1 + 1, y1 + 1)
        else:
            d = self._s(radius * 2)
            gdi32.RoundRect(hdc, x0, y0, x1 + 1, y1 + 1, d, d)
        gdi32.SelectObject(hdc, old_pen)
        gdi32.SelectObject(hdc, old_brush)
        gdi32.DeleteObject(brush)

    def _text(self, hdc, text, rect, font, color, flags=DT_LEFT | DT_VCENTER | DT_SINGLELINE) -> None:
        gdi32.SelectObject(hdc, self._font(font))
        gdi32.SetTextColor(hdc, color)
        r = wintypes.RECT(*rect)
        user32.DrawTextW(hdc, text, -1, ctypes.byref(r), flags | DT_NOPREFIX)

    def _measure(self, hdc, text, font) -> int:
        gdi32.SelectObject(hdc, self._font(font))
        r = wintypes.RECT(0, 0, 0, 0)
        user32.DrawTextW(hdc, text, -1, ctypes.byref(r), DT_CALCRECT | DT_SINGLELINE | DT_NOPREFIX)
        return r.right - r.left

    def _icon_button(self, hdc, name, glyph) -> None:
        rect = self._rects()[name]
        if self._hover == name:
            self._round(hdc, rect, SURFACE_HOVER, radius=4)
        self._text(hdc, glyph, rect, "glyph", TEXT, DT_CENTER | DT_VCENTER | DT_SINGLELINE)

    def _spinner(self, hdc, cx: int, cy: int, radius: int) -> None:
        dot = max(2, self._s(2.2))
        for i in range(12):
            angle = 2 * math.pi * i / 12
            age = (self._spin - i) % 12
            level = max(0.15, 1.0 - age / 9)
            shade = round(60 + (225 - 60) * level)
            x = cx + round(radius * math.sin(angle))
            y = cy - round(radius * math.cos(angle))
            self._round(hdc, (x - dot, y - dot, x + dot, y + dot), rgb(shade, shade, shade), ellipse=True)

    def _paint_main(self, hdc) -> None:
        status = self.manager.status()
        view = view_for(status)
        rects = self._rects()
        width = rects["close"][2] + self._s(PAD)
        s = self._s

        # header
        self._text(hdc, view.title, (s(PAD), s(10), width - s(90), s(40)), "title", TONES[view.tone])
        self._icon_button(hdc, "history", "")
        self._icon_button(hdc, "close", "")

        # the button
        x0, y0, x1, y1 = rects["button"]
        hovered = self._hover == "button"
        if view.button_kind == "record":
            fill, label_color = (RED_HOVER if hovered else RED), TEXT
        elif view.button_kind == "stop":
            fill, label_color = (SURFACE_HOVER if hovered else SURFACE), TEXT
        else:
            fill, label_color = SURFACE, MUTED
        self._round(hdc, rects["button"], fill, radius=6)
        label_w = self._measure(hdc, view.button, "button")
        mark = s(12)
        gap = s(10)
        start = (x0 + x1 - (mark + gap + label_w)) // 2
        cy = (y0 + y1) // 2
        if view.button_kind == "record":
            self._round(hdc, (start, cy - mark // 2, start + mark, cy + mark // 2), TEXT, ellipse=True)
        elif view.button_kind == "stop":
            self._round(hdc, (start, cy - mark // 2, start + mark, cy + mark // 2), CRIMSON, radius=1.5)
        else:
            self._spinner(hdc, start + mark // 2, cy, s(6))
        self._text(hdc, view.button, (start + mark + gap, y0, x1, y1), "button", label_color)

        # the path
        px0, py0, px1, py1 = rects["path"]
        if view.path:
            self._round(hdc, rects["path"], SURFACE_HOVER if self._hover == "path" else SURFACE, radius=4)
            copied = self._flashing("path")
            glyph = "" if copied else ""  # check / copy
            self._text(hdc, glyph, (px1 - s(34), py0, px1 - s(8), py1), "glyph",
                       GREEN if copied else MUTED, DT_CENTER | DT_VCENTER | DT_SINGLELINE)
            shown = "Copied to clipboard" if copied else view.path
            self._text(hdc, shown, (px0 + s(10), py0, px1 - s(38), py1), "body",
                       GREEN if copied else TEXT,
                       DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_PATH_ELLIPSIS)

        # the detail line
        dy0, dy1 = s(150), s(174)
        left = s(PAD)
        if view.spinner:
            self._spinner(hdc, left + s(7), (dy0 + dy1) // 2, s(6))
            left += s(22)
        detail = view.detail
        if view.path and not self._flashing("path") and status.state != "transcribing":
            detail = f"{detail}  ·  click the path to copy it"
        self._text(hdc, detail, (left, dy0, width - s(PAD), dy1), "small", MUTED,
                   DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS)

    def _paint_history(self, hdc) -> None:
        rects = self._rects()
        width = rects["close"][2] + self._s(PAD)
        s = self._s
        self._text(hdc, "Recent recordings", (s(PAD), s(10), width - s(90), s(40)), "title", TEXT)
        self._icon_button(hdc, "back", "")
        self._icon_button(hdc, "close", "")
        if not self._history:
            self._text(hdc, "No recordings yet.", (s(PAD), s(HEADER_H), width - s(PAD),
                                                   s(HEADER_H + ROW_H)), "body", MUTED)
            return
        for i, entry in enumerate(self._history[:MAX_ROWS]):
            name = f"row{i}"
            x0, y0, x1, y1 = rects[name]
            if self._hover == name:
                self._round(hdc, rects[name], SURFACE_HOVER, radius=4)
            copied = self._flashing(name)
            when = entry.started_at.strftime("%b %d, %H:%M").replace(" 0", " ")
            state = "" if entry.state == "done" else f"  ·  {entry.state}"
            meta = "Copied to clipboard" if copied else f"{when}{state}  ·  {entry.path.name}"
            self._text(hdc, meta, (x0 + s(8), y0 + s(4), x1 - s(8), y0 + s(24)), "small",
                       GREEN if copied else MUTED,
                       DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS)
            preview = entry.preview or ("Still transcribing…" if entry.state == "in progress" else "")
            self._text(hdc, preview, (x0 + s(8), y0 + s(22), x1 - s(8), y1 - s(2)), "body", TEXT,
                       DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS)
