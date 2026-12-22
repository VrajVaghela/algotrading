"""High-level broker status and order helpers (no secret values)."""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from .base import (
    BrokerError,
    BrokerTimeoutError,
    OrderRequest,
    OrderResult,
    sanitize_broker_message,
)
from .factory import (
    choose_broker,
    credentials_present,
    default_execution_mode,
    get_broker,
    list_brokers,
    live_enabled,
    require_kill_switch,
)


def broker_status(*, probe: bool = False) -> Dict[str, Any]:
    """Describe live-routing readiness without exposing secret values."""
    rows = []
    for item in list_brokers():
        bid = str(item["id"])
        creds = item["credentials"]
        present = {name: bool(os.environ.get(name)) for name in creds}
        ready = credentials_present(bid)
        if bid == "angel":
            present["ANGEL_JWT_TOKEN"] = bool(os.environ.get("ANGEL_JWT_TOKEN"))
        row: Dict[str, Any] = {
            **item,
            "credentials_present": present,
            "ready": ready,
        }
        if probe and ready and live_enabled():
            try:
                health = get_broker(bid).health()
                if health.get("error"):
                    health = {**health, "error": sanitize_broker_message(health.get("error"))}
                row["health"] = health
            except BrokerError as e:
                row["health"] = {
                    "broker": bid,
                    "ok": False,
                    "error": sanitize_broker_message(str(e)),
                }
        rows.append(row)

    selected = None
    try:
        selected = choose_broker()
    except BrokerError:
        selected = None

    return {
        "execution_mode_default": default_execution_mode(),
        "live_enabled": live_enabled(),
        "broker_provider_env": (os.environ.get("BROKER_PROVIDER") or "auto").lower(),
        "selected_broker": selected,
        "brokers": rows,
        "paper_is_default": True,
        "hint": (
            "Paper is always safe default. Live needs BROKER_LIVE_ENABLED=1, "
            "BROKER_LIVE_ALLOWED_USERS, broker credentials in env, and "
            "confirm_live=true on session start."
        ),
    }


def place_market_order(
    *,
    symbol: str,
    side: str,
    quantity: int,
    broker: Optional[str] = None,
    product: str = "CNC",
    tag: Optional[str] = None,
    market_protection: bool = False,
) -> OrderResult:
    """Submit a market order. Kill-switch is enforced at submission time."""
    require_kill_switch()
    if not market_protection or not tag or product != "CNC":
        raise BrokerError("Only tagged, protected CNC tickets may be submitted")
    adapter = get_broker(broker)
    if market_protection and adapter.supports_market_protection is not True:
        raise BrokerError("No supported protected market order form")
    require_kill_switch()
    return adapter.place_order(
        OrderRequest(
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type="MARKET",
            product=product,
            tag=tag,
            market_protection=market_protection,
        )
    )


def reconcile_order(
    *,
    broker: Optional[str],
    order_id: Optional[str] = None,
    tag: Optional[str] = None,
) -> OrderResult:
    """Look up broker order status. Placement ack is not treated as a fill."""
    adapter = get_broker(broker)
    result: Optional[OrderResult] = None
    if order_id:
        result = adapter.get_order(str(order_id))
    elif tag:
        result = adapter.find_order_by_tag(str(tag))
    if result is None:
        raise BrokerError("Unable to reconcile broker order (no id/tag match)")
    if result.message:
        result.message = sanitize_broker_message(result.message)
    return result


def submit_and_reconcile(
    *,
    symbol: str,
    side: str,
    quantity: int,
    broker: Optional[str] = None,
    product: str = "CNC",
    tag: Optional[str] = None,
    market_protection: bool = False,
) -> OrderResult:
    """
    Place a market order, then reconcile status.

    On timeout / unknown submission, try tag lookup before raising so retries
    can recover without sending a second order.
    """
    require_kill_switch()
    try:
        placed = place_market_order(
            symbol=symbol,
            side=side,
            quantity=quantity,
            broker=broker,
            product=product,
            tag=tag,
            market_protection=market_protection,
        )
    except BrokerTimeoutError:
        recovered = None
        if tag:
            try:
                recovered = reconcile_order(broker=broker, tag=tag)
            except BrokerError:
                recovered = None
        if recovered is not None:
            return recovered
        raise

    if not placed.success:
        if placed.message:
            placed.message = sanitize_broker_message(placed.message)
        return placed

    if placed.order_id:
        try:
            confirmed = reconcile_order(broker=broker or placed.broker, order_id=placed.order_id)
            if str(confirmed.order_id) != str(placed.order_id):
                raise BrokerError("Broker returned a different order ID")
            return confirmed
        except BrokerError:
            # Ack without a fill yet — return placed/open, caller must not invent a fill.
            placed.status = "open"
            placed.filled_quantity = 0
            placed.average_price = None
            return placed

    if tag:
        try:
            return reconcile_order(broker=broker or placed.broker, tag=tag)
        except BrokerError:
            placed.status = "unknown"
            placed.filled_quantity = 0
            return placed

    placed.status = "unknown"
    placed.filled_quantity = 0
    return placed


def quantity_from_notional(
    *,
    cash: float,
    price: float,
    position_size: float = 0.95,
    commission: float = 0.001,
) -> int:
    """Whole-share quantity for India cash equities (minimum 1 when affordable)."""
    if price <= 0 or cash <= 0:
        return 0
    available = cash * max(0.0, min(float(position_size), 1.0))
    capital = available * (1.0 - max(0.0, float(commission)))
    qty = int(capital // float(price))
    return max(0, qty)
