"""
Hourly Bot — Main orchestrator for the 10-second ANALYZE → MANAGE → ENTER → SETTLE loop.

Capital velocity engine: take 30% profit, sell, immediately re-enter.
No waiting for market expiry.
"""
import os
import sys
import time
import signal
import logging
import argparse
from collections import deque
from datetime import datetime

import config
from client import KalshiClient
from database import init_db, init_paper_balance, get_paper_balance, get_paper_trades
from price_aggregator import PriceAggregator
from brti_aggregator import BRTIAggregator
from chart_analyzer import ChartAnalyzer
from predictor import BRTIPredictor
from feature_engine import FeatureEngine
from position_manager import PositionManager
from market_selector import MarketSelector
from paper_trader import PaperTrader

logger = logging.getLogger(__name__)

# ── Terminal Colors ──────────────────────────────────────────
CLEAR = "\033[2J\033[H"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"


class HourlyBot:
    """
    Main loop: every N seconds, analyze BTC price, manage existing positions,
    enter new ones when there's edge, and settle expired markets.
    """

    def __init__(self, client, interval=10, live=False, profit_target=None, stop_loss=None):
        self.client = client
        self.interval = interval
        self.live = live
        self.running = False

        # Override config if profit_target/stop_loss provided
        if profit_target is not None:
            config.HOURLY_PROFIT_TARGET = profit_target
        if stop_loss is not None:
            config.HOURLY_STOP_LOSS = stop_loss

        # Components
        self.price_agg = PriceAggregator("BTC")
        self.brti_agg = BRTIAggregator()  # feeds candle builder
        self.chart = ChartAnalyzer()
        self.feature_engine = FeatureEngine()
        self.predictor = BRTIPredictor()
        self.paper_trader = PaperTrader(client)
        self.pos_manager = PositionManager(self.paper_trader, client)
        self.market_selector = MarketSelector(client)

        # Stats
        self.start_time = None
        self.loop_count = 0
        self.trades_opened = 0
        self.trades_closed = 0
        self.total_profit = 0  # cents

        # State
        self.current_btc_price = None
        self.current_prediction = None
        self.current_chart = None

        # Dashboard log
        self.recent_events = deque(maxlen=20)

    def run(self):
        """Start the main loop. Runs until Ctrl+C."""
        signal.signal(signal.SIGINT, self._handle_stop)
        signal.signal(signal.SIGTERM, self._handle_stop)

        self.running = True
        self.start_time = time.time()

        # Sync positions from DB (in case of restart)
        try:
            synced = self.pos_manager.sync_from_db()
            if synced:
                self._log(f"Synced {synced} positions from DB")
        except Exception as e:
            self._log(f"Position sync failed: {e}")

        self._log("Bot started")

        while self.running:
            try:
                self._cycle()
            except Exception as e:
                self._log(f"Cycle error: {e}")
                logger.exception("Cycle error")

            self._render_dashboard()

            # Sleep in small increments so Ctrl+C is responsive
            for _ in range(self.interval):
                if not self.running:
                    break
                time.sleep(1)

    def _cycle(self):
        """One full ANALYZE → MANAGE → ENTER → SETTLE cycle."""
        self.loop_count += 1

        # === ANALYZE ===
        # 1. Get BTC price from exchanges
        try:
            price_data = self.price_agg.tick()
            if price_data:
                self.current_btc_price = price_data["aggregate"]
            else:
                self._log("Price tick failed — too few exchanges")
        except Exception as e:
            self._log(f"Price fetch error: {e}")
            logger.exception("Price fetch error")

        # 1b. Also feed BRTI aggregator (needed for candle building)
        try:
            self.brti_agg.tick()
        except Exception as e:
            logger.debug(f"BRTI tick error: {e}")

        # 2. Build candles + compute indicators
        try:
            features = self.feature_engine.compute_and_store()
            if features:
                non_none = sum(1 for v in features.values() if v is not None)
                logger.info(f"Features computed: {non_none}/{len(features)} available")
        except Exception as e:
            self._log(f"Feature engine error: {e}")
            logger.exception("Feature engine error")

        # 3. Get ML/heuristic prediction
        try:
            self.current_prediction = self.predictor.predict()
            if self.current_prediction:
                pred = self.current_prediction
                arrow = "▲" if pred["direction"] == "up" else "▼"
                self._log(
                    f"Prediction: {arrow} {pred['direction'].upper()} "
                    f"conf={pred['confidence']:.2f} ({pred['method']})"
                )
        except Exception as e:
            self._log(f"Prediction error: {e}")
            logger.exception("Prediction error")

        # 4. Get chart analysis
        try:
            self.current_chart = self.chart.analyze()
            if self.current_chart:
                c = self.current_chart
                logger.info(f"Chart: {c.trend} str={c.strength} bull={c.bullish_count} bear={c.bearish_count}")
        except Exception as e:
            self._log(f"Chart analysis error: {e}")
            logger.exception("Chart analysis error")

        # === MANAGE (before entering!) ===
        if self.pos_manager.get_open_count() > 0:
            model_direction = None
            model_confidence = 0
            if self.current_prediction:
                # Map direction to side for model_flip check
                model_direction = "yes" if self.current_prediction["direction"] == "up" else "no"
                model_confidence = self.current_prediction["confidence"]

            try:
                exits = self.pos_manager.check_exits(model_direction, model_confidence)
                if exits:
                    results = self.pos_manager.execute_exits(exits)
                    for r in results:
                        pnl = r["pnl_cents"]
                        self.trades_closed += 1
                        self.total_profit += pnl
                        color = GREEN if pnl > 0 else RED
                        sign = "+" if pnl > 0 else ""
                        self._log(
                            f"EXIT ({r['reason']}): #{r['trade_id']} "
                            f"{color}{sign}{pnl}c{RESET} bal={r['balance_after']}c"
                        )
            except Exception as e:
                self._log(f"Exit check error: {e}")
                logger.exception("Exit check error")

            # Settle expired markets
            try:
                settled = self.pos_manager.settle_expired()
                for r in settled:
                    pnl = r["pnl_cents"]
                    self.trades_closed += 1
                    self.total_profit += pnl
                    self._log(f"SETTLED: #{r['trade_id']} PnL={pnl}c")
            except Exception as e:
                self._log(f"Settlement error: {e}")
                logger.exception("Settlement error")

        # === ENTER ===
        try:
            self._try_enter()
        except Exception as e:
            self._log(f"Entry error: {e}")
            logger.exception("Entry error")

    def _try_enter(self):
        """Attempt to open a new position if conditions are met."""
        pred = self.current_prediction
        chart = self.current_chart

        # Skip if no prediction
        if not pred:
            return

        # Skip if confidence too low
        if pred["confidence"] < 0.55:
            logger.info(f"Skipping entry — confidence {pred['confidence']:.2f} < 0.55")
            return

        # Skip if chart doesn't confirm prediction direction
        if chart and not chart.confirms(pred["direction"]):
            logger.info(f"Skipping entry — chart doesn't confirm {pred['direction']}")
            return

        # Check available capital
        available = self.pos_manager.get_available_capital()
        if available < 500:  # $5 minimum
            self._log(f"Skipping entry — low capital: {available}c")
            return

        # Find tradeable markets
        if self.current_btc_price is None:
            logger.info("Skipping entry — no BTC price")
            return

        candidates = self.market_selector.find_tradeable_markets(
            config.HOURLY_SERIES,
            self.current_btc_price,
            pred["direction"],
        )

        if not candidates:
            return

        # Pick best market by edge + opportunity value
        best = self.market_selector.pick_best_market(
            candidates,
            pred["direction"],
            pred["probability"],
            current_price=self.current_btc_price,
        )

        if not best:
            logger.info("No market with sufficient edge")
            return

        # Size position based on edge
        edge = best["edge_cents"]
        if edge >= 10:
            base_count = 15
        elif edge >= 5:
            base_count = 10
        else:
            base_count = 5

        # Scale by confidence
        count = max(1, int(base_count * pred["confidence"]))

        # Cost check — don't exceed available balance
        cost = best["price"] * count
        if cost > available:
            count = max(1, available // best["price"])
            cost = best["price"] * count

        if cost > available or count < 1:
            self._log(f"Can't afford entry — need {cost}c, have {available}c")
            return

        # Open position
        edge_info = {
            "edge_cents": best["edge_cents"],
            "model_prob": best["model_prob"],
            "kalshi_implied": best["kalshi_implied"],
            "method": pred["method"],
            "confidence": pred["confidence"],
        }

        pos = self.pos_manager.open_position(
            ticker=best["ticker"],
            side=best["side"],
            count=count,
            price=best["price"],
            close_time=best["close_time"],
            edge_info=edge_info,
        )

        if pos:
            self.trades_opened += 1
            side_color = GREEN if best["side"] == "yes" else RED
            self._log(
                f"ENTER: {side_color}{best['side'].upper()}{RESET} "
                f"{best['ticker']} x{count} @{best['price']}c "
                f"edge={edge:.1f}c target={pos.profit_target}c stop={pos.stop_loss}c"
            )

    def _log(self, msg):
        """Append timestamped message to dashboard log."""
        ts = datetime.now().strftime("%H:%M:%S")
        self.recent_events.append(f"{DIM}{ts}{RESET} {msg}")
        logger.info(msg)

    def _render_dashboard(self):
        """Clear screen and draw live dashboard."""
        runtime = time.time() - self.start_time if self.start_time else 0
        hours = int(runtime // 3600)
        mins = int((runtime % 3600) // 60)
        secs = int(runtime % 60)
        runtime_str = f"{hours:02d}:{mins:02d}:{secs:02d}"

        mode = f"{RED}LIVE{RESET}" if self.live else f"{YELLOW}PAPER{RESET}"
        balance = get_paper_balance()

        # PnL coloring
        if self.total_profit > 0:
            pnl_str = f"{GREEN}+{self.total_profit}c (${self.total_profit/100:.2f}){RESET}"
        elif self.total_profit < 0:
            pnl_str = f"{RED}{self.total_profit}c (${self.total_profit/100:.2f}){RESET}"
        else:
            pnl_str = "0c ($0.00)"

        # Velocity
        velocity = 0.0
        if runtime > 0:
            velocity = self.trades_closed / (runtime / 3600)

        # BTC price
        btc_str = f"${self.current_btc_price:,.2f}" if self.current_btc_price else "---"

        # Build dashboard
        lines = []
        lines.append(CLEAR)
        lines.append(f"  {BOLD}HOURLY BTC BOT{RESET} [{mode}]  |  Runtime: {runtime_str}  |  Loop: #{self.loop_count}")
        lines.append(f"  {'─' * 70}")

        # Stats row
        lines.append(
            f"  BTC: {CYAN}{btc_str}{RESET}  |  "
            f"Balance: {balance}c (${balance/100:.2f})  |  "
            f"PnL: {pnl_str}"
        )
        lines.append(
            f"  Trades: {self.trades_opened} opened → {self.trades_closed} closed  |  "
            f"Velocity: {velocity:.1f} trades/hr"
        )
        lines.append(f"  {'─' * 70}")

        # Prediction
        if self.current_prediction:
            pred = self.current_prediction
            arrow = "▲" if pred["direction"] == "up" else "▼"
            dir_color = GREEN if pred["direction"] == "up" else RED
            lines.append(
                f"  Prediction: {dir_color}{arrow} {pred['direction'].upper()}{RESET}  "
                f"conf={pred['confidence']:.2f}  method={pred['method']}"
            )
            if pred.get("details"):
                lines.append(f"  {DIM}{pred['details']}{RESET}")
        else:
            lines.append(f"  Prediction: {DIM}waiting for data...{RESET}")

        # Chart
        if self.current_chart:
            c = self.current_chart
            signal_names = ", ".join(s.name for s in c.signals[:5]) if c.signals else "none"
            trend_color = GREEN if c.trend == "bullish" else (RED if c.trend == "bearish" else YELLOW)
            lines.append(
                f"  Chart: {trend_color}{c.trend}{RESET}  "
                f"str={c.strength:.0f}  signals: {signal_names}"
            )
        else:
            lines.append(f"  Chart: {DIM}waiting for data...{RESET}")

        lines.append(f"  {'─' * 70}")

        # Open positions
        positions = list(self.pos_manager.positions.values())
        if positions:
            lines.append(f"  {BOLD}Open Positions ({len(positions)}):{RESET}")
            lines.append(f"  {'#':>4}  {'Side':<5} {'Entry':>6} {'Target':>7} {'Stop':>6}  Ticker")
            for pos in positions:
                side_color = GREEN if pos.side == "yes" else RED
                lines.append(
                    f"  {pos.trade_id:>4}  {side_color}{pos.side.upper():<5}{RESET} "
                    f"{pos.entry_price:>5}c {pos.profit_target:>6}c {pos.stop_loss:>5}c  {pos.ticker}"
                )
        else:
            lines.append(f"  {DIM}No open positions{RESET}")

        lines.append(f"  {'─' * 70}")

        # Event log
        lines.append(f"  {BOLD}Log:{RESET}")
        recent = list(self.recent_events)[-8:]
        for event in recent:
            lines.append(f"  {event}")

        lines.append("")
        lines.append(f"  {DIM}Press Ctrl+C to stop{RESET}")

        print("\n".join(lines))

    def _handle_stop(self, signum, frame):
        """Graceful shutdown on Ctrl+C."""
        self.running = False
        runtime = time.time() - self.start_time if self.start_time else 0

        print(f"\n\n  {BOLD}Shutting down...{RESET}")
        print(f"  {'─' * 50}")
        print(f"  Runtime: {runtime:.0f}s  |  Loops: {self.loop_count}")
        print(f"  Trades: {self.trades_opened} opened, {self.trades_closed} closed")
        print(f"  Total PnL: {self.total_profit}c (${self.total_profit/100:.2f})")
        print(f"  Final balance: {get_paper_balance()}c")
        print(f"  Open positions: {self.pos_manager.get_open_count()}")
        print(f"  {'─' * 50}\n")

        sys.exit(0)


def main():
    parser = argparse.ArgumentParser(description="Hourly BTC Trading Bot")
    parser.add_argument(
        "--interval", type=int, default=config.HOURLY_LOOP_INTERVAL,
        help=f"Seconds between cycles (default: {config.HOURLY_LOOP_INTERVAL})",
    )
    parser.add_argument(
        "--live", action="store_true",
        help="Enable live trading (default: paper)",
    )
    parser.add_argument(
        "--profit-target", type=float, default=None,
        help=f"Profit target ratio (default: {config.HOURLY_PROFIT_TARGET})",
    )
    parser.add_argument(
        "--stop-loss", type=float, default=None,
        help=f"Stop loss ratio (default: {config.HOURLY_STOP_LOSS})",
    )
    parser.add_argument(
        "--paper-balance", type=int, default=None,
        help=f"Starting paper balance in cents (default: {config.PAPER_STARTING_BALANCE})",
    )
    args = parser.parse_args()

    # Setup data directory
    os.makedirs(config.DATA_DIR, exist_ok=True)

    # Configure logging to file (WARNING level to keep logs clean)
    logging.basicConfig(
        filename=str(config.LOG_FILE),
        level=logging.WARNING,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    # Also add a file handler at INFO for hourly_bot specifically
    bot_logger = logging.getLogger("hourly_bot")
    bot_logger.setLevel(logging.INFO)

    # Initialize database
    init_db()

    # Initialize paper balance
    if args.paper_balance:
        config.PAPER_STARTING_BALANCE = args.paper_balance
    init_paper_balance()

    # Create Kalshi client and verify exchange status
    client = KalshiClient()
    try:
        status = client.get_exchange_status()
        exchange_active = status.get("trading_active", False)
        if not exchange_active:
            print(f"\n  {YELLOW}Warning: Kalshi exchange may not be active{RESET}")
            print(f"  Status: {status}")
        else:
            print(f"\n  {GREEN}Kalshi exchange active{RESET}")
    except Exception as e:
        print(f"\n  {RED}Could not verify exchange status: {e}{RESET}")
        print("  Continuing anyway (price collection still works)...\n")

    # Safety check for live mode
    if args.live and not config.LIVE_TRADING_ENABLED:
        print(f"\n  {RED}LIVE_TRADING_ENABLED is False in config.py — cannot run live.{RESET}")
        print("  Set LIVE_TRADING_ENABLED = True in config.py to enable.\n")
        sys.exit(1)

    # Create and run bot
    bot = HourlyBot(
        client=client,
        interval=args.interval,
        live=args.live,
        profit_target=args.profit_target,
        stop_loss=args.stop_loss,
    )

    print(f"\n  Starting Hourly BTC Bot ({'LIVE' if args.live else 'PAPER'} mode)")
    print(f"  Interval: {args.interval}s  |  Series: {config.HOURLY_SERIES}")
    print(f"  Profit target: {config.HOURLY_PROFIT_TARGET*100:.0f}%  |  Stop loss: {config.HOURLY_STOP_LOSS*100:.0f}%")
    print(f"  Balance: {get_paper_balance()}c\n")

    bot.run()


if __name__ == "__main__":
    main()
