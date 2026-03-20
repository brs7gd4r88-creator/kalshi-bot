"""
Feature Engine — Builds technical indicators from BRTI tick data.

All features are ratios/percentages (no raw prices) so the model generalizes
across BTC price regimes. Pure Python math — no pandas or TA-Lib.
"""
import math
import time
import logging

import config
from database import (
    get_brti_aggregates_since,
    save_brti_candle,
    save_brti_features,
    get_brti_candles,
)

logger = logging.getLogger(__name__)


# ── Candle Building ──────────────────────────────────────────


def build_candles_from_ticks(ticks, period_seconds):
    """
    Group ticks into OHLCV candles of the given period.

    Args:
        ticks: list of dicts with 'price' and 'ts' keys, sorted by ts ascending
        period_seconds: candle width in seconds (60, 300, 900)

    Returns:
        list of candle dicts: {ts, open, high, low, close, volume, period}
    """
    if not ticks:
        return []

    candles = []
    current_start = (ticks[0]["ts"] // period_seconds) * period_seconds
    bucket = []

    for tick in ticks:
        tick_bucket = (tick["ts"] // period_seconds) * period_seconds
        if tick_bucket != current_start:
            if bucket:
                candles.append(_make_candle(bucket, current_start, period_seconds))
            current_start = tick_bucket
            bucket = [tick]
        else:
            bucket.append(tick)

    if bucket:
        candles.append(_make_candle(bucket, current_start, period_seconds))

    return candles


def _make_candle(ticks, ts, period):
    prices = [t["price"] for t in ticks]
    return {
        "ts": ts,
        "period": period,
        "open": prices[0],
        "high": max(prices),
        "low": min(prices),
        "close": prices[-1],
        "volume": len(ticks),
    }


# ── Technical Indicators (pure Python) ────────────────────────


def ema(values, period):
    """Exponential Moving Average."""
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    result = sum(values[:period]) / period  # SMA seed
    for v in values[period:]:
        result = v * k + result * (1 - k)
    return result


def sma(values, period):
    """Simple Moving Average of the last `period` values."""
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def rsi(closes, period=14):
    """Relative Strength Index (0-100)."""
    if len(closes) < period + 1:
        return None

    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))

    if len(gains) < period:
        return None

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def bollinger_position(closes, period=20, num_std=2.0):
    """
    Returns price position within Bollinger Bands as 0-1 ratio.
    0 = at lower band, 1 = at upper band, 0.5 = at SMA.
    """
    if len(closes) < period:
        return None

    window = closes[-period:]
    mid = sum(window) / period
    variance = sum((x - mid) ** 2 for x in window) / period
    std = math.sqrt(variance)

    if std == 0:
        return 0.5

    upper = mid + num_std * std
    lower = mid - num_std * std
    band_width = upper - lower

    if band_width == 0:
        return 0.5

    position = (closes[-1] - lower) / band_width
    return max(0.0, min(1.0, position))


def macd_histogram(closes, fast=12, slow=26, signal_period=9):
    """MACD histogram value (MACD line - signal line)."""
    if len(closes) < slow + signal_period:
        return None

    # Compute MACD line at each point
    macd_line = []
    for i in range(slow, len(closes) + 1):
        window = closes[:i]
        fast_ema = ema(window, fast)
        slow_ema = ema(window, slow)
        if fast_ema is not None and slow_ema is not None:
            macd_line.append(fast_ema - slow_ema)

    if len(macd_line) < signal_period:
        return None

    signal = ema(macd_line, signal_period)
    if signal is None:
        return None

    return macd_line[-1] - signal


def atr_percent(highs, lows, closes, period=14):
    """Average True Range as a percentage of current price."""
    if len(closes) < period + 1:
        return None

    true_ranges = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        true_ranges.append(tr)

    if len(true_ranges) < period:
        return None

    atr = sum(true_ranges[-period:]) / period
    if closes[-1] == 0:
        return None
    return atr / closes[-1]


def price_roc(closes, period):
    """Rate of Change: (current - N periods ago) / N periods ago."""
    if len(closes) <= period:
        return None
    if closes[-period - 1] == 0:
        return None
    return (closes[-1] - closes[-period - 1]) / closes[-period - 1]


def ema_crossover(closes, fast_period=8, slow_period=21):
    """
    EMA crossover signal.
    Returns ratio: fast_ema / slow_ema - 1.
    Positive = fast above slow (bullish), negative = bearish.
    """
    fast_val = ema(closes, fast_period)
    slow_val = ema(closes, slow_period)
    if fast_val is None or slow_val is None or slow_val == 0:
        return None
    return fast_val / slow_val - 1.0


def volume_ratio(volumes, short_period=5, long_period=20):
    """Ratio of short-term average volume to long-term average volume."""
    short = sma(volumes, short_period)
    long_val = sma(volumes, long_period)
    if short is None or long_val is None or long_val == 0:
        return None
    return short / long_val


# ── Feature Vector Builder ────────────────────────────────────


class FeatureEngine:
    """Computes feature vectors from stored BRTI candle data."""

    # These are the feature names in the order they appear in the vector
    FEATURE_NAMES = [
        # 1-min features
        "rsi_14_1m",
        "bb_pos_1m",
        "macd_hist_1m",
        "ema_cross_8_21_1m",
        "atr_pct_1m",
        "roc_5_1m",
        "roc_15_1m",
        "vol_ratio_1m",
        # 5-min features
        "rsi_14_5m",
        "bb_pos_5m",
        "macd_hist_5m",
        "ema_cross_8_21_5m",
        "atr_pct_5m",
        "roc_5_5m",
        "roc_15_5m",
        "vol_ratio_5m",
        # 15-min features
        "rsi_14_15m",
        "bb_pos_15m",
        "macd_hist_15m",
        "ema_cross_8_21_15m",
        "atr_pct_15m",
        "roc_5_15m",
        "roc_15_15m",
        "vol_ratio_15m",
        # Cross-exchange
        "exchange_dispersion_pct",
        # On-chain (from Codex API)
        "onchain_buy_sell_ratio",
        "onchain_wallet_ratio",
        "onchain_change_1h",
        "onchain_change_4h",
        "onchain_txn_intensity",
    ]

    def compute_from_candles(self, candles_1m, candles_5m, candles_15m,
                             dispersion_pct=None, onchain=None):
        """
        Compute a full feature vector from candle data across 3 timeframes.

        Args:
            candles_1m: list of 1-min candle dicts (oldest first)
            candles_5m: list of 5-min candle dicts
            candles_15m: list of 15-min candle dicts
            dispersion_pct: exchange price dispersion as % of price
            onchain: dict of on-chain features from codex_client.get_onchain_features()

        Returns:
            dict mapping feature name -> value (None if insufficient data)
        """
        features = {}

        for suffix, candles in [("1m", candles_1m), ("5m", candles_5m), ("15m", candles_15m)]:
            closes = [c.get("close") or c.get("close_price") for c in candles]
            highs = [c.get("high") or c.get("high_price") for c in candles]
            lows = [c.get("low") or c.get("low_price") for c in candles]
            volumes = [c["volume"] for c in candles]

            features[f"rsi_14_{suffix}"] = rsi(closes)
            features[f"bb_pos_{suffix}"] = bollinger_position(closes)
            features[f"macd_hist_{suffix}"] = macd_histogram(closes)
            features[f"ema_cross_8_21_{suffix}"] = ema_crossover(closes)
            features[f"atr_pct_{suffix}"] = atr_percent(highs, lows, closes)
            features[f"roc_5_{suffix}"] = price_roc(closes, 5)
            features[f"roc_15_{suffix}"] = price_roc(closes, 15)
            features[f"vol_ratio_{suffix}"] = volume_ratio(volumes)

        features["exchange_dispersion_pct"] = dispersion_pct

        # On-chain features from Codex API
        if onchain:
            features["onchain_buy_sell_ratio"] = onchain.get("onchain_buy_sell_ratio")
            features["onchain_wallet_ratio"] = onchain.get("onchain_wallet_ratio")
            features["onchain_change_1h"] = onchain.get("onchain_change_1h")
            features["onchain_change_4h"] = onchain.get("onchain_change_4h")
            features["onchain_txn_intensity"] = onchain.get("onchain_txn_intensity")
        else:
            features["onchain_buy_sell_ratio"] = None
            features["onchain_wallet_ratio"] = None
            features["onchain_change_1h"] = None
            features["onchain_change_4h"] = None
            features["onchain_txn_intensity"] = None

        return features

    def compute_latest(self):
        """
        Compute feature vector from the most recent candle data in the DB.

        Returns:
            (features_dict, ts) or (None, None) if insufficient data
        """
        now = int(time.time())
        lookback = config.BRTI_FEATURE_LOOKBACK * 60  # convert minutes to seconds

        # Get candles for each timeframe
        candles_1m = get_brti_candles(60, since_ts=now - lookback)
        candles_5m = get_brti_candles(300, since_ts=now - lookback)
        candles_15m = get_brti_candles(900, since_ts=now - lookback)

        # Need minimum data for indicators
        if len(candles_1m) < 30:
            logger.warning(f"Not enough 1m candles ({len(candles_1m)}), need 30+")
            return None, None

        # Get latest dispersion
        aggregates = get_brti_aggregates_since(now - 60)
        dispersion_pct = None
        if aggregates:
            latest = aggregates[-1]
            if latest["price"] > 0:
                dispersion_pct = latest["dispersion"] / latest["price"]

        features = self.compute_from_candles(candles_1m, candles_5m, candles_15m, dispersion_pct)
        return features, now

    def build_and_store_candles(self):
        """
        Build candles from raw aggregate ticks and store to DB.
        Called periodically to keep candle data fresh.
        """
        now = int(time.time())
        lookback = config.BRTI_FEATURE_LOOKBACK * 60

        ticks = get_brti_aggregates_since(now - lookback)
        if not ticks:
            return 0

        stored = 0
        for period in [60, 300, 900]:
            candles = build_candles_from_ticks(ticks, period)
            for candle in candles:
                save_brti_candle(
                    period=candle["period"],
                    ts=candle["ts"],
                    open_price=candle["open"],
                    high_price=candle["high"],
                    low_price=candle["low"],
                    close_price=candle["close"],
                    volume=candle["volume"],
                )
                stored += 1

        return stored

    def compute_and_store(self):
        """Build candles, compute features, store to DB. Returns features or None."""
        self.build_and_store_candles()
        features, ts = self.compute_latest()
        if features and ts:
            save_brti_features(features, ts)
        return features
