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

## Layout

```
crates/
  fa-core/        instruments (official multipliers, fees, margins), cost model, TAIFEX/MIS parsers
  fa-collector/   `mis`: live 5-level books from TAIFEX MIS (no credentials)
                  `taifex-ticks`: daily download of TAIFEX tick archives (30-day window)
  fa-backtest/    tick-replay two-leg spread engine: taker/maker, latency, partial fills,
                  legging, expiry settlement, TAIFEX position offset (部位互抵);
                  `grid` runs parameter sweeps in parallel, `wf` runs walk-forward as one
                  continuous path (positions carried across windows, switches charged)
python/fa/
  data.py           FinMind daily per-contract data, Yahoo CME/FX, tick & MIS loaders
  specs.py          parameter grids for the Rust engine
  walkforward.py    walk-forward / OOS selection over Rust grid output
  mis_analysis.py   executable (bid/ask) arbitrage scan, half-spread calibration
  offset_arb.py     5-level-depth executable TX/MTX/TMF arbitrage with offsetting, latency,
                    partial fills and legging unwinds on live MIS books
  calendar_daily.py 2019-2026 calendar-spread study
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
```

Suggested cron entry for the TAIFEX tick archive, weekdays at 18:00 Taipei time:

```
0 10 * * 1-5 cd /path/to/futures-arbitrage && ./target/release/fa-collector taifex-ticks
```

The MIS collector writes `data/live/<date>/mis_<session>.csv` (book changes) and
`polls_<session>.csv` (one row per poll: send/receive time, success). The analyses use the
poll log to drop stale snapshots. `.github/workflows/collect.yml` can run both collectors
on GitHub-hosted runners. It is **off by default**: read the notes at the top of the file
(artifact visibility, TAIFEX data terms) before setting the repository variable
`COLLECT_MARKET_DATA=true`.

## Design choices

- **Rust** handles the parts that touch every tick: the collectors, archive parsing (30 days and
  28M rows in ~7 s), and the event-driven engine (~1,300 configs over 30 days in ~35 s on 4 cores).
- **Python** handles daily and minute-level statistics, walk-forward selection and reporting.
- **Rejected for now, with reasons in REPORT §6:** NautilusTrader, HFTBacktest, ArbitrageLab
  and RD-Agent. Shioaji is the recommended next data and paper-trading source.
- **Costs are scenarios, not parameters:** the low/base/high commission, latency and spread
  assumptions are never optimised, only reported side by side.
