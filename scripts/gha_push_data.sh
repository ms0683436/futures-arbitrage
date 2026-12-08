#!/usr/bin/env bash
# Pushes this run's recordings to a PRIVATE data repository (called by collect.yml).
# Each run adds its own files, so overlapping runs never overwrite each other:
#   live/<date>/mis_<session>.r<run>.csv.gz       MIS 5-level snapshots
#   live/<date>/polls_<session>.r<run>.csv.gz
#   md/shioaji/<date>/<session>.r<run>.csv.gz     Shioaji ticks + books (exchange ms timestamps)
#   raw/taifex_ticks/<archive>.zip                TAIFEX 30-day archives (added once)
#   logs/<date>/<run>/*.log.gz                    collector / server logs
# python -m fa.cloud_data merges the parts back into data/ for the backtests.
#
# Env: DATA_REPO (owner/name), DATA_REPO_TOKEN (fine-grained token, Contents: write on that
# repository only). Only the blob-less tip of the data repo is fetched, so this stays fast as
# the repository grows.
set -euo pipefail
: "${DATA_REPO:?set the DATA_REPO variable}" "${DATA_REPO_TOKEN:?set the DATA_REPO_TOKEN secret}"
SRC=$(pwd)
RUN="${GITHUB_RUN_ID:-local$(date +%s)}-${GITHUB_RUN_ATTEMPT:-1}"
W=$(mktemp -d)

cd "$SRC/data"
files=()
while IFS= read -r f; do
  [ -s "$f" ] || continue
  rel=${f#./}
  dest="${rel%.csv}.r$RUN.csv.gz"
  mkdir -p "$W/$(dirname "$dest")"
  gzip -9c "$f" > "$W/$dest"
  # GitHub rejects files over 100 MB
  if [ $(stat -c %s "$W/$dest") -gt 95000000 ]; then
    split -b 90m -d "$W/$dest" "$W/$dest.part"
    rm "$W/$dest"
    for p in "$W/$dest".part*; do files+=("${p#$W/}"); done
  else
    files+=("$dest")
  fi
done < <(find ./live ./md/shioaji -name '*.csv' 2>/dev/null | sort)
ticks=()
if [ -d raw/taifex_ticks ]; then
  mkdir -p "$W/raw/taifex_ticks"
  for z in raw/taifex_ticks/*.zip; do [ -f "$z" ] && cp "$z" "$W/$z" && ticks+=("$z"); done
fi
if [ -d "$SRC/logs" ] && ls "$SRC/logs"/*.log >/dev/null 2>&1; then
  L="logs/$(TZ=Asia/Taipei date +%Y%m%d)/$RUN"
  mkdir -p "$W/$L"
  for l in "$SRC/logs"/*.log; do gzip -9c "$l" > "$W/$L/$(basename "$l").gz"; files+=("$L/$(basename "$l").gz"); done
fi
[ ${#files[@]} -gt 0 ] || [ ${#ticks[@]} -gt 0 ] || { echo "nothing to push"; exit 0; }

cd "$W"
git init -q -b main
git config user.name "fa-collector"
git config user.email "fa-collector@users.noreply.github.com"
git remote add origin "${DATA_REMOTE:-https://x-access-token:${DATA_REPO_TOKEN}@github.com/${DATA_REPO}.git}"
git config remote.origin.promisor true
git config remote.origin.partialclonefilter blob:none
for attempt in 1 2 3 4 5 6; do
  if git ls-remote --exit-code --heads origin main >/dev/null 2>&1; then
    git fetch -q --depth 1 --filter=blob:none origin main
    git reset -q --mixed FETCH_HEAD          # index = remote tip; our new files stay untracked
  elif [ $attempt = 1 ] && ! git ls-remote origin >/dev/null 2>&1; then
    echo "::error::cannot reach $DATA_REPO with DATA_REPO_TOKEN (wrong name, token expired, or token lacks Contents: write on it)"
    exit 1
  fi
  add=("${files[@]}")
  for z in "${ticks[@]}"; do git ls-files --error-unmatch "$z" >/dev/null 2>&1 || add+=("$z"); done
  [ ${#add[@]} -gt 0 ] || { echo "nothing new"; exit 0; }
  git add -- "${add[@]}"
  git commit -q -m "data: run $RUN (${#add[@]} files)"
  if git push -q origin HEAD:main 2>/dev/null; then
    echo "pushed ${#add[@]} files to $DATA_REPO"
    exit 0
  fi
  echo "push rejected (attempt $attempt), retrying"
  sleep $((attempt * 7))
done
echo "::error::push to $DATA_REPO failed"
exit 1
