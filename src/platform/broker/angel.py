"""Angel One SmartAPI order placement (credentials via env)."""

from __future__ import annotations

import os
from typing import Dict, Optional

from ..marketdata.symbols import split_exchange_symbol
from .base import (
    BrokerAdapter,
    BrokerError,
    BrokerTimeoutError,
    OrderRequest,
    OrderResult,
    sanitize_broker_message,
)


def _angel_status(raw: str, filled: int, qty: int) -> str:
    status = (raw or "").strip().lower()
    if status in ("complete", "completed", "filled") and filled > 0:
        return "filled" if filled >= qty or qty <= 0 else "partial"
    if status in ("rejected", "reject"):
        return "rejected"
    if status in ("cancelled", "canceled"):
        return "cancelled" if filled <= 0 else "partial"
    if filled > 0:
        return "partial"
    return "open"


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
                sanitize_broker_message(
                    f"Angel login failed: {payload.get('message') or 'rejected'}"
                )
            )
        data = payload.get("data") or {}
        self.jwt_token = data.get("jwtToken") or ""
        if not self.jwt_token:
            raise BrokerError("Angel login did not return a session")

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
        """Return (exchange, tradingsymbol, symboltoken) with an exact scrip match."""
        override = os.environ.get("ANGEL_SYMBOL_TOKEN", "").strip()
        exchange, name = split_exchange_symbol(symbol)
        trading = name if name.endswith("-EQ") else f"{name}-EQ"
        cache_key = f"{exchange}:{name}"
        if override:
            return exchange, trading, override
        if cache_key in self._symbol_tokens:
            return exchange, trading, self._symbol_tokens[cache_key]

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
        wanted = {name.upper(), trading.upper()}
        matches = []
        for row in rows:
            row_ex = str(row.get("exchange") or exchange).upper()
            ts = str(row.get("tradingsymbol") or "").upper()
            token = str(row.get("symboltoken") or row.get("token") or "")
            if row_ex != exchange.upper():
                continue
            if ts not in wanted:
                continue
            if token:
                matches.append((ts, token))
        if not matches:
            raise BrokerError(
                f"Angel symbol token not found for exact {exchange}:{trading}. "
                "Set ANGEL_SYMBOL_TOKEN or use an exact NSE equity symbol."
            )
        # Prefer cash-equity -EQ when both bare and -EQ appear.
        matches.sort(key=lambda item: (0 if item[0].endswith("-EQ") else 1, item[0]))
        chosen_ts, chosen_token = matches[0]
        self._symbol_tokens[cache_key] = chosen_token
        return exchange, chosen_ts, chosen_token

    def _product(self, product: str) -> str:
        p = (product or "CNC").strip().upper()
        if p in ("CNC", "DELIVERY"):
            return "DELIVERY"
        if p in ("MIS", "INTRADAY"):
            return "INTRADAY"
        if p == "NRML":
            return "CARRYFORWARD"
        return "DELIVERY"

    def _result_from_row(self, row: dict) -> OrderResult:
        filled = int(float(row.get("filledshares") or row.get("filledShares") or 0))
        qty = int(float(row.get("quantity") or 0))
        avg = row.get("averageprice") or row.get("averagePrice")
        status = _angel_status(str(row.get("status") or row.get("orderstatus") or ""), filled, qty)
        return OrderResult(
            success=status not in ("rejected",),
            broker=self.name,
            order_id=str(row.get("orderid") or row.get("orderId") or "") or None,
            status=status,
            message=sanitize_broker_message(row.get("text") or row.get("status")),
            filled_quantity=filled,
            average_price=float(avg) if avg not in (None, "") else None,
            raw={"status": row.get("status"), "orderid": row.get("orderid")},
        )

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

        try:
            resp = requests.post(
                f"{self.BASE}/rest/secure/angelbroking/order/v1/placeOrder",
                headers=self._headers(),
                json=body,
                timeout=30,
            )
        except requests.Timeout as e:
            raise BrokerTimeoutError("Angel order submission timed out") from e
        except requests.RequestException as e:
            raise BrokerTimeoutError("Angel order submission failed with a network error") from e

        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or not payload.get("status"):
            msg = payload.get("message") or f"HTTP {resp.status_code}"
            return OrderResult(
                success=False,
                broker=self.name,
                message=sanitize_broker_message(msg),
                status="rejected",
                filled_quantity=0,
                raw={"http_status": resp.status_code},
            )
        data = payload.get("data") or {}
        order_id = str(data.get("orderid") or data.get("orderId") or "")
        return OrderResult(
            success=True,
            broker=self.name,
            order_id=order_id or None,
            status="placed",
            message="Order placed",
            filled_quantity=0,
            average_price=None,
            raw={"orderid": order_id},
        )

    def _order_book(self) -> list:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise BrokerError("requests is required for the Angel broker") from e
        resp = requests.get(
            f"{self.BASE}/rest/secure/angelbroking/order/v1/getOrderBook",
            headers=self._headers(),
            timeout=15,
        )
        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or not payload.get("status"):
            raise BrokerError(sanitize_broker_message(payload.get("message") or "Angel order book failed"))
        return payload.get("data") or []

    def get_order(self, order_id: str) -> OrderResult:
        rows = self._order_book()
        for row in rows:
            if str(row.get("orderid") or row.get("orderId") or "") == str(order_id):
                return self._result_from_row(row)
        raise BrokerError("Angel order not found")

    def find_order_by_tag(self, tag: str) -> Optional[OrderResult]:
        rows = self._order_book()
        matches = [
            r
            for r in rows
            if str(r.get("ordertag") or r.get("orderTag") or "") == str(tag)
        ]
        if not matches:
            return None
        return self._result_from_row(matches[-1])

    def health(self) -> dict:
        try:
            self._ensure_session()
            return {"broker": self.name, "ok": True, "supports_live": True}
        except BrokerError as e:
            return {
                "broker": self.name,
                "ok": False,
                "error": sanitize_broker_message(str(e)),
                "supports_live": True,
            }
