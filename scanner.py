"""
Market scanner — finds active markets, detects price moves and volume spikes,
snapshots everything to the database, and triggers alerts.
"""
import time
import logging

import config
from client import KalshiClient
from parsing import parse_market
from database import (
    save_snapshot, get_latest_snapshot, save_alert,
    get_watchlist,
)

logger = logging.getLogger(__name__)


class MarketScanner:
    """Scans Kalshi markets for interesting activity."""

    def __init__(self, client: KalshiClient):
        self.client = client
        self.alert_callbacks = []

    def on_alert(self, callback):
        """Register a callback for when alerts fire. callback(alert_dict)."""
        self.alert_callbacks.append(callback)

    def _fire_alert(self, ticker, alert_type, message, data=None):
        save_alert(ticker, alert_type, message, data)
        alert = {
            "ticker": ticker,
            "type": alert_type,
            "message": message,
            "data": data,
            "ts": int(time.time()),
        }
        logger.info(f"ALERT [{alert_type}] {ticker}: {message}")
        for cb in self.alert_callbacks:
            try:
                cb(alert)
            except Exception as e:
                logger.error(f"Alert callback error: {e}")

    # ── Scanning ────────────────────────────────────────────

    def scan_events(self, status="open", limit=100, series_ticker=None):
        """
        Pull open events with nested markets, snapshot each market,
        check for price moves and volume spikes.

        Pass series_ticker to scan a specific series (e.g., "KXBTCD" for Bitcoin).
        Returns list of markets that triggered alerts.
        """
        triggered = []

        try:
            kwargs = dict(status=status, limit=limit, with_nested_markets=True)
            if series_ticker:
                kwargs["series_ticker"] = series_ticker
            data = self.client.get_events(**kwargs)
        except Exception as e:
            logger.error(f"Failed to fetch events: {e}")
            return triggered

        events = data.get("events", [])
        for event in events:
            event_ticker = event.get("event_ticker", "")
            markets = event.get("markets", [])
            if not markets:
                continue

            for raw_market in markets:
                m = parse_market(raw_market)
                ticker = m["ticker"]
                if not ticker:
                    continue

                save_snapshot(
                    ticker=ticker,
                    event_ticker=event_ticker,
                    title=m["title"],
                    yes_price=m["yes_price"],
                    no_price=m["no_price"],
                    volume=m["volume"],
                    open_interest=m["open_interest"],
                    status=m["status"],
                    close_time=m["close_time"],
                )

                prev = get_latest_snapshot(ticker)
                if prev and prev.get("yes_price"):
                    alerts = self._check_conditions(ticker, m["title"], prev, m)
                    triggered.extend(alerts)

        logger.info(f"Scanned {sum(len(e.get('markets', [])) for e in events)} markets across {len(events)} events")
        return triggered

    def scan_watchlist(self):
        """Scan only watchlisted markets for changes."""
        watchlist = get_watchlist()
        triggered = []

        for item in watchlist:
            ticker = item["ticker"]
            try:
                ob = self.client.get_market_orderbook(ticker, depth=5)
                yes_bid = ob.get("yes", [[]])[0][0] if ob.get("yes") else 0
                no_bid = ob.get("no", [[]])[0][0] if ob.get("no") else 0

                save_snapshot(
                    ticker=ticker,
                    event_ticker=item.get("event_ticker"),
                    title=item.get("title"),
                    yes_price=yes_bid,
                    no_price=no_bid,
                )

                prev = get_latest_snapshot(ticker)
                if prev and prev.get("yes_price"):
                    market_data = {
                        "yes_price": yes_bid,
                        "no_price": no_bid,
                        "volume": 0,
                        "title": item.get("title", ticker),
                    }
                    alerts = self._check_conditions(ticker, item.get("title", ticker), prev, market_data)
                    triggered.extend(alerts)

            except Exception as e:
                logger.error(f"Failed to scan watchlist market {ticker}: {e}")

        return triggered

    def _check_conditions(self, ticker, title, prev_snapshot, current_market):
        """Check alert conditions against previous snapshot."""
        alerts = []

        prev_yes = prev_snapshot.get("yes_price", 0) or 0
        curr_yes = current_market.get("yes_price", 0) or 0

        # Price movement alert
        if prev_yes > 0 and curr_yes > 0:
            move = abs(curr_yes - prev_yes)
            if move >= config.PRICE_MOVE_ALERT:
                direction = "UP" if curr_yes > prev_yes else "DOWN"
                msg = f"{title} — YES price moved {direction} {move}¢ ({prev_yes}→{curr_yes})"
                self._fire_alert(ticker, "price_move", msg, {
                    "prev": prev_yes, "current": curr_yes, "move": move, "direction": direction
                })
                alerts.append({"ticker": ticker, "type": "price_move", "message": msg})

        # Volume spike
        prev_vol = prev_snapshot.get("volume", 0) or 0
        curr_vol = current_market.get("volume", 0) or 0
        if prev_vol > config.MIN_VOLUME and curr_vol > 0:
            vol_ratio = curr_vol / max(prev_vol, 1)
            if vol_ratio >= config.VOLUME_SPIKE_MULTIPLIER:
                msg = f"{title} — Volume spike {vol_ratio:.1f}x ({prev_vol}→{curr_vol})"
                self._fire_alert(ticker, "volume_spike", msg, {
                    "prev_vol": prev_vol, "current_vol": curr_vol, "ratio": vol_ratio
                })
                alerts.append({"ticker": ticker, "type": "volume_spike", "message": msg})

        # Extreme price (close to 0 or 100 = high confidence)
        if curr_yes >= 90 or curr_yes <= 10:
            if curr_yes >= 90:
                msg = f"{title} — YES price at {curr_yes}¢ (high confidence YES)"
            else:
                msg = f"{title} — YES price at {curr_yes}¢ (high confidence NO)"
            self._fire_alert(ticker, "extreme_price", msg, {"price": curr_yes})
            alerts.append({"ticker": ticker, "type": "extreme_price", "message": msg})

        return alerts

    # ── Discovery ───────────────────────────────────────────

    def find_hot_markets(self, limit=20, series_ticker=None):
        """Find the most actively traded markets right now."""
        try:
            kwargs = dict(status="open", limit=200, with_nested_markets=True)
            if series_ticker:
                kwargs["series_ticker"] = series_ticker
            data = self.client.get_events(**kwargs)
        except Exception as e:
            logger.error(f"Failed to fetch events: {e}")
            return []

        markets = []
        for event in data.get("events", []):
            for raw_market in event.get("markets", []):
                m = parse_market(raw_market)
                if m["volume"] >= config.MIN_VOLUME:
                    markets.append(m)

        markets.sort(key=lambda m: m["volume"], reverse=True)
        return markets[:limit]

    def find_close_calls(self, limit=20, series_ticker=None):
        """Find markets where YES/NO are near 50/50 — contested markets."""
        try:
            kwargs = dict(status="open", limit=200, with_nested_markets=True)
            if series_ticker:
                kwargs["series_ticker"] = series_ticker
            data = self.client.get_events(**kwargs)
        except Exception as e:
            logger.error(f"Failed to fetch events: {e}")
            return []

        markets = []
        for event in data.get("events", []):
            for raw_market in event.get("markets", []):
                m = parse_market(raw_market)
                if m["volume"] >= config.MIN_VOLUME and 35 <= m["yes_price"] <= 65:
                    m["distance_from_50"] = abs(50 - m["yes_price"])
                    markets.append(m)

        markets.sort(key=lambda m: m["distance_from_50"])
        return markets[:limit]
