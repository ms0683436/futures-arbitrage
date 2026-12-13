# futures-arbitrage

Research project asking one question: **can an individual using an ordinary broker API earn a
stable positive expectancy from futures arbitrage after every real cost?** It starts with
Taiwan (TAIFEX), and the architecture extends to US markets.

> **Research, backtesting and simulation only. There is no order-routing code in this repository.**

**Result so far:** no. See [`reports/REPORT.md`](reports/REPORT.md) (Traditional Chinese) for
the full study, revised in round 2:
- TX/MTX/TMF pure arbitrage, now also with TAIFEX position offsetting (部位互抵), which
  removes exit costs.
- Near/far calendar spreads.
- Taiwan–US statistical arbitrage.
- TAIFEX US-index futures vs CME, including UNF market-making with a causal fair price,
  integer MNQ hedges, FX and capital limits.
- CME full-size vs micro contracts (ES/MES, NQ/MNQ, YM/MYM).

Every strategy still fails once execution is realistic. The UNF market-making result
from round 1 was a look-ahead artifact.

Round 3 built the millisecond-level validation tooling. It covers a Shioaji collector, an
event-driven offset simulator and a Databento CME pipeline. Two questions stay open until
real high-resolution data is available: TX/MTX/TMF offset arbitrage at 20-200 ms, and
ES/MES or NQ/MNQ order-book arbitrage. They need a SinoPac account with a Shioaji API key
and a Databento API key; REPORT §7.1 lists what is needed and how to apply.

Day vs night session (REPORT §3.5): both sessions are calibrated and backtested separately
(own spreads, depth, fill model). The day session is structurally better for offset
arbitrage, because day positions can be offset the same day: margin is locked for minutes
instead of about 19 hours on average (64 hours over a weekend). It also trades 2-4x more
contracts per hour. Opportunity counts and net P&L cannot yet tell the sessions apart:
there are only 1-3 fast-market bursts in each sample.

## Layout

```
crates/
  fa-core/        instruments (TAIFEX + CME ES/MES/NQ/MNQ), cost model, TAIFEX/MIS parsers,
                  `md`: source-independent event format (exchange time, contract month, 5 levels)
  fa-collector/   `mis`: live 5-level books from TAIFEX MIS (no credentials)
                  `shioaji`: µs ticks + 5-level books via the official rshioaji HTTP/SSE server
                  `databento cost|fetch`: CME MBP-1 history, cost-quoted and capped
                  `mis-to-md`: convert MIS recordings to the common event format
                  `taifex-ticks`: daily download of TAIFEX tick archives (30-day window)
  fa-backtest/    tick-replay two-leg spread engine: taker/maker, latency, partial fills,
                  legging, expiry settlement, TAIFEX position offset (部位互抵);
                  `grid` runs parameter sweeps in parallel, `wf` runs walk-forward as one
                  continuous path (positions carried across windows, switches charged);
                  `hf`: event-driven offset / CME pair arbitrage with 0-1000 ms latency,
                  inventory, margin cap, same-month check, depth-limited fills;
                  `dbn-to-md`: Databento DBN -> common event format
python/fa/
  data.py           FinMind daily per-contract data, Yahoo CME/FX, tick & MIS loaders
  specs.py          parameter grids for the Rust engine
  walkforward.py    walk-forward / OOS selection over Rust grid output
  mis_analysis.py   executable (bid/ask) arbitrage scan, half-spread calibration
  session_compare.py day vs night: liquidity, depth, spreads, opportunity frequency/duration,
                    margin lock-up; per-session half-spreads for the trade-based engine
  rec_fubon.py      Fubon Neo recorder (backup source, untested without an account)
  cloud_data.py     pull GitHub Actions recordings from the private data repo, merge run parts
  sj_history.py     Shioaji historical ticks (trade + level-1 bid/ask): fetch with quota guard,
                    timestamp/month check vs TAIFEX archive, md events, level-1 crossing scan
  calendar_daily.py 2019-2026 calendar-spread study
  bayesian_tx.py    TX sign prediction (1/5/15/30m), walk-forward calibration & bar cost checks
  cross_market.py   TX vs NQ/ES lead-lag, TX vs NQ/ES/SOX daily pairs
  us_index_arb.py   SPF/UNF/UDF vs ES/NQ/YM taker convergence study (prints and live quotes)
  unf_mm.py         SPF/UNF/UDF market-making: causal fair price, integer micro hedge, FX, capital
  cme_pairs.py      ES/MES, NQ/MNQ, YM/MYM same-index pairs; TAIFEX-CME integer lot ratios
  figures.py        report charts
scripts/run_all.sh  end-to-end reproduction
reports/            results (CSV), figures, REPORT.md
```

## Quick start

```bash
cargo build --release && cargo test
./target/release/fa-collector taifex-ticks                 # run daily (cron) to grow history
nohup ./target/release/fa-collector mis > logs/mis.log 2>&1 &   # live books, day + night sessions
scripts/run_all.sh
uv pip install --python .venv/bin/python rshioaji   # Shioaji historical ticks (keys in .env)
(cd python && for s in fetch check build scan; do ../.venv/bin/python -m fa.sj_history $s; done)
scripts/collect_live.sh        # long-running: MIS + Shioaji (if .env has SJ_API_KEY/SJ_SEC_KEY) + daily ticks
# cloud computer without sudo/systemd (e.g. a ChatGPT dot): records, pushes finished
# sessions to a private data repo every 30 min, heartbeat in status/<host>.txt
scripts/dot_collect.sh setup && scripts/dot_collect.sh test 10 && scripts/dot_collect.sh start
# always-on VM (e.g. Google Cloud e2-micro, asia-east1): installs a prebuilt collector,
# rshioaji and a systemd service running collect_live.sh (alternative: GitHub Actions, below)
curl -fsSL https://raw.githubusercontent.com/ms0683436/futures-arbitrage/main/scripts/gcp_setup.sh | bash
```

Suggested cron entry for the TAIFEX tick archive, weekdays at 18:00 Taipei time:

```
0 10 * * 1-5 cd /path/to/futures-arbitrage && ./target/release/fa-collector taifex-ticks
```

The MIS collector writes `data/live/<date>/mis_<session>.csv` (book changes) and
`polls_<session>.csv` (one row per poll: send/receive time, success). The analyses use the
poll log to drop stale snapshots.

`.github/workflows/collect.yml` records MIS (and Shioaji, if the `SJ_API_KEY`/`SJ_SEC_KEY`
secrets are set) on GitHub-hosted runners: a day-session run and three overlapping
night-session runs each weekday, plus the tick archives at 18:20 Taipei. It is **off by
default**. It never uploads public artifacts; each run pushes gzip parts to a **private**
data repository (`DATA_REPO` variable, `DATA_REPO_TOKEN` secret: a fine-grained token with
Contents read/write on that repository only). Enable it with the variable
`COLLECT_MARKET_DATA=true`, then merge the parts locally:

```
(cd python && ../.venv/bin/python -m fa.cloud_data <owner>/futures-arbitrage-data)
./target/release/fa-collector mis-to-md
```

## Offline TX probability study

With `data/processed/bars_60s.csv` from `fa-backtest bars` (at least 16 trading dates):

```bash
(cd python && ../.venv/bin/python -m fa.bayesian_tx)
(cd python && ../.venv/bin/python -m unittest discover -s tests -v)
```

See [H5: Bayesian TX](reports/BAYESIAN_TX.md) for the date-pinned run, clock, costs,
reserve protocol and limitations. No new data source, API keys or live process required.

## Design choices

- **Rust** handles the parts that touch every tick: the collectors, archive parsing (30 days and
  28M rows in ~7 s), and the event-driven engine (~1,300 configs over 30 days in ~35 s on 4 cores).
- **Python** handles daily and minute-level statistics, walk-forward selection and reporting.
- **Rejected for now, with reasons in REPORT §6:** NautilusTrader, HFTBacktest, ArbitrageLab
  and RD-Agent. Shioaji is the recommended next data and paper-trading source.
- **Costs are scenarios, not parameters:** the low/base/high commission, latency and spread
  assumptions are never optimised, only reported side by side.
