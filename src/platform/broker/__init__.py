"""India broker order adapters — paper default, live opt-in."""

from .base import BrokerAdapter, BrokerError, OrderRequest, OrderResult
from .factory import (
    choose_broker,
    default_execution_mode,
    get_broker,
    live_enabled,
    require_live_allowed,
)
from .service import broker_status, place_market_order, quantity_from_notional

__all__ = [
    "BrokerAdapter",
    "BrokerError",
    "OrderRequest",
    "OrderResult",
    "broker_status",
    "choose_broker",
    "default_execution_mode",
    "get_broker",
    "live_enabled",
    "place_market_order",
    "quantity_from_notional",
    "require_live_allowed",
]
