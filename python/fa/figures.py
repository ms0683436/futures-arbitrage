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
BLUE, ORANGE, AQUA = "#257de0", "#f47230", "#00b894"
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
    vals = [8.24, 2.24, per_unit("MTX-TX|night|TakerTaker|lat1|base|opt|off0|th8|zero"), per_unit("MTX-TX|night|TakerTaker|lat1|base|cal|off0|th8|zero")]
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
    r = pd.read_csv(ROOT / "reports" / "us_index_arb" / "mm_causal.csv")
    u = r[(r["prod"] == "UNF") & (r.scen == "base")]
    fig, ax = plt.subplots(figsize=(6.8, 3.7))
    styles = [("interp", ORANGE, "--", "CME minute close interpolated (look-ahead, invalid)"),
              ("open", BLUE, "-", "CME minute open (causal)"),
              ("stale", AQUA, "-", "CME previous-minute close (causal)")]
    for mode, col, ls, lab in styles:
        d = u[u.fair == mode]
        ax.plot(d.theta, d.pnl_per_fill_pts, color=col, lw=2, ls=ls, marker="o", ms=6, label=lab)
        dy = {"interp": 0, "open": -0.7, "stale": 0.7}[mode]
        ax.text(d.theta.iloc[-1] + 0.3, d.pnl_per_fill_pts.iloc[-1] + dy, f"{d.pnl_per_fill_pts.iloc[-1]:+.1f}", color=INK,
                va="center", fontsize=9)
    ax.axhline(0, color=INK2, lw=0.8)
    ax.set_xlabel("Quote offset from fair (UNF points)")
    ax.set_ylabel("Net P&L per fill, after costs (pts)")
    ax.set_title("UNF market-making, integer MNQ hedge, NT$1M capital: positive only with look-ahead",
                 fontsize=9.5, loc="left", color=INK)
    ax.legend(frameon=False, fontsize=8, loc="upper left")
    ax.set_xlim(2, 13.8)
    ax.set_ylim(-11, 14)
    fig.tight_layout()
    fig.savefig(FIG / "3_unf_mm_sensitivity.png")


def fig_sox_pairs():
    w = pd.read_csv(ROOT / "reports" / "cross_market" / "pairs_daily_walkforward.csv").set_index("us")
    fig, ax = plt.subplots(figsize=(7.4, 3.4))
    for sym, col, lab in [("NQ=F", BLUE, "NQ"), ("ES=F", ORANGE, "ES"), ("^SOX", AQUA, "SOX")]:
        f = ROOT / "reports" / "cross_market" / f"pairs_oos_daily_{sym.strip('^=F')}.csv"
        s = pd.read_csv(f, index_col=0, parse_dates=True).iloc[:, 0]
        cum = s.cumsum() / 1000
        r = w.loc[sym]
        ax.plot(cum.index, cum.values, color=col, lw=2, label=f"TX vs {lab}: t = {r.t_stat:.2f}, bootstrap p = {r.boot_p:.2f}")
        ax.text(cum.index[-1], cum.values[-1], f" {lab}", color=INK, va="center", fontsize=9)
    ax.axhline(0, color=INK2, lw=0.8)
    ax.set_ylabel("Cumulative OOS P&L (NTD k, 1 MTX-equiv.)")
    ax.set_title("TX vs US index daily pairs, walk-forward OOS 2021-2026: none significant", fontsize=10, loc="left", color=INK)
    ax.legend(frameon=False, fontsize=8, loc="upper left")
    fig.tight_layout()
    fig.savefig(FIG / "4_sox_pairs_oos.png")


def fig_offset():
    """Per-position net P&L, same rule (taker, 1 s latency, base cost, own-session MIS spreads,
    threshold 8, flip exit), with and without offsetting, day and night sessions separately."""
    s = pd.read_csv(ROOT / "reports" / "inter" / "summary.csv").set_index("id")
    pairs = [("MTX-TX", 200), ("TMF-TX", 200), ("TMF-MTX", 50)]
    fig, axes = plt.subplots(1, 2, figsize=(9.6, 3.8), sharey=True)
    for ax, sess in zip(axes, ["day", "night"]):
        x = np.arange(len(pairs))
        w = 0.36
        for k, (off, col, lab) in enumerate([("off0", ORANGE, "Close or settle (exit costs paid)"), ("off1", BLUE, "Position offset (entry costs only)")]):
            vals = []
            for pr, mult in pairs:
                r = s.loc[f"{pr}|{sess}|TakerTaker|lat1|base|cal|{off}|th8|flip"]
                # without offset every position needs an opening and a closing trade
                opened = r.units_traded / 2 if off == "off0" else r.units_traded
                vals.append(r.net / max(opened, 1) / mult)
            bars = ax.bar(x + (k - 0.5) * w, vals, width=w - 0.04, color=col, label=lab)
            for b, v in zip(bars, vals):
                ax.text(b.get_x() + b.get_width() / 2, v - 0.3, f"{v:.1f}", ha="center", va="top", fontsize=8.5, color=INK)
        ax.axhline(0, color=INK2, lw=0.8)
        ax.set_xticks(x, [p for p, _ in pairs])
        ax.set_title(f"{sess.capitalize()} session (own spread calibration)", fontsize=9.5, loc="left", color=INK)
        ax.grid(axis="x", visible=False)
    axes[0].set_ylabel("Net P&L per position opened (pts)")
    lo = min(a.get_ylim()[0] for a in axes)
    axes[0].set_ylim(lo * 1.2, 1)
    axes[1].legend(frameon=False, fontsize=8, loc="lower right")
    fig.suptitle("Offsetting halves the loss per position; every pair still loses in both sessions", fontsize=10, x=0.01, ha="left", color=INK)
    fig.tight_layout()
    fig.savefig(FIG / "5_offset_vs_settle.png")


def fig_sessions():
    """Day vs night on live books: opportunity frequency and simulated net P&L by latency."""
    opp = pd.read_csv(ROOT / "reports" / "sessions" / "opportunity_summary.csv")
    opp = opp[(opp.scen == "low") & opp.offset]
    pairs = ["MTX/TX", "TMF/TX", "TMF/MTX"]
    fig, axes = plt.subplots(1, 2, figsize=(10, 3.8))
    ax = axes[0]
    x = np.arange(len(pairs))
    for k, (sess, col) in enumerate([("day", ORANGE), ("night", BLUE)]):
        sel = [opp[(opp.session == sess) & (opp.pair == p)] for p in pairs]
        v = [r.episodes_per_hour.sum() for r in sel]
        nb = [int(r.bursts.fillna(0).sum()) if "bursts" in r else 0 for r in sel]
        h = opp[opp.session == sess].hours.max()
        bars = ax.bar(x + (k - 0.5) * 0.36, v, width=0.32, color=col, label=f"{sess} ({h:.1f} h of books)")
        for b, val, n in zip(bars, v, nb):
            ax.text(b.get_x() + b.get_width() / 2, val + 0.05, f"{val:.1f}\n{n} burst{'s' if n != 1 else ''}",
                    ha="center", va="bottom", fontsize=8, color=INK)
    ax.set_xticks(x, pairs)
    ax.set_ylabel("Opportunities per hour")
    ax.set_title("Executable after entry costs (offset, low cost)", fontsize=9.5, loc="left", color=INK)
    ax.set_ylim(0, max(ax.get_ylim()[1], 1) * 1.25)
    ax.legend(frameon=False, fontsize=8, loc="upper left")
    ax.grid(axis="x", visible=False)
    ax = axes[1]
    for sess, col in [("day", ORANGE), ("night", BLUE)]:
        f = ROOT / "reports" / f"hf_mis_{sess}" / "hf_summary.csv"
        if not f.exists():
            continue
        h = pd.read_csv(f)
        h = h[(h.pair == "TMF/TX") & (h.cost == "Low") & h.offset]
        for pol, ls in [("SmallFirst", "-"), ("Both", "--")]:
            d = h[h.policy == pol].sort_values("latency_ms")
            ax.plot(d.latency_ms.astype(str), d.pnl / d.hours, color=col, ls=ls, marker="o", ms=5, lw=2,
                    label=f"{sess}, {'TMF leg first' if pol == 'SmallFirst' else 'both legs at once'}")
    ax.axhline(0, color=INK2, lw=0.8)
    ax.set_xlabel("Latency (ms); MIS snapshots are 0.5 s apart:\n0-200 ms cannot be told apart")
    ax.set_ylabel("Net P&L per hour (NTD)")
    ax.set_title("TMF/TX offset arbitrage, simulated on recorded books", fontsize=9.5, loc="left", color=INK)
    ax.legend(frameon=False, fontsize=7.5, loc="lower left")
    fig.tight_layout()
    fig.savefig(FIG / "6_day_vs_night.png")


def main():
    FIG.mkdir(parents=True, exist_ok=True)
    fig_theory_vs_exec()
    fig_deviation_vs_executable()
    fig_unf_sensitivity()
    fig_sox_pairs()
    fig_offset()
    fig_sessions()
    print("figures ->", FIG)


if __name__ == "__main__":
    main()
