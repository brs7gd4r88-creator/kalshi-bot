"""
Strategy framework — pluggable strategies that analyze markets and return signals.

Each strategy is a class with an `evaluate` method that takes market data and
returns a signal: BUY_YES, BUY_NO, SELL, or HOLD.

Start with the built-in examples, then build your own as you learn what works.
"""
import logging
from abc import ABC, abstractmethod
from enum import Enum

from client import KalshiClient
from database import get_snapshots

logger = logging.getLogger(__name__)


class Signal(Enum):
    BUY_YES = "buy_yes"
    BUY_NO = "buy_no"
    SELL = "sell"
    HOLD = "hold"


class Strategy(ABC):
    """Base class for all strategies."""

    name = "base"
    description = "Override this"

    @abstractmethod
    def evaluate(self, ticker, market_data, client: KalshiClient) -> dict:
        """
        Evaluate a market and return a signal.

        Returns:
            {
                "signal": Signal,
                "confidence": float (0-1),
                "reason": str,
                "suggested_price": int (cents, optional),
                "suggested_count": int (optional),
            }
        """
        pass


# ── Built-in Strategies ────────────────────────────────────


class MomentumStrategy(Strategy):
    """
    Simple momentum — if price has been moving in one direction
    consistently over recent snapshots, bet it continues.

    This is a starting point, not gospel. Momentum works until it doesn't.
    """

    name = "momentum"
    description = "Ride price trends — if it's been going up, bet YES; going down, bet NO"

    def __init__(self, lookback_snapshots=5, min_move=3):
        self.lookback = lookback_snapshots
        self.min_move = min_move  # minimum total move in cents to trigger

    def evaluate(self, ticker, market_data, client):
        snapshots = get_snapshots(ticker, limit=self.lookback)
        if len(snapshots) < 3:
            return {"signal": Signal.HOLD, "confidence": 0, "reason": "Not enough data yet"}

        # Snapshots come newest-first, reverse for chronological
        snapshots.reverse()
        prices = [s["yes_price"] for s in snapshots if s.get("yes_price")]

        if len(prices) < 3:
            return {"signal": Signal.HOLD, "confidence": 0, "reason": "Not enough price data"}

        total_move = prices[-1] - prices[0]
        direction_consistent = all(
            prices[i] >= prices[i - 1] for i in range(1, len(prices))
        ) or all(
            prices[i] <= prices[i - 1] for i in range(1, len(prices))
        )

        if abs(total_move) < self.min_move:
            return {"signal": Signal.HOLD, "confidence": 0.2, "reason": f"Move too small ({total_move}¢)"}

        if not direction_consistent:
            return {"signal": Signal.HOLD, "confidence": 0.3, "reason": "Price direction inconsistent"}

        confidence = min(abs(total_move) / 20, 0.8)  # cap at 80%

        if total_move > 0:
            return {
                "signal": Signal.BUY_YES,
                "confidence": confidence,
                "reason": f"Upward momentum: +{total_move}¢ over {len(prices)} snapshots",
                "suggested_price": prices[-1],
            }
        else:
            return {
                "signal": Signal.BUY_NO,
                "confidence": confidence,
                "reason": f"Downward momentum: {total_move}¢ over {len(prices)} snapshots",
                "suggested_price": 100 - prices[-1],
            }


class MeanReversionStrategy(Strategy):
    """
    Bet that extreme prices revert toward the center.
    If something is at 90¢ YES and you think it's overpriced, buy NO.

    Works best on markets with volatile sentiment and no clear resolution.
    """

    name = "mean_reversion"
    description = "Bet against extremes — buy NO when YES is too high, buy YES when too low"

    def __init__(self, overbought=80, oversold=20, min_volume=50):
        self.overbought = overbought
        self.oversold = oversold
        self.min_volume = min_volume

    def evaluate(self, ticker, market_data, client):
        yes_price = market_data.get("yes_price") or market_data.get("yes_bid", 50)
        volume = market_data.get("volume", 0)

        if volume < self.min_volume:
            return {"signal": Signal.HOLD, "confidence": 0, "reason": "Volume too low"}

        if yes_price >= self.overbought:
            distance = yes_price - self.overbought
            confidence = min(distance / 20, 0.7)
            return {
                "signal": Signal.BUY_NO,
                "confidence": confidence,
                "reason": f"Overbought at {yes_price}¢ — betting on reversion",
                "suggested_price": 100 - yes_price + 2,  # slight edge
            }

        if yes_price <= self.oversold:
            distance = self.oversold - yes_price
            confidence = min(distance / 20, 0.7)
            return {
                "signal": Signal.BUY_YES,
                "confidence": confidence,
                "reason": f"Oversold at {yes_price}¢ — betting on reversion",
                "suggested_price": yes_price + 2,
            }

        return {"signal": Signal.HOLD, "confidence": 0.1, "reason": f"Price at {yes_price}¢ — no extreme"}


class ValueStrategy(Strategy):
    """
    Look for markets where the orderbook spread is wide.
    Wide spreads mean less agreement = potential opportunity.

    This is closer to market-making logic. You're looking for
    inefficiency in the orderbook itself.
    """

    name = "value"
    description = "Find wide spreads in the orderbook — bet where there's disagreement"

    def __init__(self, min_spread=10):
        self.min_spread = min_spread

    def evaluate(self, ticker, market_data, client):
        try:
            ob = client.get_market_orderbook(ticker, depth=5)
        except Exception as e:
            return {"signal": Signal.HOLD, "confidence": 0, "reason": f"Orderbook error: {e}"}

        yes_bids = ob.get("yes", [])
        no_bids = ob.get("no", [])

        if not yes_bids or not no_bids:
            return {"signal": Signal.HOLD, "confidence": 0, "reason": "Empty orderbook"}

        best_yes_bid = yes_bids[0][0] if yes_bids else 0
        best_no_bid = no_bids[0][0] if no_bids else 0

        # The spread is the gap between what YES buyers want and what NO buyers want
        implied_yes_ask = 100 - best_no_bid  # If NO bid is 40, YES ask is ~60
        spread = implied_yes_ask - best_yes_bid

        if spread < self.min_spread:
            return {"signal": Signal.HOLD, "confidence": 0.1, "reason": f"Spread too tight ({spread}¢)"}

        midpoint = (best_yes_bid + implied_yes_ask) // 2
        confidence = min(spread / 30, 0.6)

        # Buy at the midpoint — we don't have a directional view,
        # just think there's value in the gap
        if midpoint <= 50:
            return {
                "signal": Signal.BUY_YES,
                "confidence": confidence,
                "reason": f"Wide spread ({spread}¢), midpoint {midpoint}¢ — value on YES side",
                "suggested_price": best_yes_bid + 1,
            }
        else:
            return {
                "signal": Signal.BUY_NO,
                "confidence": confidence,
                "reason": f"Wide spread ({spread}¢), midpoint {midpoint}¢ — value on NO side",
                "suggested_price": best_no_bid + 1,
            }


# ── Strategy Registry ──────────────────────────────────────

def _lazy_brti():
    from brti_strategy import BRTIStrategy
    return BRTIStrategy


class _LazyStrategy:
    """Lazy wrapper to avoid circular import."""
    def __init__(self, loader):
        self._loader = loader
        self._cls = None

    @property
    def description(self):
        if self._cls is None:
            self._cls = self._loader()
        return self._cls.description

    def __call__(self, **kwargs):
        if self._cls is None:
            self._cls = self._loader()
        return self._cls(**kwargs)


STRATEGIES = {
    "momentum": MomentumStrategy,
    "mean_reversion": MeanReversionStrategy,
    "value": ValueStrategy,
    "brti": _LazyStrategy(_lazy_brti),
}


def list_strategies():
    """List all available strategies."""
    for name, cls in STRATEGIES.items():
        print(f"  {name:20s} — {cls.description}")


def get_strategy(name, **kwargs) -> Strategy:
    """Get a strategy instance by name."""
    if name not in STRATEGIES:
        raise ValueError(f"Unknown strategy: {name}. Available: {list(STRATEGIES.keys())}")
    return STRATEGIES[name](**kwargs)
