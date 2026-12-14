"""Zerodha Kite Connect order placement (credentials via env)."""

from __future__ import annotations

import os
from typing import Dict, Optional

from ..marketdata.symbols import to_kite_instrument
from .base import BrokerAdapter, BrokerError, OrderRequest, OrderResult


class KiteBrokerAdapter(BrokerAdapter):
    """
    Live order routing via Kite Connect REST.

    Required env:
      KITE_API_KEY
      KITE_ACCESS_TOKEN
    """

    name = "kite"
    supports_live = True
    BASE = "https://api.kite.trade"

    def __init__(
        self,
        api_key: Optional[str] = None,
        access_token: Optional[str] = None,
    ):
        self.api_key = (api_key or os.environ.get("KITE_API_KEY") or "").strip()
        self.access_token = (access_token or os.environ.get("KITE_ACCESS_TOKEN") or "").strip()
        if not self.api_key or not self.access_token:
            raise BrokerError(
                "Kite broker needs KITE_API_KEY and KITE_ACCESS_TOKEN "
                "(generate a daily access token from Kite Connect login)."
            )

    def _headers(self) -> Dict[str, str]:
        return {
            "X-Kite-Version": "3",
            "Authorization": f"token {self.api_key}:{self.access_token}",
        }

    def _product(self, product: str) -> str:
        p = (product or "CNC").strip().upper()
        if p in ("CNC", "NRML", "MIS"):
            return p
        if p in ("DELIVERY", "CNC_DELIVERY"):
            return "CNC"
        if p in ("INTRADAY", "MARGIN"):
            return "MIS"
        return "CNC"

    def place_order(self, request: OrderRequest) -> OrderResult:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise BrokerError("requests is required for the Kite broker") from e

        exchange, tradingsymbol = to_kite_instrument(request.symbol)
        if request.exchange:
            exchange = request.exchange.strip().upper()
        side = request.normalized_side()
        qty = int(request.quantity)
        if qty <= 0:
            raise BrokerError("quantity must be a positive integer")

        data = {
            "tradingsymbol": tradingsymbol,
            "exchange": exchange,
            "transaction_type": side,
            "order_type": (request.order_type or "MARKET").upper(),
            "quantity": qty,
            "product": self._product(request.product),
            "validity": "DAY",
        }
        if request.tag:
            data["tag"] = str(request.tag)[:20]
        if data["order_type"] != "MARKET" and request.price is not None:
            data["price"] = float(request.price)

        resp = requests.post(
            f"{self.BASE}/orders/regular",
            headers=self._headers(),
            data=data,
            timeout=30,
        )
        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or payload.get("status") == "error":
            msg = payload.get("message") or resp.text[:200] or f"HTTP {resp.status_code}"
            return OrderResult(
                success=False,
                broker=self.name,
                message=msg,
                status="rejected",
                raw={"http_status": resp.status_code, "body": payload},
            )
        order_id = str((payload.get("data") or {}).get("order_id") or "")
        return OrderResult(
            success=True,
            broker=self.name,
            order_id=order_id or None,
            status="placed",
            message=payload.get("message") or "Order placed",
            filled_quantity=qty if data["order_type"] == "MARKET" else None,
            raw=payload if isinstance(payload, dict) else {},
        )

    def health(self) -> dict:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            return {"broker": self.name, "ok": False, "error": str(e), "supports_live": True}
        try:
            resp = requests.get(
                f"{self.BASE}/user/profile",
                headers=self._headers(),
                timeout=15,
            )
            payload = resp.json() if resp.content else {}
            if resp.status_code >= 400 or payload.get("status") == "error":
                return {
                    "broker": self.name,
                    "ok": False,
                    "error": payload.get("message") or f"HTTP {resp.status_code}",
                    "supports_live": True,
                }
            return {"broker": self.name, "ok": True, "supports_live": True}
        except Exception as e:  # pragma: no cover
            return {"broker": self.name, "ok": False, "error": str(e), "supports_live": True}
