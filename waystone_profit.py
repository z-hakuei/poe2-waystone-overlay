"""Local profit ledger for auto-crafting packs.

Revenue uses Trade2 suggestions plus editable conservative fallback rules for
maps rejected by the local prefilter.  Chaos and Divine equivalents use the
shared poe.ninja cross-rates already fetched by the app.  Costs cover actual
orb use plus an optional per-60-map-pack purchase cost.  The ledger stays under
%LOCALAPPDATA% and never contains clipboard text.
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
RULES_VERSION = 2
ORB_RATE_IDS: dict[str, str] = {
    "alchemy": "alch",
    "exalt": "exalted",
    "vaal": "vaal",
}

# Editable defaults for maps that did not pass the local prefilter.  These are
# deliberately conservative estimates, not observed Trade2 listings.
DEFAULT_FALLBACK_RULES: dict[str, dict[str, Any]] = {
    "14": {"amount": 0.0, "unit": "C", "per_maps": 1},      # 不计价
    "15": {"amount": 2.0, "unit": "D", "per_maps": 60},    # 2D / 60 张
    "16": {"amount": 2.0, "unit": "C", "per_maps": 1},     # 2C / 张
}
ACQUISITION_PACK_SIZE = 60
HISTORY_PACK_SIZE = 60
HISTORY_OUTCOMES = frozenset({"finished", "stopped", "error"})
DEFAULT_ACQUISITION_COST: dict[str, Any] = {"amount": 0.0, "unit": "C"}


def default_fallback_rules() -> dict[str, dict[str, Any]]:
    return {key: dict(value) for key, value in DEFAULT_FALLBACK_RULES.items()}


def default_acquisition_cost() -> dict[str, Any]:
    return dict(DEFAULT_ACQUISITION_COST)


def normalize_acquisition_cost(value: Any) -> dict[str, Any] | None:
    """Validate the editable purchase cost of one 60-map pack."""
    if not isinstance(value, Mapping):
        return None
    try:
        amount = float(value.get("amount"))
    except (TypeError, ValueError):
        return None
    unit = str(value.get("unit", "C"))
    if (not math.isfinite(amount) or amount < 0 or amount > 1_000_000
            or unit not in ("C", "D")):
        return None
    return {"amount": amount, "unit": unit}


def acquisition_cost_chaos(crafted: int, config: Mapping[str, Any] | None,
                           chaos_divine: float | None) -> float | None:
    """Allocate one pack's purchase cost by the maps actually crafted."""
    raw = config if config is not None else default_acquisition_cost()
    clean = normalize_acquisition_cost(raw) or default_acquisition_cost()
    amount = float(clean["amount"])
    if amount == 0:
        return 0.0
    if clean["unit"] == "D":
        if chaos_divine is None:
            return None
        amount *= chaos_divine
    try:
        maps = max(0, int(crafted))
    except (TypeError, ValueError):
        maps = 0
    return amount * maps / ACQUISITION_PACK_SIZE


def normalize_fallback_rules(value: Any) -> dict[str, dict[str, Any]] | None:
    """Validate editable tier rules; ``None`` means the stored value is invalid."""
    if not isinstance(value, Mapping):
        return None
    out: dict[str, dict[str, Any]] = {}
    for tier in ("14", "15", "16"):
        raw = value.get(tier)
        if not isinstance(raw, Mapping):
            return None
        try:
            amount = float(raw.get("amount"))
            per_maps = int(raw.get("per_maps"))
        except (TypeError, ValueError):
            return None
        unit = str(raw.get("unit", "C"))
        if (not math.isfinite(amount) or amount < 0 or amount > 1_000_000
                or per_maps < 1 or per_maps > 1_000_000
                or unit not in ("C", "D")):
            return None
        out[tier] = {"amount": amount, "unit": unit, "per_maps": per_maps}
    return out


def use_profit_rules(rules: Mapping[str, Mapping[str, Any]] | None) -> dict[str, dict[str, Any]]:
    clean = normalize_fallback_rules(rules)
    return clean if clean is not None else default_fallback_rules()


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


def chaos_per_divine(primary_per_unit: Mapping[str, float] | None) -> float | None:
    """Return how many Chaos one Divine is worth in the shared rate snapshot."""
    rates = primary_per_unit or {}
    try:
        chaos = float(rates.get("chaos", 0))
        divine = float(rates.get("divine", 0))
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(chaos) and math.isfinite(divine)) or chaos <= 0 or divine <= 0:
        return None
    return divine / chaos


def tier_fallback_chaos(tier: int, chaos_divine: float | None,
                        rules: Mapping[str, Mapping[str, Any]] | None = None) -> float | None:
    """Value of one locally prefiltered map under the user's tier rules."""
    clean = normalize_fallback_rules(rules) if rules is not None else default_fallback_rules()
    if clean is None:
        clean = default_fallback_rules()
    rule = clean.get(str(tier))
    if rule is None:
        return None
    amount = float(rule["amount"])
    per_maps = int(rule["per_maps"])
    if rule["unit"] == "D":
        if chaos_divine is None:
            return None
        amount *= chaos_divine
    return amount / per_maps


@dataclass(frozen=True)
class RunSummary:
    crafted: int
    trade2_priced: int
    rule_valued: int
    rule_zero: int
    unpriced: int
    revenue_chaos: float
    rule_value_chaos: float
    orb_cost_chaos: float | None
    acquisition_cost_chaos: float | None
    cost_chaos: float | None
    net_chaos: float | None
    rule_tiers: tuple[tuple[int, int], ...]
    # Completed maps with no usable Trade2 price and no applicable tier
    # fallback (pending / failed / no_match / malformed rows).  Such a round
    # is incomplete and must not enter the historical average as if the
    # missing sales were genuinely worth zero.
    unresolved: int = 0

    @property
    def priced(self) -> int:
        """Maps with an observed or positive rule-based valuation."""
        return self.trade2_priced + self.rule_valued

    @property
    def complete(self) -> bool:
        return self.crafted > 0 and self.unresolved == 0


@dataclass(frozen=True)
class HistorySummary:
    runs: int
    maps: int
    trade2_priced: int
    rule_valued: int
    rule_zero: int
    unpriced: int
    revenue_chaos: float
    rule_value_chaos: float
    orb_cost_chaos: float | None
    acquisition_cost_chaos: float | None
    cost_chaos: float | None
    net_chaos: float | None
    average_per_60_chaos: float | None
    average_gross_per_60_chaos: float
    rule_tiers: tuple[tuple[int, int], ...]
    finished_runs: int = 0
    stopped_runs: int = 0
    error_runs: int = 0
    excluded_runs: int = 0
    excluded_maps: int = 0
    excluded_unresolved: int = 0

    @property
    def priced(self) -> int:
        return self.trade2_priced + self.rule_valued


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
                  orb_costs: Mapping[str, float] | None,
                  chaos_divine: float | None = None,
                  rules: Mapping[str, Mapping[str, Any]] | None = None,
                  acquisition: Mapping[str, Any] | None = None) -> RunSummary:
    maps = run.get("maps") if isinstance(run.get("maps"), list) else []
    clean_rules = (normalize_fallback_rules(rules) if rules is not None
                   else default_fallback_rules())
    if clean_rules is None:
        clean_rules = default_fallback_rules()
    prices: list[float] = []
    trade2_priced = 0
    rule_valued = 0
    rule_zero = 0
    fallback_covered = 0
    rule_value_chaos = 0.0
    rule_tiers: dict[int, int] = {}
    for item in maps:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if status == "ok":
            value = item.get("price_chaos")
            if isinstance(value, (int, float)) and math.isfinite(float(value)) and float(value) >= 0:
                prices.append(float(value))
                trade2_priced += 1
            continue
        if status != "prefiltered":
            continue
        try:
            tier = int(item.get("tier"))
        except (TypeError, ValueError):
            continue
        if str(tier) not in clean_rules:
            continue
        fallback_covered += 1
        fallback = tier_fallback_chaos(tier, chaos_divine, clean_rules)
        if fallback is None:
            continue
        rule_tiers[tier] = rule_tiers.get(tier, 0) + 1
        if fallback > 0:
            rule_valued += 1
            rule_value_chaos += fallback
        else:
            rule_zero += 1
    try:
        crafted = max(0, int(run.get("crafted", 0)))
    except (TypeError, ValueError):
        crafted = 0
    revenue = float(sum(prices)) + rule_value_chaos
    valued = min(crafted, trade2_priced + rule_valued + rule_zero)
    orb_cost: float | None = None
    if orb_costs is not None:
        try:
            orb_cost = sum(_actions(run)[orb] * float(orb_costs[orb]) for orb in ORB_RATE_IDS)
        except (KeyError, TypeError, ValueError):
            orb_cost = None
    acquisition_cost = acquisition_cost_chaos(crafted, acquisition, chaos_divine)
    cost = (orb_cost + acquisition_cost
            if orb_cost is not None and acquisition_cost is not None else None)
    unresolved = max(0, crafted - min(crafted, trade2_priced + fallback_covered))
    return RunSummary(
        crafted=crafted, trade2_priced=trade2_priced, rule_valued=rule_valued,
        rule_zero=rule_zero, unpriced=max(0, crafted - valued),
        revenue_chaos=revenue, rule_value_chaos=rule_value_chaos,
        orb_cost_chaos=orb_cost, acquisition_cost_chaos=acquisition_cost,
        cost_chaos=cost,
        net_chaos=(revenue - cost) if cost is not None else None,
        rule_tiers=tuple(sorted(rule_tiers.items())),
        unresolved=unresolved,
    )


def summarize_history(runs: Iterable[Mapping[str, Any]],
                      orb_costs: Mapping[str, float] | None,
                      chaos_divine: float | None = None,
                      rules: Mapping[str, Mapping[str, Any]] | None = None,
                      acquisition: Mapping[str, Any] | None = None) -> HistorySummary:
    """Scale all completed-map profit to a 60-map average.

    Only *complete* ended runs contribute.  A round is complete when every
    completed map has a usable valuation (a numeric Trade2 result or an
    applicable tier fallback).  A round with any pending/failed/no-match/
    otherwise unpriced map is excluded in full: counting its missing sales as
    zero would bias the average downward, especially after a rate-limit or
    network incident.  Finished, manually stopped and error-aborted rounds
    all remain eligible when complete.  Only maps whose final Vaal validation
    completed are in ``crafted``; the unfinished current map is not counted
    in the denominator, while orbs already spent remain in recorded cost.
    Runs without a completed map and currently running runs do not enter.
    """
    totals: list[RunSummary] = []
    finished_runs = stopped_runs = error_runs = 0
    excluded_runs = excluded_maps = excluded_unresolved = 0
    for run in runs:
        if not isinstance(run, dict):
            continue
        outcome = run.get("outcome")
        if outcome not in HISTORY_OUTCOMES:
            continue
        try:
            crafted = int(run.get("crafted", 0) or 0)
        except (TypeError, ValueError):
            crafted = 0
        if crafted <= 0:
            continue
        summary = summarize_run(run, orb_costs, chaos_divine, rules, acquisition)
        if not summary.complete:
            excluded_runs += 1
            excluded_maps += summary.crafted
            excluded_unresolved += summary.unresolved
            continue
        totals.append(summary)
        if outcome == "finished":
            finished_runs += 1
        elif outcome == "stopped":
            stopped_runs += 1
        else:
            error_runs += 1
    maps = sum(item.crafted for item in totals)
    revenue = sum(item.revenue_chaos for item in totals)
    orb_cost = (sum(item.orb_cost_chaos for item in totals)
                if all(item.orb_cost_chaos is not None for item in totals) else None)
    acquisition_cost = (sum(item.acquisition_cost_chaos for item in totals)
                        if all(item.acquisition_cost_chaos is not None for item in totals)
                        else None)
    cost = sum(item.cost_chaos for item in totals) if all(item.cost_chaos is not None for item in totals) else None
    net = (revenue - cost) if cost is not None else None
    rule_tiers: dict[int, int] = {}
    for item in totals:
        for tier, count in item.rule_tiers:
            rule_tiers[tier] = rule_tiers.get(tier, 0) + count
    return HistorySummary(
        runs=len(totals), maps=maps,
        trade2_priced=sum(item.trade2_priced for item in totals),
        rule_valued=sum(item.rule_valued for item in totals),
        rule_zero=sum(item.rule_zero for item in totals),
        unpriced=sum(item.unpriced for item in totals),
        revenue_chaos=revenue,
        rule_value_chaos=sum(item.rule_value_chaos for item in totals),
        orb_cost_chaos=orb_cost, acquisition_cost_chaos=acquisition_cost,
        cost_chaos=cost, net_chaos=net,
        average_per_60_chaos=(net * HISTORY_PACK_SIZE / maps) if net is not None and maps else None,
        average_gross_per_60_chaos=(revenue * HISTORY_PACK_SIZE / maps) if maps else 0.0,
        rule_tiers=tuple(sorted(rule_tiers.items())),
        finished_runs=finished_runs, stopped_runs=stopped_runs, error_runs=error_runs,
        excluded_runs=excluded_runs, excluded_maps=excluded_maps,
        excluded_unresolved=excluded_unresolved,
    )


class ProfitLedger:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else profit_path()
        self.runs: list[dict[str, Any]] = []
        self.fallback_rules = default_fallback_rules()
        self.acquisition_cost = default_acquisition_cost()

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
        rules = normalize_fallback_rules(raw.get("fallback_rules"))
        self.fallback_rules = rules if rules is not None else default_fallback_rules()
        # v2: the default T15 denominator was corrected from 120 to 60 maps.
        # Migrate the old saved default (120) once; other edited values stay.
        try:
            saved_rules_version = int(raw.get("rules_version", 1))
        except (TypeError, ValueError):
            saved_rules_version = 1
        if saved_rules_version < RULES_VERSION and self.fallback_rules["15"]["per_maps"] == 120:
            self.fallback_rules["15"]["per_maps"] = 60
        acquisition = normalize_acquisition_cost(raw.get("acquisition_cost"))
        self.acquisition_cost = acquisition if acquisition is not None else default_acquisition_cost()
        return True

    def save(self) -> bool:
        completed = [r for r in self.runs if r.get("outcome") != "running"]
        target = self.path
        tmp = target.with_name(target.name + ".tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"schema": SCHEMA, "runs": completed,
                                       "fallback_rules": self.fallback_rules,
                                       "acquisition_cost": self.acquisition_cost,
                                       "rules_version": RULES_VERSION},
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

    def map_record(self, run: dict[str, Any], index: int, *,
                   tier: int | None = None) -> dict[str, Any]:
        maps = run.setdefault("maps", [])
        for item in maps:
            if item.get("index") == index:
                if tier is not None and item.get("tier") is None:
                    item["tier"] = int(tier)
                return item
        item = {"index": int(index), "status": "pending", "price_chaos": None}
        if tier is not None:
            item["tier"] = int(tier)
        maps.append(item)
        return item

    def set_map(self, run: dict[str, Any], index: int, status: str,
                price_chaos: float | None = None, *,
                tier: int | None = None) -> None:
        item = self.map_record(run, index, tier=tier)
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

    Every ended run (finished, stopped or error) with at least one completed
    map is imported.  A lookup belongs to the latest run started no later than
    its timestamp and before the following run start.  This is how existing
    complete 60-map packs can immediately participate in the 60-map average.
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
                if done.group(1) in HISTORY_OUTCOMES and int(done.group(3)) > 0:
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
            item_info = record.get("item") if isinstance(record.get("item"), dict) else {}
            try:
                tier = (int(item_info.get("tier"))
                        if item_info.get("tier") is not None else None)
            except (TypeError, ValueError):
                tier = None
            maps_by_index[index] = {
                "index": index,
                "status": "ok" if isinstance(suggested, (int, float)) else str(record.get("status", "unpriced")),
                "price_chaos": float(suggested) if isinstance(suggested, (int, float)) else None,
                "tier": tier,
            }
        crafted_cells = run.get("crafted_cells") or set(range(run["crafted"]))
        maps = [maps_by_index.get(i, {"index": i, "status": "unpriced",
                                      "price_chaos": None, "tier": None})
                for i in sorted(crafted_cells)]
        by_run.append({
            "run_id": f"pre-{int(start)}-{run['crafted']}",
            "started_at": _dt.datetime.fromtimestamp(start).astimezone().isoformat(timespec="seconds"),
            "finished_at": _dt.datetime.fromtimestamp(run["end_epoch"]).astimezone().isoformat(timespec="seconds"),
            "outcome": run["outcome"],
            "identified": run["identified"], "crafted": run["crafted"],
            "actions": {orb: int(run["actions"].get(orb, 0)) for orb in ORB_RATE_IDS},
            "maps": maps,
        })
    return by_run


def fill_missing_tiers(runs: Iterable[dict[str, Any]],
                       history_records: Iterable[dict[str, Any]]) -> int:
    """Backfill tier on maps saved by the first profit-ledger version."""
    ordered = sorted([r for r in runs if isinstance(r, dict)],
                     key=lambda r: str(r.get("started_at", "")))
    records = list(history_records)
    fixed = 0
    for pos, run in enumerate(ordered):
        maps = run.get("maps") if isinstance(run.get("maps"), list) else []
        missing = [m for m in maps if isinstance(m, dict) and m.get("tier") is None]
        if not missing:
            continue
        try:
            start = _dt.datetime.fromisoformat(str(run.get("started_at", ""))).timestamp()
        except ValueError:
            continue
        end = float("inf")
        if pos + 1 < len(ordered):
            try:
                end = _dt.datetime.fromisoformat(
                    str(ordered[pos + 1].get("started_at", ""))).timestamp()
            except ValueError:
                pass
        for item in missing:
            try:
                source = f"制图第 {int(item.get('index', 0)) + 1} 格"
            except (TypeError, ValueError):
                continue
            found: int | None = None
            for record in records:
                if str(record.get("source", "")) != source:
                    continue
                try:
                    stamp = _dt.datetime.fromisoformat(
                        str(record.get("observed_at", ""))).timestamp()
                except ValueError:
                    continue
                if not (start <= stamp < end):
                    continue
                info = record.get("item") if isinstance(record.get("item"), dict) else {}
                try:
                    found = int(info.get("tier")) if info.get("tier") is not None else None
                except (TypeError, ValueError):
                    found = None
            if found is not None:
                item["tier"] = found
                fixed += 1
    return fixed
