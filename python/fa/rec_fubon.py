"""Fubon Neo API recorder (backup source): futures trades + 5-level books -> normalized
events (same CSV schema as fa_core::md, so the Rust simulator does not care about the source).

STATUS: written against the official docs (fbs.com.tw/TradeAPI, FutOpt market data:
WebSocket channels `trades` / `books`, symbols such as TXFL6, `afterHours` for the night
session). It has NOT been run against a live account, so check it in simulation before
relying on it. Shioaji (`fa-collector shioaji`) is the primary source; see REPORT §1.

Requirements: `pip install fubon_neo` (SDK from fbs.com.tw), a Fubon securities/futures
account with the API agreement signed, and the certificate (.pfx). Credentials are read
from environment variables and never written anywhere:
    FUBON_ID, FUBON_PASSWORD, FUBON_CERT_PATH, FUBON_CERT_PASSWORD

    python -m fa.rec_fubon --symbols TXFL6,MXFL6,TMFL6 --out data/md/fubon [--night]

Read-only: this script never calls an order function.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HEADER = ("ts_exch,ts_recv,src,sym,kind,px,qty,aggr,bp1,bp2,bp3,bp4,bp5,bv1,bv2,bv3,bv4,bv5,"
          "ap1,ap2,ap3,ap4,ap5,av1,av2,av3,av4,av5")
PROD = {"TXF": "TX", "MXF": "MTX", "TMF": "TMF"}
TPE = timezone(timedelta(hours=8))


def canonical(symbol: str, decade: int = 2020) -> str | None:
    """TXFL6 -> TX202612 (TAIFEX month letters A-L = Jan-Dec)."""
    if len(symbol) != 5 or symbol[:3] not in PROD or not ("A" <= symbol[3] <= "L") or not symbol[4].isdigit():
        return None
    return f"{PROD[symbol[:3]]}{decade + int(symbol[4])}{ord(symbol[3]) - 64:02d}"


def to_ns(t) -> int:
    """Fubon `time` is an integer in microseconds since the epoch (16 digits in the docs)."""
    t = int(t)
    return t * 1000 if t < 10**17 else t


def row(ts_exch: int, sym: str, kind: str, px=0.0, qty=0, aggr=0, bids=(), asks=()) -> str:
    bp = [float(b.get("price", 0)) for b in bids][:5] + [0.0] * (5 - min(5, len(bids)))
    bv = [int(b.get("size", 0)) for b in bids][:5] + [0] * (5 - min(5, len(bids)))
    ap = [float(a.get("price", 0)) for a in asks][:5] + [0.0] * (5 - min(5, len(asks)))
    av = [int(a.get("size", 0)) for a in asks][:5] + [0] * (5 - min(5, len(asks)))
    vals = [ts_exch, time.time_ns(), "fubon", sym, kind, px, qty, aggr, *bp, *bv, *ap, *av]
    return ",".join(str(v) for v in vals)


def parse(msg: dict) -> str | None:
    if msg.get("event") != "data":
        return None
    d = msg.get("data", {})
    sym = canonical(d.get("symbol", ""))
    if sym is None or d.get("isTrial"):
        return None
    ts = to_ns(d["time"])
    if msg.get("channel") == "books":
        return row(ts, sym, "B", bids=d.get("bids", []), asks=d.get("asks", []))
    if msg.get("channel") == "trades":
        px = float(d.get("price", 0))
        aggr = 1 if d.get("ask") and px >= float(d["ask"]) else -1 if d.get("bid") and px <= float(d["bid"]) else 0
        return row(ts, sym, "T", px=px, qty=int(d.get("size", 0)), aggr=aggr)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="TXFL6,MXFL6,TMFL6")
    ap.add_argument("--out", default="data/md/fubon")
    ap.add_argument("--night", action="store_true", help="subscribe to the after-hours (night) session")
    a = ap.parse_args()
    from fubon_neo.sdk import FubonSDK  # imported here so the parser can be tested without the SDK

    sdk = FubonSDK()
    sdk.login(os.environ["FUBON_ID"], os.environ["FUBON_PASSWORD"], os.environ["FUBON_CERT_PATH"], os.environ["FUBON_CERT_PASSWORD"])
    sdk.init_realtime()
    ws = sdk.marketdata.websocket_client.futopt
    tag = "night" if a.night else "day"
    path = Path(a.out) / datetime.now(TPE).strftime("%Y%m%d") / f"{tag}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    f = path.open("a")
    if new:
        f.write(HEADER + "\n")

    def on_message(message):
        try:
            line = parse(json.loads(message))
        except Exception as e:  # noqa: BLE001
            print("skip:", e)
            return
        if line:
            f.write(line + "\n")

    ws.on("message", on_message)
    ws.connect()
    for s in a.symbols.split(","):
        for ch in ("trades", "books"):
            sub = {"channel": ch, "symbol": s}
            if a.night:
                sub["afterHours"] = True
            ws.subscribe(sub)
    try:
        while True:
            time.sleep(5)
            f.flush()
    finally:
        f.close()


if __name__ == "__main__":
    main()
