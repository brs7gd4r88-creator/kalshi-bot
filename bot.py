#!/usr/bin/env python3
"""
Kalshi Trading Bot — Main entry point.

Usage:
    python bot.py scan [--series KXBTCD]   # Scan markets (optionally filter by series)
    python bot.py hot [--series KXBTCD]    # Show hottest markets by volume
    python bot.py close-calls [--series X] # Show contested 50/50 markets
    python bot.py watch <ticker>           # Add a market to your watchlist
    python bot.py watchlist                # Show your watchlist
    python bot.py orderbook <ticker>       # Show orderbook for a market
    python bot.py paper buy <ticker> <side> <count> [price]
    python bot.py paper sell <trade_id> [price]
    python bot.py paper positions          # Show open paper positions
    python bot.py paper summary            # Paper trading P&L summary
    python bot.py paper history            # Paper trade history
    python bot.py portfolio                # Real Kalshi portfolio dashboard
    python bot.py balance                  # Check your real balance
    python bot.py positions                # Show real positions
    python bot.py orders                   # Show resting orders
    python bot.py strategies               # List available strategies
    python bot.py evaluate <strategy> <ticker>  # Test a strategy on a market
    python bot.py run <strategy> <tickers...>    # Run strategy live (if enabled)
    python bot.py loop [--series X] [interval]   # Continuous scan loop
    python bot.py brti [--series KXBTCD] [--collect-only] [--interval 10]

Series tickers:
    KXBTCD    Bitcoin price (above/below) — hourly
    KXBTC     Bitcoin price range — hourly
    INX       S&P 500
    KXETH     Ethereum
    (use any Kalshi series ticker)
"""
import sys
import time
import json
import logging
from datetime import datetime

import config
from client import KalshiClient
from database import init_db, add_to_watchlist, get_watchlist, remove_from_watchlist
from scanner import MarketScanner
from paper_trader import PaperTrader
from portfolio import PortfolioTracker
from strategies import list_strategies, get_strategy, Signal
from trader import LiveTrader, run_strategy_on_markets


def setup_logging():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, config.LOG_LEVEL),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(config.LOG_FILE),
        ],
    )


def get_series_flag():
    """Pull --series VALUE from sys.argv if present."""
    for i, arg in enumerate(sys.argv):
        if arg == "--series" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return None


def print_market_table(markets, max_rows=20):
    """Pretty print a list of markets."""
    if not markets:
        print("  No markets found.")
        return

    print(f"\n  {'TICKER':40s} {'YES':>5s} {'NO':>5s} {'VOLUME':>8s}  TITLE")
    print("  " + "-" * 90)
    for m in markets[:max_rows]:
        yes = f"{m.get('yes_price', '?')}¢" if m.get('yes_price') else "  — "
        no = f"{m.get('no_price', '?')}¢" if m.get('no_price') else "  — "
        vol = str(m.get('volume', 0))
        title = (m.get('title', '') or '')[:40]
        print(f"  {m['ticker']:40s} {yes:>5s} {no:>5s} {vol:>8s}  {title}")
    print()


def console_alert(alert):
    """Print alert to console with timestamp."""
    ts = datetime.fromtimestamp(alert["ts"]).strftime("%H:%M:%S")
    print(f"\n  >>> [{ts}] {alert['type'].upper()}: {alert['message']}")


def main():
    setup_logging()
    init_db()

    if len(sys.argv) < 2:
        print(__doc__)
        return

    cmd = sys.argv[1].lower()

    # BRTI collect-only doesn't need Kalshi API
    if cmd == "brti" and "--collect-only" in sys.argv:
        client = None
    else:
        client = KalshiClient()

    # ── Market Discovery ────────────────────────────────

    if cmd == "scan":
        scanner = MarketScanner(client)
        scanner.on_alert(console_alert)
        series = get_series_flag()
        label = f" (series: {series})" if series else ""
        print(f"\n  Scanning markets{label}...")
        alerts = scanner.scan_events(series_ticker=series)
        if not alerts:
            print("  No alerts triggered.")
        print(f"\n  Scan complete. {len(alerts)} alert(s) fired.")

    elif cmd == "hot":
        scanner = MarketScanner(client)
        series = get_series_flag()
        limit = 20
        label = f" in {series}" if series else ""
        print(f"\n  Top {limit} markets by volume{label}:")
        markets = scanner.find_hot_markets(limit=limit, series_ticker=series)
        print_market_table(markets, limit)

    elif cmd == "close-calls":
        scanner = MarketScanner(client)
        series = get_series_flag()
        label = f" in {series}" if series else ""
        print(f"\n  Most contested markets (near 50/50){label}:")
        markets = scanner.find_close_calls(series_ticker=series)
        print_market_table(markets)

    elif cmd == "orderbook":
        if len(sys.argv) < 3:
            print("  Usage: python bot.py orderbook <ticker>")
            return
        ticker = sys.argv[2]
        ob = client.get_market_orderbook(ticker, depth=10)
        print(f"\n  Orderbook for {ticker}:")
        print(f"\n  YES bids:")
        for level in (ob.get("yes") or []):
            print(f"    {level[0]}¢  x{level[1]}")
        print(f"\n  NO bids:")
        for level in (ob.get("no") or []):
            print(f"    {level[0]}¢  x{level[1]}")
        print()

    # ── Watchlist ───────────────────────────────────────

    elif cmd == "watch":
        if len(sys.argv) < 3:
            print("  Usage: python bot.py watch <ticker> [notes]")
            return
        ticker = sys.argv[2]
        notes = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else None
        add_to_watchlist(ticker, notes=notes)
        print(f"  Added {ticker} to watchlist.")

    elif cmd == "unwatch":
        if len(sys.argv) < 3:
            print("  Usage: python bot.py unwatch <ticker>")
            return
        remove_from_watchlist(sys.argv[2])
        print(f"  Removed from watchlist.")

    elif cmd == "watchlist":
        wl = get_watchlist()
        if not wl:
            print("\n  Watchlist is empty. Use 'python bot.py watch <ticker>' to add markets.")
            return
        print(f"\n  WATCHLIST ({len(wl)} markets)")
        print("  " + "-" * 60)
        for item in wl:
            added = datetime.fromtimestamp(item["added_ts"]).strftime("%Y-%m-%d")
            notes = f" — {item['notes']}" if item.get("notes") else ""
            print(f"  {item['ticker']:40s} (added {added}){notes}")
        print()

    # ── Paper Trading ───────────────────────────────────

    elif cmd == "paper":
        pt = PaperTrader(client)
        if len(sys.argv) < 3:
            print("  Usage: python bot.py paper [buy|sell|positions|summary|history]")
            return

        sub = sys.argv[2].lower()

        if sub == "buy":
            if len(sys.argv) < 6:
                print("  Usage: python bot.py paper buy <ticker> <yes|no> <count> [price]")
                return
            ticker = sys.argv[3]
            side = sys.argv[4]
            count = int(sys.argv[5])
            price = int(sys.argv[6]) if len(sys.argv) > 6 else None
            result = pt.buy(ticker, side, count, price)
            if result:
                print(f"\n  Paper trade placed:")
                print(f"    {count}x {side.upper()} {ticker} @ {result['price']}¢")
                print(f"    Cost: ${result['cost_cents']/100:.2f}")
                print(f"    Balance: ${result['balance_after']/100:.2f}")

        elif sub == "sell":
            if len(sys.argv) < 4:
                print("  Usage: python bot.py paper sell <trade_id> [exit_price]")
                return
            trade_id = int(sys.argv[3])
            exit_price = int(sys.argv[4]) if len(sys.argv) > 4 else None
            result = pt.sell(trade_id, exit_price)
            if result:
                pnl = result["pnl_cents"]
                print(f"\n  Paper trade closed:")
                print(f"    Exit: {result['exit_price']}¢")
                print(f"    PnL: {'+'if pnl>0 else ''}{pnl}¢ (${pnl/100:.2f})")
                print(f"    Balance: ${result['balance_after']/100:.2f}")

        elif sub == "positions":
            positions = pt.open_positions()
            if not positions:
                print("\n  No open paper positions.")
                return
            print(f"\n  OPEN PAPER POSITIONS ({len(positions)})")
            print("  " + "-" * 70)
            for p in positions:
                upnl = f"{'+'if p['unrealized_pnl_cents']>0 else ''}{p['unrealized_pnl_cents']}¢" if p['unrealized_pnl_cents'] is not None else "?"
                print(f"  #{p['id']:3d}  {p['ticker']:35s} {p['count']}x {p['side'].upper():3s} @ {p['entry_price']}¢  now:{p['current_price'] or '?'}¢  PnL:{upnl}")
            print()

        elif sub == "summary":
            s = pt.portfolio_summary()
            print(f"\n  PAPER TRADING SUMMARY")
            print("  " + "-" * 40)
            print(f"  Balance:        {s['balance_dollars']}")
            print(f"  Open Trades:    {s['open_trades']} ({s['open_exposure_dollars']} exposed)")
            print(f"  Closed Trades:  {s['closed_trades']}")
            print(f"  Total PnL:      {s['total_pnl_dollars']}")
            print(f"  Win Rate:       {s['win_rate']} ({s['wins']}W / {s['losses']}L)")
            print()

        elif sub == "history":
            history = pt.trade_history()
            if not history:
                print("\n  No paper trades yet.")
                return
            print(f"\n  PAPER TRADE HISTORY")
            print("  " + "-" * 80)
            for t in history:
                status = t["status"].upper()
                pnl = f"  PnL: {t.get('pnl_dollars', '')}" if t["status"] == "closed" else ""
                print(f"  #{t['id']:3d} [{status:6s}] {t['ticker']:35s} {t['count']}x {t['side'].upper():3s} @ {t['entry_price']}¢{pnl}")
            print()

    # ── Real Portfolio ──────────────────────────────────

    elif cmd == "portfolio":
        tracker = PortfolioTracker(client)
        tracker.full_dashboard()

    elif cmd == "balance":
        tracker = PortfolioTracker(client)
        b = tracker.get_balance()
        if b:
            print(f"\n  Cash: {b['balance_dollars']}  |  Positions: {b['portfolio_value_dollars']}  |  Total: {b['total_dollars']}\n")

    elif cmd == "positions":
        tracker = PortfolioTracker(client)
        positions = tracker.get_positions()
        if not positions:
            print("\n  No open positions.")
            return
        print(f"\n  POSITIONS ({len(positions)})")
        print("  " + "-" * 60)
        for p in positions:
            side = "YES" if p["yes_count"] > 0 else "NO"
            count = p["yes_count"] or p["no_count"]
            print(f"  {p['ticker']:40s} {count:>4d}x {side}")
        print()

    elif cmd == "orders":
        tracker = PortfolioTracker(client)
        orders = tracker.get_open_orders()
        if not orders:
            print("\n  No resting orders.")
            return
        print(f"\n  RESTING ORDERS ({len(orders)})")
        print("  " + "-" * 60)
        for o in orders:
            print(f"  {o['ticker']:40s} {o['remaining_count']:>4d}x {o['side'].upper()} @ {o['price']}¢")
        print()

    elif cmd == "sync":
        tracker = PortfolioTracker(client)
        n = tracker.sync_trades()
        print(f"\n  Synced {n} new trades from Kalshi.\n")

    # ── Strategies ──────────────────────────────────────

    elif cmd == "strategies":
        print("\n  AVAILABLE STRATEGIES")
        print("  " + "-" * 60)
        list_strategies()
        print()

    elif cmd == "evaluate":
        if len(sys.argv) < 4:
            print("  Usage: python bot.py evaluate <strategy_name> <ticker>")
            return
        strategy_name = sys.argv[2]
        ticker = sys.argv[3]

        strategy = get_strategy(strategy_name)
        ob = client.get_market_orderbook(ticker, depth=5)
        market_data = {
            "yes_price": ob.get("yes", [[0]])[0][0] if ob.get("yes") else 0,
            "no_price": ob.get("no", [[0]])[0][0] if ob.get("no") else 0,
            "volume": 0,
        }

        result = strategy.evaluate(ticker, market_data, client)
        print(f"\n  Strategy: {strategy.name}")
        print(f"  Market:   {ticker}")
        print(f"  Signal:   {result['signal'].value}")
        print(f"  Confidence: {result.get('confidence', 0):.0%}")
        print(f"  Reason:   {result.get('reason', '')}")
        if result.get("suggested_price"):
            print(f"  Suggested Price: {result['suggested_price']}¢")
        print()

    elif cmd == "run":
        if len(sys.argv) < 4:
            print("  Usage: python bot.py run <strategy_name> <ticker1> [ticker2] ...")
            return
        strategy_name = sys.argv[2]
        tickers = sys.argv[3:]
        results = run_strategy_on_markets(client, strategy_name, tickers)
        for ticker, result in results.items():
            print(f"  {ticker}: {result.get('action', 'unknown')} — {result.get('reason', '')}")

    # ── BRTI Predictor ─────────────────────────────────

    elif cmd == "brti":
        from brti_aggregator import BRTIAggregator
        from feature_engine import FeatureEngine

        collect_only = "--collect-only" in sys.argv
        series = get_series_flag()
        interval = config.BRTI_POLL_INTERVAL

        # Parse interval from args
        for arg in sys.argv[2:]:
            if arg in ("--collect-only", "--series"):
                continue
            if arg == series:
                continue
            try:
                interval = int(arg)
            except ValueError:
                pass

        aggregator = BRTIAggregator()
        engine = FeatureEngine()

        if collect_only:
            aggregator.run_collector(interval=interval)
        else:
            from predictor import BRTIPredictor
            predictor = BRTIPredictor()

            label = f" on {series}" if series else " on KXBTCD"
            print(f"\n  BRTI Predictor{label} — polling every {interval}s")
            print(f"  Ctrl+C to stop.\n")

            tick_count = 0
            try:
                while True:
                    result = aggregator.tick()
                    tick_count += 1

                    if result and tick_count % 20 == 0:
                        # Build candles every ~60s (20 * 3s)
                        engine.build_and_store_candles()

                    if result and tick_count % 60 == 0:
                        # Compute features and predict every ~3 min
                        features = engine.compute_and_store()
                        if features:
                            prediction = predictor.predict(features)
                            if prediction:
                                prob = prediction["probability"]
                                direction = prediction["direction"].upper()
                                conf = prediction["confidence"]
                                method = prediction["method"]
                                print(f"  >>> [{method}] {direction} P={prob:.2f} conf={conf:.0%} | {prediction['details']}")

                    if result:
                        avg = result["aggregate"]
                        disp = result["dispersion"]
                        n = len(result["prices"])
                        if tick_count % 10 == 0:
                            print(f"  [{tick_count}] avg=${avg:,.2f}  disp=${disp:.2f}  ({n} exchanges)")

                    time.sleep(interval)
            except KeyboardInterrupt:
                print(f"\n\n  Stopped after {tick_count} ticks.\n")

    # ── Continuous Loop ─────────────────────────────────

    elif cmd == "loop":
        series = get_series_flag()
        # Parse interval from remaining args (skip --series and its value)
        interval = config.SCAN_INTERVAL
        for arg in sys.argv[2:]:
            if arg == "--series":
                continue
            if arg == series:
                continue
            try:
                interval = int(arg)
            except ValueError:
                pass

        scanner = MarketScanner(client)
        scanner.on_alert(console_alert)

        label = f" on {series}" if series else ""
        print(f"\n  Starting continuous scan{label} (every {interval}s). Ctrl+C to stop.\n")
        try:
            while True:
                scanner.scan_events(series_ticker=series)
                scanner.scan_watchlist()
                time.sleep(interval)
        except KeyboardInterrupt:
            print("\n\n  Stopped.\n")

    else:
        print(f"  Unknown command: {cmd}")
        print(__doc__)


if __name__ == "__main__":
    main()
