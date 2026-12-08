#!/usr/bin/env bash
# Records one trading-session slice on a GitHub-hosted runner (called by
# .github/workflows/collect.yml). Read-only market data: nothing here can place an order.
#
# Env:
#   JOB_T0        job start (unix s); recording stops by JOB_T0 + MAX_MIN so the upload step
#                 still fits in the job timeout
#   MAX_MIN       default 335
#   MINUTES       manual test length (empty or 0 = until the session ends: 13:50 / 05:05 Taipei)
#   SJ_API_KEY / SJ_SEC_KEY   optional; without them only MIS is recorded
#
# The repository is public, so its Actions logs are public: collector and Shioaji server
# output goes to logs/ (pushed to the private data repo only). The console gets row counts.
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs data
BIN=./target/release/fa-collector

now=$(date +%s)
T0=${JOB_T0:-$now}
HARD=$((T0 + ${MAX_MIN:-335} * 60))
if [ -n "${MINUTES:-}" ] && [ "${MINUTES}" != 0 ]; then
  END=$((now + MINUTES * 60))
else
  hm=$((10#$(TZ=Asia/Taipei date +%H%M)))
  if [ $hm -ge 600 ] && [ $hm -lt 1350 ]; then END=$(TZ=Asia/Taipei date -d 'today 13:50' +%s)
  elif [ $hm -lt 600 ]; then END=$(TZ=Asia/Taipei date -d 'today 05:05' +%s)
  else END=$(TZ=Asia/Taipei date -d 'tomorrow 05:05' +%s); fi
fi
DEADLINE=$((END < HARD ? END : HARD))
echo "recording until $(TZ=Asia/Taipei date -d @$DEADLINE '+%F %H:%M') Taipei"

# runs "$@ --minutes <remaining>" again after any exit until the deadline
loop() { # name, command...
  local name=$1; shift
  while true; do
    local left=$(( (DEADLINE - $(date +%s)) / 60 ))
    [ $left -ge 1 ] || break
    echo "[$(date -u +%FT%TZ)] start $name ($left min)" >> "logs/$name.log"
    timeout $((left * 60 + 120)) "$@" --minutes $left >> "logs/$name.log" 2>&1
    echo "[$(date -u +%FT%TZ)] $name exited ($?)" >> "logs/$name.log"
    sleep 10
  done
}

loop mis $BIN mis --out data/live --interval-ms 500 &

SJ=0
if [ -n "${SJ_API_KEY:-}" ] && [ -n "${SJ_SEC_KEY:-}" ]; then
  SJ=1
  start_server() { shioaji server start --production --no-open >> logs/shioaji-server.log 2>&1 & }
  start_server
  for _ in $(seq 60); do shioaji server check >/dev/null 2>&1 && break; sleep 2; done
  if shioaji server check >/dev/null 2>&1; then echo "shioaji server up"; else echo "::warning::shioaji server not up after 2 min (see logs in the data repo)"; fi
  (while [ $(date +%s) -lt $DEADLINE ]; do
     sleep 60
     shioaji server check >/dev/null 2>&1 || start_server
   done) &
  loop shioaji $BIN shioaji --codes TXFR1,MXFR1,TMFR1,TXFR2,MXFR2,TMFR2 --out data/md/shioaji &
else
  echo "SJ_API_KEY / SJ_SEC_KEY secrets not set: MIS only"
fi

# progress line every 30 min (row counts only)
while [ $(date +%s) -lt $DEADLINE ]; do
  left=$((DEADLINE - $(date +%s)))
  sleep $((left > 1800 ? 1800 : (left > 0 ? left : 1)))
  echo "[$(TZ=Asia/Taipei date +%H:%M)] rows: $(find data -name '*.csv' -exec cat {} + 2>/dev/null | wc -l)"
done
sleep 15
pkill -f "^$BIN " 2>/dev/null
[ $SJ = 1 ] && shioaji server stop >/dev/null 2>&1
wait 2>/dev/null

{
  echo "### Recorded rows"
  echo '| file | rows |'
  echo '|---|---|'
  find data -name '*.csv' | sort | while read -r f; do echo "| ${f#data/} | $(($(wc -l < "$f") - 1)) |"; done
} | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
if [ $SJ = 1 ] && ! find data/md/shioaji -name '*.csv' 2>/dev/null | grep -q .; then
  echo "::warning::Shioaji recorded nothing (login refused from an overseas IP, wrong keys, no session, or an API change). The server log is in the data repo under logs/."
fi
exit 0
