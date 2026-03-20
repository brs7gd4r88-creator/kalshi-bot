"""
Chart Analyzer — Interprets technical indicators into actionable trading signals.

Secondary confirmation layer: when the BRTI price model predicts a direction,
the chart analyzer checks whether technical indicators agree before entering.
"""

import time
import logging

from database import get_brti_candles
from feature_engine import (
    rsi,
    macd_histogram,
    bollinger_position,
    ema_crossover,
    volume_ratio,
    price_roc,
)

logger = logging.getLogger(__name__)


class ChartSignal:
    """A single detected chart signal."""

    def __init__(self, name, direction, strength, detail):
        self.name = name              # e.g., "rsi_oversold"
        self.direction = direction    # "bullish" | "bearish"
        self.strength = strength      # 0-100
        self.detail = detail          # human-readable

    def __repr__(self):
        return f"<ChartSignal {self.name} {self.direction} str={self.strength}>"


class ChartAnalysis:
    """Result of chart analysis."""

    def __init__(self, trend, strength, signals, recommendation):
        self.trend = trend                # "bullish" | "bearish" | "neutral"
        self.strength = strength          # 0-100
        self.signals = signals            # list of ChartSignal
        self.recommendation = recommendation  # "enter_yes" | "enter_no" | "wait"
        self.bullish_count = sum(1 for s in signals if s.direction == "bullish")
        self.bearish_count = sum(1 for s in signals if s.direction == "bearish")

    def confirms(self, direction):
        """Does chart analysis confirm a predicted direction ('up' or 'down')?"""
        if direction == "up":
            return self.bullish_count > 0
        elif direction == "down":
            return self.bearish_count > 0
        return False

    def __repr__(self):
        return (
            f"<ChartAnalysis trend={self.trend} str={self.strength} "
            f"bull={self.bullish_count} bear={self.bearish_count} rec={self.recommendation}>"
        )


class ChartAnalyzer:
    """Reads candle data from DB, runs indicators, returns ChartAnalysis."""

    def analyze(self):
        """
        Run full chart analysis on recent BRTI candle data.

        Returns:
            ChartAnalysis or None if insufficient data.
        """
        now = int(time.time())
        since_ts = now - 7200  # last 2 hours

        candles_1m = get_brti_candles(60, since_ts=since_ts, limit=120)
        candles_5m = get_brti_candles(300, since_ts=since_ts, limit=24)
        candles_15m = get_brti_candles(900, since_ts=since_ts, limit=8)

        if len(candles_5m) < 10:
            logger.warning(
                f"Not enough 5m candles for chart analysis ({len(candles_5m)}/10)"
            )
            return None

        # Extract price/volume arrays from 5m candles (primary timeframe)
        closes = [c.get("close") or c.get("close_price") for c in candles_5m]
        volumes = [c["volume"] for c in candles_5m]

        signals = []

        # 1. RSI
        rsi_val = rsi(closes)
        if rsi_val is not None:
            if rsi_val < 30:
                signals.append(ChartSignal(
                    "rsi_oversold", "bullish", 70,
                    f"RSI {rsi_val:.1f} — oversold territory"
                ))
            elif rsi_val > 70:
                signals.append(ChartSignal(
                    "rsi_overbought", "bearish", 70,
                    f"RSI {rsi_val:.1f} — overbought territory"
                ))
            elif rsi_val < 40:
                signals.append(ChartSignal(
                    "rsi_leaning_low", "bullish", 40,
                    f"RSI {rsi_val:.1f} — leaning oversold"
                ))
            elif rsi_val > 60:
                signals.append(ChartSignal(
                    "rsi_leaning_high", "bearish", 40,
                    f"RSI {rsi_val:.1f} — leaning overbought"
                ))

        # 2. MACD histogram
        macd_val = macd_histogram(closes)
        if macd_val is not None:
            strength = min(abs(macd_val * 10), 60)
            if macd_val > 0:
                signals.append(ChartSignal(
                    "macd_bullish", "bullish", strength,
                    f"MACD histogram {macd_val:.4f} — positive momentum"
                ))
            elif macd_val < 0:
                signals.append(ChartSignal(
                    "macd_bearish", "bearish", strength,
                    f"MACD histogram {macd_val:.4f} — negative momentum"
                ))

        # 3. Bollinger Band position
        bb_val = bollinger_position(closes)
        if bb_val is not None:
            if bb_val < 0.1:
                signals.append(ChartSignal(
                    "bb_lower_touch", "bullish", 65,
                    f"BB position {bb_val:.2f} — near lower band"
                ))
            elif bb_val > 0.9:
                signals.append(ChartSignal(
                    "bb_upper_touch", "bearish", 65,
                    f"BB position {bb_val:.2f} — near upper band"
                ))

        # 4. EMA crossover
        ema_val = ema_crossover(closes)
        if ema_val is not None:
            if ema_val > 0:
                signals.append(ChartSignal(
                    "ema_bullish_cross", "bullish", 55,
                    f"EMA 8/21 ratio {ema_val:+.4f} — fast above slow"
                ))
            elif ema_val < 0:
                signals.append(ChartSignal(
                    "ema_bearish_cross", "bearish", 55,
                    f"EMA 8/21 ratio {ema_val:+.4f} — fast below slow"
                ))

        # 5. Volume spike — confirms direction of recent price move
        vol_val = volume_ratio(volumes)
        if vol_val is not None and vol_val > 2.0 and len(closes) >= 2:
            recent_move = closes[-1] - closes[-2]
            if recent_move > 0:
                signals.append(ChartSignal(
                    "volume_spike_up", "bullish", 50,
                    f"Volume ratio {vol_val:.1f}x with price rising"
                ))
            elif recent_move < 0:
                signals.append(ChartSignal(
                    "volume_spike_down", "bearish", 50,
                    f"Volume ratio {vol_val:.1f}x with price falling"
                ))

        # 6. Candle trend — last 5 candles
        if len(closes) >= 5:
            last5 = closes[-5:]
            up_count = sum(1 for i in range(1, len(last5)) if last5[i] > last5[i - 1])
            down_count = sum(1 for i in range(1, len(last5)) if last5[i] < last5[i - 1])
            if up_count >= 3:
                signals.append(ChartSignal(
                    "candle_trend_up", "bullish", 45,
                    f"{up_count}/4 recent candles closed higher"
                ))
            elif down_count >= 3:
                signals.append(ChartSignal(
                    "candle_trend_down", "bearish", 45,
                    f"{down_count}/4 recent candles closed lower"
                ))

        # 7. Price ROC
        roc_val = price_roc(closes, 5)
        if roc_val is not None:
            if roc_val > 0.001:  # >0.1%
                signals.append(ChartSignal(
                    "roc_positive", "bullish", 40,
                    f"5-period ROC {roc_val*100:.2f}% — upward momentum"
                ))
            elif roc_val < -0.001:  # <-0.1%
                signals.append(ChartSignal(
                    "roc_negative", "bearish", 40,
                    f"5-period ROC {roc_val*100:.2f}% — downward momentum"
                ))

        # Aggregate signals
        bullish = sum(1 for s in signals if s.direction == "bullish")
        bearish = sum(1 for s in signals if s.direction == "bearish")
        total = bullish + bearish

        if total == 0:
            return ChartAnalysis(
                trend="neutral", strength=0, signals=signals, recommendation="wait"
            )

        if bullish > bearish:
            trend = "bullish"
            recommendation = "enter_yes"
            strength = (bullish / total) * 100
        elif bearish > bullish:
            trend = "bearish"
            recommendation = "enter_no"
            strength = (bearish / total) * 100
        else:
            trend = "neutral"
            recommendation = "wait"
            strength = 50.0

        return ChartAnalysis(
            trend=trend,
            strength=round(strength, 1),
            signals=signals,
            recommendation=recommendation,
        )
