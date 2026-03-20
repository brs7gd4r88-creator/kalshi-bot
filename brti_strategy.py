"""
BRTI Strategy — Integrates BTC direction prediction with Kalshi market pricing.

Edge = model_probability - kalshi_implied_probability
Only trades when edge exceeds the configured minimum (default 3¢).
"""
import logging

from strategies import Strategy, Signal
from predictor import BRTIPredictor
from feature_engine import FeatureEngine
import config

logger = logging.getLogger(__name__)


class BRTIStrategy(Strategy):
    """
    BTC direction strategy using BRTI price analysis.

    Compares predicted probability of BTC going up vs the Kalshi market's
    implied probability. Trades when the model sees edge the market hasn't priced in.
    """

    name = "brti"
    description = "BTC direction via BRTI exchange data — finds edge vs Kalshi pricing"

    def __init__(self, min_edge=None, min_confidence=None):
        self.min_edge = min_edge if min_edge is not None else config.BRTI_MIN_EDGE
        self.min_confidence = min_confidence if min_confidence is not None else config.BRTI_MIN_CONFIDENCE
        self.predictor = BRTIPredictor()
        self.feature_engine = FeatureEngine()

    def evaluate(self, ticker, market_data, client):
        """
        Evaluate a Kalshi KXBTCD market against BRTI prediction.

        The ticker should be a KXBTCD market (BTC above/below).
        market_data should have yes_price (in cents, 1-99).
        """
        # Get Kalshi implied probability
        yes_price = market_data.get("yes_price", 0)
        if not yes_price:
            return {
                "signal": Signal.HOLD,
                "confidence": 0,
                "reason": "No YES price available",
            }

        kalshi_implied = yes_price / 100.0  # convert cents to probability

        # Build fresh features and predict
        self.feature_engine.compute_and_store()
        prediction = self.predictor.predict()

        if prediction is None:
            return {
                "signal": Signal.HOLD,
                "confidence": 0,
                "reason": "Insufficient BRTI data for prediction",
            }

        model_prob = prediction["probability"]
        model_confidence = prediction["confidence"]
        method = prediction["method"]

        # Check minimum confidence
        if model_confidence < self.min_confidence:
            return {
                "signal": Signal.HOLD,
                "confidence": model_confidence,
                "reason": f"Low confidence ({model_confidence:.0%}) — {prediction['details']}",
            }

        # Edge calculation
        # For "above" markets (YES = BTC goes up): edge = model_prob - kalshi_implied
        # For "below" markets (YES = BTC goes down): edge = (1 - model_prob) - kalshi_implied
        # We assume most KXBTCD tickers are "above" — adjust if ticker contains "below"
        is_below_market = "below" in ticker.lower() or "-B-" in ticker

        if is_below_market:
            effective_prob = 1.0 - model_prob
        else:
            effective_prob = model_prob

        edge = effective_prob - kalshi_implied
        edge_cents = int(edge * 100)

        details = (
            f"[{method}] P(up)={model_prob:.2f} | "
            f"Kalshi={kalshi_implied:.2f} | "
            f"edge={edge_cents}¢ | "
            f"{prediction['details']}"
        )

        # Not enough edge
        if abs(edge_cents) < self.min_edge:
            return {
                "signal": Signal.HOLD,
                "confidence": model_confidence,
                "reason": f"Edge too small ({edge_cents}¢, need {self.min_edge}¢) — {details}",
            }

        # Positive edge: model thinks YES is underpriced → buy YES
        if edge_cents >= self.min_edge:
            return {
                "signal": Signal.BUY_YES,
                "confidence": model_confidence,
                "reason": f"YES underpriced by {edge_cents}¢ — {details}",
                "suggested_price": yes_price,
            }

        # Negative edge: model thinks YES is overpriced → buy NO
        if edge_cents <= -self.min_edge:
            no_price = 100 - yes_price
            return {
                "signal": Signal.BUY_NO,
                "confidence": model_confidence,
                "reason": f"YES overpriced by {abs(edge_cents)}¢ — {details}",
                "suggested_price": no_price,
            }

        return {
            "signal": Signal.HOLD,
            "confidence": model_confidence,
            "reason": details,
        }
