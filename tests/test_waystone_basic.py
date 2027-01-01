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

    def test_long_429_sets_queue_cooldown_and_raises_typed_error(self) -> None:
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
        with mock.patch.object(wa, "_open_url", side_effect=err):
            with self.assertRaises(wa.TradeRateLimitError) as caught:
                http.search({}, progress=seen.append)
        self.assertGreaterEqual(caught.exception.wait_seconds, 599)
        self.assertGreaterEqual(http.cooldown_until - before, 599)
        self.assertIn("搜索限流", str(caught.exception))
        self.assertIn("自动重试", str(caught.exception))
        self.assertIn("正在发送搜索请求…", seen)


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
        self.assertEqual(rates.format_chaos_price(0.4), ("0.8", "E"))
        self.assertEqual(rates.format_chaos_price(0.999999), ("2", "E"))

    def test_1c_through_under_5d_stays_chaos(self) -> None:
        rates = self._rates()
        self.assertEqual(rates.format_chaos_price(1.0), ("1", "C"))
        self.assertEqual(rates.format_chaos_price(49.0), ("49", "C"))
        self.assertEqual(rates.format_chaos_price(49.9), ("49.9", "C"))

    def test_5d_and_above_uses_divine(self) -> None:
        rates = self._rates()
        self.assertEqual(rates.format_chaos_price(50.0), ("5", "D"))
        self.assertEqual(rates.format_chaos_price(60.0), ("6", "D"))
        self.assertEqual(rates.format_chaos_price(78.84), ("7.88", "D"))

    def test_price_text_uses_uppercase_e(self) -> None:
        self.assertEqual(wa.price_text(20, "exalted"), "20 E")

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
        self.assertEqual(res.median_display, "0.8 E")
        self.assertEqual(res.min_display, "0.8 E")
        self.assertEqual(res.suggested_display, "0.8 E")
        self.assertEqual(res.suggested_chaos, 0.4)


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
        self.assertTrue(wp.classify(six).candidate)  # T16 + secondary qualifier
        self.assertFalse(wp.classify(six, allowed_counts=(7, 8)).candidate)
        plain_t16 = wa.WaystoneStats(
            tier=16, mod_count=6, pack_size=10, monster_effectiveness=13,
            item_rarity=25, drop_chance=90, monster_rarity=23,
            mod_count_is_exact=True)
        self.assertFalse(wp.classify(plain_t16).candidate)
        self.assertEqual(wp.rule_reasons(plain_t16), ())
        # A T16 high-value case that no other rule catches still qualifies via
        # its secondary monster-rarity roll (48).
        t16_rarity = wa.WaystoneStats(
            tier=16, mod_count=6, pack_size=7, monster_effectiveness=15,
            item_rarity=26, drop_chance=95, monster_rarity=48,
            mod_count_is_exact=True)
        self.assertTrue(wp.classify(t16_rarity).candidate)
        self.assertIn("T16+且命中次要门槛", wp.rule_reasons(t16_rarity))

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
            base = dict(tier=15, mod_count=8, pack_size=10, monster_effectiveness=13,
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
                tier=values["tier"], mod_count=8, pack_size=values["pack"],
                monster_effectiveness=values["eff"], item_rarity=values["iir"],
                drop_chance=values["drop"], monster_rarity=values["mr"],
                mod_count_is_exact=True, raw_text=text(**values))

        pattern = wp.builtin_regex()
        self.assertGreater(len(pattern), 1000)  # full v2.1, not the short stash v1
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
        self.assertFalse(wp.rule_reasons(t16_low))
        self.assertIsNone(re.search(pattern, t16_low.raw_text))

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
            # Existing pre-v0.4.8 configs have no pitch binding: fill F9.
            old = {"version": 1, "hotkeys": {
                k: v for k, v in hotkeys.DEFAULT_BINDINGS.items() if k != "pitch"}}
            path.write_text(json.dumps(old), encoding="utf-8")
            migrated = hotkeys.load_bindings(path)
            self.assertEqual(migrated["pitch"], "F9")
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


if __name__ == "__main__":
    unittest.main()
