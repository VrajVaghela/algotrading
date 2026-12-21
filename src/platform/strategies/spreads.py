"""One tradable unit per spread. No P&L from refitting the hedge."""

from collections import deque

import numpy as np

from .. import limits
from ..stats.cointegration import johansen_test
from ..stats.kalman import KalmanHedge
from ..stats.ols import ols


def validate_params(params, legs):
    if not isinstance(params, dict) or legs not in (2, 3):
        raise ValueError("Provide a pair or triplet and spread parameters")
    method = params.get("method", "ols")
    transform = params.get("transform", "price")
    allowed = {"method", "transform", "window", "vol_window", "max_hold"}
    if method == "kalman":
        if legs != 2 or transform != "price":
            raise ValueError("Kalman requires a normalized price pair")
        allowed |= {"delta", "ve"}
        _filter(params)
    elif method == "ratio":
        if legs != 2 or transform != "ratio":
            raise ValueError("Ratio requires two legs and the ratio transform")
    elif method in ("ols", "johansen") and transform in ("log", "price"):
        if method == "johansen":
            allowed.add("lag")
            lag = params.get("lag", 1)
            if type(lag) is not int or not 0 <= lag <= 5:
                raise ValueError("Johansen supports 0–5 lagged differences")
    else:
        raise ValueError("Unsupported spread method or transform")
    if params.keys() - allowed:
        raise ValueError("Unsupported spread parameter; supply a fitting policy, not fitted coefficients")
    for key, minimum, maximum in (("window", 30, 500), ("vol_window", 2, 500), ("max_hold", 1, 5000)):
        if key in params and (type(params[key]) is not int or not minimum <= params[key] <= maximum):
            raise ValueError(f"Use an integer {key} in [{minimum},{maximum}]")


def _filter(params):
    return KalmanHedge(delta=params.get("delta", 0.0001), ve=params.get("ve", 0.001))


def sensitivities(transform, vector, prices):
    """Share hedge per unit of spread; constants are never positions."""
    if transform == "ratio":
        y, x = prices
        return np.array([1 / x, -y / x**2])
    if transform == "log":
        return np.divide(vector, prices)
    return np.asarray(vector)


def _rolling(prior, current, params):
    transform = params.get("transform", "price")
    if transform == "ratio":
        history = prior[:, 0] / prior[:, 1]
        value = current[0] / current[1]
        vector = None
    else:
        sample, point = (np.log(prior), np.log(current)) if transform == "log" else (prior, current)
        if params.get("method") == "johansen":
            vector = johansen_test(sample, params.get("lag", 1))["vectors"][0]
        else:
            beta, _, _ = ols(sample[:, 0], np.column_stack((sample[:, 1:], np.ones(len(sample)))))
            vector = np.r_[1.0, -beta[:-1]]
        # Center both levels with the same prior mean (including the OLS constant).
        history, value = sample @ vector, point @ vector
    sigma = history.std(ddof=1)
    if sigma <= 1e-12:
        raise ValueError("No spread variation")
    return sensitivities(transform, vector, current), float((value - history.mean()) / sigma)


def observations(prices, params):
    """At t, size on P&Ls ending before t. Never difference refitted residuals."""
    validate_params(params, prices.shape[1])
    window, span = params.get("window", 60), params.get("vol_window", 20)
    kalman = params.get("method") == "kalman"
    limits.check_work(len(prices), prices.shape[1], 1 if kalman else window)
    hedge_filter = _filter(params) if kalman else None
    gains = deque(maxlen=span)
    previous = None
    consecutive = 0
    rows = []
    for i, current in enumerate(prices):
        limits.remaining()
        unit_vol = float(np.std(gains, ddof=1)) if previous is not None and len(gains) == span else None
        hedge = z = pnl = None
        if np.isfinite(current).all() and current.min() > 0:
            if previous is not None:
                pnl = float(previous @ (current - prices[i - 1]))
                gains.append(pnl)
            else:
                gains.clear()
            if kalman:
                fit = hedge_filter.step(*current)
                hedge, z = np.array([1.0, -fit["predicted_beta"]]), fit["z"]
            elif consecutive >= window:
                try:
                    hedge, z = _rolling(prices[i - window : i], current, params)
                except (ValueError, np.linalg.LinAlgError):
                    pass  # Singular window. Never reuse a stale hedge.
            consecutive += 1
        else:
            gains.clear()
            consecutive = 0
            if kalman:
                hedge_filter = _filter(params)
        rows.append(
            {
                "hedge": hedge,
                "z": z,
                "unit_pnl": pnl,
                "unit_vol": unit_vol,
                "ready": consecutive > window
                and z is not None
                and unit_vol is not None
                and unit_vol > 1e-12
                and np.isfinite(unit_vol),
            }
        )
        previous = hedge
    return rows


def signal(units, z, kalman):
    """ATS p.80: directional exits at the entry threshold, not |z| < 1."""
    if units > 0:
        return 0 if (z > -1 if kalman else z >= 0) else 10
    if units < 0:
        return 0 if (z < 1 if kalman else z <= 0) else -10
    return 10 if z < -1 else -10 if z > 1 else 0
