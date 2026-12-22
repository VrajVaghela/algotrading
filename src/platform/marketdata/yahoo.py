"""Free/delayed India OHLCV via Yahoo Finance (no API key)."""

from __future__ import annotations

from typing import Optional
import math

import numpy as np
import pandas as pd

from .. import limits
from .base import MarketDataAdapter, MarketDataError, normalize_ohlcv
from .history import read, window
from .symbols import to_yahoo_ticker

_TIMEFRAME_MAP = {
    "1m": "1m",
    "2m": "2m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "60m": "60m",
    "1h": "60m",
    "1d": "1d",
    "1wk": "1wk",
    "1w": "1wk",
    "1mo": "1mo",
}


def _lookback_to_period(timeframe: str, lookback: int) -> str:
    if timeframe.endswith("m"):
        sessions = math.ceil(lookback / math.ceil(375 / int(timeframe[:-1])))
        maximum = {"1m": 7, "60m": 729}.get(timeframe, 59)
        return f"{min(maximum, 2 * sessions + 5)}d"
    annual = {"1d": 240, "1wk": 50, "1mo": 12}[timeframe]
    return next((f"{years}y" for years in (1, 2, 5, 10) if lookback <= years * annual), "max")


def _select_basis(history, adjusted):
    # yfinance auto_adjust normally returns one basis. If both columns
    # survive, scale every OHLC leg together, never just swap the close.
    out = history.copy()
    if "Adj Close" in out:
        adj = out.pop("Adj Close")
        if adjusted:
            if not all(c in out for c in ("Open", "High", "Low", "Close")):
                raise MarketDataError("Incomplete Yahoo price basis")
            ratio = pd.to_numeric(adj, errors="coerce") / pd.to_numeric(out.Close, errors="coerce")
            if not (np.isfinite(ratio) & ratio.gt(0)).all():
                raise MarketDataError("Incomplete Yahoo adjustment factors")
            for col in ("Open", "High", "Low", "Close"):
                out[col] = out[col] * ratio
    return out


class YahooIndiaAdapter(MarketDataAdapter):
    """
    Practical default when broker credentials are not configured.

    Uses yfinance for NSE/BSE equities and major indices. Data is typically
    delayed (~15 minutes for equities); suitable for paper/dev, not HFT.
    """

    name = "yahoo"
    supports_live = True

    @limits.bounded
    def fetch_ohlcv(
        self,
        symbol: str,
        *,
        timeframe: str = "1d",
        lookback: int = 120,
        start: Optional[str] = None,
        end: Optional[str] = None,
        adjusted: bool = True,
    ) -> pd.DataFrame:
        try:
            import yfinance as yf
        except ImportError as e:  # pragma: no cover
            raise MarketDataError(
                "yfinance is required for the Yahoo India adapter. "
                "Install with: pip install yfinance"
            ) from e

        ticker = to_yahoo_ticker(symbol)
        interval = _TIMEFRAME_MAP.get((timeframe or "1d").lower())
        if not interval:
            raise MarketDataError(f"Unsupported timeframe for Yahoo: {timeframe}")

        first, stop = window(interval, lookback, start, end)
        kwargs = {"interval": interval, "auto_adjust": adjusted, "actions": True}
        if start or end:
            kwargs["start"] = first
            kwargs["end"] = stop + pd.Timedelta(seconds=1)  # Yahoo end is exclusive.
        else:
            kwargs["period"] = _lookback_to_period(interval, lookback)

        try:
            hist = read("yahoo", lambda timeout: yf.Ticker(ticker).history(timeout=timeout, **kwargs))
        except Exception as e:  # pragma: no cover - network failures
            raise limits.ProviderUnavailable(f"Yahoo fetch failed for {ticker}") from e

        if hist is None or hist.empty:
            raise limits.InsufficientData(f"No Yahoo data for {ticker}")

        out = normalize_ohlcv(_select_basis(hist, adjusted), symbol=symbol)
        if start:
            out = out[out.date >= first]
        out = out[out.date <= stop]
        if out.empty:
            raise limits.InsufficientData("No Yahoo bars in requested range")
        return out.tail(lookback).reset_index(drop=True)

    def get_quote(self, symbol):
        return super().get_quote(symbol, adjusted=False)
