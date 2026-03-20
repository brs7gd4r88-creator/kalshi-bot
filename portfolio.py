"""
Portfolio tracker — syncs your real Kalshi positions and gives you a clear
picture of where your money is and how it's doing.
"""
import time
import logging
from datetime import datetime

from client import KalshiClient
from database import get_db

logger = logging.getLogger(__name__)


class PortfolioTracker:
    """Track and analyze your real Kalshi portfolio."""

    def __init__(self, client: KalshiClient):
        self.client = client

    def sync_trades(self):
        """Pull your recent fills from Kalshi and store them locally."""
        conn = get_db()
        try:
            data = self.client.get_fills(limit=100)
            fills = data.get("fills", [])

            new_count = 0
            for fill in fills:
                order_id = fill.get("order_id", "")
                existing = conn.execute(
                    "SELECT id FROM live_trades WHERE order_id=?", (order_id,)
                ).fetchone()

                if not existing:
                    conn.execute(
                        """INSERT INTO live_trades
                        (order_id, ticker, side, price, count, type, status, created_ts, synced_ts, extra_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            order_id,
                            fill.get("ticker", ""),
                            fill.get("side", ""),
                            fill.get("price", 0),
                            fill.get("count", 0),
                            fill.get("type", ""),
                            "filled",
                            fill.get("created_time", 0),
                            int(time.time()),
                            None,
                        ),
                    )
                    new_count += 1

            conn.commit()
            logger.info(f"Synced {new_count} new fills from Kalshi")
            return new_count
        except Exception as e:
            logger.error(f"Failed to sync trades: {e}")
            return 0
        finally:
            conn.close()

    def get_balance(self):
        """Get your current Kalshi balance."""
        try:
            data = self.client.get_balance()
            balance = data.get("balance", 0)
            portfolio_value = data.get("portfolio_value", 0)
            return {
                "balance_cents": balance,
                "balance_dollars": f"${balance / 100:.2f}",
                "portfolio_value_cents": portfolio_value,
                "portfolio_value_dollars": f"${portfolio_value / 100:.2f}",
                "total_cents": balance + portfolio_value,
                "total_dollars": f"${(balance + portfolio_value) / 100:.2f}",
            }
        except Exception as e:
            logger.error(f"Failed to get balance: {e}")
            return None

    def get_positions(self):
        """Get all current open positions."""
        try:
            data = self.client.get_positions(count_filter="nonzero", limit=200)
            positions = data.get("market_positions", [])

            result = []
            for pos in positions:
                ticker = pos.get("ticker", "")
                yes_count = pos.get("yes_count", 0)
                no_count = pos.get("no_count", 0)

                if yes_count > 0 or no_count > 0:
                    result.append({
                        "ticker": ticker,
                        "yes_count": yes_count,
                        "no_count": no_count,
                        "avg_yes_price": pos.get("average_yes_price"),
                        "avg_no_price": pos.get("average_no_price"),
                        "realized_pnl": pos.get("realized_pnl"),
                    })

            return result
        except Exception as e:
            logger.error(f"Failed to get positions: {e}")
            return []

    def get_open_orders(self):
        """Get all resting (open) orders."""
        try:
            data = self.client.get_orders(status="resting")
            orders = data.get("orders", [])
            return [
                {
                    "order_id": o.get("order_id"),
                    "ticker": o.get("ticker"),
                    "side": o.get("side"),
                    "type": o.get("type"),
                    "price": o.get("price"),
                    "remaining_count": o.get("remaining_count"),
                    "created": o.get("created_time"),
                }
                for o in orders
            ]
        except Exception as e:
            logger.error(f"Failed to get orders: {e}")
            return []

    def get_recent_settlements(self, limit=50):
        """Get recent settlement history (resolved markets)."""
        try:
            data = self.client.get_settlements(limit=limit)
            settlements = data.get("settlements", [])
            return [
                {
                    "ticker": s.get("ticker"),
                    "settlement_value": s.get("settlement_value"),
                    "revenue": s.get("revenue"),
                    "settled_time": s.get("settled_time"),
                }
                for s in settlements
            ]
        except Exception as e:
            logger.error(f"Failed to get settlements: {e}")
            return []

    def pnl_summary(self):
        """
        Calculate your overall P&L from local trade history.
        Groups by ticker to show per-market performance.
        """
        conn = get_db()
        trades = conn.execute(
            "SELECT * FROM live_trades ORDER BY created_ts"
        ).fetchall()
        conn.close()

        by_ticker = {}
        for t in trades:
            t = dict(t)
            ticker = t["ticker"]
            if ticker not in by_ticker:
                by_ticker[ticker] = {"buys": [], "side": t["side"], "ticker": ticker}
            by_ticker[ticker]["buys"].append(t)

        summary = {
            "total_trades": len(trades),
            "unique_markets": len(by_ticker),
            "markets": list(by_ticker.keys()),
        }

        return summary

    def full_dashboard(self):
        """One-shot dashboard of everything."""
        balance = self.get_balance()
        positions = self.get_positions()
        open_orders = self.get_open_orders()

        print("\n" + "=" * 60)
        print("  KALSHI PORTFOLIO DASHBOARD")
        print("=" * 60)

        if balance:
            print(f"\n  Cash Balance:     {balance['balance_dollars']}")
            print(f"  Portfolio Value:  {balance['portfolio_value_dollars']}")
            print(f"  Total:            {balance['total_dollars']}")

        if positions:
            print(f"\n  OPEN POSITIONS ({len(positions)})")
            print("  " + "-" * 56)
            for p in positions:
                side = "YES" if p["yes_count"] > 0 else "NO"
                count = p["yes_count"] or p["no_count"]
                print(f"  {p['ticker']:40s} {count:>4d}x {side}")
        else:
            print("\n  No open positions.")

        if open_orders:
            print(f"\n  RESTING ORDERS ({len(open_orders)})")
            print("  " + "-" * 56)
            for o in open_orders:
                print(f"  {o['ticker']:40s} {o['remaining_count']:>4d}x {o['side'].upper()} @ {o['price']}¢")
        else:
            print("\n  No resting orders.")

        print("\n" + "=" * 60)
        return {"balance": balance, "positions": positions, "open_orders": open_orders}
