"""Provider selection from env / request without hardcoding secrets."""

from __future__ import annotations

import os
from typing import Dict, List, Optional

import pandas as pd

from .base import MarketDataAdapter, MarketDataError
from .csv_replay import CsvReplayAdapter


def list_providers() -> List[Dict[str, object]]:
    return [
        {
            "id": "csv",
            "label": "CSV / upload replay",
            "live": False,
            "credentials": [],
        },
        {
            "id": "yahoo",
            "label": "Yahoo Finance (free / delayed India)",
            "live": True,
            "credentials": [],
        },
        {
            "id": "kite",
            "label": "Zerodha Kite Connect",
            "live": True,
            "credentials": ["KITE_API_KEY", "KITE_ACCESS_TOKEN"],
        },
        {
            "id": "angel",
            "label": "Angel One SmartAPI",
            "live": True,
            "credentials": [
                "ANGEL_API_KEY",
                "ANGEL_CLIENT_CODE",
                "ANGEL_PASSWORD",
                "ANGEL_TOTP_SECRET",
            ],
        },
    ]


def _env_provider() -> str:
    return (os.environ.get("MARKET_DATA_PROVIDER") or "auto").strip().lower()


def _credentials_present(provider: str) -> bool:
    if provider == "kite":
        return bool(os.environ.get("KITE_API_KEY") and os.environ.get("KITE_ACCESS_TOKEN"))
    if provider == "angel":
        return bool(
            os.environ.get("ANGEL_API_KEY")
            and (
                os.environ.get("ANGEL_JWT_TOKEN")
                or (os.environ.get("ANGEL_CLIENT_CODE") and os.environ.get("ANGEL_PASSWORD"))
            )
        )
    if provider == "yahoo":
        return True
    if provider == "csv":
        return True
    return False


def choose_provider(requested: Optional[str] = None) -> str:
    """
    Resolve provider id.

    Priority:
      1. Explicit request provider
      2. MARKET_DATA_PROVIDER env (if not auto)
      3. auto → kite → angel → yahoo when live preferred; else csv
    """
    req = (requested or "").strip().lower()
    if req and req not in ("auto",):
        return req

    env = _env_provider()
    if env and env != "auto":
        return env

    if _credentials_present("kite"):
        return "kite"
    if _credentials_present("angel"):
        return "angel"

    source = (os.environ.get("MARKET_DATA_SOURCE") or "auto").strip().lower()
    if source == "live":
        return "yahoo"
    return "csv"


def get_adapter(provider: Optional[str] = None) -> MarketDataAdapter:
    pid = choose_provider(provider)
    if pid == "csv":
        return CsvReplayAdapter()
    if pid == "yahoo":
        from .yahoo import YahooIndiaAdapter

        return YahooIndiaAdapter()
    if pid == "kite":
        from .kite import KiteIndiaAdapter

        return KiteIndiaAdapter()
    if pid == "angel":
        from .angel import AngelIndiaAdapter

        return AngelIndiaAdapter()
    raise MarketDataError(f"Unknown market data provider: {pid}")


def resolve_ohlcv(
    symbol: str,
    *,
    provider: Optional[str] = None,
    timeframe: str = "1d",
    lookback: int = 120,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> pd.DataFrame:
    adapter = get_adapter(provider)
    return adapter.fetch_ohlcv(
        symbol,
        timeframe=timeframe,
        lookback=lookback,
        start=start,
        end=end,
    )
