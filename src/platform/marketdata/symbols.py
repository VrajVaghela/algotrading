"""India symbol helpers (NSE/BSE ↔ Yahoo / broker formats)."""

from __future__ import annotations

from typing import Tuple

# Common index aliases used in Studio specs / UI
INDEX_ALIASES = {
    "NIFTY": "NSEI",
    "NIFTY50": "NSEI",
    "NIFTY 50": "NSEI",
    "^NSEI": "NSEI",
    "BANKNIFTY": "NSEBANK",
    "NIFTYBANK": "NSEBANK",
    "^NSEBANK": "NSEBANK",
    "FINNIFTY": "CNXFINANCE",
    "INDIAVIX": "INDIAVIX",
    "^INDIAVIX": "INDIAVIX",
    "INDIA VIX": "INDIAVIX",
    "NIFTY BANK": "NSEBANK",
}


def clean_symbol(symbol: str) -> str:
    return (symbol or "").strip().upper()


def split_exchange_symbol(symbol: str) -> Tuple[str, str]:
    """
    Parse `NSE:RELIANCE`, `RELIANCE.NS`, or bare `RELIANCE`.
    Returns (exchange, tradingsymbol) with exchange default NSE.
    """
    raw = clean_symbol(symbol)
    if not raw:
        raise ValueError("symbol is required")
    if ":" in raw:
        exchange, name = raw.split(":", 1)
        return exchange.strip(), INDEX_ALIASES.get(name.strip(), name.strip())
    if raw.endswith(".NS"):
        return "NSE", raw[:-3]
    if raw.endswith(".BO"):
        return "BSE", raw[:-3]
    alias = INDEX_ALIASES.get(raw)
    if alias:
        return "NSE", alias
    return "NSE", raw


def is_index(symbol: str) -> bool:
    if not symbol:
        return False
    name = split_exchange_symbol(symbol)[1]
    return name in INDEX_ALIASES or name in INDEX_ALIASES.values() or name.startswith("^")


def to_yahoo_ticker(symbol: str) -> str:
    """Map an India symbol to a Yahoo Finance ticker."""
    exchange, name = split_exchange_symbol(symbol)
    # Yahoo index tickers
    if name == "INDIAVIX":
        return "^INDIAVIX"
    if name in ("NSEI",):
        return "^NSEI"
    if name in ("NSEBANK",):
        return "^NSEBANK"
    if name in ("CNXFINANCE", "NIFTY_FIN_SERVICE"):
        return "NIFTY_FIN_SERVICE.NS"
    if exchange == "BSE":
        return f"{name}.BO"
    return f"{name}.NS"


def to_kite_instrument(symbol: str) -> Tuple[str, str]:
    """Return (exchange, tradingsymbol) for Kite quote/historical lookup."""
    exchange, name = split_exchange_symbol(symbol)
    # Kite uses NIFTY 50 / NIFTY BANK for indices on NSE
    if name == "INDIAVIX":
        return "NSE", "INDIA VIX"
    if name == "NSEI":
        return "NSE", "NIFTY 50"
    if name == "NSEBANK":
        return "NSE", "NIFTY BANK"
    return exchange, name
