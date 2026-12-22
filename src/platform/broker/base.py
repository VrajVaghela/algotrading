"""Broker order adapter interface — paper default, live opt-in."""

from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional

from ..marketdata.symbols import is_index

_TOKENISH = re.compile(
    r"(?i)(bearer\s+\S+|token\s+\S+|jwt[=:\s]\S+|api[_-]?key[=:\s]\S+|password[=:\s]\S+)"
)


class BrokerError(Exception):
    """Raised when broker credentials, config, or order placement fails."""


class BrokerTimeoutError(BrokerError):
    """Raised when an order submission result is unknown (timeout / network)."""


def sanitize_broker_message(message: Optional[str], *, max_len: int = 180) -> str:
    """Strip secret-like fragments and truncate client-facing broker errors."""
    text = str(message or "").strip()
    text = _TOKENISH.sub("[redacted]", text)
    text = text.replace("\n", " ")
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text or "Broker request failed"


@dataclass
class OrderRequest:
    """Normalized India equity order request."""

    symbol: str
    side: str  # BUY | SELL
    quantity: int
    order_type: str = "MARKET"
    product: str = "CNC"  # CNC/delivery | MIS/intraday (Kite); mapped per broker
    exchange: Optional[str] = None
    tag: Optional[str] = None
    price: Optional[float] = None
    market_protection: bool = False

    def __post_init__(self):
        if is_index(self.symbol):
            raise BrokerError("Index symbols are for market data only.")

    def normalized_side(self) -> str:
        side = (self.side or "").strip().upper()
        if side in ("BUY", "COVER_BUY", "LONG"):
            return "BUY"
        if side in ("SELL", "SHORT", "EXIT"):
            return "SELL"
        raise BrokerError(f"Unsupported order side: {self.side}")


@dataclass
class OrderResult:
    """Broker response after place/status lookup (no secrets)."""

    success: bool
    broker: str
    order_id: Optional[str] = None
    status: Optional[str] = None  # placed | open | partial | filled | rejected | cancelled | unknown
    message: Optional[str] = None
    filled_quantity: Optional[int] = None
    average_price: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        out.pop("raw", None)
        if out.get("message"):
            out["message"] = sanitize_broker_message(out["message"])
        return out

    def is_terminal(self) -> bool:
        return (self.status or "").lower() in ("filled", "rejected", "cancelled", "complete")

    def is_filled(self) -> bool:
        status = (self.status or "").lower()
        filled = int(self.filled_quantity or 0)
        return status in ("filled", "complete") and filled > 0


@dataclass
class AccountSnapshot:
    """Delivery holdings, unsettled stock and signed same-day changes are separate."""

    account_id: str
    cash: float
    settled: dict[str, int]
    unsettled: dict[str, int]
    positions: dict[str, int]
    orders: list[OrderResult]


def quantities(rows, field, *, day=False):
    result = {}
    if not isinstance(rows, list):
        raise BrokerError("Missing broker inventory")
    for row in rows:
        try:
            quantity = float(row[field])
            symbol = row["tradingsymbol"].upper().removesuffix("-EQ")
            exchange = row["exchange"].upper()
        except (AttributeError, KeyError, ValueError, TypeError) as exc:
            raise BrokerError("Incomplete broker inventory") from exc
        if (
            not math.isfinite(quantity)
            or not quantity.is_integer()
            or not symbol
            or exchange not in ("NSE", "BSE")
            or (not day and quantity < 0)
        ):
            raise BrokerError("Invalid broker inventory")
        if quantity:
            key = f"{exchange}:{symbol}"
            if key in result:
                raise BrokerError("Ambiguous broker inventory")
            result[key] = int(quantity)
    return result


class BrokerAdapter(ABC):
    """Place / inspect orders at an India broker."""

    name: str = "abstract"
    supports_live: bool = True
    supports_cancel: bool = False
    supports_market_protection: bool = False

    def account_id(self) -> str:
        raise BrokerError("Broker identity unavailable")

    def snapshot(self) -> AccountSnapshot:
        raise BrokerError("Account lookup unavailable")

    def cancel_order(self, order_id: str):
        raise BrokerError("Cancellation unsupported")

    def market_status(self):
        raise BrokerError("Broker market status unavailable")

    def _account_data(self, path, *, cancel_id=None):
        """Never surface broker payloads, tokens or upstream errors to Ops."""
        import requests

        from ..limits import remaining

        method = "GET"
        body = None
        if cancel_id is not None:
            if not self.supports_cancel or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", cancel_id):
                raise BrokerError("Invalid cancellation")
            if self.name == "kite":
                method = "DELETE"
            else:
                method = "POST"
                body = {"variety": "NORMAL", "orderid": cancel_id}
        try:
            result = requests.request(
                method,
                f"{self.BASE}/{path}",
                headers=self._headers(),
                timeout=min(6.0, remaining()),
                json=body,
                allow_redirects=False,
            )
            payload = result.json()
            expected = "success" if self.name == "kite" else True
            if (
                result.status_code != 200
                or payload.get("status") != expected
                or payload.get("data") is None
            ):
                raise BrokerError("Broker account operation unavailable")
            return payload["data"]
        except (requests.RequestException, AttributeError, ValueError) as exc:
            raise BrokerError("Broker account operation unavailable") from exc

    @abstractmethod
    def place_order(self, request: OrderRequest) -> OrderResult:
        raise NotImplementedError

    def get_order(self, order_id: str) -> OrderResult:
        raise BrokerError(f"{self.name} does not support order status lookup")

    def find_order_by_tag(self, tag: str) -> Optional[OrderResult]:
        return None

    def health(self) -> Dict[str, Any]:
        return {"broker": self.name, "ok": True, "supports_live": self.supports_live}
