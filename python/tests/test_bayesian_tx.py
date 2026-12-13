"""Deterministic unit and CLI smoke tests. No market downloads needed."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import pandas as pd

from fa.bayesian_tx import Costs, Posterior, evaluate, load_bars, opportunities, walk_forward


def fixture():
    parts = []
    for i, day in enumerate(pd.date_range("2026-11-09", periods=4)):
        for start in [day - pd.Timedelta(minutes=40), day + pd.Timedelta(hours=8, minutes=45)]:
            ts = pd.date_range(start, periods=90, freq="min").asi8 // 10**9
            price = 40000 + 4 * (np.arange(90) % 11) + i
            parts.append(pd.DataFrame(dict(trade_date=int(day.strftime("%Y%m%d")), ts=ts,
                                           prod="TX", leg=0, exp=202611, open=price,
                                           close=price + 1, lots=1)))
    return pd.concat(parts, ignore_index=True)


class BayesianTX(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "bars.csv"
        self.raw = fixture()
        self.raw.to_csv(self.path, index=False)
        self.bars, self.first, self.reserve = load_bars(self.path, 1, 1, None)

    def test_posterior_and_expected_points(self):
        model = Posterior()
        self.assertEqual(model.probability, 0.5)
        model.update(np.array([2, 6]))
        self.assertEqual(model.expected_points, 0)
        model.update(np.array([0, -1, -2]))
        self.assertAlmostEqual(model.probability, 3 / 7)
        self.assertAlmostEqual(model.expected_points, 3 / 7 * 4 - 4 / 7)

    def test_clock_and_overnight_partition(self):
        self.assertEqual(self.reserve, [20261112])
        self.assertEqual(self.first, 20261110)
        self.assertEqual(self.bars.trade_date.max(), 20261111)
        rows = opportunities(self.bars, 5)
        self.assertTrue((rows.entry_ts - rows.signal_ts == 60).all())
        self.assertTrue((rows.exit_ts - rows.entry_ts == 300).all())
        self.assertTrue((rows.entry_ts.iloc[1:].to_numpy() > rows.exit_ts.iloc[:-1].to_numpy()).all())
        night = rows.query("session == 'night' and trade_date == 20261109")
        midnight = pd.Timestamp("2026-11-09").value // 10**9
        self.assertTrue(((night.signal_ts < midnight) & (night.exit_ts > midnight)).any())
        day = rows.query("session == 'day'").iloc[0]
        self.assertEqual(day.entry, 40024)
        self.assertEqual(day.exit, 40000)

    def test_unobserved_target_and_feature_gap(self):
        bars = self.bars[self.bars.session == "day"].reset_index(drop=True)
        ts = bars.ts.iloc[4] + 60
        for edited in (bars.drop(index=8), bars.assign(exp=bars.exp.mask(bars.index >= 8, 202612))):
            rows = opportunities(edited, 5)
            self.assertTrue(rows[rows.signal_ts == ts].move.isna().all())
            self.assertNotIn(ts + 360, rows.signal_ts.to_list())
        self.assertNotIn(ts, opportunities(bars.drop(index=1), 5).signal_ts.to_list())

    def test_future_outcomes_do_not_change_decisions(self):
        rows = opportunities(self.bars, 1)
        costs = Costs(0, 0, 0, 0)
        earlier = walk_forward(rows, self.first, costs)
        rows.loc[rows.trade_date == self.first, ["move", "entry", "exit"]] = [900, 50000, 50900]
        changed = walk_forward(rows, self.first, costs)
        cols = ["p_up", "base", "support", "side", "ev_points"]
        same = earlier.trade_date.eq(self.first)
        pd.testing.assert_frame_equal(earlier.loc[same, cols], changed.loc[same, cols])
        self.assertTrue((earlier.loc[~same, "base"] != changed.loc[~same, "base"]).any())

    def test_costs_and_stressed_orders(self):
        costs = Costs()
        self.assertAlmostEqual(costs.points(41500, 41500), 9.11)
        with self.assertRaises(ValueError):
            Costs(slippage=-1)
        rows = opportunities(self.bars, 1)
        rows["state"] = 1
        rows["move"] = np.where(np.arange(len(rows)) % 5 == 0, -5, 50)
        rows["exit"] = rows.entry + rows.move
        pred = walk_forward(rows, self.first, costs)
        observed = pred.dropna(subset=["move"])
        self.assertTrue(observed.side.eq(1).all())
        np.testing.assert_allclose(observed.net - observed.stress,
                                   costs.points(observed.entry, observed.exit))
        summary, calibration = evaluate(pred.assign(minutes=1))
        self.assertEqual(summary.n.sum(), len(observed))
        for row in summary.itertuples():
            daily = observed[observed.session == row.session].groupby("trade_date").stress.sum()
            self.assertAlmostEqual(row.stress_ex_best_day, daily.sum() - daily.max())
        self.assertEqual(calibration.n.sum(), 2 * len(observed))

    def test_duplicate_and_short_inputs_rejected(self):
        with self.assertRaisesRegex(ValueError, "not enough"):
            load_bars(self.path, 2, 1, 20261111)
        pd.concat([self.raw, self.raw.iloc[:1]]).to_csv(self.path, index=False)
        with self.assertRaisesRegex(ValueError, "unique"):
            load_bars(self.path, 1, 1, None)

    def test_date_bounds_and_reserved_outcomes_are_not_used(self):
        # Even malformed target prices in reserved or out-of-sample files cannot tune the fit.
        self.raw.loc[self.raw.trade_date.isin([20261109, 20261112]), "close"] = -1
        self.raw.to_csv(self.path, index=False)
        bars, first, reserve = load_bars(self.path, 1, 1, 20261112, start=20261110)
        self.assertEqual(set(bars.trade_date), {20261110, 20261111})
        self.assertEqual((first, reserve), (20261111, [20261112]))

    def test_cli(self):
        output = self.path.parent / "results"
        subprocess.run([sys.executable, "-m", "fa.bayesian_tx", "--bars", str(self.path),
                        "--train-days", "1", "--reserve-days", "1", "--out", str(output)],
                       cwd=Path(__file__).resolve().parents[1], capture_output=True, check=True)
        summary = pd.read_csv(output / "summary.csv")
        self.assertEqual(len(summary), 8)
        self.assertEqual(set(summary.minutes), {1, 5, 15, 30})
        preds = pd.read_csv(output / "predictions.csv")
        self.assertEqual(set(preds.trade_date), {20261110, 20261111})
        self.assertTrue((output / "calibration.csv").exists())


if __name__ == "__main__":
    unittest.main()
