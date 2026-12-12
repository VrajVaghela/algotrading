"""India-first market data adapters (CSV replay + live/delayed feeds)."""

from .base import MarketDataAdapter, MarketDataError, normalize_ohlcv
from .factory import get_adapter, list_providers, resolve_ohlcv
from .service import MarketDataRequest, load_market_frame

__all__ = [
    "MarketDataAdapter",
    "MarketDataError",
    "MarketDataRequest",
    "get_adapter",
    "list_providers",
    "load_market_frame",
    "normalize_ohlcv",
    "resolve_ohlcv",
]
