#!/usr/bin/env python3
"""
report.py — Trade history and performance reports.

Shows you what both bots have been doing, what worked, what didn't,
and where to tune. Pulls from the SQLite database so it works even
after the bots are stopped.

Usage:
    python3 report.py                    # Full summary
    python3 report.py trades             # All trades (paper + live)
    python3 report.py trades --last 20   # Last 20 trades
    python3 report.py winners            # Only profitable trades
    python3 report.py losers             # Only losing trades
    python3 report.py balance            # Balance history over time
    python3 report.py by-ticker          # Performance grouped by ticker
    python3 report.py by-strategy        # Performance by edge type
    python3 report.py log                # Recent log entries
    python3 report.py log --grep error   # Filter log entries
    python3 report.py export             # Export trades to CSV
"""

import argparse
import csv
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

# Setup path
os.chdir(os.path.dirname(os.path.abspath(__file__)))

import config
from database import get_db, init_db

# ── ANSI ──────────────────────────────────────────────────────
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
RESET = "\033[0m"


def fmt_ts(ts):
    """Format a unix timestamp as a readable date/time."""
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts).strftime("%m/%d %H:%M:%S")


def fmt_dollars(cents):
    """Format cents as dollars with color."""
    if cents is None:
        return "—"
    sign = "+" if cents >= 0 else ""
    color = GREEN if cents >= 0 else RED
    return f"{color}{sign}${cents / 100:.2f}{RESET}"


def fmt_cents(c):
    """Format cents with ¢ symbol."""
    if c is None:
        return "—"
    return f"{c}¢"


# ═══════════════════════════════════════════════════════════════
#  REPORT COMMANDS
# ═══════════════════════════════════════════════════════════════

def cmd_summary():
    """Full summary of everything."""
    conn = get_db()

    # Paper trades
    total_trades = conn.execute("SELECT COUNT(*) as c FROM paper_trades").fetchone()["c"]
    open_trades = conn.execute("SELECT COUNT(*) as c FROM paper_trades WHERE status='open'").fetchone()["c"]
    closed_trades = conn.execute("SELECT COUNT(*) as c FROM paper_trades WHERE status='closed'").fetchone()["c"]

    # PnL on closed trades
    pnl_row = conn.execute("SELECT COALESCE(SUM(pnl), 0) as total_pnl FROM paper_trades WHERE status='closed'").fetchone()
    total_pnl = pnl_row["total_pnl"]

    winners = conn.execute("SELECT COUNT(*) as c FROM paper_trades WHERE status='closed' AND pnl > 0").fetchone()["c"]
    losers = conn.execute("SELECT COUNT(*) as c FROM paper_trades WHERE status='closed' AND pnl < 0").fetchone()["c"]
    breakeven = conn.execute("SELECT COUNT(*) as c FROM paper_trades WHERE status='closed' AND pnl = 0").fetchone()["c"]

    # Current balance
    bal_row = conn.execute("SELECT balance FROM paper_balance ORDER BY ts DESC LIMIT 1").fetchone()
    balance = bal_row["balance"] if bal_row else 0

    # Time range
    first_trade = conn.execute("SELECT MIN(entry_ts) as t FROM paper_trades").fetchone()["t"]
    last_trade = conn.execute("SELECT MAX(entry_ts) as t FROM paper_trades").fetchone()["t"]

    # Open positions value
    open_cost = conn.execute(
        "SELECT COALESCE(SUM(price * count), 0) as c FROM paper_trades WHERE status='open'"
    ).fetchone()["c"]

    # Win rate
    win_rate = (winners / closed_trades * 100) if closed_trades > 0 else 0

    # Average PnL per trade
    avg_pnl = total_pnl / closed_trades if closed_trades > 0 else 0

    # Best and worst trade
    best = conn.execute("SELECT * FROM paper_trades WHERE status='closed' ORDER BY pnl DESC LIMIT 1").fetchone()
    worst = conn.execute("SELECT * FROM paper_trades WHERE status='closed' ORDER BY pnl ASC LIMIT 1").fetchone()

    # Live trades
    live_count = conn.execute("SELECT COUNT(*) as c FROM live_trades").fetchone()["c"]

    conn.close()

    print(f"\n  {BOLD}{'═' * 70}{RESET}")
    print(f"  {BOLD}  KALSHI BOT — PERFORMANCE REPORT{RESET}")
    print(f"  {BOLD}{'═' * 70}{RESET}")
    print()

    print(f"  {BOLD}OVERVIEW{RESET}")
    print(f"  Paper Balance:   {BOLD}${balance / 100:.2f}{RESET}")
    print(f"  Starting:        ${config.PAPER_STARTING_BALANCE / 100:.2f}")
    print(f"  Net PnL:         {fmt_dollars(balance - config.PAPER_STARTING_BALANCE)}")
    print(f"  Open Exposure:   ${open_cost / 100:.2f}")
    if first_trade:
        print(f"  First Trade:     {fmt_ts(first_trade)}")
        print(f"  Last Trade:      {fmt_ts(last_trade)}")
    print()

    print(f"  {BOLD}PAPER TRADES{RESET}")
    print(f"  Total:           {total_trades}")
    print(f"  Open:            {open_trades}")
    print(f"  Closed:          {closed_trades}")
    if closed_trades > 0:
        print(f"  Winners:         {GREEN}{winners}{RESET} ({win_rate:.0f}%)")
        print(f"  Losers:          {RED}{losers}{RESET}")
        print(f"  Breakeven:       {breakeven}")
        print(f"  Realized PnL:    {fmt_dollars(total_pnl)}")
        print(f"  Avg PnL/Trade:   {fmt_dollars(int(avg_pnl))}")
    if best:
        print(f"  Best Trade:      {fmt_dollars(best['pnl'])}  {best['ticker'][:35]}")
    if worst:
        print(f"  Worst Trade:     {fmt_dollars(worst['pnl'])}  {worst['ticker'][:35]}")
    print()

    if live_count > 0:
        print(f"  {BOLD}LIVE TRADES{RESET}")
        print(f"  Total:           {live_count}")
        print()

    # Recent trades preview
    print(f"  {BOLD}LAST 5 TRADES{RESET}")
    conn = get_db()
    recent = conn.execute(
        "SELECT * FROM paper_trades ORDER BY entry_ts DESC LIMIT 5"
    ).fetchall()
    conn.close()

    if recent:
        print(f"  {'TIME':<18s} {'SIDE':>4s} {'PRICE':>6s} {'QTY':>4s} {'STATUS':>7s} {'PNL':>10s}  TICKER")
        print(f"  {'─' * 70}")
        for r in recent:
            side_c = GREEN + "YES" if r["side"] == "yes" else RED + "NO "
            pnl_str = fmt_dollars(r["pnl"]) if r["pnl"] is not None else f"{DIM}open{RESET}"
            print(
                f"  {fmt_ts(r['entry_ts']):<18s} {side_c}{RESET} "
                f"{fmt_cents(r['price']):>6s} {r['count']:>4d} "
                f"{r['status']:>7s} {pnl_str:>18s}  {r['ticker'][:30]}"
            )
    else:
        print(f"  {DIM}No trades yet.{RESET}")

    print()


def cmd_trades(last=50, side_filter=None, pnl_filter=None):
    """Show trade history."""
    conn = get_db()
    query = "SELECT * FROM paper_trades"
    conditions = []

    if pnl_filter == "winners":
        conditions.append("status='closed' AND pnl > 0")
    elif pnl_filter == "losers":
        conditions.append("status='closed' AND pnl < 0")

    if side_filter:
        conditions.append(f"side='{side_filter}'")

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += f" ORDER BY entry_ts DESC LIMIT {last}"

    rows = conn.execute(query).fetchall()
    conn.close()

    if not rows:
        print(f"\n  {DIM}No trades match the filter.{RESET}\n")
        return

    print(f"\n  {BOLD}TRADE HISTORY{RESET} (showing {len(rows)})")
    print(f"  {'ID':>5s}  {'TIME':<18s} {'SIDE':>4s} {'PRICE':>6s} {'QTY':>4s} {'STATUS':>7s} {'PNL':>10s}  TICKER")
    print(f"  {'─' * 80}")

    for r in rows:
        side_c = GREEN + "YES" if r["side"] == "yes" else RED + "NO "
        pnl_str = fmt_dollars(r["pnl"]) if r["pnl"] is not None else f"{DIM}—{RESET}"
        status_c = r["status"]
        if status_c == "open":
            status_c = f"{CYAN}open{RESET}   "
        elif r["pnl"] and r["pnl"] > 0:
            status_c = f"{GREEN}closed{RESET} "
        elif r["pnl"] and r["pnl"] < 0:
            status_c = f"{RED}closed{RESET} "

        print(
            f"  {r['id']:>5d}  {fmt_ts(r['entry_ts']):<18s} {side_c}{RESET} "
            f"{fmt_cents(r['price']):>6s} {r['count']:>4d} "
            f"{status_c} {pnl_str:>18s}  {r['ticker'][:32]}"
        )

    print()


def cmd_by_ticker():
    """Performance breakdown by ticker."""
    conn = get_db()
    rows = conn.execute("""
        SELECT
            ticker,
            COUNT(*) as trades,
            SUM(CASE WHEN status='open' THEN 1 ELSE 0 END) as open_count,
            SUM(CASE WHEN status='closed' AND pnl > 0 THEN 1 ELSE 0 END) as wins,
            SUM(CASE WHEN status='closed' AND pnl < 0 THEN 1 ELSE 0 END) as losses,
            COALESCE(SUM(CASE WHEN status='closed' THEN pnl END), 0) as total_pnl,
            AVG(price) as avg_entry
        FROM paper_trades
        GROUP BY ticker
        ORDER BY total_pnl DESC
    """).fetchall()
    conn.close()

    if not rows:
        print(f"\n  {DIM}No trades yet.{RESET}\n")
        return

    print(f"\n  {BOLD}PERFORMANCE BY TICKER{RESET}")
    print(f"  {'TICKER':<40s} {'TRADES':>6s} {'OPEN':>5s} {'W':>3s} {'L':>3s} {'WIN%':>5s} {'PNL':>12s} {'AVG ENTRY':>9s}")
    print(f"  {'─' * 90}")

    for r in rows:
        closed = r["wins"] + r["losses"]
        win_pct = (r["wins"] / closed * 100) if closed > 0 else 0
        pnl_str = fmt_dollars(r["total_pnl"])
        ticker_short = r["ticker"][:38]
        print(
            f"  {ticker_short:<40s} {r['trades']:>6d} {r['open_count']:>5d} "
            f"{r['wins']:>3d} {r['losses']:>3d} {win_pct:>4.0f}% "
            f"{pnl_str:>20s} {fmt_cents(int(r['avg_entry'])):>9s}"
        )

    print()


def cmd_by_strategy():
    """Performance by edge type / strategy (from trade notes)."""
    conn = get_db()
    rows = conn.execute("""
        SELECT
            COALESCE(notes, 'unknown') as strategy,
            COUNT(*) as trades,
            SUM(CASE WHEN status='closed' AND pnl > 0 THEN 1 ELSE 0 END) as wins,
            SUM(CASE WHEN status='closed' AND pnl < 0 THEN 1 ELSE 0 END) as losses,
            COALESCE(SUM(CASE WHEN status='closed' THEN pnl END), 0) as total_pnl
        FROM paper_trades
        GROUP BY notes
        ORDER BY total_pnl DESC
    """).fetchall()
    conn.close()

    if not rows:
        print(f"\n  {DIM}No trades yet.{RESET}\n")
        return

    print(f"\n  {BOLD}PERFORMANCE BY STRATEGY{RESET}")
    print(f"  {'STRATEGY':<25s} {'TRADES':>7s} {'W':>4s} {'L':>4s} {'WIN%':>6s} {'PNL':>12s}")
    print(f"  {'─' * 65}")

    for r in rows:
        closed = r["wins"] + r["losses"]
        win_pct = (r["wins"] / closed * 100) if closed > 0 else 0
        pnl_str = fmt_dollars(r["total_pnl"])
        print(
            f"  {r['strategy'][:24]:<25s} {r['trades']:>7d} "
            f"{r['wins']:>4d} {r['losses']:>4d} {win_pct:>5.0f}% "
            f"{pnl_str:>20s}"
        )

    print()


def cmd_balance():
    """Show balance history over time."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM paper_balance ORDER BY ts ASC"
    ).fetchall()
    conn.close()

    if not rows:
        print(f"\n  {DIM}No balance history.{RESET}\n")
        return

    print(f"\n  {BOLD}BALANCE HISTORY{RESET}")
    print(f"  {'TIME':<18s} {'BALANCE':>10s} {'CHANGE':>12s}  REASON")
    print(f"  {'─' * 65}")

    for r in rows[-30:]:  # last 30 entries
        change_str = fmt_dollars(r["change_amount"])
        print(
            f"  {fmt_ts(r['ts']):<18s} ${r['balance'] / 100:>8.2f} "
            f"{change_str:>20s}  {(r['reason'] or '')[:25]}"
        )

    print(f"\n  {DIM}Showing last {min(30, len(rows))} of {len(rows)} entries{RESET}\n")


def cmd_log(grep=None, last=50):
    """Show recent log file entries."""
    log_path = config.LOG_FILE
    if not log_path.exists():
        print(f"\n  {DIM}No log file found at {log_path}{RESET}\n")
        return

    with open(log_path, "r") as f:
        lines = f.readlines()

    if grep:
        lines = [l for l in lines if grep.lower() in l.lower()]

    lines = lines[-last:]

    print(f"\n  {BOLD}BOT LOG{RESET}" + (f" (filtered: '{grep}')" if grep else ""))
    print(f"  {'─' * 70}")
    for line in lines:
        line = line.rstrip()
        # Color code by level
        if "ERROR" in line:
            print(f"  {RED}{line}{RESET}")
        elif "WARNING" in line:
            print(f"  {YELLOW}{line}{RESET}")
        elif "trade" in line.lower() or "order" in line.lower():
            print(f"  {GREEN}{line}{RESET}")
        else:
            print(f"  {DIM}{line}{RESET}")

    print()


def cmd_export():
    """Export all trades to CSV."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM paper_trades ORDER BY entry_ts ASC").fetchall()
    conn.close()

    if not rows:
        print(f"\n  {DIM}No trades to export.{RESET}\n")
        return

    out_path = config.DATA_DIR / "trades_export.csv"
    with open(out_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "id", "ticker", "event_ticker", "side", "price_cents",
            "count", "entry_time", "exit_price_cents", "exit_time",
            "pnl_cents", "status", "notes",
        ])
        for r in rows:
            writer.writerow([
                r["id"], r["ticker"], r["event_ticker"], r["side"],
                r["price"], r["count"],
                datetime.fromtimestamp(r["entry_ts"]).isoformat() if r["entry_ts"] else "",
                r["exit_price"],
                datetime.fromtimestamp(r["exit_ts"]).isoformat() if r["exit_ts"] else "",
                r["pnl"], r["status"], r["notes"],
            ])

    print(f"\n  {GREEN}Exported {len(rows)} trades to:{RESET}")
    print(f"  {out_path}\n")


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="Kalshi Bot — Trade Reports",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Commands:
    (none)       Full summary
    trades       All trades
    winners      Only winning trades
    losers       Only losing trades
    balance      Balance history
    by-ticker    Performance by market
    by-strategy  Performance by strategy
    log          Recent log entries
    export       Export trades to CSV
        """,
    )
    parser.add_argument("command", nargs="?", default="summary",
                        choices=["summary", "trades", "winners", "losers",
                                 "balance", "by-ticker", "by-strategy",
                                 "log", "export", "reset-balance"])
    parser.add_argument("--last", type=int, default=50, help="Number of entries to show")
    parser.add_argument("--grep", type=str, default=None, help="Filter log entries")
    parser.add_argument("--side", choices=["yes", "no"], default=None, help="Filter by side")
    args = parser.parse_args()

    init_db()

    if args.command == "summary":
        cmd_summary()
    elif args.command == "trades":
        cmd_trades(last=args.last, side_filter=args.side)
    elif args.command == "winners":
        cmd_trades(last=args.last, pnl_filter="winners")
    elif args.command == "losers":
        cmd_trades(last=args.last, pnl_filter="losers")
    elif args.command == "balance":
        cmd_balance()
    elif args.command == "by-ticker":
        cmd_by_ticker()
    elif args.command == "by-strategy":
        cmd_by_strategy()
    elif args.command == "log":
        cmd_log(grep=args.grep, last=args.last)
    elif args.command == "export":
        cmd_export()
    elif args.command == "reset-balance":
        cmd_reset_balance()


def cmd_reset_balance():
    """Reset paper balance to starting amount and close all open trades."""
    conn = get_db()

    # Close all open paper trades as cancelled (PnL = 0)
    open_count = conn.execute(
        "SELECT COUNT(*) as cnt FROM paper_trades WHERE status='open'"
    ).fetchone()["cnt"]

    if open_count > 0:
        conn.execute(
            "UPDATE paper_trades SET status='cancelled', exit_ts=?, pnl=0 WHERE status='open'",
            (int(time.time()),),
        )
        print(f"  {YELLOW}Cancelled {open_count} open paper trades.{RESET}")

    # Wipe balance ledger and start fresh
    conn.execute("DELETE FROM paper_balance")
    starting = config.PAPER_STARTING_BALANCE
    conn.execute(
        "INSERT INTO paper_balance (balance, change_amount, reason, ts) VALUES (?, ?, ?, ?)",
        (starting, starting, "Balance reset", int(time.time())),
    )
    conn.commit()
    conn.close()

    print(f"\n  {GREEN}Paper balance reset to ${starting / 100:.2f}{RESET}")
    print(f"  Previous trades are preserved (closed trades unaffected).\n")


if __name__ == "__main__":
    main()
