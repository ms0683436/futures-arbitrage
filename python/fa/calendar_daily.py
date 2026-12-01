"""Daily calendar-spread research on TX near/next contracts, 2019-2026 (FinMind, day session).

Spread s_t = next - front (index points). Strategies (executed with MTX outright legs, or TMF):
  A) z-score mean reversion of s_t vs trailing window, walk-forward selected (window, k).
  B) expiry-cycle seasonality: hold short/long spread over a fixed window before expiry,
     direction chosen walk-forward from past cycles only.
Execution: signal on day-t close, fill at day t+1 OPEN of each leg +/- half-spread (no look-ahead).
Costs: tax 0.002% + commission per side per leg (base scenario), half-spreads from MIS calibration.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from fa.data import ROOT, finmind_futures_daily

MULT = {"MTX": 50, "TMF": 10}
COMM = {"low": {"MTX": 15, "TMF": 9}, "base": {"MTX": 22, "TMF": 12}, "high": {"MTX": 35, "TMF": 18}}
# day-session half spreads (points): front ~ 0.5-1, next month ~ 4-8 (MIS: MTX next 17 at close, TMF next 9)
HALF = {"MTX": (1.0, 8.0), "TMF": (1.0, 4.5)}


def panel() -> pd.DataFrame:
    d = finmind_futures_daily("TX")
    d = d[(d.trading_session == "position") & d.contract_date.str.fullmatch(r"\d{6}")].copy()
    d = d[(d.volume > 0) & (d.open > 0) & (d.close > 0)]
    d["cd"] = d.contract_date.astype(int)
    rows = []
    for date, g in d.groupby("date"):
        g = g.sort_values("cd")
        if len(g) < 2:
            continue
        f, n = g.iloc[0], g.iloc[1]
        rows.append(dict(date=date, front=f.cd, next=n.cd, f_open=f.open, f_close=f.close, n_open=n.open, n_close=n.close,
                         n_vol=n.volume, f_vol=f.volume))
    p = pd.DataFrame(rows).set_index("date")
    # front expiry day = last date the front contract appears as front
    last_day = p.reset_index().groupby("front")["date"].max()
    p["expiry"] = p.front.map(last_day)
    p["dte"] = [np.busday_count(a.date(), b.date()) for a, b in zip(p.index, p.expiry)]
    p["s_close"] = p.n_close - p.f_close
    p["s_open"] = p.n_open - p.f_open
    p["s_bps"] = p.s_close / p.f_close * 1e4
    return p


def costs_pts(px, prod, scen):
    m = MULT[prod]
    return (COMM[scen][prod] + px * m * 2e-5) / m  # one side, one leg, points


def backtest(p: pd.DataFrame, pos: pd.Series, prod="MTX", scen="base") -> pd.Series:
    """pos: desired spread position (+1 long next/short front) decided at close t, traded at open t+1.
    Positions are forced flat on the front's expiry day (traded at that open). Returns daily NTD pnl."""
    m = MULT[prod]
    hf, hn = HALF[prod]
    target = pos.shift(1).fillna(0.0)  # decided yesterday, executed today at open
    target[p.dte == 0] = 0.0  # never hold into expiry (no roll-through)
    cur, pnl = 0.0, []
    prev_close_s = np.nan
    prev_front = None
    for dt, r in p.iterrows():
        day = 0.0
        if prev_front is not None and r.front != prev_front and cur != 0:
            cur = 0.0  # safety: contracts changed (should not happen given expiry flattening)
        if cur != 0 and not np.isnan(prev_close_s):
            day += cur * (r.s_open - prev_close_s) * m
        t = target.loc[dt]
        if t != cur:
            q = abs(t - cur)
            day -= q * (hf + hn) * m  # cross both half-spreads
            day -= q * (costs_pts(r.f_open, prod, scen) + costs_pts(r.n_open, prod, scen)) * m
            cur = t
        day += cur * (r.s_close - r.s_open) * m
        prev_close_s = r.s_close
        prev_front = r.front
        pnl.append(day)
    return pd.Series(pnl, index=p.index)


def z_signal(p, win, k, exit_k=0.0):
    s = p.s_bps
    mu, sd = s.rolling(win).mean(), s.rolling(win).std()
    z = (s - mu) / sd
    pos, cur = [], 0.0
    for zz, dte in zip(z, p.dte):
        if np.isnan(zz) or dte <= 1:
            cur = 0.0
        elif cur == 0 and zz > k:
            cur = -1.0
        elif cur == 0 and zz < -k:
            cur = 1.0
        elif cur == -1 and zz < exit_k:
            cur = 0.0
        elif cur == 1 and zz > -exit_k:
            cur = 0.0
        pos.append(cur)
    return pd.Series(pos, index=p.index)


def season_signal(p, start_dte, end_dte, direction):
    pos = np.where((p.dte <= start_dte) & (p.dte > end_dte), direction, 0.0)
    return pd.Series(pos, index=p.index)


def walk_forward(p, cand: dict, train_days=500, step=60, prod="MTX", scen="base"):
    """cand: name -> position series. At each step pick the best candidate by training-window
    Sharpe and use *its positions* on the test window. The stitched position series is then
    backtested once, so a position carried across a window boundary and every switch between
    candidates is traded and charged (the earlier version concatenated per-candidate P&L,
    which could book P&L for a position opened under a different candidate and skip the
    switching cost)."""
    pnls = {k: backtest(p, v, prod, scen) for k, v in cand.items()}
    P = pd.DataFrame(pnls)
    pos = pd.Series(0.0, index=p.index)
    chosen = []
    i = train_days
    while i < len(P):
        tr = P.iloc[i - train_days : i]
        sh = tr.mean() / tr.std().replace(0, np.nan)
        best = sh.idxmax()
        use = best if (sh[best] > 0 and tr[best].sum() > 0) else None
        sl = slice(P.index[i], P.index[min(i + step, len(P)) - 1])
        pos.loc[sl] = cand[use].loc[sl] if use else 0.0
        chosen.append((P.index[i].date(), use))
        i += step
    oos = backtest(p, pos, prod, scen).iloc[train_days:]
    return oos, chosen, P


def stats(x: pd.Series, capital: float):
    cum = x.cumsum()
    yrs = len(x) / 250
    return dict(net=x.sum(), ann=x.sum() / yrs, sharpe=x.mean() / x.std() * np.sqrt(250) if x.std() > 0 else 0,
                max_dd=(cum - cum.cummax()).min(), ann_ret_on_cap=x.sum() / yrs / capital, days_in_mkt=(x != 0).mean())


def main():
    p = panel()
    out = ROOT / "reports" / "calendar_daily"
    out.mkdir(parents=True, exist_ok=True)
    p.to_csv(out / "panel.csv")
    print(p[["s_close", "s_bps", "dte"]].describe().round(2))
    # spread path by days-to-expiry (in-sample description only)
    p["ds"] = p.s_close.diff().where(p.front == p.front.shift())
    prof = p.groupby("dte").ds.agg(["mean", "std", "count"])
    prof.to_csv(out / "spread_change_by_dte.csv")
    print(prof.head(25).round(2))

    # capital: MTX legs outright margin x2 (TAIFEX calendar-spread margin is lower; see report)
    cap = 2 * 175_250
    cand = {}
    for win in (20, 60, 120):
        for k in (1.0, 1.5, 2.0, 2.5):
            cand[f"z_w{win}_k{k}"] = z_signal(p, win, k)
    for start in (5, 10, 15):
        for end in (0, 2):
            for d in (1, -1):
                cand[f"season_{start}_{end}_{'long' if d > 0 else 'short'}"] = season_signal(p, start, end, d)
    res = []
    for prod in ("MTX", "TMF"):
        for scen in ("low", "base", "high"):
            capital = 2 * (175_250 if prod == "MTX" else 35_050)
            oos, chosen, P = walk_forward(p, cand, prod=prod, scen=scen)
            s = stats(oos, capital)
            ins = P.sum().sort_values(ascending=False)
            s.update(prod=prod, scen=scen, insample_best=ins.index[0], insample_best_net=ins.iloc[0],
                     n_cands_positive_insample=int((P.sum() > 0).sum()), n_cands=P.shape[1],
                     oos_start=str(oos.index[0].date()))
            res.append(s)
            if scen == "base":
                P.sum().sort_values().to_csv(out / f"insample_all_{prod}.csv")
                oos.to_csv(out / f"oos_daily_{prod}_{scen}.csv")
                pd.DataFrame(chosen, columns=["from", "chosen"]).to_csv(out / f"chosen_{prod}.csv", index=False)
    r = pd.DataFrame(res)
    r.to_csv(out / "walkforward.csv", index=False)
    pd.set_option("display.width", 250)
    print(r.round(3).to_string())


if __name__ == "__main__":
    main()
