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

trading_now() { # TAIFEX day 08:45-13:45 / night 15:00-05:00 Taipei, minus 5 min at each end
  local wd hm
  wd=$(TZ=Asia/Taipei date +%u)                  # 1 = Monday
  hm=$((10#$(TZ=Asia/Taipei date +%H%M)))
  if [ "$wd" -le 5 ] && { { [ "$hm" -ge 850 ] && [ "$hm" -lt 1340 ]; } || [ "$hm" -ge 1505 ]; }; then return 0; fi
  [ "$wd" -ge 2 ] && [ "$wd" -le 6 ] && [ "$hm" -lt 455 ]  # night session after midnight (Tue-Sat)
}

loop mis $BIN mis --out data/live --interval-ms 500 &

if [ -f .env ] && grep -q '^SJ_API_KEY=..*' .env && command -v shioaji >/dev/null; then
  set -a; . <(tr -d '\r' < .env); set +a  # .env saved by Notepad has CRLF line ends
  # works whether `server start` daemonizes or stays in the foreground; `server check`
  # is the watchdog
  shioaji server start --production --no-open >> logs/shioaji-server.log 2>&1 &
  # The server's link to SinoPac can drop while its local API still answers `server check`
  # (2026-12-09 14:04: "Connection reset by peer", no data for the next session). So also
  # restart it when no Shioaji file has grown for 3 min in trading hours. The wait between
  # such restarts doubles up to 30 min, so a holiday (no data at all) costs a few restarts only.
  (backoff=180; last_kick=0
   while true; do
     sleep 60
     if trading_now && ! find data/md/shioaji -name '*.csv' -mmin -3 2>/dev/null | grep -q .; then
       now=$(date +%s)
       if [ $((now - last_kick)) -ge "$backoff" ]; then
         echo "[$(date -u +%FT%TZ)] no Shioaji data for 3 min in trading hours: restarting the server" >> logs/shioaji-server.log
         shioaji server stop >/dev/null 2>&1; pkill -f '[s]hioaji server start'; sleep 2
         last_kick=$now; backoff=$((backoff * 2 > 1800 ? 1800 : backoff * 2))
       fi
     else
       backoff=180
     fi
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
