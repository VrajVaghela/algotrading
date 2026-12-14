"""High-level broker status and order helpers (no secret values)."""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from .base import BrokerError, OrderRequest, OrderResult
from .factory import (
    choose_broker,
    credentials_present,
    default_execution_mode,
    get_broker,
    list_brokers,
    live_enabled,
)


def broker_status(*, probe: bool = False) -> Dict[str, Any]:
    """Describe live-routing readiness without exposing secret values."""
    rows = []
    for item in list_brokers():
        bid = str(item["id"])
        creds = item["credentials"]
        present = {name: bool(os.environ.get(name)) for name in creds}
        ready = credentials_present(bid)
        # Angel can be ready with JWT instead of password/TOTP.
        if bid == "angel":
            present["ANGEL_JWT_TOKEN"] = bool(os.environ.get("ANGEL_JWT_TOKEN"))
        row: Dict[str, Any] = {
            **item,
            "credentials_present": present,
            "ready": ready,
        }
        if probe and ready and live_enabled():
            try:
                row["health"] = get_broker(bid).health()
            except BrokerError as e:
                row["health"] = {"broker": bid, "ok": False, "error": str(e)}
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
            "broker credentials in env, and confirm_live=true on session start."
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
) -> OrderResult:
    adapter = get_broker(broker)
    return adapter.place_order(
        OrderRequest(
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type="MARKET",
            product=product,
            tag=tag,
        )
    )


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
