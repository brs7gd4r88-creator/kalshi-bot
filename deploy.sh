#!/bin/bash
#
# deploy.sh — Deploy Kalshi bot to a remote server.
#
# Usage:
#   ./deploy.sh user@your-server-ip
#
# What this does:
#   1. Bundles all bot files into a tarball
#   2. SCPs it to the server
#   3. SSHs in and runs the server setup
#   4. Installs systemd services for auto-restart
#
# After deploy, the bot runs as two systemd services:
#   kalshi-speed   — the speed bot (momentum strategy on KXBTC15M)
#   kalshi-exits   — the exit manager (15m preset)
#
# Control:
#   ssh user@server
#   sudo systemctl status kalshi-speed
#   sudo journalctl -u kalshi-speed -f     # live logs
#   sudo systemctl restart kalshi-speed
#   sudo systemctl stop kalshi-speed

set -e
cd "$(dirname "$0")"

# ── Parse args ──
if [ -z "$1" ]; then
    echo ""
    echo "  Usage: ./deploy.sh user@server-ip"
    echo ""
    echo "  Example: ./deploy.sh root@123.45.67.89"
    echo "           ./deploy.sh ubuntu@my-vps.com"
    echo ""
    exit 1
fi

SERVER="$1"
REMOTE_DIR="/opt/kalshi-bot"
BUNDLE="kalshi-bot-deploy.tar.gz"

# ── Colors ──
GREEN='\033[32m'
CYAN='\033[36m'
YELLOW='\033[33m'
RED='\033[31m'
BOLD='\033[1m'
DIM='\033[2m'
RESET='\033[0m'

echo -e "\n  ${BOLD}KALSHI BOT DEPLOYMENT${RESET}\n"
echo -e "  Server: ${CYAN}${SERVER}${RESET}"
echo -e "  Remote dir: ${CYAN}${REMOTE_DIR}${RESET}"
echo ""

# ── Step 1: Bundle files ──
echo -e "  ${YELLOW}[1/4]${RESET} Bundling bot files..."

# Collect the files we need
FILES=(
    # Core bot files
    speed_bot.py
    exits.py
    client.py
    config.py
    database.py
    parsing.py
    paper_trader.py
    # Supporting files
    auto.py
    edge_finder.py
    bot.py
    report.py
    scanner.py
    strategies.py
    trader.py
    portfolio.py
    # Config
    requirements.txt
    launch.sh
    # Private key
    kalshi_private_key.pem
    # Server setup
    server_setup.sh
)

# Create tarball (only include files that exist)
EXISTING_FILES=()
for f in "${FILES[@]}"; do
    if [ -f "$f" ]; then
        EXISTING_FILES+=("$f")
    else
        echo -e "    ${DIM}Skip: $f (not found)${RESET}"
    fi
done

tar -czf "$BUNDLE" "${EXISTING_FILES[@]}"
SIZE=$(du -h "$BUNDLE" | cut -f1)
echo -e "    Created ${BUNDLE} (${SIZE})"

# ── Step 2: Upload to server ──
echo -e "\n  ${YELLOW}[2/4]${RESET} Uploading to ${SERVER}..."
scp "$BUNDLE" "${SERVER}:/tmp/${BUNDLE}"
echo -e "    ${GREEN}Upload complete${RESET}"

# ── Step 3: Extract and setup on server ──
echo -e "\n  ${YELLOW}[3/4]${RESET} Setting up on server..."
ssh "$SERVER" bash -s "$REMOTE_DIR" "$BUNDLE" << 'REMOTE_SETUP'
set -e
REMOTE_DIR="$1"
BUNDLE="$2"

# Create directory
sudo mkdir -p "$REMOTE_DIR"
sudo mkdir -p "$REMOTE_DIR/data"

# Extract
sudo tar -xzf "/tmp/$BUNDLE" -C "$REMOTE_DIR"
rm -f "/tmp/$BUNDLE"

# Secure the private key
sudo chmod 600 "$REMOTE_DIR/kalshi_private_key.pem"
sudo chmod 755 "$REMOTE_DIR/launch.sh"

# Install Python deps
echo "  Installing Python dependencies..."
if command -v apt &> /dev/null; then
    sudo apt-get update -qq
    sudo apt-get install -y -qq python3 python3-pip tmux > /dev/null 2>&1
fi

cd "$REMOTE_DIR"
sudo pip3 install -r requirements.txt --break-system-packages 2>/dev/null || sudo pip3 install -r requirements.txt

# Create data directory
mkdir -p data

echo "  Server setup complete."
REMOTE_SETUP

echo -e "    ${GREEN}Server setup complete${RESET}"

# ── Step 4: Install systemd services ──
echo -e "\n  ${YELLOW}[4/4]${RESET} Installing systemd services..."
ssh "$SERVER" bash -s "$REMOTE_DIR" << 'SYSTEMD_SETUP'
set -e
REMOTE_DIR="$1"

# Speed Bot service — runs the momentum strategy on KXBTC15M
sudo tee /etc/systemd/system/kalshi-speed.service > /dev/null << EOF
[Unit]
Description=Kalshi Speed Bot (KXBTC15M Momentum)
After=network.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${REMOTE_DIR}
ExecStart=/usr/bin/python3 ${REMOTE_DIR}/speed_bot.py --series KXBTC15M
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

# Exit Manager service — monitors positions with 15m preset
sudo tee /etc/systemd/system/kalshi-exits.service > /dev/null << EOF
[Unit]
Description=Kalshi Exit Manager (15m preset)
After=network.target kalshi-speed.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${REMOTE_DIR}
ExecStart=/usr/bin/python3 ${REMOTE_DIR}/exits.py --preset 15m
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

# Reload and enable (but don't start yet — let the user decide)
sudo systemctl daemon-reload
sudo systemctl enable kalshi-speed kalshi-exits

echo "  Systemd services installed and enabled."
echo "  They will auto-start on boot but are NOT running yet."
SYSTEMD_SETUP

echo -e "    ${GREEN}Services installed${RESET}"

# Clean up local bundle
rm -f "$BUNDLE"

echo -e "\n  ${BOLD}${GREEN}DEPLOYMENT COMPLETE${RESET}\n"
echo -e "  ${BOLD}To start the bot:${RESET}"
echo -e "    ssh ${SERVER}"
echo -e "    sudo systemctl start kalshi-speed kalshi-exits"
echo ""
echo -e "  ${BOLD}To watch logs:${RESET}"
echo -e "    sudo journalctl -u kalshi-speed -f       # speed bot"
echo -e "    sudo journalctl -u kalshi-exits -f       # exit manager"
echo ""
echo -e "  ${BOLD}Or use tmux (interactive dashboard):${RESET}"
echo -e "    cd ${REMOTE_DIR}"
echo -e "    ./launch.sh KXBTC15M --only-speed"
echo ""
echo -e "  ${BOLD}Manage:${RESET}"
echo -e "    sudo systemctl stop kalshi-speed kalshi-exits    # stop"
echo -e "    sudo systemctl restart kalshi-speed              # restart"
echo -e "    sudo systemctl status kalshi-speed               # status"
echo -e "    python3 ${REMOTE_DIR}/report.py                  # trade report"
echo ""
