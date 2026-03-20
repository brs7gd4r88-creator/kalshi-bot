#!/usr/bin/env python3
"""
Ingest historical BTC 1-min candle data from CSV into the BRTI database.

Usage:
    python3 ingest_historical.py <csv_path> [--days 90] [--backfill-features]

CSV format expected: Timestamp,Open,High,Low,Close,Volume
Timestamp is unix epoch (float).

Only ingests recent data by default (last 90 days) since older data
isn't useful for training a 15-min predictor on current market regimes.
"""
import sys
import csv
import time
import json
import logging
from pathlib import Path

import config
from database import init_db, get_db, save_brti_features
from feature_engine import FeatureEngine, build_candles_from_ticks

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def ingest_csv(csv_path, days=90):
    """
    Read CSV and insert 1-min candles + synthetic aggregate ticks into DB.

    Args:
        csv_path: path to the CSV file
        days: only import the last N days of data
    """
    init_db()
    conn = get_db()

    cutoff_ts = int(time.time()) - (days * 86400)
    logger.info(f"Ingesting data from last {days} days (since ts={cutoff_ts})")

    # Count rows first for progress
    total_rows = 0
    with open(csv_path, "r") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = int(float(row["Timestamp"]))
            if ts >= cutoff_ts:
                total_rows += 1

    logger.info(f"Found {total_rows:,} rows to import")

    # Import candles and aggregate ticks
    imported = 0
    batch_candles = []
    batch_aggregates = []
    batch_size = 5000

    with open(csv_path, "r") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = int(float(row["Timestamp"]))
            if ts < cutoff_ts:
                continue

            open_p = float(row["Open"])
            high_p = float(row["High"])
            low_p = float(row["Low"])
            close_p = float(row["Close"])
            volume = float(row["Volume"])

            # Store as 1-min candle
            batch_candles.append((60, ts, open_p, high_p, low_p, close_p, max(1, int(volume * 100))))

            # Store as aggregate tick (using close price as the "aggregate")
            batch_aggregates.append((close_p, 1, 0.0, ts))

            imported += 1

            if len(batch_candles) >= batch_size:
                conn.executemany(
                    "INSERT OR REPLACE INTO brti_candles (period, ts, open_price, high_price, low_price, close_price, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    batch_candles,
                )
                conn.executemany(
                    "INSERT INTO brti_aggregate (price, num_exchanges, dispersion, ts) VALUES (?, ?, ?, ?)",
                    batch_aggregates,
                )
                conn.commit()
                batch_candles = []
                batch_aggregates = []

                if imported % 50000 == 0:
                    pct = imported / total_rows * 100
                    logger.info(f"  {imported:,} / {total_rows:,} ({pct:.0f}%)")

    # Final batch
    if batch_candles:
        conn.executemany(
            "INSERT OR REPLACE INTO brti_candles (period, ts, open_price, high_price, low_price, close_price, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
            batch_candles,
        )
        conn.executemany(
            "INSERT INTO brti_aggregate (price, num_exchanges, dispersion, ts) VALUES (?, ?, ?, ?)",
            batch_aggregates,
        )
        conn.commit()

    conn.close()
    logger.info(f"Imported {imported:,} 1-min candles")
    return imported


def build_higher_timeframe_candles():
    """Build 5-min and 15-min candles from the imported 1-min data."""
    logger.info("Building 5-min and 15-min candles...")
    conn = get_db()

    # Read all 1-min candles
    rows = conn.execute("SELECT * FROM brti_candles WHERE period=60 ORDER BY ts").fetchall()
    candles_1m = [dict(r) for r in rows]
    logger.info(f"  {len(candles_1m):,} 1-min candles loaded")

    # Build 5-min candles
    ticks_for_candles = [{"price": c["close_price"], "ts": c["ts"]} for c in candles_1m]

    for period in [300, 900]:
        label = "5-min" if period == 300 else "15-min"
        candles = build_candles_from_ticks(ticks_for_candles, period)
        batch = []
        for c in candles:
            batch.append((c["period"], c["ts"], c["open"], c["high"], c["low"], c["close"], c["volume"]))
        conn.executemany(
            "INSERT OR REPLACE INTO brti_candles (period, ts, open_price, high_price, low_price, close_price, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
        conn.commit()
        logger.info(f"  Built {len(candles):,} {label} candles")

    conn.close()


def backfill_features():
    """Compute and store features for all available candle data."""
    logger.info("Backfilling features (this takes a while)...")
    conn = get_db()
    engine = FeatureEngine()

    # Load all candles by period
    candles_1m = [dict(r) for r in conn.execute("SELECT * FROM brti_candles WHERE period=60 ORDER BY ts").fetchall()]
    candles_5m = [dict(r) for r in conn.execute("SELECT * FROM brti_candles WHERE period=300 ORDER BY ts").fetchall()]
    candles_15m = [dict(r) for r in conn.execute("SELECT * FROM brti_candles WHERE period=900 ORDER BY ts").fetchall()]
    conn.close()

    logger.info(f"  Candles: {len(candles_1m):,} 1m, {len(candles_5m):,} 5m, {len(candles_15m):,} 15m")

    # Compute features at every 15-min boundary using a sliding window
    # Need at least 60 1-min candles for indicators to warm up
    min_warmup = 60
    if len(candles_1m) < min_warmup:
        logger.error("Not enough 1-min candles for feature computation")
        return

    feature_count = 0
    batch = []

    # Walk through 15-min candles and compute features at each point
    for i, c15 in enumerate(candles_15m):
        ts = c15["ts"]

        # Get all candles up to this timestamp
        c1m_window = [c for c in candles_1m if c["ts"] <= ts][-120:]  # last 120 1-min candles
        c5m_window = [c for c in candles_5m if c["ts"] <= ts][-60:]
        c15m_window = [c for c in candles_15m if c["ts"] <= ts][-30:]

        if len(c1m_window) < min_warmup:
            continue

        features = engine.compute_from_candles(c1m_window, c5m_window, c15m_window)

        # Skip if too many None features
        non_none = sum(1 for v in features.values() if v is not None)
        if non_none < 10:
            continue

        batch.append((json.dumps(features), ts))
        feature_count += 1

        if len(batch) >= 1000:
            conn = get_db()
            conn.executemany("INSERT INTO brti_features (features_json, ts) VALUES (?, ?)", batch)
            conn.commit()
            conn.close()
            batch = []

            if feature_count % 5000 == 0:
                logger.info(f"  {feature_count:,} feature vectors computed")

    # Final batch
    if batch:
        conn = get_db()
        conn.executemany("INSERT INTO brti_features (features_json, ts) VALUES (?, ?)", batch)
        conn.commit()
        conn.close()

    logger.info(f"Backfilled {feature_count:,} feature vectors")
    return feature_count


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return

    csv_path = sys.argv[1]
    if not Path(csv_path).exists():
        print(f"  File not found: {csv_path}")
        return

    days = 90
    do_features = False

    for i, arg in enumerate(sys.argv[2:], 2):
        if arg == "--days" and i + 1 < len(sys.argv):
            days = int(sys.argv[i + 1])
        if arg == "--backfill-features":
            do_features = True

    print(f"\n  BRTI Historical Data Ingestion")
    print(f"  {'=' * 40}")
    print(f"  Source: {csv_path}")
    print(f"  Window: last {days} days\n")

    ingest_csv(csv_path, days=days)
    build_higher_timeframe_candles()

    if do_features:
        backfill_features()

    print(f"\n  Done. Run 'python3 train_model.py' to train the model.\n")


if __name__ == "__main__":
    main()
