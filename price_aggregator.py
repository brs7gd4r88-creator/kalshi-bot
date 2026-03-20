"""
Price Aggregator — Polls multiple exchanges for real-time asset prices.

Generalized version of brti_aggregator.py that supports multiple assets (BTC, ETH).
Computes equal-weighted average across exchanges and stores to generic price tables.
"""
import time
import logging
import requests

import config
from database import save_price_tick, save_price_aggregate

logger = logging.getLogger(__name__)

# Timeout per exchange request (seconds)
REQUEST_TIMEOUT = 5

# Public ticker endpoints per asset — all return last trade price with no auth
EXCHANGE_ENDPOINTS = {
    "BTC": {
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
            "parse": lambda r: float(r.json()[6]),
        },
    },
    "ETH": {
        "bitstamp": {
            "url": "https://www.bitstamp.net/api/v2/ticker/ethusd/",
            "parse": lambda r: float(r.json()["last"]),
        },
        "coinbase": {
            "url": "https://api.coinbase.com/v2/prices/ETH-USD/spot",
            "parse": lambda r: float(r.json()["data"]["amount"]),
        },
        "kraken": {
            "url": "https://api.kraken.com/0/public/Ticker?pair=ETHUSD",
            "parse": lambda r: float(list(r.json()["result"].values())[0]["c"][0]),
        },
        "gemini": {
            "url": "https://api.gemini.com/v1/pubticker/ethusd",
            "parse": lambda r: float(r.json()["last"]),
        },
        "bitfinex": {
            "url": "https://api-pub.bitfinex.com/v2/ticker/tETHUSD",
            "parse": lambda r: float(r.json()[6]),
        },
    },
}


class PriceAggregator:
    """Polls exchange APIs and computes an equal-weighted price average for a given asset."""

    def __init__(self, asset="BTC"):
        self.asset = asset.upper()
        if self.asset not in EXCHANGE_ENDPOINTS:
            raise ValueError(f"Unsupported asset: {self.asset}. Supported: {list(EXCHANGE_ENDPOINTS.keys())}")
        self.exchanges = EXCHANGE_ENDPOINTS[self.asset]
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

        for name, info in self.exchanges.items():
            price, err = self.fetch_price(name, info)
            if price is not None:
                prices[name] = price
                self.last_prices[name] = price
                save_price_tick(self.asset, name, price, ts)
            else:
                errors[name] = err
                logger.warning(f"[{self.asset}] Exchange {name} failed: {err}")
                # Use last known price as fallback
                if name in self.last_prices:
                    prices[name] = self.last_prices[name]
                    logger.info(f"[{self.asset}] Using last known price for {name}: {self.last_prices[name]}")

        if len(prices) < config.HOURLY_MIN_EXCHANGES:
            logger.error(f"[{self.asset}] Only {len(prices)} exchanges responded (need {config.HOURLY_MIN_EXCHANGES})")
            return None

        aggregate = sum(prices.values()) / len(prices)
        self.last_aggregate = aggregate

        # Compute exchange dispersion (spread between highest and lowest)
        price_list = list(prices.values())
        dispersion = max(price_list) - min(price_list) if len(price_list) > 1 else 0.0

        save_price_aggregate(
            asset=self.asset,
            price=aggregate,
            num_exchanges=len(prices),
            dispersion=dispersion,
            ts=ts,
        )

        return {
            "ts": ts,
            "asset": self.asset,
            "prices": prices,
            "aggregate": aggregate,
            "dispersion": dispersion,
            "errors": errors,
        }

    def run_collector(self, interval=None, duration=None):
        """
        Continuously poll exchanges at the configured interval.

        Args:
            interval: seconds between polls (default: config.HOURLY_PRICE_POLL_INTERVAL)
            duration: total seconds to run (default: None = forever)
        """
        if interval is None:
            interval = config.HOURLY_PRICE_POLL_INTERVAL

        start = time.time()
        tick_count = 0

        print(f"\n  {self.asset} Price Collector — polling {len(self.exchanges)} exchanges every {interval}s")
        print(f"  Exchanges: {', '.join(self.exchanges.keys())}")
        print(f"  Press Ctrl+C to stop.\n")

        try:
            while True:
                result = self.tick()
                tick_count += 1

                if result:
                    prices_str = "  ".join(
                        f"{name}=${p:,.2f}" for name, p in sorted(result["prices"].items())
                    )
                    print(f"  [{tick_count}] {self.asset} avg=${result['aggregate']:,.2f}  disp=${result['dispersion']:.2f}  |  {prices_str}")
                else:
                    print(f"  [{tick_count}] {self.asset} SKIPPED — too few exchanges")

                if duration and (time.time() - start) >= duration:
                    break

                time.sleep(interval)
        except KeyboardInterrupt:
            print(f"\n\n  Stopped after {tick_count} ticks.\n")
