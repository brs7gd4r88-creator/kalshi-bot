"""
BRTI Aggregator — Polls the 5 CME CF BRTI-constituent exchanges for real-time BTC prices.

Exchanges: Bitstamp, Coinbase, Kraken, Gemini, Paxos (itBit)
All use public REST endpoints — no API keys needed.
Computes equal-weighted average as a BRTI approximation.
"""
import time
import logging
import requests

import config
from database import save_brti_tick, save_brti_aggregate

logger = logging.getLogger(__name__)

# Public ticker endpoints — all return last trade price with no auth
EXCHANGES = {
    "bitstamp": {
        "url": "https://www.bitstamp.net/api/v2/ticker/btcusd/",
        "parse": lambda r: float(r.json()["last"]),
    },
    "coinbase": {
        "url": "https://api.coinbase.com/v2/prices/BTC-USD/spot",
        "parse": lambda r: float(r.json()["data"]["amount"]),
    },
    "kraken": {
        "url": "https://api.kraken.com/0/public/Ticker?pair=XBTUSD",
        "parse": lambda r: float(list(r.json()["result"].values())[0]["c"][0]),
    },
    "gemini": {
        "url": "https://api.gemini.com/v1/pubticker/btcusd",
        "parse": lambda r: float(r.json()["last"]),
    },
    "bitfinex": {
        "url": "https://api-pub.bitfinex.com/v2/ticker/tBTCUSD",
        "parse": lambda r: float(r.json()[6]),  # index 6 = last price
    },
}

# Timeout per exchange request (seconds)
REQUEST_TIMEOUT = 5


class BRTIAggregator:
    """Polls exchange APIs and computes an equal-weighted BTC price average."""

    def __init__(self):
        self.last_prices = {}  # exchange -> last known price
        self.last_aggregate = None

    def fetch_price(self, name, info):
        """Fetch price from a single exchange. Returns (price, None) or (None, error)."""
        try:
            resp = requests.get(info["url"], timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            price = info["parse"](resp)
            return price, None
        except Exception as e:
            return None, str(e)

    def tick(self):
        """
        Poll all exchanges, compute aggregate, store to DB.

        Returns dict with exchange prices and aggregate, or None if too few exchanges responded.
        """
        ts = int(time.time())
        prices = {}
        errors = {}

        for name, info in EXCHANGES.items():
            price, err = self.fetch_price(name, info)
            if price is not None:
                prices[name] = price
                self.last_prices[name] = price
                save_brti_tick(name, price, ts)
            else:
                errors[name] = err
                logger.warning(f"Exchange {name} failed: {err}")
                # Use last known price as fallback
                if name in self.last_prices:
                    prices[name] = self.last_prices[name]
                    logger.info(f"Using last known price for {name}: {self.last_prices[name]}")

        if len(prices) < config.BRTI_MIN_EXCHANGES:
            logger.error(f"Only {len(prices)} exchanges responded (need {config.BRTI_MIN_EXCHANGES})")
            return None

        aggregate = sum(prices.values()) / len(prices)
        self.last_aggregate = aggregate

        # Compute exchange dispersion (spread between highest and lowest)
        price_list = list(prices.values())
        dispersion = max(price_list) - min(price_list) if len(price_list) > 1 else 0.0

        save_brti_aggregate(
            price=aggregate,
            num_exchanges=len(prices),
            dispersion=dispersion,
            ts=ts,
        )

        return {
            "ts": ts,
            "prices": prices,
            "aggregate": aggregate,
            "dispersion": dispersion,
            "errors": errors,
        }

    def run_collector(self, interval=None, duration=None):
        """
        Continuously poll exchanges at the configured interval.

        Args:
            interval: seconds between polls (default: config.BRTI_POLL_INTERVAL)
            duration: total seconds to run (default: None = forever)
        """
        if interval is None:
            interval = config.BRTI_POLL_INTERVAL

        start = time.time()
        tick_count = 0

        print(f"\n  BRTI Collector — polling {len(EXCHANGES)} exchanges every {interval}s")
        print(f"  Exchanges: {', '.join(EXCHANGES.keys())}")
        print(f"  Press Ctrl+C to stop.\n")

        try:
            while True:
                result = self.tick()
                tick_count += 1

                if result:
                    prices_str = "  ".join(
                        f"{name}=${p:,.2f}" for name, p in sorted(result["prices"].items())
                    )
                    print(f"  [{tick_count}] avg=${result['aggregate']:,.2f}  disp=${result['dispersion']:.2f}  |  {prices_str}")
                else:
                    print(f"  [{tick_count}] SKIPPED — too few exchanges")

                if duration and (time.time() - start) >= duration:
                    break

                time.sleep(interval)
        except KeyboardInterrupt:
            print(f"\n\n  Stopped after {tick_count} ticks.\n")
