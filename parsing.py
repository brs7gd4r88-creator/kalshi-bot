"""
Parsing helpers for Kalshi API responses.

Kalshi returns prices as dollar strings ("0.0900") and volumes as float strings ("53396.00").
We convert everything to cents (integers) internally so the rest of the bot stays simple.
"""


def dollars_to_cents(value):
    """
    Convert a dollar string like "0.0900" to cents (9).
    Also handles None, empty strings, already-int values, and floats.
    """
    if value is None or value == "":
        return 0
    if isinstance(value, (int,)):
        return value
    if isinstance(value, float):
        return int(round(value * 100))
    try:
        return int(round(float(value) * 100))
    except (ValueError, TypeError):
        return 0


def parse_volume(value):
    """
    Parse a volume string like "53396.00" to an integer (53396).
    Handles None, empty strings, ints, and floats.
    """
    if value is None or value == "":
        return 0
    if isinstance(value, int):
        return value
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return 0


def parse_market(market):
    """
    Extract standardized fields from a Kalshi market object.
    Handles both old-style (yes_bid as int) and new-style (yes_bid_dollars as string).
    Returns a dict with cents-based prices and integer volumes.
    """
    # Try new-style fields first, fall back to old-style
    yes_price = dollars_to_cents(
        market.get("yes_bid_dollars") or market.get("yes_bid")
    )
    no_price = dollars_to_cents(
        market.get("no_bid_dollars") or market.get("no_bid")
    )
    yes_ask = dollars_to_cents(
        market.get("yes_ask_dollars") or market.get("yes_ask")
    )
    no_ask = dollars_to_cents(
        market.get("no_ask_dollars") or market.get("no_ask")
    )
    last_price = dollars_to_cents(
        market.get("last_price_dollars") or market.get("last_price")
    )
    volume = parse_volume(
        market.get("volume_fp") or market.get("volume")
    )
    volume_24h = parse_volume(
        market.get("volume_24h_fp") or market.get("volume_24h")
    )
    open_interest = parse_volume(
        market.get("open_interest_fp") or market.get("open_interest")
    )

    return {
        "ticker": market.get("ticker", ""),
        "event_ticker": market.get("event_ticker", ""),
        "title": market.get("title", ""),
        "yes_price": yes_price,
        "no_price": no_price,
        "yes_ask": yes_ask,
        "no_ask": no_ask,
        "last_price": last_price,
        "volume": volume,
        "volume_24h": volume_24h,
        "open_interest": open_interest,
        "status": market.get("status", ""),
        "close_time": market.get("close_time", ""),
    }


def parse_orderbook(raw_ob):
    """
    Parse orderbook response into a standard format with cents and integers.

    Kalshi's API now returns orderbook_fp with dollar strings:
        {"orderbook_fp": {"yes_dollars": [["0.29", "186.00"], ...], "no_dollars": [...]}}

    Old format was:
        {"yes": [[29, 186], ...], "no": [[71, 50], ...]}

    Returns: {"yes": [[price_cents, size], ...], "no": [[price_cents, size], ...]}
    """
    # Try new format first
    ob_fp = raw_ob.get("orderbook_fp") or raw_ob.get("orderbook") or {}

    yes_raw = ob_fp.get("yes_dollars") or ob_fp.get("yes") or raw_ob.get("yes") or []
    no_raw = ob_fp.get("no_dollars") or ob_fp.get("no") or raw_ob.get("no") or []

    def parse_levels(levels):
        result = []
        for level in levels:
            if len(level) < 2:
                continue
            price = dollars_to_cents(level[0])
            size = parse_volume(level[1])
            if price > 0 and size > 0:
                result.append([price, size])
        return result

    return {
        "yes": parse_levels(yes_raw),
        "no": parse_levels(no_raw),
    }
