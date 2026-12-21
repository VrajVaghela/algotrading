"""Exact Angel One instrument identity shared by market data and order routing."""

from __future__ import annotations

import os
from typing import Dict, Optional, Tuple

from .base import MarketDataError
from .symbols import split_exchange_symbol

# Process-local cache: "EXCHANGE:NAME" -> (exchange, tradingsymbol, token)
_CACHE: Dict[str, Tuple[str, str, str]] = {}


def expected_tradingsymbol(symbol: str) -> Tuple[str, str, str]:
    exchange, name = split_exchange_symbol(symbol)
    trading = name if name.endswith("-EQ") else f"{name}-EQ"
    return exchange, name, trading


def match_exact_scrip(rows: list, *, exchange: str, name: str, trading: str) -> Optional[Tuple[str, str]]:
    wanted = {name.upper(), trading.upper()}
    matches = []
    for row in rows or []:
        row_ex = str(row.get("exchange") or exchange).upper()
        ts = str(row.get("tradingsymbol") or "").upper()
        token = str(row.get("symboltoken") or row.get("token") or "")
        if row_ex != exchange.upper():
            continue
        if ts not in wanted:
            continue
        if token:
            matches.append((ts, token))
    if not matches:
        return None
    matches.sort(key=lambda item: (0 if item[0].endswith("-EQ") else 1, item[0]))
    return matches[0]


def resolve_angel_instrument(
    symbol: str,
    *,
    search_rows: Optional[list] = None,
    search_fn=None,
    error_cls=MarketDataError,
) -> Tuple[str, str, str]:
    """
    Return (exchange, tradingsymbol, token) for an exact cash-equity match.

    ANGEL_SYMBOL_TOKEN is accepted only when it equals the verified search token
    for this exchange/symbol. A global override cannot select a different instrument.
    """
    exchange, name, trading = expected_tradingsymbol(symbol)
    cache_key = f"{exchange}:{name}"
    if cache_key in _CACHE and search_rows is None and search_fn is None:
        return _CACHE[cache_key]

    rows = search_rows
    if rows is None:
        if search_fn is None:
            raise error_cls("Angel instrument search is required")
        rows = search_fn(exchange, name) or []

    matched = match_exact_scrip(rows, exchange=exchange, name=name, trading=trading)
    if not matched:
        raise error_cls(
            f"Angel symbol token not found for exact {exchange}:{trading}. "
            "Use an exact NSE equity symbol."
        )
    chosen_ts, chosen_token = matched
    override = (os.environ.get("ANGEL_SYMBOL_TOKEN") or "").strip()
    if override and override != chosen_token:
        raise error_cls(
            "ANGEL_SYMBOL_TOKEN does not match the verified instrument token "
            f"for {exchange}:{chosen_ts}."
        )
    _CACHE[cache_key] = (exchange, chosen_ts, chosen_token)
    return exchange, chosen_ts, chosen_token


def clear_angel_instrument_cache() -> None:
    _CACHE.clear()
