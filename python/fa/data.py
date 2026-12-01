"""Data acquisition and loading.

Sources (all free, no credentials):
  * TAIFEX tick-by-tick trades (last 30 trading days), downloaded by the Rust collector
    `fa-collector taifex-ticks` into data/raw/taifex_ticks/Daily_YYYY_MM_DD.zip
  * TAIFEX MIS 5-level books, recorded live by `fa-collector mis` into data/live/
  * FinMind `TaiwanFuturesDaily`: per-contract daily OHLC/settlement since 1998 (both sessions)
  * Yahoo Finance chart API: CME futures (ES=F, NQ=F, YM=F), ^SOX, ^TWII, TWD=X
    daily (decades), 1m (last ~30d in 8-day chunks), 5m (last 60d)
"""
from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path

import pandas as pd
import polars as pl
import requests

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "data" / "raw"
PROC = ROOT / "data" / "processed"
LIVE = ROOT / "data" / "live"
UA = {"User-Agent": "Mozilla/5.0 (research)"}


# ----------------------------------------------------------------------------- FinMind
def finmind_futures_daily(code: str, start="2019-01-01", end=None, refresh=False) -> pd.DataFrame:
    out = PROC / f"fm_daily_{code}.parquet"
    if out.exists() and not refresh:
        return pd.read_parquet(out)
    end = end or pd.Timestamp.today().strftime("%Y-%m-%d")
    r = requests.get(
        "https://api.finmindtrade.com/api/v4/data",
        params=dict(dataset="TaiwanFuturesDaily", data_id=code, start_date=start, end_date=end),
        timeout=120,
    )
    d = r.json()
    if d.get("status") != 200:
        raise RuntimeError(d)
    df = pd.DataFrame(d["data"])
    df["date"] = pd.to_datetime(df["date"])
    PROC.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out)
    return df


# ----------------------------------------------------------------------------- Yahoo
def _yahoo_chart(symbol: str, interval: str, p1: int, p2: int) -> pd.DataFrame:
    for attempt in range(5):
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            params=dict(interval=interval, period1=p1, period2=p2, includePrePost="true"),
            headers=UA,
            timeout=60,
        )
        if r.status_code == 429:
            time.sleep(3 * (attempt + 1))
            continue
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
        df = pd.DataFrame({"ts": pd.to_datetime(ts, unit="s", utc=True), **{k: q[k] for k in ("open", "high", "low", "close", "volume")}})
        return df.dropna(subset=["close"])
    raise RuntimeError(f"yahoo rate limited {symbol}")


def yahoo(symbol: str, interval="1d", days=365 * 8, refresh=False) -> pd.DataFrame:
    safe = symbol.replace("=", "_").replace("^", "")
    out = PROC / f"yh_{safe}_{interval}.parquet"
    if out.exists() and not refresh:
        return pd.read_parquet(out)
    now = int(time.time())
    if interval == "1m":  # Yahoo: 1m only for last 30 days, max 8 days/request
        chunks, p2 = [], now
        while p2 > now - 29 * 86400:
            p1 = max(p2 - 7 * 86400, now - 29 * 86400)
            chunks.append(_yahoo_chart(symbol, interval, p1, p2))
            p2 = p1
        df = pd.concat(chunks)
    else:
        lim = {"2m": 59, "5m": 59, "15m": 59, "1h": 729}.get(interval, days)
        df = _yahoo_chart(symbol, interval, now - min(days, lim) * 86400, now)
    df = df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)
    PROC.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out)
    return df


# ----------------------------------------------------------------------------- TAIFEX ticks
TICK_COLS = ["date", "prod", "exp", "time", "px", "qty", "near", "far", "auction"]


def load_ticks(products=("TX", "MTX", "TMF"), files=None) -> pl.DataFrame:
    """All TAIFEX trades for `products` with a UTC-free Taiwan-local timestamp `ts`.
    qty in the raw file is B+S, so lots = qty/2. Spread trades keep exp like '202612/202701'."""
    files = files or sorted((RAW / "taifex_ticks").glob("Daily_*.zip"))
    frames = []
    for f in files:
        z = zipfile.ZipFile(f)
        raw = z.read(z.namelist()[0]).decode("big5", errors="ignore")
        df = pl.read_csv(io.StringIO(raw), has_header=True, new_columns=TICK_COLS, infer_schema_length=0)
        df = df.with_columns([pl.col(c).str.strip_chars() for c in df.columns])
        df = df.filter(pl.col("prod").is_in(list(products)))
        trade_date = f.stem.replace("Daily_", "").replace("_", "")
        df = df.with_columns(pl.lit(trade_date).alias("trade_date"))
        frames.append(df)
    df = pl.concat(frames)
    df = df.with_columns(
        ts=pl.concat_str([pl.col("date"), pl.col("time")]).str.strptime(pl.Datetime("ms"), "%Y%m%d%H%M%S"),
        px=pl.col("px").cast(pl.Float64),
        lots=pl.col("qty").cast(pl.Int64) // 2,
        near=pl.col("near").replace("-", None).cast(pl.Float64),
        far=pl.col("far").replace("-", None).cast(pl.Float64),
        auction=pl.col("auction") == "*",
        session=pl.when(pl.col("time").is_between(pl.lit("084500"), pl.lit("134500"))).then(pl.lit("day")).otherwise(pl.lit("night")),
    ).drop("qty")
    # keep original within-second ordering
    return df.with_row_index("seq")


def load_mis(pattern="*/mis_*.csv") -> pl.DataFrame:
    files = sorted(LIVE.glob(pattern))
    if not files:
        return pl.DataFrame()
    df = pl.concat([pl.read_csv(f, infer_schema_length=0) for f in files], how="diagonal")
    num = [c for c in df.columns if c.startswith(("CBid", "CAsk", "CLast"))]
    df = df.with_columns(
        [pl.col(c).replace("", None).cast(pl.Float64) for c in num]
        + [pl.col("recv_ns").cast(pl.Int64), pl.col("CTotalVolume").replace("", None).cast(pl.Int64)]
    )
    return df.with_columns(ts=pl.from_epoch("recv_ns", time_unit="ns").dt.convert_time_zone("Asia/Taipei"))


if __name__ == "__main__":
    for c in ["TX", "MTX", "TMF", "SPF", "UNF", "UDF", "SXF"]:
        try:
            d = finmind_futures_daily(c, refresh=True)
            print(c, len(d), d.date.min().date(), d.date.max().date())
        except Exception as e:  # noqa: BLE001
            print(c, "ERR", e)
        time.sleep(1)
    for s in ["ES=F", "NQ=F", "YM=F", "^SOX", "^TWII", "TWD=X", "^GSPC", "^NDX"]:
        d = yahoo(s, "1d", refresh=True)
        print(s, "1d", len(d), d.ts.min(), d.ts.max())
        time.sleep(1)
    for s in ["ES=F", "NQ=F", "YM=F", "TWD=X"]:
        for iv in ["1m", "5m"]:
            d = yahoo(s, iv, refresh=True)
            print(s, iv, len(d), d.ts.min(), d.ts.max())
            time.sleep(1)
