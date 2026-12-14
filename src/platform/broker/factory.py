"""Broker selection and live-execution safety gates."""

from __future__ import annotations

import os
from typing import Dict, List, Optional

from .base import BrokerAdapter, BrokerError


def list_brokers() -> List[Dict[str, object]]:
    return [
        {
            "id": "kite",
            "label": "Zerodha Kite Connect",
            "credentials": ["KITE_API_KEY", "KITE_ACCESS_TOKEN"],
        },
        {
            "id": "angel",
            "label": "Angel One SmartAPI",
            "credentials": [
                "ANGEL_API_KEY",
                "ANGEL_CLIENT_CODE",
                "ANGEL_PASSWORD",
                "ANGEL_TOTP_SECRET",
            ],
        },
    ]


def _truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def live_enabled() -> bool:
    """
    Server-side kill-switch. Live order routing stays off unless explicitly enabled.
    Paper remains the default even when broker credentials are present.
    """
    return _truthy(os.environ.get("BROKER_LIVE_ENABLED"))


def default_execution_mode() -> str:
    mode = (os.environ.get("BROKER_EXECUTION_MODE") or "paper").strip().lower()
    if mode == "live" and live_enabled():
        return "live"
    return "paper"


def credentials_present(broker: str) -> bool:
    if broker == "kite":
        return bool(os.environ.get("KITE_API_KEY") and os.environ.get("KITE_ACCESS_TOKEN"))
    if broker == "angel":
        return bool(
            os.environ.get("ANGEL_API_KEY")
            and (
                os.environ.get("ANGEL_JWT_TOKEN")
                or (os.environ.get("ANGEL_CLIENT_CODE") and os.environ.get("ANGEL_PASSWORD"))
            )
        )
    return False


def choose_broker(requested: Optional[str] = None) -> str:
    """
    Resolve broker id for live execution.

    Priority:
      1. Explicit request
      2. BROKER_PROVIDER env (if not auto)
      3. auto → kite → angel when credentials present
    """
    req = (requested or "").strip().lower()
    if req and req not in ("auto",):
        return req

    env = (os.environ.get("BROKER_PROVIDER") or "auto").strip().lower()
    if env and env != "auto":
        return env

    if credentials_present("kite"):
        return "kite"
    if credentials_present("angel"):
        return "angel"
    raise BrokerError(
        "No broker credentials configured. Set Kite (KITE_API_KEY + KITE_ACCESS_TOKEN) "
        "or Angel (ANGEL_API_KEY + login/JWT) env vars."
    )


def get_broker(broker: Optional[str] = None) -> BrokerAdapter:
    bid = choose_broker(broker)
    if bid == "kite":
        from .kite import KiteBrokerAdapter

        return KiteBrokerAdapter()
    if bid == "angel":
        from .angel import AngelBrokerAdapter

        return AngelBrokerAdapter()
    raise BrokerError(f"Unknown broker: {bid}")


def require_live_allowed(
    *,
    execution_mode: str,
    confirm_live: bool,
) -> None:
    """
    Enforce safe defaults for live sessions.

    Live requires:
      - execution_mode == "live"
      - confirm_live == True (explicit session opt-in)
      - BROKER_LIVE_ENABLED truthy
      - at least one broker with credentials
    """
    mode = (execution_mode or "paper").strip().lower()
    if mode in ("", "paper", "sim", "simulated"):
        return
    if mode != "live":
        raise BrokerError(f"Unknown execution_mode: {execution_mode} (use paper|live)")
    if not confirm_live:
        raise BrokerError(
            "Live execution requires confirm_live=true. Paper is the default."
        )
    if not live_enabled():
        raise BrokerError(
            "Live broker routing is disabled. Set BROKER_LIVE_ENABLED=1 on the server "
            "and provide broker credentials via env (never hardcode secrets)."
        )
    # Ensure at least one broker can be resolved.
    choose_broker()
