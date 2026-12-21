"""Least squares without implicit intercepts or missing-value deletion."""

import numpy as np


def vector(values, minimum=2):
    y = np.asarray(values, dtype=float)
    if y.ndim != 1 or len(y) < minimum or not np.isfinite(y).all():
        raise ValueError(f"Expected at least {minimum} finite observations")
    return y


def ols(y, X):
    """Return coefficients, residuals and conventional homoskedastic standard errors."""
    y = vector(y)
    X = np.asarray(X, dtype=float)
    if X.ndim != 2 or len(X) != len(y) or not np.isfinite(X).all():
        raise ValueError("Expected a matching finite regression matrix")
    n, p = X.shape
    if not 0 < p < n:
        raise ValueError("Regression needs positive residual degrees of freedom")
    beta, _, rank, _ = np.linalg.lstsq(X, y, rcond=None)
    if rank != p:
        raise ValueError("Rank-deficient regression; check for constant or duplicate series")
    resid = y - X @ beta
    # (X'X)^-1 = R^-1 (R^-1)' without forming normal equations.
    inv_r = np.linalg.solve(np.linalg.qr(X, mode="r"), np.eye(p))
    se = np.linalg.norm(inv_r, axis=1) * np.linalg.norm(resid) / np.sqrt(n - p)
    return beta, resid, se
