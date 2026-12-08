#!/usr/bin/env bash
# Always-on recorder for a cloud computer you do not administer (e.g. a ChatGPT dot):
# no sudo, no systemd, no Rust toolchain. Read-only market data: nothing can place an order.
#
#   git clone https://github.com/ms0683436/futures-arbitrage.git && cd futures-arbitrage
#   scripts/dot_collect.sh setup        # prebuilt collector + rshioaji, creates .env (600)
#   # fill .env: DATA_REPO, DATA_REPO_TOKEN, optional SJ_API_KEY / SJ_SEC_KEY
#   scripts/dot_collect.sh start        # background: recorders + push every 30 min
#   scripts/dot_collect.sh status       # heartbeat, row counts, last push
#   scripts/dot_collect.sh ensure       # for a scheduled check: restart only what is not running
#   scripts/dot_collect.sh test 10      # 10-minute foreground test, then push everything
#   scripts/dot_collect.sh stop
#
# The machine may be reclaimed without notice, so finished sessions are pushed to the
# private DATA_REPO every 30 minutes and then deleted locally (scripts/push_data.sh), and a
# heartbeat goes to status/<hostname>.txt there. Restart with `start` if the heartbeat stops.
set -uo pipefail
cd "$(dirname "$0")/.."
DIR=$(pwd)
BIN_URL=https://github.com/ms0683436/futures-arbitrage/releases/download/collector-latest/fa-collector-x86_64-linux-musl
export PATH="$HOME/.local/bin:$PATH"
mkdir -p logs data target/release

load_env() { [ -f .env ] && { set -a; . ./.env; set +a; }; }

write_status() {
  {
    echo "host: $(hostname) | now: $(TZ=Asia/Taipei date '+%F %T') Taipei | up since: $(cat logs/started 2>/dev/null)"
    echo "egress IP / country: $(curl -s --max-time 5 https://ipinfo.io/ip) / $(curl -s --max-time 5 https://ipinfo.io/country)"
    echo "disk: $(df -h . | tail -1)"
    echo "--- unpushed files (rows)"
    find data/live data/md/shioaji -name '*.csv' 2>/dev/null | sort | while read -r f; do echo "$f $(($(wc -l < "$f") - 1))"; done
    for l in mis shioaji shioaji-server push; do
      [ -f logs/$l.log ] && { echo "--- tail logs/$l.log"; tail -5 logs/$l.log; }
    done
  } > logs/status.txt 2>&1
}

push() { # extra env passed through
  load_env
  [ -n "${DATA_REPO:-}" ] && [ -n "${DATA_REPO_TOKEN:-}" ] || { echo "DATA_REPO / DATA_REPO_TOKEN missing in .env"; return 1; }
  write_status
  STATUS_FILE=logs/status.txt "$@" scripts/push_data.sh
}

case "${1:-}" in
  setup)
    if curl -fsSL "$BIN_URL" -o target/release/fa-collector.new; then
      chmod +x target/release/fa-collector.new && mv target/release/fa-collector.new target/release/fa-collector
    elif command -v cargo >/dev/null; then cargo build --release -q -p fa-collector
    else echo "cannot download $BIN_URL and no Rust toolchain" >&2; exit 1; fi
    ./target/release/fa-collector --help >/dev/null && echo "collector ok"
    command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
    uv tool install -q --upgrade rshioaji && shioaji version
    [ -f .env ] || printf 'DATA_REPO=\nDATA_REPO_TOKEN=\nSJ_API_KEY=\nSJ_SEC_KEY=\n' > .env
    chmod 600 .env
    echo "now fill in .env, then: scripts/dot_collect.sh test 10"
    ;;
  start)
    "$0" stop >/dev/null 2>&1
    TZ=Asia/Taipei date '+%F %T' > logs/started
    # collect_live.sh: MIS + Shioaji (if keys) + daily tick archive, each with auto-restart
    setsid nohup scripts/collect_live.sh > logs/collect_live.out 2>&1 < /dev/null &
    echo $! > logs/collect.pid
    setsid nohup bash -c '
      while true; do
        sleep 1800
        echo "[$(date -u +%FT%TZ)] push" >> logs/push.log
        "'"$0"'" push-finished >> logs/push.log 2>&1
      done' > /dev/null 2>&1 < /dev/null &
    echo $! > logs/pusher.pid
    echo "started; first push in 30 min. Check: $0 status"
    ;;
  push-finished)
    push env FINISHED_ONLY=1 DELETE_PUSHED=1 PUSH_LOGS=0
    ;;
  push-all)
    push env PUSH_LOGS=1
    ;;
  test)
    MIN=${2:-10}
    load_env
    echo "recording ${MIN} min in the foreground..."
    TZ=Asia/Taipei date '+%F %T' > logs/started
    timeout $((MIN * 60 + 60)) ./target/release/fa-collector mis --out data/live --interval-ms 500 --minutes "$MIN" > logs/mis.log 2>&1 &
    if [ -n "${SJ_API_KEY:-}" ] && command -v shioaji >/dev/null; then
      shioaji server start --production --no-open >> logs/shioaji-server.log 2>&1 &
      for _ in $(seq 60); do shioaji server check >/dev/null 2>&1 && break; sleep 2; done
      shioaji server check >/dev/null 2>&1 && echo "shioaji server up" || echo "shioaji server NOT up: see logs/shioaji-server.log"
      timeout $((MIN * 60 + 60)) ./target/release/fa-collector shioaji --codes TXFR1,MXFR1,TMFR1,TXFR2,MXFR2,TMFR2 --out data/md/shioaji --minutes "$MIN" > logs/shioaji.log 2>&1 &
    else
      echo "no SJ_API_KEY in .env: MIS only"
    fi
    wait
    shioaji server stop >/dev/null 2>&1
    write_status; cat logs/status.txt
    push env PUSH_LOGS=1 && rm -rf data/live data/md/shioaji
    ;;
  ensure)
    [ -x target/release/fa-collector ] && command -v shioaji >/dev/null || "$0" setup
    ok=1
    for p in collect pusher; do
      [ -f logs/$p.pid ] && kill -0 "$(cat logs/$p.pid)" 2>/dev/null || ok=0
    done
    if [ $ok = 1 ]; then echo "ENSURE: already running"; else echo "ENSURE: restarting"; "$0" start; fi
    write_status; head -2 logs/status.txt; tail -8 logs/status.txt
    ;;
  status)
    write_status; cat logs/status.txt
    for p in collect pusher; do
      if [ -f logs/$p.pid ] && kill -0 "$(cat logs/$p.pid)" 2>/dev/null; then echo "$p: running"; else echo "$p: NOT running"; fi
    done
    ;;
  stop)
    for p in pusher collect; do
      [ -f logs/$p.pid ] && kill -- -"$(cat logs/$p.pid)" 2>/dev/null; rm -f logs/$p.pid
    done
    pkill -f "^./target/release/fa-collector " 2>/dev/null
    command -v shioaji >/dev/null && shioaji server stop >/dev/null 2>&1
    echo stopped
    ;;
  *) sed -n 2,16p "$0"; exit 1 ;;
esac
