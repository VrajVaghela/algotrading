"""Position sizing helpers (Carver volatility targeting + Chan risk%).

Cash / equity instruments (India Studio path): one "block" is one share.
Carver daily cash vol ≈ annual cash vol / 16 (≈ √256 trading days).

Daily instrument volatility is required: on intraday frames, ATR is resampled
to completed daily bars (no look-ahead). Warm-up bars stay NaN — never
backfilled from future bars.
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

class CadenceError(ValueError):
    """ATR/vol-target sizing was asked to run without a usable explicit timeframe."""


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
    """Accept 0.2 or 20 as 20% annual vol. Values > 1 are treated as percent."""
    v = float(value)
    if v > 1.0:
        return v / 100.0
    return max(0.0, v)


def atr_series(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"] if "high" in df.columns else df["close"]
    low = df["low"] if "low" in df.columns else df["close"]
    return ti.atr(high, low, df["close"], period=period)


_INTRADAY_TIMEFRAMES = {
    "1s", "1m", "2m", "3m", "5m", "10m", "15m", "30m", "60m", "1h", "2h", "4h",
}
_DAILY_TIMEFRAMES = {"1d", "d"}
_COARSE_TIMEFRAMES = {"1w", "1wk", "1mo", "1month"}
_TIMEFRAME_ALIASES = {
    "d": "1d",
    "day": "1d",
    "daily": "1d",
    "w": "1w",
    "wk": "1w",
    "1wk": "1w",
    "week": "1w",
    "weekly": "1w",
    "month": "1mo",
    "monthly": "1mo",
    "1month": "1mo",
}


def normalize_timeframe(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    return _TIMEFRAME_ALIASES.get(text, text)


def cadence_requires_timeframe(mode: str, stop_loss_pct: Optional[float] = None) -> bool:
    """ATR/vol-target sizing cannot run without an explicit cadence."""
    mode = (mode or "percent_equity").lower()
    if mode == "volatility_target":
        return True
    if mode == "risk_percent" and not (stop_loss_pct is not None and float(stop_loss_pct) > 0):
        return True
    return False


def resolve_sizing_timeframe(
    *,
    meta: Optional[Dict[str, Any]] = None,
    request_timeframe: Optional[str] = None,
) -> str:
    """
    Explicit sizing timeframe. Never inferred from bar spacing or a Spec label.

    Live fetches use the interval that was actually requested of the provider.
    CSV/replay uses the request field or the timeframe stored with the dataset.
    A defaulted MarketDataRequest timeframe is not CSV provenance.
    """
    meta = meta or {}
    source = str(meta.get("resolved_source") or meta.get("source") or "").strip().lower()
    requested = normalize_timeframe(request_timeframe) or normalize_timeframe(meta.get("explicit_timeframe"))
    if source == "live":
        fetched = normalize_timeframe(meta.get("timeframe")) or requested
        if requested and requested != fetched:
            raise CadenceError(f"Requested timeframe {requested} conflicts with fetch timeframe {fetched}.")
        fetched_cadence = resolve_cadence(None, fetched) if fetched else "unknown"
        if not fetched or fetched_cadence == "unknown":
            raise CadenceError(
                "Live ATR/vol-target sizing requires the fetch timeframe."
            )
        if fetched_cadence == "coarse":
            raise CadenceError(
                f"ATR/vol-target sizing requires daily or finer bars; {fetched} is coarser than daily."
            )
        return fetched

    stored = normalize_timeframe(meta.get("dataset_timeframe"))
    if requested and stored and requested != stored:
        raise CadenceError(
            f"CSV timeframe {requested} is inconsistent with stored dataset timeframe {stored}."
        )
    chosen = requested or stored
    if not chosen:
        raise CadenceError(
            "CSV/replay ATR/vol-target sizing requires an explicit timeframe "
            "on the request or stored with the dataset."
        )
    cadence = resolve_cadence(None, chosen)
    if cadence == "coarse":
        raise CadenceError(
            f"ATR/vol-target sizing requires daily or finer bars; {chosen} is coarser than daily."
        )
    if cadence == "unknown":
        raise CadenceError(f"Unrecognized sizing timeframe {chosen}.")
    return chosen


def effective_sizing_timeframe(
    df: pd.DataFrame,
    *,
    meta: Optional[Dict[str, Any]] = None,
    spec: Optional[Dict[str, Any]] = None,
    request_timeframe: Optional[str] = None,
) -> Optional[str]:
    """Resolve cadence when the caller needs it; df and Spec are not provenance."""
    del df, spec
    return resolve_sizing_timeframe(meta=meta, request_timeframe=request_timeframe)


def resolve_cadence(df: Optional[pd.DataFrame], timeframe: Optional[str] = None) -> str:
    """
    Return 'intraday', 'daily', 'coarse', or 'unknown'.

    Only an explicit timeframe is consulted. Bar spacing is never used.
    Weekly and monthly labels are coarser than the daily ATR these helpers size from.
    """
    del df
    tf = normalize_timeframe(timeframe) or ""
    if tf in _INTRADAY_TIMEFRAMES or tf == "intraday":
        return "intraday"
    if tf in _DAILY_TIMEFRAMES or tf == "daily":
        return "daily"
    if tf in _COARSE_TIMEFRAMES:
        return "coarse"
    return "unknown"


def daily_instrument_vol_series(
    df: pd.DataFrame, period: int = 14, timeframe: Optional[str] = None
) -> pd.Series:
    """
    Causal daily price-volatility per input bar, in price units.

    Daily frames: ATR on the bar series (NaN during warm-up).
    Intraday frames: ATR on completed daily OHLC, shifted one session so the
    current incomplete day never leaks into sizing.
    Missing or unrecognized timeframe raises CadenceError; bars are not measured
    to guess the cadence.
    """
    if df is None or len(df) == 0:
        return pd.Series(dtype=float)

    cadence = resolve_cadence(df, timeframe)
    if cadence == "coarse":
        label = normalize_timeframe(timeframe) or "weekly/monthly"
        raise CadenceError(
            f"ATR/vol-target sizing requires daily or finer bars; {label} is coarser than daily."
        )
    if cadence == "unknown":
        raise CadenceError(
            "ATR/vol-target sizing requires an explicit timeframe; cadence is not inferred from bars."
        )
    if cadence == "daily":
        return _daily_atr_vol(df, period)
    return _intraday_completed_daily_vol(df, period)


def _daily_atr_vol(df: pd.DataFrame, period: int) -> pd.Series:
    vol = atr_series(df, period=period)
    vol.index = df.index
    return vol


def _intraday_completed_daily_vol(df: pd.DataFrame, period: int) -> pd.Series:
    tmp = df.copy()
    tmp["_dt"] = pd.to_datetime(tmp["date"])
    tmp = tmp.set_index("_dt").sort_index()
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    if "volume" in tmp.columns:
        agg["volume"] = "sum"
    daily = tmp.resample("1D").agg(agg).dropna(subset=["close"])
    daily_atr = ti.atr(daily["high"], daily["low"], daily["close"], period=period)
    completed = daily_atr.shift(1)
    completed.index = pd.to_datetime(completed.index).normalize()

    day_index = pd.to_datetime(df["date"]).dt.normalize()
    mapped = day_index.map(completed)
    mapped.index = df.index
    return mapped.astype(float)


def volatility_scalar(daily_cash_target: float, instrument_daily_vol: float) -> float:
    """Blocks (shares) at average forecast of +10 for a single-instrument subsystem."""
    if instrument_daily_vol <= 0 or daily_cash_target <= 0:
        return 0.0
    return daily_cash_target / instrument_daily_vol


def _cap_shares(shares: float, equity: float, price: float, max_leverage: float) -> float:
    """max_leverage <= 0 means no position (not uncapped)."""
    shares = max(0.0, float(shares))
    lev = float(max_leverage)
    if lev <= 0.0 or price <= 0.0:
        return 0.0
    return min(shares, (float(equity) * lev) / float(price))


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

    `target_annual_vol` is a fraction (0.2) or percent (20). Callers that already
    normalized must pass the fraction; values > 1 are treated as percent once.
    For equities, instrument daily vol ≈ daily ATR in price units (1-share block).
    """
    equity = float(equity)
    price = float(price)
    target = float(target_annual_vol)
    if target > 1.0:
        target = target / 100.0
    target = max(0.0, target)
    daily_cash = daily_cash_vol_target(equity, target)
    vol = float(instrument_daily_vol) if instrument_daily_vol == instrument_daily_vol else 0.0
    scalar = volatility_scalar(daily_cash, vol)
    scale = float(forecast) / float(forecast_avg_abs or DEFAULT_FORECAST_AVG_ABS)
    shares = _cap_shares(scalar * scale, equity, price, max_leverage)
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
            "instrument_daily_vol": vol,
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
    shares = _cap_shares(shares, equity, price, max_leverage)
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
    if atr == 0 and cadence_requires_timeframe(mode, stop_loss_pct):
        return SizingResult(0.0, mode, 0.0, 0.0, {"blocked": "ATR unavailable or zero"})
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
        shares = _cap_shares(max(0.0, float(value)), equity, price, max_leverage)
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
    frac = min(1.0, max(0.0, max_leverage), max(0.0, frac))
    notional = equity * frac
    shares = (notional / price) if price > 0 else 0.0
    return SizingResult(
        shares=shares,
        mode="percent_equity",
        notional=notional,
        equity_fraction=frac,
        detail={},
    )


def _finite_positive(values: Sequence[float], i: int) -> float:
    if not len(values):
        return 0.0
    if i < 0:
        i = 0
    if i >= len(values):
        i = len(values) - 1
    v = float(values[i])
    if v != v or v <= 0.0:  # NaN or non-positive
        return 0.0
    return v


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
    target_annual_vol: Optional[float] = None,
    timeframe: Optional[str] = None,
) -> Optional[Callable[[float, float, int], float]]:
    """
    Return a callable (equity, price, bar_iloc) -> shares for dynamic modes.
    percent_equity returns None (engine uses position_size fraction).
    """
    mode = (mode or "percent_equity").lower()
    if mode == "percent_equity":
        return None

    needs_vol = cadence_requires_timeframe(mode, stop_loss_pct)
    vol_values: Sequence[float] = ()
    if needs_vol:
        vol = daily_instrument_vol_series(df, period=atr_period, timeframe=timeframe)
        # Do NOT bfill: warm-up NaN → 0 shares (no look-ahead).
        vol_values = vol.to_numpy()

    def _vol_at(i: int) -> float:
        return _finite_positive(vol_values, i)

    if mode == "fixed_shares":
        shares = max(0.0, float(sizing_value))

        def fixed(_equity: float, price: float, _i: int) -> float:
            return _cap_shares(shares, _equity, price, max_leverage)

        return fixed

    if mode == "volatility_target":
        # Prefer explicit target_annual_vol; otherwise sizing.value.
        raw = target_annual_vol if target_annual_vol is not None else sizing_value

        def vol_sizer(equity: float, price: float, i: int) -> float:
            inst = _vol_at(i)
            if inst <= 0.0:
                return 0.0
            return shares_volatility_target(
                equity,
                price,
                inst,
                raw,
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
                inst = _vol_at(i)
                if inst <= 0.0:
                    return 0.0
                stop = inst * float(atr_stop_mult)
            return shares_risk_percent(
                equity, price, sizing_value, stop, max_leverage=max_leverage
            ).shares

        return risk_sizer

    return None


def build_stop_distance_fn(
    df: pd.DataFrame,
    *,
    sizing_mode: str,
    stop_loss_pct: Optional[float] = None,
    atr_period: int = 14,
    atr_stop_mult: float = 2.0,
    timeframe: Optional[str] = None,
) -> Optional[Callable[[float, int], Optional[float]]]:
    """
    Price-unit stop distance at entry.

    Explicit stop_loss_pct wins. risk_percent without an explicit stop uses
    daily ATR × atr_stop_mult so the risk budget matches execution.
    """
    mode = (sizing_mode or "percent_equity").lower()
    use_atr_stop = mode == "risk_percent" and not (stop_loss_pct is not None and stop_loss_pct > 0)
    if not (stop_loss_pct is not None and stop_loss_pct > 0) and not use_atr_stop:
        return None

    vol_values = ()
    if use_atr_stop:
        vol_values = daily_instrument_vol_series(df, period=atr_period, timeframe=timeframe).to_numpy()

    def stop_fn(price: float, i: int) -> Optional[float]:
        if stop_loss_pct is not None and stop_loss_pct > 0:
            return float(price) * (float(stop_loss_pct) / 100.0)
        inst = _finite_positive(vol_values, i)
        if inst <= 0.0:
            return None
        return inst * float(atr_stop_mult)

    return stop_fn
