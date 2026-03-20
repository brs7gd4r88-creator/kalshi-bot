"""
BRTI Predictor — ML model wrapper with heuristic fallback.

Loads a pre-trained XGBoost model when available, otherwise uses a
rule-based heuristic that still captures the latency edge.
"""
import os
import json
import logging

import config
from feature_engine import FeatureEngine

logger = logging.getLogger(__name__)


class BRTIPredictor:
    """
    Predicts 15-minute BTC price direction.

    Output: probability 0-1 where >0.5 = UP.
    Uses XGBoost model if trained, heuristic fallback otherwise.
    """

    def __init__(self):
        self.model = None
        self.feature_engine = FeatureEngine()
        self._load_model()

    def _load_model(self):
        """Try to load XGBoost model from disk."""
        model_path = config.BRTI_MODEL_PATH
        if not os.path.exists(model_path):
            logger.info(f"No model at {model_path} — using heuristic fallback")
            return

        try:
            import xgboost as xgb
            self.model = xgb.XGBClassifier()
            self.model.load_model(model_path)
            logger.info(f"Loaded XGBoost model from {model_path}")
        except ImportError:
            logger.warning("xgboost not installed — using heuristic fallback")
        except Exception as e:
            logger.error(f"Failed to load model: {e}")

    def predict(self, features=None):
        """
        Predict 15-min BTC direction.

        Args:
            features: dict of feature_name -> value. If None, computes from latest DB data.

        Returns:
            {
                "probability": float (0-1, >0.5 = UP),
                "direction": "up" | "down",
                "confidence": float (0-1, distance from 0.5),
                "method": "xgboost" | "heuristic",
                "details": str,
            }
            or None if insufficient data.
        """
        if features is None:
            features, ts = self.feature_engine.compute_latest()
            if features is None:
                return None

        # XGBoost model is stale and overconfident — disabled until retrained
        # with fresh data. Heuristic reacts to live indicators.
        return self._predict_heuristic(features)

    def _predict_xgboost(self, features):
        """Predict using trained XGBoost model."""
        import numpy as np

        feature_names = FeatureEngine.FEATURE_NAMES
        vector = []
        for name in feature_names:
            val = features.get(name)
            vector.append(val if val is not None else 0.0)

        X = np.array([vector])
        prob = self.model.predict_proba(X)[0][1]  # probability of class 1 (UP)

        return {
            "probability": float(prob),
            "direction": "up" if prob > 0.5 else "down",
            "confidence": abs(prob - 0.5) * 2,
            "method": "xgboost",
            "details": f"XGBoost P(up)={prob:.3f}",
        }

    def _predict_heuristic(self, features):
        """
        Rule-based fallback — works from day 1 without training data.

        Votes from RSI, Bollinger Band position, and MACD.
        The majority vote determines direction, vote fraction = confidence.
        """
        votes_up = 0
        votes_down = 0
        reasons = []

        # RSI vote (use 1-min for fastest signal)
        rsi_val = features.get("rsi_14_1m")
        if rsi_val is not None:
            if rsi_val < 30:
                votes_up += 1
                reasons.append(f"RSI={rsi_val:.0f}<30 → UP")
            elif rsi_val > 70:
                votes_down += 1
                reasons.append(f"RSI={rsi_val:.0f}>70 → DOWN")

        # Bollinger Band position vote
        bb_val = features.get("bb_pos_1m")
        if bb_val is not None:
            if bb_val < 0.2:
                votes_up += 1
                reasons.append(f"BB={bb_val:.2f}<0.2 → UP")
            elif bb_val > 0.8:
                votes_down += 1
                reasons.append(f"BB={bb_val:.2f}>0.8 → DOWN")

        # MACD histogram vote
        macd_val = features.get("macd_hist_1m")
        if macd_val is not None:
            if macd_val > 0:
                votes_up += 1
                reasons.append(f"MACD={macd_val:.2f}>0 → UP")
            else:
                votes_down += 1
                reasons.append(f"MACD={macd_val:.2f}<0 → DOWN")

        # EMA crossover vote
        ema_val = features.get("ema_cross_8_21_1m")
        if ema_val is not None:
            if ema_val > 0:
                votes_up += 1
                reasons.append(f"EMA8/21={ema_val:.4f}>0 → UP")
            else:
                votes_down += 1
                reasons.append(f"EMA8/21={ema_val:.4f}<0 → DOWN")

        # ROC vote
        roc_val = features.get("roc_5_1m")
        if roc_val is not None:
            if roc_val > 0.001:
                votes_up += 1
                reasons.append(f"ROC5={roc_val:.4f}>0 → UP")
            elif roc_val < -0.001:
                votes_down += 1
                reasons.append(f"ROC5={roc_val:.4f}<0 → DOWN")

        total_votes = votes_up + votes_down
        if total_votes == 0:
            return {
                "probability": 0.5,
                "direction": "up",
                "confidence": 0.0,
                "method": "heuristic",
                "details": "No indicators triggered",
            }

        prob_up = votes_up / total_votes
        direction = "up" if prob_up >= 0.5 else "down"
        confidence = abs(prob_up - 0.5) * 2

        return {
            "probability": prob_up,
            "direction": direction,
            "confidence": confidence,
            "method": "heuristic",
            "details": f"Votes: {votes_up}UP/{votes_down}DOWN | " + "; ".join(reasons),
        }
