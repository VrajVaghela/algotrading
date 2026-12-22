"""Shared risk controls for backtest and paper trading."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

import pandas as pd

from .sizing import (
    build_share_sizer,
    build_stop_distance_fn,
    cadence_requires_timeframe,
    normalize_annual_vol,
    normalize_timeframe,
    resolve_sizing_timeframe,
)


@dataclass
class RiskConfig:
    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None
    max_drawdown_pct: Optional[float] = None
    position_size: float = 0.95
    sizing_mode: str = "percent_equity"  # percent_equity | risk_percent | fixed_shares | volatility_target
    sizing_value: float = 95.0
    allow_short: bool = False
    atr_period: int = 14
    atr_stop_mult: float = 2.0
    max_leverage: float = 1.0
    target_annual_vol: float = 0.20
    vol_target_input: float = 20.0
    half_spread: float = 0.0
    timeframe: Optional[str] = None
    forecast: bool = False

    @classmethod
    def from_spec(cls, spec: Dict[str, Any], *, timeframe: Optional[str] = None) -> "RiskConfig":
        constraints = spec.get("constraints") or {}
        sizing = spec.get("sizing") or ({"mode":"volatility_target"} if "forecast" in spec else {})
        mode = sizing.get("mode") or "percent_equity"
        value = float(sizing.get("value", 95 if mode == "percent_equity" else (20 if mode == "volatility_target" else 1)))
        atr_period = int(sizing.get("atr_period", 14))
        atr_stop_mult = float(sizing.get("atr_stop_mult", 2.0))
        max_leverage = float(sizing.get("max_leverage", 1.0))
        half_spread = float(
            sizing.get("half_spread", constraints.get("half_spread", 0.0)) or 0.0
        )
        # Spec/universe labels are not data cadence. Bind supplies the live
        # fetch interval or an explicit CSV/dataset timeframe.

        vol_input = value
        if mode == "percent_equity":
            pos = max(0.0, min(1.0, max_leverage, value / 100.0 if value > 1 else value))
            target_vol = 0.20
        elif mode == "volatility_target":
            # Keep the raw Spec input for the sizer; helper normalizes once.
            if sizing.get("target_annual_vol") is not None:
                vol_input = float(sizing["target_annual_vol"])
            else:
                vol_input = value
            target_vol = normalize_annual_vol(vol_input)
            pos = min(1.0, max(0.0, max_leverage)) if max_leverage > 0 else 0.0
        elif mode == "risk_percent":
            pos = max(0.01, min(1.0, (value * 2) / 100.0 if value <= 50 else 0.5))
            target_vol = 0.20
        elif mode == "fixed_shares":
            pos = 0.95
            target_vol = 0.20
        else:
            pos = 0.95
            target_vol = 0.20

        return cls(
            stop_loss_pct=_opt_float(constraints.get("stop_loss_pct")),
            take_profit_pct=_opt_float(constraints.get("take_profit_pct")),
            max_drawdown_pct=_opt_float(constraints.get("max_drawdown_pct")),
            position_size=pos,
            sizing_mode=mode,
            sizing_value=value,
            allow_short=bool(constraints.get("allow_short", False)),
            atr_period=atr_period,
            atr_stop_mult=atr_stop_mult,
            max_leverage=max_leverage,
            target_annual_vol=target_vol,
            vol_target_input=vol_input,
            half_spread=half_spread,
            timeframe=normalize_timeframe(timeframe),
            forecast="forecast" in spec,
        )

    def share_sizer(self, df: pd.DataFrame) -> Optional[Callable[[float, float, int], float]]:
        """Bar-aware share calculator for dynamic sizing modes; None → percent equity."""
        # Pass the raw Spec input so normalize_annual_vol runs once in the helper.
        target = self.vol_target_input if self.sizing_mode == "volatility_target" else None
        return build_share_sizer(
            self.sizing_mode,
            self.sizing_value,
            df,
            stop_loss_pct=self.stop_loss_pct,
            atr_period=self.atr_period,
            atr_stop_mult=self.atr_stop_mult,
            max_leverage=self.max_leverage,
            target_annual_vol=target,
            timeframe=self.timeframe,
        )

    def stop_distance_fn(self, df: pd.DataFrame) -> Optional[Callable[[float, int], Optional[float]]]:
        return build_stop_distance_fn(
            df,
            sizing_mode=self.sizing_mode,
            stop_loss_pct=self.stop_loss_pct,
            atr_period=self.atr_period,
            atr_stop_mult=self.atr_stop_mult,
            timeframe=self.timeframe,
        )

    def bind_frame_cadence(
        self,
        df: pd.DataFrame,
        *,
        meta: Optional[Dict[str, Any]] = None,
        spec: Optional[Dict[str, Any]] = None,
        request_timeframe: Optional[str] = None,
    ) -> "RiskConfig":
        """Point sizing and stops at an explicit cadence. Never infer from bars."""
        del df, spec
        if cadence_requires_timeframe(self.sizing_mode, self.stop_loss_pct):
            self.timeframe = resolve_sizing_timeframe(
                meta=meta, request_timeframe=request_timeframe
            )
            if self.forecast and self.timeframe != "1d":
                raise ValueError("Forecast replay requires daily history")
        else:
            # Optional label for modes that do not need ATR. Missing is fine.
            try:
                self.timeframe = resolve_sizing_timeframe(
                    meta=meta, request_timeframe=request_timeframe
                )
            except ValueError:
                self.timeframe = normalize_timeframe(request_timeframe)
        return self

    def execution_hooks(
        self, df: pd.DataFrame
    ) -> Tuple[
        Optional[Callable[[float, float, int], float]],
        Optional[Callable[[float, int], Optional[float]]],
    ]:
        if self.forecast:
            return None, None  # The forecast engine uses EWMA risk, never the v1 ATR hooks.
        return self.share_sizer(df), self.stop_distance_fn(df)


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
    for key in ("stop_loss_pct", "take_profit_pct", "max_drawdown_pct", "allow_short", "half_spread"):
        if key in risk and risk[key] is not None:
            constraints[key] = risk[key]
    if "sizing_mode" in risk and risk["sizing_mode"]:
        sizing["mode"] = risk["sizing_mode"]
    if "sizing_value" in risk and risk["sizing_value"] is not None:
        sizing["value"] = risk["sizing_value"]
    for key in ("atr_period", "atr_stop_mult", "max_leverage", "target_annual_vol", "half_spread"):
        if key in risk and risk[key] is not None:
            sizing[key] = risk[key]
    out["constraints"] = constraints
    out["sizing"] = sizing
    return out
