"""India broker order adapters — paper default, live opt-in."""

from .base import BrokerAdapter, BrokerError, BrokerTimeoutError, OrderRequest, OrderResult
from .factory import (
    choose_broker,
    default_execution_mode,
    get_broker,
    live_enabled,
    parse_confirm_live,
    require_live_allowed,
    user_authorized_for_live,
)
from .service import broker_status, place_market_order, quantity_from_notional, submit_and_reconcile

__all__ = [
    "BrokerAdapter",
    "BrokerError",
    "BrokerTimeoutError",
    "OrderRequest",
    "OrderResult",
    "broker_status",
    "choose_broker",
    "default_execution_mode",
    "get_broker",
    "live_enabled",
    "parse_confirm_live",
    "place_market_order",
    "quantity_from_notional",
    "require_live_allowed",
    "submit_and_reconcile",
    "user_authorized_for_live",
]
