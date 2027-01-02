"""Global hotkeys (RegisterHotKey) and their configurable key bindings.

Uses the Windows RegisterHotKey API on a dedicated message-loop thread.  It
does not install a keyboard hook, swallow keys, or read the clipboard by
itself; it just places one token in a queue for each configured press.
"""

from __future__ import annotations

import ctypes
import json
import queue
import re
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Optional


WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_NOREPEAT = 0x4000
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008

# role key -> (Chinese label, default key)
HOTKEY_ACTIONS: tuple[tuple[str, str, str], ...] = (
    ("query", "重查单图", "F8"),
    ("clear", "清除悬浮标记", "F10"),
    ("start", "标定起点（左上）", "F5"),
    ("first_end", "标定第一列终点（左下）", "F6"),
    ("last_end", "标定最后列终点（右下）", "F7"),
    ("pitch", "标定格子间距", "F9"),
    ("scan", "开始 / 停止批量扫描", "F11"),
    ("orb_alchemy", "记录点金石位置", "F1"),
    ("orb_exalt", "记录崇高石位置", "F2"),
    ("orb_vaal", "记录瓦尔宝珠位置", "F3"),
    ("craft", "开始 / 停止自动制图", "F4"),
)
HOTKEY_LABELS: dict[str, str] = {key: label for key, label, _default in HOTKEY_ACTIONS}
DEFAULT_BINDINGS: dict[str, str] = {key: default for key, _label, default in HOTKEY_ACTIONS}

_MOD_ALIASES = {
    "ctrl": ("Ctrl", MOD_CONTROL), "control": ("Ctrl", MOD_CONTROL),
    "alt": ("Alt", MOD_ALT),
    "shift": ("Shift", MOD_SHIFT),
    "win": ("Win", MOD_WIN), "windows": ("Win", MOD_WIN),
}
_MOD_ORDER = (("Ctrl", MOD_CONTROL), ("Alt", MOD_ALT), ("Shift", MOD_SHIFT), ("Win", MOD_WIN))
_NAMED_KEYS = {
    "SPACE": 0x20, "TAB": 0x09, "ENTER": 0x0D, "ESC": 0x1B, "ESCAPE": 0x1B,
    "INSERT": 0x2D, "DELETE": 0x2E, "HOME": 0x24, "END": 0x23,
    "PAGEUP": 0x21, "PAGEDOWN": 0x22, "UP": 0x26, "DOWN": 0x28,
    "LEFT": 0x25, "RIGHT": 0x27, "PAUSE": 0x13, "PRINTSCREEN": 0x2C,
}


class HotkeySpec:
    """A parsed, canonical hotkey such as ``Ctrl+F8``."""

    __slots__ = ("text", "modifiers", "virtual_key")

    def __init__(self, text: str, modifiers: int, virtual_key: int) -> None:
        self.text = text
        self.modifiers = modifiers
        self.virtual_key = virtual_key

    def __repr__(self) -> str:  # tests / diagnostics
        return f"HotkeySpec({self.text!r}, 0x{self.modifiers:x}, 0x{self.virtual_key:x})"


def parse_hotkey(text: str) -> HotkeySpec:
    """Parse texts like ``F8``, ``Ctrl+F8`` or ``alt+shift+q``."""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("按键不能为空。")
    parts = [p.strip() for p in raw.split("+")]
    if any(not p for p in parts):
        raise ValueError("按键写法不正确；请用 F8、Ctrl+F8 或 Alt+Q 这种格式。")
    modifiers = 0
    main_parts: list[str] = []
    for part in parts:
        alias = _MOD_ALIASES.get(part.lower())
        if alias is not None:
            modifiers |= alias[1]
        else:
            main_parts.append(part)
    if len(main_parts) != 1:
        raise ValueError("必须指定一个主键，例如 F8、Ctrl+F8。")
    main = main_parts[0]
    upper = main.upper()
    if re.fullmatch(r"F(?:[1-9]|1[0-9]|2[0-4])", upper):
        virtual_key = 0x70 + int(upper[1:]) - 1
        normalized = upper
    elif re.fullmatch(r"[A-Z0-9]", upper):
        virtual_key = ord(upper)
        normalized = upper
    elif upper in _NAMED_KEYS:
        virtual_key = _NAMED_KEYS[upper]
        normalized = upper
    else:
        raise ValueError(f"不支持的按键：{main}（可用 F1–F24、A–Z、0–9 或常见功能键）。")
    names = [name for name, bit in _MOD_ORDER if modifiers & bit]
    canonical = "+".join(names + [normalized])
    return HotkeySpec(canonical, modifiers, virtual_key)


def canonicalize_bindings(values: dict[str, str]) -> dict[str, str]:
    """Validate all configured roles, return canonical texts, reject duplicates."""
    out: dict[str, str] = {}
    seen: dict[str, str] = {}
    for action, _label, _default in HOTKEY_ACTIONS:
        value = values.get(action)
        if value is None:
            raise ValueError(f"缺少「{HOTKEY_LABELS[action]}」的按键。")
        spec = parse_hotkey(value)
        if spec.text in seen:
            raise ValueError(
                f"按键重复：{spec.text} 同时用于「{HOTKEY_LABELS[seen[spec.text]]}」和「{HOTKEY_LABELS[action]}」。")
        seen[spec.text] = action
        out[action] = spec.text
    return out


def load_bindings(path: str | Path) -> dict[str, str]:
    """Read saved bindings; any missing/invalid file falls back to defaults."""
    candidate = dict(DEFAULT_BINDINGS)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        raw = data.get("hotkeys") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            for action, _label, _default in HOTKEY_ACTIONS:
                if isinstance(raw.get(action), str):
                    candidate[action] = raw[action]
        return canonicalize_bindings(candidate)
    except Exception:
        return dict(DEFAULT_BINDINGS)


def save_bindings(path: str | Path, values: dict[str, str]) -> None:
    """Validate and atomically write the hotkey settings JSON."""
    normalized = canonicalize_bindings(values)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "hotkeys": normalized},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


class GlobalHotkey:
    """Register one hotkey and surface presses through ``events``."""

    HOTKEY_ID = 0x51A7

    def __init__(self, virtual_key: int = 0x77, name: str = "F8",
                 modifiers: int = 0) -> None:
        self.virtual_key = virtual_key
        self.name = name
        self.modifiers = int(modifiers)
        self.events: queue.Queue[str] = queue.Queue()
        self.error: Optional[str] = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._registered = False

    def start(self, wait_seconds: float = 1.5) -> bool:
        self._thread = threading.Thread(
            target=self._run, name="WaystoneOverlayHotkey", daemon=True
        )
        self._thread.start()
        self._ready.wait(wait_seconds)
        return self._registered

    def stop(self) -> None:
        self._stop.set()
        if self._thread_id:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostThreadMessageW.argtypes = [
                    wintypes.DWORD,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                ]
                user32.PostThreadMessageW.restype = wintypes.BOOL
                user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            user32.RegisterHotKey.argtypes = [
                wintypes.HWND,
                ctypes.c_int,
                wintypes.UINT,
                wintypes.UINT,
            ]
            user32.RegisterHotKey.restype = wintypes.BOOL
            user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.UnregisterHotKey.restype = wintypes.BOOL
            user32.GetMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG),
                wintypes.HWND,
                wintypes.UINT,
                wintypes.UINT,
            ]
            user32.GetMessageW.restype = wintypes.BOOL
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD

            self._thread_id = int(kernel32.GetCurrentThreadId())
            ok = user32.RegisterHotKey(
                None, self.HOTKEY_ID, MOD_NOREPEAT | self.modifiers, self.virtual_key
            )
            self._registered = bool(ok)
            if not ok:
                self.error = (
                    f"{self.name} 已被其他程序占用（错误 {ctypes.get_last_error()}）。"
                )
                return
            self._ready.set()

            while not self._stop.is_set():
                msg = wintypes.MSG()
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    break
                if msg.message == WM_HOTKEY and int(msg.wParam) == self.HOTKEY_ID:
                    self.events.put(self.name)
            user32.UnregisterHotKey(None, self.HOTKEY_ID)
        except Exception as exc:  # pragma: no cover - Windows-only integration
            self.error = f"全局热键初始化失败：{exc}"
            self._ready.set()
        finally:
            self._registered = False


def is_windows() -> bool:
    return ctypes.sizeof(ctypes.c_void_p) == 8 and hasattr(ctypes, "WinDLL")
