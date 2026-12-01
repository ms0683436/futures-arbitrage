"""TAIFEX-listed US index futures vs CME futures — convergence arbitrage.

SPF/UNF/UDF (TAIFEX, NTD-settled) and ES/NQ/YM (CME) settle on the SAME SOQ on the third
Friday, so a hedged pair converges exactly at expiry (residual risk: FX on the hedge P&L and
the small quanto drift). Fair basis = SPF - ES ~ quanto adjustment only; we estimate it
past-only (trailing median) instead of assuming rates.

Evidence used:
  1. Trade prints (30 trading days of TAIFEX ticks, 1-minute bars) vs CME 1m closes (Yahoo).
     A TAIFEX print at price P is a price someone could actually trade at. Timing noise within
     the minute is controlled with a placebo (CME close of the *previous* minute).
  2. MIS quotes (bid/ask) recorded live vs CME 1m closes -> executable edge distribution.

Costs (hold to SOQ; TAIFEX leg pays tax at entry and at final settlement; CME leg via a
Taiwan broker's foreign-futures account using micro contracts):
  SPF 200 NTD/pt, UNF 50, UDF 20; tax 0.002%; TAIFEX commission 20 NTD/side.
  MES 5 USD/pt, MNQ 2 USD/pt, MYM 0.5 USD/pt; USD 2.0/side all-in (typical TW broker rate).
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import polars as pl

from fa.data import ROOT, load_mis, yahoo

OUT = ROOT / "reports" / "us_index_arb"
PAIRS = {  # taifex: (cme yahoo symbol, taifex NTD/pt, micro USD/pt, cme tick)
    "SPF": ("ES=F", 200, 5.0, 0.25),
    "UNF": ("NQ=F", 50, 2.0, 0.25),
    "UDF": ("YM=F", 20, 0.5, 1.0),
}
USD_COMM = 2.0
TW_COMM = 20.0


def usdtwd() -> float:
    return float(yahoo("TWD=X", "1d").close.iloc[-1])


def roundtrip_cost_pts(prod: str, px: float, fx: float) -> float:
    """Fees in index points per unit of index exposure, entry + settlement, both legs."""
    _, m_tw, m_us, _ = PAIRS[prod]
    tw_side = (TW_COMM + px * m_tw * 2e-5) / m_tw
    us_side = USD_COMM / m_us  # USD per side per micro / USD per point
    return 2 * tw_side + 2 * us_side


def prints_vs_cme(prod: str, fx: float) -> dict:
    sym, m_tw, m_us, cme_tick = PAIRS[prod]
    b = pd.read_csv(ROOT / "data" / "processed" / "bars_60s.csv")
    t = b[(b["prod"] == prod) & (b.leg == 0)].copy()
    t["ts"] = pd.to_datetime(t.ts - 8 * 3600, unit="s", utc=True)
    us = yahoo(sym, "1m").set_index("ts")
    t = t.set_index("ts").join(us[["close"]].rename(columns={"close": "cme"}), how="inner")
    t["cme_prev"] = us.close.shift(1).reindex(t.index)
    t["basis"] = t.close - t.cme
    t["basis_placebo"] = t.close - t.cme_prev
    # past-only fair basis: trailing median of the previous 200 prints (shifted)
    t["fair"] = t.basis.rolling(200, min_periods=50).median().shift(1)
    t["dev"] = t.basis - t.fair
    t["dev_placebo"] = t.basis_placebo - t.fair
    t = t.dropna(subset=["dev"])
    cost = roundtrip_cost_pts(prod, t.cme.median(), fx) + cme_tick / 2  # + crossing CME half-spread
    dev = t.dev.abs()
    # an "opportunity" = print whose deviation exceeds all-in cost; P&L if hedged at the CME 1m close
    opp = t[dev > cost]
    edge_pts = (opp.dev.abs() - cost)
    pnl_ntd = edge_pts * m_tw  # per TAIFEX lot (hedge sized to match)
    return dict(
        prod=prod, cme=sym, prints_minutes=len(t), days=t.trade_date.nunique(),
        basis_median=t.basis.median(), basis_median_bps=(t.basis / t.cme).median() * 1e4,
        dev_sd=t.dev.std(), dev_placebo_sd=t.dev_placebo.std(),
        dev_p99_abs=dev.quantile(0.99), cost_pts=cost, cost_bps=cost / t.cme.median() * 1e4,
        n_opp=len(opp), opp_per_day=len(opp) / max(t.trade_date.nunique(), 1),
        mean_net_edge_pts=edge_pts.mean() if len(opp) else 0.0,
        total_net_ntd_1lot_each=pnl_ntd.sum(),
        lots_traded_at_opp=opp.lots.sum(),
    ), t


def mis_quotes_vs_cme(prod: str, fx: float):
    sym, m_tw, m_us, cme_tick = PAIRS[prod]
    m = load_mis()
    if m.is_empty():
        return None
    m = m.filter(pl.col("symbol").str.starts_with(prod) & ~pl.col("symbol").str.contains("/"))
    m = m.filter((pl.col("CBidPrice1") > 0) & (pl.col("CAskPrice1") > 0)).to_pandas()
    m["ts"] = pd.to_datetime(m.recv_ns, unit="ns", utc=True).dt.floor("min")
    q = m.groupby("ts")[["CBidPrice1", "CAskPrice1", "CBidSize1", "CAskSize1"]].last()
    us = yahoo(sym, "1m", refresh=True)
    us["ts"] = us.ts.astype("datetime64[ns, UTC]")
    us = us.set_index("ts")
    us["cme_prev"] = us.close.shift(1)
    q = q.join(us[["close", "cme_prev"]].rename(columns={"close": "cme"}), how="inner")
    if q.empty:
        return None
    q["mid_basis"] = (q.CBidPrice1 + q.CAskPrice1) / 2 - q.cme
    q["fair"] = q.mid_basis.expanding(min_periods=15).median().shift(1)
    q = q.dropna(subset=["fair"])
    cost = roundtrip_cost_pts(prod, q.cme.median(), fx) + cme_tick / 2
    # sell TAIFEX at bid / buy CME, or buy TAIFEX at ask / sell CME
    # robust to the 1-minute CME resolution: the edge must exist against BOTH the previous and
    # the current minute's CME close (the true CME price at the quote time lies near both)
    hi = np.maximum(q.cme, q.cme_prev) + q.fair
    lo = np.minimum(q.cme, q.cme_prev) + q.fair
    q["edge"] = np.maximum(q.CBidPrice1 - hi, lo - q.CAskPrice1) - cost
    spr = q.CAskPrice1 - q.CBidPrice1
    wide = spr > 2 * spr.median()  # market makers widen/pull quotes (e.g. around the US cash open)
    return dict(prod=prod, minutes=len(q), spread_med=spr.median(), frac_wide=wide.mean(),
                basis_med=q.mid_basis.median(), mid_basis_sd=q.mid_basis.std(),
                mid_basis_sd_normal=q.mid_basis[~wide].std(),
                cost_pts=cost, edge_max=q.edge.max(), frac_edge_pos=(q.edge > 0).mean(),
                n_edge_pos=int((q.edge > 0).sum())), q


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    fx = usdtwd()
    print("USD/TWD", round(fx, 3))
    rows, qrows = [], []
    for p in PAIRS:
        r, t = prints_vs_cme(p, fx)
        rows.append(r)
        t.to_csv(OUT / f"prints_{p}.csv")
        res = mis_quotes_vs_cme(p, fx)
        if res:
            qrows.append(res[0])
            res[1].to_csv(OUT / f"mis_{p}.csv")
    pd.set_option("display.width", 250)
    r = pd.DataFrame(rows)
    r.to_csv(OUT / "prints_summary.csv", index=False)
    print(r.round(2).T.to_string())
    print(passive_mm_report(fx).round(2).to_string())
    if qrows:
        q = pd.DataFrame(qrows)
        q.to_csv(OUT / "mis_summary.csv", index=False)
        print(q.round(2).T.to_string())




# ----------------------------------------------------------------------------- passive MM + CME hedge
def passive_mm(prod: str, fx: float, thetas=(2, 3, 5, 8, 12), hedge_delay_s=2, fair_mode="interp"):
    """Quote TAIFEX leg at fair +/- theta (fair = CME + trailing basis), assume fill when a print
    trades strictly through our price (we'd have had price priority over the MM), fill at our
    price, hedge on CME `hedge_delay_s` later. Hold to SOQ (convergence) -> P&L per fill =
    theta - adverse CME move between quote reference and hedge - all-in cost.
    fair_mode: 'interp' = CME 1m open->close linear interpolation at the print second (mildly
    optimistic: uses the minute's close); 'stale' = previous minute close only (pessimistic)."""
    sym, m_tw, m_us, cme_tick = PAIRS[prod]
    b = pd.read_csv(ROOT / "data" / "processed" / "bars_1s_us.csv")
    t = b[(b["prod"] == prod) & (b.leg == 0)].copy()
    t["ts"] = pd.to_datetime(t.ts - 8 * 3600, unit="s", utc=True)
    us = yahoo(sym, "1m")
    us["ts"] = us.ts.astype("datetime64[ns, UTC]")
    us = us.set_index("ts")

    def cme_at(ts: pd.Series, mode: str) -> np.ndarray:
        mstart = ts.dt.floor("min")
        o = us.open.reindex(mstart).values
        c = us.close.reindex(mstart).values
        prev_c = us.close.shift(1).reindex(mstart).values
        if mode == "stale":
            return prev_c
        frac = (ts - mstart).dt.total_seconds().values / 60.0
        return o + (c - o) * frac

    t["cme_q"] = cme_at(t.ts, fair_mode)                       # reference used to set our quote
    t["cme_h"] = cme_at(t.ts + pd.Timedelta(seconds=hedge_delay_s), "interp")  # hedge price
    t = t.dropna(subset=["cme_q", "cme_h"])
    t["basis"] = t.close - t.cme_q
    t["fair_basis"] = t.basis.rolling(300, min_periods=50).median().shift(1)
    t = t.dropna(subset=["fair_basis"])
    cost = roundtrip_cost_pts(prod, t.cme_q.median(), fx) + cme_tick / 2
    days = sorted(t.trade_date.unique())
    rows = []
    for th in thetas:
        fair = t.cme_q + t.fair_basis
        sell_fill = t.high > fair + th    # a print strictly above our offer
        buy_fill = t.low < fair - th
        # seller: sold at fair+th, buys CME at cme_h -> pnl = (fair+th) - cme_h - fair_basis
        pnl_s = (fair + th) - t.cme_h - t.fair_basis - cost
        pnl_b = t.cme_h + t.fair_basis - (fair - th) - cost
        d = pd.DataFrame({"trade_date": t.trade_date,
                          "pnl": np.where(sell_fill, pnl_s, 0.0) + np.where(buy_fill, pnl_b, 0.0),
                          "fills": sell_fill.astype(int) + buy_fill.astype(int),
                          "net_inv": sell_fill.astype(int) * -1 + buy_fill.astype(int)})
        g = d.groupby("trade_date").agg(pnl=("pnl", "sum"), fills=("fills", "sum"), inv=("net_inv", "sum")).reindex(days).fillna(0)
        rows.append((th, g))
    return rows, cost


def passive_mm_report(fx):
    out = []
    for prod in PAIRS:
        for mode in ("interp", "stale"):
            rows, cost = passive_mm(prod, fx, fair_mode=mode)
            _, m_tw, _, _ = PAIRS[prod]
            daily = pd.DataFrame({th: g.pnl for th, g in rows})
            fills = pd.DataFrame({th: g.fills for th, g in rows})
            inv = pd.DataFrame({th: g.inv.cumsum() for th, g in rows})
            # walk-forward theta: train 8 days, test 4
            oos, i, tr_n = [], 8, 8
            while i < len(daily):
                tr = daily.iloc[i - tr_n:i].sum()
                b = tr.idxmax()
                te = daily.iloc[i:i + 4]
                oos.append(te[b] if tr[b] > 0 else te[b] * 0)
                i += 4
            oos = pd.concat(oos) if oos else pd.Series(dtype=float)
            for th in daily.columns:
                out.append(dict(prod=prod, fair=mode, theta=th, cost_pts=cost, days=len(daily),
                                fills=int(fills[th].sum()), pnl_pts_per_lot=daily[th].sum(),
                                pnl_per_fill=daily[th].sum() / max(fills[th].sum(), 1),
                                ntd_per_lot=daily[th].sum() * m_tw, max_abs_inventory=int(inv[th].abs().max()),
                                wf_oos_pts=oos.sum(), wf_oos_ntd=oos.sum() * m_tw, wf_oos_days=len(oos)))
    r = pd.DataFrame(out)
    r.to_csv(OUT / "passive_mm.csv", index=False)
    return r


if __name__ == "__main__":
    main()
