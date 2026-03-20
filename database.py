"""
SQLite storage for market data, snapshots, paper trades, and alerts.
Everything lives in one local database file — no external services needed.
"""
import sqlite3
import time
import json
import logging
from pathlib import Path

import config

logger = logging.getLogger(__name__)


def get_db():
    """Get a database connection with WAL mode for concurrent reads."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(config.DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Create all tables if they don't exist."""
    conn = get_db()
    c = conn.cursor()

    # Market snapshots — price and volume at a point in time
    c.execute("""
        CREATE TABLE IF NOT EXISTS market_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            event_ticker TEXT,
            title TEXT,
            yes_price INTEGER,
            no_price INTEGER,
            volume INTEGER,
            open_interest INTEGER,
            status TEXT,
            close_time TEXT,
            snapshot_ts INTEGER NOT NULL,
            extra_json TEXT
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_snapshots_ticker_ts
        ON market_snapshots(ticker, snapshot_ts)
    """)

    # Candlestick data
    c.execute("""
        CREATE TABLE IF NOT EXISTS candlesticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            period INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            open_price INTEGER,
            high_price INTEGER,
            low_price INTEGER,
            close_price INTEGER,
            volume INTEGER,
            UNIQUE(ticker, period, ts)
        )
    """)

    # Alerts — triggered conditions
    c.execute("""
        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            alert_type TEXT NOT NULL,
            message TEXT NOT NULL,
            data_json TEXT,
            triggered_ts INTEGER NOT NULL,
            acknowledged INTEGER DEFAULT 0
        )
    """)

    # Paper trades
    c.execute("""
        CREATE TABLE IF NOT EXISTS paper_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            event_ticker TEXT,
            side TEXT NOT NULL,
            price INTEGER NOT NULL,
            count INTEGER NOT NULL,
            entry_ts INTEGER NOT NULL,
            exit_price INTEGER,
            exit_ts INTEGER,
            pnl INTEGER,
            status TEXT DEFAULT 'open',
            notes TEXT
        )
    """)

    # Paper balance ledger
    c.execute("""
        CREATE TABLE IF NOT EXISTS paper_balance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            balance INTEGER NOT NULL,
            change_amount INTEGER NOT NULL,
            reason TEXT,
            ts INTEGER NOT NULL
        )
    """)

    # Watchlist — markets you're tracking
    c.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            ticker TEXT PRIMARY KEY,
            event_ticker TEXT,
            title TEXT,
            added_ts INTEGER NOT NULL,
            notes TEXT
        )
    """)

    # Trade log — your actual Kalshi trades (synced from API)
    c.execute("""
        CREATE TABLE IF NOT EXISTS live_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE,
            ticker TEXT NOT NULL,
            side TEXT NOT NULL,
            price INTEGER NOT NULL,
            count INTEGER NOT NULL,
            type TEXT,
            status TEXT,
            created_ts INTEGER,
            synced_ts INTEGER NOT NULL,
            extra_json TEXT
        )
    """)

    # BRTI ticks — individual exchange prices
    c.execute("""
        CREATE TABLE IF NOT EXISTS brti_ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exchange TEXT NOT NULL,
            price REAL NOT NULL,
            ts INTEGER NOT NULL
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_brti_ticks_ts
        ON brti_ticks(ts)
    """)

    # BRTI aggregate — weighted average across exchanges
    c.execute("""
        CREATE TABLE IF NOT EXISTS brti_aggregate (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            price REAL NOT NULL,
            num_exchanges INTEGER NOT NULL,
            dispersion REAL,
            ts INTEGER NOT NULL
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_brti_aggregate_ts
        ON brti_aggregate(ts)
    """)

    # BRTI candles — OHLCV at various periods
    c.execute("""
        CREATE TABLE IF NOT EXISTS brti_candles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            period INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            open_price REAL NOT NULL,
            high_price REAL NOT NULL,
            low_price REAL NOT NULL,
            close_price REAL NOT NULL,
            volume INTEGER NOT NULL,
            UNIQUE(period, ts)
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_brti_candles_period_ts
        ON brti_candles(period, ts)
    """)

    # BRTI features — computed technical indicators
    c.execute("""
        CREATE TABLE IF NOT EXISTS brti_features (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            features_json TEXT NOT NULL,
            ts INTEGER NOT NULL
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_brti_features_ts
        ON brti_features(ts)
    """)

    # Generic price ticks — individual exchange prices for any asset
    c.execute("""
        CREATE TABLE IF NOT EXISTS price_ticks (
            id INTEGER PRIMARY KEY,
            asset TEXT NOT NULL,
            exchange TEXT NOT NULL,
            price REAL NOT NULL,
            ts INTEGER NOT NULL
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_price_ticks_asset_ts
        ON price_ticks(asset, ts)
    """)

    # Generic price aggregates — weighted average across exchanges for any asset
    c.execute("""
        CREATE TABLE IF NOT EXISTS price_aggregates (
            id INTEGER PRIMARY KEY,
            asset TEXT NOT NULL,
            price REAL NOT NULL,
            num_exchanges INTEGER NOT NULL,
            dispersion REAL,
            ts INTEGER NOT NULL
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_price_agg_asset_ts
        ON price_aggregates(asset, ts)
    """)

    conn.commit()
    conn.close()
    logger.info(f"Database initialized at {config.DB_PATH}")


# ── Snapshot helpers ────────────────────────────────────────

def save_snapshot(ticker, event_ticker=None, title=None, yes_price=None,
                  no_price=None, volume=None, open_interest=None, status=None,
                  close_time=None, extra=None):
    conn = get_db()
    conn.execute(
        """INSERT INTO market_snapshots
        (ticker, event_ticker, title, yes_price, no_price, volume,
         open_interest, status, close_time, snapshot_ts, extra_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (ticker, event_ticker, title, yes_price, no_price, volume,
         open_interest, status, close_time, int(time.time()),
         json.dumps(extra) if extra else None),
    )
    conn.commit()
    conn.close()


def get_snapshots(ticker, since_ts=None, limit=100):
    conn = get_db()
    if since_ts:
        rows = conn.execute(
            "SELECT * FROM market_snapshots WHERE ticker=? AND snapshot_ts>=? ORDER BY snapshot_ts DESC LIMIT ?",
            (ticker, since_ts, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM market_snapshots WHERE ticker=? ORDER BY snapshot_ts DESC LIMIT ?",
            (ticker, limit),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_latest_snapshot(ticker):
    conn = get_db()
    row = conn.execute(
        "SELECT * FROM market_snapshots WHERE ticker=? ORDER BY snapshot_ts DESC LIMIT 1",
        (ticker,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


# ── Alert helpers ───────────────────────────────────────────

def save_alert(ticker, alert_type, message, data=None):
    conn = get_db()
    conn.execute(
        "INSERT INTO alerts (ticker, alert_type, message, data_json, triggered_ts) VALUES (?, ?, ?, ?, ?)",
        (ticker, alert_type, message, json.dumps(data) if data else None, int(time.time())),
    )
    conn.commit()
    conn.close()


def get_recent_alerts(limit=50, unack_only=False):
    conn = get_db()
    query = "SELECT * FROM alerts"
    if unack_only:
        query += " WHERE acknowledged=0"
    query += " ORDER BY triggered_ts DESC LIMIT ?"
    rows = conn.execute(query, (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Paper trading helpers ───────────────────────────────────

def init_paper_balance():
    """Set starting paper balance if none exists."""
    conn = get_db()
    row = conn.execute("SELECT COUNT(*) as cnt FROM paper_balance").fetchone()
    if row["cnt"] == 0:
        conn.execute(
            "INSERT INTO paper_balance (balance, change_amount, reason, ts) VALUES (?, ?, ?, ?)",
            (config.PAPER_STARTING_BALANCE, config.PAPER_STARTING_BALANCE, "Starting balance", int(time.time())),
        )
        conn.commit()
    conn.close()


def get_paper_balance():
    conn = get_db()
    row = conn.execute("SELECT balance FROM paper_balance ORDER BY ts DESC LIMIT 1").fetchone()
    conn.close()
    return row["balance"] if row else 0


def update_paper_balance(change, reason=""):
    conn = get_db()
    current = get_paper_balance()
    new_balance = current + change
    conn.execute(
        "INSERT INTO paper_balance (balance, change_amount, reason, ts) VALUES (?, ?, ?, ?)",
        (new_balance, change, reason, int(time.time())),
    )
    conn.commit()
    conn.close()
    return new_balance


def save_paper_trade(ticker, side, price, count, event_ticker=None, notes=None):
    conn = get_db()
    conn.execute(
        """INSERT INTO paper_trades
        (ticker, event_ticker, side, price, count, entry_ts, status, notes)
        VALUES (?, ?, ?, ?, ?, ?, 'open', ?)""",
        (ticker, event_ticker, side, price, count, int(time.time()), notes),
    )
    conn.commit()
    conn.close()


def close_paper_trade(trade_id, exit_price, reason=""):
    """
    Close a paper trade at the given exit price AND credit the balance.

    This is the single source of truth for closing trades. It:
      1. Calculates PnL
      2. Updates the trade record
      3. Credits the sale proceeds back to the balance

    exit_price is always the bid price for the SAME SIDE as the trade:
      - YES trade closed at YES bid
      - NO trade closed at NO bid

    PnL = (exit_price - entry_price) * count for BOTH sides.
    """
    conn = get_db()
    trade = conn.execute("SELECT * FROM paper_trades WHERE id=?", (trade_id,)).fetchone()
    if not trade:
        conn.close()
        return None

    trade = dict(trade)
    pnl = (exit_price - trade["price"]) * trade["count"]

    conn.execute(
        "UPDATE paper_trades SET exit_price=?, exit_ts=?, pnl=?, status='closed' WHERE id=?",
        (exit_price, int(time.time()), pnl, trade_id),
    )
    conn.commit()
    conn.close()

    # Credit the sale proceeds back to the balance
    credit = exit_price * trade["count"]
    if not reason:
        reason = f"Sold trade #{trade_id} @ {exit_price}¢ (PnL: {pnl:+d}¢)"
    update_paper_balance(credit, reason)

    return pnl


def get_paper_trades(status=None):
    conn = get_db()
    if status:
        rows = conn.execute(
            "SELECT * FROM paper_trades WHERE status=? ORDER BY entry_ts DESC", (status,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM paper_trades ORDER BY entry_ts DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Watchlist helpers ───────────────────────────────────────

def add_to_watchlist(ticker, event_ticker=None, title=None, notes=None):
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO watchlist (ticker, event_ticker, title, added_ts, notes) VALUES (?, ?, ?, ?, ?)",
        (ticker, event_ticker, title, int(time.time()), notes),
    )
    conn.commit()
    conn.close()


def remove_from_watchlist(ticker):
    conn = get_db()
    conn.execute("DELETE FROM watchlist WHERE ticker=?", (ticker,))
    conn.commit()
    conn.close()


def get_watchlist():
    conn = get_db()
    rows = conn.execute("SELECT * FROM watchlist ORDER BY added_ts DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── BRTI helpers ──────────────────────────────────────────────

def save_brti_tick(exchange, price, ts):
    conn = get_db()
    conn.execute(
        "INSERT INTO brti_ticks (exchange, price, ts) VALUES (?, ?, ?)",
        (exchange, price, ts),
    )
    conn.commit()
    conn.close()


def get_brti_ticks_since(since_ts, exchange=None):
    conn = get_db()
    if exchange:
        rows = conn.execute(
            "SELECT * FROM brti_ticks WHERE ts>=? AND exchange=? ORDER BY ts",
            (since_ts, exchange),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM brti_ticks WHERE ts>=? ORDER BY ts", (since_ts,)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_brti_aggregate(price, num_exchanges, dispersion, ts):
    conn = get_db()
    conn.execute(
        "INSERT INTO brti_aggregate (price, num_exchanges, dispersion, ts) VALUES (?, ?, ?, ?)",
        (price, num_exchanges, dispersion, ts),
    )
    conn.commit()
    conn.close()


def get_brti_aggregates_since(since_ts):
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM brti_aggregate WHERE ts>=? ORDER BY ts", (since_ts,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def save_brti_candle(period, ts, open_price, high_price, low_price, close_price, volume):
    conn = get_db()
    conn.execute(
        """INSERT OR REPLACE INTO brti_candles
        (period, ts, open_price, high_price, low_price, close_price, volume)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (period, ts, open_price, high_price, low_price, close_price, volume),
    )
    conn.commit()
    conn.close()


def get_brti_candles(period, since_ts=None, limit=500):
    conn = get_db()
    if since_ts:
        rows = conn.execute(
            "SELECT * FROM brti_candles WHERE period=? AND ts>=? ORDER BY ts LIMIT ?",
            (period, since_ts, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM brti_candles WHERE period=? ORDER BY ts DESC LIMIT ?",
            (period, limit),
        ).fetchall()
        rows = list(reversed(rows))
    conn.close()
    return [dict(r) for r in rows]


def save_brti_features(features, ts):
    conn = get_db()
    conn.execute(
        "INSERT INTO brti_features (features_json, ts) VALUES (?, ?)",
        (json.dumps(features), ts),
    )
    conn.commit()
    conn.close()


def get_brti_features_all(since_ts=0):
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM brti_features WHERE ts>=? ORDER BY ts", (since_ts,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Generic price helpers ──────────────────────────────────

def save_price_tick(asset, exchange, price, ts):
    conn = get_db()
    conn.execute(
        "INSERT INTO price_ticks (asset, exchange, price, ts) VALUES (?, ?, ?, ?)",
        (asset, exchange, price, ts),
    )
    conn.commit()
    conn.close()


def save_price_aggregate(asset, price, num_exchanges, dispersion, ts):
    conn = get_db()
    conn.execute(
        "INSERT INTO price_aggregates (asset, price, num_exchanges, dispersion, ts) VALUES (?, ?, ?, ?, ?)",
        (asset, price, num_exchanges, dispersion, ts),
    )
    conn.commit()
    conn.close()


def get_price_aggregates(asset, since_ts=None, limit=500):
    conn = get_db()
    if since_ts:
        rows = conn.execute(
            "SELECT * FROM price_aggregates WHERE asset=? AND ts>=? ORDER BY ts DESC LIMIT ?",
            (asset, since_ts, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM price_aggregates WHERE asset=? ORDER BY ts DESC LIMIT ?",
            (asset, limit),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_latest_price(asset):
    conn = get_db()
    row = conn.execute(
        "SELECT price FROM price_aggregates WHERE asset=? ORDER BY ts DESC LIMIT 1",
        (asset,),
    ).fetchone()
    conn.close()
    return row["price"] if row else None
