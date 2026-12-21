"""Directional Engle–Granger fits. The response leg is declared before fitting."""

import numpy as np

from .. import limits
from .ols import ols, vector
from .stationarity import adf_test, half_life, hurst, lag_limit, variance_ratio_test


def _diagnose(values, lag, horizon, residual=False):
    result = adf_test(values, lag, residual=residual)
    result["half_life"] = half_life(values)
    result["hurst"] = hurst(values)
    result["variance_ratio"] = variance_ratio_test(values, horizon)
    return result


def cadf_test(y, x, lag=None, *, horizon=2):
    y, x = vector(y, 8), vector(x, 8)
    beta, spread, _ = ols(y, np.column_stack((np.ones(len(x)), x)))
    if np.linalg.norm(spread) <= 1e-12 * np.linalg.norm(y):
        raise ValueError("Cointegration requires nondegenerate residuals")
    result = _diagnose(spread, lag, horizon, residual=True)
    return dict(result, intercept=float(beta[0]), beta=float(beta[1]))


def rolling_diagnostics(frame, window, lag=None):
    """One prior-only fit per row on transformed Y[,X]; never bridge a gap."""
    window = limits.bounded_int(window, "window", limits.MAX_PANEL_BARS)
    if window < 8 or frame.shape[1] not in (1, 2):
        raise ValueError("Supply one or two series and a window of at least eight bars")
    fits = lag_limit(window, frame.shape[1] == 2) + 2 if lag is None else 1
    limits.check_work(max(0, len(frame) - window), window, frame.shape[1], fits)
    values = frame.to_numpy(dtype=float)
    history = [None] * len(values)
    for t in range(window, len(values)):
        limits.remaining()
        block = values[t - window : t]
        if np.isfinite(block).all():
            history[t] = (
                cadf_test(*block.T, lag=lag) if block.shape[1] == 2 else _diagnose(block[:, 0], lag, 2)
            )
    return history


def matched_sample(panel):
    """Latest contiguous run on the union calendar, including only usable closes."""
    close = panel.close[panel.symbols]
    good = (panel.tradable[panel.symbols] & np.isfinite(close)).all(axis=1).to_numpy()
    matched = np.flatnonzero(good)
    if not matched.size:
        raise limits.InsufficientData("No matched observations")
    stop = int(matched[-1]) + 1
    gaps = np.flatnonzero(~good[:stop])
    start = int(gaps[-1]) + 1 if gaps.size else 0
    frame = close.iloc[start:stop]
    sample = {
        "bars": len(frame),
        "dropped": len(close) - len(frame),
        "gaps": int((~good).sum()),
        "start": frame.index[0].date().isoformat(),
        "end": frame.index[-1].date().isoformat(),
    }
    return frame, sample


def pair_report(panel, *, transform="log", lag=None, horizon=2):
    frame, sample = matched_sample(panel)
    if len(frame) < max(20, horizon + 2):
        raise limits.InsufficientData(
            f"Only {len(frame)} consecutive matched bars; need at least {max(20, horizon + 2)}"
        )
    if transform == "log":
        if (frame <= 0).any().any():
            raise ValueError("Log transform requires positive prices; choose levels for signed inputs")
        frame = np.log(frame)
    elif transform != "levels":
        raise ValueError("Choose log or levels")
    names = panel.symbols
    pair = len(names) == 2
    fits = lag_limit(len(frame), pair) + 2 if lag is None else 1
    limits.check_work(len(frame), len(names), fits)
    if pair:
        tests = [
            dict(y=y, x=x, **cadf_test(frame[y], frame[x], lag, horizon=horizon))
            for y, x in (names, names[::-1])
        ]
    else:
        tests = [dict(y=names[0], **_diagnose(frame.iloc[:, 0], lag, horizon))]
    return {
        "method": "cadf" if pair else "adf",
        "transform": transform,
        "sample": sample,
        "tests": tests,
        "primary": names[0],
        "market_data": panel.meta,
    }
