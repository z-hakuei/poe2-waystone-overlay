"""Local, zero-API-call prefilter for valuable waystone candidates.

The rule is deliberately high-recall and is based on the 2027-01-01 history
report (see waystone-history-report-2027-01-01.md).  It is only a coarse
candidate mark: a candidate still has to be price-checked, and a match is not
a promise that the map is worth 5C.
"""
from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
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
    custom_matches: tuple[str, ...] = ()


def _at_least(value: float | None, threshold: float) -> bool:
    return value is not None and value >= threshold


# The exported regex reflects the numeric rule above for a Traditional Chinese
# item copy.  It is for viewing/copying and as a starting point for custom
# patterns; the authoritative built-in decision still uses parsed numbers.
_ZH_TW_LABELS = {
    "monster_rarity": "怪物稀有度",
    "monster_effectiveness": "怪物效能",
    "drop_chance": "換界石掉落機率",
    "item_rarity": "物品稀有度",
    "pack_size": "怪群大小",
}
_NEAR = (
    ("monster_rarity", 51), ("monster_effectiveness", 26),
    ("drop_chance", 115), ("item_rarity", 47), ("pack_size", 27),
)
_SINGLE = (
    ("monster_rarity", 60), ("monster_effectiveness", 31),
    ("drop_chance", 135), ("item_rarity", 55), ("pack_size", 32),
)
_PAIRS = (
    ("item_rarity", 42, "monster_rarity", 42),
    ("monster_effectiveness", 29, "item_rarity", 40),
    ("drop_chance", 130, "monster_rarity", 42),
    ("monster_effectiveness", 29, "drop_chance", 120),
)


def _ge_digits(n: int) -> str:
    """Regex fragment for a non-negative integer >= n (up to 999+)."""
    if n < 10:
        return f"(?:[{n}-9]|[1-9]\\d+)"
    if n < 100:
        tens, ones = divmod(n, 10)
        parts = []
        if ones == 0:
            parts.append(f"[{tens}-9]\\d")
        else:
            if ones == 9:
                parts.append(f"{tens}9")
            else:
                parts.append(f"{tens}[{ones}-9]")
            if tens < 9:
                parts.append(f"[{tens + 1}-9]\\d")
        parts.append(r"[1-9]\d{2,}")
        return "(?:" + "|".join(parts) + ")"
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        tens, ones = divmod(rest, 10)
        parts = []
        if tens == 0:
            if ones == 0:
                parts.append(f"{hundreds}\\d\\d")
            elif ones == 9:
                parts.append(f"{hundreds}09")
            else:
                parts.append(f"{hundreds}0[{ones}-9]")
            parts.append(f"{hundreds}[1-9]\\d")
        else:
            if ones == 0:
                parts.append(f"{hundreds}{tens}\\d")
            elif ones == 9:
                parts.append(f"{hundreds}{tens}9")
            else:
                parts.append(f"{hundreds}{tens}[{ones}-9]")
            if tens < 9:
                parts.append(f"{hundreds}[{tens + 1}-9]\\d")
        if hundreds < 9:
            parts.append(f"[{hundreds + 1}-9]\\d{{2}}")
        parts.append(r"[1-9]\d{3,}")
        return "(?:" + "|".join(parts) + ")"
    raise ValueError("threshold range unsupported: %r" % n)


def _has(field: str, threshold: int) -> str:
    return (f"(?=[\\s\\S]*{_ZH_TW_LABELS[field]}: \\+"
            f"{_ge_digits(threshold)}%)")


def _tier_has() -> str:
    return f"(?=[\\s\\S]*換界石（階級\\s*{_ge_digits(16)}）)"


@lru_cache(maxsize=1)
def builtin_regex() -> str:
    """Return a regex equivalent to the built-in v2.1 rule (zh-TW copy).

    Python lookaheads let us express pairs without depending on the order of
    stat lines.  The app's parsed-number rule remains authoritative; this is
    the string shown/copied in the prefilter regex dialog.
    """
    parts: list[str] = []
    parts.extend(_has(field, threshold) for field, threshold in _SINGLE)
    parts.extend(_has(a, av) + _has(b, bv) for a, av, b, bv in _PAIRS)
    parts.extend(_has(a, av) + _has(b, bv)
                 for (a, av), (b, bv) in itertools.combinations(_NEAR, 2))
    t16_secondary = [
        _has("monster_effectiveness", 16), _has("drop_chance", 110),
        _has("pack_size", 26), _has("monster_rarity", 48),
        _has("item_rarity", 40)
        + "(?:" + _has("monster_rarity", 36) + "|"
        + _has("drop_chance", 105) + ")",
    ]
    parts.append("(?:" + _tier_has() + "(?:" + "|".join(t16_secondary) + "))")
    return "(?:" + "|".join(parts) + ")"


def load_custom_patterns(path: Path | str) -> list[str]:
    """Load user-added regexes from a small JSON list, skipping junk."""
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()]


def save_custom_patterns(path: Path | str, patterns: Iterable[str]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(list(patterns), ensure_ascii=False, indent=2),
                 encoding="utf-8")


def custom_matches(stats: WaystoneStats, patterns: Iterable[str]) -> tuple[str, ...]:
    """Return the custom patterns whose re.search matches the copied text."""
    if not stats.raw_text:
        return ()
    matched: list[str] = []
    for pattern in patterns:
        try:
            if re.search(pattern, stats.raw_text, re.MULTILINE):
                matched.append(pattern)
        except re.error:
            continue  # an invalid saved line must never break a scan
    return tuple(matched)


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
             allowed_counts: Iterable[int] = DEFAULT_COUNTS,
             custom_patterns: Iterable[str] = ()) -> PrefilterDecision:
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
    matches = custom_matches(stats, custom_patterns)
    return PrefilterDecision(
        # A user regex is an explicit override: it is not blocked by the
        # built-in word-count switches.
        candidate=(bool(reasons) and count_ok) or bool(matches),
        rule_reasons=reasons,
        mod_count=count,
        mod_count_exact=bool(stats.mod_count_is_exact),
        allowed_counts=allowed,
        custom_matches=matches,
    )
