"""Passive market-making on TAIFEX US-index futures (UNF, also SPF/UDF) hedged with CME micros.

Corrections to the first version (us_index_arb.passive_mm):
* **No look-ahead.** The quote reference must be a CME price known when the quote rests.
  With free 1-minute CME bars that is either the previous minute's close ("stale") or the
  current minute's open ("open": known within milliseconds of the minute start, so it is at
  most 59 s old). The old "interp" mode interpolated towards the minute's *close* and used
  future information. It is kept only as a labelled reference, never as a result.
* **Integer hedge, accumulated inventory.** Each fill changes the TAIFEX inventory by 1 lot.
  The CME hedge is the nearest integer number of micros,
  round(-inventory x NTD/pt / (USD/pt x USDTWD)), and it is traded only when that integer
  changes. The rounding residual is unhedged and its P&L is counted.
* **FX.** CME P&L is in USD and is converted at each day's USD/TWD rate.
* **Capital.** Inventory is capped by the margin both legs need (TAIFEX initial margin per
  lot plus the micro margin x hedge ratio x FX), because there is no cross-exchange offset.
  Positions still open at the end pay their exit costs and are valued at CME + fair basis.
* Fills: the quote rests at fair +/- theta, computed from information up to the previous
  second (1 s quote latency). It fills 1 lot only when a TAIFEX trade prints strictly
  through it, at our price. The hedge executes `hedge_delay_s` later at the estimated CME
  price (minute open-to-close interpolation; this is an execution-price estimate, not a
  decision input) +/- half a tick + commission.
"""
from __future__ import annotations

import itertools

import numpy as np
import pandas as pd

from fa.data import ROOT, yahoo

OUT = ROOT / "reports" / "us_index_arb"
#            cme sym  NTD/pt  micro USD/pt  micro tick  TAIFEX margin  micro margin USD (indicative)
SPEC = {
    "UNF": ("NQ=F", 50, 2.0, 0.25, 98_000, 4_000),
    "SPF": ("ES=F", 200, 5.0, 0.25, 103_000, 2_500),
    "UDF": ("YM=F", 20, 0.5, 1.0, 64_000, 1_700),
}
TW_COMM = {"low": 12.0, "base": 20.0, "high": 30.0}
US_COMM = {"low": 0.85, "base": 2.0, "high": 3.0}  # USD per micro per side (IB-like / TW broker)
TAX = 2e-5
HEDGE_DELAY_S = 2


def load(prod: str):
    sym = SPEC[prod][0]
    b = pd.read_csv(ROOT / "data" / "processed" / "bars_1s_us.csv")
    t = b[(b["prod"] == prod) & (b.leg == 0)].copy()
    t["ts"] = pd.to_datetime(t.ts - 8 * 3600, unit="s", utc=True)
    us = yahoo(sym, "1m")
    us["ts"] = us.ts.astype("datetime64[ns, UTC]")
    us = us.set_index("ts").sort_index()
    fx = yahoo("TWD=X", "1d")
    fx["d"] = fx.ts.dt.tz_convert("Asia/Taipei").dt.normalize().dt.tz_localize(None)
    fx = fx.set_index("d").close
    def interp_at(when: pd.Series) -> np.ndarray:
        m = when.dt.floor("min")
        o, c = us.open.reindex(m).values, us.close.reindex(m).values
        return o + (c - o) * (when - m).dt.total_seconds().values / 60

    m0 = t.ts.dt.floor("min")
    t["cme_open"] = us.open.reindex(m0).values
    t["cme_prev"] = us.close.shift(1).reindex(m0).values
    t["cme_interp"] = interp_at(t.ts)
    # hedge execution-price estimate, taken from CME data at fill time + delay
    t["cme_h"] = interp_at(t.ts + pd.Timedelta(seconds=HEDGE_DELAY_S))
    t = t.dropna(subset=["cme_open", "cme_prev"]).reset_index(drop=True)
    td = pd.to_datetime(t.trade_date.astype(str))
    t["fx"] = fx.reindex(fx.index.union(td.unique())).ffill().reindex(td).values
    return t


def simulate(t: pd.DataFrame, prod: str, theta_by_day: dict, fair_mode="open", scen="base", capital=1_000_000):
    sym, m_tw, m_us, tick_us, marg_tw, marg_us = SPEC[prod]
    ref = t[{"open": "cme_open", "stale": "cme_prev", "interp": "cme_interp"}[fair_mode]].to_numpy()
    ex = t.cme_h.fillna(t.cme_interp).to_numpy()  # hedge execution price estimate (HEDGE_DELAY_S later)
    px = t.close.to_numpy()
    hi, lo = t.high.to_numpy(), t.low.to_numpy()
    fxv = t.fx.to_numpy()
    basis = pd.Series(px - ref).rolling(300, min_periods=50).median().shift(1).to_numpy()
    hr = m_tw / m_us  # micros per TAIFEX lot = hr / fx
    per_lot_margin = marg_tw + (hr / np.nanmedian(fxv)) * marg_us * np.nanmedian(fxv)
    max_inv = int(capital // per_lot_margin)
    inv, mic = 0, 0
    cash_ntd, cash_usd = 0.0, 0.0
    fills = sells = buys = 0
    daily, prev_eq = [], 0.0
    days = t.trade_date.to_numpy()
    for i in range(1, len(t)):
        th = theta_by_day.get(days[i])
        # "open"/"stale": the reference is constant within the minute and known at its start, so
        # it is causal at ts[i]; basis[i] only uses prints up to i-1. ("interp" is look-ahead.)
        fair = ref[i] + basis[i]
        if th is not None and not np.isnan(fair):
            ask = np.ceil((fair + th) / 1.0) * 1.0 if prod != "SPF" else np.ceil((fair + th) / 0.25) * 0.25
            bid = np.floor((fair - th) / 1.0) * 1.0 if prod != "SPF" else np.floor((fair - th) / 0.25) * 0.25
            if hi[i] > ask and inv > -max_inv:
                inv -= 1
                cash_ntd += ask * m_tw - (TW_COMM[scen] + TAX * ask * m_tw)
                fills += 1
                sells += 1
            if lo[i] < bid and inv < max_inv:
                inv += 1
                cash_ntd -= bid * m_tw + (TW_COMM[scen] + TAX * bid * m_tw)
                fills += 1
                buys += 1
        target = -int(np.round(inv * hr / fxv[i]))
        if target != mic:
            q = target - mic
            p = ex[i] + np.sign(q) * tick_us / 2
            cash_usd -= q * p * m_us + abs(q) * US_COMM[scen]
            mic = target
        last_of_day = i == len(t) - 1 or days[i + 1] != days[i]
        if last_of_day:
            b = basis[i] if not np.isnan(basis[i]) else 0.0
            liq = inv * (ex[i] + b) * m_tw - abs(inv) * (TW_COMM[scen] + TAX * abs(ex[i] + b) * m_tw)
            liq_us = mic * ex[i] * m_us - abs(mic) * (US_COMM[scen] + tick_us / 2 * m_us)
            eq = cash_ntd + liq + (cash_usd + liq_us) * fxv[i]
            daily.append(dict(trade_date=days[i], pnl=eq - prev_eq, inv=inv, micros=mic, fills=fills))
            prev_eq = eq
    d = pd.DataFrame(daily)
    if not d.empty:
        d["fills"] = d.fills.diff().fillna(d.fills)
    return d, dict(max_inv=max_inv, per_lot_margin=per_lot_margin, sells=sells, buys=buys)


def run(prods=("UNF", "SPF", "UDF"), thetas=(3, 5, 8, 12), capital=1_000_000):
    OUT.mkdir(parents=True, exist_ok=True)
    rows, wf_rows = [], []
    for prod in prods:
        t = load(prod)
        days = sorted(t.trade_date.unique())
        for mode, scen in itertools.product(("open", "stale", "interp"), ("low", "base", "high")):
            per_theta = {}
            for th in thetas:
                d, info = simulate(t, prod, {x: th for x in days}, mode, scen, capital)
                per_theta[th] = d.set_index("trade_date").pnl
                n = d.fills.sum()
                rows.append(dict(prod=prod, fair=mode, scen=scen, theta=th, days=len(d), fills=int(n),
                                 pnl_ntd=d.pnl.sum(), pnl_per_fill_ntd=d.pnl.sum() / max(n, 1),
                                 pnl_per_fill_pts=d.pnl.sum() / max(n, 1) / SPEC[prod][1],
                                 end_inventory=int(d.inv.iloc[-1]), max_abs_inv=int(d.inv.abs().max()),
                                 max_inv_allowed=info["max_inv"], capital=capital,
                                 max_dd=(d.pnl.cumsum() - d.pnl.cumsum().cummax()).min()))
            # walk-forward theta (train 8 days, test 4), one continuous run with carried inventory
            P = pd.DataFrame(per_theta).reindex(days).fillna(0)
            sched, i = {}, 8
            while i < len(days):
                tr = P.iloc[i - 8 : i].sum()
                b = tr.idxmax()
                for x in days[i : i + 4]:
                    sched[x] = b if tr[b] > 0 else None
                i += 4
            d, _ = simulate(t, prod, sched, mode, scen, capital)
            oos = d[d.trade_date.isin([x for x in days[8:]])]
            wf_rows.append(dict(prod=prod, fair=mode, scen=scen, oos_days=len(oos), oos_pnl_ntd=oos.pnl.sum(),
                                oos_fills=int(oos.fills.sum()), quoting_days=sum(v is not None for v in sched.values())))
    r, w = pd.DataFrame(rows), pd.DataFrame(wf_rows)
    r.to_csv(OUT / "mm_causal.csv", index=False)
    w.to_csv(OUT / "mm_causal_wf.csv", index=False)
    return r, w


if __name__ == "__main__":
    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 200)
    r, w = run()
    print(r[r.scen == "base"].round(1).to_string())
    print(w.round(0).to_string())
