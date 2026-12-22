"""Zerodha Kite Connect market-data adapter (credentials via env)."""

from __future__ import annotations

import csv
import io
import os
from typing import Any, Dict, Optional, Tuple

import pandas as pd

from .. import limits
from .base import MarketDataAdapter, MarketDataError
from .history import broker_history, read
from .symbols import to_kite_instrument

_INTERVAL_MAP = {
    "1m": "minute",
    "5m": "5minute",
    "15m": "15minute",
    "30m": "30minute",
    "60m": "60minute",
    "1h": "60minute",
    "1d": "day",
}


class KiteIndiaAdapter(MarketDataAdapter):
    """
    Live/historical India data via Kite Connect REST.

    Required env:
      KITE_API_KEY
      KITE_ACCESS_TOKEN

    Optional:
      KITE_API_SECRET  (login helpers only; not required for market data reads)
    """

    name = "kite"
    supports_live = True
    BASE = "https://api.kite.trade"

    def __init__(
        self,
        api_key: Optional[str] = None,
        access_token: Optional[str] = None,
    ):
        self.api_key = api_key or os.environ.get("KITE_API_KEY", "").strip()
        self.access_token = access_token or os.environ.get("KITE_ACCESS_TOKEN", "").strip()
        if not self.api_key or not self.access_token:
            raise MarketDataError(
                "Kite adapter needs KITE_API_KEY and KITE_ACCESS_TOKEN "
                "(generate a daily access token from Kite Connect login)."
            )
        self._instrument_cache: Dict[Tuple[str, str], int] = {}

    def _headers(self) -> Dict[str, str]:
        return {
            "X-Kite-Version": "3",
            "Authorization": f"token {self.api_key}:{self.access_token}",
        }

    def _request(self, path: str, params: Optional[dict] = None) -> dict:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise MarketDataError("requests is required for the Kite adapter") from e

        url = f"{self.BASE}{path}"
        resp = read("kite", lambda timeout: requests.get(
            url, headers=self._headers(), params=params, timeout=timeout))
        payload = resp.json()
        if payload.get("status") == "error":
            raise limits.ProviderUnavailable("Kite API error")
        return payload

    def _resolve_token(self, symbol: str) -> int:
        exchange, tradingsymbol = to_kite_instrument(symbol)
        key = (exchange, tradingsymbol)
        if key in self._instrument_cache:
            return self._instrument_cache[key]

        # Prefer quote lookup which returns instrument_token without full dump.
        quote_key = f"{exchange}:{tradingsymbol}"
        try:
            payload = self._request("/quote", params={"i": quote_key})
            data = (payload.get("data") or {}).get(quote_key) or {}
            token = data.get("instrument_token")
            if token is not None:
                self._instrument_cache[key] = int(token)
                return int(token)
        except MarketDataError:
            pass

        # Fallback: instruments CSV for the exchange.
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise MarketDataError("requests is required for the Kite adapter") from e
        resp = read("kite", lambda timeout: requests.get(
            f"{self.BASE}/instruments/{exchange}",
            headers=self._headers(),
            timeout=timeout,
        ))
        reader = csv.DictReader(io.StringIO(resp.text))
        for row in reader:
            if row.get("tradingsymbol") == tradingsymbol and row.get("exchange") == exchange:
                token = int(row["instrument_token"])
                self._instrument_cache[key] = token
                return token
        raise MarketDataError(f"Kite instrument not found for {exchange}:{tradingsymbol}")

    @limits.bounded
    def fetch_ohlcv(
        self,
        symbol: str,
        *,
        timeframe: str = "1d",
        lookback: int = 120,
        start: Optional[str] = None,
        end: Optional[str] = None,
    ) -> pd.DataFrame:
        interval = _INTERVAL_MAP.get((timeframe or "1d").lower())
        if not interval:
            raise MarketDataError(f"Unsupported timeframe for Kite: {timeframe}")

        def fetch(left, right):
            token = self._resolve_token(symbol)
            payload = self._request(
                f"/instruments/historical/{token}/{interval}",
                params={"from": left.strftime("%Y-%m-%d %H:%M:%S"),
                        "to": right.strftime("%Y-%m-%d %H:%M:%S")},
            )
            return (payload.get("data") or {}).get("candles")

        return broker_history(self.name, symbol, timeframe.lower(), lookback, start, end, fetch)

    def get_quote(self, symbol: str, **options) -> Dict[str, Any]:
        exchange, tradingsymbol = to_kite_instrument(symbol)
        quote_key = f"{exchange}:{tradingsymbol}"
        payload = self._request("/quote", params={"i": quote_key})
        data = (payload.get("data") or {}).get(quote_key) or {}
        last = data.get("last_price")
        if last is None:
            raise MarketDataError("Kite quote unavailable")
        ohlc = data.get("ohlc") or {}
        return {
            "symbol": symbol,
            "provider": self.name,
            "date": data.get("timestamp") or data.get("last_trade_time"),
            "last": float(last),
            "open": float(ohlc.get("open") or last),
            "high": float(ohlc.get("high") or last),
            "low": float(ohlc.get("low") or last),
            "close": float(ohlc.get("close") or last),
            "volume": float(data.get("volume") or 0),
            "upper_circuit": data.get("upper_circuit_limit"),
            "lower_circuit": data.get("lower_circuit_limit"),
        }

    def health(self) -> dict:
        try:
            self._request("/user/profile")
            return {"provider": self.name, "ok": True, "supports_live": True}
        except (MarketDataError, limits.ProviderUnavailable) as e:
            return {"provider": self.name, "ok": False, "error": str(e), "supports_live": True}
