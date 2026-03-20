"""
Kalshi API client with RSA-PSS authentication.
Handles all HTTP communication with the Kalshi Exchange API v2.
"""
import time
import base64
import logging
import requests
from pathlib import Path
from urllib.parse import urlparse

from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.backends import default_backend

import config

logger = logging.getLogger(__name__)


class KalshiClient:
    """Authenticated client for Kalshi Exchange API v2."""

    def __init__(self, key_id=None, private_key_path=None, base_url=None):
        self.key_id = key_id or config.KALSHI_API_KEY_ID
        self.base_url = base_url or config.KALSHI_BASE_URL
        self.session = requests.Session()

        pk_path = private_key_path or config.KALSHI_PRIVATE_KEY_PATH
        self._private_key = self._load_private_key(pk_path)

    # ── Auth ────────────────────────────────────────────────

    def _load_private_key(self, path):
        with open(path, "rb") as f:
            return serialization.load_pem_private_key(
                f.read(), password=None, backend=default_backend()
            )

    def _sign(self, timestamp_ms: int, method: str, path: str) -> str:
        message = f"{timestamp_ms}{method}{path}".encode("utf-8")
        signature = self._private_key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("utf-8")

    def _auth_headers(self, method: str, path: str) -> dict:
        ts = int(time.time() * 1000)
        sig = self._sign(ts, method, path)
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": str(ts),
            "KALSHI-ACCESS-SIGNATURE": sig,
        }

    # ── HTTP helpers ────────────────────────────────────────

    def _request(self, method, endpoint, params=None, json_body=None, auth=True):
        url = f"{self.base_url}{endpoint}"
        path = urlparse(url).path

        headers = {"Content-Type": "application/json"}
        if auth:
            headers.update(self._auth_headers(method.upper(), path))

        resp = self.session.request(
            method, url, params=params, json=json_body, headers=headers, timeout=30
        )

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 5))
            logger.warning(f"Rate limited. Waiting {retry_after}s...")
            time.sleep(retry_after)
            return self._request(method, endpoint, params, json_body, auth)

        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def get(self, endpoint, params=None, auth=True):
        return self._request("GET", endpoint, params=params, auth=auth)

    def post(self, endpoint, json_body=None, auth=True):
        return self._request("POST", endpoint, json_body=json_body, auth=auth)

    def delete(self, endpoint, params=None, auth=True):
        return self._request("DELETE", endpoint, params=params, auth=auth)

    def put(self, endpoint, json_body=None, auth=True):
        return self._request("PUT", endpoint, json_body=json_body, auth=auth)

    # ── Pagination helper ───────────────────────────────────

    def get_all(self, endpoint, params=None, auth=True, key=None, max_pages=50):
        """Fetch all pages of a paginated endpoint."""
        params = params or {}
        results = []
        for _ in range(max_pages):
            data = self.get(endpoint, params=params, auth=auth)
            if key and key in data:
                results.extend(data[key])
            elif isinstance(data, list):
                results.extend(data)

            cursor = data.get("cursor", "")
            if not cursor:
                break
            params["cursor"] = cursor

        return results

    # ── Markets & Events ────────────────────────────────────

    def get_events(self, **kwargs):
        """Get events. Pass status='open', with_nested_markets=True, etc."""
        return self.get("/events", params=kwargs, auth=False)

    def get_event(self, event_ticker, with_nested_markets=True):
        return self.get(
            f"/events/{event_ticker}",
            params={"with_nested_markets": with_nested_markets},
            auth=False,
        )

    def get_market_orderbook(self, ticker, depth=10):
        from parsing import parse_orderbook
        raw = self.get(f"/markets/{ticker}/orderbook", params={"depth": depth})
        return parse_orderbook(raw)

    def get_candlesticks(self, series_ticker, ticker, start_ts=None, end_ts=None, period=60):
        params = {"period_interval": period}
        if start_ts:
            params["start_ts"] = start_ts
        if end_ts:
            params["end_ts"] = end_ts
        return self.get(
            f"/series/{series_ticker}/markets/{ticker}/candlesticks",
            params=params,
            auth=False,
        )

    def get_trades(self, ticker=None, limit=100, **kwargs):
        params = {"limit": limit, **kwargs}
        if ticker:
            params["ticker"] = ticker
        return self.get("/markets/trades", params=params, auth=False)

    def get_series(self, series_ticker, include_volume=True):
        return self.get(
            f"/series/{series_ticker}",
            params={"include_volume": include_volume},
            auth=False,
        )

    # ── Portfolio ───────────────────────────────────────────

    def get_balance(self):
        return self.get("/portfolio/balance")

    def get_positions(self, **kwargs):
        return self.get("/portfolio/positions", params=kwargs)

    def get_fills(self, **kwargs):
        return self.get("/portfolio/fills", params=kwargs)

    def get_settlements(self, **kwargs):
        return self.get("/portfolio/settlements", params=kwargs)

    def get_orders(self, **kwargs):
        return self.get("/portfolio/orders", params=kwargs)

    # ── Trading ─────────────────────────────────────────────

    def place_order(self, ticker, side, count, price=None, order_type="limit", action="buy"):
        """
        Place an order.
        - ticker: market ticker (e.g., "KXBTC-25MAR14-T95000")
        - side: "yes" or "no"
        - count: number of contracts
        - price: price in cents (1-99 for limit orders) — converted to dollar string for API
        - order_type: "limit" or "market"
        - action: "buy" or "sell"
        """
        body = {
            "ticker": ticker,
            "action": action,
            "side": side,
            "type": order_type,
            "count": count,
        }
        if price is not None:
            # API expects integer cents with field name yes_price or no_price
            if side == "yes":
                body["yes_price"] = int(price)
            else:
                body["no_price"] = int(price)

        return self.post("/portfolio/orders", json_body=body)

    def cancel_order(self, order_id):
        return self.delete(f"/portfolio/orders/{order_id}")

    def get_order(self, order_id):
        return self.get(f"/portfolio/orders/{order_id}")

    # ── Exchange Info ───────────────────────────────────────

    def get_exchange_status(self):
        return self.get("/exchange/status", auth=False)

    def get_exchange_schedule(self):
        return self.get("/exchange/schedule", auth=False)
