"""Optional Win32 cursor-move + Ctrl+Alt+C helper for the backpack batch scanner.

This module sends SYNTHETIC INPUT to the game (mouse movement + the in-game
advanced item copy shortcut). That is the high-risk automation part of the
tool; it is only invoked by the batch scan button / hotkey after the user
ticks the explicit risk acknowledgement.
"""
from __future__ import annotations

import ctypes
import os
import statistics
import time
from ctypes import wintypes

if os.name != "nt":
    raise RuntimeError("Win32 input helpers are Windows-only")

ULONG_PTR = ctypes.c_size_t
INPUT_KEYBOARD = 1
INPUT_MOUSE = 0
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
VK_CONTROL = 0x11
VK_MENU = 0x12       # Alt
VK_C = 0x43
GAME_WINDOW_CLASS = "poewindowclass"


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.SetCursorPos.restype = wintypes.BOOL
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetForegroundWindow.argtypes = []
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetClassNameW.restype = ctypes.c_int
_user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
_user32.MapVirtualKeyW.restype = wintypes.UINT
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short


def is_game_foreground() -> bool:
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return False
    buf = ctypes.create_unicode_buffer(256)
    n = _user32.GetClassNameW(hwnd, buf, len(buf))
    return (buf.value[:n] if n else "").casefold() == GAME_WINDOW_CLASS


def move_cursor(x: int, y: int) -> bool:
    return bool(_user32.SetCursorPos(int(x), int(y)))


def _send_key(vk: int, *, up: bool) -> None:
    scan = _user32.MapVirtualKeyW(vk, 0)
    event = _INPUT(type=INPUT_KEYBOARD,
                   u=_INPUTUNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan,
                                                dwFlags=KEYEVENTF_KEYUP if up else 0,
                                                time=0, dwExtraInfo=0)))
    sent = _user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))
    if sent != 1:
        raise OSError(ctypes.get_last_error(), "SendInput failed")


def send_copy_advanced() -> None:
    """Send Ctrl+Alt+C (PoE2 default 'Copy Advanced Item Description').

    Keep the chord held for at least one game frame, but do not pad every
    key-up/down with a full 12 ms.  This still sends real key events; an
    absent/ignored copy is handled by the caller's clipboard timeout/retry.
    """
    pressed: list[int] = []
    try:
        for index, vk in enumerate((VK_CONTROL, VK_MENU, VK_C)):
            _send_key(vk, up=False)
            pressed.append(vk)
            time.sleep(0.016 if index == 2 else 0.005)
    finally:
        for vk in reversed(pressed):
            try:
                _send_key(vk, up=True)
            except Exception:
                pass
            time.sleep(0.004)


def _send_mouse(flags: int) -> None:
    event = _INPUT(
        type=INPUT_MOUSE,
        u=_INPUTUNION(mi=_MOUSEINPUT(0, 0, 0, flags, 0, 0)),
    )
    sent = _user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))
    if sent != 1:
        raise OSError(ctypes.get_last_error(), "SendInput mouse failed")


def right_click() -> None:
    """A short physical-style right click at the current cursor position."""
    _send_mouse(MOUSEEVENTF_RIGHTDOWN)
    time.sleep(0.025)
    _send_mouse(MOUSEEVENTF_RIGHTUP)


def left_click() -> None:
    """A short physical-style left click at the current cursor position."""
    _send_mouse(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.025)
    _send_mouse(MOUSEEVENTF_LEFTUP)


def any_key_pressed(vk: int) -> bool:
    """True while a key is down (used for edge-detecting optional mouse capture)."""
    return bool(_user32.GetAsyncKeyState(vk) & 0x8000)


def measure_grid_pitch(first: tuple[int, int], second: tuple[int, int]) -> int:
    """Return cell pitch from two captures of the same spot in adjacent cells.

    The points must be horizontally or vertically aligned (for example the
    same corner of two neighbouring cells); tiny pointer jitter is tolerated.
    A diagonal capture is rejected because it would overestimate the pitch.
    """
    dx = abs(int(second[0]) - int(first[0]))
    dy = abs(int(second[1]) - int(first[1]))
    longest, shortest = max(dx, dy), min(dx, dy)
    if longest <= 5:
        raise ValueError("两点距离太近，请点在相邻两格。")
    if shortest > max(3, round(longest * 0.18)):
        raise ValueError("两次位置要水平或垂直对齐，请点相邻格同一位置，不要斜着量。")
    if not 5 < longest < 500:
        raise ValueError(f"测得间距 {longest} px 超出范围（5–500 px），请只跨相邻一格。")
    return int(longest)


def estimated_grid_pitch(screen_height: int | None) -> int:
    """Initial guess from the 4K-measured 105.5 px pitch.

    The in-game inventory UI usually scales with render height, but this is
    only a starting value: windowed play or a custom UI scale needs the
    two-point ``measure_grid_pitch`` calibration instead.
    """
    return max(24, int(round((screen_height or 2160) * 105.5 / 2160.0)))


def enumerate_cells(start: tuple[int, int], first_col_end: tuple[int, int],
                    last_col_end: tuple[int, int], pitch_x: float,
                    pitch_y: float | None = None) -> tuple[list[tuple[int, int]], int, int]:
    """Return the snapped scan grid from three cell-border corner anchors.

    Three border intersections determine a last-column-ragged scan area:
      * ``start``         = top-left corner of the top-left cell
      * ``first_col_end`` = bottom-left corner of the bottom cell of the first column
      * ``last_col_end``  = bottom-right corner of the bottom cell of the LAST column
        (the last column starts at the top row and stops at this row).
        It need not be on the same row as first_col_end.

    Border intersections are much easier to hit than the centre of an icon-
    covered cell.  The configured cell pitch decides the row/column counts;
    the grid origin is estimated as the median of the compatible corner
    positions, and every scan coordinate is generated on that even-pitch
    lattice.  A slightly-off capture therefore cannot skew the spacing or
    push later columns/rows off their cells.

    Columns before the last are full-height.  The last column is truncated to
    ``last_rows`` cells; it may be shorter (or longer) than the first column.
    For a single-column area, last_col_end defines that column's height.
    Non-item / empty cells are still skipped by the scanner.
    Returned tuple is (cells, columns, rows); rows is the first-column height
    when there are several columns.  Order: top-to-bottom within each column,
    then left-to-right between columns.
    """
    pitch_y = pitch_y or pitch_x
    if pitch_x <= 5 or pitch_y <= 5:
        raise ValueError("格子间距必须大于 5 像素")
    x0, y0 = int(start[0]), int(start[1])
    x1, y1 = int(first_col_end[0]), int(first_col_end[1])
    x2, y2 = int(last_col_end[0]), int(last_col_end[1])
    if abs(x1 - x0) > pitch_x * 0.6:
        raise ValueError("第一列终点应与起点在同一列（对准格子左下角）")
    raw_cols = (x2 - x0) / pitch_x
    raw_rows = (y1 - y0) / pitch_y
    raw_last_rows = (y2 - y0) / pitch_y
    if raw_cols < 0.5:
        raise ValueError("最后列终点应在起点右侧（对准格子右下角）")
    if raw_rows < 0.5:
        raise ValueError("第一列终点应在起点下方（第一列最下面一格的左下角）")
    if raw_last_rows < 0.5:
        raise ValueError("最后列终点应在起点下方（最后列最下面一格的右下角）")
    cols = int(round(raw_cols))
    first_rows = int(round(raw_rows))
    last_rows = int(round(raw_last_rows))
    if cols == 1:
        # The only column is also the last column: its endpoint defines its height.
        rows = last_rows
        total = last_rows
    else:
        rows = first_rows
        total = (cols - 1) * first_rows + last_rows
    if cols > 40 or rows > 40 or last_rows > 40 or total > 400:
        raise ValueError("扫描范围过大，请检查格子间距或三个标定点")
    # Snap to the configured lattice instead of interpolating raw hotkey
    # captures.  One corner area slightly off is outvoted by the other anchors
    # via the median; spacing stays at the known pitch (no accumulated drift).
    x_estimates: list[float] = [x0, x1, x2 - cols * pitch_x]
    y_estimates: list[float] = [y0, y1 - first_rows * pitch_y,
                                y2 - last_rows * pitch_y]
    origin_x = float(statistics.median(x_estimates))
    origin_y = float(statistics.median(y_estimates))
    cells: list[tuple[int, int]] = []
    for c in range(cols):           # outer: left -> right
        column_rows = last_rows if c == cols - 1 else first_rows
        for r in range(column_rows):  # inner: top -> bottom
            cells.append((int(round(origin_x + (c + 0.5) * pitch_x)),
                          int(round(origin_y + (r + 0.5) * pitch_y))))
    return cells, cols, rows
