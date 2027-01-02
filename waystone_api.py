"""Parse copied PoE2 Waystone item text and look up its price on the official Trade2 API.

This module uses only the Python standard library so it can be bundled with PyInstaller.
It never touches game memory or sends synthetic input: the user copies item text and
the app reads the clipboard on a manual trigger / after the user's own Ctrl+C.
"""
from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Callable, Iterable

LEAGUE = "Conquerors of Wraeclast"
TRADE_API = "https://www.pathofexile.com/api/trade2"
POE_NINJA_OVERVIEW = "https://poe.ninja/poe2/api/economy/exchange/current/overview"
# This is the identifying user-agent already used successfully by the local poe2brain tool.
USER_AGENT = "poe2brain/0.10.0 (+https://github.com/lifan-builds/poe2brain; contact: lifan.builds@gmail.com)"

# Direct fallback used when the system proxy configured at launch has gone away
# (for example the local VPN was closed but Windows still routes HTTPS through it).
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open_url(req: urllib.request.Request, timeout: float) -> Any:
    """Open a URL with fresh system proxy settings and a direct-connection fallback.

    ``urllib.request.urlopen()`` keeps one process-wide opener.  That opener reads
    the Windows proxy only once, so a VPN/proxy that later stops leaves all
    requests talking to a dead local port (WinError 10061).  Build it fresh for
    every request; if a configured proxy still fails at connect time, retry the
    same request directly.  HTTP errors (400/429/5xx) are real responses and are
    never retried through the fallback.
    """
    proxies = urllib.request.getproxies()
    url = req.full_url
    data = req.data
    headers = dict(req.header_items())
    method = req.get_method()
    scheme = urllib.parse.urlsplit(url).scheme
    try:
        return urllib.request.build_opener().open(req, timeout=timeout)
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as via_system:
        if not (proxies.get(scheme) or proxies.get("all")):
            raise
        # ProxyHandler mutates a Request in place (host -> proxy), so retry a
        # fresh Request built from the original URL/data/headers instead.
        direct_req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            return _DIRECT_OPENER.open(direct_req, timeout=timeout)
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as direct:
            raise urllib.error.URLError(
                f"系统网络失败：{via_system}；直连也失败：{direct}") from direct


# Before the first Trade2 response reveals the server rules, stay deliberately
# conservative (ExileAppraiser/Awakened PoE Trade also start at 1 request / 5s).
DEFAULT_RATE_WINDOWS: tuple[tuple[int, float], ...] = ((1, 5.0),)
# ExileAppraiser defaults to 2s.  The 2026-12-31 12:32 log still hit a
# boundary 429 after exactly 15 successes in a 60s window, so use 3s here.
DEFAULT_LATENCY_COMPENSATION = 3.0
MAX_429_RETRY_AFTER = 60.0
# Do not park the single lookup worker for minutes/hours on a long server-side
# window (e.g. 300 searches / 6 hours).  Short pacing waits stay automatic;
# a longer local wait becomes an explicit recoverable error in the UI.
MAX_LOCAL_QUOTA_WAIT = 60.0


class WaystoneParseError(ValueError):
    pass


class TradeApiError(RuntimeError):
    pass


class TradeRateLimitError(TradeApiError):
    """Trade2 answered HTTP 429 and the server gave a cooldown."""

    def __init__(self, message: str, wait_seconds: float, policy: str = "") -> None:
        super().__init__(message)
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.policy = policy


class TradeQuotaWaitError(TradeApiError):
    """A server-reported quota window would block for too long; fail fast."""

    def __init__(self, message: str, wait_seconds: float,
                 blockers: Iterable[tuple[int, float]] = ()) -> None:
        super().__init__(message)
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.blockers = tuple(blockers)


class TradeQueryTooComplexError(TradeApiError):
    """Trade2 answered 400 Query is too complex; logging in raises the limit."""


@dataclass
class WaystoneStats:
    tier: int
    mod_count: int | None
    pack_size: float | None
    monster_effectiveness: float | None
    item_rarity: float | None
    drop_chance: float | None
    monster_rarity: float | None = None
    revives: float | None = None
    mod_count_is_exact: bool = False
    name: str | None = None
    raw_text: str = ""
    rarity: str | None = None
    corrupted: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "mod_count": self.mod_count,
            "pack_size": self.pack_size,
            "monster_effectiveness": self.monster_effectiveness,
            "item_rarity": self.item_rarity,
            "drop_chance": self.drop_chance,
            "monster_rarity": self.monster_rarity,
            "revives": self.revives,
            "mod_count_is_exact": self.mod_count_is_exact,
            "name": self.name,
            "rarity": self.rarity,
            "corrupted": self.corrupted,
        }


# ---------------------------------------------------------------------------
# Clipboard text parser
# ---------------------------------------------------------------------------

_LABEL_PATTERNS: dict[str, tuple[str, ...]] = {
    "pack_size": ("Pack Size", "怪群大小", "怪物群大小", "怪物群规模", "怪物群規模"),
    "monster_effectiveness": ("Monster Effectiveness", "怪物效能", "怪物效果"),
    "item_rarity": ("Item Rarity", "物品稀有度"),
    "monster_rarity": ("Monster Rarity", "怪物稀有度"),
    "drop_chance": (
        "Waystone Drop Chance", "换界石掉落率", "換界石掉落率",
        "换界石掉落几率", "換界石掉落機率", "换界石掉落概率",
    ),
}

_REVIVES_LABELS = (
    "Revives Available", "Waystone Revives", "可复活次数", "可用复活次数",
    "剩余复活次数", "剩餘復活次數", "剩余復活次數", "复活次数", "復活次數",
    "可用的復活數", "可用復活數", "可用复活数",
)


def looks_like_waystone(text: str) -> bool:
    low = (text or "").lower()
    if "waystone" in low and ("tier" in low or "waystone drop chance" in low):
        return True
    if ("换界石" in text or "換界石" in text) and ("阶级" in text or "階級" in text or "掉落" in text):
        return True
    return False


def _find_tier(lines: list[str]) -> int | None:
    text = "\n".join(lines)
    pats = [
        r"Waystone\s*\(\s*Tier\s*(\d+)\s*\)",
        r"Waystone\s+Tier\s*[:：]\s*(\d+)",
        r"(?:换界石|換界石)\s*[（(]\s*(?:阶级|階級)\s*(\d+)\s*[)）]",
        r"(?:换界石|換界石)\s*(?:阶级|階級)\s*[:：]?\s*(\d+)",
        r"地图等级\s*[:：]\s*(\d+)",
        r"地圖等級\s*[:：]\s*(\d+)",
    ]
    for pat in pats:
        m = re.search(pat, text, re.IGNORECASE | re.MULTILINE)
        if m:
            return int(m.group(1))
    return None


def _find_percent(lines: list[str], labels: tuple[str, ...]) -> float | None:
    for line in lines:
        s = line.strip()
        for label in labels:
            # label must start the numeric property line; tolerate bullets/whitespace
            pat = r"^[\s·•\-]*" + re.escape(label) + r"\s*[:：]\s*[+＋]?\s*(\d+(?:\.\d+)?)\s*%"
            m = re.search(pat, s, re.IGNORECASE)
            if m:
                return float(m.group(1))
    return None


def _find_number(lines: list[str], labels: tuple[str, ...]) -> float | None:
    """For numeric properties that do not have a percent sign (Revives Available)."""
    for line in lines:
        s = line.strip()
        for label in labels:
            pat = r"^[\s·•\-]*" + re.escape(label) + r"\s*[:：]\s*[+＋]?\s*(\d+(?:\.\d+)?)"
            m = re.search(pat, s, re.IGNORECASE)
            if m:
                return float(m.group(1))
    return None


def _keyword_fallback(lines: list[str], *, kind: str) -> float | None:
    """Fallback for localized names we did not enumerate: classify by key words."""
    for line in lines:
        m = re.match(r"^[\s·•\-]*(.+?)\s*[:：]\s*[+＋]?\s*(\d+(?:\.\d+)?)\s*%?", line.strip())
        if not m:
            continue
        label, val = m.group(1), float(m.group(2))
        low = label.casefold().replace(" ", "")
        if kind == "monster_rarity" and ("稀有" in label and ("怪物" in label or "怪" in label)) and "物品" not in label:
            return val
        if kind == "revives" and ("复活" in label or "復活" in label or "revive" in low):
            return val
        if kind == "item_rarity" and ("物品稀有" in label or low == "itemrarity"):
            return val
        if kind == "pack_size" and ("群大小" in label or "群规模" in label or "群規模" in label or "packsize" in low):
            return val
        if kind == "monster_effectiveness" and ("效能" in label or "效果" in label or "effectiveness" in low):
            return val
        if kind == "drop_chance" and ("掉落" in label and ("界石" in label or "waystone" in low)):
            return val
    return None


def _is_affix_header(line: str) -> bool:
    s = line.strip()
    if not s.startswith("{"):
        return False
    low = s.lower()
    if "implicit" in low or "enchant" in low:
        return False
    if any(k in s for k in ("前缀", "后缀", "前綴", "後綴")):
        return True
    return "prefix" in low or "suffix" in low


_RARITY_ALIASES: dict[str, str] = {
    # The Traditional Chinese client in the wild also renders Normal as
    # 稀有度: 中 (the usual label is 普通).
    "normal": "normal", "普通": "normal", "普通物品": "normal", "中": "normal",
    "magic": "magic", "魔法": "magic", "魔法物品": "magic",
    "rare": "rare", "稀有": "rare", "稀有物品": "rare",
    "unique": "unique", "传奇": "unique", "傳奇": "unique", "传奇物品": "unique",
}


def _find_rarity(lines: list[str]) -> str | None:
    """Read the explicit item rarity line; never infer it from mod count."""
    for line in lines:
        m = re.match(r"^\s*(?:Rarity|稀有度)\s*[:：]\s*(.+?)\s*$", line,
                     re.IGNORECASE)
        if not m:
            continue
        raw = m.group(1).strip().casefold()
        if raw in _RARITY_ALIASES:
            return _RARITY_ALIASES[raw]
        # Simplified / traditional variants and stray punctuation.
        cleaned = raw.strip(" .。")
        if cleaned in _RARITY_ALIASES:
            return _RARITY_ALIASES[cleaned]
        return raw
    return None


def _is_corrupted_line(line: str) -> bool:
    s = line.strip()
    return (s.casefold() == "corrupted"
            or s in ("已污染", "已汙染", "已腐化", "腐化", "腐化物品"))


def _count_modifiers(text: str, lines: list[str]) -> tuple[int | None, bool]:
    """Return (modifier count, exact-from-advanced-copy).

    Ctrl+Alt+C (advanced descriptions) includes a line for each real prefix/suffix,
    e.g. ``{ Prefix Modifier "Tough" (Tier: 1) }``.  Plain Ctrl+C only lists stat
    lines, so the line count can over-count a hybrid modifier.  We still use it as
    a best effort and tell the caller it is not the exact affix count.
    """
    headers = sum(1 for line in lines if _is_affix_header(line))
    if headers:
        return headers, True

    # Fallback: count explicit stat lines in the section after the Item Level line.
    # This works for ordinary Ctrl+C copies without advanced group headings.
    start = None
    for i, line in enumerate(lines):
        s = line.strip()
        if re.match(r"^(?:Item Level|物品等级|物品等級)\s*[:：]", s, re.IGNORECASE):
            start = i + 1
            break
    if start is None:
        return None, False
    count = 0
    for line in lines[start:]:
        s = line.strip()
        if not s or re.fullmatch(r"-{3,}", s):
            continue
        folded = s.casefold()
        if ("can be used in a map device" in folded
                or ("可用" in s and ("地圖裝置" in s or "地图装置" in s))
                or "只能被使用一次" in s):
            break
        if _is_corrupted_line(s) or ("waystone" in folded and "used once" in folded):
            break
        if s.startswith("{") and ("implicit" in s.lower() or "enchant" in s.lower()):
            continue
        # Stop at the description block if it is separated without '--------'.
        if s.startswith("Can be used in a Map Device"):
            break
        count += 1
    if count == 0:
        # No explicit stat lines after Item Level means no explicit affixes.
        # This also covers a rare map with zero modifiers, which must not be
        # mistaken for a Normal/Magic map.
        return 0, True
    return count, False


def parse_waystone_text(text: str) -> WaystoneStats:
    if not text or not text.strip():
        raise WaystoneParseError("剪贴板是空的。请在游戏里把鼠标悬停在换界石上按 Ctrl+C。")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not looks_like_waystone(text):
        raise WaystoneParseError("剪贴板文字看起来不是换界石（没有 Waystone / 换界石 信息）。")
    lines = text.split("\n")

    tier = _find_tier(lines)
    if tier is None:
        raise WaystoneParseError("找不到地图等级 / Waystone Tier。")

    values: dict[str, float | None] = {}
    for key, labels in _LABEL_PATTERNS.items():
        v = _find_percent(lines, labels)
        if v is None:
            v = _keyword_fallback(lines, kind=key)
        # A property that is absent from the copied text stays None and is
        # omitted from the Trade2 query.  Do NOT turn a missing line into 0.
        values[key] = v
    revives = _find_number(lines, _REVIVES_LABELS)
    if revives is None:
        revives = _keyword_fallback(lines, kind="revives")

    mod_count, exact = _count_modifiers(text, lines)
    if mod_count is None:
        # There is no meaningful count; let the query omit the pseudo-stat filter.
        mod_count = None

    # Optional display name: the line immediately before the "Waystone (Tier N)" line.
    name = None
    for i, line in enumerate(lines):
        if re.search(r"Waystone\s*\(\s*Tier|(?:换界石|換界石).*?(?:阶级|階級)", line, re.IGNORECASE):
            if i >= 2:
                candidate = lines[i - 1].strip()
                if candidate and not re.match(
                        r"^(?:Rarity|稀有度|物品種類|物品类型|Item Class)\s*[:：]",
                        candidate, re.IGNORECASE) and not re.fullmatch(r"-{3,}", candidate):
                    name = candidate
            break

    rarity = _find_rarity(lines)
    corrupted = any(_is_corrupted_line(line) for line in lines)

    return WaystoneStats(
        tier=tier,
        mod_count=mod_count,
        pack_size=values["pack_size"],
        monster_effectiveness=values["monster_effectiveness"],
        item_rarity=values["item_rarity"],
        drop_chance=values["drop_chance"],
        monster_rarity=values["monster_rarity"],
        revives=revives,
        mod_count_is_exact=exact,
        name=name,
        raw_text=text,
        rarity=rarity,
        corrupted=corrupted,
    )


# ---------------------------------------------------------------------------
# Trade2 query + price summary
# ---------------------------------------------------------------------------

def build_search_payload(stats: WaystoneStats, *, mod_filter: str = "auto") -> dict[str, Any]:
    """Build the official Trade2 search payload using ONLY the requested numeric fields.

    Per user request, ``map_tier`` is an **exact match** (min == max == tier);
    every other numeric filter gets a **minimum only** (no max constraint).
    Filters: tier, mod count, pack size, Monster Rarity, Monster Effectiveness,
    Item Rarity and Waystone Drop Chance.

    * ``map_revives`` (可用的復活數) is intentionally NOT queried any more.
    * A property missing from the copied item text is None and its filter is
      omitted entirely -- it is never replaced with a 0 minimum.
    """
    map_filters: dict[str, dict[str, int]] = {
        "map_tier": {"min": stats.tier, "max": stats.tier},
    }
    optional_filters = (
        ("map_packsize", stats.pack_size),
        ("map_magic_monsters", stats.monster_effectiveness),
        ("map_iir", stats.item_rarity),
        ("map_bonus", stats.drop_chance),
        ("map_rare_monsters", stats.monster_rarity),
    )
    for filter_id, value in optional_filters:
        if value is not None:
            map_filters[filter_id] = {"min": int(value)}
    stat_filters: list[dict[str, Any]] = []
    if mod_filter in ("7", "8"):
        # Explicit exact filter for the now-common "7/8-mod map" searches.
        wanted = int(mod_filter)
        stat_filters.append({
            "id": "pseudo.pseudo_number_of_affix_mods",
            "value": {"min": wanted, "max": wanted},
        })
    elif mod_filter == "auto" and stats.mod_count is not None:
        stat_filters.append({
            "id": "pseudo.pseudo_number_of_affix_mods",
            "value": {"min": stats.mod_count},
        })
    elif mod_filter != "auto":
        raise ValueError(f"unknown mod_filter: {mod_filter!r}")
    return {
        "query": {
            "status": {"option": "securable"},
            "filters": {
                "type_filters": {"filters": {"category": {"option": "map.waystone"}}},
                "map_filters": {"filters": map_filters},
            },
            "stats": [{"type": "and", "filters": stat_filters}],
        },
        "sort": {"price": "asc"},
    }


@dataclass
class _RateWindow:
    limit: int
    window: float
    times: deque[float] = field(default_factory=deque)


def _parse_rate_limit_headers(headers: dict[str, str]) -> list[tuple[int, float, int]]:
    """Parse Trade2's ``X-Rate-Limit-<rule>[-state]`` headers.

    Each value is a comma separated list of ``max:window:penalty`` (or
    ``used:window:penalty`` for the state header).  Returns (max, window, used)
    for every server rule.  Follows the same formula as ExileAppraiser's
    ``adjustRateLimits`` (ported from Awakened PoE Trade).
    """
    lowered = {str(k).lower(): str(v) for k, v in headers.items()}
    names = [n.strip() for n in lowered.get("x-rate-limit-rules", "").split(",") if n.strip()]
    parsed: list[tuple[int, float, int]] = []
    for name in names:
        limits = lowered.get(f"x-rate-limit-{name.lower()}", "")
        states = lowered.get(f"x-rate-limit-{name.lower()}-state", "")
        if not limits or not states:
            continue
        for lim, state in zip(limits.split(","), states.split(",")):
            try:
                lp = lim.strip().split(":")
                sp = state.strip().split(":")
                limit, window, used = int(lp[0]), float(lp[1]), int(sp[0])
            except (IndexError, ValueError):
                continue
            if limit > 0 and window > 0:
                parsed.append((limit, window, max(0, used)))
    return parsed


class RateLimiter:
    """Server-guided sliding-window pacing for one Trade2 endpoint.

    Before the first response it falls back to 1 request / 5s.  Every response
    updates the rules from ``X-Rate-Limit-*`` (separately for search and fetch),
    adds a 3s latency cushion to each window, and bumps our local usage up to
    the server-reported state when other clients/browser tabs share the IP.
    This is the same approach used by ExileAppraiser (and Awakened PoE Trade).
    """

    def __init__(self, windows: tuple[tuple[int, float], ...] = DEFAULT_RATE_WINDOWS,
                 *, latency_compensation: float = DEFAULT_LATENCY_COMPENSATION) -> None:
        self.latency_compensation = float(latency_compensation)
        self._windows = [_RateWindow(int(limit), float(window) + self.latency_compensation)
                         for limit, window in windows]

    def update_from_headers(self, headers: dict[str, str]) -> None:
        parsed = _parse_rate_limit_headers(headers)
        if not parsed:
            return
        now = time.monotonic()
        old = {(w.limit, round(w.window, 6)): w.times for w in self._windows}
        updated: list[_RateWindow] = []
        for limit, base_window, state in parsed:
            window = base_window + self.latency_compensation
            times = old.pop((limit, round(window, 6)), deque())
            while times and now - times[0] > window:
                times.popleft()
            # If the server reports more use than our process knows (e.g. the
            # game in another tab/ExileAppraiser), reserve the missing slots.
            if state > len(times):
                times.extend([now] * (state - len(times)))
            updated.append(_RateWindow(limit, window, times))
        self._windows = updated

    def wait(self, on_wait: Callable[[float, list[tuple[int, float]]], None] | None = None,
             *, max_wait: float | None = None) -> float:
        total_slept = 0.0
        while True:
            now = time.monotonic()
            delay = 0.0
            blockers: list[tuple[int, float]] = []
            for rule in self._windows:
                while rule.times and now - rule.times[0] >= rule.window:
                    rule.times.popleft()
                if len(rule.times) >= rule.limit:
                    delay = max(delay, rule.times[-rule.limit] + rule.window - now + 0.15)
                    blockers.append((rule.limit, max(1, int(round(rule.window - self.latency_compensation)))))
            if delay <= 0:
                stamp = time.monotonic()
                for rule in self._windows:
                    rule.times.append(stamp)
                return total_slept
            if max_wait is not None and delay > max_wait:
                # Some server windows are hours long and the state header only
                # gives a count, not timestamps.  Sleeping here would block the
                # whole lookup queue while UI badges remain at "候选".
                raise TradeQuotaWaitError("", delay, blockers)
            if on_wait is not None:
                try:
                    on_wait(delay, blockers)
                except Exception:
                    pass
            time.sleep(delay)
            total_slept += delay


def _retry_after_seconds(headers: dict[str, str]) -> float:
    raw = headers.get("retry-after")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 60.0


class Trade2Http:
    def __init__(self, league: str = LEAGUE, limiter: RateLimiter | None = None,
                 poesessid: str | None = None,
                 cookie_provider: Callable[[], str | None] | None = None) -> None:
        self.league = league
        # Search and fetch have different server limit policies in Trade2.
        self.search_limiter = limiter or RateLimiter()
        self.fetch_limiter = RateLimiter()
        self.limiter = self.search_limiter  # backwards-compatible alias for callers/tests
        self.last_headers: dict[str, str] = {}
        # Optional logged-in POESESSID.  Logged-in Trade2 requests have a higher
        # query-complexity limit than anonymous requests (Dec 2026 change).
        self.poesessid = poesessid
        self.cookie_provider = cookie_provider
        # A 429 applies to the whole queue, not just the one request.  Every
        # later _request waits for this UTC-independent monotonic deadline.
        self.cooldown_until = 0.0

    @staticmethod
    def _long_cooldown_error(stage: str, wait_seconds: float) -> TradeQuotaWaitError:
        """A server-imposed wait longer than our automatic budget is terminal.

        Waiting an hour in the single worker hides every badge behind a
        spinner and usually ends with the user closing the app anyway.  Fail
        the current and queued lookups quickly instead; the round stays in the
        ledger as incomplete and is excluded from historical profit.
        """
        secs = int(wait_seconds + 0.999)
        return TradeQuotaWaitError(
            f"Trade2 {stage}限流中（HTTP 429）：服务器要求等待约 {secs} 秒，"
            f"超过 {int(MAX_429_RETRY_AFTER)} 秒自动等待上限。"
            "已停止本次及排队中的自动查价；已取得的价格保留，"
            "未定价的成品不计入历史统计。请稍后手动重查。",
            wait_seconds,
        )

    def _request(self, url: str, *, data: bytes | None = None, limiter: RateLimiter,
                 stage: str = "请求", progress: Callable[[str], None] | None = None) -> Any:
        def announce(message: str) -> None:
            if progress is not None:
                try:
                    progress(message)
                except Exception:
                    pass

        remaining = self.cooldown_until - time.monotonic()
        if remaining > 0:
            if remaining > MAX_429_RETRY_AFTER:
                raise self._long_cooldown_error(stage, remaining)
            announce(f"限流冷却：约 {math.ceil(remaining)} 秒后自动重试{stage}…")
            time.sleep(remaining)

        def on_wait(delay: float, blockers: list[tuple[int, float]]) -> None:
            rules = "、".join(f"{limit} 次/{window} 秒" for limit, window in blockers[:2])
            if rules:
                announce(f"等待{stage}配额：{rules}的限制窗口已满，约 {math.ceil(delay)} 秒后继续…")
            else:
                announce(f"等待{stage}配额：约 {math.ceil(delay)} 秒后继续…")

        try:
            limiter.wait(on_wait, max_wait=MAX_LOCAL_QUOTA_WAIT)
        except TradeQuotaWaitError as exc:
            def short_window(seconds: float) -> str:
                if seconds >= 3600:
                    return f"{seconds / 3600:g} 小时"
                if seconds >= 60:
                    return f"{seconds / 60:g} 分钟"
                return f"{math.ceil(seconds)} 秒"

            rules = "、".join(
                f"{limit} 次/{short_window(window)}" for limit, window in exc.blockers[:2]
            )
            duration = (f"{exc.wait_seconds / 3600:.1f} 小时"
                        if exc.wait_seconds >= 3600
                        else f"{math.ceil(exc.wait_seconds)} 秒")
            message = (
                f"Trade2 {stage}配额暂时用尽：{rules}。按本地保守估算还需等待约 {duration}；"
                "为避免整轮一直卡在「候选」，已停止本次和排队的自动查价。请稍后手动重查。"
            )
            announce(message)
            raise TradeQuotaWaitError(message, exc.wait_seconds, exc.blockers) from None
        retried_429 = False
        while True:
            announce(f"正在发送{stage}请求…")
            headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
            if data is not None:
                headers["Content-Type"] = "application/json"
            token = self.cookie_provider() if self.cookie_provider is not None else self.poesessid
            token = str(token).strip() if token else ""
            if token:
                headers["Cookie"] = f"POESESSID={token}"
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST" if data is not None else "GET")
            try:
                with _open_url(req, 30) as resp:
                    self.last_headers = {k.lower(): v for k, v in resp.headers.items()}
                    limiter.update_from_headers(self.last_headers)
                    body = resp.read().decode("utf-8")
                    return json.loads(body)
            except urllib.error.HTTPError as exc:
                status = exc.code
                body = ""
                try:
                    body = exc.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                limiter.update_from_headers(hdrs)
                if status == 429:
                    wait_s = _retry_after_seconds(hdrs)
                    policy = hdrs.get("x-rate-limit-policy", "")
                    self.cooldown_until = max(self.cooldown_until, time.monotonic() + wait_s)
                    if wait_s > MAX_429_RETRY_AFTER:
                        # Retry-After is authoritative; never park the single
                        # worker for an hour.  This first lookup becomes an
                        # actionable unpriced error; queued ones fail fast on
                        # the cooldown check above without sending a request.
                        raise self._long_cooldown_error(stage, wait_s) from exc
                    if not retried_429 and wait_s <= MAX_429_RETRY_AFTER:
                        # Retry-After is authoritative here; do not call wait() again.
                        announce(f"HTTP 429：等待 {math.ceil(wait_s)} 秒后重试{stage}…")
                        time.sleep(wait_s + 0.25)
                        retried_429 = True
                        continue
                    secs = int(wait_s + 0.999)
                    if "search" in policy:
                        label = "Trade2 搜索限流中（HTTP 429）"
                    elif "fetch" in policy:
                        label = "Trade2 取价限流中（HTTP 429）"
                    else:
                        label = "Trade2 限流中（HTTP 429）"
                    message = f"{label}：重试后仍未解除，服务器要求再等约 {secs} 秒，已暂停排队，稍后自动重试。"
                    raise TradeRateLimitError(message, wait_s, policy) from exc
                if status == 400:
                    if "query is too complex" in body.lower():
                        if token:
                            hint = ("登录可能已过期。请到「设置」→「交易站登录」重新登录，"
                                    "再按 F8 重试。")
                        else:
                            hint = ("未登录查询上限较低。请到「设置」→「交易站登录」"
                                    "登录 PoE 账号，再按 F8 重试。")
                        raise TradeQueryTooComplexError(f"Query is too complex：{hint}") from exc
                    raise TradeApiError(f"Trade2 拒绝了查询 (400): {body[:200]}") from exc
                raise TradeApiError(f"Trade2 HTTP {status}: {body[:200]}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise TradeApiError(f"无法连接 Trade2（请检查网络/代理后按 F8 重试）: {exc}") from exc
            except json.JSONDecodeError as exc:
                raise TradeApiError("Trade2 返回不是 JSON（可能被 Cloudflare 验证挡住）") from exc

    def search(self, payload: dict[str, Any],
               progress: Callable[[str], None] | None = None) -> dict[str, Any]:
        url = f"{TRADE_API}/search/poe2/{urllib.parse.quote(self.league, safe='')}"
        return self._request(url, data=json.dumps(payload).encode("utf-8"),
                             limiter=self.search_limiter, stage="搜索", progress=progress)

    def fetch(self, ids: list[str], query_id: str,
              progress: Callable[[str], None] | None = None) -> list[dict[str, Any]]:
        if not ids:
            return []
        url = f"{TRADE_API}/fetch/{','.join(ids)}?realm=poe2&query={urllib.parse.quote(query_id, safe='')}"
        data = self._request(url, limiter=self.fetch_limiter, stage="取价", progress=progress)
        return [row for row in (data.get("result") or []) if isinstance(row, dict)]


# ---------------------------------------------------------------------------
# Currency conversion (poe.ninja bulk exchange overview, cached in memory)
# ---------------------------------------------------------------------------

class CurrencyRates:
    def __init__(self, league: str = LEAGUE) -> None:
        self.league = league
        self.fetched_at = 0.0
        self.primary_per_unit: dict[str, float] = {}  # Divine per currency unit

    def ensure(self, max_age: float = 600.0) -> None:
        if self.primary_per_unit and time.time() - self.fetched_at < max_age:
            return
        try:
            params = urllib.parse.urlencode({"league": self.league, "type": "Currency"})
            req = urllib.request.Request(
                POE_NINJA_OVERVIEW + "?" + params,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            )
            with _open_url(req, 20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rates: dict[str, float] = {}
            for line in data.get("lines", []):
                cid = line.get("id")
                pv = line.get("primaryValue")
                if cid and isinstance(pv, (int, float)) and pv > 0:
                    rates[str(cid)] = float(pv)
            # core.rates is an alternative simple mapping (primary per currency)
            core = data.get("core") or {}
            for cid, val in (core.get("rates") or {}).items():
                if cid not in rates and isinstance(val, (int, float)) and val > 0:
                    rates[str(cid)] = 1.0 / float(val)
            if rates.get("chaos"):
                self.primary_per_unit = rates
                self.fetched_at = time.time()
        except Exception:
            # conversion is optional; the UI will show the raw listing currency
            return

    def to_chaos(self, amount: float, currency: str) -> float | None:
        self.ensure()
        chaos = self.primary_per_unit.get("chaos")
        rate = self.primary_per_unit.get(currency)
        if not chaos or not rate:
            return None
        return amount * rate / chaos

    def format_chaos_price(
            self, chaos_amount: float,
            listing_currencies: Iterable[str] | None = None) -> tuple[str, str]:
        """Return (compact number, unit) using how the fetched listings are priced.

        Divine is used only when every fetched listing is originally priced in
        Divine AND this particular value is a whole number of Divine.  A
        fractional Divine value (for example from the quartile interpolation)
        is shown in Chaos instead, because it is not a clean Divine listing
        price.  Any mixed-currency sample also stays in Chaos even when its
        converted amount happens to be a multiple of one Divine.

        The existing sub-1-Chaos Exalted display is kept for non-all-Divine
        samples.  All rates come from the live poe.ninja snapshot; missing
        rates safely fall back to Chaos.
        """
        self.ensure()
        rates = self.primary_per_unit
        chaos = rates.get("chaos")
        currencies = [str(c).strip().casefold() for c in (listing_currencies or ())]
        all_divine = bool(currencies) and all(c == "divine" for c in currencies)
        divine = rates.get("divine")
        if all_divine and chaos and divine:
            divines = chaos_amount / (divine / chaos)
            whole = round(divines)
            if whole >= 1 and math.isclose(divines, whole, rel_tol=1e-9, abs_tol=1e-6):
                return floor_price_number(float(whole)), "D"
            # Non-whole Divine asking price -> show the Chaos equivalent.
            return floor_price_number(chaos_amount), "C"
        if chaos and chaos_amount < 1.0:
            exalted = rates.get("exalted")
            if exalted:
                return floor_price_number(chaos_amount * chaos / exalted), "E"
        return floor_price_number(chaos_amount), "C"


def compact_number(x: float) -> str:
    if x >= 1000:
        return f"{x:,.0f}"
    if x >= 100:
        return f"{x:.0f}"
    if x >= 10:
        return f"{x:.1f}".rstrip("0").rstrip(".")
    if x >= 1:
        return f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{x:.3f}".rstrip("0").rstrip(".")


def floor_price_number(x: float) -> str:
    """Format an asking price as a whole number, always rounding down.

    Prices are computed from fractional rates and quartile interpolation, but
    the UI shows integer amounts only.  31.25 C -> 31 C, 0.8 E -> 0 E.
    Profit statistics and their C/D equivalents deliberately keep using
    ``compact_number`` so those numbers remain as precise as before.
    """
    return f"{math.floor(float(x)):,}"


def floor_price_display(text: str | None) -> str | None:
    """Normalize a previously formatted price label to an integer amount."""
    if text is None:
        return None
    parts = str(text).rsplit(" ", 1)
    if len(parts) != 2:
        return text
    try:
        amount = float(parts[0].replace(",", ""))
    except ValueError:
        return text
    return f"{floor_price_number(amount)} {parts[1]}"


def suggest_listing_price(chaos_values: list[float]) -> float | None:
    """Suggest a realistic asking price from the lowest-N comparable listings.

    The single cheapest listing can be a bait/outlier and the median sits
    above where quick sales happen.  Use the 25th percentile (linear
    interpolation) of the searched sample: low enough to compete, but not
    simply copying the absolute floor.  With the usual 10-listing sample this
    lands around the third-cheapest listing.
    """
    values = sorted(float(v) for v in chaos_values if v is not None and math.isfinite(float(v)) and v > 0)
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    position = (len(values) - 1) * 0.25
    lo = math.floor(position)
    hi = math.ceil(position)
    if lo == hi:
        return values[lo]
    return values[lo] + (values[hi] - values[lo]) * (position - lo)


def price_text(amount: float, currency: str) -> str:
    symbol = {
        "chaos": "C", "exalted": "E", "divine": "D", "mirror": "mirror",
        "alch": "alch", "vaal": "vaal", "regal": "regal", "chance": "chance",
        "transmute": "transmute", "aug": "aug", "annul": "annul",
    }.get(currency, currency)
    return f"{floor_price_number(amount)} {symbol}"


def summarize_listings(entries: list[dict[str, Any]], rates: CurrencyRates) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in entries:
        listing = row.get("listing") or {}
        price = listing.get("price") or {}
        try:
            amount = float(price.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        currency = str(price.get("currency") or "")
        if amount <= 0 or not currency:
            continue
        c = rates.to_chaos(amount, currency)
        out.append({
            "amount": amount,
            "currency": currency,
            "chaos": c,
            "label": price_text(amount, currency),
            "chaos_label": (f"{floor_price_number(c)} C" if c is not None else None),
        })
    return out


@dataclass
class PriceLookupResult:
    stats: WaystoneStats
    mode: str  # "min" (exact tier + minimum-only other filters) or "none"
    total: int
    sample_size: int
    median_chaos: float | None
    min_chaos: float | None
    min_label: str | None
    listings: list[dict[str, Any]] = field(default_factory=list)
    trade_url: str | None = None
    note: str = ""
    median_display: str | None = None
    min_display: str | None = None
    suggested_chaos: float | None = None
    suggested_display: str | None = None
    mod_filter: str = "auto"


def lookup_waystone(
    stats: WaystoneStats,
    *,
    league: str = LEAGUE,
    rates: CurrencyRates | None = None,
    http: Trade2Http | None = None,
    max_summary: int = 10,
    progress: Callable[[str], None] | None = None,
    mod_filter: str = "auto",
) -> PriceLookupResult:
    """Search with exact map tier and minimum-only other numeric filters."""
    http = http or Trade2Http(league=league)
    rates = rates or CurrencyRates(league=league)

    payload = build_search_payload(stats, mod_filter=mod_filter)
    resp = http.search(payload, progress=progress)
    total = int(resp.get("total") or 0)
    qid = str(resp.get("id") or "")
    ids = [str(x) for x in (resp.get("result") or [])][:max_summary]
    if ids:
        if progress is not None:
            progress(f"搜索到 {total} 笔挂单，正在读取前 {len(ids)} 笔价格…")
        rows = http.fetch(ids, qid, progress=progress)
    else:
        rows = []
    url = f"https://www.pathofexile.com/trade2/search/poe2/{urllib.parse.quote(league, safe='')}/{qid}" if qid else None
    if total == 0:
        return PriceLookupResult(stats=stats, mode="none", total=0, sample_size=0,
                                 median_chaos=None, min_chaos=None, min_label=None,
                                 listings=[], trade_url=url, mod_filter=mod_filter)

    if progress is not None:
        progress("取价完成，正在计算参考价…")
    listings = summarize_listings(rows, rates)
    chaos_vals = sorted(x["chaos"] for x in listings if x.get("chaos") is not None)
    med = median(chaos_vals) if chaos_vals else None
    mn = chaos_vals[0] if chaos_vals else None
    suggested = suggest_listing_price(chaos_vals)
    min_label = listings[0]["label"] if listings else None
    median_display = None
    min_display = None
    suggested_display = None
    listing_currencies = [str(x.get("currency") or "") for x in listings]
    if med is not None:
        number, unit = rates.format_chaos_price(med, listing_currencies)
        median_display = f"{number} {unit}"
    if mn is not None:
        number, unit = rates.format_chaos_price(mn, listing_currencies)
        min_display = f"{number} {unit}"
    if suggested is not None:
        number, unit = rates.format_chaos_price(suggested, listing_currencies)
        suggested_display = f"{number} {unit}"
    return PriceLookupResult(stats=stats, mode="min", total=total, sample_size=len(listings),
                             median_chaos=med, min_chaos=mn, min_label=min_label,
                             listings=listings, trade_url=url,
                             median_display=median_display, min_display=min_display,
                             suggested_chaos=suggested, suggested_display=suggested_display,
                             mod_filter=mod_filter)


if __name__ == "__main__":
    # tiny self-test using a real 1.0 copied waystone text from GitHub issue #1109
    sample = """Item Class: Waystones
Rarity: Rare
Abandoned Bearings
Waystone (Tier 15)
--------
Monster Level: 79
Revives Available: 0 (augmented)
Item Rarity: +37% (augmented)
Pack Size: +9% (augmented)
Monster Rarity: +23% (augmented)
Monster Effectiveness: +44% (augmented)
Waystone Drop Chance: +125% (augmented)
--------
Item Level: 80
--------
{ Prefix Modifier "Tough" (Tier: 1) }
25(20-25)% more Monster Life
{ Prefix Modifier "Impacting" (Tier: 1) }
Monsters have 98(90-100)% increased Stun Buildup
{ Prefix Modifier "Fleeting" (Tier: 1) }
Monsters have 10(10-15)% increased Attack, Cast and Movement Speed
{ Prefix Modifier "Infernal" (Tier: 1) }
Monsters deal 17(15-19)% of Damage as Extra Fire
{ Suffix Modifier "of Overpowering" (Tier: 1) }
Monster have 111(100-119)% increased Elemental Ailment Application
{ Suffix Modifier "of the Prism" (Tier: 1) }
+32(30-35)% Monster Elemental Resistances
{ Suffix Modifier "of Flames" (Tier: 1) }
Area has patches of Ignited Ground
{ Suffix Modifier "of Fatigue" (Tier: 1) }
Players have 25(30-25)% less Cooldown Recovery Rate
--------
Can be used in a Map Device, allowing you to enter a Map. Waystones can only be used once.
--------
Corrupted"""
    st = parse_waystone_text(sample)
    print(st.as_dict())
    assert st.tier == 15 and st.mod_count == 8 and st.mod_count_is_exact
    assert (st.pack_size, st.monster_effectiveness, st.item_rarity, st.drop_chance) == (9.0, 44.0, 37.0, 125.0)
    print("parser OK")
