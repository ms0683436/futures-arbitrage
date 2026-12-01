"""Quote-based (executable) analysis on live TAIFEX MIS book snapshots.

1. Calibrates half-spreads per contract/session (fed to the Rust fill model).
2. Measures *executable* TX/MTX/TMF arbitrage: e.g. sell 4 MTX at bid, buy 1 TX at ask,
   using snapshots received in the same poll (so no cross-time look-ahead).
"""
from __future__ import annotations

import json
import sys

import numpy as np
import polars as pl

from fa.data import ROOT, load_mis

COST_PTS = {  # one side, index points, base scenario at ~41,500 (tax + commission)/multiplier
    "TX": (41_500 * 200 * 2e-5 + 45) / 200,
    "MTX": (41_500 * 50 * 2e-5 + 22) / 50,
    "TMF": (41_500 * 10 * 2e-5 + 12) / 10,
}
PAIRS = [("MTX", "TX"), ("TMF", "TX"), ("TMF", "MTX")]


def prep(df: pl.DataFrame) -> pl.DataFrame:
    df = df.with_columns(
        prod=pl.col("symbol").str.slice(0, 3).replace({"TXF": "TX", "MXF": "MTX"}),
        month=pl.col("symbol").str.slice(3, 2),
        night=pl.col("symbol").str.ends_with("-M"),
        spread=pl.col("CAskPrice1") - pl.col("CBidPrice1"),
        is_spread_book=pl.col("symbol").str.contains("/"),
    )
    return df.filter(pl.col("CBidPrice1") > 0, pl.col("CAskPrice1") > 0)


def spreads(df: pl.DataFrame) -> pl.DataFrame:
    return (
        df.group_by("symbol", "prod", "night")
        .agg(
            n=pl.len(),
            spread_med=pl.col("spread").median(),
            spread_mean=pl.col("spread").mean(),
            spread_p90=pl.col("spread").quantile(0.9),
            bid_sz_med=pl.col("CBidSize1").median(),
            ask_sz_med=pl.col("CAskSize1").median(),
        )
        .sort("symbol")
    )


def executable(df: pl.DataFrame) -> pl.DataFrame:
    df = df.filter(~pl.col("is_spread_book"))
    # front month per product = month code with the largest volume
    front = df.group_by("prod", "month").agg(v=pl.col("CTotalVolume").max()).sort("v", descending=True).group_by("prod").first()
    f = df.join(front.select("prod", "month"), on=["prod", "month"])
    # state per poll (recv_ns): last known book per product, forward-filled across polls
    wide = (
        f.select("recv_ns", "prod", "CBidPrice1", "CAskPrice1", "CBidSize1", "CAskSize1")
        .pivot(on="prod", index="recv_ns", values=["CBidPrice1", "CAskPrice1", "CBidSize1", "CAskSize1"], aggregate_function="last")
        .sort("recv_ns")
    )
    wide = wide.with_columns([pl.col(c).forward_fill() for c in wide.columns if c != "recv_ns"]).drop_nulls()
    rows = []
    for small, big in PAIRS:
        ratio = {"MTX": 4, "TMF": 20}[small] if big == "TX" else 5
        b_s, a_s = wide[f"CBidPrice1_{small}"], wide[f"CAskPrice1_{small}"]
        b_b, a_b = wide[f"CBidPrice1_{big}"], wide[f"CAskPrice1_{big}"]
        sell_small = (b_s - a_b).to_numpy()  # sell small at bid, buy big at ask
        buy_small = (b_b - a_s).to_numpy()  # buy small at ask, sell big at bid
        edge = np.maximum(sell_small, buy_small)
        rt_cost = 2 * (COST_PTS[small] + COST_PTS[big])  # open + close (or settle), both legs
        mid_dev = ((b_s + a_s) / 2 - (b_b + a_b) / 2).to_numpy()
        # depth: lots available at top of book on the small leg vs lots needed per unit
        sz = np.where(sell_small >= buy_small, wide[f"CBidSize1_{small}"].to_numpy(), wide[f"CAskSize1_{small}"].to_numpy())
        rows.append(
            dict(
                pair=f"{small}/{big}",
                ratio=ratio,
                polls=len(edge),
                mid_dev_sd=float(np.std(mid_dev)),
                mid_dev_p99_abs=float(np.percentile(np.abs(mid_dev), 99)),
                exec_edge_max=float(edge.max()),
                exec_edge_p99=float(np.percentile(edge, 99)),
                frac_edge_gt0=float((edge > 0).mean()),
                frac_edge_gt_cost=float((edge > rt_cost).mean()),
                roundtrip_cost_pts=rt_cost,
                frac_gt_cost_with_depth=float(((edge > rt_cost) & (sz >= ratio)).mean()),
            )
        )
    return pl.DataFrame(rows)


def main(pattern="*/mis_*.csv"):
    df = prep(load_mis(pattern))
    out = ROOT / "reports" / "mis"
    out.mkdir(parents=True, exist_ok=True)
    sp = spreads(df)
    sp.write_csv(out / "spreads.csv")
    pl.Config.set_tbl_rows(40)
    pl.Config.set_tbl_cols(20)
    print(sp)
    res = []
    for night in (False, True):
        sub = df.filter(pl.col("night") == night)
        if sub.height < 100:
            continue
        ex = executable(sub).with_columns(session=pl.lit("night" if night else "day"))
        res.append(ex)
    if res:
        ex = pl.concat(res)
        ex.write_csv(out / "executable_inter.csv")
        print(ex)
    # half-spread calibration for Rust (median spread / 2 per product & leg & session)
    cal = {}
    for r in sp.iter_rows(named=True):
        cal[r["symbol"]] = r["spread_med"] / 2
    (out / "half_spreads.json").write_text(json.dumps(cal, indent=1))


if __name__ == "__main__":
    main(*(sys.argv[1:] or []))
