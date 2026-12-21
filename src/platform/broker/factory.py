"""Broker selection and live-execution safety gates."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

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


def parse_confirm_live(value: Any) -> bool:
    """Accept only JSON boolean true. Strings/ints/other truthy values are rejected."""
    return value is True


def allowed_live_user_ids() -> List[int]:
    """Operator-approved immutable Studio user ids. Emails are ignored (unverified)."""
    raw = (os.environ.get("BROKER_LIVE_ALLOWED_USERS") or "").strip()
    if not raw:
        return []
    ids: List[int] = []
    for part in raw.split(","):
        token = part.strip()
        if token.isdigit():
            ids.append(int(token))
    return ids


def user_authorized_for_live(user: Any) -> bool:
    """
    App login is not broker-account authorization.

    Registration does not verify email ownership, so live routing is granted
    only to operator-approved immutable user ids in BROKER_LIVE_ALLOWED_USERS.
    Empty allow-list fails closed. Email entries are not accepted.
    """
    allowed = allowed_live_user_ids()
    if not allowed or user is None:
        return False
    try:
        uid = int(getattr(user, "id"))
    except (TypeError, ValueError):
        return False
    return uid in allowed


def require_kill_switch() -> None:
    if not live_enabled():
        raise BrokerError(
            "Live broker routing is disabled. Set BROKER_LIVE_ENABLED=1 on the server "
            "and provide broker credentials via env (never hardcode secrets)."
        )


def require_live_user(user: Any) -> None:
    if not user_authorized_for_live(user):
        raise BrokerError(
            "Broker-account authorization required for live trading. "
            "App sign-in is not enough; the operator must list this user's "
            "numeric id in BROKER_LIVE_ALLOWED_USERS."
        )


def require_live_allowed(
    *,
    execution_mode: str,
    confirm_live: Any,
    user: Any = None,
    require_confirm: bool = True,
) -> None:
    """
    Enforce safe defaults for live sessions.

    Live requires:
      - execution_mode == "live"
      - confirm_live is JSON true (when require_confirm)
      - BROKER_LIVE_ENABLED truthy (re-checked at order submission too)
      - broker-account authorization for the signed-in user
      - at least one broker with credentials
    """
    mode = (execution_mode or "paper").strip().lower()
    if mode in ("", "paper", "sim", "simulated"):
        return
    if mode != "live":
        raise BrokerError(f"Unknown execution_mode: {execution_mode} (use paper|live)")
    if require_confirm and confirm_live is not True:
        raise BrokerError(
            "Live execution requires confirm_live=true (JSON boolean). Paper is the default."
        )
    require_kill_switch()
    require_live_user(user)
    choose_broker()
