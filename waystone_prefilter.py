"""Local, zero-API-call prefilter for valuable waystone candidates.

The rule is deliberately high-recall.  v2.1 came from the 2027-01-01 history
report; v2.2 (2027-01-02) keeps its stat/pair rules and makes every T16+ map a
direct candidate after new labels showed all sampled T16 maps were >=3C.
v2.3 additionally makes every exact 8-modifier map a direct candidate,
regardless of its other stats or tier.  It is only a coarse candidate mark:
a candidate still has to be price-checked, and a match is not a promise of a
particular selling price.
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

RULE_NAME = "历史高召回规则 v2.3 2027-01-02 (8词全收+T16全收+含组合)"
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


def _eight_modifiers_has() -> str:
    """Regex branch for texts with exactly eight real prefix/suffix headers."""
    header = (
        r"(?m:^[ \t]*\{(?=[^\r\n]*(?i:前綴|後綴|前缀|后缀|prefix|suffix))"
        r"(?![^\r\n]*(?i:implicit|enchant))[^\r\n]*\}[ \t]*$)"
    )
    eight = r"(?:[\s\S]*?" + header + "){8}"
    nine = r"(?:[\s\S]*?" + header + "){9}"
    # Matches at least eight affix headers and rejects a ninth.  Parser exact
    # count == 8 is authoritative at runtime; this keeps the exported regex
    # equivalent for the same pasted text.
    # Anchor at the beginning of the copied text: an unanchored negative
    # lookahead could start after the first header and only see eight left.
    return f"\\A(?={eight})(?!{nine})"


@lru_cache(maxsize=1)
def builtin_regex() -> str:
    """Return a regex equivalent to the built-in v2.3 rule (zh-TW copy).

    Python lookaheads let us express pairs without depending on the order of
    stat lines.  The app's parsed-number rule remains authoritative; this is
    the string shown/copied in the prefilter regex dialog.
    """
    parts: list[str] = []
    parts.extend(_has(field, threshold) for field, threshold in _SINGLE)
    parts.extend(_has(a, av) + _has(b, bv) for a, av, b, bv in _PAIRS)
    parts.extend(_has(a, av) + _has(b, bv)
                 for (a, av), (b, bv) in itertools.combinations(_NEAR, 2))
    # v2.2: every T16+ map is a candidate by tier alone.  The 2027-01-02
    # sample had 104 unique T16 maps at >=3C (min 3C, median 4C); the old
    # conditional T16 branch missed the 38 plain T16 maps that had no
    # secondary stat qualifier.
    parts.append(_tier_has())
    # v2.3: every exact 8-modifier map is a direct candidate regardless of
    # tier or stat rolls.  The affix headers are present in advanced copies
    # (Ctrl+Alt+C), which is what gives the parser an exact count.
    parts.append(_eight_modifiers_has())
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
    # v2.3: eight-mod rolls are valuable even with no unusually high stat:
    # allow every exact 8-modifier map through local prefilter unconditionally.
    if bool(stats.mod_count_is_exact) and stats.mod_count == 8:
        reasons.append("8词全收")
    # v2.2: T16+ is now a direct catch-all.  New 2027-01-02 labels showed the
    # old secondary-stat gate missed 38 plain T16 maps, all worth >=3C
    # (3-4C), while every sampled T16 was >=3C (104/104 unique texts).
    if stats.tier >= 16:
        reasons.append("T16+直接入选")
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

    Default counts are 6 (补漏), 7 and 8.  When the 8-mod switch is enabled
    (default), every exact 8-modifier map is a candidate via the direct
    ``8词全收`` rule, regardless of tier/stats.  The 7/6 switches still
    require the historical stat/pair clauses.  If the parser could only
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
