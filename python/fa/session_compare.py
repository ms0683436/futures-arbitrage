"""Day session vs night session, measured separately (never pooled, never borrowing the
other session's parameters).

A. 30-day TAIFEX tick archive (trades only, 1 s): liquidity per session — lots and trades
   per hour for the front TX/MTX/TMF, share of seconds with a trade, and the gap between
   1-second last prints of MTX vs TX (the "theoretical" spread).
B. Live 5-level books (normalized events, data/md/<source>/<date>/<session>.csv):
   * bid-ask spread, top-of-book size and 5-level depth per front contract
   * quote update rate
   * executable opportunities for one hedged unit (1 TX : 4 MTX, 1 TX : 20 TMF,
     1 MTX : 5 TMF), using 5-level VWAP for the unit's lots, net of entry costs (offset) or
     entry + settlement costs (no offset): episodes per hour, duration, peak edge
   * per-session half-spread calibration -> reports/sessions/half_spreads.json, used by
     specs.py for the trade-based engine
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from fa.data import ROOT

OUT = ROOT / "reports" / "sessions"
MULT = {"TX": 200, "MTX": 50, "TMF": 10}
COMM = {"low": {"TX": 25, "MTX": 15, "TMF": 9}, "base": {"TX": 45, "MTX": 22, "TMF": 12}, "high": {"TX": 70, "MTX": 35, "TMF": 18}}
PAIRS = [("MTX", "TX", 4, 1), ("TMF", "TX", 20, 1), ("TMF", "MTX", 5, 1)]
DAY = (8 * 3600 + 45 * 60, 13 * 3600 + 45 * 60)
MAX_GAP_NS = 3_000_000_000


def session_of_sod(sod):
    return np.where((sod >= DAY[0]) & (sod <= DAY[1]), "day", "night")


# ----------------------------------------------------------------------------- A. tick archive
def archive_liquidity() -> pd.DataFrame:
    b = pd.read_csv(ROOT / "data" / "processed" / "bars_1s.csv")
    b = b[(b.leg == 0) & b["prod"].isin(list(MULT))]
    sod = b.ts % 86400
    b["session"] = session_of_sod(sod)
    hours = {"day": 5.0, "night": 14.0}
    days = b.trade_date.nunique()
    g = b.groupby(["prod", "session"]).agg(lots=("lots", "sum"), trades=("n", "sum"), secs=("ts", "size")).reset_index()
    g["lots_per_hour"] = g.lots / (g.session.map(hours) * days)
    g["trades_per_hour"] = g.trades / (g.session.map(hours) * days)
    g["share_secs_with_trade"] = g.secs / (g.session.map(hours) * 3600 * days)
    # last-print gap MTX - TX in seconds where both traded (theoretical, not executable)
    w = b[b["prod"].isin(["TX", "MTX"])].pivot_table(index=["ts", "session"], columns="prod", values="close").dropna().reset_index()
    gap = (w.MTX - w.TX).abs()
    for s in ("day", "night"):
        m = w.session == s
        g.loc[(g["prod"] == "MTX") & (g.session == s), "mtx_tx_print_gap_p50"] = gap[m].median()
        g.loc[(g["prod"] == "MTX") & (g.session == s), "mtx_tx_print_gap_p99"] = gap[m].quantile(0.99)
    g["days"] = days
    return g


# ----------------------------------------------------------------------------- B. live books
def load_md(source="mis", next_month=False) -> pd.DataFrame:
    frames = []
    for f in sorted((ROOT / "data" / "md" / source).glob("*/*.csv")):
        d = pd.read_csv(f)
        d = d[d.kind == "B"]
        d["session"] = f.stem  # day / night (file layout of every collector)
        d["file"] = f"{f.parent.name}/{f.stem}"
        frames.append(d)
    if not frames:
        return pd.DataFrame()
    d = pd.concat(frames, ignore_index=True)
    d["prod"] = d.sym.str.extract(r"^([A-Z]+)")[0]
    d["month"] = d.sym.str.extract(r"(\d{6})")[0]
    d = d[d["prod"].isin(list(MULT)) & d.sym.str.fullmatch(r"[A-Z]+\d{6}")]
    # front month per file and product
    front = d.groupby(["file", "prod"]).month.min().rename("front")
    d = d.join(front, on=["file", "prod"])
    d["leg"] = (d.month != d.front).astype(int)
    if not next_month:
        d = d[d.leg == 0]
    return d[(d.bp1 > 0) & (d.ap1 > 0)]


def book_stats(d: pd.DataFrame) -> pd.DataFrame:
    d = d.assign(spread=d.ap1 - d.bp1, top_sz=d[["bv1", "av1"]].min(axis=1),
                 depth5=d[[f"bv{i}" for i in range(1, 6)]].sum(axis=1) + d[[f"av{i}" for i in range(1, 6)]].sum(axis=1))
    rows = []
    for (sess, prod, leg), g in d.groupby(["session", "prod", "leg"]):
        # covered time = sum of gaps < 3 s between consecutive states of the whole file
        hrs = 0.0
        for f in g.file.unique():
            tl = np.unique(d.loc[d.file == f, "ts_exch"].to_numpy())
            dt = np.diff(tl)
            hrs += dt[dt < MAX_GAP_NS].sum() / 3.6e12
        rows.append(dict(session=sess, prod=prod, leg=leg, hours=hrs, book_updates_per_min=len(g) / max(hrs * 60, 1e-9),
                         spread_med=g.spread.median(), spread_p90=g.spread.quantile(0.9), spread_1tick_share=(g.spread <= 1).mean(),
                         top_size_med=g.top_sz.median(), depth5_med=g.depth5.median()))
    return pd.DataFrame(rows)


def _vwap(px: np.ndarray, sz: np.ndarray, lots: int):
    """px, sz: (N, 5) best-first. Returns (avg price, ok) for `lots`."""
    left = np.full(len(px), float(lots))
    tot = np.zeros(len(px))
    for i in range(5):
        take = np.minimum(np.where(px[:, i] > 0, sz[:, i], 0), left)
        tot += take * px[:, i]
        left -= take
    ok = left <= 0
    return np.where(ok, tot / lots, np.nan), ok


def opportunities(d: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    rows, eps = [], []
    cols_b = [f"bp{i}" for i in range(1, 6)], [f"bv{i}" for i in range(1, 6)]
    cols_a = [f"ap{i}" for i in range(1, 6)], [f"av{i}" for i in range(1, 6)]
    for file, g in d.groupby("file"):
        sess = g.session.iloc[0]
        # synchronized states: every timestamp at which any front book changed, forward-filled
        books = {p: x.drop_duplicates("ts_exch", keep="last").set_index("ts_exch") for p, x in g.groupby("prod")}
        tl = np.unique(g.ts_exch.to_numpy())
        books = {p: x.reindex(tl, method="ffill") for p, x in books.items()}
        gap_ok = np.r_[False, np.diff(tl) < MAX_GAP_NS]
        hours = np.diff(tl)[np.diff(tl) < MAX_GAP_NS].sum() / 3.6e12
        for x, y, nx, ny in PAIRS:
            if x not in books or y not in books:
                continue
            bx, by = books[x], books[y]
            for dirn in (1, -1):  # 1: sell x / buy y
                if dirn == 1:
                    ps, ok1 = _vwap(bx[cols_b[0]].to_numpy(float), bx[cols_b[1]].to_numpy(float), nx)
                    pb, ok2 = _vwap(by[cols_a[0]].to_numpy(float), by[cols_a[1]].to_numpy(float), ny)
                    gross = ps * nx * MULT[x] - pb * ny * MULT[y]
                    sell_p, sell_px, buy_p, buy_px = x, ps, y, pb
                else:
                    ps, ok1 = _vwap(by[cols_b[0]].to_numpy(float), by[cols_b[1]].to_numpy(float), ny)
                    pb, ok2 = _vwap(bx[cols_a[0]].to_numpy(float), bx[cols_a[1]].to_numpy(float), nx)
                    gross = ps * ny * MULT[y] - pb * nx * MULT[x]
                    sell_p, sell_px, buy_p, buy_px = y, ps, x, pb
                n_sell = nx if sell_p == x else ny
                n_buy = ny if sell_p == x else nx
                valid = ok1 & ok2 & gap_ok
                for scen in COMM:
                    entry = (n_sell * (COMM[scen][sell_p] + 2e-5 * sell_px * MULT[sell_p])
                             + n_buy * (COMM[scen][buy_p] + 2e-5 * buy_px * MULT[buy_p]))
                    for offset in (True, False):
                        net = gross - (entry if offset else 2 * entry)
                        pos = valid & (net > 0)
                        # episodes = runs of consecutive positive states without a data gap
                        start = pos & ~np.r_[False, pos[:-1] & gap_ok[1:]]
                        idx = np.flatnonzero(start)
                        for i in idx:
                            j = i
                            while j + 1 < len(pos) and pos[j + 1] and gap_ok[j + 1]:
                                j += 1
                            nxt = tl[j + 1] if j + 1 < len(tl) and gap_ok[j + 1] else tl[j]
                            eps.append(dict(file=file, session=sess, pair=f"{x}/{y}", dir=dirn, scen=scen, offset=offset,
                                            t0=tl[i], snapshots=j - i + 1, duration_ms=(nxt - tl[i]) / 1e6,
                                            peak_net=float(np.nanmax(net[i:j + 1]))))
                        rows.append(dict(file=file, session=sess, pair=f"{x}/{y}", dir=dirn, scen=scen, offset=offset,
                                         hours=hours, states=int(valid.sum()), episodes=len(idx),
                                         share_states_positive=float(pos.sum() / max(valid.sum(), 1))))
    return pd.DataFrame(rows), pd.DataFrame(eps)


def capital_turnover() -> pd.DataFrame:
    """Hours a unit's margin stays locked when the offset is filed as early as the rules allow
    (07:00-14:30 Mon-Fri, filed 60 s after the entry), weighted by when the market is active
    (TX trades per second of day in the 30-day archive). Night positions wait for 07:00; a
    Friday night waits for Monday."""
    b = pd.read_csv(ROOT / "data" / "processed" / "bars_1s.csv")
    b = b[(b.leg == 0) & (b["prod"] == "TX")]
    t = pd.to_datetime(b.ts, unit="s")  # ts is already Taipei wall clock
    sod = (b.ts % 86400).to_numpy()
    sess = session_of_sod(sod)
    # weekday of the trading session that the second belongs to (night after midnight -> previous day)
    wd = np.where((sess == "night") & (sod < DAY[0]), (t.dt.day_of_week.to_numpy() - 1) % 7, t.dt.day_of_week.to_numpy())
    hold = np.where(sess == "day", 60 / 3600,
                    np.where(sod >= 15 * 3600, (24 * 3600 - sod + 7 * 3600) / 3600, (7 * 3600 - sod) / 3600))
    hold = hold + np.where((sess == "night") & (wd == 4), 48.0, 0.0)  # Friday night -> Monday 07:00
    w = b.n.to_numpy(float)
    rows = []
    for s_ in ("day", "night"):
        m = sess == s_
        rows.append(dict(session=s_, hold_hours_trade_weighted=float(np.average(hold[m], weights=w[m])),
                         hold_hours_median=float(np.median(hold[m])),
                         hold_hours_max=float(hold[m].max())))
    return pd.DataFrame(rows)


def bursts(eps: pd.DataFrame, gap_s=60) -> pd.DataFrame:
    """Episodes are not independent: a fast move produces many in a row. A burst = episodes of
    the same session/pair/scenario less than `gap_s` apart."""
    rows = []
    for k, g in eps.groupby(["session", "pair", "scen", "offset"]):
        t = np.sort(g.t0.to_numpy())
        nb = 1 + int((np.diff(t) > gap_s * 1e9).sum()) if len(t) else 0
        lab = np.r_[0, np.cumsum(np.diff(t) > gap_s * 1e9)]
        rows.append(dict(zip(["session", "pair", "scen", "offset"], k), bursts=nb,
                         largest_burst_share=float(np.bincount(lab).max() / len(t))))
    return pd.DataFrame(rows)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 200)
    a = archive_liquidity()
    a.to_csv(OUT / "archive_liquidity.csv", index=False)
    print(a.round(2).to_string())
    ct = capital_turnover()
    ct.to_csv(OUT / "capital_turnover.csv", index=False)
    print(ct.round(2).to_string())
    d_all = load_md("mis", next_month=True)
    if d_all.empty:
        print("no live book data")
        return
    d = d_all[d_all.leg == 0]
    bs = book_stats(d_all)
    bs.to_csv(OUT / "book_stats.csv", index=False)
    print(bs.round(2).to_string())
    # per-session half-spread calibration (median spread / 2): {"day": {"TX0": .., "TX1": ..}, ...}
    cal = {s: {f"{r.prod}{r.leg}": float(r.spread_med) / 2 for r in x.itertuples()} for s, x in bs.groupby("session")}
    (OUT / "half_spreads.json").write_text(json.dumps(cal, indent=1))
    opp, eps = opportunities(d)
    opp.to_csv(OUT / "opportunities.csv", index=False)
    eps.to_csv(OUT / "episodes.csv", index=False)
    s = opp.groupby(["session", "pair", "scen", "offset"]).agg(hours=("hours", "sum"), episodes=("episodes", "sum")).reset_index()
    # hours are per file and per pair/dir: count each file once per (pair, dir) -> divide by 2 directions
    s["hours"] = s.hours / 2
    s["episodes_per_hour"] = s.episodes / s.hours
    if not eps.empty:
        e = eps.groupby(["session", "pair", "scen", "offset"]).agg(
            dur_med_ms=("duration_ms", "median"), dur_p90_ms=("duration_ms", lambda v: v.quantile(0.9)),
            single_snapshot_share=("snapshots", lambda v: (v == 1).mean()), peak_net_med=("peak_net", "median"),
            peak_net_sum=("peak_net", "sum")).reset_index()
        s = s.merge(e, on=["session", "pair", "scen", "offset"], how="left")
        s = s.merge(bursts(eps), on=["session", "pair", "scen", "offset"], how="left")
    s.to_csv(OUT / "opportunity_summary.csv", index=False)
    print(s.round(2).to_string())


if __name__ == "__main__":
    main()
