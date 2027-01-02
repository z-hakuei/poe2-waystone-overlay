"""Pure checks for auto-craft pack profit and historical 60-map statistics."""
from __future__ import annotations

import datetime
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import waystone_profit as wprofit  # noqa: E402


class ProfitStatisticsTests(unittest.TestCase):
    RATES = {"chaos": 1.0, "alch": 0.1, "exalted": 0.2, "vaal": 0.3}

    def test_orb_costs_and_conservative_pack_net(self) -> None:
        costs = wprofit.orb_costs_chaos(self.RATES)
        self.assertEqual(costs, {"alchemy": 0.1, "exalt": 0.2, "vaal": 0.3})
        run = {
            "outcome": "finished", "crafted": 3,
            "actions": {"alchemy": 1, "exalt": 2, "vaal": 1},
            "maps": [
                {"index": 0, "status": "ok", "price_chaos": 10.0},
                {"index": 1, "status": "ok", "price_chaos": 20.0},
                {"index": 2, "status": "prefiltered", "price_chaos": None},
            ],
        }
        summary = wprofit.summarize_run(run, costs)
        self.assertEqual((summary.crafted, summary.priced, summary.unpriced), (3, 2, 1))
        self.assertAlmostEqual(summary.revenue_chaos, 30.0)
        self.assertAlmostEqual(summary.cost_chaos or 0, 0.8)
        self.assertAlmostEqual(summary.net_chaos or 0, 29.2)
        gross_only = wprofit.summarize_run(run, None)
        self.assertIsNone(gross_only.cost_chaos)
        self.assertIsNone(gross_only.net_chaos)
        self.assertIsNone(wprofit.orb_costs_chaos({"chaos": 1.0, "alch": 0.1}))

    def test_history_average_includes_completed_maps_from_stopped_and_error_runs(self) -> None:
        finished = {
            "outcome": "finished", "crafted": 2,
            "actions": {"alchemy": 1, "exalt": 1, "vaal": 1},
            "maps": [{"index": 0, "status": "ok", "price_chaos": 5.0},
                     {"index": 1, "status": "ok", "price_chaos": 5.0}],
        }
        stopped = {
            "outcome": "stopped", "crafted": 3,
            "actions": {"alchemy": 1, "exalt": 2, "vaal": 1},
            "maps": [{"index": i, "status": "ok", "price_chaos": 10.0} for i in range(3)],
        }
        errored = {
            "outcome": "error", "crafted": 1, "actions": {},
            "maps": [{"index": 0, "status": "ok", "price_chaos": 10.0}],
        }
        running = {
            "outcome": "running", "crafted": 99,
            "actions": {}, "maps": [{"index": i, "status": "ok", "price_chaos": 9999.0}
                                     for i in range(99)],
        }
        no_completed = {
            "outcome": "stopped", "crafted": 0,
            "actions": {"alchemy": 1, "exalt": 0, "vaal": 0}, "maps": [],
        }
        costs = wprofit.orb_costs_chaos(self.RATES)
        hist = wprofit.summarize_history([finished, stopped, errored, running, no_completed], costs)
        self.assertEqual((hist.runs, hist.maps, hist.priced), (3, 6, 6))
        self.assertEqual((hist.finished_runs, hist.stopped_runs, hist.error_runs), (1, 1, 1))
        # Completed maps: finished 2 + manually stopped 3 + error-aborted 1.
        # Revenue 10 + 30 + 10 = 50; orb costs .6 + .8 + 0 = 1.4.
        self.assertAlmostEqual(hist.revenue_chaos, 50.0)
        self.assertAlmostEqual(hist.cost_chaos or 0, 1.4)
        self.assertAlmostEqual(hist.net_chaos or 0, 48.6)
        self.assertAlmostEqual(hist.average_per_60_chaos or 0, 486.0)
        self.assertAlmostEqual(hist.average_gross_per_60_chaos, 500.0)

    def test_default_tier_rules_apply_only_to_prefiltered_and_are_configurable(self) -> None:
        costs = wprofit.orb_costs_chaos({"chaos": 1.0, "alch": 0.1,
                                         "exalted": 0.2, "vaal": 0.3})
        rules = wprofit.default_fallback_rules()
        self.assertEqual(wprofit.tier_fallback_chaos(14, 12.0, rules), 0.0)
        self.assertAlmostEqual(wprofit.tier_fallback_chaos(15, 12.0, rules), 0.4)
        self.assertAlmostEqual(wprofit.tier_fallback_chaos(16, 12.0, rules), 2.0)
        self.assertIsNone(wprofit.tier_fallback_chaos(13, 12.0, rules))
        run = {"outcome": "finished", "crafted": 4,
               "actions": {"alchemy": 0, "exalt": 0, "vaal": 0},
               "maps": [
                   {"index": 0, "status": "ok", "price_chaos": 10.0},
                   {"index": 1, "status": "prefiltered", "price_chaos": None, "tier": 14},
                   {"index": 2, "status": "prefiltered", "price_chaos": None, "tier": 15},
                   {"index": 3, "status": "prefiltered", "price_chaos": None, "tier": 16},
               ]}
        summary = wprofit.summarize_run(run, costs, 12.0, rules)
        self.assertEqual((summary.trade2_priced, summary.rule_valued, summary.rule_zero,
                          summary.unpriced), (1, 2, 1, 0))
        self.assertEqual(summary.rule_tiers, ((14, 1), (15, 1), (16, 1)))
        self.assertAlmostEqual(summary.rule_value_chaos, 2.4)
        self.assertAlmostEqual(summary.revenue_chaos, 12.4)

        custom = wprofit.default_fallback_rules()
        custom["14"]["amount"] = 1.0
        custom["15"] = {"amount": 3.0, "unit": "D", "per_maps": 60}
        custom["16"]["amount"] = 4.0
        changed = wprofit.summarize_run(run, costs, 12.0, custom)
        self.assertEqual((changed.trade2_priced, changed.rule_valued,
                          changed.rule_zero), (1, 3, 0))
        self.assertAlmostEqual(changed.rule_value_chaos, 5.6)
        self.assertAlmostEqual(changed.revenue_chaos, 15.6)
        # Per-pack map purchase cost is allocated by crafted maps / 60.
        acquisition = {"amount": 5.0, "unit": "D"}
        with_acq = wprofit.summarize_run(run, costs, 12.0, custom, acquisition)
        self.assertAlmostEqual(with_acq.orb_cost_chaos or 0, 0.0)
        self.assertAlmostEqual(with_acq.acquisition_cost_chaos or 0, 4.0)
        self.assertAlmostEqual(with_acq.cost_chaos or 0, 4.0)
        self.assertAlmostEqual(with_acq.net_chaos or 0, 11.6)
        self.assertAlmostEqual(
            wprofit.acquisition_cost_chaos(60, acquisition, 12.0) or 0, 60.0)
        self.assertIsNone(wprofit.normalize_acquisition_cost(
            {"amount": -1, "unit": "C"}))
        bad = wprofit.default_fallback_rules()
        bad["15"]["per_maps"] = 0
        self.assertIsNone(wprofit.normalize_fallback_rules(bad))

    def test_editable_rules_roundtrip_and_old_ledger_tier_migration(self) -> None:
        path = Path(__file__).parent / "_profit_rules_roundtrip_test.json"
        try:
            path.unlink(missing_ok=True)
            ledger = wprofit.ProfitLedger(path)
            ledger.fallback_rules = wprofit.default_fallback_rules()
            ledger.fallback_rules["15"] = {"amount": 3.0, "unit": "D", "per_maps": 60}
            self.assertTrue(ledger.save())
            loaded = wprofit.ProfitLedger(path)
            self.assertTrue(loaded.load())
            self.assertEqual(loaded.fallback_rules["15"],
                             {"amount": 3.0, "unit": "D", "per_maps": 60})
            ledger.acquisition_cost = {"amount": 120.0, "unit": "C"}
            self.assertTrue(ledger.save())
            loaded2 = wprofit.ProfitLedger(path)
            self.assertTrue(loaded2.load())
            self.assertEqual(loaded2.acquisition_cost,
                             {"amount": 120.0, "unit": "C"})
            # A profit.json written by the previous build stored default T15
            # as 120 maps without a rules_version.  It migrates once to 60.
            legacy = json.loads(path.read_text(encoding="utf-8"))
            legacy["fallback_rules"]["15"] = {"amount": 2.0, "unit": "D", "per_maps": 120}
            legacy.pop("rules_version", None)
            path.write_text(json.dumps(legacy), encoding="utf-8")
            migrated = wprofit.ProfitLedger(path)
            self.assertTrue(migrated.load())
            self.assertEqual(migrated.fallback_rules["15"]["per_maps"], 60)
            runs = [{"started_at": "2027-01-02T13:00:00+08:00", "maps": [
                {"index": 0, "status": "prefiltered", "price_chaos": None}]}]
            records = [{"observed_at": "2027-01-02T13:00:05+08:00",
                        "source": "制图第 1 格", "item": {"tier": 15}}]
            self.assertEqual(wprofit.fill_missing_tiers(runs, records), 1)
            self.assertEqual(runs[0]["maps"][0]["tier"], 15)
        finally:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)

    def test_ledger_roundtrip_and_pending_result_saved_after_finish(self) -> None:
        path = Path(__file__).parent / "_profit_roundtrip_test.json"
        try:
            path.unlink(missing_ok=True)
            ledger = wprofit.ProfitLedger(path)
            run = ledger.begin_run()
            ledger.action(run, "alchemy")
            ledger.action(run, "vaal")
            ledger.set_map(run, 0, "pending")
            run["crafted"] = 1
            self.assertTrue(ledger.finish_run(
                run, outcome="finished", identified=1, crafted=1,
                actions={"alchemy": 1, "exalt": 0, "vaal": 1}))
            loaded = wprofit.ProfitLedger(path)
            self.assertTrue(loaded.load())
            self.assertEqual(loaded.runs[0]["outcome"], "finished")
            # A lookup may return after the mouse worker finished the pack.
            saved = loaded.runs[0]
            loaded.set_map(saved, 0, "ok", 3.25)
            self.assertTrue(path.read_text(encoding="utf-8").find("3.25") >= 0)
            self.assertEqual(
                wprofit.summarize_run(saved, wprofit.orb_costs_chaos(self.RATES)).priced, 1)
        finally:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".tmp").unlink(missing_ok=True)

    def test_bootstrap_ended_packs_from_logs_and_history(self) -> None:
        text = "\n".join([
            "2027-01-02 13:00:00 craft start cells=2 pitch=100",
            "2027-01-02 13:00:01 craft map done cell=1",
            "2027-01-02 13:00:02 craft map done cell=2",
            "2027-01-02 13:00:03 craft done outcome=finished identified=2 crafted=2 actions={'alchemy': 2, 'exalt': 1, 'vaal': 2} candidates=1 filtered=1",
            "2027-01-02 13:10:00 craft start cells=1 pitch=100",
            "2027-01-02 13:10:01 craft map done cell=1",
            "2027-01-02 13:10:03 craft done outcome=finished identified=1 crafted=1 actions={'alchemy': 1, 'exalt': 0, 'vaal': 1}",
            "2027-01-02 13:20:00 craft start cells=1 pitch=100",
            "2027-01-02 13:20:01 craft done outcome=stopped identified=0 crafted=0 actions={'alchemy': 0, 'exalt': 0, 'vaal': 0}",
            "2027-01-02 13:30:00 craft start cells=2 pitch=100",
            "2027-01-02 13:30:01 craft map done cell=1",
            "2027-01-02 13:30:02 craft map done cell=2",
            "2027-01-02 13:30:04 craft done outcome=stopped identified=2 crafted=2 actions={'alchemy': 1, 'exalt': 0, 'vaal': 1}",
        ])
        local = datetime.datetime(2027, 1, 2, 13, 0, 30).astimezone()
        history = [
            {"observed_at": local.isoformat(), "status": "ok", "source": "制图第 1 格",
             "price": {"suggested_chaos": 6.5}},
            {"observed_at": local.isoformat(), "status": "prefiltered", "source": "制图第 2 格"},
            {"observed_at": (local + datetime.timedelta(minutes=10, seconds=5)).isoformat(),
             "status": "ok", "source": "制图第 1 格", "price": {"suggested_chaos": 2.0}},
            {"observed_at": (local + datetime.timedelta(minutes=30, seconds=2)).isoformat(),
             "status": "ok", "source": "制图第 2 格", "price": {"suggested_chaos": 4.0}},
        ]
        seeded = wprofit.bootstrap_from_logs(history, text)
        self.assertEqual(len(seeded), 3)
        self.assertEqual([run["crafted"] for run in seeded], [2, 1, 2])
        self.assertEqual([run["outcome"] for run in seeded], ["finished", "finished", "stopped"])
        self.assertEqual(seeded[0]["actions"], {"alchemy": 2, "exalt": 1, "vaal": 2})
        self.assertEqual([m["price_chaos"] for m in seeded[0]["maps"]], [6.5, None])
        self.assertEqual(seeded[1]["maps"][0]["price_chaos"], 2.0)
        self.assertEqual(seeded[2]["maps"][1]["price_chaos"], 4.0)
        hist = wprofit.summarize_history(seeded, wprofit.orb_costs_chaos(self.RATES))
        # Two seeded rounds have completed maps with no usable valuation
        # (unpriced prefiltered map without tier / missing lookup record).
        # They are excluded as incomplete rather than counted as zero-sale
        # maps; only the fully valued single-map round remains.
        self.assertEqual((hist.runs, hist.maps, hist.priced), (1, 1, 1))
        self.assertEqual((hist.excluded_runs, hist.excluded_maps,
                          hist.excluded_unresolved), (2, 4, 2))
        self.assertAlmostEqual(hist.revenue_chaos, 2.0)
        self.assertAlmostEqual(hist.average_per_60_chaos or 0, 96.0)

    def test_history_excludes_quota_or_pending_lookup_rounds(self) -> None:
        costs = wprofit.orb_costs_chaos(self.RATES)
        rules = wprofit.default_fallback_rules()
        complete = {
            "outcome": "finished", "crafted": 2,
            "actions": {"alchemy": 1, "exalt": 1, "vaal": 1},
            "maps": [{"index": 0, "status": "ok", "price_chaos": 10.0},
                     {"index": 1, "status": "prefiltered", "price_chaos": None,
                      "tier": 16}],
        }
        quota_failed = {
            "outcome": "finished", "crafted": 3,
            "actions": {"alchemy": 1, "exalt": 1, "vaal": 2},
            "maps": [{"index": 0, "status": "ok", "price_chaos": 30.0},
                     {"index": 1, "status": "error", "price_chaos": None},
                     {"index": 2, "status": "error", "price_chaos": None}],
        }
        still_pending = {
            "outcome": "finished", "crafted": 2,
            "actions": {"alchemy": 1, "exalt": 0, "vaal": 1},
            "maps": [{"index": 0, "status": "ok", "price_chaos": 100.0},
                     {"index": 1, "status": "pending", "price_chaos": None}],
        }
        # An error-aborted round remains eligible when every completed map
        # has a value; the outcome name alone is not a reason to drop it.
        stopped_complete = {
            "outcome": "stopped", "crafted": 1, "actions": {"vaal": 1},
            "maps": [{"index": 0, "status": "prefiltered", "price_chaos": None,
                      "tier": 14}],
        }
        quota_summary = wprofit.summarize_run(quota_failed, costs, 12.0, rules)
        self.assertEqual((quota_summary.trade2_priced, quota_summary.rule_valued,
                          quota_summary.unresolved), (1, 0, 2))
        self.assertFalse(quota_summary.complete)
        pending_summary = wprofit.summarize_run(still_pending, costs, 12.0, rules)
        self.assertFalse(pending_summary.complete)
        hist = wprofit.summarize_history(
            [complete, quota_failed, still_pending, stopped_complete], costs, 12.0, rules)
        self.assertEqual((hist.runs, hist.maps, hist.priced), (2, 3, 2))
        self.assertEqual((hist.excluded_runs, hist.excluded_maps,
                          hist.excluded_unresolved), (2, 5, 3))
        self.assertEqual((hist.finished_runs, hist.stopped_runs, hist.error_runs),
                         (1, 1, 0))
        # Only complete rounds: 10 + 2 = 12 revenue. Costs: finished round
        # .1+.2+.3=.6 plus the stopped complete round's one Vaal .3 => .9.
        self.assertAlmostEqual(hist.revenue_chaos, 12.0)
        self.assertAlmostEqual(hist.cost_chaos or 0, 0.9)
        self.assertAlmostEqual(hist.net_chaos or 0, 11.1)
        self.assertAlmostEqual(hist.average_per_60_chaos or 0, 222.0)


if __name__ == "__main__":
    unittest.main()
