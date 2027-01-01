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

RULE_NAME = "历史高召回规则 v2.1 2027-01-01 (含组合)"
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
    # T16 is a weak signal by itself: only 51/138 T16 entries in the full
    # history had median >=5C.  Require a secondary qualifier instead of
    # sending every T16 to a price lookup.  These lower bars were mined on the
    # T16-only subset (29 high T16 that no other rule caught vs 87 low T16):
    # they catch every valuable T16 in history with only 12 low T16.
    if stats.tier >= 16 and (
            _at_least(stats.monster_effectiveness, 16)
            or _at_least(stats.drop_chance, 110)
            or _at_least(stats.pack_size, 26)
            or (_at_least(stats.item_rarity, 40)
                and (_at_least(stats.monster_rarity, 36)
                     or _at_least(stats.drop_chance, 105)))
            or _at_least(stats.monster_rarity, 48)):
        reasons.append("T16+且命中次要门槛")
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
    # Pairwise interaction layer.  A single high roll is not the only way a
    # waystone gets expensive: two moderately-high stats can reinforce each
    # other.  These are not cherry-picked one-off examples — they came from an
    # exhaustive scan of two-stat threshold combinations over all 487 historical
    # median-price entries (and checked against the 135 suggested-price ones):
    #   1) generic synergy: at least two of five metrics reach ~85% of their
    #      strong single-stat thresholds (catches many pair directions);
    #   2) the best high-support specific pair rules left after that, including
    #      monster effectiveness + item rarity (the user's example).
    near: list[str] = []
    if _at_least(stats.monster_rarity, 51):
        near.append("怪物稀有度≥51")
    if _at_least(stats.monster_effectiveness, 26):
        near.append("怪物效能≥26")
    if _at_least(stats.drop_chance, 115):
        near.append("掉落機率≥115")
    if _at_least(stats.item_rarity, 47):
        near.append("物品稀有度≥47")
    if _at_least(stats.pack_size, 27):
        near.append("怪群大小≥27")
    if len(near) >= 2:
        reasons.append("双高协同：" + "+".join(near))
    if _at_least(stats.monster_effectiveness, 29) and _at_least(stats.item_rarity, 40):
        reasons.append("怪物效能≥29且物品稀有度≥40")
    if _at_least(stats.drop_chance, 130) and _at_least(stats.monster_rarity, 42):
        reasons.append("掉落機率≥130且怪物稀有度≥42")
    if _at_least(stats.monster_effectiveness, 29) and _at_least(stats.drop_chance, 120):
        reasons.append("怪物效能≥29且掉落機率≥120")
    return tuple(reasons)


def classify(stats: WaystoneStats,
             allowed_counts: Iterable[int] = DEFAULT_COUNTS) -> PrefilterDecision:
    """Classify locally; never performs network/API calls.

    Default counts are 6 (补漏), 7 and 8.  History shows that restricting to
    7/8 only would miss twelve >=5C six-mod examples (all T16 or high monster
    stats), hence the default-on 6-mod safety net.  The rule combines single
    high thresholds with systematic pair/synergy clauses; see ``rule_reasons``.
    If the parser could only estimate the affix count, do not trust the count
    as a hard gate — let the historical rule decide so a valuable map is not
    dropped by a bad count.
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
