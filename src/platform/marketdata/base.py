"""Shared market-data adapter contract and OHLCV helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, Optional

import pandas as pd


class MarketDataError(RuntimeError):
    """Raised when a provider cannot return usable market data."""


def normalize_ohlcv(df: pd.DataFrame, *, symbol: Optional[str] = None) -> pd.DataFrame:
    """
    Normalize a provider frame to platform columns:
    date, open, high, low, close, volume [, symbol].
    """
    if df is None or df.empty:
        raise MarketDataError("Empty OHLCV frame")

    out = df.copy()
    if isinstance(out.index, pd.DatetimeIndex):
        out = out.reset_index()

    rename = {
        "Datetime": "date",
        "Date": "date",
        "datetime": "date",
        "timestamp": "date",
        "time": "date",
        "Open": "open",
        "High": "high",
        "Low": "low",
        "Close": "close",
        "Adj Close": "close",
        "Volume": "volume",
        "o": "open",
        "h": "high",
        "l": "low",
        "c": "close",
        "v": "volume",
    }
    out = out.rename(columns={k: v for k, v in rename.items() if k in out.columns})
    out.columns = [str(c).strip().lower() for c in out.columns]

    required = ["date", "open", "high", "low", "close"]
    missing = [c for c in required if c not in out.columns]
    if missing:
        raise MarketDataError(f"OHLCV missing columns: {missing}")

    out["date"] = pd.to_datetime(out["date"], utc=False, errors="coerce")
    out = out.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    if "volume" not in out.columns:
        out["volume"] = 0
    out["volume"] = out["volume"].fillna(0)
    if symbol and "symbol" not in out.columns:
        out["symbol"] = symbol
    if out.empty:
        raise MarketDataError("OHLCV empty after normalization")
    return out[["date", "open", "high", "low", "close", "volume"] + (["symbol"] if "symbol" in out.columns else [])]


class MarketDataAdapter(ABC):
    """Provider-agnostic India market data interface."""

    name: str = "base"
    supports_live: bool = False

    @abstractmethod
    def fetch_ohlcv(
        self,
        symbol: str,
        *,
        timeframe: str = "1d",
        lookback: int = 120,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> pd.DataFrame:
        """Return normalized OHLCV for an NSE/BSE symbol."""

    def get_quote(self, symbol: str) -> Dict[str, Any]:
        """Best-effort last price quote. Default derives from latest bar."""
        df = self.fetch_ohlcv(symbol, timeframe="1d", lookback=5)
        last = df.iloc[-1]
        return {
            "symbol": symbol,
            "provider": self.name,
            "date": str(last["date"]),
            "last": float(last["close"]),
            "open": float(last["open"]),
            "high": float(last["high"]),
            "low": float(last["low"]),
            "close": float(last["close"]),
            "volume": float(last.get("volume", 0) or 0),
        }

    def health(self) -> Dict[str, Any]:
        return {"provider": self.name, "ok": True, "supports_live": self.supports_live}
