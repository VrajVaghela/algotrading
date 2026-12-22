"""Angel One SmartAPI market-data adapter (credentials via env)."""

from __future__ import annotations

import os
from typing import Dict, Optional

import pandas as pd

from .angel_instrument import resolve_angel_instrument
from .. import limits
from .base import MarketDataAdapter, MarketDataError
from .history import broker_history, read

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
            timeout=min(10, limits.remaining()),
        )
        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or not payload.get("status"):
            raise limits.ProviderUnavailable("Angel login failed")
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
        headers = self._headers()
        resp = read("angel", lambda timeout: requests.post(
            f"{self.BASE}/rest/secure/angelbroking/order/v1/searchScrip",
            headers=headers,
            json={"exchange": exchange, "searchscrip": name},
            timeout=timeout,
        ))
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
            raise MarketDataError(f"Unsupported timeframe for Angel: {timeframe}")

        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise MarketDataError("requests is required for the Angel adapter") from e

        instrument = None

        def fetch(left, right):
            nonlocal instrument
            if instrument is None:
                instrument = self._resolve_token(symbol)
            exchange, token = instrument
            headers = self._headers()
            resp = read("angel", lambda timeout: requests.post(
                f"{self.BASE}/rest/secure/angelbroking/historical/v1/getCandleData",
                headers=headers,
                json={"exchange": exchange, "symboltoken": token, "interval": interval,
                      "fromdate": left.strftime("%Y-%m-%d %H:%M"),
                      "todate": right.strftime("%Y-%m-%d %H:%M")},
                timeout=timeout,
            ))
            payload = resp.json()
            if not payload.get("status"):
                raise limits.ProviderUnavailable("Angel candle fetch failed")
            return payload.get("data")

        return broker_history(self.name, symbol, timeframe.lower(), lookback, start, end, fetch)

    def health(self) -> dict:
        try:
            self._ensure_session()
            return {"provider": self.name, "ok": True, "supports_live": True}
        except (MarketDataError, limits.ProviderUnavailable) as e:
            return {"provider": self.name, "ok": False, "error": str(e), "supports_live": True}
