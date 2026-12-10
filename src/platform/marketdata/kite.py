"""Zerodha Kite Connect market-data adapter (credentials via env)."""

from __future__ import annotations

import csv
import io
import os
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

import pandas as pd

from .base import MarketDataAdapter, MarketDataError, normalize_ohlcv
from .symbols import to_kite_instrument

_INTERVAL_MAP = {
    "1m": "minute",
    "5m": "5minute",
    "15m": "15minute",
    "30m": "30minute",
    "60m": "60minute",
    "1h": "60minute",
    "1d": "day",
    "1w": "week",
    "1wk": "week",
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
        resp = requests.get(url, headers=self._headers(), params=params, timeout=30)
        if resp.status_code == 403:
            raise MarketDataError(
                "Kite rejected the request (check access token / historical data entitlement)."
            )
        if resp.status_code >= 400:
            raise MarketDataError(f"Kite HTTP {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        if payload.get("status") == "error":
            raise MarketDataError(payload.get("message") or "Kite API error")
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
        resp = requests.get(
            f"{self.BASE}/instruments/{exchange}",
            headers=self._headers(),
            timeout=60,
        )
        if resp.status_code >= 400:
            raise MarketDataError(f"Unable to resolve Kite instrument for {symbol}")
        reader = csv.DictReader(io.StringIO(resp.text))
        for row in reader:
            if row.get("tradingsymbol") == tradingsymbol and row.get("exchange") == exchange:
                token = int(row["instrument_token"])
                self._instrument_cache[key] = token
                return token
        raise MarketDataError(f"Kite instrument not found for {exchange}:{tradingsymbol}")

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

        token = self._resolve_token(symbol)
        end_dt = pd.to_datetime(end) if end else datetime.utcnow()
        if start:
            start_dt = pd.to_datetime(start)
        else:
            # Approximate calendar window from lookback.
            if interval == "day":
                start_dt = end_dt - timedelta(days=max(lookback * 2, lookback + 5))
            elif interval == "week":
                start_dt = end_dt - timedelta(weeks=lookback + 2)
            else:
                start_dt = end_dt - timedelta(days=7)

        payload = self._request(
            f"/instruments/historical/{token}/{interval}",
            params={
                "from": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "to": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        candles = ((payload.get("data") or {}).get("candles")) or []
        if not candles:
            raise MarketDataError(f"No Kite candles for {symbol}")

        rows = [
            {
                "date": c[0],
                "open": c[1],
                "high": c[2],
                "low": c[3],
                "close": c[4],
                "volume": c[5] if len(c) > 5 else 0,
            }
            for c in candles
        ]
        out = normalize_ohlcv(pd.DataFrame(rows), symbol=symbol)
        if lookback and lookback > 0 and len(out) > lookback and not start:
            out = out.iloc[-lookback:].reset_index(drop=True)
        return out

    def health(self) -> dict:
        try:
            self._request("/user/profile")
            return {"provider": self.name, "ok": True, "supports_live": True}
        except MarketDataError as e:
            return {"provider": self.name, "ok": False, "error": str(e), "supports_live": True}
