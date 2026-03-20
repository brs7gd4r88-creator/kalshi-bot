#!/usr/bin/env python3
"""
Autonomous bot — runs continuously, finds edges, trades them, shows you everything.

Usage:
    python3 auto.py                          # Run on all markets
    python3 auto.py --series KXBTCD          # Bitcoin only
    python3 auto.py --series KXBTCD --live   # Bitcoin, live trading enabled
    python3 auto.py --interval 30            # Scan every 30 seconds
    python3 auto.py --paper-balance 50000    # Start with $500 paper balance

The bot will:
  1. Continuously scan markets for edges
  2. Paper trade every edge it finds (unless --live is set)
  3. Show a live-updating dashboard in your terminal
  4. Log everything so you can review later
"""
import os
import sys
import time
import signal
import logging
import argparse
from datetime import datetime
from collections import deque

import config
from client import KalshiClient
from database import init_db, init_paper_balance, get_paper_balance, get_paper_trades
from edge_finder import EdgeFinder
from paper_trader import PaperTrader
from portfolio import PortfolioTracker

logger = logging.getLogger(__name__)

# ── Terminal helpers ────────────────────────────────────────

CLEAR = "\033[2J\033[H"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
WHITE = "\033[37m"
RESET = "\033[0m"
UP = "\033[A"


def color_pnl(value_cents):
    """Color a PnL value green/red."""
    if value_cents > 0:
        return f"{GREEN}+${value_cents / 100:.2f}{RESET}"
    elif value_cents < 0:
        return f"{RED}-${abs(value_cents) / 100:.2f}{RESET}"
    return f"${value_cents / 100:.2f}"


def color_score(score):
    """Color a score by strength."""
    if score >= 60:
        return f"{GREEN}{score}{RESET}"
    elif score >= 40:
        return f"{YELLOW}{score}{RESET}"
    return f"{DIM}{score}{RESET}"


def truncate(s, n):
    return s[:n - 1] + "…" if len(s) > n else s


# ── Dashboard ───────────────────────────────────────────────

class Dashboard:
    """Live-updating terminal dashboard."""

    def __init__(self, series=None, mode="paper"):
        self.series = series
        self.mode = mode
        self.scan_count = 0
        self.edges_found_total = 0
        self.trades_made = 0
        self.start_time = time.time()
        self.recent_edges = deque(maxlen=15)
        self.recent_trades = deque(maxlen=10)
        self.recent_logs = deque(maxlen=8)
        self.last_scan_edges = 0
        self.last_scan_time = None

    def log(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.recent_logs.append(f"{DIM}{ts}{RESET} {msg}")

    def add_edge(self, edge):
        self.edges_found_total += 1
        self.recent_edges.append(edge)

    def add_trade(self, trade_info):
        self.trades_made += 1
        self.recent_trades.append(trade_info)

    def render(self, paper_balance=0, open_positions=None, total_pnl=0):
        """Draw the full dashboard."""
        open_positions = open_positions or []
        runtime = time.time() - self.start_time
        mins = int(runtime // 60)
        secs = int(runtime % 60)

        lines = []
        w = 90  # dashboard width

        # Header
        lines.append("")
        lines.append(f"  {BOLD}{'═' * w}{RESET}")
        mode_label = f"{RED}LIVE{RESET}" if self.mode == "live" else f"{CYAN}PAPER{RESET}"
        series_label = f" │ {self.series}" if self.series else ""
        lines.append(f"  {BOLD}  KALSHI BOT{RESET}  [{mode_label}]{series_label}  │  Runtime: {mins}m {secs}s  │  Scans: {self.scan_count}")
        lines.append(f"  {BOLD}{'═' * w}{RESET}")

        # Stats bar
        balance_str = f"${paper_balance / 100:.2f}" if paper_balance else "$0.00"
        pnl_str = color_pnl(total_pnl)
        lines.append(f"  Balance: {BOLD}{balance_str}{RESET}  │  PnL: {pnl_str}  │  Edges found: {self.edges_found_total}  │  Trades: {self.trades_made}")
        lines.append(f"  {'─' * w}")

        # Recent edges
        lines.append(f"\n  {BOLD}EDGES DETECTED{RESET} (last scan: {self.last_scan_edges})")
        if self.recent_edges:
            lines.append(f"  {'TYPE':<12s} {'SCORE':>5s}  {'SIDE':>4s}  {'PRICE':>5s}  {'TICKER':<40s}  REASON")
            lines.append(f"  {'─' * w}")
            for edge in list(self.recent_edges)[-10:]:
                score_str = color_score(edge.score)
                side_str = f"{GREEN}YES{RESET}" if edge.side == "yes" else f"{RED}NO{RESET}"
                lines.append(
                    f"  {edge.edge_type:<12s} {score_str:>14s}  {side_str:>13s}  {edge.price:>4d}¢  "
                    f"{truncate(edge.ticker, 40):<40s}  {truncate(edge.reason, 50)}"
                )
        else:
            lines.append(f"  {DIM}No edges detected yet...{RESET}")

        # Open positions
        lines.append(f"\n  {BOLD}OPEN POSITIONS{RESET} ({len(open_positions)})")
        if open_positions:
            lines.append(f"  {'#':>4s}  {'TICKER':<40s} {'SIDE':>4s}  {'ENTRY':>5s}  {'NOW':>5s}  {'PNL':>10s}")
            lines.append(f"  {'─' * w}")
            for p in open_positions[:8]:
                side_str = f"{GREEN}YES{RESET}" if p.get("side") == "yes" else f"{RED}NO{RESET}"
                current = p.get("current_price")
                now_str = f"{current}¢" if current else "  ?  "
                upnl = p.get("unrealized_pnl_cents")
                pnl_str = color_pnl(upnl) if upnl is not None else "   ?   "
                lines.append(
                    f"  {p['id']:>4d}  {truncate(p['ticker'], 40):<40s} {side_str:>13s}  "
                    f"{p['entry_price']:>4d}¢  {now_str:>5s}  {pnl_str:>19s}"
                )
        else:
            lines.append(f"  {DIM}No open positions{RESET}")

        # Recent trades
        lines.append(f"\n  {BOLD}RECENT TRADES{RESET}")
        if self.recent_trades:
            for t in list(self.recent_trades)[-5:]:
                ts = t.get("time", "")
                action = t.get("action", "?")
                ticker = truncate(t.get("ticker", ""), 35)
                detail = t.get("detail", "")
                lines.append(f"  {DIM}{ts}{RESET}  {action:<6s}  {ticker:<35s}  {detail}")
        else:
            lines.append(f"  {DIM}No trades yet...{RESET}")

        # Activity log
        lines.append(f"\n  {BOLD}LOG{RESET}")
        for log_line in list(self.recent_logs)[-5:]:
            lines.append(f"  {log_line}")

        lines.append(f"\n  {DIM}Press Ctrl+C to stop{RESET}")

        # Print it all at once
        print(CLEAR + "\n".join(lines), flush=True)


# ── Autonomous Runner ───────────────────────────────────────

class AutoBot:
    """The autonomous trading loop."""

    def __init__(self, client, series=None, interval=45, live=False, min_score=35,
                 max_trades_per_cycle=5, timeframe="all"):
        self.client = client
        self.series = series
        self.interval = interval
        self.live = live
        self.min_score = min_score
        self.max_trades_per_cycle = max_trades_per_cycle
        self.timeframe = timeframe

        self.edge_finder = EdgeFinder(client)
        self.edge_finder.min_edge_score = min_score
        self.paper_trader = PaperTrader(client)
        self.portfolio = PortfolioTracker(client)

        mode = "live" if live else "paper"
        self.dashboard = Dashboard(series=series, mode=mode)
        self.running = True

        # Track what we've already traded to avoid duplicates
        self._traded_tickers = set()
        self._ticker_cooldowns = {}  # ticker -> timestamp when we can trade again

    def run(self):
        """Main loop — scan, find edges, trade, display. Forever."""
        signal.signal(signal.SIGINT, self._handle_stop)

        self.dashboard.log("Bot starting up...")
        self.dashboard.render(paper_balance=get_paper_balance())

        while self.running:
            try:
                self._cycle()
            except Exception as e:
                self.dashboard.log(f"{RED}Error: {e}{RESET}")
                logger.error(f"Cycle error: {e}", exc_info=True)

            # Render dashboard
            self._render()

            # Wait
            for _ in range(self.interval):
                if not self.running:
                    break
                time.sleep(1)

    def _cycle(self):
        """One scan-detect-trade cycle."""
        self.dashboard.scan_count += 1
        self.dashboard.last_scan_time = time.time()
        self.dashboard.log(f"Scanning{'  [' + self.series + ']' if self.series else ''}...")

        # Find edges
        edges = self.edge_finder.scan_for_edges(series_ticker=self.series, timeframe=self.timeframe)
        self.dashboard.last_scan_edges = len(edges)

        if edges:
            self.dashboard.log(f"Found {BOLD}{len(edges)}{RESET} edges")

        trades_this_cycle = 0
        for edge in edges:
            self.dashboard.add_edge(edge)

            # Check cooldown
            if edge.ticker in self._ticker_cooldowns:
                if time.time() < self._ticker_cooldowns[edge.ticker]:
                    continue

            # Limit trades per cycle to avoid overtrading
            if trades_this_cycle >= self.max_trades_per_cycle:
                self.dashboard.log(f"{DIM}Trade limit ({self.max_trades_per_cycle}/cycle) reached, saving rest for next scan{RESET}")
                break

            # Execute trade
            self._execute_edge(edge)
            trades_this_cycle += 1

    def _execute_edge(self, edge):
        """Paper trade (or live trade) an edge."""
        ticker = edge.ticker
        ts = datetime.now().strftime("%H:%M:%S")

        if self.live and config.LIVE_TRADING_ENABLED:
            # Live trading
            try:
                order = self.client.place_order(
                    ticker=ticker,
                    side=edge.side,
                    count=edge.count,
                    price=edge.price,
                    order_type="limit",
                )
                self.dashboard.add_trade({
                    "time": ts, "action": "BUY", "ticker": ticker,
                    "detail": f"{edge.count}x {edge.side.upper()} @ {edge.price}¢ [LIVE] score={edge.score}",
                })
                self.dashboard.log(f"{GREEN}LIVE ORDER: {edge.count}x {edge.side} {ticker} @ {edge.price}¢{RESET}")
            except Exception as e:
                self.dashboard.log(f"{RED}Order failed: {e}{RESET}")
        else:
            # Paper trade
            result = self.paper_trader.buy(
                ticker=ticker, side=edge.side,
                count=edge.count, price=edge.price,
                notes=f"[{edge.edge_type}] score={edge.score} — {edge.reason}",
            )
            if result:
                self.dashboard.add_trade({
                    "time": ts, "action": "PAPER", "ticker": ticker,
                    "detail": f"{edge.count}x {edge.side.upper()} @ {edge.price}¢ score={edge.score}",
                })
                self.dashboard.log(f"Paper trade: {edge.count}x {edge.side} {ticker} @ {edge.price}¢")

        # Set cooldown so we don't spam the same market
        self._ticker_cooldowns[ticker] = time.time() + 300  # 5 min cooldown

    def _render(self):
        """Update the dashboard display."""
        balance = get_paper_balance()
        positions = self.paper_trader.open_positions()

        closed = get_paper_trades(status="closed")
        total_pnl = sum(t.get("pnl", 0) or 0 for t in closed)

        self.dashboard.render(
            paper_balance=balance,
            open_positions=positions,
            total_pnl=total_pnl,
        )

    def _handle_stop(self, signum, frame):
        """Graceful shutdown on Ctrl+C."""
        self.running = False
        print(f"\n\n  {BOLD}Shutting down...{RESET}\n")

        # Print final summary
        summary = self.paper_trader.portfolio_summary()
        print(f"  Final Balance:  {summary['balance_dollars']}")
        print(f"  Total PnL:      {summary['total_pnl_dollars']}")
        print(f"  Trades Made:    {summary['closed_trades']} closed, {summary['open_trades']} open")
        print(f"  Win Rate:       {summary['win_rate']}")
        print(f"  Edges Found:    {self.dashboard.edges_found_total}")
        print(f"  Scans Run:      {self.dashboard.scan_count}")
        print()
        sys.exit(0)


# ── Entry Point ─────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Kalshi Auto Trading Bot")
    parser.add_argument("--series", type=str, default=None,
                        help="Series ticker to focus on (e.g., KXBTCD for Bitcoin)")
    parser.add_argument("--interval", type=int, default=45,
                        help="Seconds between scans (default: 45)")
    parser.add_argument("--live", action="store_true",
                        help="Enable live trading (requires LIVE_TRADING_ENABLED in config)")
    parser.add_argument("--min-score", type=int, default=35,
                        help="Minimum edge score to trade (default: 35)")
    parser.add_argument("--max-trades", type=int, default=5,
                        help="Max trades per scan cycle (default: 5)")
    parser.add_argument("--timeframe", choices=["15m", "1h", "all"], default="all",
                        help="Market timeframe: 15m (15-minute), 1h (hourly), all (default: all)")
    parser.add_argument("--paper-balance", type=int, default=None,
                        help="Override starting paper balance in cents")

    args = parser.parse_args()

    # Setup
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.WARNING,  # Keep terminal clean — only errors in console
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(config.LOG_FILE)],
    )
    init_db()

    if args.paper_balance:
        config.PAPER_STARTING_BALANCE = args.paper_balance
    init_paper_balance()

    client = KalshiClient()

    # Verify connection
    try:
        status = client.get_exchange_status()
        if not status.get("trading_active"):
            print("  Exchange is not active right now. Try again later.")
            return
    except Exception as e:
        print(f"  Failed to connect to Kalshi: {e}")
        return

    # Launch
    bot = AutoBot(
        client=client,
        series=args.series,
        interval=args.interval,
        live=args.live,
        min_score=args.min_score,
        max_trades_per_cycle=args.max_trades,
        timeframe=args.timeframe,
    )
    bot.run()


if __name__ == "__main__":
    main()
