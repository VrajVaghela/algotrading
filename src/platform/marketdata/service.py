"""High-level market frame loading for paper / backtest / API routes."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional

import pandas as pd

from .base import MarketDataError
from .factory import choose_provider, get_adapter, list_providers


@dataclass
class MarketDataRequest:
    """Normalized request for OHLCV used by paper + DSL backtest."""

    source: str = "auto"  # auto | csv | live
    provider: Optional[str] = None  # csv | yahoo | kite | angel | auto
    symbol: Optional[str] = None
    timeframe: str = "1d"
    lookback: int = 180
    start: Optional[str] = None
    end: Optional[str] = None

    @classmethod
    def from_mapping(cls, data: Optional[dict], *, spec: Optional[dict] = None) -> "MarketDataRequest":
        data = data or {}
        universe = (spec or {}).get("universe") or {}
        symbols = universe.get("symbols") or []
        symbol = (
            data.get("symbol")
            or data.get("ticker")
            or (symbols[0] if symbols else None)
            or os.environ.get("MARKET_DATA_SYMBOL")
            or "RELIANCE"
        )
        timeframe = (
            data.get("timeframe")
            or universe.get("timeframe")
            or os.environ.get("MARKET_DATA_TIMEFRAME")
            or "1d"
        )
        source = (data.get("data_source") or data.get("source") or os.environ.get("MARKET_DATA_SOURCE") or "auto")
        provider = data.get("provider") or data.get("market_data_provider")
        lookback = int(data.get("lookback") or os.environ.get("MARKET_DATA_LOOKBACK") or 180)
        return cls(
            source=str(source).lower(),
            provider=(str(provider).lower() if provider else None),
            symbol=str(symbol).strip().upper() if symbol else None,
            timeframe=str(timeframe).lower(),
            lookback=lookback,
            start=data.get("start"),
            end=data.get("end"),
        )

    def to_meta(self) -> Dict[str, Any]:
        return asdict(self)


def _is_live(req: MarketDataRequest) -> bool:
    if req.source in ("live", "yahoo", "kite", "angel"):
        return True
    if req.source in ("csv", "replay", "historical"):
        return False
    # auto
    provider = choose_provider(req.provider)
    if provider == "csv":
        return False
    env_source = (os.environ.get("MARKET_DATA_SOURCE") or "auto").strip().lower()
    if env_source == "live":
        return True
    # Explicit provider other than csv implies live intent.
    if req.provider and req.provider not in ("auto", "csv"):
        return True
    return False


def load_market_frame(req: MarketDataRequest) -> tuple[pd.DataFrame, Dict[str, Any]]:
    """
    Load OHLCV for the request.

    Returns (dataframe, meta) where meta describes the resolved provider/source.
    """
    live = _is_live(req)
    if not live:
        adapter = get_adapter("csv")
        df = adapter.fetch_ohlcv(
            req.symbol or "",
            timeframe=req.timeframe,
            lookback=0,  # keep full CSV history for replay/paper
            start=req.start,
            end=req.end,
        )
        dataset_timeframe = None
        try:
            from ...api_server import get_dataset_timeframe

            dataset_timeframe = get_dataset_timeframe()
        except Exception:
            dataset_timeframe = None
        meta = {
            **req.to_meta(),
            "resolved_source": "csv",
            "resolved_provider": "csv",
            "bars": len(df),
            "dataset_timeframe": dataset_timeframe,
        }
        return df, meta

    provider = choose_provider(req.provider if req.provider and req.provider != "csv" else "auto")
    if provider == "csv":
        # Live requested but only CSV available — fall forward to Yahoo free feed.
        provider = "yahoo"
    adapter = get_adapter(provider)
    if not req.symbol:
        raise MarketDataError("symbol is required for live market data")
    df = adapter.fetch_ohlcv(
        req.symbol,
        timeframe=req.timeframe,
        lookback=req.lookback,
        start=req.start,
        end=req.end,
    )
    meta = {
        **req.to_meta(),
        "resolved_source": "live",
        "resolved_provider": adapter.name,
        "bars": len(df),
        "supports_live": adapter.supports_live,
    }
    return df, meta


def provider_status() -> Dict[str, Any]:
    """Describe configured providers without exposing secret values."""
    rows = []
    for item in list_providers():
        creds = item["credentials"]
        present = {name: bool(os.environ.get(name)) for name in creds} if creds else {}
        rows.append(
            {
                **item,
                "credentials_present": present,
                "ready": True
                if not creds
                else all(present.values())
                if item["id"] != "angel"
                else bool(
                    os.environ.get("ANGEL_API_KEY")
                    and (
                        os.environ.get("ANGEL_JWT_TOKEN")
                        or (
                            os.environ.get("ANGEL_CLIENT_CODE")
                            and os.environ.get("ANGEL_PASSWORD")
                        )
                    )
                ),
            }
        )
    return {
        "default_provider": choose_provider(),
        "default_source": (os.environ.get("MARKET_DATA_SOURCE") or "auto").lower(),
        "providers": rows,
    }
