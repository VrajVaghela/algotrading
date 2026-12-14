"""Angel One SmartAPI order placement (credentials via env)."""

from __future__ import annotations

import os
from typing import Dict, Optional

from ..marketdata.symbols import split_exchange_symbol
from .base import BrokerAdapter, BrokerError, OrderRequest, OrderResult


class AngelBrokerAdapter(BrokerAdapter):
    """
    Live order routing via Angel One SmartAPI.

    Required env:
      ANGEL_API_KEY
      ANGEL_CLIENT_CODE + ANGEL_PASSWORD (+ TOTP)  OR  ANGEL_JWT_TOKEN
    Optional:
      ANGEL_SYMBOL_TOKEN — override instrument token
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
        self._symbol_tokens: Dict[str, str] = {}
        if not self.api_key:
            raise BrokerError("Angel broker needs ANGEL_API_KEY")
        if not self.jwt_token and not (self.client_code and self.password):
            raise BrokerError(
                "Angel broker needs ANGEL_JWT_TOKEN or "
                "ANGEL_CLIENT_CODE + ANGEL_PASSWORD (+ TOTP)."
            )

    def _totp(self) -> str:
        if os.environ.get("ANGEL_TOTP"):
            return os.environ["ANGEL_TOTP"].strip()
        if not self.totp_secret:
            raise BrokerError("Set ANGEL_TOTP or ANGEL_TOTP_SECRET for Angel login")
        try:
            import pyotp
        except ImportError as e:  # pragma: no cover
            raise BrokerError("pyotp is required for Angel TOTP login. pip install pyotp") from e
        return pyotp.TOTP(self.totp_secret).now()

    def _ensure_session(self) -> None:
        if self.jwt_token:
            return
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise BrokerError("requests is required for the Angel broker") from e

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
            raise BrokerError(
                f"Angel login failed: {payload.get('message') or resp.text[:200]}"
            )
        data = payload.get("data") or {}
        self.jwt_token = data.get("jwtToken") or ""
        if not self.jwt_token:
            raise BrokerError("Angel login did not return jwtToken")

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

    def _resolve_token(self, symbol: str) -> tuple[str, str, str]:
        """Return (exchange, tradingsymbol, symboltoken)."""
        override = os.environ.get("ANGEL_SYMBOL_TOKEN", "").strip()
        exchange, name = split_exchange_symbol(symbol)
        trading = f"{name}-EQ" if not name.endswith("-EQ") else name
        if override:
            return exchange, trading, override
        if symbol in self._symbol_tokens:
            return exchange, trading, self._symbol_tokens[symbol]

        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise BrokerError("requests is required for the Angel broker") from e

        resp = requests.post(
            f"{self.BASE}/rest/secure/angelbroking/order/v1/searchScrip",
            headers=self._headers(),
            json={"exchange": exchange, "searchscrip": name},
            timeout=30,
        )
        payload = resp.json() if resp.content else {}
        rows = (payload.get("data") or []) if payload.get("status") else []
        for row in rows:
            ts = str(row.get("tradingsymbol", "")).upper()
            if ts == trading or ts.startswith(name):
                token = str(row.get("symboltoken") or row.get("token") or "")
                if token:
                    self._symbol_tokens[symbol] = token
                    return exchange, ts if ts.endswith("-EQ") else trading, token
        raise BrokerError(
            f"Angel symbol token not found for {symbol}. "
            "Set ANGEL_SYMBOL_TOKEN or use a searchable NSE equity symbol."
        )

    def _product(self, product: str) -> str:
        p = (product or "CNC").strip().upper()
        if p in ("CNC", "DELIVERY"):
            return "DELIVERY"
        if p in ("MIS", "INTRADAY"):
            return "INTRADAY"
        if p == "NRML":
            return "CARRYFORWARD"
        return "DELIVERY"

    def place_order(self, request: OrderRequest) -> OrderResult:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise BrokerError("requests is required for the Angel broker") from e

        exchange, tradingsymbol, token = self._resolve_token(request.symbol)
        if request.exchange:
            exchange = request.exchange.strip().upper()
        side = request.normalized_side()
        qty = int(request.quantity)
        if qty <= 0:
            raise BrokerError("quantity must be a positive integer")

        order_type = (request.order_type or "MARKET").upper()
        body = {
            "variety": "NORMAL",
            "tradingsymbol": tradingsymbol,
            "symboltoken": token,
            "transactiontype": side,
            "exchange": exchange,
            "ordertype": order_type,
            "producttype": self._product(request.product),
            "duration": "DAY",
            "price": str(float(request.price)) if request.price is not None and order_type != "MARKET" else "0",
            "squareoff": "0",
            "stoploss": "0",
            "quantity": str(qty),
        }
        if request.tag:
            body["ordertag"] = str(request.tag)[:20]

        resp = requests.post(
            f"{self.BASE}/rest/secure/angelbroking/order/v1/placeOrder",
            headers=self._headers(),
            json=body,
            timeout=30,
        )
        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or not payload.get("status"):
            msg = payload.get("message") or resp.text[:200] or f"HTTP {resp.status_code}"
            return OrderResult(
                success=False,
                broker=self.name,
                message=msg,
                status="rejected",
                raw={"http_status": resp.status_code, "body": payload},
            )
        data = payload.get("data") or {}
        order_id = str(data.get("orderid") or data.get("orderId") or "")
        return OrderResult(
            success=True,
            broker=self.name,
            order_id=order_id or None,
            status="placed",
            message=payload.get("message") or "Order placed",
            filled_quantity=qty if order_type == "MARKET" else None,
            raw=payload if isinstance(payload, dict) else {},
        )

    def health(self) -> dict:
        try:
            self._ensure_session()
            return {"broker": self.name, "ok": True, "supports_live": True}
        except BrokerError as e:
            return {"broker": self.name, "ok": False, "error": str(e), "supports_live": True}
