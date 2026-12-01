# futures-arbitrage

Research project asking one question: **can an individual using an ordinary broker API earn a
stable positive expectancy from futures arbitrage after every real cost?** It starts with
Taiwan (TAIFEX), and the architecture extends to US markets.

> **Research, backtesting and simulation only. There is no order-routing code in this repository.**

**Result so far:** no. See [`reports/REPORT.md`](reports/REPORT.md) (Traditional Chinese) for
the full study: TX/MTX/TMF pure arbitrage, near/far calendar spreads, Taiwan–US statistical
arbitrage, and TAIFEX US-index futures vs CME. The one open question, UNF market-making hedged
on CME, needs a paid real-time CME feed to resolve.

## Layout

```
crates/
  fa-core/        instruments (official multipliers, fees, margins), cost model, TAIFEX/MIS parsers
  fa-collector/   `mis`: live 5-level books from TAIFEX MIS (no credentials)
                  `taifex-ticks`: daily download of TAIFEX tick archives (30-day window)
  fa-backtest/    tick-replay two-leg spread engine: taker/maker, latency, partial fills,
                  legging, expiry settlement; `grid` runs parameter sweeps in parallel
python/fa/
  data.py           FinMind daily per-contract data, Yahoo CME/FX, tick & MIS loaders
  specs.py          parameter grids for the Rust engine
  walkforward.py    walk-forward / OOS selection over Rust grid output
  mis_analysis.py   executable (bid/ask) arbitrage scan, half-spread calibration
  calendar_daily.py 2019-2026 calendar-spread study
  cross_market.py   TX vs NQ/ES lead-lag, TX vs NQ/ES/SOX daily pairs
  us_index_arb.py   SPF/UNF/UDF vs ES/NQ/YM convergence & market-making study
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

## Design choices

- **Rust** handles the parts that touch every tick: the collectors, archive parsing (30 days and
  28M rows in ~7 s), and the event-driven engine (~1,300 configs over 30 days in ~35 s on 4 cores).
- **Python** handles daily and minute-level statistics, walk-forward selection and reporting.
- **Rejected for now, with reasons in REPORT §6:** NautilusTrader, HFTBacktest, ArbitrageLab
  and RD-Agent. Shioaji is the recommended next data and paper-trading source.
- **Costs are scenarios, not parameters:** the low/base/high commission, latency and spread
  assumptions are never optimised, only reported side by side.
