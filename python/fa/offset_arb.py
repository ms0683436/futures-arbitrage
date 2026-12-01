"""Executable TX/MTX/TMF arbitrage on live 5-level TAIFEX MIS books, with TAIFEX 部位互抵.

What changes with 部位互抵 (TAIFEX trader FAQ Q35-40): same-account, same-month opposite
positions in the contract ratio (TX:MTX:TMF = 1:4:20, MTX:TMF = 1:5) can be offset through the
broker. Both legs are closed at the same day's settlement price and no commission is charged.
The futures transaction tax is levied on trades and on final settlement, and an offset is
neither. A completed unit therefore locks its entry edge, and **only the entry costs are paid**.
Without offsetting, the unit is held to final settlement (tax + settlement commission on both
legs) or closed with a second trade.

Simulation per poll t (one MIS response = one synchronized snapshot of all symbols):
1. Signal: walk the 5 levels and find the unit count q* that maximises
   (sell VWAP - buy VWAP) x notional - entry costs. Trade only if that is > 0.
2. Orders: IOC limit orders at the worst level used, sized q* x ratio, executed against
   the book of the first snapshot received >= `latency_s` after t. latency_s = 0 is the
   oracle (fills on the very snapshot that showed the opportunity).
3. Fills: each leg fills only against depth at or better than its limit. That leaves
   partial fills and unequal legs. Lots that do not form complete units are unwound at the
   next snapshot by crossing the book, at full cost. Three execution policies are tested:
   "both" sends both IOC orders at once. "small_first" and "big_first" send the IOC on one
   leg, then hedge whatever filled on the other leg at market on the next snapshot.
4. One execution per episode, i.e. per run of consecutive polls showing the opportunity in
   the same direction. Liquidity we took is not counted twice.
5. Staleness: a snapshot is used only if both legs come from a successful poll and the gap
   to the previous poll is < `max_gap_s`. A gap longer than that means a collector or
   network outage, and the opportunity "persisting" across it is meaningless.
"""
from __future__ import annotations

import itertools

import numpy as np
import pandas as pd
import polars as pl

from fa.data import LIVE, ROOT, load_mis

OUT = ROOT / "reports" / "offset"
MULT = {"TX": 200, "MTX": 50, "TMF": 10}
COMM = {"low": {"TX": 25, "MTX": 15, "TMF": 9}, "base": {"TX": 45, "MTX": 22, "TMF": 12}, "high": {"TX": 70, "MTX": 35, "TMF": 18}}
TAX = 2e-5
PAIRS = [("MTX", "TX", 4, 1), ("TMF", "TX", 20, 1), ("TMF", "MTX", 5, 1)]
CODE = {"TXF": "TX", "MXF": "MTX", "TMF": "TMF"}
LV = range(1, 6)
# both: IOC on both legs at once; small_first / big_first: IOC on one leg, hedge the filled
# quantity on the other leg at market on the next snapshot (no legging from a missed IOC)
POLICIES = ("both", "small_first", "big_first")


def side_cost(p: str, px: float, scen: str) -> float:
    return COMM[scen][p] + TAX * px * MULT[p]


def books(night: bool) -> tuple[dict[str, pd.DataFrame], np.ndarray]:
    """Per product: front-month 5-level book forward-filled onto the poll timeline."""
    m = load_mis()
    m = m.filter(~pl.col("symbol").str.contains("/") & pl.col("symbol").str.ends_with("-M" if night else "-F"))
    m = m.with_columns(prod=pl.col("symbol").str.slice(0, 3).replace(CODE), month=pl.col("symbol").str.slice(3, 2))
    m = m.filter(pl.col("prod").is_in(list(MULT)))
    front = m.group_by("prod", "month").agg(v=pl.col("CTotalVolume").max()).sort("v", descending=True).group_by("prod").first()
    m = m.join(front.select("prod", "month"), on=["prod", "month"])
    cols = [f"C{s}{k}{i}" for s in ("Bid", "Ask") for k in ("Price", "Size") for i in LV]
    pdf = m.select(["recv_ns", "prod"] + cols).to_pandas()
    # poll timeline: heartbeat file where available, else union of change times
    polls = []
    for f in sorted(LIVE.glob(f"*/polls_{'night' if night else 'day'}.csv")):
        p = pd.read_csv(f)
        polls.append(p.loc[p.ok == 1, "recv_ns"].to_numpy())
    tl = np.unique(np.concatenate(polls + [pdf.recv_ns.to_numpy()]))
    out = {}
    for prod, g in pdf.groupby("prod"):
        g = g.sort_values("recv_ns").drop_duplicates("recv_ns", keep="last").set_index("recv_ns")
        out[prod] = g.reindex(tl, method="ffill")
    return out, tl


def walk(px: np.ndarray, sz: np.ndarray, lots: int):
    """Fill `lots` against levels (best first). Returns (filled, notional_px_sum, worst_px)."""
    filled, tot, worst = 0, 0.0, np.nan
    for p, s in zip(px, sz):
        if filled >= lots or not (p > 0 and s > 0):
            break
        q = min(lots - filled, int(s))
        filled += q
        tot += q * p
        worst = p
    return filled, tot, worst


def lvl(b: pd.DataFrame, i: int, side: str):
    return (b[[f"C{side}Price{k}" for k in LV]].iloc[i].to_numpy(float), b[[f"C{side}Size{k}" for k in LV]].iloc[i].to_numpy(float))


def best_q(bx, by, nx, ny, x, y, scen, offset, qmax=10):
    """Sell x (hit bids), buy y (lift asks). Returns (q*, net*, lim_x, lim_y)."""
    best = (0, 0.0, np.nan, np.nan)
    for q in range(1, qmax + 1):
        fx, sx, wx = walk(*bx, q * nx)
        fy, sy, wy = walk(*by, q * ny)
        if fx < q * nx or fy < q * ny:
            break
        edge = sx * MULT[x] - sy * MULT[y]
        mx, my = sx / (q * nx), sy / (q * ny)
        cost = q * (nx * side_cost(x, mx, scen) + ny * side_cost(y, my, scen))
        if not offset:  # held to final settlement: tax + settlement commission on both legs
            cost *= 2
        net = edge - cost
        if net > best[1]:
            best = (q, net, wx, wy)
    return best


def fill_limit(px, sz, lots, lim, sell: bool):
    ok = (px >= lim) if sell else (px <= lim)
    return walk(px[ok], sz[ok], lots)


def simulate(night: bool, latency_s=(0.0, 0.5, 1.0), max_gap_s=3.0, scens=("low", "base", "high")) -> pd.DataFrame:
    bk, tl = books(night)
    if not bk:
        return pd.DataFrame()
    gap_ok = np.r_[False, np.diff(tl) < max_gap_s * 1e9]
    rows, trades = [], []
    for (x, y, nx, ny), scen, offset in itertools.product(PAIRS, scens, (True, False)):
        bx_all, by_all = bk[x], bk[y]
        valid = gap_ok & bx_all["CBidPrice1"].gt(0).to_numpy() & by_all["CAskPrice1"].gt(0).to_numpy()
        valid &= bx_all["CAskPrice1"].gt(0).to_numpy() & by_all["CBidPrice1"].gt(0).to_numpy()
        idx = np.flatnonzero(valid)
        # cheap pre-filter: top-of-book edge must beat the per-unit cost to be worth walking
        bxp, axp = bx_all["CBidPrice1"].to_numpy(), bx_all["CAskPrice1"].to_numpy()
        byp, ayp = by_all["CBidPrice1"].to_numpy(), by_all["CAskPrice1"].to_numpy()
        for d in (1, -1):  # +1: sell x / buy y ; -1: buy x / sell y
            top = (bxp - ayp) if d == 1 else (byp - axp)
            cand = [i for i in idx if top[i] > 0]
            signals = []
            for i in cand:
                if d == 1:
                    q, net, lx, ly = best_q(lvl(bx_all, i, "Bid"), lvl(by_all, i, "Ask"), nx, ny, x, y, scen, offset)
                else:
                    q, net, ly, lx = best_q(lvl(by_all, i, "Bid"), lvl(bx_all, i, "Ask"), ny, nx, y, x, scen, offset)
                if q > 0:
                    signals.append((i, q, net, lx, ly))
            # episodes: consecutive polls
            ep, last = [], -10
            for s in signals:
                if s[0] != last + 1:
                    ep.append(s)
                last = s[0]
            for L, policy in itertools.product(latency_s, POLICIES):
                for (i, q, net_obs, lx, ly) in ep:
                    j = int(np.searchsorted(tl, tl[i] + L * 1e9)) if L > 0 else i
                    if j >= len(tl) or not valid[j] or (tl[j] - tl[i]) > (L + max_gap_s) * 1e9:
                        continue
                    sell_leg, buy_leg = (x, y) if d == 1 else (y, x)
                    ns, nb = (nx, ny) if d == 1 else (ny, nx)
                    bs, bb = bk[sell_leg], bk[buy_leg]
                    ls, lb = (lx, ly) if d == 1 else (ly, lx)
                    k = min(j + 1, len(tl) - 1)
                    first = {"small_first": x, "big_first": y}.get(policy)
                    if first is None:  # both IOC limit orders at once
                        fs, ss, _ = fill_limit(*lvl(bs, j, "Bid"), q * ns, ls, True)
                        fb, sb, _ = fill_limit(*lvl(bb, j, "Ask"), q * nb, lb, False)
                    elif first == sell_leg:  # IOC on the sell leg; hedge only what filled, at market, next snapshot
                        fs, ss, _ = fill_limit(*lvl(bs, j, "Bid"), q * ns, ls, True)
                        need = (fs // ns) * nb
                        fb, sb, _ = walk(*lvl(bb, k, "Ask"), need)
                        sb += (need - fb) * (bb["CAskPrice5"].iloc[k] + 5)
                        fb = need
                    else:  # IOC on the buy leg first
                        fb, sb, _ = fill_limit(*lvl(bb, j, "Ask"), q * nb, lb, False)
                        need = (fb // nb) * ns
                        fs, ss, _ = walk(*lvl(bs, k, "Bid"), need)
                        ss += (need - fs) * (bs["CBidPrice5"].iloc[k] - 5)
                        fs = need
                    m_units = min(fs // ns, fb // nb)
                    cost = 0.0
                    if fs:
                        cost += fs * side_cost(sell_leg, ss / fs, scen)
                    if fb:
                        cost += fb * side_cost(buy_leg, sb / fb, scen)
                    if not offset and m_units:
                        cost += m_units * (ns * side_cost(sell_leg, ss / fs, scen) + nb * side_cost(buy_leg, sb / fb, scen))
                    cash = ss * MULT[sell_leg] - sb * MULT[buy_leg]
                    # unwind unmatched lots at the next snapshot by crossing the book
                    rs, rb = fs - m_units * ns, fb - m_units * nb
                    if rs:  # we are short rs lots of sell_leg -> buy back at asks
                        f, tot, _ = walk(*lvl(bs, k, "Ask"), rs)
                        tot += (rs - f) * (bs["CAskPrice5"].iloc[k] + 5)  # beyond 5 levels: worst + 5 ticks
                        cash -= tot * MULT[sell_leg]
                        cost += rs * side_cost(sell_leg, tot / rs, scen)
                    if rb:  # long rb lots of buy_leg -> sell at bids
                        f, tot, _ = walk(*lvl(bb, k, "Bid"), rb)
                        tot += (rb - f) * (bb["CBidPrice5"].iloc[k] - 5)
                        cash += tot * MULT[buy_leg]
                        cost += rb * side_cost(buy_leg, tot / rb, scen)
                    trades.append(dict(pair=f"{x}/{y}", night=night, scen=scen, offset=offset, latency_s=L, policy=policy,
                                       dir=d, t=pd.Timestamp(tl[i], tz="UTC").tz_convert("Asia/Taipei"), q_signal=q,
                                       net_observed=net_obs, units_matched=m_units, legged=int(bool(rs or rb)),
                                       pnl=cash - cost, notional_units=q))
            n_obs = len(idx)
        rows.append(dict(pair=f"{x}/{y}", night=night, scen=scen, offset=offset, polls=n_obs))
    return pd.DataFrame(trades), pd.DataFrame(rows), tl


def summarize(tr: pd.DataFrame, polls: pd.DataFrame, hours: float) -> pd.DataFrame:
    if tr.empty:
        return pd.DataFrame()
    g = tr.groupby(["pair", "night", "scen", "offset", "latency_s", "policy"])
    s = g.agg(episodes=("pnl", "size"), units_signalled=("q_signal", "sum"), units_filled=("units_matched", "sum"),
              legged=("legged", "sum"), pnl=("pnl", "sum"), obs_edge=("net_observed", "sum")).reset_index()
    s["fill_ratio"] = s.units_filled / s.units_signalled
    s["pnl_per_episode"] = s.pnl / s.episodes
    s["pnl_per_hour"] = s.pnl / hours
    return s


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    allt, alls = [], []
    for night in (True, False):
        res = simulate(night)
        if isinstance(res, pd.DataFrame):
            continue
        tr, polls, tl = res
        dt = np.diff(tl)
        hours = dt[dt < 3e9].sum() / 3.6e12
        allt.append(tr)
        s = summarize(tr, polls, hours)
        s["hours"] = hours
        alls.append(s)
    tr = pd.concat(allt) if allt else pd.DataFrame()
    s = pd.concat(alls) if alls else pd.DataFrame()
    tr.to_csv(OUT / "mis_offset_trades.csv", index=False)
    s.to_csv(OUT / "mis_offset_summary.csv", index=False)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_rows", 200)
    print(s.round(2).to_string())
    return s


if __name__ == "__main__":
    main()
