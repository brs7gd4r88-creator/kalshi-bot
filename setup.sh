#!/bin/bash
# Setup script for Kalshi Trading Bot
# Run this once to get everything installed.

echo ""
echo "  KALSHI BOT SETUP"
echo "  ================"
echo ""

# Check Python
if ! command -v python3 &> /dev/null; then
    echo "  ERROR: Python 3 not found. Install it first."
    exit 1
fi

PYTHON_VERSION=$(python3 --version 2>&1)
echo "  Found: $PYTHON_VERSION"

# Install dependencies
echo ""
echo "  Installing dependencies..."
pip3 install -r requirements.txt

if [ $? -ne 0 ]; then
    echo "  ERROR: Failed to install dependencies."
    echo "  Try: pip3 install --user -r requirements.txt"
    exit 1
fi

# Create data directory
mkdir -p data
echo "  Created data/ directory."

# Check for API key
echo ""
if [ -f "kalshi_private_key.pem" ]; then
    echo "  Found kalshi_private_key.pem"
else
    echo "  WARNING: No kalshi_private_key.pem found."
    echo ""
    echo "  To set up your API key:"
    echo "  1. Go to kalshi.com → Settings → API"
    echo "  2. Generate a new API key"
    echo "  3. Save the private key as 'kalshi_private_key.pem' in this folder"
    echo "  4. Copy your Key ID"
    echo "  5. Edit config.py and set KALSHI_API_KEY_ID to your Key ID"
    echo ""
    echo "  Or set environment variables:"
    echo "    export KALSHI_API_KEY_ID='your-key-id'"
    echo "    export KALSHI_PRIVATE_KEY_PATH='/path/to/your/key.pem'"
fi

echo ""
echo "  Setup complete. Quick start:"
echo ""
echo "    python3 bot.py hot            # See what's trading"
echo "    python3 bot.py close-calls    # Find contested markets"
echo "    python3 bot.py scan           # Scan for alerts"
echo "    python3 bot.py paper buy <ticker> yes 5   # Paper trade"
echo "    python3 bot.py strategies     # See available strategies"
echo ""
