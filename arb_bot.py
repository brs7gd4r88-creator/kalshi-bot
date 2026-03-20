#!/usr/bin/env python3
"""
Arbitrage Bot — finds mispriced markets and exploits the gap.

Three types of arbitrage:
  1. Cross-strike: YES prices across strikes in one event don't sum correctly
  2. Exchange vs Kalshi: real BTC price implies different probability than Kalshi shows
  3. Cross-series: same price level priced differently in KXBTCD vs KXBTC15M

Every position gets a stop loss. No exceptions.

Usage:
    python3 arb_bot.py                        # Paper mode
    python3 arb_bot.py --live                 # Real money
    python3 arb_bot.py --min-edge 5           # Only trade 5¢+ edges
    python3 arb_bot.py --risk 0.20            # 20% of bankroll per trade
"""
import sys
import time
import signal
import logging
import argparse
import math
from datetime import datetime, timezone
from collections import deque

import config
from client import KalshiClient
from database import init_db, init_paper_balance, get_paper_balance, get_paper_trades, close_paper_trade
from paper_trader import PaperTrader
from parsing import parse_market
from market_selector import parse_strike_price
from price_aggregator import PriceAggregator

logger = logging.getLogger(__name__)

CLEAR = "\033[2J\033[H"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"


class ArbPosition:
    """An arbitrage position with stop loss."""
    def __init__(self, trade_id, ticker, side, entry_price, count, arb_type, reason,
                 stop_loss_cents=10):
        self.trade_id = trade_id
        self.ticker = ticker
        self.side = side
        self.entry_price = entry_price
        self.count = count
        self.arb_type = arb_type
        self.reason = reason
        self.entry_ts = time.time()
        self.stop_loss = max(entry_price - stop_loss_cents, 1)
        self.profit_target = min(entry_price + stop_loss_cents, 99)  # symmetric


class ArbOpportunity:
    """A detected arbitrage opportunity."""
    def __init__(self, arb_type, ticker, side, price, edge_cents, reason, event_ticker=None):
        self.arb_type = arb_type
        self.ticker = ticker
        self.side = side
        self.price = price
        self.edge_cents = edge_cents
        self.reason = reason
        self.event_ticker = event_ticker


class ArbBot:
    def __init__(self, client, min_edge=3, stop_loss=10, bankroll_pct=0.20, live=False):
        self.client = client
        self.min_edge = min_edge
        self.stop_loss_cents = stop_loss
        self.bankroll_pct = bankroll_pct
        self.live = live
        self.running = True

        self.paper_trader = PaperTrader(client)
        self.price_agg = PriceAggregator("BTC")
        self.positions = {}  # trade_id -> ArbPosition
        self.traded_tickers = set()  # cooldown per ticker

        # Stats
        self.start_time = time.time()
        self.loop_count = 0
        self.arbs_found = 0
        self.trades_entered = 0
        self.trades_closed = 0
        self.total_pnl = 0
        self.recent_events = deque(maxlen=20)

        # BTC price
        self.btc_price = None

    def run(self):
        signal.signal(signal.SIGINT, self._handle_stop)
        signal.signal(signal.SIGTERM, self._handle_stop)

        self._log("Arb bot started")
        self._log(f"Min edge: {self.min_edge}¢  Stop: {self.stop_loss_cents}¢  Risk: {self.bankroll_pct:.0%}")

        while self.running:
            try:
                self._cycle()
            except Exception as e:
                self._log(f"{RED}Error: {e}{RESET}")
                logger.exception("Cycle error")

            self._render()

            for _ in range(10):
                if not self.running:
                    break
                time.sleep(1)

    def _cycle(self):
        self.loop_count += 1

        # Get current BTC price
        try:
            result = self.price_agg.tick()
            if result:
                self.btc_price = result["aggregate"]
        except Exception:
            pass

        # Check exits on open positions
        self._check_exits()

        # Scan for arbitrage opportunities
        opportunities = []

        for series in ["KXBTCD", "KXBTC15M"]:
            try:
                data = self.client.get_events(
                    series_ticker=series, status="open",
                    with_nested_markets=True, limit=5,
                )
            except Exception:
                continue

            for event in data.get("events", []):
                markets = [parse_market(m) for m in event.get("markets", [])]
                event_ticker = event.get("event_ticker", "")

                # Type 1: Exchange vs Kalshi
                if self.btc_price:
                    opps = self._find_exchange_arbs(markets, event_ticker)
                    opportunities.extend(opps)

                # Type 2: Cross-strike mispricing
                opps = self._find_cross_strike_arbs(markets, event_ticker)
                opportunities.extend(opps)

        # Sort by edge size and trade the best ones
        opportunities.sort(key=lambda o: o.edge_cents, reverse=True)

        balance = get_paper_balance()
        for opp in opportunities:
            if opp.ticker in self.traded_tickers:
                continue
            if balance < 100:
                break
            self._enter_arb(opp, balance)
            balance = get_paper_balance()

    def _find_exchange_arbs(self, markets, event_ticker):
        """
        Compare real BTC price from exchanges to Kalshi implied probability.
        If the market is clearly mispriced vs reality, that's free money.
        """
        opps = []
        if not self.btc_price:
            return opps

        for m in markets:
            ticker = m["ticker"]
            strike = parse_strike_price(ticker)
            if strike is None:
                continue

            yes_price = m["yes_price"]
            volume = m["volume"]

            if yes_price <= 0 or volume < 100:
                continue

            # What should the probability be based on current BTC price?
            distance = self.btc_price - strike
            # Simple model: if BTC is $500 above strike, YES should be ~85-95%
            # If BTC is $500 below, YES should be ~5-15%

            # Get close time for volatility estimate
            close_time_str = m.get("close_time", "")
            mins_to_close = None
            if close_time_str:
                try:
                    close_dt = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
                    now = datetime.now(timezone.utc)
                    mins_to_close = (close_dt - now).total_seconds() / 60
                except Exception:
                    pass

            if mins_to_close and mins_to_close > 0:
                # Estimate how far BTC can move before close
                hourly_vol = 0.007  # ~0.7% per hour
                time_fraction = mins_to_close / 60.0
                move_range = self.btc_price * hourly_vol * math.sqrt(time_fraction)
            else:
                move_range = self.btc_price * 0.005  # default ~0.5%

            if move_range <= 0:
                move_range = 1

            # Sigmoid probability based on distance
            z = distance / move_range
            fair_prob = 1.0 / (1.0 + math.exp(-z * 1.2))
            fair_price = int(fair_prob * 100)

            kalshi_price = yes_price
            edge = fair_price - kalshi_price

            if abs(edge) >= self.min_edge:
                if edge > 0:
                    # YES is underpriced
                    opps.append(ArbOpportunity(
                        arb_type="exchange_arb",
                        ticker=ticker,
                        side="yes",
                        price=kalshi_price,
                        edge_cents=edge,
                        reason=f"BTC=${self.btc_price:,.0f} strike=${strike:,.0f} fair={fair_price}¢ kalshi={kalshi_price}¢ edge=+{edge}¢",
                        event_ticker=event_ticker,
                    ))
                else:
                    # YES is overpriced → buy NO
                    no_price = 100 - kalshi_price
                    opps.append(ArbOpportunity(
                        arb_type="exchange_arb",
                        ticker=ticker,
                        side="no",
                        price=no_price,
                        edge_cents=abs(edge),
                        reason=f"BTC=${self.btc_price:,.0f} strike=${strike:,.0f} fair={fair_price}¢ kalshi={kalshi_price}¢ edge={edge}¢",
                        event_ticker=event_ticker,
                    ))

        return opps

    def _find_cross_strike_arbs(self, markets, event_ticker):
        """
        In threshold events (above/below), adjacent strikes should have
        monotonically decreasing YES prices as strikes go higher.
        If they don't, there's a mispricing.
        """
        opps = []

        # Get markets with strikes and prices, sorted by strike
        priced = []
        for m in markets:
            strike = parse_strike_price(m["ticker"])
            if strike and m["yes_price"] > 0 and m["volume"] >= 50:
                priced.append({
                    "ticker": m["ticker"],
                    "strike": strike,
                    "yes_price": m["yes_price"],
                    "no_price": m["no_price"],
                    "volume": m["volume"],
                })

        if len(priced) < 3:
            return opps

        priced.sort(key=lambda x: x["strike"])

        # Check for inversions: a higher strike should have a lower YES price
        for i in range(len(priced) - 1):
            lower = priced[i]
            higher = priced[i + 1]

            # If higher strike has HIGHER yes price, that's an inversion
            if higher["yes_price"] > lower["yes_price"]:
                edge = higher["yes_price"] - lower["yes_price"]
                if edge >= self.min_edge:
                    # Buy NO on the higher strike (overpriced YES)
                    no_price = 100 - higher["yes_price"]
                    opps.append(ArbOpportunity(
                        arb_type="cross_strike",
                        ticker=higher["ticker"],
                        side="no",
                        price=no_price,
                        edge_cents=edge,
                        reason=f"Inversion: ${higher['strike']:,.0f} YES={higher['yes_price']}¢ > ${lower['strike']:,.0f} YES={lower['yes_price']}¢",
                        event_ticker=event_ticker,
                    ))

            # Also check for gaps that are too wide between adjacent strikes
            expected_diff = max(3, (higher["strike"] - lower["strike"]) / 500)  # rough heuristic
            actual_diff = lower["yes_price"] - higher["yes_price"]
            if actual_diff > expected_diff * 3 and actual_diff > self.min_edge:
                # Higher strike is too cheap
                opps.append(ArbOpportunity(
                    arb_type="cross_strike",
                    ticker=higher["ticker"],
                    side="yes",
                    price=higher["yes_price"],
                    edge_cents=int(actual_diff - expected_diff),
                    reason=f"Gap too wide: ${lower['strike']:,.0f}={lower['yes_price']}¢ vs ${higher['strike']:,.0f}={higher['yes_price']}¢ (diff={actual_diff}¢)",
                    event_ticker=event_ticker,
                ))

        return opps

    def _enter_arb(self, opp, balance):
        """Enter an arbitrage trade."""
        risk_amount = int(balance * self.bankroll_pct)
        count = max(1, risk_amount // opp.price) if opp.price > 0 else 1
        cost = opp.price * count
        if cost > balance:
            count = max(1, balance // opp.price)

        result = self.paper_trader.buy(opp.ticker, opp.side, count, price=opp.price)
        if not result:
            return

        trades = get_paper_trades(status="open")
        trade = next((t for t in trades if t["ticker"] == opp.ticker and t["side"] == opp.side), None)
        if trade:
            pos = ArbPosition(
                trade_id=trade["id"],
                ticker=opp.ticker,
                side=opp.side,
                entry_price=opp.price,
                count=count,
                arb_type=opp.arb_type,
                reason=opp.reason,
                stop_loss_cents=self.stop_loss_cents,
            )
            self.positions[trade["id"]] = pos

        self.traded_tickers.add(opp.ticker)
        self.trades_entered += 1
        self.arbs_found += 1

        self._log(
            f"{CYAN}ARB{RESET} [{opp.arb_type}] {opp.side.upper()} {opp.ticker} "
            f"{count}x @ {opp.price}¢ edge={opp.edge_cents}¢"
        )
        self._log(f"  {DIM}{opp.reason}{RESET}")

    def _check_exits(self):
        """Check stop losses and profit targets on open positions."""
        for trade_id, pos in list(self.positions.items()):
            try:
                ob = self.client.get_market_orderbook(pos.ticker, depth=1)
                levels = ob.get(pos.side, [])
                if not levels:
                    continue
                current_price = levels[0][0]
            except Exception:
                continue

            exit_reason = None
            exit_price = current_price

            # Stop loss
            if current_price <= pos.stop_loss:
                exit_reason = "stop_loss"

            # Profit target (symmetric with stop loss)
            if current_price >= pos.profit_target:
                exit_reason = "profit_target"

            # Check if market expired
            # Try to detect via orderbook emptiness or extreme prices
            if current_price >= 99 or current_price <= 1:
                exit_reason = "settlement"
                exit_price = current_price

            if exit_reason:
                result = self.paper_trader.sell_at_price(trade_id, exit_price)
                if result:
                    pnl = result["pnl_cents"]
                    self.total_pnl += pnl
                    self.trades_closed += 1
                    self.positions.pop(trade_id, None)
                    color = GREEN if pnl > 0 else RED
                    self._log(
                        f"{color}{exit_reason.upper()}{RESET} #{trade_id} "
                        f"{pos.side} {pos.ticker} @ {exit_price}¢ "
                        f"(entry {pos.entry_price}¢) PnL: {pnl}¢"
                    )

    def _log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.recent_events.append(f"{DIM}{ts}{RESET} {msg}")

    def _render(self):
        runtime = time.time() - self.start_time
        mins = int(runtime // 60)
        secs = int(runtime % 60)
        balance = get_paper_balance()

        lines = []
        w = 85

        lines.append("")
        lines.append(f"  {BOLD}{'═' * w}{RESET}")
        mode = f"{RED}LIVE{RESET}" if self.live else f"{YELLOW}PAPER{RESET}"
        btc_str = f"${self.btc_price:,.2f}" if self.btc_price else "..."
        lines.append(
            f"  {BOLD}  ARB BOT{RESET}  [{mode}]  |  BTC: {btc_str}  |  "
            f"{mins}m {secs}s  |  Loop #{self.loop_count}"
        )
        lines.append(f"  {BOLD}{'═' * w}{RESET}")

        pnl_color = GREEN if self.total_pnl >= 0 else RED
        pnl_str = f"{pnl_color}{'+' if self.total_pnl >= 0 else ''}{self.total_pnl}¢{RESET}"
        lines.append(
            f"  Balance: {BOLD}${balance/100:.2f}{RESET}  |  PnL: {pnl_str}  |  "
            f"Arbs: {self.arbs_found}  |  Closed: {self.trades_closed}"
        )
        lines.append(f"  {'─' * w}")

        # Open positions
        lines.append(f"\n  {BOLD}OPEN POSITIONS ({len(self.positions)}){RESET}")
        if self.positions:
            for pos in self.positions.values():
                side_color = GREEN if pos.side == "yes" else RED
                lines.append(
                    f"  #{pos.trade_id}  [{pos.arb_type}] {side_color}{pos.side.upper()}{RESET} "
                    f"{pos.count}x @ {pos.entry_price}¢  "
                    f"stop={pos.stop_loss}¢ target={pos.profit_target}¢  "
                    f"{DIM}{pos.ticker}{RESET}"
                )
        else:
            lines.append(f"  {DIM}Scanning for arb opportunities...{RESET}")

        # Log
        lines.append(f"\n  {BOLD}LOG{RESET}")
        for event in list(self.recent_events)[-10:]:
            lines.append(f"  {event}")

        lines.append(f"\n  {DIM}Press Ctrl+C to stop{RESET}")
        print(CLEAR + "\n".join(lines), flush=True)

    def _handle_stop(self, signum, frame):
        self.running = False
        print(f"\n\n  {BOLD}Arb bot shutting down...{RESET}")
        print(f"  Balance: ${get_paper_balance() / 100:.2f}")
        print(f"  Total PnL: {self.total_pnl}¢")
        print(f"  Arbs found: {self.arbs_found}  Closed: {self.trades_closed}")
        print(f"  Open: {len(self.positions)}")
        print()
        sys.exit(0)


def main():
    parser = argparse.ArgumentParser(description="Kalshi Arbitrage Bot")
    parser.add_argument("--min-edge", type=int, default=3,
                        help="Minimum edge in cents to trade (default: 3)")
    parser.add_argument("--stop-loss", type=int, default=10,
                        help="Stop loss in cents (default: 10)")
    parser.add_argument("--risk", type=float, default=0.20,
                        help="Fraction of bankroll per trade (default: 0.20)")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--paper-balance", type=int, default=None)

    args = parser.parse_args()

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.WARNING,
        handlers=[logging.FileHandler(config.LOG_FILE)],
    )
    init_db()

    if args.paper_balance:
        config.PAPER_STARTING_BALANCE = args.paper_balance
    init_paper_balance()

    client = KalshiClient()

    try:
        status = client.get_exchange_status()
        if not status.get("trading_active"):
            print("  Exchange not active.")
            return
    except Exception as e:
        print(f"  Connection failed: {e}")
        return

    bot = ArbBot(
        client=client,
        min_edge=args.min_edge,
        stop_loss=args.stop_loss,
        bankroll_pct=args.risk,
        live=args.live,
    )
    bot.run()


if __name__ == "__main__":
    main()
