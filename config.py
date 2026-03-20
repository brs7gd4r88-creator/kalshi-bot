"""
Configuration for the Kalshi trading bot.
Copy config_example.py to config.py and fill in your values.
"""
import os
from pathlib import Path

# ── Kalshi API ──────────────────────────────────────────────
# Get these from Settings → API in your Kalshi dashboard
KALSHI_API_KEY_ID = os.environ.get("KALSHI_API_KEY_ID", "")
KALSHI_PRIVATE_KEY_PATH = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "kalshi_private_key.pem")

# Production base URL
KALSHI_BASE_URL = "https://api.elections.kalshi.com/trade-api/v2"

# WebSocket URL
KALSHI_WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"

# ── Data Storage ────────────────────────────────────────────
# SQLite database for market data, trades, paper trades, etc.
DATA_DIR = Path(__file__).parent / "data"
DB_PATH = DATA_DIR / "kalshi_bot.db"

# ── Scanner Settings ────────────────────────────────────────
# How often to scan for market changes (seconds)
SCAN_INTERVAL = 60

# Minimum volume to consider a market "active"
MIN_VOLUME = 100

# Price movement threshold to trigger an alert (cents, 1-99)
PRICE_MOVE_ALERT = 5

# Volume spike multiplier (e.g., 3x normal = alert)
VOLUME_SPIKE_MULTIPLIER = 3.0

# ── Paper Trading ───────────────────────────────────────────
# Starting balance for paper trading (in cents, 10000 = $100)
PAPER_STARTING_BALANCE = 100_00

# ── Alerts ──────────────────────────────────────────────────
# Set to True + fill in details to enable
ALERTS_ENABLED = False

# Console alerts always on. Optional extras:
ALERT_WEBHOOK_URL = ""  # Discord/Slack webhook URL

# ── Live Trading ────────────────────────────────────────────
# DANGER ZONE: Set to True only when you're ready
LIVE_TRADING_ENABLED = False

# Max dollars to risk per trade (in cents)
MAX_TRADE_SIZE = 10_00  # $10 default

# Max total exposure (in cents)
MAX_TOTAL_EXPOSURE = 100_00  # $100 default

# ── BRTI Price Aggregator ──────────────────────────────────
# How often to poll exchange APIs (seconds)
BRTI_POLL_INTERVAL = 3

# Minimum exchanges required for a valid aggregate (out of 5)
BRTI_MIN_EXCHANGES = 3

# Minimum model confidence to act (0-1)
BRTI_MIN_CONFIDENCE = 0.60

# Minimum edge vs Kalshi price to trade (in cents)
BRTI_MIN_EDGE = 3

# Path to trained XGBoost model
BRTI_MODEL_PATH = str(DATA_DIR / "models" / "brti_xgb.json")

# Lookback window for feature computation (minutes)
BRTI_FEATURE_LOOKBACK = 60

# ── Hourly Bot ──────────────────────────────────────────────
HOURLY_LOOP_INTERVAL = 10        # seconds between loop iterations
HOURLY_PROFIT_TARGET = 0.30      # 30% profit → auto-sell and redeploy
HOURLY_STOP_LOSS = 0.40          # 40% loss → cut
HOURLY_MIN_EDGE = 3              # minimum edge in cents to enter
HOURLY_MIN_TIME_REMAINING = 5    # don't enter markets closing within 5 min
HOURLY_SERIES = "KXBTCD"         # Hourly BTC markets
HOURLY_PRICE_POLL_INTERVAL = 3   # seconds between exchange polls
HOURLY_MIN_EXCHANGES = 3         # minimum exchanges for valid aggregate

# ── Logging ─────────────────────────────────────────────────
LOG_LEVEL = "INFO"
LOG_FILE = DATA_DIR / "bot.log"
