"""Local, zero-API-call prefilter for valuable waystone candidates.

The rule is deliberately high-recall and is based on the 2027-01-01 history
report (see waystone-history-report-2027-01-01.md).  It is only a coarse
candidate mark: a candidate still has to be price-checked, and a match is not
a promise that the map is worth 5C.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from waystone_api import WaystoneStats

RULE_NAME = "历史高召回规则 2027-01-01"
DEFAULT_COUNTS: frozenset[int] = frozenset({6, 7, 8})


@dataclass(frozen=True)
class PrefilterDecision:
    candidate: bool
    rule_reasons: tuple[str, ...]
    mod_count: int | None
    mod_count_exact: bool
    allowed_counts: tuple[int, ...]


def _at_least(value: float | None, threshold: float) -> bool:
    return value is not None and value >= threshold


def rule_reasons(stats: WaystoneStats) -> tuple[str, ...]:
    """Return human-readable reasons the historical high-recall rule hit."""
    reasons: list[str] = []
    if stats.tier >= 16:
        reasons.append("T16+")
    if _at_least(stats.monster_rarity, 60):
        reasons.append("怪物稀有度≥60")
    if _at_least(stats.monster_effectiveness, 31):
        reasons.append("怪物效能≥31")
    if _at_least(stats.drop_chance, 135):
        reasons.append("掉落機率≥135")
    if _at_least(stats.item_rarity, 55):
        reasons.append("物品稀有度≥55")
    if _at_least(stats.pack_size, 32):
        reasons.append("怪群大小≥32")
    if _at_least(stats.item_rarity, 42) and _at_least(stats.monster_rarity, 42):
        reasons.append("物品稀有度≥42且怪物稀有度≥42")
    return tuple(reasons)


def classify(stats: WaystoneStats,
             allowed_counts: Iterable[int] = DEFAULT_COUNTS) -> PrefilterDecision:
    """Classify locally; never performs network/API calls.

    Default counts are 6 (补漏), 7 and 8.  History shows that restricting to
    7/8 only would miss twelve >=5C six-mod examples (all T16 or high monster
    stats), hence the default-on 6-mod safety net.  If the parser could only
    estimate the affix count, do not trust the count as a hard gate — let the
    historical rule decide so a valuable map is not dropped by a bad count.
    """
    reasons = rule_reasons(stats)
    allowed = tuple(sorted(set(int(x) for x in allowed_counts)))
    count = stats.mod_count
    if not reasons or not allowed:
        count_ok = False
    elif not stats.mod_count_is_exact:
        count_ok = True  # unknown/estimated count: rule-only fallback
    else:
        count_ok = count in allowed
    return PrefilterDecision(
        candidate=bool(reasons) and count_ok,
        rule_reasons=reasons,
        mod_count=count,
        mod_count_exact=bool(stats.mod_count_is_exact),
        allowed_counts=allowed,
    )
