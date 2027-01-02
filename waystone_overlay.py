"""Waystone Overlay - PoE2 换界石悬浮查价（独立 Windows 桌面悬浮工具）。

Workflow:
  1. 单图：鼠标指着一颗换界石按 Ctrl+C → 剪贴板变化 → 查价 → 价格牌。
  2. 批量（默认键，可在「设置」改）：F5=起点(左上)，F6=第一列终点(左下)，
     F7=最后列终点(右下)，F11 开始扫描；
     自动按 上→下、左→右(列优先) 移动鼠标并发送 Ctrl+Alt+C 复制每格，
     查价后把小额价格牌标在每个格子中心偏下。

批量扫描与自动制图会发送合成鼠标/键盘输入（高风险，需分别勾选确认）。
自动制图还会右键通货、左键地图并真实消耗通货。它不读游戏内存、不截图。
默认按 F8 可手动重查单图剪贴板，F10 停止扫描/清除标记。
"""
from __future__ import annotations

import ctypes
import datetime
import base64
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import tkinter.ttk as ttk
import traceback
import webbrowser
from ctypes import wintypes
from pathlib import Path
from typing import Any

import hotkeys
import trade_auth
import waystone_api as wa
import waystone_calibration as wcal
import waystone_craft as wc
import waystone_history as wh
import waystone_input as winput
import waystone_prefilter as wp
import waystone_profit as wprofit
import waystone_ui as wui

APP_VERSION = "v0.6.1"
APP_TITLE = f"换界石悬浮查价 {APP_VERSION}"
# The user's full inventory is 5 rows by 12 columns.  These dimensions let
# the scope label distinguish the complete backpack from a partial selection.
FULL_BACKPACK_ROWS = 5
FULL_BACKPACK_COLS = 12
CACHE_TTL = 300.0
POLL_MS = 160
_LOOKUP_WAIT_SECONDS = re.compile(r"(?:约|等待)\s*(\d+)\s*秒")


def _log(message: str) -> None:
    """Tiny local diagnostic log (never includes clipboard text or account data)."""
    try:
        override = os.environ.get("WAYSTONE_OVERLAY_LOG_DIR")
        base = Path(override) if override else (
            Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
        )
        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(base / "overlay.log", "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {message}\n")
    except Exception:
        pass


def hotkey_config_path() -> Path:
    """Settings file; WAYSTONE_OVERLAY_HOTKEYS lets tests use an isolated file."""
    override = os.environ.get("WAYSTONE_OVERLAY_HOTKEYS")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
    return base / "hotkeys.json"


def session_config_path() -> Path:
    """DPAPI-encrypted POESESSID; WAYSTONE_OVERLAY_SESSION isolates tests."""
    override = os.environ.get("WAYSTONE_OVERLAY_SESSION")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
    return base / "poesessid.dat"


def prefilter_regex_path() -> Path:
    """User-added prefilter regexes; an env override isolates tests."""
    override = os.environ.get("WAYSTONE_OVERLAY_PREFILTER_REGEX")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
    return base / "prefilter_regexes.json"


def login_helper_path() -> Path:
    """Path to the WebView2 login helper bundled under ``login_host/``.

    The legacy same-folder location is still honored so copying the new exe
    over an older installation does not immediately break one-click login.
    """
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent
        packaged = root / "login_host" / "WaystoneLogin.exe"
        if packaged.exists():
            return packaged
        legacy = root / "WaystoneLogin.exe"
        if legacy.exists():
            return legacy
        return packaged
    return Path(__file__).resolve().parent / "login_host" / "bin" / "WaystoneLogin.exe"


def bundled_asset_path(filename: str) -> Path:
    """Resolve a runtime asset from ``assets/`` (legacy flat installs still work)."""
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent
        packaged = root / "assets" / filename
        if packaged.exists():
            return packaged
        legacy = root / filename
        if legacy.exists():
            return legacy
        return packaged
    return Path(__file__).resolve().parent / "assets" / filename


def calibration_guide_path() -> Path:
    """Annotated three-point calibration image bundled with the app."""
    override = os.environ.get("WAYSTONE_OVERLAY_GUIDE_IMAGE")
    if override:
        return Path(override)
    return bundled_asset_path("waystone-calibration-guide.png")


def alert_sound_path() -> Path:
    """Soft two-note chime bundled with the app; env override helps tests."""
    override = os.environ.get("WAYSTONE_OVERLAY_ALERT_SOUND")
    if override:
        return Path(override)
    return bundled_asset_path("waystone-chime.wav")


def app_icon_png_path() -> Path:
    """512px transparent master used for docs and the window icon."""
    return bundled_asset_path("waystone-app-icon.png")


def app_icon_ui_path() -> Path:
    """408px transparent art sized for integer Tk subsampling in the header."""
    return bundled_asset_path("waystone-app-icon-ui.png")


def app_icon_ico_path() -> Path:
    """Primary tier-16 icon: exe, main window, title bar and taskbar."""
    return bundled_asset_path("waystone-app-icon.ico")


def app_icon_15_png_path() -> Path:
    """Secondary tier-15 transparent master for lower-hierarchy UI moments."""
    return bundled_asset_path("waystone-app-icon-15.png")


def app_icon_15_ui_path() -> Path:
    """Secondary tier-15 art for small in-app headings."""
    return bundled_asset_path("waystone-app-icon-15-ui.png")


def app_icon_15_ico_path() -> Path:
    """Secondary tier-15 multi-resolution ICO used by app-owned dialogs."""
    return bundled_asset_path("waystone-app-icon-15.ico")


def play_soft_chime() -> bool:
    """Play the chosen light kalimba chime asynchronously instead of Tk's bell."""
    path = alert_sound_path()
    if not path.is_file():
        _log(f"alert chime missing: {path}")
        return False
    try:
        import winsound
        winsound.PlaySound(
            str(path),
            winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        return True
    except Exception as exc:
        _log(f"alert chime playback failed: {exc}")
        return False


def login_profile_path() -> Path:
    """WebView2 profile used by the embedded login window."""
    override = os.environ.get("WAYSTONE_OVERLAY_LOGIN_PROFILE")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
    return base / "webview2-login"


# Windows extended window style constants
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

# Palette (shared with the Fluent-inspired main-window widgets)
BG_MAIN = wui.BG
BG_PANEL = wui.SURFACE
BG_BLOCK = wui.SURFACE_ALT
FG = wui.TEXT
FG_DIM = wui.MUTED
GOLD = wui.GOLD
GREEN = wui.GREEN
RED = wui.RED
BLUE = wui.BLUE
TRANSPARENT_KEY = "#010203"   # chroma key for -transparentcolor (not used by any design color)
# High-contrast, text-labelled borders for the two tiers worth pulling out for
# storage.  Text labels (not colour alone) carry the "存仓" meaning.
TIER_HIGHLIGHT_COLORS = {14: "#4ADFFF", 16: "#FF9F43"}
# 7/8-mod maps get a quiet lavender corner caption, clear of both the centred
# tier caption above and the price badge below.  The number stays readable in
# the text, so colour is never the only cue.
MOD_COUNT_MARKERS = frozenset({7, 8})
MOD_COUNT_MARKER_COLOR = "#D8B4FE"


# ---------------------------------------------------------------------------
# Small Win32 helpers (stdlib ctypes only)
# ---------------------------------------------------------------------------

def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def get_cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    try:
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)
    except Exception:
        return 0, 0


def clipboard_sequence() -> int:
    try:
        fn = ctypes.windll.user32.GetClipboardSequenceNumber
        fn.restype = wintypes.DWORD
        return int(fn())
    except Exception:
        return 0


def read_clipboard_text() -> str | None:
    """Read CF_UNICODETEXT via Win32 directly (works when the game owns clipboard)."""
    dbg = bool(os.environ.get("WAYSTONE_OVERLAY_DEBUG_POLL"))
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    opened = False
    for _ in range(8):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.02)
    if not opened:
        if dbg:
            _log("readclip: OpenClipboard failed")
        return None
    try:
        if dbg:
            _log("readclip: opened")
        handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not handle:
            if dbg:
                _log("readclip: no handle")
            return None
        if dbg:
            _log(f"readclip: handle={int(handle)}")
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            if dbg:
                _log("readclip: GlobalLock failed")
            return None
        try:
            if dbg:
                _log(f"readclip: locked ptr={ptr}")
            text = ctypes.wstring_at(ptr)
            if dbg:
                _log(f"readclip: got len={len(text)}")
            return text
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        user32.CloseClipboard()


def screen_metrics() -> tuple[int, int, int, int]:
    """Virtual desktop (x, y, width, height)."""
    try:
        u = ctypes.windll.user32
        return (int(u.GetSystemMetrics(76)), int(u.GetSystemMetrics(77)),
                int(u.GetSystemMetrics(78)), int(u.GetSystemMetrics(79)))
    except Exception:
        return 0, 0, 1920, 1080


def work_area_rect() -> tuple[int, int, int, int]:
    """Usable desktop area excluding the taskbar: (left, top, right, bottom)."""
    try:
        rect = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(
                0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        pass
    return screen_metrics()


class _CraftInputAdapter:
    """Connect the pure craft runner to the app's existing Win32/剪贴板 helpers."""

    @staticmethod
    def cursor_pos() -> tuple[int, int]:
        return get_cursor_pos()

    @staticmethod
    def move_cursor(x: int, y: int) -> bool:
        return winput.move_cursor(x, y)

    @staticmethod
    def game_is_foreground() -> bool:
        return winput.is_game_foreground()

    @staticmethod
    def right_click() -> None:
        winput.right_click()

    @staticmethod
    def left_click() -> None:
        winput.left_click()

    @staticmethod
    def send_copy() -> None:
        winput.send_copy_advanced()

    @staticmethod
    def clipboard_sequence() -> int:
        return clipboard_sequence()

    @staticmethod
    def read_clipboard_text() -> str | None:
        return read_clipboard_text()


def set_clickthrough(window: tk.Toplevel) -> None:
    """Make the marker non-focusable and transparent to mouse input."""
    try:
        child_hwnd = window.winfo_id()
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND
        # Tk's winfo_id() for a Toplevel is the inner TkChild window; the real
        # top-level wrapper (TkTopLevel) is its parent. Applying WS_EX_LAYERED to
        # the TkChild turns the whole card into an unpainted black rectangle.
        hwnd = user32.GetParent(child_hwnd) or child_hwnd
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowLongW.restype = ctypes.c_long
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        # Make sure the style is applied without activating the window.
        # Importantly, use HWND_TOPMOST (-1), not HWND_TOP (0): the latter can demote
        # the marker below other topmost windows (e.g. our own results window / chat).
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        user32.SetWindowPos.restype = wintypes.BOOL
        SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x0002, 0x0001, 0x0010, 0x0020
        user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        window.attributes("-topmost", True)
    except Exception:
        pass


def compact_pct(v: float | int | None) -> str:
    if v is None:
        return "—"
    f = float(v)
    return f"{f:.1f}".rstrip("0").rstrip(".") + "%"


class ScanPreviewOverlay:
    """Click-through yellow rings at the centres the scanner would use."""

    def __init__(self, app: "WaystoneOverlayApp", cells: list[tuple[int, int]],
                 pitch: float) -> None:
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=TRANSPARENT_KEY)
        self.win.attributes("-transparentcolor", TRANSPARENT_KEY)
        radius = max(8, int(round(float(pitch) * 0.16)))
        pad = radius + 3
        left = min(x for x, _ in cells) - pad
        top = min(y for _, y in cells) - pad
        right = max(x for x, _ in cells) + pad
        bottom = max(y for _, y in cells) + pad
        w = max(1, right - left)
        h = max(1, bottom - top)
        self.canvas = tk.Canvas(self.win, width=w, height=h, bg=TRANSPARENT_KEY,
                                highlightthickness=0, bd=0, relief="flat")
        self.canvas.pack()
        line_w = max(2, int(round(1.5 * float(getattr(app, "_ui_scale", 1.0)))))
        color = "#FFD166"
        for cx, cy in cells:
            x, y = cx - left, cy - top
            self.canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                    outline=color, width=line_w)
            self.canvas.create_line(x - radius - 4, y, x + radius + 4, y,
                                    fill=color, width=line_w)
            self.canvas.create_line(x, y - radius - 4, x, y + radius + 4,
                                    fill=color, width=line_w)
        self.win.geometry(f"{w}x{h}{left:+d}{top:+d}")
        self.win.update_idletasks()
        self.win.deiconify()
        self.win.update_idletasks()
        set_clickthrough(self.win)

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass


class CompactMarker:
    """Transparent, text-only price badge for a scanned inventory cell.

    The badge is deliberately one typographic unit: a display-face number with
    a smaller currency sign, a dark outline for contrast on any item art, and
    no chrome.  It is centred on the cell and sits 22% of a pitch below it.
    """

    _OUTLINE = ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0),
                (-1, 1), (0, 1), (1, 1))

    def __init__(self, app: "WaystoneOverlayApp", cell_center: tuple[int, int],
                 stats: wa.WaystoneStats, pitch: float) -> None:
        self.app = app
        self.cell_center = cell_center
        self.pitch = pitch
        self.alive = True
        self.win = tk.Toplevel(app.root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=TRANSPARENT_KEY)
        # Chroma-key transparency: only the glyph pixels stay visible, so the
        # inventory behind the number shows through (no box / border / fill).
        self.win.attributes("-transparentcolor", TRANSPARENT_KEY)
        self.canvas = tk.Canvas(self.win, bg=TRANSPARENT_KEY, highlightthickness=0,
                                bd=0, relief="flat")
        self.canvas.pack()
        self.label = self.canvas  # compatibility alias for code inspecting the badge
        self._scale = max(1.0, float(getattr(app, "_ui_scale", 1.0)))
        self._price_font = tkfont.Font(root=self.win, family=wui.FONT_DISPLAY,
                                       size=12, weight="bold")
        # The currency unit is a full-height capital C, not a small subscript.
        self._unit_font = tkfont.Font(root=self.win, family=wui.FONT_DISPLAY,
                                      size=12, weight="bold")
        self._state_font = tkfont.Font(root=self.win, family=wui.FONT_UI,
                                       size=11, weight="bold")
        self._text = ""
        self._unit = ""
        self._fg = wui.GOLD
        self._candidate = False
        self.set_pending()
        self.win.update_idletasks()
        self.win.deiconify()
        self._place()
        self.win.update_idletasks()
        set_clickthrough(self.win)

    def _place(self) -> None:
        if not self.alive:
            return
        cx, cy = self.cell_center
        w = max(1, self.win.winfo_reqwidth())
        h = max(1, self.win.winfo_reqheight())
        vx, vy, vw, vh = screen_metrics()
        # Centre-x = cell centre; centre-y = centre偏低（格子下方约 22% 格距处）
        mx = round(cx - w / 2)
        my = round(cy + self.pitch * 0.22 - h / 2)
        mx = max(vx, min(mx, vx + vw - w - 2))
        my = max(vy, min(my, vy + vh - h - 2))
        self.win.geometry(f"+{mx}+{my}")

    def _set(self, text: str, fg: str = GOLD, *, unit: str = "") -> None:
        if not self.alive:
            return
        self._text = text
        self._unit = unit.upper()
        self._fg = fg
        self._draw()
        self.win.update_idletasks()
        self._place()

    def _draw(self) -> None:
        c = self.canvas
        c.delete("all")
        s = self._scale
        outline = max(1, int(round(1.5 * s)))   # stronger halo, still text-only
        font = self._price_font if self._unit else self._state_font
        main_w = font.measure(self._text)
        unit_w = self._unit_font.measure(self._unit) if self._unit else 0
        gap = max(2, int(round(2.0 * s))) if self._unit else 0
        pad_x = max(1, int(round(1.5 * s)))
        pad_y = max(0, int(round(0.5 * s)))
        width = max(1, 2 * (outline + pad_x) + main_w + gap + unit_w)
        height = font.metrics("linespace") + 2 * (outline + pad_y)
        c.configure(width=width, height=height)
        x = outline + pad_x
        top = outline + pad_y
        baseline = top + font.metrics("ascent")
        unit_top = baseline - self._unit_font.metrics("ascent") if self._unit else top
        # Dark 8-way text outline: keeps warm-gold digits crisp over both bright
        # and dark inventory art while leaving every background pixel transparent.
        for dx, dy in self._OUTLINE:
            c.create_text(x + dx * outline, top + dy * outline, text=self._text,
                          anchor="nw", fill=wui.BG, font=font)
            if self._unit:
                c.create_text(x + main_w + gap + dx * outline, unit_top + dy * outline,
                              text=self._unit, anchor="nw", fill=wui.BG,
                              font=self._unit_font)
        # Align both fonts by their true baseline (anchor='w' centred each font's
        # own box, making the smaller C look vertically offset).
        c.create_text(x, top, text=self._text, anchor="nw", fill=self._fg, font=font)
        if self._unit:
            c.create_text(x + main_w + gap, unit_top, text=self._unit, anchor="nw",
                          fill=self._fg, font=self._unit_font)

    def set_pending(self) -> None:
        if self._candidate:
            self._set("候选", GOLD)
        else:
            self._set("…", FG_DIM)

    def set_candidate(self) -> None:
        """Show the local prefilter mark while the price lookup is queued."""
        self._candidate = True
        self._set("候选", GOLD)

    def set_result(self, res: wa.PriceLookupResult) -> None:
        self._candidate = False
        if res.total <= 0:
            self._set("无匹配", BLUE)
        elif res.suggested_display is not None:
            display = wa.floor_price_display(res.suggested_display) or res.suggested_display
            parts = display.rsplit(" ", 1)
            if len(parts) == 2:
                self._set(parts[0], wui.price_color(parts[1]), unit=parts[1])
            else:
                self._set(display, GOLD)
        elif res.suggested_chaos is not None:
            self._set(wa.floor_price_number(res.suggested_chaos), wui.price_color("C"), unit="C")
        elif res.median_display is not None:
            display = wa.floor_price_display(res.median_display) or res.median_display
            parts = display.rsplit(" ", 1)
            if len(parts) == 2:
                self._set(parts[0], wui.price_color(parts[1]), unit=parts[1])
            else:
                self._set(display, GOLD)
        elif res.median_chaos is not None:
            self._set(wa.floor_price_number(res.median_chaos), wui.price_color("C"), unit="C")
        elif res.listings:
            self._set(res.listings[len(res.listings) // 2]["label"], GOLD)
        elif res.min_label:
            self._set(res.min_label, GOLD)
        else:
            self._set("价格未知", BLUE)

    def set_error(self, message: str) -> None:
        self._set("查价失败", RED)

    def destroy(self) -> None:
        self.alive = False
        try:
            self.win.destroy()
        except Exception:
            pass


class TierHighlightOverlay:
    """Click-through T14 / T16 label plus same-colour highlight border.

    The lettering keeps the price-badge treatment requested by the user: a
    coloured display face with a dark 8-way outline on a transparent canvas,
    no filled background or tag.  A coloured highlight border around the cell
    (with a dark halo for contrast) makes the maps easy to pick out.  One
    Toplevel holds every label/border in the current scan/craft pass.  The
    label sits in the upper half so a candidate's price badge still fits below.
    """

    _OUTLINE = CompactMarker._OUTLINE
    _Y_OFFSET = -0.28  # fraction of cell pitch above the centre

    def __init__(self, app: "WaystoneOverlayApp") -> None:
        self.app = app
        self.items: dict[tuple[int, int], int] = {}
        self.pitch = 0.0
        self.alive = True
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None
        self._font = tkfont.Font(root=app.root, family=wui.FONT_DISPLAY,
                                 size=12, weight="bold")

    def add(self, cell_center: tuple[int, int], tier: int, pitch: float) -> bool:
        if not self.alive or int(tier) not in TIER_HIGHLIGHT_COLORS:
            return False
        self.items[(int(cell_center[0]), int(cell_center[1]))] = int(tier)
        if pitch and pitch > 0:
            self.pitch = float(pitch)
        self._draw()
        return True

    def _draw(self) -> None:
        if not self.items or self.pitch <= 0 or not self.alive:
            return
        s = max(1.0, float(getattr(self.app, "_ui_scale", 1.0)))
        outline = max(1, int(round(1.5 * s)))
        margin = max(4, int(round(4 * s)))
        frame = max(2, int(round(2.2 * s)))
        halo_px = max(1, int(round(1.3 * s)))
        half = self.pitch * 0.48
        line_h = self._font.metrics("linespace")
        labels: list[tuple[int, int, int, str, str]] = []
        for (cx, cy), tier in self.items.items():
            color = TIER_HIGHLIGHT_COLORS.get(tier)
            if color is None:
                continue
            text = f"T{tier}"
            labels.append((int(round(cx)), int(round(cy)),
                           int(round(cy + self._Y_OFFSET * self.pitch)),
                           text, color))
        if not labels:
            return
        widths = [self._font.measure(text) for _cx, _cy, _ly, text, _color in labels]
        # Include both the cell border and the outlined glyphs in the
        # transparent overlay window.
        left = min(
            min(cx - half, cx - width / 2 - outline)
            for (cx, _cy, _ly, _t, _c), width in zip(labels, widths)
        ) - margin
        top = min(
            min(cy - half, ly - line_h / 2 - outline)
            for _cx, cy, ly, _t, _c in labels
        ) - margin
        right = max(
            max(cx + half, cx + width / 2 + outline)
            for (cx, _cy, _ly, _t, _c), width in zip(labels, widths)
        ) + margin
        bottom = max(
            max(cy + half, ly + line_h / 2 + outline)
            for _cx, cy, ly, _t, _c in labels
        ) + margin
        left, top, right, bottom = (int(round(v)) for v in (left, top, right, bottom))
        width, height = max(1, right - left), max(1, bottom - top)
        if self.win is None or self.canvas is None:
            win = tk.Toplevel(self.app.root)
            self.win = win
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=TRANSPARENT_KEY)
            win.attributes("-transparentcolor", TRANSPARENT_KEY)
            self.canvas = tk.Canvas(
                win, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0, relief="flat")
            self.canvas.pack()
        canvas = self.canvas
        canvas.delete("all")
        canvas.configure(width=width, height=height)
        for cx, cy, label_y, text, color in labels:
            lx, ly = cx - left, label_y - top
            # Colored high-contrast cell border, with a dark halo underneath
            # so it stays visible over both bright and dark map icons.
            cell_x, cell_y = lx, cy - top
            canvas.create_rectangle(
                cell_x - half, cell_y - half, cell_x + half, cell_y + half,
                outline="#071018", width=frame + 2 * halo_px)
            canvas.create_rectangle(
                cell_x - half, cell_y - half, cell_x + half, cell_y + half,
                outline=color, width=frame)
            # Exact same 8-way dark text outline + fill treatment as the price
            # badge; no filled tag/box is drawn behind the glyphs.
            for dx, dy in self._OUTLINE:
                canvas.create_text(lx + dx * outline, ly + dy * outline, text=text,
                                   anchor="center", fill=wui.BG, font=self._font)
            canvas.create_text(lx, ly, text=text, anchor="center", fill=color,
                               font=self._font)
        if self.win is None:
            return
        self.win.geometry(f"{width}x{height}{left:+d}{top:+d}")
        self.win.update_idletasks()
        if not self.win.winfo_ismapped():
            self.win.deiconify()
        self.app.root.update_idletasks()
        set_clickthrough(self.win)

    def destroy(self) -> None:
        self.alive = False
        self.items.clear()
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
        self.win = None
        self.canvas = None


class ModCountOverlay:
    """Small transparent corner captions for exact 7/8-modifier maps.

    The caption lives inside the cell's upper-right corner.  It does not use
    a frame, move the existing centred T14/T16 caption, or enter the
    lower-centre price-badge area, so all previous overlays remain readable.
    Only exact counts are marked: a plain Ctrl+C estimate can over-count
    hybrid modifiers and must not be presented as a definite 7/8-mod map.
    """

    _OUTLINE = TierHighlightOverlay._OUTLINE

    def __init__(self, app: "WaystoneOverlayApp") -> None:
        self.app = app
        self.items: dict[tuple[int, int], int] = {}
        self.pitch = 0.0
        self.alive = True
        self.win: tk.Toplevel | None = None
        self.canvas: tk.Canvas | None = None
        self._font = tkfont.Font(root=app.root, family=wui.FONT_UI,
                                 size=10, weight="bold")

    def add(self, cell_center: tuple[int, int], mod_count: int,
            pitch: float) -> bool:
        count = int(mod_count)
        if not self.alive or count not in MOD_COUNT_MARKERS:
            return False
        self.items[(int(cell_center[0]), int(cell_center[1]))] = count
        if pitch and pitch > 0:
            self.pitch = float(pitch)
        self._draw()
        return True

    def _draw(self) -> None:
        if not self.items or self.pitch <= 0 or not self.alive:
            return
        s = max(1.0, float(getattr(self.app, "_ui_scale", 1.0)))
        outline = max(1, int(round(1.5 * s)))
        margin = max(3, int(round(3 * s)))
        inset = max(2, int(round(3 * s)))
        half = self.pitch * 0.48
        line_h = self._font.metrics("linespace")
        labels: list[tuple[int, int, int, str]] = []
        for (cx, cy), count in self.items.items():
            text = f"{count}词"
            width = self._font.measure(text)
            # Top-right corner inside the cell: x is right of the centred
            # T14/T16 caption; y stays above the price badge at bottom-centre.
            tx = int(round(cx + half - inset - width / 2))
            ty = int(round(cy - half + inset + line_h / 2))
            labels.append((tx, ty, width, text))
        if not labels:
            return
        left = min(tx - width / 2 - outline for tx, _ty, width, _text in labels) - margin
        right = max(tx + width / 2 + outline for tx, _ty, width, _text in labels) + margin
        top = min(ty - line_h / 2 - outline for _tx, ty, _width, _text in labels) - margin
        bottom = max(ty + line_h / 2 + outline for _tx, ty, _width, _text in labels) + margin
        left, top, right, bottom = (int(round(v)) for v in (left, top, right, bottom))
        width, height = max(1, right - left), max(1, bottom - top)
        if self.win is None or self.canvas is None:
            win = tk.Toplevel(self.app.root)
            self.win = win
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=TRANSPARENT_KEY)
            win.attributes("-transparentcolor", TRANSPARENT_KEY)
            self.canvas = tk.Canvas(
                win, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0, relief="flat")
            self.canvas.pack()
        canvas = self.canvas
        canvas.delete("all")
        canvas.configure(width=width, height=height)
        for tx, ty, _text_width, text in labels:
            lx, ly = tx - left, ty - top
            for dx, dy in self._OUTLINE:
                canvas.create_text(lx + dx * outline, ly + dy * outline, text=text,
                                   anchor="center", fill=wui.BG, font=self._font)
            canvas.create_text(lx, ly, text=text, anchor="center",
                               fill=MOD_COUNT_MARKER_COLOR, font=self._font)
        if self.win is None:
            return
        self.win.geometry(f"{width}x{height}{left:+d}{top:+d}")
        self.win.update_idletasks()
        if not self.win.winfo_ismapped():
            self.win.deiconify()
        self.app.root.update_idletasks()
        set_clickthrough(self.win)

    def destroy(self) -> None:
        self.alive = False
        self.items.clear()
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
        self.win = None
        self.canvas = None


# ---------------------------------------------------------------------------
# Background lookups
# ---------------------------------------------------------------------------

class LookupWorker:
    def __init__(self, poesessid: str | None = None,
                 rates: wa.CurrencyRates | None = None) -> None:
        self.jobs: queue.Queue = queue.Queue()
        self.results: queue.Queue = queue.Queue()
        self.poesessid = poesessid
        self.rates = rates or wa.CurrencyRates(wa.LEAGUE)
        self.thread = threading.Thread(target=self._run, name="WaystoneLookupWorker", daemon=True)
        self.thread.start()

    def submit(self, rid: int, stats: wa.WaystoneStats, mod_filter: str = "auto") -> None:
        self.jobs.put((rid, stats, mod_filter))

    def _run(self) -> None:
        rates = self.rates
        http = wa.Trade2Http(league=wa.LEAGUE, cookie_provider=lambda: self.poesessid)
        while True:
            rid, stats, mod_filter = self.jobs.get()
            limit_retries = 0
            while True:
                try:
                    res = wa.lookup_waystone(
                        stats, league=wa.LEAGUE, rates=rates, http=http,
                        progress=lambda message: self.results.put(("progress", rid, message)),
                        mod_filter=mod_filter)
                    self.results.put(("ok", rid, res))
                    break
                except wa.TradeRateLimitError as exc:
                    # A short 429 stops the whole queue. Tell the UI (without
                    # clearing this marker), wait for the server's cooldown,
                    # then retry this same lookup once.  Longer Retry-After
                    # values raise TradeQuotaWaitError in _request instead:
                    # they become unpriced errors immediately and never park
                    # the single worker for an hour.
                    limit_retries += 1
                    if limit_retries <= 1:
                        self.results.put(("limit", rid, str(exc)))
                        continue
                    self.results.put(("err", rid, str(exc)))
                    break
                except Exception as exc:
                    self.results.put(("err", rid, str(exc)))
                    break


# ---------------------------------------------------------------------------
# Control window + app
# ---------------------------------------------------------------------------

def make_label(parent: tk.Widget, text: str = "", **kw: Any) -> tk.Label:
    kw.setdefault("bg", BG_MAIN)
    kw.setdefault("fg", FG)
    return tk.Label(parent, text=text, **kw)


class WaystoneOverlayApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.cache: dict[tuple, tuple[float, wa.PriceLookupResult]] = {}
        self.active_lookups: dict[int, Any] = {}
        # Persistent description of a rate-limit / quota wait affecting the
        # background lookup queue (rid, until monotonic, kind, source text).
        self._lookup_wait: dict[str, Any] | None = None
        self._lookup_wait_last_text = ""
        self.next_rid = 0
        self.last_result: wa.PriceLookupResult | None = None
        self.last_clip_seq = clipboard_sequence()
        self.last_stats: wa.WaystoneStats | None = None

        # Batch scan state
        self.scan_markers: list[CompactMarker] = []
        self.tier_highlight: TierHighlightOverlay | None = None
        self.mod_count_overlay: ModCountOverlay | None = None
        self.scan_point_start: tuple[int, int] | None = None
        self.scan_point_first_end: tuple[int, int] | None = None
        self.scan_point_last_end: tuple[int, int] | None = None
        self.scan_active = False
        self.scan_preview: ScanPreviewOverlay | None = None
        self.scan_thread: threading.Thread | None = None
        self.scan_stop = threading.Event()
        self.scan_events: queue.Queue = queue.Queue()
        self.scan_run_id = 0
        self._ui_serial = 0
        # Measured at 3840x2160: ~105.5 px.  This is only a starting guess
        # (windowed play / a custom in-game UI scale needs F9 calibration).
        vh = screen_metrics()[3] or 2160
        self.scan_default_pitch = winput.estimated_grid_pitch(vh)
        self.scan_pitch_var = tk.StringVar(value=str(self.scan_default_pitch))
        self._pitch_measure_first: tuple[int, int] | None = None
        self._pitch_measure_armed = False
        self.scan_start_var = tk.StringVar(value="—")
        self.scan_end_var = tk.StringVar(value="—")
        self.scan_last_end_var = tk.StringVar(value="—")
        self.scan_shape_var = tk.StringVar(value="等待三点标定")
        self.scan_selection_var = tk.StringVar(value="未标定")
        self.full_backpack: dict[str, Any] | None = None
        self.scan_status_var = tk.StringVar(value="批量扫描未开始。")
        self.scan_progress_var = tk.StringVar(value="")
        # One shared high-risk acknowledgement for both synthetic-input
        # workflows.  Old attribute names stay aliases to the same BooleanVar.
        self.risk_confirm_var = tk.BooleanVar(value=False)
        self.scan_confirm_var = self.risk_confirm_var
        # Auto-crafting: same map grid, plus three fixed currency-slot positions.
        self.craft_active = False
        self.craft_runner: wc.CraftRunner | None = None
        self._craft_pitch: float | None = None
        self._expanded_section: str | None = None
        self._profit_details_visible = False
        self._main_scrollable = False
        self._scroll_hint_var = tk.StringVar(value="")
        self.craft_orbs: dict[str, tuple[int, int] | None] = {
            orb: None for orb in wc.ORB_KEYS}
        self.craft_position_vars: dict[str, tk.StringVar] = {
            orb: tk.StringVar(value="未记录") for orb in wc.ORB_KEYS}
        self.craft_status_var = tk.StringVar(
            value="自动制图尚未开始：先记录三种通货位置。")
        self.craft_progress_var = tk.StringVar(value="")
        self._craft_outcome_badge: tuple[str, str] | None = None
        self.craft_confirm_var = self.risk_confirm_var
        self.craft_region_var = tk.StringVar(
            value=f"当前选取范围：{self.scan_selection_var.get()}")
        self.scan_selection_var.trace_add(
            "write", lambda *_args: self.craft_region_var.set(
                f"当前选取范围：{self.scan_selection_var.get()}"))
        self._pinned = False
        self.hotkey_config_path = hotkey_config_path()
        self.calibration_path = wcal.calibration_path()
        self.hotkey_bindings = hotkeys.load_bindings(self.hotkey_config_path)
        self.session_path = session_config_path()
        self.poesessid = trade_auth.load_poesessid(self.session_path)
        self._hotkey_window: tk.Toplevel | None = None
        self._prefilter_regex_window: tk.Toplevel | None = None
        self._guide_window: tk.Toplevel | None = None
        self._guide_photo: tk.PhotoImage | None = None
        self._help_window: tk.Toplevel | None = None
        self._help_canvas: tk.Canvas | None = None
        self._profit_rules_window: tk.Toplevel | None = None
        self.prefilter_regex_path = prefilter_regex_path()
        self.custom_prefilter_patterns: list[str] = wp.load_custom_patterns(
            self.prefilter_regex_path)
        self._web_login_proc: subprocess.Popen | None = None
        self._web_login_result: Path | None = None
        self.prefilter_counts: set[int] = set(wp.DEFAULT_COUNTS)
        self.scan_candidate_count = 0
        self.scan_filtered_count = 0
        self.history = wh.HistoryStore(wh.history_path())
        self.profit = wprofit.ProfitLedger()
        self._profit_rates_available = False
        self._profit_run: dict[str, Any] | None = None
        if self.profit.path.exists():
            if self.profit.load():
                # Older profit.json rows did not retain tier.  Recover it from
                # the matching history records so the fallback tier rules
                # apply without discarding any already-recorded runs.
                fixed = wprofit.fill_missing_tiers(
                    self.profit.runs, wh.load_records(self.history.path))
                if fixed:
                    self.profit.save()
        else:
            # One-time seed for players who already finished packs before the
            # statistics feature existed.  Tests isolate both files by env.
            log_override = os.environ.get("WAYSTONE_OVERLAY_LOG_DIR")
            log_dir = (Path(log_override) if log_override else
                       Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay")
            try:
                log_text = (log_dir / "overlay.log").read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                log_text = ""
            seeded = wprofit.bootstrap_from_logs(
                wh.load_records(self.history.path), log_text)
            if seeded:
                self.profit.runs = seeded
                self.profit.save()
        self.active_jobs: dict[int, dict[str, Any]] = {}
        try:
            # A previous crash might have left the short-lived transfer file.
            self.session_path.with_name("login_result.txt").unlink(missing_ok=True)
        except OSError:
            pass

        self.currency_rates = wa.CurrencyRates(wa.LEAGUE)
        self.worker = LookupWorker(self.poesessid, rates=self.currency_rates)
        self._build_ui()
        self._refresh_profit_view()
        if self.profit.runs and not self.currency_rates.primary_per_unit:
            threading.Thread(target=self.currency_rates.ensure, kwargs={"max_age": 600.0},
                             name="WaystoneRatePrefetch", daemon=True).start()
        self._restore_calibration()
        self._start_hotkeys()
        self.root.report_callback_exception = self._tk_callback_exception

        _log(f"app started; hwnd={self.root.winfo_id()} title={self.root.title()!r}")

        self.root.after(120, self._drain_results)
        self.root.after(120, self._poll_hotkeys)
        self.root.after(100, self._poll_scan_events)
        self.root.after(100, self._poll_craft_events)
        self.root.after(POLL_MS, self._poll_clipboard)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _tk_callback_exception(self, exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _log("TK CALLBACK EXCEPTION: " + text.replace("\n", " | ")[:2000])
        try:
            self.status_var.set(f"界面回调错误：{exc_value}")
        except Exception:
            pass

    # ---- UI ----------------------------------------------------------------
    def _apply_window_icon(self) -> None:
        """Use the primary tier-16 cutout ICO for the main window/taskbar."""
        self._window_icon_photo: tk.PhotoImage | None = None
        self._window_icon_path: str | None = None
        ico = app_icon_ico_path()
        try:
            if ico.is_file():
                self.root.iconbitmap(default=str(ico))
                self._window_icon_path = str(ico)
                return
        except tk.TclError as exc:
            _log(f"window icon bitmap failed: {exc}")
        png = app_icon_png_path()
        if not png.is_file():
            _log(f"app icon missing: {ico}")
            return
        try:
            self._window_icon_photo = tk.PhotoImage(master=self.root, file=str(png))
            self.root.iconphoto(True, self._window_icon_photo)
        except tk.TclError as exc:
            _log(f"window icon photo failed: {exc}")

    def _apply_dialog_icon(self, win: tk.Toplevel) -> None:
        """Give secondary utility dialogs the tier-15 mark, distinct from main."""
        ico = app_icon_15_ico_path()
        try:
            if ico.is_file():
                win.iconbitmap(str(ico))
                setattr(win, "_waystone_icon_path", str(ico))
        except tk.TclError as exc:
            _log(f"dialog icon bitmap failed: {exc}")

    def _build_ui(self) -> None:
        """Build the calm, Fluent-inspired control surface.

        Every section (lookup, parsed attributes and the batch-scan workflow)
        is visible from the start; all command buttons share the primary style.
        """
        r = self.root
        wui.resolve_fonts(r)
        s = max(1.0, float(r.winfo_fpixels("1i")) / 96.0)
        self._ui_scale = s
        # A little wider than the first layout: secondary copy stays readable
        # without wrapping into the extra rows that made the window feel dense.
        self._window_width_logical = 520
        outer = 20
        content_w = self._window_width_logical - 2 * outer
        self._content_width_logical = content_w
        self._min_window_width_px = int(round(self._window_width_logical * s))

        def px(value: float) -> int:
            return int(round(value * s))

        r.title(APP_TITLE)
        self._apply_window_icon()
        r.configure(bg=wui.BG)
        r.resizable(False, False)
        r.geometry("+40+40")
        r.option_add("*Font", (wui.FONT_UI, 10))
        # The content column scrolls inside a work-area-capped viewport.  The
        # shared risk acknowledgement and status footer stay pinned below it.
        self.main_scroll_canvas = tk.Canvas(
            r, bg=wui.BG, highlightthickness=0, bd=0,
            yscrollincrement=max(12, int(round(18 * s))))
        self.main_scroll_canvas.pack(fill="both", expand=True)
        self.main_content = tk.Frame(self.main_scroll_canvas, bg=wui.BG)
        self._main_content_window = self.main_scroll_canvas.create_window(
            0, 0, window=self.main_content, anchor="nw",
            width=self._min_window_width_px)
        r.bind("<MouseWheel>", self._on_main_mousewheel, add="+")
        r.bind("<Prior>", lambda _e: self._scroll_main_page(-1), add="+")
        r.bind("<Next>", lambda _e: self._scroll_main_page(1), add="+")
        body = self.main_content

        # ---- Header: waystone mark, title, live-listener switch -------------
        header = tk.Frame(body, bg=wui.BG)
        header.pack(fill="x", padx=px(outer), pady=(px(8), 0))
        self.header_icon = wui.AppIcon(
            header, path=app_icon_ui_path(), scale=s, size=34)
        self.header_icon.pack(side="left")
        title_block = tk.Frame(header, bg=wui.BG)
        title_block.pack(side="left", padx=(px(12), 0))
        title_row = tk.Frame(title_block, bg=wui.BG)
        title_row.pack(anchor="w")
        tk.Label(title_row, text="换界石悬浮查价", bg=wui.BG, fg=wui.TEXT,
                 font=(wui.FONT_UI, 15, "bold")).pack(side="left")
        wui.PillLabel(title_row, APP_VERSION, scale=s, kind="neutral", height=21,
                      pad_x=8, font_size=8, bold=True).pack(
                          side="left", padx=(px(8), 0), pady=(px(2), 0))
        self.header_subtitle = tk.Label(
            title_block, text="自动识别换界石词条 · 价格为挂单参考", bg=wui.BG,
            fg=wui.MUTED, font=(wui.FONT_UI, 9))
        self._subtitle_pady = (px(1), 0)
        self.header_subtitle.pack(anchor="w", pady=self._subtitle_pady)
        self.auto_var = tk.BooleanVar(value=True)
        self.auto_switch = wui.ToggleSwitch(header, self.auto_var, self._toggle_auto,
                                             label="自动监听", scale=s, font_size=10)
        self.auto_switch.pack(side="right", anchor="e")

        # ---- Account callout: always visible, one-click login is the anchor --
        self.login_banner = wui.RoundedPanel(
            body, width=content_w, scale=s, radius=12, fill=wui.LOGIN_BG,
            border=wui.LOGIN_BORDER, pad_x=12, pad_y=4)
        self.login_banner.pack(fill="x", padx=px(outer), pady=(px(4), 0))
        lb = self.login_banner.body
        self.login_btn = wui.RoundedButton(
            lb, "一键登录", self._start_web_login, scale=s, kind="primary")
        self.login_btn.pack(side="right")
        self.login_banner_state = wui.PillLabel(
            lb, "未登录", scale=s, kind="warning", height=24, pad_x=8,
            font_size=8, bold=True)
        self.login_banner_state.pack(side="left")
        self.login_banner_desc_var = tk.StringVar(
            value="程序内登录，可提高 Trade2 查询上限。")
        self.login_banner_desc = tk.Label(
            lb, textvariable=self.login_banner_desc_var, bg=wui.LOGIN_BG,
            fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 8), anchor="w", justify="left")
        self.login_banner_desc.pack(side="left", padx=(px(8), px(6)))
        self.login_banner.refresh_height()
        self._sync_login_banner()

        # ---- Result hero: the one dominant visual anchor ---------------------
        hero = wui.RoundedPanel(body, width=content_w, scale=s, radius=16, fill=wui.HERO,
                                border=wui.HERO_BORDER, pad_x=18, pad_y=9)
        hero.pack(fill="x", padx=px(outer), pady=(px(8), 0))
        hb = hero.body
        hero_top = tk.Frame(hb, bg=wui.HERO)
        hero_top.pack(fill="x")
        self.result_state_lbl = tk.Label(hero_top, text="准备就绪", bg=wui.HERO, fg=wui.MUTED,
                                         font=(wui.FONT_UI, 9), anchor="w")
        self.result_state_lbl.pack(side="left", anchor="w")
        # High-frequency workflow: the one dominant action lives in the hero,
        # not among the utility commands/settings.
        self.craft_btn = wui.RoundedButton(
            hero_top, "自动制图并标价", self._open_craft_section, scale=s,
            kind="primary", hint=self.hotkey_bindings["craft"])
        self.craft_btn.pack(side="right", anchor="e")
        self.result_var = tk.StringVar(value="等待查价")
        self.result_detail_var = tk.StringVar(value="指向换界石，在游戏里按 Ctrl+C")
        # Fixed height keeps the hero stable while state typography changes.
        value_wrap = tk.Frame(hb, bg=wui.HERO, height=px(42))
        value_wrap.pack(fill="x", pady=(px(1), 0))
        value_wrap.pack_propagate(False)
        self.result_label = tk.Label(value_wrap, textvariable=self.result_var, bg=wui.HERO,
                                     fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 24, "bold"),
                                     anchor="w", justify="left")
        self.result_label.place(x=0, rely=0.5, anchor="w")
        self.result_detail_label = tk.Label(hb, textvariable=self.result_detail_var,
                                            bg=wui.HERO, fg=wui.MUTED, anchor="w",
                                            justify="left", font=(wui.FONT_UI, 10),
                                            wraplength=int(round((content_w - 36) * s)))
        self.result_detail_label.pack(anchor="w", pady=(px(2), 0))
        hero.refresh_height()

        # ---- Command row: one filled primary, quiet alternatives ------------
        actions = tk.Frame(body, bg=wui.BG)
        actions.pack(fill="x", padx=px(outer), pady=(px(6), 0))
        self.lookup_btn = wui.RoundedButton(actions, "重查", self.manual_lookup, scale=s,
                                             kind="primary", hint=self.hotkey_bindings["query"])
        self.lookup_btn.pack(side="left")
        self.clear_btn = wui.RoundedButton(actions, "清除", self.clear_markers, scale=s,
                                            kind="primary", hint=self.hotkey_bindings["clear"])
        self.clear_btn.pack(side="left", padx=(px(4), 0))
        self.topmost_btn = wui.RoundedButton(actions, "窗口置顶", self._toggle_topmost,
                                              scale=s, kind="primary")
        self.topmost_btn.pack(side="left", padx=(px(4), 0))
        self.hotkey_btn = wui.RoundedButton(actions, "设置", self._open_hotkey_settings,
                                             scale=s, kind="primary")
        self.hotkey_btn.pack(side="left", padx=(px(4), 0))
        self.trade_btn = wui.RoundedButton(actions, "打开 Trade2", self.open_trade_url,
                                            scale=s, kind="primary")
        self.trade_btn.pack(side="right")

        # ---- First-use help bar: always available, never steals the CTA ---
        self.help_bar = wui.RoundedPanel(
            body, width=content_w, scale=s, radius=12, fill=wui.SURFACE_ALT,
            border="#2C4057", pad_x=12, pad_y=5)
        self.help_bar.pack(fill="x", padx=px(outer), pady=(px(5), 0))
        help_body = self.help_bar.body
        self.help_badge = wui.PillLabel(
            help_body, "新手帮助", scale=s, kind="gold", height=22, pad_x=7,
            font_size=8, bold=True)
        self.help_badge.pack(side="left")
        self.help_lead_label = tk.Label(
            help_body, text="第一次使用？先看「自动制图并标价」",
            bg=wui.SURFACE_ALT, fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 9),
            anchor="w", justify="left", cursor="hand2")
        self.help_lead_label.pack(side="left", fill="x", expand=True,
                                  padx=(px(8), px(4)))
        self.help_btn = wui.RoundedButton(
            help_body, "查看使用说明", self._open_help_dialog, scale=s,
            kind="primary", size="compact")
        self.help_btn.pack(side="right")
        for clickable in (self.help_bar, help_body, self.help_badge, self.help_lead_label):
            try:
                clickable.configure(cursor="hand2")
            except tk.TclError:
                pass
            clickable.bind("<Button-1>", lambda _e: self._open_help_dialog(), add="+")
        self.help_bar.refresh_height()

        # ---- Auto-craft & price: inline, collapsible section -----------------
        # This is part of the main window, not a Toplevel dialog.  The hero CTA
        # expands it; only one section is open at a time to keep the window
        # compact at every supported display scale.
        craft_inner = content_w - 32
        self.craft_panel = wui.RoundedPanel(
            body, width=content_w, scale=s, radius=14, fill=wui.SURFACE,
            border=wui.BORDER, pad_x=16, pad_y=8)
        self.craft_panel.pack(fill="x", padx=px(outer), pady=(px(4), 0))
        cbody = self.craft_panel.body
        craft_head = tk.Frame(cbody, bg=wui.SURFACE)
        craft_head.pack(fill="x")
        tk.Label(craft_head, text="自动制图并标价", bg=wui.SURFACE, fg=wui.TEXT_SOFT,
                 font=(wui.FONT_UI, 11, "bold")).pack(side="left")
        self.craft_toggle_btn = wui.RoundedButton(
            craft_head, "展开", lambda: self._toggle_section("craft"), scale=s,
            kind="secondary", size="compact")
        self.craft_toggle_btn.pack(side="right")
        self.craft_section_badge = wui.PillLabel(
            craft_head, "待设置", scale=s, kind="neutral", height=22,
            pad_x=8, font_size=8, bold=True)
        self.craft_section_badge.pack(side="right", padx=(0, px(6)))
        self.craft_content = tk.Frame(cbody, bg=wui.SURFACE)
        self.craft_content.pack(fill="x")
        cc = self.craft_content
        tk.Label(
            cc, text="逐张自动制图并标价；每张完成立即预筛查价。制图会真实消耗通货。",
            bg=wui.SURFACE, fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w",
            justify="left", wraplength=px(craft_inner - 2)).pack(
                anchor="w", pady=(px(6), 0))

        # Density: keep only the three-line recipe glance in the main flow.
        # The full safety checks / pricing explanation stays in the help dialog.
        rules_panel = wui.RoundedPanel(
            cc, width=craft_inner, scale=s, radius=10, fill=wui.SURFACE_ALT,
            border="#283A50", pad_x=12, pad_y=4)
        rules_panel.pack(fill="x", pady=(px(6), 0))
        rb = rules_panel.body
        rules_top = tk.Frame(rb, bg=wui.SURFACE_ALT)
        rules_top.pack(fill="x")
        tk.Label(rules_top, text="规则速览", bg=wui.SURFACE_ALT, fg=wui.TEXT_SOFT,
                 font=(wui.FONT_UI, 9, "bold")).pack(side="left")
        self.craft_rules_help_btn = wui.RoundedButton(
            rules_top, "校验与标价", self._open_help_dialog, scale=s,
            kind="secondary", size="compact")
        self.craft_rules_help_btn.pack(side="right")
        for text in (
            "普通 / 魔法：点金石 → 崇高石 ×2 → 瓦尔宝珠",
            "稀有：崇高石补到 6 词 → 瓦尔宝珠（满 6 词直接瓦尔）；已腐化跳过",
        ):
            tk.Label(rb, text=text, bg=wui.SURFACE_ALT, fg=wui.TEXT_SOFT,
                     font=(wui.FONT_UI, 9), anchor="w", justify="left",
                     wraplength=px(craft_inner - 26)).pack(
                         anchor="w", pady=(px(1), 0))
        rules_panel.refresh_height()

        slot_head = tk.Frame(cc, bg=wui.SURFACE)
        slot_head.pack(fill="x", pady=(px(7), px(4)))
        tk.Label(slot_head, text="通货格子", bg=wui.SURFACE, fg=wui.TEXT_SOFT,
                 font=(wui.FONT_UI, 10, "bold")).pack(side="left")
        tk.Label(slot_head, text="指向通货按对应热键记录", bg=wui.SURFACE,
                 fg=wui.MUTED, font=(wui.FONT_UI, 9)).pack(side="right")
        slot_row = tk.Frame(cc, bg=wui.SURFACE)
        slot_row.pack(fill="x")
        slot_gap = 6
        slot_w = (craft_inner - 2 * slot_gap) / 3.0
        self.craft_slot_pills: dict[str, wui.PillLabel] = {}
        for index, orb in enumerate(wc.ORB_KEYS):
            card = wui.RoundedPanel(
                slot_row, width=slot_w, scale=s, radius=10, fill=wui.SURFACE_ALT,
                border="#283A50", pad_x=10, pad_y=6)
            if index:
                card.pack(side="left", padx=(px(slot_gap), 0))
            else:
                card.pack(side="left")
            cb = card.body
            tk.Label(cb, text=wc.ORB_LABELS[orb], bg=wui.SURFACE_ALT, fg=wui.TEXT_SOFT,
                     font=(wui.FONT_UI, 9, "bold")).pack(anchor="w")
            value_row = tk.Frame(cb, bg=wui.SURFACE_ALT)
            value_row.pack(fill="x", pady=(px(2), 0))
            pill = wui.PillLabel(
                value_row, self.hotkey_bindings["orb_" + orb], scale=s, kind="key",
                height=20, pad_x=6, font_size=8, bold=True)
            pill.pack(side="right")
            self.craft_slot_pills[orb] = pill
            tk.Label(value_row, textvariable=self.craft_position_vars[orb],
                     bg=wui.SURFACE_ALT, fg=wui.FAINT, anchor="w",
                     font=(wui.FONT_MONO, 9, "bold")).pack(
                         side="left", fill="x", expand=True)
            card.refresh_height()

        craft_scope_row = tk.Frame(cc, bg=wui.SURFACE)
        craft_scope_row.pack(fill="x", pady=(px(6), 0))
        self.craft_full_backpack_btn = wui.RoundedButton(
            craft_scope_row, "选择完整背包",
            lambda: self._select_full_backpack(from_craft=True), scale=s,
            kind="primary", size="compact")
        self.craft_full_backpack_btn.pack(side="right")
        tk.Label(craft_scope_row, textvariable=self.craft_region_var, bg=wui.SURFACE,
                 fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w",
                 justify="left", wraplength=px(craft_inner - 120)).pack(
                     side="left", fill="x", expand=True, padx=(0, px(6)),
                     pady=(px(4), 0))

        craft_actions = tk.Frame(cc, bg=wui.SURFACE)
        craft_actions.pack(fill="x", pady=(px(6), 0))
        self.craft_start_btn = wui.RoundedButton(
            craft_actions, "开始制图并标价", self._start_craft_from_button,
            scale=s, kind="primary", hint=self.hotkey_bindings["craft"])
        self.craft_start_btn.pack(side="left")
        self.craft_stop_btn = wui.RoundedButton(
            craft_actions, "停止", self.stop_craft, scale=s, kind="primary")
        self.craft_stop_btn.pack(side="left", padx=(px(6), 0))
        self.craft_progress_badge = wui.PillLabel(
            craft_actions, "", scale=s, kind="accent", height=22, pad_x=8,
            font_size=8, bold=True)
        self.craft_progress_badge.pack(side="right")
        self.craft_progress_var.trace_add("write", self._sync_craft_progress)
        self.craft_status_label = tk.Label(
            cc, textvariable=self.craft_status_var, bg=wui.SURFACE,
            fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 9), anchor="w",
            justify="left", wraplength=px(craft_inner - 2))
        self.craft_status_label.pack(fill="x", pady=(px(5), 0))
        self.craft_panel.refresh_height()

        # ---- Profit statistics: current pack + historical 60-map average ---
        self.profit_panel = wui.RoundedPanel(
            body, width=content_w, scale=s, radius=14, fill=wui.SURFACE,
            border=wui.BORDER, pad_x=16, pad_y=8)
        self.profit_panel.pack(fill="x", padx=px(outer), pady=(px(4), 0))
        profit_body = self.profit_panel.body
        profit_head = tk.Frame(profit_body, bg=wui.SURFACE)
        profit_head.pack(fill="x")
        tk.Label(profit_head, text="收益统计", bg=wui.SURFACE, fg=wui.TEXT_SOFT,
                 font=(wui.FONT_UI, 11, "bold")).pack(side="left")
        self.profit_toggle_btn = wui.RoundedButton(
            profit_head, "展开", lambda: self._toggle_section("profit"), scale=s,
            kind="secondary", size="compact")
        self.profit_toggle_btn.pack(side="right")
        self.profit_details_btn = wui.RoundedButton(
            profit_head, "显示明细",
            lambda: self._set_profit_details_visible(not self._profit_details_visible),
            scale=s, kind="secondary", size="compact")
        self._profit_details_padx = px(4)
        self.profit_details_btn.pack(side="right", padx=(0, self._profit_details_padx))
        self.profit_badge = wui.PillLabel(
            profit_head, "暂无", scale=s, kind="neutral", height=22, pad_x=8,
            font_size=8, bold=True)
        self.profit_badge.pack(side="right", padx=(0, px(6)))
        self.profit_content = tk.Frame(profit_body, bg=wui.SURFACE)
        self.profit_content.pack(fill="x")
        profit_inner = content_w - 32
        self.profit_current_caption_var = tk.StringVar(value="当前包 · 预估净收益")
        self.profit_current_var = tk.StringVar(value="—")
        self.profit_current_meta_var = tk.StringVar(
            value="完成一轮自动制图后显示本包收益。")
        self.profit_current_breakdown_var = tk.StringVar(value="")
        self.profit_current_cost_var = tk.StringVar(value="")
        self.profit_current_rule_var = tk.StringVar(value="")
        current_card = wui.RoundedPanel(
            self.profit_content, width=profit_inner, scale=s, radius=10,
            fill=wui.SURFACE_ALT, border="#283A50", pad_x=12, pad_y=7)
        current_card.pack(fill="x", pady=(px(7), 0))
        self.profit_current_card = current_card
        cb = current_card.body
        tk.Label(cb, textvariable=self.profit_current_caption_var, bg=wui.SURFACE_ALT,
                 fg=wui.GOLD, font=(wui.FONT_UI, 9, "bold"), anchor="w").pack(anchor="w")
        self.profit_current_value = tk.Label(
            cb, textvariable=self.profit_current_var, bg=wui.SURFACE_ALT,
            fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 21, "bold"), anchor="w")
        self.profit_current_value.pack(anchor="w", pady=(px(1), px(1)))
        tk.Label(cb, textvariable=self.profit_current_meta_var, bg=wui.SURFACE_ALT,
                 fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w", justify="left",
                 wraplength=px(profit_inner - 24)).pack(anchor="w", pady=(px(1), 0))
        self.profit_current_details = tk.Frame(cb, bg=wui.SURFACE_ALT)
        for var in (self.profit_current_breakdown_var, self.profit_current_cost_var,
                    self.profit_current_rule_var):
            tk.Label(self.profit_current_details, textvariable=var, bg=wui.SURFACE_ALT,
                     fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w", justify="left",
                     wraplength=px(profit_inner - 24)).pack(
                         anchor="w", pady=(px(1), 0))
        current_card.refresh_height()

        self.profit_history_caption_var = tk.StringVar(
            value="历史平均 · 每 60 张图")
        self.profit_history_var = tk.StringVar(value="—")
        self.profit_history_meta_var = tk.StringVar(value="暂无已完成的自动制图记录。")
        self.profit_history_breakdown_var = tk.StringVar(value="")
        self.profit_history_rule_var = tk.StringVar(value="")
        history_card = wui.RoundedPanel(
            self.profit_content, width=profit_inner, scale=s, radius=10,
            fill=wui.SURFACE_ALT, border="#283A50", pad_x=12, pad_y=7)
        history_card.pack(fill="x", pady=(px(5), 0))
        self.profit_history_card = history_card
        hb = history_card.body
        tk.Label(hb, textvariable=self.profit_history_caption_var, bg=wui.SURFACE_ALT,
                 fg=wui.BLUE, font=(wui.FONT_UI, 9, "bold"), anchor="w").pack(anchor="w")
        self.profit_history_value = tk.Label(
            hb, textvariable=self.profit_history_var, bg=wui.SURFACE_ALT,
            fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 21, "bold"), anchor="w")
        self.profit_history_value.pack(anchor="w", pady=(px(1), px(1)))
        tk.Label(hb, textvariable=self.profit_history_meta_var, bg=wui.SURFACE_ALT,
                 fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w", justify="left",
                 wraplength=px(profit_inner - 24)).pack(anchor="w", pady=(px(1), 0))
        self.profit_history_details = tk.Frame(hb, bg=wui.SURFACE_ALT)
        for var in (self.profit_history_breakdown_var, self.profit_history_rule_var):
            tk.Label(self.profit_history_details, textvariable=var, bg=wui.SURFACE_ALT,
                     fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w", justify="left",
                     wraplength=px(profit_inner - 24)).pack(
                         anchor="w", pady=(px(1), 0))
        history_card.refresh_height()
        profit_rule_row = tk.Frame(self.profit_content, bg=wui.SURFACE)
        profit_rule_row.pack(fill="x", pady=(px(5), 0))
        tk.Label(profit_rule_row, text="T14 / T15 / T16 补价 · 每包图收购成本",
                 bg=wui.SURFACE, fg=wui.MUTED, font=(wui.FONT_UI, 8),
                 anchor="w").pack(side="left")
        self.profit_rules_btn = wui.RoundedButton(
            profit_rule_row, "修改收益规则", self._open_profit_rules_dialog,
            scale=s, kind="primary", size="compact")
        self.profit_rules_btn.pack(side="right")
        _prules = getattr(self.profit, "fallback_rules", None)
        if _prules is None:
            _prules = wprofit.default_fallback_rules()
        self.profit_t14_var = tk.StringVar(value=f"{float(_prules['14']['amount']):g}")
        self.profit_t15_amount_var = tk.StringVar(value=f"{float(_prules['15']['amount']):g}")
        self.profit_t15_per_var = tk.StringVar(value=str(int(_prules["15"]["per_maps"])))
        self.profit_t16_var = tk.StringVar(value=f"{float(_prules['16']['amount']):g}")
        _acq = getattr(self.profit, "acquisition_cost", None) or wprofit.default_acquisition_cost()
        self.profit_acq_amount_var = tk.StringVar(value=f"{float(_acq['amount']):g}")
        self.profit_acq_unit_var = tk.StringVar(value=str(_acq["unit"]))
        self.profit_rule_status_var = tk.StringVar(value="")
        self.profit_rate_var = tk.StringVar(value="成本汇率：等待更新…")
        self.profit_details_foot = tk.Frame(self.profit_content, bg=wui.SURFACE)
        tk.Label(self.profit_details_foot, textvariable=self.profit_rate_var,
                 bg=wui.SURFACE, fg=wui.MUTED, font=(wui.FONT_UI, 8),
                 anchor="w", justify="left", wraplength=px(profit_inner - 10)).pack(
                     anchor="w", pady=(px(5), 0))
        tk.Label(
            self.profit_details_foot,
            text="口径：未过预筛按规则补价；查价失败/待查/无匹配等未定价张不按0计入收益。"
                 "净收益=已计价销售额−通货成本−收图成本（每包60张按成功张数折算）；"
                 "历史平均只计完整轮次（含提前停止或出错结束但已完成图均已计价的轮次），"
                 "只要有一张已完成图未定价，整轮剔除，避免把缺数据当亏损。",
            bg=wui.SURFACE, fg=wui.MUTED, font=(wui.FONT_UI, 8), anchor="w",
            justify="left", wraplength=px(profit_inner - 10)).pack(
                anchor="w", pady=(px(2), px(1)))
        self.profit_panel.refresh_height()

        # ---- Parsed attributes: one quiet surface, compact typographic grid --
        stats = wui.RoundedPanel(body, width=content_w, scale=s, radius=14, fill=wui.SURFACE,
                                 border=wui.BORDER, pad_x=16, pad_y=8)
        stats.pack(fill="x", padx=px(outer), pady=(px(4), 0))
        self.stats_panel = stats
        sb = stats.body
        stats_head = tk.Frame(sb, bg=wui.SURFACE)
        stats_head.pack(fill="x")
        tk.Label(stats_head, text="换界石属性", bg=wui.SURFACE, fg=wui.TEXT_SOFT,
                 font=(wui.FONT_UI, 10, "bold")).pack(side="left")
        self.stats_toggle_btn = wui.RoundedButton(
            stats_head, "展开", lambda: self._toggle_section("stats"), scale=s,
            kind="secondary", size="compact")
        self.stats_toggle_btn.pack(side="right")
        self.mod_note = tk.StringVar(value="")
        self.mod_note_label = tk.Label(stats_head, textvariable=self.mod_note,
                                       bg=wui.SURFACE, fg=wui.WARNING,
                                       font=(wui.FONT_UI, 8))
        self.mod_note_label.pack(side="right", padx=(0, px(6)))
        self.stats_content = tk.Frame(sb, bg=wui.SURFACE)
        self.stats_content.pack(fill="x")
        sc = self.stats_content
        filter_row = tk.Frame(sc, bg=wui.SURFACE)
        filter_row.pack(fill="x", pady=(px(6), 0))
        tk.Label(filter_row, text="本地预筛", bg=wui.SURFACE, fg=wui.MUTED,
                 font=(wui.FONT_UI, 9)).pack(side="left")
        self.prefilter_buttons: dict[int, wui.RoundedButton] = {}
        for count, label in ((7, "7词"), (8, "8词"), (6, "6词补漏")):
            btn = wui.RoundedButton(
                filter_row, label, lambda selected=count: self._toggle_prefilter_count(selected),
                scale=s, kind="primary" if count in self.prefilter_counts else "secondary",
                size="compact")
            btn.pack(side="left", padx=(px(4), 0))
            self.prefilter_buttons[count] = btn
        tk.Label(filter_row, text="命中筛选规则才查价", bg=wui.SURFACE,
                 fg=wui.MUTED, font=(wui.FONT_UI, 8)).pack(side="left", padx=(px(6), 0))
        self.prefilter_regex_btn = wui.RoundedButton(
            filter_row, "预筛正则", self._open_prefilter_regex_dialog, scale=s,
            kind="primary", size="compact")
        self.prefilter_regex_btn.pack(side="left", padx=(px(6), 0))
        wui.hairline(sc, wui.BORDER, s).pack(fill="x", pady=(px(2), px(4)))
        metrics = tk.Frame(sc, bg=wui.SURFACE)
        metrics.pack(fill="x")
        for col in range(4):
            metrics.columnconfigure(col, weight=1, uniform="metric")
        self.field_vars: dict[str, tk.StringVar] = {}
        self.metric_value_labels: dict[str, tk.Label] = {}
        rows = [
            ("tier", "地图等级"), ("mod_count", "词条数"),
            ("effectiveness", "怪物效能"), ("pack_size", "怪群大小"),
            ("rarity", "物品稀有度"), ("drop_chance", "換界石掉落機率"),
            ("monster_rarity", "怪物稀有度"),
        ]
        for i, (key, label) in enumerate(rows):
            row, col = divmod(i, 4)
            cell = tk.Frame(metrics, bg=wui.SURFACE)
            cell.grid(row=row, column=col, sticky="nsew",
                      padx=(0, px(8) if col < 3 else 0),
                      pady=(0, px(6) if row == 0 else 0))
            tk.Label(cell, text=label, bg=wui.SURFACE, fg=wui.MUTED, anchor="w",
                     font=(wui.FONT_UI, 9)).pack(anchor="w")
            v = tk.StringVar(value="—")
            self.field_vars[key] = v
            value_lbl = tk.Label(cell, textvariable=v, bg=wui.SURFACE, fg=wui.FAINT,
                                 anchor="w", font=(wui.FONT_UI, 12, "bold"))
            value_lbl.pack(anchor="w", pady=(px(1), 0))
            self.metric_value_labels[key] = value_lbl
        stats.refresh_height()

        # ---- Bulk scan: always visible ---------------------------------------
        scan_panel = wui.RoundedPanel(body, width=content_w, scale=s, radius=14,
                                     fill=wui.SURFACE, border=wui.BORDER,
                                     pad_x=16, pad_y=8)
        scan_panel.pack(fill="x", padx=px(outer), pady=(px(6), 0))
        self.scan_panel = scan_panel
        scan_body = scan_panel.body
        scan_head = tk.Frame(scan_body, bg=wui.SURFACE)
        scan_head.pack(fill="x")
        scan_title = tk.Frame(scan_head, bg=wui.SURFACE)
        scan_title.pack(side="left", anchor="w")
        tk.Label(scan_title, text="背包批量扫描", bg=wui.SURFACE, fg=wui.TEXT_SOFT,
                 font=(wui.FONT_UI, 11, "bold")).pack(anchor="w")
        self.scan_hotkey_hint_var = tk.StringVar(value=self._scan_hotkey_hint())
        self.scan_toggle_btn = wui.RoundedButton(
            scan_head, "展开", lambda: self._toggle_section("scan"), scale=s,
            kind="secondary", size="compact")
        self.scan_toggle_btn.pack(side="right")
        self.scan_badge = wui.PillLabel(scan_head, "未开始", scale=s, kind="neutral",
                                        height=22, pad_x=8, font_size=8)
        self.scan_badge.pack(side="right", anchor="e", padx=(0, px(6)))
        inner_w = content_w - 32
        self.scan_content = tk.Frame(scan_body, bg=wui.SURFACE)
        self.scan_content.pack(fill="x")
        scan_content = self.scan_content
        hint_row = tk.Frame(scan_content, bg=wui.SURFACE)
        hint_row.pack(fill="x", pady=(px(8), 0))
        self.scan_hotkey_hint_label = tk.Label(
            hint_row, textvariable=self.scan_hotkey_hint_var, bg=wui.SURFACE,
            fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w", justify="left",
            wraplength=px(inner_w - 78))
        self.scan_hotkey_hint_label.pack(side="left", fill="x", expand=True)
        self.scan_guide_btn = wui.RoundedButton(
            hint_row, "标定说明", self._open_calibration_guide, scale=s,
            kind="primary", size="compact")
        self.scan_guide_btn.pack(side="right", anchor="e", padx=(px(6), 0))

        scope_row = tk.Frame(scan_content, bg=wui.SURFACE)
        scope_row.pack(fill="x", pady=(px(6), 0))
        self.full_backpack_btn = wui.RoundedButton(
            scope_row, "选择完整背包", self._select_full_backpack, scale=s,
            kind="primary", size="compact")
        self.full_backpack_btn.pack(side="right")
        tk.Label(scope_row, text="当前选取范围", bg=wui.SURFACE, fg=wui.MUTED,
                 font=(wui.FONT_UI, 9)).pack(side="left")
        self.scan_selection_label = tk.Label(
            scope_row, textvariable=self.scan_selection_var, bg=wui.SURFACE,
            fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 9, "bold"), anchor="w",
            justify="left", wraplength=px(180))
        self.scan_selection_label.bind("<Configure>", self._fit_scan_selection_wrap)
        self.scan_selection_label.pack(side="left", fill="x", expand=True,
                                       padx=(px(8), px(6)))

        self.scan_details = tk.Frame(scan_content, bg=wui.SURFACE)
        details = self.scan_details
        details.pack(fill="x", pady=(px(8), 0))
        wui.hairline(details, wui.BORDER, s).pack(fill="x", pady=(0, px(6)))

        points_row = tk.Frame(details, bg=wui.SURFACE)
        points_row.pack(fill="x")
        point_gap = 4
        point_w = (inner_w - 2 * point_gap) / 3.0
        self.scan_point_labels: dict[str, tk.Label] = {}
        self.scan_point_key_pills: dict[str, wui.PillLabel] = {}
        point_defs = [
            ("start", "起点 · 左上角", self.scan_start_var),
            ("first_end", "第一列终点 · 左下角", self.scan_end_var),
            ("last_end", "最后列终点 · 右下角", self.scan_last_end_var),
        ]
        for index, (which, title_text, variable) in enumerate(point_defs):
            card = wui.RoundedPanel(points_row, width=point_w, scale=s, radius=10,
                                    fill=wui.SURFACE_ALT, border="#283A50",
                                    pad_x=8, pad_y=6)
            if index:
                card.pack(side="left", padx=(px(point_gap), 0))
            else:
                card.pack(side="left")
            cb = card.body
            # Full-width title line: the two longer "第一列终点/最后列终点" labels
            # used to be clipped when the hotkey pill shared this row.  The
            # pill moves next to the coordinate below instead.
            tk.Label(cb, text=title_text, bg=wui.SURFACE_ALT, fg=wui.TEXT_SOFT,
                     font=(wui.FONT_UI, 9, "bold")).pack(anchor="w")
            value_row = tk.Frame(cb, bg=wui.SURFACE_ALT)
            value_row.pack(fill="x", pady=(px(2), 0))
            key_pill = wui.PillLabel(value_row, self.hotkey_bindings[which], scale=s, kind="key",
                                     height=20, pad_x=6, font_size=8, bold=True)
            key_pill.pack(side="right")
            self.scan_point_key_pills[which] = key_pill
            value_lbl = tk.Label(value_row, textvariable=variable, bg=wui.SURFACE_ALT,
                                 fg=wui.FAINT, anchor="w",
                                 font=(wui.FONT_MONO, 9, "bold"))
            value_lbl.pack(side="left", fill="x", expand=True)
            self.scan_point_labels[which] = value_lbl
            card.refresh_height()

        settings = tk.Frame(details, bg=wui.SURFACE)
        settings.pack(fill="x", pady=(px(6), 0))
        tk.Label(settings, text="格子间距", bg=wui.SURFACE, fg=wui.MUTED,
                 font=(wui.FONT_UI, 9)).pack(side="left")
        self.pitch_entry = tk.Entry(
            settings, textvariable=self.scan_pitch_var, width=4, justify="center",
            bg="#0F1925", fg=wui.TEXT, insertbackground=wui.TEXT, relief="flat",
            bd=0, highlightthickness=max(1, px(1)), highlightbackground="#354B62",
            highlightcolor=wui.FOCUS, font=(wui.FONT_MONO, 10, "bold"))
        self.pitch_entry.pack(side="left", padx=(px(6), px(3)), ipady=px(3))
        tk.Label(settings, text="px", bg=wui.SURFACE, fg=wui.MUTED,
                 font=(wui.FONT_UI, 9)).pack(side="left")
        self.pitch_cal_btn = wui.RoundedButton(
            settings, "标定间距", self._toggle_pitch_calibration, scale=s,
            kind="primary", hint=self.hotkey_bindings["pitch"], size="compact")
        self.pitch_cal_btn.pack(side="left", padx=(px(4), 0))
        self.pitch_entry.bind("<KeyRelease>", lambda _e: self._scan_geometry_changed())
        self.pitch_entry.bind("<FocusOut>", lambda _e: self._scan_geometry_changed())
        self.scan_shape_label = tk.Label(settings, textvariable=self.scan_shape_var,
                                         bg=wui.SURFACE, fg=wui.MUTED, anchor="e",
                                         justify="right", font=(wui.FONT_UI, 9))
        self.scan_shape_label.bind("<Configure>", self._fit_scan_shape_wrap)
        self.scan_shape_label.pack(side="right", fill="x", expand=True)

        scan_actions = tk.Frame(details, bg=wui.SURFACE)
        self.scan_actions = scan_actions
        scan_actions.pack(fill="x", pady=(px(6), 0))
        self.scan_start_btn = wui.RoundedButton(
            scan_actions, "开始扫描", self._start_scan_from_button, scale=s,
            kind="primary", hint=self.hotkey_bindings["scan"])
        self.scan_start_btn.pack(side="left")
        self.scan_stop_btn = wui.RoundedButton(
            scan_actions, "停止", self.stop_scan, scale=s, kind="primary")
        self.scan_stop_btn.pack(side="left", padx=(px(6), 0))
        # Review action lives with the start/stop commands, not in the
        # calibration row: keeping the whole row for the shape summary avoids
        # the long "last column shorter" text being covered by this button.
        self.preview_btn = wui.RoundedButton(
            scan_actions, "预览格子", self._toggle_scan_preview, scale=s,
            kind="primary", size="compact")
        self.preview_btn.pack(side="right", padx=(px(8), 0))
        self.scan_progress_badge = wui.PillLabel(
            scan_actions, "", scale=s, kind="accent", height=22, pad_x=8,
            font_size=8, bold=True)
        self.scan_status_label = tk.Label(
            details, textvariable=self.scan_status_var, bg=wui.SURFACE, fg=wui.MUTED,
            anchor="w", justify="left", font=(wui.FONT_UI, 9),
            wraplength=int(round(inner_w * s)))
        self.scan_status_label.pack(fill="x", pady=(px(4), 0))
        scan_panel.refresh_height()

        # ---- Shared high-risk acknowledgement: always visible at the bottom --
        # It applies to both synthetic-input workflows (auto-craft and batch
        # scan).  There is deliberately only one checkbox/card in the UI.
        risk = wui.RoundedPanel(
            r, width=content_w, scale=s, radius=12, fill=wui.WARNING_BG,
            border=wui.WARNING_BORDER, pad_x=8, pad_y=2)
        risk.pack(fill="x", padx=px(outer))
        self.risk_panel = risk
        self.risk_confirm_cb = wui.CheckRow(
            risk.body, self.risk_confirm_var,
            "高风险操作 · 移动鼠标、点击、发送 Ctrl+Alt+C；制图消耗通货。\n"
            "可能封号或改变物品；勾选即同意，本次运行有效，可手动取消。",
            command=self._on_risk_confirm_changed, scale=s, font_size=9,
            fg=wui.WARNING_TEXT, accent=wui.WARNING, check_fg="#25190F")
        self.risk_confirm_cb.pack(anchor="w")
        # Compatibility aliases: both workflows share exactly this checkbox.
        self.craft_confirm_cb = self.risk_confirm_cb
        self.scan_confirm_cb = self.risk_confirm_cb
        risk.refresh_height()

        # ---- Status footer ---------------------------------------------------
        self.status_var = tk.StringVar(value="就绪")
        footer = tk.Frame(r, bg=wui.BG)
        self.footer = footer
        self._footer_padx = px(outer)
        self._footer_pady = (px(4), px(4))
        footer.pack(fill="x", padx=self._footer_padx, pady=self._footer_pady)
        dot_size = px(10)
        self.status_dot = tk.Canvas(footer, width=dot_size, height=dot_size, bg=wui.BG,
                                    highlightthickness=0, bd=0)
        self.status_dot.pack(side="left", anchor="n", padx=(px(2), px(6)), pady=(px(5), 0))
        self.scroll_hint_label = tk.Label(
            footer, textvariable=self._scroll_hint_var, bg=wui.BG, fg=wui.GOLD,
            anchor="e", font=(wui.FONT_UI, 8))
        self.scroll_hint_label.pack(side="right", anchor="n", padx=(px(5), 0),
                                    pady=(px(3), 0))
        self.status_label = tk.Label(
            footer, textvariable=self.status_var, bg=wui.BG, fg=wui.MUTED, anchor="w",
            justify="left", font=(wui.FONT_UI, 9),
            wraplength=int(round((content_w - 22) * s)))
        self.status_label.pack(side="left", fill="x", expand=True)

        self._section_contents = {
            "craft": self.craft_content, "profit": self.profit_content,
            "stats": self.stats_content, "scan": self.scan_content}
        self._section_panels = {
            "craft": self.craft_panel, "profit": self.profit_panel,
            "stats": self.stats_panel, "scan": self.scan_panel}
        self._section_toggles = {
            "craft": self.craft_toggle_btn, "profit": self.profit_toggle_btn,
            "stats": self.stats_toggle_btn, "scan": self.scan_toggle_btn}
        self._set_expanded_section("craft", refit=False)
        self._sync_craft_controls()
        self._sync_craft_progress()

        # Style/state reactions are traces so every existing setter stays valid.
        self.result_var.trace_add("write", self._sync_result_style)
        self.status_var.trace_add("write", self._sync_status_style)
        self.scan_status_var.trace_add("write", self._sync_scan_status_style)
        self.scan_shape_var.trace_add("write", self._sync_scan_shape_style)
        self.mod_note.trace_add("write", self._sync_mod_note_style)
        for var in self.field_vars.values():
            var.trace_add("write", self._sync_metric_colors)
        for var in (self.scan_start_var, self.scan_end_var, self.scan_last_end_var):
            var.trace_add("write", self._sync_scan_points)
        self.scan_progress_var.trace_add("write", self._sync_progress)

        self._sync_result_style()
        self._sync_status_style()
        self._sync_scan_status_style()
        self._sync_scan_shape_style()
        self._sync_mod_note_style()
        self._sync_metric_colors()
        self._sync_scan_points()
        self._sync_progress()
        self._sync_scan_controls()
        r.update_idletasks()
        self._fit_window_to_content(allow_shrink=True)
        _log(f"ui requested {r.winfo_width()}x{r.winfo_height()} scale={s:.2f}")
        self._install_window_fit_traces()

    def _sync_section_toggles(self) -> None:
        for name, button in self._section_toggles.items():
            try:
                button.set_text("收起" if self._expanded_section == name else "展开")
            except (AttributeError, tk.TclError):
                pass
        try:
            # The detail toggle only belongs to the expanded profit header;
            # a collapsed row stays title + headline badge + one expand control.
            if self._expanded_section == "profit":
                if not self.profit_details_btn.winfo_manager():
                    self.profit_details_btn.pack(
                        side="right", padx=(0, self._profit_details_padx),
                        before=self.profit_badge)
            elif self.profit_details_btn.winfo_manager():
                self.profit_details_btn.pack_forget()
        except (AttributeError, tk.TclError):
            pass

    def _set_expanded_section(self, section: str | None, *, refit: bool = True) -> None:
        """Open one collapsible main-window section, collapsing the others."""
        if section is not None and section not in self._section_contents:
            return
        self._expanded_section = section
        for name, content in self._section_contents.items():
            if name == section:
                if not content.winfo_manager():
                    content.pack(fill="x")
            else:
                content.pack_forget()
        for panel in self._section_panels.values():
            panel.refresh_height()
        self._sync_section_toggles()
        try:
            self.main_scroll_canvas.yview_moveto(0)
        except (AttributeError, tk.TclError):
            pass
        if refit:
            self.root.update_idletasks()
            self._fit_window_to_content(allow_shrink=True)

    def _toggle_section(self, section: str) -> None:
        self._set_expanded_section(None if self._expanded_section == section else section)

    def _set_profit_details_visible(self, visible: bool, *, refit: bool = True) -> None:
        """Progressive disclosure: headline profit stays, verbose breakdown on demand."""
        self._profit_details_visible = bool(visible)
        for frame in (self.profit_current_details, self.profit_history_details,
                      self.profit_details_foot):
            if visible:
                if not frame.winfo_manager():
                    frame.pack(fill="x", anchor="w")
            else:
                frame.pack_forget()
        try:
            self.profit_details_btn.set_text("收起明细" if visible else "显示明细")
        except (AttributeError, tk.TclError):
            pass
        self.profit_current_card.refresh_height()
        self.profit_history_card.refresh_height()
        self.profit_panel.refresh_height()
        if not visible:
            try:
                self.main_scroll_canvas.yview_moveto(0)
            except (AttributeError, tk.TclError):
                pass
        if refit:
            self.root.update_idletasks()
            self._fit_window_to_content(allow_shrink=True)

    def _show_section(self, section: str) -> None:
        if self._expanded_section != section:
            self._set_expanded_section(section)

    def _open_craft_section(self) -> None:
        """Hero CTA: reveal the inline auto-craft controls (never a popup)."""
        self._show_section("craft")

    def _sync_craft_progress(self, *_args: Any) -> None:
        try:
            text = self.craft_progress_var.get().strip()
            if text:
                progress_kind = ("accent" if self.craft_active
                                 else (self._craft_outcome_badge[1]
                                       if self._craft_outcome_badge is not None else "success"))
                self.craft_progress_badge.set(text, progress_kind)
                if not self.craft_progress_badge.winfo_manager():
                    self.craft_progress_badge.pack(side="right")
            elif self.craft_progress_badge.winfo_manager():
                self.craft_progress_badge.pack_forget()
        except (AttributeError, tk.TclError):
            pass

    @staticmethod
    def _money(value: float | None, *, signed: bool = False) -> str:
        if value is None:
            return "—"
        prefix = ""
        if signed:
            prefix = "+" if value > 0 else ("−" if value < 0 else "")
        return f"{prefix}{abs(value):,.1f} C"

    @classmethod
    def _dual_money(cls, value: float | None, chaos_divine: float | None,
                    *, signed: bool = False) -> str:
        """Show both Chaos and Divine equivalents (Divine from shared rates)."""
        chaos_text = cls._money(value, signed=signed)
        if value is None or not chaos_divine or chaos_divine <= 0:
            return chaos_text
        prefix = ""
        if signed:
            prefix = "+" if value > 0 else ("−" if value < 0 else "")
        divine = wa.compact_number(abs(value) / chaos_divine)
        return f"{chaos_text} / {prefix}{divine} D"

    @staticmethod
    def _orb_rate_text(value: float) -> str:
        return f"{value:.4f}".rstrip("0").rstrip(".")

    def _refresh_profit_view(self, *_args: Any) -> None:
        """Refresh the current-pack estimate and the 60-map historical average."""
        try:
            raw_rates = self.currency_rates.primary_per_unit
            costs = wprofit.orb_costs_chaos(raw_rates)
            divine_chaos = wprofit.chaos_per_divine(raw_rates)
            if costs is not None:
                self._profit_rates_available = True

            def rule_text(parts: tuple[tuple[int, int], ...], value: float) -> str:
                if not parts:
                    return "未通过预筛：无适用规则补价"
                chunks: list[str] = []
                for tier, count in parts:
                    rule = self.profit.fallback_rules.get(str(tier)) or {}
                    amount = float(rule.get("amount", 0))
                    unit = str(rule.get("unit", "C"))
                    per_maps = int(rule.get("per_maps", 1))
                    if amount == 0:
                        rate = "不计价"
                    elif tier == 15 and per_maps != 1:
                        rate = f"按{amount:g}{unit}/{per_maps}张"
                    else:
                        rate = f"按{amount:g}{unit}/张"
                    chunks.append(f"T{tier}×{count}（{rate}）")
                return "未通过预筛：" + " · ".join(chunks) + f" → 规则补价 +{value:,.1f} C"

            def history_run_label(summary: wprofit.HistorySummary) -> str:
                details: list[str] = []
                if summary.stopped_runs:
                    details.append(f"提前停止{summary.stopped_runs}")
                if summary.error_runs:
                    details.append(f"出错{summary.error_runs}")
                label = f"{summary.runs}轮"
                if details:
                    label += "（含" + "、".join(details) + "）"
                if summary.excluded_runs:
                    label += f" · 已剔除 {summary.excluded_runs} 轮不完整"
                return label

            def exclusion_detail(summary: wprofit.HistorySummary) -> str:
                if not summary.excluded_runs:
                    return ""
                return (
                    f"已剔除 {summary.excluded_runs} 轮不完整记录"
                    f"（共 {summary.excluded_maps} 张成品，其中 {summary.excluded_unresolved} 张未定价）；"
                    "这些轮次不参与平均，未定价张不按0计入收益。")

            latest = self.profit.runs[-1] if self.profit.runs else None
            if latest is None:
                self.profit_current_caption_var.set("当前包 · 预估净收益")
                self.profit_current_var.set("—")
                self.profit_current_meta_var.set("完成一轮自动制图后显示本包收益。")
                self.profit_current_breakdown_var.set("")
                self.profit_current_cost_var.set("")
                self.profit_current_rule_var.set("")
                self.profit_badge.set("暂无", "neutral")
                self.profit_current_value.configure(fg=wui.TEXT_SOFT)
            else:
                summary = wprofit.summarize_run(
                    latest, costs, divine_chaos, self.profit.fallback_rules,
                    self.profit.acquisition_cost)
                outcome = str(latest.get("outcome", ""))
                outcome_text = {"finished": "已完成", "running": "制图中",
                                "stopped": "已停止", "error": "出错"}.get(outcome, outcome or "未知")
                if summary.unresolved > 0:
                    # A quota/network failure (or pending lookup) makes the
                    # round's revenue unknown.  Never present that as profit.
                    self.profit_current_caption_var.set("当前包 · 查价不完整（不计入历史统计）")
                    self.profit_current_var.set(f"未定价 {summary.unresolved} 张")
                    self.profit_current_value.configure(fg=wui.WARNING)
                    self.profit_badge.set(f"未定价 {summary.unresolved} 张", "warning")
                elif summary.cost_chaos is None:
                    self.profit_current_caption_var.set("当前包 · 预估销售额（待汇率，未扣成本）")
                    self.profit_current_var.set(self._money(summary.revenue_chaos))
                    self.profit_current_value.configure(fg=wui.TEXT_SOFT)
                    self.profit_badge.set("待估值", "neutral")
                else:
                    self.profit_current_caption_var.set("当前包 · 预估净收益")
                    self.profit_current_var.set(
                        self._dual_money(summary.net_chaos, divine_chaos, signed=True))
                    self.profit_current_value.configure(
                        fg=wui.GREEN if (summary.net_chaos or 0) > 0 else
                        (wui.RED if (summary.net_chaos or 0) < 0 else wui.TEXT_SOFT))
                    compact = wa.compact_number(abs(summary.net_chaos or 0.0))
                    compact_d = (wa.compact_number(abs(summary.net_chaos or 0.0) / divine_chaos)
                                 if divine_chaos else None)
                    self.profit_badge.set(
                        ("+" if (summary.net_chaos or 0) >= 0 else "−") + compact + " C"
                        + (f" / {'+' if (summary.net_chaos or 0) >= 0 else '−'}{compact_d} D"
                           if compact_d is not None else ""),
                        "success" if (summary.net_chaos or 0) >= 0 else "danger")
                self.profit_current_meta_var.set(
                    f"{outcome_text} · 成品 {summary.crafted} 张 · Trade2 {summary.trade2_priced}"
                    f" · 规则补价 {summary.rule_valued + summary.rule_zero}"
                    f" · 未定价 {summary.unpriced}")
                if summary.unresolved > 0 and summary.cost_chaos is None:
                    self.profit_current_breakdown_var.set(
                        f"已计价销售额 {self._money(summary.revenue_chaos)}（另有 {summary.unresolved} 张未定价）"
                        " · 成本待汇率更新")
                elif summary.unresolved > 0:
                    self.profit_current_breakdown_var.set(
                        f"已计价销售额 {self._dual_money(summary.revenue_chaos, divine_chaos)}"
                        f"（另有 {summary.unresolved} 张未定价，未按0计入）\n"
                        f"通货成本 {self._dual_money(summary.orb_cost_chaos, divine_chaos)}"
                        f" · 收图成本 {self._dual_money(summary.acquisition_cost_chaos, divine_chaos)}")
                elif summary.cost_chaos is None:
                    self.profit_current_breakdown_var.set(
                        f"预估销售额 {self._money(summary.revenue_chaos)} · 成本待汇率更新")
                else:
                    self.profit_current_breakdown_var.set(
                        f"收益(销售额) {self._dual_money(summary.revenue_chaos, divine_chaos)}\n"
                        f"通货成本 {self._dual_money(summary.orb_cost_chaos, divine_chaos)}"
                        f" · 收图成本 {self._dual_money(summary.acquisition_cost_chaos, divine_chaos)}")
                acts = wprofit._actions(latest)
                self.profit_current_cost_var.set(
                    f"消耗：点金石 {acts['alchemy']} · 崇高石 {acts['exalt']} · 瓦尔宝珠 {acts['vaal']}")
                self.profit_current_rule_var.set(
                    rule_text(summary.rule_tiers, summary.rule_value_chaos))

            hist = wprofit.summarize_history(
                self.profit.runs, costs, divine_chaos, self.profit.fallback_rules,
                self.profit.acquisition_cost)
            if hist.runs == 0:
                self.profit_history_caption_var.set("历史平均 · 每 60 张图（仅完整轮次）")
                self.profit_history_var.set("—")
                if hist.excluded_runs:
                    self.profit_history_meta_var.set(
                        f"暂无可计入的完整轮次 · 已剔除 {hist.excluded_runs} 轮不完整"
                        f"（{hist.excluded_maps} 张成品，其中 {hist.excluded_unresolved} 张未定价）")
                    self.profit_history_breakdown_var.set(exclusion_detail(hist))
                else:
                    self.profit_history_meta_var.set("暂无已完成的自动制图记录。")
                    self.profit_history_breakdown_var.set("")
                self.profit_history_rule_var.set("")
                self.profit_history_value.configure(fg=wui.TEXT_SOFT)
            elif hist.average_per_60_chaos is None:
                self.profit_history_caption_var.set("历史平均 · 每 60 张图（仅完整轮次，含提前停止，待汇率）")
                self.profit_history_var.set(self._money(hist.average_gross_per_60_chaos))
                self.profit_history_value.configure(fg=wui.TEXT_SOFT)
                self.profit_history_meta_var.set(
                    f"{history_run_label(hist)} · {hist.maps}张 · Trade2 {hist.trade2_priced}"
                    f" · 规则补价 {hist.rule_valued + hist.rule_zero} · 未定价 {hist.unpriced}")
                self.profit_history_breakdown_var.set(
                    f"累计销售额 {self._money(hist.revenue_chaos)} · 成本待汇率更新"
                    + (f"\n{exclusion_detail(hist)}" if hist.excluded_runs else ""))
            else:
                self.profit_history_caption_var.set("历史平均 · 每 60 张图（仅完整轮次，含提前停止）")
                self.profit_history_var.set(
                    self._dual_money(hist.average_per_60_chaos, divine_chaos, signed=True))
                self.profit_history_value.configure(
                    fg=wui.GREEN if (hist.average_per_60_chaos or 0) > 0 else
                    (wui.RED if (hist.average_per_60_chaos or 0) < 0 else wui.TEXT_SOFT))
                self.profit_history_meta_var.set(
                    f"{history_run_label(hist)} · {hist.maps}张 · Trade2 {hist.trade2_priced}"
                    f" · 规则补价 {hist.rule_valued + hist.rule_zero} · 未定价 {hist.unpriced}")
                self.profit_history_breakdown_var.set(
                    f"累计收益 {self._dual_money(hist.revenue_chaos, divine_chaos)}\n"
                    f"累计总成本 {self._dual_money(hist.cost_chaos, divine_chaos)} · 累计净收益 "
                    f"{self._dual_money(hist.net_chaos, divine_chaos, signed=True)}"
                    + (f"\n{exclusion_detail(hist)}" if hist.excluded_runs else ""))
            if hist.runs:
                self.profit_history_rule_var.set(
                    rule_text(hist.rule_tiers, hist.rule_value_chaos))

            if costs is None:
                self.profit_rate_var.set("成本汇率：等待 poe.ninja 更新（首次查价或后台刷新后自动计算）…")
            else:
                self.profit_rate_var.set(
                    "成本汇率（poe.ninja）：点金石 "
                    f"{self._orb_rate_text(costs['alchemy'])} C · 崇高石 "
                    f"{self._orb_rate_text(costs['exalt'])} C · 瓦尔宝珠 "
                    f"{self._orb_rate_text(costs['vaal'])} C"
                    + (f" · 1D={self._orb_rate_text(divine_chaos)} C"
                       if divine_chaos is not None else ""))
                acq_rule = self.profit.acquisition_cost
                self.profit_rate_var.set(
                    self.profit_rate_var.get()
                    + f" · 图收购 {float(acq_rule['amount']):g}{acq_rule['unit']}/60张")
            if hasattr(self, "profit_panel"):
                self.profit_panel.refresh_height()
        except (AttributeError, tk.TclError, TypeError, ValueError) as exc:
            _log(f"profit view refresh failed: {exc}")

    def _record_profit_lookup(self, job: dict[str, Any], kind: str,
                              payload: Any) -> None:
        run_id = job.get("profit_run_id")
        if run_id is None:
            return
        run = self.profit.find(str(run_id))
        if run is None:
            return
        try:
            index = int(job.get("profit_index", -1))
        except (TypeError, ValueError):
            return
        if kind == "ok":
            res = payload
            self.profit.set_map(
                run, index, "ok" if res.total > 0 else "no_match",
                res.suggested_chaos if res.total > 0 else None)
        else:
            self.profit.set_map(run, index, "error", None)
        self._refresh_profit_view()

    def _close_profit_rules_dialog(self) -> None:
        win = self._profit_rules_window
        self._profit_rules_window = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _open_profit_rules_dialog(self) -> None:
        """Editable defaults for valuing maps rejected by the local prefilter."""
        try:
            if (self._profit_rules_window is not None
                    and self._profit_rules_window.winfo_exists()):
                self._profit_rules_window.deiconify()
                self._profit_rules_window.lift()
                return
        except tk.TclError:
            self._profit_rules_window = None
        rules = wprofit.use_profit_rules(self.profit.fallback_rules)
        self.profit_t14_var.set(f"{float(rules['14']['amount']):g}")
        self.profit_t15_amount_var.set(f"{float(rules['15']['amount']):g}")
        self.profit_t15_per_var.set(str(int(rules["15"]["per_maps"])))
        self.profit_t16_var.set(f"{float(rules['16']['amount']):g}")
        acquisition = wprofit.normalize_acquisition_cost(
            self.profit.acquisition_cost) or wprofit.default_acquisition_cost()
        self.profit_acq_amount_var.set(f"{float(acquisition['amount']):g}")
        self.profit_acq_unit_var.set(str(acquisition["unit"]))
        self.profit_rule_status_var.set(
            "只影响未通过预筛的成品；0 表示不计价。改完点「应用并保存」。")
        s = self._ui_scale
        px = lambda v: int(round(v * s))  # noqa: E731
        win_w, inner_w = 470, 430
        win = tk.Toplevel(self.root)
        self._profit_rules_window = win
        self._apply_dialog_icon(win)
        win.title("收益规则 — 换界石悬浮查价")
        win.configure(bg=wui.BG)
        win.resizable(False, False)
        win.transient(self.root)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self._close_profit_rules_dialog)
        win.bind("<Escape>", lambda _e: self._close_profit_rules_dialog())
        body = tk.Frame(win, bg=wui.BG)
        body.pack(fill="both", expand=True, padx=px(16), pady=px(12))
        tk.Label(body, text="收益成本与补价规则", bg=wui.BG, fg=wui.TEXT,
                 font=(wui.FONT_UI, 14, "bold")).pack(anchor="w")
        tk.Label(
            body, text="上面的 T14/T15/T16 只在成品没有通过本地预筛时计入预估销售额；"
                       "下面的每包收图成本会从净收益中扣除。改完点「应用并保存」，下次启动继续生效。",
            bg=wui.BG, fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 9), anchor="w",
            justify="left", wraplength=px(inner_w - 2)).pack(
                anchor="w", pady=(px(3), px(8)))
        form = wui.RoundedPanel(
            body, width=inner_w, scale=s, radius=12, fill=wui.SURFACE,
            border=wui.BORDER, pad_x=14, pad_y=10)
        form.pack(fill="x")
        fb = form.body
        entry_opts = dict(
            bg="#0F1925", fg=wui.TEXT, insertbackground=wui.TEXT, relief="flat",
            bd=0, highlightthickness=max(1, px(1)), highlightbackground="#354B62",
            highlightcolor=wui.FOCUS, font=(wui.FONT_MONO, 10, "bold"),
            justify="center")

        def add_rule_row(tier: str, hint: str, amount_var: tk.StringVar,
                         per_var: tk.StringVar | None, unit: str) -> None:
            row = tk.Frame(fb, bg=wui.SURFACE)
            row.pack(fill="x", pady=(px(5), 0))
            tk.Label(row, text=f"T{tier}", bg=wui.SURFACE, fg=wui.TEXT_SOFT,
                     font=(wui.FONT_UI, 10, "bold"), width=5, anchor="w").pack(side="left")
            tk.Label(row, text=hint, bg=wui.SURFACE, fg=wui.MUTED,
                     font=(wui.FONT_UI, 9)).pack(side="left", padx=(0, px(5)))
            amount_entry = tk.Entry(row, textvariable=amount_var, width=6, **entry_opts)
            amount_entry.pack(side="left", ipady=px(3))
            tk.Label(row, text=f"{unit} /", bg=wui.SURFACE, fg=wui.MUTED,
                     font=(wui.FONT_UI, 9)).pack(side="left", padx=(px(5), px(4)))
            if per_var is not None:
                per_entry = tk.Entry(row, textvariable=per_var, width=6, **entry_opts)
                per_entry.pack(side="left", ipady=px(3))
                tk.Label(row, text="张", bg=wui.SURFACE, fg=wui.MUTED,
                         font=(wui.FONT_UI, 9)).pack(side="left", padx=(px(4), 0))
            else:
                tk.Label(row, text="张", bg=wui.SURFACE, fg=wui.MUTED,
                         font=(wui.FONT_UI, 9)).pack(side="left")

        add_rule_row("14", "默认 0 = 不计价", self.profit_t14_var, None, "C")
        add_rule_row("15", "默认 2D / 60 张", self.profit_t15_amount_var,
                     self.profit_t15_per_var, "D")
        add_rule_row("16", "默认 2C / 张", self.profit_t16_var, None, "C")
        form.refresh_height()
        acq_panel = wui.RoundedPanel(
            body, width=inner_w, scale=s, radius=12, fill=wui.SURFACE,
            border=wui.BORDER, pad_x=14, pad_y=9)
        acq_panel.pack(fill="x", pady=(px(7), 0))
        acq_body = acq_panel.body
        tk.Label(acq_body, text="每包图收购成本（每包 60 张）", bg=wui.SURFACE,
                 fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 10, "bold")).pack(anchor="w")
        acq_row = tk.Frame(acq_body, bg=wui.SURFACE)
        acq_row.pack(fill="x", pady=(px(5), 0))
        tk.Label(acq_row, text="每包", bg=wui.SURFACE, fg=wui.MUTED,
                 font=(wui.FONT_UI, 9)).pack(side="left", padx=(0, px(5)))
        self._profit_acq_amount_entry = tk.Entry(
            acq_row, textvariable=self.profit_acq_amount_var, width=6, **entry_opts)
        self._profit_acq_amount_entry.pack(side="left", ipady=px(3))
        self._profit_acq_unit_btn = wui.RoundedButton(
            acq_row, f"币种：{self.profit_acq_unit_var.get()}",
            self._toggle_profit_acq_unit, scale=s, kind="secondary", size="compact")
        self._profit_acq_unit_btn.pack(side="left", padx=(px(6), px(5)))
        tk.Label(acq_row, text="/ 60 张", bg=wui.SURFACE, fg=wui.MUTED,
                 font=(wui.FONT_UI, 9)).pack(side="left")
        tk.Label(acq_body, text="点币种按钮切换 C / D。按本轮成功制作张数 ÷ 60 折算到本轮成本；默认 0。",
                 bg=wui.SURFACE, fg=wui.MUTED, font=(wui.FONT_UI, 8),
                 anchor="w", justify="left", wraplength=px(inner_w - 30)).pack(
                     anchor="w", pady=(px(4), 0))
        acq_panel.refresh_height()
        tk.Label(
            body, text="T15 的 2D 会按 poe.ninja 当前 Divine→Chaos 汇率换算；T15 的「每多少张」"
                       "必须是大于 0 的整数。只改数值不会改变已保存的查价结果。",
            bg=wui.BG, fg=wui.MUTED, font=(wui.FONT_UI, 8), anchor="w",
            justify="left", wraplength=px(inner_w - 2)).pack(
                anchor="w", pady=(px(7), px(4)))
        tk.Label(body, textvariable=self.profit_rule_status_var, bg=wui.BG,
                 fg=wui.WARNING, font=(wui.FONT_UI, 9), anchor="w",
                 justify="left", wraplength=px(inner_w - 2)).pack(anchor="w")
        buttons = tk.Frame(body, bg=wui.BG)
        buttons.pack(fill="x", pady=(px(8), 0))
        self._profit_rules_apply_btn = wui.RoundedButton(
            buttons, "应用并保存", self._apply_profit_rules_from_dialog,
            scale=s, kind="primary")
        self._profit_rules_apply_btn.pack(side="left")
        wui.RoundedButton(buttons, "取消", self._close_profit_rules_dialog,
                          scale=s, kind="secondary", size="compact").pack(
                              side="right")
        win.update_idletasks()
        ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - ww) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - wh) // 2
        x = max(8, min(x, max(8, win.winfo_screenwidth() - ww - 8)))
        y = max(8, min(y, max(8, win.winfo_screenheight() - wh - 8)))
        win.geometry(f"+{x}+{y}")

    def _toggle_profit_acq_unit(self) -> None:
        self.profit_acq_unit_var.set(
            "D" if self.profit_acq_unit_var.get() == "C" else "C")
        try:
            self._profit_acq_unit_btn.set_text(
                f"币种：{self.profit_acq_unit_var.get()}")
        except (AttributeError, tk.TclError):
            pass

    def _apply_profit_rules_from_dialog(self) -> bool:
        try:
            t14 = float(self.profit_t14_var.get().strip())
            amount15 = float(self.profit_t15_amount_var.get().strip())
            per_text = self.profit_t15_per_var.get().strip()
            if not re.fullmatch(r"\d+", per_text):
                raise ValueError("T15 的每多少张必须是正整数")
            per15 = int(per_text)
            t16 = float(self.profit_t16_var.get().strip())
            acq_amount = float(self.profit_acq_amount_var.get().strip())
            acq_unit = self.profit_acq_unit_var.get().strip()
            raw = {
                "14": {"amount": t14, "unit": "C", "per_maps": 1},
                "15": {"amount": amount15, "unit": "D", "per_maps": per15},
                "16": {"amount": t16, "unit": "C", "per_maps": 1},
            }
            rules = wprofit.normalize_fallback_rules(raw)
            if rules is None:
                raise ValueError("数值需为 0–1000000 的非负数，张数为正整数")
            acquisition = wprofit.normalize_acquisition_cost(
                {"amount": acq_amount, "unit": acq_unit})
            if acquisition is None:
                raise ValueError("每包图收购成本需为 0–1000000 的非负数，币种为 C 或 D")
        except (TypeError, ValueError) as exc:
            self.profit_rule_status_var.set(f"未保存：{exc}")
            return False
        self.profit.fallback_rules = rules
        self.profit.acquisition_cost = acquisition
        if not self.profit.save():
            self.profit_rule_status_var.set("未保存：无法写入 profit.json，请检查用户目录权限。")
            return False
        self._refresh_profit_view()
        self._close_profit_rules_dialog()
        self.status_var.set("收益成本与补价规则已保存并应用。")
        return True

    def _install_window_fit_traces(self) -> None:
        """Dynamic messages wrap or grow: re-fit the window instead of clipping text."""
        watched = [self.status_var, self.scan_status_var, self.scan_shape_var,
                   self.scan_progress_var, self.scan_start_var, self.scan_end_var,
                   self.scan_last_end_var, self.result_var, self.result_detail_var,
                   self.mod_note, *self.field_vars.values(),
                   self.profit_current_caption_var, self.profit_current_var,
                   self.profit_current_meta_var, self.profit_current_breakdown_var,
                   self.profit_current_cost_var, self.profit_current_rule_var,
                   self.profit_history_caption_var,
                   self.profit_history_var, self.profit_history_meta_var,
                   self.profit_history_breakdown_var, self.profit_history_rule_var,
                   self.profit_rate_var]
        for var in watched:
            var.trace_add("write", self._schedule_window_fit)

    def _schedule_window_fit(self, *_args: Any) -> None:
        if getattr(self, "_fit_scheduled", False):
            return
        self._fit_scheduled = True
        self.root.after_idle(self._fit_window_to_content)

    def _main_window_max_height(self) -> int:
        """Largest client height that leaves the title bar, taskbar and margin visible."""
        s = max(1.0, float(getattr(self, "_ui_scale", 1.0)))
        _left, top, _right, bottom = work_area_rect()
        work_h = max(240, int(bottom - top))
        # 64 logical px covers the tallest common Windows title-bar at 200%
        # scaling, with a small additional bottom/edge breathing gap.
        return max(320, work_h - int(round(64 * s)) - int(round(12 * s)))

    def _on_main_mousewheel(self, event: tk.Event) -> str | None:
        if not getattr(self, "_main_scrollable", False):
            return None
        delta = int(getattr(event, "delta", 0) or 0)
        if not delta:
            return None
        steps = -1 if delta > 0 else 1
        if abs(delta) >= 120:
            steps *= max(1, abs(delta) // 120)
        self.main_scroll_canvas.yview_scroll(steps * 3, "units")
        return "break"

    def _scroll_main_page(self, direction: int) -> str:
        if getattr(self, "_main_scrollable", False):
            self.main_scroll_canvas.yview_scroll(direction, "pages")
        return "break"

    def _fit_window_to_content(self, allow_shrink: bool = False) -> None:
        self._fit_scheduled = False
        try:
            r = self.root
            canvas = self.main_scroll_canvas
            body = self.main_content
            r.update_idletasks()
            w = max(self._min_window_width_px, r.winfo_reqwidth())
            desired_h = max(1, int(body.winfo_reqheight()))
            # Measure the complete content, then cap only the viewport.  When
            # it fits this is pixel-identical to the old fixed-height window.
            canvas.itemconfigure(self._main_content_window, width=w, height=desired_h)
            canvas.configure(width=w, height=desired_h,
                             scrollregion=(0, 0, w, desired_h))
            self._scroll_hint_var.set("")
            r.update_idletasks()
            desired_total = max(1, int(r.winfo_reqheight()))
            max_h = self._main_window_max_height()
            overflowing = desired_total > max_h
            if overflowing:
                # Footer hint can widen one status line; include that growth
                # before subtracting from the scrollable viewport height.
                self._scroll_hint_var.set("滚轮查看 ↓")
                r.update_idletasks()
                with_hint = max(desired_total, int(r.winfo_reqheight()))
                viewport_h = max(120, desired_h - (with_hint - max_h))
                canvas.configure(height=viewport_h)
                r.update_idletasks()
                total_h = int(r.winfo_reqheight())
            else:
                total_h = desired_total
            self._main_scrollable = bool(overflowing)
            if not overflowing:
                canvas.yview_moveto(0)
                canvas.configure(scrollregion=(0, 0, w, max(desired_h, canvas.winfo_height())))
            # Grow only for transient messages when not explicitly refitting;
            # the hard cap always wins so the footer can never leave the work area.
            cur_w = max(r.winfo_width(), 1)
            cur_h = max(r.winfo_height(), 1)
            if allow_shrink:
                new_w, new_h = w, total_h
            else:
                new_w, new_h = max(cur_w, w), max(cur_h, total_h)
            new_h = min(new_h, max_h)
            if (new_w, new_h) != (cur_w, cur_h):
                r.geometry(f"{new_w}x{new_h}")
            # If the user moved the window down, nudge it up only when the
            # capped content would otherwise spill under the taskbar.
            if r.winfo_ismapped():
                left, top, right, bottom = work_area_rect()
                margin = int(round(8 * self._ui_scale))
                rooty = r.winfo_rooty()
                if rooty + new_h > bottom - margin:
                    try:
                        _size, geom_x, geom_y = r.geometry().split("+")
                        delta = (bottom - margin) - (rooty + new_h)
                        new_y = max(top + margin, int(geom_y) + delta)
                        r.geometry(f"{new_w}x{new_h}+{int(geom_x)}+{new_y}")
                    except (ValueError, tk.TclError):
                        pass
        except tk.TclError:
            pass

    # ---- UI state sync (every setter keeps working; these only style it) ---
    def _sync_result_style(self, *_args: Any) -> None:
        try:
            text = self.result_var.get()
            if text.startswith("查价等待中"):
                eyebrow, eyebrow_fg = "查询排队 · 等待服务器限流冷却", wui.WARNING
                big_fg, big_font, detail_fg = wui.WARNING, (wui.FONT_UI, 24, "bold"), wui.WARNING_TEXT
            elif "查价中" in text:
                eyebrow, eyebrow_fg = "正在查询 · 官方 Trade2", wui.BLUE
                big_fg, big_font, detail_fg = wui.BLUE, (wui.FONT_UI, 24, "bold"), wui.MUTED
            elif "失败" in text:
                eyebrow, eyebrow_fg = "查询失败", wui.RED
                big_fg, big_font, detail_fg = wui.RED, (wui.FONT_UI, 24, "bold"), "#F3BBBB"
            elif any(word in text for word in ("没有匹配", "无匹配", "价格未知")):
                eyebrow, eyebrow_fg = "暂无结果", wui.BLUE
                big_fg, big_font, detail_fg = wui.BLUE, (wui.FONT_UI, 22, "bold"), wui.MUTED
            elif text in ("", "等待查价", "还没有查价结果"):
                eyebrow, eyebrow_fg = "准备就绪", wui.MUTED
                big_fg, big_font, detail_fg = wui.TEXT_SOFT, (wui.FONT_UI, 24, "bold"), wui.MUTED
            else:
                price_fg = wui.price_color(text.rsplit(" ", 1)[-1])
                eyebrow = ("建议挂单价 · 低端四分位" if text.startswith("建议")
                           else "参考价 · 挂单中位")
                eyebrow_fg = price_fg
                big_fg = price_fg
                big_font = (wui.FONT_DISPLAY, 32, "bold")
                detail_fg = wui.TEXT_SOFT
            self.result_state_lbl.configure(text=eyebrow, fg=eyebrow_fg)
            self.result_label.configure(fg=big_fg, font=big_font)
            self.result_detail_label.configure(fg=detail_fg)
        except (AttributeError, tk.TclError):
            pass

    def _sync_status_style(self, *_args: Any) -> None:
        try:
            text = self.status_var.get()
            error_words = ("失败", "出错", "错误", "无效", "被占用", "无法")
            warning_words = ("请先", "先按", "还没有可打开", "不是换界石", "没有文本",
                             "请切回", "未切回", "正在停止", "不在前台", "已暂停", "未检测到",
                             "等待", "排队", "配额", "限流", "冷却")
            success_words = ("完成", "就绪", "已记录", "已清除")
            if any(word in text for word in error_words):
                color, dot = wui.RED, wui.RED
            elif any(word in text for word in warning_words):
                color, dot = wui.WARNING, wui.WARNING
            elif any(word in text for word in success_words):
                color, dot = wui.GREEN, wui.GREEN
            else:
                color, dot = wui.MUTED, wui.BLUE
            self.status_label.configure(fg=color)
            self.status_dot.delete("all")
            d = max(2, int(round(3 * self._ui_scale)))
            center = max(5, int(round(5 * self._ui_scale)))
            self.status_dot.create_oval(center - d, center - d, center + d, center + d,
                                        fill=dot, outline="")
        except (AttributeError, tk.TclError):
            pass

    def _sync_scan_status_style(self, *_args: Any) -> None:
        try:
            text = self.scan_status_var.get()
            error_words = ("出错", "错误", "失败", "中止", "范围错误")
            warning_words = ("请先", "无效", "不在前台", "正在停止", "未切回", "已停止", "取消开始")
            progress_words = ("扫描中", "正在停止")
            if any(word in text for word in error_words):
                color = wui.RED
            elif any(word in text for word in warning_words):
                color = wui.WARNING
            elif any(word in text for word in progress_words):
                color = wui.BLUE
            elif "扫描完成" in text:
                color = wui.GREEN
            else:
                color = wui.MUTED
            self.scan_status_label.configure(fg=color)
        except (AttributeError, tk.TclError):
            pass

    def _sync_scan_shape_style(self, *_args: Any) -> None:
        try:
            text = self.scan_shape_var.get()
            if text.startswith("将扫"):
                color = wui.BLUE
            elif any(word in text for word in ("错误", "无效")):
                color = wui.RED
            else:
                color = wui.MUTED
            self.scan_shape_label.configure(fg=color)
        except (AttributeError, tk.TclError):
            pass

    def _sync_mod_note_style(self, *_args: Any) -> None:
        try:
            note = self.mod_note.get()
            color = wui.WARNING if any(word in note for word in ("估算", "未识别")) else wui.MUTED
            self.mod_note_label.configure(fg=color)
        except (AttributeError, tk.TclError):
            pass

    def _sync_metric_colors(self, *_args: Any) -> None:
        try:
            for key, variable in self.field_vars.items():
                value = variable.get()
                self.metric_value_labels[key].configure(
                    fg=wui.TEXT if value not in ("", "—") else wui.FAINT)
        except (AttributeError, tk.TclError):
            pass

    def _sync_scan_points(self, *_args: Any) -> None:
        try:
            for which, variable in (("start", self.scan_start_var),
                                     ("first_end", self.scan_end_var),
                                     ("last_end", self.scan_last_end_var)):
                value = variable.get()
                self.scan_point_labels[which].configure(
                    fg=wui.TEXT_SOFT if value not in ("", "—") else wui.FAINT)
            self._fit_scan_point_key_pills()
        except (AttributeError, tk.TclError):
            pass

    def _fit_scan_point_key_pills(self) -> None:
        """Show the full shortcut badge, or shorten it when a long custom
        binding or a 4K-sized coordinate would otherwise clip the value text.

        The full binding always remains visible in ``scan_hotkey_hint_var``.
        """
        try:
            self.root.update_idletasks()
            for which, pill in self.scan_point_key_pills.items():
                value_lbl = self.scan_point_labels[which]
                row = pill.master
                available = max(0, row.winfo_width() - value_lbl.winfo_reqwidth())
                full = str(self.hotkey_bindings.get(which, ""))
                pill.set(full)
                self.root.update_idletasks()
                if pill.winfo_reqwidth() <= available:
                    if not pill.winfo_manager():
                        pill.pack(side="right")
                    continue
                short = full.rsplit("+", 1)[-1].strip()
                pill.set(short)
                self.root.update_idletasks()
                if pill.winfo_reqwidth() <= available:
                    if not pill.winfo_manager():
                        pill.pack(side="right")
                elif pill.winfo_manager():
                    pill.pack_forget()
        except (AttributeError, tk.TclError):
            pass

    def _sync_progress(self, *_args: Any) -> None:
        try:
            text = self.scan_progress_var.get().strip()
            if text:
                self.scan_progress_badge.set(
                    text, "accent" if self.scan_active else "success")
                if not self.scan_progress_badge.winfo_manager():
                    self.scan_progress_badge.pack(side="right", padx=(int(round(4 * self._ui_scale)), 0))
            else:
                self.scan_progress_badge.pack_forget()
        except (AttributeError, tk.TclError):
            pass

    def _sync_scan_controls(self, *_args: Any) -> None:
        try:
            active = self.scan_active
            if active:
                self.scan_start_btn.set_text("扫描中…", hint="")
            else:
                self.scan_start_btn.set_text("开始扫描", hint=self.hotkey_bindings["scan"])
            # All commands share the same blue primary style as "重查".
            self.scan_start_btn.set_kind("primary")
            self.scan_stop_btn.set_kind("primary")
        except (AttributeError, tk.TclError):
            pass

    def _on_risk_confirm_changed(self) -> None:
        """The single shared checkbox gates both scan and auto-craft."""
        self._sync_scan_controls()
        self._sync_status_style()
        self._sync_craft_controls()

    def _set_scan_badge(self, text: str, kind: str) -> None:
        try:
            self.scan_badge.set(text, kind)
        except (AttributeError, tk.TclError):
            pass

    # ---- clipboard ---------------------------------------------------------
    def _toggle_auto(self) -> None:
        self.last_clip_seq = clipboard_sequence()
        self.status_var.set(
            "已开启自动监听复制。" if self.auto_var.get()
            else f"已暂停自动监听；仍可按 {self.hotkey_bindings['query']} 手动查。")

    def _poll_clipboard(self) -> None:
        try:
            if os.environ.get("WAYSTONE_OVERLAY_DEBUG_POLL"):
                _log(f"poll seq={clipboard_sequence()} last={self.last_clip_seq} "
                     f"auto={self.auto_var.get()} scan={self.scan_active}")
            if self.scan_active or self.craft_active:
                # 批量扫描 / 自动制图自己会复制；不要让自动监听重复查价。
                self.last_clip_seq = clipboard_sequence()
            elif self.auto_var.get():
                seq = clipboard_sequence()
                if seq and seq != self.last_clip_seq:
                    self.last_clip_seq = seq
                    text = read_clipboard_text()
                    _log(f"clipboard changed seq={seq} len={len(text) if text else 0} waystone={wa.looks_like_waystone(text or '')}")
                    if text:
                        if wa.looks_like_waystone(text):
                            self._start_lookup(text, get_cursor_pos(), source="Ctrl+C")
                        else:
                            self.status_var.set("剪贴板变了，但不是换界石文本，已忽略。")
        except Exception as exc:  # never kill the polling loop
            _log(f"clipboard poll error: {exc!r}")
            self.status_var.set(f"读取剪贴板出错：{exc}")
        finally:
            self.root.after(POLL_MS, self._poll_clipboard)

    def manual_lookup(self) -> None:
        if self.craft_active:
            self.status_var.set(
                f"自动制图进行中。先按 {self.hotkey_bindings['craft']} 停止，再单图重查。")
            return
        if self.scan_active:
            self.status_var.set(
                f"批量扫描进行中。先按 {self.hotkey_bindings['clear']} / 停止扫描，再按 {self.hotkey_bindings['query']} 单图重查。")
            return
        text = read_clipboard_text()
        self.last_clip_seq = clipboard_sequence()
        if not text:
            self.status_var.set("剪贴板里没有文本。先在游戏里按 Ctrl+C 复制换界石。")
            return
        if not wa.looks_like_waystone(text):
            self.status_var.set("剪贴板内容不是换界石（要有 Waystone / 换界石 的信息）。")
            return
        self._start_lookup(text, get_cursor_pos(), source=self.hotkey_bindings["query"], force=True)

    # ---- lookup orchestration ---------------------------------------------
    @staticmethod
    def _stats_key(st: wa.WaystoneStats, mod_filter: str = "auto") -> tuple:
        def r(v: float | None) -> float | None:
            return None if v is None else round(v, 2)
        # revives is not part of the Trade2 query, so it is not part of the cache key.
        return (st.tier, st.mod_count, r(st.pack_size),
                r(st.monster_effectiveness), r(st.item_rarity),
                r(st.drop_chance), r(st.monster_rarity), mod_filter)

    def _remember_lookup_wait(self, rid: int, message: str) -> bool:
        """Keep the real throttle message alive even after other lookups queue."""
        match = _LOOKUP_WAIT_SECONDS.search(message)
        if match is None:
            return False
        seconds = max(0, int(match.group(1)))
        cooldown = any(word in message for word in ("429", "冷却", "已暂停排队"))
        base = message
        if not cooldown:
            base = re.sub(r"[，,]?\s*约\s*\d+\s*秒后继续[…\.。]*\s*$", "", message).rstrip()
        self._lookup_wait = {
            "rid": int(rid),
            "until": time.monotonic() + seconds,
            "kind": "cooldown" if cooldown else "quota",
            "message": message,
            "base": base,
        }
        self._lookup_wait_last_text = ""
        return True

    def _clear_lookup_wait(self) -> None:
        self._lookup_wait = None
        self._lookup_wait_last_text = ""

    def _lookup_wait_text(self, wait: dict[str, Any], remaining: int) -> str:
        queued = len(self.active_lookups)
        suffix = f"队列还有 {queued} 张候选待查。"
        if wait.get("kind") == "cooldown":
            if remaining <= 0:
                return "服务器限流（HTTP 429）：冷却时间已到，正在自动重试搜索；" + suffix
            retry_at = (datetime.datetime.now()
                        + datetime.timedelta(seconds=remaining)).strftime("%H:%M:%S")
            return (f"服务器限流（HTTP 429）：约还需 {remaining} 秒自动重试搜索"
                    f"（预计 {retry_at}）；" + suffix)
        base = str(wait.get("base") or "搜索配额等待")
        if remaining <= 0:
            return base + "；正在继续搜索；" + suffix
        return base + f"；约还需 {remaining} 秒；" + suffix

    def _render_lookup_wait(self, *, force: bool = False) -> bool:
        wait = self._lookup_wait
        if wait is None:
            return False
        remaining = max(0, math.ceil(float(wait["until"]) - time.monotonic()))
        text = self._lookup_wait_text(wait, remaining)
        if (not force and self.result_var.get() == "查价等待中…"
                and text == self._lookup_wait_last_text):
            return True
        self._lookup_wait_last_text = text
        self.result_var.set("查价等待中…")
        self.result_detail_var.set(text[:400])
        return True

    def _show_lookup_wait_after_batch(self, *, batch_done: str = "本包已制完") -> None:
        """After a craft pack or backpack scan keep queue/throttle status visible."""
        if self._render_lookup_wait(force=True):
            return
        queued = len(self.active_lookups)
        if queued > 0:
            self.result_var.set("查价中…")
            self.result_detail_var.set(
                f"{batch_done}；仍有 {queued} 张候选在排队/查价，价格会逐张更新。")

    def _submit_or_cached(self, stats: wa.WaystoneStats, marker: Any, *,
                          force: bool = False, source: str = "",
                          job_extra: dict[str, Any] | None = None) -> tuple[str, Any] | None:
        # Prefiltering is local; price queries always use the item's own
        # numeric filters (auto mod count = min, never an exact override).
        mod_filter = "auto"
        key = self._stats_key(stats, mod_filter)
        now = time.time()
        cached = self.cache.get(key)
        if not force and cached is not None and now - cached[0] < CACHE_TTL:
            res = cached[1]
            if marker is not None and marker.alive:
                marker.set_result(res)
            self._show_result(res)
            self.status_var.set(f"{source}：使用 {int(now - cached[0])} 秒前的缓存结果。")
            try:
                self.history.record_result(res, source=source, from_cache=True)
            except Exception as exc:
                _log(f"history write failed: {exc}")
            return ("cached", res)
        if self._lookup_wait is None:
            self.result_var.set("查价中…")
            self.result_detail_var.set(
                "地图等级精确、其余最小值筛选 · "
                f"已排队（待查 {len(self.active_lookups) + 1} 个）")
        self.status_var.set(f"{source}：正在查价…")
        self.next_rid += 1
        rid = self.next_rid
        self.active_lookups[rid] = marker
        self.active_jobs[rid] = {"stats": stats, "source": source, "mod_filter": mod_filter}
        if job_extra:
            self.active_jobs[rid].update(job_extra)
        if self._lookup_wait is not None:
            # Continue showing why the queue is paused instead of replacing it
            # with generic "已排队" for every next map in the pack.
            self._render_lookup_wait(force=True)
        _log(f"lookup submitted rid={rid} source={source!r} "
             f"tier={stats.tier} mods={stats.mod_count} pack={stats.pack_size} "
             f"eff={stats.monster_effectiveness} iir={stats.item_rarity} "
             f"bonus={stats.drop_chance} mrarity={stats.monster_rarity} revives={stats.revives}")
        self.worker.submit(rid, stats, mod_filter)
        return ("queued", rid)

    def _start_lookup(self, text: str, anchor: tuple[int, int], *, source: str, force: bool = False) -> None:
        try:
            stats = wa.parse_waystone_text(text)
        except wa.WaystoneParseError as exc:
            self.status_var.set(f"解析失败：{exc}")
            return
        self.last_stats = stats
        _log(f"parsed {stats.as_dict()}")
        self._show_stats(stats)

        # Any lookup whose cursor is over a scanned cell refreshes that cell's
        # compact badge in place.  The old standalone card has been removed;
        # when there is no badge (e.g. after 清除), only the main window shows
        # the result.
        compact = self._compact_marker_at(anchor)
        if compact is not None:
            compact.set_pending()
            marker: Any = compact
            _log(f"refresh compact marker anchor={anchor} center={compact.cell_center}")
        else:
            marker = None
        self._submit_or_cached(stats, marker, force=force, source=source)

    def _show_stats(self, st: wa.WaystoneStats) -> None:
        self.field_vars["tier"].set(str(st.tier))
        if st.mod_count is None:
            self.field_vars["mod_count"].set("—")
            self.mod_note.set("词条数未识别，不参与筛选。")
        elif st.mod_count_is_exact:
            self.field_vars["mod_count"].set(str(st.mod_count))
            self.mod_note.set("")
        else:
            self.field_vars["mod_count"].set(str(st.mod_count))
            self.mod_note.set("词条数为估算值。")
        self.field_vars["effectiveness"].set(compact_pct(st.monster_effectiveness))
        self.field_vars["pack_size"].set(compact_pct(st.pack_size))
        self.field_vars["rarity"].set(compact_pct(st.item_rarity))
        self.field_vars["drop_chance"].set(compact_pct(st.drop_chance))
        self.field_vars["monster_rarity"].set(compact_pct(st.monster_rarity))

    def _toggle_prefilter_count(self, count: int) -> None:
        if count not in (6, 7, 8):
            return
        if count in self.prefilter_counts:
            self.prefilter_counts.remove(count)
        else:
            self.prefilter_counts.add(count)
        for key, button in self.prefilter_buttons.items():
            try:
                button.set_kind("primary" if key in self.prefilter_counts else "secondary")
            except tk.TclError:
                pass
        selected = "、".join(f"{n}词" for n in sorted(self.prefilter_counts))
        if selected:
            warning = ("；注意：关闭 6词补漏 会在历史回测里漏掉 12/54 条 ≥5C 的 6 词图。"
                       if 6 not in self.prefilter_counts else "。")
            self.status_var.set(
                f"本地预筛：词数 {selected} + 历史高召回规则；命中才查价，未命中不调用 Trade2。"
                f" 下一次批量扫描生效{warning}")
        else:
            self.status_var.set("本地预筛：未选任何词条数，批量扫描不会自动查价（手动重查仍可直接查）。")

    def _prefilter_decision(self, stats: wa.WaystoneStats) -> wp.PrefilterDecision:
        return wp.classify(stats, self.prefilter_counts,
                           self.custom_prefilter_patterns)

    # ---- prefilter regex dialog -------------------------------------------
    def _open_prefilter_regex_dialog(self) -> None:
        try:
            if (self._prefilter_regex_window is not None
                    and self._prefilter_regex_window.winfo_exists()):
                self._prefilter_regex_window.deiconify()
                self._prefilter_regex_window.lift()
                return
        except tk.TclError:
            self._prefilter_regex_window = None
        s = self._ui_scale
        px = lambda v: int(round(v * s))  # noqa: E731
        win = tk.Toplevel(self.root)
        self._prefilter_regex_window = win
        self._apply_dialog_icon(win)
        win.title("预筛正则 — 换界石悬浮查价")
        win.configure(bg=wui.BG)
        win.resizable(False, False)
        win.transient(self.root)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass

        def close_dialog() -> None:
            self._prefilter_regex_window = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", close_dialog)
        body = tk.Frame(win, bg=wui.BG)
        body.pack(fill="both", expand=True, padx=px(18), pady=px(14))
        tk.Label(body, text="预筛正则", bg=wui.BG, fg=wui.TEXT,
                 font=(wui.FONT_UI, 14, "bold")).pack(anchor="w")
        self._prefilter_regex_summary_var = tk.StringVar()
        self._update_prefilter_regex_summary()
        tk.Label(body, textvariable=self._prefilter_regex_summary_var, bg=wui.BG,
                 fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 9, "bold")).pack(
                     anchor="w", pady=(px(2), 0))
        tk.Label(body,
                 text="内置 v2.3 按解析出的数值判断（所有精确 8词图直接入选，T16+ 也直接入选），下面显示同一规则导出的等效正则（繁體中文原文）。"
                      "可复制后改造；自定义正则每行一条，用 Python re.search 匹配完整原文，命中即候选（不受词数开关限制）。",
                 bg=wui.BG, fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w",
                 justify="left", wraplength=px(560)).pack(
                     anchor="w", pady=(px(3), px(8)))
        builtin_head = tk.Frame(body, bg=wui.BG)
        builtin_head.pack(fill="x")
        tk.Label(builtin_head, text="正在使用的内置预筛正则（只读）", bg=wui.BG,
                 fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 10, "bold")).pack(side="left")
        self._prefilter_regex_copy_btn = wui.RoundedButton(
            builtin_head, "复制内置正则", self._copy_builtin_prefilter_regex,
            scale=s, kind="secondary", size="compact")
        self._prefilter_regex_copy_btn.pack(side="right")
        builtin_frame = tk.Frame(body, bg=wui.BORDER)
        builtin_frame.pack(fill="x", pady=(px(4), px(8)))
        self._prefilter_regex_text = tk.Text(
            builtin_frame, height=8, width=74, wrap="char",
            bg="#0F1925", fg=wui.TEXT_SOFT, insertbackground=wui.TEXT,
            relief="flat", bd=0, highlightthickness=0,
            font=(wui.FONT_MONO, 9), padx=px(6), pady=px(5))
        builtin_scroll = tk.Scrollbar(builtin_frame, orient="vertical",
                                      command=self._prefilter_regex_text.yview)
        self._prefilter_regex_text.configure(yscrollcommand=builtin_scroll.set)
        self._prefilter_regex_text.pack(side="left", fill="both", expand=True)
        builtin_scroll.pack(side="right", fill="y")
        self._prefilter_regex_text.insert("1.0", wp.builtin_regex())
        self._prefilter_regex_text.configure(state="disabled")

        tk.Label(body, text="我的附加正则（每行一条；空行忽略）", bg=wui.BG,
                 fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 10, "bold")).pack(anchor="w")
        custom_frame = tk.Frame(body, bg=wui.BORDER)
        custom_frame.pack(fill="x", pady=(px(4), px(6)))
        self._custom_prefilter_regex_text = tk.Text(
            custom_frame, height=4, width=74, wrap="char",
            bg="#0F1925", fg=wui.TEXT, insertbackground=wui.TEXT,
            relief="flat", bd=0, highlightthickness=0,
            font=(wui.FONT_MONO, 9), padx=px(6), pady=px(5))
        custom_scroll = tk.Scrollbar(custom_frame, orient="vertical",
                                     command=self._custom_prefilter_regex_text.yview)
        self._custom_prefilter_regex_text.configure(yscrollcommand=custom_scroll.set)
        self._custom_prefilter_regex_text.pack(side="left", fill="both", expand=True)
        custom_scroll.pack(side="right", fill="y")
        self._custom_prefilter_regex_text.insert(
            "1.0", "\n".join(self.custom_prefilter_patterns))
        self._prefilter_regex_status_var = tk.StringVar(value="")
        tk.Label(body, textvariable=self._prefilter_regex_status_var, bg=wui.BG,
                 fg=wui.WARNING,
                 font=(wui.FONT_UI, 9), anchor="w", justify="left",
                 wraplength=px(560)).pack(anchor="w")
        buttons = tk.Frame(body, bg=wui.BG)
        buttons.pack(fill="x", pady=(px(6), 0))
        wui.RoundedButton(buttons, "保存自定义正则", self._save_custom_prefilter_regexes,
                          scale=s, kind="primary").pack(side="left")
        wui.RoundedButton(buttons, "关闭", close_dialog, scale=s,
                          kind="secondary", size="compact").pack(
                              side="left", padx=(px(4), 0))

    def _update_prefilter_regex_summary(self) -> None:
        try:
            self._prefilter_regex_summary_var.set(
                f"当前生效：内置 v2.3 数值规则 + {len(self.custom_prefilter_patterns)} 条自定义正则")
        except (AttributeError, tk.TclError):
            pass

    def _copy_builtin_prefilter_regex(self) -> str:
        pattern = wp.builtin_regex()
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(pattern)
            self.root.update_idletasks()
            self._prefilter_regex_status_var.set(
                f"已复制内置正则（{len(pattern)} 字符）到剪贴板；自定义正则请在下方编辑后保存。")
        except (AttributeError, tk.TclError):
            try:
                self._prefilter_regex_status_var.set("复制失败：系统剪贴板不可用。")
            except (AttributeError, tk.TclError):
                pass
        return pattern

    def _save_custom_prefilter_regexes(self) -> bool:
        try:
            raw = self._custom_prefilter_regex_text.get("1.0", "end-1c")
        except (AttributeError, tk.TclError):
            return False
        patterns: list[str] = []
        errors: list[str] = []
        for lineno, line in enumerate(raw.splitlines(), 1):
            value = line.strip()
            if not value:
                continue
            try:
                re.compile(value)
            except re.error as exc:
                errors.append(f"第 {lineno} 行无效：{exc}")
                continue
            if value not in patterns:
                patterns.append(value)
        if errors:
            try:
                self._prefilter_regex_status_var.set("未保存：" + "；".join(errors[:2]))
            except (AttributeError, tk.TclError):
                pass
            return False
        try:
            wp.save_custom_patterns(self.prefilter_regex_path, patterns)
        except Exception as exc:
            try:
                self._prefilter_regex_status_var.set(f"保存失败：{exc}")
            except (AttributeError, tk.TclError):
                pass
            return False
        self.custom_prefilter_patterns = patterns
        self._update_prefilter_regex_summary()
        message = f"已保存 {len(patterns)} 条自定义预筛正则；之后的扫描会直接按原文匹配，命中即候选。"
        try:
            self._prefilter_regex_status_var.set(message)
            self.status_var.set(message)
        except (AttributeError, tk.TclError):
            pass
        _log(f"prefilter custom regexes saved: count={len(patterns)}")
        return True

    # ---- calibration guide viewer -----------------------------------------
    def _open_calibration_guide(self) -> None:
        """Show the annotated F5/F6/F7 instruction image in an in-app window."""
        try:
            if self._guide_window is not None and self._guide_window.winfo_exists():
                self._guide_window.deiconify()
                self._guide_window.lift()
                return
        except tk.TclError:
            self._guide_window = None
        path = calibration_guide_path()
        if not path.is_file():
            message = ("标定说明图缺失：请保留完整压缩包里的 assets/waystone-calibration-guide.png。")
            self.status_var.set(message)
            _log(f"calibration guide missing: {path}")
            return
        try:
            photo = tk.PhotoImage(file=str(path))
        except tk.TclError as exc:
            self.status_var.set(f"打不开标定说明图：{exc}")
            _log(f"calibration guide load failed: {exc}")
            return
        # On small screens fall back to a clean integer downsample so the whole
        # guide (including the F6 legend at the bottom) remains visible.
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        factor = 1
        while factor < 8 and (
                photo.width() + 64 > screen_w
                or photo.height() + 130 > screen_h):
            factor += 1
        if factor > 1:
            photo = photo.subsample(factor, factor)
        s = self._ui_scale
        px = lambda v: int(round(v * s))  # noqa: E731
        win = tk.Toplevel(self.root)
        self._guide_window = win
        self._guide_photo = photo
        self._apply_dialog_icon(win)
        win.title("标定说明 — 换界石悬浮查价")
        win.configure(bg=wui.BG)
        win.resizable(False, False)
        win.transient(self.root)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass

        def close_guide() -> None:
            self._guide_window = None
            self._guide_photo = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", close_guide)
        win.bind("<Escape>", lambda _e: close_guide())
        body = tk.Frame(win, bg=wui.BG)
        body.pack(padx=px(10), pady=px(8))
        image_border = tk.Frame(body, bg=wui.LOGIN_BORDER)
        image_border.pack()
        tk.Label(image_border, image=photo, bg=wui.BG, bd=0,
                 highlightthickness=0).pack(padx=1, pady=1)
        bottom = tk.Frame(body, bg=wui.BG)
        bottom.pack(fill="x", pady=(px(6), 0))
        tk.Label(bottom, text="点格子金色边框交点，不点图标中心。",
                 bg=wui.BG, fg=wui.MUTED, font=(wui.FONT_UI, 9)).pack(side="left")
        wui.RoundedButton(bottom, "关闭", close_guide, scale=s,
                          kind="secondary", size="compact").pack(side="right")
        win.update_idletasks()
        ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - ww) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - wh) // 2
        x = max(0, min(x, max(0, screen_w - ww)))
        y = max(0, min(y, max(0, screen_h - wh)))
        win.geometry(f"+{x}+{y}")
        _log("calibration guide opened")

    # ---- first-use help ----------------------------------------------------
    def _close_help_dialog(self) -> None:
        win = self._help_window
        self._help_window = None
        self._help_canvas = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _open_help_dialog(self) -> None:
        """Open the scrollable first-use guide with auto-crafting first."""
        try:
            existing = self._help_window
            if existing is not None and existing.winfo_exists():
                existing.deiconify()
                existing.lift()
                return
        except tk.TclError:
            self._help_window = None

        s = self._ui_scale
        px = lambda v: int(round(v * s))  # noqa: E731
        hk = self.hotkey_bindings
        win_w, panel_w = 660, 604
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        help_h = min(790, max(560, int(screen_h / s) - 70))
        win = tk.Toplevel(self.root)
        self._help_window = win
        self._apply_dialog_icon(win)
        win.title("使用说明 — 换界石悬浮查价")
        win.configure(bg=wui.BG)
        win.resizable(False, False)
        win.transient(self.root)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        win.protocol("WM_DELETE_WINDOW", self._close_help_dialog)
        win.bind("<Escape>", lambda _e: self._close_help_dialog())
        win.geometry(f"{px(win_w)}x{px(help_h)}")

        body = tk.Frame(win, bg=wui.BG)
        body.pack(fill="both", expand=True, padx=px(16), pady=px(12))
        tk.Label(body, text="使用说明", bg=wui.BG, fg=wui.TEXT,
                 font=(wui.FONT_UI, 15, "bold")).pack(anchor="w")
        tk.Label(
            body,
            text="第一次使用？先看下面「先看这里 · 30 秒版」；详细规则在后面，需要时再查。",
            bg=wui.BG, fg=wui.TEXT_SOFT, font=(wui.FONT_UI, 10),
            anchor="w", justify="left", wraplength=px(panel_w - 2)).pack(
                anchor="w", pady=(px(3), px(7)))

        scroll_wrap = tk.Frame(body, bg=wui.BG)
        scroll_wrap.pack(fill="both", expand=True)
        help_canvas = tk.Canvas(
            scroll_wrap, bg=wui.BG, highlightthickness=0, bd=0,
            width=px(panel_w), height=px(520))
        help_style = ttk.Style(win)
        try:
            help_style.theme_use("clam")
        except tk.TclError:
            pass
        help_style.configure(
            "Help.Vertical.TScrollbar", background=wui.SURFACE_ALT,
            troughcolor=wui.BG, bordercolor=wui.BG, lightcolor=wui.SURFACE_ALT,
            darkcolor=wui.SURFACE_ALT, arrowcolor=wui.MUTED, relief="flat",
            borderwidth=0, arrowsize=max(9, px(9)))
        help_scroll = ttk.Scrollbar(
            scroll_wrap, orient="vertical", command=help_canvas.yview,
            style="Help.Vertical.TScrollbar")
        help_canvas.configure(yscrollcommand=help_scroll.set)
        help_scroll.pack(side="right", fill="y")
        help_canvas.pack(side="left", fill="both", expand=True)
        self._help_canvas = help_canvas
        help_inner = tk.Frame(help_canvas, bg=wui.BG)
        help_canvas.create_window((0, 0), window=help_inner, anchor="nw",
                                  width=px(panel_w))
        help_inner.bind(
            "<Configure>",
            lambda _e: help_canvas.configure(scrollregion=help_canvas.bbox("all")))
        win.bind("<MouseWheel>", lambda e: help_canvas.yview_scroll(
            int(-1 * (e.delta / 120)), "units"))
        win.bind("<Next>", lambda _e: help_canvas.yview_scroll(1, "pages"))
        win.bind("<Prior>", lambda _e: help_canvas.yview_scroll(-1, "pages"))
        win.bind("<Home>", lambda _e: help_canvas.yview_moveto(0.0))
        win.bind("<End>", lambda _e: help_canvas.yview_moveto(1.0))

        # The guide is deliberately layered: a short "read this first" card
        # answers purpose / setup / start, while the reference details below
        # are only for when the user scrolls or needs a specific rule.
        sections: list[dict[str, Any]] = [
            {
                "kicker": "先看这里 · 30 秒版",
                "title": "这个工具能做什么",
                "accent": True,
                "blocks": [
                    ("lead", "把符合配方的换界石自动做成可出售的地图，并查参考价；也可以只扫描查价，不消耗通货。"),
                    ("p", f"1. 先标定：{hk['start']} / {hk['first_end']} / {hk['last_end']} 标地图范围；{hk['orb_alchemy']} / {hk['orb_exalt']} / {hk['orb_vaal']} 记录点金石、崇高石、瓦尔宝珠的位置。只需做一次。"),
                    ("p", f"2. 自动制图：按 {hk['craft']} 展开「自动制图并标价」→ 在窗口最下方勾选一次共用高风险确认（本次运行有效）→ 点「开始制图并标价」→ 切回游戏后不要动鼠标。再按 {hk['craft']} 停止。"),
                    ("p", f"3. 只查价：按 {hk['scan']} 扫描已有地图，不消耗通货、不改变物品。单张：鼠标指向地图按 Ctrl+C；按 {hk['query']} 重查。按 {hk['clear']} 停止/清除标记。"),
                    ("p", "T14 / T16 地图会用透明描边文字 + 同色高亮边框标出：T14 青色、T16 橙色；没通过预筛也会显示，方便挑出来放进仓库。"),
                    ("p", "精确识别为 7 词或 8 词的图会在格子右上角显示淡紫色「7词 / 8词」小标记：同样是透明背景 + 深色描边，不画边框、不移动上方 T14/T16 标签，也不占下方价格牌的位置。词数只是估算值时不打确定词数标记；7/8 词标记与预筛是否通过无关。"),
                    ("warn", "自动制图会真实消耗通货、改变物品，并可能违反 GGG 第三方工具政策导致封号。第一次请只放少量地图试跑。"),
                    ("note", "下面是可以按需再查的详细说明。"),
                ],
            },
            {
                "kicker": "详细说明 · 自动制图",
                "title": "配方与安全校验",
                "accent": False,
                "blocks": [
                    ("p", "• 普通 / 魔法图：点金石 → 崇高石 ×2 → 瓦尔宝珠。"),
                    ("p", "• 稀有图：词缀数不足 6 就用崇高石补到 6 词，再用瓦尔宝珠；已是 6 词则直接瓦尔宝珠。"),
                    ("p", "• 已腐化、非换界石、词缀数读不准或不符合规则的图会跳过，不消耗通货。繁中显示的「稀有度: 中」按普通图处理。"),
                    ("p", "每次使用通货后都会重新高级复制并校验：点金石后须为 4 词稀有图、每次崇高石后词缀数须 +1、瓦尔宝珠后须读到腐化。任何异常立即停止，不会补点第二次。"),
                    ("note", "通过本地预筛的成品才提交 Trade2 查价，未命中的只记录不查价；候选在后台排队，不阻塞下一张。价格牌是挂单参考（最低 10 条的低端 25% 分位），不保证成交。显示币种：只有本次取到的挂单样本全部原本以 D 标价、且算出的数值是整 D 时才写 D；非整 D 或混合币种改用 C（低于 1 C 仍用 E）。"),
                ],
            },
            {
                "kicker": "详细说明 · 存仓提示",
                "title": "T14 / T16 高亮",
                "accent": False,
                "blocks": [
                    ("lead", "扫描或制图识别到 T14 / T16 时，会在格子周围画同色高亮边框，并在格子上方显示青色 T14 或橙色 T16。文字和下方价格牌一样是透明背景 + 深色字体描边，只显示 T 阶，没有填充底框，也不挡鼠标点击。"),
                    ("p", f"是否通过预筛都会标，通过预筛的还会同时显示下方价格牌。按 {hk['clear']} /「清除」或开始新一轮时消失。T15 等其他阶级不会加这种标识，物品本身不会被改变。"),
                    ("p", "精确识别到 7/8 词时，在格子右上角另加淡紫色「7词 / 8词」小标记：不画边框，不移动 T14/T16 标签和下方价格牌的位置。词数只是估算值时不打确定词数标记；标记与是否通过预筛无关。8词图在「8词」开关开启时（默认开启）全部直接进候选，7词图仍照常按数值规则筛选。"),
                ],
            },
            {
                "kicker": "详细说明 · 收益统计",
                "title": "当前包与历史平均（每 60 张）",
                "accent": False,
                "blocks": [
                    ("lead", "「收益统计」显示最近一包的预估收益、净收益，以及已完成整轮的历史平均；金额同时显示 C 和 D（按 poe.ninja 当前 1D 的 C 价换算）。"),
                    ("p", "收益（预估销售额）= 通过预筛的 Trade2 建议价 + 未通过预筛的阶级补价。默认 T14 不计价、T15 按 2D/60 张、T16 按 2C/张。查价失败、配额等待放弃、仍待查、无匹配等未定价张不猜价，也不按0计入收益。"),
                    ("p", "净收益 = 收益 − 通货成本（实际用掉的点金石/崇高石/瓦尔宝珠按 poe.ninja 折算）− 每包图收购成本（每包 60 张，按本轮成功制作张数 ÷ 60 分摊，默认 0）。"),
                    ("p", "点「修改收益规则」可以填 T14/T15/T16 的数值和每包图收购成本（C / D 可选），保存后立即重算并保留。历史平均只计「完整轮次」：已结束且有完成品，并且每一张已完成图都有可用估值——Trade2 建议价或预筛未过时的阶级补价。只要有一张已完成图处于待查、查价失败(含配额放弃)、无匹配或无法套用补价，整轮标为查价不完整并从历史平均剔除，避免把缺失收入按0计成亏损。完整轮次仍包括手动停止或出错前已做好的图，按累计净收益 ÷ 成品张数 × 60；未完成的那一张不计入成品张数，但已经花掉的通货仍计入成本。当前包遇到不完整时会明确显示「未定价 N 张／不计入历史统计」，仍可展开看已计价销售额与实际成本。后续迟到的成功查价会把该张补回；整轮齐全后自动重新计入。不含交易税、上架时间和未售出的风险。"),
                ],
            },
            {
                "kicker": "详细说明 · 其他功能",
                "title": "只读扫描、单图、范围与保存",
                "accent": False,
                "blocks": [
                    ("p", f"• 只查价：在主窗口最下方勾选共用高风险确认，再展开「背包批量扫描」，按 {hk['scan']} 或点「开始扫描」。程序逐格移动鼠标并发送 Ctrl+Alt+C，只对本地预筛命中的候选查价。按 {hk['clear']} /「清除」停止并清掉悬浮标记。"),
                    ("p", "• 单图查价：鼠标指向换界石按 Ctrl+C，主窗口会显示 Trade2 建议挂单价；按 F8 可重查当前剪贴板。"),
                    ("p", "• 预筛：展开「换界石属性」可切换 6 / 7 / 8 词开关，也可以设置自定义正则。所有按键都能在「设置」里修改。"),
                    ("p", "• 范围与保存：「当前选取范围」会显示实际格数。完整背包是 5 行 × 12 列 = 60 格，可用「选择完整背包」一键恢复。范围、间距、完整背包预设和三种通货位置会自动保存；显示器分辨率或缩放改变后需要重标。"),
                    ("note", f"默认热键：{hk['orb_alchemy']} / {hk['orb_exalt']} / {hk['orb_vaal']} 通货位置 · {hk['craft']} 制图启停 · {hk['start']} / {hk['first_end']} / {hk['last_end']} 标范围 · {hk['pitch']} 标间距 · {hk['scan']} 扫描启停 · {hk['query']} 重查 · {hk['clear']} 停止/清除。"),
                ],
            },
            {
                "kicker": "详细说明 · 常见问题",
                "title": "遇到情况先看这里",
                "accent": False,
                "blocks": [
                    ("p", "• 地图停在 6 词、还没显示腐化：程序已经点过瓦尔宝珠，正在等待物品属性刷新并确认。不要手动重复点通货；现在 Ctrl+Alt+C 若没被游戏接收，会每 0.16 秒只读重试复制，不再空等约 1.3 秒。"),
                    ("p", "• 地图被跳过、没花通货：已腐化、非换界石、词缀数读不准或不符合配方，原因会写在底部状态或日志。"),
                    ("p", "• 开始前报错：检查游戏是否在前台、三种通货是否放对、格子范围是否完整、风险确认是否勾选。"),
                    ("p", "• 查价一直显示等待：Trade2 有搜索/取价限流，所有查价共用一个后台队列；等待是正常的，制图不会被查价阻塞。登录后额度可能更高但不会免限流。"),
                ],
            },
        ]

        inner_w = panel_w - 32
        # Leave a little extra room for high-DPI font-metric rounding.
        wrap_width = px(inner_w - 44)
        f_kicker = tkfont.Font(root=win, family=wui.FONT_UI, size=8, weight="bold")
        f_title = tkfont.Font(root=win, family=wui.FONT_UI, size=12, weight="bold")
        f_title_small = tkfont.Font(root=win, family=wui.FONT_UI, size=11, weight="bold")
        f_head = tkfont.Font(root=win, family=wui.FONT_UI, size=10, weight="bold")
        f_lead = tkfont.Font(root=win, family=wui.FONT_UI, size=10)
        f_body = tkfont.Font(root=win, family=wui.FONT_UI, size=9)
        f_note = tkfont.Font(root=win, family=wui.FONT_UI, size=8)
        closing = set("，。；：、！？）】」》….,;:!?)")

        def wrapped(text: str, font: tkfont.Font) -> str:
            """Wrap at words/punctuation without splitting hotkeys like F11."""
            tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9_./+×−-]*|[ \t]+|.", text)
            lines: list[str] = []
            current = ""
            for token in tokens:
                if token.isspace():
                    if current and font.measure((current + token).rstrip()) <= wrap_width:
                        current += token
                    elif current:
                        lines.append(current.rstrip())
                        current = ""
                    continue
                trial = (current + token).rstrip()
                if font.measure(trial) <= wrap_width:
                    current += token
                elif token[0] in closing and current:
                    current += token  # hanging punctuation stays with its phrase
                else:
                    if current.strip():
                        lines.append(current.rstrip())
                    current = token
            if current.strip():
                lines.append(current.rstrip())
            return "\n".join(lines)

        for index, section in enumerate(sections):
            accent = bool(section["accent"])
            fill = wui.HERO if accent else wui.SURFACE
            border = "#5B4D32" if accent else wui.BORDER
            panel = wui.RoundedPanel(
                help_inner, width=panel_w, scale=s, radius=14, fill=fill,
                border=border, pad_x=16, pad_y=10)
            panel.pack(fill="x", pady=(0, px(9)))
            pbody = panel.body
            tk.Label(pbody, text=wrapped(str(section["kicker"]), f_kicker), bg=fill,
                     fg=wui.GOLD if accent else wui.BLUE,
                     font=f_kicker, anchor="w", justify="left").pack(anchor="w")
            title_font = f_title if accent else f_title_small
            tk.Label(
                pbody, text=wrapped(str(section["title"]), title_font), bg=fill,
                fg=wui.TEXT if accent else wui.TEXT_SOFT,
                font=title_font, anchor="w", justify="left").pack(
                    anchor="w", pady=(px(2), 0))
            for kind, text in section["blocks"]:
                if text.startswith("• "):
                    text = text[2:]
                if kind == "h":
                    tk.Label(pbody, text=wrapped(text, f_head), bg=fill,
                             fg=wui.GOLD if accent else wui.BLUE,
                             font=f_head, anchor="w", justify="left").pack(
                                 anchor="w", pady=(px(7), px(1)))
                elif kind == "lead":
                    tk.Label(pbody, text=wrapped(text, f_lead), bg=fill,
                             fg=wui.TEXT_SOFT, font=f_lead, anchor="w",
                             justify="left").pack(
                                 anchor="w", pady=(px(4), px(2)))
                elif kind == "warn":
                    tk.Label(pbody, text=wrapped(text, f_head), bg=fill,
                             fg=wui.GOLD, font=f_head, anchor="w",
                             justify="left").pack(
                                 anchor="w", pady=(px(7), px(1)))
                elif kind == "note":
                    tk.Label(pbody, text=wrapped(text, f_note), bg=fill,
                             fg=wui.MUTED, font=f_note, anchor="w",
                             justify="left").pack(
                                 anchor="w", pady=(px(3), 0))
                else:
                    tk.Label(pbody, text=wrapped(text, f_body), bg=fill,
                             fg=wui.TEXT_SOFT, font=f_body, anchor="w",
                             justify="left").pack(
                                 anchor="w", pady=(px(2), 0))
            panel.refresh_height()

        footer = tk.Frame(body, bg=wui.BG)
        footer.pack(fill="x", pady=(px(7), 0))

        def use_craft() -> None:
            self._close_help_dialog()
            self._open_craft_section()

        self._help_craft_btn = wui.RoundedButton(
            footer, "打开自动制图并标价", use_craft, scale=s, kind="primary")
        self._help_craft_btn.pack(side="left")
        self._help_close_btn = wui.RoundedButton(
            footer, "关闭", self._close_help_dialog, scale=s, kind="secondary",
            size="compact")
        self._help_close_btn.pack(side="right")
        tk.Label(footer, text="滚轮 / PageUp / PageDown 可查看更多",
                 bg=wui.BG, fg=wui.MUTED, font=(wui.FONT_UI, 8)).pack(
                     side="right", padx=(px(4), px(8)))

        win.update_idletasks()
        help_canvas.configure(scrollregion=help_canvas.bbox("all"))
        help_canvas.yview_moveto(0.0)
        x = self.root.winfo_rootx() + self.root.winfo_width() + px(12)
        y = self.root.winfo_rooty()
        ww, wh = px(win_w), px(help_h)
        if x + ww > screen_w - 12:
            x = max(12, (screen_w - ww) // 2)
        if y + wh > screen_h - 12:
            y = max(12, screen_h - wh - 40)
        win.geometry(f"+{int(x)}+{int(y)}")
        _log("help opened")

    # ---- backpack batch scanning -------------------------------------------
    def _save_calibration(self) -> bool:
        """Persist the current selection; remember a 5×12 full-bag preset."""
        if (self.scan_point_start is None or self.scan_point_first_end is None
                or self.scan_point_last_end is None):
            return False
        pitch_text = self.scan_pitch_var.get().strip()
        pitch = self._get_scan_pitch()
        if pitch is None or not pitch_text:
            return False
        try:
            cells, cols, rows = winput.enumerate_cells(
                self.scan_point_start, self.scan_point_first_end,
                self.scan_point_last_end, pitch)
        except Exception:
            # Never overwrite the last good record with an inconsistent
            # in-progress calibration.
            return False
        orb_positions: dict[str, tuple[int, int]] | None = None
        raw_orbs = [self.craft_orbs.get(orb) for orb in wc.ORB_KEYS]
        if (all(value is not None for value in raw_orbs)
                and len(set(raw_orbs)) == len(wc.ORB_KEYS)):
            orb_positions = {
                orb: (int(pos[0]), int(pos[1]))
                for orb, pos in zip(wc.ORB_KEYS, raw_orbs) if pos is not None}
        points = {
            "start": self.scan_point_start,
            "first_end": self.scan_point_first_end,
            "last_end": self.scan_point_last_end,
        }
        last_rows = len(cells) - (cols - 1) * rows
        is_full = (cols == FULL_BACKPACK_COLS and rows == FULL_BACKPACK_ROWS
                   and last_rows == FULL_BACKPACK_ROWS
                   and len(cells) == FULL_BACKPACK_ROWS * FULL_BACKPACK_COLS)
        if is_full:
            # Only an actual full 5×12 calibration updates the reusable preset.
            self.full_backpack = {
                "pitch": pitch_text,
                "scan_points": {key: (int(pos[0]), int(pos[1]))
                                for key, pos in points.items()},
            }
        ok = wcal.save_calibration(
            self.calibration_path, pitch=pitch_text,
            scan_points=points,
            orb_positions=orb_positions, display=screen_metrics(),
            ui_scale=self._ui_scale, full_backpack=self.full_backpack)
        if ok:
            _log(f"calibration saved: cols={cols} rows={rows} "
                 f"cells={len(cells)} pitch={pitch_text} orbs={orb_positions is not None}")
        return ok

    def _restore_calibration(self) -> bool:
        """Load the last selection and remembered full-bag preset if display matches."""
        data = wcal.load_calibration(self.calibration_path)
        if not data:
            return False
        saved_display = data.get("display")
        saved_scale = data.get("ui_scale")
        same_display = (saved_display is None
                        or tuple(saved_display) == tuple(screen_metrics()))
        same_scale = (saved_scale is None
                      or abs(float(saved_scale) - float(self._ui_scale)) <= 0.02)
        if not same_display or not same_scale:
            message = ("上次标定已忽略：显示器分辨率或 Windows 显示缩放与保存时不同，"
                       "请重新标定。")
            self.scan_status_var.set(message)
            self.status_var.set(message)
            _log("calibration ignored: display/ui_scale changed "
                 f"saved_display={saved_display} now={list(screen_metrics())} "
                 f"saved_scale={saved_scale} now={self._ui_scale:.3f}")
            return False
        saved_full = data.get("full_backpack")
        if isinstance(saved_full, dict):
            self.full_backpack = {
                "pitch": str(saved_full["pitch"]),
                "scan_points": {
                    key: tuple(saved_full["scan_points"][key])
                    for key in ("start", "first_end", "last_end")},
            }
        restored: list[str] = []
        if "pitch" in data:
            self.scan_pitch_var.set(str(data["pitch"]))
            restored.append(f"格子间距 {data['pitch']} px")
        points = data.get("scan_points") or {}
        if points:
            self.scan_point_start = tuple(points["start"])
            self.scan_point_first_end = tuple(points["first_end"])
            self.scan_point_last_end = tuple(points["last_end"])
            self.scan_start_var.set(
                f"({self.scan_point_start[0]}, {self.scan_point_start[1]})")
            self.scan_end_var.set(
                f"({self.scan_point_first_end[0]}, {self.scan_point_first_end[1]})")
            self.scan_last_end_var.set(
                f"({self.scan_point_last_end[0]}, {self.scan_point_last_end[1]})")
            restored.append("选取范围三点")
        orbs = data.get("orb_positions") or {}
        if orbs:
            for orb in wc.ORB_KEYS:
                pos = tuple(orbs[orb])
                self.craft_orbs[orb] = pos
                self.craft_position_vars[orb].set(f"({pos[0]}, {pos[1]})")
            restored.append("三种通货位置")
        if not restored:
            return False
        if points:
            self._update_scan_shape()
            self._set_scan_badge("已标定 3/3", "success")
            # Upgrade records written before the full-backpack preset existed:
            # a current 5×12 selection becomes the remembered full bag.
            if self.full_backpack is None and self.scan_selection_var.get().startswith("整个背包"):
                self._save_calibration()
        selection_is_full = bool(
            points and self.scan_selection_var.get().startswith("整个背包"))
        if points and orbs and selection_is_full:
            message = "已恢复上次选择：整个背包与三种通货位置，无需重新标定。"
        elif points and orbs:
            message = "已恢复上次选取范围与三种通货位置，无需重新标定。"
        elif points:
            message = ("已恢复上次选择：整个背包，无需重新标定。" if selection_is_full
                       else "已恢复上次选取范围，无需重新标定。")
        elif orbs:
            message = "已恢复上次标定：三种通货位置，无需重新标定。"
        else:
            message = "已恢复上次标定：" + "、".join(restored) + "。"
        self.scan_status_var.set(message)
        self.status_var.set(message)
        if orbs and points:
            self.craft_status_var.set("已恢复上次选择与三种通货位置，可直接开始。")
        elif points:
            self.craft_status_var.set("已恢复上次选取范围；还需记录三种通货位置。")
        _log(f"calibration restored: {','.join(restored)} "
             f"saved_at={data.get('saved_at', '')}")
        self._sync_craft_controls()
        return True

    def _get_scan_pitch(self) -> float | None:
        try:
            p = float(self.scan_pitch_var.get().strip())
        except Exception:
            return None
        return p if 5.0 < p < 500.0 else None

    def _sync_pitch_cal_button(self) -> None:
        try:
            active = self._pitch_measure_armed or self._pitch_measure_first is not None
            self.pitch_cal_btn.set_text(
                "取消标定" if active else "标定间距",
                hint="" if active else self.hotkey_bindings["pitch"])
        except (AttributeError, tk.TclError):
            pass

    def _cancel_pitch_calibration(self, *, notify: bool = True) -> None:
        was_active = self._pitch_measure_armed or self._pitch_measure_first is not None
        self._pitch_measure_first = None
        self._pitch_measure_armed = False
        self._sync_pitch_cal_button()
        if was_active and notify:
            self.scan_status_var.set(
                f"已取消间距标定，当前间距 {self.scan_pitch_var.get()} px。")

    def _toggle_pitch_calibration(self) -> None:
        """Enter/leave two-point spacing measurement from the scan button."""
        if self._pitch_measure_armed or self._pitch_measure_first is not None:
            self._cancel_pitch_calibration()
            return
        if self.scan_active:
            self.scan_status_var.set("扫描进行中：请先停止扫描，再标定格间距。")
            return
        key = self.hotkey_bindings["pitch"]
        self._pitch_measure_armed = True
        self._pitch_measure_first = None
        self._sync_pitch_cal_button()
        self.scan_status_var.set(
            f"标定格间距：把鼠标放到任一格内的任意位置，按 {key} 记第 1 点；"
            f"移到紧邻格（右或下）的同一位置，再按 {key} 记第 2 点。"
            "点「取消标定」可退出。")

    def _capture_pitch_hotkey(self) -> None:
        if self.scan_active:
            self.scan_status_var.set("扫描进行中：请先停止扫描，再标定格间距。")
            return
        if not self.craft_active:
            self._show_section("scan")
        key = self.hotkey_bindings["pitch"]
        if self._pitch_measure_first is None:
            first = get_cursor_pos()
            self._pitch_measure_first = first
            self._pitch_measure_armed = True
            self._sync_pitch_cal_button()
            self.scan_status_var.set(
                f"间距第 1 点已记录：({first[0]}, {first[1]})。"
                f"请移到紧邻格（右或下）的同一位置，再按 {key} 记第 2 点；"
                "点「取消标定」可退出。")
            return
        self._complete_pitch_measurement(self._pitch_measure_first, get_cursor_pos())

    def _complete_pitch_measurement(self, first: tuple[int, int],
                                    second: tuple[int, int]) -> bool:
        try:
            pitch = winput.measure_grid_pitch(first, second)
        except ValueError as exc:
            self.scan_status_var.set(
                f"间距标定未完成：{exc} 第 1 点仍保留；"
                f"请重按 {self.hotkey_bindings['pitch']} 记第 2 点，或点「取消标定」。")
            return False
        self.scan_pitch_var.set(str(pitch))
        self._pitch_measure_first = None
        self._pitch_measure_armed = False
        self._sync_pitch_cal_button()
        self._scan_geometry_changed()
        points_ready = (self.scan_point_start is not None
                        and self.scan_point_first_end is not None
                        and self.scan_point_last_end is not None)
        if points_ready:
            self.scan_status_var.set(
                f"格子间距已标定为 {pitch} px；当前范围：{self.scan_shape_var.get()}。")
        else:
            self.scan_status_var.set(
                f"格子间距已标定为 {pitch} px。接着按 "
                f"{self.hotkey_bindings['start']} / {self.hotkey_bindings['first_end']} / "
                f"{self.hotkey_bindings['last_end']} 标定三个边框角。")
        self.status_var.set(f"格子间距已标定为 {pitch} px。")
        _log(f"pitch calibrated: p1={first} p2={second} pitch={pitch}")
        if self._save_calibration() and points_ready:
            self.scan_status_var.set(self.scan_status_var.get() + " 已保存。")
            self.status_var.set("当前选取范围已保存，下次启动自动恢复。")
        return True

    def _update_scan_shape(self) -> None:
        if (self.scan_point_start is None or self.scan_point_first_end is None
                or self.scan_point_last_end is None):
            self.scan_shape_var.set("等待三点标定")
            self.scan_selection_var.set("未标定")
            return
        p = self._get_scan_pitch()
        if p is None:
            self.scan_shape_var.set("格子间距无效（5–500 px）")
            self.scan_selection_var.set("未选择（间距无效）")
            return
        try:
            cells, cols, rows = winput.enumerate_cells(
                self.scan_point_start, self.scan_point_first_end,
                self.scan_point_last_end, p)
            total = len(cells)
            last_rows = total - (cols - 1) * rows
            if last_rows == rows:
                self.scan_shape_var.set(f"将扫 {cols} 列 × {rows} 行 = {total} 格")
            else:
                self.scan_shape_var.set(
                    f"将扫 {cols}列{total}格（前{cols - 1}列{rows}行，末列{last_rows}行）")
            if (cols == FULL_BACKPACK_COLS and rows == FULL_BACKPACK_ROWS
                    and last_rows == FULL_BACKPACK_ROWS
                    and total == FULL_BACKPACK_ROWS * FULL_BACKPACK_COLS):
                self.scan_selection_var.set(
                    f"整个背包 · {FULL_BACKPACK_ROWS} 行 × {FULL_BACKPACK_COLS} 列 = {total} 格")
            elif last_rows == rows:
                self.scan_selection_var.set(f"自选范围 · {cols} 列 × {rows} 行 = {total} 格")
            else:
                self.scan_selection_var.set(
                    f"自选范围 · {cols} 列 {total} 格（前{cols - 1}列{rows}行，末列{last_rows}行）")
        except Exception as exc:
            self.scan_shape_var.set(f"范围错误：{exc}")
            self.scan_selection_var.set("未选择（范围无效）")

    def _fit_scan_shape_wrap(self, event: Any = None) -> None:
        """Keep the right-aligned scan summary inside the remaining row width."""
        try:
            width = int(event.width) if event is not None else self.scan_shape_label.winfo_width()
            if width < 20:
                return
            target = max(60, width - 2)
            current = int(str(self.scan_shape_label.cget("wraplength")))
            if abs(current - target) > 1:
                self.scan_shape_label.configure(wraplength=target)
        except (AttributeError, tk.TclError, TypeError, ValueError):
            pass

    def _fit_scan_selection_wrap(self, event: Any = None) -> None:
        """Fit the dynamic selection description beside the preset button."""
        try:
            width = int(event.width) if event is not None else self.scan_selection_label.winfo_width()
            if width < 20:
                return
            target = max(60, width - 2)
            current = int(str(self.scan_selection_label.cget("wraplength")))
            if abs(current - target) > 1:
                self.scan_selection_label.configure(wraplength=target)
        except (AttributeError, tk.TclError, TypeError, ValueError):
            pass

    def _select_full_backpack(self, *, from_craft: bool = False) -> None:
        """Restore the saved 5×12 full-backpack preset for this display setup."""
        def report(message: str) -> None:
            self.scan_status_var.set(message)
            if from_craft:
                self.craft_status_var.set(message)

        if self.scan_active or self.craft_active:
            message = "扫描或自动制图进行中，请先停止后再切换选取范围。"
            report(message)
            self.status_var.set(message)
            return
        preset = self.full_backpack
        if not isinstance(preset, dict):
            message = ("还没有保存的完整背包：请先把整个背包（5 行 × 12 列 = 60 格）"
                       "用 F5/F6/F7/F9 标定一次。")
            report(message)
            self.status_var.set(message)
            return
        try:
            points = preset["scan_points"]
            start = (int(points["start"][0]), int(points["start"][1]))
            first_end = (int(points["first_end"][0]), int(points["first_end"][1]))
            last_end = (int(points["last_end"][0]), int(points["last_end"][1]))
            pitch_text = str(preset["pitch"])
            pitch = float(pitch_text)
            cells, cols, rows = winput.enumerate_cells(start, first_end, last_end, pitch)
            last_rows = len(cells) - (cols - 1) * rows
            if not (cols == FULL_BACKPACK_COLS and rows == FULL_BACKPACK_ROWS
                    and last_rows == FULL_BACKPACK_ROWS
                    and len(cells) == FULL_BACKPACK_ROWS * FULL_BACKPACK_COLS):
                raise ValueError("保存的范围不是 5 行 × 12 列完整背包")
        except Exception as exc:
            message = f"保存的完整背包标定无效（{exc}），请重新标定一次。"
            report(message)
            self.status_var.set(message)
            return
        if self._pitch_measure_armed or self._pitch_measure_first is not None:
            self._cancel_pitch_calibration(notify=False)
        self._craft_outcome_badge = None
        self.scan_pitch_var.set(pitch_text)
        self.scan_point_start = start
        self.scan_point_first_end = first_end
        self.scan_point_last_end = last_end
        self.scan_start_var.set(f"({start[0]}, {start[1]})")
        self.scan_end_var.set(f"({first_end[0]}, {first_end[1]})")
        self.scan_last_end_var.set(f"({last_end[0]}, {last_end[1]})")
        self._hide_scan_preview()
        self._update_scan_shape()
        self._set_scan_badge("已标定 3/3", "success")
        self._sync_scan_controls()
        self._sync_craft_controls()
        self._save_calibration()
        message = (f"已选择保存的完整背包（{rows} 行 × {cols} 列 = {len(cells)} 格）。")
        report(message)
        self.status_var.set(message)
        _log(f"full backpack preset selected: cols={cols} rows={rows} cells={len(cells)} "
             f"pitch={pitch_text}")

    def _hide_scan_preview(self) -> None:
        if self.scan_preview is not None:
            self.scan_preview.destroy()
            self.scan_preview = None
        try:
            self.preview_btn.set_text("预览格子")
        except (AttributeError, tk.TclError):
            pass

    def _scan_geometry_changed(self) -> None:
        self._hide_scan_preview()
        self._update_scan_shape()
        self._save_calibration()
        self._craft_outcome_badge = None
        self._sync_craft_controls()

    def _toggle_scan_preview(self) -> None:
        if self.scan_preview is not None:
            self._hide_scan_preview()
            self.scan_status_var.set("已隐藏格子预览。")
            return
        if (self.scan_point_start is None or self.scan_point_first_end is None
                or self.scan_point_last_end is None):
            self.scan_status_var.set("请先完成三点标定，再预览格子中心。")
            return
        pitch = self._get_scan_pitch()
        if pitch is None:
            self.scan_status_var.set("格子间距无效（5–500 px）。")
            return
        try:
            cells, cols, rows = winput.enumerate_cells(
                self.scan_point_start, self.scan_point_first_end,
                self.scan_point_last_end, pitch)
            self.scan_preview = ScanPreviewOverlay(self, cells, pitch)
        except Exception as exc:
            self.scan_status_var.set(f"无法显示格子预览：{exc}")
            return
        try:
            self.preview_btn.set_text("隐藏预览")
        except (AttributeError, tk.TclError):
            pass
        self.scan_status_var.set(
            f"黄色十字 = app 将发送 Ctrl+Alt+C 的格子中心（{len(cells)} 格）；确认后再开始。")

    @staticmethod
    def _point_label(which: str) -> str:
        return {"start": "起点（左上角）", "first_end": "第一列终点（左下角）",
                "last_end": "最后列终点（右下角）"}.get(which, which)

    def _capture_start_hotkey(self) -> None:
        self._ui_serial += 1
        self._set_scan_point("start", get_cursor_pos())

    def _capture_first_end_hotkey(self) -> None:
        self._ui_serial += 1
        self._set_scan_point("first_end", get_cursor_pos())

    def _capture_last_end_hotkey(self) -> None:
        self._ui_serial += 1
        self._set_scan_point("last_end", get_cursor_pos())

    def _set_scan_point(self, which: str, point: tuple[int, int]) -> None:
        if self._pitch_measure_armed or self._pitch_measure_first is not None:
            self._cancel_pitch_calibration(notify=False)
        x, y = int(point[0]), int(point[1])
        if which == "start":
            self.scan_point_start = (x, y)
            self.scan_start_var.set(f"({x}, {y})")
        elif which == "first_end":
            self.scan_point_first_end = (x, y)
            self.scan_end_var.set(f"({x}, {y})")
        elif which == "last_end":
            self.scan_point_last_end = (x, y)
            self.scan_last_end_var.set(f"({x}, {y})")
        else:
            return
        self._craft_outcome_badge = None
        if not self.craft_active:
            self._show_section("scan")
        self._hide_scan_preview()
        self._update_scan_shape()
        count = sum(p is not None for p in (self.scan_point_start, self.scan_point_first_end,
                                            self.scan_point_last_end))
        if not self.scan_active:
            self._set_scan_badge(f"已标定 {count}/3", "success" if count == 3 else "accent")
        self._sync_scan_controls()
        self._sync_craft_controls()
        self.scan_status_var.set(f"{self._point_label(which)}已记录：({x},{y})")
        if self._save_calibration():
            self.scan_status_var.set(self.scan_status_var.get() + " 已保存。")
            self.status_var.set("当前选取范围已保存，下次启动自动恢复。")
        play_soft_chime()
        _log(f"scan point {which}=({x},{y})")

    def _start_scan_from_button(self) -> None:
        """Button: wait until the game is foreground, then start (no timed capture)."""
        if self.scan_active:
            return
        if not self.scan_confirm_var.get():
            self.scan_status_var.set("请先勾选风险确认（在窗口最下方，与自动制图共用）。")
            return
        if (self.scan_point_start is None or self.scan_point_first_end is None
                or self.scan_point_last_end is None):
            self.scan_status_var.set(
                f"请先按 {self.hotkey_bindings['start']} / {self.hotkey_bindings['first_end']} / {self.hotkey_bindings['last_end']} 设置三个点。")
            return
        self._ui_serial += 1
        token = self._ui_serial
        deadline = time.monotonic() + 10.0
        self.scan_status_var.set("请切回游戏窗口；游戏进入前台后自动开始。")

        def wait_for_game() -> None:
            if token != self._ui_serial:
                return
            if winput.is_game_foreground():
                self.start_scan_now()
                return
            if time.monotonic() >= deadline:
                self.scan_status_var.set("未切回游戏窗口，已取消开始。")
                return
            self.root.after(100, wait_for_game)

        self.root.after(100, wait_for_game)

    def _toggle_scan_hotkey(self) -> None:
        # In game: start immediately, or stop if already scanning.
        if self.scan_active:
            self.stop_scan()
        else:
            self.start_scan_now()

    def start_scan_now(self) -> bool:
        if self.scan_active:
            return False
        if self.craft_active:
            self.scan_status_var.set(
                f"自动制图进行中，请先按 {self.hotkey_bindings['craft']} 停止，再开始扫描。")
            return False
        if not self.scan_confirm_var.get():
            self.scan_status_var.set("请先在窗口最下方勾选共用高风险确认（自动移动鼠标并发送 Ctrl+Alt+C）。")
            return False
        if (self.scan_point_start is None or self.scan_point_first_end is None
                or self.scan_point_last_end is None):
            self.scan_status_var.set(
                f"请先记录三个点：{self.hotkey_bindings['start']} 起点(左上)、"
                f"{self.hotkey_bindings['first_end']} 第一列终点(左下)、"
                f"{self.hotkey_bindings['last_end']} 最后列终点(右下)，"
                "都对准格子边框的交点，不是格子中心。")
            return False
        pitch = self._get_scan_pitch()
        if pitch is None:
            self.scan_status_var.set("格子间距无效（5–500 px）。")
            return False
        try:
            cells, cols, rows = winput.enumerate_cells(
                self.scan_point_start, self.scan_point_first_end,
                self.scan_point_last_end, pitch)
        except Exception as exc:
            self.scan_status_var.set(f"范围错误：{exc}")
            return False
        if not winput.is_game_foreground():
            self.scan_status_var.set(
                f"游戏窗口不在前台。请在游戏内按 {self.hotkey_bindings['scan']}，或点「开始扫描」后切回游戏。")
            return False

        # A new scan replaces the previous batch's labels.
        if self._pitch_measure_armed or self._pitch_measure_first is not None:
            self._cancel_pitch_calibration(notify=False)
        self._hide_scan_preview()
        for m in self.scan_markers:
            m.destroy()
        self.scan_markers.clear()
        self._clear_tier_highlights()
        self.scan_stop.clear()
        self.scan_active = True
        self._set_scan_badge("扫描中", "accent")
        self._sync_scan_controls()
        self._sync_progress()
        # Consume whatever is on the clipboard right now; do not let the auto
        # clipboard watcher treat the scanner's last copy as a manual Ctrl+C.
        self.last_clip_seq = clipboard_sequence()
        self._ui_serial += 1
        self.scan_run_id += 1
        scan_id = self.scan_run_id
        self.scan_candidate_count = 0
        self.scan_filtered_count = 0
        self.scan_progress_var.set(f"0/{len(cells)}")
        self.scan_status_var.set(f"扫描中 0/{len(cells)}：自动移动鼠标 + Ctrl+Alt+C，不要动鼠标…")
        _log(f"scan start id={scan_id} cells={len(cells)} cols={cols} rows={rows} pitch={pitch}")
        self.scan_thread = threading.Thread(
            target=self._scan_worker, args=(scan_id, cells, pitch),
            name="WaystoneBatchScanner", daemon=True)
        self.scan_thread.start()
        return True

    def stop_scan(self) -> None:
        if self.scan_active:
            self.scan_stop.set()
            self._set_scan_badge("正在停止", "warning")
            self.scan_status_var.set("正在停止扫描…")

    def _scan_worker(self, scan_id: int, cells: list[tuple[int, int]], pitch: float) -> None:
        """Background thread: move cursor -> Ctrl+Alt+C -> wait for clipboard change -> parse.

        It never touches Tk; it sends events to the main thread through scan_events.
        """
        original = get_cursor_pos()
        identified = 0
        skipped = 0
        status = "finished"
        error = ""
        try:
            for i, (cx, cy) in enumerate(cells):
                if self.scan_stop.is_set():
                    status = "stopped"
                    break
                self.scan_events.put(("progress", scan_id, i, len(cells)))
                if not winput.is_game_foreground():
                    status = "foreground_lost"
                    break
                if not winput.move_cursor(cx, cy):
                    status = "error"
                    error = "SetCursorPos 失败"
                    break
                time.sleep(0.20)
                if self.scan_stop.is_set():
                    status = "stopped"
                    break
                if not winput.is_game_foreground():
                    status = "foreground_lost"
                    break
                before = clipboard_sequence()
                winput.send_copy_advanced()
                changed = False
                deadline = time.monotonic() + 1.2
                while time.monotonic() < deadline:
                    if clipboard_sequence() != before:
                        changed = True
                        break
                    if self.scan_stop.is_set():
                        break
                    time.sleep(0.02)
                if self.scan_stop.is_set():
                    status = "stopped"
                    break
                if not changed:
                    skipped += 1
                    self.scan_events.put(("skip", scan_id, i, cx, cy, "未检测到 Ctrl+Alt+C 复制"))
                    time.sleep(0.05)
                    continue
                text = read_clipboard_text()
                if not text or not wa.looks_like_waystone(text):
                    skipped += 1
                    self.scan_events.put(("skip", scan_id, i, cx, cy, "不是换界石（空格或别的物品）"))
                    time.sleep(0.05)
                    continue
                try:
                    stats = wa.parse_waystone_text(text)
                except Exception as exc:
                    skipped += 1
                    self.scan_events.put(("skip", scan_id, i, cx, cy, f"解析失败：{exc}"))
                    time.sleep(0.05)
                    continue
                identified += 1
                self.scan_events.put(("item", scan_id, i, cx, cy, stats, pitch))
                time.sleep(0.06)
        except Exception as exc:
            status = "error"
            error = str(exc)
        finally:
            try:
                winput.move_cursor(*original)
            except Exception:
                pass
            self.scan_events.put(("done", scan_id, status, identified, skipped, len(cells), error))
            _log(f"scan worker done id={scan_id} status={status} identified={identified} skipped={skipped} err={error!r}")

    def _poll_scan_events(self) -> None:
        try:
            while True:
                ev = self.scan_events.get_nowait()
                kind = ev[0]
                if kind == "progress":
                    _, scan_id, i, total = ev
                    if scan_id != self.scan_run_id:
                        continue
                    self.scan_progress_var.set(f"{i + 1}/{total}")
                    self.scan_status_var.set(f"扫描中 {i + 1}/{total}：移动鼠标 + Ctrl+Alt+C 复制…")
                elif kind == "skip":
                    _, scan_id, i, cx, cy, reason = ev
                    if scan_id != self.scan_run_id:
                        continue
                    self.scan_status_var.set(f"第 {i + 1} 格跳过：{reason}")
                elif kind == "item":
                    _, scan_id, i, cx, cy, stats, pitch = ev
                    if scan_id != self.scan_run_id:
                        continue
                    self.last_stats = stats
                    self._show_stats(stats)
                    self._highlight_stash_tier(stats, (cx, cy), pitch)
                    decision = self._prefilter_decision(stats)
                    _log(f"scan prefilter cell={i + 1} candidate={decision.candidate} "
                         f"mods={stats.mod_count} allowed={decision.allowed_counts} "
                         f"reasons={list(decision.rule_reasons)} "
                         f"custom_matches={len(decision.custom_matches)}")
                    if not decision.candidate:
                        self.scan_filtered_count += 1
                        try:
                            self.history.record_prefiltered(
                                stats, source=f"扫描第 {i + 1} 格",
                                reasons=decision.rule_reasons,
                                allowed_counts=decision.allowed_counts,
                                rule_name=wp.RULE_NAME,
                                custom_patterns=self.custom_prefilter_patterns)
                        except Exception as exc:
                            _log(f"history write failed: {exc}")
                        self.scan_status_var.set(
                            f"第 {i + 1} 格：本地预筛未命中，不查价"
                            f"（已筛掉 {self.scan_filtered_count} 张）。")
                        continue
                    self.scan_candidate_count += 1
                    marker = CompactMarker(self, (cx, cy), stats, pitch)
                    marker.set_candidate()
                    self.scan_markers.append(marker)
                    self._submit_or_cached(stats, marker, source=f"扫描第 {i + 1} 格")
                elif kind == "done":
                    _, scan_id, status, identified, skipped, total, error = ev
                    if scan_id != self.scan_run_id:
                        continue
                    self.scan_active = False
                    self.scan_thread = None
                    self.last_clip_seq = clipboard_sequence()
                    self.scan_progress_var.set(f"{identified}/{total}")
                    if status == "finished":
                        self.scan_status_var.set(
                            f"扫描完成：{total} 格中识别 {identified} 张换界石，"
                            f"本地预筛候选 {self.scan_candidate_count} 张（已排队查价），"
                            f"未命中 {self.scan_filtered_count} 张（未查价），其他跳过 {skipped} 格。"
                            "查价会继续排队，价格牌陆续更新。")
                    elif status == "stopped":
                        self.scan_status_var.set(
                            f"扫描已停止；本地预筛候选 {self.scan_candidate_count} 张仍会完成查价，"
                            f"未命中 {self.scan_filtered_count} 张不查价。")
                    elif status == "foreground_lost":
                        self.scan_status_var.set("扫描中止：游戏窗口不在前台（请保持游戏在前台、不要切换窗口）。")
                    else:
                        self.scan_status_var.set(f"扫描出错：{error[:160]}")
                    if status == "finished":
                        self._set_scan_badge("已完成", "success")
                    elif status == "stopped":
                        self._set_scan_badge("已停止", "warning")
                    elif status == "foreground_lost":
                        self._set_scan_badge("已中止", "danger")
                    else:
                        self._set_scan_badge("出错", "danger")
                    self._sync_scan_controls()
                    self._sync_progress()
                    # Backpack scanning uses its own status block, but the
                    # shared hero must keep the live throttle wait and queue
                    # count visible after the scan finishes just like crafting.
                    self._show_lookup_wait_after_batch(batch_done="背包扫描已结束")
        except queue.Empty:
            pass
        except Exception as exc:
            self.scan_status_var.set(f"处理扫描事件出错：{exc}")
        finally:
            self.root.after(100, self._poll_scan_events)

    def _compact_marker_at(self, anchor: tuple[int, int]) -> CompactMarker | None:
        """Return the live grid badge whose cell contains the cursor, else None.

        Each badge is centred on its inventory cell, so half a grid pitch on
        both axes is the cell's actual boundary.  This lets Ctrl+Alt+C update
        the existing number on the current cell instead of spawning an opaque
        old-style single-item card over the grid.
        """
        best: CompactMarker | None = None
        best_dist = float("inf")
        for m in self.scan_markers:
            if not m.alive:
                continue
            dx = anchor[0] - m.cell_center[0]
            dy = anchor[1] - m.cell_center[1]
            if abs(dx) <= m.pitch * 0.5 and abs(dy) <= m.pitch * 0.5:
                dist = dx * dx + dy * dy
                if dist < best_dist:
                    best, best_dist = m, dist
        return best

    def _highlight_stash_tier(self, stats: wa.WaystoneStats,
                              cell: tuple[int, int], pitch: float) -> None:
        """Mark T14/T16 frames and exact 7/8-mod corner captions.

        Both marks are independent of the prefilter decision: they help pick
        maps for storage even when the map is not price-checked.
        """
        tier = int(getattr(stats, "tier", 0) or 0)
        tier_marked = tier in TIER_HIGHLIGHT_COLORS
        mod_count = getattr(stats, "mod_count", None)
        mod_marked = (bool(getattr(stats, "mod_count_is_exact", False))
                      and mod_count in MOD_COUNT_MARKERS)
        if not tier_marked and not mod_marked:
            return
        if tier_marked:
            if self.tier_highlight is None or not self.tier_highlight.alive:
                self.tier_highlight = TierHighlightOverlay(self)
            self.tier_highlight.add(cell, tier, pitch)
        if mod_marked:
            if self.mod_count_overlay is None or not self.mod_count_overlay.alive:
                self.mod_count_overlay = ModCountOverlay(self)
            self.mod_count_overlay.add(cell, int(mod_count), pitch)

    def _clear_tier_highlights(self) -> None:
        highlight = self.tier_highlight
        self.tier_highlight = None
        if highlight is not None:
            highlight.destroy()
        mod_overlay = self.mod_count_overlay
        self.mod_count_overlay = None
        if mod_overlay is not None:
            mod_overlay.destroy()

    def _drain_results(self) -> None:
        if not self._profit_rates_available and self.currency_rates.primary_per_unit:
            # A background prefetch (or the worker's first lookup) filled the
            # shared poe.ninja snapshot; refresh cost-dependent figures.
            self._refresh_profit_view()
        try:
            while True:
                kind, rid, payload = self.worker.results.get_nowait()
                if kind == "limit":
                    if rid not in self.active_lookups:
                        continue
                    msg = str(payload)
                    _log(f"lookup paused rid={rid}: {msg}")
                    marker = self.active_lookups.get(rid)
                    if marker is not None and marker.alive:
                        marker.set_pending()
                    if self._remember_lookup_wait(rid, msg):
                        self._render_lookup_wait(force=True)
                    else:
                        self.result_var.set("查价中…")
                        self.result_detail_var.set(msg[:200])
                    self.status_var.set(msg[:160])
                    continue
                if kind == "progress":
                    if rid not in self.active_lookups:
                        continue
                    msg = str(payload)
                    _log(f"lookup progress rid={rid}: {msg}")
                    if self._remember_lookup_wait(rid, msg):
                        self._render_lookup_wait(force=True)
                        continue
                    if (self._lookup_wait is not None
                            and int(self._lookup_wait.get("rid", -1)) == rid):
                        # Current lookup has resumed normal progress; the
                        # persistent waiting state is over for this job.
                        self._clear_lookup_wait()
                    self.result_var.set("查价中…")
                    self.result_detail_var.set(msg[:200])
                    self.status_var.set(msg[:160])
                    continue
                marker = self.active_lookups.pop(rid, None)
                job = self.active_jobs.pop(rid, None) or {}
                if (self._lookup_wait is not None
                        and int(self._lookup_wait.get("rid", -1)) == rid):
                    self._clear_lookup_wait()
                if kind == "ok":
                    res: wa.PriceLookupResult = payload
                    _log(f"lookup done rid={rid} mode={res.mode} total={res.total} "
                         f"median={res.median_chaos} suggest={res.suggested_chaos} n={res.sample_size}")
                    self.last_result = res
                    if marker is not None and marker.alive:
                        marker.set_result(res)
                    self.cache[self._stats_key(res.stats, res.mod_filter)] = (time.time(), res)
                    self._show_result(res)
                    try:
                        self.history.record_result(res, source=str(job.get("source", "")),
                                                   from_cache=False)
                    except Exception as exc:
                        _log(f"history write failed: {exc}")
                    self._record_profit_lookup(job, "ok", res)
                    if res.total == 0:
                        self.status_var.set("没有符合条件的挂单。")
                    else:
                        self.status_var.set("查价完成。")
                else:
                    msg = str(payload)
                    _log(f"lookup error rid={rid}: {msg}")
                    if marker is not None and marker.alive:
                        marker.set_error(msg)
                    if job.get("stats") is not None:
                        try:
                            self.history.record_error(
                                job["stats"], source=str(job.get("source", "")),
                                mod_filter=str(job.get("mod_filter", "auto")), message=msg)
                        except Exception as exc:
                            _log(f"history write failed: {exc}")
                    self._record_profit_lookup(job, "error", msg)
                    self.result_var.set("查价失败")
                    self.result_detail_var.set(msg[:200])
                    self.status_var.set("查价失败：" + msg[:160])
        except queue.Empty:
            pass
        except Exception as exc:
            self.status_var.set(f"处理结果出错：{exc}")
        finally:
            if self._lookup_wait is not None:
                # No new worker events arrive during a cooldown/limit sleep;
                # refresh the countdown here (the drain loop is already 120ms).
                self._render_lookup_wait()
            self.root.after(120, self._drain_results)

    def _show_result(self, res: wa.PriceLookupResult) -> None:
        if res.total <= 0:
            self.result_var.set("没有匹配的挂单")
            self.result_detail_var.set("没有符合条件的挂单")
            return
        median_text = wa.floor_price_display(res.median_display)
        if median_text is None and res.median_chaos is not None:
            median_text = f"{wa.floor_price_number(res.median_chaos)} C"
        suggested_text = wa.floor_price_display(res.suggested_display)
        if suggested_text is None and res.suggested_chaos is not None:
            suggested_text = f"{wa.floor_price_number(res.suggested_chaos)} C"
        min_text = wa.floor_price_display(res.min_display)
        if min_text is None and res.min_chaos is not None:
            min_text = f"{wa.floor_price_number(res.min_chaos)} C"
        if suggested_text is not None:
            self.result_var.set(f"建议 {suggested_text}")
            detail_parts = []
            if min_text is not None:
                detail_parts.append(f"最低 {min_text}")
            if median_text is not None:
                detail_parts.append(f"中位 {median_text}")
            detail_parts.append(f"共 {res.total} 笔")
            detail = "  ·  ".join(detail_parts)
        elif median_text is not None:
            self.result_var.set(f"≈ {median_text}")
            detail = f"最低 {min_text}" if min_text is not None else ""
            if detail:
                detail += "  ·  "
            detail += f"共 {res.total} 笔"
        else:
            self.result_var.set(f"≈ {res.listings[0]['label']}" if res.listings else "价格未知")
            detail = f"共 {res.total} 笔"
        if res.stats.mod_count is not None and not res.stats.mod_count_is_exact:
            detail += "  ·  词条数为估算"
        self.result_detail_var.set(detail)

    def open_trade_url(self) -> None:
        if self.last_result and self.last_result.trade_url:
            webbrowser.open(self.last_result.trade_url)
        else:
            self.status_var.set("还没有可打开的查价结果。")

    def _toggle_topmost(self) -> None:
        self._pinned = not self._pinned
        try:
            self.root.attributes("-topmost", self._pinned)
            self.topmost_btn.set_text("取消置顶" if self._pinned else "窗口置顶")
            self.status_var.set("主窗口已置顶（会盖在游戏上）。" if self._pinned else "已取消主窗口置顶。")
        except Exception as exc:
            self._pinned = False
            self.status_var.set(f"置顶切换失败：{exc}")

    def clear_markers(self) -> None:
        if self.craft_active:
            self.stop_craft()
            return
        was_scanning = self.scan_active
        if self._pitch_measure_armed or self._pitch_measure_first is not None:
            self._cancel_pitch_calibration(notify=False)
        self._hide_scan_preview()
        _log(f"clear_markers source callback; was_scanning={was_scanning} scan_markers={len(self.scan_markers)}")
        if was_scanning:
            self.scan_stop.set()
            t = self.scan_thread
            if t is not None and t.is_alive():
                t.join(timeout=2.5)
            self.scan_active = False
            # Ignore any scan_events already queued from the stopped run.
            self.scan_run_id += 1
            self._ui_serial += 1
            self.scan_thread = None
            self.last_clip_seq = clipboard_sequence()
        for m in self.scan_markers:
            m.destroy()
        self.scan_markers.clear()
        self._clear_tier_highlights()
        self.active_lookups.clear()
        self.active_jobs.clear()
        self._clear_lookup_wait()
        self.scan_progress_var.set("")
        if was_scanning:
            self.scan_status_var.set("扫描已停止，全部悬浮标记已清除。")
        self.status_var.set("已清除全部悬浮标记。")
        self._set_scan_badge("已停止" if was_scanning else "未开始",
                             "warning" if was_scanning else "neutral")
        self._sync_scan_controls()
        self._sync_progress()

    # ---- auto-crafting -----------------------------------------------------
    def _sync_craft_controls(self, *_args: Any) -> None:
        if not hasattr(self, "craft_start_btn"):
            return
        try:
            if self.craft_active:
                self.craft_start_btn.set_text("制图中…", hint="")
            else:
                self.craft_start_btn.set_text("开始制图并标价", hint=self.hotkey_bindings["craft"])
            self.craft_start_btn.set_kind("primary")
            self.craft_stop_btn.set_kind("primary")
            ready = (self.scan_point_start is not None
                     and self.scan_point_first_end is not None
                     and self.scan_point_last_end is not None
                     and self._get_scan_pitch() is not None
                     and all(self.craft_orbs.get(o) is not None
                             for o in wc.ORB_KEYS))
            if self.craft_active:
                summary = self.craft_progress_var.get().strip() or "制图中"
                badge_kind = "accent"
            elif self._craft_outcome_badge is not None:
                summary, badge_kind = self._craft_outcome_badge
            elif ready and self.craft_confirm_var.get():
                summary, badge_kind = "可开始", "success"
            elif not ready:
                summary, badge_kind = "待设置", "neutral"
            else:
                summary, badge_kind = "待确认", "warning"
            if hasattr(self, "craft_section_badge"):
                self.craft_section_badge.set(summary, badge_kind)
        except (AttributeError, tk.TclError):
            pass

    def _capture_orb_hotkey(self, orb: str) -> None:
        label = wc.ORB_LABELS[orb]
        binding = self.hotkey_bindings["orb_" + orb]
        message = ""
        if self.craft_active:
            message = f"自动制图进行中，不能修改{label}位置；请先停止。"
        elif self.scan_active:
            message = f"批量扫描进行中，请先停止扫描，再记录{label}位置。"
        elif not winput.is_game_foreground():
            message = f"请切回游戏，把鼠标放到{label}格上，再按 {binding} 记录位置。"
        else:
            x, y = get_cursor_pos()
            conflict = next((other for other in wc.ORB_KEYS
                             if other != orb and self.craft_orbs.get(other) == (x, y)), None)
            if conflict is not None:
                message = f"与{wc.ORB_LABELS[conflict]}位置重合，未修改{label}位置；请分别指到各自格子。"
            else:
                self.craft_orbs[orb] = (x, y)
                self._craft_outcome_badge = None
                self.craft_position_vars[orb].set(f"({x}, {y})")
                count = sum(self.craft_orbs[o] is not None for o in wc.ORB_KEYS)
                message = f"{label}位置已记录：({x}, {y})"
                if count == len(wc.ORB_KEYS):
                    message += "；三种通货位置已齐，在窗口最下方勾选高风险确认即可开始。"
                    if self._save_calibration():
                        message += " 已保存。"
                play_soft_chime()
                _log(f"craft orb {orb}=({x},{y})")
        self.craft_status_var.set(message)
        self.status_var.set(message)
        self._sync_craft_controls()

    def _start_craft_from_button(self) -> None:
        if self.craft_active:
            return
        self._ui_serial += 1
        token = self._ui_serial
        deadline = time.monotonic() + 10.0
        self.craft_status_var.set("请切回游戏窗口；游戏进入前台后自动开始。")

        def wait_for_game() -> None:
            if token != self._ui_serial:
                return
            if winput.is_game_foreground():
                self.start_craft_now()
                return
            if time.monotonic() >= deadline:
                self.craft_status_var.set("未切回游戏窗口，已取消开始。")
                return
            self.root.after(100, wait_for_game)

        self.root.after(100, wait_for_game)

    def _toggle_craft_hotkey(self) -> None:
        if self.craft_active:
            self.stop_craft()
        else:
            if not self.scan_active:
                self._open_craft_section()
            self.start_craft_now()

    def start_craft_now(self) -> None:
        if self.craft_active:
            return
        problem = ""
        if self.scan_active:
            problem = "批量扫描进行中，请先停止扫描，再开始自动制图。"
        elif not self.craft_confirm_var.get():
            problem = "请先在窗口最下方勾选共用高风险确认（自动点击并消耗通货）。"
        elif (self.scan_point_start is None or self.scan_point_first_end is None
              or self.scan_point_last_end is None):
            problem = "请先在主窗口标定三点扫描格（地图沿用该区域）。"
        pitch = self._get_scan_pitch() if not problem else None
        if not problem and pitch is None:
            problem = "格子间距无效（5–500 px）。"
        missing_orbs = [wc.ORB_LABELS[o] for o in wc.ORB_KEYS
                        if self.craft_orbs.get(o) is None]
        if not problem and missing_orbs:
            problem = ("请先记录三种通货位置：" + "、".join(missing_orbs) +
                       "。把鼠标放到通货格上按对应热键。")
        if not problem:
            positions = [self.craft_orbs[o] for o in wc.ORB_KEYS]
            if len(set(positions)) != len(wc.ORB_KEYS):
                problem = "三种通货位置不能重合；请分别重新记录。"
        cells: list[tuple[int, int]] = []
        if not problem:
            try:
                cells, _cols, _rows = winput.enumerate_cells(
                    self.scan_point_start, self.scan_point_first_end,
                    self.scan_point_last_end, pitch)
            except Exception as exc:
                problem = f"地图扫描范围错误：{exc}"
        if not problem and not winput.is_game_foreground():
            problem = (f"游戏窗口不在前台。请在游戏内按 {self.hotkey_bindings['craft']}，"
                       "或点「开始制图」后切回游戏。")
        if problem:
            if not self.scan_active and self._expanded_section != "craft":
                self._open_craft_section()
            self.craft_status_var.set(problem)
            self.status_var.set(problem)
            return
        orb_positions = {o: self.craft_orbs[o] for o in wc.ORB_KEYS}
        try:
            runner = wc.CraftRunner(_CraftInputAdapter(), cells, orb_positions)
        except Exception as exc:
            message = f"无法启动自动制图：{exc}"
            self.craft_status_var.set(message)
            self.status_var.set(message)
            return
        if self._pitch_measure_armed or self._pitch_measure_first is not None:
            self._cancel_pitch_calibration(notify=False)
        self._hide_scan_preview()
        # Changing maps invalidates all old lookup prices; clear stale markers.
        self.clear_markers()
        self.craft_runner = runner
        self.craft_active = True
        self._open_craft_section()
        self._profit_run = self.profit.begin_run()
        self._craft_pitch = float(pitch) if pitch is not None else None
        self._craft_outcome_badge = None
        self.scan_candidate_count = 0
        self.scan_filtered_count = 0
        self._ui_serial += 1
        self.craft_progress_var.set(f"0/{len(cells)}")
        self.craft_status_var.set("正在验证三种通货槽位；不要动鼠标…")
        self.status_var.set("自动制图中… 按 "
                            f"{self.hotkey_bindings['craft']} 停止。")
        self.last_clip_seq = clipboard_sequence()
        self._sync_craft_controls()
        self._refresh_profit_view()
        _log(f"craft start cells={len(cells)} pitch={pitch} "
             f"orbs={orb_positions}")
        runner.start()

    def stop_craft(self) -> None:
        if not self.craft_active or self.craft_runner is None:
            return
        self.craft_runner.stop()
        self.craft_status_var.set("正在停止自动制图…当前鼠标动作完成后停止。")
        self.status_var.set("正在停止自动制图…")
        _log("craft stop requested")

    def _queue_crafted_price(self, event: wc.CraftEvent) -> None:
        """Apply the normal local prefilter and lookup queue to a finished map."""
        stats = event.stats
        if stats is None or event.cell is None:
            return
        pitch = self._craft_pitch
        if pitch is None:
            pitch = self._get_scan_pitch() or 0.0
        number = event.index + 1
        source = f"制图第 {number} 格"
        profit_run = self._profit_run if event.crafted else None
        if profit_run is not None:
            self.profit.map_record(profit_run, event.index, tier=stats.tier)
        self.last_stats = stats
        self._show_stats(stats)
        self._highlight_stash_tier(stats, event.cell, pitch)
        decision = self._prefilter_decision(stats)
        _log(f"craft prefilter cell={number} candidate={decision.candidate} "
             f"mods={stats.mod_count} allowed={decision.allowed_counts} "
             f"reasons={list(decision.rule_reasons)} "
             f"custom_matches={len(decision.custom_matches)}")
        if not decision.candidate:
            self.scan_filtered_count += 1
            if profit_run is not None:
                self.profit.set_map(profit_run, event.index, "prefiltered", None)
            try:
                self.history.record_prefiltered(
                    stats, source=source, reasons=decision.rule_reasons,
                    allowed_counts=decision.allowed_counts, rule_name=wp.RULE_NAME,
                    custom_patterns=self.custom_prefilter_patterns)
            except Exception as exc:
                _log(f"history write failed: {exc}")
            if profit_run is not None:
                self._refresh_profit_view()
            return
        self.scan_candidate_count += 1
        marker = CompactMarker(self, event.cell, stats, pitch)
        marker.set_candidate()
        self.scan_markers.append(marker)
        # Submit now: the single lookup worker can use Trade2 capacity while
        # the mouse worker proceeds to craft the next map.
        job_extra = (
            {"profit_run_id": str(profit_run.get("run_id")),
             "profit_index": int(event.index)}
            if profit_run is not None else None)
        submitted = self._submit_or_cached(stats, marker, source=source,
                                          job_extra=job_extra)
        if profit_run is not None:
            if submitted is not None and submitted[0] == "cached":
                res = submitted[1]
                self.profit.set_map(
                    profit_run, event.index,
                    "ok" if res.total > 0 else "no_match",
                    res.suggested_chaos if res.total > 0 else None)
            else:
                self.profit.set_map(profit_run, event.index, "pending", None)
            self._refresh_profit_view()

    def _finish_craft(self, event: wc.CraftFinished) -> None:
        self.craft_active = False
        self.craft_runner = None
        if self._profit_run is not None:
            self.profit.finish_run(
                self._profit_run, outcome=event.outcome,
                identified=event.identified, crafted=event.crafted,
                actions=event.actions)
            self._profit_run = None
            self._refresh_profit_view()
        self.last_clip_seq = clipboard_sequence()
        self._craft_pitch = None
        self._craft_outcome_badge = {
            "finished": ("已完成", "success"),
            "stopped": ("已停止", "warning"),
            "error": ("出错", "danger"),
        }.get(event.outcome, ("已完成", "success"))
        self._sync_craft_controls()
        self._sync_craft_progress()
        message = event.message
        if event.outcome == "finished":
            message += (f" 已逐张本地预筛：候选 {self.scan_candidate_count} 张"
                        f"已提交查价，未命中 {self.scan_filtered_count} 张。")
        elif self.scan_candidate_count:
            message += (f" 已提交候选 {self.scan_candidate_count} 张，"
                        "它们仍会继续查价。")
        self.craft_status_var.set(message)
        self.status_var.set(message[:180])
        self._show_lookup_wait_after_batch()
        _log(f"craft done outcome={event.outcome} identified={event.identified} "
             f"crafted={event.crafted} actions={event.actions} "
             f"candidates={self.scan_candidate_count} filtered={self.scan_filtered_count} "
             f"copy_resends={event.copy_resends}")

    def _poll_craft_events(self) -> None:
        runner = self.craft_runner
        if runner is not None:
            try:
                while True:
                    event = runner.events.get_nowait()
                    if isinstance(event, wc.CraftFinished):
                        self._finish_craft(event)
                    elif isinstance(event, wc.CraftEvent):
                        if not self.craft_active:
                            continue
                        if event.kind == "price":
                            self._queue_crafted_price(event)
                            continue
                        self.craft_status_var.set(event.message)
                        if event.kind == "cell":
                            self.craft_progress_var.set(f"{event.index + 1}/{event.total}")
                            _log(f"craft cell={event.index + 1}/{event.total}")
                        elif event.kind == "skip":
                            _log(f"craft skip cell={event.index + 1}: {event.message}")
                        elif event.kind == "plan":
                            _log(f"craft plan cell={event.index + 1}: {event.message}")
                        elif event.kind == "action":
                            if self._profit_run is not None:
                                self.profit.action(self._profit_run, event.orb)
                                self._refresh_profit_view()
                            self.status_var.set(
                                f"自动制图中 {event.index + 1}/{event.total}：{event.message}")
                            _log(f"craft action cell={event.index + 1} orb={event.orb} "
                                 f"{event.message}")
                        elif event.kind == "crafted":
                            if self._profit_run is not None:
                                self._profit_run["crafted"] = int(
                                    self._profit_run.get("crafted", 0)) + 1
                                self._refresh_profit_view()
                            _log(f"craft map done cell={event.index + 1}")
            except queue.Empty:
                pass
            except Exception as exc:
                self.craft_status_var.set(f"处理自动制图事件出错：{exc}")
        self.root.after(100, self._poll_craft_events)

    # ---- hotkeys -----------------------------------------------------------
    _HOTKEY_SLOTS = (
        ("query", "hk_query", 0x51A7),
        ("clear", "hk_clear", 0x51A8),
        ("start", "hk_start", 0x51A9),
        ("first_end", "hk_first_end", 0x51AA),
        ("last_end", "hk_last_end", 0x51AC),
        ("pitch", "hk_pitch", 0x51AD),
        ("scan", "hk_scan", 0x51AB),
        ("orb_alchemy", "hk_orb_alchemy", 0x51AE),
        ("orb_exalt", "hk_orb_exalt", 0x51AF),
        ("orb_vaal", "hk_orb_vaal", 0x51B0),
        ("craft", "hk_craft", 0x51B1),
    )

    def _scan_hotkey_hint(self) -> str:
        b = self.hotkey_bindings
        return (f"{b['start']} / {b['first_end']} / {b['last_end']} 标定边框角"
                f" · {b['scan']} 开始")

    def _refresh_hotkey_ui(self) -> None:
        b = self.hotkey_bindings
        try:
            self.lookup_btn.set_text("重查", hint=b["query"])
            self.clear_btn.set_text("清除", hint=b["clear"])
            self.scan_hotkey_hint_var.set(self._scan_hotkey_hint())
            self._fit_scan_point_key_pills()
            self.scan_start_btn.set_text(
                "扫描中…" if self.scan_active else "开始扫描",
                hint="" if self.scan_active else b["scan"])
            self._sync_pitch_cal_button()
            for orb, pill in getattr(self, "craft_slot_pills", {}).items():
                pill.set(self.hotkey_bindings["orb_" + orb])
            self._sync_craft_controls()
        except (AttributeError, tk.TclError):
            pass

    def _stop_hotkeys(self) -> None:
        for _action, attr, _hk_id in self._HOTKEY_SLOTS:
            hk = getattr(self, attr, None)
            if hk is not None:
                try:
                    hk.stop()
                except Exception:
                    pass

    def _start_hotkeys(self) -> list[str]:
        self._stop_hotkeys()
        results: dict[str, bool] = {}
        for action, attr, hk_id in self._HOTKEY_SLOTS:
            spec = hotkeys.parse_hotkey(self.hotkey_bindings[action])
            hk = hotkeys.GlobalHotkey(spec.virtual_key, spec.text, modifiers=spec.modifiers)
            hk.HOTKEY_ID = hk_id
            ok = hk.start(1.0)
            results[action] = bool(ok)
            setattr(self, attr, hk)
        _log("hotkeys " + " ".join(
            f"{action}={self.hotkey_bindings[action]}:{'ok' if ok else 'FAIL'}"
            for action, ok in results.items()))
        for action, attr, _hk_id in self._HOTKEY_SLOTS:
            hk = getattr(self, attr, None)
            if hk is not None and hk.error:
                _log(f"hotkey error {action} {self.hotkey_bindings[action]}: {hk.error}")
        parts = [
            f"{self.hotkey_bindings[action]}（{hotkeys.HOTKEY_LABELS[action]}）被占用或注册失败"
            for action, _attr, _hk_id in self._HOTKEY_SLOTS
            if not results.get(action)
        ]
        if parts:
            self.status_var.set("；".join(parts) + "；可在「设置」改键。")
        return parts

    def _apply_hotkey_bindings(self, values: dict[str, str]) -> str | None:
        """Validate, re-register all configured global keys and persist to hotkeys.json."""
        try:
            normalized = hotkeys.canonicalize_bindings(values)
        except ValueError as exc:
            return str(exc)
        self.hotkey_bindings = normalized
        self._refresh_hotkey_ui()
        problems = self._start_hotkeys()
        try:
            hotkeys.save_bindings(self.hotkey_config_path, normalized)
        except Exception as exc:
            problems.append(f"保存热键设置失败：{exc}")
        if problems:
            message = "热键已应用，但有按键不可用：" + "；".join(problems)
            self.status_var.set(message)
            return message
        self.status_var.set("热键已更新并保存。")
        return None

    def _open_hotkey_settings(self) -> None:
        try:
            if self._hotkey_window is not None and self._hotkey_window.winfo_exists():
                self._hotkey_window.deiconify()
                self._hotkey_window.lift()
                return
        except tk.TclError:
            self._hotkey_window = None
        s = self._ui_scale
        px = lambda v: int(round(v * s))  # noqa: E731
        win = tk.Toplevel(self.root)
        self._hotkey_window = win
        self._apply_dialog_icon(win)
        win.title("设置 — 换界石悬浮查价")
        win.configure(bg=wui.BG)
        win.resizable(False, False)
        win.transient(self.root)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass

        def close_dialog() -> None:
            self._hotkey_window = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        win.protocol("WM_DELETE_WINDOW", close_dialog)
        body = tk.Frame(win, bg=wui.BG)
        body.pack(fill="both", expand=True, padx=px(18), pady=px(14))
        settings_heading = tk.Frame(body, bg=wui.BG)
        settings_heading.pack(anchor="w")
        self.settings_icon = wui.AppIcon(
            settings_heading, path=app_icon_15_ui_path(), scale=s, size=24)
        self.settings_icon.pack(side="left")
        tk.Label(settings_heading, text="热键设置", bg=wui.BG, fg=wui.TEXT,
                 font=(wui.FONT_UI, 14, "bold")).pack(
                     side="left", padx=(px(8), 0))
        tk.Label(body, text="写法：F8、Ctrl+F8、Alt+Shift+Q。每个功能必须不同；默认键不变。",
                 bg=wui.BG, fg=wui.MUTED, font=(wui.FONT_UI, 9)).pack(
                     anchor="w", pady=(px(2), px(8)))
        self._hotkey_vars: dict[str, tk.StringVar] = {
            action: tk.StringVar(value=self.hotkey_bindings[action])
            for action, _label, _default in hotkeys.HOTKEY_ACTIONS
        }
        rows = tk.Frame(body, bg=wui.SURFACE)
        rows.pack(fill="x")
        for action, label, _default in hotkeys.HOTKEY_ACTIONS:
            row = tk.Frame(rows, bg=wui.SURFACE)
            row.pack(fill="x", padx=px(10), pady=px(4))
            tk.Label(row, text=label, bg=wui.SURFACE, fg=wui.TEXT_SOFT,
                     font=(wui.FONT_UI, 10), anchor="w", width=21).pack(side="left")
            entry = tk.Entry(row, textvariable=self._hotkey_vars[action], width=17,
                             justify="center", bg="#0F1925", fg=wui.TEXT,
                             insertbackground=wui.TEXT, relief="flat", bd=0,
                             highlightthickness=max(1, px(1)),
                             highlightbackground="#354B62", highlightcolor=wui.FOCUS,
                             font=(wui.FONT_MONO, 10, "bold"))
            entry.pack(side="left", padx=(px(6), 0), ipady=px(3))
        self._hotkey_status_var = tk.StringVar(value="")
        tk.Label(body, textvariable=self._hotkey_status_var, bg=wui.BG, fg=wui.RED,
                 font=(wui.FONT_UI, 9), anchor="w", justify="left",
                 wraplength=px(390)).pack(anchor="w", pady=(px(6), px(4)))
        buttons = tk.Frame(body, bg=wui.BG)
        buttons.pack(fill="x")
        wui.RoundedButton(buttons, "保存并应用", self._save_hotkey_dialog, scale=s,
                          kind="primary").pack(side="left")
        wui.RoundedButton(buttons, "恢复默认", self._reset_hotkey_dialog, scale=s,
                          kind="secondary", size="compact").pack(
                              side="left", padx=(px(4), 0))
        wui.RoundedButton(buttons, "取消", close_dialog, scale=s,
                          kind="secondary", size="compact").pack(
                              side="left", padx=(px(4), 0))
        tk.Label(body, text="修改会立即重新注册全部热键，并保存到：" + str(self.hotkey_config_path),
                 bg=wui.BG, fg=wui.MUTED, font=(wui.FONT_UI, 8), anchor="w",
                 justify="left", wraplength=px(390)).pack(anchor="w", pady=(px(8), 0))
        wui.hairline(body, wui.BORDER, s).pack(fill="x", pady=(px(12), px(8)))
        tk.Label(body, text="交易站登录", bg=wui.BG, fg=wui.TEXT,
                 font=(wui.FONT_UI, 12, "bold")).pack(anchor="w")
        self._login_status_var = tk.StringVar(value=self._login_status_text())
        tk.Label(body, textvariable=self._login_status_var, bg=wui.BG, fg=wui.TEXT_SOFT,
                 font=(wui.FONT_UI, 9, "bold"), anchor="w").pack(anchor="w", pady=(px(2), 0))
        self._login_help_label = tk.Label(
            body,
            text="主窗口顶部的「一键登录」会在程序内打开交易站登录窗口。"
                 "在窗口里登录 PoE 账号，成功后会自动读取并保存登录凭证，不用按 F12 或复制 Cookie。"
                 "登录后 Trade2 对你查询的复杂度上限会提高。下面保留手动方式作备用。",
            bg=wui.BG, fg=wui.MUTED, font=(wui.FONT_UI, 9), anchor="w", justify="left",
            wraplength=px(390))
        self._login_help_label.pack(anchor="w", pady=(px(2), px(5)))
        login_buttons = tk.Frame(body, bg=wui.BG)
        login_buttons.pack(fill="x")
        wui.RoundedButton(login_buttons, "清除登录", self._clear_poesessid, scale=s,
                          kind="secondary", size="compact").pack(
                              side="left")
        manual_buttons = tk.Frame(body, bg=wui.BG)
        manual_buttons.pack(fill="x", pady=(px(6), 0))
        tk.Label(manual_buttons, text="手动备用：", bg=wui.BG, fg=wui.MUTED,
                 font=(wui.FONT_UI, 8)).pack(side="left")
        wui.RoundedButton(manual_buttons, "打开登录页", self._open_login_page, scale=s,
                          kind="secondary", size="compact").pack(side="left", padx=(px(3), 0))
        wui.RoundedButton(manual_buttons, "从剪贴板保存", self._save_poesessid_from_clipboard,
                          scale=s, kind="secondary", size="compact").pack(
                              side="left", padx=(px(4), 0))

    def _login_status_text(self) -> str:
        if self.poesessid:
            return "已保存 POESESSID：查价会带登录态（比未登录上限高）。"
        return "未登录：匿名查询；复杂条件可能被 Trade2 以 Query is too complex 拒绝。"

    def _refresh_login_status(self) -> None:
        try:
            self._login_status_var.set(self._login_status_text())
        except (AttributeError, tk.TclError):
            pass
        self._sync_login_banner()

    def _sync_login_banner(self) -> None:
        """Keep the always-visible account callout in sync with login state."""
        try:
            busy = self._web_login_proc is not None and self._web_login_proc.poll() is None
            if busy:
                state, kind, button = "登录中", "accent", "登录中…"
            elif self.poesessid:
                state, kind, button = "已登录", "success", "重新登录"
            else:
                state, kind, button = "未登录", "warning", "一键登录"
            self.login_banner_state.set(state, kind)
            self.login_btn.set_text(button)
        except (AttributeError, tk.TclError):
            pass

    def _open_login_page(self) -> None:
        # Logging in with the system browser is fine; the user copies the
        # resulting POESESSID cookie value and imports it with the next button.
        url = "https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast"
        try:
            webbrowser.open(url)
            self.status_var.set("已打开交易站：登录后按 F12 → Application → Cookies → 复制 POESESSID 的值。")
        except Exception as exc:
            self.status_var.set(f"打不开浏览器：{exc}")

    def _set_login_status_text(self, text: str) -> None:
        try:
            self._login_status_var.set(text)
        except (AttributeError, tk.TclError):
            pass
        self._sync_login_banner()

    def _start_web_login(self) -> None:
        """Open the in-app WebView2 login window; poll its temp result file."""
        if self._web_login_proc is not None and self._web_login_proc.poll() is None:
            self.status_var.set("登录窗口已经打开了，请在里面完成登录。")
            return
        helper = login_helper_path()
        if not helper.exists():
            text = ("一键登录组件缺失：请保留压缩包里的 login_host 文件夹"
                    "（含 WaystoneLogin.exe、Microsoft.Web.WebView2.*.dll 和 WebView2Loader.dll）。")
            self._set_login_status_text(text)
            self.status_var.set(text)
            _log(f"web login helper missing: {helper}")
            return
        result_path = self.session_path.with_name("login_result.txt")
        try:
            result_path.unlink()
        except FileNotFoundError:
            pass
        except Exception as exc:
            _log(f"web login result cleanup failed: {exc}")
        try:
            self._web_login_proc = subprocess.Popen(
                [str(helper), "--profile", str(login_profile_path()), "--out", str(result_path)],
                cwd=str(helper.parent), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            text = f"打不开登录窗口：{exc}"
            self._set_login_status_text(text)
            self.status_var.set(text)
            _log(f"web login launch failed: {exc}")
            return
        self._web_login_result = result_path
        text = "登录窗口已打开：请在窗口中登录 PoE 账号，登录成功后会自动完成并关闭。"
        self._set_login_status_text(text)
        self.status_var.set(text)
        _log("web login window opened")
        self.root.after(400, self._poll_web_login)

    def _poll_web_login(self) -> None:
        proc = self._web_login_proc
        result = self._web_login_result
        if proc is None or result is None:
            return
        text = ""
        try:
            if result.exists():
                text = result.read_text(encoding="utf-8").strip()
        except Exception as exc:
            _log(f"web login result read failed: {exc}")
        if text == "WAITING":
            if proc.poll() is None:
                self.root.after(400, self._poll_web_login)
                return
            text = ""
        if text.startswith("OK:"):
            token = text[3:].strip()
            self._web_login_proc = None
            self._web_login_result = None
            try:
                result.unlink()
            except OSError:
                pass
            if trade_auth.extract_poesessid(token) is None:
                message = "登录窗口返回了无效凭证，请重试。"
                self._set_login_status_text(message)
                self.status_var.set(message)
                _log("web login returned invalid token")
            else:
                self._apply_poesessid(token, "embedded WebView2 login")
            return
        if text:
            if text == "CANCELLED":
                message = "已关闭登录窗口，未保存登录。"
            elif text == "TIMEOUT":
                message = "等待登录超时，请重新点「一键登录」。"
            elif text.startswith("ERROR:"):
                try:
                    detail = base64.b64decode(text.split(":", 1)[1]).decode("utf-8", "replace")
                except Exception:
                    detail = text
                message = "登录窗口启动失败：" + detail.splitlines()[0][:200]
            else:
                message = "登录窗口返回了意外结果，请重试。"
            self._web_login_proc = None
            self._web_login_result = None
            try:
                result.unlink()
            except OSError:
                pass
            self._set_login_status_text(message)
            self.status_var.set(message)
            _log(f"web login ended: {text.split(':', 1)[0]}")
            return
        if proc.poll() is not None:
            self._web_login_proc = None
            self._web_login_result = None
            message = "登录窗口未返回结果就退出了，请重新点「一键登录」。"
            self._set_login_status_text(message)
            self.status_var.set(message)
            _log("web login process exited without result")
            return
        self.root.after(400, self._poll_web_login)

    def _apply_poesessid(self, token: str, source: str) -> None:
        self.poesessid = token
        self.worker.poesessid = token
        try:
            trade_auth.save_poesessid(self.session_path, token)
            place = "已用 Windows DPAPI 加密保存"
            stored = True
        except Exception as exc:
            place = f"本次运行生效，但保存失败：{exc}"
            stored = False
        self._refresh_login_status()
        self.status_var.set(f"交易站登录成功，凭证已更新（{place}），下一次查价会带上登录态。")
        _log(f"poesessid updated from {source}; stored with DPAPI" if stored
             else f"poesessid updated in memory from {source}; store failed")

    def _save_poesessid_from_clipboard(self) -> None:
        raw = read_clipboard_text()
        token = trade_auth.extract_poesessid(raw)
        if token is None:
            text = "剪贴板里没有有效的 POESESSID：要复制 16 位以上的值，或包含 POESESSID=… 的 Cookie 行。"
            self._set_login_status_text(text)
            self.status_var.set(text)
            return
        self._apply_poesessid(token, "clipboard")

    def _clear_poesessid(self) -> None:
        if self._web_login_proc is not None:
            if self._web_login_proc.poll() is None:
                self._web_login_proc.terminate()
            self._web_login_proc = None
        if self._web_login_result is not None:
            try:
                self._web_login_result.unlink()
            except OSError:
                pass
            self._web_login_result = None
        self.poesessid = None
        self.worker.poesessid = None
        trade_auth.clear_poesessid(self.session_path)
        # Also discard the embedded browser's saved session so the next
        # one-click login really asks for a fresh PoE login.
        shutil.rmtree(login_profile_path(), ignore_errors=True)
        self._refresh_login_status()
        self.status_var.set("已清除交易站登录凭证，改回匿名查询。")
        _log("poesessid cleared")

    def _save_hotkey_dialog(self) -> None:
        values = {action: var.get() for action, var in self._hotkey_vars.items()}
        error = self._apply_hotkey_bindings(values)
        if error:
            try:
                self._hotkey_status_var.set(error)
            except (AttributeError, tk.TclError):
                pass
            return
        try:
            if self._hotkey_window is not None:
                self._hotkey_window.destroy()
        except tk.TclError:
            pass
        self._hotkey_window = None

    def _reset_hotkey_dialog(self) -> None:
        for action, _label, default in hotkeys.HOTKEY_ACTIONS:
            self._hotkey_vars[action].set(default)
        self._hotkey_status_var.set("已填入默认按键；点「保存并应用」才生效。")

    def _poll_hotkeys(self) -> None:
        pairs = (
            (self.hk_query, self.manual_lookup), (self.hk_clear, self.clear_markers),
            (self.hk_start, self._capture_start_hotkey),
            (self.hk_first_end, self._capture_first_end_hotkey),
            (self.hk_last_end, self._capture_last_end_hotkey),
            (self.hk_pitch, self._capture_pitch_hotkey),
            (self.hk_scan, self._toggle_scan_hotkey),
            (self.hk_orb_alchemy, lambda: self._capture_orb_hotkey(wc.ORB_ALCHEMY)),
            (self.hk_orb_exalt, lambda: self._capture_orb_hotkey(wc.ORB_EXALT)),
            (self.hk_orb_vaal, lambda: self._capture_orb_hotkey(wc.ORB_VAAL)),
            (self.hk_craft, self._toggle_craft_hotkey),
        )
        for hk, callback in pairs:
            while True:
                try:
                    hk.events.get_nowait()
                except queue.Empty:
                    break
                try:
                    callback()
                except Exception as exc:
                    self.status_var.set(f"热键处理出错：{exc}")
        self.root.after(120, self._poll_hotkeys)

    def close(self) -> None:
        try:
            self.scan_stop.set()
            if self.craft_runner is not None:
                self.craft_runner.stop()
            self._stop_hotkeys()
            if self._web_login_proc is not None and self._web_login_proc.poll() is None:
                self._web_login_proc.terminate()
            if self._web_login_result is not None:
                try:
                    self._web_login_result.unlink()
                except OSError:
                    pass
            self._hide_scan_preview()
            for m in self.scan_markers:
                m.destroy()
            self._clear_tier_highlights()
            self.root.destroy()
        except Exception:
            pass


def main() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    app = WaystoneOverlayApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
