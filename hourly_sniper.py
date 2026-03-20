#!/usr/bin/env python3
"""
Hourly Sniper — snipes Bitcoin hourly range markets (KXBTCD).

Each hourly event has 10-15 strike prices. With 5 minutes left,
the ones far from current BTC price are near-certain. We buy
everything at 85%+ and hold to settlement.

Usage:
    python3 hourly_sniper.py                  # Paper mode
    python3 hourly_sniper.py --live           # Real money
    python3 hourly_sniper.py --threshold 90   # Only 90%+ certainty
    python3 hourly_sniper.py --window 3       # 3 minute window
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

CLEAR = "\033[2J\033[H"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"

SERIES = ["KXBTCD", "KXETHD"]  # BTC + ETH above/below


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
    def yes_ask(self) -> Optional[int]:
        if self.best_no_bid is not None:
            return 100 - self.best_no_bid
        return None

    @property
    def no_ask(self) -> Optional[int]:
        if self.best_yes_bid is not None:
            return 100 - self.best_yes_bid
        return None

    @property
    def midpoint(self) -> Optional[int]:
        bid = self.best_yes_bid
        ask = self.yes_ask
        if bid is not None and ask is not None:
            return (bid + ask) // 2
        if bid is not None:
            return bid
        if ask is not None:
            return ask
        return None

    @property
    def yes_depth(self) -> int:
        return sum(self.yes_bids.values())

    @property
    def no_depth(self) -> int:
        return sum(self.no_bids.values())


class SniperPosition:
    def __init__(self, trade_id, ticker, side, entry_price, count, close_time_str):
        self.trade_id = trade_id
        self.ticker = ticker
        self.side = side
        self.entry_price = entry_price
        self.count = count
        self.close_time_str = close_time_str
        self.stop_loss = 50  # fixed floor


class HourlySniperBot:
    def __init__(self, client, threshold=85, window_minutes=5,
                 bankroll_pct=0.05, live=False, max_markets=20):
        self.client = client
        self.threshold = threshold
        self.window = window_minutes
        self.bankroll_pct = bankroll_pct
        self.live = live
        self.max_markets = max_markets
        self.running = True

        self.orderbooks: Dict[str, LocalOrderbook] = {}
        self.market_close_times: Dict[str, str] = {}
        self.positions: Dict[str, SniperPosition] = {}
        self.sniped_tickers: set = set()
        self.max_positions = 5  # max simultaneous positions (BTC + ETH)

        # Stats
        self.start_time = time.time()
        self.snipes = 0
        self.wins = 0
        self.losses = 0
        self.total_pnl = 0
        self.ws_connected = False
        self.ws_updates = 0
        self.recent_events = deque(maxlen=30)

    def _discover_markets(self) -> List[str]:
        """Find soonest-closing events for BTC and ETH, get interesting markets."""
        tickers = []
        now = datetime.now(timezone.utc)

        for series in SERIES:
            try:
                data = self.client.get_events(
                    series_ticker=series, status="open",
                    with_nested_markets=True, limit=10,
                )
            except Exception as e:
                self._log(f"{RED}Discovery failed for {series}: {e}{RESET}")
                continue

            # Find the event closing soonest (within the next 2 hours)
            best_event = None
            best_close = None

            for event in data.get("events", []):
                markets = event.get("markets", [])
                if not markets:
                    continue
                close_time = markets[0].get("close_time", "") or markets[0].get("expected_expiration_time", "")
                if not close_time:
                    continue
                try:
                    close_dt = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
                    mins_left = (close_dt - now).total_seconds() / 60
                    if mins_left < 0:
                        continue
                    if mins_left <= 120:
                        if best_close is None or mins_left < best_close:
                            best_event = event
                            best_close = mins_left
                except Exception:
                    continue

            if not best_event:
                self._log(f"No {series} event closing within 2 hours")
                continue

            event_ticker = best_event.get("event_ticker", "?")
            self._log(f"Target: {event_ticker} ({best_close:.0f}min left, {len(best_event.get('markets', []))} strikes)")

            # Filter to markets with interesting prices (5-95¢)
            for raw in best_event.get("markets", []):
                market = parse_market(raw)
                ticker = market["ticker"]
                close_time = market.get("close_time", "")
                yes_price = market.get("yes_price", 0)

                if not close_time:
                    continue

                if yes_price < 5 or yes_price > 95:
                    continue

                tickers.append(ticker)
                self.market_close_times[ticker] = close_time

        # Cap at max_markets, prefer ones closest to 50¢ (most action)
        # Cap at max_markets total
        result = tickers[:self.max_markets]

        self._log(f"Tracking {len(result)} markets (of {len(tickers)} in 5-95¢ range)")
        return result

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
                        self._log(f"{YELLOW}Events expired — refreshing...{RESET}")
                        self._settle_all()
                        self.orderbooks.clear()
                        self.market_close_times.clear()
                        self.sniped_tickers.clear()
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

    def _evaluate_all(self):
        balance = self._get_balance()
        if balance < 100:
            return

        self._check_stops()

        for ticker, ob in self.orderbooks.items():
            if not ob.snapshot_received:
                continue
            self._evaluate_snipe(ticker, ob, balance)

    def _evaluate_snipe(self, ticker: str, ob: LocalOrderbook, balance: int):
        if ticker in self.sniped_tickers:
            return

        # Max simultaneous positions
        if len(self.positions) >= self.max_positions:
            return

        close_time_str = self.market_close_times.get(ticker, "")
        if not close_time_str:
            return

        try:
            close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
            mins_left = (close_dt - datetime.now(timezone.utc)).total_seconds() / 60
        except Exception:
            return

        if mins_left < 0.5:
            return

        # Use midpoint for decision (matches app display)
        mid = ob.midpoint
        if mid is None:
            return

        side = None
        price = None

        # KXBTCD markets have 4 outcomes (above YES/NO, below YES/NO)
        # Buy YES when YES midpoint is high (likely to happen)
        # Buy NO when YES midpoint is very low (unlikely to happen — short the dreamers)
        if mid >= self.threshold:
            side = "yes"
            price = ob.yes_ask or mid
        elif mid <= 10:
            # YES is nearly impossible — buy NO (the near-certain side)
            side = "no"
            price = ob.no_ask
            if price is None:
                return
        else:
            return

        if not price:
            return

        # Only buy between 80-90¢ — below 80 too risky, above 90 fees eat the profit
        if price > 90 or price < 80:
            return

        # Need some depth
        if ob.yes_depth + ob.no_depth < 5:
            return

        # Position size — per market (many markets, so keep it small)
        risk_amount = int(balance * self.bankroll_pct)
        count = max(1, risk_amount // price)
        cost = price * count
        if cost > balance:
            count = max(1, balance // price)
            cost = price * count
        if cost > balance or count < 1:
            return

        # SNIPE — buy then immediately place sell order at 93¢
        if self.live:
            try:
                # BUY
                order = self.client.place_order(
                    ticker=ticker, side=side, count=count,
                    price=price, order_type="limit",
                )
                order_id = order.get("order", {}).get("order_id", "unknown")
                pos = SniperPosition(order_id, ticker, side, price, count, close_time_str)
                self.positions[order_id] = pos

                # Immediately place SELL at 93¢ — sell the same side we bought
                try:
                    self.client.place_order(
                        ticker=ticker,
                        action="sell",
                        side=side,
                        count=count,
                        price=93,
                        order_type="limit",
                    )
                    self._log(f"{CYAN}SELL ORDER{RESET} {side.upper()} {ticker[-25:]} {count}x @ 93¢")
                except Exception as e:
                    self._log(f"{YELLOW}Sell order failed: {e}{RESET}")

            except Exception as e:
                self._log(f"{RED}ORDER FAILED: {e}{RESET}")
                return
        else:
            trade_id = f"h-{int(time.time())}-{ticker[-10:]}"
            pos = SniperPosition(trade_id, ticker, side, price, count, close_time_str)
            self.positions[trade_id] = pos

        self.sniped_tickers.add(ticker)
        self.snipes += 1

        expected = (100 - price) * count
        self._log(
            f"{GREEN}SNIPE{RESET} {side.upper()} {ticker[-30:]} "
            f"{count}x @ {price}¢ (exp +{expected}¢, {mins_left:.1f}min)"
        )

    def _check_stops(self):
        for trade_id, pos in list(self.positions.items()):
            ob = self.orderbooks.get(pos.ticker)
            if not ob or not ob.snapshot_received:
                continue

            current = ob.best_yes_bid if pos.side == "yes" else ob.best_no_bid
            if current is None:
                continue

            # Take profit at 93¢ — sell and free up capital for next strike
            if current >= 93:
                if self.live:
                    try:
                        sell_side = "no" if pos.side == "yes" else "yes"
                        self.client.place_order(
                            ticker=pos.ticker, side=sell_side,
                            count=pos.count, price=100 - current,
                            order_type="limit",
                        )
                    except Exception as e:
                        self._log(f"{RED}Sell failed: {e}{RESET}")
                        continue
                pnl = (current - pos.entry_price) * pos.count
                self.total_pnl += pnl
                self.wins += 1
                self.positions.pop(trade_id, None)
                self._log(f"{GREEN}SOLD 93¢{RESET} {pos.ticker[-25:]} +{pnl}¢")
                continue

            # Stop loss at 50¢ floor
            if current <= pos.stop_loss:
                if self.live:
                    try:
                        sell_side = "no" if pos.side == "yes" else "yes"
                        self.client.place_order(
                            ticker=pos.ticker, side=sell_side,
                            count=pos.count, price=100 - current,
                            order_type="limit",
                        )
                    except Exception as e:
                        self._log(f"{RED}Stop sell failed: {e}{RESET}")
                        continue
                pnl = (current - pos.entry_price) * pos.count
                self.total_pnl += pnl
                self.losses += 1
                self.positions.pop(trade_id, None)
                self._log(f"{RED}STOP{RESET} {pos.ticker[-25:]} @ {current}¢ {pnl}¢")

    def _settle_all(self):
        for trade_id, pos in list(self.positions.items()):
            try:
                close_dt = datetime.fromisoformat(pos.close_time_str.replace("Z", "+00:00"))
                if time.time() < close_dt.timestamp() + 30:
                    continue
            except Exception:
                continue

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
            if pnl > 0:
                self.wins += 1
            else:
                self.losses += 1
            self.positions.pop(trade_id, None)
            color = GREEN if pnl > 0 else RED
            self._log(f"{color}SETTLED{RESET} {pos.ticker[-25:]} @ {settlement}¢ PnL: {pnl:+}¢")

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
            f"  {BOLD}  HOURLY SNIPER{RESET}  [{mode}]  [{ws_status}]  |  "
            f"{mins}m {secs}s  |  Updates: {self.ws_updates:,}"
        )
        lines.append(f"  {BOLD}{'═' * w}{RESET}")

        bal_str = f"${balance / 100:.2f}"
        pnl_color = GREEN if self.total_pnl >= 0 else RED
        pnl_str = f"{pnl_color}{'+' if self.total_pnl >= 0 else ''}{self.total_pnl}¢{RESET}"
        wl = f"{self.wins}/{self.wins + self.losses}" if (self.wins + self.losses) > 0 else "—"
        lines.append(
            f"  Balance: {BOLD}{bal_str}{RESET}  |  PnL: {pnl_str}  |  "
            f"Snipes: {self.snipes}  |  W/L: {wl}"
        )
        lines.append(
            f"  Threshold: {self.threshold}%+  |  TP: 93¢  |  "
            f"Risk: {self.bankroll_pct:.0%}  |  Stop: 50¢  |  Max pos: {self.max_positions}"
        )
        lines.append(f"  {'─' * w}")

        # Markets in snipe zone
        in_zone = []
        watching = []
        for ticker, ob in self.orderbooks.items():
            if not ob.snapshot_received:
                continue
            ct = self.market_close_times.get(ticker, "")
            try:
                close_dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                mins_left = (close_dt - datetime.now(timezone.utc)).total_seconds() / 60
            except Exception:
                mins_left = 99

            mid = ob.midpoint or 0
            sniped = ticker in self.sniped_tickers

            if mins_left <= self.window:
                in_zone.append((ticker, mid, mins_left, sniped))
            else:
                watching.append((ticker, mid, mins_left, sniped))

        lines.append(f"\n  {BOLD}SNIPE ZONE ({len(in_zone)}){RESET}")
        if in_zone:
            for ticker, mid, ml, sniped in sorted(in_zone, key=lambda x: x[2]):
                mark = f"  {GREEN}SNIPED{RESET}" if sniped else ""
                zone = f"{GREEN}" if mid >= self.threshold else ""
                lines.append(
                    f"  {zone}{ticker[-30:]}{RESET}  mid={mid}¢  "
                    f"{ml:.1f}min{mark}"
                )
        else:
            lines.append(f"  {DIM}No markets in window yet...{RESET}")

        # Show a few watching markets
        lines.append(f"\n  {BOLD}WATCHING ({len(watching)}){RESET}")
        for ticker, mid, ml, sniped in sorted(watching, key=lambda x: x[2])[:6]:
            lines.append(f"  {DIM}{ticker[-30:]}  mid={mid}¢  {ml:.0f}min{RESET}")
        if len(watching) > 6:
            lines.append(f"  {DIM}...and {len(watching) - 6} more{RESET}")

        # Open positions
        lines.append(f"\n  {BOLD}OPEN ({len(self.positions)}){RESET}")
        if self.positions:
            for pos in sorted(self.positions.values(), key=lambda p: p.ticker):
                ob = self.orderbooks.get(pos.ticker)
                current = "?"
                if ob and ob.snapshot_received:
                    cp = ob.best_yes_bid if pos.side == "yes" else ob.best_no_bid
                    if cp is not None:
                        current = f"{cp}¢"
                expected = (100 - pos.entry_price) * pos.count
                lines.append(
                    f"  {pos.side.upper()} {pos.count}x @{pos.entry_price}¢ now={current} "
                    f"exp +{expected}¢  {DIM}{pos.ticker[-25:]}{RESET}"
                )
        else:
            lines.append(f"  {DIM}Waiting...{RESET}")

        # Log
        lines.append(f"\n  {BOLD}LOG{RESET}")
        for event in list(self.recent_events)[-10:]:
            lines.append(f"  {event}")

        lines.append(f"\n  {DIM}Press Ctrl+C to stop{RESET}")
        print(CLEAR + "\n".join(lines), flush=True)

    def _stop(self):
        self.running = False

    async def run(self):
        loop = asyncio.get_event_loop()
        for sig_name in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig_name, self._stop)

        self._log("Hourly sniper started")
        self._log(f"Threshold: {self.threshold}%  Window: {self.window}min  Risk: {self.bankroll_pct:.0%}")
        self._log(f"Series: {', '.join(SERIES)}")

        while self.running:
            tickers = self._discover_markets()
            if not tickers:
                self._log("No active markets — waiting 30s...")
                self._render()
                await asyncio.sleep(30)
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
        print(f"\n\n  {BOLD}Hourly sniper shutting down...{RESET}")
        balance = self._get_balance()
        print(f"  Balance: ${balance / 100:.2f}")
        print(f"  PnL: {self.total_pnl}¢  Snipes: {self.snipes}  W: {self.wins}  L: {self.losses}")
        print()


def main():
    parser = argparse.ArgumentParser(description="Kalshi Hourly BTC Sniper")
    parser.add_argument("--threshold", type=int, default=85,
                        help="Min certainty %% to snipe (default: 85)")
    parser.add_argument("--window", type=float, default=5,
                        help="Minutes before close to start (default: 5)")
    parser.add_argument("--risk", type=float, default=0.05,
                        help="Fraction of bankroll per market (default: 0.05)")
    parser.add_argument("--live", action="store_true",
                        help="Enable live trading")
    parser.add_argument("--max-markets", type=int, default=20,
                        help="Max markets to track (default: 20)")

    args = parser.parse_args()

    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(config.LOG_FILE)],
    )
    init_db()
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

    bot = HourlySniperBot(
        client=client,
        threshold=args.threshold,
        window_minutes=args.window,
        bankroll_pct=args.risk,
        live=args.live,
        max_markets=args.max_markets,
    )
    asyncio.run(bot.run())


if __name__ == "__main__":
    main()
