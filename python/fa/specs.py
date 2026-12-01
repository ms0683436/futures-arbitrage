"""Generates parameter grids (JSON) for the Rust engine `fa-backtest grid`.

Selectable parameters (chosen walk-forward): theta_in, theta_out, basis half-life.
Environment scenarios (NOT selectable, reported as sensitivity): cost, latency, half-spread.
Half-spreads are calibrated from live MIS books (reports/mis/spreads.csv, night session
2026-12-01): front TX 5, MTX 3, TMF 3 pts; next-month MTX ~22, TMF ~11, TX ~130.
"""
from __future__ import annotations

import itertools
import json
import sys

from fa.data import ROOT

# half spread scenarios: "cal" = MIS-calibrated median/2, "opt" = optimistic (~1 tick spread)
HS = {
    "cal": {("TX", 0): 2.5, ("MTX", 0): 1.5, ("TMF", 0): 1.5, ("TX", 1): 65.0, ("MTX", 1): 11.0, ("TMF", 1): 5.5},
    "opt": {("TX", 0): 0.5, ("MTX", 0): 0.5, ("TMF", 0): 0.5, ("TX", 1): 10.0, ("MTX", 1): 3.0, ("TMF", 1): 2.0},
}


def base(**kw):
    d = dict(
        basis_halflife=None, max_units=1, stale=2, slip_ticks=0.0, participation=0.5,
        sessions="Both", margin_per_unit=None,
    )
    d.update(kw)
    return d


def inter():
    """id = pair|mode|latency|cost|half-spread|offset|theta|exit  (family = first 6 fields).

    off1 = TAIFEX 部位互抵: completed units are offset (no exit trade, no settlement tax); the
    only sensible exit rule is "flip" (opposite signals open opposite units, which net)."""
    pairs = [(("MTX", 0), ("TX", 0), 4, 1), (("TMF", 0), ("TX", 0), 20, 1), (("TMF", 0), ("MTX", 0), 5, 1)]
    out = []
    for (a, b, na, nb), mode, lat, cost, hs, off in itertools.product(
        pairs, ["TakerTaker", "MakerTaker"], [1, 2], ["low", "base", "high"], ["cal", "opt"], [0, 1]
    ):
        thetas = [2, 3, 4, 5, 6, 8, 10] if mode == "TakerTaker" else [1, 2, 3, 4, 5, 6]
        for th in thetas:
            for exit_ in (("flip",) if off else ("flip", "zero")):
                th_out = -th if exit_ == "flip" else 0.0
                cid = f"{a[0]}-{b[0]}|{mode}|lat{lat}|{cost}|{hs}|off{off}|th{th}|{exit_}"
                out.append(base(
                    id=cid, mode=mode, a=list(a), b=list(b), na=na, nb=nb, theta_in=float(th), theta_out=float(th_out),
                    latency=lat, cost=cost.capitalize(), half_spread_a=HS[hs][a], half_spread_b=HS[hs][b],
                    offset=bool(off), max_units=1 if not off else 3,
                ))
    return out


def calendar():
    out = []
    for prod, mode, lat, cost, hs, hl in itertools.product(
        ["MTX", "TMF", "TX"], ["TakerTaker", "MakerTaker"], [1, 2], ["low", "base", "high"], ["cal", "opt"], [600, 3600, 14400]
    ):
        a, b = (prod, 1), (prod, 0)
        for th in [3, 5, 8, 12, 20, 30]:
            cid = f"{prod}cal|{mode}|lat{lat}|{cost}|{hs}|hl{hl}|th{th}"
            out.append(base(
                id=cid, mode=mode, a=list(a), b=list(b), na=1, nb=1, theta_in=float(th), theta_out=0.0,
                latency=lat, cost=cost.capitalize(), half_spread_a=HS[hs][a], half_spread_b=HS[hs][b],
                basis_halflife=float(hl),
            ))
    return out


if __name__ == "__main__":
    which = sys.argv[1]
    cfgs = {"inter": inter, "calendar": calendar}[which]()
    p = ROOT / "data" / "processed" / f"spec_{which}.json"
    p.write_text(json.dumps(cfgs))
    print(len(cfgs), "configs ->", p)
