"""Shioaji historical ticks: backfill months of TX/MTX/TMF trades with the best bid/ask
(level 1) at each trade, then scan for level-1 offset-arbitrage crossings.

Read-only market data: this module never places an order (the key only needs the
market-data permission). Needs `rshioaji` in the venv (`uv pip install rshioaji`) and
SJ_API_KEY / SJ_SEC_KEY in ../.env or the environment.

    python -m fa.sj_history fetch --start 2024-07-29      # newest day first, resumable
    python -m fa.sj_history check                          # timestamps/months vs TAIFEX archive
    python -m fa.sj_history build                          # -> data/md/shioaji_hist/<date>/<session>.csv
    python -m fa.sj_history scan                           # -> reports/sj_hist/

fetch  One query per contract and trading day (continuous contracts TXFR1, MXFR1, TMFR1 by
       default; TMF trades since 2024-07-29). Raw answers are cached in
       data/raw/shioaji_ticks/<code>/<YYYY-MM-DD>.csv.gz, so a rerun only fetches what is
       missing. Historical queries count against the daily traffic quota (500 MB for accounts
       without API futures trades in the last 30 days; resets 08:00 Taipei): the quota is read
       with api.usage() and fetching stops when less than --reserve-mb is left. Shioaji allows
       only 10 ticks queries during trading hours, so fetch refuses to run in a session.
check  The Shioaji docs do not state the clock of historical `ts` (UTC epoch, or Taipei
       wall clock stored as if UTC). On days that are also in the TAIFEX 30-day archive this
       matches per-second traded volume under both readings, and compares prices with the
       archive's near and next month to confirm the delivery month assigned to R1/R2.
       `build` refuses to run until `check` has written data/raw/shioaji_ticks/check.json.
build  Converts the cache to the common event format (fa-core md.rs): one T row and one
       level-1 B row per tick (levels 2-5 empty). Delivery months: R1 = the contract that
       settles next (third Wednesday, 13:30 Taipei), R2 = the one after.
scan   Level-1 crossings for the offset pairs (same costs as fa.session_compare). Limits,
       stated in every output:
       * quotes exist only at trade times. A crossing that opens and closes between two
         trades is missed (undercount), and a leg whose quote is stale can show a crossing
         that was already gone (overcount). Results are therefore split by quote freshness:
         both legs' quotes from trades within 0 / 100 / 1000 ms of each other.
       * level 1 only: `depth_ok` says whether level-1 size covered the unit's lots
         (20 TMF per TX). Units larger than level 1 need the recorded 5-level books.
       * whether bid/ask is the state before or after the trade is undocumented.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import io
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "data" / "raw" / "shioaji_ticks"
MD = ROOT / "data" / "md" / "shioaji_hist"
OUT = ROOT / "reports" / "sj_hist"
CHECK = RAW / "check.json"
COLS = ["ts", "close", "volume", "bid_price", "bid_volume", "ask_price", "ask_volume", "tick_type"]
PROD = {"TXF": "TX", "MXF": "MTX", "TMF": "TMF"}
TMF_START = dt.date(2024, 7, 29)
NS_8H = 8 * 3600 * 10**9

# costs and pairs: same as fa.session_compare (kept in sync by import)
from fa.session_compare import COMM, MULT, PAIRS  # noqa: E402


# ---------------------------------------------------------------- calendar helpers
def third_wednesday(y: int, m: int) -> dt.date:
    d = dt.date(y, m, 15)
    return d + dt.timedelta(days=(2 - d.weekday()) % 7)


def settle_ns(y: int, m: int) -> int:
    """Final trading time of the month-m contract: third Wednesday 13:30 Taipei (UTC ns).
    A holiday on that Wednesday moves settlement to the next trading day; `check` flags it
    through the price comparison with the archive."""
    d = third_wednesday(y, m)
    return int(pd.Timestamp(dt.datetime(d.year, d.month, d.day, 13, 30), tz="Asia/Taipei").value)


def delivery_month(ts_ns: np.ndarray, roll: int) -> np.ndarray:
    """YYYYMM of the continuous contract R<roll+1> at each UTC-ns timestamp."""
    t = pd.to_datetime(ts_ns, utc=True).tz_convert("Asia/Taipei")
    y, m = t.year.to_numpy(), t.month.to_numpy()
    ym = pd.Series(y * 100 + m)
    s = ym.map({u: settle_ns(u // 100, u % 100) for u in ym.unique()}).to_numpy(np.int64)
    after = ts_ns >= s  # this month's contract has expired
    idx = y * 12 + (m - 1) + after.astype(int) + roll
    return (idx // 12) * 100 + idx % 12 + 1


def session_key(ts_ns: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(session date YYYYMMDD, 'day'|'night'), same rule as crates/fa-collector shioaji.rs:
    08:30-14:30 is the day session; the night session is filed under its evening date."""
    t = pd.to_datetime(ts_ns, utc=True).tz_convert("Asia/Taipei")
    sod = t.hour * 3600 + t.minute * 60 + t.second
    day = (sod >= 8 * 3600 + 30 * 60) & (sod < 14 * 3600 + 30 * 60)
    date = t.normalize() - pd.to_timedelta(np.where(sod < 8 * 3600 + 30 * 60, 1, 0), unit="D")
    return date.strftime("%Y%m%d").to_numpy(), np.where(day, "day", "night")


def naive_session(t) -> np.ndarray:
    """session_key of naive Taipei timestamps, as one 'YYYYMMDDday' / 'YYYYMMDDnight' id."""
    ns = pd.DatetimeIndex(t).tz_localize("Asia/Taipei").as_unit("ns").asi8
    d, s = session_key(ns)
    return np.char.add(d.astype(str), s.astype(str))


def rel(p: Path) -> str:
    try:
        return str(p.relative_to(ROOT))
    except ValueError:
        return str(p)


# ---------------------------------------------------------------- fetch
def load_env() -> None:
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8-sig").splitlines():  # Notepad may add a BOM
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def raw_path(code: str, day: dt.date) -> Path:
    return RAW / code / f"{day.isoformat()}.csv.gz"


def ticks_to_frame(t) -> pd.DataFrame:
    def col(name):
        v = getattr(t, name, None)
        if v is None and hasattr(t, "__getitem__"):
            v = t[name]
        return list(v) if v is not None else []
    d = pd.DataFrame({c: col(c) for c in COLS})
    return d


def in_session(now: pd.Timestamp | None = None) -> bool:
    """TAIFEX day (08:45-13:45) or night (15:00-05:00) session, Taipei time. Shioaji's rules
    allow at most 10 `ticks` queries during trading hours, so backfill runs outside them."""
    t = now or pd.Timestamp.now(tz="Asia/Taipei")
    sod, wd = t.hour * 60 + t.minute, t.weekday()
    if wd < 5 and (8 * 60 + 40 <= sod < 13 * 60 + 50 or sod >= 14 * 60 + 55):
        return True
    return 1 <= wd <= 5 and sod < 5 * 60 + 5  # night session after midnight (Tue-Sat)


def fetch(a) -> None:
    if in_session() and not a.force:
        sys.exit("TAIFEX is trading now; Shioaji allows only 10 ticks queries during trading hours.\n"
                 "Run between 05:05-08:40 or 13:50-14:55 Taipei (traffic quota resets at 08:00), or on weekends.")
    load_env()
    key, sec = os.environ.get("SJ_API_KEY"), os.environ.get("SJ_SEC_KEY")
    if not key or not sec:
        sys.exit("SJ_API_KEY / SJ_SEC_KEY missing (put them in .env, never in code or chat)")
    import shioaji as sj  # rshioaji

    api = sj.Shioaji(simulation=False)
    api.login(key, sec, fetch_contract=True, subscribe_trade=False)
    try:
        def contract(code):
            try:
                return api.Contracts.Futures[code]
            except Exception:
                return sj.BaseContract(security_type="FUT", exchange="TAIFEX", code=code)

        def remaining_mb():
            try:
                return api.usage().remaining_bytes / 1e6
            except Exception as e:  # quota unknown: keep going, warn once per call
                print(f"[usage] unavailable: {e}")
                return float("inf")

        codes = a.codes.split(",")
        end = dt.date.fromisoformat(a.end) if a.end else dt.date.today()
        days = [d.date() for d in pd.bdate_range(a.start, end)][::-1]  # newest first
        todo = [(c, d) for d in days for c in codes
                if not raw_path(c, d).exists() and not (c.startswith("TMF") and d < TMF_START)]
        print(f"{len(todo)} contract-days to fetch, quota left {remaining_mb():.0f} MB")
        for i, (c, d) in enumerate(todo):
            if i % 10 == 0:
                left = remaining_mb()
                if left < a.reserve_mb:
                    print(f"stopping: {left:.0f} MB of daily traffic left (< {a.reserve_mb}). Rerun tomorrow; it resumes.")
                    break
            if in_session() and not a.force:
                print("trading session started: stopping (rerun after the close; it resumes)")
                break
            for attempt in range(3):
                try:
                    t = api.ticks(contract=contract(c), date=d.isoformat(), timeout=30000)
                    df = ticks_to_frame(t)
                    break
                except Exception as e:
                    print(f"[{c} {d}] attempt {attempt + 1}: {e}")
                    time.sleep(12 * (attempt + 1))  # over the rate limit Shioaji pauses service for 1 min
            else:
                continue
            if df.empty and remaining_mb() < a.reserve_mb:
                # over the quota Shioaji returns empty ticks: do not cache that as a holiday
                print(f"empty answer with the traffic quota used up: stopping at {c} {d}. Rerun after 08:00 Taipei.")
                break
            p = raw_path(c, d)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            with gzip.open(tmp, "wt") as f:
                df.to_csv(f, index=False)  # an empty file marks a holiday, not refetched
            tmp.replace(p)
            print(f"[{i + 1}/{len(todo)}] {c} {d}: {len(df):,} ticks")
            time.sleep(a.pause)
    finally:
        api.logout()


def read_raw(p: Path) -> pd.DataFrame:
    try:
        d = pd.read_csv(p)
    except pd.errors.EmptyDataError:
        return pd.DataFrame(columns=COLS)
    return d


# ---------------------------------------------------------------- check vs TAIFEX archive
def check(a) -> None:
    from fa.data import load_ticks
    import polars as pl

    arch = load_ticks(("TX", "MTX", "TMF")).filter(~pl.col("exp").str.contains("/") & ~pl.col("auction")).to_pandas()
    if arch.empty:
        sys.exit("no TAIFEX archive: run fa-collector taifex-ticks first")
    arch["sec"] = arch.ts.dt.floor("s")
    res = {"days": [], "ts_mode": None}
    score = {"utc": [], "wall": []}
    for code, prod in [(c, PROD[c[:3]]) for c in a.codes.split(",")]:
        for p in sorted((RAW / code).glob("*.csv.gz")):
            d = read_raw(p)
            if d.empty:
                continue
            roll = int(code[-1]) - 1
            rec = dict(code=code, file=p.name, ticks=len(d))
            for mode, shift in (("utc", 0), ("wall", -NS_8H)):
                ts = d.ts.to_numpy(np.int64) + shift
                sec = pd.to_datetime(ts, utc=True).tz_convert("Asia/Taipei").tz_localize(None).floor("s")
                months = delivery_month(ts, roll).astype(str)
                sj_vol = pd.Series(d.volume.to_numpy(), index=sec).groupby(level=0).sum()
                lo, hi = sj_vol.index.min(), sj_vol.index.max()
                ar = arch[(arch["prod"] == prod) & (arch.sec >= lo) & (arch.sec <= hi)]
                if ar.empty:
                    continue
                # TAIFEX publishes the newest archive in stages (night part first), so compare
                # only the sessions the archive actually holds
                covered = np.unique(naive_session(ar.sec))
                keep = np.isin(naive_session(sj_vol.index), covered)
                sj_vol = sj_vol[keep]
                rec[f"sessions_{mode}"] = ",".join(covered)
                m = pd.Series(months).mode().iloc[0]
                ar_m = ar[ar.exp == m]
                ar_vol = ar_m.groupby("sec").lots.sum()
                idx = sj_vol.index.union(ar_vol.index)
                x, y = sj_vol.reindex(idx, fill_value=0), ar_vol.reindex(idx, fill_value=0)
                corr = float(np.corrcoef(x, y)[0, 1]) if len(idx) > 2 else float("nan")
                score[mode].append(corr)
                rec[f"first_{mode}"], rec[f"last_{mode}"] = str(lo), str(hi)
                rec[f"vol_corr_{mode}"] = round(corr, 4)
                rec[f"sj_lots_{mode}"] = int(x.sum())
                rec[f"archive_lots_{mode}"] = int(y.sum())
                # month check: last price per second vs the archive's months
                sj_px = pd.Series(d.close.to_numpy(), index=sec).groupby(level=0).last()
                sj_px = sj_px[np.isin(naive_session(sj_px.index), covered)]
                for exp, g in ar.groupby("exp"):
                    apx = g.groupby("sec").px.last()
                    common = sj_px.index.intersection(apx.index)
                    if len(common):
                        rec[f"px_equal_{mode}_{exp}"] = round(float((sj_px[common] == apx[common]).mean()), 3)
                rec[f"assigned_month_{mode}"] = m
            if any(k.startswith("vol_corr") for k in rec):
                res["days"].append(rec)
    if not res["days"]:
        sys.exit("no fetched day overlaps the TAIFEX archive (last ~30 trading days): fetch recent days first")
    med = {k: float(np.nanmedian(v)) if v else float("nan") for k, v in score.items()}
    mode = max(med, key=lambda k: -1 if np.isnan(med[k]) else med[k])
    res["median_vol_corr"] = med
    res["ts_mode"] = mode if med[mode] > 0.9 else None
    RAW.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(res["days"]).to_csv(RAW / "check_days.csv", index=False)
    print(pd.DataFrame(res["days"]).to_string(max_cols=20))
    print(f"median per-second volume correlation: {med}")
    if res["ts_mode"] is None:
        print("No reading matches the archive well (corr <= 0.9). build will not run; inspect check_days.csv.")
    else:
        print(f"ts reading: {mode} ({'UTC epoch' if mode == 'utc' else 'Taipei wall clock stored as UTC'})")
        print("Also check px_equal_* in check_days.csv: the assigned month should have the highest share.")
    CHECK.write_text(json.dumps(res, indent=1, default=str))


def ts_shift() -> int:
    if not CHECK.exists():
        sys.exit("run `python -m fa.sj_history check` first (timestamp clock is unverified)")
    mode = json.loads(CHECK.read_text()).get("ts_mode")
    if mode is None:
        sys.exit("check did not confirm the timestamp clock; see data/raw/shioaji_ticks/check_days.csv")
    return 0 if mode == "utc" else -NS_8H


# ---------------------------------------------------------------- build md events
def to_events(d: pd.DataFrame, code: str, shift: int) -> pd.DataFrame:
    ts = d.ts.to_numpy(np.int64) + shift
    sym = PROD[code[:3]] + pd.Series(delivery_month(ts, int(code[-1]) - 1)).astype(str).to_numpy()
    n = len(d)
    z = np.zeros(n, dtype=np.int64)
    aggr = np.select([d.tick_type.to_numpy() == 1, d.tick_type.to_numpy() == 2], [1, -1], 0)
    base = dict(ts_exch=ts, ts_recv=ts, src="sjhist", sym=sym)
    trades = pd.DataFrame({**base, "kind": "T", "px": d.close.to_numpy(), "qty": d.volume.to_numpy(), "aggr": aggr,
                           **{f"bp{i}": z for i in range(1, 6)}, **{f"bv{i}": z for i in range(1, 6)},
                           **{f"ap{i}": z for i in range(1, 6)}, **{f"av{i}": z for i in range(1, 6)}})
    lv = lambda v: [v] + [z] * 4  # noqa: E731
    bp, bv, ap, av = lv(d.bid_price.to_numpy()), lv(d.bid_volume.to_numpy()), lv(d.ask_price.to_numpy()), lv(d.ask_volume.to_numpy())
    books = pd.DataFrame({**base, "kind": "B", "px": z, "qty": z, "aggr": z,
                          **{f"bp{i + 1}": bp[i] for i in range(5)}, **{f"bv{i + 1}": bv[i] for i in range(5)},
                          **{f"ap{i + 1}": ap[i] for i in range(5)}, **{f"av{i + 1}": av[i] for i in range(5)}})
    ev = pd.concat([trades.assign(_o=np.arange(n) * 2), books.assign(_o=np.arange(n) * 2 + 1)])
    return ev.sort_values(["ts_exch", "_o"], kind="stable")


def build(a) -> None:
    shift = ts_shift()
    codes = a.codes.split(",")
    days = sorted({p.name[:10] for c in codes for p in (RAW / c).glob("*.csv.gz")})
    pending: dict[tuple[str, str], list[pd.DataFrame]] = {}

    def flush(upto: str | None):
        for k in sorted(list(pending)):
            if upto is None or k[0] < upto:
                ev = pd.concat(pending.pop(k)).drop_duplicates(subset=[c for c in MD_COLS if c != "_o"])
                ev = ev.sort_values(["ts_exch", "_o"], kind="stable").drop(columns="_o")
                f = MD / k[0] / f"{k[1]}.csv"
                f.parent.mkdir(parents=True, exist_ok=True)
                ev.to_csv(f, index=False, float_format="%.10g")
                print(f"{rel(f)}: {len(ev):,} events")

    for day in days:
        for c in codes:
            p = RAW / c / f"{day}.csv.gz"
            if not p.exists():
                continue
            d = read_raw(p)
            if d.empty:
                continue
            ev = to_events(d, c, shift)
            sd, ss = session_key(ev.ts_exch.to_numpy(np.int64))
            for k, g in ev.groupby([sd, ss]):
                pending.setdefault(k, []).append(g)
        # sessions two or more days older than this query day are complete
        flush((pd.Timestamp(day) - pd.Timedelta(days=2)).strftime("%Y%m%d"))
    flush(None)


MD_COLS = ["ts_exch", "ts_recv", "src", "sym", "kind", "px", "qty", "aggr"] + \
    [f"{s}{i}" for s in ("bp", "bv", "ap", "av") for i in range(1, 6)] + ["_o"]


# ---------------------------------------------------------------- level-1 scan
FRESH_MS = (0, 100, 1000)


def scan_file(f: Path) -> tuple[list[dict], list[dict]]:
    d = pd.read_csv(f, usecols=["ts_exch", "sym", "kind", "bp1", "bv1", "ap1", "av1"])
    d = d[(d.kind == "B") & (d.bp1 > 0) & (d.ap1 > 0)]
    d["prod"] = d.sym.str.extract(r"^([A-Z]+)")[0]
    d["month"] = d.sym.str.extract(r"(\d{6})")[0]
    front = d.groupby("prod").month.transform("min")
    d = d[d.month == front]  # front month; R1 only by default
    sess = f.stem
    tl = np.unique(d.ts_exch.to_numpy())
    books = {}
    for p, x in d.groupby("prod"):
        x = x.drop_duplicates("ts_exch", keep="last").set_index("ts_exch")
        x["upd"] = x.index
        books[p] = x.reindex(tl, method="ffill")
    rows, eps = [], []
    hours = np.diff(tl)[np.diff(tl) < 3e9].sum() / 3.6e12 if len(tl) > 1 else 0.0
    for x, y, nx, ny in PAIRS:
        if x not in books or y not in books:
            continue
        bx, by = books[x], books[y]
        age = np.abs(bx.upd.to_numpy() - by.upd.to_numpy()) / 1e6  # ms between the two legs' quotes
        both = bx.bp1.notna().to_numpy() & by.bp1.notna().to_numpy()
        for dirn in (1, -1):  # 1: sell x at its bid, buy y at its ask
            if dirn == 1:
                sp, sv, n_s, s_p = bx.bp1.to_numpy(), bx.bv1.to_numpy(), nx, x
                bp, bv, n_b, b_p = by.ap1.to_numpy(), by.av1.to_numpy(), ny, y
            else:
                sp, sv, n_s, s_p = by.bp1.to_numpy(), by.bv1.to_numpy(), ny, y
                bp, bv, n_b, b_p = bx.ap1.to_numpy(), bx.av1.to_numpy(), nx, x
            gross = sp * n_s * MULT[s_p] - bp * n_b * MULT[b_p]
            depth_ok = (sv >= n_s) & (bv >= n_b)
            for scen in COMM:
                entry = n_s * (COMM[scen][s_p] + 2e-5 * sp * MULT[s_p]) + n_b * (COMM[scen][b_p] + 2e-5 * bp * MULT[b_p])
                for offset in (True, False):
                    net = gross - (entry if offset else 2 * entry)
                    for fr in FRESH_MS:
                        pos = both & (age <= fr) & (net > 0)
                        start = np.flatnonzero(pos & ~np.r_[False, pos[:-1]])
                        for i in start:
                            j = i
                            while j + 1 < len(pos) and pos[j + 1]:
                                j += 1
                            eps.append(dict(file=f"{f.parent.name}/{sess}", session=sess, pair=f"{x}/{y}", dir=dirn,
                                            scen=scen, offset=offset, fresh_ms=fr, t0=int(tl[i]), states=j - i + 1,
                                            duration_ms=(tl[min(j + 1, len(tl) - 1)] - tl[i]) / 1e6,
                                            peak_net=float(np.nanmax(net[i:j + 1])),
                                            depth_ok=bool(depth_ok[i:j + 1].any())))
                        rows.append(dict(file=f"{f.parent.name}/{sess}", session=sess, pair=f"{x}/{y}", dir=dirn,
                                         scen=scen, offset=offset, fresh_ms=fr, hours=hours, episodes=len(start)))
    return rows, eps


def scan(a) -> None:
    files = sorted(MD.glob("*/*.csv"))
    if not files:
        sys.exit("no events: run `build` first")
    rows, eps = [], []
    for f in files:
        r, e = scan_file(f)
        rows += r
        eps += e
    OUT.mkdir(parents=True, exist_ok=True)
    R, E = pd.DataFrame(rows), pd.DataFrame(eps)
    keys = ["session", "pair", "scen", "offset", "fresh_ms"]
    s = R.groupby(keys).agg(sessions=("file", "nunique"), episodes=("episodes", "sum")).reset_index()
    hrs = R.drop_duplicates(["file", "pair"]).groupby(["session", "pair"]).hours.sum().rename("hours")
    s = s.merge(hrs, on=["session", "pair"], how="left")
    if not E.empty:
        E = E.sort_values("t0")
        E["burst"] = E.groupby(keys).t0.transform(lambda t: (t.diff().fillna(np.inf) > 60e9).cumsum())
        agg = E.groupby(keys).agg(bursts=("burst", "nunique"), depth_ok_episodes=("depth_ok", "sum"),
                                  median_duration_ms=("duration_ms", "median"), median_peak_net=("peak_net", "median"),
                                  sum_peak_net_depth_ok=("peak_net", lambda v: v[E.loc[v.index, "depth_ok"]].sum())).reset_index()
        s = s.merge(agg, on=keys, how="left")
        E["month"] = pd.to_datetime(E.t0, utc=True).dt.tz_convert("Asia/Taipei").dt.strftime("%Y-%m")
        E.groupby(keys + ["month"]).agg(episodes=("t0", "size"), depth_ok=("depth_ok", "sum"),
                                        sum_peak_net=("peak_net", "sum")).reset_index().to_csv(OUT / "l1_by_month.csv", index=False)
    s["episodes_per_hour"] = s.episodes / s.hours.where(s.hours > 0)
    s.to_csv(OUT / "l1_summary.csv", index=False)
    E.to_csv(OUT / "l1_episodes.csv", index=False)
    (OUT / "README.md").write_text(
        "# Level-1 crossings from Shioaji historical ticks\n\n"
        "Written by `python -m fa.sj_history scan` (`python/fa/sj_history.py`). The CSV files here are\n"
        "regenerated by that command and are not in git.\n\n"
        "- Quotes exist only at trade times: crossings between trades are missed, and stale quotes can\n"
        "  show crossings that were gone, so compare `fresh_ms` = 0 / 100 / 1000.\n"
        "- `depth_ok`: level-1 size covered the unit's lots; units beyond level 1 need recorded 5-level books.\n"
        "- `peak_net` is the best level-1 net per unit inside an episode, not a fill: no latency or queue model.\n")
    show = s[(s.scen == "low") & s.offset]
    print(show.drop(columns=["scen", "offset"]).to_string(index=False))
    print(f"written: {rel(OUT)}/l1_summary.csv, l1_episodes.csv, l1_by_month.csv")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--start", default=TMF_START.isoformat())
    f.add_argument("--end", default=None, help="default today")
    f.add_argument("--reserve-mb", type=float, default=50, help="stop when less daily traffic than this is left")
    f.add_argument("--pause", type=float, default=0.3, help="seconds between queries (limit: 50 per 10 s)")
    f.add_argument("--force", action="store_true", help="run during trading hours (not recommended)")
    for p in (f, sub.add_parser("check"), sub.add_parser("build")):
        p.add_argument("--codes", default="TXFR1,MXFR1,TMFR1")
    sub.add_parser("scan")
    a = ap.parse_args()
    {"fetch": fetch, "check": check, "build": build, "scan": scan}[a.cmd](a)


if __name__ == "__main__":
    main()
