"""Offline checks for the waystone clipboard parser and Trade2 payload builder."""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hotkeys  # noqa: E402
import trade_auth  # noqa: E402
import waystone_api as wa  # noqa: E402
import waystone_calibration as wcal  # noqa: E402
import waystone_craft as wc  # noqa: E402
import waystone_history as wh  # noqa: E402
import waystone_prefilter as wp  # noqa: E402


class NetworkRouteTests(unittest.TestCase):
    def test_stale_system_proxy_falls_back_to_direct(self) -> None:
        req = urllib.request.Request("https://example.invalid/api")
        sentinel = object()

        class FailingSystemOpener:
            def open(self, request, timeout=None):
                request.set_proxy("127.0.0.1:9", "https")  # what ProxyHandler does in place
                raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

        class DirectOpener:
            def __init__(self) -> None:
                self.urls: list[str] = []
                self.hosts: list[str] = []

            def open(self, request, timeout=None):
                self.urls.append(request.full_url)
                self.hosts.append(request.host)
                return sentinel

        direct = DirectOpener()
        with mock.patch.object(wa.urllib.request, "getproxies",
                               return_value={"https": "http://127.0.0.1:18081"}), \
                mock.patch.object(wa.urllib.request, "build_opener",
                                  return_value=FailingSystemOpener()) as build, \
                mock.patch.object(wa, "_DIRECT_OPENER", direct):
            self.assertIs(wa._open_url(req, 3), sentinel)
        build.assert_called_once_with()
        self.assertEqual(direct.urls, ["https://example.invalid/api"])
        self.assertEqual(direct.hosts, ["example.invalid"])

    def test_no_proxy_configured_does_not_retry_direct(self) -> None:
        req = urllib.request.Request("https://example.invalid/api")

        class FailingSystemOpener:
            def open(self, *args, **kwargs):
                raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

        class NeverUsedDirect:
            def open(self, *args, **kwargs):
                raise AssertionError("direct fallback should not run without a proxy")

        with mock.patch.object(wa.urllib.request, "getproxies", return_value={}), \
                mock.patch.object(wa.urllib.request, "build_opener",
                                  return_value=FailingSystemOpener()), \
                mock.patch.object(wa, "_DIRECT_OPENER", NeverUsedDirect()):
            with self.assertRaises(urllib.error.URLError):
                wa._open_url(req, 3)

    def test_http_error_is_not_retried_direct(self) -> None:
        req = urllib.request.Request("https://example.invalid/api")

        class Throttled:
            def open(self, request, timeout=None):
                raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, None)

        class NeverUsedDirect:
            def open(self, *args, **kwargs):
                raise AssertionError("HTTPError is a real server response and must not fall back")

        with mock.patch.object(wa.urllib.request, "getproxies",
                               return_value={"https": "http://127.0.0.1:18081"}), \
                mock.patch.object(wa.urllib.request, "build_opener", return_value=Throttled()), \
                mock.patch.object(wa, "_DIRECT_OPENER", NeverUsedDirect()):
            with self.assertRaises(urllib.error.HTTPError):
                wa._open_url(req, 3)


class RateLimitHeaderTests(unittest.TestCase):
    SEARCH_RULES = {
        "x-rate-limit-rules": "Ip",
        "x-rate-limit-ip": "5:10:60,15:60:300,30:300:1800,300:21600:3600",
        "x-rate-limit-ip-state": "3:10:0,10:60:0,10:300:0,30:21600:0",
    }

    def test_server_rules_replace_fallback_and_add_latency_cushion(self) -> None:
        limiter = wa.RateLimiter()
        limiter.update_from_headers(self.SEARCH_RULES)
        specs = [(w.limit, round(w.window, 2), len(w.times)) for w in limiter._windows]
        self.assertEqual(specs, [
            (5, 13.0, 3),
            (15, 63.0, 10),
            (30, 303.0, 10),
            (300, 21603.0, 30),
        ])

    def test_account_and_ip_rules_are_both_loaded(self) -> None:
        # Live logged-in Trade2 headers (2027-01-01): every request counts
        # against the Account rule and the IP rules at the same time.
        search = wa.RateLimiter()
        search.update_from_headers({
            "x-rate-limit-rules": "Account,Ip",
            "x-rate-limit-account": "3:5:60",
            "x-rate-limit-account-state": "2:5:0",
            "x-rate-limit-ip": "8:10:60,15:60:120,60:300:1800,600:21600:3600",
            "x-rate-limit-ip-state": "1:10:0,2:60:0,3:300:0,4:21600:0",
        })
        self.assertEqual(
            [(w.limit, round(w.window, 2), len(w.times)) for w in search._windows],
            [(3, 8.0, 2), (8, 13.0, 1), (15, 63.0, 2), (60, 303.0, 3), (600, 21603.0, 4)])

        fetch = wa.RateLimiter()
        fetch.update_from_headers({
            "x-rate-limit-rules": "Account,Ip",
            "x-rate-limit-account": "6:4:10",
            "x-rate-limit-account-state": "3:4:0",
            "x-rate-limit-ip": "12:4:60,16:12:60,100:300:300,1000:10800:1800",
            "x-rate-limit-ip-state": "2:4:0,1:12:0,2:300:0,3:10800:0",
        })
        self.assertEqual(
            [(w.limit, round(w.window, 2), len(w.times)) for w in fetch._windows],
            [(6, 7.0, 3), (12, 7.0, 2), (16, 15.0, 1), (100, 303.0, 2), (1000, 10803.0, 3)])

    def test_server_state_reserves_unknown_external_usage(self) -> None:
        limiter = wa.RateLimiter(windows=((5, 10.0),), latency_compensation=0.0)
        limiter.update_from_headers({
            "x-rate-limit-rules": "Ip",
            "x-rate-limit-ip": "5:10:60",
            "x-rate-limit-ip-state": "1:10:0",
        })
        self.assertEqual(len(limiter._windows[0].times), 1)
        limiter.wait()  # takes our own request slot (1 -> 2 used), no sleep needed
        limiter.update_from_headers({
            "x-rate-limit-rules": "Ip",
            "x-rate-limit-ip": "5:10:60",
            "x-rate-limit-ip-state": "4:10:0",
        })
        # Server says 4 used but our process only remembers 2: reserve 2 more.
        self.assertEqual(len(limiter._windows[0].times), 4)

    def test_search_and_fetch_use_independent_limiters(self) -> None:
        http = wa.Trade2Http()
        self.assertIsNot(http.search_limiter, http.fetch_limiter)
        self.assertIs(http.limiter, http.search_limiter)

    def test_long_429_fails_fast_without_parking_worker(self) -> None:
        class ErrorHeaders:
            def items(self):
                return {
                    "x-rate-limit-policy": "trade-search-request-limit",
                    "x-rate-limit-rules": "Ip",
                    "x-rate-limit-ip": "5:10:60,15:60:300,30:300:1800,300:21600:3600",
                    "x-rate-limit-ip-state": "5:10:0,15:60:0,30:300:0,30:21600:0",
                    "retry-after": "600",
                }.items()

        err = urllib.error.HTTPError(
            "https://example.invalid/search", 429, "Too Many Requests", ErrorHeaders(), None)
        http = wa.Trade2Http()
        before = time.monotonic()
        seen = []
        with mock.patch.object(wa, "_open_url", side_effect=err), \
                mock.patch.object(wa.time, "sleep") as sleeper:
            with self.assertRaises(wa.TradeQuotaWaitError) as caught:
                http.search({}, progress=seen.append)
        sleeper.assert_not_called()
        self.assertLess(time.monotonic() - before, 0.5)
        self.assertGreaterEqual(caught.exception.wait_seconds, 599)
        self.assertGreaterEqual(http.cooldown_until - before, 599)
        self.assertIn("搜索限流", str(caught.exception))
        self.assertIn("服务器要求等待约 600 秒", str(caught.exception))
        self.assertIn("超过 60 秒自动等待上限", str(caught.exception))
        self.assertIn("已停止本次及排队中的自动查价", str(caught.exception))
        self.assertIn("已取得的价格保留", str(caught.exception))
        self.assertIn("未定价的成品不计入历史统计", str(caught.exception))
        self.assertIn("请稍后手动重查", str(caught.exception))
        self.assertNotIn("自动重试", str(caught.exception))
        self.assertIn("正在发送搜索请求…", seen)

        # The next queued lookup must fail immediately from the same
        # cooldown, without sleeping an hour or touching the network.
        queued_seen: list[str] = []
        with mock.patch.object(wa, "_open_url",
                               side_effect=AssertionError("must not send during long cooldown")) as opened, \
                mock.patch.object(wa.time, "sleep") as queued_sleeper:
            with self.assertRaises(wa.TradeQuotaWaitError) as queued:
                http.search({}, progress=queued_seen.append)
        opened.assert_not_called()
        queued_sleeper.assert_not_called()
        self.assertGreater(queued.exception.wait_seconds, 590)
        self.assertIn("未定价的成品不计入历史统计", str(queued.exception))

    def test_long_local_quota_wait_fails_fast_with_actionable_message(self) -> None:
        http = wa.Trade2Http()
        http.search_limiter.update_from_headers({
            "x-rate-limit-rules": "Ip",
            "x-rate-limit-ip": "5:10:60,15:60:300,30:300:1800,300:21600:3600",
            "x-rate-limit-ip-state": "1:10:0,1:60:0,1:300:0,300:21600:0",
        })
        seen: list[str] = []
        before = time.monotonic()
        with mock.patch.object(wa, "_open_url", side_effect=AssertionError("must not send")):
            with self.assertRaises(wa.TradeQuotaWaitError) as caught:
                http.search({}, progress=seen.append)
        self.assertLess(time.monotonic() - before, 0.5)  # did not sleep for ~6 hours
        message = str(caught.exception)
        self.assertIn("搜索配额暂时用尽", message)
        self.assertIn("300 次/6 小时", message)
        self.assertIn("卡在「候选」", message)
        self.assertIn("手动重查", message)
        self.assertGreater(caught.exception.wait_seconds, 21000)
        self.assertTrue(any("配额暂时用尽" in msg for msg in seen))


class PriceDisplayTests(unittest.TestCase):
    @staticmethod
    def _rates() -> wa.CurrencyRates:
        rates = wa.CurrencyRates()
        # 1 E = 0.5 C, 1 D = 10 C (simple fixed test rates).
        rates.primary_per_unit = {"chaos": 1.0, "exalted": 0.5, "divine": 10.0}
        rates.fetched_at = 10 ** 30
        return rates

    def test_under_1c_uses_exalted(self) -> None:
        rates = self._rates()
        self.assertEqual(rates.format_chaos_price(0.4), ("0", "E"))
        self.assertEqual(rates.format_chaos_price(0.999999), ("1", "E"))

    def test_1c_through_under_5d_stays_chaos(self) -> None:
        rates = self._rates()
        self.assertEqual(rates.format_chaos_price(1.0), ("1", "C"))
        self.assertEqual(rates.format_chaos_price(49.0), ("49", "C"))
        self.assertEqual(rates.format_chaos_price(49.9), ("49", "C"))

    def test_chaos_is_used_unless_listings_are_all_divine(self) -> None:
        rates = self._rates()
        self.assertEqual(rates.format_chaos_price(50.0), ("50", "C"))
        # High converted value alone is not enough: Chaos listings stay in C.
        self.assertEqual(rates.format_chaos_price(50.0, ["chaos"]), ("50", "C"))
        self.assertEqual(rates.format_chaos_price(60.0, ["chaos", "chaos"]), ("60", "C"))
        # A single non-Divine listing means C, even if the number is a whole D.
        self.assertEqual(rates.format_chaos_price(50.0, ["divine", "chaos"]), ("50", "C"))
        self.assertEqual(rates.format_chaos_price(60.0, ["divine", "exalted"]), ("60", "C"))
        # All-Divine listings still fall back to C when the computed value is
        # fractional D (e.g. 5.5 D from quartile interpolation), or below 1 D.
        self.assertEqual(rates.format_chaos_price(55.0, ["divine"]), ("55", "C"))
        self.assertEqual(rates.format_chaos_price(78.84, ["divine"]), ("78", "C"))
        self.assertEqual(rates.format_chaos_price(4.0, ["divine"]), ("4", "C"))

    def test_divine_requires_all_listings_divine_and_whole_divine_value(self) -> None:
        rates = self._rates()
        # All listings are D and values are whole D, even below the old 5D
        # threshold, so these stay Divine.
        self.assertEqual(rates.format_chaos_price(10.0, ["divine"]), ("1", "D"))
        self.assertEqual(rates.format_chaos_price(20.0, ["divine", "divine"]), ("2", "D"))
        self.assertEqual(rates.format_chaos_price(70.0, ["divine"] * 10), ("7", "D"))

    def test_price_text_uses_uppercase_e(self) -> None:
        self.assertEqual(wa.price_text(20, "exalted"), "20 E")
        # Listed asking prices are also display prices: drop the fractional
        # part, never round 1.9 up to 2.
        self.assertEqual(wa.price_text(1.9, "divine"), "1 D")
        self.assertEqual(wa.price_text(0.4, "chaos"), "0 C")
        self.assertEqual(wa.floor_price_number(100000.9), "100,000")
        self.assertEqual(wa.floor_price_display("13.3 C"), "13 C")

    def test_suggested_listing_price_is_low_end_quartile(self) -> None:
        self.assertEqual(
            wa.suggest_listing_price([12, 10, 11, 10, 12, 11, 12, 11, 12, 12]), 11.0)
        # A single abnormally cheap listing must not drag the suggestion down.
        self.assertEqual(
            wa.suggest_listing_price([1, 100, 100, 100, 100, 100, 100, 100, 100, 100]), 100.0)
        self.assertEqual(wa.suggest_listing_price([7]), 7)
        self.assertEqual(wa.suggest_listing_price([10, 20]), 12.5)
        self.assertIsNone(wa.suggest_listing_price([]))

    def test_lookup_attaches_threshold_display_labels(self) -> None:
        rates = self._rates()
        stats = wa.parse_waystone_text(
            (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))

        class StubHttp:
            def search(self, payload, progress=None):
                return {"total": 1, "id": "q1", "result": ["r1"]}

            def fetch(self, ids, query_id, progress=None):
                return [{"listing": {"price": {"amount": 0.4, "currency": "chaos"}}}]

        res = wa.lookup_waystone(stats, rates=rates, http=StubHttp())
        self.assertEqual(res.median_display, "0 E")
        self.assertEqual(res.min_display, "0 E")
        self.assertEqual(res.suggested_display, "0 E")
        self.assertEqual(res.suggested_chaos, 0.4)

    def test_lookup_display_currency_follows_fetched_listing_currencies(self) -> None:
        rates = self._rates()
        stats = wa.parse_waystone_text(
            (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))

        def lookup(prices: list[tuple[float, str]]) -> wa.PriceLookupResult:
            rows = [{"listing": {"price": {"amount": amount, "currency": currency}}}
                    for amount, currency in prices]

            class StubHttp:
                def search(self, payload, progress=None):
                    return {"total": len(rows), "id": "q", "result": list(range(len(rows)))}

                def fetch(self, ids, query_id, progress=None):
                    return rows

            return wa.lookup_waystone(stats, rates=rates, http=StubHttp())

        # All three sellers ask in Divine and the computed values are whole D:
        # even 1D/2D (below the old 5D threshold) stay Divine.
        whole_divine = lookup([(1, "divine"), (1, "divine"), (2, "divine")])
        self.assertEqual((whole_divine.min_display, whole_divine.median_display,
                          whole_divine.suggested_display), ("1 D", "1 D", "1 D"))
        self.assertAlmostEqual(whole_divine.suggested_chaos or 0, 10.0)

        # All sellers use D, but the quartile interpolation is 1.5D: that
        # suggested price is not a whole D, so the suggestion is shown in C.
        frac = lookup([(1, "divine"), (2, "divine"), (3, "divine")])
        self.assertEqual(frac.min_display, "1 D")
        self.assertEqual(frac.median_display, "2 D")
        self.assertEqual(frac.suggested_display, "15 C")

        # Mixed C/D listings: never Divine, even though 5D/6D equal round
        # multiples in Chaos.  The headline and detail labels all use C.
        mixed = lookup([(5, "divine"), (60, "chaos"), (60, "chaos")])
        self.assertEqual((mixed.min_display, mixed.median_display,
                          mixed.suggested_display), ("50 C", "60 C", "55 C"))

        # All-Chaos listings also stay in Chaos even when the converted value
        # would be an exact whole Divine amount.
        all_chaos = lookup([(60, "chaos"), (60, "chaos")])
        self.assertEqual((all_chaos.min_display, all_chaos.median_display,
                          all_chaos.suggested_display), ("60 C", "60 C", "60 C"))


class ModFilterTests(unittest.TestCase):
    @staticmethod
    def _stats() -> wa.WaystoneStats:
        return wa.parse_waystone_text(
            (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))

    def test_exact_7_and_8_mod_filters_override_parsed_count(self) -> None:
        st = self._stats()  # sample parses as 8 modifiers
        auto = wa.build_search_payload(st)["query"]["stats"][0]["filters"][0]["value"]
        self.assertEqual(auto, {"min": 8})
        for wanted in (7, 8):
            value = wa.build_search_payload(
                st, mod_filter=str(wanted))["query"]["stats"][0]["filters"][0]["value"]
            self.assertEqual(value, {"min": wanted, "max": wanted})
        with self.assertRaises(ValueError):
            wa.build_search_payload(st, mod_filter="6")

    def test_lookup_uses_selected_exact_filter(self) -> None:
        class StubHttp:
            def __init__(self) -> None:
                self.payload = None

            def search(self, payload, progress=None):
                self.payload = payload
                return {"total": 0, "id": "q1", "result": []}

            def fetch(self, ids, query_id, progress=None):
                raise AssertionError("no fetch expected for empty result")

        http = StubHttp()
        st = self._stats()
        res = wa.lookup_waystone(st, rates=PriceDisplayTests._rates(), http=http, mod_filter="7")
        self.assertEqual(res.mod_filter, "7")
        value = http.payload["query"]["stats"][0]["filters"][0]["value"]
        self.assertEqual(value, {"min": 7, "max": 7})


class LookupHistoryTests(unittest.TestCase):
    def test_history_keeps_raw_item_text_price_and_failed_lookup(self) -> None:
        path = Path(__file__).parent / "_history_test_basic.jsonl"
        path.unlink(missing_ok=True)
        try:
            stats = wa.parse_waystone_text(
                (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))
            listings = [{"amount": 9.0, "currency": "chaos", "chaos": 9.0,
                         "label": "9 C", "chaos_label": "9 C"}]
            result = wa.PriceLookupResult(
                stats=stats, mode="min", total=42, sample_size=1,
                median_chaos=11.0, min_chaos=9.0, min_label="9 C", listings=listings,
                suggested_chaos=10.0, suggested_display="10 C",
                median_display="11 C", min_display="9 C", mod_filter="8")
            store = wh.HistoryStore(path)
            store.record_result(result, source="扫描第 3 格")
            store.record_result(result, source="Ctrl+C", from_cache=True)
            store.record_error(stats, source="Ctrl+C", mod_filter="7", message="timeout")
            records = wh.load_records(path)
            self.assertEqual(len(records), 3)
            first = records[0]
            self.assertEqual(first["status"], "ok")
            self.assertEqual(first["mod_filter"], "8")
            self.assertEqual(first["source"], "扫描第 3 格")
            self.assertEqual(first["item"]["raw_text"], stats.raw_text)
            self.assertEqual(first["item"]["mod_count"], 8)
            self.assertEqual(first["price"]["suggested_chaos"], 10.0)
            self.assertEqual(first["price"]["listings"], listings)
            self.assertEqual(records[1]["from_cache"], True)
            self.assertEqual(records[2]["status"], "error")
            self.assertEqual(records[2]["item"]["raw_text"], stats.raw_text)
            self.assertEqual(records[2]["error"], "timeout")
        finally:
            path.unlink(missing_ok=True)


class PrefilterTests(unittest.TestCase):
    @staticmethod
    def _sample() -> wa.WaystoneStats:
        return wa.parse_waystone_text(
            (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))

    def test_prefilter_is_local_high_recall_and_keeps_6mod_safety_net(self) -> None:
        st = self._sample()
        d = wp.classify(st)  # tier15, 8词, 怪物效能 31
        self.assertTrue(d.candidate)
        self.assertIn("怪物效能≥31", d.rule_reasons)
        self.assertEqual(d.allowed_counts, (6, 7, 8))

        six = wa.WaystoneStats(
            tier=16, mod_count=6, pack_size=9, monster_effectiveness=28,
            item_rarity=13, drop_chance=90, monster_rarity=41,
            mod_count_is_exact=True)
        # v2.2: every T16 is a direct candidate regardless of secondary stats.
        self.assertTrue(wp.classify(six).candidate)
        self.assertIn("T16+直接入选", wp.rule_reasons(six))
        self.assertFalse(wp.classify(six, allowed_counts=(7, 8)).candidate)
        plain_t16 = wa.WaystoneStats(
            tier=16, mod_count=6, pack_size=10, monster_effectiveness=13,
            item_rarity=25, drop_chance=90, monster_rarity=23,
            mod_count_is_exact=True)
        # A plain T16 with no secondary-stat qualifier used to be missed; new
        # labels showed these are still 3-4C, so T16 alone now qualifies.
        self.assertTrue(wp.classify(plain_t16).candidate)
        self.assertEqual(wp.rule_reasons(plain_t16), ("T16+直接入选",))
        # Higher T16 maps also keep the direct reason alongside any matched
        # stat rules.
        t16_rarity = wa.WaystoneStats(
            tier=16, mod_count=6, pack_size=7, monster_effectiveness=15,
            item_rarity=26, drop_chance=95, monster_rarity=48,
            mod_count_is_exact=True)
        self.assertTrue(wp.classify(t16_rarity).candidate)
        self.assertIn("T16+直接入选", wp.rule_reasons(t16_rarity))

        low = wa.WaystoneStats(
            tier=15, mod_count=7, pack_size=10, monster_effectiveness=13,
            item_rarity=25, drop_chance=110, monster_rarity=18,
            mod_count_is_exact=True)
        self.assertFalse(wp.classify(low).candidate)
        self.assertEqual(wp.rule_reasons(low), ())

        # An estimated count must not hard-reject a rule hit (avoid false negatives).
        uncertain = wa.WaystoneStats(
            tier=15, mod_count=3, pack_size=10, monster_effectiveness=31,
            item_rarity=25, drop_chance=110, monster_rarity=18,
            mod_count_is_exact=False)
        self.assertTrue(wp.classify(uncertain, allowed_counts=(7, 8)).candidate)
        self.assertFalse(wp.classify(self._sample(), allowed_counts=()).candidate)

    def test_composite_rules_cover_moderate_double_high_cases(self) -> None:
        # Not only the effectiveness+item-rarity example: generic two-of-five
        # near-threshold synergy and other mined pairs must also qualify.
        def st(**kw):
            base = dict(tier=15, mod_count=7, pack_size=10, monster_effectiveness=13,
                        item_rarity=25, drop_chance=110, monster_rarity=18,
                        mod_count_is_exact=True)
            base.update(kw)
            return wa.WaystoneStats(**base)

        eff_iir = st(monster_effectiveness=29, item_rarity=40)
        self.assertTrue(wp.classify(eff_iir).candidate)
        self.assertIn("怪物效能≥29且物品稀有度≥40", wp.rule_reasons(eff_iir))

        near_pair = st(item_rarity=47, drop_chance=115)  # two near-high stats
        reasons = wp.rule_reasons(near_pair)
        self.assertTrue(any(r.startswith("双高协同：") for r in reasons))
        self.assertTrue(wp.classify(near_pair).candidate)

        another_direction = st(monster_rarity=42, drop_chance=130)
        self.assertTrue(wp.classify(another_direction).candidate)
        self.assertIn("掉落機率≥130且怪物稀有度≥42", wp.rule_reasons(another_direction))

        # One near-high stat alone is still below the prefilter.
        one_high = st(drop_chance=115)
        self.assertFalse(wp.classify(one_high).candidate)

    def test_builtin_regex_preview_matches_rule_and_custom_patterns_override_counts(self) -> None:
        def text(tier=15, mr=18, eff=13, iir=25, drop=110, pack=10):
            return (f"換界石（階級 {tier}）\n"
                    f"怪物稀有度: +{mr}% (augmented)\n"
                    f"怪物效能: +{eff}% (augmented)\n"
                    f"物品稀有度: +{iir}% (augmented)\n"
                    f"換界石掉落機率: +{drop}% (augmented)\n"
                    f"怪群大小: +{pack}% (augmented)")

        def stats(**kw):
            values = dict(tier=15, mr=18, eff=13, iir=25, drop=110, pack=10)
            values.update(kw)
            return wa.WaystoneStats(
                tier=values["tier"], mod_count=values.get("mod_count", 7),
                pack_size=values["pack"],
                monster_effectiveness=values["eff"], item_rarity=values["iir"],
                drop_chance=values["drop"], monster_rarity=values["mr"],
                mod_count_is_exact=True, raw_text=text(**values))

        pattern = wp.builtin_regex()
        self.assertGreater(len(pattern), 1000)  # full v2.3 builtin, not the short stash v1
        self.assertTrue(re.search(pattern, self._sample().raw_text))
        low = stats()
        self.assertFalse(wp.rule_reasons(low))
        self.assertIsNone(re.search(pattern, low.raw_text))
        short = {"monster_rarity": "mr", "monster_effectiveness": "eff",
                 "item_rarity": "iir", "drop_chance": "drop", "pack_size": "pack"}
        for field, threshold in wp._SINGLE:
            over = stats(**{short[field]: threshold})
            under = stats(**{short[field]: threshold - 1})
            self.assertTrue(wp.rule_reasons(over), field)
            self.assertTrue(re.search(pattern, over.raw_text), (field, threshold))
            self.assertFalse(wp.rule_reasons(under), field)
            self.assertIsNone(re.search(pattern, under.raw_text), (field, threshold - 1))
        for a, av, b, bv in wp._PAIRS:
            over = stats(**{short[a]: av, short[b]: bv})
            under = stats(**{short[a]: av, short[b]: bv - 1})
            self.assertTrue(wp.rule_reasons(over), (a, av, b, bv))
            self.assertEqual(bool(re.search(pattern, over.raw_text)), bool(wp.rule_reasons(over)),
                             (a, av, b, bv))
            self.assertEqual(bool(re.search(pattern, under.raw_text)), bool(wp.rule_reasons(under)),
                             (a, av, b, bv - 1))
        t16_low = stats(tier=16, drop=90)
        self.assertEqual(wp.rule_reasons(t16_low), ("T16+直接入选",))
        self.assertIsNotNone(re.search(pattern, t16_low.raw_text))
        # A low-stat T15 still misses; the new unconditional branch is T16+
        # only, not a blanket tier cutoff for every nearby tier.
        self.assertFalse(wp.rule_reasons(stats(tier=15, drop=90)))
        self.assertIsNone(re.search(pattern, stats(tier=15, drop=90).raw_text))

        path = Path(__file__).parent / f"_prefilter_regex_unit_{os.getpid()}.json"
        try:
            path.unlink(missing_ok=True)
            wp.save_custom_patterns(path, [r"獨特詞"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [r"獨特詞"])
            self.assertEqual(wp.load_custom_patterns(path), [r"獨特詞"])
            custom = wp.WaystoneStats(
                tier=15, mod_count=6, pack_size=10, monster_effectiveness=13,
                item_rarity=25, drop_chance=110, monster_rarity=18,
                mod_count_is_exact=True, raw_text="這張圖有獨特詞")
            self.assertFalse(wp.classify(custom).candidate)
            decision = wp.classify(custom, allowed_counts=(), custom_patterns=[r"獨特詞"])
            self.assertTrue(decision.candidate)
            self.assertEqual(decision.custom_matches, (r"獨特詞",))
            self.assertFalse(wp.classify(custom, custom_patterns=["(["]).candidate)
        finally:
            path.unlink(missing_ok=True)

    def test_v23_every_exact_eight_modifier_map_is_candidate_and_marked_by_regex(self) -> None:
        low_fields = dict(
            pack_size=10, monster_effectiveness=13, item_rarity=25,
            drop_chance=110, monster_rarity=18)

        def raw(n: int) -> str:
            lines = ["物品種類: 換界石", "稀有度: 稀有", "換界石（階級 14）", "--------",
                     "物品等級: 80", "--------"]
            for i in range(n):
                kind = "前綴" if i % 2 == 0 else "後綴"
                lines.extend([f'{{ {kind} "測試{i}"(階層：1) }}', f"怪物增加 {i + 1}% 測試效果"])
            lines.extend(["--------",
                          "可用於地圖裝置以進入地圖。每個換界石只能被使用一次。"])
            return "\n".join(lines)

        # A low-roll T14 8-mod map used to miss every stat/tier clause.  It now
        # passes unconditionally while the explicit 8-mod switch is on.
        eight = wa.WaystoneStats(tier=14, mod_count=8, mod_count_is_exact=True,
                                 rarity="rare", raw_text=raw(8), **low_fields)
        decision = wp.classify(eight)
        self.assertTrue(decision.candidate)
        self.assertIn("8词全收", decision.rule_reasons)
        self.assertEqual(wp.rule_reasons(eight), ("8词全收",))
        self.assertIn("v2.3", wp.RULE_NAME)
        # Turning off the 8词 count switch is still an explicit opt-out.
        self.assertFalse(wp.classify(eight, allowed_counts=(6, 7)).candidate)
        self.assertFalse(wp.classify(eight, allowed_counts=()).candidate)

        # Only definite 8-mod counts get the unconditional rule; 7-mod maps
        # still use the historical stat/pair rules, and estimates are not
        # mislabeled as an exact eight.
        seven = wa.WaystoneStats(tier=14, mod_count=7, mod_count_is_exact=True,
                                 rarity="rare", raw_text=raw(7), **low_fields)
        self.assertFalse(wp.classify(seven).candidate)
        self.assertEqual(wp.rule_reasons(seven), ())
        estimated = wa.WaystoneStats(tier=14, mod_count=8, mod_count_is_exact=False,
                                     rarity="rare", **low_fields)
        self.assertFalse(wp.classify(estimated).candidate)
        self.assertEqual(wp.rule_reasons(estimated), ())

        pattern = wp.builtin_regex()
        parsed8 = wa.parse_waystone_text(raw(8))
        self.assertEqual((parsed8.tier, parsed8.mod_count, parsed8.mod_count_is_exact),
                         (14, 8, True))
        self.assertEqual(bool(re.search(pattern, raw(8))), bool(wp.classify(parsed8).candidate))
        self.assertIsNotNone(re.search(pattern, raw(8)))
        # The exported regex uses the same exact boundary as the numeric rule.
        self.assertIsNone(re.search(pattern, raw(7)))
        self.assertIsNone(re.search(pattern, raw(9)))


class HotkeyConfigTests(unittest.TestCase):
    def test_parse_plain_and_modified_hotkeys(self) -> None:
        plain = hotkeys.parse_hotkey("f8")
        self.assertEqual((plain.text, plain.modifiers, plain.virtual_key), ("F8", 0, 0x77))
        chord = hotkeys.parse_hotkey("shift+ctrl+q")
        self.assertEqual(chord.text, "Ctrl+Shift+Q")
        self.assertEqual(chord.modifiers, hotkeys.MOD_CONTROL | hotkeys.MOD_SHIFT)
        self.assertEqual(chord.virtual_key, ord("Q"))
        self.assertEqual(hotkeys.parse_hotkey("Ctrl+Alt+C").text, "Ctrl+Alt+C")
        self.assertEqual(hotkeys.parse_hotkey("alt+1").text, "Alt+1")
        self.assertEqual(hotkeys.parse_hotkey("F24").virtual_key, 0x87)

    def test_parse_rejects_invalid_hotkeys(self) -> None:
        for bad in ("", "Ctrl+", "Ctrl+Alt", "NoSuchKey", "F25", "Ctrl+F8+Q"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    hotkeys.parse_hotkey(bad)

    def test_duplicate_bindings_are_rejected(self) -> None:
        values = dict(hotkeys.DEFAULT_BINDINGS)
        values["clear"] = values["query"]
        with self.assertRaisesRegex(ValueError, "按键重复"):
            hotkeys.canonicalize_bindings(values)

    def test_save_and_load_roundtrip_fallback(self) -> None:
        path = Path(__file__).parent / "_hotkeys_test_roundtrip.json"
        try:
            custom = dict(hotkeys.DEFAULT_BINDINGS)
            custom["query"] = "ctrl+alt+q"
            custom["scan"] = "Shift+F11"
            hotkeys.save_bindings(path, custom)
            loaded = hotkeys.load_bindings(path)
            self.assertEqual(loaded["query"], "Ctrl+Alt+Q")
            self.assertEqual(loaded["scan"], "Shift+F11")
            self.assertEqual(loaded["start"], "F5")
            # Configs saved before v0.5.0 / v0.6.0 lack newer roles: fill defaults.
            new_roles = {"pitch", "orb_alchemy", "orb_exalt", "orb_vaal", "craft"}
            old = {"version": 1, "hotkeys": {
                k: v for k, v in hotkeys.DEFAULT_BINDINGS.items() if k not in new_roles}}
            path.write_text(json.dumps(old), encoding="utf-8")
            migrated = hotkeys.load_bindings(path)
            self.assertEqual(migrated["pitch"], "F9")
            self.assertEqual(migrated["orb_alchemy"], "F1")
            self.assertEqual(migrated["orb_exalt"], "F2")
            self.assertEqual(migrated["orb_vaal"], "F3")
            self.assertEqual(migrated["craft"], "F4")
            self.assertEqual(migrated["query"], "F8")
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(hotkeys.load_bindings(path), hotkeys.DEFAULT_BINDINGS)
        finally:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)


class PitchCalibrationMathTests(unittest.TestCase):
    def test_default_pitch_scales_with_screen_height_as_a_starting_guess(self) -> None:
        from waystone_input import estimated_grid_pitch
        self.assertEqual(estimated_grid_pitch(2160), 106)
        self.assertEqual(estimated_grid_pitch(1440), 70)
        self.assertEqual(estimated_grid_pitch(1080), 53)
        self.assertEqual(estimated_grid_pitch(900), 44)
        self.assertEqual(estimated_grid_pitch(768), 38)
        self.assertEqual(estimated_grid_pitch(None), 106)
        self.assertEqual(estimated_grid_pitch(100), 24)  # floor guard

    def test_measure_pitch_accepts_adjacent_horizontal_or_vertical_points(self) -> None:
        from waystone_input import measure_grid_pitch
        self.assertEqual(measure_grid_pitch((100, 100), (206, 101)), 106)
        self.assertEqual(measure_grid_pitch((100, 100), (99, 206)), 106)
        self.assertEqual(measure_grid_pitch((206, 101), (100, 100)), 106)
        # Jitter tolerance on the shorter axis.
        self.assertEqual(measure_grid_pitch((100, 100), (154, 109)), 54)
        for bad in (((100, 100), (104, 101)),
                    ((100, 100), (200, 200)),
                    ((0, 0), (500, 0))):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    measure_grid_pitch(*bad)


class AlertSoundTests(unittest.TestCase):
    def test_bundled_chime_is_soft_and_played_asynchronously(self) -> None:
        import math
        import wave
        from array import array
        from unittest import mock
        import waystone_overlay as wo

        path = Path(__file__).resolve().parents[1] / "assets" / "waystone-chime.wav"
        self.assertTrue(path.is_file())
        with wave.open(str(path), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), 48_000)
            frames = wav.getnframes()
            self.assertAlmostEqual(frames / 48_000, 0.78, places=2)
            samples = array("h")
            samples.frombytes(wav.readframes(frames))
        if sys.byteorder == "big":
            samples.byteswap()
        peak = max(abs(value) for value in samples) / 32768.0
        rms = math.sqrt(sum(value * value for value in samples) / len(samples)) / 32768.0
        # A gentle two-tone chime: audible but well below a full-scale beep.
        self.assertGreater(peak, 0.08)
        self.assertLessEqual(peak, 0.30)
        self.assertGreater(rms, 0.01)
        self.assertLessEqual(rms, 0.12)
        self.assertEqual(wo.alert_sound_path(), path)
        import winsound
        with mock.patch("winsound.PlaySound") as play:
            self.assertTrue(wo.play_soft_chime())
            args = play.call_args.args
            self.assertEqual(args[0], str(path))
            self.assertTrue(args[1] & winsound.SND_FILENAME)
            self.assertTrue(args[1] & winsound.SND_ASYNC)
            self.assertTrue(args[1] & winsound.SND_NODEFAULT)


class AppIconAssetTests(unittest.TestCase):
    def test_bundled_icon_assets_are_rgba_png_and_multi_resolution_ico(self) -> None:
        import struct
        import waystone_overlay as wo

        for getter, dimension in ((wo.app_icon_png_path, 512),
                                  (wo.app_icon_ui_path, 408),
                                  (wo.app_icon_15_png_path, 512),
                                  (wo.app_icon_15_ui_path, 408)):
            path = getter()
            self.assertTrue(path.is_file(), path)
            raw = path.read_bytes()
            self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")
            width, height, depth, color_type = struct.unpack(">IIBB", raw[16:26])
            self.assertEqual((width, height, depth, color_type),
                             (dimension, dimension, 8, 6), path.name)  # 8-bit RGBA

        primary = wo.app_icon_ico_path().read_bytes()
        secondary = wo.app_icon_15_ico_path().read_bytes()
        self.assertNotEqual(primary, secondary)  # distinct tier-16 vs tier-15 art
        for raw in (primary, secondary):
            reserved, icon_type, count = struct.unpack_from("<HHH", raw, 0)
            self.assertEqual((reserved, icon_type), (0, 1))
            self.assertEqual(count, 9)
            sizes = set()
            for index in range(count):
                width, height, colours, pad, planes, bits, size, offset = struct.unpack_from(
                    "<BBBBHHII", raw, 6 + index * 16)
                width = width or 256
                height = height or 256
                self.assertEqual(width, height)
                self.assertEqual(bits, 32)
                self.assertGreaterEqual(size, 8)
                self.assertLessEqual(offset + size, len(raw))
                sizes.add(width)
            self.assertEqual(sizes, {16, 20, 24, 32, 40, 48, 64, 128, 256})


class BundledLayoutTests(unittest.TestCase):
    def test_packaged_assets_resolve_from_assets_and_login_host_folders(self) -> None:
        import shutil
        import waystone_overlay as wo

        root = Path(__file__).parent / "_bundle_layout_probe"
        try:
            (root / "assets").mkdir(parents=True)
            (root / "login_host").mkdir()
            icons = {
                wo.app_icon_png_path: "waystone-app-icon.png",
                wo.app_icon_ui_path: "waystone-app-icon-ui.png",
                wo.app_icon_ico_path: "waystone-app-icon.ico",
                wo.app_icon_15_png_path: "waystone-app-icon-15.png",
                wo.app_icon_15_ui_path: "waystone-app-icon-15-ui.png",
                wo.app_icon_15_ico_path: "waystone-app-icon-15.ico",
                wo.calibration_guide_path: "waystone-calibration-guide.png",
                wo.alert_sound_path: "waystone-chime.wav",
            }
            for filename in icons.values():
                (root / "assets" / filename).write_bytes(b"probe")
            (root / "login_host" / "WaystoneLogin.exe").write_bytes(b"probe")
            with mock.patch.object(wo.sys, "frozen", True, create=True), \
                    mock.patch.object(wo.sys, "executable",
                                      str(root / "WaystoneOverlay.exe")):
                for getter, filename in icons.items():
                    self.assertEqual(getter(), root / "assets" / filename)
                self.assertEqual(wo.login_helper_path(),
                                 root / "login_host" / "WaystoneLogin.exe")
                # A flat legacy install is still recognized during migration.
                (root / "assets" / "waystone-chime.wav").unlink()
                legacy = root / "waystone-chime.wav"
                legacy.write_bytes(b"probe")
                self.assertEqual(wo.alert_sound_path(), legacy)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class ProgressFeedbackTests(unittest.TestCase):
    def test_limiter_reports_the_blocking_window_and_wait(self) -> None:
        limiter = wa.RateLimiter(windows=((2, 5.0),), latency_compensation=0.0)
        limiter.wait()
        limiter.wait()

        class StopSleep(Exception):
            pass

        seen = []
        with mock.patch.object(wa.time, "sleep", side_effect=StopSleep):
            with self.assertRaises(StopSleep):
                limiter.wait(lambda delay, blockers: seen.append((delay, blockers)))
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0][0], 0)
        self.assertEqual(seen[0][1], [(2, 5.0)])

    def test_lookup_progress_explains_search_fetch_and_calculation(self) -> None:
        rates = PriceDisplayTests._rates()
        stats = wa.parse_waystone_text(
            (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))
        seen: list[str] = []

        class StubHttp:
            def search(self, payload, progress=None):
                return {"total": 123, "id": "q1", "result": ["r1", "r2"]}

            def fetch(self, ids, query_id, progress=None):
                return [
                    {"listing": {"price": {"amount": 1.0, "currency": "chaos"}}},
                    {"listing": {"price": {"amount": 2.0, "currency": "chaos"}}},
                ]

        wa.lookup_waystone(stats, rates=rates, http=StubHttp(), progress=seen.append)
        self.assertTrue(any("搜索到 123 笔挂单" in m and "前 2 笔" in m for m in seen))
        self.assertTrue(any("取价完成" in m and "计算参考价" in m for m in seen))


class TradeLoginTests(unittest.TestCase):
    TOKEN = "a1b2c3d4e5f60718293a4b5c6d7e8f90"

    def test_extract_poesessid_from_valid_formats(self) -> None:
        self.assertEqual(trade_auth.extract_poesessid(self.TOKEN), self.TOKEN)
        self.assertEqual(trade_auth.extract_poesessid(
            "foo=1; POESESSID=" + self.TOKEN + "; bar=2"), self.TOKEN)
        self.assertEqual(trade_auth.extract_poesessid(
            '{"POESESSID": "' + self.TOKEN + '"}'), self.TOKEN)
        self.assertIsNone(trade_auth.extract_poesessid("not a cookie"))

    def test_dpapi_roundtrip_does_not_store_plaintext(self) -> None:
        path = Path(__file__).parent / "_poesessid_test.dat"
        try:
            trade_auth.save_poesessid(path, self.TOKEN)
            self.assertNotIn(self.TOKEN, path.read_text(encoding="utf-8"))
            self.assertEqual(trade_auth.load_poesessid(path), self.TOKEN)
            path.write_text("broken", encoding="utf-8")
            self.assertIsNone(trade_auth.load_poesessid(path))
        finally:
            trade_auth.clear_poesessid(path)

    def test_request_carries_poesessid_cookie_when_logged_in(self) -> None:
        class HeaderBag:
            def items(self):
                return {"content-type": "application/json"}.items()

        class FakeResponse:
            def __init__(self):
                self.headers = HeaderBag()
                self.body = b'{"total": 0, "id": "", "result": []}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self.body

        captured = {}

        def fake_open(request, timeout):
            captured["request"] = request
            return FakeResponse()

        with mock.patch.object(wa, "_open_url", side_effect=fake_open):
            http = wa.Trade2Http(poesessid=self.TOKEN)
            http.search({})
        headers = {k.lower(): v for k, v in captured["request"].header_items()}
        self.assertEqual(headers.get("cookie"), "POESESSID=" + self.TOKEN)

    def test_too_complex_error_asks_for_login(self) -> None:
        class ErrorHeaders:
            def items(self):
                return {"content-type": "application/json"}.items()

        body = b'{"error":{"code":2,"message":"Query is too complex. Logging in will increase this limit."}}'
        err = urllib.error.HTTPError(
            "https://example.invalid/search", 400, "Bad Request", ErrorHeaders(), io.BytesIO(body))
        with mock.patch.object(wa, "_open_url", side_effect=err):
            with self.assertRaises(wa.TradeQueryTooComplexError) as caught:
                wa.Trade2Http().search({})
        self.assertIn("未登录查询上限较低", str(caught.exception))
        self.assertIn("交易站登录", str(caught.exception))


class WaystoneParserTests(unittest.TestCase):
    def test_english_advanced_copy(self) -> None:
        text = (Path(__file__).parent / "sample_waystone.txt").read_text(encoding="utf-8")
        st = wa.parse_waystone_text(text)
        self.assertEqual(st.tier, 15)
        self.assertEqual(st.mod_count, 8)
        self.assertTrue(st.mod_count_is_exact)
        self.assertEqual(st.pack_size, 9.0)
        self.assertEqual(st.monster_effectiveness, 44.0)
        self.assertEqual(st.item_rarity, 37.0)
        self.assertEqual(st.drop_chance, 125.0)
        self.assertEqual(st.monster_rarity, 23.0)
        self.assertEqual(st.revives, 0.0)
        self.assertEqual(st.name, "Abandoned Bearings")
        self.assertEqual(st.rarity, "rare")
        self.assertTrue(st.corrupted)

    def test_chinese_labels(self) -> None:
        text = """Item Class: 换界石
Rarity: 稀有
测试换界石
换界石（阶级 15）
--------
物品稀有度: +37%
怪物群大小: +9%
怪物稀有度: +23%
怪物效能: +44%
换界石掉落率: +125%
复活次数: 0
--------
物品等级: 80
--------
{ 前缀词缀 "坚韧" (阶级: 1) }
测试词条
{ 后缀词缀 "之焰" (阶级: 1) }
测试词条
--------
Corrupted"""
        st = wa.parse_waystone_text(text)
        self.assertEqual(st.tier, 15)
        self.assertEqual(st.mod_count, 2)
        self.assertTrue(st.mod_count_is_exact)
        self.assertEqual(st.pack_size, 9.0)
        self.assertEqual(st.monster_effectiveness, 44.0)
        self.assertEqual(st.item_rarity, 37.0)
        self.assertEqual(st.drop_chance, 125.0)
        self.assertEqual(st.monster_rarity, 23.0)
        self.assertEqual(st.revives, 0.0)
        self.assertEqual(st.rarity, "rare")
        self.assertTrue(st.corrupted)

    def test_chinese_traditional_full_sample(self) -> None:
        text = (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8")
        st = wa.parse_waystone_text(text)
        self.assertEqual(st.tier, 15)
        self.assertEqual(st.mod_count, 8)
        self.assertTrue(st.mod_count_is_exact)
        self.assertEqual(st.pack_size, 16.0)                 # 怪群大小
        self.assertEqual(st.monster_effectiveness, 31.0)     # 怪物效能
        self.assertEqual(st.item_rarity, 38.0)               # 物品稀有度
        self.assertEqual(st.drop_chance, 130.0)              # 換界石掉落機率
        self.assertEqual(st.monster_rarity, 23.0)            # 怪物稀有度
        self.assertEqual(st.revives, 0.0)                    # 可用的復活數
        self.assertEqual(st.name, "腐朽能量球")
        self.assertEqual(st.rarity, "rare")
        self.assertTrue(st.corrupted)

    def test_plain_copy_fallback_counts_lines(self) -> None:
        text = """Item Class: Waystones
Rarity: Rare
Sample
Waystone (Tier 15)
--------
Monster Level: 79
Item Rarity: +37% (augmented)
Pack Size: +9% (augmented)
Monster Effectiveness: +44% (augmented)
Waystone Drop Chance: +125% (augmented)
--------
Item Level: 80
--------
Monsters have 10% increased Attack Speed
Monsters have 20% increased Life
--------
Can be used in a Map Device, allowing you to enter a Map. Waystones can only be used once."""
        st = wa.parse_waystone_text(text)
        self.assertEqual(st.mod_count, 2)
        self.assertFalse(st.mod_count_is_exact)

    def test_rarity_is_explicit_not_inferred_from_modifier_count(self) -> None:
        rare_zero = (
            "Item Class: Waystones\nRarity: Rare\nTest\nWaystone (Tier 15)\n"
            "--------\nItem Level: 80\n--------\nCorrupted")
        st = wa.parse_waystone_text(rare_zero)
        self.assertEqual(st.rarity, "rare")
        self.assertEqual(st.mod_count, 0)
        self.assertTrue(st.mod_count_is_exact)
        self.assertTrue(st.corrupted)
        normal_zh = ("物品種類: 換界石\n稀有度: 普通\n普通圖\n換界石（階級 1）\n"
                     "物品等級: 80")
        magic_zh = ("物品種類: 換界石\n稀有度: 魔法\n魔法圖\n換界石（階級 1）\n"
                    "物品等級: 80\n----\n{ 前綴 \"測試\" (階層：1) }\n測試\n"
                    "{ 後綴 \"測試\" (階層：1) }\n測試")
        self.assertEqual(wa.parse_waystone_text(normal_zh).rarity, "normal")
        self.assertEqual(wa.parse_waystone_text(magic_zh).rarity, "magic")

    def test_normal_map_with_traditional_zhong_rarity_is_not_skipped(self) -> None:
        # Actual Ctrl+Alt+C text from the Traditional Chinese client: Normal
        # is locally labelled 稀有度: 中, and the description starts with 可用於.
        text = """物品種類: 換界石
稀有度: 中
換界石（階級 15）
--------
怪物等級: 79
可用的復活數: 5
--------
物品等級: 81
--------
可用於地圖裝置以進入地圖。每個換界石只能被使用一次。
"""
        st = wa.parse_waystone_text(text)
        self.assertEqual(st.rarity, "normal")
        self.assertEqual(st.mod_count, 0)
        self.assertTrue(st.mod_count_is_exact)
        self.assertIsNone(st.name)
        self.assertEqual(wc.plan_for(st).steps, ("alchemy", "exalt", "exalt", "vaal"))


def craft_text(rarity: str = "Rare", mod_count: int = 4,
               corrupted: bool = False) -> str:
    """Minimal valid advanced-copy waystone text for craft simulation."""
    lines = ["Item Class: Waystones", f"Rarity: {rarity}", "Test Map",
             "Waystone (Tier 15)", "--------", "Item Level: 80", "--------"]
    for i in range(mod_count):
        lines += [f'{{ Prefix Modifier "M{i}" (Tier: 1) }}', f"+10% test stat {i}"]
    if corrupted:
        lines += ["--------", "Corrupted"]
    return "\n".join(lines)


class AutoCraftRuleTests(unittest.TestCase):
    def test_advanced_copy_chord_is_compact_and_still_holds_c(self) -> None:
        import waystone_input as wi

        calls: list[tuple[int, bool]] = []
        sleeps: list[float] = []

        def fake_send(vk: int, *, up: bool) -> None:
            calls.append((vk, up))

        with mock.patch.object(wi, "_send_key", side_effect=fake_send), \
                mock.patch.object(wi.time, "sleep", side_effect=sleeps.append):
            wi.send_copy_advanced()
        self.assertEqual(calls, [
            (wi.VK_CONTROL, False), (wi.VK_MENU, False), (wi.VK_C, False),
            (wi.VK_C, True), (wi.VK_MENU, True), (wi.VK_CONTROL, True)])
        self.assertEqual(sleeps, [0.005, 0.005, 0.016, 0.004, 0.004, 0.004])
        self.assertGreaterEqual(sleeps[2], 0.016)  # C stays held at least one 60 Hz frame
        self.assertLessEqual(sum(sleeps), 0.04)

    def test_plans_match_the_recipe(self) -> None:
        for rarity in ("normal", "magic"):
            p = wc.plan_for(wa.WaystoneStats(tier=15, mod_count=0, pack_size=None,
                                             monster_effectiveness=None, item_rarity=None,
                                             drop_chance=None, rarity=rarity))
            self.assertEqual(p.steps, ("alchemy", "exalt", "exalt", "vaal"))
        for n in (0, 1, 2, 5, 6):
            p = wc.plan_for(wa.WaystoneStats(
                tier=15, mod_count=n, pack_size=None, monster_effectiveness=None,
                item_rarity=None, drop_chance=None, mod_count_is_exact=True, rarity="rare"))
            self.assertEqual(p.steps.count("exalt"), 6 - n)
            self.assertEqual(p.steps[-1], "vaal")
            self.assertEqual(p.steps.count("alchemy"), 0)
        with self.assertRaises(wc.CraftRuleError):
            wc.plan_for(wa.WaystoneStats(
                tier=15, mod_count=3, pack_size=None, monster_effectiveness=None,
                item_rarity=None, drop_chance=None, mod_count_is_exact=False, rarity="rare"))
        with self.assertRaises(wc.CraftRuleError):
            wc.plan_for(wa.WaystoneStats(
                tier=15, mod_count=1, pack_size=None, monster_effectiveness=None,
                item_rarity=None, drop_chance=None, rarity="rare", corrupted=True))
        with self.assertRaises(wc.CraftRuleError):
            wc.plan_for(wa.WaystoneStats(
                tier=15, mod_count=7, pack_size=None, monster_effectiveness=None,
                item_rarity=None, drop_chance=None, mod_count_is_exact=True, rarity="rare"))
        with self.assertRaises(wc.CraftRuleError):
            wc.plan_for(wa.WaystoneStats(tier=15, mod_count=2, pack_size=None,
                                         monster_effectiveness=None, item_rarity=None,
                                         drop_chance=None))

    def test_transition_validation_rejects_uncertain_or_wrong_rolls(self) -> None:
        def st(rarity, count, *, exact=True, corrupted=False):
            return wa.WaystoneStats(
                tier=15, mod_count=count, pack_size=None, monster_effectiveness=None,
                item_rarity=None, drop_chance=None, mod_count_is_exact=exact,
                rarity=rarity, corrupted=corrupted)

        self.assertIsNone(wc.validate_after_action("alchemy", st("normal", 0), st("rare", 4)))
        self.assertIn("稀有", wc.validate_after_action("alchemy", st("normal", 0), st("magic", 2)))
        self.assertIn("4 词", wc.validate_after_action("alchemy", st("magic", 2), st("rare", 5)))
        self.assertIsNone(wc.validate_after_action("exalt", st("rare", 5), st("rare", 6)))
        self.assertIn("5→6", wc.validate_after_action("exalt", st("rare", 5), st("rare", 5)))
        self.assertIsNone(wc.validate_after_action("vaal", st("rare", 6), st("rare", 6, corrupted=True)))
        self.assertIn("腐化", wc.validate_after_action("vaal", st("rare", 6), st("rare", 6)))
        self.assertEqual(wc.detect_currency("Item Class: Stackable Currency\nOrb of Alchemy\n--------"),
                         "alchemy")
        self.assertEqual(wc.detect_currency("Rarity: Currency\n崇高石\nStack Size: 12"), "exalt")
        self.assertEqual(wc.detect_currency("瓦爾寶珠"), "vaal")
        self.assertIsNone(wc.detect_currency("Perfect Exalted Orb"))

    def test_detect_currency_accepts_actual_tooltip_samples_with_optional_price_tag(self) -> None:
        alchemy = """物品種類: 可堆疊通貨
稀有度: 通貨
點金石[1.13E]
--------
堆疊數量: 829 / 20
--------
將一件普通或魔法物品升級成帶有 4 條隨機詞綴的稀有物品
--------
右鍵點擊此物品，再左鍵點擊一件普通或魔法物品來使用。當前詞綴將不會保留。
按住 Shift 點擊以分開堆疊"""
        exalt = """物品種類: 可堆疊通貨
稀有度: 通貨
崇高石
--------
堆疊數量: 481 / 20
--------
為一件稀有物品新增一項隨機詞綴
--------
右鍵點擊此物品，再左鍵點擊一件稀有物品來使用。稀有物品最多可以擁有六個屬性。
按住 Shift 點擊以分開堆疊"""
        vaal = """物品種類: 可堆疊通貨
稀有度: 通貨
瓦爾寶珠[3.52E]
--------
堆疊數量: 138 / 20
--------
隨機改造一件物品並使其汙染
--------
右鍵點擊此物品，再左鍵點擊一件物品來使其腐化。請注意，已汙染的物品無法再使用通貨改變其屬性。
按住 Shift 點擊以分開堆疊"""
        self.assertEqual(wc.detect_currency(alchemy), "alchemy")
        self.assertEqual(wc.detect_currency(exalt), "exalt")
        self.assertEqual(wc.detect_currency(vaal), "vaal")
        # The suffix is optional: plain extracted tooltip lines also work.
        self.assertEqual(wc.detect_currency("點金石"), "alchemy")
        self.assertEqual(wc.detect_currency("崇高石"), "exalt")
        self.assertEqual(wc.detect_currency("瓦爾寶珠"), "vaal")

    def test_detect_currency_accepts_english_priced_names(self) -> None:
        self.assertEqual(wc.detect_currency("Orb of Alchemy[0.4E]"), "alchemy")
        self.assertEqual(wc.detect_currency("Exalted Orb [12E]"), "exalt")
        self.assertEqual(wc.detect_currency("Vaal Orb[2C]"), "vaal")
        # A variant still must not be mistaken for the base orb.
        self.assertIsNone(wc.detect_currency("Greater Exalted Orb[12E]"))

    def test_runner_crafts_rarities_and_skips_corrupted_or_nonmaps(self) -> None:
        class Clock:
            now = 0.0

            def sleep(self, seconds: float) -> None:
                self.now += seconds

            def time(self) -> float:
                return self.now

        cells = [(100, 100), (100, 200), (100, 300), (100, 400), (100, 500), (100, 600)]
        orb_positions = {"alchemy": (10, 10), "exalt": (20, 20), "vaal": (30, 30)}
        orb_names = {"alchemy": "Orb of Alchemy", "exalt": "Exalted Orb",
                     "vaal": "Vaal Orb"}

        class FakeIO:
            cursor = (5, 5)
            seq = 0
            clipboard = ""
            held = None
            right_clicks = 0
            left_clicks = 0

            def __init__(self) -> None:
                self.maps = {
                    cells[0]: {"rarity": "Normal", "mods": 0, "corrupted": False},
                    cells[1]: {"rarity": "Magic", "mods": 2, "corrupted": False},
                    cells[2]: {"rarity": "Rare", "mods": 1, "corrupted": False},
                    cells[3]: {"rarity": "Rare", "mods": 6, "corrupted": False},
                    cells[4]: {"rarity": "Rare", "mods": 6, "corrupted": True},
                }
                self.applied: list[tuple[tuple[int, int], str]] = []

            def cursor_pos(self):
                return self.cursor

            def move_cursor(self, x, y):
                self.cursor = (int(x), int(y))
                return True

            def game_is_foreground(self):
                return True

            def right_click(self):
                self.right_clicks += 1
                self.held = next((orb for orb, pos in orb_positions.items() if pos == self.cursor), None)

            def left_click(self):
                self.left_clicks += 1
                if self.cursor not in self.maps or self.held is None:
                    return
                orb, item = self.held, self.maps[self.cursor]
                self.applied.append((self.cursor, orb))
                if orb == "alchemy":
                    if item["rarity"] in ("Normal", "Magic"):
                        item.update(rarity="Rare", mods=4)
                elif orb == "exalt":
                    if item["rarity"] == "Rare" and not item["corrupted"]:
                        item["mods"] += 1
                elif orb == "vaal":
                    item["corrupted"] = True
                self.held = None

            def send_copy(self):
                self.seq += 1
                orb = next((name for name, pos in orb_positions.items() if pos == self.cursor), None)
                if orb is not None:
                    self.clipboard = ("Item Class: Stackable Currency\nRarity: Currency\n"
                                      + orb_names[orb] + "\nStack Size: 10")
                elif self.cursor in self.maps:
                    it = self.maps[self.cursor]
                    self.clipboard = craft_text(it["rarity"], it["mods"], it["corrupted"])
                else:
                    self.clipboard = "Item Class: Nothing"

            def clipboard_sequence(self):
                return self.seq

            def read_clipboard_text(self):
                return self.clipboard

        clock = Clock()
        io = FakeIO()
        started_at = clock.now
        runner = wc.CraftRunner(io, cells, orb_positions,
                                sleep_fn=clock.sleep, clock_fn=clock.time)
        runner.start()
        runner.join(3.0)
        self.assertTrue(runner.wait_finished(1.0))
        events = []
        finished = None
        while not runner.events.empty():
            event = runner.events.get_nowait()
            events.append(event)
            if isinstance(event, wc.CraftFinished):
                finished = event
        self.assertIsNotNone(finished)
        self.assertEqual(finished.outcome, "finished", finished.message)
        self.assertEqual((runner.identified, runner.crafted), (5, 4))
        self.assertEqual(runner.action_counts, {"alchemy": 2, "exalt": 9, "vaal": 4})
        self.assertEqual(finished.skipped, 2)
        self.assertEqual(len(io.applied), 15)
        self.assertEqual(sum(1 for e in events
                             if isinstance(e, wc.CraftEvent) and e.kind == "skip"), 2)
        price_events = [e for e in events
                        if isinstance(e, wc.CraftEvent) and e.kind == "price"]
        self.assertEqual([e.index for e in price_events], [0, 1, 2, 3, 4])
        self.assertTrue(all(e.stats is not None and e.stats.corrupted
                            and e.stats.mod_count == 6 for e in price_events))
        self.assertEqual([e.cell for e in price_events], cells[:5])
        # The first finished map is offered to the price pipeline before the
        # runner begins/finishes the second map.
        crafted_at = [i for i, e in enumerate(events)
                      if isinstance(e, wc.CraftEvent) and e.kind == "crafted"]
        price_at = [i for i, e in enumerate(events)
                    if isinstance(e, wc.CraftEvent) and e.kind == "price"]
        self.assertLess(crafted_at[0], price_at[0])
        self.assertLess(price_at[0], crafted_at[1])
        # Rare with one affix takes five Exalteds, not Alchemy; a Rare six-mod
        # goes straight to Vaal; pre-corrupted and non-waystone cells are skipped.
        self.assertEqual(io.maps[cells[2]], {"rarity": "Rare", "mods": 6, "corrupted": True})
        self.assertEqual(io.maps[cells[0]], {"rarity": "Rare", "mods": 6, "corrupted": True})
        self.assertEqual(io.maps[cells[1]], {"rarity": "Rare", "mods": 6, "corrupted": True})
        self.assertEqual(io.maps[cells[3]], {"rarity": "Rare", "mods": 6, "corrupted": True})
        self.assertEqual(io.maps[cells[4]], {"rarity": "Rare", "mods": 6, "corrupted": True})
        self.assertEqual(io.cursor, (5, 5))
        # Fast path: 15 currency uses on 6 cells previously spent ~21 seconds
        # in fixed waits; the second acceleration pass brings the fake-clock
        # total to ~3.2s (kept below 4s as a regression guard).
        self.assertLess(clock.now - started_at, 4.0)

    def test_runner_aborts_after_exalt_does_not_increase_count(self) -> None:
        class Clock:
            now = 0.0

            def sleep(self, seconds: float) -> None:
                self.now += seconds

            def time(self) -> float:
                return self.now

        cell = (100, 100)
        orb_positions = {"alchemy": (10, 10), "exalt": (20, 20), "vaal": (30, 30)}

        class StuckExaltIO:
            cursor = (5, 5)
            seq = 0
            clipboard = ""
            held = None
            applied: list[str] = []

            def cursor_pos(self): return self.cursor

            def move_cursor(self, x, y):
                self.cursor = (int(x), int(y))
                return True

            def game_is_foreground(self): return True

            def right_click(self):
                self.held = next((orb for orb, pos in orb_positions.items() if pos == self.cursor), None)

            def left_click(self):
                if self.cursor == cell and self.held == "exalt":
                    self.applied.append("exalt")
                self.held = None

            def send_copy(self):
                self.seq += 1
                orb = next((name for name, pos in orb_positions.items() if pos == self.cursor), None)
                if orb == "alchemy":
                    self.clipboard = "Rarity: Currency\nOrb of Alchemy\n"
                elif orb == "exalt":
                    self.clipboard = "Rarity: Currency\nExalted Orb\n"
                elif orb == "vaal":
                    self.clipboard = "Rarity: Currency\nVaal Orb\n"
                else:
                    # The first Exalt click is simulated as not changing the count.
                    self.clipboard = craft_text("Rare", 5, False)

            def clipboard_sequence(self): return self.seq

            def read_clipboard_text(self): return self.clipboard

        clock = Clock()
        io = StuckExaltIO()
        runner = wc.CraftRunner(io, [cell], orb_positions,
                                sleep_fn=clock.sleep, clock_fn=clock.time)
        runner.start()
        runner.join(3.0)
        finished = None
        while not runner.events.empty():
            event = runner.events.get_nowait()
            if isinstance(event, wc.CraftFinished):
                finished = event
        self.assertIsNotNone(finished)
        self.assertEqual(finished.outcome, "error")
        self.assertIn("5→6", finished.message)
        self.assertEqual(io.applied, ["exalt"])
        self.assertEqual(runner.action_counts, {"alchemy": 0, "exalt": 1, "vaal": 0})
        self.assertEqual(finished.crafted, 0)

    def test_runner_polls_copy_until_delayed_state_update_without_second_click(self) -> None:
        class Clock:
            now = 0.0

            def sleep(self, seconds: float) -> None:
                self.now += seconds

            def time(self) -> float:
                return self.now

        cell = (100, 100)
        orb_positions = {"alchemy": (10, 10), "exalt": (20, 20), "vaal": (30, 30)}
        orb_clipboard = {"alchemy": "Orb of Alchemy", "exalt": "Exalted Orb",
                         "vaal": "Vaal Orb"}

        class DelayedIO:
            cursor = (5, 5)
            seq = 0
            clipboard = ""
            held = None

            def __init__(self) -> None:
                self.mods = 5
                self.corrupted = False
                self.exalt_reads = 0
                self.delay_reads: int | None = None
                self.applied: list[str] = []

            def cursor_pos(self): return self.cursor

            def move_cursor(self, x, y):
                self.cursor = (int(x), int(y))
                return True

            def game_is_foreground(self): return True

            def right_click(self):
                self.held = next((orb for orb, pos in orb_positions.items() if pos == self.cursor), None)

            def left_click(self):
                orb, self.held = self.held, None
                if self.cursor != cell or orb is None:
                    return
                self.applied.append(orb)
                if orb == "exalt":
                    self.delay_reads = 2  # two stale reads before game shows the new mod
                elif orb == "vaal":
                    self.corrupted = True

            def send_copy(self):
                self.seq += 1
                orb = next((name for name, pos in orb_positions.items() if pos == self.cursor), None)
                if orb is not None:
                    self.clipboard = "Rarity: Currency\n" + orb_clipboard[orb] + "\n"
                else:
                    if self.delay_reads is not None:
                        if self.delay_reads > 0:
                            self.delay_reads -= 1
                        else:
                            self.mods = 6
                            self.delay_reads = None
                        self.exalt_reads += 1
                    self.clipboard = craft_text("Rare", self.mods, self.corrupted)

            def clipboard_sequence(self): return self.seq

            def read_clipboard_text(self): return self.clipboard

        clock = Clock()
        io = DelayedIO()
        runner = wc.CraftRunner(io, [cell], orb_positions,
                                sleep_fn=clock.sleep, clock_fn=clock.time)
        runner.start()
        runner.join(3.0)
        finished = None
        while not runner.events.empty():
            event = runner.events.get_nowait()
            if isinstance(event, wc.CraftFinished):
                finished = event
        self.assertIsNotNone(finished)
        self.assertEqual(finished.outcome, "finished", finished.message)
        self.assertEqual(runner.crafted, 1)
        self.assertEqual(runner.action_counts, {"alchemy": 0, "exalt": 1, "vaal": 1})
        # One Exalt click, then at least three read-only copies (two stale reads).
        self.assertEqual(io.applied, ["exalt", "vaal"])
        self.assertGreaterEqual(io.exalt_reads, 3)
        self.assertEqual((io.mods, io.corrupted), (6, True))

    def test_runner_resends_ignored_copy_quickly_when_six_mod_map_awaits_vaal_result(self) -> None:
        class Clock:
            now = 0.0

            def sleep(self, seconds: float) -> None:
                self.now += seconds

            def time(self) -> float:
                return self.now

        cell = (100, 100)
        orb_positions = {"alchemy": (10, 10), "exalt": (20, 20), "vaal": (30, 30)}
        orb_clipboard = {"alchemy": "Orb of Alchemy", "exalt": "Exalted Orb",
                         "vaal": "Vaal Orb"}
        clock = Clock()

        class IgnoredCopyIO:
            cursor = (5, 5)
            seq = 0
            clipboard = ""
            held = None

            def __init__(self) -> None:
                self.mods = 6
                self.corrupted = False
                self.ignore_next_item_copy = False
                self.copy_calls = 0
                self.applied: list[str] = []

            def cursor_pos(self): return self.cursor

            def move_cursor(self, x, y):
                self.cursor = (int(x), int(y))
                return True

            def game_is_foreground(self): return True

            def right_click(self):
                self.held = next((orb for orb, pos in orb_positions.items()
                                  if pos == self.cursor), None)

            def left_click(self):
                orb, self.held = self.held, None
                if self.cursor != cell or orb is None:
                    return
                self.applied.append(orb)
                if orb == "vaal":
                    self.corrupted = True
                    # The map is now corrupted, but simulate the game ignoring
                    # the immediate Ctrl+Alt+C chord.  Clipboard still shows
                    # the old "6 mods, not corrupted" text until the read-only
                    # retry gets through.
                    self.ignore_next_item_copy = True

            def send_copy(self):
                self.copy_calls += 1
                orb = next((name for name, pos in orb_positions.items() if pos == self.cursor), None)
                if orb is not None:
                    self.seq += 1
                    self.clipboard = "Rarity: Currency\n" + orb_clipboard[orb] + "\n"
                elif self.ignore_next_item_copy:
                    self.ignore_next_item_copy = False  # sequence/clipboard stay unchanged
                else:
                    self.seq += 1
                    self.clipboard = craft_text("Rare", self.mods, self.corrupted)

            def clipboard_sequence(self): return self.seq

            def read_clipboard_text(self): return self.clipboard

        io = IgnoredCopyIO()
        runner = wc.CraftRunner(io, [cell], orb_positions,
                                sleep_fn=clock.sleep, clock_fn=clock.time)
        runner.start()
        runner.join(3.0)
        finished = None
        while not runner.events.empty():
            event = runner.events.get_nowait()
            if isinstance(event, wc.CraftFinished):
                finished = event
        self.assertIsNotNone(finished)
        self.assertEqual(finished.outcome, "finished", finished.message)
        # Only one Vaal click: the ignored confirmation triggers a read-only
        # copy retry, never a second orb use.
        self.assertEqual(io.applied, ["vaal"])
        self.assertEqual(runner.action_counts, {"alchemy": 0, "exalt": 0, "vaal": 1})
        self.assertGreaterEqual(runner.copy_resends, 1)
        self.assertEqual(finished.copy_resends, runner.copy_resends)
        # Old behavior waited the full 1.30 s before resending the copy.
        # A read-only resend at 0.16 s keeps this whole craft well below 1 s.
        self.assertLess(clock.now, 0.9)
        self.assertEqual((io.mods, io.corrupted), (6, True))

    def test_runner_preflight_rejects_wrong_orb_slot_before_any_click(self) -> None:
        class Clock:
            now = 0.0

            def sleep(self, seconds: float) -> None:
                self.now += seconds

            def time(self) -> float:
                return self.now

        orb_positions = {"alchemy": (10, 10), "exalt": (20, 20), "vaal": (30, 30)}
        contents = {(10, 10): "Exalted Orb", (20, 20): "Exalted Orb", (30, 30): "Vaal Orb"}

        class WrongOrbIO:
            cursor = (5, 5)
            seq = 0
            clipboard = ""
            clicks = 0

            def cursor_pos(self): return self.cursor

            def move_cursor(self, x, y):
                self.cursor = (int(x), int(y))
                return True

            def game_is_foreground(self): return True

            def right_click(self): self.clicks += 1

            def left_click(self): self.clicks += 1

            def send_copy(self):
                self.seq += 1
                self.clipboard = "Rarity: Currency\n" + contents.get(self.cursor, "Nothing") + "\n"

            def clipboard_sequence(self): return self.seq

            def read_clipboard_text(self): return self.clipboard

        clock = Clock()
        io = WrongOrbIO()
        runner = wc.CraftRunner(io, [(100, 100)], orb_positions,
                                sleep_fn=clock.sleep, clock_fn=clock.time)
        runner.start()
        runner.join(3.0)
        finished = None
        while not runner.events.empty():
            event = runner.events.get_nowait()
            if isinstance(event, wc.CraftFinished):
                finished = event
        self.assertIsNotNone(finished)
        self.assertEqual(finished.outcome, "error")
        self.assertIn("槽位校验失败", finished.message)
        self.assertEqual(io.clicks, 0)
        self.assertEqual(runner.action_counts, {"alchemy": 0, "exalt": 0, "vaal": 0})

    def test_runner_honours_stop_before_any_currency_use(self) -> None:
        cells = [(100, 100)]
        orbs = {"alchemy": (10, 10), "exalt": (20, 20), "vaal": (30, 30)}
        io = mock.Mock()
        io.cursor_pos.return_value = (5, 5)
        io.clipboard_sequence.return_value = 0
        runner = wc.CraftRunner(io, cells, orbs, sleep_fn=lambda _s: None,
                                clock_fn=lambda: 0.0)
        runner.stop()
        runner.start()
        runner.join(2.0)
        finished = None
        while not runner.events.empty():
            event = runner.events.get_nowait()
            if isinstance(event, wc.CraftFinished):
                finished = event
        self.assertIsNotNone(finished)
        self.assertEqual(finished.outcome, "stopped")
        io.right_click.assert_not_called()
        io.left_click.assert_not_called()

    def test_missing_properties_are_none_and_omitted_from_query(self) -> None:
        text = "Item Class: Waystones\nRarity: Rare\nX\nWaystone (Tier 15)\nItem Level: 80\n"
        st = wa.parse_waystone_text(text)
        self.assertIsNone(st.pack_size)
        self.assertIsNone(st.monster_effectiveness)
        self.assertIsNone(st.item_rarity)
        self.assertIsNone(st.drop_chance)
        self.assertIsNone(st.monster_rarity)
        mf = wa.build_search_payload(st)["query"]["filters"]["map_filters"]["filters"]
        self.assertEqual(set(mf), {"map_tier"})
        self.assertNotIn("map_revives", mf)

    def test_non_waystone_rejected(self) -> None:
        with self.assertRaises(wa.WaystoneParseError):
            wa.parse_waystone_text("Item Class: Body Armours\nRarity: Rare\nfoo\n")

    def test_payload_uses_exact_tier_and_min_only_other_numbers(self) -> None:
        st = wa.WaystoneStats(tier=15, mod_count=8, pack_size=9,
                              monster_effectiveness=44, item_rarity=37,
                              drop_chance=125, monster_rarity=23, revives=0,
                              mod_count_is_exact=True)
        q = wa.build_search_payload(st)["query"]
        mf = q["filters"]["map_filters"]["filters"]
        self.assertEqual(mf["map_tier"], {"min": 15, "max": 15})
        self.assertEqual(mf["map_packsize"], {"min": 9})
        self.assertEqual(mf["map_magic_monsters"], {"min": 44})
        self.assertEqual(mf["map_iir"], {"min": 37})
        self.assertEqual(mf["map_bonus"], {"min": 125})
        self.assertEqual(mf["map_rare_monsters"], {"min": 23})
        # Revives is no longer a Trade2 query field (even though the sample has 0).
        self.assertNotIn("map_revives", mf)
        for field_id, field in mf.items():
            if field_id != "map_tier":
                self.assertNotIn("max", field)
        self.assertEqual(q["filters"]["type_filters"]["filters"]["category"], {"option": "map.waystone"})
        self.assertEqual(q["stats"][0]["filters"][0]["id"], "pseudo.pseudo_number_of_affix_mods")
        self.assertEqual(q["stats"][0]["filters"][0]["value"], {"min": 8})
        # Only price-bearing category/waystone fields; no affix text stat filters.
        self.assertEqual(len(q["stats"][0]["filters"]), 1)

    def test_batch_cell_order_is_top_to_bottom_then_left_to_right(self) -> None:
        from waystone_input import enumerate_cells
        # start = top-left corner, first end = bottom-left corner of the
        # first column, last end = bottom-right corner of the last cell.
        cells, cols, rows = enumerate_cells((100, 100), (100, 300), (400, 300), 100)
        self.assertEqual((cols, rows), (3, 2))
        self.assertEqual(cells, [
            (150, 150), (150, 250),
            (250, 150), (250, 250),
            (350, 150), (350, 250),
        ])

    def test_three_point_same_row_is_one_row_across_all_columns(self) -> None:
        from waystone_input import enumerate_cells
        cells, cols, rows = enumerate_cells((100, 100), (100, 200), (400, 200), 100)
        self.assertEqual((cols, rows), (3, 1))
        self.assertEqual(cells, [(150, 150), (250, 150), (350, 150)])

    def test_last_column_stops_at_its_endpoint_not_first_column_height(self) -> None:
        from waystone_input import enumerate_cells
        # First column is 3 rows tall; last-column bottom is the TOP row.
        cells, cols, rows = enumerate_cells((100, 100), (100, 400), (400, 200), 100)
        self.assertEqual((cols, rows), (3, 3))
        self.assertEqual(cells, [
            (150, 150), (150, 250), (150, 350),
            (250, 150), (250, 250), (250, 350),
            (350, 150),
        ])

    def test_last_column_may_stop_on_a_middle_row(self) -> None:
        from waystone_input import enumerate_cells
        cells, cols, rows = enumerate_cells((100, 100), (100, 400), (400, 300), 100)
        self.assertEqual((cols, rows), (3, 3))
        self.assertEqual(cells, [
            (150, 150), (150, 250), (150, 350),
            (250, 150), (250, 250), (250, 350),
            (350, 150), (350, 250),
        ])

    def test_single_column_height_uses_its_last_endpoint(self) -> None:
        from waystone_input import enumerate_cells
        cells, cols, rows = enumerate_cells((100, 100), (100, 300), (200, 300), 100)
        self.assertEqual((cols, rows), (1, 2))
        self.assertEqual(cells, [(150, 150), (150, 250)])

    def test_corner_anchors_snap_to_pitch_and_ignore_small_missanchor(self) -> None:
        from waystone_input import enumerate_cells
        # Ideal borders: start (100,100), first bottom y=400, last right x=400,
        # last bottom y=300.  Rough captures are off by a few pixels.
        cells, cols, rows = enumerate_cells((100, 100), (94, 394), (408, 306), 100)
        self.assertEqual((cols, rows), (3, 3))
        self.assertEqual(cells, [
            (150, 150), (150, 250), (150, 350),
            (250, 150), (250, 250), (250, 350),
            (350, 150), (350, 250),
        ])
        self.assertEqual(cells[1][1] - cells[0][1], 100)
        self.assertEqual(cells[3][0] - cells[0][0], 100)


class WholeBackpackCalibrationPersistenceTests(unittest.TestCase):
    def test_roundtrip_full_5_by_12_backpack_and_three_orb_positions(self) -> None:
        path = Path(__file__).parent / "_calibration_roundtrip_test.json"
        points = {"start": (100, 100), "first_end": (100, 600), "last_end": (1300, 600)}
        orbs = {"alchemy": (1400, 100), "exalt": (1450, 100), "vaal": (1500, 100)}
        try:
            path.unlink(missing_ok=True)
            self.assertTrue(wcal.save_calibration(
                path, pitch="100", scan_points=points, orb_positions=orbs,
                display=(0, 0, 1920, 1080), ui_scale=1.0,
                full_backpack={"pitch": "100", "scan_points": points}))
            loaded = wcal.load_calibration(path)
            self.assertEqual(loaded["pitch"], "100")
            self.assertEqual(loaded["scan_points"], {
                "start": [100, 100], "first_end": [100, 600], "last_end": [1300, 600]})
            self.assertEqual(loaded["orb_positions"], {
                "alchemy": [1400, 100], "exalt": [1450, 100], "vaal": [1500, 100]})
            self.assertEqual(loaded["display"], [0, 0, 1920, 1080])
            self.assertEqual(loaded["ui_scale"], 1.0)
            self.assertEqual(loaded["full_backpack"], {
                "pitch": "100", "scan_points": {
                    "start": [100, 100], "first_end": [100, 600], "last_end": [1300, 600]}})
            # A 5x12 rectangle is exactly 60 snapped cells.
            from waystone_input import enumerate_cells
            cells, cols, rows = enumerate_cells(
                points["start"], points["first_end"], points["last_end"], 100)
            self.assertEqual((cols, rows, len(cells)), (12, 5, 60))
        finally:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)

    def test_invalid_snapshot_is_rejected_without_overwriting_good_file(self) -> None:
        path = Path(__file__).parent / "_calibration_invalid_test.json"
        try:
            path.unlink(missing_ok=True)
            # Duplicate orb positions and non-positive pitch must be refused.
            self.assertFalse(wcal.save_calibration(
                path, pitch="100",
                scan_points={"start": (1, 1), "first_end": (1, 2), "last_end": (2, 2)},
                orb_positions={"alchemy": (5, 5), "exalt": (5, 5), "vaal": (7, 7)},
                display=(0, 0, 1920, 1080), ui_scale=1.0))
            self.assertFalse(path.exists())
            self.assertFalse(wcal.save_calibration(
                path, pitch="bad",
                scan_points={"start": (1, 1), "first_end": (1, 2), "last_end": (2, 2)},
                orb_positions=None, display=(0, 0, 1920, 1080), ui_scale=1.0))
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(wcal.load_calibration(path), {})
            path.write_text(json.dumps({"schema": 1, "pitch": "100",
                                        "scan_points": {"start": [1, 1]}}),
                            encoding="utf-8")
            loaded = wcal.load_calibration(path)
            self.assertNotIn("scan_points", loaded)
            self.assertNotIn("orb_positions", loaded)
        finally:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
