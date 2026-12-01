"""CME full-size vs micro futures (ES/MES, NQ/MNQ, YM/MYM) and TAIFEX-CME integer-lot pairs.

ES and MES (likewise NQ/MNQ, YM/MYM) are the same index, same expiry and same final
settlement price. A unit (1 full + 10 micros) bought at a discount is therefore locked:
held to expiry it converges exactly, and the only exit costs are settlement fees. CME has no
equivalent of TAIFEX 部位互抵 and no cross-product netting of positions, although SPAN
gives margin credit between the two. The question is whether the books ever cross by more
than the cost.

Free data is only 1-minute bars of *last trades* (Yahoo, ~10-minute delay, last 30 days).
Both contracts have 1-tick-wide books almost all the time, so for a minute whose closes are
c_micro and c_full:
    executable edge (micro bid - full ask) <= c_micro - c_full
with equality only when the micro printed at its bid and the full contract at its ask. The
last-print difference is therefore an **upper bound** on what could have been captured,
and it is also inflated by the two prints occurring at different moments in the minute.
If even the upper bound rarely beats the cost, the pair is not worth paid tick data.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from fa.data import ROOT, yahoo

OUT = ROOT / "reports" / "cme_pairs"
#             full    micro   full USD/pt  micro USD/pt  tick
PAIRS = {"ES": ("ES=F", "MES=F", 50.0, 5.0, 0.25), "NQ": ("NQ=F", "MNQ=F", 20.0, 2.0, 0.25), "YM": ("YM=F", "MYM=F", 5.0, 0.5, 1.0)}
# all-in USD per contract per side (commission + exchange + NFA): IB-like vs typical TW broker
COMM = {"low": {"full": 2.25, "micro": 0.62}, "base": {"full": 6.0, "micro": 2.0}, "high": {"full": 10.0, "micro": 3.0}}


def minute(sym: str) -> pd.DataFrame:
    d = yahoo(sym, "1m")
    d = d[d.ts.dt.second == 0]  # drop the in-progress bar
    return d.set_index("ts")[["high", "low", "close", "volume"]]


def cost_pts(pair: str, scen: str, hold_to_expiry=True) -> float:
    """Per unit (1 full + n micros) in index points: entry both legs + exit (settlement fees ~
    commission again) -- CME charges no tax."""
    _, _, mf, mm, _ = PAIRS[pair]
    n = mf / mm
    side = (COMM[scen]["full"] + n * COMM[scen]["micro"]) / mf
    return 2 * side


def study() -> pd.DataFrame:
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for pair, (fs, ms, mf, mm, tick) in PAIRS.items():
        f, m = minute(fs), minute(ms)
        j = f.add_suffix("_f").join(m.add_suffix("_m"), how="inner")
        j = j[(j.volume_f > 0) & (j.volume_m > 0)]  # both actually traded in the minute
        d = j.close_m - j.close_f
        ad = d.abs()
        # diagnostics: a real (capturable) dislocation persists into the next minute; timing
        # noise between two last prints does not (autocorrelation ~ 0)
        diag = dict(autocorr_lag1=d.autocorr(1), corr_absgap_range=ad.corr(j.high_f - j.low_f))
        for scen in COMM:
            c = cost_pts(pair, scen)
            rows.append(dict(pair=f"{pair}/M{pair}", scen=scen, minutes=len(d), tick=tick,
                             share_zero=(ad < 1e-9).mean(), share_1tick=((ad > 1e-9) & (ad <= tick + 1e-9)).mean(),
                             share_ge_2ticks=(ad >= 2 * tick - 1e-9).mean(), p999_abs=ad.quantile(0.999), max_abs=ad.max(),
                             cost_pts=c, cost_ticks=c / tick,
                             upper_bound_minutes_gt_cost=int((ad > c).sum()),
                             upper_bound_edge_pts=float((ad[ad > c] - c).sum()),
                             upper_bound_usd_1unit=float((ad[ad > c] - c).sum() * mf), **diag))
    r = pd.DataFrame(rows)
    r.to_csv(OUT / "full_vs_micro.csv", index=False)
    return r


def integer_hedges(fx: float = 32.0) -> pd.DataFrame:
    """Smallest integer TAIFEX:CME-micro lot combinations and their residual exposure."""
    spec = {"SPF": (200, "MES", 5.0), "UNF": (50, "MNQ", 2.0), "UDF": (20, "MYM", 0.5)}
    rows = []
    for p, (ntd, mic, usd) in spec.items():
        ratio = ntd / fx / usd  # micros per TAIFEX lot
        best = []
        for a in range(1, 41):
            b = round(a * ratio)
            if b == 0:
                continue
            resid = (a * ntd / fx - b * usd) / (a * ntd / fx)
            best.append((a, b, resid))
        for a, b, res in sorted(best, key=lambda x: (abs(x[2]) > 0.02, x[0]))[:3]:
            rows.append(dict(taifex=p, micro=mic, micros_per_lot=ratio, taifex_lots=a, micro_lots=b, residual_exposure=res))
    r = pd.DataFrame(rows)
    r.to_csv(OUT / "integer_hedges.csv", index=False)
    return r


if __name__ == "__main__":
    pd.set_option("display.width", 250)
    print(study().round(4).to_string())
    print(integer_hedges().round(4).to_string())
