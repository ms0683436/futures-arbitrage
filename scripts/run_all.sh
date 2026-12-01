#!/usr/bin/env bash
# Reproduce the full research pipeline. Research/simulation only: nothing here places orders.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
[ -x "$PY" ] || { uv venv -q .venv && uv pip install -q --python $PY -r python/requirements.txt; }
cargo build --release -q
./target/release/fa-collector taifex-ticks                      # 30-day tick archives (idempotent)
(cd python && ../$PY -m fa.data)                                   # FinMind daily + Yahoo CME/FX
./target/release/fa-backtest bars --secs 1 --products TX,MTX,TMF --out data/processed/bars_1s.csv \
    --spreads-out data/processed/spread_trades.csv
./target/release/fa-backtest bars --secs 60 --out data/processed/bars_60s.csv
./target/release/fa-backtest bars --secs 1 --products SPF,UNF,UDF --out data/processed/bars_1s_us.csv
(cd python && ../$PY -m fa.specs inter && ../$PY -m fa.specs calendar)
./target/release/fa-backtest grid --spec data/processed/spec_inter.json --out reports/inter
./target/release/fa-backtest grid --spec data/processed/spec_calendar.json --out reports/calendar
(cd python && ../$PY -m fa.walkforward inter 5 && ../$PY -m fa.walkforward calendar 5)
(cd python && ../$PY -m fa.mis_analysis && ../$PY -m fa.calendar_daily \
    && ../$PY -m fa.cross_market && ../$PY -m fa.us_index_arb && ../$PY -m fa.figures)
