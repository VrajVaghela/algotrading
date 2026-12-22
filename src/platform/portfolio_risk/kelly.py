"""Same-period quadratic growth; constrain the optimizer, not the result."""

import math

import numpy as np

from .. import limits
from ..portfolio.weights import TOL


def finite_array(values, name):
    if isinstance(values, list) and any(isinstance(x, bool) for x in np.asarray(values, dtype=object).flat):
        raise ValueError(f"Expected finite numeric {name}")
    data = np.asarray(values)
    if data.dtype.kind not in "iuf" or not np.isfinite(data).all():
        raise ValueError(f"Expected finite numeric {name}")
    return data.astype(float)


def nonnegative(value, name):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"Expected nonnegative finite {name}")
    return float(value)


def project(x, cap, long_only):
    """Euclidean projection onto a gross ball, optionally intersected with the positive orthant."""
    if cap == 0:
        return np.zeros_like(x)
    y = np.maximum(x, 0) if long_only else x
    if np.abs(y).sum() <= cap:
        return y
    ordered = np.sort(np.abs(y))[::-1]
    # Work relative to the largest entry to retain a small positive cap.
    centered = ordered - ordered[0]
    thresholds = (np.cumsum(centered) - cap) / np.arange(1, len(x) + 1)
    theta = thresholds[centered > thresholds][-1]
    return np.sign(y) * np.maximum((np.abs(y) - ordered[0]) - theta, 0)


def describe(weights, means, cov):
    gross = float(np.abs(weights).sum())
    variance = max(0.0, float(weights @ cov @ weights))
    return {
        "weights": weights.tolist(),
        "gross": gross,
        "idle_cash": max(0.0, 1 - gross),
        "volatility": math.sqrt(variance),
        "growth": float(weights @ means - 0.5 * variance),
    }


def solve(means, covariance, cap=1.0, long_only=True, half=False, *, max_iterations=3000):
    mu = finite_array(means, "net excess means")
    cov = finite_array(covariance, "covariance")
    cap = nonnegative(cap, "gross cap")
    if type(long_only) is not bool or type(half) is not bool:
        raise ValueError("Use boolean long_only and half flags")
    if mu.ndim != 1 or cov.shape != (mu.size, mu.size) or not np.allclose(cov, cov.T, atol=1e-12, rtol=0):
        raise ValueError("Supply a mean vector and matching symmetric covariance")
    limits.bounded_int(mu.size, "assets", limits.MAX_PANEL_SYMBOLS)
    cov = (cov + cov.T) / 2
    eigen = np.linalg.eigvalsh(cov)
    if eigen[0] < -1e-10 * eigen[-1] or np.any(cov.diagonal() <= 0):
        raise ValueError("Expected positive variances and positive semidefinite covariance")
    # Preserve exact well-conditioned book examples. Regularize near-collinear inputs explicitly.
    ridge = float(0.01 * eigen[-1]) if eigen[0] < eigen[-1] / 100 else 0.0
    penalty = 2 if half else 1
    hessian = penalty * (cov + np.eye(mu.size) * ridge)
    scale = penalty * (eigen[-1] + ridge)
    unrestricted = np.linalg.solve(hessian, mu)
    if not np.isfinite(unrestricted).all():
        raise ValueError("Nonfinite Kelly solution; check the scale of the supplied moments")
    norm = max(np.max(np.abs(mu)), np.finfo(float).tiny)
    x = np.zeros_like(mu)
    for iteration in range(1, max_iterations + 1):
        if iteration % 100 == 0:
            limits.remaining()
        nxt = project(x + (mu - hessian @ x) / scale, cap, long_only)
        residual = np.max(np.abs(nxt - x)) * scale / norm
        if residual <= TOL:
            break
        x = nxt
    else:
        raise ValueError("Kelly optimization did not converge; no allocation returned")
    constrained = describe(nxt, mu, cov)
    binding = []
    if math.isclose(constrained["gross"], cap, abs_tol=1e-10):
        binding.append("gross_cap")
    if long_only and np.any(nxt == 0):
        binding.append("nonnegative")
    return {
        "unconstrained": describe(unrestricted, mu, cov),
        "constrained": constrained,
        "binding": binding,
        "ridge": ridge,
        "condition": float((eigen[-1] + ridge) / (eigen[0] + ridge)),
        "penalty": penalty,
        "iterations": iteration,
        "residual": float(residual),
        "converged": True,
    }
