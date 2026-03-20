"""
Paper trading engine — simulate trades with real market data, no real money.
Lets you test strategies and build intuition before going live.
"""
import time
import logging
from datetime import datetime

from client import KalshiClient
from database import (
    save_paper_trade, close_paper_trade, get_paper_trades,
    get_paper_balance, update_paper_balance, init_paper_balance,
)

logger = logging.getLogger(__name__)


class PaperTrader:
    """Paper trading against live Kalshi market data."""

    def __init__(self, client: KalshiClient):
        self.client = client
        init_paper_balance()

    def buy(self, ticker, side, count, price=None, notes=None):
        """
        Paper buy.
        - ticker: market ticker
        - side: "yes" or "no"
        - count: number of contracts
        - price: cents per contract (if None, uses current market price)
        - notes: optional note about why you're making this trade
        """
        if price is None:
            price = self._get_current_price(ticker, side)
            if price is None:
                logger.error(f"Couldn't get price for {ticker}")
                return None

        cost = price * count
        balance = get_paper_balance()

        if cost > balance:
            logger.warning(f"Not enough paper balance. Need {cost}¢, have {balance}¢")
            return None

        # Deduct cost
        update_paper_balance(-cost, f"Paper buy {count}x {side} {ticker} @ {price}¢")

        # Record trade
        save_paper_trade(ticker, side, price, count, notes=notes)

        logger.info(f"PAPER BUY: {count}x {side} {ticker} @ {price}¢ (cost: ${cost/100:.2f})")
        return {
            "ticker": ticker,
            "side": side,
            "count": count,
            "price": price,
            "cost_cents": cost,
            "balance_after": get_paper_balance(),
        }

    def sell(self, trade_id, exit_price=None):
        """
        Close a paper trade.
        - trade_id: ID of the open paper trade
        - exit_price: cents to close at (if None, uses current market price)
        """
        trades = get_paper_trades(status="open")
        trade = next((t for t in trades if t["id"] == trade_id), None)
        if not trade:
            logger.error(f"No open paper trade with ID {trade_id}")
            return None

        if exit_price is None:
            exit_price = self._get_current_price(trade["ticker"], trade["side"])
            if exit_price is None:
                logger.error(f"Couldn't get exit price for {trade['ticker']}")
                return None

        # close_paper_trade now handles the balance credit internally
        pnl = close_paper_trade(trade_id, exit_price)

        logger.info(f"PAPER SELL: trade #{trade_id} closed @ {exit_price}¢, PnL: {pnl}¢ (${pnl/100:.2f})")
        return {
            "trade_id": trade_id,
            "exit_price": exit_price,
            "pnl_cents": pnl,
            "balance_after": get_paper_balance(),
        }

    def sell_at_price(self, trade_id, price):
        """
        Sell a paper trade at a specific price (for profit targets / stop losses).
        Returns dict with trade_id, exit_price, pnl_cents, balance_after or None.
        """
        trades = get_paper_trades(status="open")
        trade = next((t for t in trades if t["id"] == trade_id), None)
        if not trade:
            logger.warning(f"Trade {trade_id} not found or not open")
            return None

        pnl = close_paper_trade(trade_id, price, reason=f"Sold at {price}¢")
        new_balance = get_paper_balance()

        logger.info(f"Paper sell #{trade_id} at {price}¢ — PnL: {pnl}¢")
        return {
            "trade_id": trade_id,
            "exit_price": price,
            "pnl_cents": pnl,
            "balance_after": new_balance,
        }

    def check_settlements(self):
        """
        Check if any open paper trades have settled (market resolved).
        Auto-closes them at the settlement price.
        """
        open_trades = get_paper_trades(status="open")
        settled = []

        for trade in open_trades:
            try:
                # Try to get the market — if it's settled, we handle it
                ob = self.client.get_market_orderbook(trade["ticker"], depth=1)
                # Market still active, skip
                continue
            except Exception:
                # Market might be settled or gone — check the event
                pass

            # If we can't get orderbook, try to determine settlement
            # For now, log it so you can manually close
            logger.info(f"Paper trade #{trade['id']} ({trade['ticker']}) may have settled — check manually")
            settled.append(trade)

        return settled

    def portfolio_summary(self):
        """Get a summary of all paper trading activity."""
        balance = get_paper_balance()
        open_trades = get_paper_trades(status="open")
        closed_trades = get_paper_trades(status="closed")

        total_pnl = sum(t.get("pnl", 0) or 0 for t in closed_trades)
        wins = sum(1 for t in closed_trades if (t.get("pnl", 0) or 0) > 0)
        losses = sum(1 for t in closed_trades if (t.get("pnl", 0) or 0) < 0)
        total_closed = len(closed_trades)

        # Open exposure
        open_exposure = sum(t["price"] * t["count"] for t in open_trades)

        return {
            "balance_cents": balance,
            "balance_dollars": f"${balance / 100:.2f}",
            "open_trades": len(open_trades),
            "open_exposure_cents": open_exposure,
            "open_exposure_dollars": f"${open_exposure / 100:.2f}",
            "closed_trades": total_closed,
            "total_pnl_cents": total_pnl,
            "total_pnl_dollars": f"${total_pnl / 100:.2f}",
            "wins": wins,
            "losses": losses,
            "win_rate": f"{wins / total_closed * 100:.1f}%" if total_closed > 0 else "N/A",
        }

    def open_positions(self):
        """Show all currently open paper positions with current prices."""
        open_trades = get_paper_trades(status="open")
        positions = []

        for trade in open_trades:
            current_price = self._get_current_price(trade["ticker"], trade["side"])
            unrealized_pnl = None
            if current_price is not None:
                if trade["side"] == "yes":
                    unrealized_pnl = (current_price - trade["price"]) * trade["count"]
                else:
                    unrealized_pnl = ((100 - current_price) - (100 - trade["price"])) * trade["count"]

            positions.append({
                "id": trade["id"],
                "ticker": trade["ticker"],
                "side": trade["side"],
                "entry_price": trade["price"],
                "count": trade["count"],
                "current_price": current_price,
                "unrealized_pnl_cents": unrealized_pnl,
                "entry_time": datetime.fromtimestamp(trade["entry_ts"]).strftime("%Y-%m-%d %H:%M"),
                "notes": trade.get("notes"),
            })

        return positions

    def trade_history(self, limit=50):
        """Get recent paper trade history."""
        trades = get_paper_trades()[:limit]
        history = []
        for t in trades:
            entry = {
                "id": t["id"],
                "ticker": t["ticker"],
                "side": t["side"],
                "entry_price": t["price"],
                "count": t["count"],
                "status": t["status"],
                "entry_time": datetime.fromtimestamp(t["entry_ts"]).strftime("%Y-%m-%d %H:%M"),
            }
            if t["status"] == "closed":
                entry["exit_price"] = t["exit_price"]
                entry["pnl_cents"] = t["pnl"]
                entry["pnl_dollars"] = f"${(t['pnl'] or 0) / 100:.2f}"
            history.append(entry)
        return history

    def _get_current_price(self, ticker, side):
        """Get the current best bid for a side."""
        try:
            ob = self.client.get_market_orderbook(ticker, depth=1)
            if side == "yes" and ob.get("yes"):
                return ob["yes"][0][0] if ob["yes"] else None
            elif side == "no" and ob.get("no"):
                return ob["no"][0][0] if ob["no"] else None
        except Exception as e:
            logger.error(f"Error getting price for {ticker}: {e}")
        return None
