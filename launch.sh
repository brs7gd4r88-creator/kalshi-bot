#!/bin/bash
#
# launch.sh — Run the full Kalshi trading system.
#
# Three components:
#   1. Edge Finder (auto.py) — polls every 45s, finds structural edges
#   2. Speed Bot (speed_bot.py) — WebSocket, real-time market making + sniping
#   3. Exit Manager (exits.py) — monitors all positions, takes profit / cuts losses
#
# Usage:
#   ./launch.sh KXBTCD              # Full system, paper mode, all timeframes
#   ./launch.sh KXBTCD --live       # Full system, live mode (careful!)
#   ./launch.sh KXBTCD --only-edge  # Just the edge finder
#   ./launch.sh KXBTCD --only-speed # Just the speed bot
#   ./launch.sh KXBTCD --only-exits # Just the exit manager
#
#   Timeframe filtering:
#   ./launch.sh KXBTCD --speed-tf 15m            # Speed bot on 15-min markets only
#   ./launch.sh KXBTCD --edge-tf 1h              # Edge finder on hourly markets only
#   ./launch.sh KXBTCD --speed-tf 15m --edge-tf 1h  # Split: speed=15m, edge=hourly
#
# tmux controls:
#   Ctrl+B then D         — Detach (bots keep running in background)
#   Ctrl+B then arrow key — Switch between panes
#   tmux attach -t kalshi — Reattach
#   tmux kill-session -t kalshi — Stop everything
#

set -e
cd "$(dirname "$0")"

SERIES="${1:-KXBTCD}"
LIVE_FLAG=""
ONLY=""
SPEED_TF="all"
EDGE_TF="all"

shift || true
for arg in "$@"; do
    case "$arg" in
        --live) LIVE_FLAG="--live" ;;
        --only-edge) ONLY="edge" ;;
        --only-speed) ONLY="speed" ;;
        --only-exits) ONLY="exits" ;;
        --speed-tf) SPEED_TF="__NEXT__" ;;
        --edge-tf) EDGE_TF="__NEXT__" ;;
        *)
            # Handle the value after --speed-tf or --edge-tf
            if [ "$SPEED_TF" = "__NEXT__" ]; then
                SPEED_TF="$arg"
            elif [ "$EDGE_TF" = "__NEXT__" ]; then
                EDGE_TF="$arg"
            fi
            ;;
    esac
done

# Fix any leftover __NEXT__ (flag given without value)
[ "$SPEED_TF" = "__NEXT__" ] && SPEED_TF="all"
[ "$EDGE_TF" = "__NEXT__" ] && EDGE_TF="all"

# Colors
GREEN='\033[32m'
CYAN='\033[36m'
MAGENTA='\033[35m'
YELLOW='\033[33m'
DIM='\033[2m'
RESET='\033[0m'

TF_LABELS_15m="15-minute"
TF_LABELS_1h="Hourly"
TF_LABELS_all="All"

echo -e "${GREEN}Kalshi Trading System${RESET}"
echo -e "Series: ${CYAN}${SERIES}${RESET}"
echo -e "Mode: ${LIVE_FLAG:+🔴 LIVE}${LIVE_FLAG:-🔵 Paper}"
[ "$SPEED_TF" != "all" ] && echo -e "Speed Bot timeframe: ${MAGENTA}${SPEED_TF}${RESET}"
[ "$EDGE_TF" != "all" ] && echo -e "Edge Finder timeframe: ${CYAN}${EDGE_TF}${RESET}"
echo ""

# Build command strings
SPEED_TF_FLAG=""
EDGE_TF_FLAG=""
EXIT_PRESET=""
[ "$SPEED_TF" != "all" ] && SPEED_TF_FLAG="--timeframe $SPEED_TF"
[ "$EDGE_TF" != "all" ] && EDGE_TF_FLAG="--timeframe $EDGE_TF"
# Auto-detect 15m preset for exit manager when series contains 15M
if echo "$SERIES" | grep -qi "15M"; then
    EXIT_PRESET="--preset 15m"
    echo -e "${MAGENTA}Auto-selecting 15m exit preset (TP=5¢ SL=10¢ Trail=3¢ Time=3m)${RESET}"
fi

# Check if tmux is available
if ! command -v tmux &> /dev/null; then
    echo "tmux not found. Install with: sudo apt install tmux  (or: brew install tmux)"
    echo ""
    echo "Without tmux, run each component in its own terminal:"
    echo "  Terminal 1: python3 auto.py --series $SERIES $LIVE_FLAG $EDGE_TF_FLAG"
    echo "  Terminal 2: python3 speed_bot.py --series $SERIES $LIVE_FLAG $SPEED_TF_FLAG"
    echo "  Terminal 3: python3 exits.py $LIVE_FLAG"
    exit 0
fi

# Kill existing session if any
tmux kill-session -t kalshi 2>/dev/null || true

if [ "$ONLY" = "edge" ]; then
    echo -e "${CYAN}Starting Edge Finder${RESET} (left)"
    echo -e "${YELLOW}Starting Exit Manager${RESET} (right)"

    tmux new-session -d -s kalshi -n bots \
        "python3 auto.py --series $SERIES $LIVE_FLAG $EDGE_TF_FLAG; echo 'Edge finder stopped.'; read"
    tmux split-window -h -t kalshi:bots \
        "python3 exits.py $LIVE_FLAG $EXIT_PRESET; echo 'Exit manager stopped.'; read"

elif [ "$ONLY" = "speed" ]; then
    echo -e "${MAGENTA}Starting Speed Bot${RESET} (left)"
    echo -e "${YELLOW}Starting Exit Manager${RESET} (right)"

    tmux new-session -d -s kalshi -n bots \
        "python3 speed_bot.py --series $SERIES $LIVE_FLAG $SPEED_TF_FLAG; echo 'Speed bot stopped.'; read"
    tmux split-window -h -t kalshi:bots \
        "python3 exits.py $LIVE_FLAG $EXIT_PRESET; echo 'Exit manager stopped.'; read"

elif [ "$ONLY" = "exits" ]; then
    echo -e "${YELLOW}Starting Exit Manager only...${RESET}"
    tmux new-session -d -s kalshi -n bots "python3 exits.py $LIVE_FLAG $EXIT_PRESET; read"
else
    echo -e "${CYAN}Starting Edge Finder${RESET} (top-left)"
    echo -e "${MAGENTA}Starting Speed Bot${RESET} (top-right)"
    echo -e "${YELLOW}Starting Exit Manager${RESET} (bottom)"

    # Top-left: Edge Finder
    tmux new-session -d -s kalshi -n bots \
        "python3 auto.py --series $SERIES $LIVE_FLAG $EDGE_TF_FLAG; echo 'Edge finder stopped.'; read"

    # Top-right: Speed Bot
    tmux split-window -h -t kalshi:bots \
        "python3 speed_bot.py --series $SERIES $LIVE_FLAG $SPEED_TF_FLAG; echo 'Speed bot stopped.'; read"

    # Bottom: Exit Manager (spans full width)
    tmux split-window -v -t kalshi:bots.0 \
        "python3 exits.py $LIVE_FLAG $EXIT_PRESET; echo 'Exit manager stopped.'; read"

    # Layout: two on top, one on bottom
    tmux select-layout -t kalshi:bots main-horizontal
fi

echo ""
echo "System running in tmux session 'kalshi'."
echo ""
echo "Commands:"
echo "  tmux attach -t kalshi        # Watch the bots"
echo "  tmux kill-session -t kalshi  # Stop everything"
echo "  python3 report.py            # View trade reports"
echo ""

# Attach to the session
tmux attach -t kalshi
