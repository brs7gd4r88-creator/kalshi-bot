#!/usr/bin/env python3
"""
Train XGBoost model for BRTI 15-minute BTC direction prediction.

Usage:
    python3 train_model.py                # Train with all available data
    python3 train_model.py --days 7       # Train with last 7 days
    python3 train_model.py --evaluate-only  # Just evaluate existing model/features

Walk-forward temporal validation — never leaks future data.
"""
import sys
import os
import time
import json
import logging
from pathlib import Path

import config
from database import get_brti_candles, get_brti_features_all, init_db
from feature_engine import FeatureEngine

logger = logging.getLogger(__name__)

# 15-min prediction horizon in seconds
HORIZON = 900


def load_training_data(days=None):
    """
    Load feature vectors and labels from the database.

    Label: 1 if price went UP over next 15 minutes, 0 if DOWN.
    Uses 1-min candle close prices to determine direction.
    """
    now = int(time.time())
    if days:
        since_ts = now - (days * 86400)
    else:
        since_ts = 0

    # Get all stored features
    features_rows = get_brti_features_all(since_ts=since_ts)
    if not features_rows:
        print("  No feature data found. Run the collector first.")
        return None, None, None

    # Get 1-min candles for labeling — need all of them
    candles = get_brti_candles(60, since_ts=since_ts, limit=10_000_000)
    if not candles:
        print("  No candle data found.")
        return None, None, None

    # Build a lookup: ts -> close price (using nearest candle)
    candle_prices = {c["ts"]: c.get("close") or c.get("close_price") for c in candles}
    candle_times = sorted(candle_prices.keys())

    import bisect
    def get_price_at(ts):
        """Find the closest candle close price near ts (within 120s)."""
        idx = bisect.bisect_left(candle_times, ts)
        best = None
        best_diff = 120  # max 2 min tolerance
        for i in range(max(0, idx - 1), min(len(candle_times), idx + 2)):
            diff = abs(candle_times[i] - ts)
            if diff < best_diff:
                best_diff = diff
                best = candle_prices[candle_times[i]]
        return best

    feature_names = FeatureEngine.FEATURE_NAMES
    X = []
    y = []
    timestamps = []

    for row in features_rows:
        ts = row["ts"]
        features_json = row["features_json"]

        try:
            features = json.loads(features_json)
        except (json.JSONDecodeError, TypeError):
            continue

        # Get current price and future price
        current_price = get_price_at(ts)
        future_price = get_price_at(ts + HORIZON)

        if current_price is None or future_price is None:
            continue

        # Label: 1 = UP, 0 = DOWN
        label = 1 if future_price > current_price else 0

        # Build feature vector
        vector = []
        skip = False
        for name in feature_names:
            val = features.get(name)
            if val is None:
                val = 0.0
            vector.append(float(val))

        X.append(vector)
        y.append(label)
        timestamps.append(ts)

    return X, y, timestamps


def train_model(X, y, timestamps):
    """
    Train XGBoost with walk-forward validation.

    Uses first 70% for training, last 30% for testing.
    Temporal split — no future leakage.
    """
    import numpy as np
    import xgboost as xgb

    X = np.array(X)
    y = np.array(y)

    # Temporal split
    split_idx = int(len(X) * 0.7)
    X_train, X_test = X[:split_idx], X[split_idx:]
    y_train, y_test = y[:split_idx], y[split_idx:]

    print(f"\n  Training samples: {len(X_train)}")
    print(f"  Test samples:     {len(X_test)}")
    print(f"  Class balance:    {sum(y_train)}/{len(y_train)} UP in train, {sum(y_test)}/{len(y_test)} UP in test")

    # XGBoost parameters tuned for small dataset + binary classification
    model = xgb.XGBClassifier(
        n_estimators=100,
        max_depth=4,
        learning_rate=0.1,
        subsample=0.8,
        colsample_bytree=0.8,
        min_child_weight=5,
        objective="binary:logistic",
        eval_metric="logloss",
        use_label_encoder=False,
        random_state=42,
    )

    model.fit(
        X_train, y_train,
        eval_set=[(X_test, y_test)],
        verbose=False,
    )

    return model, X_train, X_test, y_train, y_test


def evaluate_model(model, X_test, y_test, feature_names=None):
    """Print model evaluation metrics."""
    import numpy as np

    y_pred = model.predict(X_test)
    y_prob = model.predict_proba(X_test)[:, 1]

    accuracy = np.mean(y_pred == y_test)
    tp = np.sum((y_pred == 1) & (y_test == 1))
    fp = np.sum((y_pred == 1) & (y_test == 0))
    fn = np.sum((y_pred == 0) & (y_test == 1))
    tn = np.sum((y_pred == 0) & (y_test == 0))

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0

    # ROC-AUC
    sorted_pairs = sorted(zip(y_prob, y_test), reverse=True)
    n_pos = sum(y_test)
    n_neg = len(y_test) - n_pos
    auc = 0.0
    tp_count = 0
    fp_count = 0
    if n_pos > 0 and n_neg > 0:
        for prob, label in sorted_pairs:
            if label == 1:
                tp_count += 1
            else:
                auc += tp_count
                fp_count += 1
        auc /= (n_pos * n_neg)

    print(f"\n  ── Model Evaluation ──────────────────")
    print(f"  Accuracy:    {accuracy:.3f}")
    print(f"  Precision:   {precision:.3f}")
    print(f"  Recall:      {recall:.3f}")
    print(f"  ROC-AUC:     {auc:.3f}")
    print(f"  Confusion:   TP={tp} FP={fp} FN={fn} TN={tn}")

    if accuracy >= 0.55:
        print(f"\n  ✓ Model accuracy {accuracy:.1%} — viable for Kalshi binary markets")
    else:
        print(f"\n  Model accuracy {accuracy:.1%} — may need more data or feature tuning")

    # Feature importance
    if feature_names:
        importances = model.feature_importances_
        ranked = sorted(zip(feature_names, importances), key=lambda x: x[1], reverse=True)
        print(f"\n  Top 10 Features:")
        for name, imp in ranked[:10]:
            bar = "#" * int(imp * 50)
            print(f"    {name:25s} {imp:.3f} {bar}")

    return {
        "accuracy": float(accuracy),
        "precision": float(precision),
        "recall": float(recall),
        "roc_auc": float(auc),
    }


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    init_db()

    days = None
    evaluate_only = False

    for i, arg in enumerate(sys.argv[1:], 1):
        if arg == "--days" and i < len(sys.argv) - 1:
            days = int(sys.argv[i + 1])
        if arg == "--evaluate-only":
            evaluate_only = True

    print("\n  BRTI Model Trainer")
    print("  " + "=" * 40)

    # Load data
    X, y, timestamps = load_training_data(days=days)
    if X is None or len(X) < 100:
        samples = len(X) if X else 0
        print(f"\n  Only {samples} labeled samples (need 100+ for training).")
        print(f"  Run 'python3 bot.py brti --collect-only' to gather more data.")
        return

    print(f"\n  Loaded {len(X)} labeled samples")
    if days:
        print(f"  Time window: last {days} days")

    if evaluate_only:
        # Load existing model and evaluate
        model_path = config.BRTI_MODEL_PATH
        if not os.path.exists(model_path):
            print(f"\n  No model found at {model_path}")
            return

        import xgboost as xgb
        model = xgb.XGBClassifier()
        model.load_model(model_path)

        import numpy as np
        X = np.array(X)
        y = np.array(y)
        evaluate_model(model, X, y, FeatureEngine.FEATURE_NAMES)
        return

    # Train
    model, X_train, X_test, y_train, y_test = train_model(X, y, timestamps)
    metrics = evaluate_model(model, X_test, y_test, FeatureEngine.FEATURE_NAMES)

    # Save model
    model_dir = Path(config.BRTI_MODEL_PATH).parent
    model_dir.mkdir(parents=True, exist_ok=True)
    model.save_model(config.BRTI_MODEL_PATH)
    print(f"\n  Model saved to {config.BRTI_MODEL_PATH}")

    # Save metrics
    metrics_path = str(config.BRTI_MODEL_PATH).replace(".json", "_metrics.json")
    with open(metrics_path, "w") as f:
        json.dump(metrics, f, indent=2)
    print(f"  Metrics saved to {metrics_path}")


if __name__ == "__main__":
    main()
