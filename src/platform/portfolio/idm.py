"""Carver ch. 11: instrument correlations and disclosed fallback assumptions."""

import numpy as np

from ..forecast.combine import MIN_PAIRS, diversification_multiplier


def idm(weights, correlations):
    return diversification_multiplier(weights, correlations)


def _estimate(frame):
    rows = frame.dropna()
    if len(rows) < MIN_PAIRS:
        return None
    h = rows.corr().to_numpy()
    if np.isfinite(h).all():
        return h.clip(-1.0, 1.0)


def correlation_inputs(net, prices, *, static=False, industries=None):
    """Inputs are prior-only, aligned net subsystem returns and price returns."""
    h = _estimate(net)
    if h is not None:
        return h, "subsystem"
    h = _estimate(prices[net.columns])
    if h is not None:
        if not static:
            h = h * 0.7
            np.fill_diagonal(h, 1.0)
        return h, "price_proxy"
    names = list(net.columns)
    groups = industries or {}
    h = np.full((len(names), len(names)), 0.70)
    for i, left in enumerate(names):
        for j, right in enumerate(names[:i]):
            if groups.get(left) and groups[left] == groups.get(right):
                h[i, j] = h[j, i] = 0.80
    np.fill_diagonal(h, 1.0)
    return h, "table_54"
