#!/usr/bin/env python3
"""
Sniper Bot v2 — WebSocket-driven sniper + momentum scalper.

Two modes running simultaneously:
  1. SNIPER (minutes 12-15): Buys near-certain outcomes before close. Live trading.
  2. SCALPER (minutes 2-12): Catches cross-asset momentum from Binance. Paper mode.

Watches Binance BTCUSDT spot price in real-time. When BTC moves on Binance,
bets the Kalshi ETH binary before it reprices. The sniper keeps running as before.

Markets: BTC and ETH 15-minute binaries only.

Usage:
    python3 sniper_bot.py                     # Paper mode for both
    python3 sniper_bot.py --live              # Sniper live, scalper paper
    python3 sniper_bot.py --live --no-scalper # Sniper live only, no scalper
    python3 sniper_bot.py --threshold 85      # Only snipe 85%+ certainty
"""
import asyncio
import base64
import json
import logging
import os
import signal
import sys
import time
import argparse
from collections import deque
from datetime import datetime, timezone
from typing import Dict, List, Optional

import websockets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

import config
from client import KalshiClient
from database import init_db, init_paper_balance, get_paper_balance, get_paper_trades, close_paper_trade
from paper_trader import PaperTrader
from parsing import parse_market, dollars_to_cents, parse_volume

logger = logging.getLogger(__name__)

# Terminal
CLEAR = "\033[2J\033[H"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
RESET = "\033[0m"

SERIES = ["KXBTC15M"]

COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"


# ═══════════════════════════════════════════════════════════════
#  BINANCE FEED — real-time BTC spot price from Binance
# ═══════════════════════════════════════════════════════════════

class BinanceFeed:
    """
    Streams Binance BTCUSDT trades via WebSocket. No API key needed.
    Tracks rolling returns to detect momentum.
    """

    def __init__(self, signal_threshold=0.0007, short_window=5, long_window=30):
        self.signal_threshold = signal_threshold  # 0.15% default
        self.short_window = short_window          # 5-second return
        self.long_window = long_window            # 30-second confirmation

        self.last_price: Optional[float] = None
        self.connected = False
        self.trade_count = 0

        # Price history: list of (timestamp, price)
        self._prices: deque = deque(maxlen=600)  # ~10 minutes at 1/sec

    def on_trade(self, price: float):
        """Called on every Coinbase trade."""
        now = time.time()
        self.last_price = price
        self._prices.append((now, price))
        self.trade_count += 1

    def price_at(self, seconds_ago: float) -> Optional[float]:
        """Get BTC price from N seconds ago."""
        if not self._prices:
            return None
        cutoff = time.time() - seconds_ago
        best = None
        for ts, p in self._prices:
            if ts <= cutoff:
                best = p
            else:
                break
        return best

    def dollar_move_since(self, seconds_ago: float) -> Optional[float]:
        """Dollar move in BTC since N seconds ago. Positive = up."""
        old = self.price_at(seconds_ago)
        if old is None or self.last_price is None:
            return None
        return self.last_price - old

    @property
    def return_5s(self) -> Optional[float]:
        """5-second rolling return."""
        return self._rolling_return(self.short_window)

    @property
    def return_30s(self) -> Optional[float]:
        """30-second rolling return."""
        return self._rolling_return(self.long_window)

    def _rolling_return(self, seconds: int) -> Optional[float]:
        if not self._prices or self.last_price is None:
            return None
        cutoff = time.time() - seconds
        # Find price closest to cutoff
        old_price = None
        for ts, p in self._prices:
            if ts <= cutoff:
                old_price = p
            else:
                break
        if old_price is None or old_price == 0:
            return None
        return (self.last_price - old_price) / old_price

    @property
    def direction(self) -> Optional[str]:
        """Current signal direction: 'up', 'down', or None."""
        r = self.return_5s
        if r is None:
            return None
        if r >= self.signal_threshold:
            return "up"
        elif r <= -self.signal_threshold:
            return "down"
        return None

    @property
    def strength(self) -> float:
        """Signal strength — magnitude of 5s return."""
        r = self.return_5s
        return abs(r) if r is not None else 0.0

    def summary(self) -> str:
        price_str = f"${self.last_price:,.2f}" if self.last_price else "—"
        r5 = self.return_5s
        r30 = self.return_30s
        r5_str = f"{r5*100:+.3f}%" if r5 is not None else "—"
        r30_str = f"{r30*100:+.3f}%" if r30 is not None else "—"
        direction = self.direction or "—"
        return f"BTC {price_str}  5s={r5_str}  30s={r30_str}  signal={direction}"


# ═══════════════════════════════════════════════════════════════
#  MOMENTUM SCALPER — paper trades cross-asset momentum
# ═══════════════════════════════════════════════════════════════

class ScalperPosition:
    """A momentum scalp position."""
    def __init__(self, ticker, side, entry_price, count, entry_time):
        self.ticker = ticker
        self.side = side
        self.entry_price = entry_price
        self.count = count
        self.entry_time = entry_time
        self.stop_loss = entry_price - 5   # 5¢ stop
        self.take_profit = entry_price + 4  # 4¢ target


class MomentumScalper:
    """
    Paper-trades cross-asset momentum signals.

    When Binance BTC moves, buys ETH binary on Kalshi before it reprices.
    Also trades BTC binary when the signal is strong enough.
    """

    def __init__(self, binance_feed: BinanceFeed, bankroll_pct=0.0075,
                 max_trades_per_window=6, cooldown_seconds=30,
                 time_stop_seconds=180, session_stop_pct=0.05):
        self.feed = binance_feed
        self.bankroll_pct = bankroll_pct        # 0.75% per trade
        self.max_trades = max_trades_per_window
        self.cooldown_seconds = cooldown_seconds
        self.time_stop_seconds = time_stop_seconds
        self.session_stop_pct = session_stop_pct

        self.positions: Dict[str, ScalperPosition] = {}  # ticker -> position
        self.trade_count_this_window = 0
        self.last_trade_time = 0.0
        self.window_start_time = 0.0

        # Stats (separate from sniper)
        self.total_trades = 0
        self.wins = 0
        self.losses = 0
        self.total_pnl = 0  # cents
        self.session_starting_balance = 0
        self.stopped_out = False  # session stop triggered

        # Lag measurement
        self.signal_timestamps: Dict[str, float] = {}  # ticker -> when signal fired
        self.lag_measurements: List[float] = []         # ms between signal and reprice

    def reset_window(self):
        """Called when 15-minute window rolls."""
        self.trade_count_this_window = 0
        self.positions.clear()
        self.signal_timestamps.clear()

    def evaluate(self, ticker: str, ob, close_time_str: str, balance: int) -> Optional[dict]:
        """
        Check if we should scalp this market.
        Returns trade dict or None.
        """
        if self.stopped_out:
            return None

        # Check session stop
        if self.session_starting_balance > 0:
            drawdown = (self.session_starting_balance - balance) / self.session_starting_balance
            if drawdown >= self.session_stop_pct:
                self.stopped_out = True
                return None

        # Already have a position on this ticker
        if ticker in self.positions:
            return None

        # Max trades per window
        if self.trade_count_this_window >= self.max_trades:
            return None

        # Cooldown
        if time.time() - self.last_trade_time < self.cooldown_seconds:
            return None

        # Need Binance signal
        direction = self.feed.direction
        if direction is None:
            return None

        # Check time — only scalp minutes 2-12
        if not close_time_str:
            return None
        try:
            close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
            mins_left = (close_dt - datetime.now(timezone.utc)).total_seconds() / 60
        except Exception:
            return None

        if mins_left < 3 or mins_left > 13:
            return None

        # Only scalp in the uncertain zone (30-70¢)
        yes_price = ob.yes_price
        if yes_price is None or yes_price < 30 or yes_price > 70:
            return None

        # Determine side
        side = "yes" if direction == "up" else "no"
        price = yes_price if side == "yes" else (100 - yes_price)

        # Position size
        risk_amount = int(balance * self.bankroll_pct)
        count = max(1, risk_amount // price)
        cost = price * count
        if cost > balance or count < 1:
            return None

        # Record when signal fired for lag measurement
        self.signal_timestamps[ticker] = time.time()

        return {
            "ticker": ticker,
            "side": side,
            "price": price,
            "count": count,
            "cost": cost,
            "direction": direction,
            "strength": self.feed.strength,
            "mins_left": mins_left,
        }

    def open_position(self, ticker, side, entry_price, count):
        """Record an opened scalp position."""
        pos = ScalperPosition(ticker, side, entry_price, count, time.time())
        self.positions[ticker] = pos
        self.trade_count_this_window += 1
        self.total_trades += 1
        self.last_trade_time = time.time()

    def check_exits(self, orderbooks: Dict[str, 'LocalOrderbook']) -> List[dict]:
        """Check all scalp positions for exits. Returns list of exit dicts."""
        exits = []
        now = time.time()

        for ticker, pos in list(self.positions.items()):
            ob = orderbooks.get(ticker)
            if not ob or not ob.snapshot_received:
                continue

            current = ob.best_yes_bid if pos.side == "yes" else ob.best_no_bid
            if current is None:
                continue

            reason = None
            if current >= pos.take_profit:
                reason = "take_profit"
            elif current <= pos.stop_loss:
                reason = "stop_loss"
            elif now - pos.entry_time >= self.time_stop_seconds:
                reason = "time_stop"

            if reason:
                pnl = (current - pos.entry_price) * pos.count
                self.total_pnl += pnl
                if pnl > 0:
                    self.wins += 1
                else:
                    self.losses += 1

                # Measure lag if we have a signal timestamp
                if ticker in self.signal_timestamps:
                    lag_ms = (pos.entry_time - self.signal_timestamps[ticker]) * 1000
                    self.lag_measurements.append(lag_ms)

                exits.append({
                    "ticker": ticker,
                    "side": pos.side,
                    "entry": pos.entry_price,
                    "exit": current,
                    "pnl": pnl,
                    "reason": reason,
                    "count": pos.count,
                })
                self.positions.pop(ticker)

        return exits

    @property
    def avg_lag_ms(self) -> Optional[float]:
        if not self.lag_measurements:
            return None
        return sum(self.lag_measurements) / len(self.lag_measurements)


# ═══════════════════════════════════════════════════════════════
#  ORB TRADER — Opening Range Breakout on 5-minute sub-windows
# ═══════════════════════════════════════════════════════════════

class ORBPosition:
    """An ORB position with a hard 5-minute exit."""
    def __init__(self, trade_id, ticker, side, entry_price, count, exit_time):
        self.trade_id = trade_id
        self.ticker = ticker
        self.side = side
        self.entry_price = entry_price
        self.count = count
        self.exit_time = exit_time   # absolute time to sell
        self.entry_ts = time.time()
        self.stop_loss = entry_price - 3  # 3¢ hard stop


class ORBTrader:
    """
    Opening Range Breakout strategy on 5-minute sub-windows.

    Splits each 15-minute Kalshi window into three 5-minute rounds:
      Round 1: minutes 0-5   (observe 0-1, decide 1-2, buy 2, sell 5)
      Round 2: minutes 5-10  (observe 5-6, decide 6-7, buy 7, sell 10)
      Round 3: minutes 10-15 (observe 10-11, decide 11-12, buy 12, sell ~14)

    Rules:
      - Minute 0-1: Watch BTC price movement from window open
      - Minute 1-2: Evaluate. Need $50+ move to qualify.
      - Minute 2: Buy if move qualifies AND binary price < accuracy %
      - Minute 5: Hard exit. Sell at market.
      - 3¢ stop loss.
      - 2% bankroll per trade (guardrails for first run).
      - Max 3 trades per 15-minute window (one per sub-window).
      - Session stop at 5% drawdown.

    Based on backtest: 4,389 trades, 76% accuracy on $50+ moves.
    """

    # Move thresholds and max buy prices (from backtest)
    # $50+ move = 76% accuracy → only buy below 76¢
    # $100+ move = 99% accuracy → buy below 95¢
    TIERS = [
        (100, 95),  # ($100+ move, max binary price 95¢)
        (50, 76),   # ($50+ move, max binary price 76¢)
    ]

    def __init__(self, feed: 'BinanceFeed', bankroll_pct=0.02,
                 stop_loss_cents=3, session_stop_pct=0.05):
        self.feed = feed
        self.bankroll_pct = bankroll_pct
        self.stop_loss_cents = stop_loss_cents
        self.session_stop_pct = session_stop_pct

        # State per 15-minute window
        self.positions: Dict[str, ORBPosition] = {}  # trade_id -> position
        self.trades_this_window = 0
        self.current_sub_window = -1  # 0, 1, or 2
        self.sub_window_traded: Dict[int, bool] = {}  # sub_window -> already traded?
        self.sub_window_open_price: Dict[int, Optional[float]] = {}  # BTC price at sub-window open
        self.window_open_time: Optional[float] = None  # when the 15-min window started

        # Stats
        self.total_trades = 0
        self.wins = 0
        self.losses = 0
        self.total_pnl = 0
        self.session_starting_balance = 0
        self.stopped_out = False

    def reset_window(self, window_open_time: float):
        """Called when a new 15-minute window starts."""
        self.positions.clear()
        self.trades_this_window = 0
        self.current_sub_window = -1
        self.sub_window_traded = {0: False, 1: False, 2: False}
        self.sub_window_open_price = {0: None, 1: None, 2: None}
        self.window_open_time = window_open_time

    def _get_sub_window(self, mins_into_window: float) -> int:
        """Which 5-minute sub-window are we in? 0, 1, or 2."""
        if mins_into_window < 5:
            return 0
        elif mins_into_window < 10:
            return 1
        else:
            return 2

    def _mins_into_sub_window(self, mins_into_window: float) -> float:
        """Minutes into the current sub-window (0-5)."""
        return mins_into_window % 5

    def evaluate(self, ticker: str, ob: 'LocalOrderbook', close_time_str: str,
                 balance: int, client=None, paper_trader=None, live=False) -> Optional[dict]:
        """
        Check if we should ORB-trade this market right now.
        Returns action dict or None.
        """
        if self.stopped_out:
            return None

        # Session stop check — based on ORB's own P&L, not account balance
        # (account balance fluctuates from sniper trades too)
        if self.total_trades > 0 and self.session_starting_balance > 0:
            orb_drawdown = -self.total_pnl / self.session_starting_balance
            if orb_drawdown >= self.session_stop_pct:
                self.stopped_out = True
                return None

        if not close_time_str or not self.window_open_time:
            return None

        # Figure out where we are in the 15-minute window
        try:
            close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
            now_dt = datetime.now(timezone.utc)
            mins_left = (close_dt - now_dt).total_seconds() / 60
            mins_into_window = 15.0 - mins_left
        except Exception:
            return None

        if mins_into_window < 0 or mins_into_window > 15:
            return None

        sub = self._get_sub_window(mins_into_window)
        sub_min = self._mins_into_sub_window(mins_into_window)

        # Record BTC price at sub-window open (minute 0 of each sub-window)
        if self.sub_window_open_price.get(sub) is None and self.feed.last_price is not None:
            self.sub_window_open_price[sub] = self.feed.last_price

        # Already traded this sub-window
        if self.sub_window_traded.get(sub, False):
            return None

        # Max 3 trades per window
        if self.trades_this_window >= 3:
            return None

        # DECISION WINDOW: minute 1-2 of sub-window
        # We observe minute 0-1, then decide and buy at minute 1-2
        if sub_min < 1.0 or sub_min > 2.0:
            return None

        # Need BTC open price for this sub-window
        open_price = self.sub_window_open_price.get(sub)
        if open_price is None or self.feed.last_price is None:
            return None

        # Measure the move
        dollar_move = self.feed.last_price - open_price
        abs_move = abs(dollar_move)

        # Check against tiers
        max_binary_price = None
        for move_threshold, price_cap in self.TIERS:
            if abs_move >= move_threshold:
                max_binary_price = price_cap
                break

        if max_binary_price is None:
            return None  # Move too small

        # Determine side
        side = "yes" if dollar_move > 0 else "no"

        # Check binary price
        yes_price = ob.yes_price
        if yes_price is None:
            return None

        if side == "yes":
            price = yes_price
        else:
            price = 100 - yes_price

        # Only buy if price is BELOW the accuracy threshold
        if price >= max_binary_price:
            return None

        # Don't buy garbage (too cheap = no liquidity, too expensive = no edge)
        if price < 20 or price > 80:
            return None

        # Position size — 2% bankroll for first run
        risk_amount = int(balance * self.bankroll_pct)
        count = max(1, risk_amount // price)
        cost = price * count
        if cost > balance:
            count = max(1, balance // price)
            cost = price * count
        if cost > balance or count < 1:
            return None

        # Calculate exit time (minute 5 of this sub-window)
        sub_window_start_min = sub * 5
        exit_at_min = sub_window_start_min + 5
        # Calculate exit time: remaining seconds in this 5-min sub-window
        secs_remaining = (5.0 - sub_min) * 60
        exit_time = time.time() + secs_remaining

        return {
            "action": "buy",
            "ticker": ticker,
            "side": side,
            "price": price,
            "count": count,
            "cost": cost,
            "dollar_move": dollar_move,
            "abs_move": abs_move,
            "sub_window": sub,
            "sub_min": sub_min,
            "exit_time": exit_time,
            "max_binary_price": max_binary_price,
        }

    def open_position(self, trade_id, ticker, side, entry_price, count, exit_time, sub_window):
        """Record an opened ORB position."""
        pos = ORBPosition(trade_id, ticker, side, entry_price, count, exit_time)
        self.positions[trade_id] = pos
        self.sub_window_traded[sub_window] = True
        self.trades_this_window += 1
        self.total_trades += 1

    def check_exits(self, orderbooks: Dict[str, 'LocalOrderbook']) -> List[dict]:
        """Check ORB positions for time exits and stop losses."""
        exits = []
        now = time.time()

        for trade_id, pos in list(self.positions.items()):
            ob = orderbooks.get(pos.ticker)
            if not ob or not ob.snapshot_received:
                continue

            current = ob.best_yes_bid if pos.side == "yes" else ob.best_no_bid
            if current is None:
                continue

            reason = None
            if now >= pos.exit_time:
                reason = "5min_exit"
            elif current <= pos.stop_loss:
                reason = "stop_loss"

            if reason:
                pnl = (current - pos.entry_price) * pos.count
                self.total_pnl += pnl
                if pnl > 0:
                    self.wins += 1
                else:
                    self.losses += 1

                exits.append({
                    "trade_id": trade_id,
                    "ticker": pos.ticker,
                    "side": pos.side,
                    "entry": pos.entry_price,
                    "exit": current,
                    "pnl": pnl,
                    "reason": reason,
                    "count": pos.count,
                })
                self.positions.pop(trade_id)

        return exits

    @property
    def status_str(self) -> str:
        """Short status for dashboard."""
        if self.stopped_out:
            return f"{RED}STOPPED{RESET}"
        open_count = len(self.positions)
        if open_count > 0:
            pos = list(self.positions.values())[0]
            secs_left = max(0, pos.exit_time - time.time())
            return f"OPEN {pos.side.upper()} @{pos.entry_price}¢ exit in {secs_left:.0f}s"
        return "watching"


# ═══════════════════════════════════════════════════════════════
#  LOCAL ORDERBOOK — kept in sync via WebSocket deltas
# ═══════════════════════════════════════════════════════════════

class LocalOrderbook:
    """Real-time local copy of a market's orderbook, updated via WebSocket."""

    def __init__(self, ticker: str):
        self.ticker = ticker
        self.yes_bids: Dict[int, int] = {}
        self.no_bids: Dict[int, int] = {}
        self.last_update = 0.0
        self.snapshot_received = False

    def apply_snapshot(self, yes_levels: list, no_levels: list):
        self.yes_bids = {}
        self.no_bids = {}
        for price, size in yes_levels:
            p = dollars_to_cents(price) if isinstance(price, str) else int(price)
            s = parse_volume(size) if isinstance(size, str) else int(size)
            if p > 0 and s > 0:
                self.yes_bids[p] = s
        for price, size in no_levels:
            p = dollars_to_cents(price) if isinstance(price, str) else int(price)
            s = parse_volume(size) if isinstance(size, str) else int(size)
            if p > 0 and s > 0:
                self.no_bids[p] = s
        self.snapshot_received = True
        self.last_update = time.time()

    def apply_delta(self, side: str, price_str, delta_str):
        price_cents = dollars_to_cents(price_str) if isinstance(price_str, str) else int(price_str)
        if price_cents <= 0:
            return

        book = self.yes_bids if side == "yes" else self.no_bids
        current = book.get(price_cents, 0)
        raw_delta = float(delta_str) if isinstance(delta_str, str) else delta_str
        new_size = current + int(raw_delta)
        if new_size <= 0:
            book.pop(price_cents, None)
        else:
            book[price_cents] = new_size
        self.last_update = time.time()

    @property
    def best_yes_bid(self) -> Optional[int]:
        return max(self.yes_bids.keys()) if self.yes_bids else None

    @property
    def best_no_bid(self) -> Optional[int]:
        return max(self.no_bids.keys()) if self.no_bids else None

    @property
    def yes_price(self) -> Optional[int]:
        """YES price — best yes bid."""
        if self.best_yes_bid is not None:
            return self.best_yes_bid
        if self.best_no_bid is not None:
            return 100 - self.best_no_bid
        return None

    @property
    def yes_ask(self) -> Optional[int]:
        """What you'd pay to BUY yes — 100 minus best NO bid."""
        if self.best_no_bid is not None:
            return 100 - self.best_no_bid
        return None

    @property
    def no_ask(self) -> Optional[int]:
        """What you'd pay to BUY no — 100 minus best YES bid."""
        if self.best_yes_bid is not None:
            return 100 - self.best_yes_bid
        return None

    @property
    def midpoint(self) -> Optional[int]:
        """Midpoint between bid and ask on YES side."""
        bid = self.best_yes_bid
        ask = self.yes_ask
        if bid is not None and ask is not None:
            return (bid + ask) // 2
        return self.yes_price

    @property
    def yes_depth(self) -> int:
        return sum(self.yes_bids.values())

    @property
    def no_depth(self) -> int:
        return sum(self.no_bids.values())

    @property
    def obi(self) -> Optional[float]:
        """Orderbook imbalance: -1 to +1. Positive = bullish pressure."""
        total = self.yes_depth + self.no_depth
        if total == 0:
            return None
        return (self.yes_depth - self.no_depth) / total


# ═══════════════════════════════════════════════════════════════
#  SNIPER POSITION
# ═══════════════════════════════════════════════════════════════

class SniperPosition:
    """A sniped position waiting for settlement."""
    def __init__(self, trade_id, ticker, side, entry_price, count, close_time_str):
        self.trade_id = trade_id
        self.ticker = ticker
        self.side = side
        self.entry_price = entry_price
        self.count = count
        self.close_time_str = close_time_str
        self.entry_ts = time.time()
        self.stop_loss = 50  # fixed floor — sell if price drops to 50¢

    def minutes_to_close(self):
        if not self.close_time_str:
            return None
        try:
            close_dt = datetime.fromisoformat(self.close_time_str.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            return (close_dt - now).total_seconds() / 60
        except Exception:
            return None


# ═══════════════════════════════════════════════════════════════
#  SNIPER BOT — WebSocket-driven with Binance feed
# ═══════════════════════════════════════════════════════════════

class SniperBot:
    def __init__(self, client, threshold=80, window_minutes=3, bankroll_pct=0.05,
                 stop_loss_cents=10, live=False, enable_scalper=True):
        self.client = client
        self.threshold = threshold
        self.window = window_minutes
        self.bankroll_pct = bankroll_pct
        self.stop_loss_cents = stop_loss_cents
        self.live = live
        self.enable_scalper = enable_scalper
        self.running = True

        self.paper_trader = PaperTrader(client)
        self.positions: Dict[str, SniperPosition] = {}
        self.sniped_tickers: set = set()

        # Stop loss tracking — did we shoot ourselves in the foot?
        # List of {ticker, side, entry_price, stop_price, close_time_str, pnl_at_stop}
        self.stopped_out_trades: List[dict] = []

        # Market tracking
        self.orderbooks: Dict[str, LocalOrderbook] = {}
        self.market_close_times: Dict[str, str] = {}
        self.market_volumes: Dict[str, int] = {}

        # Binance feed + scalper + ORB
        self.binance_feed = BinanceFeed()
        self.scalper = MomentumScalper(self.binance_feed) if enable_scalper else None
        self.orb = ORBTrader(self.binance_feed, bankroll_pct=0.02)

        # Sniper stats
        self.start_time = time.time()
        self.loop_count = 0
        self.snipes = 0
        self.wins = 0
        self.losses = 0
        self.total_pnl = 0
        self.ws_connected = False
        self.ws_updates = 0
        self.recent_events = deque(maxlen=20)

    # ── Market Discovery ─────────────────────────────────────

    def _discover_markets(self) -> List[str]:
        """Find active 15-minute markets for BTC and ETH via REST."""
        tickers = []
        for series in SERIES:
            try:
                data = self.client.get_events(
                    series_ticker=series, status="open",
                    with_nested_markets=True, limit=5,
                )
            except Exception as e:
                logger.debug(f"Failed to fetch {series}: {e}")
                continue

            for event in data.get("events", []):
                for raw in event.get("markets", []):
                    market = parse_market(raw)
                    ticker = market["ticker"]
                    close_time = market.get("close_time", "")
                    volume = market.get("volume", 0)

                    if not close_time:
                        continue

                    try:
                        close_dt = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
                        if close_dt < datetime.now(timezone.utc):
                            continue
                    except Exception:
                        continue

                    tickers.append(ticker)
                    self.market_close_times[ticker] = close_time
                    self.market_volumes[ticker] = volume

        self._log(f"Discovered {len(tickers)} markets: {', '.join(t[-20:] for t in tickers)}")
        return tickers

    def _check_events_expired(self) -> bool:
        if not self.market_close_times:
            return False
        now = time.time()
        for ticker, ct_str in self.market_close_times.items():
            try:
                close_dt = datetime.fromisoformat(ct_str.replace("Z", "+00:00"))
                if now < close_dt.timestamp() + 30:
                    return False
            except Exception:
                return False
        return True

    # ── WebSocket ────────────────────────────────────────────

    def _create_ws_headers(self) -> dict:
        key_path = config.KALSHI_PRIVATE_KEY_PATH
        if not os.path.isabs(key_path):
            key_path = os.path.join(os.path.dirname(__file__), key_path)

        with open(key_path, "rb") as f:
            private_key = serialization.load_pem_private_key(f.read(), password=None)

        timestamp = str(int(time.time() * 1000))
        msg_string = timestamp + "GET" + "/trade-api/ws/v2"
        signature = private_key.sign(
            msg_string.encode("utf-8"),
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        sig_b64 = base64.b64encode(signature).decode("utf-8")

        return {
            "Content-Type": "application/json",
            "KALSHI-ACCESS-KEY": config.KALSHI_API_KEY_ID,
            "KALSHI-ACCESS-SIGNATURE": sig_b64,
            "KALSHI-ACCESS-TIMESTAMP": timestamp,
        }

    async def _run_binance_feed(self):
        """Connect to Coinbase WebSocket and stream BTC trades."""
        while self.running:
            try:
                async with websockets.connect(
                    COINBASE_WS_URL,
                    ping_interval=20,
                    ping_timeout=10,
                ) as ws:
                    # Subscribe to BTC-USD ticker
                    sub_msg = {
                        "type": "subscribe",
                        "channels": [
                            {"name": "ticker", "product_ids": ["BTC-USD"]}
                        ],
                    }
                    await ws.send(json.dumps(sub_msg))
                    self.binance_feed.connected = True
                    self._log(f"{CYAN}Coinbase BTC feed connected{RESET}")

                    async for raw_msg in ws:
                        if not self.running:
                            break
                        try:
                            data = json.loads(raw_msg)
                            if data.get("type") == "ticker":
                                price = float(data.get("price", 0))
                                if price > 0:
                                    self.binance_feed.on_trade(price)
                        except Exception:
                            pass

            except Exception as e:
                self.binance_feed.connected = False
                logger.debug(f"Coinbase WS error: {e}")
                if self.running:
                    await asyncio.sleep(5)

    async def _connect_and_stream(self, tickers: List[str]):
        """Connect to Kalshi WebSocket, subscribe, and process updates."""
        headers = self._create_ws_headers()

        self._log(f"Connecting to Kalshi WebSocket...")
        async with websockets.connect(
            config.KALSHI_WS_URL,
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=10,
        ) as ws:
            self.ws_connected = True
            self._log(f"{GREEN}Kalshi WebSocket connected{RESET}")

            for i, ticker in enumerate(tickers):
                sub_msg = {
                    "id": i + 1,
                    "cmd": "subscribe",
                    "params": {
                        "channels": ["orderbook_delta"],
                        "market_ticker": ticker,
                        "send_initial_snapshot": True,
                    },
                }
                await ws.send(json.dumps(sub_msg))
                self.orderbooks[ticker] = LocalOrderbook(ticker)

            self._log(f"Subscribed to {len(tickers)} orderbooks")

            if self.live:
                fill_msg = {
                    "id": len(tickers) + 1,
                    "cmd": "subscribe",
                    "params": {"channels": ["fill"]},
                }
                await ws.send(json.dumps(fill_msg))

            # Reset scalper and ORB for new window
            if self.scalper:
                self.scalper.reset_window()
                self.scalper.session_starting_balance = self._get_balance()
            if self.orb:
                self.orb.reset_window(time.time())
                self.orb.session_starting_balance = self._get_balance()

            last_render = 0
            last_expiry_check = 0
            last_settle_check = 0
            last_scalper_check = 0
            async for raw_msg in ws:
                if not self.running:
                    break

                try:
                    data = json.loads(raw_msg)
                    await self._handle_message(data)
                except json.JSONDecodeError:
                    logger.warning(f"Bad JSON: {raw_msg[:100]}")
                except Exception as e:
                    logger.error(f"Message handling error: {e}", exc_info=True)

                now = time.time()

                # Check if events expired
                if now - last_expiry_check > 5:
                    last_expiry_check = now
                    if self._check_events_expired():
                        self._log(f"{YELLOW}Events expired — refreshing...{RESET}")
                        self._settle()
                        # Close any open scalp positions
                        if self.scalper:
                            exits = self.scalper.check_exits(self.orderbooks)
                            for ex in exits:
                                color = GREEN if ex["pnl"] > 0 else RED
                                self._log(
                                    f"{color}[SCALP]{RESET} {ex['reason']} {ex['side']} "
                                    f"{ex['ticker'][-20:]} PnL: {ex['pnl']:+}¢"
                                )
                        # Force-close ALL ORB positions on window expiry
                        if self.orb:
                            # First check normal exits
                            orb_exits = self.orb.check_exits(self.orderbooks)
                            for ex in orb_exits:
                                color = GREEN if ex["pnl"] > 0 else RED
                                self._log(
                                    f"{color}[ORB]{RESET} {ex['reason']} {ex['side']} "
                                    f"{ex['ticker'][-20:]} PnL: {ex['pnl']:+}¢"
                                )
                            # Force-close any remaining positions at current price
                            for tid, pos in list(self.orb.positions.items()):
                                ob = self.orderbooks.get(pos.ticker)
                                if ob and ob.snapshot_received:
                                    current = ob.best_yes_bid if pos.side == "yes" else ob.best_no_bid
                                    if current is not None:
                                        pnl = (current - pos.entry_price) * pos.count
                                        self.orb.total_pnl += pnl
                                        if pnl > 0:
                                            self.orb.wins += 1
                                        else:
                                            self.orb.losses += 1
                                        color = GREEN if pnl > 0 else RED
                                        self._log(
                                            f"{color}[ORB]{RESET} window_close {pos.side} "
                                            f"{pos.ticker[-20:]} {pos.count}x "
                                            f"{pos.entry_price}→{current}¢ PnL: {pnl:+}¢"
                                        )
                            self.orb.positions.clear()
                        # Check what stopped-out trades settled at
                        self._check_stop_loss_outcomes()
                        self.orderbooks.clear()
                        self.market_close_times.clear()
                        self.market_volumes.clear()
                        self.sniped_tickers.clear()
                        break

                # Settle expired positions
                if now - last_settle_check > 2:
                    last_settle_check = now
                    self._settle()

                # Scalper exit checks (every 200ms for speed)
                if self.scalper and now - last_scalper_check > 0.2:
                    last_scalper_check = now
                    exits = self.scalper.check_exits(self.orderbooks)
                    for ex in exits:
                        color = GREEN if ex["pnl"] > 0 else RED
                        self._log(
                            f"{color}[SCALP]{RESET} {ex['reason']} {ex['side']} "
                            f"{ex['ticker'][-20:]} {ex['count']}x "
                            f"{ex['entry']}→{ex['exit']}¢ PnL: {ex['pnl']:+}¢"
                        )

                # ORB exit checks — paper only (every 500ms)
                if self.orb and now - last_scalper_check > 0.5:
                    orb_exits = self.orb.check_exits(self.orderbooks)
                    for ex in orb_exits:
                        color = GREEN if ex["pnl"] > 0 else RED
                        self._log(
                            f"{color}[ORB]{RESET} {ex['reason']} {ex['side']} "
                            f"{ex['ticker'][-20:]} {ex['count']}x "
                            f"{ex['entry']}→{ex['exit']}¢ PnL: {ex['pnl']:+}¢"
                        )

                # Render dashboard
                if now - last_render > 0.5:
                    self._render()
                    last_render = now

    async def _handle_message(self, data: dict):
        msg_type = data.get("type", "")

        if msg_type == "orderbook_snapshot":
            await self._handle_snapshot(data)
        elif msg_type == "orderbook_delta":
            await self._handle_delta(data)
        elif msg_type == "fill":
            self._log(f"Fill: {data}")
        elif msg_type == "error":
            self._log(f"{RED}WS Error: {data.get('msg', data)}{RESET}")

    async def _handle_snapshot(self, data: dict):
        msg = data.get("msg", {})
        ticker = msg.get("market_ticker", "")
        if ticker not in self.orderbooks:
            self.orderbooks[ticker] = LocalOrderbook(ticker)

        ob = self.orderbooks[ticker]
        yes_levels = msg.get("yes_dollars_fp") or msg.get("yes_dollars") or msg.get("yes") or []
        no_levels = msg.get("no_dollars_fp") or msg.get("no_dollars") or msg.get("no") or []
        ob.apply_snapshot(yes_levels, no_levels)
        self.ws_updates += 1
        self._evaluate_all()

    async def _handle_delta(self, data: dict):
        msg = data.get("msg", {})
        ticker = msg.get("market_ticker", "")
        if ticker not in self.orderbooks:
            return

        ob = self.orderbooks[ticker]
        price_str = msg.get("price_dollars") or msg.get("price")
        delta_str = msg.get("delta_fp") or msg.get("delta")
        side = msg.get("side", "yes")

        if price_str is not None and delta_str is not None:
            ob.apply_delta(side, price_str, delta_str)

        self.ws_updates += 1
        self._evaluate_all()

    # ── Sniper Logic ─────────────────────────────────────────

    def _evaluate_all(self):
        """Run both sniper and scalper logic on every update."""
        self.loop_count += 1
        self._check_stops()

        balance = self._get_balance()
        if balance < 100:
            return

        # Sniper evaluation
        for ticker, ob in self.orderbooks.items():
            if not ob.snapshot_received:
                continue
            self._evaluate_snipe(ticker, ob, balance)

        # Scalper evaluation (paper mode — doesn't touch real balance)
        if self.scalper and self.binance_feed.connected:
            for ticker, ob in self.orderbooks.items():
                if not ob.snapshot_received:
                    continue
                close_time = self.market_close_times.get(ticker, "")
                signal = self.scalper.evaluate(ticker, ob, close_time, balance)
                if signal:
                    self._execute_scalp(signal)

        # ORB evaluation (LIVE with guardrails)
        if self.orb and self.binance_feed.connected:
            for ticker, ob in self.orderbooks.items():
                if not ob.snapshot_received:
                    continue
                # Only ORB on BTC — most liquid, best signal
                if "KXBTC15M" not in ticker:
                    continue
                close_time = self.market_close_times.get(ticker, "")
                orb_signal = self.orb.evaluate(ticker, ob, close_time, balance)
                if orb_signal:
                    self._execute_orb(orb_signal)

    def _evaluate_snipe(self, ticker: str, ob: LocalOrderbook, balance: int):
        """Check if this market is snipeable."""
        if ticker in self.sniped_tickers:
            return

        close_time_str = self.market_close_times.get(ticker, "")
        if not close_time_str:
            return

        try:
            close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            mins_left = (close_dt - now).total_seconds() / 60
        except Exception:
            return

        if mins_left > self.window or mins_left < 0.5:
            return

        yes_price = ob.yes_price
        if yes_price is None:
            return

        # Debug: log what the bot sees during the snipe window (throttled)
        now_ts = time.time()
        debug_key = f"debug_{ticker}"
        last_debug = getattr(self, '_last_debug', {})
        if now_ts - last_debug.get(debug_key, 0) > 10:
            mid = ob.midpoint
            ya = ob.yes_ask
            self._log(
                f"{DIM}[DEBUG] {ticker[-25:]} bid={yes_price}¢ ask={ya}¢ mid={mid}¢ "
                f"{mins_left:.1f}min left thr={self.threshold}{RESET}"
            )
            if not hasattr(self, '_last_debug'):
                self._last_debug = {}
            self._last_debug[debug_key] = now_ts

        volume = self.market_volumes.get(ticker, 0)
        if volume < 50:
            if ob.yes_depth + ob.no_depth < 10:
                return

        # Use midpoint to decide direction (matches what app shows)
        # but use ask price for the actual order (what we'd pay)
        mid = ob.midpoint or yes_price
        side = None
        price = None

        if mid >= self.threshold:
            side = "yes"
            price = ob.yes_ask or yes_price  # buy at the ask
        elif mid <= (100 - self.threshold):
            side = "no"
            price = ob.no_ask or (100 - yes_price)  # buy NO at the ask

        if not side or not price:
            return

        if price >= 97:
            return

        # Correlation guard: if both BTC and ETH signal same direction,
        # check if this is the second one and reduce size
        snipe_directions = {}
        for t, o in self.orderbooks.items():
            if not o.snapshot_received:
                continue
            yp = o.yes_price
            if yp is not None:
                if yp >= self.threshold:
                    snipe_directions[t] = "yes"
                elif yp <= (100 - self.threshold):
                    snipe_directions[t] = "no"

        all_same_direction = (len(set(snipe_directions.values())) == 1 and
                              len(snipe_directions) > 1)

        # Size the position
        risk_pct = self.bankroll_pct
        if all_same_direction:
            # Correlated bet — half size on each
            risk_pct = self.bankroll_pct * 0.5

        risk_amount = int(balance * risk_pct)
        count = max(1, risk_amount // price)

        cost = price * count
        if cost > balance:
            count = max(1, balance // price)
            cost = price * count

        if cost > balance or count < 1:
            return

        # SNIPE
        if self.live:
            try:
                order = self.client.place_order(
                    ticker=ticker, side=side, count=count,
                    price=price, order_type="limit",
                )
                order_id = order.get("order", {}).get("order_id", "unknown")
                pos = SniperPosition(
                    trade_id=order_id, ticker=ticker, side=side,
                    entry_price=price, count=count, close_time_str=close_time_str,
                )
                self.positions[order_id] = pos
            except Exception as e:
                self._log(f"{RED}LIVE ORDER FAILED: {e}{RESET}")
                return
        else:
            result = self.paper_trader.buy(ticker, side, count, price=price)
            if not result:
                self._log(f"{RED}Snipe failed: {ticker}{RESET}")
                return

            trades = get_paper_trades(status="open")
            trade = next((t for t in trades if t["ticker"] == ticker and t["side"] == side), None)
            if trade:
                pos = SniperPosition(
                    trade_id=trade["id"], ticker=ticker, side=side,
                    entry_price=price, count=count, close_time_str=close_time_str,
                )
                self.positions[trade["id"]] = pos

        self.sniped_tickers.add(ticker)
        self.snipes += 1

        size_note = " (½ correlated)" if all_same_direction else ""
        expected_profit = (100 - price) * count
        self._log(
            f"{GREEN}SNIPE{RESET} {side.upper()} {ticker} "
            f"{count}x @ {price}¢ (cost ${cost/100:.2f}, "
            f"expected +${expected_profit/100:.2f}, {mins_left:.1f}min left){size_note}"
        )

    def _execute_scalp(self, signal: dict):
        """Execute a momentum scalp (paper only for now)."""
        ticker = signal["ticker"]
        side = signal["side"]
        price = signal["price"]
        count = signal["count"]

        # Paper trade only
        self.scalper.open_position(ticker, side, price, count)

        self._log(
            f"{MAGENTA}[SCALP]{RESET} {side.upper()} {ticker[-20:]} "
            f"{count}x @ {price}¢ "
            f"(BTC {signal['direction']} {signal['strength']*100:.2f}%, "
            f"{signal['mins_left']:.1f}min left)"
        )

    def _execute_orb(self, signal: dict):
        """Execute an ORB trade (paper only for now)."""
        ticker = signal["ticker"]
        side = signal["side"]
        price = signal["price"]
        count = signal["count"]
        sub = signal["sub_window"]
        exit_time = signal["exit_time"]

        # Always paper mode for ORB
        trade_id = f"orb-{int(time.time())}-{sub}"
        self.orb.open_position(trade_id, ticker, side, price, count, exit_time, sub)
        self._log(
            f"{CYAN}[ORB] BUY (paper){RESET} {side.upper()} {ticker[-20:]} "
            f"{count}x @ {price}¢ "
            f"(BTC ${signal['dollar_move']:+.0f}, sub={sub}, "
            f"exit in {exit_time - time.time():.0f}s)"
        )

    def _check_stops(self):
        """Check stop losses and take profits on sniper positions."""
        for trade_id, pos in list(self.positions.items()):
            ob = self.orderbooks.get(pos.ticker)
            if not ob or not ob.snapshot_received:
                continue

            if pos.side == "yes":
                current_price = ob.best_yes_bid
            else:
                current_price = ob.best_no_bid

            if current_price is None:
                continue

            # Take profit at 99¢
            if current_price >= 99:
                if self.live:
                    try:
                        sell_side = "no" if pos.side == "yes" else "yes"
                        self.client.place_order(
                            ticker=pos.ticker, side=sell_side,
                            count=pos.count, price=100 - current_price,
                            order_type="limit",
                        )
                        pnl = (current_price - pos.entry_price) * pos.count
                        self.total_pnl += pnl
                        self.wins += 1
                        self.positions.pop(trade_id, None)
                        self._log(
                            f"{GREEN}SOLD @ 99¢ [LIVE]{RESET} #{trade_id} {pos.side} {pos.ticker} "
                            f"PnL: +{pnl}¢"
                        )
                    except Exception as e:
                        self._log(f"{RED}Sell @ 99 failed: {e}{RESET}")
                else:
                    result = self.paper_trader.sell_at_price(trade_id, current_price)
                    if result:
                        pnl = result["pnl_cents"]
                        self.total_pnl += pnl
                        self.wins += 1
                        self.positions.pop(trade_id, None)
                        self._log(
                            f"{GREEN}SOLD @ 99¢{RESET} #{trade_id} {pos.side} {pos.ticker} "
                            f"PnL: +{pnl}¢"
                        )
                continue

            # Stop loss
            if current_price <= pos.stop_loss:
                if self.live:
                    try:
                        sell_side = "no" if pos.side == "yes" else "yes"
                        self.client.place_order(
                            ticker=pos.ticker, side=sell_side,
                            count=pos.count, price=100 - current_price,
                            order_type="limit",
                        )
                        pnl = (current_price - pos.entry_price) * pos.count
                        self.total_pnl += pnl
                        self.losses += 1
                        # Track for settlement comparison
                        self.stopped_out_trades.append({
                            "ticker": pos.ticker, "side": pos.side,
                            "entry": pos.entry_price, "stop": current_price,
                            "pnl_at_stop": pnl, "count": pos.count,
                            "close_time": pos.close_time_str,
                        })
                        self.positions.pop(trade_id, None)
                        self._log(
                            f"{RED}STOP LOSS [LIVE]{RESET} #{trade_id} {pos.side} {pos.ticker} "
                            f"@ {current_price}¢ PnL: {pnl}¢"
                        )
                    except Exception as e:
                        self._log(f"{RED}Stop loss sell failed: {e}{RESET}")
                else:
                    result = self.paper_trader.sell_at_price(trade_id, current_price)
                    if result:
                        pnl = result["pnl_cents"]
                        self.total_pnl += pnl
                        self.losses += 1
                        self.stopped_out_trades.append({
                            "ticker": pos.ticker, "side": pos.side,
                            "entry": pos.entry_price, "stop": current_price,
                            "pnl_at_stop": pnl, "count": pos.count,
                            "close_time": pos.close_time_str,
                        })
                        self.positions.pop(trade_id, None)
                        self._log(
                            f"{RED}STOP LOSS{RESET} #{trade_id} {pos.side} {pos.ticker} "
                            f"@ {current_price}¢ (entry {pos.entry_price}¢) "
                            f"PnL: {pnl}¢"
                        )

    def _check_stop_loss_outcomes(self):
        """After window expires, check what stopped-out trades would have settled at."""
        if not self.stopped_out_trades:
            return

        # Grab and clear immediately to prevent re-processing
        trades_to_check = list(self.stopped_out_trades)
        self.stopped_out_trades.clear()

        for trade in trades_to_check:
            ticker = trade["ticker"]
            side = trade["side"]
            ob = self.orderbooks.get(ticker)

            # Determine settlement
            settlement = None
            if ob and ob.snapshot_received:
                yb = ob.best_yes_bid
                if yb is not None and yb >= 99:
                    settlement = 100 if side == "yes" else 0
                elif yb is not None and yb <= 1:
                    settlement = 0 if side == "yes" else 100
                elif ob.yes_depth == 0 and ob.no_depth == 0:
                    settlement = 100

            if settlement is None:
                try:
                    rest_ob = self.client.get_market_orderbook(ticker, depth=1)
                    yes_levels = rest_ob.get("yes", [])
                    no_levels = rest_ob.get("no", [])
                    if not yes_levels and not no_levels:
                        settlement = 100
                    elif yes_levels and yes_levels[0][0] >= 99:
                        settlement = 100 if side == "yes" else 0
                    elif yes_levels and yes_levels[0][0] <= 1:
                        settlement = 0 if side == "yes" else 100
                except Exception:
                    pass

            if settlement is not None:
                # What would have happened if we held?
                would_have_pnl = (settlement - trade["entry"]) * trade["count"]
                saved = trade["pnl_at_stop"] - would_have_pnl  # positive = stop saved us

                if saved > 0:
                    self._log(
                        f"{GREEN}[STOP OK]{RESET} {side} {ticker[-25:]} "
                        f"stopped @{trade['stop']}¢, settled @{settlement}¢ — "
                        f"stop SAVED {saved}¢"
                    )
                else:
                    self._log(
                        f"{RED}[STOP BAD]{RESET} {side} {ticker[-25:]} "
                        f"stopped @{trade['stop']}¢, settled @{settlement}¢ — "
                        f"would have made {would_have_pnl:+}¢ instead of {trade['pnl_at_stop']:+}¢"
                    )

    def _settle(self):
        """Settle sniper positions where market has expired."""
        for trade_id, pos in list(self.positions.items()):
            mins = pos.minutes_to_close()
            if mins is not None and mins < -0.5:
                ob = self.orderbooks.get(pos.ticker)

                settlement = None
                if ob and ob.snapshot_received:
                    yb = ob.best_yes_bid
                    if yb is not None and yb >= 99:
                        settlement = 100 if pos.side == "yes" else 0
                    elif yb is not None and yb <= 1:
                        settlement = 0 if pos.side == "yes" else 100
                    elif ob.yes_depth == 0 and ob.no_depth == 0:
                        settlement = 100

                if settlement is None:
                    try:
                        rest_ob = self.client.get_market_orderbook(pos.ticker, depth=1)
                        yes_levels = rest_ob.get("yes", [])
                        no_levels = rest_ob.get("no", [])
                        if not yes_levels and not no_levels:
                            settlement = 100
                        elif yes_levels and yes_levels[0][0] >= 99:
                            settlement = 100 if pos.side == "yes" else 0
                        elif yes_levels and yes_levels[0][0] <= 1:
                            settlement = 0 if pos.side == "yes" else 100
                    except Exception:
                        settlement = 100

                if settlement is None:
                    continue

                if self.live:
                    pnl = (settlement - pos.entry_price) * pos.count
                    self.total_pnl += pnl
                    if pnl > 0:
                        self.wins += 1
                    else:
                        self.losses += 1
                    self.positions.pop(trade_id, None)
                    color = GREEN if pnl > 0 else RED
                    self._log(f"{color}SETTLED [LIVE]{RESET} #{trade_id} {pos.side} {pos.ticker} @ {settlement}¢ PnL: {pnl}¢")
                else:
                    result = self.paper_trader.sell_at_price(trade_id, settlement)
                    if result:
                        pnl = result["pnl_cents"]
                        self.total_pnl += pnl
                        if pnl > 0:
                            self.wins += 1
                        else:
                            self.losses += 1
                        self.positions.pop(trade_id, None)
                        color = GREEN if pnl > 0 else RED
                        self._log(f"{color}SETTLED{RESET} #{trade_id} {pos.side} {pos.ticker} @ {settlement}¢ PnL: {pnl}¢")

    # ── Helpers ──────────────────────────────────────────────

    def _get_balance(self):
        if self.live:
            try:
                data = self.client.get_balance()
                return data.get("balance", 0)
            except Exception:
                return 0
        return get_paper_balance()

    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.recent_events.append(f"{DIM}{ts}{RESET} {msg}")

    def _render(self):
        runtime = time.time() - self.start_time
        mins = int(runtime // 60)
        secs = int(runtime % 60)
        balance = self._get_balance()

        lines = []
        w = 80

        lines.append("")
        lines.append(f"  {BOLD}{'═' * w}{RESET}")
        mode = f"{RED}LIVE{RESET}" if self.live else f"{YELLOW}PAPER{RESET}"
        ws_status = f"{GREEN}WS{RESET}" if self.ws_connected else f"{RED}DC{RESET}"
        bnc = f"{CYAN}BNC{RESET}" if self.binance_feed.connected else f"{RED}BNC{RESET}"
        lines.append(
            f"  {BOLD}  SNIPER BOT v2{RESET}  [{mode}]  [{ws_status}]  [{bnc}]  |  "
            f"{mins}m {secs}s  |  Updates: {self.ws_updates:,}"
        )
        lines.append(f"  {BOLD}{'═' * w}{RESET}")

        # Binance status
        lines.append(f"  {CYAN}{self.binance_feed.summary()}{RESET}")

        # Sniper stats
        bal_str = f"${balance / 100:.2f}"
        pnl_color = GREEN if self.total_pnl >= 0 else RED
        pnl_str = f"{pnl_color}{'+' if self.total_pnl >= 0 else ''}{self.total_pnl}¢{RESET}"
        win_rate = f"{self.wins}/{self.wins + self.losses}" if (self.wins + self.losses) > 0 else "—"
        lines.append(
            f"  {BOLD}Sniper:{RESET} Balance: {BOLD}{bal_str}{RESET}  |  PnL: {pnl_str}  |  "
            f"Snipes: {self.snipes}  |  W/L: {win_rate}"
        )
        lines.append(
            f"  Threshold: {self.threshold}%+  |  Window: {self.window}min  |  "
            f"Risk: {self.bankroll_pct:.0%}  |  Stop: {self.stop_loss_cents}¢"
        )

        # Scalper stats
        if self.scalper:
            s = self.scalper
            s_pnl_color = GREEN if s.total_pnl >= 0 else RED
            s_pnl = f"{s_pnl_color}{'+' if s.total_pnl >= 0 else ''}{s.total_pnl}¢{RESET}"
            s_wl = f"{s.wins}/{s.wins + s.losses}" if (s.wins + s.losses) > 0 else "—"
            lag_str = f"{s.avg_lag_ms:.0f}ms" if s.avg_lag_ms is not None else "—"
            open_scalps = len(s.positions)
            lines.append(
                f"  {BOLD}{MAGENTA}Scalper (PAPER):{RESET} PnL: {s_pnl}  |  "
                f"Trades: {s.total_trades}  |  W/L: {s_wl}  |  "
                f"Open: {open_scalps}  |  Lag: {lag_str}"
            )

        # ORB stats
        if self.orb:
            o = self.orb
            o_pnl_color = GREEN if o.total_pnl >= 0 else RED
            o_pnl = f"{o_pnl_color}{'+' if o.total_pnl >= 0 else ''}{o.total_pnl}¢{RESET}"
            o_wl = f"{o.wins}/{o.wins + o.losses}" if (o.wins + o.losses) > 0 else "—"
            lines.append(
                f"  {BOLD}{CYAN}ORB (PAPER 2%):{RESET} PnL: {o_pnl}  |  "
                f"Trades: {o.total_trades}  |  W/L: {o_wl}  |  "
                f"{o.status_str}"
            )

        lines.append(f"  {'─' * w}")

        # Markets
        lines.append(f"\n  {BOLD}MARKETS ({len(self.orderbooks)}){RESET}")
        for ticker, ob in self.orderbooks.items():
            if ob.snapshot_received:
                yp = ob.yes_price or 0
                obi = ob.obi
                obi_str = f"OBI={obi:+.2f}" if obi is not None else "OBI=—"
                close_str = ""
                ct = self.market_close_times.get(ticker, "")
                if ct:
                    try:
                        close_dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                        mins_left = (close_dt - datetime.now(timezone.utc)).total_seconds() / 60
                        close_str = f"{mins_left:.1f}min"
                    except Exception:
                        close_str = "?"
                sniped = f"  {GREEN}SNIPED{RESET}" if ticker in self.sniped_tickers else ""
                scalped = ""
                if self.scalper and ticker in self.scalper.positions:
                    sp = self.scalper.positions[ticker]
                    scalped = f"  {MAGENTA}SCALP {sp.side.upper()} @{sp.entry_price}¢{RESET}"
                lines.append(
                    f"  {DIM}{ticker[-25:]}{RESET}  YES={yp}¢  "
                    f"{obi_str}  depth={ob.yes_depth}Y/{ob.no_depth}N  "
                    f"closes={close_str}{sniped}{scalped}"
                )
            else:
                lines.append(f"  {DIM}{ticker[-25:]} waiting for snapshot...{RESET}")

        # Open sniper positions
        lines.append(f"\n  {BOLD}OPEN SNIPES ({len(self.positions)}){RESET}")
        if self.positions:
            for pos in self.positions.values():
                mins_left = pos.minutes_to_close()
                mins_str = f"{mins_left:.1f}min" if mins_left is not None else "?"
                expected = (100 - pos.entry_price) * pos.count
                side_color = GREEN if pos.side == "yes" else RED

                ob = self.orderbooks.get(pos.ticker)
                current = "?"
                if ob and ob.snapshot_received:
                    cp = ob.best_yes_bid if pos.side == "yes" else ob.best_no_bid
                    if cp is not None:
                        current = f"{cp}¢"

                lines.append(
                    f"  #{pos.trade_id}  {side_color}{pos.side.upper()}{RESET} "
                    f"{pos.count}x @ {pos.entry_price}¢  "
                    f"now={current}  stop={pos.stop_loss}¢  "
                    f"exp +{expected}¢  closes={mins_str}  "
                    f"{DIM}{pos.ticker[-20:]}{RESET}"
                )
        else:
            lines.append(f"  {DIM}Watching...{RESET}")

        # Log
        lines.append(f"\n  {BOLD}LOG{RESET}")
        for event in list(self.recent_events)[-10:]:
            lines.append(f"  {event}")

        lines.append(f"\n  {DIM}Press Ctrl+C to stop{RESET}")
        print(CLEAR + "\n".join(lines), flush=True)

    def _stop(self):
        self.running = False

    # ── Main Loop ────────────────────────────────────────────

    async def run(self):
        loop = asyncio.get_event_loop()
        for sig_name in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig_name, self._stop)

        self._log("Sniper bot v2 started (WebSocket + Binance)")
        self._log(f"Sniper: threshold={self.threshold}% window={self.window}min risk={self.bankroll_pct:.0%}")
        self._log(f"Scalper: {'ENABLED (paper)' if self.enable_scalper else 'DISABLED'}")
        self._log(f"Series: {', '.join(SERIES)}")

        # Start Binance feed in background
        binance_task = asyncio.create_task(self._run_binance_feed())

        try:
            while self.running:
                tickers = self._discover_markets()
                if not tickers:
                    self._log("No active markets — waiting 15s...")
                    self._render()
                    await asyncio.sleep(15)
                    continue

                try:
                    await self._connect_and_stream(tickers)
                except websockets.exceptions.ConnectionClosed as e:
                    self.ws_connected = False
                    self._log(f"{YELLOW}WS disconnected: {e}. Reconnecting in 5s...{RESET}")
                    self._render()
                    await asyncio.sleep(5)
                except Exception as e:
                    self.ws_connected = False
                    self._log(f"{RED}WS error: {e}. Reconnecting in 10s...{RESET}")
                    logger.error(f"WS error: {e}", exc_info=True)
                    self._render()
                    await asyncio.sleep(10)
        finally:
            binance_task.cancel()
            try:
                await binance_task
            except asyncio.CancelledError:
                pass

        # Shutdown summary
        print(f"\n\n  {BOLD}Sniper v2 shutting down...{RESET}")
        balance = self._get_balance()
        print(f"  Balance: ${balance / 100:.2f}")
        print(f"  {BOLD}Sniper:{RESET} PnL: {self.total_pnl}¢  Snipes: {self.snipes}  W: {self.wins}  L: {self.losses}")
        if self.scalper:
            s = self.scalper
            print(f"  {BOLD}Scalper:{RESET} PnL: {s.total_pnl}¢  Trades: {s.total_trades}  W: {s.wins}  L: {s.losses}")
            if s.avg_lag_ms is not None:
                print(f"  Avg lag: {s.avg_lag_ms:.0f}ms")
        if self.orb:
            o = self.orb
            print(f"  {BOLD}ORB:{RESET} PnL: {o.total_pnl}¢  Trades: {o.total_trades}  W: {o.wins}  L: {o.losses}")
        print(f"  WS updates: {self.ws_updates:,}")
        print(f"  Binance trades: {self.binance_feed.trade_count:,}")
        print()


def main():
    parser = argparse.ArgumentParser(description="Kalshi Sniper Bot v2 (WebSocket + Binance)")
    parser.add_argument("--threshold", type=int, default=80,
                        help="Min certainty %% to snipe (default: 80)")
    parser.add_argument("--window", type=float, default=2,
                        help="Minutes before close to start sniping (default: 2)")
    parser.add_argument("--risk", type=float, default=0.05,
                        help="Fraction of bankroll to risk per snipe (default: 0.05)")
    parser.add_argument("--stop-loss", type=int, default=10,
                        help="Stop loss in cents (default: 10)")
    parser.add_argument("--live", action="store_true",
                        help="Enable live trading (sniper only — scalper stays paper)")
    parser.add_argument("--no-scalper", action="store_true",
                        help="Disable momentum scalper")
    parser.add_argument("--paper-balance", type=int, default=None,
                        help="Override paper balance in cents")

    args = parser.parse_args()

    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(config.LOG_FILE)],
    )
    init_db()

    if args.paper_balance:
        config.PAPER_STARTING_BALANCE = args.paper_balance
    init_paper_balance()

    if args.live and not config.LIVE_TRADING_ENABLED:
        print(f"{RED}Live trading is disabled in config.py.{RESET}")
        print(f"Set LIVE_TRADING_ENABLED = True to enable.")
        return

    client = KalshiClient()

    try:
        status = client.get_exchange_status()
        if not status.get("trading_active"):
            print("  Exchange not active.")
            return
    except Exception as e:
        print(f"  Connection failed: {e}")
        return

    bot = SniperBot(
        client=client,
        threshold=args.threshold,
        window_minutes=args.window,
        bankroll_pct=args.risk,
        stop_loss_cents=args.stop_loss,
        live=args.live,
        enable_scalper=not args.no_scalper,
    )
    asyncio.run(bot.run())


if __name__ == "__main__":
    main()
