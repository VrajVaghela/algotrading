"""Carver App. D daily RMS volatility. Forecast annualization uses 16, not √252."""

import numpy as np

from .. import limits


def ewma_vol(prices, span=36):
    """Seed with the first squared simple return. Never bridge or fill a missing price."""
    span = limits.bounded_int(span, "vol_span", limits.MAX_PANEL_BARS)
    clean = prices.where(np.isfinite(prices) & (prices > 0))
    returns = clean.pct_change(fill_method=None)
    variance = returns.pow(2).ewm(span=span, adjust=False, ignore_na=True).mean()
    return np.sqrt(variance.where(returns.notna() & (variance > 0)))
