"""Persist the current selection calibration and the saved full-backpack preset.

The saved data contains only screen coordinates and grid pitch, never clipboard
text or account data.  Coordinates are absolute physical pixels, so display
geometry and the app's UI scale are stored alongside them.  If either changes,
the app ignores the old record and asks for a fresh calibration instead of
blindly moving the mouse to stale positions.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Any

import waystone_craft as wc


CALIBRATION_SCHEMA = 1
SCAN_POINTS = ("start", "first_end", "last_end")
ORB_KEYS = tuple(wc.ORB_KEYS)


def calibration_path() -> Path:
    """Saved selection/full-bag calibration; env override isolates tests."""
    override = os.environ.get("WAYSTONE_OVERLAY_CALIBRATION")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
    return base / "calibration.json"


def _point_list(value: Any) -> list[int] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in value):
        return None
    if any(float(v) != int(v) for v in value):
        return None
    x, y = int(value[0]), int(value[1])
    if not (-100_000 <= x <= 100_000 and -100_000 <= y <= 100_000):
        return None
    return [x, y]


def _pitch_text(value: Any) -> str | None:
    if isinstance(value, str):
        try:
            numeric = float(value)
        except ValueError:
            return None
        return value.strip() if 5.0 < numeric < 500.0 else None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 5.0 < float(value) < 500.0:
            return str(int(value)) if float(value).is_integer() else str(value)
    return None


def _points_dict(value: Any) -> dict[str, list[int]] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, list[int]] = {}
    for key in SCAN_POINTS:
        point = _point_list(value.get(key))
        if point is None:
            return None
        result[key] = point
    return result


def _full_backpack(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    pitch = _pitch_text(value.get("pitch"))
    points = _points_dict(value.get("scan_points"))
    if pitch is None or points is None:
        return None
    return {"pitch": pitch, "scan_points": points}


def load_calibration(path: str | Path | None = None) -> dict[str, Any]:
    """Return validated saved data or an empty dict for absent/corrupt files."""
    target = Path(path) if path is not None else calibration_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict) or raw.get("schema") != CALIBRATION_SCHEMA:
        return {}
    out: dict[str, Any] = {"schema": CALIBRATION_SCHEMA}
    pitch = raw.get("pitch")
    if isinstance(pitch, str):
        try:
            numeric = float(pitch)
        except ValueError:
            numeric = -1.0
        if 5.0 < numeric < 500.0:
            out["pitch"] = pitch.strip()
    elif isinstance(pitch, (int, float)) and not isinstance(pitch, bool):
        if 5.0 < float(pitch) < 500.0:
            out["pitch"] = str(int(pitch)) if float(pitch).is_integer() else str(pitch)
    points = raw.get("scan_points")
    if isinstance(points, dict):
        clean_points: dict[str, list[int]] = {}
        for key in SCAN_POINTS:
            point = _point_list(points.get(key))
            if point is None:
                clean_points = {}
                break
            clean_points[key] = point
        if clean_points:
            out["scan_points"] = clean_points
    full = _full_backpack(raw.get("full_backpack"))
    if full is not None:
        out["full_backpack"] = full
    orbs = raw.get("orb_positions")
    if isinstance(orbs, dict):
        clean_orbs: dict[str, list[int]] = {}
        for key in ORB_KEYS:
            point = _point_list(orbs.get(key))
            if point is None:
                clean_orbs = {}
                break
            clean_orbs[key] = point
        if clean_orbs and len({tuple(v) for v in clean_orbs.values()}) == len(ORB_KEYS):
            out["orb_positions"] = clean_orbs
    display = raw.get("display")
    if (isinstance(display, list) and len(display) == 4
            and all(isinstance(v, int) and not isinstance(v, bool) for v in display)):
        out["display"] = list(display)
    ui_scale = raw.get("ui_scale")
    if isinstance(ui_scale, (int, float)) and not isinstance(ui_scale, bool) and ui_scale > 0:
        out["ui_scale"] = float(ui_scale)
    if raw.get("saved_at"):
        out["saved_at"] = str(raw.get("saved_at"))
    return out


def save_calibration(path: str | Path | None, *,
                     pitch: str, scan_points: dict[str, tuple[int, int]],
                     orb_positions: dict[str, tuple[int, int]] | None,
                     display: tuple[int, int, int, int], ui_scale: float,
                     full_backpack: dict[str, Any] | None = None) -> bool:
    """Atomically save the current selection and optional full-backpack preset."""
    target = Path(path) if path is not None else calibration_path()
    try:
        numeric_pitch = float(pitch)
    except (TypeError, ValueError):
        return False
    if not (5.0 < numeric_pitch < 500.0):
        return False
    points: dict[str, list[int]] = {}
    for key in SCAN_POINTS:
        if key not in scan_points:
            return False
        point = _point_list(scan_points[key])
        if point is None:
            return False
        points[key] = point
    orbs: dict[str, list[int]] | None = None
    if orb_positions is not None:
        orbs = {}
        for key in ORB_KEYS:
            point = _point_list(orb_positions.get(key))
            if point is None:
                return False
            orbs[key] = point
        if len({tuple(v) for v in orbs.values()}) != len(ORB_KEYS):
            return False
    record = {
        "schema": CALIBRATION_SCHEMA,
        "saved_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "pitch": str(pitch),
        "scan_points": points,
        "display": [int(v) for v in display],
        "ui_scale": round(float(ui_scale), 4),
    }
    if orbs is not None:
        record["orb_positions"] = orbs
    if full_backpack is not None:
        full = _full_backpack(full_backpack)
        if full is None:
            return False
        record["full_backpack"] = full
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(target)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
