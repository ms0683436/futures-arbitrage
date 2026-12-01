"""Cross-market (Taiwan vs US) statistical-arbitrage research.

1. Intraday lead-lag: do NQ/ES 1-minute moves predict TX over the next minutes?
   TX 1m bars from TAIFEX ticks (30 trading days), NQ/ES 1m from Yahoo (UTC).
   Strategy: residual r = beta*ret_US(t-L..t) - ret_TX(t-L..t); if |r| > k*sd, trade TX in the
   sign of r at the NEXT minute's open (+/- half-spread), exit at close of minute t+H.
   Parameters (L, H, k) chosen walk-forward on past days only.
2. Daily pairs: TX night-session close vs NQ / SOX close (2019-2026), rolling OLS hedge
   ratio, z-score entry; walk-forward window/threshold selection.
"""
from __future__ import annotations

import itertools

import numpy as np
import pandas as pd

from fa.data import ROOT, finmind_futures_daily, yahoo

OUT = ROOT / "reports" / "cross_market"


def tx_1m() -> pd.DataFrame:
    b = pd.read_csv(ROOT / "data" / "processed" / "bars_60s.csv")
    t = b[(b["prod"] == "TX") & (b.leg == 0)].copy()
    # local Taiwan naive epoch -> UTC
    t["ts"] = pd.to_datetime(t.ts - 8 * 3600, unit="s", utc=True)
    return t.set_index("ts")[["trade_date", "open", "close", "lots"]]


def lead_lag(us_sym="NQ=F"):
    tx = tx_1m()
    us = yahoo(us_sym, "1m").set_index("ts")[["open", "close"]].add_prefix("us_")
    df = tx.join(us, how="inner")
    # only consecutive-minute pairs within a session (no gaps)
    df["gap"] = df.index.to_series().diff().dt.total_seconds().ne(60)
    df["r_tx"] = np.log(df.close).diff()
    df["r_us"] = np.log(df.us_close).diff()
    df.loc[df.gap, ["r_tx", "r_us"]] = np.nan
    night = ~((df.index.hour >= 0) & (df.index.hour < 6))  # TX day session = 00:45-05:45 UTC
    rows = []
    for sess, m in [("night", night), ("day", ~night)]:
        d = df[m]
        for lag in range(-3, 4):
            c = d.r_tx.corr(d.r_us.shift(lag))
            rows.append(dict(us=us_sym, session=sess, lag_min=lag, corr=c, n=int(d.r_tx.notna().sum())))
    return df, pd.DataFrame(rows)


def leadlag_strategy(df: pd.DataFrame, L: int, H: int, k: float, beta_win=600, half=2.5, cost_pts=1.06 * 2):
    """Returns per-trade P&L (TX points, after spread+costs) with day label. Trades TX-equivalent.
    half: TX night half-spread (MIS: 5-pt spread); cost_pts: tax+commission both sides (base)."""
    ret_tx = np.log(df.close).diff(L)
    ret_us = np.log(df.us_close).diff(L)
    # rolling beta of TX on US 1-minute returns (past only)
    cov = df.r_tx.rolling(beta_win, min_periods=200).cov(df.r_us)
    var = df.r_us.rolling(beta_win, min_periods=200).var()
    beta = (cov / var).shift(1)
    resid = beta * ret_us - ret_tx
    sd = resid.rolling(beta_win, min_periods=200).std().shift(1)
    sig = np.sign(resid) * (resid.abs() > k * sd)
    o = df.open.values
    c = df.close.values
    s = sig.values
    td = df.trade_date.values
    ts = df.index
    trades = []
    i = 0
    n = len(df)
    while i < n - H - 1:
        if s[i] != 0 and not np.isnan(s[i]):
            j, e = i + 1, i + H
            # same session, contiguous minutes
            if (ts[e] - ts[i]).total_seconds() == 60 * H and td[e] == td[i]:
                entry = o[j] + s[i] * half
                exit_ = c[e] - s[i] * half
                pnl = s[i] * (exit_ - entry) - cost_pts
                trades.append((td[i], pnl))
                i = e
                continue
        i += 1
    return pd.DataFrame(trades, columns=["trade_date", "pnl_pts"])


def leadlag_walkforward(df, train=12, test=3):
    grid = list(itertools.product([1, 2, 5], [1, 3, 5, 10], [1.5, 2.0, 3.0]))
    res = {g: leadlag_strategy(df, *g) for g in grid}
    days = sorted(df.trade_date.unique())
    daily = pd.DataFrame({g: r.groupby("trade_date").pnl_pts.sum().reindex(days).fillna(0) for g, r in res.items()})
    oos, chosen = [], []
    i = train
    while i < len(days):
        tr = daily.iloc[i - train : i].sum()
        best = tr.idxmax()
        te = daily.iloc[i : i + test]
        oos.append(te[best] if tr[best] > 0 else te[best] * 0)
        chosen.append((days[i], best, tr[best]))
        i += test
    oos = pd.concat(oos)
    ntr = {g: len(r) for g, r in res.items()}
    gross_ins = daily.sum().sort_values(ascending=False)
    return oos, chosen, gross_ins, ntr


# ----------------------------------------------------------------------------- daily pairs
def daily_pairs():
    fm = finmind_futures_daily("TX")
    n = fm[(fm.trading_session == "after_market") & fm.contract_date.str.fullmatch(r"\d{6}") & (fm.close > 0)]
    # front = most traded monthly contract per night session
    n = n.sort_values("volume").groupby("date").last()
    tx = n.close.rename("tx")
    tx.index = pd.to_datetime(tx.index)
    # TX night close at 05:00 Taipei on date D ~= US close of D-1 (16:00/17:00 ET)
    us = {}
    for s in ["NQ=F", "ES=F", "^SOX"]:
        y = yahoo(s, "1d")
        y["d"] = (y.ts.dt.tz_convert("America/New_York").dt.normalize().dt.tz_localize(None)) + pd.Timedelta(days=1)
        us[s] = y.set_index("d").close
    df = pd.DataFrame({"tx": tx, **us}).dropna()
    # The US date D-1 + 1 may land on a weekend/holiday mismatch; inner join handles it.
    return df


def pairs_backtest(df, us_col, win, k, cost_pts=5.5):
    """Spread z-score on log prices with rolling OLS hedge (past window only). Trade 1 unit
    = TX-equivalent long/short vs US hedge notionally matched; costs in TX points per round trip
    (MTX both sides + spread + US leg approx)."""
    lx, ly = np.log(df.tx), np.log(df[us_col])
    beta = lx.rolling(win).cov(ly) / ly.rolling(win).var()
    alpha = lx.rolling(win).mean() - beta * ly.rolling(win).mean()
    spr = lx - (alpha + beta * ly)
    z = (spr - spr.rolling(win).mean()) / spr.rolling(win).std()
    # decide at day t (night close), trade next session; P&L = -pos * d(spread) (in log ~ % of TX)
    pos = pd.Series(0.0, index=df.index)
    cur = 0.0
    for i, (dt, zz) in enumerate(z.items()):
        if np.isnan(zz):
            cur = 0.0
        elif cur == 0 and abs(zz) > k:
            cur = -np.sign(zz)
        elif cur != 0 and np.sign(zz) != -cur:
            pass
        elif cur != 0 and abs(zz) < 0.25:
            cur = 0.0
        pos.iloc[i] = cur
    # spread change measured with *yesterday's* beta to avoid look-ahead
    dspr = lx.diff() - beta.shift(1) * ly.diff()
    pnl_frac = pos.shift(1) * dspr
    trades = pos.diff().abs().fillna(0)
    pnl_pts = pnl_frac * df.tx - trades * cost_pts
    return pnl_pts.fillna(0)


def pairs_walkforward(df, train=500, step=60):
    rows = []
    for us_col in ["NQ=F", "ES=F", "^SOX"]:
        cands = {(w, k): pairs_backtest(df, us_col, w, k) for w in (20, 60, 120, 250) for k in (1.5, 2.0, 2.5)}
        P = pd.DataFrame(cands)
        out = []
        i = train
        while i < len(P):
            tr = P.iloc[i - train : i]
            sh = tr.mean() / tr.std().replace(0, np.nan)
            b = sh.idxmax()
            te = P.iloc[i : i + step]
            out.append(te[b] if sh[b] > 0 else te[b] * 0)
            i += step
        oos = pd.concat(out) * 50  # NTD per 1 MTX-equivalent
        if us_col == "^SOX":
            oos.to_csv(OUT / "pairs_sox_oos_daily.csv")
        yrs = len(oos) / 250
        rows.append(dict(us=us_col, oos_net_ntd_per_mtx=oos.sum(), ann=oos.sum() / yrs,
                         sharpe=oos.mean() / oos.std() * np.sqrt(250) if oos.std() > 0 else 0,
                         max_dd=(oos.cumsum() - oos.cumsum().cummax()).min(),
                         insample_best_net=(P.sum().max() * 50), n_cands_pos_insample=int((P.sum() > 0).sum()), n_cands=P.shape[1]))
    return pd.DataFrame(rows)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    pd.set_option("display.width", 250)
    allcorr = []
    for sym in ["NQ=F", "ES=F"]:
        df, corr = lead_lag(sym)
        allcorr.append(corr)
        print(corr.pivot(index="lag_min", columns="session", values="corr").round(3))
        oos, chosen, ins, ntr = leadlag_walkforward(df)
        mtx = oos * 50
        print(f"[{sym}] lead-lag WF OOS: days={len(oos)} net={oos.sum():.1f} TX pts  "
              f"(= {mtx.sum():,.0f} NTD per MTX), win-days={np.mean(oos > 0):.2f}")
        print("  in-sample top configs (pts, n_trades):", [(g, round(v, 1), ntr[g]) for g, v in ins.head(5).items()])
        print("  chosen:", chosen)
        pd.DataFrame(chosen, columns=["from", "params", "train_pts"]).to_csv(OUT / f"leadlag_chosen_{sym}.csv", index=False)
        oos.to_csv(OUT / f"leadlag_oos_{sym}.csv")
        ins.to_csv(OUT / f"leadlag_insample_{sym}.csv")
    pd.concat(allcorr).to_csv(OUT / "leadlag_corr.csv", index=False)
    d = daily_pairs()
    r = pairs_walkforward(d)
    r.to_csv(OUT / "pairs_daily_walkforward.csv", index=False)
    print(r.round(2).to_string())


if __name__ == "__main__":
    main()
