"""Trade-site login credential (POESESSID) helpers.

The Trade2 API allows a higher query-complexity limit for logged-in requests.
The token is a pathofexile.com session cookie, so never log it and store it
only through Windows DPAPI (per-user encryption) rather than plain text.
"""
from __future__ import annotations

import base64
import ctypes
import json
import re
from ctypes import wintypes
from pathlib import Path


_COOKIE_IN_TEXT = re.compile(
    r"POESESSID[\"']?\s*[=:]\s*[\"']?([A-Za-z0-9_%.\-=+]{16,512})", re.IGNORECASE)
_COOKIE_VALUE = re.compile(r"[A-Za-z0-9_%.\-=+]{16,512}")


def extract_poesessid(raw: str | None) -> str | None:
    """Extract a POESESSID from a raw value, an HTTP Cookie line, or JSON text."""
    text = str(raw or "").strip().replace('\\"', '"')
    if not text:
        return None
    match = _COOKIE_IN_TEXT.search(text)
    if match:
        return match.group(1)
    candidate = text.strip().strip('"\'')
    if _COOKIE_VALUE.fullmatch(candidate):
        return candidate
    return None


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


_CRYPT32 = ctypes.WinDLL("crypt32", use_last_error=True)
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
_CRYPT32.CryptProtectData.argtypes = [
    ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.c_void_p,
    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
]
_CRYPT32.CryptProtectData.restype = wintypes.BOOL
_CRYPT32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
]
_CRYPT32.CryptUnprotectData.restype = wintypes.BOOL
_KERNEL32.LocalFree.argtypes = [ctypes.c_void_p]
_KERNEL32.LocalFree.restype = ctypes.c_void_p

_DPAPI_FLAG = 0x01  # CRYPTPROTECT_UI_FORBIDDEN


def _protect(text: str) -> str:
    data = text.encode("utf-8")
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    blob_out = _DataBlob()
    if not _CRYPT32.CryptProtectData(
            ctypes.byref(blob_in), "WaystoneOverlay POESESSID", None, None, None,
            _DPAPI_FLAG, ctypes.byref(blob_out)):
        raise OSError(f"Windows DPAPI encrypt failed: {ctypes.get_last_error()}")
    try:
        encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return base64.b64encode(encrypted).decode("ascii")
    finally:
        _KERNEL32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _unprotect(encoded: str) -> str:
    data = base64.b64decode(encoded)
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    blob_out = _DataBlob()
    if not _CRYPT32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None,
            _DPAPI_FLAG, ctypes.byref(blob_out)):
        raise OSError(f"Windows DPAPI decrypt failed: {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
    finally:
        _KERNEL32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def save_poesessid(path: str | Path, token: str) -> None:
    """Encrypt with the current Windows user's DPAPI and atomically write."""
    value = extract_poesessid(token)
    if value is None:
        raise ValueError("POESESSID 格式看起来不对。")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "method": "windows-dpapi", "ciphertext": _protect(value)}
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)


def load_poesessid(path: str | Path) -> str | None:
    """Return the decrypted token, or None if missing/corrupt/other user."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.get("method") != "windows-dpapi":
            return None
        token = _unprotect(str(data["ciphertext"]))
        return token if extract_poesessid(token) else None
    except Exception:
        return None


def clear_poesessid(path: str | Path) -> None:
    for file in (Path(path), Path(str(path) + ".tmp")):
        try:
            file.unlink(missing_ok=True)
        except OSError:
            pass
