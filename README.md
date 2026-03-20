# kalshi-bot

Automated trading bot for [Kalshi](https://kalshi.com), the regulated prediction market exchange. Scans markets, detects edges, and trades — paper or live.

Built for crypto markets (BTC/ETH hourly contracts) but works on any Kalshi event.

## What it does

- **Real-time price aggregation** — Polls 5 exchanges (Bitstamp, Coinbase, Kraken, Gemini, Bitfinex) every 3 seconds for BTC/ETH spot prices
- **ML-based direction prediction** — XGBoost model trained on BRTI-style features (RSI, MACD, Bollinger Bands, momentum, volume) to predict short-term BTC moves
- **Edge detection** — Compares model probability against Kalshi market pricing; only trades when edge exceeds configurable threshold
- **Automated position management** — 30% profit target, 40% stop loss, model-flip exits, expired market settlement
- **Paper trading** — Full paper trading system with balance tracking, P&L, win rate stats
- **Live trading** — Disabled by default. Flip one config flag when ready.

## Strategies

| Strategy | Description |
|---|---|
| `brti` | BTC direction via multi-exchange price analysis + ML prediction. Finds edge vs Kalshi implied probability. |
| `momentum` | Rides consistent price trends across recent snapshots. |
| `mean_reversion` | Bets against extreme prices (>80¢ or <20¢) expecting reversion. |
| `value` | Finds wide orderbook spreads and places limit orders at midpoint. |

The edge finder also runs structural detectors:
- **Arbitrage** — Multi-outcome events where YES prices don't sum to 100%
- **Orderbook imbalance** — Lopsided buy/sell pressure
- **Spread capture** — Wide bid-ask gaps to sit in the middle of
- **Momentum + volume** — Price moves confirmed by volume
- **Closing mispricing** — Stale prices on markets near expiry

## Architecture

```
bot.py                 CLI entry point — scan, paper trade, evaluate strategies
hourly_bot.py          Main trading loop (10s cycles: analyze → manage → enter → settle)
├── price_aggregator   Polls 5 exchanges for real-time BTC/ETH prices
├── brti_aggregator    BRTI-style weighted price aggregation
├── feature_engine     Builds candles, computes RSI/MACD/Bollinger/momentum features
├── predictor          XGBoost model + heuristic fallback for direction prediction
├── chart_analyzer     Technical analysis signals (engulfing, doji, hammer, etc.)
├── market_selector    Finds Kalshi markets matching prediction direction + edge
├── position_manager   Tracks positions, checks exits (profit/stop/model-flip/expiry)
└── paper_trader       Paper trade execution and balance management

edge_finder.py         Structural edge detection (arbitrage, imbalance, spreads)
scanner.py             Market discovery — hot markets, close calls, price alerts
speed_bot.py           WebSocket-based real-time market making + sniping
auto.py                Automated edge finder loop (polls every 45s)
exits.py               Position exit manager (profit targets, stop losses, trailing stops)

client.py              Kalshi API client with RSA-PSS authentication
database.py            SQLite storage (WAL mode) for all market data and trades
config.py              All configuration in one place
strategies.py          Pluggable strategy framework
launch.sh              tmux-based multi-component launcher
```

## Quick start

### 1. Clone and install

```bash
git clone https://github.com/yourusername/kalshi-bot.git
cd kalshi-bot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure credentials

```bash
cp .env.example .env
# Edit .env with your Kalshi API key ID
# Place your Kalshi private key as kalshi_private_key.pem
```

Get API credentials from **Settings → API** in your [Kalshi dashboard](https://kalshi.com).

### 3. Scan markets

```bash
# See what's trading
python bot.py hot --series KXBTCD

# View orderbook for a specific market
python bot.py orderbook KXBTC-25MAR14-T95000

# Find contested 50/50 markets
python bot.py close-calls
```

### 4. Paper trade

```bash
# Buy 5 YES contracts at 40¢
python bot.py paper buy KXBTC-25MAR14-T95000 yes 5 40

# Check positions
python bot.py paper positions

# P&L summary
python bot.py paper summary
```

### 5. Run the hourly bot

```bash
# Paper mode (default) — watch it trade
python hourly_bot.py

# With custom settings
python hourly_bot.py --interval 15 --profit-target 0.25 --stop-loss 0.50
```

### 6. Run the full system

```bash
# Launches edge finder + speed bot + exit manager in tmux
./launch.sh KXBTCD

# Live mode (when you're ready)
./launch.sh KXBTCD --live
```

## Configuration

Everything lives in `config.py`. Key settings:

| Setting | Default | Description |
|---|---|---|
| `LIVE_TRADING_ENABLED` | `False` | Master switch for real money trades |
| `MAX_TRADE_SIZE` | `$10` | Maximum dollars per trade |
| `MAX_TOTAL_EXPOSURE` | `$100` | Maximum total portfolio exposure |
| `BRTI_MIN_CONFIDENCE` | `0.60` | Minimum model confidence to trade |
| `BRTI_MIN_EDGE` | `3¢` | Minimum edge vs Kalshi price to enter |
| `HOURLY_PROFIT_TARGET` | `30%` | Auto-sell and redeploy at this profit |
| `HOURLY_STOP_LOSS` | `40%` | Cut position at this loss |
| `PAPER_STARTING_BALANCE` | `$100` | Paper trading starting capital |

## CLI reference

```
python bot.py scan [--series KXBTCD]        Scan markets for alerts
python bot.py hot [--series KXBTCD]         Highest volume markets
python bot.py close-calls                   Near 50/50 markets
python bot.py orderbook <ticker>            View orderbook
python bot.py watch <ticker>                Add to watchlist
python bot.py watchlist                     Show watchlist
python bot.py paper buy <ticker> <side> <count> [price]
python bot.py paper sell <trade_id> [price]
python bot.py paper positions               Open paper positions
python bot.py paper summary                 Paper trading P&L
python bot.py strategies                    List strategies
python bot.py evaluate <strategy> <ticker>  Test a strategy
python bot.py run <strategy> <tickers...>   Run strategy (if live enabled)
python bot.py brti [--collect-only]         BRTI predictor mode
python bot.py loop [--series X] [interval]  Continuous scan
python bot.py balance                       Real Kalshi balance
python bot.py positions                     Real positions
python bot.py portfolio                     Full portfolio dashboard
```

## Data storage

All data lives in `data/kalshi_bot.db` (SQLite, WAL mode). Tables:

- `market_snapshots` — Price/volume snapshots over time
- `paper_trades` / `paper_balance` — Paper trading ledger
- `live_trades` — Synced real Kalshi trades
- `brti_ticks` / `brti_aggregate` / `brti_candles` — Exchange price data
- `brti_features` — Computed technical indicators
- `alerts` / `watchlist` — Alert history and tracked markets

## Requirements

- Python 3.10+
- Kalshi API key (RSA key pair)
- Internet connection (exchange APIs + Kalshi API)
- Optional: `tmux` for the multi-component launcher
- Optional: Codex API key for on-chain DEX data

## Disclaimer

This software is for educational and research purposes. Trading on prediction markets involves risk of loss. Past performance does not guarantee future results. Use at your own risk. The authors are not responsible for any financial losses incurred through use of this software.

## License

[MIT](LICENSE)
