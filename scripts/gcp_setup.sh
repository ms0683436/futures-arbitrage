#!/usr/bin/env bash
# One-time setup of an always-on collector on a fresh Ubuntu VM (written for a Google Cloud
# e2-micro in asia-east1, Taiwan). Read-only market data: nothing here can place an order.
#
#   curl -fsSL https://raw.githubusercontent.com/ms0683436/futures-arbitrage/main/scripts/gcp_setup.sh | bash
#
# What it does (safe to run again):
#   1. installs git/curl, adds 2 GB swap (e2-micro has 1 GB RAM)
#   2. clones this repository to ~/futures-arbitrage and downloads the prebuilt static
#      fa-collector binary (no Rust toolchain needed on the VM)
#   3. installs uv and SinoPac's official `rshioaji` (the `shioaji` CLI)
#   4. creates ~/futures-arbitrage/.env (permissions 600) for SJ_API_KEY / SJ_SEC_KEY
#   5. installs a systemd service `fa-collect` that runs scripts/collect_live.sh at boot and
#      restarts it if it stops. Without keys it records MIS only; add the keys, then
#      `sudo systemctl restart fa-collect`.
set -euo pipefail
REPO=https://github.com/ms0683436/futures-arbitrage.git
BIN_URL=https://github.com/ms0683436/futures-arbitrage/releases/download/collector-latest/fa-collector-x86_64-linux-musl
DIR="$HOME/futures-arbitrage"

echo "== packages"
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl ca-certificates >/dev/null

echo "== swap"
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "== repository and collector binary"
[ -d "$DIR/.git" ] || git clone -q "$REPO" "$DIR"
git -C "$DIR" pull -q --ff-only
mkdir -p "$DIR/target/release" "$DIR/logs"
if curl -fsSL "$BIN_URL" -o "$DIR/target/release/fa-collector.new"; then
  chmod +x "$DIR/target/release/fa-collector.new"
  mv "$DIR/target/release/fa-collector.new" "$DIR/target/release/fa-collector"
else
  echo "prebuilt binary not available; building from source (10-30 min on e2-micro)"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq build-essential >/dev/null
  [ -x "$HOME/.cargo/bin/cargo" ] || curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal >/dev/null
  (cd "$DIR" && "$HOME/.cargo/bin/cargo" build --release -q -p fa-collector)
fi
"$DIR/target/release/fa-collector" --help >/dev/null

echo "== uv + rshioaji"
command -v uv >/dev/null || [ -x "$HOME/.local/bin/uv" ] || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
"$HOME/.local/bin/uv" tool install -q --upgrade rshioaji
"$HOME/.local/bin/shioaji" version

echo "== .env"
if [ ! -f "$DIR/.env" ]; then
  printf 'SJ_API_KEY=\nSJ_SEC_KEY=\n' > "$DIR/.env"
fi
chmod 600 "$DIR/.env"

echo "== systemd service"
sudo tee /etc/systemd/system/fa-collect.service >/dev/null <<EOF
[Unit]
Description=futures-arbitrage market data collection (read-only, no orders)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$DIR
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$DIR/scripts/collect_live.sh
Restart=always
RestartSec=30
KillMode=control-group

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now fa-collect
sudo systemctl restart fa-collect

echo
echo "Done. Recording MIS now; Shioaji starts once you fill in the keys:"
echo "  nano $DIR/.env          # SJ_API_KEY=...  SJ_SEC_KEY=..."
echo "  sudo systemctl restart fa-collect"
echo "Check:  systemctl status fa-collect --no-pager;  ls -la $DIR/data/md/shioaji/*/ $DIR/data/live/*/"
