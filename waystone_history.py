"""Append-only local lookup history.

Every completed lookup is kept, including no-match and cached results, plus
waystones rejected by the local prefilter (with no price, not a zero price).
The full copied item text is included so future reports can learn from explicit
modifier names (the older overlay.log only contains numeric attributes).
Nothing here is uploaded; the file stays under the current Windows profile.
"""
from __future__ import annotations

import datetime
import json
import os
import threading
from pathlib import Path
from typing import Any

HISTORY_SCHEMA = 1


def history_path() -> Path:
    """History file; WAYSTONE_OVERLAY_HISTORY isolates tests."""
    override = os.environ.get("WAYSTONE_OVERLAY_HISTORY")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
    return base / "history.jsonl"


class HistoryStore:
    """Append one JSON object per lookup; never drop successful observations."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else history_path()
        self._lock = threading.Lock()

    def _append(self, entry: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()

    @staticmethod
    def _stamp() -> str:
        return datetime.datetime.now().astimezone().isoformat(timespec="seconds")

    @staticmethod
    def _item(stats: Any) -> dict[str, Any]:
        item = dict(stats.as_dict())
        item["raw_text"] = stats.raw_text
        return item

    def record_result(self, result: Any, *, source: str = "",
                      from_cache: bool = False) -> None:
        price = {
            "total": result.total,
            "sample_size": result.sample_size,
            "suggested_chaos": result.suggested_chaos,
            "median_chaos": result.median_chaos,
            "min_chaos": result.min_chaos,
            "suggested_display": result.suggested_display,
            "median_display": result.median_display,
            "min_display": result.min_display,
            "listings": result.listings,
            "trade_url": result.trade_url,
        }
        self._append({
            "schema": HISTORY_SCHEMA,
            "observed_at": self._stamp(),
            "status": "ok" if result.total > 0 else "no_match",
            "source": source,
            "mod_filter": result.mod_filter,
            "from_cache": bool(from_cache),
            "item": self._item(result.stats),
            "price": price,
        })

    def record_error(self, stats: Any, *, source: str = "",
                     mod_filter: str = "auto", message: str = "") -> None:
        """Keep failed lookups too: an unknown price may still be valuable."""
        self._append({
            "schema": HISTORY_SCHEMA,
            "observed_at": self._stamp(),
            "status": "error",
            "source": source,
            "mod_filter": mod_filter,
            "from_cache": False,
            "item": self._item(stats),
            "error": str(message)[:500],
        })

    def record_prefiltered(self, stats: Any, *, source: str = "",
                           reasons: tuple[str, ...] = (),
                           allowed_counts: tuple[int, ...] = (),
                           rule_name: str = "",
                           custom_patterns: tuple[str, ...] = ()) -> None:
        """Keep locally rejected waystones too: the price is unknown, not zero.

        This is what lets a later report check whether the prefilter missed a
        valuable item, and lets us improve the rules using the full raw text.
        """
        self._append({
            "schema": HISTORY_SCHEMA,
            "observed_at": self._stamp(),
            "status": "prefiltered",
            "source": source,
            "mod_filter": "auto",
            "from_cache": False,
            "item": self._item(stats),
            "prefilter": {
                "rule": rule_name,
                "allowed_mod_counts": list(allowed_counts),
                "rule_reasons": list(reasons),
                "candidate": False,
                "custom_patterns": list(custom_patterns),
            },
        })


def load_records(path: Path | str | None = None) -> list[dict[str, Any]]:
    """Best-effort reader; malformed/partial lines are ignored."""
    p = Path(path) if path is not None else history_path()
    if not p.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records
