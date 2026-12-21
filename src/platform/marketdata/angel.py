"""Angel One SmartAPI market-data adapter (credentials via env)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Dict, Optional

import pandas as pd

from .angel_instrument import resolve_angel_instrument
from .base import MarketDataAdapter, MarketDataError, normalize_ohlcv
from .symbols import split_exchange_symbol

_INTERVAL_MAP = {
    "1m": "ONE_MINUTE",
    "5m": "FIVE_MINUTE",
    "15m": "FIFTEEN_MINUTE",
    "30m": "THIRTY_MINUTE",
    "60m": "ONE_HOUR",
    "1h": "ONE_HOUR",
    "1d": "ONE_DAY",
}


class AngelIndiaAdapter(MarketDataAdapter):
    """
    India OHLCV via Angel One SmartAPI.

    Required env:
      ANGEL_API_KEY
      ANGEL_CLIENT_CODE
      ANGEL_PASSWORD
      ANGEL_TOTP_SECRET   (or precomputed ANGEL_TOTP)
    Optional:
      ANGEL_FEED_TOKEN / ANGEL_JWT_TOKEN  — skip login if already obtained
      ANGEL_SYMBOL_TOKEN  — optional check; must match the verified search token
    """

    name = "angel"
    supports_live = True
    BASE = "https://apiconnect.angelone.in"

    def __init__(self):
        self.api_key = os.environ.get("ANGEL_API_KEY", "").strip()
        self.client_code = os.environ.get("ANGEL_CLIENT_CODE", "").strip()
        self.password = os.environ.get("ANGEL_PASSWORD", "").strip()
        self.totp_secret = os.environ.get("ANGEL_TOTP_SECRET", "").strip()
        self.jwt_token = os.environ.get("ANGEL_JWT_TOKEN", "").strip()
        self.feed_token = os.environ.get("ANGEL_FEED_TOKEN", "").strip()
        self._symbol_tokens: Dict[str, str] = {}
        if not self.api_key:
            raise MarketDataError("Angel adapter needs ANGEL_API_KEY")
        if not self.jwt_token and not (self.client_code and self.password):
            raise MarketDataError(
                "Angel adapter needs ANGEL_JWT_TOKEN or "
                "ANGEL_CLIENT_CODE + ANGEL_PASSWORD (+ TOTP)."
            )

    def _totp(self) -> str:
        if os.environ.get("ANGEL_TOTP"):
            return os.environ["ANGEL_TOTP"].strip()
        if not self.totp_secret:
            raise MarketDataError("Set ANGEL_TOTP or ANGEL_TOTP_SECRET for Angel login")
        try:
            import pyotp
        except ImportError as e:  # pragma: no cover
            raise MarketDataError(
                "pyotp is required for Angel TOTP login. pip install pyotp"
            ) from e
        return pyotp.TOTP(self.totp_secret).now()

    def _ensure_session(self) -> None:
        if self.jwt_token:
            return
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise MarketDataError("requests is required for the Angel adapter") from e

        resp = requests.post(
            f"{self.BASE}/rest/auth/angelbroking/user/v1/loginByPassword",
            json={
                "clientcode": self.client_code,
                "password": self.password,
                "totp": self._totp(),
            },
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-UserType": "USER",
                "X-SourceID": "WEB",
                "X-ClientLocalIP": "127.0.0.1",
                "X-ClientPublicIP": "127.0.0.1",
                "X-MACAddress": "00:00:00:00:00:00",
                "X-PrivateKey": self.api_key,
            },
            timeout=30,
        )
        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or not payload.get("status"):
            raise MarketDataError(
                f"Angel login failed: {payload.get('message') or resp.text[:200]}"
            )
        data = payload.get("data") or {}
        self.jwt_token = data.get("jwtToken") or ""
        self.feed_token = data.get("feedToken") or self.feed_token
        if not self.jwt_token:
            raise MarketDataError("Angel login did not return jwtToken")

    def _headers(self) -> Dict[str, str]:
        self._ensure_session()
        return {
            "Authorization": f"Bearer {self.jwt_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": "127.0.0.1",
            "X-ClientPublicIP": "127.0.0.1",
            "X-MACAddress": "00:00:00:00:00:00",
            "X-PrivateKey": self.api_key,
        }

    def _search_rows(self, exchange: str, name: str) -> list:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise MarketDataError("requests is required for the Angel adapter") from e
        resp = requests.post(
            f"{self.BASE}/rest/secure/angelbroking/order/v1/searchScrip",
            headers=self._headers(),
            json={"exchange": exchange, "searchscrip": name},
            timeout=30,
        )
        payload = resp.json() if resp.content else {}
        return (payload.get("data") or []) if payload.get("status") else []

    def _resolve_token(self, symbol: str) -> tuple[str, str]:
        """Return (exchange, symboltoken) using the same exact match as order routing."""
        exchange, _trading, token = resolve_angel_instrument(
            symbol,
            search_fn=self._search_rows,
            error_cls=MarketDataError,
        )
        return exchange, token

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
            raise MarketDataError(f"Unsupported timeframe for Angel: {timeframe}")

        exchange, token = self._resolve_token(symbol)
        end_dt = pd.to_datetime(end) if end else datetime.now()
        if start:
            start_dt = pd.to_datetime(start)
        elif interval == "ONE_DAY":
            start_dt = end_dt - timedelta(days=max(lookback * 2, lookback + 5))
        else:
            start_dt = end_dt - timedelta(days=7)

        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise MarketDataError("requests is required for the Angel adapter") from e

        resp = requests.post(
            f"{self.BASE}/rest/secure/angelbroking/historical/v1/getCandleData",
            headers=self._headers(),
            json={
                "exchange": exchange,
                "symboltoken": token,
                "interval": interval,
                "fromdate": start_dt.strftime("%Y-%m-%d %H:%M"),
                "todate": end_dt.strftime("%Y-%m-%d %H:%M"),
            },
            timeout=30,
        )
        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or not payload.get("status"):
            raise MarketDataError(
                f"Angel candle fetch failed: {payload.get('message') or resp.text[:200]}"
            )
        candles = payload.get("data") or []
        if not candles:
            raise MarketDataError(f"No Angel candles for {symbol}")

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
            self._ensure_session()
            return {"provider": self.name, "ok": True, "supports_live": True}
        except MarketDataError as e:
            return {"provider": self.name, "ok": False, "error": str(e), "supports_live": True}
