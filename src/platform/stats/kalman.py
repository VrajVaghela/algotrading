"""Two-state dynamic hedge, Chan Example 3.3 with explicit first prediction."""

import math

import numpy as np

from .. import limits
from .cointegration import matched_sample
from .ols import vector


class KalmanHedge:
    def __init__(self, delta=0.0001, ve=0.001, mode="normalized"):
        if mode not in ("raw", "normalized"):
            raise ValueError("Choose normalized or raw Kalman measurements")
        if (
            any(type(v) not in (float, int) or not math.isfinite(v) for v in (delta, ve))
            or not 0 < delta < 1
            or ve <= 0
        ):
            raise ValueError("Expected 0 < delta < 1 and positive finite measurement variance")
        self.mode = mode
        self.ve = ve
        self.vw = np.eye(2) * delta / (1 - delta)
        self.state = np.zeros(2)
        self.cov = np.zeros((2, 2))
        self.scales = None

    def step(self, y, x):
        if not math.isfinite(y) or not math.isfinite(x) or min(y, x) <= 0:
            raise ValueError("Kalman calibration and updates require positive finite prices")
        if self.scales is None:
            self.scales = (float(y), float(x)) if self.mode == "normalized" else (1.0, 1.0)
        sy, sx = self.scales
        design = np.array([x / sx, 1.0])
        prior = self.cov + self.vw
        projection = prior @ design
        q = float(design @ projection + self.ve)
        error = float(y / sy - design @ self.state)
        if not math.isfinite(q) or q <= 0 or not math.isfinite(error):
            raise ValueError("Invalid innovation or prediction variance")
        predicted, constant = self.state
        gain = projection / q
        self.state = self.state + gain * error
        self.cov = prior - np.outer(gain, projection)
        self.cov = 0.5 * (self.cov + self.cov.T)
        return {
            "q": q,
            "innovation": error,
            "z": error / math.sqrt(q),
            "spread": error * sy,
            "predicted_beta": float(predicted * sy / sx),
            "predicted_intercept": float(constant * sy),
            "beta": float(self.state[0] * sy / sx),
            "intercept": float(self.state[1] * sy),
        }


def kalman_hedge(y, x, delta=0.0001, ve=0.001, mode="normalized"):
    y, x = vector(y, 1), vector(x, 1)
    if len(y) != len(x):
        raise ValueError("Expected matched observations")
    limits.check_work(len(y), 2)
    hedge = KalmanHedge(delta, ve, mode)
    history = []
    for a, b in zip(y, x):
        limits.remaining()
        history.append(hedge.step(a, b))
    return history


def kalman_report(panel, mode="normalized", delta=0.0001, ve=0.001):
    frame, sample = matched_sample(panel)
    if len(frame) < 2:
        raise limits.InsufficientData("Need at least two consecutive matched prices")
    history = kalman_hedge(*frame.to_numpy().T, delta, ve, mode)
    for date, point in zip(frame.index, history):
        point["date"] = date.date().isoformat()
    return {
        "method": "kalman",
        "symbols": panel.symbols,
        "sample": sample,
        "market_data": panel.meta,
        "mode": mode,
        "delta": delta,
        "ve": ve,
        "history": history,
    }
