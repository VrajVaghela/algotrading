"""Position sizing helpers (Carver volatility targeting + Chan risk%).

Cash / equity instruments (India Studio path): one "block" is one share.
Carver daily cash vol ≈ annual cash vol / 16 (≈ √256 trading days).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence

import pandas as pd

from ..indicators import TechnicalIndicators as ti

# Carver Systematic Trading: annual → daily vol divisor (~√256)
DAILY_VOL_DIVISOR = 16.0
DEFAULT_FORECAST_AVG_ABS = 10.0
MAX_IDM = 2.5


@dataclass
class SizingResult:
    shares: float
    mode: str
    notional: float
    equity_fraction: float
    detail: Dict[str, Any]


def annual_cash_vol_target(equity: float, target_annual_vol: float) -> float:
    """Cash volatility target (same currency as equity)."""
    return max(0.0, float(equity)) * max(0.0, float(target_annual_vol))


def daily_cash_vol_target(equity: float, target_annual_vol: float) -> float:
    return annual_cash_vol_target(equity, target_annual_vol) / DAILY_VOL_DIVISOR


def normalize_annual_vol(value: float) -> float:
    """Accept 0.2 or 20 as 20% annual vol."""
    v = float(value)
    if v > 1.0:
        return v / 100.0
    return max(0.0, v)


def atr_series(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"] if "high" in df.columns else df["close"]
    low = df["low"] if "low" in df.columns else df["close"]
    return ti.atr(high, low, df["close"], period=period)


def volatility_scalar(daily_cash_target: float, instrument_daily_vol: float) -> float:
    """Blocks (shares) at average forecast of +10 for a single-instrument subsystem."""
    if instrument_daily_vol <= 0 or daily_cash_target <= 0:
        return 0.0
    return daily_cash_target / instrument_daily_vol


def shares_volatility_target(
    equity: float,
    price: float,
    instrument_daily_vol: float,
    target_annual_vol: float,
    *,
    forecast: float = DEFAULT_FORECAST_AVG_ABS,
    forecast_avg_abs: float = DEFAULT_FORECAST_AVG_ABS,
    max_leverage: float = 1.0,
) -> SizingResult:
    """
    Carver: position = (forecast / 10) × (daily cash vol / instrument value vol).

    For equities, instrument daily vol ≈ ATR in price units (1-share block).
    """
    equity = float(equity)
    price = float(price)
    target = normalize_annual_vol(target_annual_vol)
    daily_cash = daily_cash_vol_target(equity, target)
    scalar = volatility_scalar(daily_cash, float(instrument_daily_vol))
    scale = float(forecast) / float(forecast_avg_abs or DEFAULT_FORECAST_AVG_ABS)
    shares = max(0.0, scalar * scale)
    if price > 0 and max_leverage > 0:
        shares = min(shares, (equity * max_leverage) / price)
    notional = shares * price
    frac = (notional / equity) if equity > 0 else 0.0
    return SizingResult(
        shares=shares,
        mode="volatility_target",
        notional=notional,
        equity_fraction=frac,
        detail={
            "target_annual_vol": target,
            "daily_cash_vol_target": daily_cash,
            "instrument_daily_vol": float(instrument_daily_vol),
            "volatility_scalar": scalar,
            "forecast": float(forecast),
            "forecast_avg_abs": float(forecast_avg_abs),
        },
    )


def shares_risk_percent(
    equity: float,
    price: float,
    risk_pct: float,
    stop_distance: float,
    *,
    max_leverage: float = 1.0,
) -> SizingResult:
    """
    Chan-style: risk a fixed % of equity; size = risk_amount / stop_distance.

    risk_pct is percent of equity (1.0 = 1%). stop_distance is in price units.
    """
    equity = float(equity)
    price = float(price)
    risk_frac = max(0.0, float(risk_pct)) / 100.0
    risk_amount = equity * risk_frac
    stop = float(stop_distance)
    shares = (risk_amount / stop) if stop > 0 else 0.0
    shares = max(0.0, shares)
    if price > 0 and max_leverage > 0:
        shares = min(shares, (equity * max_leverage) / price)
    notional = shares * price
    frac = (notional / equity) if equity > 0 else 0.0
    return SizingResult(
        shares=shares,
        mode="risk_percent",
        notional=notional,
        equity_fraction=frac,
        detail={
            "risk_pct_of_equity": risk_frac * 100.0,
            "risk_amount": risk_amount,
            "stop_distance": stop,
        },
    )


def diversification_multiplier(n_assets: int, avg_correlation: float) -> float:
    """Equal-weight IDM ≈ 1 / √((1+(n-1)ρ)/n), capped (Carver)."""
    n = int(n_assets)
    if n <= 1:
        return 1.0
    rho = min(1.0, max(0.0, float(avg_correlation)))
    port_vol = math.sqrt((1.0 + (n - 1) * rho) / n)
    if port_vol <= 0:
        return 1.0
    return min(MAX_IDM, 1.0 / port_vol)


def preview_sizing(
    *,
    mode: str,
    equity: float,
    price: float,
    value: float,
    atr: Optional[float] = None,
    stop_loss_pct: Optional[float] = None,
    atr_stop_mult: float = 2.0,
    max_leverage: float = 1.0,
    forecast: float = DEFAULT_FORECAST_AVG_ABS,
) -> SizingResult:
    """Stateless preview for research API / Studio knobs."""
    mode = (mode or "percent_equity").lower()
    if mode == "volatility_target":
        if atr is None or atr <= 0:
            raise ValueError("volatility_target sizing requires a positive ATR")
        return shares_volatility_target(
            equity, price, atr, value, forecast=forecast, max_leverage=max_leverage
        )
    if mode == "risk_percent":
        if stop_loss_pct is not None and stop_loss_pct > 0:
            stop = price * (float(stop_loss_pct) / 100.0)
        elif atr is not None and atr > 0:
            stop = float(atr) * float(atr_stop_mult)
        else:
            raise ValueError("risk_percent requires stop_loss_pct or ATR")
        return shares_risk_percent(equity, price, value, stop, max_leverage=max_leverage)
    if mode == "fixed_shares":
        shares = max(0.0, float(value))
        notional = shares * price
        return SizingResult(
            shares=shares,
            mode=mode,
            notional=notional,
            equity_fraction=(notional / equity) if equity else 0.0,
            detail={},
        )
    # percent_equity
    frac = float(value)
    if frac > 1.0:
        frac = frac / 100.0
    frac = min(1.0, max(0.0, frac))
    notional = equity * frac
    shares = (notional / price) if price > 0 else 0.0
    return SizingResult(
        shares=shares,
        mode="percent_equity",
        notional=notional,
        equity_fraction=frac,
        detail={},
    )


def build_share_sizer(
    mode: str,
    sizing_value: float,
    df: pd.DataFrame,
    *,
    stop_loss_pct: Optional[float] = None,
    atr_period: int = 14,
    atr_stop_mult: float = 2.0,
    max_leverage: float = 1.0,
    forecast_avg_abs: float = DEFAULT_FORECAST_AVG_ABS,
) -> Optional[Callable[[float, float, int], float]]:
    """
    Return a callable (equity, price, bar_iloc) -> shares for dynamic modes.
    percent_equity returns None (engine uses position_size fraction).
    """
    mode = (mode or "percent_equity").lower()
    if mode == "percent_equity":
        return None

    atr = atr_series(df, period=atr_period)
    atr_values: Sequence[float] = atr.bfill().fillna(0.0).to_numpy()

    def _atr_at(i: int) -> float:
        if i < 0 or i >= len(atr_values):
            return float(atr_values[-1]) if len(atr_values) else 0.0
        return float(atr_values[i])

    if mode == "fixed_shares":
        shares = max(0.0, float(sizing_value))

        def fixed(_equity: float, _price: float, _i: int) -> float:
            return shares

        return fixed

    if mode == "volatility_target":
        target = normalize_annual_vol(sizing_value)

        def vol_sizer(equity: float, price: float, i: int) -> float:
            return shares_volatility_target(
                equity,
                price,
                _atr_at(i),
                target,
                forecast=forecast_avg_abs,
                forecast_avg_abs=forecast_avg_abs,
                max_leverage=max_leverage,
            ).shares

        return vol_sizer

    if mode == "risk_percent":

        def risk_sizer(equity: float, price: float, i: int) -> float:
            if stop_loss_pct is not None and stop_loss_pct > 0:
                stop = price * (float(stop_loss_pct) / 100.0)
            else:
                stop = _atr_at(i) * float(atr_stop_mult)
            return shares_risk_percent(
                equity, price, sizing_value, stop, max_leverage=max_leverage
            ).shares

        return risk_sizer

    return None
