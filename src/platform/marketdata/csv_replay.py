"""CSV / upload / bundled historical replay adapter (Phase 1 default)."""

from __future__ import annotations

from typing import Optional

import pandas as pd

from .base import MarketDataAdapter, MarketDataError, normalize_ohlcv


class CsvReplayAdapter(MarketDataAdapter):
    """Uses the existing in-process historical cache / file loaders."""

    name = "csv"
    supports_live = False

    def __init__(self, frame_loader=None):
        self._frame_loader = frame_loader

    def fetch_ohlcv(
        self,
        symbol: str = "",
        *,
        timeframe: str = "1d",
        lookback: int = 120,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> pd.DataFrame:
        if self._frame_loader is None:
            from ...api_server import get_data

            df = get_data()
        else:
            df = self._frame_loader()
        if df is None or len(df) == 0:
            raise MarketDataError("No CSV/historical data available")
        out = normalize_ohlcv(df, symbol=symbol or None)
        if symbol and "symbol" in out.columns:
            filtered = out[out["symbol"].astype(str).str.upper() == symbol.upper()]
            if not filtered.empty:
                out = filtered.reset_index(drop=True)
        if start:
            out = out[out["date"] >= pd.to_datetime(start)]
        if end:
            out = out[out["date"] <= pd.to_datetime(end)]
        if lookback and lookback > 0 and len(out) > lookback and not start:
            out = out.iloc[-lookback:].reset_index(drop=True)
        return out.reset_index(drop=True)
