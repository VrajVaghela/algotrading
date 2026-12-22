"""One independently funded strategy, zero cash yield, rebalance before each return."""

import math

from .. import limits
from .kelly import finite_array, nonnegative

WARNING = "Gaps, costs and delayed exits can breach the floor. CPPI is not a guarantee."


def allocation(equity, peak, *, drawdown=0.2, multiplier=3.0, leverage=1.0):
    d = nonnegative(drawdown, "drawdown")
    f = nonnegative(multiplier, "multiplier")
    cap = nonnegative(leverage, "leverage")
    if d > 1 or peak <= 0 or not all(map(math.isfinite, (equity, peak))):
        raise ValueError("Expected finite capital, positive high water mark and drawdown ≤1")
    peak = max(peak, equity)
    floor = (1 - d) * peak
    exposure = min(cap * max(equity, 0), f * max(0.0, equity - floor))
    if not math.isfinite(exposure):
        raise ValueError("Nonfinite exposure")
    return {
        "equity": equity,
        "peak": peak,
        "floor": floor,
        "breached": equity < floor,
        "exposure": exposure,
    }


def preview(returns, initial=100.0, **config):
    if config.keys() - {"drawdown", "multiplier", "leverage"}:
        raise ValueError("Unknown CPPI setting")
    equity = peak = nonnegative(initial, "initial equity")
    series = finite_array(returns, "next-period returns")
    if series.ndim != 1:
        raise ValueError("Supply one strategy at a time")
    limits.bounded_int(len(series), "observations", limits.MAX_PANEL_BARS)
    history = []
    for change in series:
        point = allocation(equity, peak, **config)
        history.append(point)
        peak = point["peak"]
        equity += point["exposure"] * float(change)
    return {"history": history, "final": allocation(equity, peak, **config), "warnings": [WARNING]}
