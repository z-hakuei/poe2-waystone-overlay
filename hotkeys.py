"""A single global hotkey for the manually triggered clipboard read.

Uses the Windows RegisterHotKey API on a dedicated message-loop thread.  It
does not install a keyboard hook, swallow keys, or read the clipboard by
itself; it just places one token in a queue for each F8 press by the user.
"""

from __future__ import annotations

import ctypes
import queue
import threading
import time
from ctypes import wintypes
from typing import Optional


WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_NOREPEAT = 0x4000


class GlobalHotkey:
    """Register one hotkey and surface presses through ``events``."""

    HOTKEY_ID = 0x51A7

    def __init__(self, virtual_key: int = 0x77, name: str = "F8") -> None:
        self.virtual_key = virtual_key
        self.name = name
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
                None, self.HOTKEY_ID, MOD_NOREPEAT, self.virtual_key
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
