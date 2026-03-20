#!/usr/bin/env python3
"""
BTC Intelligence Dashboard — Everything you need to know about Bitcoin, live.

Usage:
    python3 dashboard.py [--port 8050]

Opens in your browser at http://localhost:8050
"""
import sys
import os
import time
import json
import math
import threading
import logging
from datetime import datetime, timedelta

import requests
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import dash
from dash import dcc, html, Input, Output, State, callback_context
import dash_bootstrap_components as dbc

# Add kalshi-bot to path for our modules
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config
from database import init_db, get_db

logging.basicConfig(level=logging.WARNING)

# ─── Live Price Fetcher ──────────────────────────────────────────────────────

EXCHANGES = {
    "bitstamp": {
        "url": "https://www.bitstamp.net/api/v2/ticker/btcusd/",
        "parse": lambda r: {
            "last": float(r["last"]),
            "bid": float(r["bid"]),
            "ask": float(r["ask"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "volume": float(r["volume"]),
            "vwap": float(r["vwap"]),
        },
    },
    "coinbase": {
        "url": "https://api.coinbase.com/v2/prices/BTC-USD/spot",
        "parse": lambda r: {"last": float(r["data"]["amount"])},
    },
    "kraken": {
        "url": "https://api.kraken.com/0/public/Ticker?pair=XBTUSD",
        "parse": lambda r: {
            "last": float(list(r["result"].values())[0]["c"][0]),
            "bid": float(list(r["result"].values())[0]["b"][0]),
            "ask": float(list(r["result"].values())[0]["a"][0]),
            "high": float(list(r["result"].values())[0]["h"][1]),
            "low": float(list(r["result"].values())[0]["l"][1]),
            "volume": float(list(r["result"].values())[0]["v"][1]),
        },
    },
    "gemini": {
        "url": "https://api.gemini.com/v1/pubticker/btcusd",
        "parse": lambda r: {
            "last": float(r["last"]),
            "bid": float(r["bid"]),
            "ask": float(r["ask"]),
            "volume": float(r["volume"].get("BTC", 0)) if isinstance(r.get("volume"), dict) else 0,
        },
    },
    "bitfinex": {
        "url": "https://api-pub.bitfinex.com/v2/ticker/tBTCUSD",
        "parse": lambda r: {
            "last": float(r[6]),
            "bid": float(r[0]),
            "ask": float(r[2]),
            "high": float(r[8]),
            "low": float(r[9]),
            "volume": float(r[7]),
        },
    },
}


class LiveData:
    """Thread-safe live price data store."""

    def __init__(self):
        self.prices = {}  # exchange -> {last, bid, ask, ...}
        self.history = []  # [{ts, price, prices: {exchange: price}}]
        self.lock = threading.Lock()
        self._running = True

    def fetch_all(self):
        """Fetch from all exchanges."""
        for name, info in EXCHANGES.items():
            try:
                resp = requests.get(info["url"], timeout=5)
                resp.raise_for_status()
                data = info["parse"](resp.json())
                with self.lock:
                    self.prices[name] = data
                    self.prices[name]["ts"] = time.time()
            except Exception:
                pass

        with self.lock:
            active = {k: v["last"] for k, v in self.prices.items()
                      if "last" in v and time.time() - v.get("ts", 0) < 30}
            if active:
                avg = sum(active.values()) / len(active)
                self.history.append({
                    "ts": time.time(),
                    "price": avg,
                    "prices": dict(active),
                })
                # Keep 4 hours of history
                cutoff = time.time() - 14400
                self.history = [h for h in self.history if h["ts"] >= cutoff]

    def run_loop(self, interval=3):
        """Background polling loop."""
        while self._running:
            self.fetch_all()
            time.sleep(interval)

    def get_snapshot(self):
        with self.lock:
            return dict(self.prices), list(self.history)


# Start background fetcher
live_data = LiveData()
fetch_thread = threading.Thread(target=live_data.run_loop, daemon=True)
fetch_thread.start()

# ─── Load Historical Data ────────────────────────────────────────────────────


def load_candles(period=60, hours=24):
    """Load candles from DB."""
    try:
        init_db()
        conn = get_db()
        since = int(time.time()) - (hours * 3600)
        rows = conn.execute(
            "SELECT * FROM brti_candles WHERE period=? AND ts>=? ORDER BY ts",
            (period, since),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def load_features(hours=24):
    """Load computed features from DB."""
    try:
        conn = get_db()
        since = int(time.time()) - (hours * 3600)
        rows = conn.execute(
            "SELECT * FROM brti_features WHERE ts>=? ORDER BY ts", (since,)
        ).fetchall()
        conn.close()
        result = []
        for r in rows:
            d = dict(r)
            d["features"] = json.loads(d["features_json"])
            result.append(d)
        return result
    except Exception:
        return []


# ─── Predictor ────────────────────────────────────────────────────────────────

try:
    from feature_engine import FeatureEngine, build_candles_from_ticks
    from predictor import BRTIPredictor
    _predictor = BRTIPredictor()
    _engine = FeatureEngine()
    _predictor_available = True
except Exception:
    _predictor_available = False
    _predictor = None
    _engine = None

try:
    from codex_client import get_wbtc_onchain_metrics, get_onchain_features, get_wbtc_bars
    _codex_available = True
except Exception:
    _codex_available = False

# Cache on-chain data (rate limit friendly — refresh every 30s)
_onchain_cache = {"data": None, "ts": 0}
_onchain_bars_cache = {"data": [], "ts": 0}

def _get_onchain_cached():
    now = time.time()
    if now - _onchain_cache["ts"] > 30:
        try:
            _onchain_cache["data"] = get_wbtc_onchain_metrics() if _codex_available else None
            _onchain_cache["ts"] = now
        except Exception:
            pass
    return _onchain_cache["data"]

def _get_onchain_bars_cached():
    now = time.time()
    if now - _onchain_bars_cache["ts"] > 60:
        try:
            _onchain_bars_cache["data"] = get_wbtc_bars(5, 4) if _codex_available else []
            _onchain_bars_cache["ts"] = now
        except Exception:
            pass
    return _onchain_bars_cache["data"]


def run_prediction(history):
    """Run predictor on live price history."""
    if not _predictor_available or len(history) < 60:
        return None
    try:
        ticks = [{"price": h["price"], "ts": int(h["ts"])} for h in history]
        c1 = build_candles_from_ticks(ticks, 60)
        c5 = build_candles_from_ticks(ticks, 300)
        c15 = build_candles_from_ticks(ticks, 900)
        if len(c1) < 3:
            return None
        features = _engine.compute_from_candles(c1, c5, c15)
        return _predictor.predict(features)
    except Exception:
        return None


# ─── Dashboard App ────────────────────────────────────────────────────────────

app = dash.Dash(
    __name__,
    external_stylesheets=[dbc.themes.CYBORG],
    title="BTC Intelligence Dashboard",
    update_title=None,
)

# Colors
UP_COLOR = "#00d4aa"
DOWN_COLOR = "#ff4757"
BG_COLOR = "#0a0a0a"
CARD_BG = "#141414"
GRID_COLOR = "#1a1a2e"
TEXT_DIM = "#666680"


def make_card(title, children, id_suffix=""):
    return dbc.Card(
        [
            dbc.CardHeader(title, style={"backgroundColor": "#1a1a2e", "color": "#fff",
                                         "fontWeight": "bold", "fontSize": "0.85rem",
                                         "padding": "8px 12px"}),
            dbc.CardBody(children, style={"backgroundColor": CARD_BG, "padding": "8px"}),
        ],
        style={"backgroundColor": CARD_BG, "border": "1px solid #1a1a2e",
               "borderRadius": "8px", "marginBottom": "8px"},
    )


app.layout = dbc.Container(
    [
        # Header
        dbc.Row(
            dbc.Col(
                html.Div([
                    html.H2("BTC INTELLIGENCE", style={"color": "#fff", "margin": 0,
                                                        "fontWeight": 900, "letterSpacing": "2px"}),
                    html.Span("LIVE", style={"color": UP_COLOR, "fontSize": "0.8rem",
                                              "marginLeft": "12px", "fontWeight": "bold"}),
                ], style={"display": "flex", "alignItems": "center", "padding": "12px 0"}),
            ),
        ),

        # Row 1: Price + Gauge + Prediction
        dbc.Row([
            dbc.Col(html.Div(id="price-display"), width=4),
            dbc.Col(html.Div(id="gauge-display"), width=4),
            dbc.Col(html.Div(id="prediction-display"), width=4),
        ], className="mb-2"),

        # Row 2: SIGNALS
        dbc.Row([
            dbc.Col(html.Div(id="signals-display"), width=12),
        ], className="mb-2"),

        # Row 3: Main price chart + Exchange comparison
        dbc.Row([
            dbc.Col(make_card("PRICE ACTION", [dcc.Graph(id="main-chart", style={"height": "350px"})]), width=8),
            dbc.Col(make_card("EXCHANGE SPREAD", [dcc.Graph(id="exchange-chart", style={"height": "350px"})]), width=4),
        ], className="mb-2"),

        # Row 3: 3D surface + Heatmap + Momentum
        dbc.Row([
            dbc.Col(make_card("3D PRICE LANDSCAPE", [dcc.Graph(id="surface-chart", style={"height": "380px"})]), width=4),
            dbc.Col(make_card("VOLATILITY HEATMAP", [dcc.Graph(id="heatmap-chart", style={"height": "380px"})]), width=4),
            dbc.Col(make_card("MOMENTUM RADAR", [dcc.Graph(id="radar-chart", style={"height": "380px"})]), width=4),
        ], className="mb-2"),

        # Row 4: On-chain Intelligence
        dbc.Row([
            dbc.Col(html.Div(id="onchain-display"), width=4),
            dbc.Col(make_card("ON-CHAIN BUY/SELL PRESSURE", [dcc.Graph(id="onchain-chart", style={"height": "350px"})]), width=8),
        ], className="mb-2"),

        # Row 5: RSI & Bollinger full width
        dbc.Row([
            dbc.Col(make_card("RSI & BOLLINGER", [dcc.Graph(id="rsi-chart", style={"height": "320px"})]), width=12),
        ], className="mb-2"),

        # Row 5: Volume Profile
        dbc.Row([
            dbc.Col(make_card("VOLUME PROFILE", [dcc.Graph(id="volume-chart", style={"height": "280px"})]), width=12),
        ]),

        # Auto-refresh
        dcc.Interval(id="interval", interval=3000, n_intervals=0),

        # Store for shared data
        dcc.Store(id="data-store"),
    ],
    fluid=True,
    style={"backgroundColor": BG_COLOR, "minHeight": "100vh", "padding": "10px 20px"},
)


# ─── Data callback ───────────────────────────────────────────────────────────

@app.callback(
    Output("data-store", "data"),
    Input("interval", "n_intervals"),
)
def update_data(n):
    prices, history = live_data.get_snapshot()

    # Build price lists for charts
    timestamps = [h["ts"] for h in history]
    price_series = [h["price"] for h in history]
    exchange_prices = {}
    for h in history:
        for ex, p in h.get("prices", {}).items():
            if ex not in exchange_prices:
                exchange_prices[ex] = {"ts": [], "prices": []}
            exchange_prices[ex]["ts"].append(h["ts"])
            exchange_prices[ex]["prices"].append(p)

    # Current stats
    active = {k: v for k, v in prices.items() if time.time() - v.get("ts", 0) < 30}
    current_price = sum(v["last"] for v in active.values()) / len(active) if active else 0
    high_24h = max((v.get("high", 0) for v in active.values()), default=0)
    low_24h = min((v.get("low", float("inf")) for v in active.values()), default=0)
    total_volume = sum(v.get("volume", 0) for v in active.values())

    # Price change
    pct_change = 0
    if len(price_series) > 1:
        old_price = price_series[0]
        if old_price > 0:
            pct_change = ((current_price - old_price) / old_price) * 100

    # Bid/ask spread
    bids = [v.get("bid", 0) for v in active.values() if v.get("bid")]
    asks = [v.get("ask", 0) for v in active.values() if v.get("ask")]
    avg_spread = 0
    if bids and asks:
        avg_spread = (sum(asks) / len(asks)) - (sum(bids) / len(bids))

    # Prediction
    prediction = run_prediction(history)

    # On-chain data from Codex
    onchain = _get_onchain_cached()
    onchain_bars = _get_onchain_bars_cached()

    # ── Compute trading signals ──
    signals = []
    rsi_val = None
    bb_val = None
    n = len(price_series)

    # RSI(14)
    if n > 15:
        period = 14
        gains, losses = [], []
        for i in range(1, n):
            diff = price_series[i] - price_series[i - 1]
            gains.append(max(diff, 0))
            losses.append(max(-diff, 0))
        if len(gains) >= period:
            avg_gain = sum(gains[:period]) / period
            avg_loss = sum(losses[:period]) / period
            for i in range(period, len(gains)):
                avg_gain = (avg_gain * (period - 1) + gains[i]) / period
                avg_loss = (avg_loss * (period - 1) + losses[i]) / period
            if avg_loss == 0:
                rsi_val = 100.0
            else:
                rs = avg_gain / avg_loss
                rsi_val = 100.0 - (100.0 / (1.0 + rs))

    # Bollinger Band position
    bb_period = 20
    if n >= bb_period:
        window = price_series[-bb_period:]
        mid = sum(window) / bb_period
        std = math.sqrt(sum((x - mid) ** 2 for x in window) / bb_period)
        if std > 0:
            upper = mid + 2 * std
            lower = mid - 2 * std
            bb_val = (price_series[-1] - lower) / (upper - lower)
            bb_val = max(0.0, min(1.0, bb_val))

    # EMA crossover (8/21)
    ema_cross = None
    if n >= 21:
        def _ema(vals, p):
            k = 2.0 / (p + 1)
            r = sum(vals[:p]) / p
            for v in vals[p:]:
                r = v * k + r * (1 - k)
            return r
        fast = _ema(price_series, 8)
        slow = _ema(price_series, 21)
        if slow > 0:
            ema_cross = fast / slow - 1.0

    # ROC (5-period)
    roc_val = None
    if n > 5 and price_series[-6] > 0:
        roc_val = (price_series[-1] - price_series[-6]) / price_series[-6]

    # Generate signals
    signal_action = "HOLD"
    signal_color = "#ffc107"
    signal_reasons = []
    votes_up = 0
    votes_down = 0

    if rsi_val is not None:
        if rsi_val > 70:
            votes_down += 2  # strong signal
            signal_reasons.append({"text": f"RSI = {rsi_val:.0f} — OVERBOUGHT", "color": DOWN_COLOR,
                                    "action": "BUY NO (price likely to pull back)"})
        elif rsi_val > 60:
            votes_down += 1
            signal_reasons.append({"text": f"RSI = {rsi_val:.0f} — leaning overbought", "color": "#ff9f43",
                                    "action": "Watch for reversal"})
        elif rsi_val < 30:
            votes_up += 2
            signal_reasons.append({"text": f"RSI = {rsi_val:.0f} — OVERSOLD", "color": UP_COLOR,
                                    "action": "BUY YES (bounce likely)"})
        elif rsi_val < 40:
            votes_up += 1
            signal_reasons.append({"text": f"RSI = {rsi_val:.0f} — leaning oversold", "color": "#2ed573",
                                    "action": "Watch for bounce"})
        else:
            signal_reasons.append({"text": f"RSI = {rsi_val:.0f} — neutral zone", "color": TEXT_DIM,
                                    "action": "No RSI signal"})

    if bb_val is not None:
        if bb_val > 0.95:
            votes_down += 2
            signal_reasons.append({"text": f"BB Position = {bb_val:.0%} — AT UPPER BAND", "color": DOWN_COLOR,
                                    "action": "BUY NO (overextended above band)"})
        elif bb_val > 0.80:
            votes_down += 1
            signal_reasons.append({"text": f"BB Position = {bb_val:.0%} — near upper band", "color": "#ff9f43",
                                    "action": "Caution — approaching resistance"})
        elif bb_val < 0.05:
            votes_up += 2
            signal_reasons.append({"text": f"BB Position = {bb_val:.0%} — AT LOWER BAND", "color": UP_COLOR,
                                    "action": "BUY YES (overextended below band)"})
        elif bb_val < 0.20:
            votes_up += 1
            signal_reasons.append({"text": f"BB Position = {bb_val:.0%} — near lower band", "color": "#2ed573",
                                    "action": "Watch for support bounce"})
        else:
            signal_reasons.append({"text": f"BB Position = {bb_val:.0%} — mid-range", "color": TEXT_DIM,
                                    "action": "No BB signal"})

    if ema_cross is not None:
        if ema_cross > 0.001:
            votes_up += 1
            signal_reasons.append({"text": f"EMA 8/21 = +{ema_cross:.4f} — bullish crossover", "color": UP_COLOR,
                                    "action": "Momentum supports YES"})
        elif ema_cross < -0.001:
            votes_down += 1
            signal_reasons.append({"text": f"EMA 8/21 = {ema_cross:.4f} — bearish crossover", "color": DOWN_COLOR,
                                    "action": "Momentum supports NO"})
        else:
            signal_reasons.append({"text": f"EMA 8/21 = {ema_cross:.4f} — flat", "color": TEXT_DIM,
                                    "action": "No momentum signal"})

    if roc_val is not None:
        if roc_val > 0.002:
            votes_up += 1
            signal_reasons.append({"text": f"ROC(5) = {roc_val:.4%} — price accelerating up", "color": UP_COLOR,
                                    "action": "Short-term momentum UP"})
        elif roc_val < -0.002:
            votes_down += 1
            signal_reasons.append({"text": f"ROC(5) = {roc_val:.4%} — price accelerating down", "color": DOWN_COLOR,
                                    "action": "Short-term momentum DOWN"})

    # Determine overall action
    total_votes = votes_up + votes_down
    if total_votes > 0:
        if votes_up > votes_down and votes_up >= 3:
            signal_action = "BUY YES"
            signal_color = UP_COLOR
        elif votes_down > votes_up and votes_down >= 3:
            signal_action = "BUY NO"
            signal_color = DOWN_COLOR
        elif votes_up > votes_down:
            signal_action = "LEAN YES"
            signal_color = "#2ed573"
        elif votes_down > votes_up:
            signal_action = "LEAN NO"
            signal_color = "#ff9f43"

    signal_strength = abs(votes_up - votes_down)

    return {
        "timestamps": timestamps,
        "prices": price_series,
        "exchange_prices": exchange_prices,
        "current_price": current_price,
        "high_24h": high_24h,
        "low_24h": low_24h if low_24h != float("inf") else 0,
        "volume": total_volume,
        "pct_change": pct_change,
        "avg_spread": avg_spread,
        "num_exchanges": len(active),
        "exchange_details": {k: v for k, v in active.items()},
        "prediction": prediction,
        "onchain": onchain,
        "onchain_bars": onchain_bars,
        "signals": {
            "action": signal_action,
            "color": signal_color,
            "strength": signal_strength,
            "votes_up": votes_up,
            "votes_down": votes_down,
            "reasons": signal_reasons,
            "rsi": rsi_val,
            "bb": bb_val,
            "ema_cross": ema_cross,
            "roc": roc_val,
        },
    }


# ─── Price Display ────────────────────────────────────────────────────────────

@app.callback(Output("price-display", "children"), Input("data-store", "data"))
def update_price(data):
    if not data or not data.get("current_price"):
        return make_card("BITCOIN PRICE", [html.H3("Loading...", style={"color": TEXT_DIM})])

    price = data["current_price"]
    pct = data["pct_change"]
    color = UP_COLOR if pct >= 0 else DOWN_COLOR
    arrow = "▲" if pct >= 0 else "▼"

    return make_card("BITCOIN PRICE", [
        html.Div([
            html.H1(f"${price:,.2f}", style={"color": "#fff", "margin": 0, "fontSize": "2.5rem",
                                               "fontWeight": 900}),
            html.Div([
                html.Span(f"{arrow} {pct:+.4f}%", style={"color": color, "fontSize": "1.2rem",
                                                           "fontWeight": "bold"}),
            ], style={"marginTop": "4px"}),
            html.Hr(style={"borderColor": GRID_COLOR, "margin": "8px 0"}),
            html.Div([
                html.Div([
                    html.Span("24H HIGH", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                    html.Div(f"${data['high_24h']:,.2f}", style={"color": UP_COLOR, "fontWeight": "bold"}),
                ], style={"textAlign": "center", "flex": 1}),
                html.Div([
                    html.Span("24H LOW", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                    html.Div(f"${data['low_24h']:,.2f}", style={"color": DOWN_COLOR, "fontWeight": "bold"}),
                ], style={"textAlign": "center", "flex": 1}),
                html.Div([
                    html.Span("SPREAD", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                    html.Div(f"${data['avg_spread']:,.2f}", style={"color": "#fff", "fontWeight": "bold"}),
                ], style={"textAlign": "center", "flex": 1}),
            ], style={"display": "flex", "justifyContent": "space-around"}),
        ]),
    ])


# ─── Gauge Display ────────────────────────────────────────────────────────────

@app.callback(Output("gauge-display", "children"), Input("data-store", "data"))
def update_gauge(data):
    if not data or not data.get("current_price"):
        return make_card("MARKET GAUGE", [html.Div("Loading...")])

    price = data["current_price"]
    high = data["high_24h"]
    low = data["low_24h"]

    # Position in 24h range (0-100)
    if high > low:
        position = ((price - low) / (high - low)) * 100
    else:
        position = 50

    fig = go.Figure(go.Indicator(
        mode="gauge+number+delta",
        value=position,
        number={"suffix": "%", "font": {"size": 28, "color": "#fff"}},
        title={"text": "Position in 24H Range", "font": {"size": 12, "color": TEXT_DIM}},
        gauge={
            "axis": {"range": [0, 100], "tickcolor": TEXT_DIM},
            "bar": {"color": UP_COLOR if position > 50 else DOWN_COLOR},
            "bgcolor": GRID_COLOR,
            "borderwidth": 0,
            "steps": [
                {"range": [0, 25], "color": "#1a0a0a"},
                {"range": [25, 50], "color": "#1a1a0a"},
                {"range": [50, 75], "color": "#0a1a0a"},
                {"range": [75, 100], "color": "#0a1a15"},
            ],
            "threshold": {
                "line": {"color": "#fff", "width": 2},
                "thickness": 0.8,
                "value": position,
            },
        },
    ))
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font={"color": "#fff"}, height=180, margin=dict(l=20, r=20, t=40, b=20),
    )

    vol = data.get("volume", 0)
    n_ex = data.get("num_exchanges", 0)

    return make_card("MARKET GAUGE", [
        dcc.Graph(figure=fig, config={"displayModeBar": False}, style={"height": "180px"}),
        html.Div([
            html.Div([
                html.Span("VOLUME", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{vol:,.1f} BTC", style={"color": "#fff", "fontWeight": "bold", "fontSize": "0.85rem"}),
            ], style={"textAlign": "center", "flex": 1}),
            html.Div([
                html.Span("EXCHANGES", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{n_ex}/5 live", style={"color": UP_COLOR, "fontWeight": "bold", "fontSize": "0.85rem"}),
            ], style={"textAlign": "center", "flex": 1}),
        ], style={"display": "flex", "marginTop": "4px"}),
    ])


# ─── Prediction Display ──────────────────────────────────────────────────────

@app.callback(Output("prediction-display", "children"), Input("data-store", "data"))
def update_prediction(data):
    pred = data.get("prediction") if data else None

    if not pred:
        return make_card("ML PREDICTOR", [
            html.Div([
                html.H4("Warming up...", style={"color": TEXT_DIM, "textAlign": "center"}),
                html.P("Need more price data", style={"color": TEXT_DIM, "textAlign": "center",
                                                        "fontSize": "0.8rem"}),
            ], style={"padding": "30px 0"}),
        ])

    direction = pred["direction"].upper()
    prob = pred["probability"]
    confidence = pred["confidence"]
    method = pred["method"].upper()
    color = UP_COLOR if direction == "UP" else DOWN_COLOR
    arrow = "▲" if direction == "UP" else "▼"

    fig = go.Figure(go.Indicator(
        mode="gauge+number",
        value=prob * 100,
        number={"suffix": "%", "font": {"size": 24, "color": color}},
        title={"text": "P(UP)", "font": {"size": 11, "color": TEXT_DIM}},
        gauge={
            "axis": {"range": [0, 100], "tickcolor": TEXT_DIM},
            "bar": {"color": color},
            "bgcolor": GRID_COLOR,
            "borderwidth": 0,
            "steps": [
                {"range": [0, 50], "color": "#1a0a0a"},
                {"range": [50, 100], "color": "#0a1a0a"},
            ],
        },
    ))
    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font={"color": "#fff"}, height=140, margin=dict(l=15, r=15, t=30, b=10),
    )

    method_color = "#00bcd4" if method == "XGBOOST" else "#ffc107"

    return make_card("ML PREDICTOR", [
        html.Div([
            html.H2(f"{arrow} {direction}", style={"color": color, "textAlign": "center",
                                                      "margin": 0, "fontWeight": 900}),
        ]),
        dcc.Graph(figure=fig, config={"displayModeBar": False}, style={"height": "140px"}),
        html.Div([
            html.Span(f"[{method}]", style={"color": method_color, "fontWeight": "bold",
                                              "fontSize": "0.8rem"}),
            html.Span(f"  Confidence: {confidence:.0%}", style={"color": TEXT_DIM,
                                                                  "fontSize": "0.8rem", "marginLeft": "8px"}),
        ], style={"textAlign": "center"}),
    ])


# ─── Signals Display ──────────────────────────────────────────────────────────

@app.callback(Output("signals-display", "children"), Input("data-store", "data"))
def update_signals(data):
    if not data or not data.get("signals"):
        return make_card("TRADE SIGNALS", [
            html.Div("Collecting data...", style={"color": TEXT_DIM, "textAlign": "center", "padding": "20px"})
        ])

    sig = data["signals"]
    action = sig["action"]
    color = sig["color"]
    strength = sig["strength"]
    reasons = sig["reasons"]

    # Action badge
    if action in ("BUY YES", "BUY NO"):
        action_size = "2.2rem"
        badge_border = f"3px solid {color}"
        badge_bg = f"{color}15"
        strength_text = "STRONG" if strength >= 4 else "MODERATE"
    elif action in ("LEAN YES", "LEAN NO"):
        action_size = "1.6rem"
        badge_border = f"2px solid {color}"
        badge_bg = f"{color}10"
        strength_text = "WEAK"
    else:
        action_size = "1.4rem"
        badge_border = f"1px solid {TEXT_DIM}"
        badge_bg = "transparent"
        strength_text = "NO SIGNAL"

    # Build indicator pills
    indicator_pills = []
    for r in reasons:
        indicator_pills.append(
            html.Div([
                html.Div([
                    html.Span("● ", style={"color": r["color"], "fontSize": "1.2rem"}),
                    html.Span(r["text"], style={"color": "#fff", "fontWeight": "bold", "fontSize": "0.85rem"}),
                ]),
                html.Div(r["action"], style={"color": r["color"], "fontSize": "0.8rem",
                                              "marginLeft": "18px", "fontStyle": "italic"}),
            ], style={"padding": "6px 12px", "backgroundColor": "#0d0d1a",
                       "borderRadius": "6px", "borderLeft": f"3px solid {r['color']}",
                       "marginBottom": "4px"}),
        )

    # Vote bar
    total = sig["votes_up"] + sig["votes_down"]
    up_pct = (sig["votes_up"] / total * 100) if total > 0 else 50
    down_pct = 100 - up_pct

    vote_bar = html.Div([
        html.Div(style={"width": f"{up_pct}%", "height": "8px", "backgroundColor": UP_COLOR,
                         "borderRadius": "4px 0 0 4px", "display": "inline-block"}),
        html.Div(style={"width": f"{down_pct}%", "height": "8px", "backgroundColor": DOWN_COLOR,
                         "borderRadius": "0 4px 4px 0", "display": "inline-block"}),
    ], style={"display": "flex", "marginTop": "6px", "borderRadius": "4px", "overflow": "hidden"})

    vote_labels = html.Div([
        html.Span(f"YES votes: {sig['votes_up']}", style={"color": UP_COLOR, "fontSize": "0.75rem"}),
        html.Span(f"NO votes: {sig['votes_down']}", style={"color": DOWN_COLOR, "fontSize": "0.75rem"}),
    ], style={"display": "flex", "justifyContent": "space-between", "marginTop": "2px"})

    return dbc.Card([
        dbc.CardBody([
            dbc.Row([
                # Left: Action badge
                dbc.Col([
                    html.Div([
                        html.Div(action, style={
                            "color": color, "fontSize": action_size, "fontWeight": 900,
                            "textAlign": "center", "letterSpacing": "2px",
                        }),
                        html.Div(strength_text, style={
                            "color": color, "fontSize": "0.7rem", "textAlign": "center",
                            "letterSpacing": "3px", "marginTop": "2px", "opacity": 0.7,
                        }),
                        vote_bar,
                        vote_labels,
                    ], style={
                        "border": badge_border, "borderRadius": "12px", "padding": "16px 24px",
                        "backgroundColor": badge_bg,
                    }),
                ], width=3, style={"display": "flex", "alignItems": "center", "justifyContent": "center"}),

                # Right: Individual indicator signals
                dbc.Col(indicator_pills, width=9),
            ]),
        ], style={"backgroundColor": CARD_BG, "padding": "12px"}),
    ], style={"backgroundColor": CARD_BG, "border": "1px solid #1a1a2e",
              "borderRadius": "8px", "marginBottom": "8px"})


# ─── On-Chain Intelligence ────────────────────────────────────────────────────

@app.callback(Output("onchain-display", "children"), Input("data-store", "data"))
def update_onchain(data):
    oc = data.get("onchain") if data else None

    if not oc:
        return make_card("ON-CHAIN INTEL", [
            html.Div("Connecting to Codex...", style={"color": TEXT_DIM, "textAlign": "center", "padding": "30px"})
        ])

    bs_ratio = oc.get("buy_sell_ratio", 1.0)
    wallet_ratio = oc.get("unique_wallet_ratio", 1.0)
    buys = oc.get("buy_count_24h", 0)
    sells = oc.get("sell_count_24h", 0)
    u_buys = oc.get("unique_buys_24h", 0)
    u_sells = oc.get("unique_sells_24h", 0)
    vol = oc.get("volume_24h", 0)
    txns = oc.get("txn_count_24h", 0)

    # Determine sentiment
    if bs_ratio > 1.2 and wallet_ratio > 1.1:
        sentiment = "ACCUMULATING"
        sent_color = UP_COLOR
    elif bs_ratio < 0.8 and wallet_ratio < 0.9:
        sentiment = "DISTRIBUTING"
        sent_color = DOWN_COLOR
    elif bs_ratio > 1.05:
        sentiment = "SLIGHT BUY PRESSURE"
        sent_color = "#2ed573"
    elif bs_ratio < 0.95:
        sentiment = "SLIGHT SELL PRESSURE"
        sent_color = "#ff9f43"
    else:
        sentiment = "NEUTRAL"
        sent_color = TEXT_DIM

    # Buy/sell pressure bar
    total = buys + sells
    buy_pct = (buys / total * 100) if total > 0 else 50

    return make_card("ON-CHAIN INTEL (WBTC)", [
        html.Div([
            html.H3(sentiment, style={"color": sent_color, "textAlign": "center",
                                       "margin": "0 0 8px 0", "fontWeight": 900}),
        ]),
        # Buy/sell bar
        html.Div([
            html.Div(style={"width": f"{buy_pct}%", "height": "12px", "backgroundColor": UP_COLOR,
                             "borderRadius": "6px 0 0 6px", "display": "inline-block"}),
            html.Div(style={"width": f"{100-buy_pct}%", "height": "12px", "backgroundColor": DOWN_COLOR,
                             "borderRadius": "0 6px 6px 0", "display": "inline-block"}),
        ], style={"display": "flex", "borderRadius": "6px", "overflow": "hidden", "margin": "8px 0"}),
        html.Div([
            html.Span(f"BUYS: {buys}", style={"color": UP_COLOR, "fontSize": "0.8rem", "fontWeight": "bold"}),
            html.Span(f"SELLS: {sells}", style={"color": DOWN_COLOR, "fontSize": "0.8rem", "fontWeight": "bold"}),
        ], style={"display": "flex", "justifyContent": "space-between"}),
        html.Hr(style={"borderColor": GRID_COLOR, "margin": "10px 0"}),
        # Metrics grid
        html.Div([
            html.Div([
                html.Span("Buy/Sell Ratio", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{bs_ratio:.2f}x", style={
                    "color": UP_COLOR if bs_ratio > 1 else DOWN_COLOR,
                    "fontWeight": "bold", "fontSize": "1.1rem"}),
            ], style={"textAlign": "center", "flex": 1}),
            html.Div([
                html.Span("Wallet Ratio", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{wallet_ratio:.2f}x", style={
                    "color": UP_COLOR if wallet_ratio > 1 else DOWN_COLOR,
                    "fontWeight": "bold", "fontSize": "1.1rem"}),
            ], style={"textAlign": "center", "flex": 1}),
        ], style={"display": "flex", "marginBottom": "8px"}),
        html.Div([
            html.Div([
                html.Span("Unique Buyers", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{u_buys}", style={"color": UP_COLOR, "fontWeight": "bold"}),
            ], style={"textAlign": "center", "flex": 1}),
            html.Div([
                html.Span("Unique Sellers", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{u_sells}", style={"color": DOWN_COLOR, "fontWeight": "bold"}),
            ], style={"textAlign": "center", "flex": 1}),
        ], style={"display": "flex", "marginBottom": "8px"}),
        html.Div([
            html.Div([
                html.Span("24h DEX Volume", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"${vol:,.0f}", style={"color": "#fff", "fontWeight": "bold"}),
            ], style={"textAlign": "center", "flex": 1}),
            html.Div([
                html.Span("24h Txns", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{txns:,}", style={"color": "#fff", "fontWeight": "bold"}),
            ], style={"textAlign": "center", "flex": 1}),
        ], style={"display": "flex"}),
        html.Hr(style={"borderColor": GRID_COLOR, "margin": "10px 0"}),
        html.Div([
            html.Div([
                html.Span("1h", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{oc.get('change_1h', 0):+.2f}%", style={
                    "color": UP_COLOR if oc.get('change_1h', 0) >= 0 else DOWN_COLOR,
                    "fontWeight": "bold", "fontSize": "0.85rem"}),
            ], style={"textAlign": "center", "flex": 1}),
            html.Div([
                html.Span("4h", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{oc.get('change_4h', 0):+.2f}%", style={
                    "color": UP_COLOR if oc.get('change_4h', 0) >= 0 else DOWN_COLOR,
                    "fontWeight": "bold", "fontSize": "0.85rem"}),
            ], style={"textAlign": "center", "flex": 1}),
            html.Div([
                html.Span("12h", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{oc.get('change_12h', 0):+.2f}%", style={
                    "color": UP_COLOR if oc.get('change_12h', 0) >= 0 else DOWN_COLOR,
                    "fontWeight": "bold", "fontSize": "0.85rem"}),
            ], style={"textAlign": "center", "flex": 1}),
            html.Div([
                html.Span("24h", style={"color": TEXT_DIM, "fontSize": "0.7rem"}),
                html.Div(f"{oc.get('change_24h', 0):+.2f}%", style={
                    "color": UP_COLOR if oc.get('change_24h', 0) >= 0 else DOWN_COLOR,
                    "fontWeight": "bold", "fontSize": "0.85rem"}),
            ], style={"textAlign": "center", "flex": 1}),
        ], style={"display": "flex"}),
    ])


@app.callback(Output("onchain-chart", "figure"), Input("data-store", "data"))
def update_onchain_chart(data):
    fig = make_subplots(rows=2, cols=1, row_heights=[0.6, 0.4], shared_xaxes=True,
                        vertical_spacing=0.05)

    bars = data.get("onchain_bars", []) if data else []
    if not bars:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    times = [datetime.fromtimestamp(b["ts"]) for b in bars]
    opens = [b["open"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    closes = [b["close"] for b in bars]
    volumes = [b["volume"] for b in bars]

    # Candlestick chart
    colors = [UP_COLOR if c >= o else DOWN_COLOR for o, c in zip(opens, closes)]

    fig.add_trace(go.Candlestick(
        x=times, open=opens, high=highs, low=lows, close=closes,
        increasing_line_color=UP_COLOR, decreasing_line_color=DOWN_COLOR,
        increasing_fillcolor=UP_COLOR, decreasing_fillcolor=DOWN_COLOR,
        name="WBTC DEX",
    ), row=1, col=1)

    # Volume bars
    fig.add_trace(go.Bar(
        x=times, y=volumes, marker_color=colors, opacity=0.6, name="Volume",
    ), row=2, col=1)

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR,
        font={"color": TEXT_DIM}, showlegend=False,
        margin=dict(l=50, r=20, t=10, b=20),
        xaxis_rangeslider_visible=False,
        yaxis={"gridcolor": GRID_COLOR, "tickprefix": "$", "tickformat": ",.0f"},
        yaxis2={"gridcolor": GRID_COLOR},
        xaxis2={"gridcolor": GRID_COLOR},
    )
    return fig


# ─── Main Price Chart ────────────────────────────────────────────────────────

@app.callback(Output("main-chart", "figure"), Input("data-store", "data"))
def update_main_chart(data):
    fig = make_subplots(rows=2, cols=1, row_heights=[0.75, 0.25], shared_xaxes=True,
                        vertical_spacing=0.02)

    if not data or not data.get("timestamps"):
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    times = [datetime.fromtimestamp(t) for t in data["timestamps"]]
    prices = data["prices"]

    # Price line with gradient fill (fill to min price, not zero)
    line_color = UP_COLOR if data["pct_change"] >= 0 else DOWN_COLOR
    fill_rgb = "0,212,170" if data["pct_change"] >= 0 else "255,71,87"

    # Add an invisible baseline trace at the min price so fill looks right
    price_floor = min(prices) * 0.9999
    fig.add_trace(go.Scatter(
        x=times, y=[price_floor] * len(times), mode="lines",
        line={"color": "rgba(0,0,0,0)", "width": 0},
        showlegend=False, hoverinfo="skip",
    ), row=1, col=1)

    fig.add_trace(go.Scatter(
        x=times, y=prices, mode="lines",
        line={"color": line_color, "width": 2},
        fill="tonexty",
        fillcolor=f"rgba({fill_rgb}, 0.15)",
        name="Price",
        hovertemplate="$%{y:,.2f}<extra></extra>",
    ), row=1, col=1)

    # Moving average
    if len(prices) > 20:
        ma = []
        for i in range(len(prices)):
            window = prices[max(0, i - 20):i + 1]
            ma.append(sum(window) / len(window))
        fig.add_trace(go.Scatter(
            x=times, y=ma, mode="lines",
            line={"color": "#ffc107", "width": 1, "dash": "dot"},
            name="MA(20)", opacity=0.7,
        ), row=1, col=1)

    # Volume-like bars (price change magnitude)
    if len(prices) > 1:
        changes = [0] + [abs(prices[i] - prices[i-1]) for i in range(1, len(prices))]
        colors = ["rgba(0,212,170,0.5)" if i == 0 or prices[i] >= prices[i-1]
                   else "rgba(255,71,87,0.5)" for i in range(len(prices))]
        fig.add_trace(go.Bar(
            x=times, y=changes, marker_color=colors, name="Tick Change",
            hovertemplate="$%{y:.2f}<extra></extra>",
        ), row=2, col=1)

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR,
        font={"color": TEXT_DIM}, showlegend=False,
        margin=dict(l=50, r=20, t=10, b=20),
        xaxis2={"gridcolor": GRID_COLOR},
        yaxis={"gridcolor": GRID_COLOR, "tickprefix": "$", "tickformat": ",.0f"},
        yaxis2={"gridcolor": GRID_COLOR, "tickprefix": "$"},
    )
    return fig


# ─── Exchange Comparison ─────────────────────────────────────────────────────

@app.callback(Output("exchange-chart", "figure"), Input("data-store", "data"))
def update_exchange_chart(data):
    fig = go.Figure()

    if not data or not data.get("exchange_details"):
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    details = data["exchange_details"]
    names = list(details.keys())
    prices = [details[n].get("last", 0) for n in names]
    avg = sum(prices) / len(prices) if prices else 0

    # Deviation from average
    devs = [(p - avg) for p in prices]
    colors = [UP_COLOR if d >= 0 else DOWN_COLOR for d in devs]

    fig.add_trace(go.Bar(
        x=names, y=devs,
        marker_color=colors,
        text=[f"${p:,.2f}" for p in prices],
        textposition="outside",
        textfont={"color": "#fff", "size": 10},
        hovertemplate="%{x}: $%{text}<br>Δ $%{y:.2f}<extra></extra>",
    ))

    fig.add_hline(y=0, line_dash="dash", line_color=TEXT_DIM, line_width=1)

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR,
        font={"color": TEXT_DIM}, showlegend=False,
        margin=dict(l=40, r=20, t=10, b=30),
        yaxis={"gridcolor": GRID_COLOR, "tickprefix": "$", "title": "Deviation from avg"},
        xaxis={"gridcolor": GRID_COLOR},
    )
    return fig


# ─── 3D Price Surface ────────────────────────────────────────────────────────

@app.callback(Output("surface-chart", "figure"), Input("data-store", "data"))
def update_surface(data):
    fig = go.Figure()

    if not data or len(data.get("prices", [])) < 30:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR,
                          scene={"bgcolor": BG_COLOR})
        return fig

    prices = data["prices"]
    n = len(prices)

    # Build a 3D surface: X = time index, Y = lookback window, Z = rolling return
    windows = list(range(1, min(21, n // 3)))
    z_data = []
    for w in windows:
        row = []
        for i in range(n):
            if i >= w and prices[i - w] > 0:
                ret = ((prices[i] - prices[i - w]) / prices[i - w]) * 100
            else:
                ret = 0
            row.append(ret)
        z_data.append(row)

    # Downsample time axis for performance
    max_pts = 80
    step = max(1, n // max_pts)
    z_sampled = [row[::step] for row in z_data]
    x_vals = list(range(0, n, step))

    fig.add_trace(go.Surface(
        z=z_sampled,
        x=x_vals,
        y=windows,
        colorscale=[
            [0, DOWN_COLOR],
            [0.45, "#1a0a0a"],
            [0.5, "#0a0a0a"],
            [0.55, "#0a1a0a"],
            [1, UP_COLOR],
        ],
        showscale=True,
        colorbar={"title": "Return %", "ticksuffix": "%", "len": 0.6},
        hovertemplate="Time: %{x}<br>Window: %{y}<br>Return: %{z:.3f}%<extra></extra>",
    ))

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        font={"color": TEXT_DIM},
        margin=dict(l=0, r=0, t=0, b=0),
        scene={
            "bgcolor": BG_COLOR,
            "xaxis": {"title": "Time →", "gridcolor": GRID_COLOR, "showbackground": False},
            "yaxis": {"title": "Window (ticks)", "gridcolor": GRID_COLOR, "showbackground": False},
            "zaxis": {"title": "Return %", "gridcolor": GRID_COLOR, "showbackground": False},
            "camera": {"eye": {"x": 1.5, "y": -1.5, "z": 0.8}},
        },
    )
    return fig


# ─── Volatility Heatmap ──────────────────────────────────────────────────────

@app.callback(Output("heatmap-chart", "figure"), Input("data-store", "data"))
def update_heatmap(data):
    fig = go.Figure()

    if not data or len(data.get("prices", [])) < 10:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    prices = data["prices"]
    n = len(prices)

    # Build volatility matrix: rows = different periods, cols = time windows
    # Only include periods that we have enough data for
    all_periods = [5, 10, 15, 20, 30, 45, 60]
    periods = [p for p in all_periods if p < n]
    if not periods:
        periods = [min(n - 1, 5)]
    period_labels = [f"{p}t" for p in periods]
    num_cols = min(40, n // max(periods))

    if num_cols < 3:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    step = n // num_cols
    z_data = []

    for period in periods:
        row = []
        for col in range(num_cols):
            start = col * step
            end = min(start + period, n)
            if end - start < 2:
                row.append(0)
                continue
            window = prices[start:end]
            returns = [(window[i] - window[i-1]) / window[i-1] * 100
                       for i in range(1, len(window)) if window[i-1] > 0]
            if returns:
                vol = math.sqrt(sum(r**2 for r in returns) / len(returns))
            else:
                vol = 0
            row.append(vol)
        z_data.append(row)

    fig.add_trace(go.Heatmap(
        z=z_data,
        y=period_labels,
        colorscale=[
            [0, "#0a0a2e"],
            [0.3, "#1a1a4e"],
            [0.5, "#ffc107"],
            [0.7, "#ff6b35"],
            [1, "#ff4757"],
        ],
        colorbar={"title": "Vol %", "ticksuffix": "%", "len": 0.8},
        hovertemplate="Period: %{y}<br>Window: %{x}<br>Volatility: %{z:.4f}%<extra></extra>",
    ))

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR,
        font={"color": TEXT_DIM},
        margin=dict(l=40, r=20, t=10, b=30),
        xaxis={"title": "Time →", "gridcolor": GRID_COLOR},
        yaxis={"title": "Period", "gridcolor": GRID_COLOR},
    )
    return fig


# ─── Momentum Radar ──────────────────────────────────────────────────────────

@app.callback(Output("radar-chart", "figure"), Input("data-store", "data"))
def update_radar(data):
    fig = go.Figure()

    if not data or len(data.get("prices", [])) < 60:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR, polar={"bgcolor": BG_COLOR})
        return fig

    prices = data["prices"]
    n = len(prices)

    # Compute various momentum metrics, normalize to 0-100
    def safe_roc(period):
        if n <= period or prices[-period - 1] == 0:
            return 50
        return max(0, min(100, 50 + ((prices[-1] - prices[-period - 1]) / prices[-period - 1]) * 5000))

    def safe_vol(period):
        if n < period:
            return 50
        window = prices[-period:]
        returns = [(window[i] - window[i-1]) / window[i-1] for i in range(1, len(window)) if window[i-1] > 0]
        if not returns:
            return 50
        vol = math.sqrt(sum(r**2 for r in returns) / len(returns)) * 100
        return max(0, min(100, vol * 500))

    # Price position in recent range
    recent = prices[-min(60, n):]
    price_pos = 50
    if max(recent) > min(recent):
        price_pos = ((prices[-1] - min(recent)) / (max(recent) - min(recent))) * 100

    categories = [
        "1-min ROC", "5-min ROC", "15-min ROC",
        "30-min ROC", "Volatility", "Range Position",
    ]
    values = [
        safe_roc(1), safe_roc(5), safe_roc(15),
        safe_roc(30), safe_vol(30), price_pos,
    ]
    values.append(values[0])  # close the polygon
    categories.append(categories[0])

    color = UP_COLOR if values[2] > 50 else DOWN_COLOR

    fig.add_trace(go.Scatterpolar(
        r=values,
        theta=categories,
        fill="toself",
        fillcolor=f"rgba({'0,212,170' if color == UP_COLOR else '255,71,87'}, 0.2)",
        line={"color": color, "width": 2},
        marker={"size": 6, "color": color},
    ))

    # Add a "neutral" ring at 50
    neutral_r = [50] * len(categories)
    fig.add_trace(go.Scatterpolar(
        r=neutral_r, theta=categories,
        line={"color": TEXT_DIM, "width": 1, "dash": "dot"},
        showlegend=False,
    ))

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)",
        font={"color": TEXT_DIM, "size": 10},
        showlegend=False,
        margin=dict(l=40, r=40, t=20, b=20),
        polar={
            "bgcolor": BG_COLOR,
            "radialaxis": {"visible": True, "range": [0, 100], "gridcolor": GRID_COLOR,
                           "tickfont": {"size": 8}},
            "angularaxis": {"gridcolor": GRID_COLOR},
        },
    )
    return fig


# ─── RSI & Bollinger ─────────────────────────────────────────────────────────

@app.callback(Output("rsi-chart", "figure"), Input("data-store", "data"))
def update_rsi(data):
    fig = make_subplots(rows=2, cols=1, row_heights=[0.5, 0.5], shared_xaxes=True,
                        vertical_spacing=0.08)

    if not data or len(data.get("prices", [])) < 30:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    prices = data["prices"]
    times = [datetime.fromtimestamp(t) for t in data["timestamps"]]
    n = len(prices)

    # RSI(14)
    period = 14
    rsi_values = [None] * n
    if n > period:
        gains = []
        losses = []
        for i in range(1, n):
            diff = prices[i] - prices[i - 1]
            gains.append(max(diff, 0))
            losses.append(max(-diff, 0))

        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period

        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
            if avg_loss == 0:
                rsi_values[i + 1] = 100
            else:
                rs = avg_gain / avg_loss
                rsi_values[i + 1] = 100 - (100 / (1 + rs))

    rsi_clean = [(t, r) for t, r in zip(times, rsi_values) if r is not None]
    if rsi_clean:
        rt, rv = zip(*rsi_clean)
        color = UP_COLOR if rv[-1] and rv[-1] > 50 else DOWN_COLOR
        fig.add_trace(go.Scatter(x=list(rt), y=list(rv), mode="lines",
                                 line={"color": color, "width": 2}, name="RSI(14)"), row=1, col=1)
        fig.add_hline(y=70, line_dash="dash", line_color=DOWN_COLOR, line_width=1, row=1, col=1)
        fig.add_hline(y=30, line_dash="dash", line_color=UP_COLOR, line_width=1, row=1, col=1)
        fig.add_hrect(y0=70, y1=100, fillcolor="rgba(255,71,87,0.08)", line_width=0, row=1, col=1)
        fig.add_hrect(y0=0, y1=30, fillcolor="rgba(0,212,170,0.08)", line_width=0, row=1, col=1)
        fig.add_hrect(y0=30, y1=70, fillcolor="rgba(255,255,255,0.02)", line_width=0, row=1, col=1)

        # Add signal markers where RSI crosses into overbought/oversold
        ob_x, ob_y = [], []  # overbought markers
        os_x, os_y = [], []  # oversold markers
        for i in range(1, len(rv)):
            if rv[i] is not None and rv[i - 1] is not None:
                if rv[i] >= 70 and rv[i - 1] < 70:
                    ob_x.append(rt[i])
                    ob_y.append(rv[i])
                elif rv[i] <= 30 and rv[i - 1] > 30:
                    os_x.append(rt[i])
                    os_y.append(rv[i])

        if ob_x:
            fig.add_trace(go.Scatter(
                x=list(ob_x), y=list(ob_y), mode="markers+text",
                marker={"symbol": "triangle-down", "size": 14, "color": DOWN_COLOR},
                text=["BUY NO"] * len(ob_x), textposition="top center",
                textfont={"color": DOWN_COLOR, "size": 10, "family": "Arial Black"},
                name="Overbought", showlegend=False,
            ), row=1, col=1)

        if os_x:
            fig.add_trace(go.Scatter(
                x=list(os_x), y=list(os_y), mode="markers+text",
                marker={"symbol": "triangle-up", "size": 14, "color": UP_COLOR},
                text=["BUY YES"] * len(os_x), textposition="bottom center",
                textfont={"color": UP_COLOR, "size": 10, "family": "Arial Black"},
                name="Oversold", showlegend=False,
            ), row=1, col=1)

        # Add current RSI annotation
        if rv[-1] is not None:
            current_rsi = rv[-1]
            if current_rsi > 70:
                label = "OVERBOUGHT"
                ann_color = DOWN_COLOR
            elif current_rsi < 30:
                label = "OVERSOLD"
                ann_color = UP_COLOR
            else:
                label = f"{current_rsi:.0f}"
                ann_color = "#fff"
            fig.add_annotation(
                x=rt[-1], y=current_rsi, text=f"◄ {label}",
                showarrow=False, font={"color": ann_color, "size": 11, "family": "Arial Black"},
                xanchor="left", row=1, col=1,
            )

    # Bollinger Bands
    bb_period = 20
    if n >= bb_period:
        sma_vals = []
        upper = []
        lower = []
        for i in range(n):
            if i < bb_period - 1:
                sma_vals.append(None)
                upper.append(None)
                lower.append(None)
                continue
            window = prices[i - bb_period + 1:i + 1]
            m = sum(window) / bb_period
            std = math.sqrt(sum((x - m) ** 2 for x in window) / bb_period)
            sma_vals.append(m)
            upper.append(m + 2 * std)
            lower.append(m - 2 * std)

        valid = [(t, s, u, l) for t, s, u, l in zip(times, sma_vals, upper, lower) if s is not None]
        if valid:
            vt, vs, vu, vl = zip(*valid)
            fig.add_trace(go.Scatter(x=list(vt), y=list(vu), mode="lines",
                                     line={"color": TEXT_DIM, "width": 1}, name="Upper BB",
                                     showlegend=False), row=2, col=1)
            fig.add_trace(go.Scatter(x=list(vt), y=list(vl), mode="lines",
                                     line={"color": TEXT_DIM, "width": 1}, name="Lower BB",
                                     fill="tonexty", fillcolor="rgba(100,100,150,0.1)",
                                     showlegend=False), row=2, col=1)
            fig.add_trace(go.Scatter(x=list(vt), y=list(vs), mode="lines",
                                     line={"color": "#ffc107", "width": 1, "dash": "dot"},
                                     name="SMA(20)"), row=2, col=1)
            fig.add_trace(go.Scatter(x=times, y=prices, mode="lines",
                                     line={"color": "#fff", "width": 1.5}, name="Price"), row=2, col=1)

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR,
        font={"color": TEXT_DIM}, showlegend=False,
        margin=dict(l=50, r=20, t=10, b=20),
        yaxis={"gridcolor": GRID_COLOR, "title": "RSI"},
        yaxis2={"gridcolor": GRID_COLOR, "tickprefix": "$", "tickformat": ",.0f"},
        xaxis2={"gridcolor": GRID_COLOR},
    )
    return fig


# ─── Volume Profile ──────────────────────────────────────────────────────────

@app.callback(Output("volume-chart", "figure"), Input("data-store", "data"))
def update_volume(data):
    fig = go.Figure()

    if not data or len(data.get("prices", [])) < 10:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    prices = data["prices"]
    n = len(prices)

    # Price distribution histogram (volume profile style)
    num_bins = 30
    lo = min(prices)
    hi = max(prices)
    if hi == lo:
        fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR)
        return fig

    bin_width = (hi - lo) / num_bins
    bins = [0] * num_bins
    for p in prices:
        idx = min(int((p - lo) / bin_width), num_bins - 1)
        bins[idx] += 1

    bin_centers = [lo + (i + 0.5) * bin_width for i in range(num_bins)]
    current = prices[-1]

    colors = []
    for bc in bin_centers:
        if bc <= current:
            colors.append(UP_COLOR)
        else:
            colors.append(DOWN_COLOR)

    fig.add_trace(go.Bar(
        x=bins, y=[f"${c:,.0f}" for c in bin_centers],
        orientation="h",
        marker_color=colors,
        opacity=0.8,
        hovertemplate="Price: %{y}<br>Ticks: %{x}<extra></extra>",
    ))

    # Mark current price
    current_bin = min(int((current - lo) / bin_width), num_bins - 1)
    fig.add_hline(y=current_bin, line_color="#fff", line_width=2, line_dash="dash")

    fig.update_layout(
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor=BG_COLOR,
        font={"color": TEXT_DIM}, showlegend=False,
        margin=dict(l=70, r=20, t=10, b=30),
        xaxis={"gridcolor": GRID_COLOR, "title": "Time at Price"},
        yaxis={"gridcolor": GRID_COLOR},
    )
    return fig


# ─── Run ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = 8050
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg == "--port" and i < len(sys.argv) - 1:
            port = int(sys.argv[i + 1])

    print(f"""
╔══════════════════════════════════════════════════════════╗
║          ⚡ BTC INTELLIGENCE DASHBOARD ⚡               ║
║                                                          ║
║  Opening in browser: http://localhost:{port}               ║
║  ML Predictor: {'LOADED' if _predictor_available else 'not available':42s}  ║
║  Exchanges: {', '.join(EXCHANGES.keys()):44s}  ║
║                                                          ║
║  Ctrl+C to stop                                          ║
╚══════════════════════════════════════════════════════════╝
""")

    app.run(debug=False, port=port, host="0.0.0.0")
