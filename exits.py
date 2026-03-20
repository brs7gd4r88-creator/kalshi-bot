#!/usr/bin/env python3
"""
exits.py — Position exit engine.

The missing piece: knowing when to get out.

Runs continuously alongside the bots, checking every open position
against a set of exit rules. When a rule triggers, it closes the
position immediately — paper or live.

Exit Rules:
    1. Take Profit    — lock in gains when you're up by X cents
    2. Stop Loss      — cut losses when you're down by X cents
    3. Trailing Stop   — ride winners up, exit when they reverse by X cents
    4. Time Exit       — close positions approaching market expiry
    5. Stale Exit      — close positions that haven't moved in X minutes

Usage:
    python3 exits.py                        # Run exit manager (paper mode)
    python3 exits.py --live                 # Run with live trading
    python3 exits.py --take-profit 8        # Take profit at 8¢ gain
    python3 exits.py --stop-loss 12         # Stop loss at 12¢ loss
    python3 exits.py --trail 5              # Trailing stop of 5¢
    python3 exits.py --check-once           # Run one check and exit (for cron)
"""

import argparse
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

import config
from client import KalshiClient
from database import (
    init_db, init_paper_balance, get_paper_balance,
    get_paper_trades, close_paper_trade, update_paper_balance,
)
from parsing import parse_market

# ── Logging ───────────────────────────────────────────────────
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, "INFO"),
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    handlers=[
        logging.FileHandler(config.LOG_FILE, mode="a"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("exits")

# ── ANSI ──────────────────────────────────────────────────────
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"
RESET = "\033[0m"


@dataclass
class ExitDecision:
    """Why we're closing a position."""
    trade_id: int
    ticker: str
    rule: str           # "take_profit", "stop_loss", "trailing_stop", "time_exit", "stale"
    entry_price: int
    current_price: int
    pnl_cents: int
    reason: str


class PositionManager:
    """
    Monitors all open positions and closes them when exit rules trigger.

    This is the piece that turns "the bot can get in" into "the bot can
    actually make money." Even a 3-5¢ profit per trade adds up fast when
    you're making 50+ trades a day.
    """

    def __init__(self, client: KalshiClient,
                 take_profit: int = 8,
                 stop_loss: int = 15,
                 trailing_stop: int = 5,
                 time_exit_minutes: int = 10,
                 stale_minutes: int = 30,
                 live: bool = False):
        """
        Args:
            take_profit:  Close when UP by this many cents per contract
            stop_loss:    Close when DOWN by this many cents per contract
            trailing_stop: After reaching peak, close if it drops this many cents
            time_exit_minutes: Close positions this many minutes before market expiry
            stale_minutes: Close positions with no price movement for this long
            live: If True, executes real trades
        """
        self.client = client
        self.take_profit = take_profit
        self.stop_loss = stop_loss
        self.trailing_stop = trailing_stop
        self.time_exit_minutes = time_exit_minutes
        self.stale_minutes = stale_minutes
        self.live = live

        # Track high-water marks for trailing stops
        # trade_id -> highest unrealized PnL seen
        self._high_water: Dict[int, int] = {}

        # Track last known price for staleness detection
        # trade_id -> (price, timestamp)
        self._last_price: Dict[int, tuple] = {}

        # Stats
        self.exits_today = 0
        self.pnl_today = 0

    def check_all_positions(self) -> List[ExitDecision]:
        """
        Check every open position against all exit rules.
        Returns list of exit decisions that were executed.
        """
        open_trades = get_paper_trades(status="open")
        if not open_trades:
            return []

        exits = []

        for trade in open_trades:
            decision = self._evaluate_position(trade)
            if decision:
                success = self._execute_exit(decision, trade)
                if success:
                    exits.append(decision)

        return exits

    def _evaluate_position(self, trade: dict) -> Optional[ExitDecision]:
        """
        Run all exit rules on a single position.
        Returns an ExitDecision if any rule triggers, None otherwise.

        Rules are checked in priority order:
        1. Stop loss (protect capital)
        2. Take profit (lock in gains)
        3. Trailing stop (ride winners, cut on reversal)
        4. Time exit (don't hold into expiry uncertainty)
        5. Stale exit (free up capital from dead positions)
        """
        ticker = trade["ticker"]
        trade_id = trade["id"]
        entry_price = trade["price"]
        side = trade["side"]
        count = trade["count"]

        # Get current market price
        current_price = self._get_current_price(ticker, side)
        if current_price is None:
            # Can't get price — might be settled. Check if market is closed.
            return self._check_market_settled(trade)

        # Calculate unrealized PnL per contract
        if side == "yes":
            pnl_per = current_price - entry_price
        else:
            # For NO: we paid (100 - entry) effectively, current value is (100 - current)
            # Actually: we paid entry_price for NO. If current NO bid is current_price,
            # our PnL per contract = current_price - entry_price
            pnl_per = current_price - entry_price

        total_pnl = pnl_per * count

        # Update staleness tracking
        prev = self._last_price.get(trade_id)
        if prev is None or prev[0] != current_price:
            self._last_price[trade_id] = (current_price, time.time())

        # ── Rule 1: Stop Loss ──
        if pnl_per <= -self.stop_loss:
            return ExitDecision(
                trade_id=trade_id, ticker=ticker, rule="stop_loss",
                entry_price=entry_price, current_price=current_price,
                pnl_cents=total_pnl,
                reason=f"Stop loss hit: down {abs(pnl_per)}¢/contract (limit: {self.stop_loss}¢)",
            )

        # ── Rule 2: Take Profit ──
        if pnl_per >= self.take_profit:
            return ExitDecision(
                trade_id=trade_id, ticker=ticker, rule="take_profit",
                entry_price=entry_price, current_price=current_price,
                pnl_cents=total_pnl,
                reason=f"Take profit: up {pnl_per}¢/contract (target: {self.take_profit}¢)",
            )

        # ── Rule 3: Trailing Stop ──
        # Track the best PnL we've seen for this position
        prev_high = self._high_water.get(trade_id, pnl_per)
        if pnl_per > prev_high:
            self._high_water[trade_id] = pnl_per
            prev_high = pnl_per

        # Only activate trailing stop once we're in profit
        if prev_high > 0 and (prev_high - pnl_per) >= self.trailing_stop:
            return ExitDecision(
                trade_id=trade_id, ticker=ticker, rule="trailing_stop",
                entry_price=entry_price, current_price=current_price,
                pnl_cents=total_pnl,
                reason=f"Trailing stop: peak was +{prev_high}¢, now +{pnl_per}¢ (trail: {self.trailing_stop}¢)",
            )

        # ── Rule 4: Time Exit ──
        close_time_str = trade.get("close_time") or self._get_market_close_time(ticker)
        if close_time_str:
            try:
                # Parse ISO timestamp
                if "T" in str(close_time_str):
                    close_ts = datetime.fromisoformat(
                        close_time_str.replace("Z", "+00:00")
                    ).timestamp()
                else:
                    close_ts = float(close_time_str)

                minutes_left = (close_ts - time.time()) / 60
                if 0 < minutes_left <= self.time_exit_minutes:
                    return ExitDecision(
                        trade_id=trade_id, ticker=ticker, rule="time_exit",
                        entry_price=entry_price, current_price=current_price,
                        pnl_cents=total_pnl,
                        reason=f"Time exit: {minutes_left:.0f}min to expiry (limit: {self.time_exit_minutes}min), PnL: {pnl_per:+d}¢",
                    )
            except (ValueError, TypeError):
                pass

        # ── Rule 5: Stale Exit ──
        last_change = self._last_price.get(trade_id)
        if last_change:
            minutes_stale = (time.time() - last_change[1]) / 60
            if minutes_stale >= self.stale_minutes:
                return ExitDecision(
                    trade_id=trade_id, ticker=ticker, rule="stale",
                    entry_price=entry_price, current_price=current_price,
                    pnl_cents=total_pnl,
                    reason=f"Stale: no price movement for {minutes_stale:.0f}min, PnL: {pnl_per:+d}¢",
                )

        return None

    def _check_market_settled(self, trade: dict) -> Optional[ExitDecision]:
        """Check if a market has settled/resolved."""
        try:
            # Try to get market info
            data = self.client.get(f"/markets/{trade['ticker']}")
            status = data.get("market", {}).get("status", "")
            result = data.get("market", {}).get("result", "")

            if status in ("settled", "closed", "finalized"):
                # Market resolved
                if result == "yes":
                    settle_price = 100  # YES paid out
                elif result == "no":
                    settle_price = 0    # NO paid out (YES worth 0)
                else:
                    settle_price = trade["price"]  # unknown, use entry

                if trade["side"] == "yes":
                    pnl_per = settle_price - trade["price"]
                else:
                    pnl_per = (100 - settle_price) - (100 - trade["price"])

                return ExitDecision(
                    trade_id=trade["id"], ticker=trade["ticker"],
                    rule="settlement",
                    entry_price=trade["price"], current_price=settle_price,
                    pnl_cents=pnl_per * trade["count"],
                    reason=f"Market settled: result={result}, PnL: {pnl_per:+d}¢/contract",
                )
        except Exception:
            pass

        return None

    def _execute_exit(self, decision: ExitDecision, trade: dict) -> bool:
        """Close the position — paper or live."""
        if self.live and config.LIVE_TRADING_ENABLED:
            return self._execute_live_exit(decision, trade)
        else:
            return self._execute_paper_exit(decision, trade)

    def _execute_paper_exit(self, decision: ExitDecision, trade: dict) -> bool:
        """Close a paper position."""
        try:
            # close_paper_trade now handles the balance credit internally
            pnl = close_paper_trade(
                decision.trade_id,
                decision.current_price,
                reason=f"Exit [{decision.rule}] trade #{decision.trade_id} @ {decision.current_price}¢",
            )

            self.exits_today += 1
            self.pnl_today += decision.pnl_cents

            # Clean up tracking
            self._high_water.pop(decision.trade_id, None)
            self._last_price.pop(decision.trade_id, None)

            pnl_color = GREEN if decision.pnl_cents >= 0 else RED
            logger.info(
                f"EXIT [{decision.rule}] #{decision.trade_id} {trade['ticker'][:30]} "
                f"{trade['side']} {trade['count']}x: {decision.entry_price}¢ → "
                f"{decision.current_price}¢ = {pnl_color}{'+' if decision.pnl_cents >= 0 else ''}"
                f"${decision.pnl_cents / 100:.2f}{RESET}"
            )
            return True

        except Exception as e:
            logger.error(f"Paper exit failed for trade #{decision.trade_id}: {e}")
            return False

    def _execute_live_exit(self, decision: ExitDecision, trade: dict) -> bool:
        """Close a real position via API."""
        try:
            # Place a market sell order (sell our YES or NO contracts)
            result = self.client.place_order(
                ticker=decision.ticker,
                side=trade["side"],
                type="limit",
                count=trade["count"],
                action="sell",
                yes_price=decision.current_price if trade["side"] == "yes" else None,
                no_price=decision.current_price if trade["side"] == "no" else None,
            )
            order_id = result.get("order", {}).get("order_id", "?")
            logger.info(
                f"LIVE EXIT [{decision.rule}] #{decision.trade_id} "
                f"{decision.ticker[:30]} → order {order_id}"
            )
            return True
        except Exception as e:
            logger.error(f"Live exit failed: {e}")
            return False

    def _get_current_price(self, ticker: str, side: str) -> Optional[int]:
        """Get current bid price for a side."""
        try:
            ob = self.client.get_market_orderbook(ticker, depth=1)
            levels = ob.get("yes" if side == "yes" else "no", [])
            if levels:
                # Best bid is the highest price = last element (sorted ascending)
                return max(lvl[0] for lvl in levels)
        except Exception as e:
            logger.debug(f"Can't get price for {ticker}: {e}")
        return None

    def _get_market_close_time(self, ticker: str) -> Optional[str]:
        """Get market close time from API."""
        try:
            data = self.client.get(f"/markets/{ticker}")
            return data.get("market", {}).get("close_time")
        except Exception:
            return None


# ═══════════════════════════════════════════════════════════════
#  EXIT MONITOR — continuous loop with display
# ═══════════════════════════════════════════════════════════════

class ExitMonitor:
    """Runs the position manager in a loop with a clean display."""

    def __init__(self, manager: PositionManager, interval: int = 15):
        self.manager = manager
        self.interval = interval
        self.running = True
        self.check_count = 0
        self.total_exits = 0
        self.total_pnl = 0
        self.recent_exits: List[ExitDecision] = []
        self.start_time = time.time()

    def run(self):
        signal.signal(signal.SIGINT, lambda *_: setattr(self, 'running', False))

        while self.running:
            self.check_count += 1
            exits = self.manager.check_all_positions()

            for ex in exits:
                self.total_exits += 1
                self.total_pnl += ex.pnl_cents
                self.recent_exits.append(ex)
                if len(self.recent_exits) > 20:
                    self.recent_exits = self.recent_exits[-20:]

            self._render(exits)

            for _ in range(self.interval):
                if not self.running:
                    break
                time.sleep(1)

        self._print_summary()

    def _render(self, latest_exits: List[ExitDecision]):
        """Draw the exit monitor display."""
        open_trades = get_paper_trades(status="open")
        balance = get_paper_balance()
        runtime = int(time.time() - self.start_time)
        mins, secs = divmod(runtime, 60)

        mode_label = f"{RED}LIVE{RESET}" if self.manager.live else f"{CYAN}PAPER{RESET}"
        pnl_color = GREEN if self.total_pnl >= 0 else RED

        lines = []
        lines.append("\033[2J\033[H")
        lines.append(f"  {BOLD}{'═' * 80}{RESET}")
        lines.append(
            f"  {BOLD}  EXIT MANAGER{RESET}  [{mode_label}] │ "
            f"Runtime: {mins}m {secs:02d}s │ Checks: {self.check_count}"
        )
        lines.append(f"  {BOLD}{'═' * 80}{RESET}")
        lines.append(
            f"  Balance: {BOLD}${balance / 100:.2f}{RESET}  │  "
            f"Open: {len(open_trades)}  │  "
            f"Exits today: {self.total_exits}  │  "
            f"PnL: {pnl_color}${self.total_pnl / 100:.2f}{RESET}"
        )
        lines.append(f"  {'─' * 80}")

        # Rules
        lines.append(
            f"\n  {BOLD}RULES{RESET}: "
            f"TP={GREEN}+{self.manager.take_profit}¢{RESET}  "
            f"SL={RED}-{self.manager.stop_loss}¢{RESET}  "
            f"Trail={YELLOW}{self.manager.trailing_stop}¢{RESET}  "
            f"Time={self.manager.time_exit_minutes}min  "
            f"Stale={self.manager.stale_minutes}min"
        )

        # Open positions with current PnL
        lines.append(f"\n  {BOLD}OPEN POSITIONS{RESET} ({len(open_trades)})")
        if open_trades:
            lines.append(
                f"  {'ID':>5s}  {'SIDE':>4s} {'ENTRY':>6s} {'NOW':>6s} "
                f"{'PNL':>7s} {'HWM':>5s}  TICKER"
            )
            lines.append(f"  {'─' * 80}")

            for t in open_trades[:15]:
                side_c = GREEN + "YES" if t["side"] == "yes" else RED + "NO "
                # Show high water mark if we have one
                hwm = self.manager._high_water.get(t["id"])
                hwm_str = f"+{hwm}¢" if hwm and hwm > 0 else "—"

                # We don't re-fetch prices here (too slow), just show entry
                lines.append(
                    f"  {t['id']:>5d}  {side_c}{RESET} {t['price']:>5d}¢ "
                    f"{'—':>6s} {'—':>7s} {hwm_str:>5s}  {t['ticker'][:35]}"
                )

            if len(open_trades) > 15:
                lines.append(f"  {DIM}  ...and {len(open_trades) - 15} more{RESET}")

        # Recent exits
        lines.append(f"\n  {BOLD}RECENT EXITS{RESET}")
        if self.recent_exits:
            for ex in self.recent_exits[-8:]:
                pnl_c = GREEN if ex.pnl_cents >= 0 else RED
                pnl_str = f"{'+' if ex.pnl_cents >= 0 else ''}${ex.pnl_cents / 100:.2f}"
                rule_colors = {
                    "take_profit": GREEN, "stop_loss": RED,
                    "trailing_stop": YELLOW, "time_exit": CYAN,
                    "stale": DIM, "settlement": MAGENTA,
                }
                rc = rule_colors.get(ex.rule, "")
                lines.append(
                    f"  {rc}{ex.rule:<15s}{RESET} #{ex.trade_id:<5d} "
                    f"{ex.entry_price}¢→{ex.current_price}¢  "
                    f"{pnl_c}{pnl_str:>8s}{RESET}  {ex.ticker[:30]}"
                )
                lines.append(f"  {DIM}  {ex.reason}{RESET}")
        else:
            lines.append(f"  {DIM}No exits yet — monitoring...{RESET}")

        lines.append(f"\n  {DIM}Checking every {self.interval}s │ Press Ctrl+C to stop{RESET}")
        print("\n".join(lines))

    def _print_summary(self):
        pnl_color = GREEN if self.total_pnl >= 0 else RED
        print(f"\n{BOLD}Exit Manager Summary{RESET}")
        print(f"  Checks run: {self.check_count}")
        print(f"  Positions closed: {self.total_exits}")
        print(f"  Total PnL: {pnl_color}${self.total_pnl / 100:.2f}{RESET}")
        balance = get_paper_balance()
        print(f"  Final balance: ${balance / 100:.2f}\n")


# ═══════════════════════════════════════════════════════════════
#  CLI
# ═══════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="Kalshi Exit Manager — knows when to get out",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python3 exits.py                            # Default rules, paper mode
    python3 exits.py --take-profit 5            # Take profit at 5¢ (aggressive)
    python3 exits.py --take-profit 15           # Take profit at 15¢ (patient)
    python3 exits.py --stop-loss 8              # Tight stop loss
    python3 exits.py --trail 3                  # Tight trailing stop
    python3 exits.py --interval 5               # Check every 5 seconds
    python3 exits.py --check-once               # Run once and exit (for cron)

Default rules:
    Take Profit:    +8¢ per contract
    Stop Loss:      -15¢ per contract
    Trailing Stop:  5¢ from peak (only after reaching profit)
    Time Exit:      10 minutes before market expiry
    Stale Exit:     30 minutes with no price movement
        """,
    )
    parser.add_argument("--take-profit", type=int, default=None,
                        help="Take profit threshold in cents (default: 8, or 5 with --preset 15m)")
    parser.add_argument("--stop-loss", type=int, default=None,
                        help="Stop loss threshold in cents (default: 15, or 10 with --preset 15m)")
    parser.add_argument("--trail", type=int, default=None,
                        help="Trailing stop in cents (default: 5, or 3 with --preset 15m)")
    parser.add_argument("--time-exit", type=int, default=None,
                        help="Minutes before expiry to exit (default: 10, or 3 with --preset 15m)")
    parser.add_argument("--stale", type=int, default=None,
                        help="Minutes of no movement before exit (default: 30, or 5 with --preset 15m)")
    parser.add_argument("--interval", type=int, default=None,
                        help="Seconds between checks (default: 15, or 5 with --preset 15m)")
    parser.add_argument("--preset", choices=["default", "15m"],
                        help="Use a preset config: '15m' for tight 15-minute market rules")
    parser.add_argument("--live", action="store_true",
                        help="Enable live trading exits")
    parser.add_argument("--check-once", action="store_true",
                        help="Run one check and exit")
    args = parser.parse_args()

    # Apply preset defaults, then let explicit flags override
    if args.preset == "15m":
        defaults = {"take_profit": 5, "stop_loss": 10, "trail": 3,
                     "time_exit": 3, "stale": 5, "interval": 5}
    else:
        defaults = {"take_profit": 8, "stop_loss": 15, "trail": 5,
                     "time_exit": 10, "stale": 30, "interval": 15}
    # Resolve each param: explicit flag > preset > default
    args.take_profit = args.take_profit if args.take_profit is not None else defaults["take_profit"]
    args.stop_loss = args.stop_loss if args.stop_loss is not None else defaults["stop_loss"]
    args.trail = args.trail if args.trail is not None else defaults["trail"]
    args.time_exit = args.time_exit if args.time_exit is not None else defaults["time_exit"]
    args.stale = args.stale if args.stale is not None else defaults["stale"]
    args.interval = args.interval if args.interval is not None else defaults["interval"]

    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    init_db()
    init_paper_balance()

    if args.live and not config.LIVE_TRADING_ENABLED:
        print(f"{RED}Live trading disabled in config.py{RESET}")
        sys.exit(1)

    client = KalshiClient()
    manager = PositionManager(
        client=client,
        take_profit=args.take_profit,
        stop_loss=args.stop_loss,
        trailing_stop=args.trail,
        time_exit_minutes=args.time_exit,
        stale_minutes=args.stale,
        live=args.live,
    )

    if args.check_once:
        # Single check mode
        exits = manager.check_all_positions()
        if exits:
            for ex in exits:
                pnl_c = GREEN if ex.pnl_cents >= 0 else RED
                print(f"  [{ex.rule}] #{ex.trade_id} {ex.ticker[:30]} → {pnl_c}${ex.pnl_cents/100:.2f}{RESET}")
                print(f"    {ex.reason}")
            print(f"\n  Closed {len(exits)} positions")
        else:
            print(f"  No exits triggered")
        balance = get_paper_balance()
        print(f"  Balance: ${balance / 100:.2f}")
    else:
        # Continuous monitoring
        mode = "LIVE" if args.live else "PAPER"
        print(f"\n  {BOLD}Kalshi Exit Manager{RESET} [{mode}]")
        print(f"  TP: +{args.take_profit}¢  SL: -{args.stop_loss}¢  "
              f"Trail: {args.trail}¢  Time: {args.time_exit}min  Stale: {args.stale}min")
        print(f"  Checking every {args.interval}s\n")

        monitor = ExitMonitor(manager, interval=args.interval)
        monitor.run()


if __name__ == "__main__":
    main()
