"""Offline H5: TX conditional sign probabilities and a one-lot cost diagnostic.

Usage from python/: python -m fa.bayesian_tx --help
Inputs are fa-backtest bars (60 seconds). No broker, network or order routing.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
HORIZONS = (1, 5, 15, 30)
MULTIPLIER = 200.0  # crates/fa-core/src/instrument.rs


@dataclass(frozen=True)
class Costs:
    # NTD per contract per side; spread/slippage in points per side.
    commission: float = 45.0
    tax: float = 0.00002
    half_spread: float = 2.5
    slippage: float = 1.0

    def __post_init__(self):
        if not all(np.isfinite(v) and v >= 0 for v in vars(self).values()):
            raise ValueError("cost inputs must be finite and nonnegative")

    def points(self, entry, exit_price):
        # For equal adverse friction on each side the adjustments cancel in the tax sum.
        return (2 * (self.commission / MULTIPLIER + self.half_spread + self.slippage)
                + self.tax * (entry + exit_price))


@dataclass
class Posterior:
    """Beta(1,1) prior + Bernoulli observations; ties count as not up."""
    up: int = 0
    other: int = 0
    gains: float = 0.0
    losses: float = 0.0

    def update(self, observed):
        positive = observed > 0
        self.up += int(positive.sum())
        self.other += len(observed) - int(positive.sum())
        self.gains += observed[positive].sum()
        self.losses -= observed[~positive].sum()

    @property
    def probability(self):
        # Normalize log posterior-predictive masses, not a product of related features.
        a, b = np.log1p(self.up), np.log1p(self.other)
        return np.exp(a - np.logaddexp(a, b))

    @property
    def expected_points(self):
        if not self.up or not self.other:
            return 0.0  # abstain until both conditional payoffs have been observed
        p = self.probability
        return p * self.gains / self.up - (1 - p) * self.losses / self.other


def load_bars(path: Path, train_days: int, reserve_days: int, through: int | None,
              start: int | None = None):
    cols = ["trade_date", "ts", "prod", "leg", "exp", "open", "close", "lots"]
    bars = pd.read_csv(path, usecols=cols)
    bars = bars.loc[bars["prod"].eq("TX") & bars.leg.eq(0)].copy()
    if start is not None:
        bars = bars[bars.trade_date >= start]
    if through is not None:
        bars = bars[bars.trade_date <= through]
    if train_days < 1 or reserve_days < 1 or bars.trade_date.isna().any():
        raise ValueError("require valid trade dates and positive train/reserve days")
    dates = sorted(bars.trade_date.unique())
    if len(dates) <= train_days + reserve_days:
        raise ValueError("not enough TX trading dates for warm-up, validation and reserve")
    # Reserve whole exchange trade dates, including the preceding night. Never score them.
    reserved = dates[-reserve_days:]
    bars = bars[bars.trade_date < reserved[0]].sort_values("ts").reset_index(drop=True)
    if not np.isfinite(bars.drop(columns="prod").to_numpy()).all():
        raise ValueError("missing or non-finite TX fields")
    if (bars.ts.duplicated().any() or (bars.ts % 60 != 0).any()
            or not bars.trade_date.is_monotonic_increasing
            or (bars[["open", "close", "lots"]] <= 0).any().any()):
        raise ValueError("expected unique TX minute bars, ordered trade dates and positive prices/lots")
    pd.to_datetime(bars.exp.astype(str), format="%Y%m")
    trade_day = pd.to_datetime(bars.trade_date.astype(str), format="%Y%m%d")
    # Rust stores Taiwan wall time as epoch seconds (not UTC). Never regroup by civil date.
    local = pd.to_datetime(bars.ts, unit="s")
    minute = local.dt.hour * 60 + local.dt.minute
    day = minute.between(525, 825)
    if ((~day & minute.between(301, 899)).any()
            or (day & local.dt.normalize().ne(trade_day)).any()
            or (local.dt.normalize() > trade_day).any()):
        raise ValueError("invalid Taiwan-local session times or trade dates")
    bars["session"] = np.where(day, "day", "night")
    bars["elapsed"] = np.where(day, minute - 525, (minute - 900) % 1440)
    return bars, dates[train_days], reserved


def opportunities(bars: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """Schedule using only the clock and five completed bars; keep missing outcomes visible."""
    # Conservative cutoff before 13:30 even on non-expiry days, and before 05:00 at night.
    elapsed = bars.elapsed
    minutes = np.where(bars.session.eq("day"), 285, 840)
    scheduled = ((elapsed >= 4) & ((elapsed - 4) % (horizon + 1) == 0)
                 & (elapsed + 2 + horizon < minutes))
    # Five contiguous feature bars; never bridge a gap, session, date or roll.
    keys = ["trade_date", "session", "exp"]
    run = (bars.ts.diff().ne(60) | bars[keys].ne(bars[keys].shift()).any(axis=1)).cumsum()
    valid = scheduled & run.eq(run.shift(4))
    out = bars.loc[valid, keys + ["ts", "close"]].copy()
    out["state"] = np.sign(out.close - bars.open.shift(4)[valid]).astype(int)
    # Decision at end of t; wait one full minute, then model entry and exit at bar opens.
    out["signal_ts"] = out.pop("ts") + 60
    out["entry_ts"] = out.signal_ts + 60
    out["exit_ts"] = out.entry_ts + 60 * horizon
    complete = run.eq(run.shift(-2 - horizon))
    out["entry"] = bars.open.shift(-2).where(complete)[valid]
    out["exit"] = bars.open.shift(-2 - horizon).where(complete)[valid]
    out["move"] = out.exit - out.entry
    return out


def walk_forward(rows: pd.DataFrame, first_test: int, costs: Costs) -> pd.DataFrame:
    """Expanding, per-session daily folds. A day is scored before any labels are consumed."""
    by_session = defaultdict(Posterior)
    by_state = defaultdict(Posterior)
    folds = []
    for date, fold in rows.groupby("trade_date", sort=True):
        for (session, state), group in fold.groupby(["session", "state"]):
            prior = by_session[session]
            cell = by_state[session, state]
            if date >= first_test:
                pred = group.copy()
                pred["support"] = cell.up + cell.other
                pred["p_up"] = cell.probability
                pred["base"] = prior.probability
                pred["ev_points"] = cell.expected_points
                # Entry/exit prices are unknown at decision time: estimate cost from t's close.
                hurdle = costs.points(pred.close, pred.close)
                pred["side"] = np.where((pred.support >= 30) & (pred.ev_points.abs() > hurdle),
                                        np.sign(pred.ev_points), 0).astype(int)
                actual = costs.points(pred.entry, pred.exit)
                pred["net"] = pred.side * pred.move - pred.side.abs() * actual
                pred["stress"] = pred.net - pred.side.abs() * actual
                folds.append(pred)
        # Only fully observed labels may become evidence for later trading dates.
        for (session, state), group in fold.groupby(["session", "state"]):
            moves = group.move.dropna().to_numpy()
            by_session[session].update(moves)
            by_state[session, state].update(moves)
    if not folds:
        raise ValueError("no validation opportunities; check bar spacing and coverage")
    return pd.concat(folds).sort_values("signal_ts").reset_index(drop=True)


def daily_interval(delta: pd.Series, date: pd.Series):
    """Paired bootstrap; resample entire trading dates, not dependent minute observations."""
    by_date = delta.groupby(date).agg(["sum", "count"]).to_numpy()
    if len(by_date) < 2:
        return np.nan, np.nan
    rng = np.random.default_rng(731)
    samples = rng.integers(len(by_date), size=(2000, len(by_date)))
    totals = by_date[samples].sum(axis=1)
    return np.quantile(totals[:, 0] / totals[:, 1], [0.025, 0.975])


def evaluate(rows: pd.DataFrame):
    summary, calibration = [], []
    for (session, horizon), group in rows.groupby(["session", "minutes"]):
        scored = group.dropna(subset=["move"])
        if scored.empty:
            raise ValueError(f"no complete labels for {session} {horizon}m")
        y = scored.move.gt(0).astype(float)
        row = dict(session=session, minutes=horizon, dates=scored.trade_date.nunique(),
                   n=len(scored), incomplete=len(group) - len(scored),
                   missing_trades=int((group.side.ne(0) & group.move.isna()).sum()))
        for name, p in (("bayes", scored.p_up), ("base", scored.base), ("coin", 0.5)):
            row[f"{name}_brier"] = ((p - y) ** 2).mean()
            row[f"{name}_logloss"] = -(y * np.log(p) + (1 - y) * np.log1p(-p)).mean()
        diff = (scored.p_up - y) ** 2 - (scored.base - y) ** 2
        row["delta"] = diff.mean()
        row["lo"], row["hi"] = daily_interval(diff, scored.trade_date)
        trades = scored[scored.side.ne(0)]
        row.update(trades=len(trades), gross_pts=(trades.side * trades.move).sum(),
                   net_pts=trades.net.sum(), double_cost_pts=trades.stress.sum())
        daily = trades.groupby("trade_date")[["net", "stress"]].sum()
        row["active_dates"] = len(daily)
        row["best_day_pts"] = daily.net.max() if len(daily) else np.nan
        row["stress_ex_best_day"] = (daily.stress.sum() - daily.stress.max()
                                     if len(daily) else np.nan)
        summary.append(row)
        # Five-percentage-point reliability bins, including sparse ones.
        for name in ("p_up", "base"):
            for bucket, block in scored.groupby((scored[name] * 20).astype(int)):
                calibration.append(dict(session=session, minutes=horizon, model=name,
                                        bin_left=bucket / 20, n=len(block),
                                        predicted=block[name].mean(), observed=block.move.gt(0).mean()))
    return pd.DataFrame(summary), pd.DataFrame(calibration)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=Path, default=ROOT / "data/processed/bars_60s.csv")
    parser.add_argument("--out", type=Path, default=ROOT / "reports/bayesian_tx")
    parser.add_argument("--start", type=int, help="inclusive first exchange trade date YYYYMMDD")
    parser.add_argument("--through", type=int, help="inclusive exchange trade date YYYYMMDD")
    parser.add_argument("--train-days", type=int, default=10)
    parser.add_argument("--reserve-days", type=int, default=5)
    for key, default in vars(Costs()).items():
        parser.add_argument("--" + key.replace("_", "-"), type=float, default=default)
    args = parser.parse_args()
    costs = Costs(**{key: getattr(args, key) for key in vars(Costs())})
    bars, first, reserved = load_bars(args.bars, args.train_days, args.reserve_days, args.through, args.start)
    print(f"Warm-up from {bars.trade_date.min()}; validation {first}–{bars.trade_date.max()}; unscored reserve {reserved[0]}–{reserved[-1]}")
    print(f"Bar proxies, not executable quotes. One TX per independent experiment. {costs}")
    results = pd.concat([walk_forward(opportunities(bars, h), first, costs).assign(minutes=h)
                         for h in HORIZONS], ignore_index=True)
    summary, calibration = evaluate(results)
    args.out.mkdir(parents=True, exist_ok=True)
    for name, frame in (("summary", summary), ("calibration", calibration), ("predictions", results)):
        frame.to_csv(args.out / f"{name}.csv", index=False)
    print(summary.to_string(index=False, float_format=lambda x: f"{x:.6f}"))
    if summary.missing_trades.sum():
        print("WARNING: incomplete outcomes on modeled trades. Totals exclude them; not a P&L estimate.")


if __name__ == "__main__":
    main()
