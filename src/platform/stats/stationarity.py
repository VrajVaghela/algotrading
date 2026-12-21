"""Unit-root and mean-reversion diagnostics on already transformed levels."""

import math

import numpy as np

from .. import limits
from .ols import ols, vector

# MacKinnon (2010), Table II, constant case, 1%, 5%, 10% in powers of 1/T.
_TABLE = {
    1: (
        (-3.43035, -6.5393, -16.786, -79.433),
        (-2.86154, -2.8903, -4.234, -40.040),
        (-2.56677, -1.5384, -2.809, 0),
    ),
    2: ((-3.89644, -10.9519, -33.527, 0), (-3.33613, -6.1101, -6.823, 0), (-3.04445, -4.2412, -2.720, 0)),
}


def critical_values(n, legs):
    if legs not in _TABLE or n < 1:
        raise ValueError("Expected a positive sample size and one or two legs")
    return {
        label: a + (b + (c + d / n) / n) / n for label, (a, b, c, d) in zip(("1%", "5%", "10%"), _TABLE[legs])
    }


def lag_limit(n, residual=False):
    # n - 1 - k rows, 1 + k predictors plus optional intercept, at least 1 df.
    return min(math.floor(12 * (n / 100) ** 0.25), (n - 3 - int(not residual)) // 2)


def adf_test(values, lag=None, *, residual=False):
    """ADF in levels or the second stage of a constant-case Engle–Granger fit."""
    y = vector(values, 8)
    dy = np.diff(y)
    maximum = lag_limit(len(y), residual)
    if lag is not None and (type(lag) is not int or not 0 <= lag <= maximum):
        raise ValueError(f"Use an integer lag from 0 to {maximum} or automatic AIC")
    base = [y[:-1]] if residual else [y[:-1], np.ones(len(dy))]

    def design(k, start):
        return np.column_stack([v[start:] for v in base] + [dy[start - j : -j] for j in range(1, k + 1)])

    common = None
    if lag is None:
        # Compare nested models on identical dates. Refit winner with all available rows.
        response = dy[maximum:]
        common = len(response)
        full = design(maximum, maximum)
        scores = []
        for k in range(maximum + 1):
            limits.remaining()
            p = len(base) + k
            _, rss, rank, _ = np.linalg.lstsq(full[:, :p], response, rcond=None)
            if rank != p or rss[0] <= 0:
                raise ValueError("Singular ADF lag fit; use a shorter lag or check the observations")
            scores.append(common * math.log(rss[0] / common) + 2 * p)
        lag = int(np.argmin(scores))
    beta, errors, se = ols(dy[lag:], design(lag, lag))
    if se[0] <= 0 or np.linalg.norm(errors) <= 1e-12 * np.linalg.norm(dy[lag:]):
        raise ValueError("No variation left for unit-root inference")
    statistic = float(beta[0] / se[0])
    n = len(errors)
    critical = critical_values(len(dy), 2) if residual else critical_values(n, 1)
    return {
        "statistic": statistic,
        "lag": lag,
        "nobs": n,
        "aic_nobs": common,
        "critical": critical,
        "coefficient": float(beta[0]),
        "se": float(se[0]),
        "reject_5pct": statistic < critical["5%"],
    }


def half_life(values):
    y = vector(values, 4)
    beta, _, _ = ols(np.diff(y), np.column_stack((y[:-1], np.ones(len(y) - 1))))
    return float(-math.log(2) / beta[0]) if beta[0] < 0 else None


def hurst(values, max_lag=20):
    """Half slope of log sample variance vs log lag. Never log the input here."""
    y = vector(values, 5)
    lags = np.arange(2, min(max_lag, len(y) - 1))
    if len(lags) < 2:
        raise ValueError("Need at least two usable lags for Hurst")
    variances = np.array([np.var(y[k:] - y[:-k], ddof=1) for k in lags])
    if not np.isfinite(variances).all() or np.any(variances <= 0):
        raise ValueError("Hurst requires positive variance at every lag")
    return float(np.polyfit(np.log(lags), np.log(variances), 1)[0] / 2)


def variance_ratio_test(values, k=2):
    """Lo–MacKinlay overlapping increments, homoskedastic null."""
    y = vector(values, 4)
    n = len(y) - 1
    if type(k) is not int or not 2 <= k < n:
        raise ValueError("Variance-ratio horizon must be between 2 and the increment count minus one")
    steps = np.diff(y)
    variance = np.var(steps, ddof=1)
    if variance <= 0:
        raise ValueError("Variance ratio requires nonconstant increments")
    centered = y[k:] - y[:-k] - k * steps.mean()
    ratio = float(centered @ centered / (k * (n - k + 1) * (1 - k / n) * variance))
    z = (ratio - 1) / math.sqrt(2 * (k - 1) * (2 * k - 1) / (3 * k * n))
    return {"k": k, "ratio": ratio, "z": z, "assumption": "Homoskedastic increments; asymptotic normal z"}
