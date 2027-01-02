"""Offline checks for the v0.4 Fluent-inspired Tk interface.

These tests run without a game or network: they instantiate the real window,
exercise the drawn controls with Tk events and verify layout/state feedback.
"""
from __future__ import annotations

import os
import json
import queue
import shutil
import sys
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hotkeys  # noqa: E402
import trade_auth  # noqa: E402
import waystone_api as wa  # noqa: E402
import waystone_calibration as wcal  # noqa: E402
import waystone_craft as wc  # noqa: E402
import waystone_history as wh  # noqa: E402
import waystone_overlay as wo  # noqa: E402
import waystone_prefilter as wp  # noqa: E402
import waystone_profit as wprofit  # noqa: E402
import waystone_ui as wui  # noqa: E402


def _contrast(a: str, b: str) -> float:
    def lum(color: str) -> float:
        h = color.lstrip("#")
        rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        vals = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
        return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]
    lo, hi = sorted((lum(a), lum(b)))
    return (hi + 0.05) / (lo + 0.05)


class PaletteContrastTests(unittest.TestCase):
    def test_text_and_control_contrast_tokens(self) -> None:
        pairs = [
            (wui.TEXT, wui.BG), (wui.TEXT, wui.SURFACE), (wui.TEXT_SOFT, wui.HERO),
            (wui.TEXT_SOFT, wui.LOGIN_BG),
            (wui.MUTED, wui.BG), (wui.MUTED, wui.SURFACE), (wui.MUTED, wui.HERO),
            (wui.FAINT, wui.SURFACE), (wui.FAINT, wui.SURFACE_ALT),
            (wui.GOLD, wui.HERO), (wui.BLUE, wui.HERO), (wui.RED, wui.HERO),
            (wui.WARNING_TEXT, wui.WARNING_BG),
            ("#FFFFFF", wui.PRIMARY), ("#FFFFFF", wui.PRIMARY_HOVER), ("#FFFFFF", wui.PRIMARY_PRESSED),
        ]
        for foreground, background in pairs:
            with self.subTest(fg=foreground, bg=background):
                self.assertGreaterEqual(_contrast(foreground, background), 4.5)
        # The focus ring and large functional colors are non-text UI cues (>=3:1).
        self.assertGreaterEqual(_contrast(wui.FOCUS, wui.BG), 3.0)
        self.assertGreaterEqual(_contrast(wui.FOCUS, wui.SURFACE), 3.0)
        self.assertGreaterEqual(_contrast(wui.GOLD, wui.HERO), 3.0)

    def test_price_unit_colours_are_distinct_and_ordered_d_c_e(self) -> None:
        self.assertEqual(len({wui.PRICE_D, wui.PRICE_C, wui.PRICE_E}), 3)
        self.assertEqual(wui.price_color("D"), wui.PRICE_D)
        self.assertEqual(wui.price_color("c"), wui.PRICE_C)
        self.assertEqual(wui.price_color("E"), wui.PRICE_E)
        for colour in (wui.PRICE_D, wui.PRICE_C, wui.PRICE_E):
            self.assertGreaterEqual(_contrast(colour, wui.HERO), 4.5)
        # Requested semantic mapping: D red, C gold, E green (unchanged).
        self.assertEqual(wui.PRICE_D, "#FF8585")
        self.assertEqual(wui.PRICE_C, "#FFE08A")
        self.assertEqual(wui.PRICE_E, "#79C7A4")


class RedesignedUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.hotkey_config_file = Path(__file__).parent / f"_hotkeys_test_ui_{os.getpid()}.json"
        cls.session_file = Path(__file__).parent / f"_poesessid_test_ui_{os.getpid()}.dat"
        cls.history_file = Path(__file__).parent / f"_history_test_ui_{os.getpid()}.jsonl"
        cls.prefilter_regex_file = Path(__file__).parent / f"_prefilter_regex_test_ui_{os.getpid()}.json"
        cls.calibration_file = Path(__file__).parent / f"_calibration_test_ui_{os.getpid()}.json"
        cls.profit_file = Path(__file__).parent / f"_profit_test_ui_{os.getpid()}.json"
        cls.log_dir = Path(__file__).parent / f"_logs_test_ui_{os.getpid()}"
        cls.login_profile_dir = Path(__file__).parent / f"_login_profile_test_ui_{os.getpid()}"
        shutil.rmtree(cls.login_profile_dir, ignore_errors=True)
        cls.history_file.unlink(missing_ok=True)
        cls.prefilter_regex_file.unlink(missing_ok=True)
        cls.calibration_file.unlink(missing_ok=True)
        cls.profit_file.unlink(missing_ok=True)
        shutil.rmtree(cls.log_dir, ignore_errors=True)
        for leftover in (cls.hotkey_config_file,
                         cls.hotkey_config_file.with_name(cls.hotkey_config_file.name + ".tmp"),
                         cls.session_file, cls.session_file.with_name(cls.session_file.name + ".tmp")):
            leftover.unlink(missing_ok=True)
        cls.hotkey_env = mock.patch.dict(
            os.environ, {"WAYSTONE_OVERLAY_HOTKEYS": str(cls.hotkey_config_file),
                         "WAYSTONE_OVERLAY_SESSION": str(cls.session_file),
                         "WAYSTONE_OVERLAY_HISTORY": str(cls.history_file),
                         "WAYSTONE_OVERLAY_CALIBRATION": str(cls.calibration_file),
                         "WAYSTONE_OVERLAY_PROFIT": str(cls.profit_file),
                         "WAYSTONE_OVERLAY_LOG_DIR": str(cls.log_dir),
                         "WAYSTONE_OVERLAY_PREFILTER_REGEX": str(cls.prefilter_regex_file),
                         "WAYSTONE_OVERLAY_LOGIN_PROFILE": str(cls.login_profile_dir)})
        cls.hotkey_env.start()
        cls.patch = mock.patch.object(hotkeys.GlobalHotkey, "start", autospec=True,
                                      return_value=True)
        cls.patch.start()
        # Never play real audio while the test suite records point captures.
        cls.sound_patch = mock.patch.object(wo, "play_soft_chime", return_value=True)
        cls.sound_patch.start()
        wo.enable_dpi_awareness()
        cls.root = tk.Tk()
        # Exercise the 100% DPI layout (logical == pixel) independent of host DPI.
        cls.root.tk.call("tk", "scaling", 96 / 72)
        cls.app = wo.WaystoneOverlayApp(cls.root)
        cls.root.update()

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.app.close()
        finally:
            cls.patch.stop()
            cls.sound_patch.stop()
            cls.hotkey_env.stop()
            for leftover in (cls.hotkey_config_file,
                             cls.hotkey_config_file.with_name(cls.hotkey_config_file.name + ".tmp"),
                             cls.session_file,
                             cls.session_file.with_name(cls.session_file.name + ".tmp"),
                             cls.history_file,
                             cls.prefilter_regex_file,
                             cls.calibration_file,
                             cls.calibration_file.with_name(cls.calibration_file.name + ".tmp"),
                             cls.profit_file,
                             cls.profit_file.with_name(cls.profit_file.name + ".tmp"),
                             cls.session_file.with_name("login_result.txt")):
                leftover.unlink(missing_ok=True)
            shutil.rmtree(cls.login_profile_dir, ignore_errors=True)
            shutil.rmtree(cls.log_dir, ignore_errors=True)

    @staticmethod
    def click(widget: tk.Canvas) -> None:
        widget.event_generate("<ButtonPress-1>", x=5, y=5)
        widget.event_generate("<ButtonRelease-1>", x=5, y=5)
        # process the queued Tk events without relying on a private method
        tk._default_root.update()

    def test_waystone_art_is_app_icon_and_main_header_mark(self) -> None:
        root, app = self.root, self.app
        # Tier 16 is the primary brand: native exe/window ICO and 34px header.
        self.assertEqual(app._window_icon_path, str(wo.app_icon_ico_path()))
        self.assertNotEqual(wo.app_icon_ico_path(), wo.app_icon_15_ico_path())
        self.assertIsNone(app._window_icon_photo)
        self.assertIsInstance(app.header_icon, wui.AppIcon)
        self.assertEqual((app.header_icon._photo.width(),
                          app.header_icon._photo.height()), (34, 34))
        self.assertEqual(app.header_icon.cget("bg"), wui.BG)
        self.assertEqual(app.header_icon.winfo_reqwidth(), 34)
        self.assertEqual(app.header_icon.winfo_reqheight(), 34)
        self.assertEqual(app.header_icon.winfo_manager(), "pack")
        self.assertFalse(any(isinstance(child, wui.WaystoneMark)
                             for child in app.header_icon.master.winfo_children()))
        # Tier 15 is the lower-hierarchy mark inside the secondary settings dialog.
        app._open_hotkey_settings()
        root.update()
        try:
            settings = app._hotkey_window
            self.assertIsNotNone(settings)
            self.assertEqual(getattr(settings, "_waystone_icon_path", None),
                             str(wo.app_icon_15_ico_path()))
            self.assertIsInstance(app.settings_icon, wui.AppIcon)
            self.assertEqual((app.settings_icon._photo.width(),
                              app.settings_icon._photo.height()), (24, 24))
            self.assertEqual(app.settings_icon._source.width(), 408)
        finally:
            try:
                settings.destroy()
            except (tk.TclError, UnboundLocalError):
                pass
            app._hotkey_window = None
            root.update()

    def test_auto_craft_dialog_capture_and_guardrails(self) -> None:
        root, app = self.root, self.app
        saved_orbs = dict(app.craft_orbs)
        saved_vars = {orb: var.get() for orb, var in app.craft_position_vars.items()}
        saved_confirm = bool(app.craft_confirm_var.get())
        saved_expanded = app._expanded_section
        original_pitch = app.scan_pitch_var.get()

        class DummyRunner:
            instances: list["DummyRunner"] = []

            def __init__(self, io, cells, orb_positions) -> None:
                self.events = queue.Queue()
                self.cells = list(cells)
                self.orb_positions = dict(orb_positions)
                self.started = False
                self.stop_requested = False
                DummyRunner.instances.append(self)

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stop_requested = True

        try:
            self.assertFalse(hasattr(app, "_craft_window"))
            self.assertEqual(app.craft_btn._text, "自动制图并标价")
            self.assertEqual(app.craft_btn._size, "default")
            self.assertEqual(app.craft_btn._hint, "F4")
            # The high-frequency workflow is promoted into the hero row,
            # separate from settings and the utility command row.
            self.assertIs(app.craft_btn.master, app.result_state_lbl.master)
            self.assertIsNot(app.craft_btn.master, app.trade_btn.master)
            # On launch the auto-craft section is the one open accordion panel;
            # the detailed attributes and batch scan start collapsed.
            self.assertEqual(app._expanded_section, "craft")
            self.assertEqual(app.scan_toggle_btn._text, "展开")
            self.assertEqual(app.stats_toggle_btn._text, "展开")
            self.assertEqual(app.craft_toggle_btn._text, "收起")
            self.assertTrue(app.craft_content.winfo_ismapped())
            self.assertFalse(app.scan_content.winfo_ismapped())
            self.assertEqual([w for w in root.winfo_children() if isinstance(w, tk.Toplevel)], [])

            for orb in wc.ORB_KEYS:
                app.craft_orbs[orb] = None
                app.craft_position_vars[orb].set("未记录")
            app.craft_confirm_var.set(False)
            # Clicking the hero CTA reveals controls inline and collapses the
            # other section; it must not create a separate window.
            self.click(app.craft_btn)
            root.update()
            self.assertEqual(app._expanded_section, "craft")
            self.assertEqual(app.craft_toggle_btn._text, "收起")
            self.assertEqual(app.scan_toggle_btn._text, "展开")
            self.assertTrue(app.craft_content.winfo_ismapped())
            self.assertFalse(app.scan_content.winfo_ismapped())
            self.assertEqual([w for w in root.winfo_children() if isinstance(w, tk.Toplevel)], [])
            self.assertEqual(app.craft_start_btn._hint, "F4")
            self.assertEqual(app.craft_slot_pills["alchemy"]._text, "F1")
            self.assertEqual(app.craft_slot_pills["exalt"]._text, "F2")
            self.assertEqual(app.craft_slot_pills["vaal"]._text, "F3")
            texts = []
            def collect_labels(widget: tk.Misc) -> None:
                for child in widget.winfo_children():
                    if isinstance(child, tk.Label):
                        texts.append(str(child.cget("text")))
                    collect_labels(child)
            collect_labels(app.craft_content)
            self.assertIn("普通 / 魔法：点金石 → 崇高石 ×2 → 瓦尔宝珠", texts)
            self.assertIn("稀有：崇高石补到 6 词 → 瓦尔宝珠（满 6 词直接瓦尔）；已腐化跳过", texts)
            self.assertIn("规则速览", texts)
            self.assertEqual(app.craft_rules_help_btn._text, "校验与标价")
            self.assertEqual(app.craft_rules_help_btn._size, "compact")

            coords = {"alchemy": (111, 222), "exalt": (333, 444), "vaal": (555, 666)}
            with mock.patch.object(wo.winput, "is_game_foreground", return_value=False):
                app._capture_orb_hotkey("alchemy")
            self.assertIsNone(app.craft_orbs["alchemy"])
            self.assertIn("切回游戏", app.craft_status_var.get())
            with mock.patch.object(wo.winput, "is_game_foreground", return_value=True):
                for orb, pos in coords.items():
                    with mock.patch.object(wo, "get_cursor_pos", return_value=pos):
                        app._capture_orb_hotkey(orb)
            for orb, pos in coords.items():
                self.assertEqual(app.craft_orbs[orb], pos)
                self.assertEqual(app.craft_position_vars[orb].get(), f"({pos[0]}, {pos[1]})")
            with mock.patch.object(wo.winput, "is_game_foreground", return_value=True), \
                    mock.patch.object(wo, "get_cursor_pos", return_value=coords["alchemy"]):
                app._capture_orb_hotkey("exalt")
            self.assertEqual(app.craft_orbs["exalt"], coords["exalt"])
            self.assertIn("重合", app.craft_status_var.get())

            pitch = int(round(float(app.scan_pitch_var.get())))
            app._set_scan_point("start", (100, 100))
            app._set_scan_point("first_end", (100, 100 + 2 * pitch))
            app._set_scan_point("last_end", (100 + 2 * pitch, 100 + 2 * pitch))
            root.update()
            # Calibrating via hotkeys brings the scan section forward; the
            # hero CTA can re-open the inline craft controls once calibrated.
            self.assertEqual(app._expanded_section, "scan")
            self.assertIn("自选范围 · 2 列 × 2 行 = 4 格", app.craft_region_var.get())
            app._open_craft_section()
            root.update()
            self.assertEqual(app._expanded_section, "craft")
            DummyRunner.instances = []
            with mock.patch.object(wo.wc, "CraftRunner", DummyRunner), \
                    mock.patch.object(wo.winput, "is_game_foreground", return_value=True):
                app.start_craft_now()
                self.assertEqual(len(DummyRunner.instances), 0)
                self.assertIn("风险确认", app.craft_status_var.get())
                app.craft_confirm_var.set(True)
                app.start_craft_now()
                self.assertEqual(len(DummyRunner.instances), 1)
                runner = DummyRunner.instances[0]
                self.assertTrue(runner.started)
                self.assertEqual(len(runner.cells), 4)
                self.assertEqual(runner.orb_positions, coords)
                self.assertTrue(app.craft_active)
                self.assertEqual(app._expanded_section, "craft")
                self.assertTrue(app.craft_panel.winfo_ismapped())
                self.assertEqual(app.craft_start_btn._text, "制图中…")
                self.assertEqual(app.craft_section_badge._text, "0/4")
                app.stop_craft()
                self.assertTrue(runner.stop_requested)
                self.assertIn("正在停止", app.craft_status_var.get())
                app._finish_craft(wc.CraftFinished(
                    outcome="stopped", message="测试完成", identified=1, crafted=0,
                    skipped=4, actions={"alchemy": 0, "exalt": 0, "vaal": 0}))
                root.update()
                self.assertFalse(app.craft_active)
                # The risk acknowledgement is sticky for this app session:
                # finishing/stopping a pack must not force another tick.
                self.assertTrue(app.craft_confirm_var.get())
                self.assertEqual(app.craft_status_var.get(), "测试完成")
                self.assertEqual(app.craft_start_btn._text, "开始制图并标价")
                self.assertEqual(app._expanded_section, "craft")
                self.assertEqual(app.craft_section_badge._text, "已停止")
                with mock.patch.object(wo.wc, "CraftRunner", DummyRunner), \
                        mock.patch.object(wo.winput, "is_game_foreground", return_value=True):
                    app.start_craft_now()  # no extra craft_confirm_var.set(True)
                    self.assertEqual(len(DummyRunner.instances), 2)
                    self.assertTrue(app.craft_active)
                    app.stop_craft()
                    app._finish_craft(wc.CraftFinished(
                        outcome="stopped", message="第二轮测试完成", identified=1,
                        crafted=0, skipped=4,
                        actions={"alchemy": 0, "exalt": 0, "vaal": 0}))
                    root.update()
                self.assertTrue(app.craft_confirm_var.get())
                self.assertFalse(app.craft_active)
                self.assertEqual([w for w in root.winfo_children() if isinstance(w, tk.Toplevel)], [])
        finally:
            if app.craft_runner is not None:
                app.craft_runner.stop()
            app.craft_active = False
            app.craft_runner = None
            app.craft_confirm_var.set(saved_confirm)
            for orb, value in saved_orbs.items():
                app.craft_orbs[orb] = value
                app.craft_position_vars[orb].set(saved_vars[orb])
            app.craft_progress_var.set("")
            app.craft_status_var.set("自动制图尚未开始：先记录三种通货位置。")
            app._craft_outcome_badge = None
            app.scan_pitch_var.set(original_pitch)
            app.scan_point_start = app.scan_point_first_end = app.scan_point_last_end = None
            for variable in (app.scan_start_var, app.scan_end_var, app.scan_last_end_var):
                variable.set("—")
            app._update_scan_shape()
            app._set_scan_badge("未开始", "neutral")
            app._sync_scan_controls()
            app._sync_craft_controls()
            app.scan_status_var.set("批量扫描未开始。")
            app.status_var.set("就绪")
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

    def test_each_finished_map_is_priced_immediately_without_end_of_batch_rescan(self) -> None:
        root, app = self.root, self.app
        saved_confirm = bool(app.craft_confirm_var.get())
        saved_scan_confirm = bool(app.scan_confirm_var.get())
        saved_pitch = app.scan_pitch_var.get()
        saved_expanded = app._expanded_section
        saved_candidate_count = app.scan_candidate_count
        saved_filtered_count = app.scan_filtered_count
        saved_history = app.history
        saved_profit_runs = app.profit.runs
        saved_profit_run = app._profit_run
        saved_rate_snapshot = dict(app.currency_rates.primary_per_unit)
        saved_rates_available = app._profit_rates_available
        temp_history = app.history.path.with_name(f"_immediate_price_test_{os.getpid()}.jsonl")
        temp_history.unlink(missing_ok=True)

        class DummyRunner:
            def __init__(self) -> None:
                self.events = queue.Queue()

        try:
            pitch = int(round(float(app.scan_pitch_var.get())))
            app._set_scan_point("start", (100, 100))
            app._set_scan_point("first_end", (100, 100 + 2 * pitch))
            app._set_scan_point("last_end", (100 + 2 * pitch, 100 + 2 * pitch))
            app.scan_confirm_var.set(False)
            # The manual price-only scan is gated by the same shared high-risk
            # acknowledgement at the bottom of the window.
            self.assertFalse(app.start_scan_now())
            self.assertFalse(app.scan_active)
            self.assertIn("请先在窗口最下方勾选共用高风险确认", app.scan_status_var.get())

            app._open_craft_section()
            root.update()
            self.assertEqual(app._expanded_section, "craft")
            self.assertTrue(app.craft_content.winfo_ismapped())
            self.assertFalse(app.scan_content.winfo_ismapped())
            app.craft_confirm_var.set(True)
            app.craft_active = True
            app.craft_runner = DummyRunner()
            app._craft_pitch = float(pitch)
            app.scan_candidate_count = 0
            app.scan_filtered_count = 0
            app.cache.clear()
            app.history = wh.HistoryStore(temp_history)
            app.profit.runs = []
            app.currency_rates.primary_per_unit = {
                "chaos": 1.0, "alch": 0.1, "exalted": 0.2, "vaal": 0.3}
            app._profit_run = app.profit.begin_run()
            high = wa.parse_waystone_text(
                (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))
            low = wa.WaystoneStats(
                tier=15, mod_count=7, pack_size=10, monster_effectiveness=13,
                item_rarity=25, drop_chance=110, monster_rarity=18,
                mod_count_is_exact=True)

            events = app.craft_runner.events
            events.put(wc.CraftEvent("action", index=0, total=2, orb="vaal",
                                     message="瓦尔宝珠 → 已腐化，完成"))
            events.put(wc.CraftEvent("crafted", index=0, total=2, message="第 1 格完成"))
            events.put(wc.CraftEvent("price", index=0, total=2, stats=high,
                                     cell=(150, 150), crafted=True))
            with mock.patch.object(app.worker, "submit") as submit:
                app._poll_craft_events()
                submit.assert_called_once()
                rid = app.next_rid
                self.assertEqual(submit.call_args.args, (rid, high, "auto"))
            # The first map is already queued while crafting is still active;
            # no batch scan thread or extra confirmation is involved.
            self.assertTrue(app.craft_active)
            self.assertFalse(app.scan_active)
            self.assertEqual(app.scan_candidate_count, 1)
            self.assertEqual(len(app.scan_markers), 1)
            self.assertEqual(app.scan_markers[0]._text, "候选")
            self.assertEqual(app.scan_markers[0].cell_center, (150, 150))
            self.assertEqual(app.craft_status_var.get(), "第 1 格完成")
            self.assertEqual(app._profit_run["crafted"], 1)
            self.assertEqual(app._profit_run["actions"]["vaal"], 1)
            self.assertEqual(app._profit_run["maps"][0]["status"], "pending")

            events.put(wc.CraftEvent("price", index=1, total=2, stats=low, cell=(250, 150)))
            with mock.patch.object(app.worker, "submit") as submit:
                app._poll_craft_events()
                submit.assert_not_called()
            self.assertEqual(app.scan_filtered_count, 1)
            self.assertEqual(len(app.scan_markers), 1)
            records = wh.load_records(temp_history)
            self.assertEqual(len(records), 1, str(records)[:1500])
            self.assertEqual(records[0]["status"], "prefiltered")
            self.assertEqual(records[0]["source"], "制图第 2 格")

            events.put(wc.CraftFinished(
                outcome="finished",
                message="自动制图完成：检查 2 格，识别换界石 2 张，完成 1 张。共使用点金石 0、崇高石 0、瓦尔宝珠 1。",
                identified=2, crafted=1, skipped=1,
                actions={"alchemy": 0, "exalt": 0, "vaal": 1}))
            app._poll_craft_events()
            root.update()
            self.assertFalse(app.craft_active)
            self.assertFalse(app.scan_active)
            self.assertEqual(app._expanded_section, "craft")
            self.assertTrue(app.craft_content.winfo_ismapped())
            self.assertIn("候选 1 张已提交查价", app.craft_status_var.get())
            self.assertIn("未命中 1 张", app.craft_status_var.get())
            self.assertNotIn("重新扫", app.craft_status_var.get())
            self.assertEqual(rid, app.next_rid)
            self.assertEqual(len(app.profit.runs), 1)
            finished_run = app.profit.runs[0]
            self.assertEqual(finished_run["outcome"], "finished")
            self.assertEqual([m["index"] for m in finished_run["maps"]], [0])
            # A lookup can arrive after the mouse worker finished the pack:
            # it still attaches to the correct run and is persisted.
            result = wa.PriceLookupResult(
                stats=high, mode="min", total=42, sample_size=1,
                median_chaos=11.0, min_chaos=9.0, min_label="9 C",
                suggested_chaos=12.3, suggested_display="12.3 C",
                median_display="11 C", min_display="9 C")
            app.worker.results.put(("ok", rid, result))
            app._drain_results()
            root.update()
            self.assertEqual(finished_run["maps"][0]["status"], "ok")
            self.assertAlmostEqual(finished_run["maps"][0]["price_chaos"], 12.3)
            summary = wprofit.summarize_run(
                finished_run, wprofit.orb_costs_chaos(app.currency_rates.primary_per_unit))
            self.assertAlmostEqual(summary.revenue_chaos, 12.3)
            self.assertAlmostEqual(summary.cost_chaos or 0.0, 0.3)
            self.assertAlmostEqual(summary.net_chaos or 0.0, 12.0)
            self.assertIn("12.3", app.profit.path.read_text(encoding="utf-8"))
        finally:
            temp_history.unlink(missing_ok=True)
            app.history = saved_history
            app.profit.runs = saved_profit_runs
            app._profit_run = saved_profit_run
            app.currency_rates.primary_per_unit = saved_rate_snapshot
            app._profit_rates_available = saved_rates_available
            app._refresh_profit_view()
            app.scan_stop.set()
            app.scan_active = False
            app.scan_thread = None
            if app.craft_runner is not None:
                app.craft_runner.stop()
            app.craft_active = False
            app.craft_runner = None
            app._craft_pitch = None
            app._craft_outcome_badge = None
            app.craft_confirm_var.set(saved_confirm)
            app.scan_confirm_var.set(saved_scan_confirm)
            app.scan_candidate_count = saved_candidate_count
            app.scan_filtered_count = saved_filtered_count
            app.craft_status_var.set("自动制图尚未开始：先记录三种通货位置。")
            app.scan_pitch_var.set(saved_pitch)
            app.scan_point_start = app.scan_point_first_end = app.scan_point_last_end = None
            for variable in (app.scan_start_var, app.scan_end_var, app.scan_last_end_var):
                variable.set("—")
            app._update_scan_shape()
            app._set_scan_badge("未开始", "neutral")
            app._sync_scan_controls()
            app._sync_progress()
            app.scan_progress_var.set("")
            app.scan_status_var.set("批量扫描未开始。")
            app.status_var.set("就绪")
            for m in list(app.scan_markers):
                try:
                    m.destroy()
                except Exception:
                    pass
            app.scan_markers.clear()
            app.active_lookups.clear()
            app.active_jobs.clear()
            app._sync_craft_controls()
            app.result_var.set("等待查价")
            app.result_detail_var.set("指向换界石，在游戏里按 Ctrl+C")
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

    def test_whole_backpack_calibration_is_saved_and_restored(self) -> None:
        root, app = self.root, self.app
        path = app.calibration_path
        original_pitch = app.scan_pitch_var.get()
        self.assertEqual(path, self.calibration_file)

        def clear_memory() -> None:
            app.full_backpack = None
            app.scan_pitch_var.set(original_pitch)
            for variable in (app.scan_start_var, app.scan_end_var, app.scan_last_end_var):
                variable.set("—")
            app.scan_point_start = app.scan_point_first_end = app.scan_point_last_end = None
            for orb in wc.ORB_KEYS:
                app.craft_orbs[orb] = None
                app.craft_position_vars[orb].set("未记录")
            app._update_scan_shape()
            app._set_scan_badge("未开始", "neutral")
            app._sync_scan_controls()
            app.scan_status_var.set("批量扫描未开始。")
            app.craft_status_var.set("自动制图尚未开始：先记录三种通货位置。")
            app.status_var.set("就绪")
            root.update()

        try:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)
            clear_memory()
            self.assertEqual(app.scan_selection_var.get(), "未标定")
            self.assertNotIn("整个背包", app.scan_selection_var.get())
            self.assertEqual(app.full_backpack_btn._text, "选择完整背包")
            self.click(app.full_backpack_btn)
            self.assertIn("还没有保存的完整背包", app.scan_status_var.get())
            self.assertEqual(app.craft_full_backpack_btn._text, "选择完整背包")
            self.assertEqual(app.craft_full_backpack_btn._kind, "primary")
            self.assertEqual(app.craft_full_backpack_btn._size, "compact")
            self.click(app.craft_full_backpack_btn)
            root.update()
            self.assertIn("还没有保存的完整背包", app.craft_status_var.get())
            self.assertEqual(app.scan_selection_var.get(), "未标定")

            app.scan_pitch_var.set("100")
            app._set_scan_point("start", (100, 100))
            app._set_scan_point("first_end", (100, 600))
            app._set_scan_point("last_end", (1300, 600))
            root.update()
            self.assertEqual(app.scan_shape_var.get(), "将扫 12 列 × 5 行 = 60 格")
            self.assertEqual(app.scan_selection_var.get(), "整个背包 · 5 行 × 12 列 = 60 格")
            self.assertEqual(app.craft_region_var.get(),
                             "当前选取范围：整个背包 · 5 行 × 12 列 = 60 格")
            self.assertNotIn("整个背包", app.scan_hotkey_hint_var.get())
            self.assertIn("已保存", app.scan_status_var.get())
            self.assertIn("下次启动自动恢复", app.status_var.get())
            first = wcal.load_calibration(path)
            self.assertEqual(first["pitch"], "100")
            self.assertEqual(first["scan_points"], {
                "start": [100, 100], "first_end": [100, 600], "last_end": [1300, 600]})
            self.assertEqual(first["full_backpack"], {
                "pitch": "100",
                "scan_points": {"start": [100, 100], "first_end": [100, 600],
                                "last_end": [1300, 600]}})

            orb_coords = {"alchemy": (1400, 100), "exalt": (1450, 100), "vaal": (1500, 100)}
            with mock.patch.object(wo.winput, "is_game_foreground", return_value=True):
                for orb, pos in orb_coords.items():
                    with mock.patch.object(wo, "get_cursor_pos", return_value=pos):
                        app._capture_orb_hotkey(orb)
            self.assertIn("已保存", app.craft_status_var.get())
            saved = wcal.load_calibration(path)
            self.assertEqual(saved["orb_positions"], {
                orb: list(pos) for orb, pos in orb_coords.items()})

            # A record written before this preset existed still has enough
            # information: restoring its 5×12 selection promotes it to the
            # remembered full-bag preset for future one-click selection.
            legacy = json.loads(path.read_text(encoding="utf-8"))
            legacy.pop("full_backpack", None)
            path.write_text(json.dumps(legacy), encoding="utf-8")

            # Simulate restarting the app: memory is cleared, then startup reads
            # both the remembered full-backpack preset and the current full selection.
            clear_memory()
            self.assertTrue(app._restore_calibration())
            root.update()
            self.assertEqual(app.scan_pitch_var.get(), "100")
            self.assertEqual(app.scan_point_start, (100, 100))
            self.assertEqual(app.scan_point_first_end, (100, 600))
            self.assertEqual(app.scan_point_last_end, (1300, 600))
            self.assertEqual(app.scan_start_var.get(), "(100, 100)")
            self.assertEqual(app.scan_end_var.get(), "(100, 600)")
            self.assertEqual(app.scan_last_end_var.get(), "(1300, 600)")
            self.assertEqual(app.scan_shape_var.get(), "将扫 12 列 × 5 行 = 60 格")
            self.assertEqual(app.scan_selection_var.get(), "整个背包 · 5 行 × 12 列 = 60 格")
            self.assertEqual(app.scan_badge._text, "已标定 3/3")
            for orb, pos in orb_coords.items():
                self.assertEqual(app.craft_orbs[orb], pos)
                self.assertEqual(app.craft_position_vars[orb].get(), f"({pos[0]}, {pos[1]})")
            self.assertIn("已恢复上次选择", app.scan_status_var.get())
            self.assertIn("整个背包", app.scan_status_var.get())
            self.assertIn("三种通货位置", app.scan_status_var.get())
            self.assertIn("无需重新标定", app.scan_status_var.get())
            self.assertIn("可直接开始", app.craft_status_var.get())
            self.assertIn("当前选取范围：整个背包", app.craft_region_var.get())
            self.assertIsNotNone(app.full_backpack)
            self.assertIn("full_backpack", wcal.load_calibration(path))

            # Recalibrating a smaller rectangle must describe it as a custom
            # range and must NOT overwrite the remembered full 5×12 preset.
            app._set_scan_point("first_end", (100, 300))
            app._set_scan_point("last_end", (400, 300))
            root.update()
            self.assertEqual(app.scan_shape_var.get(), "将扫 3 列 × 2 行 = 6 格")
            self.assertEqual(app.scan_selection_var.get(), "自选范围 · 3 列 × 2 行 = 6 格")
            self.assertNotIn("整个背包", app.scan_selection_var.get())
            self.assertNotIn("整个背包", app.craft_region_var.get())
            self.assertNotIn("整个背包", app.scan_hotkey_hint_var.get())
            partial = wcal.load_calibration(path)
            self.assertEqual(partial["scan_points"]["last_end"], [400, 300])
            self.assertEqual(partial["full_backpack"], first["full_backpack"])

            # A restart in the partial state restores the partial selection and
            # still keeps the full preset available for one-click selection.
            clear_memory()
            self.assertTrue(app._restore_calibration())
            root.update()
            self.assertEqual(app.scan_point_start, (100, 100))
            self.assertEqual(app.scan_point_first_end, (100, 300))
            self.assertEqual(app.scan_point_last_end, (400, 300))
            self.assertEqual(app.scan_selection_var.get(), "自选范围 · 3 列 × 2 行 = 6 格")
            self.assertNotIn("整个背包", app.scan_status_var.get())
            self.assertIsNotNone(app.full_backpack)
            self.assertEqual(app.full_backpack["scan_points"]["last_end"], (1300, 600))
            self.click(app.full_backpack_btn)
            root.update()
            self.assertEqual(app.scan_point_start, (100, 100))
            self.assertEqual(app.scan_point_first_end, (100, 600))
            self.assertEqual(app.scan_point_last_end, (1300, 600))
            self.assertEqual(app.scan_pitch_var.get(), "100")
            self.assertEqual(app.scan_selection_var.get(), "整个背包 · 5 行 × 12 列 = 60 格")
            self.assertIn("已选择保存的完整背包", app.scan_status_var.get())
            selected = wcal.load_calibration(path)
            self.assertEqual(selected["scan_points"]["last_end"], [1300, 600])

            # The extra button inside the auto-craft panel restores the same
            # shared preset and reports feedback in the visible craft status.
            app._set_scan_point("first_end", (100, 300))
            app._set_scan_point("last_end", (400, 300))
            root.update()
            self.assertIn("自选范围 · 3 列 × 2 行 = 6 格", app.craft_region_var.get())
            self.click(app.craft_full_backpack_btn)
            root.update()
            self.assertEqual(app.scan_point_first_end, (100, 600))
            self.assertEqual(app.scan_point_last_end, (1300, 600))
            self.assertEqual(app.scan_selection_var.get(), "整个背包 · 5 行 × 12 列 = 60 格")
            self.assertEqual(app.craft_region_var.get(),
                             "当前选取范围：整个背包 · 5 行 × 12 列 = 60 格")
            self.assertIn("已选择保存的完整背包", app.craft_status_var.get())
            self.assertIn("已选择保存的完整背包", app.scan_status_var.get())
            self.assertIn("60 格", app.status_var.get())

            # And it survives another restart without any recalibration.
            clear_memory()
            self.assertTrue(app._restore_calibration())
            root.update()
            self.assertEqual(app.scan_point_last_end, (1300, 600))
            self.assertEqual(app.scan_selection_var.get(), "整个背包 · 5 行 × 12 列 = 60 格")

            # Coordinates are physical pixels tied to the display / UI scale;
            # do not blindly reuse them after that setup changes.
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw["display"] = [0, 0, 1280, 720]
            path.write_text(json.dumps(raw), encoding="utf-8")
            clear_memory()
            self.assertFalse(app._restore_calibration())
            self.assertIsNone(app.scan_point_start)
            self.assertEqual(app.scan_shape_var.get(), "等待三点标定")
            self.assertIn("显示器分辨率", app.scan_status_var.get())
            self.assertIn("请重新标定", app.scan_status_var.get())
        finally:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)
            clear_memory()

    def test_button_system_is_uniform_across_main_window_and_dialogs(self) -> None:
        root, app = self.root, self.app

        def buttons_under(widget: tk.Misc) -> list[wui.RoundedButton]:
            found: list[wui.RoundedButton] = []
            for child in widget.winfo_children():
                if isinstance(child, wui.RoundedButton):
                    found.append(child)
                found.extend(buttons_under(child))
            return found

        def assert_geometry(buttons: list[wui.RoundedButton]) -> None:
            self.assertTrue(buttons)
            for button in buttons:
                with self.subTest(button=button._text):
                    height, pad_x, font_size, radius, bold = wui.BUTTON_SPECS[button._size]
                    self.assertEqual(button._height, round(height * button._scale))
                    self.assertEqual(button._pad_x, round(pad_x * button._scale))
                    self.assertEqual(button._main_font.cget("size"), font_size)
                    self.assertEqual(button._main_font.cget("weight"),
                                     "bold" if bold else "normal")
                    self.assertEqual(button._radius, radius * button._scale)

        main_buttons = [b for b in buttons_under(root) if b.winfo_toplevel() is root]
        self.assertGreaterEqual(len(main_buttons), 14)
        assert_geometry(main_buttons)
        # Two deliberate density tiers, not one-off sizes.
        main_commands = [
            app.login_btn, app.lookup_btn, app.clear_btn, app.topmost_btn,
            app.hotkey_btn, app.craft_btn, app.trade_btn,
            app.scan_start_btn, app.scan_stop_btn,
            app.craft_start_btn, app.craft_stop_btn,
        ]
        section_controls = [
            *app.prefilter_buttons.values(), app.prefilter_regex_btn,
            app.scan_guide_btn, app.preview_btn, app.pitch_cal_btn,
            app.full_backpack_btn, app.craft_full_backpack_btn,
            app.stats_toggle_btn, app.scan_toggle_btn,
            app.profit_toggle_btn, app.profit_rules_btn, app.craft_toggle_btn, app.help_btn,
            app.craft_rules_help_btn, app.profit_details_btn,
        ]
        self.assertEqual({b._size for b in main_commands}, {"default"})
        self.assertEqual({b._size for b in section_controls}, {"compact"})
        self.assertEqual(set(main_commands) | set(section_controls), set(main_buttons))
        self.assertEqual(wui.BUTTON_HEIGHT, 32)
        self.assertEqual(wui.COMPACT_BUTTON_HEIGHT, 28)
        self.assertLess(wui.COMPACT_BUTTON_FONT_SIZE, wui.BUTTON_FONT_SIZE)
        # Primary commands keep the filled-blue language. Compact disclosure
        # toggles are deliberately quieter secondary controls.
        self.assertEqual({b._kind for b in main_commands}, {"primary"})
        self.assertEqual({b._kind for b in app._section_toggles.values()}, {"secondary"})
        secondary_controls = {*app._section_toggles.values(),
                              app.craft_rules_help_btn, app.profit_details_btn}
        self.assertEqual({b._kind for b in secondary_controls}, {"secondary"})
        self.assertTrue(all(b._kind == "primary" for b in section_controls
                            if b not in secondary_controls))

        try:
            app._open_prefilter_regex_dialog()
            root.update()
            dialog_buttons = buttons_under(app._prefilter_regex_window)
            assert_geometry(dialog_buttons)
            self.assertEqual({b._kind for b in dialog_buttons}, {"primary", "secondary"})
            self.assertEqual({b._size for b in dialog_buttons}, {"default", "compact"})
            app._prefilter_regex_window.destroy()
            app._prefilter_regex_window = None

            app._open_hotkey_settings()
            root.update()
            hotkey_buttons = buttons_under(app._hotkey_window)
            assert_geometry(hotkey_buttons)
            self.assertEqual({b._kind for b in hotkey_buttons}, {"primary", "secondary"})
            app._hotkey_window.destroy()
            app._hotkey_window = None

            app._open_calibration_guide()
            root.update()
            guide_buttons = buttons_under(app._guide_window)
            assert_geometry(guide_buttons)
            self.assertEqual({b._size for b in guide_buttons}, {"compact"})

        finally:
            for attr in ("_prefilter_regex_window", "_hotkey_window"):
                dialog = getattr(app, attr, None)
                if dialog is not None:
                    try:
                        dialog.destroy()
                    except tk.TclError:
                        pass
                    setattr(app, attr, None)
            if app._guide_window is not None:
                try:
                    app._guide_window.destroy()
                except tk.TclError:
                    pass
                app._guide_window = None
                app._guide_photo = None
            app.status_var.set("就绪")
            root.update()

    def test_no_visible_text_is_clipped_in_main_window_or_dialogs(self) -> None:
        root, app = self.root, self.app
        saved_expanded = app._expanded_section

        def label_text(label: tk.Label) -> str:
            try:
                variable = label.cget("textvariable")
                return str(label.getvar(variable)) if variable else str(label.cget("text"))
            except (tk.TclError, AttributeError):
                return ""

        def clipped_labels(widget: tk.Misc) -> list[tuple[int, int, str]]:
            found: list[tuple[int, int, str]] = []
            for child in widget.winfo_children():
                if not child.winfo_ismapped():
                    continue  # folded section contents are not on screen
                if (isinstance(child, tk.Label) and child.winfo_width() > 0
                        and child.winfo_reqwidth() > child.winfo_width()):
                    found.append((child.winfo_width(), child.winfo_reqwidth(),
                                  label_text(child)))
                found.extend(clipped_labels(child))
            return found

        try:
            # Worst case for the shared-width calibration cards: 4K coordinates
            # next to the hotkey pills. Every title/value must still fit.
            pitch = int(round(float(app.scan_pitch_var.get())))
            app._set_scan_point("start", (3456, 1980))
            app._set_scan_point("first_end", (3456, 1980 + 5 * pitch))
            app._set_scan_point("last_end", (3456 + 2 * pitch, 1980 + 2 * pitch))
            root.update()
            self.assertEqual(app._expanded_section, "scan")
            self.assertEqual(clipped_labels(root), [])
            self.assertLessEqual(app.scan_confirm_cb._width,
                                 app.scan_confirm_cb.master.winfo_width())
            for which, label in app.scan_point_labels.items():
                pill = app.scan_point_key_pills[which]
                self.assertEqual(pill.winfo_manager(), "pack", which)
                self.assertLessEqual(
                    label.winfo_x() + label.winfo_width(), pill.winfo_x(), which)
            self.assertLessEqual(root.winfo_reqheight(), 900)

            # Every foldout must also render without clipping when opened.
            app._show_section("craft")
            root.update()
            self.assertEqual(clipped_labels(root), [])
            self.assertLessEqual(app.craft_confirm_cb._width,
                                 app.craft_confirm_cb.master.winfo_width())
            self.assertLessEqual(root.winfo_reqheight(), 950)
            app._show_section("profit")
            root.update()
            self.assertEqual(clipped_labels(root), [])
            self.assertLessEqual(root.winfo_reqheight(), 900)
            self.assertTrue(app.profit_content.winfo_ismapped())
            self.assertFalse(app.craft_content.winfo_ismapped())
            self.assertFalse(app._profit_details_visible)
            self.assertFalse(app.profit_current_details.winfo_ismapped())
            app._set_profit_details_visible(True)
            root.update()
            self.assertEqual(clipped_labels(root), [])
            self.assertLessEqual(root.winfo_reqheight(), 1150)
            app._set_profit_details_visible(False)
            root.update()
            app._show_section("stats")
            root.update()
            self.assertEqual(clipped_labels(root), [])
            self.assertLessEqual(root.winfo_reqheight(), 860)
            app._show_section("scan")
            root.update()
            self.assertEqual(clipped_labels(root), [])
            self.assertFalse(app.craft_content.winfo_ismapped())
            self.assertFalse(app.stats_content.winfo_ismapped())
            self.assertFalse(app.profit_content.winfo_ismapped())

            # Dialogs are checked too, not only the main screen.
            dialogs: list[tuple[str, object, str]] = []
            app._open_prefilter_regex_dialog()
            root.update()
            dialogs.append(("regex", app._prefilter_regex_window,
                            "_prefilter_regex_window"))
            app._open_hotkey_settings()
            root.update()
            dialogs.append(("hotkey", app._hotkey_window, "_hotkey_window"))
            app._open_calibration_guide()
            root.update()
            dialogs.append(("guide", app._guide_window, "_guide_window"))
            app._open_help_dialog()
            root.update()
            dialogs.append(("help", app._help_window, "_help_window"))
            app._open_profit_rules_dialog()
            root.update()
            dialogs.append(("profit-rules", app._profit_rules_window, "_profit_rules_window"))
            for name, dialog, _attr in dialogs:
                self.assertTrue(dialog.winfo_exists(), name)
                self.assertEqual(clipped_labels(dialog), [], name)
            self.assertFalse(hasattr(app, "_craft_window"))

            # Long custom point shortcuts shorten/drop their in-card pill
            # instead of clipping the coordinate; the full binding stays in
            # the scan-content hint (no permanent header crowding).
            values = dict(app.hotkey_bindings)
            values["first_end"] = "Ctrl+Shift+S"
            values["last_end"] = "Ctrl+Alt+Shift+F12"
            self.assertIsNone(app._apply_hotkey_bindings(values))
            root.update()
            self.assertEqual(clipped_labels(root), [])
            self.assertIn("Ctrl+Shift+S", app.scan_hotkey_hint_var.get())
        finally:
            if app._help_window is not None:
                app._close_help_dialog()
            if app._profit_rules_window is not None:
                app._close_profit_rules_dialog()
            for attr in ("_prefilter_regex_window", "_hotkey_window", "_guide_window"):
                window = getattr(app, attr, None)
                if window is not None:
                    try:
                        window.destroy()
                    except tk.TclError:
                        pass
                setattr(app, attr, None)
            app._guide_photo = None
            app._apply_hotkey_bindings(dict(hotkeys.DEFAULT_BINDINGS))
            for variable in (app.scan_start_var, app.scan_end_var, app.scan_last_end_var):
                variable.set("—")
            app.scan_point_start = app.scan_point_first_end = app.scan_point_last_end = None
            app._update_scan_shape()
            app._set_scan_badge("未开始", "neutral")
            app._sync_scan_controls()
            app._sync_craft_controls()
            app.scan_status_var.set("批量扫描未开始。")
            app.status_var.set("就绪")
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

    def test_compact_main_states_fit_and_detail_overflow_scrolls_safely(self) -> None:
        root, app = self.root, self.app
        saved_section = app._expanded_section
        saved_details = app._profit_details_visible
        try:
            app._set_profit_details_visible(False, refit=False)
            # All ordinary states fit comfortably without scrolling on the
            # real desktop and are materially shorter than the old tall layout.
            sizes: dict[str | None, int] = {}
            for section in ("craft", "profit", "stats", "scan", None):
                app._set_expanded_section(section)
                root.update()
                sizes[section] = root.winfo_reqheight()
                self.assertFalse(app._main_scrollable, section)
                self.assertEqual(app._scroll_hint_var.get(), "")
                self.assertLessEqual(sizes[section], app._main_window_max_height(), section)
                self.assertEqual(bool(app.profit_details_btn.winfo_manager()),
                                 section == "profit", section)
            self.assertLessEqual(sizes["craft"], 920)
            self.assertLessEqual(sizes["profit"], 880)
            self.assertLessEqual(sizes["stats"], 800)
            self.assertLessEqual(sizes["scan"], 880)
            self.assertLessEqual(sizes[None], 620)
            self.assertLessEqual(root.winfo_width(), 540)

            # Profit opens as a scannable headline summary; the original full
            # breakdown is one explicit button away, never deleted.
            app._set_expanded_section("profit")
            root.update()
            self.assertFalse(app._profit_details_visible)
            self.assertEqual(app.profit_details_btn._text, "显示明细")
            for frame in (app.profit_current_details, app.profit_history_details,
                          app.profit_details_foot):
                self.assertFalse(frame.winfo_ismapped())
                self.assertTrue(frame.winfo_children())
            self.assertTrue(app.profit_current_meta_var.get())
            self.assertTrue(app.profit_history_meta_var.get())

            # On a short 1080p work area, the detailed profit view is capped.
            # Oversubscribed content scrolls while risk confirmation + footer
            # stay pinned; collapsing returns to the exact compact window.
            with mock.patch.object(wo, "work_area_rect",
                                   return_value=(0, 0, 1920, 1040)):
                app._set_profit_details_visible(True)
                root.update()
                self.assertTrue(app.profit_details_btn.winfo_ismapped())
                self.assertTrue(app._profit_details_visible)
                self.assertEqual(app.profit_details_btn._text, "收起明细")
                for frame in (app.profit_current_details, app.profit_history_details,
                              app.profit_details_foot):
                    self.assertTrue(frame.winfo_ismapped())
                self.assertTrue(app._main_scrollable)
                self.assertEqual(app._scroll_hint_var.get(), "滚轮查看 ↓")
                self.assertEqual(app._main_window_max_height(), 964)
                self.assertEqual(root.winfo_height(), 964)
                self.assertLessEqual(root.winfo_rooty() + root.winfo_height(), 1032)
                self.assertGreater(app.main_content.winfo_height(),
                                   app.main_scroll_canvas.winfo_height())
                self.assertAlmostEqual(app.main_scroll_canvas.yview()[0], 0.0, places=3)
                self.assertEqual(app._on_main_mousewheel(mock.Mock(delta=-120)), "break")
                root.update()
                self.assertGreater(app.main_scroll_canvas.yview()[0], 0.0)
                for _ in range(20):
                    app._scroll_main_page(1)
                root.update()
                self.assertAlmostEqual(app.main_scroll_canvas.yview()[1], 1.0, places=2)
                self.assertTrue(app.profit_details_foot.winfo_ismapped())
                self.assertTrue(app.risk_panel.winfo_ismapped())
                self.assertTrue(app.footer.winfo_ismapped())
                self.assertIs(app.risk_panel.master, root)
                self.assertIs(app.footer.master, root)
                self.assertGreaterEqual(app.risk_panel.winfo_y(),
                                        app.main_scroll_canvas.winfo_y()
                                        + app.main_scroll_canvas.winfo_height())
                self.assertEqual(app.scroll_hint_label.cget("fg"), wui.GOLD)

                app._set_profit_details_visible(False)
                root.update()
                self.assertFalse(app._profit_details_visible)
                self.assertFalse(app._main_scrollable)
                self.assertEqual(app._scroll_hint_var.get(), "")
                self.assertAlmostEqual(app.main_scroll_canvas.yview()[0], 0.0, places=3)
                self.assertLessEqual(root.winfo_reqheight(), 964)
                self.assertLessEqual(root.winfo_rooty() + root.winfo_height(), 1032)
        finally:
            app._set_profit_details_visible(saved_details, refit=False)
            app._set_expanded_section(saved_section, refit=True)
            root.update()

    def test_hotkeys_are_configurable_and_saved(self) -> None:
        root, app = self.root, self.app
        self.assertEqual(app.hotkey_bindings, hotkeys.DEFAULT_BINDINGS)
        # One-click login is promoted to an always-visible main-window banner.
        self.assertIs(app.login_btn.master, app.login_banner.body)
        self.assertEqual(app.login_btn._text, "一键登录")
        self.assertEqual(app.login_btn._kind, "primary")
        self.assertEqual(app.login_banner_state._text, "未登录")
        self.assertEqual(app.login_banner_desc_var.get(),
                         "程序内登录，可提高 Trade2 查询上限。")
        # The primary login CTA uses the same button language as the main
        # command row: same height, type size, horizontal padding and corner.
        self.assertEqual(app.login_btn.winfo_reqheight(), app.lookup_btn.winfo_reqheight())
        self.assertEqual(app.login_btn._pad_x, app.lookup_btn._pad_x)
        self.assertEqual(app.login_btn._radius, app.lookup_btn._radius)
        self.assertEqual(app.login_btn._main_font.cget("size"),
                         app.lookup_btn._main_font.cget("size"))
        self.assertEqual(app.lookup_btn._hint, "F8")
        self.assertEqual(app.clear_btn._hint, "F10")
        self.assertEqual(app.scan_point_key_pills["start"]._text, "F5")
        self.assertEqual(app.scan_start_btn._hint, "F11")
        self.assertEqual(app.hotkey_bindings["pitch"], "F9")
        self.assertEqual(app.pitch_cal_btn._hint, "F9")
        self.assertEqual(app.hotkey_bindings["orb_alchemy"], "F1")
        self.assertEqual(app.hotkey_bindings["orb_exalt"], "F2")
        self.assertEqual(app.hotkey_bindings["orb_vaal"], "F3")
        self.assertEqual(app.hotkey_bindings["craft"], "F4")
        self.assertIn("F5 / F6 / F7", app.scan_hotkey_hint_var.get())

        app._open_hotkey_settings()
        root.update()
        try:
            self.assertIsNotNone(app._hotkey_window)
            self.assertTrue(app._hotkey_window.winfo_exists())
            self.assertEqual(app._hotkey_vars["query"].get(), "F8")
            self.assertIn("未登录", app._login_status_var.get())
            help_text = app._login_help_label.cget("text")
            self.assertIn("主窗口顶部的「一键登录」", help_text)
            self.assertIn("不用按 F12 或复制 Cookie", help_text)
            token = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
            with mock.patch.object(wo, "read_clipboard_text",
                                   return_value="foo=1; POESESSID=" + token + "; bar=2"):
                app._save_poesessid_from_clipboard()
            root.update()
            self.assertEqual(app.poesessid, token)
            self.assertEqual(app.worker.poesessid, token)
            self.assertIn("已保存 POESESSID", app._login_status_var.get())
            self.assertEqual(trade_auth.load_poesessid(app.session_path), token)
            app._hotkey_vars["query"].set("ctrl+f8")
            app._hotkey_vars["scan"].set("Ctrl+Shift+S")
            app._hotkey_vars["pitch"].set("Ctrl+Alt+P")
            app._hotkey_vars["orb_alchemy"].set("Ctrl+Alt+1")
            app._hotkey_vars["craft"].set("Ctrl+Alt+4")
            app._save_hotkey_dialog()
            root.update()
            self.assertIsNone(app._hotkey_window)
            self.assertEqual(app.hotkey_bindings["query"], "Ctrl+F8")
            self.assertEqual(app.hotkey_bindings["scan"], "Ctrl+Shift+S")
            self.assertEqual(app.lookup_btn._hint, "Ctrl+F8")
            self.assertEqual(app.scan_start_btn._hint, "Ctrl+Shift+S")
            self.assertEqual(app.hotkey_bindings["pitch"], "Ctrl+Alt+P")
            self.assertEqual(app.pitch_cal_btn._hint, "Ctrl+Alt+P")
            self.assertEqual(app.hotkey_bindings["orb_alchemy"], "Ctrl+Alt+1")
            self.assertEqual(app.hotkey_bindings["craft"], "Ctrl+Alt+4")
            self.assertIn("Ctrl+Shift+S 开始", app.scan_hotkey_hint_var.get())
            saved = hotkeys.load_bindings(app.hotkey_config_path)
            self.assertEqual(saved["query"], "Ctrl+F8")
            self.assertEqual(saved["scan"], "Ctrl+Shift+S")
            self.assertEqual(saved["orb_alchemy"], "Ctrl+Alt+1")
            self.assertEqual(saved["craft"], "Ctrl+Alt+4")
        finally:
            err = app._apply_hotkey_bindings(dict(hotkeys.DEFAULT_BINDINGS))
            app._clear_poesessid()
            root.update()
            self.assertIsNone(err)
        self.assertEqual(app.hotkey_bindings, hotkeys.DEFAULT_BINDINGS)
        self.assertEqual(app.lookup_btn._hint, "F8")
        self.assertEqual(app.scan_start_btn._hint, "F11")
        self.assertEqual(app.hotkey_bindings["pitch"], "F9")
        self.assertEqual(app.pitch_cal_btn._hint, "F9")
        self.assertIsNone(app.poesessid)
        self.assertIsNone(app.worker.poesessid)
        self.assertEqual(app.login_banner_state._text, "未登录")
        self.assertEqual(app.login_btn._text, "一键登录")
        self.assertLessEqual(root.winfo_width(), 540)
        app.status_var.set("就绪")  # leave the shared app in its initial state

    def test_one_click_web_login_flow(self) -> None:
        root, app = self.root, self.app

        class DummyProc:
            def __init__(self) -> None:
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self) -> None:
                self.returncode = 1

        proc = DummyProc()
        result_path = app.session_path.with_name("login_result.txt")
        result_path.unlink(missing_ok=True)
        try:
            with mock.patch.object(wo, "login_helper_path",
                                   return_value=Path(__file__).resolve()), \
                    mock.patch.object(wo.subprocess, "Popen", return_value=proc) as popen:
                app._start_web_login()
                popen.assert_called_once()
                args = popen.call_args.args[0]
                self.assertEqual(args[0], str(Path(__file__).resolve()))
                self.assertEqual(args[args.index("--profile") + 1], str(wo.login_profile_path()))
                self.assertEqual(args[args.index("--out") + 1], str(result_path))
                self.assertIn("登录窗口已打开", app.status_var.get())
                self.assertEqual(app.login_banner_state._text, "登录中")
                self.assertEqual(app.login_btn._text, "登录中…")
                result_path.write_text("WAITING", encoding="utf-8")
                with mock.patch.object(root, "after") as after:
                    app._poll_web_login()
                    after.assert_called_once()
                self.assertIs(app._web_login_proc, proc)
                # If the helper dies while its result still says WAITING, the
                # app must notice instead of polling forever.
                proc.returncode = 1
                with mock.patch.object(root, "after") as after:
                    app._poll_web_login()
                    after.assert_not_called()
                self.assertIsNone(app._web_login_proc)
                self.assertIn("未返回结果", app.status_var.get())
                self.assertEqual(app.login_banner_state._text, "未登录")
                self.assertEqual(app.login_btn._text, "一键登录")
                proc.returncode = None
                app._start_web_login()
                token = "abcdefabcdefabcdefabcdefabcdefabcdef"
                result_path.write_text("OK:" + token, encoding="utf-8")
                app._poll_web_login()
                self.assertIsNone(app._web_login_proc)
                self.assertEqual(app.poesessid, token)
                self.assertEqual(app.worker.poesessid, token)
                self.assertEqual(trade_auth.load_poesessid(app.session_path), token)
                self.assertIn("登录成功", app.status_var.get())
                self.assertEqual(app.login_banner_state._text, "已登录")
                self.assertEqual(app.login_btn._text, "重新登录")
                # The explanatory banner copy stays visible after login.
                self.assertEqual(app.login_banner_desc_var.get(),
                                 "程序内登录，可提高 Trade2 查询上限。")
                self.assertFalse(result_path.exists())
        finally:
            app._web_login_proc = None
            app._web_login_result = None
            app._clear_poesessid()
            root.update()
            result_path.unlink(missing_ok=True)
        self.assertIsNone(app.poesessid)
        self.assertIsNone(app.worker.poesessid)
        self.assertEqual(app.login_banner_state._text, "未登录")
        self.assertEqual(app.login_btn._text, "一键登录")

    def test_pitch_calibration_button_uses_two_adjacent_points(self) -> None:
        root, app = self.root, self.app
        original_pitch = app.scan_pitch_var.get()
        self.assertEqual(app.hotkey_bindings["pitch"], "F9")
        self.assertEqual(app.pitch_cal_btn._text, "标定间距")
        self.assertEqual(app.pitch_cal_btn._hint, "F9")
        self.assertEqual(app.pitch_cal_btn._size, "compact")
        self.assertIs(app.pitch_cal_btn.master, app.pitch_entry.master)
        self.assertGreaterEqual(app.pitch_cal_btn.winfo_x(),
                                app.pitch_entry.winfo_x() + app.pitch_entry.winfo_width())
        self.assertLessEqual(app.pitch_cal_btn.winfo_x() + app.pitch_cal_btn.winfo_width(),
                             app.scan_shape_label.winfo_x())
        wo.play_soft_chime.reset_mock()
        try:
            app._set_scan_point("start", (100, 100))
            app._set_scan_point("first_end", (100, 100 + 4 * 106))
            app._set_scan_point("last_end", (100 + 2 * 106, 100 + 3 * 106))
            app.scan_pitch_var.set("80")
            app._scan_geometry_changed()
            root.update()
            self.assertEqual(wo.play_soft_chime.call_count, 3)
            self.assertNotEqual(app.scan_shape_var.get(),
                                "将扫 2列7格（前1列4行，末列3行）")

            self.click(app.pitch_cal_btn)
            self.assertTrue(app._pitch_measure_armed)
            self.assertEqual(app.pitch_cal_btn._text, "取消标定")
            self.assertEqual(app.pitch_cal_btn._hint, "")
            self.assertIn("按 F9 记第 1 点", app.scan_status_var.get())

            # While a scan is running, calibration is blocked and no point is saved.
            app.scan_active = True
            app._capture_pitch_hotkey()
            self.assertIsNone(app._pitch_measure_first)
            self.assertIn("扫描进行中", app.scan_status_var.get())
            app.scan_active = False

            with mock.patch.object(wo, "get_cursor_pos", return_value=(500, 500)):
                app._capture_pitch_hotkey()
            self.assertEqual(app._pitch_measure_first, (500, 500))
            self.assertIn("再按 F9 记第 2 点", app.scan_status_var.get())

            # Diagonal captures are rejected, first point preserved for retry.
            with mock.patch.object(wo, "get_cursor_pos", return_value=(560, 560)):
                app._capture_pitch_hotkey()
            self.assertIn("水平或垂直", app.scan_status_var.get())
            self.assertEqual(app._pitch_measure_first, (500, 500))
            self.assertEqual(app.scan_pitch_var.get(), "80")
            self.assertEqual(app.pitch_cal_btn._text, "取消标定")

            with mock.patch.object(wo, "get_cursor_pos", return_value=(606, 501)):
                app._capture_pitch_hotkey()
            self.assertEqual(app.scan_pitch_var.get(), "106")
            self.assertIsNone(app._pitch_measure_first)
            self.assertFalse(app._pitch_measure_armed)
            self.assertEqual(app.pitch_cal_btn._text, "标定间距")
            self.assertEqual(app.pitch_cal_btn._hint, "F9")
            self.assertEqual(app.scan_shape_var.get(),
                             "将扫 2列7格（前1列4行，末列3行）")
            self.assertIn("已标定为 106 px", app.scan_status_var.get())

            app._toggle_pitch_calibration()
            self.assertTrue(app._pitch_measure_armed)
            app._toggle_pitch_calibration()
            self.assertFalse(app._pitch_measure_armed)
            self.assertEqual(app.pitch_cal_btn._text, "标定间距")
        finally:
            app.scan_active = False
            app._cancel_pitch_calibration(notify=False)
            app.scan_pitch_var.set(original_pitch)
            for variable in (app.scan_start_var, app.scan_end_var, app.scan_last_end_var):
                variable.set("—")
            app.scan_point_start = app.scan_point_first_end = app.scan_point_last_end = None
            app._update_scan_shape()
            app._set_scan_badge("未开始", "neutral")
            app._sync_scan_controls()
            app.scan_status_var.set("批量扫描未开始。")
            app.status_var.set("就绪")
            root.update()

    def test_prefilter_regex_button_copy_add_and_validation(self) -> None:
        root, app = self.root, self.app
        filter_row = app.prefilter_regex_btn.master
        label_texts = [w.cget("text") for w in filter_row.winfo_children()
                       if w.winfo_class() == "Label"]
        self.assertIn("命中筛选规则才查价", label_texts)
        self.assertEqual(app.prefilter_regex_btn._text, "预筛正则")
        self.click(app.prefilter_regex_btn)
        root.update()
        dialog = app._prefilter_regex_window
        self.assertIsNotNone(dialog)
        self.assertTrue(dialog.winfo_exists())
        try:
            shown = app._prefilter_regex_text.get("1.0", "end-1c")
            self.assertEqual(shown, wp.builtin_regex())
            self.assertIn("2.3", app._prefilter_regex_summary_var.get())
            with mock.patch.object(root, "clipboard_clear") as clear, \
                    mock.patch.object(root, "clipboard_append") as append, \
                    mock.patch.object(root, "update_idletasks"):
                self.assertEqual(app._copy_builtin_prefilter_regex(), shown)
                clear.assert_called_once()
                append.assert_called_once_with(shown)
            self.assertIn("已复制", app._prefilter_regex_status_var.get())

            app._custom_prefilter_regex_text.delete("1.0", "end")
            app._custom_prefilter_regex_text.insert("1.0", "([")
            self.assertFalse(app._save_custom_prefilter_regexes())
            self.assertIn("未保存", app._prefilter_regex_status_var.get())
            self.assertEqual(app.custom_prefilter_patterns, [])
            self.assertFalse(app.prefilter_regex_path.exists())

            patterns = "獨特詞\n\n冷卻[0-9]+"
            app._custom_prefilter_regex_text.delete("1.0", "end")
            app._custom_prefilter_regex_text.insert("1.0", patterns)
            self.assertTrue(app._save_custom_prefilter_regexes())
            self.assertEqual(app.custom_prefilter_patterns, ["獨特詞", "冷卻[0-9]+"])
            self.assertEqual(wp.load_custom_patterns(app.prefilter_regex_path),
                             ["獨特詞", "冷卻[0-9]+"])
            self.assertIn("2 条", app._prefilter_regex_status_var.get())
            self.assertIn("2 条", app._prefilter_regex_summary_var.get())
            low = wa.WaystoneStats(
                tier=15, mod_count=6, pack_size=10, monster_effectiveness=13,
                item_rarity=25, drop_chance=110, monster_rarity=18,
                mod_count_is_exact=True, raw_text="這張圖有獨特詞")
            decision = app._prefilter_decision(low)
            self.assertTrue(decision.candidate)
            self.assertEqual(decision.custom_matches, ("獨特詞",))
        finally:
            try:
                if dialog is not None and dialog.winfo_exists():
                    dialog.destroy()
            except tk.TclError:
                pass
            app._prefilter_regex_window = None
            app.custom_prefilter_patterns = []
            app.prefilter_regex_path.unlink(missing_ok=True)
            app.status_var.set("就绪")
            root.update()

    def test_calibration_guide_button_opens_in_app_image(self) -> None:
        root, app = self.root, self.app
        saved_expanded = app._expanded_section
        app._show_section("scan")
        root.update()
        self.assertEqual(app.scan_guide_btn._text, "标定说明")
        # The guide belongs inside the expandable scan content now; the
        # persistent header only carries the title, status badge and toggle.
        self.assertIs(app.scan_guide_btn.master.master, app.scan_content)
        self.assertEqual(app.scan_guide_btn.master, app.scan_hotkey_hint_label.master)
        self.assertEqual(app.scan_guide_btn._kind, "primary")
        self.assertTrue(app.scan_guide_btn.winfo_ismapped())
        self.assertTrue(wo.calibration_guide_path().is_file())
        try:
            self.click(app.scan_guide_btn)
            root.update()
            dialog = app._guide_window
            self.assertIsNotNone(dialog)
            self.assertTrue(dialog.winfo_exists())
            self.assertIn("标定说明", dialog.title())
            self.assertIsNotNone(app._guide_photo)
            self.assertGreaterEqual(app._guide_photo.width(), 640)
            # Clicking again brings back the existing viewer instead of stacking.
            app._open_calibration_guide()
            self.assertIs(app._guide_window, dialog)
        finally:
            try:
                if app._guide_window is not None:
                    app._guide_window.destroy()
            except tk.TclError:
                pass
            app._guide_window = None
            app._guide_photo = None
            app.status_var.set("就绪")
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

    def test_help_bar_opens_detailed_scrollable_guide_with_auto_craft_first(self) -> None:
        root, app = self.root, self.app
        saved_expanded = app._expanded_section
        try:
            self.assertTrue(app.help_bar.winfo_ismapped())
            self.assertEqual(app.help_btn._text, "查看使用说明")
            self.assertIn("自动制图并标价", app.help_lead_label.cget("text"))
            self.click(app.help_btn)
            root.update()
            win = app._help_window
            self.assertIsNotNone(win)
            self.assertTrue(win.winfo_exists())
            self.assertIn("使用说明", win.title())
            self.assertIsNotNone(app._help_canvas)

            labels: list[str] = []

            def collect(widget: tk.Misc) -> None:
                for child in widget.winfo_children():
                    if isinstance(child, tk.Label):
                        labels.append(str(child.cget("text")))
                    collect(child)

            collect(win)
            text = "\n".join(labels).replace("\n", "")
            # The first card is a short, plain-language purpose/setup/start
            # summary; recipes, profit formulas and edge cases come later.
            quick_pos = text.index("这个工具能做什么")
            detail_pos = text.index("详细说明 · 自动制图")
            self.assertLess(quick_pos, detail_pos)
            quick = text[quick_pos:detail_pos]
            self.assertLess(len(quick), 600)
            for needle in ("符合配方的换界石自动做成可出售的地图", "先标定", "自动制图",
                           "只查价", "T14 / T16", "透明描边文字", "高风险", "F4"):
                self.assertIn(needle, quick)
            for needle in (
                    "高风险", "点金石", "崇高石", "瓦尔宝珠", "开始制图并标价",
                    "Ctrl+Alt+C", "Ctrl+C", "F1", "F2", "F3", "F4", "F5", "F6",
                    "F7", "F9", "F11", "当前选取范围", "选择完整背包", "常见问题",
                    "收益统计", "× 60", "每包图收购成本", "只读重试", "详细说明"):
                self.assertIn(needle, text)
            self.assertLess(quick_pos, text.index("详细说明 · 收益统计"))
            self.assertLess(text.index("详细说明 · 自动制图"), text.index("详细说明 · 常见问题"))

            canvas = app._help_canvas
            self.assertLess(canvas.yview()[1], 1.0)  # detailed content is scrollable
            # The complete quick card is visible before any scrolling.
            first_card = canvas.winfo_children()[0].winfo_children()[0]
            self.assertLessEqual(first_card.winfo_reqheight(), canvas.winfo_height())
            self.assertEqual(canvas.yview()[0], 0.0)
            canvas.yview_moveto(1.0)
            root.update_idletasks()
            self.assertGreater(canvas.yview()[1], 0.99)
            canvas.yview_moveto(0.0)

            self.click(app._help_close_btn)
            root.update()
            self.assertIsNone(app._help_window)

            # Clicking the help bar copy itself also opens it; the primary
            # action at the bottom closes help and reveals inline auto-craft.
            app.help_lead_label.event_generate("<ButtonPress-1>", x=2, y=2)
            root.update()
            self.assertIsNotNone(app._help_window)
            self.click(app._help_craft_btn)
            root.update()
            self.assertIsNone(app._help_window)
            self.assertEqual(app._expanded_section, "craft")
            self.assertTrue(app.craft_content.winfo_ismapped())
        finally:
            if app._help_window is not None:
                app._close_help_dialog()
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

    def test_profit_statistics_current_pack_and_history_average(self) -> None:
        root, app = self.root, self.app
        saved_runs = app.profit.runs
        saved_rules = {k: dict(v) for k, v in app.profit.fallback_rules.items()}
        saved_acquisition = dict(app.profit.acquisition_cost)
        saved_rates = dict(app.currency_rates.primary_per_unit)
        saved_rates_available = app._profit_rates_available
        saved_expanded = app._expanded_section

        def clipped(widget: tk.Misc) -> list[str]:
            found = []
            for child in widget.winfo_children():
                if not child.winfo_ismapped():
                    continue
                if (isinstance(child, tk.Label) and child.winfo_width() > 0
                        and child.winfo_reqwidth() > child.winfo_width()):
                    found.append(str(child.cget("text"))[:80])
                found.extend(clipped(child))
            return found

        try:
            app.profit.fallback_rules = wprofit.default_fallback_rules()
            app.profit.acquisition_cost = wprofit.default_acquisition_cost()
            app.profit.runs = [
                {"run_id": "run-1", "outcome": "stopped", "crafted": 4,
                 "actions": {"alchemy": 1, "exalt": 1, "vaal": 1},
                 "maps": [
                     {"index": 0, "status": "ok", "price_chaos": 10.0},
                     {"index": 1, "status": "ok", "price_chaos": 20.0},
                     {"index": 2, "status": "prefiltered", "price_chaos": None, "tier": 15},
                     {"index": 3, "status": "prefiltered", "price_chaos": None, "tier": 14},
                 ]},
                {"run_id": "run-2", "outcome": "finished", "crafted": 3,
                 "actions": {"alchemy": 1, "exalt": 0, "vaal": 1},
                 "maps": [
                     {"index": 0, "status": "ok", "price_chaos": 5.0},
                     {"index": 1, "status": "prefiltered", "price_chaos": None, "tier": 16},
                     {"index": 2, "status": "prefiltered", "price_chaos": None, "tier": 15},
                 ]},
            ]
            app.currency_rates.primary_per_unit = {
                "chaos": 1.0, "divine": 12.0, "alch": 0.1, "exalted": 0.2, "vaal": 0.3}
            app._refresh_profit_view()
            root.update()
            # Current pack: T16 1x2C + T15 1x(2D/60 = 0.4C) + Trade2 5C = 7.4C.
            self.assertEqual(app.profit_current_var.get(), "+7.0 C / +0.583 D")
            self.assertIn("成品 3 张", app.profit_current_meta_var.get())
            self.assertIn("Trade2 1 · 规则补价 2 · 未定价 0",
                          app.profit_current_meta_var.get())
            self.assertIn("收益(销售额) 7.4 C / 0.617 D\n通货成本 0.4 C / 0.033 D · 收图成本 0.0 C / 0 D",
                          app.profit_current_breakdown_var.get())
            self.assertEqual(app.profit_current_cost_var.get(),
                             "消耗：点金石 1 · 崇高石 0 · 瓦尔宝珠 1")
            self.assertIn("T16×1（按2C/张）",
                          app.profit_current_rule_var.get())
            self.assertIn("T15×1（按2D/60张）",
                          app.profit_current_rule_var.get())
            self.assertIn("+2.4 C", app.profit_current_rule_var.get())
            self.assertEqual(app.profit_badge._text, "+7 C / +0.583 D")
            self.assertEqual(app.profit_badge._kind, "success")
            # Completed maps from BOTH the finished and stopped runs scale to
            # 60: 36.8 / 7 * 60 = 315.4 C.
            self.assertIn("每 60 张图", app.profit_history_caption_var.get())
            self.assertIn("含提前停止", app.profit_history_caption_var.get())
            self.assertEqual(app.profit_history_var.get(), "+315.4 C / +26.3 D")
            self.assertIn("2轮（含提前停止1） · 7张",
                          app.profit_history_meta_var.get())
            self.assertIn("T14×1（不计价）", app.profit_history_rule_var.get())
            self.assertIn("+2.8 C", app.profit_history_rule_var.get())
            self.assertIn("累计净收益 +36.8 C / +3.07 D",
                          app.profit_history_breakdown_var.get())
            self.assertIn("累计收益 37.8 C / 3.15 D", app.profit_history_breakdown_var.get())
            self.assertIn("点金石 0.1 C", app.profit_rate_var.get())
            self.assertIn("1D=12 C", app.profit_rate_var.get())
            self.assertIn("图收购 0C/60张", app.profit_rate_var.get())
            self.assertEqual(app.profit_rules_btn._text, "修改收益规则")

            self.click(app.profit_toggle_btn)
            root.update()
            self.assertEqual(app._expanded_section, "profit")
            self.assertTrue(app.profit_content.winfo_ismapped())
            self.assertFalse(app.scan_content.winfo_ismapped())
            self.assertFalse(app.craft_content.winfo_ismapped())
            self.assertFalse(clipped(root))

            # The tier rules are editable and persisted.  First prove invalid
            # input is refused, then apply 1C/T14, 2D per 30/T15 and 4C/T16.
            self.click(app.profit_rules_btn)
            root.update()
            rules_win = app._profit_rules_window
            self.assertIsNotNone(rules_win)
            self.assertTrue(rules_win.winfo_exists())
            self.assertEqual(app.profit_t14_var.get(), "0")
            self.assertEqual(app.profit_t15_amount_var.get(), "2")
            self.assertEqual(app.profit_t15_per_var.get(), "60")
            self.assertEqual(app.profit_t16_var.get(), "2")
            self.assertEqual(app.profit_acq_amount_var.get(), "0")
            self.assertEqual(app.profit_acq_unit_var.get(), "C")
            app.profit_t15_per_var.set("0")
            self.click(app._profit_rules_apply_btn)
            root.update()
            self.assertIsNotNone(app._profit_rules_window)
            self.assertIn("未保存", app.profit_rule_status_var.get())
            self.assertEqual(app.profit.fallback_rules, wprofit.default_fallback_rules())
            app.profit_t14_var.set("1")
            app.profit_t15_amount_var.set("2")
            app.profit_t15_per_var.set("30")
            app.profit_t16_var.set("4")
            # Also charge 5D per 60-map pack.  4 and 3 crafted maps allocate
            # 4C and 3C at the synthetic 1D=12C rate (60C per full pack).
            self.click(app._profit_acq_unit_btn)
            self.assertEqual(app.profit_acq_unit_var.get(), "D")
            self.assertEqual(app._profit_acq_unit_btn._text, "币种：D")
            app.profit_acq_amount_var.set("5")
            self.click(app._profit_rules_apply_btn)
            root.update()
            self.assertIsNone(app._profit_rules_window)
            self.assertEqual(app.profit.fallback_rules["15"],
                             {"amount": 2.0, "unit": "D", "per_maps": 30})
            self.assertEqual(app.profit.fallback_rules["16"],
                             {"amount": 4.0, "unit": "C", "per_maps": 1})
            self.assertEqual(app.profit.acquisition_cost,
                             {"amount": 5.0, "unit": "D"})
            reloaded = wprofit.ProfitLedger(app.profit.path)
            self.assertTrue(reloaded.load())
            self.assertEqual(reloaded.fallback_rules, app.profit.fallback_rules)
            self.assertEqual(reloaded.acquisition_cost,
                             {"amount": 5.0, "unit": "D"})
            self.assertEqual(app.profit_current_var.get(), "+6.4 C / +0.533 D")
            self.assertEqual(app.profit_current_breakdown_var.get(),
                             "收益(销售额) 9.8 C / 0.817 D\n通货成本 0.4 C / 0.033 D"
                             " · 收图成本 3.0 C / 0.25 D")
            self.assertEqual(app.profit_history_var.get(), "+288.0 C / +24 D")
            self.assertEqual(app.profit_badge._text, "+6.4 C / +0.533 D")
            self.assertIn("按2D/30张", app.profit_current_rule_var.get())
            self.assertIn("按4C/张", app.profit_current_rule_var.get())
            self.assertIn("按1C/张", app.profit_history_rule_var.get())
            self.assertIn("图收购 5D/60张", app.profit_rate_var.get())

            self.assertEqual(clipped(root), [])
        finally:
            if app._profit_rules_window is not None:
                app._close_profit_rules_dialog()
            app.profit.runs = saved_runs
            app.profit.fallback_rules = saved_rules
            app.profit.acquisition_cost = saved_acquisition
            app.currency_rates.primary_per_unit = saved_rates
            app._profit_rates_available = saved_rates_available
            app._refresh_profit_view()
            app.profit.save()
            app.status_var.set("就绪")
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

    def test_incomplete_lookup_round_is_excluded_from_profit_statistics(self) -> None:
        root, app = self.root, self.app
        saved_runs = app.profit.runs
        saved_rules = {k: dict(v) for k, v in app.profit.fallback_rules.items()}
        saved_acquisition = dict(app.profit.acquisition_cost)
        saved_rates = dict(app.currency_rates.primary_per_unit)
        saved_rates_available = app._profit_rates_available
        saved_expanded = app._expanded_section
        try:
            app.profit.fallback_rules = wprofit.default_fallback_rules()
            app.profit.acquisition_cost = wprofit.default_acquisition_cost()
            app.currency_rates.primary_per_unit = {
                "chaos": 1.0, "divine": 12.0, "alch": 0.1, "exalted": 0.2, "vaal": 0.3}
            complete = {
                "run_id": "complete-round", "outcome": "finished", "crafted": 2,
                "actions": {"alchemy": 1, "exalt": 0, "vaal": 1},
                "maps": [
                    {"index": 0, "status": "ok", "price_chaos": 10.0},
                    {"index": 1, "status": "prefiltered", "price_chaos": None, "tier": 14},
                ]}
            incomplete = {
                "run_id": "quota-failed-round", "outcome": "finished", "crafted": 3,
                "actions": {"alchemy": 1, "exalt": 1, "vaal": 2},
                "maps": [
                    {"index": 0, "status": "ok", "price_chaos": 20.0},
                    {"index": 1, "status": "error", "price_chaos": None},
                    {"index": 2, "status": "pending", "price_chaos": None},
                ]}
            app.profit.runs = [complete, incomplete]
            app._refresh_profit_view()
            root.update()
            # The latest pack is not reported as a large fake loss: its two
            # missing prices make its revenue unknown, and it is excluded.
            self.assertIn("查价不完整", app.profit_current_caption_var.get())
            self.assertIn("不计入历史统计", app.profit_current_caption_var.get())
            self.assertEqual(app.profit_current_var.get(), "未定价 2 张")
            self.assertEqual(app.profit_current_value.cget("fg"), wui.WARNING)
            self.assertEqual(app.profit_badge._text, "未定价 2 张")
            self.assertEqual(app.profit_badge._kind, "warning")
            self.assertIn("未定价 2", app.profit_current_meta_var.get())
            self.assertIn("已计价销售额 20.0 C", app.profit_current_breakdown_var.get())
            self.assertIn("未按0计入", app.profit_current_breakdown_var.get())
            # Historical average contains only the complete round:
            # revenue 10, orb cost .4 => net 9.6, scaled by 60/2 => 288 C.
            self.assertIn("仅完整轮次", app.profit_history_caption_var.get())
            self.assertEqual(app.profit_history_var.get(), "+288.0 C / +24 D")
            self.assertIn("1轮", app.profit_history_meta_var.get())
            self.assertIn("2张", app.profit_history_meta_var.get())
            self.assertIn("已剔除 1 轮不完整", app.profit_history_meta_var.get())
            self.assertIn("已剔除 1 轮不完整记录", app.profit_history_breakdown_var.get())
            self.assertIn("2 张未定价", app.profit_history_breakdown_var.get())
            self.assertIn("未定价张不按0计入收益", app.profit_history_breakdown_var.get())
            self.assertNotIn("quota-failed-round", str(app.profit_history_meta_var.get()))

            # A pending/error map resolving later is promoted back in: once
            # both missing prices arrive, the round becomes complete and is
            # counted with its real 30C revenue and .9C orb cost.
            for index in (1, 2):
                app._record_profit_lookup(
                    {"profit_run_id": "quota-failed-round", "profit_index": index},
                    "ok", mock.Mock(total=1, suggested_chaos=5.0))
                root.update()
                if index == 1:
                    self.assertIn("查价不完整", app.profit_current_caption_var.get())
            self.assertNotIn("查价不完整", app.profit_current_caption_var.get())
            self.assertEqual(app.profit_current_var.get(), "+29.1 C / +2.43 D")
            self.assertNotIn("已剔除", app.profit_history_meta_var.get())
            self.assertIn("2轮", app.profit_history_meta_var.get())
            self.assertEqual(app.profit_history_var.get(), "+464.4 C / +38.7 D")
        finally:
            app.profit.runs = saved_runs
            app.profit.fallback_rules = saved_rules
            app.profit.acquisition_cost = saved_acquisition
            app.currency_rates.primary_per_unit = saved_rates
            app._profit_rates_available = saved_rates_available
            app._refresh_profit_view()
            app.profit.save()
            app.status_var.set("就绪")
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

    def test_after_pack_finish_server_wait_stays_visible_and_counts_down(self) -> None:
        root, app = self.root, self.app
        saved_lookups = app.active_lookups
        saved_jobs = app.active_jobs
        saved_next = app.next_rid
        saved_cache = dict(app.cache)
        saved_result = app.result_var.get()
        saved_detail = app.result_detail_var.get()
        saved_status = app.status_var.get()
        saved_craft_status = app.craft_status_var.get()
        saved_badge = app._craft_outcome_badge
        saved_active = app.craft_active
        saved_runner = app.craft_runner
        saved_profit_run = app._profit_run
        saved_clip = app.last_clip_seq
        try:
            app.active_lookups = {91001: None, 91002: None, 91003: None}
            app.active_jobs = {rid: {} for rid in app.active_lookups}
            app.cache.clear()
            app._clear_lookup_wait()
            app.worker.results.put((
                "limit", 91001,
                "Trade2 搜索限流中（HTTP 429）：重试后仍未解除，服务器要求再等约 59 秒，已暂停排队，稍后自动重试。"))
            app.worker.results.put((
                "progress", 91001, "限流冷却：约 59 秒后自动重试搜索…"))
            app._drain_results()
            root.update()
            self.assertEqual(app.result_var.get(), "查价等待中…")
            self.assertIn("HTTP 429", app.result_detail_var.get())
            self.assertIn("59 秒", app.result_detail_var.get())
            self.assertIn("预计", app.result_detail_var.get())
            self.assertIn("队列还有 3 张候选待查", app.result_detail_var.get())
            self.assertIn("等待服务器限流冷却", app.result_state_lbl.cget("text"))
            self.assertEqual(app.result_label.cget("fg"), wui.WARNING)

            # Queuing the next maps must not replace the waiting explanation
            # with the old generic “已排队（待查 N 个）”.
            stats = wa.parse_waystone_text(
                (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))
            with mock.patch.object(app.worker, "submit") as submit:
                app._submit_or_cached(stats, None, source="制图第 4 格")
                submit.assert_called_once()
            root.update()
            self.assertEqual(app.result_var.get(), "查价等待中…")
            self.assertIn("HTTP 429", app.result_detail_var.get())
            self.assertIn("队列还有 4 张候选待查", app.result_detail_var.get())
            self.assertNotIn("已排队", app.result_detail_var.get())

            # Finish the pack: the lookup wait still owns the main hero even
            # though the pack's own completion status is shown below.
            app._profit_run = None
            app._finish_craft(wc.CraftFinished(
                outcome="finished",
                message="自动制图完成：识别 4 张，完成 4 张。",
                identified=4, crafted=4, skipped=0,
                actions={"alchemy": 1, "exalt": 2, "vaal": 4}))
            root.update()
            self.assertFalse(app.craft_active)
            self.assertEqual(app.result_var.get(), "查价等待中…")
            self.assertIn("HTTP 429", app.result_detail_var.get())
            self.assertIn("服务器", app.result_detail_var.get())
            self.assertIn("59 秒", app.result_detail_var.get())
            self.assertIn("队列还有 4 张候选待查", app.result_detail_var.get())
            self.assertIn("预计", app.result_detail_var.get())
            self.assertIn("自动制图完成", app.craft_status_var.get())

            # The countdown is refreshed from the stored deadline and still
            # names the server throttle + exact queue size.
            app._lookup_wait["until"] = time.monotonic() + 120.2
            app._render_lookup_wait(force=True)
            self.assertIn("约还需 121 秒", app.result_detail_var.get())
            self.assertIn("队列还有 4 张候选待查", app.result_detail_var.get())

            # When the worker resumes with ordinary progress, the wait state
            # clears and normal in-flight display returns.
            app.worker.results.put(("progress", 91001, "正在发送搜索请求…"))
            app._drain_results()
            root.update()
            self.assertIsNone(app._lookup_wait)
            self.assertEqual(app.result_var.get(), "查价中…")
            self.assertEqual(app.result_detail_var.get(), "正在发送搜索请求…")
        finally:
            while True:
                try:
                    app.worker.results.get_nowait()
                except queue.Empty:
                    break
            app.active_lookups = saved_lookups
            app.active_jobs = saved_jobs
            app.next_rid = saved_next
            app.cache.clear()
            app.cache.update(saved_cache)
            app._clear_lookup_wait()
            app.craft_active = saved_active
            app.craft_runner = saved_runner
            app._profit_run = saved_profit_run
            app._craft_outcome_badge = saved_badge
            app.last_clip_seq = saved_clip
            app.result_var.set(saved_result)
            app.result_detail_var.set(saved_detail)
            app.status_var.set(saved_status)
            app.craft_status_var.set(saved_craft_status)
            app._sync_craft_controls()
            app._sync_craft_progress()
            root.update()

    def test_after_backpack_scan_server_wait_keeps_hero_countdown_visible(self) -> None:
        root, app = self.root, self.app
        saved_lookups = app.active_lookups
        saved_jobs = app.active_jobs
        saved_result = app.result_var.get()
        saved_detail = app.result_detail_var.get()
        saved_scan_run_id = app.scan_run_id
        saved_scan_active = app.scan_active
        saved_scan_thread = app.scan_thread
        saved_progress = app.scan_progress_var.get()
        saved_scan_status = app.scan_status_var.get()
        saved_candidates = app.scan_candidate_count
        saved_filtered = app.scan_filtered_count
        saved_clip = app.last_clip_seq
        saved_badge = (app.scan_badge._text, app.scan_badge._kind)
        try:
            app.active_lookups = {93001: None, 93002: None, 93003: None}
            app.active_jobs = {rid: {} for rid in app.active_lookups}
            app._clear_lookup_wait()
            app._remember_lookup_wait(
                93001,
                "Trade2 搜索限流中（HTTP 429）：服务器要求等待约 29 秒，已暂停排队，稍后自动重试。")
            # This is what the last candidate submission looked like while the
            # scan was still running; completion must replace it with wait info.
            app.result_var.set("查价中…")
            app.result_detail_var.set("已排队（待查 3 个）")
            app.scan_active = True
            app.scan_thread = None
            app.scan_candidate_count = 3
            app.scan_filtered_count = 2
            app.scan_run_id += 1
            sid = app.scan_run_id
            app.scan_progress_var.set("5/12")
            app.scan_events.put(("done", sid, "finished", 5, 7, 12, ""))
            app._poll_scan_events()
            root.update()
            self.assertFalse(app.scan_active)
            self.assertIsNone(app.scan_thread)
            self.assertIn("扫描完成：12 格中识别 5 张换界石", app.scan_status_var.get())
            self.assertIn("查价会继续排队", app.scan_status_var.get())
            # Same persistent hero contract as the auto-craft pack end.
            self.assertEqual(app.result_var.get(), "查价等待中…")
            self.assertIn("HTTP 429", app.result_detail_var.get())
            self.assertIn("29 秒", app.result_detail_var.get())
            self.assertIn("队列还有 3 张候选待查", app.result_detail_var.get())
            self.assertIn("预计", app.result_detail_var.get())
            self.assertIn("等待服务器限流冷却", app.result_state_lbl.cget("text"))
            self.assertEqual(app.result_label.cget("fg"), wui.WARNING)
            # The saved deadline drives the visible countdown for scans too.
            app._lookup_wait["until"] = time.monotonic() + 42.2
            app._render_lookup_wait()
            self.assertIn("约还需 43 秒", app.result_detail_var.get())
            self.assertIn("队列还有 3 张候选待查", app.result_detail_var.get())
        finally:
            while True:
                try:
                    app.scan_events.get_nowait()
                except queue.Empty:
                    break
            app.active_lookups = saved_lookups
            app.active_jobs = saved_jobs
            app._clear_lookup_wait()
            app.scan_run_id = saved_scan_run_id
            app.scan_active = saved_scan_active
            app.scan_thread = saved_scan_thread
            app.scan_candidate_count = saved_candidates
            app.scan_filtered_count = saved_filtered
            app.last_clip_seq = saved_clip
            app.scan_progress_var.set(saved_progress)
            app.scan_status_var.set(saved_scan_status)
            app.result_var.set(saved_result)
            app.result_detail_var.set(saved_detail)
            app._set_scan_badge(*saved_badge)
            app._sync_scan_controls()
            app._sync_progress()
            root.update()

    def test_prefilter_controls_and_candidate_only_history(self) -> None:
        root, app = self.root, self.app
        self.assertEqual(app.prefilter_counts, {6, 7, 8})
        self.assertEqual({b._kind for b in app.prefilter_buttons.values()}, {"primary"})
        app._toggle_prefilter_count(6)
        root.update()
        self.assertEqual(app.prefilter_counts, {7, 8})
        self.assertEqual(app.prefilter_buttons[6]._kind, "secondary")
        self.assertIn("7词、8词", app.status_var.get())
        app._toggle_prefilter_count(6)
        root.update()
        self.assertEqual(app.prefilter_counts, {6, 7, 8})

        stats = wa.parse_waystone_text(
            (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))
        low = wa.WaystoneStats(
            tier=15, mod_count=7, pack_size=10, monster_effectiveness=13,
            item_rarity=25, drop_chance=110, monster_rarity=18,
            mod_count_is_exact=True)
        self.assertTrue(app._prefilter_decision(stats).candidate)
        self.assertFalse(app._prefilter_decision(low).candidate)
        app.cache.clear()
        app.scan_run_id += 1
        sid = app.scan_run_id
        app.scan_candidate_count = 0
        app.scan_filtered_count = 0
        try:
            app.scan_events.put(("item", sid, 0, 120, 120, stats, 106.0))
            app.scan_events.put(("item", sid, 1, 260, 120, low, 106.0))
            with mock.patch.object(app.worker, "submit") as submit:
                app._poll_scan_events()
                submit.assert_called_once()
                rid = app.next_rid
                self.assertEqual(submit.call_args.args, (rid, stats, "auto"))
            self.assertEqual(app.scan_candidate_count, 1)
            self.assertEqual(app.scan_filtered_count, 1)
            self.assertEqual(len(app.scan_markers), 1)
            marker = app.scan_markers[0]
            self.assertEqual(marker._text, "候选")
            records = wh.load_records(app.history.path)
            self.assertEqual(len(records), 1, str(records)[:1500])
            self.assertEqual(records[0]["status"], "prefiltered")
            self.assertFalse(records[0]["prefilter"]["candidate"])
            self.assertEqual(records[0]["item"]["raw_text"], low.raw_text)
            self.assertEqual(records[0]["source"], "扫描第 2 格")
            self.assertNotIn("price", records[0])

            result = wa.PriceLookupResult(
                stats=stats, mode="min", total=42, sample_size=1, median_chaos=11.0,
                min_chaos=9.0, min_label="9 C", suggested_chaos=10.0,
                suggested_display="10 C", median_display="11 C", min_display="9 C")
            app.worker.results.put(("ok", rid, result))
            app._drain_results()
            app._drain_results()
            records = wh.load_records(app.history.path)
            self.assertEqual([r["status"] for r in records], ["prefiltered", "ok"])
            self.assertEqual(records[1]["mod_filter"], "auto")
            self.assertEqual(records[1]["source"], "扫描第 1 格")
            self.assertEqual(records[1]["item"]["raw_text"], stats.raw_text)
            self.assertEqual(records[1]["price"]["suggested_chaos"], 10.0)
        finally:
            for m in list(app.scan_markers):
                m.destroy()
            app.scan_markers.clear()
            app.active_jobs.clear()
            app.active_lookups.clear()
            app.cache.clear()
            app.last_result = None
            app.result_var.set("等待查价")
            app.result_detail_var.set("指向换界石，在游戏里按 Ctrl+C")
            app.status_var.set("就绪")
            root.update()
            app.history.path.unlink(missing_ok=True)

    def test_risk_checkbox_mouse_click_does_not_leave_persistent_focus_ring(self) -> None:
        root, app = self.root, self.app
        cb = app.risk_confirm_cb
        original = bool(app.risk_confirm_var.get())
        saved_expanded = app._expanded_section
        try:
            # One shared checkbox at the bottom gates both scanning and
            # auto-crafting; the legacy names point to that same variable/widget.
            self.assertIs(app.scan_confirm_var, app.risk_confirm_var)
            self.assertIs(app.craft_confirm_var, app.risk_confirm_var)
            self.assertIs(app.scan_confirm_cb, cb)
            self.assertIs(app.craft_confirm_cb, cb)
            self.assertIs(app.risk_panel.master, root)

            def check_rows(widget: tk.Misc) -> list[tk.Misc]:
                found = [widget] if isinstance(widget, wui.CheckRow) else []
                for child in widget.winfo_children():
                    found.extend(check_rows(child))
                return found

            self.assertEqual(check_rows(root), [cb])
            order = root.pack_slaves()
            # All transient content lives in the scroll viewport above the
            # pinned risk card and footer.  The risk card is never scrolled away.
            self.assertEqual(order, [app.main_scroll_canvas, app.risk_panel, app.footer])
            inner_order = app.main_content.pack_slaves()
            self.assertGreater(inner_order.index(app.scan_panel),
                               inner_order.index(app.stats_panel))
            self.assertIs(app.main_scroll_canvas.master, root)
            self.assertIs(app.main_content.master, app.main_scroll_canvas)
            # The card stays visible below every foldout, including when all
            # sections are closed.
            for section in ("craft", "scan", "stats", "profit", None):
                app._set_expanded_section(section, refit=True)
                root.update()
                self.assertTrue(app.risk_panel.winfo_ismapped(), section)
                self.assertTrue(cb.winfo_ismapped(), section)
            ancestor = cb.master
            while ancestor is not None and ancestor is not root:
                self.assertNotIn(ancestor, (app.craft_content, app.scan_content))
                ancestor = ancestor.master
            app._set_expanded_section(saved_expanded, refit=True)
            root.update()

            app.lookup_btn.focus_set()
            root.update()
            self.click(cb)
            root.update()
            self.assertEqual(bool(app.risk_confirm_var.get()), not original)
            self.assertEqual(bool(app.scan_confirm_var.get()), not original)
            self.assertEqual(bool(app.craft_confirm_var.get()), not original)
            self.assertTrue(app.risk_confirm_cb._text.startswith("高风险操作"))
            self.assertIn("制图消耗通货", app.risk_confirm_cb._text)
            self.assertIn("本次运行有效", app.risk_confirm_cb._text)
            self.assertIn("Ctrl+Alt+C", app.risk_confirm_cb._text)
            self.assertFalse(cb._focused)  # no blue ring left after mouse click
            app.result_state_lbl.event_generate("<ButtonPress-1>", x=2, y=2)
            root.update()
            self.assertFalse(cb._focused)
            # Tab/keyboard focus still shows the accessibility ring; leaving
            # via another control removes it.
            app.lookup_btn.focus_set()
            root.update()
            cb.focus_set()
            root.update()
            self.assertTrue(cb._focused)
            app.lookup_btn.focus_set()
            root.update()
            self.assertFalse(cb._focused)
        finally:
            app.risk_confirm_var.set(original)
            app._set_expanded_section(saved_expanded, refit=True)
            root.focus_set()
            root.update()

    def test_redesigned_ui_flow(self) -> None:
        root, app = self.root, self.app
        if app._expanded_section != "craft":
            app._show_section("craft")
            root.update()
        self.assertEqual(root.title(), "换界石悬浮查价 v0.6.1")
        self.assertFalse(hasattr(app, "markers"))
        self.assertFalse(hasattr(app, "_scan_expanded"))
        self.assertEqual(app._expanded_section, "craft")
        self.assertEqual(app.scan_toggle_btn._text, "展开")
        self.assertEqual(app.stats_toggle_btn._text, "展开")
        self.assertEqual(app.craft_toggle_btn._text, "收起")
        self.assertIs(app.craft_panel, app.craft_content.master.master)
        self.assertTrue(app.craft_content.winfo_ismapped())
        self.assertEqual(app.scan_details.winfo_manager(), "pack")
        self.assertFalse(app.scan_details.winfo_ismapped())
        self.assertEqual(app.footer.winfo_manager(), "pack")
        self.assertEqual(app.header_subtitle.winfo_manager(), "pack")
        self.assertLessEqual(root.winfo_width(), 540)
        self.assertLessEqual(root.winfo_reqheight(), 950)

        # Empty hero state guides the next action and uses calm text, not alarm colors.
        self.assertEqual(app.result_var.get(), "等待查价")
        self.assertEqual(app.result_state_lbl.cget("text"), "准备就绪")
        self.assertEqual(app.result_label.cget("fg"), wui.TEXT_SOFT)
        self.assertEqual(app.status_label.cget("fg"), wui.GREEN)

        # The header switch is a real keyboard-focusable Tk control.
        self.assertEqual(app.auto_var.get(), True)
        self.assertEqual(str(app.auto_switch.cget("takefocus")), "1")
        self.click(app.auto_switch)
        self.assertFalse(app.auto_var.get())
        self.assertIn("已暂停自动监听", app.status_var.get())
        self.click(app.auto_switch)
        self.assertTrue(app.auto_var.get())

        # Pin is a quiet secondary command; its text changes in place.
        self.click(app.topmost_btn)
        self.assertTrue(app._pinned)
        self.assertEqual(app.topmost_btn._text, "取消置顶")
        self.click(app.topmost_btn)
        self.assertFalse(app._pinned)
        self.assertEqual(app.topmost_btn._text, "窗口置顶")

        # Every command button shares the same filled-blue "重查" style.
        buttons = (app.lookup_btn, app.clear_btn, app.topmost_btn, app.trade_btn,
                   app.scan_start_btn, app.scan_stop_btn)
        for widget in buttons:
            self.assertEqual(widget._kind, "primary")
            self.assertEqual(widget._main_font.cget("weight"), "bold")

        # The auto-craft workflow starts expanded, but every header is a real
        # fold toggle. Collapse/expand adjusts the window height instead of
        # leaving a large invisible gap; opening another section folds this one.
        self.assertTrue(app.craft_content.winfo_ismapped())
        self.assertFalse(app.scan_content.winfo_ismapped())
        self.assertFalse(app.stats_content.winfo_ismapped())
        self.click(app.craft_toggle_btn)
        self.assertEqual(app._expanded_section, None)
        self.assertFalse(app.craft_content.winfo_ismapped())
        self.assertEqual(app.craft_toggle_btn._text, "展开")
        self.assertLess(root.winfo_height(), 660)
        self.click(app.stats_toggle_btn)
        self.assertEqual(app._expanded_section, "stats")
        self.assertTrue(app.stats_content.winfo_ismapped())
        self.assertFalse(app.craft_content.winfo_ismapped())
        self.assertEqual(app.stats_toggle_btn._text, "收起")
        self.click(app.scan_toggle_btn)
        self.assertEqual(app._expanded_section, "scan")
        self.assertTrue(app.scan_content.winfo_ismapped())
        self.assertFalse(app.stats_content.winfo_ismapped())
        self.assertLessEqual(root.winfo_reqheight(), 900)
        self.assertGreaterEqual(app.login_banner_desc.winfo_width(),
                                app.login_banner_desc.winfo_reqwidth())

        # Risk stays explicit and requires an active opt-in; the CTA keeps the uniform blue style.
        self.assertFalse(app.scan_confirm_var.get())
        self.click(app.scan_confirm_cb)
        self.assertTrue(app.scan_confirm_var.get())
        self.assertEqual(app.scan_start_btn._kind, "primary")  # uniform style
        pitch = int(round(float(app.scan_pitch_var.get())))
        x0, y0 = 10, 20
        x_last = round(x0 + 3 * pitch)
        y_first = round(y0 + 2 * pitch)
        y_last_one_row = round(y0 + pitch)
        app._set_scan_point("start", (x0, y0))
        app._set_scan_point("first_end", (x0, y_first))
        app._set_scan_point("last_end", (x_last, y_first))
        root.update()
        self.assertEqual(app.scan_start_var.get(), f"({x0}, {y0})")
        self.assertEqual(app.scan_end_var.get(), f"({x0}, {y_first})")
        self.assertEqual(app.scan_last_end_var.get(), f"({x_last}, {y_first})")
        self.assertEqual(app.scan_shape_var.get(), "将扫 3 列 × 2 行 = 6 格")
        # F7 on the top row shortens ONLY the last column (2 rows in first columns, 1 last).
        app._set_scan_point("last_end", (x_last, y_last_one_row))
        root.update()
        self.assertEqual(app.scan_shape_var.get(),
                         "将扫 3列5格（前2列2行，末列1行）")
        # Regression: this was the longest shape text; the shape label must
        # fit its full request instead of painting underneath Preview.
        self.assertGreaterEqual(app.scan_shape_label.winfo_width(),
                                app.scan_shape_label.winfo_reqwidth())
        self.assertIs(app.preview_btn.master, app.scan_actions)
        self.assertIsNot(app.preview_btn.master, app.scan_shape_label.master)
        app._set_scan_point("last_end", (x_last, y_first))
        root.update()
        self.assertEqual(app.scan_badge._text, "已标定 3/3")
        self.assertEqual(app.scan_badge._kind, "success")
        self.assertEqual(app.scan_start_btn._kind, "primary")

        # The calibration overlay shows the snapped centres; any recapture or
        # hide hides it again, so it can never be confused with result badges.
        app._toggle_scan_preview()
        root.update()
        self.assertIsNotNone(app.scan_preview)
        self.assertEqual(app.preview_btn._text, "隐藏预览")
        self.assertEqual(app.scan_preview.win.attributes("-transparentcolor"),
                         wo.TRANSPARENT_KEY)
        self.assertEqual(len(app.scan_preview.canvas.find_all()), 6 * 3)
        self.assertIn("6 格", app.scan_status_var.get())
        app._toggle_scan_preview()
        root.update()
        self.assertIsNone(app.scan_preview)
        self.assertEqual(app.preview_btn._text, "预览格子")
        app._toggle_scan_preview()
        root.update()
        self.assertIsNotNone(app.scan_preview)
        app._set_scan_point("last_end", (x_last, y_first))
        root.update()
        self.assertIsNone(app.scan_preview)

        # A running scan swaps the primary emphasis to progress/stop, with text feedback too.
        app.scan_active = True
        app.scan_progress_var.set("2/6")
        app.scan_status_var.set("扫描中 2/6：移动鼠标 + Ctrl+Alt+C 复制…")
        app._set_scan_badge("扫描中", "accent")
        app._sync_scan_controls()
        app._sync_progress()
        root.update()
        self.assertEqual(app.scan_start_btn._kind, "primary")
        self.assertEqual(app.scan_start_btn._text, "扫描中…")
        self.assertEqual(app.scan_progress_badge.winfo_manager(), "pack")
        self.assertEqual(app.scan_progress_badge._text, "2/6")
        self.assertLessEqual(
            app.scan_progress_badge.winfo_x() + app.scan_progress_badge.winfo_width(),
            app.preview_btn.winfo_x())
        self.assertEqual(app.scan_status_label.cget("fg"), wui.BLUE)

        app.scan_active = False
        app.scan_progress_var.set("3/6")
        app.scan_status_var.set("扫描完成：6 格中识别 3 张换界石，跳过 3 格。查价会继续排队，价格牌陆续更新。")
        app._set_scan_badge("已完成", "success")
        app._sync_scan_controls()
        app._sync_progress()
        root.update()
        self.assertEqual(app.scan_badge._text, "已完成")
        self.assertEqual(app.scan_progress_badge._kind, "success")
        self.assertEqual(app.scan_status_label.cget("fg"), wui.GREEN)
        self.assertEqual(app.scan_start_btn._kind, "primary")

        # Keyboard Enter on the focused Clear button is wired, and focus stays visible.
        app.clear_btn.focus_force()
        root.update()
        self.assertTrue(app.clear_btn._focused)
        app.clear_btn.event_generate("<KeyPress-Return>")
        root.update()
        self.assertTrue(app.clear_btn._focused)
        self.assertEqual(app.status_var.get(), "已清除全部悬浮标记。")
        self.assertEqual(app.scan_badge._text, "未开始")
        self.assertEqual(app.scan_details.winfo_manager(), "pack")

        # Typed stats populate in place and empty placeholders become primary text.
        stats = wa.parse_waystone_text(
            (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8"))
        app._show_stats(stats)
        self.assertEqual(app.field_vars["tier"].get(), "15")
        self.assertEqual(app.field_vars["mod_count"].get(), "8")
        self.assertEqual(app.field_vars["effectiveness"].get(), "31%")
        self.assertEqual(app.field_vars["pack_size"].get(), "16%")
        self.assertEqual(app.field_vars["rarity"].get(), "38%")
        self.assertEqual(app.field_vars["drop_chance"].get(), "130%")
        self.assertEqual(app.field_vars["monster_rarity"].get(), "23%")
        self.assertEqual(app.metric_value_labels["tier"].cget("fg"), wui.TEXT)

        # Result hero tones: loading blue, success gold, no match blue, error red.
        app.result_var.set("查价中…")
        self.assertEqual(app.result_label.cget("fg"), wui.BLUE)
        self.assertIn("正在查询", app.result_state_lbl.cget("text"))

        app._show_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=27, sample_size=10, median_chaos=13.3,
            min_chaos=8.0, min_label="8 C", listings=[], trade_url="https://example.invalid/",
            median_display="13.3 C", min_display="8 C",
            suggested_chaos=9.5, suggested_display="9.5 C"))
        self.assertEqual(app.result_var.get(), "建议 9 C")
        self.assertEqual(app.result_label.cget("fg"), wui.PRICE_C)
        self.assertEqual(app.result_state_lbl.cget("text"), "建议挂单价 · 低端四分位")
        self.assertIn("最低 8 C", app.result_detail_var.get())
        self.assertIn("中位 13 C", app.result_detail_var.get())
        self.assertIn("共 27 笔", app.result_detail_var.get())

        # Currency units are colour-coded by value: Divine > Chaos > Exalted.
        app._show_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=12, sample_size=10, median_chaos=80.0,
            min_chaos=70.0, min_label="70 C", listings=[], trade_url="https://example.invalid/",
            median_display="8 D", min_display="7 D",
            suggested_chaos=80.0, suggested_display="8 D"))
        self.assertEqual(app.result_var.get(), "建议 8 D")
        self.assertEqual(app.result_label.cget("fg"), wui.PRICE_D)
        self.assertIn("最低 7 D", app.result_detail_var.get())
        app._show_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=12, sample_size=10, median_chaos=0.5,
            min_chaos=0.4, min_label="0.4 C", listings=[], trade_url="https://example.invalid/",
            median_display="0.8 E", min_display="0.6 E",
            suggested_chaos=0.35, suggested_display="0.7 E"))
        self.assertEqual(app.result_var.get(), "建议 0 E")
        self.assertEqual(app.result_label.cget("fg"), wui.PRICE_E)
        self.assertIn("最低 0 E", app.result_detail_var.get())

        app._show_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=0, sample_size=0, median_chaos=None,
            min_chaos=None, min_label=None, listings=[], trade_url=None))
        self.assertEqual(app.result_label.cget("fg"), wui.BLUE)
        self.assertEqual(app.result_state_lbl.cget("text"), "暂无结果")

        app.result_var.set("查价失败")
        app.result_detail_var.set("Trade2 请求超时；" + "很长的错误说明 " * 30)
        root.update()
        self.assertEqual(app.result_label.cget("fg"), wui.RED)
        self.assertEqual(app.result_state_lbl.cget("text"), "查询失败")
        # Wrapped errors must never widen the fixed-width window.
        self.assertLessEqual(root.winfo_width(), 540)

        # The grid badge is transparent, text-only and shows number + small unit.
        marker = wo.CompactMarker(app, (120, 120), stats, 106.0)
        app.scan_markers.append(marker)
        root.update()
        self.assertEqual(marker.win.attributes("-transparentcolor"), wo.TRANSPARENT_KEY)
        self.assertEqual(marker.canvas.cget("bg"), wo.TRANSPARENT_KEY)
        self.assertEqual(marker._text, "…")
        marker.set_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=27, sample_size=10, median_chaos=13.3,
            min_chaos=8.0, min_label="8 C", listings=[], median_display="13.3 C",
            min_display="8 C", suggested_chaos=9.5, suggested_display="9.5 C"))
        root.update()
        self.assertEqual(marker._text, "9")
        self.assertEqual(marker._unit, "C")
        self.assertEqual(marker._fg, wui.PRICE_C)
        # The compact badge also colour-codes D / E (same text, different unit).
        marker.set_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=5, sample_size=5, median_chaos=80.0,
            min_chaos=None, min_label=None, listings=[], median_display="8 D",
            suggested_chaos=70.0, suggested_display="7 D"))
        self.assertEqual((marker._text, marker._unit, marker._fg),
                         ("7", "D", wui.PRICE_D))
        marker.set_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=5, sample_size=5, median_chaos=0.5,
            min_chaos=None, min_label=None, listings=[], median_display="0.8 E",
            suggested_chaos=0.35, suggested_display="0.7 E"))
        self.assertEqual((marker._text, marker._unit, marker._fg),
                         ("0", "E", wui.PRICE_E))
        marker.set_result(wa.PriceLookupResult(
            stats=stats, mode="min", total=27, sample_size=10, median_chaos=13.3,
            min_chaos=8.0, min_label="8 C", listings=[], median_display="13.3 C",
            min_display="8 C", suggested_chaos=9.5, suggested_display="9.5 C"))
        root.update()
        self.assertNotIn("≈", marker._text)
        items = marker.canvas.find_all()
        self.assertGreater(len(items), 2)
        self.assertEqual({marker.canvas.type(item) for item in items}, {"text"})
        self.assertEqual(marker.canvas.itemcget(items[-2], "text"), "9")
        self.assertEqual(marker.canvas.itemcget(items[-1], "text"), "C")
        # Different font sizes must share one baseline (not each own vertical centre).
        main_y = marker.canvas.coords(items[-2])[1]
        unit_y = marker.canvas.coords(items[-1])[1]
        self.assertEqual(main_y + marker._price_font.metrics("ascent"),
                         unit_y + marker._unit_font.metrics("ascent"))
        self.assertGreaterEqual(int(marker._price_font.cget("size")), 11)
        self.assertLessEqual(int(marker.canvas.cget("width")), 60)
        self.assertLessEqual(int(marker.canvas.cget("height")), 26)

        # Ctrl+Alt+C over a scanned cell refreshes THAT compact badge in place.
        self.assertIs(app._compact_marker_at((120, 120)), marker)
        self.assertIsNone(app._compact_marker_at((500, 500)))
        sample_text = (Path(__file__).parent / "sample_waystone_zh_tw.txt").read_text(encoding="utf-8")
        with mock.patch.object(app, "_submit_or_cached") as submit:
            app._start_lookup(sample_text, (140, 140), source="Ctrl+Alt+C")
            submit.assert_called_once()
            self.assertIs(submit.call_args.args[1], marker)
        self.assertEqual(marker._text, "…")  # pending while the cell's value refreshes
        # Outside a scanned cell there is no old-style floating card anymore:
        # the lookup runs for the main window with no marker target.
        with mock.patch.object(app, "_submit_or_cached") as submit:
            app._start_lookup(sample_text, (500, 500), source="Ctrl+C")
            submit.assert_called_once()
            self.assertIsNone(submit.call_args.args[1])
        app.scan_markers.remove(marker)
        marker.destroy()

    def test_t14_t16_maps_are_highlighted_for_stash_rejected_or_candidate(self) -> None:
        root, app = self.root, self.app
        saved_filtered = app.scan_filtered_count
        saved_candidate = app.scan_candidate_count
        saved_marker_count = len(app.scan_markers)
        saved_last_stats = app.last_stats
        saved_pitch = app._craft_pitch

        def labels(overlay: wo.TierHighlightOverlay) -> list[tuple[str, str]]:
            canvas = overlay.canvas
            colors = set(wo.TIER_HIGHLIGHT_COLORS.values())
            return [(str(canvas.itemcget(item, "text")), str(canvas.itemcget(item, "fill")))
                    for item in canvas.find_all()
                    if canvas.type(item) == "text" and canvas.itemcget(item, "fill") in colors]

        try:
            overlay = wo.TierHighlightOverlay(app)
            first, second = (620, 360), (760, 360)
            self.assertTrue(overlay.add(first, 14, 100.0))
            root.update()
            self.assertFalse(overlay.add((800, 500), 15, 100.0))
            self.assertTrue(overlay.add(second, 16, 100.0))
            root.update()
            self.assertEqual(overlay.items, {first: 14, second: 16})
            self.assertEqual(labels(overlay),
                             [("T14", "#4ADFFF"), ("T16", "#FF9F43")])
            canvas_items = overlay.canvas.find_all()
            # Lettering stays transparent/outlined (no filled tag), while each
            # T14/T16 cell also gets a high-contrast coloured border.
            self.assertEqual({overlay.canvas.type(i) for i in canvas_items},
                             {"text", "rectangle"})
            texts = [str(overlay.canvas.itemcget(i, "text")) for i in canvas_items
                     if overlay.canvas.type(i) == "text"]
            self.assertEqual(set(texts), {"T14", "T16"})
            self.assertNotIn("存仓", " ".join(texts))
            # Each label has an 8-way dark outline behind the coloured fill.
            rectangles = [i for i in canvas_items if overlay.canvas.type(i) == "rectangle"]
            self.assertEqual(len(rectangles), 4)
            self.assertEqual(len(canvas_items), 22)
            self.assertEqual(
                [overlay.canvas.itemcget(i, "outline") for i in rectangles],
                ["#071018", "#4ADFFF", "#071018", "#FF9F43"])
            self.assertTrue(all(overlay.canvas.itemcget(i, "fill") == ""
                                for i in rectangles))  # border only, no filled tag
            self.assertEqual(sum(overlay.canvas.itemcget(i, "fill") == wui.BG
                                 for i in canvas_items if overlay.canvas.type(i) == "text"), 16)
            self.assertEqual(overlay._font.cget("family"), wui.FONT_DISPLAY)
            self.assertEqual(int(overlay._font.cget("size")), 12)
            self.assertEqual(overlay.win.attributes("-transparentcolor"),
                             wo.TRANSPARENT_KEY)
            self.assertEqual(overlay.canvas.cget("bg"), wo.TRANSPARENT_KEY)
            self.assertTrue(overlay.win.attributes("-topmost"))
            self.assertEqual(wo.TIER_HIGHLIGHT_COLORS[14], "#4ADFFF")
            self.assertEqual(wo.TIER_HIGHLIGHT_COLORS[16], "#FF9F43")
            # One click-through window covers both cells (not one window per cell).
            self.assertEqual(len(overlay.items), 2)
            self.assertEqual(overlay.win.winfo_reqwidth(), overlay.canvas.winfo_reqwidth())
            overlay.destroy()
            self.assertFalse(overlay.alive)

            # T14 is rejected locally but still highlighted; T16 is now a
            # direct v2.2 candidate and keeps the same stash marking.
            app._craft_pitch = 100.0
            for tier, index, cell in ((14, 0, (420, 300)), (16, 1, (540, 300))):
                stats = wa.WaystoneStats(
                    tier=tier, mod_count=6, pack_size=None,
                    monster_effectiveness=None, item_rarity=None,
                    drop_chance=None, monster_rarity=None,
                    mod_count_is_exact=True, rarity="rare", corrupted=True)
                if tier == 14:
                    with mock.patch.object(app.history, "record_prefiltered") as recorded:
                        self.assertFalse(app._prefilter_decision(stats).candidate)
                        app._queue_crafted_price(wc.CraftEvent(
                            "price", index=index, total=2, stats=stats, cell=cell))
                        recorded.assert_called_once()
                else:
                    with mock.patch.object(app.history, "record_prefiltered") as recorded, \
                            mock.patch.object(app, "_submit_or_cached",
                                              return_value=("queued", 7777)) as submitted:
                        self.assertTrue(app._prefilter_decision(stats).candidate)
                        app._queue_crafted_price(wc.CraftEvent(
                            "price", index=index, total=2, stats=stats, cell=cell))
                        recorded.assert_not_called()
                        submitted.assert_called_once()
                root.update()
                self.assertIsNotNone(app.tier_highlight)
                self.assertIn(cell, app.tier_highlight.items)
            self.assertEqual(app.tier_highlight.items,
                             {(420, 300): 14, (540, 300): 16})
            self.assertEqual(app.scan_filtered_count, saved_filtered + 1)
            self.assertEqual(app.scan_candidate_count, saved_candidate + 1)
            self.assertEqual(labels(app.tier_highlight),
                             [("T14", "#4ADFFF"), ("T16", "#FF9F43")])
            # A T15 map keeps its normal prefilter/candidate-only behaviour.
            app._highlight_stash_tier(
                wa.WaystoneStats(tier=15, mod_count=6, pack_size=None,
                                 monster_effectiveness=None, item_rarity=None,
                                 drop_chance=None, monster_rarity=None,
                                 mod_count_is_exact=True, rarity="rare"),
                (660, 300), 100.0)
            self.assertNotIn((660, 300), app.tier_highlight.items)
        finally:
            app._clear_tier_highlights()
            for marker in list(app.scan_markers[saved_marker_count:]):
                marker.destroy()
            del app.scan_markers[saved_marker_count:]
            app.scan_filtered_count = saved_filtered
            app.scan_candidate_count = saved_candidate
            app.last_stats = saved_last_stats
            app._craft_pitch = saved_pitch
            root.update()
            self.assertIsNone(app.tier_highlight)

    def test_exact_seven_and_eight_mod_maps_get_non_overlapping_corner_markers(self) -> None:
        root, app = self.root, self.app
        saved_pitch = app._craft_pitch
        low = dict(
            pack_size=10, monster_effectiveness=13, item_rarity=25,
            drop_chance=110, monster_rarity=18, mod_count_is_exact=True,
            rarity="rare")

        def bbox_in_screen(canvas: tk.Canvas, item: int) -> tuple[int, int, int, int]:
            x1, y1, x2, y2 = canvas.bbox(item)
            win = canvas.winfo_toplevel()
            return (x1 + win.winfo_rootx(), y1 + win.winfo_rooty(),
                    x2 + win.winfo_rootx(), y2 + win.winfo_rooty())

        def intersects(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
            return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])

        try:
            app._clear_tier_highlights()
            app._craft_pitch = 100.0
            eight = wa.WaystoneStats(tier=16, mod_count=8, **low)
            seven = wa.WaystoneStats(tier=15, mod_count=7, **low)
            self.assertTrue(app._prefilter_decision(eight).candidate)
            self.assertIn("8词全收", app._prefilter_decision(eight).rule_reasons)
            self.assertFalse(app._prefilter_decision(seven).candidate)
            first, second = (620, 360), (760, 360)
            app._highlight_stash_tier(eight, first, 100.0)
            app._highlight_stash_tier(seven, second, 100.0)
            root.update()
            overlay = app.mod_count_overlay
            tier_overlay = app.tier_highlight
            self.assertIsNotNone(overlay)
            self.assertIsNotNone(tier_overlay)
            # T14/T16 overlays keep their own data and rendering conventions.
            self.assertEqual(tier_overlay.items, {first: 16})
            self.assertEqual(overlay.items, {first: 8, second: 7})
            canvas = overlay.canvas
            self.assertEqual({canvas.type(i) for i in canvas.find_all()}, {"text"})
            main_items = [i for i in canvas.find_all()
                          if canvas.itemcget(i, "fill") == wo.MOD_COUNT_MARKER_COLOR]
            self.assertEqual({canvas.itemcget(i, "text") for i in main_items}, {"8词", "7词"})
            # One coloured caption + eight dark outline copies per map.
            self.assertEqual(len(canvas.find_all()), 18)
            self.assertEqual(sum(canvas.itemcget(i, "fill") == wui.BG
                                 for i in canvas.find_all()), 16)
            self.assertEqual(overlay._font.cget("family"), wui.FONT_UI)
            self.assertEqual(int(overlay._font.cget("size")), 10)
            self.assertEqual(overlay.win.attributes("-transparentcolor"),
                             wo.TRANSPARENT_KEY)
            self.assertTrue(overlay.win.attributes("-topmost"))
            # Caption is in the top-right quadrant of its own cell (right of
            # the centred T label and above the lower-centre price badge).
            by_text = {canvas.itemcget(i, "text"): bbox_in_screen(canvas, i) for i in main_items}
            for text, cx, cy in (("8词", *first), ("7词", *second)):
                x1, y1, x2, y2 = by_text[text]
                self.assertGreater((x1 + x2) / 2, cx)
                self.assertLess((y1 + y2) / 2, cy)
                self.assertLessEqual(x2, cx + 100 * 0.48)
                self.assertGreaterEqual(x1, cx)
                self.assertLess(y2, cy - 5)
            self.assertFalse(intersects(by_text["8词"], by_text["7词"]))
            # On a T16 8-mod map both marks coexist.  The lavender caption
            # does not intersect the orange T16 glyph box.
            colors = set(wo.TIER_HIGHLIGHT_COLORS.values())
            t_main = [i for i in tier_overlay.canvas.find_all()
                      if tier_overlay.canvas.type(i) == "text"
                      and tier_overlay.canvas.itemcget(i, "fill") in colors]
            self.assertEqual([tier_overlay.canvas.itemcget(i, "text") for i in t_main], ["T16"])
            self.assertFalse(intersects(by_text["8词"], bbox_in_screen(tier_overlay.canvas, t_main[0])))

            # A guessed count is not a definite 7/8-mod map: no marker.
            estimated = wa.WaystoneStats(tier=15, mod_count=8, **{
                **low, "mod_count_is_exact": False})
            before = dict(overlay.items)
            app._highlight_stash_tier(estimated, (900, 360), 100.0)
            root.update()
            self.assertEqual(app.mod_count_overlay.items, before)
            self.assertNotIn((900, 360), app.mod_count_overlay.items)

            app._clear_tier_highlights()
            self.assertIsNone(app.mod_count_overlay)
            self.assertIsNone(app.tier_highlight)
        finally:
            app._clear_tier_highlights()
            app._craft_pitch = saved_pitch
            root.update()


if __name__ == "__main__":
    unittest.main()
