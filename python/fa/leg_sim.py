"""Leg-risk simulation on recorded 5-level books (data/md/<source>/<date>/<session>.csv).

Opportunities are found the way session_compare.opportunities finds them: one full hedged
unit (1 TX : 4 MTX, 1 TX : 20 TMF, 1 MTX : 5 TMF) at 5-level VWAP, net of entry costs > 0.
We react once per episode, W ms after it began (`--waits`: only if the crossing is still
there then; W = 0 acts on its first book state):

* both legs go out as IOC limit orders, each limited at the worst level it needed, and
  reach the exchange D ms after the decision time (D = feed latency + decision + order
  path, counted from exchange time);
* each leg fills from the book as it stands at arrival, within its limit (partial fills
  allowed, better prices kept);
* if the legs end up unbalanced, the missing lots go out at market and fill from the book
  D ms later (at least 5 ms: we must first see the fill report), completing the unit;
* P&L uses the prices actually filled, with commission and tax on every lot traded.
  `pnl` charges entry costs only (the unit is later closed by an opposite opportunity, as
  in the `offset` case of the other reports); `pnl_settle` also pays the same costs again
  to hold the unit to settlement.

There is no queue position and no competition inside a millisecond: the book at arrival
already shows what others took before us, but if a faster trader arrives together with us
we still fill. So for a given D this is an upper bound.

    python -m fa.leg_sim [--source shioaji] [--delays 0,5,10,20,50,100,200] [--scen low,base]
                         [--waits 0,20,50,100,200]
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import numpy as np
import pandas as pd

from fa.data import ROOT
from fa.session_compare import COMM, MAX_GAP_NS, MULT, PAIRS, _vwap

OUT = ROOT / "reports" / "leg_sim"
BP, BV = [f"bp{i}" for i in range(1, 6)], [f"bv{i}" for i in range(1, 6)]
AP, AV = [f"ap{i}" for i in range(1, 6)], [f"av{i}" for i in range(1, 6)]
TICK = 1.0  # TX, MTX and TMF all trade in 1-point ticks


def load_books(f: Path):
    """Front-month books of one file on a common timeline, forward-filled."""
    d = pd.read_csv(f, on_bad_lines="skip")
    d = d[(d.kind == "B") & d.av5.notna()]
    d = d.assign(prod=d.sym.str.extract(r"^([A-Z]+)\d{6}$")[0], month=d.sym.str[-6:])
    d = d[d["prod"].isin(list(MULT))]
    d = d[d.month == d.groupby("prod").month.transform("min")]
    d = d[(d.bp1 > 0) & (d.ap1 > 0)]
    # live files are not in exchange-time order: sort, then keep the last state per timestamp
    d = d.sort_values(["ts_exch", "ts_recv"], kind="stable")
    tl = np.unique(d.ts_exch.to_numpy())
    books = {}
    for p, x in d.groupby("prod"):
        x = x.drop_duplicates("ts_exch", keep="last").set_index("ts_exch").reindex(tl, method="ffill")
        books[p] = {k: x[c].to_numpy(float) for k, c in (("bp", BP), ("bv", BV), ("ap", AP), ("av", AV))}
    return tl, books


def take(book, k, buy: bool, lots: int, limit=None, market=False):
    """Fill `lots` from the book at state k. Returns (filled, notional in points, worst px)."""
    px = book["ap" if buy else "bp"][k]
    sz = book["av" if buy else "bv"][k]
    left, notional, worst = lots, 0.0, np.nan
    for i in range(5):
        p = px[i]
        if not p > 0:
            break
        if limit is not None and (p > limit if buy else p < limit):
            break
        q = min(sz[i], left)
        if q <= 0:
            continue
        notional += q * p
        left -= q
        worst = p
        if left == 0:
            break
    if market and left > 0:  # beyond the 5 visible levels: one tick past the last one
        last = np.nanmax(px) if buy else np.nanmin(np.where(px > 0, px, np.nan))
        if not np.isfinite(last):
            last = worst
        p = last + TICK if buy else last - TICK
        notional += left * p
        worst, left = p, 0
    return lots - left, notional, worst


def cost(prod: str, scen: str, lots: float, avg_px: float) -> float:
    return lots * (COMM[scen][prod] + 2e-5 * avg_px * MULT[prod]) if lots else 0.0


def simulate_file(f: Path, delays, scens, waits=(0,)):
    tl, books = load_books(f)
    gap_ok = np.r_[False, np.diff(tl) < MAX_GAP_NS]
    rows = []
    for x, y, nx, ny in PAIRS:
        if x not in books or y not in books:
            continue
        bx, by = books[x], books[y]
        for dirn in (1, -1):  # 1: sell x / buy y
            if dirn == 1:
                s_p, s_b, n_s, b_p, b_b, n_b = x, bx, nx, y, by, ny
            else:
                s_p, s_b, n_s, b_p, b_b, n_b = y, by, ny, x, bx, nx
            ps, ok1 = _vwap(s_b["bp"], s_b["bv"], n_s)
            pb, ok2 = _vwap(b_b["ap"], b_b["av"], n_b)
            gross = ps * n_s * MULT[s_p] - pb * n_b * MULT[b_p]
            valid = ok1 & ok2 & gap_ok
            for scen in scens:
                entry = (n_s * (COMM[scen][s_p] + 2e-5 * ps * MULT[s_p])
                         + n_b * (COMM[scen][b_p] + 2e-5 * pb * MULT[b_p]))
                net = gross - entry
                pos = valid & (net > 0)
                cont = pos & np.r_[False, pos[:-1]] & gap_ok  # state continues the previous run
                starts = np.flatnonzero(pos & ~cont)
                ends = np.r_[starts[1:], len(pos)]
                for i, e in zip(starts, ends):
                    j = i + int(np.argmin(np.r_[cont[i + 1:e], False]))  # last state of the run
                    dur_ms = (tl[min(j + 1, len(tl) - 1)] - tl[i]) / 1e6
                    for W in waits:
                        if dur_ms <= W:  # gone before we would act
                            continue
                        tr = tl[i] + W * 1_000_000  # decision time: the crossing has lasted W ms
                        k0 = np.searchsorted(tl, tr, "right") - 1
                        _, _, lim_s = take(s_b, k0, False, n_s)
                        _, _, lim_b = take(b_b, k0, True, n_b)
                        for D in delays:
                            k = np.searchsorted(tl, tr + D * 1_000_000, "right") - 1
                            if not gap_ok[k0 + 1:k + 1].all():
                                continue
                            fs, vs, _ = take(s_b, k, False, n_s, limit=lim_s)
                            fb, vb, _ = take(b_b, k, True, n_b, limit=lim_b)
                            chased = (n_s - fs) + (n_b - fb)
                            if fs == 0 and fb == 0:
                                outcome, done = "none", False
                            elif chased == 0:
                                outcome, done = "both", True
                            else:
                                outcome, done = ("partial" if fs and fb else "one_leg"), True
                                k2 = np.searchsorted(tl, tr + (D + max(D, 5)) * 1_000_000, "right") - 1
                                if n_s - fs:
                                    vs += take(s_b, k2, False, n_s - fs, market=True)[1]
                                if n_b - fb:
                                    vb += take(b_b, k2, True, n_b - fb, market=True)[1]
                            if done:
                                c = cost(s_p, scen, n_s, vs / n_s) + cost(b_p, scen, n_b, vb / n_b)
                                pnl = vs * MULT[s_p] - vb * MULT[b_p] - c
                                pnl_settle = pnl - c
                            else:
                                pnl = pnl_settle = 0.0
                            rows.append(dict(file=f"{f.parent.name}/{f.stem}", session=f.stem, pair=f"{x}/{y}", dir=dirn,
                                             scen=scen, wait_ms=W, delay_ms=D, t0=int(tl[i]), dur_ms=dur_ms,
                                             theo_net=float(net[k0]), outcome=outcome, chased_lots=int(chased),
                                             pnl=float(pnl), pnl_settle=float(pnl_settle)))
    return pd.DataFrame(rows)


def summarize(r: pd.DataFrame) -> pd.DataFrame:
    n_files = r.groupby("session").file.nunique().rename("files")
    g = r.groupby(["session", "pair", "scen", "wait_ms", "delay_ms"])
    s = g.agg(attempts=("pnl", "size"),
              both=("outcome", lambda v: (v == "both").mean()),
              one_leg=("outcome", lambda v: (v == "one_leg").mean()),
              partial=("outcome", lambda v: (v == "partial").mean()),
              none=("outcome", lambda v: (v == "none").mean()),
              theo_sum=("theo_net", "sum"),
              pnl_mean=("pnl", "mean"),
              pnl_p05=("pnl", lambda v: v.quantile(0.05)),
              pnl_min=("pnl", "min"),
              pnl_sum=("pnl", "sum"),
              pnl_settle_sum=("pnl_settle", "sum")).reset_index()
    s = s.join(n_files, on="session")
    for c in ("theo_sum", "pnl_sum", "pnl_settle_sum"):
        s[c.replace("_sum", "_per_session")] = s[c] / s.files
    return s


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", default="shioaji")
    ap.add_argument("--delays", default="0,5,10,20,50,100,200")
    ap.add_argument("--scen", default="low,base")
    ap.add_argument("--waits", default="0", help="ms the crossing must last before we act")
    a = ap.parse_args()
    delays = [int(v) for v in a.delays.split(",")]
    scens = a.scen.split(",")
    waits = [int(v) for v in a.waits.split(",")]
    now = time.time()
    files = [f for f in sorted((ROOT / "data" / "md" / a.source).glob("*/*.csv"))
             if now - f.stat().st_mtime > 300]  # skip the file a running collector is writing
    parts = []
    for f in files:
        t = time.time()
        parts.append(simulate_file(f, delays, scens, waits))
        print(f"{f.parent.name}/{f.stem}: {len(parts[-1])} rows in {time.time() - t:.0f}s", flush=True)
    r = pd.concat(parts, ignore_index=True)
    OUT.mkdir(parents=True, exist_ok=True)
    r.to_csv(OUT / "attempts.csv", index=False)
    s = summarize(r)
    s.to_csv(OUT / "summary.csv", index=False)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 500)
    cols = ["session", "pair", "scen", "wait_ms", "delay_ms", "attempts", "both", "one_leg", "partial", "none",
            "pnl_mean", "pnl_p05", "theo_per_session", "pnl_per_session", "pnl_settle_per_session"]
    print(s[cols].round(2).to_string(index=False))
    # how the outcome depends on how long the opportunity lasted
    r["dur"] = pd.cut(r.dur_ms, [-1, 10, 50, 100, 1000, np.inf], labels=["<10", "10-50", "50-100", "100-1000", ">=1000"])
    b = (r.groupby(["session", "pair", "scen", "wait_ms", "delay_ms", "dur"], observed=True)
         .agg(attempts=("pnl", "size"), both=("outcome", lambda v: (v == "both").mean()),
              theo_mean=("theo_net", "mean"), pnl_mean=("pnl", "mean"), pnl_sum=("pnl", "sum")).reset_index())
    b.to_csv(OUT / "by_duration.csv", index=False)
    print(f"written: {OUT / 'attempts.csv'}, {OUT / 'summary.csv'}, {OUT / 'by_duration.csv'}")


if __name__ == "__main__":
    main()
