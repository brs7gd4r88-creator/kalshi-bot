#!/bin/bash
#
# server_setup.sh — Run this ON the server after copying bot files.
#
# If you prefer manual setup over deploy.sh, do:
#   1. scp -r kalshi-bot/ user@server:/opt/kalshi-bot/
#   2. ssh user@server
#   3. cd /opt/kalshi-bot && bash server_setup.sh
#

set -e
cd "$(dirname "$0")"

GREEN='\033[32m'
CYAN='\033[36m'
YELLOW='\033[33m'
RED='\033[31m'
BOLD='\033[1m'
RESET='\033[0m'

echo -e "\n  ${BOLD}KALSHI BOT SERVER SETUP${RESET}\n"

# ── Check Python ──
if ! command -v python3 &> /dev/null; then
    echo -e "  ${YELLOW}Installing Python 3...${RESET}"
    if command -v apt &> /dev/null; then
        sudo apt-get update -qq && sudo apt-get install -y python3 python3-pip
    elif command -v yum &> /dev/null; then
        sudo yum install -y python3 python3-pip
    else
        echo -e "  ${RED}Can't auto-install Python. Install python3 and pip3 manually.${RESET}"
        exit 1
    fi
fi
echo -e "  Python: $(python3 --version)"

# ── Install tmux if missing ──
if ! command -v tmux &> /dev/null; then
    echo -e "  ${YELLOW}Installing tmux...${RESET}"
    if command -v apt &> /dev/null; then
        sudo apt-get install -y -qq tmux
    elif command -v yum &> /dev/null; then
        sudo yum install -y tmux
    fi
fi

# ── Install Python deps ──
echo -e "  ${CYAN}Installing Python dependencies...${RESET}"
pip3 install -r requirements.txt --break-system-packages 2>/dev/null || pip3 install -r requirements.txt
echo -e "  ${GREEN}Dependencies installed${RESET}"

# ── Create data directory ──
mkdir -p data
echo -e "  Created data/ directory"

# ── Secure private key ──
if [ -f "kalshi_private_key.pem" ]; then
    chmod 600 kalshi_private_key.pem
    echo -e "  ${GREEN}Private key found and secured${RESET}"
else
    echo -e "  ${RED}WARNING: kalshi_private_key.pem not found!${RESET}"
    echo -e "  Copy your Kalshi private key to this directory."
fi

# ── Make scripts executable ──
chmod +x launch.sh deploy.sh 2>/dev/null || true

# ── Test connection ──
echo -e "\n  ${CYAN}Testing Kalshi API connection...${RESET}"
python3 -c "
from client import KalshiClient
c = KalshiClient()
data = c.get_events(status='open', series_ticker='KXBTC15M', limit=1)
events = data.get('events', [])
if events:
    print(f'  Connected! Found: {events[0].get(\"event_ticker\", \"?\")}')
else:
    print('  Connected but no active KXBTC15M events right now.')
" 2>&1 || echo -e "  ${RED}Connection test failed — check your API key and key path${RESET}"

echo -e "\n  ${BOLD}${GREEN}Setup complete!${RESET}\n"
echo -e "  ${BOLD}Quick start:${RESET}"
echo -e "    python3 speed_bot.py --series KXBTC15M        # Run momentum bot"
echo -e "    ./launch.sh KXBTC15M --only-speed             # Tmux: bot + exit manager"
echo -e "    ./launch.sh KXBTC15M                          # Tmux: full system"
echo ""
echo -e "  ${BOLD}Or install as systemd services:${RESET}"
echo -e "    # See deploy.sh for automatic service installation"
echo ""
