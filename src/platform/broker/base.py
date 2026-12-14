"""Broker order adapter interface — paper default, live opt-in."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional


class BrokerError(Exception):
    """Raised when broker credentials, config, or order placement fails."""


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

    def normalized_side(self) -> str:
        side = (self.side or "").strip().upper()
        if side in ("BUY", "COVER_BUY", "LONG"):
            return "BUY"
        if side in ("SELL", "SHORT", "EXIT"):
            return "SELL"
        raise BrokerError(f"Unsupported order side: {self.side}")


@dataclass
class OrderResult:
    """Broker response after place/cancel (no secrets)."""

    success: bool
    broker: str
    order_id: Optional[str] = None
    status: Optional[str] = None
    message: Optional[str] = None
    filled_quantity: Optional[int] = None
    average_price: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        out = asdict(self)
        # Drop bulky raw payloads from session storage by default callers.
        return out


class BrokerAdapter(ABC):
    """Place / inspect orders at an India broker."""

    name: str = "abstract"
    supports_live: bool = True

    @abstractmethod
    def place_order(self, request: OrderRequest) -> OrderResult:
        raise NotImplementedError

    def health(self) -> Dict[str, Any]:
        return {"broker": self.name, "ok": True, "supports_live": self.supports_live}
