#!/usr/bin/env python3
"""
speed_bot.py — Low-latency WebSocket trading bot for Kalshi.

Unlike auto.py (which polls every 45s), this bot:
  1. Connects via WebSocket for real-time orderbook updates
  2. Maintains a local orderbook in memory (no API calls to read prices)
  3. Reacts to orderbook changes in milliseconds, not seconds
  4. Runs multiple strategies:
     - Market Making: posts limit orders on both sides, captures spread
     - Sniping: detects sudden mispricing and grabs it before anyone else
     - Momentum: tracks midpoint drift on 15m binaries, enters on confirmed direction

Usage:
    python3 speed_bot.py --series KXBTCD                    # Paper mode (default)
    python3 speed_bot.py --series KXBTCD --live              # Real money
    python3 speed_bot.py --series KXBTCD --strategy mm       # Market making only
    python3 speed_bot.py --series KXBTCD --strategy snipe    # Sniping only
    python3 speed_bot.py --series KXBTC15M                   # 15-min momentum (auto)
    python3 speed_bot.py --series KXBTC15M --strategy momentum  # Explicit momentum

Designed to run alongside auto.py on a VPS for dual-strategy coverage.
"""

import asyncio
import base64
import json
import logging
import signal
import sys
import time
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import websockets
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

import config
from client import KalshiClient
from database import (
    init_db, init_paper_balance, get_paper_balance,
    save_paper_trade, update_paper_balance,
)
from parsing import parse_market, dollars_to_cents, parse_volume

# ── Logging ───────────────────────────────────────────────────
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, "INFO"),
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    handlers=[
        logging.FileHandler(config.LOG_FILE, mode="a"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("speed_bot")

# ── ANSI ──────────────────────────────────────────────────────
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
RESET = "\033[0m"


# ═══════════════════════════════════════════════════════════════
#  LOCAL ORDERBOOK — kept in sync via WebSocket deltas
# ═══════════════════════════════════════════════════════════════

class LocalOrderbook:
    """
    Maintains a real-time local copy of a market's orderbook.
    Updated via WebSocket snapshots and deltas — never needs a REST call.
    """

    def __init__(self, ticker: str):
        self.ticker = ticker
        # {price_cents: size} — we maintain both sides
        self.yes_bids: Dict[int, int] = {}
        self.no_bids: Dict[int, int] = {}
        self.last_update = 0.0
        self.snapshot_received = False
        self.update_count = 0

    def apply_snapshot(self, yes_levels: list, no_levels: list):
        """Replace entire book with a snapshot."""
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
        self.update_count += 1

    def apply_delta(self, side: str, price, new_size):
        """Apply a single level change. Size 0 means level removed."""
        p = dollars_to_cents(price) if isinstance(price, str) else int(price)
        s = parse_volume(new_size) if isinstance(new_size, str) else int(new_size)
        if p <= 0:
            return

        book = self.yes_bids if side == "yes" else self.no_bids
        if s <= 0:
            book.pop(p, None)
        else:
            book[p] = s
        self.last_update = time.time()
        self.update_count += 1

    @property
    def best_yes_bid(self) -> Optional[int]:
        """Highest YES bid price (cents)."""
        return max(self.yes_bids.keys()) if self.yes_bids else None

    @property
    def best_no_bid(self) -> Optional[int]:
        """Highest NO bid price (cents)."""
        return max(self.no_bids.keys()) if self.no_bids else None

    @property
    def best_yes_ask(self) -> Optional[int]:
        """Best YES ask = 100 - best NO bid."""
        nb = self.best_no_bid
        return (100 - nb) if nb else None

    @property
    def best_no_ask(self) -> Optional[int]:
        """Best NO ask = 100 - best YES bid."""
        yb = self.best_yes_bid
        return (100 - yb) if yb else None

    @property
    def spread(self) -> Optional[int]:
        """Bid-ask spread on the YES side (cents)."""
        bid = self.best_yes_bid
        ask = self.best_yes_ask
        if bid is not None and ask is not None:
            return ask - bid
        return None

    @property
    def midpoint(self) -> Optional[float]:
        """Midpoint of YES bid/ask."""
        bid = self.best_yes_bid
        ask = self.best_yes_ask
        if bid is not None and ask is not None:
            return (bid + ask) / 2.0
        return None

    @property
    def yes_depth(self) -> int:
        """Total YES side depth (contracts)."""
        return sum(self.yes_bids.values())

    @property
    def no_depth(self) -> int:
        """Total NO side depth (contracts)."""
        return sum(self.no_bids.values())

    def summary(self) -> str:
        spread = self.spread
        mid = self.midpoint
        yb = self.best_yes_bid or 0
        ya = self.best_yes_ask or 0
        return (
            f"{self.ticker}: YES {yb}¢/{ya}¢ "
            f"spread={spread or '?'}¢ mid={mid or 0:.0f}¢ "
            f"depth Y={self.yes_depth} N={self.no_depth}"
        )


# ═══════════════════════════════════════════════════════════════
#  TRADE SIGNALS
# ═══════════════════════════════════════════════════════════════

@dataclass
class TradeSignal:
    """A trade the speed bot wants to execute."""
    ticker: str
    side: str          # "yes" or "no"
    price: int         # limit price in cents
    count: int         # number of contracts
    strategy: str      # "mm" or "snipe"
    reason: str
    urgency: float     # 0-1, higher = faster fill needed
    timestamp: float = field(default_factory=time.time)


# ═══════════════════════════════════════════════════════════════
#  MARKET MAKER STRATEGY
# ═══════════════════════════════════════════════════════════════

class MarketMaker:
    """
    Posts limit orders on both sides of the orderbook to capture spread.

    Logic:
    - If spread >= min_spread, post bids inside the current best bid/ask
    - Adjusts prices as the orderbook moves
    - Pulls quotes when spread narrows or depth gets thin

    This is the classic market-making approach — you profit from the
    bid-ask spread, and lose when the market moves against you.
    """

    def __init__(self, min_spread=6, quote_size=5, max_positions=20, edge_offset=1,
                 near_expiry_mode=False):
        self.min_spread = min_spread        # minimum spread to quote (cents)
        self.quote_size = quote_size         # contracts per side
        self.max_positions = max_positions   # max open positions
        self.edge_offset = edge_offset       # cents inside the best bid/ask

        # Near-expiry mode: tighter params for 15m / close-to-expiry markets
        if near_expiry_mode:
            self.min_spread = 1              # 15m binaries have very tight spreads
            self.edge_offset = 0             # quote AT the best bid/ask, not inside
            self.quote_size = 5

        self.open_positions = 0
        self.active_quotes: Dict[str, dict] = {}  # ticker -> {yes_price, no_price}

    def evaluate(self, ob: LocalOrderbook) -> List[TradeSignal]:
        """Given current orderbook state, decide what to quote."""
        signals = []

        if not ob.snapshot_received:
            return signals

        spread = ob.spread
        if spread is None or spread < self.min_spread:
            return signals

        # Don't overextend
        if self.open_positions >= self.max_positions:
            return signals

        best_bid = ob.best_yes_bid
        best_ask = ob.best_yes_ask
        if best_bid is None or best_ask is None:
            return signals

        # Post inside (or at) the spread
        our_bid = best_bid + self.edge_offset
        our_ask = best_ask - self.edge_offset

        # Make sure our quotes still have a positive spread
        min_our_spread = 1 if self.edge_offset == 0 else 2
        if our_ask - our_bid < min_our_spread:
            return signals

        # YES bid (buying YES at our_bid)
        signals.append(TradeSignal(
            ticker=ob.ticker, side="yes", price=our_bid,
            count=self.quote_size, strategy="mm",
            reason=f"MM bid YES@{our_bid}¢ (spread={spread}¢, inside by {self.edge_offset}¢)",
            urgency=0.3,
        ))

        # NO bid (equivalent to selling YES at our_ask)
        no_bid_price = 100 - our_ask
        signals.append(TradeSignal(
            ticker=ob.ticker, side="no", price=no_bid_price,
            count=self.quote_size, strategy="mm",
            reason=f"MM bid NO@{no_bid_price}¢ (=sell YES@{our_ask}¢, spread={spread}¢)",
            urgency=0.3,
        ))

        return signals


# ═══════════════════════════════════════════════════════════════
#  SNIPER STRATEGY
# ═══════════════════════════════════════════════════════════════

class Sniper:
    """
    Watches for sudden orderbook changes that signal mispricing:

    1. Flash imbalance: One side of the book suddenly gets very thin
       → someone is about to move the price, get in before them
    2. Fat finger: A large order appears at a price far from midpoint
       → someone made a mistake, take the free money
    3. Spread explosion: Spread suddenly widens → liquidity gap, place
       a limit order in the middle for a quick fill
    """

    def __init__(self, imbalance_ratio=5.0, fat_finger_threshold=10,
                 spread_explosion=15, snipe_size=5, near_expiry_mode=False):
        self.imbalance_ratio = imbalance_ratio
        self.fat_finger_threshold = fat_finger_threshold  # cents from midpoint
        self.spread_explosion = spread_explosion           # cents
        self.snipe_size = snipe_size

        # Near-expiry mode: lower thresholds since moves are smaller but faster
        if near_expiry_mode:
            self.imbalance_ratio = 1.5       # 1.5x imbalance (was 5x) — single binary is tight
            self.fat_finger_threshold = 4    # 4¢ from mid (was 10¢)
            self.spread_explosion = 4        # 4¢ spread spike (was 15¢)

        # Track previous states to detect sudden changes
        self._prev_spreads: Dict[str, int] = {}
        self._prev_depths: Dict[str, Tuple[int, int]] = {}

    def evaluate(self, ob: LocalOrderbook) -> List[TradeSignal]:
        """React to orderbook state — fire signals on anomalies."""
        signals = []

        if not ob.snapshot_received:
            return signals

        spread = ob.spread
        mid = ob.midpoint
        if spread is None or mid is None:
            return signals

        # ── Flash Imbalance ──
        if ob.yes_depth > 0 and ob.no_depth > 0:
            ratio = ob.yes_depth / ob.no_depth
            if ratio >= self.imbalance_ratio:
                # Huge YES depth, tiny NO depth → price likely going UP
                signals.append(TradeSignal(
                    ticker=ob.ticker, side="yes",
                    price=ob.best_yes_bid + 1 if ob.best_yes_bid else int(mid),
                    count=self.snipe_size, strategy="snipe",
                    reason=f"Flash imbalance {ratio:.1f}x toward YES (depth Y={ob.yes_depth} N={ob.no_depth})",
                    urgency=0.8,
                ))
            elif 1 / ratio >= self.imbalance_ratio:
                signals.append(TradeSignal(
                    ticker=ob.ticker, side="no",
                    price=ob.best_no_bid + 1 if ob.best_no_bid else int(100 - mid),
                    count=self.snipe_size, strategy="snipe",
                    reason=f"Flash imbalance {1/ratio:.1f}x toward NO (depth Y={ob.yes_depth} N={ob.no_depth})",
                    urgency=0.8,
                ))

        # ── Fat Finger Detection ──
        if mid and ob.best_yes_bid:
            distance_from_mid = abs(ob.best_yes_bid - mid)
            # If best bid is suspiciously far from midpoint, someone placed a bad order
            # We want to take the OTHER side since the book is skewed
            if distance_from_mid >= self.fat_finger_threshold:
                if ob.best_yes_bid > mid + self.fat_finger_threshold:
                    # Someone bidding way above midpoint — sell to them
                    signals.append(TradeSignal(
                        ticker=ob.ticker, side="no",
                        price=100 - ob.best_yes_bid,
                        count=self.snipe_size, strategy="snipe",
                        reason=f"Fat finger: YES bid {ob.best_yes_bid}¢ is {distance_from_mid:.0f}¢ above mid {mid:.0f}¢",
                        urgency=0.95,
                    ))

        # ── Spread Explosion ──
        prev_spread = self._prev_spreads.get(ob.ticker, spread)
        if spread >= self.spread_explosion and spread > prev_spread * 2:
            # Spread suddenly blew up — place a limit in the middle
            signals.append(TradeSignal(
                ticker=ob.ticker, side="yes",
                price=int(mid),
                count=self.snipe_size, strategy="snipe",
                reason=f"Spread explosion {prev_spread}¢→{spread}¢ — bidding at midpoint {mid:.0f}¢",
                urgency=0.7,
            ))

        # Update tracking
        self._prev_spreads[ob.ticker] = spread
        self._prev_depths[ob.ticker] = (ob.yes_depth, ob.no_depth)

        return signals


# ═══════════════════════════════════════════════════════════════
#  MOMENTUM SCALPER — purpose-built for 15-minute binary markets
# ═══════════════════════════════════════════════════════════════

class MomentumScalper:
    """
    Dedicated strategy for KXBTC15M-style single binary markets.

    These markets ask: "Will BTC price be higher in 15 minutes?"
    YES starts ~50¢ and converges to 0 or 100 as the event expires.

    Unlike market making (which loses on directional convergence), this
    strategy picks a side based on observed momentum and rides it:

    1. OBSERVATION PHASE (first ~90s): collect midpoint readings, don't trade
    2. SIGNAL DETECTION: when midpoint drifts consistently in one direction
       (e.g., 50→53→55→57), enter on the winning side
    3. QUICK EXIT: target a small 5¢ profit or bail before expiry

    Key insight: 15m binaries are highly directional once momentum establishes.
    The winner side accelerates toward 100 and the loser toward 0.
    Early momentum detection = positive expected value.
    """

    def __init__(self, drift_threshold=3, drift_window=8, settle_seconds=60,
                 sample_interval=3.0, trade_size=5, max_entries_per_event=2,
                 min_confidence=0.6):
        # How many cents of midpoint drift to trigger entry
        self.drift_threshold = drift_threshold
        # How many sampled readings to look back
        self.drift_window = drift_window
        # Seconds after first snapshot before we start trading (let price settle)
        self.settle_seconds = settle_seconds
        # Seconds between midpoint samples (WS fires hundreds/sec, we only need ~1/3s)
        self.sample_interval = sample_interval
        # Contracts per trade
        self.trade_size = trade_size
        # Max entries per event (avoid overtrading a single 15m window)
        self.max_entries_per_event = max_entries_per_event
        # Minimum fraction of readings that must agree on direction
        self.min_confidence = min_confidence

        # State tracking per ticker
        # ticker -> list of (timestamp, midpoint) — sampled at fixed intervals
        self._midpoint_history: Dict[str, List[Tuple[float, float]]] = {}
        # ticker -> timestamp of last sample recorded
        self._last_sample_time: Dict[str, float] = {}
        # ticker -> timestamp of first snapshot
        self._first_seen: Dict[str, float] = {}
        # ticker -> number of entries made
        self._entries_made: Dict[str, int] = {}
        # ticker -> last entry side (avoid flip-flopping)
        self._last_entry_side: Dict[str, str] = {}

    def reset(self):
        """Clear all state — call when rolling to a new 15m event."""
        self._midpoint_history.clear()
        self._last_sample_time.clear()
        self._first_seen.clear()
        self._entries_made.clear()
        self._last_entry_side.clear()

    def evaluate(self, ob: LocalOrderbook) -> List[TradeSignal]:
        """Analyze midpoint drift and generate entry signals."""
        signals = []

        if not ob.snapshot_received:
            return signals

        mid = ob.midpoint
        if mid is None:
            return signals

        ticker = ob.ticker
        now = time.time()

        # Track first time we see this market
        if ticker not in self._first_seen:
            self._first_seen[ticker] = now
            self._midpoint_history[ticker] = []
            self._last_sample_time[ticker] = 0
            self._entries_made[ticker] = 0

        # Sample midpoint at fixed intervals (not on every WS update)
        # WS fires hundreds of updates/sec; we only need one reading every few seconds
        last_sample = self._last_sample_time.get(ticker, 0)
        if now - last_sample < self.sample_interval:
            return signals  # too soon since last sample

        self._last_sample_time[ticker] = now
        history = self._midpoint_history[ticker]
        history.append((now, mid))

        # Keep last 30 samples (~90s of data at 3s intervals)
        if len(history) > 30:
            self._midpoint_history[ticker] = history[-30:]
            history = self._midpoint_history[ticker]

        # ── Observation phase: wait for price to settle ──
        elapsed = now - self._first_seen[ticker]
        if elapsed < self.settle_seconds:
            return signals

        # ── Check entry limits ──
        entries = self._entries_made.get(ticker, 0)
        if entries >= self.max_entries_per_event:
            return signals

        # ── Don't enter at extremes (price already decided) ──
        if mid > 85 or mid < 15:
            return signals

        # ── Measure drift over the lookback window ──
        if len(history) < self.drift_window:
            return signals

        window = history[-self.drift_window:]
        first_mid = window[0][1]
        last_mid = window[-1][1]
        drift = last_mid - first_mid

        # Also check consistency — what fraction of readings moved in drift direction?
        if abs(drift) < self.drift_threshold:
            return signals

        direction = "up" if drift > 0 else "down"
        consistent_count = 0
        for i in range(1, len(window)):
            delta = window[i][1] - window[i - 1][1]
            if direction == "up" and delta >= 0:
                consistent_count += 1
            elif direction == "down" and delta <= 0:
                consistent_count += 1

        confidence = consistent_count / (len(window) - 1)
        if confidence < self.min_confidence:
            return signals

        # ── Generate entry signal ──
        if direction == "up":
            # BTC trending up → YES will win → buy YES
            side = "yes"
            # Bid at current best bid (aggressive entry)
            price = ob.best_yes_bid
            if price is None:
                return signals
            # Pay up to 1¢ more for faster fill if momentum is strong
            if confidence > 0.8 and abs(drift) > self.drift_threshold * 2:
                price = min(price + 1, 90)
        else:
            # BTC trending down → NO will win → buy NO
            side = "no"
            price = ob.best_no_bid
            if price is None:
                return signals
            if confidence > 0.8 and abs(drift) > self.drift_threshold * 2:
                price = min(price + 1, 90)

        # Avoid flip-flopping: don't reverse within same event
        last_side = self._last_entry_side.get(ticker)
        if last_side and last_side != side and entries > 0:
            return signals

        signals.append(TradeSignal(
            ticker=ticker,
            side=side,
            price=price,
            count=self.trade_size,
            strategy="momentum",
            reason=(
                f"Momentum {direction}: mid {first_mid:.0f}→{last_mid:.0f}¢ "
                f"(drift={drift:+.1f}¢ over {self.drift_window} reads, "
                f"confidence={confidence:.0%})"
            ),
            urgency=0.7 + (confidence * 0.3),  # 0.7-1.0 based on confidence
        ))

        return signals

    def on_trade_executed(self, ticker: str, side: str):
        """Called after a momentum trade executes — update state."""
        self._entries_made[ticker] = self._entries_made.get(ticker, 0) + 1
        self._last_entry_side[ticker] = side


# ═══════════════════════════════════════════════════════════════
#  SPEED DASHBOARD
# ═══════════════════════════════════════════════════════════════

class SpeedDashboard:
    """Real-time terminal display for the speed bot."""

    def __init__(self, mode="paper", strategy="both"):
        self.mode = mode
        self.strategy = strategy
        self.start_time = time.time()
        self.ws_connected = False
        self.markets_tracked = 0
        self.updates_received = 0
        self.signals_generated = 0
        self.trades_executed = 0
        self.paper_pnl = 0

        self.recent_signals: List[dict] = []    # last 10
        self.recent_trades: List[dict] = []     # last 10
        self.log_lines: List[str] = []          # last 8
        self.orderbooks: Dict[str, LocalOrderbook] = {}

    def log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.log_lines.append(f"{DIM}{ts}{RESET} {msg}")
        if len(self.log_lines) > 8:
            self.log_lines = self.log_lines[-8:]

    def add_signal(self, sig: TradeSignal):
        self.signals_generated += 1
        self.recent_signals.append({
            "time": time.time(), "ticker": sig.ticker,
            "side": sig.side, "price": sig.price,
            "strategy": sig.strategy, "reason": sig.reason,
        })
        if len(self.recent_signals) > 10:
            self.recent_signals = self.recent_signals[-10:]

    def add_trade(self, sig: TradeSignal, success: bool):
        self.trades_executed += 1
        self.recent_trades.append({
            "time": time.time(), "ticker": sig.ticker,
            "side": sig.side, "price": sig.price,
            "count": sig.count, "strategy": sig.strategy,
            "success": success,
        })
        if len(self.recent_trades) > 10:
            self.recent_trades = self.recent_trades[-10:]

    def render(self, orderbooks: Dict[str, LocalOrderbook], paper_balance: int = 0):
        """Draw the dashboard."""
        runtime = int(time.time() - self.start_time)
        mins, secs = divmod(runtime, 60)
        hrs, mins = divmod(mins, 60)

        mode_color = RED if self.mode == "live" else CYAN
        mode_label = "LIVE" if self.mode == "live" else "PAPER"
        strat_label = {"mm": "MARKET MAKER", "snipe": "SNIPER", "both": "MM + SNIPER",
                       "momentum": "MOMENTUM SCALPER"}[self.strategy]
        ws_status = f"{GREEN}CONNECTED{RESET}" if self.ws_connected else f"{RED}DISCONNECTED{RESET}"

        lines = []
        lines.append("\033[2J\033[H")  # clear screen
        lines.append(f"  {BOLD}{'═' * 90}{RESET}")
        lines.append(
            f"  {BOLD}  KALSHI SPEED BOT{RESET}  [{mode_color}{mode_label}{RESET}] │ "
            f"{MAGENTA}{strat_label}{RESET} │ WS: {ws_status} │ "
            f"Runtime: {hrs}h {mins:02d}m {secs:02d}s"
        )
        lines.append(f"  {BOLD}{'═' * 90}{RESET}")
        lines.append(
            f"  Balance: {BOLD}${paper_balance / 100:.2f}{RESET}  │  "
            f"Updates: {self.updates_received:,}  │  "
            f"Signals: {self.signals_generated}  │  "
            f"Trades: {self.trades_executed}  │  "
            f"Markets: {len(orderbooks)}"
        )
        lines.append(f"  {'─' * 90}")

        # ── Active Orderbooks ──
        lines.append(f"\n  {BOLD}LIVE ORDERBOOKS{RESET} (top 6 by spread)")
        lines.append(f"  {'TICKER':<42s} {'BID':>5s} {'ASK':>5s} {'SPRD':>5s}  {'MID':>5s}  {'Y-DEPTH':>8s} {'N-DEPTH':>8s}  {'UPD':>5s}")
        lines.append(f"  {'─' * 90}")

        sorted_obs = sorted(
            orderbooks.values(),
            key=lambda o: o.spread or 0,
            reverse=True,
        )
        for ob in sorted_obs[:6]:
            yb = ob.best_yes_bid or 0
            ya = ob.best_yes_ask or 0
            sp = ob.spread or 0
            mid = ob.midpoint or 0
            sp_color = GREEN if sp >= 6 else (YELLOW if sp >= 3 else DIM)
            lines.append(
                f"  {ob.ticker:<42s} {yb:>4d}¢ {ya:>4d}¢ "
                f"{sp_color}{sp:>4d}¢{RESET}  {mid:>4.0f}¢  "
                f"{ob.yes_depth:>8,d} {ob.no_depth:>8,d}  {ob.update_count:>5d}"
            )

        # ── Recent Signals ──
        lines.append(f"\n  {BOLD}SIGNALS{RESET} (last 5)")
        for sig in self.recent_signals[-5:]:
            ts = datetime.fromtimestamp(sig["time"]).strftime("%H:%M:%S.%f")[:-3]
            side_c = GREEN + "YES" if sig["side"] == "yes" else RED + "NO "
            strat_c = (MAGENTA + "MM" if sig["strategy"] == "mm"
                       else CYAN + "MO" if sig["strategy"] == "momentum"
                       else YELLOW + "SN")
            lines.append(
                f"  {DIM}{ts}{RESET}  [{strat_c}{RESET}] "
                f"{side_c}{RESET} @{sig['price']:>3d}¢  {sig['ticker'][:40]}"
            )
            lines.append(f"           {DIM}{sig['reason'][:75]}{RESET}")

        # ── Recent Trades ──
        lines.append(f"\n  {BOLD}TRADES{RESET} (last 5)")
        for t in self.recent_trades[-5:]:
            ts = datetime.fromtimestamp(t["time"]).strftime("%H:%M:%S.%f")[:-3]
            side_c = GREEN + "YES" if t["side"] == "yes" else RED + "NO "
            status = f"{GREEN}OK{RESET}" if t["success"] else f"{RED}FAIL{RESET}"
            mode_tag = "PAPER" if self.mode == "paper" else "LIVE"
            lines.append(
                f"  {DIM}{ts}{RESET}  {mode_tag}  {t['count']}x {side_c}{RESET} "
                f"@{t['price']:>3d}¢  {t['ticker'][:35]}  [{status}]"
            )

        # ── Log ──
        lines.append(f"\n  {BOLD}LOG{RESET}")
        for line in self.log_lines[-6:]:
            lines.append(f"  {line}")

        lines.append(f"\n  {DIM}Press Ctrl+C to stop{RESET}")
        print("\n".join(lines))


# ═══════════════════════════════════════════════════════════════
#  SPEED BOT — the main engine
# ═══════════════════════════════════════════════════════════════

class SpeedBot:
    """
    WebSocket-driven low-latency trading bot.

    Flow:
    1. REST call to discover active markets for the series
    2. Connect WebSocket, subscribe to orderbook_delta for each
    3. Maintain local orderbooks from snapshots + deltas
    4. On every update, run strategies → generate signals → execute
    """

    COOLDOWN_DEFAULT = 30   # seconds between trades on same ticker
    COOLDOWN_15M = 10       # shorter cooldown for near-expiry markets

    def __init__(self, series: str, strategy: str = "both",
                 live: bool = False, max_markets: int = 12,
                 timeframe: str = "all"):
        self.series = series
        self.strategy = strategy
        self.live = live
        self.max_markets = max_markets
        self.timeframe = timeframe  # "15m", "1h", or "all"

        self.client = KalshiClient()
        self.orderbooks: Dict[str, LocalOrderbook] = {}
        self.running = True
        self._cached_balance = 0       # cents, refreshed periodically
        self._balance_fetched_at = 0.0 # timestamp of last balance fetch

        # Detect dedicated 15-minute series (e.g., KXBTC15M)
        # These have a single binary market per event that rolls every 15 min
        self._is_15m_series = "15M" in series.upper() or "15m" in series.lower()
        self._event_close_times: Dict[str, str] = {}

        self.cooldown = self.COOLDOWN_15M if timeframe == "15m" else self.COOLDOWN_DEFAULT
        mode = "live" if live else "paper"
        self.dashboard = SpeedDashboard(mode=mode, strategy=strategy)

        # Strategies — use near-expiry tuning when targeting 15m markets
        near_expiry = (timeframe == "15m") or self._is_15m_series
        self.market_maker = MarketMaker(near_expiry_mode=near_expiry) if strategy in ("mm", "both") else None
        self.sniper = Sniper(near_expiry_mode=near_expiry) if strategy in ("snipe", "both") else None
        self.momentum = MomentumScalper() if strategy == "momentum" else None

        # Trade cooldowns: ticker -> timestamp
        self._cooldowns: Dict[str, float] = {}

    def _classify_events(self, events: list) -> Dict[str, str]:
        """
        Classify events by actual time-to-close, not ordinal position.

        Categories:
          'expired'  — already closed
          '15m'      — closes within 60 minutes (the near-expiry window)
          '1h'       — closes within 2-6 hours
          'long'     — closes later than 6 hours

        This matters because "15m mode" really means "near-expiry trading"
        where prices converge fast and spreads compress. KXBTCD doesn't have
        a dedicated 15-minute series — we create the 15m window by filtering
        events that are close to expiry.
        """
        event_times = []
        for ev in events:
            et = ev.get("event_ticker", "")
            ct = ev.get("close_time", "")
            if not ct and ev.get("markets"):
                ct = ev["markets"][0].get("close_time", "")
                if not ct:
                    ct = ev["markets"][0].get("expected_expiration_time", "")
            if ct and et:
                try:
                    close_dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                    event_times.append((et, close_dt))
                except Exception:
                    pass

        if not event_times:
            return {}

        event_times.sort(key=lambda x: x[1])
        now = datetime.now(event_times[0][1].tzinfo)

        result = {}
        for et, close_dt in event_times:
            mins_to_close = (close_dt - now).total_seconds() / 60
            if mins_to_close < 0:
                result[et] = "expired"
            elif mins_to_close <= 60:
                # Closes within the hour — this is the near-expiry window
                result[et] = "15m"
            elif mins_to_close <= 360:
                # Closes within 6 hours — standard hourly market
                result[et] = "1h"
            else:
                result[et] = "long"

        return result

    def _discover_markets(self) -> List[str]:
        """Find active markets to track via REST."""
        tf_label = f" [{self.timeframe}]" if self.timeframe != "all" else ""
        self.dashboard.log(f"Discovering markets{tf_label}...")
        data = self.client.get_events(
            status="open", limit=10, series_ticker=self.series,
            with_nested_markets=True,
        )

        events = data.get("events", [])

        # Classify events by timeframe
        event_classes = self._classify_events(events)
        if event_classes:
            class_summary = ", ".join(f"{et}={cls}" for et, cls in event_classes.items())
            self.dashboard.log(f"Events: {class_summary}")

        # Track close times for auto-refresh
        self._event_close_times = {}

        tickers = []
        skipped_tf = 0
        for ev in events:
            et = ev.get("event_ticker", "")
            ev_class = event_classes.get(et, "unknown")

            # Apply timeframe filter at the event level
            if self.timeframe != "all":
                if ev_class != self.timeframe:
                    skipped_tf += len(ev.get("markets", []))
                    continue

            for raw_m in ev.get("markets", []):
                m = parse_market(raw_m)

                # For dedicated 15m series (like KXBTC15M), skip volume/price
                # filters — the market is always tradeable
                if self.timeframe == "15m" and self._is_15m_series:
                    tickers.append(m["ticker"])
                    # Track when this market closes for auto-refresh
                    if m["close_time"]:
                        self._event_close_times[m["ticker"]] = m["close_time"]
                else:
                    # Standard filtering for multi-market events
                    if self.timeframe == "15m":
                        min_vol = max(config.MIN_VOLUME // 2, 50)
                        price_ok = 3 <= m["yes_price"] <= 97
                    else:
                        min_vol = config.MIN_VOLUME
                        price_ok = 5 <= m["yes_price"] <= 95
                    if m["volume"] >= min_vol and price_ok:
                        tickers.append(m["ticker"])

        # Sort by something useful — prefer markets near 50/50
        tickers_with_price = []
        for ev in events:
            for raw_m in ev.get("markets", []):
                m = parse_market(raw_m)
                if m["ticker"] in tickers:
                    distance = abs(m["yes_price"] - 50)
                    tickers_with_price.append((m["ticker"], distance))

        tickers_with_price.sort(key=lambda x: x[1])
        result = [t for t, _ in tickers_with_price[:self.max_markets]]

        self.dashboard.log(
            f"Tracking {len(result)} markets (of {len(tickers)} matching, "
            f"{skipped_tf} skipped by timeframe)"
        )
        return result

    def _create_ws_headers(self) -> dict:
        """Generate authenticated headers for WebSocket connection."""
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

    async def _connect_and_stream(self, tickers: List[str]):
        """Connect to WebSocket, subscribe, and process messages."""
        headers = self._create_ws_headers()

        self.dashboard.log(f"Connecting to WebSocket...")
        async with websockets.connect(
            config.KALSHI_WS_URL,
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=10,
        ) as ws:
            self.dashboard.ws_connected = True
            self.dashboard.log(f"{GREEN}WebSocket connected{RESET}")

            # Subscribe to orderbook_delta for each market (with initial snapshot)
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

            self.dashboard.log(f"Subscribed to {len(tickers)} orderbooks")

            # Also subscribe to fills if live trading
            if self.live:
                fill_msg = {
                    "id": len(tickers) + 1,
                    "cmd": "subscribe",
                    "params": {"channels": ["fill"]},
                }
                await ws.send(json.dumps(fill_msg))

            # Main message loop
            last_render = 0
            last_expiry_check = 0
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

                # For 15m series: check if current event expired, break to re-discover
                if self._is_15m_series and now - last_expiry_check > 5:
                    last_expiry_check = now
                    if self._check_events_expired():
                        self.dashboard.log(f"{YELLOW}15m event expired — refreshing...{RESET}")
                        # Clear old orderbooks and strategy state
                        self.orderbooks.clear()
                        self._cooldowns.clear()
                        if self.momentum:
                            self.momentum.reset()
                        break  # break out of WS loop, outer loop will re-discover

                # Render dashboard at ~2 FPS (every 500ms)
                if now - last_render > 0.5:
                    if not self.live:
                        balance = get_paper_balance()
                    else:
                        # Fetch real balance every 30s (avoid hammering API)
                        if now - self._balance_fetched_at > 30:
                            try:
                                resp = self.client.get_balance()
                                self._cached_balance = resp.get("balance", 0)
                                self._balance_fetched_at = now
                            except Exception:
                                pass  # keep stale cached value
                        balance = self._cached_balance
                    self.dashboard.render(self.orderbooks, balance)
                    last_render = now

    async def _handle_message(self, data: dict):
        """Process a single WebSocket message."""
        msg_type = data.get("type", "")

        if msg_type == "orderbook_snapshot":
            await self._handle_snapshot(data)
        elif msg_type == "orderbook_delta":
            await self._handle_delta(data)
        elif msg_type == "error":
            self.dashboard.log(f"{RED}WS Error: {data.get('msg', data)}{RESET}")
        elif msg_type == "subscribed":
            pass  # subscription confirmation, ignore
        elif msg_type == "fill":
            self.dashboard.log(f"Fill: {data}")
        # else: ignore unknown types

    async def _handle_snapshot(self, data: dict):
        """Process orderbook_snapshot — full book replacement."""
        msg = data.get("msg", {})
        ticker = msg.get("market_ticker", "")

        if ticker not in self.orderbooks:
            self.orderbooks[ticker] = LocalOrderbook(ticker)

        ob = self.orderbooks[ticker]

        # Snapshot format: yes_dollars_fp / no_dollars_fp arrays of [price_str, size_str]
        yes_levels = (
            msg.get("yes_dollars_fp") or msg.get("yes_dollars") or msg.get("yes") or []
        )
        no_levels = (
            msg.get("no_dollars_fp") or msg.get("no_dollars") or msg.get("no") or []
        )
        ob.apply_snapshot(yes_levels, no_levels)

        self.dashboard.updates_received += 1
        self.dashboard.log(
            f"Snapshot: {ticker[-25:]} ({len(yes_levels)}Y + {len(no_levels)}N levels)"
        )

    async def _handle_delta(self, data: dict):
        """
        Process orderbook_delta — incremental update.

        Kalshi delta format:
            {"market_ticker": "...", "price_dollars": "0.53", "delta_fp": "-150.00", "side": "yes"}

        delta_fp is the NEW total size at that price level (not a change amount).
        A negative delta_fp means the level was removed or reduced.
        Actually: delta_fp is the CHANGE in size. We need to add/subtract from current.
        If resulting size <= 0, remove the level.
        """
        msg = data.get("msg", {})
        ticker = msg.get("market_ticker", "")

        if ticker not in self.orderbooks:
            return

        ob = self.orderbooks[ticker]
        self.dashboard.updates_received += 1

        # New format: price_dollars + delta_fp + side
        price_str = msg.get("price_dollars") or msg.get("price")
        delta_str = msg.get("delta_fp") or msg.get("delta")
        side = msg.get("side", "yes")

        if price_str is not None and delta_str is not None:
            price_cents = dollars_to_cents(price_str)
            delta_contracts = parse_volume(delta_str)  # can be negative

            if price_cents > 0:
                book = ob.yes_bids if side == "yes" else ob.no_bids
                current = book.get(price_cents, 0)
                # delta_fp is a signed change: positive = added, negative = removed
                raw_delta = float(delta_str) if isinstance(delta_str, str) else delta_str
                new_size = current + int(raw_delta)
                if new_size <= 0:
                    book.pop(price_cents, None)
                else:
                    book[price_cents] = new_size
                ob.last_update = time.time()
                ob.update_count += 1

        # Run strategies on this updated orderbook
        await self._evaluate_signals(ob)

    async def _evaluate_signals(self, ob: LocalOrderbook):
        """Run strategies against updated orderbook, execute any signals."""
        signals: List[TradeSignal] = []

        if self.market_maker:
            signals.extend(self.market_maker.evaluate(ob))
        if self.sniper:
            signals.extend(self.sniper.evaluate(ob))
        if self.momentum:
            signals.extend(self.momentum.evaluate(ob))

        for sig in signals:
            self.dashboard.add_signal(sig)

            # Check cooldown
            if sig.ticker in self._cooldowns:
                if time.time() < self._cooldowns[sig.ticker]:
                    continue

            # Execute
            success = self._execute_trade(sig)
            self.dashboard.add_trade(sig, success)

            if success:
                self._cooldowns[sig.ticker] = time.time() + self.cooldown
                # Notify momentum strategy so it tracks entries per event
                if sig.strategy == "momentum" and self.momentum:
                    self.momentum.on_trade_executed(sig.ticker, sig.side)
            else:
                # Short cooldown on failure to avoid spamming
                self._cooldowns[sig.ticker] = time.time() + 30

    def _execute_trade(self, sig: TradeSignal) -> bool:
        """Execute a trade signal (paper or live)."""
        if self.live and config.LIVE_TRADING_ENABLED:
            return self._execute_live(sig)
        else:
            return self._execute_paper(sig)

    def _execute_paper(self, sig: TradeSignal) -> bool:
        """Paper trade execution."""
        balance = get_paper_balance()
        cost = sig.price * sig.count
        if cost > balance:
            self.dashboard.log(
                f"{DIM}Skip: need {cost}¢, have {balance}¢ — "
                f"run 'python3 report.py reset-balance' to refill{RESET}"
            )
            return False

        notes = f"[{sig.strategy}] {sig.reason[:80]}"
        save_paper_trade(sig.ticker, sig.side, sig.price, sig.count, notes=notes)
        update_paper_balance(-cost)

        self.dashboard.log(
            f"Paper: {sig.count}x {sig.side} {sig.ticker[:35]} @{sig.price}¢ "
            f"[{sig.strategy}]"
        )
        return True

    def _execute_live(self, sig: TradeSignal) -> bool:
        """Live trade via REST API."""
        try:
            # Use limit order for speed bot (not market order)
            result = self.client.place_order(
                ticker=sig.ticker,
                side=sig.side,
                type="limit",
                count=sig.count,
                yes_price=sig.price if sig.side == "yes" else None,
                no_price=sig.price if sig.side == "no" else None,
            )
            order_id = result.get("order", {}).get("order_id", "?")
            self.dashboard.log(
                f"{GREEN}LIVE: {sig.count}x {sig.side} {sig.ticker[:30]} "
                f"@{sig.price}¢ → {order_id}{RESET}"
            )
            return True
        except Exception as e:
            self.dashboard.log(f"{RED}Live order failed: {e}{RESET}")
            logger.error(f"Live order failed: {e}", exc_info=True)
            return False

    async def run(self):
        """Main entry — discover markets, connect, stream, trade."""
        init_db()
        init_paper_balance()

        # Handle Ctrl+C gracefully
        loop = asyncio.get_event_loop()
        for sig_name in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig_name, self._stop)

        # For 15m series, we loop: discover → stream → event expires → re-discover
        while self.running:
            tickers = self._discover_markets()
            if not tickers:
                if self._is_15m_series:
                    # 15m series: next event might not be open yet, wait and retry
                    self.dashboard.log(f"No active 15m markets — waiting 15s for next event...")
                    await asyncio.sleep(15)
                    continue
                else:
                    print(f"{RED}No active markets found for series {self.series}{RESET}")
                    return

            try:
                await self._connect_and_stream(tickers)
            except websockets.exceptions.ConnectionClosed as e:
                self.dashboard.ws_connected = False
                self.dashboard.log(f"{YELLOW}WS disconnected: {e}. Reconnecting in 5s...{RESET}")
                await asyncio.sleep(5)
            except Exception as e:
                self.dashboard.ws_connected = False
                self.dashboard.log(f"{RED}WS error: {e}. Reconnecting in 10s...{RESET}")
                logger.error(f"WS error: {e}", exc_info=True)
                await asyncio.sleep(10)

        # Shutdown summary
        self._print_summary()

    def _check_events_expired(self) -> bool:
        """Check if all tracked 15m events have expired."""
        if not self._event_close_times:
            return False
        now = datetime.now()
        for ticker, ct_str in self._event_close_times.items():
            try:
                close_dt = datetime.fromisoformat(ct_str.replace("Z", "+00:00"))
                # Use naive comparison — close_dt has tz, add a 30s buffer
                close_ts = close_dt.timestamp()
                if time.time() < close_ts + 30:
                    return False  # at least one event still active
            except Exception:
                return False
        return True  # all events expired

    def _stop(self):
        self.dashboard.log(f"{YELLOW}Shutting down...{RESET}")
        self.running = False

    def _print_summary(self):
        runtime = int(time.time() - self.dashboard.start_time)
        print(f"\n{BOLD}Session Summary{RESET}")
        print(f"  Runtime: {runtime // 60}m {runtime % 60}s")
        print(f"  WS updates processed: {self.dashboard.updates_received:,}")
        print(f"  Signals generated: {self.dashboard.signals_generated}")
        print(f"  Trades executed: {self.dashboard.trades_executed}")
        if not self.live:
            balance = get_paper_balance()
            pnl = balance - config.PAPER_STARTING_BALANCE
            pnl_color = GREEN if pnl >= 0 else RED
            print(f"  Paper balance: ${balance / 100:.2f} ({pnl_color}{'+' if pnl >= 0 else ''}${pnl / 100:.2f}{RESET})")


# ═══════════════════════════════════════════════════════════════
#  CLI ENTRY POINT
# ═══════════════════════════════════════════════════════════════

def main():
    import argparse
    parser = argparse.ArgumentParser(
        description="Kalshi Speed Bot — low-latency WebSocket trading",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python3 speed_bot.py --series KXBTCD                    # Paper trade Bitcoin
    python3 speed_bot.py --series KXBTCD --strategy mm      # Market making only
    python3 speed_bot.py --series KXBTCD --strategy snipe   # Sniping only
    python3 speed_bot.py --series KXBTCD --live             # Real money (careful!)
    python3 speed_bot.py --series INX --max-markets 8       # S&P 500, 8 markets

Series tickers:
    KXBTC15M Bitcoin up/down (15-minute, auto-rolls)
    KXBTCD   Bitcoin above/below (hourly)
    KXBTC    Bitcoin range (hourly)
    INX      S&P 500
        """,
    )
    parser.add_argument("--series", required=True, help="Series ticker (e.g. KXBTCD)")
    parser.add_argument("--strategy", choices=["mm", "snipe", "both", "momentum"], default="both",
                        help="Strategy to run (default: both; momentum auto-selected for 15m series)")
    parser.add_argument("--timeframe", choices=["15m", "1h", "all"], default="all",
                        help="Market timeframe: 15m (15-minute), 1h (hourly), all (default: all)")
    parser.add_argument("--live", action="store_true", help="Enable live trading")
    parser.add_argument("--max-markets", type=int, default=12,
                        help="Max markets to track (default: 12)")
    args = parser.parse_args()

    if args.live and not config.LIVE_TRADING_ENABLED:
        print(f"{RED}Live trading is disabled in config.py.{RESET}")
        print(f"Set LIVE_TRADING_ENABLED = True to enable.")
        sys.exit(1)

    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    # Auto-detect 15m timeframe and momentum strategy for dedicated 15-minute series
    timeframe = args.timeframe
    strategy = args.strategy
    if "15M" in args.series.upper():
        if timeframe == "all":
            timeframe = "15m"
        if strategy == "both":
            strategy = "momentum"
            print(f"  {CYAN}Auto-selecting momentum strategy for 15m series{RESET}")

    bot = SpeedBot(
        series=args.series,
        strategy=strategy,
        live=args.live,
        max_markets=args.max_markets,
        timeframe=timeframe,
    )

    tf_labels = {"15m": "15-minute", "1h": "Hourly", "all": "All"}
    strat_labels = {"mm": "Market Maker", "snipe": "Sniper", "both": "MM + Sniper",
                    "momentum": "Momentum Scalper"}
    print(f"\n  {BOLD}Kalshi Speed Bot{RESET}")
    print(f"  Strategy: {MAGENTA}{strat_labels.get(strategy, strategy)}{RESET}")
    print(f"  Timeframe: {CYAN}{tf_labels.get(timeframe, timeframe)}{RESET}")
    print(f"  Mode: {'🔴 LIVE' if args.live else '🔵 Paper'}")
    print(f"  Series: {args.series}")
    print(f"  Max markets: {args.max_markets}")
    print()

    asyncio.run(bot.run())


if __name__ == "__main__":
    main()
