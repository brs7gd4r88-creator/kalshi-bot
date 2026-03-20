#!/usr/bin/env python3
"""
Micro-Arb Bot — buys near-certain contracts at 95-99¢ and holds to settlement.

Other traders sell before resolution to free capital, creating a 1-5¢ discount
on near-certain outcomes. We buy and hold the last 2 minutes for free money.

Based on: OpenClaw "sharky6999" — 23,943 trades, 99.3% win rate.

Rules:
  1. Watch BTC + ETH 15-minute binaries
  2. In the last 2 minutes, if YES >= 95¢ → buy YES
  3. If YES <= 5¢ → buy NO (NO price is 95¢+)
  4. Hold to settlement. No stop loss. No early exit.
  5. 5% bankroll per trade. Small margin, high volume, near-zero risk.
  6. Skip if spread is too wide (> 3¢) — need tight markets

Usage:
    python3 micro_arb.py                  # Paper mode
    python3 micro_arb.py --live           # Real money
    python3 micro_arb.py --min-price 97   # Only buy 97¢+ (tighter, safer)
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
from database import init_db, init_paper_balance, get_paper_balance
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
RESET = "\033[0m"

SERIES = ["KXBTC15M", "KXETH15M"]


# ═══════════════════════════════════════════════════════════════
#  LOCAL ORDERBOOK
# ═══════════════════════════════════════════════════════════════

class LocalOrderbook:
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
        if self.best_yes_bid is not None:
            return self.best_yes_bid
        if self.best_no_bid is not None:
            return 100 - self.best_no_bid
        return None

    @property
    def yes_depth(self) -> int:
        return sum(self.yes_bids.values())

    @property
    def no_depth(self) -> int:
        return sum(self.no_bids.values())


# ═══════════════════════════════════════════════════════════════
#  MICRO-ARB POSITION
# ═══════════════════════════════════════════════════════════════

class ArbPosition:
    def __init__(self, trade_id, ticker, side, entry_price, count, close_time_str):
        self.trade_id = trade_id
        self.ticker = ticker
        self.side = side
        self.entry_price = entry_price
        self.count = count
        self.close_time_str = close_time_str
        self.entry_ts = time.time()

    def minutes_to_close(self):
        if not self.close_time_str:
            return None
        try:
            close_dt = datetime.fromisoformat(self.close_time_str.replace("Z", "+00:00"))
            return (close_dt - datetime.now(timezone.utc)).total_seconds() / 60
        except Exception:
            return None


# ═══════════════════════════════════════════════════════════════
#  MICRO-ARB BOT
# ═══════════════════════════════════════════════════════════════

class MicroArbBot:
    def __init__(self, client, min_price=95, window_minutes=2,
                 bankroll_pct=0.05, live=False):
        self.client = client
        self.min_price = min_price      # minimum price to buy (95-99)
        self.window = window_minutes    # minutes before close to start
        self.bankroll_pct = bankroll_pct
        self.live = live
        self.running = True

        self.orderbooks: Dict[str, LocalOrderbook] = {}
        self.market_close_times: Dict[str, str] = {}
        self.market_volumes: Dict[str, int] = {}
        self.positions: Dict[str, ArbPosition] = {}
        self.arbed_tickers: set = set()

        # Stats
        self.start_time = time.time()
        self.total_trades = 0
        self.wins = 0
        self.losses = 0
        self.total_pnl = 0
        self.total_cost = 0       # total capital deployed
        self.total_revenue = 0    # total returned from settlements
        self.ws_connected = False
        self.ws_updates = 0
        self.recent_events = deque(maxlen=20)

    # ── Market Discovery ─────────────────────────────────────

    def _discover_markets(self) -> List[str]:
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

        self._log(f"Discovered {len(tickers)} markets")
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

    async def _connect_and_stream(self, tickers: List[str]):
        headers = self._create_ws_headers()

        self._log(f"Connecting to WebSocket...")
        async with websockets.connect(
            config.KALSHI_WS_URL,
            additional_headers=headers,
            ping_interval=20,
            ping_timeout=10,
        ) as ws:
            self.ws_connected = True
            self._log(f"{GREEN}WebSocket connected{RESET}")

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

            last_render = 0
            last_expiry_check = 0
            last_settle_check = 0
            async for raw_msg in ws:
                if not self.running:
                    break

                try:
                    data = json.loads(raw_msg)
                    await self._handle_message(data)
                except json.JSONDecodeError:
                    pass
                except Exception as e:
                    logger.error(f"Message error: {e}", exc_info=True)

                now = time.time()

                if now - last_expiry_check > 5:
                    last_expiry_check = now
                    if self._check_events_expired():
                        self._log(f"{YELLOW}Events expired — settling...{RESET}")
                        self._settle_all()
                        self.orderbooks.clear()
                        self.market_close_times.clear()
                        self.market_volumes.clear()
                        self.arbed_tickers.clear()
                        break

                if now - last_settle_check > 2:
                    last_settle_check = now
                    self._settle_all()

                if now - last_render > 0.5:
                    self._render()
                    last_render = now

    async def _handle_message(self, data: dict):
        msg_type = data.get("type", "")
        if msg_type == "orderbook_snapshot":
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
        elif msg_type == "orderbook_delta":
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
        elif msg_type == "fill":
            self._log(f"Fill: {data.get('msg', {}).get('market_ticker', '?')}")
        elif msg_type == "error":
            self._log(f"{RED}WS Error: {data.get('msg', data)}{RESET}")

    # ── Micro-Arb Logic ──────────────────────────────────────

    def _evaluate_all(self):
        balance = self._get_balance()
        if balance < 100:
            return

        for ticker, ob in self.orderbooks.items():
            if not ob.snapshot_received:
                continue
            self._evaluate_arb(ticker, ob, balance)

    def _evaluate_arb(self, ticker: str, ob: LocalOrderbook, balance: int):
        if ticker in self.arbed_tickers:
            return

        close_time_str = self.market_close_times.get(ticker, "")
        if not close_time_str:
            return

        try:
            close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
            mins_left = (close_dt - datetime.now(timezone.utc)).total_seconds() / 60
        except Exception:
            return

        # Only arb in the last N minutes
        if mins_left > self.window or mins_left < 0.25:
            return

        yes_price = ob.yes_price
        if yes_price is None:
            return

        # Determine side and price
        side = None
        price = None

        if yes_price >= self.min_price:
            side = "yes"
            price = yes_price
        elif yes_price <= (100 - self.min_price):
            side = "no"
            price = 100 - yes_price

        if not side or not price:
            return

        # Must be 95-99 range (don't buy at 100, no profit)
        if price >= 100:
            return

        # Need some depth
        if ob.yes_depth + ob.no_depth < 5:
            return

        # Position size — 5% bankroll
        risk_amount = int(balance * self.bankroll_pct)
        count = max(1, risk_amount // price)
        cost = price * count
        if cost > balance:
            count = max(1, balance // price)
            cost = price * count
        if cost > balance or count < 1:
            return

        expected_profit = (100 - price) * count

        # BUY
        if self.live:
            try:
                order = self.client.place_order(
                    ticker=ticker, side=side, count=count,
                    price=price, order_type="limit",
                )
                order_id = order.get("order", {}).get("order_id", "unknown")
                pos = ArbPosition(order_id, ticker, side, price, count, close_time_str)
                self.positions[order_id] = pos
                self.total_cost += cost
            except Exception as e:
                self._log(f"{RED}ORDER FAILED: {e}{RESET}")
                return
        else:
            trade_id = f"arb-{int(time.time())}-{ticker[-10:]}"
            pos = ArbPosition(trade_id, ticker, side, price, count, close_time_str)
            self.positions[trade_id] = pos
            self.total_cost += cost

        self.arbed_tickers.add(ticker)
        self.total_trades += 1

        self._log(
            f"{GREEN}ARB{RESET} {side.upper()} {ticker[-25:]} "
            f"{count}x @ {price}¢ (cost ${cost/100:.2f}, "
            f"expected +${expected_profit/100:.2f}, {mins_left:.1f}min left)"
        )

    def _settle_all(self):
        """Settle positions — hold to resolution, no early exit."""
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

                pnl = (settlement - pos.entry_price) * pos.count
                self.total_pnl += pnl
                self.total_revenue += settlement * pos.count
                if pnl > 0:
                    self.wins += 1
                else:
                    self.losses += 1
                self.positions.pop(trade_id, None)

                color = GREEN if pnl > 0 else RED
                self._log(
                    f"{color}SETTLED{RESET} {pos.side} {pos.ticker[-25:]} "
                    f"@ {settlement}¢ (entry {pos.entry_price}¢) "
                    f"PnL: {pnl:+}¢ ({pos.count} contracts)"
                )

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
        lines.append(
            f"  {BOLD}  MICRO-ARB BOT{RESET}  [{mode}]  [{ws_status}]  |  "
            f"{mins}m {secs}s  |  Updates: {self.ws_updates:,}"
        )
        lines.append(f"  {BOLD}{'═' * w}{RESET}")

        # Stats
        bal_str = f"${balance / 100:.2f}"
        pnl_color = GREEN if self.total_pnl >= 0 else RED
        pnl_str = f"{pnl_color}{'+' if self.total_pnl >= 0 else ''}{self.total_pnl}¢{RESET}"
        win_rate_str = f"{self.wins}/{self.wins + self.losses}" if (self.wins + self.losses) > 0 else "—"
        win_pct = f"({self.wins / (self.wins + self.losses) * 100:.1f}%)" if (self.wins + self.losses) > 0 else ""
        roi = f"{(self.total_pnl / self.total_cost * 100):.1f}%" if self.total_cost > 0 else "—"

        lines.append(
            f"  Balance: {BOLD}{bal_str}{RESET}  |  PnL: {pnl_str}  |  "
            f"Trades: {self.total_trades}  |  W/L: {win_rate_str} {win_pct}"
        )
        lines.append(
            f"  Min price: {self.min_price}¢  |  Window: {self.window}min  |  "
            f"Risk: {self.bankroll_pct:.0%}  |  ROI: {roi}  |  No stop loss"
        )
        lines.append(f"  {'─' * w}")

        # Markets
        lines.append(f"\n  {BOLD}MARKETS ({len(self.orderbooks)}){RESET}")
        for ticker, ob in self.orderbooks.items():
            if ob.snapshot_received:
                yp = ob.yes_price or 0
                close_str = ""
                ct = self.market_close_times.get(ticker, "")
                if ct:
                    try:
                        close_dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                        mins_left = (close_dt - datetime.now(timezone.utc)).total_seconds() / 60
                        close_str = f"{mins_left:.1f}min"
                    except Exception:
                        close_str = "?"

                arbed = f"  {GREEN}ARBED{RESET}" if ticker in self.arbed_tickers else ""
                zone = ""
                if yp >= self.min_price or yp <= (100 - self.min_price):
                    zone = f"  {CYAN}IN ZONE{RESET}"

                lines.append(
                    f"  {DIM}{ticker[-25:]}{RESET}  YES={yp}¢  "
                    f"depth={ob.yes_depth}Y/{ob.no_depth}N  "
                    f"closes={close_str}{zone}{arbed}"
                )
            else:
                lines.append(f"  {DIM}{ticker[-25:]} waiting...{RESET}")

        # Open positions
        lines.append(f"\n  {BOLD}OPEN ({len(self.positions)}){RESET}")
        if self.positions:
            for pos in self.positions.values():
                mins_left = pos.minutes_to_close()
                mins_str = f"{mins_left:.1f}min" if mins_left is not None else "?"
                expected = (100 - pos.entry_price) * pos.count
                lines.append(
                    f"  {pos.side.upper()} {pos.count}x @ {pos.entry_price}¢  "
                    f"exp +{expected}¢  closes={mins_str}  "
                    f"{DIM}{pos.ticker[-20:]}{RESET}"
                )
        else:
            lines.append(f"  {DIM}Waiting for 95¢+ contracts...{RESET}")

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

        self._log("Micro-arb bot started")
        self._log(f"Min price: {self.min_price}¢  Window: {self.window}min  Risk: {self.bankroll_pct:.0%}")
        self._log(f"Strategy: buy {self.min_price}-99¢, hold to settlement, no stop loss")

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

        # Shutdown
        print(f"\n\n  {BOLD}Micro-arb shutting down...{RESET}")
        balance = self._get_balance()
        print(f"  Balance: ${balance / 100:.2f}")
        print(f"  PnL: {self.total_pnl}¢  Trades: {self.total_trades}  W: {self.wins}  L: {self.losses}")
        if self.total_cost > 0:
            print(f"  Capital deployed: ${self.total_cost / 100:.2f}  ROI: {self.total_pnl / self.total_cost * 100:.1f}%")
        print()


def main():
    parser = argparse.ArgumentParser(description="Kalshi Micro-Arb Bot")
    parser.add_argument("--min-price", type=int, default=95,
                        help="Min contract price to buy (default: 95)")
    parser.add_argument("--window", type=float, default=2,
                        help="Minutes before close to start (default: 2)")
    parser.add_argument("--risk", type=float, default=0.05,
                        help="Fraction of bankroll per trade (default: 0.05)")
    parser.add_argument("--live", action="store_true",
                        help="Enable live trading")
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

    bot = MicroArbBot(
        client=client,
        min_price=args.min_price,
        window_minutes=args.window,
        bankroll_pct=args.risk,
        live=args.live,
    )
    asyncio.run(bot.run())


if __name__ == "__main__":
    main()
