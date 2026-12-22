"""Directional Engle–Granger and constant-case Johansen cointegration fits."""

import numpy as np

from .. import limits
from .johansen_tables import MAX_EIGEN, TRACE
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


def johansen_test(values, lag=1, anchor=0):
    """Constant case. Rows are observations; each returned vector is a row."""
    x = np.asarray(values, dtype=float)
    if x.ndim != 2 or not 2 <= x.shape[1] <= 12 or not np.isfinite(x).all():
        raise ValueError("Expected two to twelve matched finite price series")
    n, m = x.shape
    if type(lag) is not int or not 0 <= lag <= 5 or type(anchor) is not int or not 0 <= anchor < m:
        raise ValueError("Use zero to five lagged differences and a valid normalization leg")
    t = n - 1 - lag
    if t <= (lag + 2) * m + 1:
        raise limits.InsufficientData("Insufficient observations for the selected Johansen dimension and lag")
    limits.remaining()
    dx = np.diff(x, axis=0)
    response = np.column_stack((x[lag:-1], dx[lag:]))
    response -= response.mean(axis=0)
    if lag:
        z = np.column_stack([dx[lag - j : -j] for j in range(1, lag + 1)])
        z -= z.mean(axis=0)
        beta, _, rank, _ = np.linalg.lstsq(z, response, rcond=None)
        if rank != z.shape[1]:
            raise ValueError("Rank-deficient lag matrix")
        response -= z @ beta
    if np.linalg.matrix_rank(response) != 2 * m:
        raise ValueError("Rank-deficient levels or differences")
    # QR whitening keeps the canonical correlation problem symmetric without
    # explicitly forming or inverting any sample covariance matrix.
    qx, rx = np.linalg.qr(response[:, :m])
    qd, _ = np.linalg.qr(response[:, m:])
    cross = qx.T @ qd
    roots, directions = np.linalg.eigh(cross @ cross.T)
    roots = np.maximum(roots[::-1], 0)
    if roots[0] >= 1:
        raise ValueError("Degenerate canonical correlation")
    vectors = np.linalg.solve(rx, directions[:, ::-1]).T
    if np.any(np.abs(vectors[:, anchor]) < 1e-10 * np.linalg.norm(vectors, axis=1)):
        raise ValueError("Unstable normalization; choose a different anchor leg")
    vectors /= vectors[:, anchor, None]
    maximum = -t * np.log1p(-roots)
    trace = np.cumsum(maximum[::-1])[::-1]
    rows = [
        {
            "rank": r,
            "trace": float(trace[r]),
            "trace_critical": TRACE[m - r - 1],
            "max_eigen": float(maximum[r]),
            "max_critical": MAX_EIGEN[m - r - 1],
        }
        for r in range(m)
    ]
    rank = next((r for r in range(m) if trace[r] <= TRACE[m - r - 1][1]), m)
    return {
        "rank": rank,
        "tests": rows,
        "eigenvalues": roots.tolist(),
        "vectors": vectors.tolist(),
        "lag": lag,
        "nobs": t,
        "anchor": anchor,
        "det_order": 0,
    }


def rolling_johansen(frame, window=126, stride=21, lag=1, anchor=0):
    """Review a trailing window on a fixed schedule, prior to seeing row t."""
    window = limits.bounded_int(window, "window", limits.MAX_PANEL_BARS)
    stride = limits.bounded_int(stride, "stride", limits.MAX_PANEL_BARS)
    dates = range(window, len(frame), stride)
    limits.check_work(len(dates) * window + len(frame), frame.shape[1])
    x = frame.to_numpy(dtype=float)
    history = [None] * len(x)
    for t in dates:
        block = x[t - window : t]
        if not np.isfinite(block).all():
            continue
        fit = johansen_test(block, lag, anchor)
        vector = fit["vectors"][0]
        history[t] = {"rank": fit["rank"], "vector": vector, "spread": float(x[t] @ vector)}
    return history


def johansen_report(panel, lag=1, anchor=0, transform="levels", window=126, stride=21):
    frame, sample = matched_sample(panel)
    if transform == "log":
        if (frame <= 0).any().any():
            raise ValueError("Log transform requires positive prices")
        frame = np.log(frame)
    elif transform != "levels":
        raise ValueError("Choose log or levels")
    history = rolling_johansen(frame, window, stride, lag, anchor)
    result = johansen_test(frame, lag, anchor)
    return {
        **result,
        "method": "johansen",
        "sample": sample,
        "transform": transform,
        "symbols": panel.symbols,
        "window": window,
        "stride": stride,
        "market_data": panel.meta,
        "history": [
            {"date": date.date().isoformat(), **row}
            for date, row in zip(frame.index, history)
            if row is not None
        ],
    }
