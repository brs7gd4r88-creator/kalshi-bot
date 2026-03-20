"""
Live trading module — executes real trades on Kalshi.
Uses strategies to generate signals, applies risk limits, then places orders.

LIVE_TRADING_ENABLED must be True in config.py before this does anything real.
"""
import time
import logging

import config
from client import KalshiClient
from strategies import Strategy, Signal, get_strategy
from database import save_alert

logger = logging.getLogger(__name__)


class LiveTrader:
    """Execute real trades on Kalshi with risk controls."""

    def __init__(self, client: KalshiClient, strategy: Strategy):
        self.client = client
        self.strategy = strategy
        self._validate_config()

    def _validate_config(self):
        if not config.LIVE_TRADING_ENABLED:
            logger.warning("Live trading is DISABLED. Set LIVE_TRADING_ENABLED=True in config.py")

    def evaluate_and_trade(self, ticker, market_data):
        """
        Run the strategy on a market, and if it signals a trade,
        execute it with risk controls.
        """
        if not config.LIVE_TRADING_ENABLED:
            logger.info("Live trading disabled — skipping execution")
            return None

        # Get strategy signal
        result = self.strategy.evaluate(ticker, market_data, self.client)
        signal = result["signal"]
        confidence = result.get("confidence", 0)
        reason = result.get("reason", "")

        logger.info(f"Strategy [{self.strategy.name}] on {ticker}: {signal.value} (confidence: {confidence:.0%}) — {reason}")

        if signal == Signal.HOLD:
            return {"action": "hold", "reason": reason}

        if signal == Signal.SELL:
            return self._handle_sell(ticker, result)

        # BUY_YES or BUY_NO
        return self._handle_buy(ticker, signal, result)

    def _handle_buy(self, ticker, signal, strategy_result):
        """Place a buy order with risk controls."""
        side = "yes" if signal == Signal.BUY_YES else "no"
        price = strategy_result.get("suggested_price")
        count = strategy_result.get("suggested_count", 1)

        if not price:
            logger.warning(f"No price suggested for {ticker}, skipping")
            return {"action": "skip", "reason": "No price from strategy"}

        # Risk check: max trade size
        cost = price * count
        if cost > config.MAX_TRADE_SIZE:
            # Reduce count to fit within limit
            count = config.MAX_TRADE_SIZE // price
            if count < 1:
                logger.warning(f"Price {price}¢ exceeds max trade size, skipping")
                return {"action": "skip", "reason": "Exceeds max trade size"}
            cost = price * count

        # Risk check: total exposure
        try:
            balance_data = self.client.get_balance()
            portfolio_value = balance_data.get("portfolio_value", 0)
            if portfolio_value + cost > config.MAX_TOTAL_EXPOSURE:
                logger.warning(f"Would exceed max exposure ({portfolio_value + cost}¢ > {config.MAX_TOTAL_EXPOSURE}¢)")
                return {"action": "skip", "reason": "Would exceed max total exposure"}
        except Exception as e:
            logger.error(f"Couldn't check exposure: {e}")
            return {"action": "skip", "reason": "Failed exposure check"}

        # Place the order
        try:
            order = self.client.place_order(
                ticker=ticker,
                side=side,
                count=count,
                price=price,
                order_type="limit",
            )
            logger.info(f"ORDER PLACED: {count}x {side} {ticker} @ {price}¢")
            save_alert(ticker, "trade_executed", f"Bought {count}x {side} @ {price}¢", {
                "side": side, "price": price, "count": count,
                "strategy": self.strategy.name,
                "confidence": strategy_result.get("confidence"),
            })
            return {
                "action": "buy",
                "side": side,
                "price": price,
                "count": count,
                "order": order,
            }
        except Exception as e:
            logger.error(f"Order failed: {e}")
            return {"action": "error", "reason": str(e)}

    def _handle_sell(self, ticker, strategy_result):
        """Cancel resting orders on this market."""
        try:
            orders = self.client.get_orders(ticker=ticker, status="resting")
            resting = orders.get("orders", [])
            canceled = 0
            for order in resting:
                self.client.cancel_order(order["order_id"])
                canceled += 1
            logger.info(f"Canceled {canceled} orders on {ticker}")
            return {"action": "sell", "canceled": canceled}
        except Exception as e:
            logger.error(f"Failed to cancel orders: {e}")
            return {"action": "error", "reason": str(e)}


def run_strategy_on_markets(client, strategy_name, tickers, **strategy_kwargs):
    """
    Convenience function: run a strategy across a list of market tickers.
    Returns results for each ticker.
    """
    strategy = get_strategy(strategy_name, **strategy_kwargs)
    trader = LiveTrader(client, strategy)
    results = {}

    for ticker in tickers:
        try:
            # Get current market data
            ob = client.get_market_orderbook(ticker, depth=5)
            market_data = {
                "yes_price": ob.get("yes", [[0]])[0][0] if ob.get("yes") else 0,
                "no_price": ob.get("no", [[0]])[0][0] if ob.get("no") else 0,
            }
            result = trader.evaluate_and_trade(ticker, market_data)
            results[ticker] = result
        except Exception as e:
            logger.error(f"Error on {ticker}: {e}")
            results[ticker] = {"action": "error", "reason": str(e)}

    return results
