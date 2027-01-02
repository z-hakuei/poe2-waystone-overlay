"""Pure rules and a cautious background runner for automatic Waystone crafting.

The user supplies the inventory map grid and the centres of the three fixed
currency slots.  This module never guesses from modifier counts:

* Normal / Magic: Orb of Alchemy -> two Exalted Orbs -> Vaal Orb.
* Rare: Exalted Orbs until six modifiers -> Vaal Orb.
  A Rare with fewer than two modifiers is still Rare; its explicit
  ``Rarity`` / ``稀有度`` line is authoritative.
* Corrupted / unrecognised / malformed waystones are skipped before spending.

After every application the item is copied again with Ctrl+Alt+C and the
state transition is checked.  Any ambiguous result stops the run before
another currency is used.  A stop request is honoured between small waits;
it never blindly retries an orb.
"""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence

import waystone_api as wa


ORB_ALCHEMY = "alchemy"
ORB_EXALT = "exalt"
ORB_VAAL = "vaal"
ORB_KEYS: tuple[str, ...] = (ORB_ALCHEMY, ORB_EXALT, ORB_VAAL)
ORB_LABELS: dict[str, str] = {
    ORB_ALCHEMY: "点金石",
    ORB_EXALT: "崇高石",
    ORB_VAAL: "瓦尔宝珠",
}

# The accepted currency names are exact whole lines in the copied tooltip.
# Deliberately do not accept Greater/Perfect variants as the base currency.
_ORB_NAME_ALIASES: dict[str, frozenset[str]] = {
    ORB_ALCHEMY: frozenset({"orb of alchemy", "点金石", "點金石"}),
    ORB_EXALT: frozenset({"exalted orb", "崇高石"}),
    ORB_VAAL: frozenset({"vaal orb", "瓦尔宝珠", "瓦爾寶珠"}),
}

MAX_RARE_AFFIXES = 6
ALCHEMY_RESULT_AFFIXES = 4

# Fast path: short fixed pauses, then re-read the item until the expected state
# transition is visible (bounded by _ACTION_CONFIRM_TIMEOUT_S).  A slower PC
# simply takes another read; it is never sent a second currency click by this
# confirmation loop.
_MOVE_SETTLE_S = 0.018
_HOVER_READ_S = 0.12
_AFTER_ORB_CLICK_S = 0.055
_AFTER_ITEM_CLICK_S = 0.02
_AFTER_COPY_S = 0.012
_ACTION_CONFIRM_RETRY_S = 0.025
_ACTION_CONFIRM_TIMEOUT_S = 1.30
_COPY_TIMEOUT_S = 1.30
_COPY_RETRY_TIMEOUT_S = 0.90
_POLL_STEP_S = 0.01
# Ctrl+Alt+C only reads the item.  If the game misses one chord, don't wait
# the whole 1.3s timeout before asking again: resending the read-only copy is
# harmless and avoids a visible pause on slow tooltip updates.
_COPY_RESEND_INTERVAL_S = 0.16


class CraftRuleError(ValueError):
    """The initial map cannot be safely matched to the recipe; spend nothing."""


@dataclass(frozen=True)
class CraftPlan:
    rarity: str
    mod_count: int | None
    steps: tuple[str, ...]

    def count(self, orb: str) -> int:
        return self.steps.count(orb)

    def describe(self) -> str:
        if self.rarity in ("normal", "magic"):
            label = "普通图" if self.rarity == "normal" else "魔法图"
            return f"{label} → 点金石 → 崇高石×2 → 瓦尔宝珠"
        n = int(self.mod_count or 0)
        if n == MAX_RARE_AFFIXES:
            return "稀有图（6 词）→ 直接瓦尔宝珠"
        return f"稀有图（{n} 词）→ 崇高石×{MAX_RARE_AFFIXES - n} → 瓦尔宝珠"


def plan_for(stats: Any) -> CraftPlan:
    """Return the exact ordered orb actions for an initial map state."""
    if bool(getattr(stats, "corrupted", False)):
        raise CraftRuleError("已腐化，跳过（不能再制作）")
    rarity = getattr(stats, "rarity", None)
    if rarity in ("normal", "magic"):
        return CraftPlan(rarity, getattr(stats, "mod_count", None),
                         (ORB_ALCHEMY, ORB_EXALT, ORB_EXALT, ORB_VAAL))
    if rarity == "rare":
        count = getattr(stats, "mod_count", None)
        if count is None or not bool(getattr(stats, "mod_count_is_exact", False)):
            raise CraftRuleError(
                "稀有图词缀数无法精确读取（需要 Ctrl+Alt+C 高级描述），跳过")
        n = int(count)
        if n < 0:
            raise CraftRuleError(f"稀有图词缀数异常（{n}），跳过")
        if n > MAX_RARE_AFFIXES:
            raise CraftRuleError(
                f"稀有图词缀数为 {n}，超过 6；不符合当前规则，跳过")
        return CraftPlan("rare", n,
                         (ORB_EXALT,) * (MAX_RARE_AFFIXES - n) + (ORB_VAAL,))
    if rarity == "unique":
        raise CraftRuleError("传奇地图，不适用这套制作规则，跳过")
    if rarity is None:
        raise CraftRuleError("缺少 Rarity / 稀有度，无法判断地图类型，跳过")
    raise CraftRuleError(f"不支持的稀有度 {rarity!r}，跳过")


def detect_currency(text: str) -> str | None:
    """Identify a known base currency from its copied tooltip name line.

    Other overlays can append a price tag to the copied name, for example
    ``點金石[1.13E]`` or ``Orb of Alchemy [1.13E]``. Strip only trailing
    bracketed annotations before the exact base-currency name comparison;
    this still rejects Greater/Perfect variants.
    """
    for raw in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        name = (raw.replace("\u200b", "").replace("\xa0", " ").strip()
                .strip("*").strip())
        while name.endswith("]") and "[" in name:
            name = name.rsplit("[", 1)[0].rstrip()
        name = name.casefold()
        for orb in ORB_KEYS:
            if name in _ORB_NAME_ALIASES[orb]:
                return orb
    return None


def validate_after_action(action: str, before: Any, after: Any) -> str | None:
    """Check a post-orb state. Return a human-readable stop reason or None."""
    before_rarity = getattr(before, "rarity", None)
    after_rarity = getattr(after, "rarity", None)
    if action == ORB_ALCHEMY:
        if before_rarity not in ("normal", "magic"):
            return "内部状态错误：不是普通/魔法图，却准备使用点金石"
        if bool(getattr(before, "corrupted", False)):
            return "状态错误：已腐化的地图不能再使用点金石"
        if bool(getattr(after, "corrupted", False)):
            return "点金石后读到已腐化，状态异常"
        if after_rarity != "rare":
            return f"点金石后应变成稀有图，实际读到稀有度 {after_rarity!r}"
        if not bool(getattr(after, "mod_count_is_exact", False)) or after.mod_count is None:
            return "点金石后无法精确读到词缀数"
        if int(after.mod_count) != ALCHEMY_RESULT_AFFIXES:
            return (f"点金石后应为 {ALCHEMY_RESULT_AFFIXES} 词，"
                    f"实际读到 {after.mod_count} 词")
        return None
    if action == ORB_EXALT:
        if before_rarity != "rare":
            return "内部状态错误：准备对非稀有图使用崇高石"
        if bool(getattr(before, "corrupted", False)):
            return "状态错误：已腐化的地图不能再使用崇高石"
        if bool(getattr(after, "corrupted", False)):
            return "崇高石后读到已腐化，状态异常"
        if after_rarity != "rare":
            return f"崇高石后应仍为稀有图，实际读到稀有度 {after_rarity!r}"
        if (not bool(getattr(before, "mod_count_is_exact", False))
                or before.mod_count is None
                or not bool(getattr(after, "mod_count_is_exact", False))
                or after.mod_count is None):
            return "崇高石后无法精确读到词缀数"
        old_n, new_n = int(before.mod_count), int(after.mod_count)
        if new_n != old_n + 1:
            return f"崇高石后词缀数应 {old_n}→{old_n + 1}，实际 {old_n}→{new_n}"
        return None
    if action == ORB_VAAL:
        if not bool(getattr(after, "corrupted", False)):
            return "瓦尔宝珠后未读到腐化标记（Corrupted / 已汙染），状态不确定"
        return None
    return f"未知通货操作 {action!r}"


class CraftIO(Protocol):
    def cursor_pos(self) -> tuple[int, int]: ...
    def move_cursor(self, x: int, y: int) -> bool: ...
    def game_is_foreground(self) -> bool: ...
    def right_click(self) -> None: ...
    def left_click(self) -> None: ...
    def send_copy(self) -> None: ...
    def clipboard_sequence(self) -> int: ...
    def read_clipboard_text(self) -> str | None: ...


@dataclass(frozen=True)
class CraftEvent:
    kind: str          # cell | preflight | plan | action | crafted | skip | price
    index: int = 0
    total: int = 0
    orb: str = ""
    message: str = ""
    plan: CraftPlan | None = None
    stats: wa.WaystoneStats | None = None
    cell: tuple[int, int] | None = None
    crafted: bool = False


@dataclass(frozen=True)
class CraftFinished:
    outcome: str       # finished | stopped | error
    message: str
    identified: int
    crafted: int
    skipped: int
    actions: dict[str, int]
    copy_resends: int = 0


class _StopLoop(Exception):
    pass


class _AbortRun(Exception):
    pass


class CraftRunner:
    """Move -> read -> apply one orb -> re-read/validate, in a worker thread."""

    def __init__(self, io: CraftIO, cells: Sequence[tuple[int, int]],
                 orb_positions: Mapping[str, tuple[int, int]], *,
                 sleep_fn: Callable[[float], None] = time.sleep,
                 clock_fn: Callable[[], float] = time.monotonic) -> None:
        self.io = io
        self.cells = [(int(p[0]), int(p[1])) for p in cells]
        if not self.cells:
            raise ValueError("没有可制作的地图格")
        self.orb_positions: dict[str, tuple[int, int]] = {}
        for orb in ORB_KEYS:
            if orb not in orb_positions:
                raise ValueError(f"缺少{ORB_LABELS[orb]}的位置")
            pos = orb_positions[orb]
            self.orb_positions[orb] = (int(pos[0]), int(pos[1]))
        if len(set(self.orb_positions.values())) != len(ORB_KEYS):
            raise ValueError("三种通货不能记录到同一个位置")
        self._sleep_fn = sleep_fn
        self._clock = clock_fn
        self.events: queue.Queue[CraftEvent | CraftFinished] = queue.Queue()
        self._stop = threading.Event()
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        self.identified = 0
        self.crafted = 0
        self.action_counts: dict[str, int] = {orb: 0 for orb in ORB_KEYS}
        self.copy_resends = 0

    # ---- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("制作线程已经启动")
        self._thread = threading.Thread(target=self._run, name="WaystoneAutoCrafter",
                                         daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def wait_finished(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive()
                    and not self._done.is_set())

    # ---- checked input -----------------------------------------------------
    def _sleep(self, seconds: float) -> None:
        deadline = self._clock() + max(0.0, seconds)
        while True:
            if self._stop.is_set():
                raise _StopLoop
            left = deadline - self._clock()
            if left <= 0:
                return
            self._sleep_fn(min(_POLL_STEP_S, left))

    def _require_game(self) -> None:
        if not self.io.game_is_foreground():
            raise _AbortRun("游戏窗口不在前台，已停止自动制图")

    def _move_checked(self, xy: tuple[int, int], label: str) -> None:
        x, y = int(xy[0]), int(xy[1])
        if not self.io.move_cursor(x, y):
            raise _AbortRun(f"无法移动鼠标到{label}，已停止自动制图")
        self._sleep(_MOVE_SETTLE_S)
        self._require_game()
        try:
            actual = tuple(int(v) for v in self.io.cursor_pos())
        except Exception as exc:
            raise _AbortRun(f"无法确认鼠标是否到达{label}：{exc}") from exc
        if actual != (x, y):
            raise _AbortRun(f"鼠标没有到达{label}（可能被窗口遮挡或坐标已变化）")

    def _copy_text(self) -> str:
        for attempt, timeout in enumerate((_COPY_TIMEOUT_S, _COPY_RETRY_TIMEOUT_S)):
            self._require_game()
            before = self.io.clipboard_sequence()
            self.io.send_copy()
            sent_at = self._clock()
            if attempt:
                self.copy_resends += 1
            last_send = sent_at
            deadline = sent_at + timeout
            while self._clock() < deadline:
                if self.io.clipboard_sequence() != before:
                    self._sleep(_AFTER_COPY_S)
                    text = self.io.read_clipboard_text()
                    if not text or not text.strip():
                        raise _AbortRun("读到空剪贴板，已停止自动制图")
                    return text
                if self._clock() - last_send >= _COPY_RESEND_INTERVAL_S:
                    self._require_game()
                    self.io.send_copy()  # read-only retry; never click the orb again
                    self.copy_resends += 1
                    last_send = self._clock()
                self._sleep(_POLL_STEP_S)
                self._require_game()
        raise _AbortRun("高级复制 Ctrl+Alt+C 失败（剪贴板没有变化），已停止自动制图")

    def _preflight(self) -> None:
        self.events.put(CraftEvent("preflight", total=len(self.cells),
                                   message="先验证三种通货槽位…"))
        for orb in ORB_KEYS:
            label = ORB_LABELS[orb]
            self._move_checked(self.orb_positions[orb], f"{label}槽位")
            self._sleep(_HOVER_READ_S)
            got = detect_currency(self._copy_text())
            if got != orb:
                found = ORB_LABELS.get(got, "未识别到目标通货") if got else "未识别到目标通货"
                raise _AbortRun(
                    f"通货槽位校验失败：{label}位置读到「{found}」，不是{label}。"
                    f"请重新记录三种通货位置；尚未点击任何通货")

    # ---- main loop ---------------------------------------------------------
    def _run(self) -> None:
        outcome = "finished"
        message = ""
        original: tuple[int, int] | None = None
        try:
            original = self.io.cursor_pos()
            self._preflight()
            total = len(self.cells)
            for index, (x, y) in enumerate(self.cells):
                if self._stop.is_set():
                    raise _StopLoop
                self.events.put(CraftEvent("cell", index=index, total=total,
                                           message=f"正在读取第 {index + 1}/{total} 格…"))
                self._move_checked((x, y), f"第 {index + 1} 格")
                self._sleep(_HOVER_READ_S)
                text = self._copy_text()
                if not wa.looks_like_waystone(text):
                    self.events.put(CraftEvent(
                        "skip", index=index, total=total,
                        message="不是换界石（空格或别的物品），跳过"))
                    continue
                try:
                    stats = wa.parse_waystone_text(text)
                except Exception as exc:
                    self.events.put(CraftEvent(
                        "skip", index=index, total=total,
                        message=f"换界石文本解析失败，跳过：{exc}"))
                    continue
                self.identified += 1
                try:
                    plan = plan_for(stats)
                except CraftRuleError as exc:
                    self.events.put(CraftEvent(
                        "skip", index=index, total=total, message=str(exc)))
                    # A skipped map is already in a terminal state (for example
                    # already corrupted).  It will not be changed by any orb,
                    # so it is safe to offer its final stats to the local
                    # prefilter right away too.
                    self.events.put(CraftEvent(
                        "price", index=index, total=total, stats=stats, cell=(x, y)))
                    continue
                self.events.put(CraftEvent(
                    "plan", index=index, total=total, plan=plan,
                    message=plan.describe()))
                before = stats
                for orb in plan.steps:
                    if self._stop.is_set():
                        raise _StopLoop
                    label = ORB_LABELS[orb]
                    self._move_checked(self.orb_positions[orb], f"{label}槽位")
                    self.io.right_click()
                    self._sleep(_AFTER_ORB_CLICK_S)
                    self._require_game()
                    self._move_checked((x, y), f"第 {index + 1} 格")
                    self.io.left_click()
                    self.action_counts[orb] += 1
                    self._sleep(_AFTER_ITEM_CLICK_S)
                    # Do not make the user wait a large fixed delay after every
                    # click.  Poll by copying only (never by clicking again)
                    # until the expected transition appears or the bounded
                    # confirmation window expires.
                    confirm_deadline = self._clock() + _ACTION_CONFIRM_TIMEOUT_S
                    after = None
                    error = "尚未读到状态更新"
                    while True:
                        self._require_game()
                        after_text = self._copy_text()
                        if not wa.looks_like_waystone(after_text):
                            error = "使用通货后复制到的不是换界石，状态不确定"
                        else:
                            try:
                                after = wa.parse_waystone_text(after_text)
                            except Exception as exc:
                                error = f"使用通货后解析失败，状态不确定：{exc}"
                                after = None
                            else:
                                error = validate_after_action(orb, before, after) or ""
                                if not error:
                                    break
                        if self._clock() >= confirm_deadline:
                            break
                        self._sleep(_ACTION_CONFIRM_RETRY_S)
                    if error:
                        raise _AbortRun(
                            f"第 {index + 1} 格使用{label}后校验失败：{error}。"
                            "已停止自动制图，未继续消耗通货；请手动检查这张图")
                    before = after
                    if orb == ORB_ALCHEMY:
                        detail = f"点金石 → 稀有 {after.mod_count} 词"
                    elif orb == ORB_EXALT:
                        detail = f"崇高石 → {after.mod_count}/6 词"
                    else:
                        detail = "瓦尔宝珠 → 已腐化，完成"
                    self.events.put(CraftEvent(
                        "action", index=index, total=total, orb=orb, message=detail))
                self.crafted += 1
                self.events.put(CraftEvent(
                    "crafted", index=index, total=total,
                    message=f"第 {index + 1} 格完成"))
                # Vaal validation just read the final item. Submit this map to
                # the local prefilter/lookup queue now, while the worker moves
                # on to craft the next map (no second full inventory pass).
                self.events.put(CraftEvent(
                    "price", index=index, total=total, stats=before, cell=(x, y),
                    crafted=True))
        except _StopLoop:
            outcome = "stopped"
            message = "已停止自动制图。当前地图可能只完成了一部分，请手动检查。"
        except _AbortRun as exc:
            outcome = "error"
            message = f"{exc}。已停止自动制图。"
        except Exception as exc:
            outcome = "error"
            message = f"自动制图出错，已停止：{exc}"
        finally:
            if original is not None:
                try:
                    self.io.move_cursor(*original)
                except Exception:
                    pass
            usage = (f"点金石 {self.action_counts[ORB_ALCHEMY]}、"
                     f"崇高石 {self.action_counts[ORB_EXALT]}、"
                     f"瓦尔宝珠 {self.action_counts[ORB_VAAL]}")
            if outcome == "finished":
                message = (f"自动制图完成：检查 {len(self.cells)} 格，识别换界石 "
                           f"{self.identified} 张，完成 {self.crafted} 张。共使用{usage}。")
            else:
                message += f" 本次已使用：{usage}；完成 {self.crafted} 张。"
            self._done.set()
            self.events.put(CraftFinished(
                outcome=outcome, message=message, identified=self.identified,
                crafted=self.crafted, skipped=len(self.cells) - self.crafted,
                actions=dict(self.action_counts), copy_resends=self.copy_resends))
