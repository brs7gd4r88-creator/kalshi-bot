"""
Market selector for KXBTCD hourly markets.

Finds the best markets to trade by parsing strike prices from tickers,
filtering by price range/volume/time, and ranking by edge.

Key insight: the model predicts "BTC goes up/down" but each strike has a
different probability of being hit. A strike $100 above current price is
much less likely than one $100 below. We adjust for distance-to-strike.

Also: cheap contracts with high confidence = highest return potential.
If YES is at 10¢ and we think it's going to 40¢, that's a 4x, not just 30%.
"""
import re
import math
import logging
from datetime import datetime

from client import KalshiClient
from parsing import parse_market
import config

logger = logging.getLogger(__name__)


def parse_strike_price(ticker):
    """
    Extract strike price from a Kalshi ticker.
    e.g., 'KXBTCD-26MAR1521-T72749.99' -> 72749.99
    Returns float or None.
    """
    match = re.search(r'-T(\d+\.?\d*)', ticker)
    if match:
        return float(match.group(1))
    return None


def parse_close_time(ticker):
    """
    Extract close time date component from ticker.
    e.g., 'KXBTCD-26MAR1521-T72749.99' -> '26MAR1521'
    Returns str or None.
    """
    match = re.search(r'-(\d{2}[A-Z]{3}\d{4})-', ticker)
    if match:
        return match.group(1)
    return None


class MarketSelector:
    def __init__(self, client: KalshiClient):
        self.client = client

    def find_tradeable_markets(self, series_ticker, current_price, model_direction=None):
        """
        Find markets worth trading.

        1. Fetch open events for series (with_nested_markets=True, limit=10)
        2. For each market, parse strike price from ticker
        3. Filter out:
           - Markets closing within HOURLY_MIN_TIME_REMAINING minutes
           - Markets closing more than 2 hours out
           - Markets with YES price outside 15-85c range
           - Markets with volume < 50
        4. Calculate distance from current price to strike
        5. Sort by distance_pct (closest first), then volume (highest first)
        6. Return top 10 candidates as list of dicts

        Each dict has: ticker, event_ticker, strike, yes_price, no_price, volume,
                       close_time, minutes_to_close, distance, distance_pct
        """
        resp = self.client.get_events(
            series_ticker=series_ticker,
            status="open",
            with_nested_markets=True,
            limit=10,
        )
        events = resp.get("events", [])

        candidates = []
        for event in events:
            raw_markets = event.get("markets", [])
            for raw in raw_markets:
                market = parse_market(raw)
                ticker = market["ticker"]

                # Parse strike price
                strike = parse_strike_price(ticker)
                if strike is None:
                    continue

                # Calculate minutes to close
                close_time_str = market.get("close_time", "")
                if not close_time_str:
                    continue

                try:
                    close_dt = datetime.fromisoformat(
                        close_time_str.replace("Z", "+00:00")
                    )
                    now = datetime.now(close_dt.tzinfo)
                    mins_to_close = (close_dt - now).total_seconds() / 60
                except (ValueError, TypeError):
                    continue

                # Filter: too soon or too far out
                if mins_to_close < config.HOURLY_MIN_TIME_REMAINING:
                    continue
                if mins_to_close > 1200:
                    continue  # skip events more than 20 hours out

                # Filter: YES price outside tradeable range
                # Prefer contracts in the 10-45¢ range — these move the most in %
                # Allow up to 70¢ but expensive contracts rarely profit mid-hour
                yes_price = market["yes_price"]
                if yes_price < 10 or yes_price > 70:
                    continue

                # Filter: low volume — need real liquidity, not dead orderbooks
                volume = market["volume"]
                if volume < 200:
                    continue

                # Distance from current price to strike
                distance = abs(current_price - strike)
                distance_pct = (distance / current_price * 100) if current_price else 0

                # Filter: strike too far from current price
                # BTC moves ~0.5-1% per hour max typically (~$500-700)
                # Anything more than $1500 away is unrealistic
                if current_price and distance > 1500:
                    continue

                candidates.append({
                    "ticker": ticker,
                    "event_ticker": market["event_ticker"],
                    "strike": strike,
                    "yes_price": yes_price,
                    "no_price": market["no_price"],
                    "volume": volume,
                    "close_time": close_time_str,
                    "minutes_to_close": round(mins_to_close, 1),
                    "distance": round(distance, 2),
                    "distance_pct": round(distance_pct, 4),
                })

        # Sort: closest strike first, then highest volume
        candidates.sort(key=lambda c: (c["distance_pct"], -c["volume"]))

        return candidates[:10]

    def estimate_move_range(self, current_price, minutes_remaining):
        """
        Estimate how far BTC could realistically move in the remaining time.

        Uses a simple volatility model: BTC typically moves ~0.5-1% per hour.
        Scale by sqrt of time remaining (volatility scales with sqrt of time).

        Returns estimated dollar range (one direction) that BTC could move.
        """
        # BTC hourly volatility ~0.5-0.8% typically
        hourly_vol_pct = 0.007  # 0.7% per hour
        time_fraction = minutes_remaining / 60.0
        # Volatility scales with sqrt of time
        expected_move_pct = hourly_vol_pct * math.sqrt(time_fraction)
        return current_price * expected_move_pct

    def adjust_prob_for_strike(self, model_prob, model_direction, current_price, strike, move_range):
        """
        Adjust raw model probability based on distance to strike.

        The model gives P(BTC goes up). But "above $72,250" when BTC is at $72,500
        is very different from "above $73,000".

        Logic:
        - If BTC is already above the strike → high P(above), gets higher with more distance below
        - If strike is above current price → probability decreases with distance
        - Use the estimated move range to gauge what's realistic

        Returns adjusted probability that BTC will be above the strike at close.
        """
        distance = current_price - strike  # positive = BTC already above strike

        if move_range <= 0:
            move_range = 1  # avoid division by zero

        # How many "move ranges" away is the strike?
        # distance > 0 means BTC is already above → easier to stay above
        # distance < 0 means BTC needs to go up to reach strike
        z = distance / move_range

        # Simple sigmoid-like mapping:
        # z = 0 (at the money) → ~0.50 base
        # z = +2 (well above strike) → ~0.90+
        # z = -2 (well below strike) → ~0.10-
        base_prob = 1.0 / (1.0 + math.exp(-z * 1.2))

        # Blend with model prediction — model gets more weight when it's confident
        # and when the strike is near current price (where direction matters most)
        proximity = max(0, 1.0 - abs(z) * 0.3)  # 1.0 at strike, fades with distance

        if model_direction == "up":
            # Model says up — boost probability for strikes near/above current price
            adjusted = base_prob + proximity * (model_prob - 0.5)
        else:
            # Model says down — reduce probability for strikes above current price
            adjusted = base_prob - proximity * (model_prob - 0.5)

        return max(0.02, min(0.98, adjusted))

    def pick_best_market(self, candidates, model_direction, model_prob, min_edge_cents=None,
                         current_price=None):
        """
        From candidates, pick the one with the best risk/reward.

        Key improvements over naive edge calculation:
        1. Adjusts probability per strike based on distance from current price
        2. Scores by OPPORTUNITY VALUE not just edge — cheap bids with high confidence
           are worth way more than expensive bids with small edge
        3. Factors in time remaining (more time = more potential movement)

        Opportunity value = edge_cents * (potential_return_pct / 30)
        A 5¢ edge on a 15¢ contract (potential 100%+ return) scores way higher
        than a 5¢ edge on a 60¢ contract (potential 30% return).
        """
        if min_edge_cents is None:
            min_edge_cents = config.HOURLY_MIN_EDGE

        best = None
        best_score = 0

        for c in candidates:
            # Get adjusted probability for this specific strike
            if current_price:
                move_range = self.estimate_move_range(current_price, c["minutes_to_close"])
                strike_prob = self.adjust_prob_for_strike(
                    model_prob, model_direction, current_price, c["strike"], move_range
                )
            else:
                strike_prob = model_prob

            kalshi_implied = c["yes_price"] / 100.0
            edge = strike_prob - kalshi_implied
            edge_cents = abs(edge) * 100

            if edge_cents < min_edge_cents:
                continue

            if edge > 0:
                # Model thinks YES is underpriced → buy YES
                side = "yes"
                price = c["yes_price"]
                # Potential return: if YES goes from current price toward our adjusted prob
                potential_return = (strike_prob * 100 - price) / price if price > 0 else 0
            else:
                # Model thinks YES is overpriced → buy NO
                side = "no"
                price = c["no_price"] if c["no_price"] > 0 else (100 - c["yes_price"])
                no_prob = 1.0 - strike_prob
                potential_return = (no_prob * 100 - price) / price if price > 0 else 0

            # Opportunity score: edge * return potential * cheapness bonus
            # Cheap contracts move more in % and have bigger upside
            # Data shows: YES at 18-36¢ = big winners, NO at 64-79¢ = dead weight
            return_multiplier = max(potential_return / 0.15, 1.0)  # normalize to 15% baseline
            cheapness_bonus = max(1.0, (50 - price) / 20) if price < 50 else 0.5
            opportunity_score = edge_cents * return_multiplier * cheapness_bonus

            logger.info(
                f"  {c['ticker']}: strike={c['strike']} {side}@{price}¢ "
                f"adj_prob={strike_prob:.2f} kalshi={kalshi_implied:.2f} "
                f"edge={edge_cents:.0f}¢ return={potential_return:.0%} score={opportunity_score:.0f}"
            )

            if opportunity_score > best_score:
                best_score = opportunity_score
                best = {
                    "ticker": c["ticker"],
                    "event_ticker": c["event_ticker"],
                    "strike": c["strike"],
                    "side": side,
                    "price": price,
                    "edge_cents": round(edge_cents, 2),
                    "adjusted_prob": round(strike_prob, 4),
                    "model_prob": model_prob,
                    "kalshi_implied": round(kalshi_implied, 4),
                    "potential_return": round(potential_return, 2),
                    "opportunity_score": round(opportunity_score, 1),
                    "volume": c["volume"],
                    "close_time": c["close_time"],
                    "minutes_to_close": c["minutes_to_close"],
                }

        return best
