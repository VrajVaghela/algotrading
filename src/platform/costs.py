"""Round-trip trading cost model (Carver speed/size + Chan transaction costs).

Assumes Studio-style proportional commission and slippage on notional.
Optional half-spread models paying mid→touch on each side.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, Optional

from .analytics.costs_india import round_trip_cost


@dataclass
class CostEstimate:
    round_trip_fraction: float
    round_trip_bps: float
    annual_drag_fraction: Optional[float]
    detail: Dict[str, Any]


def round_trip_cost_fraction(
    commission: float = 0.001,
    slippage: float = 0.0005,
    half_spread: float = 0.0,
) -> float:
    """
    One round trip = entry + exit.

    Each side pays commission + slippage + optional half bid-ask spread
    (Carver: small traders ≈ half the quoted spread as execution cost).
    """
    per_side = max(0.0, float(commission)) + max(0.0, float(slippage)) + max(0.0, float(half_spread))
    return 2.0 * per_side


def round_trip_cost_bps(
    commission: float = 0.001,
    slippage: float = 0.0005,
    half_spread: float = 0.0,
) -> float:
    return round_trip_cost_fraction(commission, slippage, half_spread) * 10_000.0


def estimate_annual_cost_drag(
    turnover_per_year: float,
    commission: float = 0.001,
    slippage: float = 0.0005,
    half_spread: float = 0.0,
) -> float:
    """
    Approximate annual return drag from trading.

    turnover_per_year: portfolio turnovers (1.0 = 100% of capital round-tripped once).
    """
    return max(0.0, float(turnover_per_year)) * round_trip_cost_fraction(
        commission, slippage, half_spread
    )


def estimate_costs(
    *,
    commission: float = 0.001,
    slippage: float = 0.0005,
    half_spread: float = 0.0,
    turnover_per_year: Optional[float] = None,
    notional: Optional[float] = None,
    product: Optional[str] = None,
    buy=None, sell=None, qty=None, expected_order_blocks=1, daily_icv=None,
) -> CostEstimate:
    if product is not None:
        if turnover_per_year is not None and (not math.isfinite(turnover_per_year) or turnover_per_year < 0):
            raise ValueError("Expected finite nonnegative turnover")
        detail = round_trip_cost(buy, sell, qty, product, slippage=slippage, half_spread=half_spread,
                                 expected_order_blocks=expected_order_blocks, daily_icv=daily_icv)
        rt = detail["bps"] / 10000
        drag = rt * turnover_per_year if turnover_per_year is not None else None
        return CostEstimate(rt, detail["bps"], drag, detail)
    rt = round_trip_cost_fraction(commission, slippage, half_spread)
    drag = None
    if turnover_per_year is not None:
        drag = estimate_annual_cost_drag(turnover_per_year, commission, slippage, half_spread)
    detail: Dict[str, Any] = {
        "commission": float(commission),
        "slippage": float(slippage),
        "half_spread": float(half_spread),
        "per_side_fraction": rt / 2.0,
    }
    if notional is not None:
        detail["round_trip_cash_on_notional"] = float(notional) * rt
    if turnover_per_year is not None:
        detail["turnover_per_year"] = float(turnover_per_year)
    return CostEstimate(
        round_trip_fraction=rt,
        round_trip_bps=rt * 10_000.0,
        annual_drag_fraction=drag,
        detail=detail,
    )


def cost_adjusted_return(
    gross_return_fraction: float,
    turnover_per_year: float,
    commission: float = 0.001,
    slippage: float = 0.0005,
    half_spread: float = 0.0,
) -> float:
    """Gross return minus estimated annual trading drag."""
    drag = estimate_annual_cost_drag(turnover_per_year, commission, slippage, half_spread)
    return float(gross_return_fraction) - drag
