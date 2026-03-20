"""
Edge finder — the brain of the bot.

Scans markets looking for actual edges, not just price moves.
An "edge" is when the math says a market is mispriced relative to
what the data tells us. This module finds those and scores them.

Edge types:
  1. Arbitrage: related markets that don't add up to 100%
  2. Orderbook imbalance: way more pressure on one side
  3. Spread capture: wide bid-ask you can sit in the middle of
  4. Momentum + volume: price moving hard WITH volume behind it
  5. Closing mispricing: markets near expiry with stale prices
"""
import time
import logging
import math
from datetime import datetime

from client import KalshiClient
from parsing import parse_market
from database import get_snapshots, save_snapshot

logger = logging.getLogger(__name__)


class Edge:
    """A detected edge opportunity."""

    def __init__(self, ticker, edge_type, score, side, price, count,
                 reason, event_ticker=None, details=None):
        self.ticker = ticker
        self.edge_type = edge_type
        self.score = score           # 0-100, higher = stronger edge
        self.side = side             # "yes" or "no"
        self.price = price           # suggested entry price in cents
        self.count = count           # suggested contract count
        self.reason = reason         # human-readable explanation
        self.event_ticker = event_ticker
        self.details = details or {}
        self.found_at = time.time()

    def __repr__(self):
        return f"Edge({self.edge_type} {self.ticker} {self.side}@{self.price}¢ score={self.score})"

    def to_dict(self):
        return {
            "ticker": self.ticker,
            "type": self.edge_type,
            "score": self.score,
            "side": self.side,
            "price": self.price,
            "count": self.count,
            "reason": self.reason,
            "event_ticker": self.event_ticker,
            "details": self.details,
            "found_at": self.found_at,
        }


class EdgeFinder:
    """Finds tradeable edges across Kalshi markets."""

    def __init__(self, client: KalshiClient):
        self.client = client
        self.min_edge_score = 30     # minimum score to report
        self.default_count = 5       # default contracts per trade

    @staticmethod
    def _classify_events(events: list) -> dict:
        """
        Classify events by actual time-to-close, not ordinal position.

        Categories:
          'expired'  — already closed
          '15m'      — closes within 60 minutes (near-expiry window)
          '1h'       — closes within 2-6 hours
          'long'     — closes later than 6 hours
        """
        from datetime import datetime
        event_times = []
        for ev in events:
            et = ev.get("event_ticker", "")
            ct = ev.get("close_time", "")
            if not ct:
                raw_markets = ev.get("markets", [])
                if raw_markets:
                    ct = (raw_markets[0].get("close_time", "")
                          or raw_markets[0].get("expected_expiration_time", ""))
            if ct and et:
                try:
                    close_dt = datetime.fromisoformat(ct.replace("Z", "+00:00"))
                    event_times.append((et, close_dt))
                except Exception:
                    pass
        if not event_times:
            return {}
        event_times.sort(key=lambda x: x[1])
        now = datetime.now(event_times[0][1].tzinfo)
        result = {}
        for et, close_dt in event_times:
            mins = (close_dt - now).total_seconds() / 60
            if mins < 0:
                result[et] = "expired"
            elif mins <= 60:
                result[et] = "15m"
            elif mins <= 360:
                result[et] = "1h"
            else:
                result[et] = "long"
        return result

    def scan_for_edges(self, series_ticker=None, limit=100, timeframe="all"):
        """
        Full scan: pull markets, run all edge detectors, return scored list.
        Returns list of Edge objects sorted by score (best first).
        """
        edges = []

        try:
            kwargs = dict(status="open", limit=limit, with_nested_markets=True)
            if series_ticker:
                kwargs["series_ticker"] = series_ticker
            data = self.client.get_events(**kwargs)
        except Exception as e:
            logger.error(f"Edge scan failed to fetch events: {e}")
            return edges

        # Classify events by timeframe
        event_classes = self._classify_events(data.get("events", []))

        events = data.get("events", [])
        for event in events:
            event_ticker = event.get("event_ticker", "")
            raw_markets = event.get("markets", [])
            if not raw_markets:
                continue

            # Filter by timeframe at event level
            if timeframe != "all":
                if event_classes.get(event_ticker, "unknown") != timeframe:
                    continue

            markets = [parse_market(m) for m in raw_markets]

            # Snapshot everything
            for m in markets:
                save_snapshot(
                    ticker=m["ticker"], event_ticker=event_ticker,
                    title=m["title"], yes_price=m["yes_price"],
                    no_price=m["no_price"], volume=m["volume"],
                    open_interest=m["open_interest"], status=m["status"],
                    close_time=m["close_time"],
                )

            # Run edge detectors on each market
            for m in markets:
                if m["yes_price"] <= 0 and m["no_price"] <= 0:
                    continue

                found = self._detect_all_edges(m, markets, event_ticker)
                edges.extend(found)

            # Run cross-market arbitrage on the whole event
            arb_edges = self._detect_arbitrage(markets, event_ticker)
            edges.extend(arb_edges)

        # Filter by minimum score and sort
        edges = [e for e in edges if e.score >= self.min_edge_score]
        edges.sort(key=lambda e: e.score, reverse=True)

        logger.info(f"Edge scan found {len(edges)} edges across {len(events)} events")
        return edges

    def _detect_all_edges(self, market, all_event_markets, event_ticker):
        """Run all single-market edge detectors."""
        edges = []
        ticker = market["ticker"]

        # 1. Orderbook imbalance
        edge = self._check_orderbook_imbalance(ticker, market, event_ticker)
        if edge:
            edges.append(edge)

        # 2. Spread capture
        edge = self._check_spread_capture(ticker, market, event_ticker)
        if edge:
            edges.append(edge)

        # 3. Momentum with volume
        edge = self._check_momentum_volume(ticker, market, event_ticker)
        if edge:
            edges.append(edge)

        # 4. Closing mispricing
        edge = self._check_closing_mispricing(ticker, market, event_ticker)
        if edge:
            edges.append(edge)

        return edges

    # ── Edge Detectors ──────────────────────────────────────

    def _check_orderbook_imbalance(self, ticker, market, event_ticker):
        """
        If the orderbook has way more size on one side than the other,
        the price is likely to move toward the heavier side.
        """
        try:
            ob = self.client.get_market_orderbook(ticker, depth=5)
        except Exception:
            return None

        yes_levels = ob.get("yes", [])
        no_levels = ob.get("no", [])

        if not yes_levels or not no_levels:
            return None

        yes_total = sum(level[1] for level in yes_levels if len(level) > 1)
        no_total = sum(level[1] for level in no_levels if len(level) > 1)

        if yes_total == 0 or no_total == 0:
            return None

        ratio = yes_total / no_total
        imbalance = max(ratio, 1 / ratio)

        if imbalance < 2.5:
            return None

        # Score: 2.5x = 30, 5x = 50, 10x+ = 70
        score = min(int(imbalance * 12), 70)

        if ratio > 1:
            # More YES buyers — price likely going up
            best_yes = yes_levels[0][0]
            return Edge(
                ticker=ticker, edge_type="ob_imbalance", score=score,
                side="yes", price=best_yes, count=self.default_count,
                reason=f"Orderbook imbalance {imbalance:.1f}x toward YES ({yes_total} vs {no_total})",
                event_ticker=event_ticker,
                details={"yes_size": yes_total, "no_size": no_total, "ratio": ratio},
            )
        else:
            best_no = no_levels[0][0]
            return Edge(
                ticker=ticker, edge_type="ob_imbalance", score=score,
                side="no", price=best_no, count=self.default_count,
                reason=f"Orderbook imbalance {imbalance:.1f}x toward NO ({no_total} vs {yes_total})",
                event_ticker=event_ticker,
                details={"yes_size": yes_total, "no_size": no_total, "ratio": ratio},
            )

    def _check_spread_capture(self, ticker, market, event_ticker):
        """
        Wide bid-ask spread = you can place a limit order in the middle
        and likely get filled with a built-in edge.
        """
        try:
            ob = self.client.get_market_orderbook(ticker, depth=3)
        except Exception:
            return None

        yes_levels = ob.get("yes", [])
        no_levels = ob.get("no", [])

        if not yes_levels or not no_levels:
            return None

        best_yes_bid = yes_levels[0][0]
        best_no_bid = no_levels[0][0]

        # Implied YES ask = 100 - best NO bid
        implied_yes_ask = 100 - best_no_bid
        spread = implied_yes_ask - best_yes_bid

        if spread < 5:
            return None

        # Score: 5¢ spread = 25, 10¢ = 40, 20¢+ = 60
        score = min(int(spread * 3), 60)

        midpoint = (best_yes_bid + implied_yes_ask) // 2

        if midpoint <= 50:
            return Edge(
                ticker=ticker, edge_type="spread", score=score,
                side="yes", price=best_yes_bid + (spread // 3),
                count=self.default_count,
                reason=f"Wide spread {spread}¢ (bid {best_yes_bid}¢ / ask {implied_yes_ask}¢) — midpoint {midpoint}¢",
                event_ticker=event_ticker,
                details={"spread": spread, "yes_bid": best_yes_bid, "yes_ask": implied_yes_ask},
            )
        else:
            return Edge(
                ticker=ticker, edge_type="spread", score=score,
                side="no", price=best_no_bid + (spread // 3),
                count=self.default_count,
                reason=f"Wide spread {spread}¢ (bid {best_yes_bid}¢ / ask {implied_yes_ask}¢) — midpoint {midpoint}¢",
                event_ticker=event_ticker,
                details={"spread": spread, "yes_bid": best_yes_bid, "yes_ask": implied_yes_ask},
            )

    def _check_momentum_volume(self, ticker, market, event_ticker):
        """
        Price moving consistently in one direction WITH increasing volume
        is much stronger than price moves alone. This is the confirmation.
        """
        snapshots = get_snapshots(ticker, limit=8)
        if len(snapshots) < 4:
            return None

        snapshots.reverse()  # chronological
        prices = [s["yes_price"] for s in snapshots if s.get("yes_price")]
        volumes = [s.get("volume", 0) or 0 for s in snapshots]

        if len(prices) < 4:
            return None

        # Check direction consistency
        moves = [prices[i] - prices[i - 1] for i in range(1, len(prices))]
        up_moves = sum(1 for m in moves if m > 0)
        down_moves = sum(1 for m in moves if m < 0)
        total_move = prices[-1] - prices[0]

        if abs(total_move) < 3:
            return None

        # Check if direction is mostly consistent (75%+)
        move_count = len(moves)
        if up_moves / move_count < 0.75 and down_moves / move_count < 0.75:
            return None

        # Check volume trend (should be increasing or at least stable)
        recent_vol = volumes[-1] if volumes else 0
        if recent_vol < 50:
            return None

        # Score based on move size + volume
        move_score = min(abs(total_move) * 4, 40)
        vol_score = min(recent_vol // 500, 30)
        score = move_score + vol_score

        current_price = prices[-1]

        if total_move > 0:
            return Edge(
                ticker=ticker, edge_type="momentum", score=score,
                side="yes", price=current_price, count=self.default_count,
                reason=f"Momentum UP +{total_move}¢ over {len(prices)} snapshots, vol={recent_vol}",
                event_ticker=event_ticker,
                details={"total_move": total_move, "volume": recent_vol, "snapshots": len(prices)},
            )
        else:
            return Edge(
                ticker=ticker, edge_type="momentum", score=score,
                side="no", price=100 - current_price, count=self.default_count,
                reason=f"Momentum DOWN {total_move}¢ over {len(prices)} snapshots, vol={recent_vol}",
                event_ticker=event_ticker,
                details={"total_move": total_move, "volume": recent_vol, "snapshots": len(prices)},
            )

    def _check_closing_mispricing(self, ticker, market, event_ticker):
        """
        Markets near expiry sometimes have stale prices that don't reflect
        current reality. If a market closes soon and the price hasn't moved
        but the underlying has, that's an edge.
        """
        close_time_str = market.get("close_time", "")
        if not close_time_str:
            return None

        try:
            close_time = datetime.fromisoformat(close_time_str.replace("Z", "+00:00"))
            now = datetime.now(close_time.tzinfo)
            hours_to_close = (close_time - now).total_seconds() / 3600
        except Exception:
            return None

        # Only interested in markets closing within 6 hours
        if hours_to_close > 6 or hours_to_close < 0:
            return None

        yes_price = market.get("yes_price", 0)
        volume = market.get("volume", 0)

        # Near-closing markets with extreme prices are likely correct
        # We're looking for mid-range prices near close — that's unusual
        if 20 <= yes_price <= 80 and volume < 200:
            # Low volume + mid-range price + closing soon = possibly stale
            urgency_score = max(0, int((6 - hours_to_close) * 8))
            mid_score = 30 - abs(50 - yes_price)  # closer to 50 = more uncertain
            score = urgency_score + mid_score

            return Edge(
                ticker=ticker, edge_type="closing", score=min(score, 55),
                side="yes" if yes_price < 50 else "no",
                price=yes_price if yes_price < 50 else (100 - yes_price),
                count=self.default_count,
                reason=f"Closing in {hours_to_close:.1f}h, price at {yes_price}¢ with low volume ({volume})",
                event_ticker=event_ticker,
                details={"hours_to_close": hours_to_close, "volume": volume},
            )

        return None

    def _detect_arbitrage(self, markets, event_ticker):
        """
        In multi-outcome events (like "Who will win X?"), the YES prices
        across all markets should sum to roughly 100. If they don't,
        there's free money on the table.

        Example: If candidate A = 40¢, B = 30¢, C = 20¢, D = 15¢
        That's 105¢ total. You could theoretically sell all of them
        and pocket 5¢ guaranteed.

        NOTE: This only works for mutually exclusive events (elections,
        "which range" markets). It does NOT work for "above/below"
        threshold markets (like KXBTCD Bitcoin above $X) because
        multiple can be true simultaneously.
        """
        edges = []

        # Only works for events with multiple markets
        if len(markets) < 3:
            return edges

        # Skip "above/below" threshold events — they're NOT mutually exclusive.
        # These typically have tickers with "-T" followed by a number (threshold).
        # In KXBTCD, "Bitcoin above $70,000" and "Bitcoin above $69,000" can both be YES.
        tickers = [m.get("ticker", "") for m in markets]
        if any("-T" in t for t in tickers):
            # Check if most markets have threshold patterns — that means this
            # is an above/below event, not a mutually exclusive one
            threshold_count = sum(1 for t in tickers if "-T" in t)
            if threshold_count > len(tickers) * 0.5:
                return edges

        # Get markets with actual prices
        priced = [m for m in markets if m.get("yes_price", 0) > 0]
        if len(priced) < 3:
            return edges

        total_yes = sum(m["yes_price"] for m in priced)

        # If total is close to 100, no arbitrage
        deviation = abs(total_yes - 100)
        if deviation < 5:
            return edges

        # Score based on deviation size
        score = min(int(deviation * 3), 80)

        if total_yes > 105:
            # Overpriced: total > 100 means selling all outcomes is profitable
            # Find the most overpriced ones
            priced.sort(key=lambda m: m["yes_price"], reverse=True)
            for m in priced[:3]:
                if m["yes_price"] > 10:
                    edges.append(Edge(
                        ticker=m["ticker"], edge_type="arbitrage", score=score,
                        side="no", price=100 - m["yes_price"] + 1,
                        count=self.default_count,
                        reason=f"Event overpriced (total {total_yes}¢ > 100¢) — sell YES / buy NO on {m['ticker']}",
                        event_ticker=event_ticker,
                        details={"total_yes": total_yes, "deviation": deviation, "market_count": len(priced)},
                    ))

        elif total_yes < 95:
            # Underpriced: total < 100 means buying all outcomes has guaranteed upside
            # Find the cheapest (most underpriced)
            priced.sort(key=lambda m: m["yes_price"])
            for m in priced[:3]:
                if m["yes_price"] < 90:
                    edges.append(Edge(
                        ticker=m["ticker"], edge_type="arbitrage", score=score,
                        side="yes", price=m["yes_price"],
                        count=self.default_count,
                        reason=f"Event underpriced (total {total_yes}¢ < 100¢) — buy YES on {m['ticker']}",
                        event_ticker=event_ticker,
                        details={"total_yes": total_yes, "deviation": deviation, "market_count": len(priced)},
                    ))

        return edges
