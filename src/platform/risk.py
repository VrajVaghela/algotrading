"""Shared risk controls for backtest and paper trading."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class RiskConfig:
    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None
    max_drawdown_pct: Optional[float] = None
    position_size: float = 0.95
    sizing_mode: str = "percent_equity"  # percent_equity | risk_percent | fixed_shares
    sizing_value: float = 95.0
    allow_short: bool = False

    @classmethod
    def from_spec(cls, spec: Dict[str, Any]) -> "RiskConfig":
        constraints = spec.get("constraints") or {}
        sizing = spec.get("sizing") or {}
        mode = sizing.get("mode") or "percent_equity"
        value = float(sizing.get("value", 95))
        if mode == "percent_equity":
            pos = max(0.01, min(1.0, value / 100.0 if value > 1 else value))
        elif mode == "risk_percent":
            # Engine still uses fraction of equity; risk_% used when stop known
            pos = max(0.01, min(1.0, (value * 2) / 100.0))  # coarse default exposure
        else:
            pos = 0.95
        return cls(
            stop_loss_pct=_opt_float(constraints.get("stop_loss_pct")),
            take_profit_pct=_opt_float(constraints.get("take_profit_pct")),
            max_drawdown_pct=_opt_float(constraints.get("max_drawdown_pct")),
            position_size=pos,
            sizing_mode=mode,
            sizing_value=value,
            allow_short=bool(constraints.get("allow_short", False)),
        )


def _opt_float(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def merge_risk_into_spec(spec: Dict[str, Any], risk: Dict[str, Any]) -> Dict[str, Any]:
    """Overlay request-level risk knobs onto a Spec copy."""
    out = dict(spec)
    constraints = dict(out.get("constraints") or {})
    sizing = dict(out.get("sizing") or {})
    for key in ("stop_loss_pct", "take_profit_pct", "max_drawdown_pct", "allow_short"):
        if key in risk and risk[key] is not None:
            constraints[key] = risk[key]
    if "sizing_mode" in risk and risk["sizing_mode"]:
        sizing["mode"] = risk["sizing_mode"]
    if "sizing_value" in risk and risk["sizing_value"] is not None:
        sizing["value"] = risk["sizing_value"]
    out["constraints"] = constraints
    out["sizing"] = sizing
    return out
