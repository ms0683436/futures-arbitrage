"""Report figures (static PNG, light theme, reference categorical palette)."""
from __future__ import annotations

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import polars as pl

from fa.data import ROOT, load_mis

FIG = ROOT / "reports" / "figures"
BLUE, ORANGE = "#257de0", "#f47230"
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"
plt.rcParams.update({
    "font.size": 10, "axes.edgecolor": INK2, "axes.labelcolor": INK, "xtick.color": INK2, "ytick.color": INK2,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6, "axes.spines.top": False, "axes.spines.right": False,
    "figure.facecolor": "white", "axes.facecolor": "white", "savefig.dpi": 160,
})


def fig_theory_vs_exec():
    """Per-trade net P&L of the same MTX/TX rule under progressively realistic execution."""
    s = pd.read_csv(ROOT / "reports" / "inter" / "summary.csv").set_index("id")
    def per_unit(cid):
        r = s.loc[cid]
        return r.net / r.units_traded / 200
    labels = ["Oracle: same-second\nclose, no spread", "Oracle: same-second\nclose, MIS spread",
              "Engine: 1 s latency\noptimistic spread", "Engine: 1 s latency\nMIS spread"]
    # oracle numbers from the zero-latency bound (th=8, base cost), see report section 3.1
    vals = [8.24, 2.24, per_unit("MTX-TX|TakerTaker|lat1|base|opt|th8|zero"), per_unit("MTX-TX|TakerTaker|lat1|base|cal|th8|zero")]
    fig, ax = plt.subplots(figsize=(7.2, 3.6))
    bars = ax.bar(labels, vals, color=BLUE, width=0.55)
    ax.axhline(0, color=INK2, lw=0.8)
    for b, v in zip(bars, vals):
        ax.text(b.get_x() + b.get_width() / 2, v + (0.3 if v >= 0 else -0.3), f"{v:+.2f}", ha="center",
                va="bottom" if v >= 0 else "top", color=INK, fontsize=9)
    ax.set_ylim(min(vals) - 1.5, max(vals) + 1.5)
    ax.set_ylabel("Net P&L per trade (TX points)")
    ax.set_title("MTX vs TX arbitrage (threshold 8 pts): the edge disappears once execution is realistic",
                 fontsize=10, loc="left", color=INK)
    ax.grid(axis="x", visible=False)
    fig.tight_layout()
    fig.savefig(FIG / "1_theory_vs_executable.png")


def fig_deviation_vs_executable():
    b = pl.read_csv(ROOT / "data" / "processed" / "bars_1s.csv").filter(pl.col("leg") == 0)
    w = b.pivot(on="prod", index=["trade_date", "ts"], values="close").sort("ts")
    w = w.with_columns([pl.col(c).forward_fill().over("trade_date") for c in ["TX", "MTX"]]).drop_nulls(["TX", "MTX"])
    dev = (w["MTX"] - w["TX"]).to_numpy()
    m = load_mis()
    m = m.filter(pl.col("symbol").is_in(["MXFL6-M", "TXFL6-M", "MXFL6-F", "TXFL6-F"]) & (pl.col("CBidPrice1") > 0))
    m = m.with_columns(prod=pl.col("symbol").str.slice(0, 3))
    wq = (m.pivot(on="prod", index="recv_ns", values=["CBidPrice1", "CAskPrice1"], aggregate_function="last").sort("recv_ns"))
    wq = wq.with_columns([pl.col(c).forward_fill() for c in wq.columns]).drop_nulls()
    ex = np.maximum((wq["CBidPrice1_MXF"] - wq["CAskPrice1_TXF"]).to_numpy(), (wq["CBidPrice1_TXF"] - wq["CAskPrice1_MXF"]).to_numpy())
    cost = 4.65
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.4), sharey=False)
    for ax, x, title in [(axes[0], np.abs(dev), f"Last-trade |MTX - TX|, 1 s bars, 30 days (n={len(dev):,})"),
                         (axes[1], ex, f"Executable edge on live books (MIS, n={len(ex):,} polls)")]:
        bins = np.arange(np.floor(x.min()) - 0.5, min(np.ceil(x.max()), 30) + 1.5, 1)
        ax.hist(np.clip(x, None, 30), bins=bins, color=BLUE, weights=np.ones(len(x)) / len(x) * 100, rwidth=0.85)
        ax.axvline(cost, color=ORANGE, lw=2)
        share = (x > cost).mean() * 100
        right = x.max() > 10  # left panel: empty space is to the right of the line
        ax.text(cost + (2.0 if right else -0.4), ax.get_ylim()[1] * 0.95, f"round-trip cost {cost} pts\n{share:.2f}% beyond",
                color=INK, fontsize=8.5, va="top", ha="left" if right else "right")
        ax.set_title(title, fontsize=9.5, loc="left", color=INK)
        ax.set_xlabel("points")
        ax.set_ylabel("% of observations")
        ax.grid(axis="x", visible=False)
    fig.tight_layout()
    fig.savefig(FIG / "2_deviation_vs_executable.png")


def fig_unf_sensitivity():
    r = pd.read_csv(ROOT / "reports" / "us_index_arb" / "passive_mm.csv")
    u = r[r["prod"] == "UNF"]
    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    for mode, col, lab in [("interp", BLUE, "CME price interpolated in-minute (optimistic)"), ("stale", ORANGE, "CME price 1 min stale (pessimistic)")]:
        d = u[u.fair == mode]
        ax.plot(d.theta, d.pnl_per_fill, color=col, lw=2, marker="o", ms=6, label=lab)
        ax.text(d.theta.iloc[-1] + 0.3, d.pnl_per_fill.iloc[-1], f"{d.pnl_per_fill.iloc[-1]:+.1f}", color=INK, va="center", fontsize=9)
    ax.axhline(0, color=INK2, lw=0.8)
    ax.set_xlabel("Quote offset from fair (UNF points)")
    ax.set_ylabel("Net P&L per fill after costs (pts)")
    ax.set_title("UNF market-making hedged on CME: sign depends on data timing", fontsize=10, loc="left", color=INK)
    ax.legend(frameon=False, fontsize=8.5, loc="upper left")
    ax.set_xlim(1, 14)
    fig.tight_layout()
    fig.savefig(FIG / "3_unf_mm_sensitivity.png")


def fig_sox_pairs():
    s = pd.read_csv(ROOT / "reports" / "cross_market" / "pairs_sox_oos_daily.csv", index_col=0, parse_dates=True).iloc[:, 0]
    fig, ax = plt.subplots(figsize=(7.2, 3.2))
    cum = s.cumsum() / 1000
    ax.plot(cum.index, cum.values, color=BLUE, lw=2)
    ax.axhline(0, color=INK2, lw=0.8)
    ax.set_ylabel("Cumulative OOS P&L (NTD k, 1 MTX-equiv.)")
    ax.set_title("TX vs SOX daily pairs, walk-forward OOS 2021-2026: t = 0.68, bootstrap p = 0.22",
                 fontsize=10, loc="left", color=INK)
    fig.tight_layout()
    fig.savefig(FIG / "4_sox_pairs_oos.png")


def main():
    FIG.mkdir(parents=True, exist_ok=True)
    fig_theory_vs_exec()
    fig_deviation_vs_executable()
    fig_unf_sensitivity()
    fig_sox_pairs()
    print("figures ->", FIG)


if __name__ == "__main__":
    main()
