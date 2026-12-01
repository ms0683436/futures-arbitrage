"""Walk-forward / out-of-sample evaluation of Rust grid outputs.

For each *family* (pair x mode x latency x cost x half-spread scenario — things you cannot
choose), the selectable parameters (theta, exit rule, basis half-life) are chosen on a
trailing training window using only past days, then applied to the next test window.
Concatenated test windows form the OOS equity curve. In-sample "best of grid" is reported
next to it to make the selection bias visible.
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

from fa.data import ROOT


def split_id(df: pd.DataFrame, family_fields: int) -> pd.DataFrame:
    parts = df["id"].str.split("|", expand=True)
    df = df.copy()
    df["family"] = parts.iloc[:, :family_fields].agg("|".join, axis=1)
    df["param"] = parts.iloc[:, family_fields:].agg("|".join, axis=1)
    return df


def walk_forward(daily: pd.DataFrame, train=10, test=5, metric="pnl") -> pd.DataFrame:
    """daily: columns family,param,date,pnl. Returns OOS daily pnl per family."""
    dates = np.sort(daily["date"].unique())
    piv = daily.pivot_table(index="date", columns=["family", "param"], values=metric, aggfunc="sum").reindex(dates).fillna(0.0)
    out = []
    for fam in piv.columns.get_level_values(0).unique():
        sub = piv[fam]
        i = train
        while i < len(dates):
            tr = sub.iloc[i - train : i]
            best = tr.sum().idxmax()
            # Allowed to stay out: if the best training P&L is negative, trade nothing.
            trade = tr[best].sum() > 0
            te = sub.iloc[i : i + test]
            for d in te.index:
                out.append(dict(family=fam, date=d, param=best if trade else "flat", pnl=te.loc[d, best] if trade else 0.0))
            i += test
    return pd.DataFrame(out)


def stats(pnl: pd.Series, capital: float) -> dict:
    cum = pnl.cumsum()
    dd = (cum - cum.cummax()).min()
    n = len(pnl)
    sd = pnl.std(ddof=1) if n > 1 else 0.0
    return dict(
        days=n,
        net=pnl.sum(),
        mean_daily=pnl.mean(),
        sharpe_ann=(pnl.mean() / sd * np.sqrt(250)) if sd > 0 else 0.0,
        max_dd=dd,
        win_days=(pnl > 0).mean(),
        ann_ret_on_capital=pnl.mean() * 250 / capital if capital else np.nan,
    )


def evaluate(name: str, family_fields: int, train=10, test=5):
    """OOS path from `fa-backtest wf` (one continuous simulation per family: state, open
    positions and pending hedges carry across window boundaries; forced-flat windows pay to
    liquidate). The earlier version stitched per-config daily P&L, which could credit a test
    window with P&L from a position the previously chosen parameter had opened and never
    charged the cost of switching."""
    d = ROOT / "reports" / name
    summ = split_id(pd.read_csv(d / "summary.csv"), family_fields)
    cap = summ.groupby("family")["margin_per_unit"].first() * summ.groupby("family")["max_units"].first()
    oos = pd.read_csv(d / "wf_daily.csv")
    rows = []
    for fam, g in oos.groupby("family"):
        s = stats(g.set_index("date")["pnl"], cap[fam])
        s["family"] = fam
        s["params_used"] = ",".join(sorted(set(g["param"])))
        s["units_traded"] = g["units_traded"].sum()
        s["offset_units"] = g["offset_units"].sum()
        s["open_lots_at_end"] = int(abs(g["pos_a"].iloc[-1]) + abs(g["pos_b"].iloc[-1]))
        ins = summ[summ.family == fam].sort_values("net", ascending=False).iloc[0]
        s["insample_best_net_all_days"] = ins["net"]
        s["insample_best_param"] = ins["param"]
        s["insample_units_traded"] = ins["units_traded"]
        rows.append(s)
    res = pd.DataFrame(rows).set_index("family").sort_values("net", ascending=False)
    res.to_csv(d / "walkforward.csv")
    return res


if __name__ == "__main__":
    name, ff = sys.argv[1], int(sys.argv[2])
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 20)
    pd.set_option("display.max_rows", 200)
    r = evaluate(name, ff)
    print(r.drop(columns=["params_used"]).round(1).to_string())
