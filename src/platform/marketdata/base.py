"""Shared market-data adapter contract and OHLCV helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, Optional

import pandas as pd
import numpy as np


class MarketDataError(RuntimeError):
    """Raised when a provider cannot return usable market data."""


IST = "Asia/Kolkata"


def ist(value, *, end=False):
    """Naive timestamps are exchange-local; date-only ends include that session."""
    try:
        ts = pd.Timestamp(value)
        if pd.isna(ts) or not isinstance(value, (str, pd.Timestamp)):
            raise ValueError
        ts = ts.tz_localize(IST) if ts.tz is None else ts.tz_convert(IST)
        if end and len(str(value)) == 10:
            ts += pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
        return ts
    except (ValueError, TypeError, OverflowError) as exc:
        raise MarketDataError("Invalid market date") from exc


def normalize_ohlcv(df: pd.DataFrame, *, symbol: Optional[str] = None) -> pd.DataFrame:
    """
    Normalize a provider frame to platform columns:
    date, open, high, low, close, volume [, symbol].
    """
    if df is None or df.empty:
        raise MarketDataError("Empty OHLCV frame")

    out = df.copy()
    if isinstance(out.index, pd.DatetimeIndex):
        out = out.rename_axis("date").reset_index()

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
        "Stock Splits": "split",
        "Dividends": "dividend",
        "Volume": "volume",
        "o": "open",
        "h": "high",
        "l": "low",
        "c": "close",
        "v": "volume",
    }
    out = out.rename(columns={k: v for k, v in rename.items() if k in out.columns})
    out.columns = [str(c).strip().lower() for c in out.columns]
    if not out.columns.is_unique:
        raise MarketDataError("Ambiguous duplicate OHLCV columns")

    required = ["date", "open", "high", "low", "close"]
    missing = [c for c in required if c not in out.columns]
    if missing:
        raise MarketDataError(f"OHLCV missing columns: {missing}")

    if isinstance(out["date"].dtype, pd.DatetimeTZDtype):
        out["date"] = out["date"].dt.tz_convert(IST)
    elif pd.api.types.is_datetime64_dtype(out["date"]):
        out["date"] = out["date"].dt.tz_localize(IST)
    else:
        out["date"] = out["date"].map(ist)
    if out["date"].isna().any():
        raise MarketDataError("Invalid candle timestamp")
    for col in ("open", "high", "low", "close", "volume", "split", "dividend"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce").astype(float)
            if col in ("split", "dividend") and np.isinf(out[col]).any():
                raise MarketDataError("Invalid corporate action")
    if "volume" not in out.columns:
        out["volume"] = float("nan")
    if symbol and "symbol" not in out.columns:
        out["symbol"] = symbol
    columns = required + ["volume"] + [k for k in ("symbol", "split", "dividend") if k in out]
    out = out[columns].drop_duplicates()
    if out.duplicated(["date", "symbol"] if "symbol" in out else ["date"]).any():
        raise MarketDataError("Provider returned conflicting duplicate bars")
    return out.sort_values("date", kind="stable").reset_index(drop=True)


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

    def get_quote(self, symbol: str, **options) -> Dict[str, Any]:
        """Best-effort last price quote. Default derives from latest bar."""
        df = self.fetch_ohlcv(symbol, timeframe="1d", lookback=5, **options)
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
