"""Free/delayed India OHLCV via Yahoo Finance (no API key)."""

from __future__ import annotations

from typing import Optional

import pandas as pd

from .base import MarketDataAdapter, MarketDataError, normalize_ohlcv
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
    tf = (timeframe or "1d").lower()
    if tf in ("1m", "2m", "5m", "15m", "30m", "60m", "1h"):
        # Yahoo limits intraday history; request a few days and trim.
        days = max(1, min(7, (lookback // 78) + 1))
        return f"{days}d"
    if tf in ("1wk", "1w"):
        months = max(1, min(24, (lookback // 4) + 1))
        return f"{months}mo" if months < 12 else "2y"
    # daily
    if lookback <= 30:
        return "1mo"
    if lookback <= 90:
        return "3mo"
    if lookback <= 180:
        return "6mo"
    if lookback <= 365:
        return "1y"
    if lookback <= 750:
        return "2y"
    return "5y"


class YahooIndiaAdapter(MarketDataAdapter):
    """
    Practical default when broker credentials are not configured.

    Uses yfinance for NSE/BSE equities and major indices. Data is typically
    delayed (~15 minutes for equities); suitable for paper/dev, not HFT.
    """

    name = "yahoo"
    supports_live = True

    def fetch_ohlcv(
        self,
        symbol: str,
        *,
        timeframe: str = "1d",
        lookback: int = 120,
        start: Optional[str] = None,
        end: Optional[str] = None,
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

        kwargs = {"interval": interval, "auto_adjust": False, "progress": False}
        if start or end:
            kwargs["start"] = start
            kwargs["end"] = end
        else:
            kwargs["period"] = _lookback_to_period(interval, lookback)

        try:
            hist = yf.Ticker(ticker).history(**kwargs)
        except Exception as e:  # pragma: no cover - network failures
            raise MarketDataError(f"Yahoo fetch failed for {ticker}: {e}") from e

        if hist is None or hist.empty:
            raise MarketDataError(f"No Yahoo data for {ticker}")

        out = normalize_ohlcv(hist, symbol=symbol)
        if lookback and lookback > 0 and len(out) > lookback and not start:
            out = out.iloc[-lookback:].reset_index(drop=True)
        return out
