"""Zerodha Kite Connect order placement (credentials via env)."""

from __future__ import annotations

import os
from typing import Dict, Optional

from ..marketdata.symbols import to_kite_instrument
from .base import (
    AccountSnapshot,
    BrokerAdapter,
    BrokerError,
    BrokerTimeoutError,
    OrderRequest,
    OrderResult,
    quantities,
    sanitize_broker_message,
)

_KITE_FILLED = {"COMPLETE"}
_KITE_REJECTED = {"REJECTED"}
_KITE_CANCELLED = {"CANCELLED"}


def _map_kite_status(raw: str, filled: int, qty: int) -> str:
    status = (raw or "").strip().upper()
    if status in _KITE_FILLED and filled > 0:
        return "filled" if filled >= qty or qty <= 0 else "partial"
    if status in _KITE_REJECTED:
        return "rejected"
    if status in _KITE_CANCELLED:
        return "cancelled"
    if filled > 0:
        return "partial"
    return "open"


class KiteBrokerAdapter(BrokerAdapter):
    """
    Live order routing via Kite Connect REST.

    Required env:
      KITE_API_KEY
      KITE_ACCESS_TOKEN
    """

    name = "kite"
    supports_live = True
    supports_cancel = True
    supports_market_protection = True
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

    def _result_from_row(self, row: dict, fallback_qty: int = 0) -> OrderResult:
        filled = int(row.get("filled_quantity") or 0)
        qty = int(row.get("quantity") or fallback_qty or 0)
        avg = row.get("average_price")
        status = _map_kite_status(str(row.get("status") or ""), filled, qty)
        return OrderResult(
            success=status not in ("rejected",),
            broker=self.name,
            order_id=str(row.get("order_id") or "") or None,
            status=status,
            message=sanitize_broker_message(row.get("status_message") or row.get("status")),
            filled_quantity=filled,
            average_price=float(avg) if avg not in (None, "") else None,
            raw={
                "status": row.get("status"),
                "order_id": row.get("order_id"),
                "tag": row.get("tag"),
                "transaction_type": row.get("transaction_type"),
                "tradingsymbol": row.get("tradingsymbol"),
                "exchange": row.get("exchange"),
                "quantity": row.get("quantity"),
            },
        )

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
        if request.market_protection:
            if data["order_type"] not in ("MARKET", "SL-M"):
                raise BrokerError("Market protection applies to MARKET orders")
            data["market_protection"] = -1

        try:
            resp = requests.post(
                f"{self.BASE}/orders/regular",
                headers=self._headers(),
                data=data,
                timeout=30,
            )
        except requests.Timeout as e:
            raise BrokerTimeoutError("Kite order submission timed out") from e
        except requests.RequestException as e:
            raise BrokerTimeoutError("Kite order submission failed with a network error") from e

        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or payload.get("status") == "error":
            msg = payload.get("message") or f"HTTP {resp.status_code}"
            return OrderResult(
                success=False,
                broker=self.name,
                message=sanitize_broker_message(msg),
                status="rejected",
                filled_quantity=0,
                raw={"http_status": resp.status_code},
            )
        order_id = str((payload.get("data") or {}).get("order_id") or "")
        # Placement acknowledgment is not a fill — caller must reconcile.
        return OrderResult(
            success=True,
            broker=self.name,
            order_id=order_id or None,
            status="placed",
            message="Order placed",
            filled_quantity=0,
            average_price=None,
            raw={"order_id": order_id},
        )

    def get_order(self, order_id: str) -> OrderResult:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise BrokerError("requests is required for the Kite broker") from e
        try:
            resp = requests.get(
                f"{self.BASE}/orders/{order_id}",
                headers=self._headers(),
                timeout=15,
            )
        except requests.RequestException as e:
            raise BrokerError("Kite order status lookup failed") from e
        payload = resp.json() if resp.content else {}
        if resp.status_code >= 400 or payload.get("status") == "error":
            raise BrokerError(sanitize_broker_message(payload.get("message") or "Kite order lookup failed"))
        rows = payload.get("data") or []
        if not rows:
            raise BrokerError("Kite order not found")
        return self._result_from_row(rows[-1] if isinstance(rows, list) else rows)

    def find_order_by_tag(self, tag: str) -> Optional[OrderResult]:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            raise BrokerError("requests is required for the Kite broker") from e
        try:
            resp = requests.get(f"{self.BASE}/orders", headers=self._headers(), timeout=15)
        except requests.RequestException as e:
            raise BrokerError("Kite order book lookup failed") from e
        payload = resp.json() if resp.content else {}
        rows = payload.get("data") or []
        tag_s = str(tag)
        matches = [r for r in rows if str(r.get("tag") or "") == tag_s]
        if not matches:
            return None
        return self._result_from_row(matches[-1])

    def holdings(self):
        rows = self._account_data("portfolio/holdings")
        return quantities(rows,"quantity"), quantities(rows,"t1_quantity")

    def positions(self):
        rows = self._account_data("portfolio/positions")["day"]
        if any(row.get("product") != "CNC" and float(row["quantity"]) for row in rows):
            raise BrokerError("Unexpected non-delivery exposure")
        return quantities(rows,"quantity",day=True)

    def orders(self):
        return [self._result_from_row(row) for row in self._account_data("orders")]

    def account_id(self):
        return self._account_data("user/profile")["user_id"]

    def snapshot(self):
        account = self.account_id()
        cash = float(self._account_data("user/margins/equity")["available"]["cash"])
        return AccountSnapshot(account,cash,*self.holdings(),self.positions(),self.orders())

    def cancel_order(self, order_id):
        self._account_data(f"orders/regular/{order_id}",cancel_id=order_id)

    def market_status(self):
        health = self.health()
        if not health.get("ok"):
            raise BrokerError("Broker market status unavailable")
        return {"ok": True, "broker": self.name}

    def health(self) -> dict:
        try:
            import requests
        except ImportError as e:  # pragma: no cover
            return {"broker": self.name, "ok": False, "error": "requests unavailable", "supports_live": True}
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
                    "error": sanitize_broker_message(payload.get("message") or f"HTTP {resp.status_code}"),
                    "supports_live": True,
                }
            return {"broker": self.name, "ok": True, "supports_live": True}
        except Exception:
            return {
                "broker": self.name,
                "ok": False,
                "error": "Kite health check failed",
                "supports_live": True,
            }
