"""
Codex API Client — On-chain DeFi data for BTC via WBTC on Ethereum.

Provides data that centralized exchange APIs don't have:
- DEX buy/sell pressure (buy count vs sell count)
- On-chain volume and liquidity
- Unique wallet activity
- Price changes across multiple timeframes
- OHLCV candles from DEX trading

All data comes from WBTC (Wrapped Bitcoin) on Ethereum, which tracks BTC 1:1.
"""
import os
import time
import logging
import requests

logger = logging.getLogger(__name__)

CODEX_API = "https://graph.codex.io/graphql"
CODEX_KEY = os.environ.get("CODEX_API_KEY", "")

# WBTC on Ethereum mainnet
WBTC_ADDRESS = "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599"
WBTC_NETWORK = 1

HEADERS = {
    "Content-Type": "application/json",
    "Authorization": CODEX_KEY,
}

REQUEST_TIMEOUT = 10


def _query(graphql):
    """Execute a GraphQL query against Codex."""
    try:
        resp = requests.post(
            CODEX_API,
            headers=HEADERS,
            json={"query": graphql},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        if "errors" in data:
            logger.warning(f"Codex API errors: {data['errors']}")
            return None
        return data.get("data")
    except Exception as e:
        logger.warning(f"Codex API failed: {e}")
        return None


def get_wbtc_price():
    """Get current WBTC price in USD."""
    q = (
        '{ getTokenPrices(inputs: [{ address: "%s", networkId: %d }]) '
        '{ priceUsd } }' % (WBTC_ADDRESS, WBTC_NETWORK)
    )
    data = _query(q)
    if data and data.get("getTokenPrices"):
        return data["getTokenPrices"][0].get("priceUsd")
    return None


def get_wbtc_bars(resolution_minutes=5, hours_back=4):
    """
    Get WBTC OHLCV candles from DEX trading.

    Args:
        resolution_minutes: candle width (1, 5, 15, 60, etc.)
        hours_back: how many hours of data to fetch

    Returns:
        list of dicts with keys: ts, open, high, low, close, volume
    """
    now = int(time.time())
    since = now - (hours_back * 3600)
    q = (
        '{ getBars(symbol: "%s:%d", from: %d, to: %d, resolution: "%d") '
        '{ o h l c volume t } }' % (WBTC_ADDRESS, WBTC_NETWORK, since, now, resolution_minutes)
    )
    data = _query(q)
    if not data or not data.get("getBars"):
        return []

    bars = data["getBars"]
    # Codex returns parallel arrays, not array of objects
    opens = bars.get("o", [])
    highs = bars.get("h", [])
    lows = bars.get("l", [])
    closes = bars.get("c", [])
    volumes = bars.get("volume", [])
    timestamps = bars.get("t", [])

    result = []
    for i in range(len(timestamps)):
        result.append({
            "ts": timestamps[i],
            "open": opens[i] if i < len(opens) else 0,
            "high": highs[i] if i < len(highs) else 0,
            "low": lows[i] if i < len(lows) else 0,
            "close": closes[i] if i < len(closes) else 0,
            "volume": volumes[i] if i < len(volumes) else 0,
        })
    return result


def get_wbtc_onchain_metrics():
    """
    Get on-chain trading metrics for WBTC.

    Returns dict with:
        - buy_count_24h, sell_count_24h: number of buy/sell txns
        - unique_buys_24h, unique_sells_24h: unique wallets buying/selling
        - txn_count_24h: total transactions
        - volume_24h: 24h USD volume
        - change_1h, change_4h, change_12h, change_24h: price changes (%)
        - buy_sell_ratio: buys / sells (>1 = bullish pressure)
        - unique_wallet_ratio: unique buyers / unique sellers
    """
    q = (
        '{ filterTokens(filters: { network: [%d] }, '
        'rankings: { attribute: volume24, direction: DESC }, limit: 50) '
        '{ results { token { symbol address } volume24 priceUSD '
        'change1 change4 change12 change24 '
        'buyCount24 sellCount24 uniqueBuys24 uniqueSells24 txnCount24 } } }'
        % WBTC_NETWORK
    )
    data = _query(q)
    if not data or not data.get("filterTokens"):
        return None

    results = data["filterTokens"].get("results", [])
    for res in results:
        if res["token"]["symbol"] == "WBTC":
            buys = int(res.get("buyCount24") or 0)
            sells = int(res.get("sellCount24") or 0)
            unique_buys = int(res.get("uniqueBuys24") or 0)
            unique_sells = int(res.get("uniqueSells24") or 0)

            return {
                "price_usd": float(res.get("priceUSD") or 0),
                "volume_24h": float(res.get("volume24") or 0),
                "buy_count_24h": buys,
                "sell_count_24h": sells,
                "unique_buys_24h": unique_buys,
                "unique_sells_24h": unique_sells,
                "txn_count_24h": int(res.get("txnCount24") or 0),
                "change_1h": float(res.get("change1") or 0),
                "change_4h": float(res.get("change4") or 0),
                "change_12h": float(res.get("change12") or 0),
                "change_24h": float(res.get("change24") or 0),
                "buy_sell_ratio": buys / sells if sells > 0 else 1.0,
                "unique_wallet_ratio": unique_buys / unique_sells if unique_sells > 0 else 1.0,
            }
    return None


def get_onchain_features():
    """
    Compute on-chain features suitable for the ML model.

    Returns dict of normalized features (ratios, not raw counts):
        - onchain_buy_sell_ratio: buys/sells (>1 = bullish)
        - onchain_wallet_ratio: unique buyers/sellers (>1 = accumulation)
        - onchain_volume_usd: 24h DEX volume (for context, not a model feature)
        - onchain_change_1h: 1h price change %
        - onchain_change_4h: 4h price change %
        - onchain_txn_intensity: txns per hour (normalized)
    """
    metrics = get_wbtc_onchain_metrics()
    if not metrics:
        return None

    return {
        "onchain_buy_sell_ratio": metrics["buy_sell_ratio"],
        "onchain_wallet_ratio": metrics["unique_wallet_ratio"],
        "onchain_volume_usd": metrics["volume_24h"],
        "onchain_change_1h": metrics["change_1h"],
        "onchain_change_4h": metrics["change_4h"],
        "onchain_txn_intensity": metrics["txn_count_24h"] / 24.0,
    }
