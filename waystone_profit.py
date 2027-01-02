"""Local profit ledger for auto-crafting packs.

Revenue is deliberately conservative: only maps that produced a Trade2
suggested listing price contribute.  Currency costs use the shared poe.ninja
cross-rates already used to display prices in Divine / Chaos / Exalted.
The ledger stays under %LOCALAPPDATA% and never contains clipboard text.
"""
from __future__ import annotations

import ast
import datetime as _dt
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping


SCHEMA = 1
ORB_RATE_IDS: dict[str, str] = {
    "alchemy": "alch",
    "exalt": "exalted",
    "vaal": "vaal",
}


def profit_path() -> Path:
    override = os.environ.get("WAYSTONE_OVERLAY_PROFIT")
    if override:
        return Path(override)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "WaystoneOverlay"
    return base / "profit.json"


def _iso(dt: _dt.datetime | None = None) -> str:
    value = dt or _dt.datetime.now().astimezone()
    if value.tzinfo is None:
        value = value.astimezone()
    return value.isoformat(timespec="seconds")


def orb_costs_chaos(primary_per_unit: Mapping[str, float] | None) -> dict[str, float] | None:
    """Return Chaos cost of one of each orb from a poe.ninja rate snapshot."""
    rates = primary_per_unit or {}
    try:
        chaos = float(rates.get("chaos", 0))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(chaos) or chaos <= 0:
        return None
    out: dict[str, float] = {}
    for orb, key in ORB_RATE_IDS.items():
        try:
            value = float(rates.get(key, 0))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or value <= 0:
            return None
        out[orb] = value / chaos
    return out


@dataclass(frozen=True)
class RunSummary:
    crafted: int
    priced: int
    unpriced: int
    revenue_chaos: float
    cost_chaos: float | None
    net_chaos: float | None


@dataclass(frozen=True)
class HistorySummary:
    runs: int
    maps: int
    priced: int
    revenue_chaos: float
    cost_chaos: float | None
    net_chaos: float | None
    average_per_120_chaos: float | None
    average_gross_per_120_chaos: float


def _actions(run: Mapping[str, Any]) -> dict[str, int]:
    raw = run.get("actions")
    if not isinstance(raw, dict):
        return {orb: 0 for orb in ORB_RATE_IDS}
    out: dict[str, int] = {}
    for orb in ORB_RATE_IDS:
        try:
            out[orb] = max(0, int(raw.get(orb, 0)))
        except (TypeError, ValueError):
            out[orb] = 0
    return out


def summarize_run(run: Mapping[str, Any],
                  orb_costs: Mapping[str, float] | None) -> RunSummary:
    maps = run.get("maps") if isinstance(run.get("maps"), list) else []
    prices: list[float] = []
    for item in maps:
        if not isinstance(item, dict) or item.get("status") != "ok":
            continue
        value = item.get("price_chaos")
        if isinstance(value, (int, float)) and math.isfinite(float(value)) and float(value) >= 0:
            prices.append(float(value))
    try:
        crafted = max(0, int(run.get("crafted", 0)))
    except (TypeError, ValueError):
        crafted = 0
    revenue = float(sum(prices))
    priced = min(len(prices), crafted)
    cost: float | None = None
    if orb_costs is not None:
        try:
            cost = sum(_actions(run)[orb] * float(orb_costs[orb]) for orb in ORB_RATE_IDS)
        except (KeyError, TypeError, ValueError):
            cost = None
    return RunSummary(
        crafted=crafted, priced=priced, unpriced=max(0, crafted - priced),
        revenue_chaos=revenue, cost_chaos=cost,
        net_chaos=(revenue - cost) if cost is not None else None,
    )


def summarize_history(runs: Iterable[Mapping[str, Any]],
                      orb_costs: Mapping[str, float] | None) -> HistorySummary:
    """Scale all completed packs to a 120-map average.

    Only outcome=finished runs count.  Stopped/error runs remain visible as
    the current pack when they are latest, but are excluded from the history
    baseline to avoid biasing it with test/abandoned partial packs.
    """
    finished = [run for run in runs
                if isinstance(run, dict) and run.get("outcome") == "finished"
                and int(run.get("crafted", 0) or 0) > 0]
    totals = [summarize_run(run, orb_costs) for run in finished]
    maps = sum(item.crafted for item in totals)
    revenue = sum(item.revenue_chaos for item in totals)
    cost = sum(item.cost_chaos for item in totals) if all(item.cost_chaos is not None for item in totals) else None
    net = (revenue - cost) if cost is not None else None
    return HistorySummary(
        runs=len(finished), maps=maps, priced=sum(item.priced for item in totals),
        revenue_chaos=revenue, cost_chaos=cost, net_chaos=net,
        average_per_120_chaos=(net * 120.0 / maps) if net is not None and maps else None,
        average_gross_per_120_chaos=(revenue * 120.0 / maps) if maps else 0.0,
    )


class ProfitLedger:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else profit_path()
        self.runs: list[dict[str, Any]] = []

    def load(self) -> bool:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return False
        if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
            return False
        runs = raw.get("runs")
        if not isinstance(runs, list):
            return False
        self.runs = [r for r in runs if isinstance(r, dict)]
        return True

    def save(self) -> bool:
        completed = [r for r in self.runs if r.get("outcome") != "running"]
        target = self.path
        tmp = target.with_name(target.name + ".tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"schema": SCHEMA, "runs": completed},
                                      ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(target)
            return True
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def begin_run(self, *, started_at: _dt.datetime | None = None) -> dict[str, Any]:
        run: dict[str, Any] = {
            "run_id": _dt.datetime.now().strftime("%Y%m%dT%H%M%S%f"),
            "started_at": _iso(started_at),
            "finished_at": None,
            "outcome": "running",
            "identified": 0,
            "crafted": 0,
            "actions": {orb: 0 for orb in ORB_RATE_IDS},
            "maps": [],
        }
        self.runs.append(run)
        return run

    def find(self, run_id: str) -> dict[str, Any] | None:
        for run in self.runs:
            if run.get("run_id") == run_id:
                return run
        return None

    def action(self, run: dict[str, Any], orb: str) -> None:
        if orb in ORB_RATE_IDS:
            run.setdefault("actions", {})[orb] = int(run.get("actions", {}).get(orb, 0)) + 1

    def map_record(self, run: dict[str, Any], index: int) -> dict[str, Any]:
        maps = run.setdefault("maps", [])
        for item in maps:
            if item.get("index") == index:
                return item
        item = {"index": int(index), "status": "pending", "price_chaos": None}
        maps.append(item)
        return item

    def set_map(self, run: dict[str, Any], index: int, status: str,
                price_chaos: float | None = None) -> None:
        item = self.map_record(run, index)
        item["status"] = status
        try:
            value = float(price_chaos) if price_chaos is not None else None
        except (TypeError, ValueError):
            value = None
        item["price_chaos"] = value if value is None or math.isfinite(value) else None
        if run.get("outcome") not in (None, "running"):
            self.save()

    def finish_run(self, run: dict[str, Any], *, outcome: str, identified: int,
                   crafted: int, actions: Mapping[str, int],
                   finished_at: _dt.datetime | None = None) -> bool:
        run.update({
            "finished_at": _iso(finished_at), "outcome": outcome,
            "identified": int(identified), "crafted": int(crafted),
            "actions": {orb: int(actions.get(orb, 0)) for orb in ORB_RATE_IDS},
        })
        if int(crafted) <= 0:
            try:
                self.runs.remove(run)
            except ValueError:
                pass
            return False
        return self.save()


_LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (.*)$")
_LOG_DONE = re.compile(
    r"^craft done outcome=(\w+) identified=(\d+) crafted=(\d+) actions=(\{[^{}]*\})")
_SOURCE_CELL = re.compile(r"^制图第 (\d+) 格$")


def bootstrap_from_logs(history_records: Iterable[dict[str, Any]],
                        log_text: str) -> list[dict[str, Any]]:
    """Seed completed-pack history from logs written before this feature existed.

    Only finished runs with at least one crafted map are imported.  A lookup
    belongs to the latest run started no later than its timestamp and before
    the following run start.  This is how the existing two complete 60-map
    packs can immediately participate in the 120-map average.
    """
    history_records = list(history_records)
    starts: list[float] = []
    raw_runs: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in log_text.splitlines():
        match = _LOG_LINE.match(line)
        if not match:
            continue
        try:
            at = _dt.datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
            epoch = at.timestamp()
        except ValueError:
            continue
        message = match.group(2)
        if message.startswith("craft start"):
            starts.append(epoch)
            current = {"start_epoch": epoch, "crafted_cells": set()}
        elif current is not None and message.startswith("craft map done cell="):
            try:
                current["crafted_cells"].add(int(message.split("=", 1)[1]) - 1)
            except ValueError:
                pass
        elif current is not None and message.startswith("craft done outcome="):
            done = _LOG_DONE.match(message)
            if done:
                try:
                    actions = ast.literal_eval(done.group(4))
                except (ValueError, SyntaxError):
                    actions = {}
                if done.group(1) == "finished" and int(done.group(3)) > 0:
                    raw_runs.append({
                        **current, "outcome": done.group(1),
                        "identified": int(done.group(2)), "crafted": int(done.group(3)),
                        "actions": actions, "end_epoch": epoch,
                    })
            current = None
    by_run: list[dict[str, Any]] = []
    for run in raw_runs:
        start = run["start_epoch"]
        later = [s for s in starts if s > start]
        end = min(later) if later else float("inf")
        maps_by_index: dict[int, dict[str, Any]] = {}
        for record in history_records:
            if not isinstance(record, dict):
                continue
            match = _SOURCE_CELL.match(str(record.get("source", "")))
            if not match:
                continue
            try:
                observed = _dt.datetime.fromisoformat(str(record.get("observed_at", "")))
            except ValueError:
                continue
            stamp = observed.timestamp()
            if not (start <= stamp < end):
                continue
            index = int(match.group(1)) - 1
            price = record.get("price") if isinstance(record.get("price"), dict) else {}
            suggested = price.get("suggested_chaos") if record.get("status") == "ok" else None
            maps_by_index[index] = {
                "index": index,
                "status": "ok" if isinstance(suggested, (int, float)) else str(record.get("status", "unpriced")),
                "price_chaos": float(suggested) if isinstance(suggested, (int, float)) else None,
            }
        crafted_cells = run.get("crafted_cells") or set(range(run["crafted"]))
        maps = [maps_by_index.get(i, {"index": i, "status": "unpriced", "price_chaos": None})
                for i in sorted(crafted_cells)]
        by_run.append({
            "run_id": f"pre-{int(start)}-{run['crafted']}",
            "started_at": _dt.datetime.fromtimestamp(start).astimezone().isoformat(timespec="seconds"),
            "finished_at": _dt.datetime.fromtimestamp(run["end_epoch"]).astimezone().isoformat(timespec="seconds"),
            "outcome": "finished",
            "identified": run["identified"], "crafted": run["crafted"],
            "actions": {orb: int(run["actions"].get(orb, 0)) for orb in ORB_RATE_IDS},
            "maps": maps,
        })
    return by_run
