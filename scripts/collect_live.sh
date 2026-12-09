#!/usr/bin/env bash
# Long-running market-data collection for a machine you control (ideally in Taiwan, always on).
# Read-only: nothing here can place an order.
#
#   scripts/collect_live.sh            # MIS (no account) + Shioaji (if configured)
#
# Shioaji needs a SinoPac account and an API key pair. Put them in .env (never commit it):
#   SJ_API_KEY=...  SJ_SEC_KEY=...
# and install the official Rust implementation: `uv tool install rshioaji` (provides the
# `shioaji` CLI). Market data needs no CA certificate. Run the server in production mode
# (simulation mode has no live market data).
#
# Each collector runs in its own restart loop. A crash, a network drop or the daily
# re-login only costs a few seconds of data. Logs go to logs/.
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs
BIN=./target/release/fa-collector
# build from source when Rust is installed; otherwise use the prebuilt binary (scripts/gcp_setup.sh)
if command -v cargo >/dev/null && [ -f Cargo.toml ]; then cargo build --release -q -p fa-collector || [ -x "$BIN" ] || exit 1; fi
[ -x "$BIN" ] || { echo "missing $BIN (install Rust or run scripts/gcp_setup.sh)" >&2; exit 1; }

loop() { # name, command...
  local name=$1; shift
  while true; do
    echo "[$(date -u +%FT%TZ)] start $name" >> "logs/$name.log"
    "$@" >> "logs/$name.log" 2>&1
    echo "[$(date -u +%FT%TZ)] $name exited ($?), restarting in 10 s" >> "logs/$name.log"
    sleep 10
  done
}

loop mis $BIN mis --out data/live --interval-ms 500 &

if [ -f .env ] && grep -q '^SJ_API_KEY=..*' .env && command -v shioaji >/dev/null; then
  set -a; . <(tr -d '\r' < .env); set +a  # .env saved by Notepad has CRLF line ends
  # works whether `server start` daemonizes or stays in the foreground; `server check`
  # is the watchdog
  shioaji server start --production --no-open >> logs/shioaji-server.log 2>&1 &
  (while true; do
     sleep 60
     shioaji server check >/dev/null 2>&1 || shioaji server start --production --no-open >> logs/shioaji-server.log 2>&1 &
   done) &
  sleep 20
  loop shioaji $BIN shioaji --codes TXFR1,MXFR1,TMFR1,TXFR2,MXFR2,TMFR2 --out data/md/shioaji &
else
  echo "Shioaji not configured (.env with SJ_API_KEY/SJ_SEC_KEY and the shioaji CLI); MIS only." >&2
fi

# daily TAIFEX tick archive at ~18:00 Taipei (10:00 UTC)
(while true; do
   if [ "$(date -u +%H%M)" = "1000" ]; then $BIN taifex-ticks >> logs/ticks.log 2>&1; sleep 60; fi
   sleep 30
 done) &

wait
