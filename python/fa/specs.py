"""Generates parameter grids (JSON) for the Rust engine `fa-backtest grid`.

Selectable parameters (chosen walk-forward): theta_in, theta_out, basis half-life.
Environment scenarios (NOT selectable, reported as sensitivity): cost, latency, half-spread.
Every config belongs to ONE session (entries only in the day session 08:45-13:45, or only
in the night session), and its "cal" half-spreads are calibrated from that session's own
live books (reports/sessions/half_spreads.json, written by fa.session_compare). The night
values are never reused for the day session.
"""
from __future__ import annotations

import itertools
import json
import sys

from fa.data import ROOT

SESSIONS = {"day": "Day", "night": "Night"}
# "opt" = optimistic (about a 1-tick spread), identical for both sessions
OPT = {("TX", 0): 0.5, ("MTX", 0): 0.5, ("TMF", 0): 0.5, ("TX", 1): 10.0, ("MTX", 1): 3.0, ("TMF", 1): 2.0}


def half_spreads() -> dict:
    """{"day": {(prod, leg): half}, "night": {...}} from the per-session calibration."""
    f = ROOT / "reports" / "sessions" / "half_spreads.json"
    raw = json.loads(f.read_text())
    out = {}
    for sess in SESSIONS:
        if sess not in raw:
            raise SystemExit(f"no {sess}-session calibration in {f}: record that session first (fa.session_compare)")
        out[sess] = {(k[:-1], int(k[-1])): v for k, v in raw[sess].items()}
    return out


def hs(scen: str, sess: str, leg: tuple, cal: dict) -> float:
    return OPT[leg] if scen == "opt" else cal[sess][leg]


def base(**kw):
    d = dict(
        basis_halflife=None, max_units=1, stale=2, slip_ticks=0.0, participation=0.5,
        sessions="Both", margin_per_unit=None,
    )
    d.update(kw)
    return d


def inter():
    """id = pair|session|mode|latency|cost|half-spread|offset|theta|exit (family = first 7 fields).

    off1 = TAIFEX 部位互抵: completed units are offset (no exit trade, no settlement tax); the
    only sensible exit rule is "flip" (opposite signals open opposite units, which net)."""
    pairs = [(("MTX", 0), ("TX", 0), 4, 1), (("TMF", 0), ("TX", 0), 20, 1), (("TMF", 0), ("MTX", 0), 5, 1)]
    cal = half_spreads()
    out = []
    for (a, b, na, nb), sess, mode, lat, cost, hsc, off in itertools.product(
        pairs, SESSIONS, ["TakerTaker", "MakerTaker"], [1, 2], ["low", "base", "high"], ["cal", "opt"], [0, 1]
    ):
        thetas = [2, 3, 4, 5, 6, 8, 10] if mode == "TakerTaker" else [1, 2, 3, 4, 5, 6]
        for th in thetas:
            for exit_ in (("flip",) if off else ("flip", "zero")):
                th_out = -th if exit_ == "flip" else 0.0
                cid = f"{a[0]}-{b[0]}|{sess}|{mode}|lat{lat}|{cost}|{hsc}|off{off}|th{th}|{exit_}"
                out.append(base(
                    id=cid, mode=mode, a=list(a), b=list(b), na=na, nb=nb, theta_in=float(th), theta_out=float(th_out),
                    latency=lat, cost=cost.capitalize(), half_spread_a=hs(hsc, sess, a, cal), half_spread_b=hs(hsc, sess, b, cal),
                    offset=bool(off), max_units=1 if not off else 3, sessions=SESSIONS[sess],
                ))
    return out


def calendar():
    """id = prodcal|session|mode|latency|cost|half-spread|halflife|theta (family = first 6)."""
    cal = half_spreads()
    out = []
    for prod, sess, mode, lat, cost, hsc, hl in itertools.product(
        ["MTX", "TMF", "TX"], SESSIONS, ["TakerTaker", "MakerTaker"], [1, 2], ["low", "base", "high"], ["cal", "opt"], [600, 3600, 14400]
    ):
        a, b = (prod, 1), (prod, 0)
        for th in [3, 5, 8, 12, 20, 30]:
            cid = f"{prod}cal|{sess}|{mode}|lat{lat}|{cost}|{hsc}|hl{hl}|th{th}"
            out.append(base(
                id=cid, mode=mode, a=list(a), b=list(b), na=1, nb=1, theta_in=float(th), theta_out=0.0,
                latency=lat, cost=cost.capitalize(), half_spread_a=hs(hsc, sess, a, cal), half_spread_b=hs(hsc, sess, b, cal),
                basis_halflife=float(hl), sessions=SESSIONS[sess],
            ))
    return out


if __name__ == "__main__":
    which = sys.argv[1]
    cfgs = {"inter": inter, "calendar": calendar}[which]()
    p = ROOT / "data" / "processed" / f"spec_{which}.json"
    p.write_text(json.dumps(cfgs))
    print(len(cfgs), "configs ->", p)
