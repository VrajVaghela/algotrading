"""Read-only provider I/O. Never wrap broker orders or login in retries."""

import math
from threading import Lock
import time

import pandas as pd
import requests

from .. import limits
from .base import IST, MarketDataError, ist, normalize_ohlcv

_DAYS = {"1m": 60, "5m": 100, "15m": 200, "30m": 200, "60m": 400, "1h": 400, "1d": 2000}
_next_read = {}
_lock = Lock()


def _wait(seconds):
    if seconds >= limits.remaining():
        raise limits.ProviderUnavailable("Provider pacing would exceed the deadline; reduce history.")
    if seconds > 0:
        time.sleep(seconds)


def read(provider, call):
    """Bound timeouts and transient failures across the entire window sequence."""
    for attempt in range(3):
        if provider in ("kite", "angel"):
            with _lock:
                now = time.monotonic()
                slot = max(now, _next_read.get(provider, now))
                spacing = .34 if provider == "kite" else 1.81
                if slot - now >= limits.remaining():
                    raise limits.ProviderUnavailable("Provider busy; retry with less history.")
                _next_read[provider] = slot + spacing
            _wait(slot - now)
        try:
            response = call(min(10, limits.remaining()))
            limits.remaining()
            if provider == "yahoo":
                return response
            if response.status_code not in (429, 500, 502, 503, 504):
                if response.status_code >= 400:
                    raise limits.ProviderUnavailable(f"{provider} HTTP {response.status_code}")
                return response
        except (requests.Timeout, requests.ConnectionError, TimeoutError):
            pass
        if attempt < 2:
            _wait(0.5 * 2**attempt)
    raise limits.ProviderUnavailable(f"{provider} read failed after three attempts.")


def window(timeframe, lookback, start, end):
    """Plan enough sessions, including weekends/holiday slack, then count actual rows."""
    bars = limits.bounded_int(lookback, "lookback", limits.MAX_PANEL_BARS)
    stop = ist(end, end=True) if end is not None else pd.Timestamp.now(tz=IST)
    def span(n):
        if timeframe in ("1w", "1wk", "1mo"):
            return min(90000, n * (31 if timeframe == "1mo" else 7) + 14)
        minutes = 375 if timeframe == "1d" else 60 if timeframe == "1h" else int(timeframe[:-1])
        return math.ceil(n / math.ceil(375 / minutes)) * 2 + 5

    first = ist(start) if start is not None else stop.normalize() - pd.Timedelta(days=span(bars))
    if first > stop:
        raise MarketDataError("start must not be later than end")
    if start is not None and (stop.date() - first.date()).days > span(limits.MAX_PANEL_BARS):
        raise limits.LimitExceeded("Reduce the requested history range or increase the bar interval.")
    return first, stop


def broker_history(provider, symbol, timeframe, lookback, start, end, fetch):
    lookback = limits.bounded_int(lookback, "lookback", limits.MAX_PANEL_BARS)
    first, stop = window(timeframe, lookback, start, end)
    days = _DAYS[timeframe]
    if timeframe == "1m" and provider == "angel":
        days = 21  # also stay under the 8,000-record limit
    # One calendar day of overlap. Walk backwards and stop on real bar count.
    rows = []
    right = stop
    while True:
        left = max(first, right.normalize() - pd.Timedelta(days=days - 1))
        limits.remaining()
        candles = fetch(left, right)
        if not candles:
            raise limits.InsufficientData(f"{provider} returned an empty history window for {symbol}")
        for candle in candles:
            if not isinstance(candle, (list, tuple)) or len(candle) < 5:
                raise limits.ProviderUnavailable(f"Malformed {provider} candle")
            rows.append([*candle[:5], candle[5] if len(candle) > 5 else None])
        data = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
        out = normalize_ohlcv(data, symbol=symbol)
        out = out[out.date <= stop]
        if start is not None:
            out = out[out.date >= first]
        if left == first or len(out) >= lookback:
            if out.empty:
                raise limits.InsufficientData("No bars in requested range")
            return out.tail(lookback).reset_index(drop=True)
        right = left + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
