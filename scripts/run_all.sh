#!/usr/bin/env bash
# Reproduce the full research pipeline. Research/simulation only: nothing here places orders.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
[ -x "$PY" ] || { uv venv -q .venv && uv pip install -q --python $PY -r python/requirements.txt; }
cargo build --release -q
./target/release/fa-collector taifex-ticks                      # 30-day tick archives (idempotent)
(cd python && ../$PY -m fa.data)                                   # FinMind daily + Yahoo CME/FX
(cd python && ../$PY -c "from fa.data import yahoo
for s in ['MES=F','MNQ=F','MYM=F']: yahoo(s, '1m', refresh=True)")   # CME micros (1m, last 30 days)
./target/release/fa-backtest bars --secs 1 --products TX,MTX,TMF --out data/processed/bars_1s.csv \
    --spreads-out data/processed/spread_trades.csv
./target/release/fa-backtest bars --secs 60 --out data/processed/bars_60s.csv
./target/release/fa-backtest bars --secs 1 --products SPF,UNF,UDF --out data/processed/bars_1s_us.csv
(cd python && ../$PY -m fa.specs inter && ../$PY -m fa.specs calendar)
./target/release/fa-backtest grid --spec data/processed/spec_inter.json --out reports/inter
./target/release/fa-backtest grid --spec data/processed/spec_calendar.json --out reports/calendar
# walk-forward: one continuous OOS path per family (positions carried across windows)
./target/release/fa-backtest wf --spec data/processed/spec_inter.json --out reports/inter --family-fields 6
./target/release/fa-backtest wf --spec data/processed/spec_calendar.json --out reports/calendar --family-fields 5
(cd python && ../$PY -m fa.walkforward inter 6 && ../$PY -m fa.walkforward calendar 5)
# offset arbitrage on recorded books (event-driven, Rust); add data/md/shioaji when recorded
./target/release/fa-collector mis-to-md
./target/release/fa-backtest hf --events data/md/mis --out reports/hf_mis
./target/release/fa-backtest hf --events data/md/mis --out reports/hf_mis_one_side --margin-one-side
if [ -d data/md/shioaji ]; then ./target/release/fa-backtest hf --events data/md/shioaji --out reports/hf_shioaji; fi
if [ -d data/raw/databento ]; then ./target/release/fa-backtest dbn-to-md && \
   ./target/release/fa-backtest hf --market cme --capital 200000 --events data/md/databento --out reports/hf_cme; fi
(cd python && ../$PY -m fa.mis_analysis && ../$PY -m fa.calendar_daily \
    && ../$PY -m fa.cross_market && ../$PY -m fa.us_index_arb && ../$PY -m fa.unf_mm && ../$PY -m fa.cme_pairs \
    && ../$PY -m fa.figures && ../$PY -m fa.appendix)
