#!/bin/bash
# Wait until TAIFEX is closed, then backfill Shioaji historical ticks and rerun the
# check/build/scan pipeline (fa/sj_history.py). Read-only market data, no orders.
# Run inside WSL/Linux from anywhere:  bash scripts/sj_backfill.sh [--start YYYY-MM-DD]
set -u
cd "$(dirname "$0")/../python"
PY=../.venv/bin/python
mkdir -p ../logs
log=../logs/sj_backfill_$(date +%Y%m%d_%H%M).log
exec > >(tee -a "$log") 2>&1
echo "[$(date '+%F %T')] waiting for a non-trading window"
until $PY -c 'import sys; from fa.sj_history import in_session; sys.exit(1 if in_session() else 0)'; do
  sleep 60
done
[ $# -eq 0 ] && set -- --start 2026-11-01
echo "[$(date '+%F %T')] fetch $*"
$PY -m fa.sj_history fetch "$@"
for step in check build scan; do
  echo "[$(date '+%F %T')] $step"
  $PY -m fa.sj_history $step || { echo "$step failed"; exit 1; }
done
echo "[$(date '+%F %T')] done"
