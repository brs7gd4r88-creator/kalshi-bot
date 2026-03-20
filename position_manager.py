"""
Position manager — tracks open positions and enforces exit rules.
Capital velocity engine: buy, take 30% profit, sell, redeploy.

Exit rules (priority order):
  1. 30% profit target → auto-sell
  2. 40% stop loss → cut losses
  3. Model flip → sell if model disagrees with high confidence
  4. Time-based → take profit or breakeven near market close
"""
import time
import logging
from datetime import datetime, timezone

import config
from paper_trader import PaperTrader
from database import get_paper_trades, get_paper_balance

logger = logging.getLogger(__name__)


class Position:
    """Tracks a single open position with entry info and exit targets."""

    def __init__(self, trade_id, ticker, side, entry_price, count, close_time=None, edge_info=None):
        self.trade_id = trade_id
        self.ticker = ticker
        self.side = side                # "yes" or "no"
        self.entry_price = entry_price  # cents
        self.count = count
        self.close_time = close_time    # market close time string or None
        self.edge_info = edge_info or {}
        self.entry_ts = time.time()

        # Exit targets — dynamic based on entry price
        # Cheap contracts (10-30¢): these are the big movers, 15-20% target
        # Mid contracts (30-50¢): moderate target 10%
        # Expensive contracts (50+¢): barely move, tight 5% target
        if entry_price <= 30:
            profit_pct = 0.15  # 15% — a 25¢ contract exits at 29¢
        elif entry_price <= 50:
            profit_pct = 0.10  # 10% — a 40¢ contract exits at 44¢
        else:
            profit_pct = 0.05  # 5% — a 65¢ contract exits at 68¢

        self.profit_target = max(int(entry_price * (1 + profit_pct)), entry_price + 2)
        self.stop_loss = max(int(entry_price * (1 - config.HOURLY_STOP_LOSS)), 1)

        # Trailing stop state — kicks in after 30% profit is hit
        self.trailing_active = False
        self.high_water_mark = entry_price  # highest price seen
        self.trailing_stop_price = self.stop_loss  # starts at regular stop loss

    def update_trailing(self, current_price):
        """
        Update trailing stop logic. Called every check cycle.

        - Before 30% profit: no trailing, use fixed targets
        - After 30% profit: activate trailing stop at 20% below high water mark
        - This lets ~90% of trades take 30% profit and exit
        - But the ~10% that are on a momentum rip ride it to 100%+ with protection

        Returns True if trailing stop was just triggered.
        """
        if current_price > self.high_water_mark:
            self.high_water_mark = current_price

        if not self.trailing_active:
            # Activate trailing once we hit 30% profit
            if current_price >= self.profit_target:
                self.trailing_active = True
                # Set trailing stop 20% below current high
                self.trailing_stop_price = max(
                    int(self.high_water_mark * 0.80),
                    self.profit_target - 1  # never below profit target
                )
                return False  # just activated, don't exit yet
        else:
            # Update trailing stop as price rises
            new_stop = max(
                int(self.high_water_mark * 0.80),
                self.profit_target - 1
            )
            if new_stop > self.trailing_stop_price:
                self.trailing_stop_price = new_stop

            # Check if price dropped through trailing stop
            if current_price <= self.trailing_stop_price:
                return True  # trailing stop triggered

        return False

    def check_profit_target(self, current_price):
        """
        True if we should take profit now.

        If trailing is active, we DON'T exit at the fixed target — we let it ride.
        If trailing is not active and price hits 30%, we check momentum:
        - If price jumped MORE than 30% in this check (big momentum), activate trailing
        - Otherwise, take the 30% profit
        """
        if self.trailing_active:
            return False  # trailing handles exits now

        if current_price >= self.profit_target:
            # Check if it's a momentum rip — price jumped well past target
            overshoot = current_price - self.profit_target
            if overshoot >= 2:  # 2+ cents past target = momentum, let it ride
                self.trailing_active = True
                self.high_water_mark = current_price
                self.trailing_stop_price = max(
                    int(current_price * 0.80),
                    self.profit_target - 1
                )
                return False  # don't exit, ride the momentum
            return True  # normal 30% hit, take profit

        return False

    def check_stop_loss(self, current_price):
        """True if current price fell to or below stop loss."""
        if self.trailing_active:
            return False  # trailing stop handles this
        return current_price <= self.stop_loss

    def minutes_to_close(self):
        """Minutes remaining until market close. None if close_time not set."""
        if not self.close_time:
            return None
        try:
            # Handle ISO format strings (with or without Z suffix)
            close_str = self.close_time.replace("Z", "+00:00")
            close_dt = datetime.fromisoformat(close_str)
            now = datetime.now(timezone.utc)
            delta = (close_dt - now).total_seconds() / 60.0
            return delta
        except (ValueError, TypeError):
            logger.warning(f"Could not parse close_time: {self.close_time}")
            return None

    def unrealized_pnl(self, current_price):
        """Unrealized PnL in cents."""
        return (current_price - self.entry_price) * self.count

    def __repr__(self):
        return (
            f"Position(#{self.trade_id} {self.side} {self.ticker} "
            f"@{self.entry_price}c target={self.profit_target}c stop={self.stop_loss}c)"
        )


class ExitSignal:
    """Signal that a position should be closed, with reason and price."""

    def __init__(self, position, reason, exit_price):
        self.position = position
        self.reason = reason        # "profit_target", "stop_loss", "model_flip", "time_take_profit", "time_breakeven"
        self.exit_price = exit_price

    def __repr__(self):
        return (
            f"ExitSignal({self.reason} #{self.position.trade_id} "
            f"{self.position.ticker} @{self.exit_price}c)"
        )


class PositionManager:
    """
    Manages open positions and enforces exit rules.
    Wraps PaperTrader for execution and KalshiClient for price data.
    """

    def __init__(self, paper_trader: PaperTrader, client):
        self.paper_trader = paper_trader
        self.client = client
        self.positions = {}  # trade_id -> Position

    def open_position(self, ticker, side, count, price, close_time=None, edge_info=None):
        """
        Open a new position via paper_trader.buy(), track it.
        Returns Position or None on failure.
        """
        result = self.paper_trader.buy(ticker, side, count, price=price)
        if not result:
            return None

        # Find the trade in DB (most recent open trade matching ticker+side)
        trades = get_paper_trades(status="open")
        matching = [t for t in trades if t["ticker"] == ticker and t["side"] == side]
        if not matching:
            logger.error(f"Bought {ticker} but couldn't find trade in DB")
            return None

        # Most recent by entry_ts (trades are already sorted DESC)
        trade = matching[0]
        pos = Position(
            trade_id=trade["id"],
            ticker=ticker,
            side=side,
            entry_price=price,
            count=count,
            close_time=close_time,
            edge_info=edge_info,
        )
        self.positions[trade["id"]] = pos
        logger.info(f"Opened position: {pos}")
        return pos

    def check_exits(self, model_direction=None, model_confidence=0):
        """
        Check all positions against exit rules (priority order).
        Returns list of ExitSignal for positions that should be closed.
        """
        exits = []

        for trade_id, pos in list(self.positions.items()):
            current_price = self._get_current_price(pos.ticker, pos.side)
            if current_price is None:
                logger.warning(f"Can't get price for {pos.ticker} — skipping exit check")
                continue

            # 0. Update trailing stop (must happen before other checks)
            trailing_triggered = pos.update_trailing(current_price)
            if trailing_triggered:
                gain_pct = (current_price - pos.entry_price) / pos.entry_price * 100
                exits.append(ExitSignal(pos, f"trailing_stop({gain_pct:.0f}%)", current_price))
                continue

            # 1. Profit target (30%) — unless trailing is active (riding momentum)
            if pos.check_profit_target(current_price):
                exits.append(ExitSignal(pos, "profit_target", current_price))
                continue

            # 2. Stop loss (40%) — unless trailing is active
            if pos.check_stop_loss(current_price):
                exits.append(ExitSignal(pos, "stop_loss", current_price))
                continue

            # 3. Model flip — DISABLED
            # The heuristic model oscillates too much on hourly markets.
            # Let the stop loss and profit targets handle exits instead.

            # 4. Time-based — less than 15 minutes to market close
            minutes_left = pos.minutes_to_close()
            if minutes_left is not None and minutes_left < 15:
                pnl = pos.unrealized_pnl(current_price)
                if pnl > 0:
                    # In profit near close → take profit
                    exits.append(ExitSignal(pos, "time_take_profit", current_price))
                elif abs(current_price - pos.entry_price) <= 3:
                    # Within 3 cents of breakeven → exit at breakeven
                    exits.append(ExitSignal(pos, "time_breakeven", current_price))
                else:
                    # Underwater + model agrees (or no model) → hold for settlement
                    logger.info(
                        f"Position #{trade_id} underwater near close, "
                        f"holding for settlement (PnL: {pnl}c, {minutes_left:.0f}min left)"
                    )

        return exits

    def execute_exits(self, exits):
        """
        Execute exit signals via paper_trader.sell_at_price().
        Returns list of result dicts.
        """
        results = []
        for signal in exits:
            pos = signal.position
            logger.info(f"Executing exit: {signal}")

            result = self.paper_trader.sell_at_price(pos.trade_id, signal.exit_price)
            if result:
                result["reason"] = signal.reason
                results.append(result)
                # Remove from tracked positions
                self.positions.pop(pos.trade_id, None)
                logger.info(
                    f"Closed #{pos.trade_id} ({signal.reason}): "
                    f"PnL {result['pnl_cents']}c, balance {result['balance_after']}c"
                )
            else:
                logger.error(f"Failed to execute exit for #{pos.trade_id}")

        return results

    def settle_expired(self):
        """
        Settle positions where market has expired (>1 min past close).
        Checks orderbook to determine settlement direction.
        """
        settled = []
        for trade_id, pos in list(self.positions.items()):
            minutes_left = pos.minutes_to_close()
            if minutes_left is not None and minutes_left > -1:
                continue  # Not expired yet

            # Market should be expired — check orderbook for settlement
            try:
                ob = self.client.get_market_orderbook(pos.ticker, depth=1)
                yes_levels = ob.get("yes", [])
                no_levels = ob.get("no", [])

                # If yes bid >= 99, settled YES
                if yes_levels and yes_levels[0][0] >= 99:
                    settle_price = 100 if pos.side == "yes" else 0
                # If yes bid <= 1 (or no bid >= 99), settled NO
                elif (yes_levels and yes_levels[0][0] <= 1) or (no_levels and no_levels[0][0] >= 99):
                    settle_price = 0 if pos.side == "yes" else 100
                else:
                    # Can't determine settlement yet
                    continue
            except Exception:
                # Market closed/delisted — assume loss (0 for our side)
                settle_price = 0

            result = self.paper_trader.sell_at_price(trade_id, settle_price)
            if result:
                result["reason"] = "settlement"
                settled.append(result)
                self.positions.pop(trade_id, None)
                logger.info(
                    f"Settled #{trade_id} {pos.ticker} at {settle_price}c — "
                    f"PnL: {result['pnl_cents']}c"
                )

        return settled

    def get_available_capital(self):
        """Current paper balance in cents."""
        return get_paper_balance()

    def get_open_count(self):
        """Number of currently tracked positions."""
        return len(self.positions)

    def sync_from_db(self):
        """
        On startup: close any old expired trades, only sync truly active ones.
        """
        from database import close_paper_trade
        open_trades = get_paper_trades(status="open")
        synced = 0
        closed = 0

        for trade in open_trades:
            # Only sync trades matching our configured series
            if not trade["ticker"].startswith(config.HOURLY_SERIES):
                try:
                    close_paper_trade(trade["id"], 0, reason="Wrong series — closed on startup")
                    closed += 1
                except Exception:
                    pass
                continue

            # Check if the market is still active by trying to get its orderbook
            try:
                ob = self.client.get_market_orderbook(trade["ticker"], depth=1)
                has_book = bool(ob.get("yes") or ob.get("no"))
            except Exception:
                has_book = False

            if not has_book:
                try:
                    close_paper_trade(trade["id"], 0, reason="Expired market — closed on startup")
                    closed += 1
                except Exception:
                    pass
                continue

            # Market is still live and matches our series — sync it
            if trade["id"] not in self.positions:
                pos = Position(
                    trade_id=trade["id"],
                    ticker=trade["ticker"],
                    side=trade["side"],
                    entry_price=trade["price"],
                    count=trade["count"],
                )
                self.positions[trade["id"]] = pos
                synced += 1

        if closed:
            logger.info(f"Closed {closed} expired trades on startup")
        if synced:
            logger.info(f"Synced {synced} active positions from DB")
        return synced

    def _get_current_price(self, ticker, side):
        """Get best bid for side from orderbook."""
        try:
            ob = self.client.get_market_orderbook(ticker, depth=1)
            levels = ob.get(side, [])
            if levels:
                return levels[0][0]
        except Exception as e:
            logger.error(f"Error getting price for {ticker}: {e}")
        return None
